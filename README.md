# Web Remote for QLab

A browser remote for QLab 5. It runs on the Mac that runs QLab and serves a web
page. You can open it on any device with a modern browser: the same Mac, another
computer, a tablet or a phone on the same network. Nothing has to be installed
on that device, and the page adapts to its screen size.

It shows the active cue list with running times, the selected cue's notes and
its waveform, and has buttons for GO, STOP (selected cue), PANIC and
previous/next.

<img src="docs/screenshot-v2.jpg" alt="Cue list with full-row colors and flag icons, scrollable notes, waveform, vertical audio levels, video controls, Expand Cuelist, and network address/port with Quit" width="600">

## Requirements

- macOS with QLab 5
- OSC access enabled in QLab (Workspace Settings > Network)
- Python 3.9 or newer. No extra packages are needed.
- For the remote: any device with a modern browser (macOS, Windows, Linux, iOS,
  iPadOS or Android)

## Start

Double-click **`Start.command`** (checks for Python 3.9+ and starts with `--host 0.0.0.0`) and **`Stop.command`** to stop it, or run from the terminal:

```
python3 WebRemoteForQLab.py
```

The page http://127.0.0.1:8888 then opens in your browser. Add `--no-browser` if
you do not want that.

If the workspace has an OSC passcode, add it:

```
python3 WebRemoteForQLab.py --passcode 1234
```

To use it from another device (tablet, phone or computer), start it on your Mac
with `--host 0.0.0.0` and open `http://<IP of the Mac>:8888` on that device. Anyone
on the same network can then fire cues, unless you set a passcode for the page:

```
python3 WebRemoteForQLab.py --host 0.0.0.0 --web-passcode <passcode>
```

Each browser then has to log in once, and again after the script is restarted.
This passcode is separate from the one in QLab. The connection is not encrypted,
so still use a network you trust.

Other options: `--port` (web page port, default 8888), `--qlab-host` and
`--qlab-port` (default 127.0.0.1 and 53000). Run with `--help` for details.

If the chosen port is already in use at startup, it automatically shifts up to the next available
port. If something else is wrong (QLab not open, wrong passcode and so on), the terminal says
what it is.

## Usage

- Tap a cue to select it. GO then starts this cue, as in QLab.
- STOP stops the selected cue. After GO, that is already the next one, so tap the
  playing cue first. Select the next cue again before the next GO.
- Tap the arrow next to a group's name to fold or unfold it. This does not change
  anything in QLab.
- **Cue list view:** Colored cues highlight the entire row (all 20 QLab 5 cue colors), flagged
  cues show an amber flag icon in the left gutter, and **Expand Cuelist** (top right of the list)
  toggles between a compact scrollable list and the full cue list (autoscrolling the page as the
  playhead moves).
- If several workspaces or cue lists are open, choose one in the menus at the top.
  Choosing a cue list also switches it in QLab.
- Seek: when switched on, tapping the waveform jumps the selected cue to that
  position, even while it is playing. Be careful with this during a show.
- The bar at the bottom also shows or hides notes, waveform, audio levels, video, script, and
  network panels (with an **All** toggle), switches between dark and light mode, and changes the
  page size. Notes start hidden by default; the other panels start shown by default. On a wide
  page or at a smaller size, pre-wait and post-wait get their own columns.
- Keyboard: Space = GO, Esc = PANIC, Up/Down = move the selection, `p` = toggle pause on selected cue,
  `v` = Preview selected cue, `c` = cycle continue/follow mode, `f` = toggle flag on selected cue.
- **Inline editing:** Double-click a cue's **number**, **name**, **duration**, **pre-wait**,
  **post-wait**, or **Notes** to edit (press Enter, or ⌘+Enter / Ctrl+Enter in Notes, or click
  outside to save; Esc cancels). Editing is automatically locked when QLab is in **Show Mode**.
- **Audio Levels, Video, Script & Network panels:**
  - **Audio Levels** (Audio, Video, and Fade cues): vertical faders defaulting to Master + Ch 1/2
    (with `+ Ch…` to reveal more channels, matching QLab's workspace volume limits), plus
    **Play Count**, **Infinite Loop**, **Rate**, **Preserve Pitch**, and **Stop Target When Done**
    (for Fade cues).
  - **Video** (Video, Camera, Text, and Fade cues): **Output** (Opacity, Layer 0–1000),
    **Position & Scale** (Translate X/Y, Scale X/Y with **Lock Scale**), **Rotation** (X/Y/Z),
    and **Crop** (Top/Bottom/Left/Right), each with `↺` reset buttons.
  - **Script & Network:** Edit and compile Script cues (locally via AppleScript), and edit Network
    cue **Patch** and **Custom Message**, with toolbar toggles for **Script** and **Network**.
- **Network address, live port & Quit:** The top bar next to Workspace shows the URL for other
  devices/browsers; click the port number to change it live, or click **Quit** (with confirmation)
  to stop the server.
- **Audition mode:** `GO` automatically uses QLab's Audition GO when **Always Audition** is enabled.

If the connection is lost, the cue list turns grey. Cues may still be running in
QLab. Anything you press in the meantime is not carried out later. Once the
connection is back, check QLab and press again if needed.

The waveform is read from the cue's media file, so the files must be on the
Mac that runs the script.

## Disclaimer

This is an unofficial project. It is not affiliated with or endorsed by
Figure 53. QLab is a trademark of Figure 53.

## About this project

This is a fork of [Frittenberger/WebRemoteForQLab](https://github.com/Frittenberger/WebRemoteForQLab)
with added editing, inspector panels, hotkeys, Show/Audition mode support, and launcher scripts.

Originally, most of the upstream project was written by Claude (Anthropic's AI assistant, using
Claude Code), including the code, the QLab OSC testing and this README.
