#!/usr/bin/env python3
"""Web Remote for QLab: shows and controls the cue list on any device with a modern browser (computer, tablet, phone).

Runs on the QLab machine. Talks to QLab over OSC/TCP (port 53000, SLIP framing),
polls the cue list, and serves a web page:
GO / PANIC / previous / next, workspace name - clock - total, all cues in
QLab's order with progress behind the time, the selected cue's notes, and the
selected cue's waveform with a live playhead. Running times move smoothly
between polls. A bar at the bottom shows/hides notes and waveform and scales
the whole page (settings are kept in the browser).
Groups (also nested) are framed and can be folded in the page;
all are unfolded when the page loads, and folding changes nothing in QLab.
With several workspaces open in QLab, the workspace name becomes a menu. Each
browser controls the one chosen there, independently of other browsers.
Keyboard: Space = GO, Esc = PANIC, Up/Down = move the selection.

If the QLab workspace has an OSC passcode, pass it with --passcode 1234
(each connection logs in with /connect <passcode>).
--web-passcode <passcode> is separate: the web page then asks for it before it shows or does anything.

QLab has no OSC query for waveforms, so the waveform is read from the cue's media
file (path from /cue_id/<id>/fileTarget). Files are decoded in memory with macOS's
AudioToolbox (via ctypes; ffmpeg through a pipe as fallback) - no files are
written. All media files of the list are decoded in the background and kept in
RAM (about 0.7 MB per hour of audio), so switching cues is instant.

Optional "Seek": tapping the waveform jumps the selected cue to that spot
(QLab: pause -> loadActionAt -> resume while running, loadActionAt otherwise). Off by
default, switched on per page load after a confirmation.

Run it with Python 3.9 or newer (standard library only, no packages to install):
    python3 WebRemoteForQLab.py            # or ./WebRemoteForQLab.py
The page http://127.0.0.1:8888 opens in the browser (use --host 0.0.0.0 to reach it from other devices).
"""
import sys

if sys.version_info < (3, 9):
    sys.exit("Web Remote for QLab needs Python 3.9 or newer, this is %d.%d." % sys.version_info[:2])

import argparse
import ctypes
import ctypes.util
import errno
import hmac
import json
import math
import os
import queue
import struct
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import webbrowser
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

STATIC_EVERY = 10          # refresh each cue's name/duration/... every N sweeps
SWEEP_PAUSE = 0.1          # seconds between sweeps
WORKSPACE_IDLE = 10.0      # stop polling a workspace no page has asked for in this many seconds
STALE_AFTER = 3.0          # seconds without a finished sweep until QLab counts as not responding
COMMAND_EXPIRES = 1.0      # seconds after the button press; a later GO is dropped, never sent late
REPLY_TIMEOUT = 1.0        # seconds to wait for one reply

LOGIN_TRIES = 5            # wrong web passcodes from one address until it has to wait
LOGIN_WAIT = 30.0          # seconds it then has to wait

ENV_RATE = 200             # waveform envelope values per second of audio
DECODE_RATE = 8000         # sample rate the file is decoded at (mono)
WAVE_BINS = 1000           # waveform columns sent to the page
MEDIA_TYPES = ("Audio", "Video")

CUE_ID_RE = re.compile(r"[0-9A-Za-z-]{1,64}")   # QLab unique IDs (UUIDs)

COMMANDS = {
    "go": "/go",
    "stop": "/cue/selected/stop",
    "panic": "/panic",
    "prev": "/playhead/previous",
    "next": "/playhead/next",
    "preview": "/cue/selected/preview",
    "toggle_flag": "/cue/selected/flagged/toggle",
    "toggle_pause": "/cue/selected/togglePause",
}


# ---------------------------------------------------------------- OSC / SLIP

def _osc_string(s):
    b = s.encode("utf-8") + b"\x00"
    return b + b"\x00" * ((4 - len(b) % 4) % 4)


def build_msg(address, *args):
    """OSC message with int, float, and string arguments."""
    tags, data = ",", b""
    for a in args:
        if isinstance(a, str):
            tags, data = tags + "s", data + _osc_string(a)
        elif isinstance(a, int) and not isinstance(a, bool):
            tags, data = tags + "i", data + struct.pack(">i", a)
        else:
            tags, data = tags + "f", data + struct.pack(">f", a)
    return _osc_string(address) + _osc_string(tags) + data


def parse_msg(data):
    """Return (address, first string argument or None)."""
    end = data.index(b"\x00")
    address = data[:end].decode("utf-8", "replace")
    i = (end + 4) & ~3
    if data[i:i + 1] != b",":
        return address, None
    tend = data.index(b"\x00", i)
    tags = data[i + 1:tend].decode("ascii", "replace")
    i = (tend + 4) & ~3
    if tags[:1] != "s":
        return address, None
    send = data.index(b"\x00", i)
    return address, data[i:send].decode("utf-8", "replace")


SLIP_END, SLIP_ESC, SLIP_ESC_END, SLIP_ESC_ESC = 0xC0, 0xDB, 0xDC, 0xDD


def slip_encode(payload):
    out = bytearray([SLIP_END])
    for c in payload:
        if c == SLIP_END:
            out += bytes([SLIP_ESC, SLIP_ESC_END])
        elif c == SLIP_ESC:
            out += bytes([SLIP_ESC, SLIP_ESC_ESC])
        else:
            out.append(c)
    out.append(SLIP_END)
    return bytes(out)


class PasscodeError(ValueError):
    pass


def connection_problem(e, host, port):
    """Why QLab cannot be reached, in plain words."""
    if isinstance(e, socket.gaierror):
        return f"The QLab machine \"{host}\" was not found (--qlab-host)"
    if isinstance(e, ConnectionRefusedError):
        return f"QLab is not reachable on port {port}. Is it open?"
    if isinstance(e, socket.timeout) or getattr(e, "errno", None) in (
            errno.EHOSTUNREACH, errno.ENETUNREACH, errno.EHOSTDOWN, errno.ETIMEDOUT):
        return f"The QLab machine {host} does not answer"
    return "No connection to QLab"


class NotSent(Exception):
    """A command was dropped on purpose: it is too old or QLab is not answering."""


class QLabConnection:
    """One OSC/TCP connection to QLab. request() sends and waits for /reply/<address>.
    With a workspace ID, everything sent goes to that workspace only."""

    def __init__(self, host, port, passcode=None, workspace=None):
        self.host, self.port = host, port
        self.prefix = "/workspace/" + workspace if workspace else ""
        self.passcode = passcode
        self.sock = None
        self.lock = threading.Lock()
        self.checks = 0
        self.can_control = True              # False: the passcode (or no passcode) only allows viewing
        self._frame = bytearray()
        self._esc = False
        self._frames = []

    def _connect(self):
        self.sock = socket.create_connection((self.host, self.port), timeout=2)
        self.sock.settimeout(REPLY_TIMEOUT)
        self._frame, self._esc, self._frames = bytearray(), False, []
        if self.passcode or self.prefix:
            self._login()

    def _login(self):
        """/connect <passcode>; QLab answers "ok:view|edit|control" or "badpass"."""
        try:
            self.sock.sendall(slip_encode(build_msg(self.prefix + "/connect", *([self.passcode] if self.passcode else []))))
            deadline = time.monotonic() + REPLY_TIMEOUT
            while time.monotonic() < deadline:
                while self._frames:
                    addr, arg = parse_msg(self._frames.pop(0))
                    if addr.startswith("/reply") and addr.endswith("/connect") and arg is not None:
                        result = str(json.loads(arg).get("data", ""))
                        if result.startswith("ok"):
                            self.can_control = ":" not in result or "control" in result
                            return
                        raise PasscodeError("Wrong QLab passcode (--passcode)" if self.passcode else
                                            "The workspace needs a passcode (--passcode)")
                self._read_frames()
            raise ConnectionError("QLab did not answer /connect")
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        self.sock = None

    def _read_frames(self):
        data = self.sock.recv(65536)
        if not data:
            raise ConnectionError("QLab closed the connection")
        for c in data:
            if self._esc:
                self._frame.append(SLIP_END if c == SLIP_ESC_END else SLIP_ESC if c == SLIP_ESC_ESC else c)
                self._esc = False
            elif c == SLIP_ESC:
                self._esc = True
            elif c == SLIP_END:
                if self._frame:
                    self._frames.append(bytes(self._frame))
                    self._frame = bytearray()
            else:
                self._frame.append(c)

    def send(self, address, *floats):
        """Fire-and-forget (buttons): send, then drop any replies already waiting."""
        self.send_many([(address,) + floats])

    def send_many(self, messages):
        """Send several messages back to back in one write (e.g. pause, loadAt, resume)."""
        with self.lock:
            if self.sock is None:
                self._connect()
            try:
                self.sock.sendall(b"".join(slip_encode(build_msg(self.prefix + m[0], *m[1:])) for m in messages))
                self.sock.setblocking(False)
                try:
                    while self.sock.recv(65536):
                        pass
                except (BlockingIOError, InterruptedError):
                    pass
                finally:
                    self.sock.settimeout(REPLY_TIMEOUT)
            except OSError:
                self.close()
                raise

    def check_ready(self, deadline):
        """Return once QLab has just answered on this connection, else raise NotSent.

        Anything written to a QLab that hangs, or to a connection that is gone, would wait and
        be carried out later. The query alternates, also from one command to the next,
        because QLab skips every second reply to a repeated one."""
        for _ in range(4):
            self.checks += 1
            address = "/version" if self.checks % 2 else "/cue/playhead/uniqueID"
            left = deadline - time.monotonic()
            if left <= 0:
                break
            try:
                reply = self.request(address, min(0.25, left))
            except (OSError, ConnectionError):
                continue                     # connection was gone: the next try opens a new one
            if reply and reply.get("status") == "denied":
                self.close()                 # passcode switched on or changed: log in again
                continue
            if reply and time.monotonic() < deadline:
                return
        self.close()
        raise NotSent("QLab is not answering")

    def request(self, address, timeout=REPLY_TIMEOUT):
        """Send address; return the reply's JSON dict, or None on timeout/error reply."""
        address = self.prefix + address
        with self.lock:
            if self.sock is None:
                self._connect()
            try:
                self.sock.settimeout(timeout)
                self.sock.sendall(slip_encode(build_msg(address)))
                want = "/reply" + address
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    while self._frames:
                        addr, arg = parse_msg(self._frames.pop(0))
                        if addr == want and arg is not None:
                            return json.loads(arg)
                    self._read_frames()
                return None
            except socket.timeout:
                self._frames = []
                return None
            except (OSError, ConnectionError, ValueError):
                self.close()
                raise


# ---------------------------------------------------------------- polling

def flatten(cues, out, parent=None):
    """Cues in QLab's list order; group children follow their group and get its ID as "parent"."""
    for c in cues:
        c["parent"] = parent
        out.append(c)
        flatten(c.get("cues") or [], out, c["uniqueID"])
    return out


EMPTY_STATE = {"connected": False, "loading": False, "error": "", "playheadId": None, "selectedIds": [], "notes": "",
               "rows": [], "sel": None, "lists": [], "listId": None, "readOnly": False, "showMode": False,
               "minDb": -60.0, "maxDb": 12.0, "isCart": False, "cartRows": 0, "cartCols": 0}


def media_key(media):
    return "%s|%s|%s|%s" % (media.get("file", ""), media.get("start", 0), media.get("end", 0),
                            media.get("rate", 1))


class Poller(threading.Thread):
    """Reads one workspace over and over; qlab is a connection to that workspace."""

    def __init__(self, qlab, waveforms=None):
        super().__init__(daemon=True)
        self.qlab = qlab
        self.waveforms = waveforms
        self.state_lock = threading.Lock()
        self.state = dict(EMPTY_STATE, loading=True, error="Loading workspace ...")
        self.read_at = time.monotonic()      # when the times in self.state were read
        self.stopped = False
        self.static = {}     # uniqueID -> {"name":..., "duration":...}
        self.media = {}      # uniqueID -> {"type", "file", "start", "end", "rate"}
        self.media_lock = threading.Lock()
        self.loaded = {}     # uniqueID -> loaded_at() of the cues that are loaded at a time
        self.selected = []   # selected cues of the last sweep
        self.dirty_static = set()
        self.audio_range = None
        self.sweeps = 0
        self.pinned_cart_id = None
        self.last_qlab_list_id = None

    def set_viewed_list(self, lid, is_cart):
        with self.state_lock:
            self.pinned_cart_id = lid if is_cart else None

    def invalidate_static(self, cid):
        with self.state_lock:
            self.dirty_static.add(cid)

    def data(self, address):
        reply = self.qlab.request(address)
        if reply and reply.get("status") == "denied":
            raise PasscodeError("QLab denied access: the workspace needs a passcode (--passcode)")
        if not reply or reply.get("status") != "ok":
            return None
        return reply.get("data")

    def sweep(self):
        self.sweeps += 1
        lists = self.data("/cueLists")
        if lists is None:                    # one lost reply is no reason to report a lost connection
            self.data("/version")
            lists = self.data("/cueLists")
            if lists is None:
                raise ConnectionError("no reply from QLab")
        # GO acts on the list that is open in QLab, so that is the one to show.
        # QLab's /currentCueListID does not always switch to a Cart over OSC, so when the user
        # picks a Cart in the web remote we pin it here until they pick another list/cart or
        # change the active list directly in QLab.
        current = self.data("/currentCueListID")
        with self.state_lock:
            if self.last_qlab_list_id is not None and current != self.last_qlab_list_id:
                self.pinned_cart_id = None
            self.last_qlab_list_id = current
            pinned = self.pinned_cart_id
        if pinned and not any(l["uniqueID"] == pinned for l in lists):
            pinned = None
            with self.state_lock:
                self.pinned_cart_id = None
        target_id = pinned or current
        shown = next((l for l in lists if l["uniqueID"] == target_id), lists[0] if lists else None)
        is_cart = bool(shown and shown.get("type") == "Cart")
        cart_rows = 0
        cart_cols = 0
        if is_cart:
            cr = self.data(f"/cue_id/{shown['uniqueID']}/cartRows")
            cc = self.data(f"/cue_id/{shown['uniqueID']}/cartColumns")
            cart_rows = int(cr) if isinstance(cr, (int, float)) and cr > 0 else 2
            cart_cols = int(cc) if isinstance(cc, (int, float)) and cc > 0 else 4
        cues = flatten(shown.get("cues") or [], []) if shown else []
        # one query tells which cues to ask for their times, so long lists stay fast
        active = self.data("/runningOrPausedCues/uniqueIDs")
        active = None if active is None else {a.get("uniqueID") for a in active}

        rows = []
        with self.state_lock:
            dirty = self.dirty_static
            self.dirty_static = set()
        read_at = time.monotonic()
        for i, c in enumerate(cues):
            cid = c["uniqueID"]
            # a tenth of the list per sweep, so no single sweep takes long
            refresh = cid not in self.static or cid in dirty or (i + self.sweeps) % STATIC_EVERY == 0
            if refresh:
                self.static[cid] = {
                    "name": self.data(f"/cue_id/{cid}/displayName") or c.get("listName") or "",
                    "duration": self.data(f"/cue_id/{cid}/duration"),
                    "broken": self.data(f"/cue_id/{cid}/isBroken") is True,   # e.g. missing media file
                    "continueMode": self.data(f"/cue_id/{cid}/continueMode"),   # 1 auto-continue, 2 auto-follow
                    "preWait": self.data(f"/cue_id/{cid}/preWait") or 0,
                    "postWait": self.data(f"/cue_id/{cid}/postWait") or 0,
                    "cartPos": (c.get("cartPosition") or self.data(f"/cue_id/{cid}/cartPosition")) if is_cart else None,
                }
                self.fetch_media(cid, c.get("type", ""))
            media = self.media_of(cid) or {}
            st = self.static[cid]
            ask = active is None or cid in active or st["preWait"] > 0 or st["postWait"] > 0
            running = ask and self.data(f"/cue_id/{cid}/isRunning") is True
            paused = ask and self.data(f"/cue_id/{cid}/isPaused") is True
            panicking = ask and self.data(f"/cue_id/{cid}/isPanicking") is True   # fading out
            elapsed = self.data(f"/cue_id/{cid}/actionElapsed") if (running or paused) else 0
            wait, post = self.waits(cid, st, paused, elapsed) if (running or paused) else (None, None)
            # any cue can be loaded at a time; the selected one is the likeliest, so ask it every sweep
            loaded = None
            if not (running or paused) and (refresh or cid in self.loaded or cid in self.selected):
                loaded = self.loaded_at(cid)
            if loaded:
                self.loaded[cid] = loaded
            else:
                self.loaded.pop(cid, None)
            rows.append({
                "id": cid,
                "loaded": loaded,
                "wait": wait,                # {"kind": "pre"|"post", "elapsed", "duration"} while waiting
                "post": post,                # {"elapsed", "duration"} while the post-wait runs
                "preWait": st["preWait"], "postWait": st["postWait"] if st["continueMode"] != 2 else 0,
                "parent": c["parent"],
                "continueMode": st["continueMode"],
                "number": c.get("number", ""),
                "name": st["name"],
                "type": c.get("type", ""),
                "color": c.get("colorName", "none"),
                "flagged": bool(c.get("flagged")),
                "armed": c.get("armed", True) is not False,
                "duration": st["duration"],
                "broken": st["broken"],
                "running": running,
                "paused": paused,
                "panicking": panicking,
                "elapsed": elapsed,
                "hasMedia": bool(media.get("file")),
                "mediaKey": media_key(media),
                "start": media.get("start", 0), "end": media.get("end", 0), "rate": media.get("rate", 1),
                "cartPos": st.get("cartPos") if is_cart else None,
            })

        playhead_id = self.data("/cue/playhead/uniqueID")           # standby cue, by ID
        selected = [s.get("uniqueID") for s in (self.data("/selectedCues") or [])]
        self.selected = selected
        show_mode = self.data("/showMode") is True
        if self.audio_range is None or self.sweeps % STATIC_EVERY == 1:
            lo = self.data("/settings/audio/minVolume")
            hi = self.data("/settings/audio/maxVolume")
            self.audio_range = (
                float(lo) if isinstance(lo, (int, float)) else (self.audio_range[0] if self.audio_range else -60.0),
                float(hi) if isinstance(hi, (int, float)) else (self.audio_range[1] if self.audio_range else 12.0),
            )
        notes = self.data("/cue/selected/notes") or ""
        sel = self.selected_info(selected[0], rows, self.sweeps % STATIC_EVERY == 1) if selected else None
        with self.state_lock:
            self.read_at = read_at
            self.state = {"lists": [{"id": l["uniqueID"], "name": l.get("listName") or l.get("name") or "",
                                     "type": l.get("type") or "Cue List",
                                     "active": bool(active) and any(c["uniqueID"] in active for c in
                                                                    flatten(l.get("cues") or [], []))}
                                    for l in lists],
                          "listId": shown["uniqueID"] if shown else None,
                          "isCart": is_cart, "cartRows": cart_rows, "cartCols": cart_cols,
                          "readOnly": not self.qlab.can_control, "showMode": show_mode,
                          "minDb": self.audio_range[0], "maxDb": self.audio_range[1],
                          "connected": True, "loading": False, "error": "",
                          "playheadId": playhead_id, "selectedIds": selected, "notes": notes,
                          "rows": rows, "sel": sel}

    def loaded_at(self, cid):
        """Where a cue that has not been started will begin: {"pre", "action", "post"} = seconds
        already gone of each. None if it begins at the start, as usual."""
        if self.data(f"/cue_id/{cid}/isLoaded") is not True:
            return None
        at = {"pre": self.data(f"/cue_id/{cid}/preWaitElapsed") or 0,
              "action": self.data(f"/cue_id/{cid}/actionElapsed") or 0,
              "post": self.data(f"/cue_id/{cid}/postWaitElapsed") or 0}
        return at if any(at.values()) else None

    def waits(self, cid, st, paused, elapsed):
        """(wait, post) of one running or paused cue, see sweep(). The post-wait starts together with
        the cue's own action, so it only counts as waiting once that is over; "post" is its
        progress from the beginning. For auto-follow QLab sets the post-wait
        to the cue's duration, so there is nothing to show."""
        pre, post = st["preWait"], st["postWait"] if st["continueMode"] != 2 else 0
        if not (pre > 0 or post > 0):
            return None, None
        if paused:                           # isActionRunning is always false while paused
            acting = 0 < (elapsed or 0) < (st["duration"] or 0)
        else:
            acting = self.data(f"/cue_id/{cid}/isActionRunning") is True
        if pre > 0 and not acting:
            gone = self.data(f"/cue_id/{cid}/preWaitElapsed") or 0
            if gone < pre:
                return {"kind": "pre", "elapsed": gone, "duration": pre}, None
        if post > 0:
            gone = self.data(f"/cue_id/{cid}/postWaitElapsed") or 0
            if 0 < gone < post:
                left = {"elapsed": gone, "duration": post}
                return (None if acting else dict(left, kind="post")), left
        return None, None

    def fetch_media(self, cid, ctype):
        """Media file + trim of one cue; queues the file for background decoding."""
        media = {"type": ctype, "file": "", "start": 0, "end": 0, "rate": 1}
        if ctype in MEDIA_TYPES:
            media.update(file=self.data(f"/cue_id/{cid}/fileTarget") or "",
                         start=self.data(f"/cue_id/{cid}/startTime") or 0,
                         end=self.data(f"/cue_id/{cid}/endTime") or 0,
                         rate=self.data(f"/cue_id/{cid}/rate") or 1)
        with self.media_lock:
            self.media[cid] = media
        if media["file"] and self.waveforms:
            self.waveforms.prefetch(media["file"])
        return media

    def selected_info(self, cid, rows, do_static):
        """Everything the waveform panel needs about the (first) selected cue."""
        row = next((r for r in rows if r["id"] == cid), None)
        ctype = row["type"] if row else (self.data(f"/cue_id/{cid}/type") or "")
        media = self.media_of(cid)
        if media is None or (do_static and row is None):
            media = self.fetch_media(cid, ctype)
        if row is None:     # selected cue outside the shown rows: ask for its live state
            running = self.data(f"/cue_id/{cid}/isRunning") is True
            paused = self.data(f"/cue_id/{cid}/isPaused") is True
            row = {"number": self.data(f"/cue_id/{cid}/number") or "",
                   "name": self.data(f"/cue_id/{cid}/displayName") or "",
                   "duration": self.data(f"/cue_id/{cid}/duration"),
                   "running": running, "paused": paused,
                   "elapsed": self.data(f"/cue_id/{cid}/actionElapsed") if (running or paused) else 0}
        elapsed = row["elapsed"]
        if media["file"] and not (row["running"] or row["paused"]):
            elapsed = self.data(f"/cue_id/{cid}/actionElapsed") or 0   # e.g. loaded at a time (Seek)
        levels = None
        if ctype in ("Audio", "Video", "Fade"):
            addr = f"/cue_id/{cid}/sliderLevels/live" if (row["running"] or row["paused"]) else f"/cue_id/{cid}/sliderLevels"
            raw_levels = self.data(addr)
            if raw_levels is None and addr.endswith("/live"):
                raw_levels = self.data(f"/cue_id/{cid}/sliderLevels")
            if isinstance(raw_levels, list) and raw_levels:
                levels = [float(v) if isinstance(v, (int, float)) else None for v in raw_levels]
        video = None
        if ctype in ("Video", "Camera", "Text", "Fade"):
            opacity = self.data(f"/cue_id/{cid}/opacity")
            if opacity is not None:
                layer = self.data(f"/cue_id/{cid}/layer")
                crop = self.data(f"/cue_id/{cid}/crop")
                if not (isinstance(crop, list) and len(crop) == 4):
                    crop = [0.0, 0.0, 0.0, 0.0]
                video = {
                    "opacity": float(opacity),
                    "layer": int(layer) if isinstance(layer, (int, float)) else 0,
                    "tx": float(self.data(f"/cue_id/{cid}/translation/x") or 0),
                    "ty": float(self.data(f"/cue_id/{cid}/translation/y") or 0),
                    "sx": float(self.data(f"/cue_id/{cid}/scale/x") or 1),
                    "sy": float(self.data(f"/cue_id/{cid}/scale/y") or 1),
                    "crop": [float(c or 0) for c in crop],
                }
        script = None
        if ctype == "Script":
            src = self.data(f"/cue_id/{cid}/scriptSource")
            script = {"source": src if isinstance(src, str) else ""}
        network = None
        if ctype == "Network":
            patch = self.data(f"/cue_id/{cid}/patch")
            msg = self.data(f"/cue_id/{cid}/customString")
            network = {
                "patch": int(patch) if isinstance(patch, (int, float)) else None,
                "customString": msg if isinstance(msg, str) else "",
            }
        playback = None
        if ctype in ("Audio", "Video"):
            pc = self.data(f"/cue_id/{cid}/playCount")
            il = self.data(f"/cue_id/{cid}/infiniteLoop")
            rt = self.data(f"/cue_id/{cid}/rate")
            pp = self.data(f"/cue_id/{cid}/preservePitch")
            if any(x is not None for x in (pc, il, rt, pp)):
                playback = {
                    "playCount": int(pc) if isinstance(pc, (int, float)) else None,
                    "infiniteLoop": bool(il) if il is not None else None,
                    "rate": float(rt) if isinstance(rt, (int, float)) else None,
                    "preservePitch": bool(pp) if pp is not None else None,
                }
        stop_target = None
        if ctype == "Fade":
            st = self.data(f"/cue_id/{cid}/stopTargetWhenDone")
            if st is not None:
                stop_target = bool(st)
        return {"id": cid, "type": ctype, "number": row["number"], "name": row["name"],
                "duration": row["duration"], "running": row["running"] and not row.get("wait"),
                "paused": row["paused"], "elapsed": elapsed, "hasMedia": bool(media["file"]),
                "mediaKey": media_key(media),
                "start": media["start"], "end": media["end"], "rate": media["rate"],
                "levels": levels, "video": video, "script": script, "network": network,
                "playback": playback, "stopTargetWhenDone": stop_target}

    def media_of(self, cid):
        with self.media_lock:
            return self.media.get(cid)

    def run(self):
        while not self.stopped:
            try:
                self.sweep()
                time.sleep(SWEEP_PAUSE)
            except PasscodeError as e:
                self.qlab.close()
                with self.state_lock:
                    self.state = dict(self.state, connected=False, loading=False, error=str(e))
                time.sleep(2.0)
                continue
            except (OSError, ConnectionError, ValueError):
                self.qlab.close()
                with self.state_lock:
                    self.state = dict(self.state, connected=False, loading=False, error="")
                time.sleep(1.0)
        self.qlab.close()

    def snapshot(self):
        """The state plus "age": how many seconds ago its elapsed times were read."""
        with self.state_lock:
            state = dict(self.state, age=time.monotonic() - self.read_at)
        if (state["connected"] or state["loading"]) and state["age"] > STALE_AFTER:
            state.update(connected=False, loading=False, error="QLab is not responding")
        return state


