# monitor-brightness

Adjust multiple monitors' brightness by room light level using a webcam.

A small GTK tray indicator that reads ambient brightness from a webcam and
drives external monitors (over DDC/CI) plus the laptop panel to match.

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
uv run monitor-brightness
# or:
uv run python light_level.py
```

## Monitor (DDC) setup

```bash
# Load the kernel module if needed
sudo modprobe i2c-dev

# Scan for DDC devices (address 0x37)
for bus in /dev/i2c-*; do
  n=${bus#/dev/i2c-}
  if i2cdetect -y "$n" 2>/dev/null | grep -q " 37 "; then
    echo "Monitor on bus $n"
  fi
done
```

Set the discovered bus numbers in `I2C_BUSES` in `light_level.py`.
