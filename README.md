# Web Remote for QLab Extended

A browser remote for QLab 5. It runs on the Mac that runs QLab and serves a web
page. You can open it on any device with a modern browser: the same Mac, another
computer, a tablet or a phone on the same network. Nothing has to be installed
on that device, and the page adapts to its screen size.

This fork of [Frittenberger/WebRemoteForQLab](https://github.com/Frittenberger/WebRemoteForQLab)
adds many quality-of-life improvements and live editing features:
- **Transport & hotkeys:** Audition-aware `GO`, `PREVIEW` (`v`), dynamic `PAUSE`/`RESUME` (`p`), `PANIC` (`Esc`), stacked `▲`/`▼` navigation, `c` (cycle follow mode), and `f` (toggle flag)
- **Inline cue & notes editing:** Double-click number, name, duration, pre/post-wait, or notes (automatically locked in QLab **Show Mode**)
- **Cue list & Cue Cart support:** Full-row highlighting for all 20 QLab 5 colors, left-gutter flag icons, **Expand Cuelist** toggle with page autoscroll, and full **Cue Cart** grid view with tap-to-trigger tiles, live progress/timers, and seamless switching between cue lists and carts
- **Inspector panels:** Vertical **Audio Levels** faders (matching QLab's dB limits) with Play Count, Infinite Loop, Rate, Preserve Pitch, and Fade **Stop Target When Done**; categorized **Video** controls (Opacity, Layer 0–1000, Translate, Scale with Lock Scale, Rotate X/Y/Z, 4-way Crop, and `↺` resets); plus **Script** and **Network** cue editors
- **Server & launcher QoL:** Top-bar dark/light toggle, page zoom (`A−` / `A+`), LAN URL with live-editable port, auto-port-shift on conflict, **Quit** button with confirmation, and `Start.command` / `Stop.command` scripts
- **Up Next confidence monitor:** Toggleable single-line cue display with cue number prefix, QLab cue color matching (auto contrast), flex-fit sizing, and fullscreen toggle

<img src="docs/screenshot-v4.png" alt="Web Remote for QLab Extended showing top-bar theme/zoom and LAN URL with Quit, reordered toolbar, GO/PREVIEW/RESUME/PANIC/▲▼ transport, cue list with colors and flags, waveform, vertical audio levels, and Up Next confidence monitor with fullscreen toggle" width="600">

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

> **Note if you downloaded the ZIP from GitHub:** macOS adds a quarantine flag to browser downloads, and the ZIP may strip executable permissions. Run this once inside the extracted folder (or use `git clone`, which avoids both):
>
> ```bash
> xattr -dr com.apple.quarantine . && chmod +x Start.command Stop.command
> ```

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

### Cue List, Cue Cart & Navigation
- Tap a cue to select it. The transport bar runs **`GO` · `PREVIEW` · `PAUSE`/`RESUME` · `PANIC` · `▲`/`▼`** (Up/Down stacked vertically).
- **GO** starts the selected cue (and automatically uses QLab's Audition GO when **Always Audition** is enabled).
- **PREVIEW** previews the selected cue (same as `v`).
- **PAUSE / RESUME** toggles pause on the selected cue (same as `p`) and dynamically shows only the available action (**`RESUME`** when the selected cue is paused, **`PAUSE`** otherwise).
- Tap the arrow next to a group's name to fold or unfold it (local to the browser; changes nothing in QLab).
- If several workspaces, cue lists, or cue carts are open, choose one in the menus at the top. Choosing a cue list switches it in QLab; **Cue Carts** (marked `(Cart)`) display as a grid matching QLab's row/column layout with cue colors, status icons, and live progress/time updates—tap any tile (or its play button) to select and trigger it immediately via `/cue_id/{id}/start`, even when another cue list is active in QLab.
- Colored cues highlight the entire row (all 20 QLab 5 cue colors), and flagged cues show an amber flag icon in the left gutter.
- Click **Expand Cuelist** (top right of the list) to toggle between a compact scrollable list and the full cue list (autoscrolling the page as the playhead moves).

### Keyboard Shortcuts
- **Space:** GO
- **Esc:** PANIC
- **Up / Down:** Move selection
- **`p`:** Toggle pause on the selected cue
- **`v`:** Preview the selected cue
- **`c`:** Cycle continue / follow mode (`none` → `auto-continue` → `auto-follow`)
- **`f`:** Toggle flag on the selected cue

### Inline Editing & Show Mode
- Double-click a cue's **number**, **name**, **duration**, **pre-wait**, **post-wait**, or **Notes** to edit inline.
- Press **Enter** (or **⌘+Enter** / **Ctrl+Enter** in Notes) or click outside to save; press **Esc** to cancel.
- Editing (`c`, `f`, inline edits, and inspector controls) is automatically locked when QLab is in **Show Mode**.

### Inspector Panels
- **Audio Levels** (Audio, Video, and Fade cues): Vertical faders defaulting to Master + Ch 1/2 (use `+ Ch…` to reveal more channels, matching QLab's workspace volume limits), plus **Play Count**, **Infinite Loop**, **Rate**, **Preserve Pitch**, and **Stop Target When Done** (for Fade cues).
- **Video** (Video, Camera, Text, and Fade cues): Organized into **Output** (Opacity, Layer `0–1000`), **Position & Scale** (Translate X/Y, Scale X/Y with **Lock Scale**), **Rotation** (X/Y/Z), and **Crop** (Top/Bottom/Left/Right), each with `↺` reset buttons.
- **Script & Network:** Edit and compile Script cues (locally via AppleScript), and edit Network cue **Patch** and **Custom Message**.

### Toolbar, Seek & Server Controls
- **Panel toggles (top toolbar, below the workspace/IP bar):** Ordered to match the page layout—**Transport**, **Cuelist**, **Notes**, **Waveform**, **Levels**, **Video**, **Script**, **Network**, and **Up Next**—or use **All** to toggle all 9 panels together (**Seek** is unaffected by **All**). **Notes** and **Up Next** start hidden by default; the other panels start shown by default.
- **Up Next (confidence monitor):** Displays the currently selected cue ready to trigger with the cue number as a prefix, matching its QLab color with automatic light/dark text contrast. Text automatically scales to fit on a single line without wrapping, and the bottom-right button toggles fullscreen (with a fixed-overlay fallback for iOS Safari; press **Esc** to exit).
- **Display (top bar):** Dark/light mode toggle and page zoom (`A−` / `A+`) sit to the left of the IP/port bar. On wide screens or smaller zoom, pre-wait and post-wait get their own columns.
- **Seek:** Toggles on/off immediately (always starts off on page load). When on, tapping the waveform jumps the selected cue to that position, even while playing. Be careful with this during a show.
- **Network address, live port & Quit:** The top bar next to Workspace shows the URL for other devices/browsers; click the port number to change it live, or click **Quit** (with confirmation) to stop the server.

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
