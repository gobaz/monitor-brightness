# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this is

A single-file GTK tray application (`light_level.py`) that reads ambient room
brightness from a webcam and drives external monitor brightness (via raw
DDC/CI over I2C) plus the laptop panel (via `brightnessctl`) to match. Ships
as the `monb` console script.

The same file is meant to run unmodified on multiple machines (e.g. a laptop
with a webcam and a desktop without one) — camera and I2C bus presence are
auto-detected at startup rather than hardcoded, and a manual "Brightness"
tray submenu is always available as a fallback/override. See Architecture
below.

## Commands

```bash
# Setup (once; venv needs system-site-packages to see gi/cairo/AppIndicator3)
uv venv --system-site-packages
uv sync

# Run
uv run monb
# or
uv run python light_level.py

# Lint (ruff is used ad hoc; no config block in pyproject.toml)
ruff check light_level.py
```

There is no test suite. There is no `[tool.ruff]` config, so ruff runs with
defaults.

### System dependencies

The GTK/AppIndicator stack and CLI tools (`v4l2-ctl`, `i2ctransfer`,
`brightnessctl`) come from the OS, not PyPI — see README.md for the
`apt install` list. `uv sync` alone will not make `gi` importable; the venv
must be created with `--system-site-packages`.

## Architecture

Everything lives in `light_level.py`, organized as one pipeline running across
two threads, plus an always-available manual override:

1. **Startup detection** (`main`): calls `discover_i2c_buses()` (scans
   `/dev/i2c-*` for a device ACKing at `0x37`, `I2C_SCAN_TIMEOUT`s per bus —
   some buses hang indefinitely without a timeout, e.g. GPU-vendor I2C
   adapters with nothing listening) to set the `I2C_BUSES` global, and
   `camera_available()` (opens/closes `DEVICE` once) to decide whether to
   start the capture thread at all. Neither is hardcoded per machine anymore
   — a machine with no camera or no DDC monitor just runs in
   manual-only/no-op mode instead of crashing or needing edits.
2. **Capture thread** (`capture_loop`, launched from `main` only if a camera
   was detected): opens `DEVICE` via OpenCV, locks exposure/white-balance
   once at startup (`setup_camera`, controlled by
   `FIX_EXPOSURE`/`EXPOSURE_VALUE`), then loops at `INTERVAL` seconds. Each
   frame is converted to grayscale, averaged into a raw brightness %, and
   smoothed through a 1D Kalman filter (`make_kalman`) to avoid flicker.
3. **Brightness mapping** (`compute_monitor_brightness`): applies a gamma
   curve (`BRIGHTNESS_GAMMA`, adjustable at runtime from the tray Gamma
   submenu) and clamps to `[BRIGHTNESS_MIN, BRIGHTNESS_MAX]`.
4. **Monitor actuation** (`_apply_brightness`, shared by both paths below):
   writes raw DDC/CI packets to each bus in `I2C_BUSES` via
   `ddc_set_brightness`/`i2ctransfer`, then sets the laptop panel via `sudo
   brightnessctl set` (a no-op on machines with no backlight device). Two
   callers wrap it with the same lock/thread pattern
   (`_brightness_lock`, non-blocking — an update in flight causes a new one
   to be skipped rather than queued):
   - `set_monitors_brightness(ambient)`: the camera-driven path, maps
     through `compute_monitor_brightness` first.
   - `set_monitors_brightness_manual(pct)`: the tray "Brightness" submenu
     path (0/10/.../100% presets, always present regardless of camera
     detection) — writes the exact chosen percent, no gamma mapping.
   (A commented-out `ddcutil` fallback is kept inline — it works but is
   ~2.7s/call, too slow for this update cadence.)
5. **GTK main thread** (`main`): owns `Gtk.main()` and the `LightIndicator`
   tray icon (`AppIndicator3`, aliased at import time from whichever
   namespace the OS actually ships — see below). The capture thread never
   touches GTK directly — it calls `indicator.update(pct)`, which marshals
   the actual icon/label update onto the GTK thread via `GLib.idle_add`; the
   manual Brightness menu callback runs on the GTK thread already, so it
   calls `_apply_update` directly. The tray icon itself is a Cairo-rendered
   circular gauge (`render_gauge_icon`) written to a PNG in
   `tempfile.gettempdir()`; the filename alternates between two names each
   redraw because AppIndicator3 only reloads on a path change.

6. **Face presence** (optional, tray toggle "Keep awake when face present"):
   inside `capture_loop`, every `FACE_INTERVAL` s the same frame goes to
   `load_face_detector()`'s `detect(frame)`. That function uses YuNet
   (`cv2.FaceDetectorYN`; the model is downloaded once to `FACE_MODEL`) on a
   downscaled, CLAHE-normalized frame, because exposure is locked for light
   metering. It falls back to a Haar cascade. `PresenceTracker` debounces the
   results (`FACE_PRESENT_HITS` hits to become present, `FACE_ABSENT_SECONDS`
   without a face to become absent) and drives `IdleInhibitor`. That class
   takes a GNOME SessionManager idle inhibit (flag 8) over D-Bus via `Gio`,
   with `org.freedesktop.ScreenSaver` as a fallback. Every quit path
   (`LightIndicator.quit`, SIGINT, the `capture_loop` `finally`) releases the
   inhibitor.

### Cross-machine AppIndicator3 namespace

Newer Ubuntu (confirmed: 24.04 "noble") ships only `libayatana-appindicator3`,
whose GI typelib is under the `AyatanaAppIndicator3` namespace, not the
classic `AppIndicator3` some older systems have. The import block tries
`AppIndicator3` first and falls back to importing `AyatanaAppIndicator3` under
the local name `AppIndicator3`, so the rest of the file doesn't need to know
which one is actually present.

### Config

Most tunables (`DEVICE`, `INTERVAL`, `EXPOSURE_VALUE`, `BRIGHTNESS_GAMMA`,
`BRIGHTNESS_MIN`/`MAX`, `I2C_SCAN_TIMEOUT`, etc.) are module-level constants
near the top of `light_level.py`, not a config file. `I2C_BUSES` is also
declared there but is only a placeholder (`[]`) — it's overwritten by
`discover_i2c_buses()` in `main()` at every startup, so it does not need
per-machine editing.

### DDC/CI protocol detail

`ddc_set_brightness` hand-builds the raw I2C payload (VCP code `0x10` =
brightness) rather than shelling out to `ddcutil`, purely for speed — see the
inline comment for the checksum construction.