class Workspace:
    """An open QLab workspace some page is using: its poller and its connection for commands."""

    def __init__(self, hub, wid):
        self.qlab = QLabConnection(hub.host, hub.port, hub.passcode, wid)
        self.poller = Poller(QLabConnection(hub.host, hub.port, hub.passcode, wid), hub.waveforms)
        self.used = time.monotonic()
        self.poller.start()

    def close(self):
        self.poller.stopped = True
        self.qlab.close()


class Hub(threading.Thread):
    """Knows which workspaces are open in QLab and polls those that pages ask for."""

    def __init__(self, host, port, passcode, waveforms):
        super().__init__(daemon=True)
        self.host, self.port, self.passcode, self.waveforms = host, port, passcode, waveforms
        self.lock = threading.Lock()
        self.online = False
        self.problem = ""    # why QLab is not reachable
        self.names = {}      # workspace ID -> name, in QLab's order
        self.active = {}     # workspace ID -> Workspace

    def run(self):
        qlab = QLabConnection(self.host, self.port)      # /workspaces needs no passcode
        while True:
            try:
                reply = qlab.request("/workspaces")
                qlab.request("/version")                 # QLab skips replies to a repeated query
                if reply and reply.get("status") == "ok":
                    self.update({w["uniqueID"]: w.get("displayName", "") for w in reply.get("data") or []})
                elif reply is None:                      # only shown while there was never an answer
                    self.problem = f"Something answers on port {self.port}, but not like QLab"
            except (OSError, ConnectionError, ValueError) as e:
                with self.lock:
                    self.online, self.problem = False, connection_problem(e, self.host, self.port)
            time.sleep(1.0)

    def update(self, names):
        with self.lock:
            self.online, self.names = True, names
            for wid, w in list(self.active.items()):
                if wid not in names or time.monotonic() - w.used > WORKSPACE_IDLE:
                    self.active.pop(wid).close()

    def get(self, wid):
        """The Workspace for this ID, or None if it is not open. Without an ID: the only open one.
        A closed workspace is never replaced by another, so GO cannot reach the wrong one."""
        with self.lock:
            if not wid and len(self.names) == 1:
                wid = next(iter(self.names))
            if wid not in self.names:
                return None
            if wid not in self.active:
                self.active[wid] = Workspace(self, wid)
            self.active[wid].used = time.monotonic()
            return self.active[wid]

    def state(self, wid):
        """State for the page; without an ID (page just opened) that of the first workspace."""
        with self.lock:
            online, names = self.online, dict(self.names)
        wid = wid or next(iter(names), "")
        w = self.get(wid)
        state = w.poller.snapshot() if w else dict(EMPTY_STATE)
        if not online:
            state.update(connected=False, loading=False, error=self.problem)
        elif not w:
            state["error"] = ("This workspace is no longer open. Choose another one above." if names
                              else "No workspace is open in QLab")
        state.update(workspaceId=wid, workspace=names.get(wid, ""), closed=online and not w,
                     workspaces=[{"id": i, "name": n} for i, n in names.items()])
        return state


# ---------------------------------------------------------------- waveforms

class _ASBD(ctypes.Structure):          # AudioStreamBasicDescription
    _fields_ = [("mSampleRate", ctypes.c_double), ("mFormatID", ctypes.c_uint32),
                ("mFormatFlags", ctypes.c_uint32), ("mBytesPerPacket", ctypes.c_uint32),
                ("mFramesPerPacket", ctypes.c_uint32), ("mBytesPerFrame", ctypes.c_uint32),
                ("mChannelsPerFrame", ctypes.c_uint32), ("mBitsPerChannel", ctypes.c_uint32),
                ("mReserved", ctypes.c_uint32)]


class _AudioBuffer(ctypes.Structure):
    _fields_ = [("mNumberChannels", ctypes.c_uint32), ("mDataByteSize", ctypes.c_uint32),
                ("mData", ctypes.c_void_p)]


class _AudioBufferList(ctypes.Structure):
    _fields_ = [("mNumberBuffers", ctypes.c_uint32), ("mBuffers", _AudioBuffer * 1)]


def _fourcc(s):
    return struct.unpack(">I", s.encode("ascii"))[0]


_AT = _CF = None


def _audiotoolbox():
    """Load AudioToolbox/CoreFoundation once (macOS only); None elsewhere."""
    global _AT, _CF
    if _AT is None:
        at, cf = ctypes.util.find_library("AudioToolbox"), ctypes.util.find_library("CoreFoundation")
        if not at or not cf:
            _AT = False
            return None
        _AT, _CF = ctypes.CDLL(at), ctypes.CDLL(cf)
        _CF.CFURLCreateFromFileSystemRepresentation.restype = ctypes.c_void_p
        _CF.CFURLCreateFromFileSystemRepresentation.argtypes = [ctypes.c_void_p, ctypes.c_char_p,
                                                                ctypes.c_long, ctypes.c_bool]
        _CF.CFRelease.argtypes = [ctypes.c_void_p]
        _AT.ExtAudioFileOpenURL.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        _AT.ExtAudioFileGetProperty.argtypes = [ctypes.c_void_p, ctypes.c_uint32,
                                                ctypes.POINTER(ctypes.c_uint32), ctypes.c_void_p]
        _AT.ExtAudioFileSetProperty.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                                ctypes.c_void_p]
        _AT.ExtAudioFileRead.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32),
                                         ctypes.POINTER(_AudioBufferList)]
        _AT.ExtAudioFileDispose.argtypes = [ctypes.c_void_p]
    return _AT or None


