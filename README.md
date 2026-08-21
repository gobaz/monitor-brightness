# monitor-brightness

Adjust multiple monitors' brightness by room light level using a webcam.

A small GTK tray indicator that reads ambient brightness from a webcam and
drives external monitors (over DDC/CI) plus the laptop panel to match.

The same checkout is meant to run on multiple machines unmodified: at startup
it scans for a camera and for DDC-capable monitors and adapts automatically
(see below). A "Brightness" tray menu is always available too, for setting
monitors to an exact percent by hand — useful on its own if no webcam is
attached yet, or as an override any time.

## Requirements

This is a [uv](https://docs.astral.sh/uv/) project. uv manages `numpy` and
`opencv-python`, but the GTK / GObject-introspection stack and a few CLI tools
come from the host system (they are not on PyPI):

```bash
sudo apt install \
  python3-gi python3-gi-cairo \
  gir1.2-gtk-3.0 gir1.2-ayatanaappindicator3-0.1 \
  v4l-utils i2c-tools brightnessctl
```

Because of those system packages, the project venv is created with
`--system-site-packages` so `gi`, `cairo`, and `AppIndicator3` resolve against
the OS install.

## Setup

```bash
uv venv --system-site-packages   # venv that can see system gi/cairo/AppIndicator3
uv sync                          # install numpy + opencv-python
```

## Run

```bash
uv run monb
# or:
uv run python light_level.py
```

## Monitor (DDC) setup

No manual configuration needed — at every startup the app scans `/dev/i2c-*`
for a device that ACKs at address `0x37` (DDC/CI) and uses whatever it finds.
If your monitor doesn't show up, load the I2C kernel module first:

```bash
sudo modprobe i2c-dev
```

You can run the same scan by hand to debug:

```bash
for bus in /dev/i2c-*; do
  n=${bus#/dev/i2c-}
  if i2cdetect -y "$n" 2>/dev/null | grep -q " 37 "; then
    echo "Monitor on bus $n"
  fi
done
```

## Camera setup

Also automatic: at startup the app tries to open the camera at `DEVICE`
(`/dev/video0` by default). If that fails — no webcam attached, wrong path —
it logs a warning and runs in manual-only mode (tray "Brightness" menu)
instead of the ambient auto-adjust pipeline. Edit `DEVICE` in
`light_level.py` if your camera isn't at `/dev/video0`.