def envelope_of(samples, channels, env):
    """Append one peak (0..255) per DECODE_RATE/ENV_RATE frames of interleaved int16 samples."""
    blk = (DECODE_RATE // ENV_RATE) * channels
    for i in range(0, len(samples), blk):
        seg = samples[i:i + blk]
        m = max(max(seg), -min(seg))
        env.append(min(255, m * 255 // 32767))


def decode_audiotoolbox(path):
    at = _audiotoolbox()
    if not at:
        raise ValueError("AudioToolbox not available")
    raw = os.fsencode(path)
    url = _CF.CFURLCreateFromFileSystemRepresentation(None, raw, len(raw), False)
    if not url:
        raise ValueError("Invalid path")
    ref = ctypes.c_void_p()
    try:
        if at.ExtAudioFileOpenURL(url, ctypes.byref(ref)) != 0:
            raise ValueError("File could not be opened")
        ffmt, size = _ASBD(), ctypes.c_uint32(ctypes.sizeof(_ASBD))
        if at.ExtAudioFileGetProperty(ref, _fourcc("ffmt"), ctypes.byref(size), ctypes.byref(ffmt)) != 0:
            raise ValueError("Unknown format")
        ch = max(1, min(int(ffmt.mChannelsPerFrame), 8))
        client = _ASBD(DECODE_RATE, _fourcc("lpcm"), 4 | 8, 2 * ch, 1, 2 * ch, ch, 16, 0)  # int16, packed
        if at.ExtAudioFileSetProperty(ref, _fourcc("cfmt"), ctypes.sizeof(_ASBD), ctypes.byref(client)) != 0:
            raise ValueError("Format cannot be converted")
        frames_per_read = (DECODE_RATE // ENV_RATE) * 256
        buf = ctypes.create_string_buffer(frames_per_read * 2 * ch)
        env, pending = bytearray(), array("h")
        blk = (DECODE_RATE // ENV_RATE) * ch
        while True:
            abl = _AudioBufferList(1, (_AudioBuffer * 1)(_AudioBuffer(ch, len(buf), ctypes.cast(buf, ctypes.c_void_p))))
            n = ctypes.c_uint32(frames_per_read)
            if at.ExtAudioFileRead(ref, ctypes.byref(n), ctypes.byref(abl)) != 0:
                raise ValueError("Read error")
            if n.value == 0:
                break
            pending.frombytes(buf.raw[:n.value * 2 * ch])
            full = len(pending) - len(pending) % blk
            envelope_of(pending[:full], ch, env)
            del pending[:full]
        if pending:
            envelope_of(pending, ch, env)
        return bytes(env)
    finally:
        if ref:
            at.ExtAudioFileDispose(ref)
        _CF.CFRelease(url)


def decode_ffmpeg(path):
    exe = shutil.which("ffmpeg")
    if not exe:
        raise ValueError("No audio in this file")
    proc = subprocess.run([exe, "-nostdin", "-loglevel", "error", "-i", path, "-vn", "-ac", "1",
                           "-ar", str(DECODE_RATE), "-f", "s16le", "-"],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    if proc.returncode != 0 or not proc.stdout:
        raise ValueError("No audio in this file")
    samples = array("h")
    samples.frombytes(proc.stdout[:len(proc.stdout) - len(proc.stdout) % 2])
    if sys.byteorder == "big":
        samples.byteswap()
    env = bytearray()
    envelope_of(samples, 1, env)
    return bytes(env)


class Waveforms:
    """Peak envelopes (ENV_RATE values/s, 0..255) of media files, decoded in a background
    thread and kept in RAM only. A requested file jumps ahead of prefetched ones."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cache = {}       # (path, mtime, size) -> {"status": "pending"|"ok"|"error", "env": bytes}
        self.jobs = queue.PriorityQueue()
        self.seq = 0
        threading.Thread(target=self._worker, daemon=True).start()

    def _entry(self, path, priority):
        try:
            st = os.stat(path)
        except OSError:
            return None
        key = (path, st.st_mtime, st.st_size)
        with self.lock:
            for old in [k for k in self.cache if k[0] == path and k != key]:
                del self.cache[old]                       # file changed on disk
            entry = self.cache.get(key)
            if entry is None:
                entry = self.cache[key] = {"status": "pending", "env": b"", "queued": 9}
            if entry["status"] == "pending" and priority < entry["queued"]:
                entry["queued"] = priority
                self.seq += 1
                self.jobs.put((priority, self.seq, key))
        return entry

    def prefetch(self, path):
        self._entry(path, 1)

    def get(self, media):
        """JSON-able dict for the cue's trimmed region; decodes first if needed."""
        entry = self._entry(media["file"], 0)
        if entry is None:
            return {"status": "error", "message": "File not found"}
        if entry["status"] != "ok":
            return {"status": entry["status"], "message": entry.get("message", "")}
        env = entry["env"]
        file_len = len(env) / ENV_RATE
        start = max(0.0, float(media["start"] or 0))
        end = float(media["end"] or 0)
        if end <= start or end > file_len:
            end = file_len
        a, b = int(start * ENV_RATE), max(int(end * ENV_RATE), int(start * ENV_RATE) + 1)
        region = env[a:b]
        peaks = []
        n = len(region)
        for i in range(WAVE_BINS):
            seg = region[i * n // WAVE_BINS:max((i + 1) * n // WAVE_BINS, i * n // WAVE_BINS + 1)]
            peaks.append(max(seg) if seg else 0)
        return {"status": "ok", "start": start, "end": end, "peaks": peaks}

    def _worker(self):
        while True:
            _, _, key = self.jobs.get()
            with self.lock:
                entry = self.cache.get(key)
            if entry is None or entry["status"] != "pending" or entry.get("busy"):
                continue
            entry["busy"] = True
            try:
                try:
                    env = decode_audiotoolbox(key[0])
                except (OSError, ValueError):
                    env = decode_ffmpeg(key[0])
                entry["env"], entry["status"] = env, "ok"
            except (OSError, ValueError) as e:
                entry["status"], entry["message"] = "error", str(e)


# ---------------------------------------------------------------- web page

PAGE = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<title>Web Remote for QLab</title>
<style>
  :root {
    --bg:#1b1b1b; --panel:#252525; --row-a:#2c2c2c; --row-b:#272727; --line:#3a3a3a;
    --text:#e8e8e8; --dim:#8c8c8c; --header:#9a9a9a;
    --select:#2257d6; --green:#3cb44b; --red:#ff3b30; --yellow:#f5c518; --bar:#0a5c24;
    --raised:#2e2e2e; --head:#323232; --edge:#5a5a5a; --frame:#858585; --mark:#fff; --inside:#1f3468;
    --on:#3a3a3a; --on-text:#fff; --on-edge:#8a8a8a; --seek:#e8862a; --seek-bg:#5a3a10; --press:1.5;
    --go:linear-gradient(#1f3d24,#16301b); --stop:linear-gradient(#4a3a14,#382c0f); --stop-text:#fff;
    --panic:linear-gradient(#4a1c1a,#381513); --pulse-a:#4a1c1a; --pulse-b:#e0352b; --arrow-edge:#fff; --arrow:#fff;
    --wave-line:#3a3a3a; --wave-rest:#9a9a9a; --wave-played:#3cb44b; --wave-pos:#fff;
    --wait:#3cc3d6; --wait-bar:#0d5561; --load-bar:#75691a;
    color-scheme:dark;
  }
  :root.light {
    --bg:#ececf0; --panel:#fff; --row-a:#fff; --row-b:#f3f3f6; --line:#cfcfd6;
    --text:#1b1b1b; --dim:#6a6a70; --header:#55555c;
    --green:#1f8a34; --red:#d42318; --yellow:#a87900; --bar:#a9dfb4;
    --raised:#f7f7f9; --head:#e2e2e8; --edge:#9a9aa3; --frame:#85858f; --mark:#1b1b1b; --inside:#c9d8fb;
    --on:#d3d3db; --on-text:#1b1b1b; --on-edge:#77777f; --seek:#b85c00; --seek-bg:#ffe0bd; --press:.85;
    --go:linear-gradient(#2f9e47,#24833a); --stop:linear-gradient(#f7d25a,#eebd2c); --stop-text:#1b1b1b;
    --panic:linear-gradient(#dc3d33,#c42a21); --pulse-a:#dc3d33; --pulse-b:#6d0b06; --arrow-edge:#85858f; --arrow:#d0d0d9;
    --wave-line:#cfcfd6; --wave-rest:#8b8b94; --wave-played:#1f8a34; --wave-pos:#1b1b1b;
    --wait:#08798b; --wait-bar:#a9e2ea; --load-bar:#efdf8c;
    color-scheme:light;
  }
  /* a selected row is blue with white text in both modes, so it always uses the dark mode's colours */
  .row.selected { --green:#3cb44b; --red:#ff3b30; --yellow:#f5c518; --bar:#0a5c24; --mark:#fff; --dim:#c3cfee;
                  --wait:#3cc3d6; --wait-bar:#0d5561; --load-bar:#75691a; }
  * { box-sizing:border-box; }
  html,body { margin:0; background:var(--bg); color:var(--text);
              font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Helvetica Neue",Arial,sans-serif;
              -webkit-font-smoothing:antialiased; }
  html { -webkit-text-size-adjust:100%; text-size-adjust:100%; }
  /* extra room at the top/bottom so the iPad status bar / home indicator never cover anything */
  #app { width:100%; max-width:1000px; margin:0 auto;
         padding:calc(28px + env(safe-area-inset-top, 0px)) calc(16px + env(safe-area-inset-right, 0px))
                 calc(20px + env(safe-area-inset-bottom, 0px)) calc(16px + env(safe-area-inset-left, 0px)); }

  /* transport: GO / Preview / Pause-Resume / Panic / stacked Up-Down */
  .buttons { display:grid; grid-template-columns:200fr 130fr 145fr 145fr 86px; gap:10px; height:90px; }
  .btn { border-radius:10px; display:flex; align-items:center; justify-content:center;
         font-size:30px; font-weight:600; letter-spacing:.5px; cursor:pointer; user-select:none;
         -webkit-user-select:none; touch-action:manipulation; transition:filter .06s, transform .06s; }
  .btn:active, .btn.down { filter:brightness(var(--press)); transform:scale(.98); }
  #go      { background:var(--go); border:2px solid var(--green); color:#fff; }
  #pause   { background:var(--stop); border:2px solid var(--yellow); color:var(--stop-text); font-size:22px; }
  #pause.is-resume { background:var(--go); border-color:var(--green); color:#fff; }
  #panic   { background:var(--panic); border:2px solid #d9342b; color:#fff; font-size:22px; }
  #preview { background:linear-gradient(#1f3552,#16263d); border:2px solid #4a90e2; color:#fff; font-size:20px; }
  html.light #preview { background:linear-gradient(#3b82f6,#2563eb); border-color:#1d4ed8; }
  .nav-stack { display:grid; grid-template-rows:1fr 1fr; gap:8px; height:100%; }
  #prev, #next { background:var(--arrow); border:2px solid var(--arrow-edge); color:#1b1b1b; font-size:20px; border-radius:8px; }
  .small .buttons { grid-template-columns:145fr 105fr 115fr 110fr 54px; gap:6px; height:76px; }
  .small #go { font-size:22px; }
  .small #pause, .small #panic, .small #preview { font-size:14px; letter-spacing:0; }
  .small .nav-stack { gap:5px; }
  .small #prev, .small #next { font-size:16px; }

  /* info line: cue list - clock - total */
  .info { display:grid; grid-template-columns:1fr auto 1fr; align-items:center; gap:8px 12px;
          margin:12px 0 10px; padding:0 4px; font-size:14px; color:var(--header); }
  /* dropdowns for the workspace and the cue list; plain text while there is only one to choose */
  .menu-box { position:relative; min-width:0; }
  .menu-label { display:flex; align-items:center; gap:8px; color:var(--text); }
  .menu-name { flex:1; min-width:0; text-align:left; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; }
  .menu-arrow { display:none; flex:none; }
  svg.icon.menu-arrow { width:22px; height:22px; stroke-width:2.8; }
  .choice .menu-label { cursor:pointer; padding:6px 8px 6px 10px; border:1px solid var(--edge); border-radius:6px;
                        background:var(--raised); user-select:none; -webkit-user-select:none; }
  .choice .menu-arrow { display:block; }
  .open .menu-arrow { transform:rotate(180deg); }
  .menu { position:absolute; left:0; top:calc(100% + 4px); z-index:10; min-width:100%;
          max-width:calc(85vw / var(--zoom, 1)); max-height:400px; overflow-y:auto;
          border:1px solid var(--edge); border-radius:6px; background:var(--raised);
          box-shadow:0 6px 20px rgba(0,0,0,.45); }
  .menu div { padding:12px; color:var(--text); cursor:pointer; white-space:nowrap; overflow:hidden;
              text-overflow:ellipsis; user-select:none; -webkit-user-select:none; }
  .menu div + div { border-top:1px solid var(--line); }
  .menu div.current { background:var(--select); color:#fff; }
  .menu div.active::after { content:" \25B6\FE0E"; color:var(--green); }        /* something is running there */
  .menu div.current.active::after { color:#fff; }
  .menu-title { flex:none; color:var(--header); }
  .menu-box.empty .menu-label { visibility:hidden; }      /* nothing known yet: keep the space */
  .top-bar { position:relative; display:flex; align-items:center; justify-content:space-between; gap:8px; flex-wrap:wrap; margin-bottom:10px; }
  .top-controls { display:flex; align-items:center; gap:5px; flex:none; }
  .top-controls .tbtn { height:30px; min-width:34px; padding:0 9px; font-size:13px; border-radius:6px; }
  .top-controls #t-theme svg.icon { width:18px; height:18px; stroke-width:1.6; margin:0; }
  .top-controls #t-scale { min-width:40px; font-size:12px; text-align:center; color:var(--header); font-variant-numeric:tabular-nums; }
  #ws-menu { flex:1; min-width:180px; font-size:20px; font-weight:600; }      /* the page's heading */
  .net-bar { display:flex; align-items:center; gap:0; height:30px; font-size:13px; color:var(--header); background:var(--raised);
             border:1px solid var(--line); border-radius:6px; padding:0 10px; white-space:nowrap;
             font-variant-numeric:tabular-nums; }
  .net-host { user-select:text; -webkit-user-select:text; }
  .net-port { color:var(--text); font-weight:600; cursor:pointer; border-bottom:1px dashed var(--edge); padding:0 2px; }
  .net-port:hover { color:#fff; border-bottom-color:var(--select); }
  .net-port-edit { width:6ch; height:22px; border:1px solid var(--select); border-radius:3px; background:var(--bg);
                   color:var(--text); font:inherit; font-weight:600; padding:0 4px; outline:none;
                   font-variant-numeric:tabular-nums; }
  .net-note { color:var(--dim); margin-left:6px; font-size:12px; }
  .net-quit { margin-left:8px; height:22px; padding:0 8px; border-radius:4px; border:1px solid #d9342b;
              background:var(--panic); color:#fff; font:inherit; font-size:11px; font-weight:600; cursor:pointer; }
  .net-quit:active { filter:brightness(var(--press)); }
  #quit-ask { position:absolute; right:0; top:calc(100% + 6px); z-index:20; max-width:300px; padding:12px 14px;
              border:2px solid #d9342b; border-radius:8px; background:var(--raised); color:var(--text);
              font-size:14px; line-height:20px; box-shadow:0 6px 20px rgba(0,0,0,.45); }
  #quit-ask .buttons-row { display:flex; justify-content:flex-end; gap:8px; margin-top:10px; }
  #quit-yes { background:var(--panic); color:#fff; border-color:#d9342b; }
  #ws-menu .menu-title { font-weight:400; }
  #ws-menu .menu { font-size:16px; font-weight:400; }
  .small .menu-title { display:none; }
  #readonly { display:none; margin-bottom:10px; padding:8px 12px; border-radius:6px; text-align:center;
              background:var(--seek-bg); color:var(--on-text); border:1px solid var(--seek); font-size:14px; }
  .readonly #readonly { display:block; }
  .readonly .btn { opacity:.3; }
  #clock { text-align:center; font-size:20px; color:var(--text); font-variant-numeric:tabular-nums; min-width:110px; }
  #total { text-align:right; overflow:hidden; white-space:nowrap; text-overflow:ellipsis; font-variant-numeric:tabular-nums; }
  /* connection lost: the last known state stays visible, but grey and frozen, under a message */
  #list-box { position:relative; }
  .lost #list-box { min-height:190px; }
  .lost #list, .lost #notes-panel, .lost #wave-panel, .lost #levels-panel, .lost #video-panel, .lost #script-panel, .lost #network-panel { filter:grayscale(1); opacity:.3; }
  .lost .icon { animation-play-state:paused !important; }
  #lost { display:none; position:absolute; inset:0; z-index:5; align-items:center; justify-content:center; }
  .lost #lost { display:flex; }
  #lost > div { max-width:90%; overflow-wrap:anywhere; padding:18px 26px; border-radius:10px; text-align:center; background:#a3211a;
                border:2px solid #ff6b61; color:#fff; box-shadow:0 8px 30px rgba(0,0,0,.7); }
  .loading #lost > div { background:var(--raised); border-color:var(--edge); color:var(--text); }
  #lost-text { font-size:24px; font-weight:700; }
  #lost-sub { margin-top:6px; font-size:15px; line-height:21px; font-variant-numeric:tabular-nums; }
  #toast { position:fixed; left:50%; top:132px; transform:translateX(-50%); z-index:20; width:max-content; max-width:88%; padding:12px 20px;
           border-radius:8px; background:#e8862a; color:#1b1b1b; font-size:18px; font-weight:700;
           text-align:center; box-shadow:0 6px 20px rgba(0,0,0,.6); pointer-events:none; }
  .loading #lost-sub { display:none; }

  /* cue list, styled after QLab's main list */
  /* Each row is its own grid (as in v6 - selecting by tap works on the iPad).
     The duration column is sized in "ch" (width of one digit of the current font), so it always
     fits "00:00.00  -00:00.00" whatever the page size or the iPad's minimum font size (dots,
     colons and spaces are narrower than 1ch); the name column gives way, never the times.
     .hours: a cue of 100 minutes or more. .narrow: running cues show the remaining time only. */
  .list { border:1px solid var(--line); border-radius:6px; overflow:hidden; background:var(--row-b);
          position:relative; --dur:calc(16ch + 20px); --w:0px; }
  .list.hours { --dur:calc(18ch + 20px); }
  .list.narrow { --dur:calc(8ch + 20px); }
  .list.narrow.hours { --dur:calc(9ch + 20px); }
  /* .wide: room for the columns with the pre-wait and post-wait */
  .list.wide { --w:calc(8ch + 24px); }
  .w-col { display:none !important; }
  .list.wide .w-col { display:flex !important; }
  .list.wide .cols { grid-template-columns:14px 26px 26px calc(4ch + 26px) minmax(0,1fr) var(--w) var(--dur) var(--w) 38px; }
  .list.long { max-height:min(380px, 46vh); overflow-y:auto; }      /* header + ~14 rows (or 46vh), then scroll */
  .list.expanded { max-height:none; overflow-y:visible; }
  .info-right { display:flex; align-items:center; justify-content:flex-end; gap:8px; min-width:0; }
  .list-exp { height:24px; padding:0 8px; border-radius:5px; border:1px solid var(--line); background:var(--raised);
              color:var(--header); font:inherit; font-size:12px; cursor:pointer; white-space:nowrap; }
  .list-exp.on { background:var(--on); color:var(--on-text); border-color:var(--on-edge); }
  .cols { display:grid; align-items:center;
          grid-template-columns:14px 26px 26px calc(4ch + 26px) minmax(0,1fr) var(--dur) 38px; }
  .head { position:sticky; top:0; z-index:2; height:25px; background:var(--head); border-bottom:1px solid var(--line); color:var(--header);
          font-size:14px; }   /* same font size as the rows, so the ch-based columns line up */
  .head > div { font-size:13px; padding:0 6px; border-left:1px solid var(--line); height:100%; display:flex; align-items:center; }
  .head > div:nth-child(-n+3) { border-left:none; }
  .head .c-num { justify-content:center; }
  .head .c-dur { justify-content:flex-end; }
  .row { scroll-margin:50px 0 24px; height:24px; font-size:14px; position:relative; cursor:pointer; user-select:none;
         -webkit-user-select:none; touch-action:manipulation; }
  .row { background:var(--row-b); }
  .row.odd { background:var(--row-a); }
  .row.selected { background:var(--select) !important; color:#fff; }
  .row.disarmed { color:var(--dim); }
  .row > div { overflow:hidden; white-space:nowrap; }
  .c-mark { height:100%; position:relative; }
  .row.playhead .c-mark::before { content:""; position:absolute; left:0; top:3px; bottom:3px;
           border-left:9px solid var(--mark); border-top:9px solid transparent; border-bottom:9px solid transparent; }
  .c-status, .c-type { display:flex; align-items:center; justify-content:center; }
  .c-num { text-align:center; text-overflow:ellipsis; font-variant-numeric:tabular-nums; padding:0 4px; }
  .c-name, .head > .c-name { padding:0 calc(8px + 4px * var(--i, 0)) 0 36px;
           text-overflow:ellipsis; }   /* left: room for the fold arrow, right: for the group frames */
  .c-dur { position:relative; height:20px; margin-right:6px; display:flex; align-items:center;
           justify-content:flex-end; padding-right:8px; font-size:13px; font-variant-numeric:tabular-nums;
           border:1px solid transparent; border-radius:3px; }
  .c-dur .bar { position:absolute; left:0; top:0; bottom:0; width:0; background:var(--bar); }
  .c-dur span { position:relative; white-space:pre; }
  .row.running .c-dur:not(.w-col) { border-color:var(--green); }
  .row.paused  .c-dur:not(.w-col) { border-color:var(--yellow); }
  .c-dur.wait { border-color:var(--wait) !important; }
  .row.waiting .c-dur:not(.wait) { border-color:transparent !important; }       /* its own time is not running */
  .c-dur.wait .bar { background:var(--wait-bar); }
  .c-dur.loaded { border-color:var(--yellow); }            /* not started, but loaded at a time */
  .c-dur.loaded .bar { background:var(--load-bar); }
  .c-auto { position:relative; height:100%; display:flex; align-items:center; justify-content:center; }
  .head .c-auto { padding:0; }
  .c-auto svg { position:relative; }
  .c-auto .bar { position:absolute; left:0; top:3px; bottom:3px; width:0; background:var(--wait-bar); border-radius:3px; }
  /* Cue Cart grid */
  #list.is-cart .cols.head { display:none; }
  #list.is-cart #rows { display:grid; grid-template-columns:repeat(var(--cart-cols, 4), minmax(0, 1fr));
                         grid-template-rows:repeat(var(--cart-rows, 2), minmax(92px, auto));
                         gap:8px; padding:8px; box-sizing:border-box; }
  .cart-tile { position:relative; display:flex; flex-direction:column; justify-content:space-between;
               min-height:88px; padding:8px 10px; border-radius:8px; background:var(--row-b);
               border:2px solid transparent; box-sizing:border-box; cursor:pointer; user-select:none;
               overflow:hidden; transition:border-color 80ms, filter 80ms; }
  .cart-tile:hover { filter:brightness(1.06); }
  .cart-tile.selected { border-color:var(--select); }
  .cart-tile.running { border-color:var(--green); }
  .cart-tile.paused { border-color:var(--yellow); }
  .cart-tile.panicking { border-color:var(--red, #e5534b); }
  .cart-tile.disarmed { opacity:0.5; }
  .cart-tile .ct-bar { position:absolute; left:0; top:0; bottom:0; width:0; background:var(--bar); pointer-events:none; }
  .cart-tile .ct-top { position:relative; display:flex; align-items:center; justify-content:space-between; gap:6px; font-size:12px; }
  .cart-tile .ct-meta { display:flex; align-items:center; gap:5px; min-width:0; }
  .cart-tile .ct-num { font-variant-numeric:tabular-nums; opacity:0.85; font-weight:600; }
  .cart-tile .ct-name { position:relative; font-size:14px; font-weight:500; line-height:1.25; margin:4px 0;
                        display:-webkit-box; -webkit-line-clamp:2; -webkit-box-orient:vertical; overflow:hidden; word-break:break-word; }
  .cart-tile .ct-foot { position:relative; display:flex; align-items:center; justify-content:space-between; gap:6px;
                        font-size:12px; font-variant-numeric:tabular-nums; opacity:0.9; }
  .cart-tile .ct-go { display:inline-flex; align-items:center; justify-content:center; width:24px; height:24px;
                      border-radius:4px; border:1px solid rgba(255,255,255,0.18); background:rgba(0,0,0,0.22);
                      color:inherit; cursor:pointer; padding:0; flex-shrink:0; }
  .cart-tile .ct-go:hover { background:var(--green); border-color:var(--green); color:#fff; }
  .inline-edit { width:100%; height:19px; box-sizing:border-box; border:1px solid var(--select); border-radius:3px;
                 background:var(--bg); color:var(--text); font:inherit; padding:0 4px; outline:none; }
  .c-num .inline-edit { text-align:center; }
  .c-dur .inline-edit { text-align:right; font-variant-numeric:tabular-nums; }
  /* Groups: plain nested blocks around the rows, nothing is indented. The frame is drawn on top of
     the name column only and takes no space; each level (--i) is a little smaller than the one
     around it. The offsets repeat the widths in .cols, so the font size must be that of the rows. */
  #rows { font-size:14px; }
  .group { position:relative; --i:0; }
  .group .group { --i:1; }
  .group .group .group { --i:2; }
  .group .group .group .group { --i:3; }
  .group::after { content:""; position:absolute; top:1px; bottom:calc(1px + 3px * var(--i));
                  left:calc(93px + 4ch + 4px * var(--i)); right:calc(var(--dur) + 2 * var(--w) + 41px + 4px * var(--i));
                  border:1px solid var(--frame); border-radius:5px; pointer-events:none; }
  /* fold arrow: sits left of the name, the area to tap is much wider */
  .c-fold { position:absolute; top:0; bottom:0; left:calc(70px + 4ch); width:66px; padding-left:36px;
            display:flex; align-items:center; }
  .c-fold svg { transform:rotate(90deg); }
  .c-fold.folded svg { transform:none; }
  .list.narrow .c-name { padding-left:24px; }
  .list.narrow .c-fold { padding-left:26px; width:52px; }
  /* folded group that hides the playhead / the selected cue */
  .row.playhead-inside .c-mark::before { content:""; position:absolute; left:1px; top:10px; width:9px; height:9px;
           border:2px solid var(--mark); border-radius:50%; }
  .row.selected-inside { background:var(--inside); }
  .c-flag { position:absolute; left:12px; top:0; bottom:0; display:flex; align-items:center; color:var(--seek); pointer-events:none; }
  .c-flag svg.icon { width:12px; height:12px; }
  svg.icon { width:18px; height:18px; stroke:currentColor; fill:none; stroke-width:1.6;
             stroke-linecap:round; stroke-linejoin:round; }
  .st-run   { color:var(--green); }
  .st-pause { color:var(--yellow); }
  .st-broken{ color:var(--red); }
  .st-panic { color:var(--red); }
  .st-wait  { color:var(--wait); }
  .st-panic svg { animation:spin 1s linear infinite; }
  .row.panicking .c-dur:not(.w-col) { border-color:var(--red); }
  #panic.active { animation:panic .6s ease-in-out infinite alternate; }
  @keyframes spin { to { transform:rotate(360deg); } }
  @keyframes panic { from { background:var(--pulse-a); } to { background:var(--pulse-b); } }
  .empty { padding:14px; text-align:center; color:var(--dim); font-size:14px; }

  /* notes of the selected cue */
  .notes { margin-top:12px; border:1px solid var(--line); border-radius:6px; background:var(--panel); }
  .notes .title, .wave .title { height:26px; padding:0 10px; display:flex; align-items:center; font-size:12px;
                  color:var(--header); border-bottom:1px solid var(--line); background:var(--raised);
                  text-transform:uppercase; letter-spacing:.6px; }
  #notes { padding:8px 10px; min-height:44px; max-height:148px; overflow-y:auto; font-size:14px;   /* ~6 lines, then scroll */
           line-height:22px; white-space:pre-wrap; overflow-wrap:anywhere; cursor:text; }
  .notes-edit { width:100%; min-height:60px; max-height:148px; box-sizing:border-box; border:1px solid var(--select); border-radius:4px;
                background:var(--bg); color:var(--text); font:inherit; font-size:14px; line-height:22px;
                padding:6px 8px; outline:none; resize:vertical; }

  /* waveform of the selected cue */
  .wave { margin-top:12px; border:1px solid var(--line); border-radius:6px; background:var(--panel); }
  /* audio levels & video geometry inspector (always visible when applicable) */
  .insp { margin-top:12px; border:1px solid var(--line); border-radius:6px; background:var(--panel); }
  .insp .title { height:26px; padding:0 10px; display:flex; align-items:center; justify-content:space-between; font-size:12px;
                 color:var(--header); border-bottom:1px solid var(--line); background:var(--raised);
                 text-transform:uppercase; letter-spacing:.6px; }
  .show-badge { color:var(--yellow); font-weight:600; font-size:11px; }
  .lvl-tools { display:flex; align-items:center; gap:8px; }
  .lvl-add { height:20px; border:1px solid var(--line); border-radius:4px; background:var(--bg); color:var(--text);
             font:inherit; font-size:11px; text-transform:none; letter-spacing:0; padding:0 4px; cursor:pointer; }
  .lvl-rm { border:none; background:none; color:var(--dim); font:inherit; font-size:13px; line-height:1; padding:0 2px;
            cursor:pointer; margin-left:4px; }
  .lvl-rm:hover { color:var(--text); }
  .levels-grid { padding:6px 8px; display:flex; flex-wrap:wrap; gap:6px 8px; }
  .lvl-item { display:flex; flex-direction:column; align-items:center; gap:2px; min-width:68px; padding:4px 6px;
              border:1px solid var(--line); border-radius:6px; background:var(--bg); }
  .lvl-head { display:flex; justify-content:center; align-items:center; font-size:11px; line-height:1.2; color:var(--header); white-space:nowrap; }
  .lvl-val { font-size:11px; line-height:1.2; color:var(--text); font-variant-numeric:tabular-nums; white-space:nowrap; }
  .lvl-item input[type=range] { -webkit-appearance:none; appearance:none; background:transparent;
                               writing-mode:vertical-lr; direction:rtl; width:28px; height:86px; margin:2px 0; cursor:pointer; }
  .lvl-item input[type=range]::-webkit-slider-runnable-track { width:6px; background:var(--line); border-radius:3px; }
  .lvl-item input[type=range]::-webkit-slider-thumb { -webkit-appearance:none; appearance:none; width:22px; height:14px;
                                                      border-radius:3px; background:var(--select); border:1px solid rgba(255,255,255,.35);
                                                      margin-left:-8px; }
  .lvl-item input[type=range]::-moz-range-track { width:6px; background:var(--line); border-radius:3px; }
  .lvl-item input[type=range]::-moz-range-thumb { width:22px; height:14px; border-radius:3px; background:var(--select);
                                                  border:1px solid rgba(255,255,255,.35); }
  .lvl-meta { padding:6px 10px 8px; border-top:1px solid var(--line); display:flex; flex-wrap:wrap; gap:8px 14px; align-items:center; }
  .meta-field { display:flex; align-items:center; gap:6px; font-size:12px; color:var(--header); }
  .meta-num { width:64px; height:24px; border:1px solid var(--line); border-radius:4px; background:var(--bg);
              color:var(--text); font:inherit; font-size:12px; padding:0 6px; font-variant-numeric:tabular-nums; }
  .meta-chk { display:flex; align-items:center; gap:5px; font-size:12px; color:var(--text); cursor:pointer; user-select:none; }
  .meta-chk input { accent-color:var(--select); cursor:pointer; }
  .meta-num:disabled, .meta-chk input:disabled { opacity:.5; cursor:not-allowed; }
  .vid-row input[type=range] { width:100%; accent-color:var(--select); cursor:pointer; }
  .lvl-item input:disabled, .vid-row input:disabled, .vid-reset:disabled { opacity:.5; cursor:not-allowed; }
  .vid-grid { padding:6px 8px; display:flex; flex-wrap:wrap; gap:6px 8px; align-items:stretch; }
  .vid-group { display:flex; flex-direction:column; gap:5px; padding:6px 8px; border:1px solid var(--line);
               border-radius:6px; background:var(--bg); }
  .vid-group-title { font-size:10px; font-weight:600; text-transform:uppercase; letter-spacing:.5px; color:var(--dim);
                     display:flex; justify-content:space-between; align-items:center; gap:8px; }
  .vid-lock { border:1px solid var(--line); border-radius:4px; background:var(--raised); color:var(--dim);
              font:inherit; font-size:10px; text-transform:none; letter-spacing:0; padding:1px 6px; cursor:pointer; }
  .vid-lock.on { background:var(--select); border-color:var(--select); color:#fff; }
  .vid-group-row { display:flex; flex-wrap:wrap; gap:6px 8px; align-items:flex-end; }
  .vid-row { display:flex; flex-direction:column; gap:2px; }
  .vid-head { display:flex; justify-content:space-between; gap:6px; font-size:11px; color:var(--header); font-variant-numeric:tabular-nums; white-space:nowrap; }
  .vid-head span:last-child { color:var(--text); }
  .vid-ctl { display:flex; gap:4px; align-items:center; }
  .vid-op-rng { width:92px; accent-color:var(--select); cursor:pointer; }
  .vid-num { width:64px; min-width:0; height:24px; border:1px solid var(--line); border-radius:4px; background:var(--bg);
             color:var(--text); font:inherit; font-size:12px; padding:0 5px; font-variant-numeric:tabular-nums; }
  .vid-crop { display:flex; gap:4px; align-items:center; }
  .vid-crop .vid-num { width:54px; }
  .vid-reset { flex:none; width:24px; height:24px; padding:0; border:1px solid var(--line); border-radius:4px; background:var(--raised);
               color:var(--text); font:inherit; font-size:13px; line-height:1; cursor:pointer; display:flex;
               align-items:center; justify-content:center; }
  .vid-reset:active { filter:brightness(var(--press)); }
  .insp-body { padding:8px 10px; display:flex; flex-direction:column; gap:8px; }
  .script-edit { width:100%; min-height:90px; max-height:180px; box-sizing:border-box; border:1px solid var(--line); border-radius:4px;
                 background:var(--bg); color:var(--text); font:13px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;
                 padding:6px 8px; outline:none; resize:vertical; }
  .script-edit:focus, .net-inp:focus { border-color:var(--select); }
  .net-grid { padding:8px 10px; display:grid; grid-template-columns:100px minmax(0,1fr); gap:8px 12px; align-items:center; }
  .net-inp { width:100%; height:28px; border:1px solid var(--line); border-radius:4px; background:var(--bg);
             color:var(--text); font:inherit; font-size:13px; padding:0 8px; }
  .script-edit:disabled, .net-inp:disabled { opacity:.5; cursor:not-allowed; }
  .wave .title { justify-content:space-between; gap:12px; }
  .wave .title > span:last-child { flex:none; }          /* the name gives way, never the time */
  #wave-name { min-width:0; overflow:hidden; white-space:pre; text-overflow:ellipsis; text-transform:none;
               letter-spacing:0; font-size:13px; color:var(--text); }
  #wave-time { white-space:pre; font-variant-numeric:tabular-nums; text-transform:none; letter-spacing:0;
               font-size:13px; color:var(--text); }
  #wave-box { position:relative; height:130px; }
  #wave-canvas { position:absolute; inset:0; width:100%; height:100%; }
  .hidden { display:none !important; }

  /* bottom bar: show/hide panels, page size */
  #selected-panel { position:relative; margin-top:12px; min-height:110px; height:24vh; max-height:420px;
                    display:flex; align-items:center; justify-content:center; padding:12px 18px;
                    background:var(--panel); border:2px solid var(--edge); border-radius:10px;
                    overflow:hidden; user-select:none; -webkit-user-select:none; }
  #selected-panel.is-fs { position:fixed; inset:0; z-index:100; width:100vw; height:100vh; max-height:none;
                          margin:0; border:none; border-radius:0; padding:24px 36px; }
  #selected-panel:fullscreen { width:100vw; height:100vh; max-height:none; margin:0; border:none; border-radius:0; padding:24px 36px; }
  #selected-text { display:inline-block; white-space:nowrap; line-height:1; font-weight:700; letter-spacing:-0.01em;
                   color:var(--text); text-align:center; font-variant-numeric:tabular-nums; max-width:100%; }
  #selected-text .sel-num { margin-right:0.35em; opacity:0.9; }
  #selected-fs { position:absolute; right:10px; bottom:10px; z-index:2; height:32px; width:36px; min-width:36px;
                 padding:0; border-radius:6px; border:1px solid rgba(255,255,255,.32);
                 background:rgba(0,0,0,.38); color:#fff; display:flex; align-items:center; justify-content:center;
                 cursor:pointer; touch-action:manipulation; }
  #selected-fs:hover { background:rgba(0,0,0,.58); }
  #selected-fs:active { filter:brightness(1.2); }
  #selected-fs svg.icon { width:18px; height:18px; stroke-width:2; }
  .toolbar { position:relative; margin:0 0 10px; display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
  .toolbar .spacer { flex:1; }
  .tbtn { height:40px; min-width:52px; padding:0 14px; border-radius:8px; border:1px solid var(--line);
          background:var(--raised); color:var(--header); font-size:15px; display:flex; align-items:center;
          justify-content:center; cursor:pointer; user-select:none; -webkit-user-select:none;
          touch-action:manipulation; }
  .tbtn.on { background:var(--on); color:var(--on-text); border-color:var(--on-edge); }
  .tbtn:active { filter:brightness(var(--press)); }
  .tbtn.seek.on { background:var(--seek-bg); color:var(--on-text); border-color:var(--seek); }
  .wave.seek-on { border-color:var(--seek); box-shadow:0 0 0 1px var(--seek); }
  .wave.seek-on #wave-canvas { cursor:crosshair; }
  #seek-badge { display:none; color:var(--seek); font-weight:600; }
  .wave.seek-on #seek-badge { display:inline; }
  /* login, only with --web-passcode: covers the whole page. Near the top, so the iPad's keyboard does not hide it */
  #login { position:fixed; inset:0; z-index:50; display:flex; justify-content:center; align-items:flex-start;
           padding:16vh 20px 20px; background:var(--bg); }
  #login form { width:100%; max-width:340px; display:flex; flex-direction:column; gap:14px; }
  #login label { font-size:20px; font-weight:600; text-align:center; }
  #login input { height:48px; padding:0 14px; border-radius:8px; border:1px solid var(--edge); background:var(--panel);
                 color:var(--text); font:inherit; font-size:18px; user-select:text; -webkit-user-select:text; }
  #login button { height:48px; border-radius:8px; border:2px solid var(--green); background:var(--go); color:#fff;
                  font:inherit; font-size:18px; font-weight:600; cursor:pointer; }
  #login-msg { min-height:22px; font-size:15px; line-height:22px; text-align:center; color:var(--red); }
  #wave-msg { position:absolute; inset:0; display:flex; align-items:center; justify-content:center;
              padding:0 16px; text-align:center; overflow-wrap:anywhere;
              color:var(--header); font-size:18px; pointer-events:none; }
</style></head>
<body><div id="app">
<div class="top-bar">
  <div id="ws-menu" class="menu-box"><div class="menu-label"><span class="menu-title">Workspace:</span><span class="menu-name"></span><svg class="icon menu-arrow" viewBox="0 0 24 24"><path d="M5 9l7 7 7-7"/></svg></div><div class="menu hidden"></div></div>
  <div class="top-controls">
    <div class="tbtn" id="t-theme"></div>
    <div class="tbtn" id="t-smaller" title="Smaller text">A&minus;</div>
    <div id="t-scale">100%</div>
    <div class="tbtn" id="t-bigger" title="Larger text">A+</div>
  </div>
  <div id="net-bar" class="net-bar hidden"><span id="net-host" class="net-host"></span>:<span id="net-port" class="net-port" title="Click to edit port"></span><span id="net-note" class="net-note hidden"></span><button type="button" class="net-quit" id="net-quit" title="Quit Web Remote">Quit</button></div>
  <div id="quit-ask" class="hidden"><b>Quit Web Remote?</b><br>This will stop the server and disconnect all browsers.
    <div class="buttons-row"><div class="tbtn" id="quit-no">Cancel</div><div class="tbtn" id="quit-yes">Quit</div></div></div>
</div>
  <div class="toolbar">
    <div class="tbtn" id="t-all">All</div>
    <div class="tbtn" id="t-transport">Transport</div>
    <div class="tbtn" id="t-cuelist">Cuelist</div>
    <div class="tbtn" id="t-notes">Notes</div>
    <div class="tbtn" id="t-wave">Waveform</div>
    <div class="tbtn" id="t-levels">Levels</div>
    <div class="tbtn" id="t-video">Video</div>
    <div class="tbtn" id="t-script">Script</div>
    <div class="tbtn" id="t-network">Network</div>
    <div class="tbtn" id="t-selected">Up Next</div>
    <div class="spacer"></div>
    <div class="tbtn seek" id="t-seek">Seek</div>
  </div>
  <div class="buttons">
    <div class="btn" id="go">GO</div>
    <div class="btn" id="preview">PREVIEW</div>
    <div class="btn" id="pause">PAUSE</div>
    <div class="btn" id="panic">PANIC</div>
    <div class="nav-stack">
      <div class="btn" id="prev" title="Previous cue (Up Arrow)">&#9650;</div>
      <div class="btn" id="next" title="Next cue (Down Arrow)">&#9660;</div>
    </div>
  </div>
  <div id="toast" class="hidden"></div>
  <div class="info"><div id="list-menu" class="menu-box"><div class="menu-label"><span class="menu-title">Cue List:</span><span class="menu-name"></span><svg class="icon menu-arrow" viewBox="0 0 24 24"><path d="M5 9l7 7 7-7"/></svg></div><div class="menu hidden"></div></div><div id="clock"></div><div class="info-right"><div id="total"></div><button type="button" class="list-exp" id="t-expand" title="Expand full cue list">Expand Cuelist</button></div></div>
  <div id="readonly">View only: QLab does not allow this remote to control the show. Start it with another passcode.</div>
  <div id="list-box">
  <div class="list" id="list">
    <div class="cols head"><div></div><div></div><div></div>
      <div class="c-num">Number</div><div class="c-name">Name</div><div class="c-dur w-col">Pre-wait</div><div class="c-dur">Duration</div><div class="c-dur w-col">Post-wait</div><div class="c-auto" title="Continue mode"><svg class="icon" viewBox="0 0 24 24"><circle cx="12" cy="6.5" r="4.5"/><path d="M12 6.5V22M6 16l6 6 6-6"/></svg></div></div>
    <div id="rows"></div>
  </div>
  <div id="lost"><div><div id="lost-text"></div><div id="lost-sub"></div></div></div>
  </div>
  <div class="notes" id="notes-panel"><div class="title">Notes</div><div id="notes"></div></div>
  <div class="wave" id="wave-panel">
    <div class="title"><span id="wave-name">Waveform</span><span><span id="seek-badge">SEEK&nbsp;&nbsp;</span><span id="wave-time"></span></span></div>
    <div id="wave-box"><canvas id="wave-canvas"></canvas><div id="wave-msg"></div></div>
  </div>
  <div class="insp hidden" id="levels-panel">
    <div class="title"><span>Audio Levels</span><span class="lvl-tools"><span class="show-badge hidden" id="levels-lock">SHOW MODE</span><select class="lvl-add" id="lvl-add" title="Show more channels"></select></span></div>
    <div class="levels-grid" id="levels-grid"></div>
    <div class="lvl-meta hidden" id="levels-meta"></div>
  </div>
  <div class="insp hidden" id="video-panel">
    <div class="title"><span>Video</span><span class="show-badge hidden" id="video-lock">SHOW MODE</span></div>
    <div class="vid-grid" id="video-grid"></div>
    <div class="lvl-meta hidden" id="video-meta"></div>
  </div>
  <div class="insp hidden" id="script-panel">
    <div class="title"><span>Script</span><span class="lvl-tools"><span class="show-badge hidden" id="script-lock">SHOW MODE</span><button type="button" class="lvl-add" id="script-compile">Save &amp; Compile</button></span></div>
    <div class="insp-body"><textarea class="script-edit" id="script-src" spellcheck="false" autocapitalize="off" autocorrect="off"></textarea></div>
  </div>
  <div class="insp hidden" id="network-panel">
    <div class="title"><span>Network</span><span class="show-badge hidden" id="network-lock">SHOW MODE</span></div>
    <div class="net-grid">
      <div class="vid-row"><div class="vid-head"><span>Patch</span></div><input type="number" class="net-inp" id="net-patch" min="1" max="64" step="1"></div>
      <div class="vid-row"><div class="vid-head"><span>Custom Message</span></div><input type="text" class="net-inp" id="net-msg" spellcheck="false" autocapitalize="off" autocorrect="off"></div>
    </div>
  </div>
  <div id="selected-panel" class="hidden" aria-live="polite">
    <div id="selected-text">&mdash;</div>
    <button type="button" id="selected-fs" title="Toggle fullscreen" aria-label="Toggle fullscreen">
      <svg class="icon" viewBox="0 0 24 24"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>
    </button>
  </div>
</div>
<div id="login" class="hidden"><form id="login-form">
  <label for="login-code">Web Remote for QLab</label>
  <input id="login-code" type="password" autocomplete="current-password" autocapitalize="off" autocorrect="off" spellcheck="false" placeholder="Passcode">
  <button type="submit">Log in</button>
  <div id="login-msg" role="alert"></div>
</form></div>
<script>
const SVG = {
  run:   '<svg class="icon" viewBox="0 0 24 24" style="fill:currentColor;stroke:none"><path d="M6 4l14 8-14 8z"/></svg>',
  pause: '<svg class="icon" viewBox="0 0 24 24" style="fill:currentColor;stroke:none"><rect x="6" y="5" width="4" height="14"/><rect x="14" y="5" width="4" height="14"/></svg>',
  wait:  '<svg class="icon" viewBox="0 0 24 24"><path d="M7 3h10M7 21h10M8 3c0 5 8 6 8 9s-8 4-8 9M16 3c0 5-8 6-8 9s8 4 8 9"/></svg>',
  panic: '<svg class="icon" viewBox="0 0 24 24" style="stroke-width:2.6"><circle cx="12" cy="12" r="8.5" opacity=".3"/><path d="M12 3.5a8.5 8.5 0 0 1 8.5 8.5"/></svg>',
  fold:  '<svg class="icon" viewBox="0 0 24 24" style="stroke-width:2.4"><path d="M9 5l7 7-7 7"/></svg>',
  broken:'<svg class="icon" viewBox="0 0 24 24" style="stroke-width:1.8"><path d="M5 5l14 14M19 5L5 19"/></svg>',
  flag:  '<svg class="icon" viewBox="0 0 24 24"><path d="M5 21V4h11l-2 4.5L16 13H5" fill="currentColor" stroke="currentColor" stroke-width="1.6" stroke-linejoin="round"/></svg>',
};
// QLab's continueMode (0 = none). Own icons: an arrow, and an arrow starting from a bar (= the cue's end)
const AUTO = {
  1: {title:"Auto-continue", svg:'<svg class="icon" viewBox="0 0 24 24"><path d="M12 2v20M6 16l6 6 6-6"/></svg>'},
  2: {title:"Auto-follow",   svg:'<svg class="icon" viewBox="0 0 24 24"><path d="M5 3h14M12 3v19M6 16l6 6 6-6"/></svg>'},
};
// One icon per cue type. These are our own drawings, on purpose not copies of QLab's icons.
// Keys: QLab's type name in lower case, letters only ("MIDI File" -> "midifile").
const TYPES = {
  group:   '<path d="M3 6.5h6l2 2.5h10v10H3z"/>',                                            // folder
  audio:   '<path d="M4 9h4l5-4v14l-5-4H4z"/><path d="M16.5 8.5a5 5 0 0 1 0 7"/><path d="M19 6a8.5 8.5 0 0 1 0 12"/>',
  mic:     '<rect x="9" y="2.5" width="6" height="11" rx="3"/><path d="M5.5 11a6.5 6.5 0 0 0 13 0M12 17.5v4"/>',
  video:   '<rect x="3" y="4" width="18" height="16" rx="1"/><path d="M7 4v16M17 4v16M3 8h4M3 12h4M3 16h4M17 8h4M17 12h4M17 16h4"/>',
  camera:  '<circle cx="12" cy="9.5" r="7"/><circle cx="12" cy="9.5" r="2.6"/><path d="M12 16.5v4M7 21h10"/>',   // webcam
  text:    '<path d="M5 7V4h14v3M12 4v16M9 20h6"/>',
  light:   '<path d="M8.5 3h7l2.5 8H6zM12 15v5.5M7.5 14.5L5 19.5M16.5 14.5l2.5 5"/>',        // spotlight
  fade:    '<path d="M3 5c10 0 8 14 18 14"/>',                                        // level going down
  network: '<circle cx="12" cy="5" r="2.5"/><circle cx="5" cy="19" r="2.5"/><circle cx="19" cy="19" r="2.5"/><path d="M12 7.5V12M5 16.5V12h14v4.5"/>',
  midi:    '<rect x="3" y="5" width="18" height="14" rx="1"/><path d="M9 13v6M15 13v6"/><path d="M9 5v8M15 5v8" stroke-width="3.6" stroke-linecap="butt"/>',   // piano keys
  midifile:'<path d="M5 2.5h9l5 5v14H5zM14 2.5v5h5"/><circle cx="10.2" cy="16.5" r="1.8"/><path d="M12 16.5V10.5l3 1.2"/>',
  timecode:'<rect x="2" y="6" width="20" height="12" rx="2"/><path d="M6 10v4M9 10v4M15 10v4M18 10v4M12 10.5v.01M12 13.5v.01"/>',  // digits
  start:   '<path d="M7 4.5l12 7.5-12 7.5z"/>',
  stop:    '<rect x="5" y="5" width="14" height="14" rx="1"/>',
  pause:   '<rect x="5.5" y="4.5" width="4.5" height="15" rx="1"/><rect x="14" y="4.5" width="4.5" height="15" rx="1"/>',
  load:    '<path d="M12 3v11M7.5 10l4.5 4.5 4.5-4.5M4 15.5V20h16v-4.5"/>',                  // into a tray
  reset:   '<path d="M4.5 4v5.5H10M4.8 9.3A8 8 0 1 1 4 13.5"/>',
  devamp:  '<path d="M13.5 18.2a7 7 0 1 1 0-12.4M10 12h11.5M17.5 8l4 4-4 4"/>',              // out of the loop
  goto:    '<path d="M3 18C3 6 16 5 19.5 14M20.5 7.5l-1 6.7-6.2-2.4"/>',                     // jump
  target:  '<circle cx="12" cy="12" r="6.5"/><path d="M12 2v6M12 16v6M2 12h6M16 12h6"/>',    // crosshair
  arm:     '<rect x="2" y="6.5" width="20" height="11" rx="5.5"/><circle cx="16.5" cy="12" r="2.6" fill="currentColor"/>',   // switch on
  disarm:  '<rect x="2" y="6.5" width="20" height="11" rx="5.5"/><circle cx="7.5" cy="12" r="2.6"/>',                        // switch off
  wait:    '<circle cx="12" cy="12" r="9"/><path d="M12 6.5V12l3.8 2.3"/>',
  memo:    '<path d="M4 3.5h16v11l-6 6H4zM20 14.5h-6v6M8 8h8M8 12h5"/>',                     // sticky note
  script:  '<path d="M7.5 7L2.5 12l5 5M16.5 7l5 5-5 5M13.8 5l-3.6 14"/>',
};
function typeIcon(type) {
  const body = TYPES[String(type).toLowerCase().replace(/[^a-z]/g, "")] || '<circle cx="12" cy="12" r="6"/>';
  return '<svg class="icon" viewBox="0 0 24 24">' + body + '</svg>';
}
const COLORS = {
  red:"#e03c32", orange:"#f0931c", yellow:"#f5d328", green:"#2cc42c", cyan:"#28d0d0",
  blue:"#3568e8", purple:"#9b32c4", magenta:"#cc2c88",
  crimson:"#9a1822", peach:"#f07448", olive:"#808000", forest:"#1f6a28",
  skyblue:"#7cb8e8", midnight:"#18287a", indigo:"#4e4290", lavender:"#cc88dc",
  plum:"#4a104a", berry:"#6e1446", hotpink:"#f52278", gray:"#84848c", grey:"#84848c",
};
function cueColor(name) { return COLORS[String(name || "").toLowerCase().replace(/[^a-z]/g, "")]; }

function two(v) { return String(v).padStart(2, "0"); }
// QLab style: mm:ss.cc
function fmt(s) {
  if (typeof s !== "number" || isNaN(s)) return "";
  const neg = s < 0; s = Math.abs(s);
  const m = Math.floor(s / 60), r = s - m * 60;
  return (neg ? "-" : "") + two(m) + ":" + (r < 10 ? "0" : "") + r.toFixed(2);
}
function fmtTotal(s) {
  return Math.floor(s / 3600) + ":" + two(Math.floor((s % 3600) / 60)) + ":" + two(Math.floor(s % 60));
}
function parseTime(s) {
  const parts = s.trim().split(":");
  if (!parts[0] && parts.length === 1) return null;
  if (parts.length > 3 || parts.some(p => p === "" || isNaN(Number(p)))) return null;
  const nums = parts.map(Number);
  const val = nums.length === 1 ? nums[0] : nums.length === 2 ? nums[0] * 60 + nums[1] : nums[0] * 3600 + nums[1] * 60 + nums[2];
  return Number.isFinite(val) && val >= 0 ? val : null;
}
// ---------------------------------------------------------------- sending
let toastTimer = null;
function toast(text) {
  const t = document.getElementById("toast");
  t.textContent = text; t.classList.remove("hidden");
  clearTimeout(toastTimer); toastTimer = setTimeout(() => t.classList.add("hidden"), 3000);
}
let serverNow = null, serverNowAt = 0;         // the server's clock, from the last poll
const waiting = new Set();
// Send one action. It carries the time of the press and the server drops it when it arrives late,
// so nothing pressed during a connection problem is carried out afterwards.
async function post(path, label) {
  const at = serverNow === null ? null : serverNow + (performance.now() - serverNowAt) / 1000;
  // PANIC is always tried, everything else only with a working connection
  if (at === null || (lost !== null && label !== "PANIC")) { toast(label + " not sent: no connection"); return false; }
  if (loginShown()) return false;
  if (readOnly) { toast(label + " not sent: view only"); return false; }
  if (label === "GO" && waiting.has(label)) return false;      // the first GO is still on its way
  waiting.add(label);
  const abort = new AbortController(), timer = setTimeout(() => abort.abort(), 1500);
  try {
    const url = api(path);
    const res = await fetch(url + "&at=" + at.toFixed(3), {method: "POST", signal: abort.signal});
    if (res.ok) return true;
    toast(label + " not sent: " + await res.text());
  } catch (e) {
    toast(label + " not confirmed: check QLab before pressing again");
  } finally { clearTimeout(timer); waiting.delete(label); }
  return false;
}
function tickClock() {
  const d = new Date();
  document.getElementById("clock").textContent = [d.getHours(), d.getMinutes(), d.getSeconds()].map(two).join(":");
}
setInterval(tickClock, 250); tickClock();

// ---------------------------------------------------------------- login (only with --web-passcode)
// Shown when the server answers 401, also in the middle of a show if the server was restarted.
function loginShown() { return !document.getElementById("login").classList.contains("hidden"); }
function showLogin(on) {
  if (on === loginShown()) return;
  const code = document.getElementById("login-code");
  document.getElementById("login").classList.toggle("hidden", !on);
  document.getElementById("login-msg").textContent = code.value = "";
  if (on) code.focus(); else code.blur();
}
document.getElementById("login-form").addEventListener("submit", async ev => {
  ev.preventDefault();
  const code = document.getElementById("login-code"), msg = document.getElementById("login-msg");
  msg.textContent = "";
  try {
    const res = await fetch("/login", {method: "POST", body: code.value});
    if (res.ok) return;                  // the next poll gets an answer and closes the login
    msg.textContent = await res.text();
    code.select();
  } catch (e) { msg.textContent = "No connection to the Mac"; }
});

// ---------------------------------------------------------------- connection lost
let lost = null;                      // null = connected, else when the connection was lost
function setLost(text, loading) {
  const app = document.getElementById("app");
  app.classList.toggle("lost", !!text);
  app.classList.toggle("loading", !!text && !!loading);
  if (!text) { lost = null; return; }
  if (lost === null) for (const l of liveRows) showRowTime(l, l.elapsed);     // last time QLab reported
  if (lost === null || loading) lost = Date.now();
  document.getElementById("lost-text").textContent = text;
  showLostTime();
}
function showLostTime() {
  if (lost === null) return;
  const s = Math.floor((Date.now() - lost) / 1000);
  const known = lastState && lastState.rows.length;
  document.getElementById("lost-sub").textContent = "for " + Math.floor(s / 60) + ":" + two(s % 60) +
    (known ? " - showing the last known state. Cues may still be running." : "");
}
setInterval(showLostTime, 250);

function el(tag, cls) { const e = document.createElement(tag); if (cls) e.className = cls; return e; }

// ---------------------------------------------------------------- workspace
// The workspace this page controls. It is sent with every request, so other browsers can use
// another one. Remembered for the next visit; "" = let the server pick the first one.
let ws = localStorage.getItem("qlabRemoteWorkspace") || "";
let wsFixed = false;                  // true once shown: from then on only the user changes it
function api(path) { return path + (path.includes("?") ? "&" : "?") + "ws=" + encodeURIComponent(ws); }
function setWorkspace(id) {
  ws = id; wsFixed = true;
  localStorage.setItem("qlabRemoteWorkspace", id);
}

// A dropdown: update() shows the entries [{id, name, active}], pick(id) is called for a choice.
const menus = [];
function makeMenu(id, pick) {
  const box = document.getElementById(id), menu = box.querySelector(".menu"), label = box.querySelector(".menu-label");
  let shown = null;
  const self = {
    box, isOpen: () => !menu.classList.contains("hidden"),
    show(on) { menu.classList.toggle("hidden", !on); box.classList.toggle("open", on); },
    update(list, current, text, choice) {
      const key = JSON.stringify([list, current, text, choice]);
      if (key === shown) return;
      shown = key;
      const name = label.querySelector(".menu-name");
      name.textContent = name.title = text;
      box.classList.toggle("choice", choice);
      box.classList.toggle("empty", !text);
      if (!choice) self.show(false);
      menu.replaceChildren(...list.map(x => {
        const e = el("div", (x.id === current ? "current" : "") + (x.active ? " active" : ""));
        e.textContent = e.title = x.name || "Untitled"; e.dataset.id = x.id;
        return e;
      }));
    },
  };
  label.addEventListener("click", () => { if (box.classList.contains("choice")) self.show(!self.isOpen()); });
  menu.addEventListener("click", ev => {
    const id = ev.target.dataset.id;
    if (!id) return;
    self.show(false); pick(id);
  });
  document.addEventListener("pointerdown", ev => { if (!box.contains(ev.target)) self.show(false); });
  menus.push(self);
  return self;
}
const wsMenu = makeMenu("ws-menu", id => {
  if (id === ws) return;
  setWorkspace(id);
  // nothing of the old workspace stays on screen, and Seek starts switched off again
  pendingAt = 0; press = null; focusId = null; rowsKey = null; seekOn = false; applySeek();
  document.getElementById("list").scrollTop = 0;
  const list = lastState.workspaces;
  render({connected: false, loading: true, error: "Loading workspace ...", rows: [], workspaces: list, workspaceId: id,
          workspace: (list.find(w => w.id === id) || {}).name});
});
// The cue list is switched in QLab itself, because GO always acts on QLab's current list.
const listMenu = makeMenu("list-menu", id => { if (id !== listId) post("/list/" + encodeURIComponent(id), "Cue list"); });
let listId = null, readOnly = false;
function renderMenus(st) {
  const list = st.workspaces || [], choice = list.length > 1 || (st.closed && list.length > 0);
  wsMenu.update(list, st.workspaceId, st.workspace || (choice ? "Choose workspace" : ""), choice);
  const lists = st.lists || [];
  if (st.listId !== listId) { listId = st.listId; pendingAt = 0; focusId = null; document.getElementById("list").scrollTop = 0; }
  const isCart = !!st.isCart;
  const listTitle = document.querySelector("#list-menu .menu-title");
  if (listTitle) listTitle.textContent = isCart ? "Cue Cart:" : "Cue List:";
  const expBtn = document.getElementById("t-expand");
  if (expBtn) expBtn.classList.toggle("hidden", isCart);
  const menuItems = lists.map(l => ({...l, name: l.type === "Cart" ? (l.name || "Untitled") + " (Cart)" : (l.name || "Untitled")}));
  const curItem = menuItems.find(l => l.id === listId);
  listMenu.update(menuItems, listId, lists.length ? (curItem ? curItem.name : "Untitled") : "", lists.length > 1);
  readOnly = !!st.readOnly;
  document.getElementById("app").classList.toggle("readonly", readOnly);
}

let pendingSel = null, pendingAt = 0;
let qlabSel = [], rowOrder = [];      // QLab's selection and the cue order, from the last poll
let liveRows = [], stateAt = 0;       // running/paused rows, updated every frame
let lastState = null;
let rowsKey = null;                   // what the rows on screen were built from; null = build again
let wide = false;                     // much width: own columns for the pre-wait and post-wait
let narrow = false;                   // little width: running cues show the remaining time only
let press = null;                     // finger on a row that may become a tap
let focusId = null;                   // cue the list was last scrolled to
// Scroll the list (not the page) so that this cue, or the folded group hiding it, is visible.
function scrollToCue(id) {
  const list = document.getElementById("list");
  const row = document.querySelector('#rows .row[data-id="' + CSS.escape(hiddenIn.get(id) || id) + '"]');
  if (!row) return;
  if (list.classList.contains("expanded") || list.scrollHeight <= list.clientHeight + 2) {
    row.scrollIntoView({block: "nearest"});
    return;
  }
  let y = 0;
  for (let e = row; e && e !== list; e = e.offsetParent) y += e.offsetTop;
  const top = y - 58, bottom = y + 60 - list.clientHeight;      // header / one more row stay in view
  if (list.scrollTop > top) list.scrollTop = top;
  else if (list.scrollTop < bottom) list.scrollTop = bottom;
}
const folded = new Set();             // folded groups by cue ID; every page load starts unfolded
let hiddenIn = new Map();             // cue inside a folded group -> the visible group row
function toggleFold(id) {
  if (!folded.delete(id)) folded.add(id);
  if (lastState) render(lastState, stateAt);
}
// at = when this state arrived (running times are counted from there)
// The PANIC button pulses while cues fade out, whoever pressed it, and briefly after every PANIC
// sent from here (so there is feedback even if nothing was running).
let showMode = false;
let editing = null, editingNotes = false;
function stopEdit(rerender) {
  editing = null;
  if (rerender) { rowsKey = null; if (lastState) render(lastState, stateAt); }
}
let panicking = false, panicSentAt = -1e9;
function showPanic() {
  document.getElementById("panic").classList.toggle("active", panicking || performance.now() - panicSentAt < 700);
}
let netPort = null, portEditing = false;
function renderNetBar(st) {
  const bar = document.getElementById("net-bar");
  if (!st.webHost || !st.webPort) { bar.classList.add("hidden"); return; }
  bar.classList.remove("hidden");
  netPort = st.webPort;
  document.getElementById("net-host").textContent = "http://" + st.webHost;
  if (!portEditing) document.getElementById("net-port").textContent = String(st.webPort);
  const note = document.getElementById("net-note");
  note.textContent = "(local only)";
  note.classList.toggle("hidden", !!st.lanReachable);
}
document.getElementById("net-port").addEventListener("click", () => {
  if (portEditing || netPort === null) return;
  const span = document.getElementById("net-port");
  portEditing = true;
  const inp = el("input", "net-port-edit");
  inp.type = "text"; inp.inputMode = "numeric"; inp.value = String(netPort);
  span.replaceChildren(inp);
  inp.focus(); inp.select();
  let done = false;
  async function finish(save) {
    if (done) return;
    done = true;
    const raw = inp.value.trim();
    const p = parseInt(raw, 10);
    if (!save || String(p) === String(netPort) && /^\d+$/.test(raw)) {
      portEditing = false; span.textContent = String(netPort); return;
    }
    if (!/^\d+$/.test(raw) || p < 1024 || p > 65535) {
      toast("Port must be 1024\u201365535");
      portEditing = false; span.textContent = String(netPort); return;
    }
    try {
      const res = await fetch("/port/" + p, {method: "POST"});
      if (!res.ok) {
        toast(await res.text());
        portEditing = false; span.textContent = String(netPort); return;
      }
      toast("Switching to port " + p + "\u2026");
      setTimeout(() => {
        window.location.href = location.protocol + "//" + location.hostname + ":" + p + location.pathname + location.search;
      }, 150);
    } catch {
      toast("Could not change port");
      portEditing = false; span.textContent = String(netPort);
    }
  }
  inp.addEventListener("keydown", ev => {
    if (ev.key === "Enter") { ev.preventDefault(); ev.stopPropagation(); finish(true); }
    else if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); finish(false); }
  });
  inp.addEventListener("blur", () => finish(true));
});
function askQuit(on) { document.getElementById("quit-ask").classList.toggle("hidden", !on); }
function quitAsked() { return !document.getElementById("quit-ask").classList.contains("hidden"); }
document.getElementById("net-quit").addEventListener("click", () => askQuit(!quitAsked()));
document.getElementById("quit-no").addEventListener("click", () => askQuit(false));
document.getElementById("quit-yes").addEventListener("click", async () => {
  askQuit(false);
  try {
    const res = await fetch("/quit", {method: "POST"});
    if (!res.ok) { toast(await res.text()); return; }
    toast("Web Remote stopped");
    setLost("Web Remote stopped", false);
  } catch { toast("Could not stop server"); }
});
function render(st, at = performance.now()) {
  lastState = st;
  stateAt = at;
  showMode = !!st.showMode;
  if (typeof st.minDb === "number") minDb = st.minDb;
  if (typeof st.maxDb === "number" && st.maxDb > minDb) maxDb = st.maxDb;
  if (showMode && editing) stopEdit(false);
  renderNetBar(st);
  setLost(st.connected ? null : st.error || "No connection to QLab", st.loading);
  renderMenus(st);
  panicking = st.connected && st.rows.some(c => c.panicking);
  showPanic();
  // a click is shown at once; QLab's own selection takes over after a short moment
  qlabSel = st.selectedIds || [];
  const groups = new Set(st.rows.map(c => c.parent));      // rows that have children
  hiddenIn = new Map();
  for (const c of st.rows) {                               // parents always come first
    if (hiddenIn.has(c.parent)) hiddenIn.set(c.id, hiddenIn.get(c.parent));
    else if (folded.has(c.parent)) hiddenIn.set(c.id, c.parent);
  }
  // what a folded group hides is shown on its own row
  const inside = new Map();
  for (const c of st.rows) {
    const g = hiddenIn.get(c.id);
    if (!g) continue;
    const i = inside.get(g) || {};
    inside.set(g, {panicking: i.panicking || c.panicking, waiting: i.waiting || !!c.wait, running: i.running || c.running, paused: i.paused || c.paused, broken: i.broken || c.broken});
  }
  rowOrder = st.rows.map(c => c.id).filter(id => !hiddenIn.has(id));
  const sel = new Set(Date.now() - pendingAt < 600 ? [pendingSel] : qlabSel);
  // Rows are only built again when something other than the elapsed times changed, and never
  // under a finger: the browser would lose the tap.
  const listEl = document.getElementById("list");
  listEl.classList.toggle("is-cart", !!st.isCart);
  if (st.isCart) {
    listEl.style.setProperty("--cart-cols", String(st.cartCols || 4));
    listEl.style.setProperty("--cart-rows", String(st.cartRows || 2));
  }
  const key = JSON.stringify([!!st.isCart, st.cartRows, st.cartCols, st.rows.map(c => ({...c, elapsed: 0, wait: c.wait && {...c.wait, elapsed: 0}, post: c.post && {...c.post, elapsed: 0}})), [...sel], st.playheadId, st.connected, [...folded]]);
  const held = press && Date.now() - press.at < 3000;
  if (key !== rowsKey && !held && !editing) {
    rowsKey = key;
    if (st.isCart) buildCart(st, sel);
    else buildRows(st, sel, groups, inside);
  }
  const now = new Map(st.rows.map(c => [c.id, c]));
  for (const l of liveRows) {
    const c = now.get(l.id), part = c && l.of ? c[l.of] : c, e = part && part.elapsed;
    if (typeof e === "number") { l.elapsed = e; showRowTime(l, l.moving && lost === null ? e + (performance.now() - at) / 1000 : e); }
  }
  const focus = [...sel][0];
  if (!held && focus !== focusId) { focusId = focus; if (focus) scrollToCue(focus); }
  const notes = document.getElementById("notes");
  if (!editingNotes && notes.textContent !== (st.notes || "")) { notes.textContent = st.notes || ""; notes.scrollTop = 0; }
  rowById = new Map(st.rows.map(c => [c.id, c]));
  if (Date.now() - pendingAt < 600 && rowById.has(pendingSel)) updateWave(rowById.get(pendingSel));
  else updateWave(st.sel);
  updateInspector(st.sel);
  updateSelectedPanel(st);
  updatePauseBtn(st);
  wRecvAt = at;
  prefetchWaves();
}

function buildCart(st, sel) {
  liveRows = [];
  const frag = document.createDocumentFragment();
  for (const c of st.rows) {
    const tile = el("div", "cart-tile");
    tile.dataset.id = c.id;
    if (sel.has(c.id)) tile.classList.add("selected");
    if (c.running) tile.classList.add("running");
    if (c.paused) tile.classList.add("paused");
    if (c.panicking) tile.classList.add("panicking");
    if (!c.armed) tile.classList.add("disarmed");
    const col = cueColor(c.color);
    if (col) tile.style.background = "color-mix(in srgb, " + col + " 30%, var(--row-b))";
    if (Array.isArray(c.cartPos) && c.cartPos.length === 2 && c.cartPos[0] > 0 && c.cartPos[1] > 0) {
      tile.style.gridRow = String(c.cartPos[0]);
      tile.style.gridColumn = String(c.cartPos[1]);
    }
    const bar = el("div", "ct-bar");
    tile.appendChild(bar);
    const top = el("div", "ct-top");
    const meta = el("div", "ct-meta");
    const status = el("div", "c-status");
    if (c.panicking) {
      status.innerHTML = SVG.panic; status.classList.add("st-panic");
      status.firstChild.style.animationDelay = -(performance.now() % 1000) + "ms";
    } else if (c.wait) { status.innerHTML = SVG.wait; status.classList.add("st-wait"); }
    else if (c.running) { status.innerHTML = SVG.run; status.classList.add("st-run"); }
    else if (c.paused) { status.innerHTML = SVG.pause; status.classList.add("st-pause"); }
    else if (c.broken) { status.innerHTML = SVG.broken; status.classList.add("st-broken"); }
    meta.appendChild(status);
    const type = el("div", "c-type"); type.innerHTML = typeIcon(c.type); type.title = c.type;
    meta.appendChild(type);
    if (c.number) { const num = el("span", "ct-num"); num.textContent = c.number; meta.appendChild(num); }
    top.appendChild(meta);
    const goBtn = el("button", "ct-go");
    goBtn.type = "button";
    goBtn.title = "GO " + (c.name || c.number || "cue");
    goBtn.innerHTML = SVG.run;
    goBtn.addEventListener("click", ev => {
      ev.stopPropagation();
      post("/go/" + encodeURIComponent(c.id), "GO");
    });
    top.appendChild(goBtn);
    tile.appendChild(top);
    const name = el("div", "ct-name");
    name.textContent = c.name || "Untitled";
    tile.appendChild(name);
    const foot = el("div", "ct-foot");
    const tEl = el("span", "ct-time");
    const dur = typeof c.duration === "number" ? c.duration : null;
    tEl.textContent = dur !== null ? fmt(dur) : "";
    foot.appendChild(tEl);
    tile.appendChild(foot);
    if (c.running || c.paused) {
      const live = {id: c.id, of: null, bar, txt: tEl, dur: dur || 0, elapsed: c.elapsed || 0, moving: c.running && !c.paused};
      liveRows.push(live);
      showRowTime(live, live.elapsed);
    }
    tile.addEventListener("click", () => {
      if (readOnly) { toast("Selection not sent: view only"); return; }
      selectCue(c.id);
      post("/go/" + encodeURIComponent(c.id), "GO");
    });
    frag.appendChild(tile);
  }
  document.getElementById("rows").replaceChildren(frag);
  document.getElementById("total").textContent = st.rows.length + (st.rows.length === 1 ? " cue" : " cues");
}

function buildRows(st, sel, groups, inside) {
  liveRows = [];
  const frag = document.createDocumentFragment();
  const kidsOf = new Map();           // group ID -> element its children go into
  let total = 0, shown = 0;
  for (const c of st.rows) {
    const dur = typeof c.duration === "number" ? c.duration : null;
    if (dur !== null) total += dur;
    if (hiddenIn.has(c.id)) continue;
    const isGroup = groups.has(c.id), hid = inside.get(c.id) || {};
    const r = el("div", "cols row");
    if (shown++ % 2 === 0) r.classList.add("odd");
    r.dataset.id = c.id;
    if (c.id === st.playheadId) r.classList.add("playhead");
    if (sel.has(c.id)) r.classList.add("selected");
    if (hiddenIn.get(st.playheadId) === c.id) r.classList.add("playhead-inside");
    if ([...sel].some(id => hiddenIn.get(id) === c.id)) r.classList.add("selected-inside");
    if (c.running) r.classList.add("running");
    if (c.paused) r.classList.add("paused");
    if (c.panicking) r.classList.add("panicking");
    if (c.wait) r.classList.add("waiting");
    if (!c.armed) r.classList.add("disarmed");

    const mark = el("div", "c-mark");
    const status = el("div", "c-status");
    if (c.panicking || hid.panicking) {
      status.innerHTML = SVG.panic; status.classList.add("st-panic");
      // keep turning evenly when the rows are built again
      status.firstChild.style.animationDelay = -(performance.now() % 1000) + "ms";
    }
    else if (c.wait) { status.innerHTML = SVG.wait; status.classList.add("st-wait"); }
    else if (c.running || hid.running){ status.innerHTML = SVG.run;    status.classList.add("st-run"); }
    else if (c.paused || hid.paused)  { status.innerHTML = SVG.pause;  status.classList.add("st-pause"); }
    else if (hid.waiting)             { status.innerHTML = SVG.wait;   status.classList.add("st-wait"); }
    else if (c.broken || hid.broken)  { status.innerHTML = SVG.broken; status.classList.add("st-broken"); }
    const type = el("div", "c-type"); type.innerHTML = typeIcon(c.type); type.title = c.type;
    const num = el("div", "c-num"); num.dataset.field = "number"; num.textContent = num.title = c.number;
    const name = el("div", "c-name"); name.dataset.field = "name"; name.textContent = name.title = c.name || "";
    const durEl = el("div", "c-dur"); durEl.dataset.field = "duration"; const bar = el("div", "bar"); const txt = el("span");
    durEl.append(bar, txt);
    const elapsed = typeof c.elapsed === "number" ? c.elapsed : 0;
    if (c.wait && !wide) {
      durEl.classList.add("wait");
      const live = {id: c.id, of: "wait", txt, bar, elapsed: c.wait.elapsed, dur: c.wait.duration, moving: !c.paused,
                    label: c.wait.kind === "pre" ? "Pre" : "Post"};
      liveRows.push(live); showRowTime(live, live.elapsed);
    } else if ((c.running || c.paused) && !c.wait && dur && dur > 0) {
      const live = {id: c.id, txt, bar, elapsed, dur, moving: c.running && !c.paused};
      liveRows.push(live); showRowTime(live, elapsed);
    } else if (c.loaded && c.loaded.action > 0 && dur > 0) {
      durEl.classList.add("loaded"); showRowTime({txt, bar, dur}, c.loaded.action);
    } else if (c.loaded && !wide && c.preWait > 0 && c.loaded.pre < c.preWait) {
      durEl.classList.add("loaded"); showRowTime({txt, bar, dur: c.preWait, label: "Pre"}, c.loaded.pre);
    } else {
      txt.textContent = fmt(dur);
    }
    const auto = el("div", "c-auto"); const mode = AUTO[c.continueMode];
    if (mode) { auto.innerHTML = mode.svg; auto.title = mode.title; }
    if (c.post && c.continueMode === 1 && !wide) {     // fills up until the next cue is started
      const fill = el("div", "bar"); auto.prepend(fill);
      const live = {id: c.id, of: "post", bar: fill, elapsed: c.post.elapsed, dur: c.post.duration, moving: !c.paused};
      liveRows.push(live); showRowTime(live, live.elapsed);
    }
    if (wide) {
      r.append(mark, status, type, num, name, waitCell(c, "wait", c.preWait, c.wait && c.wait.kind === "pre"), durEl,
               waitCell(c, "post", c.postWait, c.post), auto);
    } else r.append(mark, status, type, num, name, durEl, auto);
    if (isGroup) {
      const fold = el("div", "c-fold" + (folded.has(c.id) ? " folded" : ""));
      fold.innerHTML = SVG.fold;
      r.append(fold);
    }
    if (c.flagged) { const fl = el("div", "c-flag"); fl.innerHTML = SVG.flag; fl.title = "Flagged"; r.append(fl); }
    const col = cueColor(c.color);
    if (col) r.style.background = "color-mix(in srgb, " + col + " 26%, var(--row-b))";
    const into = kidsOf.get(c.parent) || frag;
    if (isGroup) {
      const g = el("div", "group"), kids = el("div", "kids");
      g.append(r, kids); into.append(g); kidsOf.set(c.id, kids);
    } else {
      into.append(r);
    }
  }
  if (!st.rows.length) { const e = el("div", "empty"); e.textContent = st.connected ? "No cues" : ""; frag.append(e); }
  document.getElementById("rows").replaceChildren(frag);
  const list = document.getElementById("list");
  list.classList.toggle("long", shown > 14);
  list.classList.toggle("hours", st.rows.some(c => c.duration >= 6000));
  document.getElementById("total").textContent = "Total " + fmtTotal(total);
}

// Pre-wait or post-wait of one cue: its length, or bar and countdown while it runs (c[of] has the progress)
function waitCell(c, of, length, runs) {
  const cell = el("div", "c-dur w-col"), bar = el("div", "bar"), txt = el("span");
  cell.dataset.field = of === "wait" ? "preWait" : "postWait";
  cell.append(bar, txt);
  if (runs) {
    cell.classList.add("wait");
    const live = {id: c.id, of, txt, bar, elapsed: c[of].elapsed, dur: c[of].duration, moving: !c.paused, left: true};
    liveRows.push(live); showRowTime(live, live.elapsed);
  } else if (length > 0) {
    const gone = c.loaded ? c.loaded[of === "wait" ? "pre" : "post"] : 0;
    if (gone > 0) { cell.classList.add("loaded"); showRowTime({txt, bar, dur: length, left: true}, gone); }
    if (!(gone > 0 && gone < length)) txt.textContent = fmt(length);      // all gone: full bar and the length
  }
  return cell;
}

function showRowTime(live, e) {
  e = Math.min(e, live.dur);
  if (live.left) live.txt.textContent = "-" + fmt(Math.max(live.dur - e, 0));
  else if (live.label) live.txt.textContent = (narrow ? "" : live.label + "-wait  ") + "-" + fmt(Math.max(live.dur - e, 0));
  else if (live.txt) live.txt.textContent = (narrow ? "-" : fmt(e) + "  -") + fmt(Math.max(live.dur - e, 0));
  live.bar.style.width = (live.dur > 0 ? e / live.dur * 100 : 0) + "%";
}
// same interpolation as the waveform playhead: last reported time + time since it arrived
function tickRows() {
  if (lost !== null) return;          // nobody knows how far the cues are: do not pretend
  const dt = (performance.now() - stateAt) / 1000;
  for (const l of liveRows) if (l.moving) showRowTime(l, l.elapsed + dt);
}

// ---------------------------------------------------------------- inspector (levels + video)
let inspCueId = null, inspLevelCount = 0, inspHasVideo = false, inspMetaKey = "", inspBusy = null, inspSendAt = 0;
let scaleLocked = localStorage.getItem("qlab_scale_lock") !== "0";
let minDb = -60, maxDb = 12;
let extraCh = new Set();
try { extraCh = new Set(JSON.parse(localStorage.getItem("qlab_extra_channels") || "[]").filter(n => Number.isInteger(n) && n >= 3)); } catch {}
function saveExtraCh() { try { localStorage.setItem("qlab_extra_channels", JSON.stringify([...extraCh].sort((a, b) => a - b))); } catch {} }
function visibleChannels(total) {
  const chs = [];
  for (let ch = 0; ch < Math.min(3, total); ch++) chs.push(ch);
  for (const ch of [...extraCh].sort((a, b) => a - b)) if (ch < total) chs.push(ch);
  return chs;
}
function fillLevelSelect(total) {
  const sel = document.getElementById("lvl-add");
  const frag = document.createDocumentFragment();
  const def = el("option"); def.value = ""; def.textContent = "+ Ch\u2026"; frag.append(def);
  for (let ch = 3; ch < total; ch++) {
    if (extraCh.has(ch)) continue;
    const o = el("option"); o.value = String(ch); o.textContent = "Ch " + ch; frag.append(o);
  }
  if (total > 3 && extraCh.size < total - 3) {
    const all = el("option"); all.value = "all"; all.textContent = "All (" + (total - 1) + " ch)"; frag.append(all);
  }
  if (extraCh.size > 0) {
    const rst = el("option"); rst.value = "reset"; rst.textContent = "Reset (M + 1\u20132)"; frag.append(rst);
  }
  sel.replaceChildren(frag);
  sel.classList.toggle("hidden", total <= 3);
}
document.getElementById("lvl-add").addEventListener("change", ev => {
  const v = ev.target.value;
  ev.target.value = "";
  if (!v) return;
  if (v === "reset") extraCh.clear();
  else if (v === "all") { for (let ch = 3; ch < inspLevelCount; ch++) extraCh.add(ch); }
  else extraCh.add(parseInt(v, 10));
  saveExtraCh();
  inspCueId = null;
  updateInspector(lastState && lastState.sel);
});
function fmtDb(v) { return v === null || v <= minDb ? "-\u221e dB" : (v > 0 ? "+" : "") + v.toFixed(1) + " dB"; }
function canEditShow() {
  if (readOnly) { toast("Editing not available: view only"); return false; }
  if (showMode) { toast("Editing disabled in Show Mode"); return false; }
  return true;
}
function sendLevel(cid, ch, dbVal, force) {
  const now = performance.now();
  if (!force && now - inspSendAt < 60) return;
  inspSendAt = now;
  const db = dbVal <= minDb ? "-inf" : dbVal.toFixed(1);
  post("/level/" + encodeURIComponent(cid) + "?ch=" + ch + "&db=" + encodeURIComponent(db), "Level");
}
function sendVideo(cid, prop, val, force) {
  const now = performance.now();
  if (!force && now - inspSendAt < 60) return;
  inspSendAt = now;
  const q = prop === "resetRotation" ? "prop=resetRotation" : "prop=" + encodeURIComponent(prop) + "&value=" + encodeURIComponent(String(val));
  post("/video/" + encodeURIComponent(cid) + "?" + q, "Video");
}
function updateInspector(sel) {
  const lp = document.getElementById("levels-panel"), lg = document.getElementById("levels-grid");
  const vp = document.getElementById("video-panel"), vg = document.getElementById("video-grid");
  const sp = document.getElementById("script-panel"), np = document.getElementById("network-panel");
  const locked = readOnly || showMode;
  document.getElementById("levels-lock").classList.toggle("hidden", !showMode);
  document.getElementById("video-lock").classList.toggle("hidden", !showMode);
  document.getElementById("script-lock").classList.toggle("hidden", !showMode);
  document.getElementById("network-lock").classList.toggle("hidden", !showMode);
  const levels = sel && Array.isArray(sel.levels) && sel.levels.length ? sel.levels : null;
  const video = sel && sel.video ? sel.video : null;
  const script = sel && sel.script ? sel.script : null;
  const network = sel && sel.network ? sel.network : null;
  const playback = sel && sel.playback ? sel.playback : null;
  const stopTarget = sel && typeof sel.stopTargetWhenDone === "boolean" ? sel.stopTargetWhenDone : null;
  const showLevelsPanel = (levels || playback || stopTarget !== null) && view.levels;
  lp.classList.toggle("hidden", !showLevelsPanel);
  vp.classList.toggle("hidden", !video || !view.video);
  sp.classList.toggle("hidden", !script || !view.script);
  np.classList.toggle("hidden", !network || !view.network);
  const cid = sel ? sel.id : null;
  const metaKey = (playback ? Object.keys(playback).filter(k => playback[k] !== null).join(",") : "") + "|" + (stopTarget !== null ? "1" : "0");
  const rebuild = cid !== inspCueId || (levels ? levels.length : 0) !== inspLevelCount || !!video !== inspHasVideo || metaKey !== inspMetaKey;
  if (rebuild) {
    inspCueId = cid; inspLevelCount = levels ? levels.length : 0; inspHasVideo = !!video; inspMetaKey = metaKey; inspBusy = null;
    if (levels) {
      fillLevelSelect(levels.length);
      const frag = document.createDocumentFragment();
      for (const ch of visibleChannels(levels.length)) {
        const v = levels[ch];
        const item = el("div", "lvl-item");
        const head = el("div", "lvl-head");
        const lbl = el("span");
        lbl.textContent = ch === 0 ? "Master" : ch === 1 ? "Ch 1 (L)" : ch === 2 ? "Ch 2 (R)" : "Ch " + ch;
        if (ch >= 3) {
          const rm = el("button", "lvl-rm"); rm.type = "button"; rm.textContent = "\u00d7"; rm.title = "Hide channel";
          rm.addEventListener("click", () => { extraCh.delete(ch); saveExtraCh(); inspCueId = null; updateInspector(lastState && lastState.sel); });
          lbl.append(rm);
        }
        const val = el("span", "lvl-val"); val.textContent = fmtDb(v);
        head.append(lbl);
        const rng = el("input");
        rng.type = "range"; rng.min = String(minDb); rng.max = String(maxDb); rng.step = "0.5";
        rng.value = v === null || v < minDb ? String(minDb) : String(Math.min(maxDb, v));
        rng.dataset.insp = "lvl:" + ch;
        rng.addEventListener("pointerdown", () => { inspBusy = rng.dataset.insp; });
        rng.addEventListener("pointerup", () => { if (inspBusy === rng.dataset.insp) inspBusy = null; });
        rng.addEventListener("pointercancel", () => { if (inspBusy === rng.dataset.insp) inspBusy = null; });
        rng.addEventListener("blur", () => { if (inspBusy === rng.dataset.insp) inspBusy = null; });
        rng.addEventListener("input", () => {
          const n = parseFloat(rng.value);
          val.textContent = fmtDb(n <= minDb ? null : n);
          sendLevel(cid, ch, n, false);
        });
        rng.addEventListener("change", () => {
          const n = parseFloat(rng.value);
          val.textContent = fmtDb(n <= minDb ? null : n);
          sendLevel(cid, ch, n, true);
          inspBusy = null;
        });
        item.append(head, rng, val); frag.append(item);
      }
      lg.replaceChildren(frag);
    } else lg.replaceChildren();
    const lm = document.getElementById("levels-meta");
    const vm = document.getElementById("video-meta");
    const addMetaControls = (container, pb, st) => {
      const frag = document.createDocumentFragment();
      if (pb && pb.playCount !== null) {
        const f = el("label", "meta-field"); f.textContent = "Play Count";
        const inp = el("input", "meta-num"); inp.type = "number"; inp.min = "1"; inp.step = "1";
        inp.value = String(pb.playCount); inp.dataset.meta = "playCount";
        inp.addEventListener("change", () => {
          if (!canEditShow()) return;
          const n = parseInt(inp.value, 10);
          if (Number.isInteger(n) && n >= 1) post("/edit/" + encodeURIComponent(cid) + "?field=playCount&value=" + n, "Play Count");
        });
        f.append(inp); frag.append(f);
      }
      if (pb && pb.infiniteLoop !== null) {
        const lbl = el("label", "meta-chk");
        const chk = el("input"); chk.type = "checkbox"; chk.checked = pb.infiniteLoop; chk.dataset.meta = "infiniteLoop";
        chk.addEventListener("change", () => {
          if (!canEditShow()) { chk.checked = !chk.checked; return; }
          post("/edit/" + encodeURIComponent(cid) + "?field=infiniteLoop&value=" + (chk.checked ? "1" : "0"), "Infinite Loop");
        });
        lbl.append(chk, "Infinite Loop"); frag.append(lbl);
      }
      if (pb && pb.rate !== null) {
        const f = el("label", "meta-field"); f.textContent = "Rate";
        const inp = el("input", "meta-num"); inp.type = "number"; inp.min = "0.03"; inp.max = "33"; inp.step = "0.05";
        inp.value = String(Number(pb.rate.toFixed(3))); inp.dataset.meta = "rate";
        inp.addEventListener("change", () => {
          if (!canEditShow()) return;
          const n = parseFloat(inp.value);
          if (Number.isFinite(n) && n >= 0.03 && n <= 33) post("/edit/" + encodeURIComponent(cid) + "?field=rate&value=" + n, "Rate");
        });
        f.append(inp); frag.append(f);
      }
      if (pb && pb.preservePitch !== null) {
        const lbl = el("label", "meta-chk");
        const chk = el("input"); chk.type = "checkbox"; chk.checked = pb.preservePitch; chk.dataset.meta = "preservePitch";
        chk.addEventListener("change", () => {
          if (!canEditShow()) { chk.checked = !chk.checked; return; }
          post("/edit/" + encodeURIComponent(cid) + "?field=preservePitch&value=" + (chk.checked ? "1" : "0"), "Preserve Pitch");
        });
        lbl.append(chk, "Preserve Pitch"); frag.append(lbl);
      }
      if (st !== null) {
        const lbl = el("label", "meta-chk");
        const chk = el("input"); chk.type = "checkbox"; chk.checked = st; chk.dataset.meta = "stopTargetWhenDone";
        chk.addEventListener("change", () => {
          if (!canEditShow()) { chk.checked = !chk.checked; return; }
          post("/edit/" + encodeURIComponent(cid) + "?field=stopTargetWhenDone&value=" + (chk.checked ? "1" : "0"), "Stop Target");
        });
        lbl.append(chk, "Stop Target When Done"); frag.append(lbl);
      }
      container.replaceChildren(frag);
      container.classList.toggle("hidden", !container.childNodes.length);
    };
    addMetaControls(lm, playback, (levels || !video) ? stopTarget : null);
    addMetaControls(vm, null, (!levels && video) ? stopTarget : null);
    for (const inp of document.querySelectorAll("#levels-meta input, #video-meta input")) {
    inp.disabled = locked;
    if (document.activeElement === inp) continue;
    const k = inp.dataset.meta;
    if (k === "stopTargetWhenDone" && stopTarget !== null) inp.checked = stopTarget;
    else if (playback && playback[k] !== null && playback[k] !== undefined) {
      if (inp.type === "checkbox") inp.checked = !!playback[k];
      else inp.value = k === "rate" ? String(Number(playback[k].toFixed(3))) : String(playback[k]);
    }
  }
    if (video) {
      const frag = document.createDocumentFragment();
      const mkReset = (title, fn) => {
        const b = el("button", "vid-reset"); b.type = "button"; b.textContent = "\u21ba"; b.title = title;
        b.addEventListener("click", fn);
        return b;
      };
      const mkGroup = (title) => {
        const g = el("div", "vid-group");
        const t = el("div", "vid-group-title"); t.textContent = title;
        const r = el("div", "vid-group-row");
        g.append(t, r);
        frag.append(g);
        return {title: t, row: r};
      };
      const outGroup = mkGroup("Output").row;
      const opRow = el("div", "vid-row");
      const opHead = el("div", "vid-head");
      const opLbl = el("span"); opLbl.textContent = "Opacity";
      const opVal = el("span"); opVal.textContent = Math.round(video.opacity * 100) + "%";
      opHead.append(opLbl, opVal);
      const opCtl = el("div", "vid-ctl");
      const opRng = el("input", "vid-op-rng");
      opRng.type = "range"; opRng.min = "0"; opRng.max = "100"; opRng.step = "1";
      opRng.value = String(Math.round(video.opacity * 100));
      opRng.dataset.insp = "vid:opacity";
      opRng.addEventListener("pointerdown", () => { inspBusy = opRng.dataset.insp; });
      opRng.addEventListener("pointerup", () => { if (inspBusy === opRng.dataset.insp) inspBusy = null; });
      opRng.addEventListener("pointercancel", () => { if (inspBusy === opRng.dataset.insp) inspBusy = null; });
      opRng.addEventListener("blur", () => { if (inspBusy === opRng.dataset.insp) inspBusy = null; });
      opRng.addEventListener("input", () => {
        const pct = parseFloat(opRng.value);
        opVal.textContent = Math.round(pct) + "%";
        sendVideo(cid, "opacity", (pct / 100).toFixed(3), false);
      });
      opRng.addEventListener("change", () => {
        const pct = parseFloat(opRng.value);
        opVal.textContent = Math.round(pct) + "%";
        sendVideo(cid, "opacity", (pct / 100).toFixed(3), true);
        inspBusy = null;
      });
      opCtl.append(opRng, mkReset("Reset opacity", () => {
        opRng.value = "100"; opVal.textContent = "100%"; sendVideo(cid, "opacity", 1, true);
      }));
      opRow.append(opHead, opCtl); outGroup.append(opRow);

      const posGrpObj = mkGroup("Position & Scale"), posGroup = posGrpObj.row;
      const lockBtn = el("button", "vid-lock" + (scaleLocked ? " on" : ""));
      lockBtn.type = "button"; lockBtn.textContent = "\ud83d\udd17 Lock Scale";
      lockBtn.title = "Lock Scale X and Scale Y together";
      lockBtn.addEventListener("click", () => {
        scaleLocked = !scaleLocked;
        lockBtn.classList.toggle("on", scaleLocked);
        try { localStorage.setItem("qlab_scale_lock", scaleLocked ? "1" : "0"); } catch {}
      });
      posGrpObj.title.append(lockBtn);
      const vidInputs = {};
      for (const [grp, key, label, prop, step, min, max, defVal] of [
        [outGroup, "layer", "Layer", "layer", "1", "0", "1000", 1000],
        [posGroup, "tx", "Translate X", "translation/x", "10", null, null, 0],
        [posGroup, "ty", "Translate Y", "translation/y", "10", null, null, 0],
        [posGroup, "sx", "Scale X", "scale/x", "0.05", "0", null, 1],
        [posGroup, "sy", "Scale Y", "scale/y", "0.05", "0", null, 1],
      ]) {
        const row = el("div", "vid-row");
        const head = el("div", "vid-head");
        const l = el("span"); l.textContent = label;
        const tag = el("span");
        if (key === "layer") tag.textContent = video.layer === 1000 ? "Top" : video.layer === 0 ? "Bottom" : "";
        head.append(l, tag);
        const ctl = el("div", "vid-ctl");
        const inp = el("input", "vid-num");
        inp.type = "number"; inp.step = step; if (min !== null) inp.min = min; if (max !== null) inp.max = max;
        inp.value = String(key === "layer" ? video.layer : Number(video[key].toFixed(2)));
        inp.dataset.insp = "vid:" + key;
        vidInputs[key] = inp;
        inp.addEventListener("change", () => {
          const n = key === "layer" ? Math.max(0, Math.min(1000, parseInt(inp.value, 10))) : parseFloat(inp.value);
          if (!Number.isFinite(n)) return;
          if (key === "layer") { inp.value = String(n); tag.textContent = n === 1000 ? "Top" : n === 0 ? "Bottom" : ""; }
          if (scaleLocked && (key === "sx" || key === "sy")) {
            const otherKey = key === "sx" ? "sy" : "sx";
            const otherProp = key === "sx" ? "scale/y" : "scale/x";
            const curVid = (lastState && lastState.sel && lastState.sel.video) || video;
            const prev = curVid[key], otherPrev = curVid[otherKey];
            const otherNew = (prev > 0 && otherPrev > 0) ? Number((otherPrev * (n / prev)).toFixed(2)) : n;
            vidInputs[otherKey].value = String(otherNew);
            sendVideo(cid, prop, n, true);
            sendVideo(cid, otherProp, otherNew, true);
          } else {
            sendVideo(cid, prop, n, true);
          }
        });
        ctl.append(inp, mkReset("Reset " + label, () => {
          inp.value = String(defVal);
          if (key === "layer") tag.textContent = "Top";
          sendVideo(cid, prop, defVal, true);
          if (scaleLocked && (key === "sx" || key === "sy")) {
            const otherKey = key === "sx" ? "sy" : "sx";
            const otherProp = key === "sx" ? "scale/y" : "scale/x";
            vidInputs[otherKey].value = String(defVal);
            sendVideo(cid, otherProp, defVal, true);
          }
        }));
        row.append(head, ctl); grp.append(row);
      }

      const rotGroup = mkGroup("Rotation").row;
      const rotInputs = [];
      for (const [axis, label, prop] of [
        ["rx", "X (deg)", "rotate/x"],
        ["ry", "Y (deg)", "rotate/y"],
        ["rz", "Z (deg)", "rotate/z"],
      ]) {
        const row = el("div", "vid-row");
        const head = el("div", "vid-head");
        const l = el("span"); l.textContent = label;
        head.append(l, el("span"));
        const ctl = el("div", "vid-ctl");
        const inp = el("input", "vid-num");
        inp.type = "number"; inp.step = "1"; inp.placeholder = "0";
        inp.dataset.insp = "vid:" + axis;
        inp.addEventListener("change", () => {
          const n = parseFloat(inp.value);
          if (Number.isFinite(n)) sendVideo(cid, prop, n, true);
        });
        rotInputs.push(inp);
        ctl.append(inp, mkReset("Reset rotation", () => {
          for (const ri of rotInputs) ri.value = "";
          sendVideo(cid, "resetRotation", 0, true);
        }));
        row.append(head, ctl); rotGroup.append(row);
      }

      const cropGroup = mkGroup("Crop").row;
      const cropRow = el("div", "vid-row");
      const cropHead = el("div", "vid-head");
      const cl = el("span"); cl.textContent = "Top / Bottom / Left / Right";
      cropHead.append(cl, el("span"));
      const cropBox = el("div", "vid-crop");
      const cropNames = ["top", "bottom", "left", "right"];
      const cropInputs = cropNames.map((cn, idx) => {
        const inp = el("input", "vid-num");
        inp.type = "number"; inp.min = "0"; inp.step = "1"; inp.title = cn; inp.placeholder = cn[0].toUpperCase();
        inp.value = String(Number((video.crop[idx] || 0).toFixed(1)));
        inp.dataset.insp = "vid:crop" + idx;
        inp.addEventListener("change", () => {
          const vals = cropInputs.map(ci => Math.max(0, parseFloat(ci.value) || 0));
          post("/video/" + encodeURIComponent(cid) + "?prop=crop&top=" + vals[0] + "&bottom=" + vals[1] + "&left=" + vals[2] + "&right=" + vals[3], "Video");
        });
        cropBox.append(inp);
        return inp;
      });
      cropBox.append(mkReset("Reset crop", () => {
        for (const ci of cropInputs) ci.value = "0";
        post("/video/" + encodeURIComponent(cid) + "?prop=crop&top=0&bottom=0&left=0&right=0", "Video");
      }));
      cropRow.append(cropHead, cropBox); cropGroup.append(cropRow);
      vg.replaceChildren(frag);
    } else vg.replaceChildren();
  }
  if (levels) {
    for (const rng of lg.querySelectorAll("input[type=range]")) {
      rng.disabled = locked;
      rng.min = String(minDb); rng.max = String(maxDb);
      if (inspBusy === rng.dataset.insp) continue;
      const ch = parseInt(rng.dataset.insp.split(":")[1], 10);
      const v = levels[ch];
      rng.value = v === null || v < minDb ? String(minDb) : String(Math.min(maxDb, v));
      rng.parentElement.querySelector(".lvl-val").textContent = fmtDb(v);
    }
  }
  for (const inp of document.querySelectorAll("#levels-meta input, #video-meta input")) {
    inp.disabled = locked;
    if (document.activeElement === inp) continue;
    const k = inp.dataset.meta;
    if (k === "stopTargetWhenDone" && stopTarget !== null) inp.checked = stopTarget;
    else if (playback && playback[k] !== null && playback[k] !== undefined) {
      if (inp.type === "checkbox") inp.checked = !!playback[k];
      else inp.value = k === "rate" ? String(Number(playback[k].toFixed(3))) : String(playback[k]);
    }
  }
  if (video) {
    for (const inp of vg.querySelectorAll("input, button")) inp.disabled = locked;
    for (const inp of vg.querySelectorAll("input[data-insp]")) {
      const isRange = inp.type === "range";
      if (inspBusy === inp.dataset.insp || (!isRange && document.activeElement === inp)) continue;
      const k = inp.dataset.insp.split(":")[1];
      if (k === "opacity") {
        const pct = Math.round(video.opacity * 100);
        inp.value = String(pct);
        inp.closest(".vid-row").querySelector(".vid-head span:last-child").textContent = pct + "%";
      } else if (k === "layer") {
        inp.value = String(video.layer);
        inp.closest(".vid-row").querySelector(".vid-head span:last-child").textContent = video.layer === 1000 ? "Top" : video.layer === 0 ? "Bottom" : "";
      } else if (k.startsWith("crop")) {
        const idx = parseInt(k.slice(4), 10);
        inp.value = String(Number(((video.crop && video.crop[idx]) || 0).toFixed(1)));
      } else if (k !== "rx" && k !== "ry" && k !== "rz") {
        inp.value = String(Number(video[k].toFixed(2)));
      }
    }
  }
  const scrEl = document.getElementById("script-src"), scrBtn = document.getElementById("script-compile");
  scrEl.disabled = locked; scrBtn.disabled = locked;
  if (script && document.activeElement !== scrEl) scrEl.value = script.source || "";
  const netPatch = document.getElementById("net-patch"), netMsg = document.getElementById("net-msg");
  netPatch.disabled = locked; netMsg.disabled = locked;
  if (network) {
    if (document.activeElement !== netPatch) netPatch.value = network.patch === null ? "" : String(network.patch);
    if (document.activeElement !== netMsg) netMsg.value = network.customString || "";
  }
}

document.getElementById("script-compile").addEventListener("click", () => {
  if (!canEditShow()) return;
  const cid = inspCueId || qlabSel[0];
  if (!cid) return;
  post("/script/" + encodeURIComponent(cid) + "?compile=1&source=" + encodeURIComponent(document.getElementById("script-src").value), "Script");
});
document.getElementById("script-src").addEventListener("keydown", ev => {
  if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) {
    ev.preventDefault(); ev.stopPropagation();
    document.getElementById("script-compile").click();
  }
});
document.getElementById("net-patch").addEventListener("change", () => {
  if (!canEditShow()) return;
  const cid = inspCueId || qlabSel[0];
  const p = parseInt(document.getElementById("net-patch").value, 10);
  if (cid && Number.isInteger(p) && p >= 1 && p <= 64) {
    post("/network/" + encodeURIComponent(cid) + "?patch=" + p, "Network");
  }
});
document.getElementById("net-msg").addEventListener("change", () => {
  if (!canEditShow()) return;
  const cid = inspCueId || qlabSel[0];
  if (cid) {
    post("/network/" + encodeURIComponent(cid) + "?customString=" + encodeURIComponent(document.getElementById("net-msg").value), "Network");
  }
});
document.getElementById("net-msg").addEventListener("keydown", ev => {
  if (ev.key === "Enter") { ev.preventDefault(); ev.stopPropagation(); document.getElementById("net-msg").blur(); }
});

// ---------------------------------------------------------------- waveform
let wSel = null, wRecvAt = 0;          // last selected-cue info and when it arrived
let wKey = null, wData = null, wRetry = null;
const waveCache = new Map();          // waveKey -> waveform data (kept for the page's lifetime)
let rowById = new Map();
// cues with the same file and the same start/end share one waveform
function waveKey(c) { return c && c.hasMedia ? c.mediaKey : null; }
function updateWave(sel) {
  wSel = sel || null; wRecvAt = performance.now();
  const nameEl = document.getElementById("wave-name");
  nameEl.textContent = nameEl.title = sel ? ((sel.number ? sel.number + "  " : "") + (sel.name || "")) : "Waveform";
  const key = waveKey(sel) || (sel ? "no media" : "no cue");
  if (key === wKey) return;
  wKey = key; wData = null; clearTimeout(wRetry);
  if (!sel) setMsg("No cue selected");
  else if (!sel.hasMedia) setMsg("No media file");
  else if (waveCache.has(key)) { wData = waveCache.get(key); setMsg(""); }
  else { setMsg("Loading waveform ..."); loadWave(key, sel.id); }
}
// load the other cues' waveforms quietly in the background, one at a time
let prefetching = false;
async function prefetchWaves() {
  if (prefetching) return;
  prefetching = true;
  try {
    for (const c of rowById.values()) {
      const key = waveKey(c);
      if (!key || waveCache.has(key)) continue;
      const res = await fetch(api("/waveform/" + encodeURIComponent(c.id)), {cache: "no-store"});
      if (!res.ok) continue;
      const d = await res.json();
      if (d.status === "ok") waveCache.set(key, d);
      else if (d.status === "pending") { setTimeout(() => { prefetching = false; prefetchWaves(); }, 500); return; }
    }
  } catch (e) {}
  prefetching = false;
}
async function loadWave(key, id) {
  if (waveCache.has(key)) { wData = waveCache.get(key); setMsg(""); return; }   // came in for another cue
  try {
    const res = await fetch(api("/waveform/" + encodeURIComponent(id)), {cache: "no-store"});
    if (key !== wKey) return;
    const d = res.ok ? await res.json() : {status: "pending"};
    if (key !== wKey) return;
    if (d.status === "ok") { waveCache.set(key, d); wData = d; setMsg(""); }
    else if (d.status === "error") setMsg(d.message || "No waveform");
    else wRetry = setTimeout(() => loadWave(key, id), 400);
  } catch (e) {
    if (key === wKey) wRetry = setTimeout(() => loadWave(key, id), 1000);
  }
}
function setMsg(t) { document.getElementById("wave-msg").textContent = t; }

// position inside the cue in seconds, moving smoothly between two polls
function wavePos() {
  if (!wSel) return 0;
  let e = typeof wSel.elapsed === "number" ? wSel.elapsed : 0;
  if (wSel.running && !wSel.paused && !wSel.wait && lost === null) e += (performance.now() - wRecvAt) / 1000;
  const dur = typeof wSel.duration === "number" && wSel.duration > 0 ? wSel.duration : null;
  return dur ? Math.min(e, dur) : e;
}

function frame() {
  tickRows();
  if (view.wave) drawWave();
  requestAnimationFrame(frame);
}
function drawWave() {
  const cv = document.getElementById("wave-canvas");
  const dpr = (window.devicePixelRatio || 1) * view.scale;
  const W = Math.round(cv.clientWidth * dpr), H = Math.round(cv.clientHeight * dpr);
  if (cv.width !== W || cv.height !== H) { cv.width = W; cv.height = H; }
  const g = cv.getContext("2d");
  g.clearRect(0, 0, W, H);
  const tEl = document.getElementById("wave-time");
  if (!wSel) { tEl.textContent = ""; return; }

  const pos = wavePos();
  const dur = typeof wSel.duration === "number" ? wSel.duration : 0;
  tEl.textContent = fmt(pos) + "  -" + fmt(Math.max(dur - pos, 0));

  const mid = H / 2;
  let frac = 0;
  if (wData) {                             // without a waveform there is a message here instead
    g.fillStyle = waveColors.line; g.fillRect(0, Math.round(mid), W, Math.max(1, Math.round(dpr)));   // centre line
    const len = (wData.end - wData.start) || 1;
    frac = Math.max(0, Math.min(1, pos * (wSel.rate || 1) / len));
    const P = wData.peaks, n = P.length, playedX = frac * W;
    for (let x = 0; x < W; x++) {
      const i0 = Math.floor(x * n / W), i1 = Math.max(Math.floor((x + 1) * n / W), i0 + 1);
      let m = 0;
      for (let i = i0; i < i1 && i < n; i++) if (P[i] > m) m = P[i];
      const h = Math.max(1, (m / 255) * (mid - 4 * dpr));
      g.fillStyle = x < playedX ? waveColors.played : waveColors.rest;
      g.fillRect(x, mid - h, 1, h * 2);
    }
  } else if (dur > 0) {
    frac = Math.max(0, Math.min(1, pos / dur));
  }
  if (wData || dur > 0) {                  // playhead
    const x = Math.round(frac * (W - 2 * dpr));
    g.fillStyle = waveColors.pos; g.fillRect(x, 0, Math.max(2, Math.round(2 * dpr)), H);
  }
}

// ---------------------------------------------------------------- seek (tap in the waveform)
// Never remembered: every page load starts with Seek off.
let seekOn = false;
function applySeek() {
  document.getElementById("t-seek").classList.toggle("on", seekOn);
  document.getElementById("wave-panel").classList.toggle("seek-on", seekOn);
}
document.getElementById("t-seek").addEventListener("click", () => {
  seekOn = !seekOn; applySeek();
});
document.getElementById("wave-canvas").addEventListener("pointerdown", ev => {
  if (!seekOn || !wSel || !wData || lost !== null) return;
  ev.preventDefault();
  const r = ev.currentTarget.getBoundingClientRect();
  const frac = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
  const t = frac * (wData.end - wData.start) / (wSel.rate || 1);
  // show the jump at once; the next poll confirms it
  wSel = Object.assign({}, wSel, {elapsed: t, wait: null}); wRecvAt = performance.now();
  post("/seek/" + encodeURIComponent(wSel.id) + "?t=" + t.toFixed(3), "Seek");
});

// ---------------------------------------------------------------- view settings (kept in the browser)
// sun and moon, divided by a diagonal line
document.getElementById("t-theme").innerHTML = '<svg class="icon" viewBox="0 0 24 24"><path d="M21 3L3 21"/><circle cx="6.5" cy="6.5" r="2.2"/><path d="M6.5 1.5v1.3M6.5 10.2v1.3M1.5 6.5h1.3M10.2 6.5h1.3M3 3l.9.9M9.1 9.1l.9.9M3 10l.9-.9M9.1 3.9L10 3"/><path d="M22 17.9A4.5 4.5 0 1 1 17.1 13a3.5 3.5 0 0 0 4.9 4.9z"/></svg>';
let waveColors = {};                  // the canvas cannot use CSS variables itself
const PANEL_KEYS = ["notes", "wave", "levels", "video", "script", "network", "cuelist", "transport", "selected"];
const view = Object.assign({notes: false, wave: true, levels: true, video: true, script: true, network: true, cuelist: true, transport: true, selected: false, expandList: false, scale: 1, theme: null},
                           JSON.parse(localStorage.getItem("qlabRemoteView") || "{}"));
const FS_ENTER_SVG = '<svg class="icon" viewBox="0 0 24 24"><path d="M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5"/></svg>';
const FS_EXIT_SVG  = '<svg class="icon" viewBox="0 0 24 24"><path d="M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5"/></svg>';
function isSelectedPanelFs() {
  const p = document.getElementById("selected-panel");
  return document.fullscreenElement === p || p.classList.contains("is-fs");
}
function syncSelectedFsBtn() {
  const btn = document.getElementById("selected-fs");
  const fs = isSelectedPanelFs();
  btn.innerHTML = fs ? FS_EXIT_SVG : FS_ENTER_SVG;
  btn.title = fs ? "Exit fullscreen" : "Enter fullscreen";
  btn.setAttribute("aria-label", btn.title);
}
function fitSelectedText() {
  const panel = document.getElementById("selected-panel");
  const txt = document.getElementById("selected-text");
  if (!panel || !txt || panel.classList.contains("hidden")) return;
  const cs = getComputedStyle(panel);
  const padX = parseFloat(cs.paddingLeft) + parseFloat(cs.paddingRight) + 28;
  const padY = parseFloat(cs.paddingTop) + parseFloat(cs.paddingBottom) + 12;
  const availW = Math.max(40, panel.clientWidth - padX);
  const availH = Math.max(24, panel.clientHeight - padY);
  let lo = 12, hi = Math.min(340, Math.floor(availH));
  if (hi < lo) hi = lo;
  txt.style.fontSize = hi + "px";
  if (txt.scrollWidth > availW || txt.offsetHeight > availH) {
    while (lo < hi) {
      const mid = Math.ceil((lo + hi) / 2);
      txt.style.fontSize = mid + "px";
      if (txt.scrollWidth <= availW && txt.offsetHeight <= availH) lo = mid;
      else hi = mid - 1;
    }
    txt.style.fontSize = lo + "px";
  }
}
function contrastOnHex(hex) {
  const m = String(hex || "").match(/^#?([0-9a-f]{6})$/i);
  if (!m) return "#fff";
  const n = parseInt(m[1], 16);
  const r = (n >> 16) & 255, g = (n >> 8) & 255, b = n & 255;
  return (0.299 * r + 0.587 * g + 0.114 * b) > 150 ? "#111" : "#fff";
}
function updateSelectedPanel(st) {
  const panel = document.getElementById("selected-panel");
  const txt = document.getElementById("selected-text");
  if (!panel || !txt) return;
  let cue = null;
  if (st) {
    if (Date.now() - pendingAt < 600 && rowById.has(pendingSel)) cue = rowById.get(pendingSel);
    else if (st.sel && (st.sel.name || st.sel.number)) cue = st.sel;
    else if (Array.isArray(st.selectedIds) && st.selectedIds.length && rowById.has(st.selectedIds[0])) cue = rowById.get(st.selectedIds[0]);
    else if (st.playheadId && rowById.has(st.playheadId)) cue = rowById.get(st.playheadId);
  }
  const full = cue && cue.id && rowById.has(cue.id) ? rowById.get(cue.id) : cue;
  const num = String((full && full.number) || (cue && cue.number) || "").trim();
  const name = String((full && full.name) || (cue && cue.name) || "").trim();
  const col = cueColor((full && full.color) || (cue && cue.color) || "");
  if (num || name) {
    const frag = document.createDocumentFragment();
    if (num) {
      const sp = el("span", "sel-num");
      sp.textContent = num;
      frag.appendChild(sp);
    }
    frag.appendChild(document.createTextNode(name || "\u2014"));
    txt.replaceChildren(frag);
  } else {
    txt.textContent = "No cue selected";
  }
  if (col) {
    panel.style.background = col;
    panel.style.borderColor = "rgba(255,255,255,0.28)";
    txt.style.color = contrastOnHex(col);
  } else {
    panel.style.background = "";
    panel.style.borderColor = "";
    txt.style.color = "";
  }
  if (view.selected) requestAnimationFrame(fitSelectedText);
}
const MAX_WIDTH = 1000, WIDE = 900;
const systemLight = matchMedia("(prefers-color-scheme: light)");
// theme: "light"/"dark" once chosen here, null = same as the system (also when that changes)
function isLight() { return view.theme ? view.theme === "light" : systemLight.matches; }
systemLight.addEventListener("change", () => applyView());
function applyView() {
  const app = document.getElementById("app");
  app.style.zoom = view.scale;
  app.style.setProperty("--zoom", view.scale);        // vw units ignore the zoom
  app.style.maxWidth = (MAX_WIDTH / view.scale) + "px";      // keep filling the screen width
  document.getElementById("notes-panel").classList.toggle("hidden", !view.notes);
  document.getElementById("wave-panel").classList.toggle("hidden", !view.wave);
  document.querySelector(".buttons").classList.toggle("hidden", !view.transport);
  document.getElementById("list-box").classList.toggle("hidden", !view.cuelist);
  document.querySelector(".info").classList.toggle("hidden", !view.cuelist);
  const selPanel = document.getElementById("selected-panel");
  selPanel.classList.toggle("hidden", !view.selected);
  if (!view.selected && isSelectedPanelFs()) {
    selPanel.classList.remove("is-fs");
    if (document.fullscreenElement === selPanel && document.exitFullscreen) document.exitFullscreen().catch(() => {});
    syncSelectedFsBtn();
  }
  document.getElementById("list").classList.toggle("expanded", !!view.expandList);
  const expBtn = document.getElementById("t-expand");
  expBtn.classList.toggle("on", !!view.expandList);
  expBtn.textContent = view.expandList ? "Collapse Cuelist" : "Expand Cuelist";
  document.getElementById("t-all").classList.toggle("on", PANEL_KEYS.every(k => view[k]));
  document.getElementById("t-notes").classList.toggle("on", view.notes);
  document.getElementById("t-wave").classList.toggle("on", view.wave);
  document.getElementById("t-levels").classList.toggle("on", view.levels);
  document.getElementById("t-video").classList.toggle("on", view.video);
  document.getElementById("t-script").classList.toggle("on", view.script);
  document.getElementById("t-network").classList.toggle("on", view.network);
  document.getElementById("t-cuelist").classList.toggle("on", view.cuelist);
  document.getElementById("t-transport").classList.toggle("on", view.transport);
  document.getElementById("t-selected").classList.toggle("on", view.selected);
  if (lastState) { updateInspector(lastState.sel); updateSelectedPanel(lastState); }
  else if (view.selected) requestAnimationFrame(fitSelectedText);
  document.getElementById("t-scale").textContent = Math.round(view.scale * 100) + "%";
  document.documentElement.classList.toggle("light", isLight());
  document.getElementById("t-theme").title = "Switch to " + (isLight() ? "dark" : "light") + " mode";
  const css = getComputedStyle(document.documentElement);
  for (const k of ["line", "rest", "played", "pos"]) waveColors[k] = css.getPropertyValue("--wave-" + k).trim();
  localStorage.setItem("qlabRemoteView", JSON.stringify(view));
  applyWidth();
}
function applyWidth() {
  const width = Math.min(document.documentElement.clientWidth, MAX_WIDTH) / view.scale;
  if (narrow !== width < 560 || wide !== width >= WIDE) rowsKey = null;
  narrow = width < 560; wide = width >= WIDE;
  document.getElementById("list").classList.toggle("wide", wide);
  document.getElementById("list").classList.toggle("narrow", narrow);
  document.getElementById("app").classList.toggle("small", narrow);
  if (view.selected) requestAnimationFrame(fitSelectedText);
}
window.addEventListener("resize", applyWidth);
if (typeof ResizeObserver !== "undefined") {
  new ResizeObserver(() => { if (view.selected) fitSelectedText(); }).observe(document.getElementById("selected-panel"));
}
document.addEventListener("fullscreenchange", () => { syncSelectedFsBtn(); requestAnimationFrame(fitSelectedText); });
document.addEventListener("keydown", ev => {
  if (ev.key === "Escape" && document.getElementById("selected-panel").classList.contains("is-fs")) {
    document.getElementById("selected-panel").classList.remove("is-fs");
    syncSelectedFsBtn();
    requestAnimationFrame(fitSelectedText);
  }
});
function onTap(id, fn) { document.getElementById(id).addEventListener("click", fn); }
onTap("t-expand", () => { view.expandList = !view.expandList; applyView(); });
onTap("t-all", () => { const next = !PANEL_KEYS.every(k => view[k]); for (const k of PANEL_KEYS) view[k] = next; applyView(); });
onTap("t-notes", () => { view.notes = !view.notes; applyView(); });
onTap("t-wave", () => { view.wave = !view.wave; applyView(); });
onTap("t-levels", () => { view.levels = !view.levels; applyView(); });
onTap("t-video", () => { view.video = !view.video; applyView(); });
onTap("t-script", () => { view.script = !view.script; applyView(); });
onTap("t-network", () => { view.network = !view.network; applyView(); });
onTap("t-cuelist", () => { view.cuelist = !view.cuelist; applyView(); });
onTap("t-transport", () => { view.transport = !view.transport; applyView(); });
onTap("t-selected", () => { view.selected = !view.selected; applyView(); });
onTap("selected-fs", async () => {
  const panel = document.getElementById("selected-panel");
  if (isSelectedPanelFs()) {
    panel.classList.remove("is-fs");
    if (document.fullscreenElement === panel && document.exitFullscreen) {
      try { await document.exitFullscreen(); } catch {}
    }
  } else {
    if (panel.requestFullscreen) {
      try {
        await panel.requestFullscreen();
      } catch {
        panel.classList.add("is-fs");
      }
    } else {
      panel.classList.add("is-fs");
    }
  }
  syncSelectedFsBtn();
  requestAnimationFrame(fitSelectedText);
});
document.getElementById("notes").addEventListener("dblclick", () => {
  if (editingNotes || lost !== null || !canEditShow()) return;
  const cid = (lastState && lastState.sel && lastState.sel.id) || qlabSel[0];
  if (!cid) { toast("No cue selected"); return; }
  const box = document.getElementById("notes");
  const initial = (lastState && lastState.notes) || "";
  editingNotes = true;
  const ta = el("textarea", "notes-edit");
  ta.value = initial;
  box.replaceChildren(ta);
  ta.focus();
  let done = false;
  function finish(save) {
    if (done) return;
    done = true;
    editingNotes = false;
    const val = ta.value;
    box.textContent = save ? val : initial;
    if (!save || val === initial) return;
    post("/edit/" + encodeURIComponent(cid) + "?field=notes&value=" + encodeURIComponent(val), "Notes");
  }
  ta.addEventListener("keydown", ev => {
    if (ev.key === "Enter" && (ev.metaKey || ev.ctrlKey)) { ev.preventDefault(); ev.stopPropagation(); finish(true); }
    else if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); finish(false); }
  });
  ta.addEventListener("blur", () => finish(true));
});
onTap("t-theme", () => {
  const next = isLight() ? "dark" : "light";
  view.theme = next === (systemLight.matches ? "light" : "dark") ? null : next;
  applyView();
});
onTap("t-smaller", () => { view.scale = Math.max(0.5, Math.round((view.scale - 0.1) * 10) / 10); applyView(); });
onTap("t-bigger", () => { view.scale = Math.min(1.5, Math.round((view.scale + 0.1) * 10) / 10); applyView(); });
applyView();
requestAnimationFrame(frame);

async function poll() {
  const asked = ws;
  const abort = new AbortController();               // without Wi-Fi a request can hang for a minute
  const timer = setTimeout(() => abort.abort(), 2500);
  let st = null, locked = false;
  try {
    const res = await fetch(api("/state"), {cache: "no-store", signal: abort.signal});
    locked = res.status === 401;
    if (!locked) {
      st = await res.json();
      serverNow = st.now; serverNowAt = performance.now();
    }
  } catch (e) {}
  clearTimeout(timer);
  setTimeout(poll, locked ? 500 : 200);
  if (locked) showLogin(true); else if (st) showLogin(false);
  if (!st) {
    setLost("No connection to the Mac");
    panicking = false; showPanic();
  } else if (asked === ws) {          // else: the user switched in the meantime
    if (!wsFixed && st.closed && st.workspaces.length) ws = "";      // remembered one is not open: ask again
    else {
      if (!wsFixed && st.workspaceId && st.connected) setWorkspace(st.workspaceId);
      // count from when QLab was asked, not from when the answer got here
      render(st, performance.now() - (st.age || 0) * 1000);
    }
  }
}
poll();

// click / tap on a row selects that cue in QLab
// select a cue in QLab; shown at once, QLab's own selection takes over after a moment
function selectCue(id) {
  if (readOnly) { toast("Selection not sent: view only"); return; }
  pendingSel = id; pendingAt = Date.now(); rowsKey = null;
  for (const o of document.querySelectorAll("#rows .row, #rows .cart-tile")) {
    o.classList.toggle("selected", o.dataset.id === id);
    o.classList.remove("selected-inside");
  }
  post("/select/" + encodeURIComponent(id), "Selection");
  if (rowById.has(id)) updateWave(rowById.get(id));   // waveform at once
  if (lastState) { updateSelectedPanel(lastState); updatePauseBtn(lastState); }      // confidence monitor & pause label at once
}
// Selecting moves QLab's playhead, so a finger only counts when it taps: not when it scrolls, and
// not when it stops a list that is still moving. The mouse acts at once.
let scrolledAt = 0;
document.addEventListener("scroll", () => { scrolledAt = Date.now(); press = null; }, true);
function tapRow(id, fold) { if (fold) toggleFold(id); else selectCue(id); }
document.getElementById("rows").addEventListener("pointerdown", ev => {
  const t = ev.target.nodeType === 1 ? ev.target : ev.target.parentElement;
  if (t && t.closest(".inline-edit")) return;
  const r = t && t.closest(".row");
  press = null;
  if (!r || !r.dataset.id || !ev.isPrimary) return;
  const id = r.dataset.id, fold = !!t.closest(".c-fold");
  if (ev.pointerType === "mouse") { ev.preventDefault(); if (ev.button === 0) tapRow(id, fold); return; }
  if (Date.now() - scrolledAt < 150) return;
  press = {id, fold, pointer: ev.pointerId, x: ev.clientX, y: ev.clientY, at: Date.now()};
});
document.addEventListener("pointerup", ev => {
  const p = press;
  if (!p || ev.pointerId !== p.pointer) return;
  press = null;
  if (Math.hypot(ev.clientX - p.x, ev.clientY - p.y) < 10) tapRow(p.id, p.fold);
});
document.addEventListener("pointercancel", () => { press = null; });

function startEdit(cell, cid, field) {
  if (editing || lost !== null || !canEditShow()) return;
  const c = rowById.get(cid);
  if (!c) return;
  const isTime = field === "duration" || field === "preWait" || field === "postWait";
  const initial = isTime ? (typeof c[field] === "number" ? fmt(c[field]) : "") : (c[field] || "");
  const inp = el("input", "inline-edit");
  inp.type = "text";
  inp.value = initial;
  editing = {cid, field};
  cell.replaceChildren(inp);
  inp.focus();
  inp.select();
  let done = false;
  function finish(save) {
    if (done) return;
    done = true;
    if (!save || inp.value === initial) { stopEdit(true); return; }
    let val = inp.value;
    if (isTime) {
      const parsed = parseTime(val);
      if (parsed === null) { toast("Invalid time"); stopEdit(true); return; }
      val = String(parsed);
    }
    stopEdit(true);
    post("/edit/" + encodeURIComponent(cid) + "?field=" + encodeURIComponent(field) + "&value=" + encodeURIComponent(val), "Edit");
  }
  inp.addEventListener("keydown", ev => {
    if (ev.key === "Enter") { ev.preventDefault(); ev.stopPropagation(); finish(true); }
    else if (ev.key === "Escape") { ev.preventDefault(); ev.stopPropagation(); finish(false); }
  });
  inp.addEventListener("blur", () => finish(true));
}
document.getElementById("rows").addEventListener("dblclick", ev => {
  const t = ev.target.nodeType === 1 ? ev.target : ev.target.parentElement;
  const cell = t && t.closest("[data-field]"), r = t && t.closest(".row");
  if (!cell || !r || !r.dataset.id || t.closest(".inline-edit") || t.closest(".c-fold")) return;
  ev.preventDefault();
  startEdit(cell, r.dataset.id, cell.dataset.field);
});

function updatePauseBtn(st) {
  const b = document.getElementById("pause");
  if (!b) return;
  let cue = null;
  if (st) {
    if (Date.now() - pendingAt < 600 && rowById.has(pendingSel)) cue = rowById.get(pendingSel);
    else if (st.sel && st.sel.id && rowById.has(st.sel.id)) cue = rowById.get(st.sel.id);
    else if (Array.isArray(st.selectedIds) && st.selectedIds.length && rowById.has(st.selectedIds[0])) cue = rowById.get(st.selectedIds[0]);
    else if (st.sel) cue = st.sel;
  }
  const paused = !!(cue && cue.paused);
  b.textContent = paused ? "RESUME" : "PAUSE";
  b.classList.toggle("is-resume", paused);
  b.title = paused ? "Resume selected cue (P)" : "Pause selected cue (P)";
}
function fire(id) {
  const label = {go: "GO", toggle_pause: "Pause/Resume", panic: "PANIC", preview: "Preview", prev: "Previous", next: "Next"}[id];
  post("/cmd/" + id + "?list=" + encodeURIComponent(listId || ""), label).then(ok => {
    if (id === "panic" && ok) { panicSentAt = performance.now(); showPanic(); setTimeout(showPanic, 750); }
  });
}
for (const [id, cmd] of [["go", "go"], ["pause", "toggle_pause"], ["panic", "panic"], ["preview", "preview"], ["prev", "prev"], ["next", "next"]]) {
  const b = document.getElementById(id);
  b.addEventListener("pointerdown", ev => {
    ev.preventDefault();
    b.classList.add("down");
    fire(cmd);
  });
  for (const t of ["pointerup", "pointerleave", "pointercancel"])
    b.addEventListener(t, () => b.classList.remove("down"));
}

// ---------------------------------------------------------------- keyboard
// Space = GO, Esc = PANIC, Up/Down = selection. Holding a key does not repeat GO/PANIC.
function flash(id) {
  const b = document.getElementById(id);
  b.classList.add("down"); setTimeout(() => b.classList.remove("down"), 120);
}
function moveSelection(step) {
  if (!rowOrder.length || lost !== null) return;
  const cur = Date.now() - pendingAt < 600 ? pendingSel : qlabSel[0];
  const group = hiddenIn.get(cur);    // selection inside a folded group: continue from the group's row
  if (group && step < 0) { selectCue(group); return; }
  let i = rowOrder.indexOf(group || cur);
  if (group && i === rowOrder.length - 1) return;
  i = i < 0 ? (step > 0 ? 0 : rowOrder.length - 1) : Math.max(0, Math.min(rowOrder.length - 1, i + step));
  selectCue(rowOrder[i]);
  const r = document.querySelector('#rows .row[data-id="' + CSS.escape(rowOrder[i]) + '"]');
  if (r) r.scrollIntoView({block: "nearest"});
}
document.addEventListener("keydown", ev => {
  if (ev.target && ev.target.closest("input, textarea")) return;
  if (ev.metaKey || ev.ctrlKey || ev.altKey) return;      // leave browser shortcuts alone
  if (loginShown()) return;            // typing the passcode: a space is not a GO
  const open = menus.find(m => m.isOpen());
  if (open) {                          // keys only close the menu: Esc must not be a PANIC here
    ev.preventDefault(); open.show(false);
  } else if (quitAsked() && ev.key === "Escape") {
    ev.preventDefault(); if (!ev.repeat) askQuit(false);
  } else if (ev.code === "Space" || ev.key === " ") {
    ev.preventDefault();
    if (!ev.repeat) { flash("go"); fire("go"); }
  } else if (ev.key === "Escape") {
    ev.preventDefault();
    if (!ev.repeat) { flash("panic"); fire("panic"); }
  } else if (ev.key === "ArrowUp" || ev.key === "ArrowDown") {
    ev.preventDefault();
    moveSelection(ev.key === "ArrowUp" ? -1 : 1);
  } else if (ev.key === "v" || ev.key === "V") {
    ev.preventDefault();
    if (!ev.repeat) { flash("preview"); fire("preview"); }
  } else if (ev.key === "c" || ev.key === "C") {
    ev.preventDefault();
    if (!ev.repeat && canEditShow()) fire("cycle_continue");
  } else if (ev.key === "f" || ev.key === "F") {
    ev.preventDefault();
    if (!ev.repeat && canEditShow()) fire("toggle_flag");
  } else if (ev.key === "p" || ev.key === "P") {
    ev.preventDefault();
    if (!ev.repeat) { flash("pause"); fire("toggle_pause"); }
  }
});
</script>
</body></html>
"""


# ---------------------------------------------------------------- HTTP

EDIT_FIELDS = {"name", "number", "duration", "preWait", "postWait", "notes",
               "playCount", "infiniteLoop", "rate", "preservePitch", "stopTargetWhenDone"}


VIDEO_PROPS = {"opacity", "layer", "translation/x", "translation/y", "scale/x", "scale/y",
               "rotate/x", "rotate/y", "rotate/z", "resetRotation", "crop"}


def set_script_source(qlab, cid, source):
    """Set and compile a Script cue via AppleScript when QLab is local."""
    if qlab.host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("Script editing requires QLab on the same Mac")
    script = (
        'on run argv\n'
        '  set cid to item 1 of argv\n'
        '  set src to item 2 of argv\n'
        '  tell application id "com.figure53.QLab.5" to tell front workspace\n'
        '    set c to cue id cid\n'
        '    set script source of c to src\n'
        '    compile c\n'
        '  end tell\n'
        'end run\n'
    )
    res = subprocess.run(["osascript", "-", cid, source], input=script, text=True,
                         capture_output=True, timeout=5)
    if res.returncode != 0:
        raise ValueError((res.stderr or "AppleScript error").strip())


def edit_cue(qlab, poller, cid, field, value):
    """Update a single editable cue field in QLab and mark it for immediate refresh."""
    qlab.send(f"/cue_id/{cid}/{field}", value)
    poller.invalidate_static(cid)


def cycle_continue_mode(qlab, poller):
    """Cycle the selected cue(s)' continueMode: 0 (none) -> 1 (auto-continue) -> 2 (auto-follow) -> 0."""
    selected = (qlab.request("/selectedCues") or {}).get("data") or []
    cids = [s.get("uniqueID") for s in selected if s.get("uniqueID")]
    if not cids:
        return
    cur = (qlab.request(f"/cue_id/{cids[0]}/continueMode") or {}).get("data")
    if cur is None:
        raise NotSent("QLab is not answering")
    nxt = (int(cur) + 1) % 3
    for cid in cids:
        qlab.send(f"/cue_id/{cid}/continueMode", nxt)
        poller.invalidate_static(cid)


def seek(qlab, cid, t):
    """Jump cue <cid> to t seconds of its audio or video.

    loadActionAt instead of loadAt, because loadAt counts the pre-wait as part of the time.

    Found by testing QLab 5.4: loadAt is ignored on a running cue, and also when it arrives
    less than ~20 ms after a pause; an identical message sent twice in a row gets no second
    reply. So: pause -> wait until paused + 30 ms -> loadAt -> check (alternating queries)
    until the time arrived, retry once -> resume. Gap ~50 ms. A cue that was running is
    always resumed, even if QLab does not confirm a step."""
    def get(field):
        return (qlab.request(f"/cue_id/{cid}/{field}") or {}).get("data")

    if not (get("isRunning") is True and get("isPaused") is not True):
        qlab.send(f"/cue_id/{cid}/loadActionAt", t)         # stopped/paused: just load at that time
        return
    qlab.send(f"/cue_id/{cid}/pause")
    try:
        deadline = time.monotonic() + 0.5
        while get("isPaused") is not True and time.monotonic() < deadline:
            get("isRunning")                            # alternate so no query repeats
        time.sleep(0.03)
        for _ in range(2):
            qlab.send(f"/cue_id/{cid}/loadActionAt", t)
            deadline = time.monotonic() + 0.25
            while time.monotonic() < deadline:
                e = get("actionElapsed")
                if e is not None and abs(e - t) < 0.25:
                    return
                get("isPaused")                         # alternate so no query repeats
    finally:
        qlab.send(f"/cue_id/{cid}/resume")


class WebLogin:
    """Optional passcode for the web page (--web-passcode). A browser that sent the right one gets
    a cookie with a random token, which is valid until the server stops."""

    def __init__(self, passcode, port):
        self.passcode = None if passcode is None else os.fsencode(passcode)
        self.cookie = f"qlab_remote_{port}={secrets.token_urlsafe(32)}"     # cookies are shared by all ports
        self.lock = threading.Lock()
        self.wrong = {}      # address -> (wrong tries, time of the last one)

    def allowed(self, cookies):
        if self.passcode is None:
            return True
        return any(hmac.compare_digest(c.strip().encode("utf-8", "replace"), self.cookie.encode())
                   for c in (cookies or "").split(";"))

    def attempt(self, address, passcode):
        """None if the passcode is right, else (HTTP status, message)."""
        with self.lock:
            now = time.monotonic()
            self.wrong = {a: w for a, w in self.wrong.items() if now - w[1] < LOGIN_WAIT}
            tries, last = self.wrong.get(address, (0, now))
            if tries >= LOGIN_TRIES:
                return 429, f"Too many tries. Wait {int(LOGIN_WAIT - (now - last)) + 1} s."
            if self.passcode is None or hmac.compare_digest(passcode, self.passcode):
                self.wrong.pop(address, None)
                return None
            self.wrong[address] = (tries + 1, now)
            return 403, "Wrong passcode"


def make_handler(hub, waveforms, login, mgr=None):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):   # keep the console quiet
            pass

        def _send(self, code, body=b"", ctype="text/plain; charset=utf-8", cookie=None):
            self.send_response(code)
            if cookie:
                self.send_header("Set-Cookie", cookie + "; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict")
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _parse(self):
            """(path, last part of the path, query parameters)"""
            url = urlsplit(self.path)
            query = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
            return url.path, url.path.rsplit("/", 1)[-1], query

        def _login(self):
            try:
                size = int(self.headers.get("Content-Length", ""))
            except ValueError:
                size = -1
            if not 0 <= size <= 1000:
                self._send(400, b"bad passcode")
                return
            problem = login.attempt(self.client_address[0], self.rfile.read(size))
            if problem:
                self._send(problem[0], problem[1].encode("utf-8"))
            else:
                self._send(204, cookie=login.cookie)

        def do_GET(self):
            path, name, query = self._parse()
            if path in ("/", "/index.html"):            # the page itself holds nothing from QLab
                self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            elif not login.allowed(self.headers.get("Cookie")):
                self._send(401, b"log in first")
            elif path == "/state":
                state = dict(hub.state(query.get("ws")), now=time.monotonic())
                if mgr:
                    state.update(mgr.info())
                self._send(200, json.dumps(state).encode("utf-8"), "application/json")
            elif path.startswith("/waveform/"):
                w = hub.get(query.get("ws"))
                media = w.poller.media_of(name) if w and CUE_ID_RE.fullmatch(name) else None
                if not media or not media["file"]:      # only files QLab named for a selected cue
                    self._send(404, b"no media")
                    return
                body = json.dumps(waveforms.get(media)).encode("utf-8")
                self._send(200, body, "application/json")
            else:
                self._send(404, b"not found")

        def do_POST(self):
            path, name, query = self._parse()
            if path == "/login":
                self._login()
                return
            if path.startswith("/port/") and mgr:
                if not login.allowed(self.headers.get("Cookie")):
                    self._send(401, b"log in first")
                    return
                try:
                    new_port = int(name)
                except ValueError:
                    self._send(400, b"bad port")
                    return
                if not 1024 <= new_port <= 65535:
                    self._send(400, b"choose a port between 1024 and 65535")
                    return
                try:
                    mgr.change_port(new_port)
                except OSError as e:
                    if e.errno == errno.EADDRINUSE:
                        self._send(409, f"Port {new_port} is already in use".encode("utf-8"))
                    else:
                        self._send(400, (e.strerror or str(e)).encode("utf-8"))
                    return
                self._send(200, json.dumps({"port": new_port}).encode("utf-8"), "application/json")
                return
            if path == "/quit" and mgr:
                if not login.allowed(self.headers.get("Cookie")):
                    self._send(401, b"log in first")
                    return
                self._send(200, b"stopping")
                mgr.stop()
                return
            if not login.allowed(self.headers.get("Cookie")):
                self._send(401, b"log in first")
                return
            action = path[:-len(name)] if name else path
            if action not in ("/seek/", "/select/", "/go/", "/cmd/", "/list/", "/edit/", "/level/", "/video/", "/script/", "/network/") or (
                    action == "/cmd/" and name not in COMMANDS and name != "cycle_continue"):
                self._send(404, b"not found")
                return
            if action != "/cmd/" and not CUE_ID_RE.fullmatch(name):
                self._send(400, b"bad cue id")
                return
            # "at": when the button was pressed, on this server's clock (from "now" in /state).
            # After a Wi-Fi gap old requests arrive all at once; they must not be carried out.
            try:
                deadline = float(query["at"]) + COMMAND_EXPIRES
            except (KeyError, ValueError):
                self._send(400, b"no time given, reload the page")
                return
            if not 0 < deadline - time.monotonic() < 2 * COMMAND_EXPIRES:
                self._send(503, b"it took too long to arrive")
                return
            w = hub.get(query.get("ws"))
            if w is None:
                self._send(409, b"workspace not open")
                return
            t = query.get("t", "")
            if action == "/seek/" and not (re.fullmatch(r"[0-9]+(\.[0-9]+)?", t) and w.poller.media_of(name)):
                self._send(400, b"bad seek")
                return
            edit_field = query.get("field", "")
            edit_val = query.get("value", "")
            if action == "/edit/":
                if edit_field not in EDIT_FIELDS:
                    self._send(400, b"bad edit")
                    return
                if edit_field in ("duration", "preWait", "postWait"):
                    try:
                        edit_val = float(edit_val)
                    except ValueError:
                        self._send(400, b"bad time")
                        return
                    if not (math.isfinite(edit_val) and edit_val >= 0):
                        self._send(400, b"bad time")
                        return
                elif edit_field == "rate":
                    try:
                        edit_val = float(edit_val)
                    except ValueError:
                        self._send(400, b"bad rate")
                        return
                    if not (math.isfinite(edit_val) and 0.03 <= edit_val <= 33.0):
                        self._send(400, b"rate must be 0.03 to 33.0")
                        return
                elif edit_field == "playCount":
                    try:
                        edit_val = int(edit_val)
                    except ValueError:
                        self._send(400, b"bad play count")
                        return
                    if edit_val < 1:
                        self._send(400, b"play count must be >= 1")
                        return
                elif edit_field in ("infiniteLoop", "preservePitch", "stopTargetWhenDone"):
                    if edit_val not in ("0", "1"):
                        self._send(400, b"bad toggle")
                        return
                    edit_val = int(edit_val)
            level_ch, level_db = None, None
            if action == "/level/":
                try:
                    level_ch = int(query.get("ch", ""))
                except ValueError:
                    self._send(400, b"bad channel")
                    return
                if not 0 <= level_ch <= 128:
                    self._send(400, b"bad channel")
                    return
                raw_db = query.get("db", "")
                if raw_db == "-inf":
                    level_db = "-inf"
                else:
                    try:
                        level_db = float(raw_db)
                    except ValueError:
                        self._send(400, b"bad db")
                        return
                    if not math.isfinite(level_db):
                        self._send(400, b"bad db")
                        return
            script_compile = False
            script_src = None
            if action == "/script/":
                script_compile = query.get("compile") == "1"
                if "source" in query or not script_compile:
                    script_src = query.get("source", "")
            net_patch, net_msg = None, None
            if action == "/network/":
                if "patch" in query:
                    try:
                        net_patch = int(query["patch"])
                    except ValueError:
                        self._send(400, b"bad patch")
                        return
                    if not 1 <= net_patch <= 64:
                        self._send(400, b"bad patch")
                        return
                if "customString" in query:
                    net_msg = query["customString"]
                if net_patch is None and net_msg is None:
                    self._send(400, b"bad network edit")
                    return
            video_prop, video_val = query.get("prop", ""), None
            video_crop = None
            if action == "/video/":
                if video_prop not in VIDEO_PROPS:
                    self._send(400, b"bad video prop")
                    return
                if video_prop == "crop":
                    try:
                        video_crop = [float(query.get(k, "0")) for k in ("top", "bottom", "left", "right")]
                    except ValueError:
                        self._send(400, b"bad crop")
                        return
                    if not all(math.isfinite(c) and c >= 0 for c in video_crop):
                        self._send(400, b"bad crop")
                        return
                elif video_prop != "resetRotation":
                    try:
                        video_val = int(query.get("value", "")) if video_prop == "layer" else float(query.get("value", ""))
                    except ValueError:
                        self._send(400, b"bad value")
                        return
                    if not math.isfinite(video_val):
                        self._send(400, b"bad value")
                        return
                    if video_prop == "layer" and not 0 <= video_val <= 1000:
                        self._send(400, b"layer must be 0 to 1000")
                        return
            try:
                w.qlab.check_ready(deadline)
                if not w.qlab.can_control:
                    self._send(403, b"QLab only allows viewing")
                    return
                if action in ("/edit/", "/level/", "/video/", "/script/", "/network/") or (
                        action == "/cmd/" and name in ("cycle_continue", "toggle_flag")):
                    if (w.qlab.request("/showMode") or {}).get("data") is True:
                        self._send(403, b"QLab is in Show Mode")
                        return
                if name in ("go", "prev", "next"):
                    # these act on QLab's current list: make sure it is the one the page shows
                    current = (w.qlab.request("/currentCueListID", 0.25) or {}).get("data")
                    if current is None or time.monotonic() > deadline:
                        raise NotSent("QLab is not answering")
                    if query.get("list") != current:
                        self._send(409, b"the cue list was just changed in QLab")
                        return
                if action == "/seek/":
                    seek(w.qlab, name, float(t))
                elif action == "/select/":
                    w.qlab.send("/select_id/" + name)
                elif action == "/go/":
                    w.qlab.send(f"/cue_id/{name}/start")
                elif action == "/list/":
                    with w.poller.state_lock:
                        target = next((l for l in w.poller.state.get("lists", []) if l["id"] == name), None)
                    is_cart = bool(target and target.get("type") == "Cart")
                    w.poller.set_viewed_list(name, is_cart)
                    w.qlab.send_many([("/currentCueListID/" + name,), ("/currentCueListID", name)])
                elif action == "/edit/":
                    edit_cue(w.qlab, w.poller, name, edit_field, edit_val)
                elif action == "/level/":
                    w.qlab.send(f"/cue_id/{name}/sliderLevel/{level_ch}", level_db)
                elif action == "/video/":
                    if video_prop == "resetRotation":
                        w.qlab.send(f"/cue_id/{name}/resetRotation")
                    elif video_prop == "crop":
                        w.qlab.send(f"/cue_id/{name}/crop", *video_crop)
                    else:
                        w.qlab.send(f"/cue_id/{name}/{video_prop}", video_val)
                elif action == "/script/":
                    if script_src is not None:
                        set_script_source(w.qlab, name, script_src)
                    elif script_compile:
                        w.qlab.send(f"/cue_id/{name}/compileSource")
                elif action == "/network/":
                    if net_patch is not None:
                        w.qlab.send(f"/cue_id/{name}/patch", net_patch)
                    if net_msg is not None:
                        w.qlab.send(f"/cue_id/{name}/customString", net_msg)
                elif name == "cycle_continue":
                    cycle_continue_mode(w.qlab, w.poller)
                elif name == "go":
                    audition = (w.qlab.request("/alwaysAudition", 0.25) or {}).get("data") is True
                    if time.monotonic() > deadline:
                        raise NotSent("QLab is not answering")
                    w.qlab.send("/auditionGo" if audition else COMMANDS[name])
                else:
                    w.qlab.send(COMMANDS[name])
                self._send(204)
            except NotSent:
                self._send(503, b"QLab is not answering")
            except PasscodeError as e:
                self._send(403, str(e).encode("utf-8"))
            except ValueError as e:
                self._send(400, str(e).encode("utf-8"))
            except (OSError, ConnectionError):
                self._send(502, b"QLab not reachable")

    return Handler


def port_taken(host, port):
    try:
        with socket.create_connection((host, port), timeout=0.5):
            return True
    except OSError:
        return False


def lan_address():
    """This machine's address on the local network, or None. Nothing is sent: connecting a UDP
    socket only makes the system choose the network interface."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("192.0.2.1", 9))
            return s.getsockname()[0]
    except OSError:
        return None


def port_number(text):
    if not text.isdigit() or not 1 <= int(text) <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number (1 to 65535)")
    return int(text)


def web_passcode(text):
    if not text.strip():                     # e.g. an unset shell variable: do not start unprotected
        raise argparse.ArgumentTypeError("the passcode is empty")
    return text


def qlab_problems(host, port, passcode):
    """Look at QLab once after the start and return what would keep the remote from working.
    Only reads."""
    qlab = QLabConnection(host, port)
    try:
        for _ in range(3):
            reply = qlab.request("/workspaces")
            version = (qlab.request("/version") or {}).get("data")
            if reply:
                break
    except (OSError, ValueError) as e:
        return [connection_problem(e, host, port)]
    finally:
        qlab.close()
    if not reply:
        return [f"Something answers on {host}:{port}, but not like QLab. Is another program using this port?"]
    problems = []
    if version and not str(version).startswith("5"):
        problems.append(f"This is QLab {version}. The remote is made for QLab 5.")
    if not reply.get("data"):
        problems.append("No workspace is open in QLab.")
    for w in reply.get("data") or []:
        name, conn = w.get("displayName") or "Untitled", QLabConnection(host, port, passcode, w["uniqueID"])
        try:
            answer = conn.request("/cue/playhead/uniqueID")
            if answer and answer.get("status") == "denied":
                problems.append(f"{name}: QLab denied access. Check the OSC access and passcode in QLab "
                                "(Workspace Settings > Network).")
            elif not conn.can_control:
                problems.append(f"{name}: QLab only allows viewing. GO, STOP and PANIC will not work.")
        except PasscodeError as e:
            problems.append(f"{name}: {e}")
        except (OSError, ValueError) as e:
            problems.append(f"{name}: {connection_problem(e, host, port)}")
        finally:
            conn.close()
    return problems


def report_qlab(args):
    problems = qlab_problems(args.qlab_host, args.qlab_port, args.passcode)
    if problems:
        print("\nThe remote is running, but there is a problem with QLab:\n  " + "\n  ".join(problems) +
              "\nThe page connects by itself once QLab is ready. "
              "Changed options need a restart.", file=sys.stderr, flush=True)


def open_browser(url):
    try:
        opened = webbrowser.open(url)
    except (OSError, webbrowser.Error):
        opened = False
    if not opened:
        print(f"The browser could not be opened. Open {url} yourself.", file=sys.stderr, flush=True)


class ServerManager:
    """Manages the HTTP server and allows live port changes."""

    def __init__(self, host, port, hub, waveforms, login):
        self.host = host
        self.local = "127.0.0.1" if host == "0.0.0.0" else host
        self.port = port
        self.hub = hub
        self.waveforms = waveforms
        self.login = login
        self.lock = threading.Lock()
        self.server = None
        self._stop = False

    def bind(self, port):
        if port_taken(self.local, port):
            raise OSError(errno.EADDRINUSE, "in use")
        return ThreadingHTTPServer((self.host, port), make_handler(self.hub, self.waveforms, self.login, self))

    def info(self):
        with self.lock:
            h = (lan_address() or "127.0.0.1") if self.host == "0.0.0.0" else self.host
            return {"webHost": h, "webPort": self.port, "lanReachable": self.host == "0.0.0.0"}

    def change_port(self, new_port):
        with self.lock:
            if new_port == self.port:
                return
            new_srv = self.bind(new_port)
            old_srv = self.server
            self.server = new_srv
            self.port = new_port
        threading.Thread(target=self._swap, args=(old_srv,), daemon=True).start()

    def _swap(self, old_srv):
        time.sleep(0.05)
        if old_srv:
            old_srv.shutdown()
            old_srv.server_close()

    def stop(self):
        def _do():
            time.sleep(0.05)
            self._stop = True
            with self.lock:
                srv = self.server
            if srv:
                srv.shutdown()
                srv.server_close()
        threading.Thread(target=_do, daemon=True).start()

    def serve(self):
        while not self._stop:
            with self.lock:
                srv = self.server
            srv.serve_forever()


def main():
    ap = argparse.ArgumentParser(description="Web Remote for QLab (cue list, GO/PANIC, notes).")
    ap.add_argument("--host", default="127.0.0.1",
                    help="address the web page listens on (0.0.0.0 = whole network). Default 127.0.0.1")
    ap.add_argument("--port", type=port_number, default=8888, help="web page port. Default 8888")
    ap.add_argument("--qlab-host", default="127.0.0.1", help="QLab machine. Default 127.0.0.1")
    ap.add_argument("--qlab-port", type=port_number, default=53000, help="QLab OSC port. Default 53000")
    ap.add_argument("--passcode", default=None,
                    help="QLab OSC passcode, if the workspace has one "
                         "(Workspace Settings > Network). Default: none")
    ap.add_argument("--web-passcode", type=web_passcode, default=None,
                    help="ask for this passcode on the web page. Separate from the QLab one. Default: none")
    ap.add_argument("--no-browser", action="store_true", help="do not open the page in the browser")
    args = ap.parse_args()

    local = "127.0.0.1" if args.host == "0.0.0.0" else args.host
    waveforms = Waveforms()
    hub = Hub(args.qlab_host, args.qlab_port, args.passcode, waveforms)
    login = WebLogin(args.web_passcode, args.port)
    mgr = ServerManager(args.host, args.port, hub, waveforms, login)
    orig_port = args.port
    port = orig_port
    while True:
        try:
            mgr.server = mgr.bind(port)
            mgr.port = port
            args.port = port
            break
        except OSError as e:
            if e.errno == errno.EADDRINUSE and port < min(65535, orig_port + 100):
                port += 1
                continue
            if e.errno == errno.EADDRINUSE:
                sys.exit(f"Ports {orig_port}\u2013{port} are all in use.")
            if e.errno == errno.EACCES:
                sys.exit(f"macOS does not allow port {port}. Choose one above 1023, e.g. --port 8888")
            if e.errno == errno.EADDRNOTAVAIL or isinstance(e, socket.gaierror):
                sys.exit(f"{args.host} is not an address of this machine. Use --host 0.0.0.0 for the whole "
                         "network, or leave --host out. (The QLab machine is set with --qlab-host.)")
            sys.exit(f"Cannot start on {args.host}:{port}: {e.strerror or e}")
    if port != orig_port:
        print(f"Port {orig_port} is in use; switched to port {port}.", flush=True)
    hub.start()
    url = f"http://{local}:{args.port}"
    if len(sys.argv) == 1:                   # started without arguments: say what is possible
        print(f"Web Remote for QLab is running: {url}\n"
              f"To use it from other devices, stop it and start it with --host 0.0.0.0\n"
              f"(add --web-passcode <passcode> to protect the page),\n"
              f"then open http://{lan_address() or '<IP of this Mac>'}:{args.port} there.\n"
              f"All options: --help. Stop with Ctrl+C.", flush=True)
    if not args.no_browser:                  # the server is already listening, so the page will load
        threading.Thread(target=open_browser, args=(url,), daemon=True).start()
    threading.Thread(target=report_qlab, args=(args,), daemon=True).start()
    try:
        mgr.serve()
    except KeyboardInterrupt:
        mgr._stop = True
        if mgr.server:
            mgr.server.shutdown()


if __name__ == "__main__":
    main()
