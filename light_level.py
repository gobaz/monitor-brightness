#!/usr/bin/env python3
"""
Room light level monitor using webcam.
Shows brightness in system tray and updates every few seconds on all monitors.

# Load the kernel module if needed
sudo modprobe i2c-dev

# Scan for DDC devices (address 0x37)
for bus in /dev/i2c-*; do
  n=${bus#/dev/i2c-}
  if i2cdetect -y "$n" 2>/dev/null | grep -q " 37 "; then
    echo "Monitor on bus $n"
  fi
done
"""

import os
os.environ["OPENCV_LOG_LEVEL"] = "ERROR"

import cv2
import numpy as np
import cairo
import glob
import math
import tempfile
import time
import sys
import signal
import subprocess
import threading
import gi

gi.require_version("Gtk", "3.0")
try:
    # Classic namespace (older Ubuntu / libappindicator3)
    gi.require_version("AppIndicator3", "0.1")
    from gi.repository import AppIndicator3
except ValueError:
    # Newer Ubuntu ships only the Ayatana fork, under a different namespace
    gi.require_version("AyatanaAppIndicator3", "0.1")
    from gi.repository import AyatanaAppIndicator3 as AppIndicator3
from gi.repository import Gtk, GLib  # noqa: E402

# --- Config ---
DEVICE = "/dev/video0"
INTERVAL = 0.5          # seconds between light level checks
WARMUP_FRAMES = 5
FIX_EXPOSURE = True
EXPOSURE_VALUE = 10000  # None = auto-detect on startup
BRIGHTNESS_INTERVAL = 1.0  # seconds between monitor brightness updates
BRIGHTNESS_THRESHOLD = 1   # minimum change in % to trigger monitor update
ICON_SIZE = 22             # tray icon size in pixels
BRIGHTNESS_GAMMA = 1.2    # power curve exponent for ambient-to-monitor mapping
BRIGHTNESS_MIN = 5         # minimum monitor brightness %
BRIGHTNESS_MAX = 100       # maximum monitor brightness %
I2C_SCAN_TIMEOUT = 1.0     # seconds to wait per bus when scanning for DDC monitors
I2C_BUSES = []            # discovered at startup by discover_i2c_buses()

def make_kalman(q=0.1, r=10.0):
    """Return a 1D Kalman filter function. q=process noise, r=measurement noise."""
    state = {"x": None, "p": 1.0}
    def update(z):
        if state["x"] is None:
            state["x"] = z
        else:
            state["p"] += q
            k = state["p"] / (state["p"] + r)
            state["x"] += k * (z - state["x"])
            state["p"] *= (1 - k)
        return state["x"]
    return update

_icon_counter = 0

def render_gauge_icon(pct, size=ICON_SIZE):
    """Render a circular arc gauge icon, return (dir, name) for AppIndicator3."""
    global _icon_counter
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, size, size)
    ctx = cairo.Context(surface)
    cx, cy = size / 2, size / 2
    r = size / 2 - 1.5
    line_w = 3.0

    # Background circle (dark gray)
    ctx.set_line_width(line_w)
    ctx.set_source_rgba(0.3, 0.3, 0.3, 1)
    ctx.arc(cx, cy, r, 0, 2 * math.pi)
    ctx.stroke()

    # Foreground arc (green-yellow-red gradient based on pct)
    frac = max(0, min(100, pct)) / 100
    start_angle = -math.pi / 2
    end_angle = start_angle + frac * 2 * math.pi

    # Color: green at low, yellow mid, orange-red at high
    if frac < 0.5:
        g = 0.8
        red = frac * 2 * 0.8
    else:
        red = 0.8
        g = (1 - frac) * 2 * 0.8
    ctx.set_source_rgba(red, g, 0.1, 1)
    ctx.set_line_width(line_w)
    ctx.arc(cx, cy, r, start_angle, end_angle)
    ctx.stroke()

    # Percentage text
    label = f"{pct:.0f}"
    ctx.set_source_rgba(1, 1, 1, 1)
    font_size = size * 0.38 if len(label) <= 2 else size * 0.32
    ctx.set_font_size(font_size)
    ctx.select_font_face("Sans", cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD)
    ext = ctx.text_extents(label)
    ctx.move_to(cx - ext.width / 2 - ext.x_bearing, cy - ext.height / 2 - ext.y_bearing)
    ctx.show_text(label)

    # Alternate filenames to force AppIndicator3 to reload
    _icon_counter ^= 1
    name = f"light-gauge-{_icon_counter}"
    icon_dir = tempfile.gettempdir()
    surface.write_to_png(os.path.join(icon_dir, f"{name}.png"))
    return icon_dir, name

def camera_available():
    """Probe DEVICE without leaving it open, so machines with no webcam fall back to manual mode."""
    cap = cv2.VideoCapture(DEVICE)
    ok = cap.isOpened()
    cap.release()
    return ok

def discover_i2c_buses():
    """Scan /dev/i2c-* for a device ACKing at 0x37 (DDC/CI), so I2C_BUSES doesn't need per-machine editing."""
    buses = []
    for dev in sorted(glob.glob("/dev/i2c-*")):
        n = dev.rsplit("-", 1)[-1]
        try:
            result = subprocess.run(
                ["i2cdetect", "-y", n],
                capture_output=True, text=True, timeout=I2C_SCAN_TIMEOUT
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            continue
        if result.returncode == 0 and " 37 " in result.stdout:
            buses.append(int(n))
    return buses

def v4l2_set(ctrl, value):
    result = subprocess.run(
        ["v4l2-ctl", "-d", DEVICE, "--set-ctrl", f"{ctrl}={value}"],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        print(f"Warning: v4l2-ctl set {ctrl}={value} failed: {result.stderr.strip()}", file=sys.stderr)

def v4l2_get(ctrl):
    result = subprocess.run(
        ["v4l2-ctl", "-d", DEVICE, "--get-ctrl", ctrl],
        capture_output=True, text=True
    )
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip().split(":")[1].strip())
    except (IndexError, ValueError):
        return None

def compute_monitor_brightness(ambient):
    """Map ambient % to monitor brightness % using gamma curve and min/max."""
    mapped = 100 * (max(0, min(100, ambient)) / 100) ** BRIGHTNESS_GAMMA
    return max(BRIGHTNESS_MIN, min(BRIGHTNESS_MAX, int(round(mapped))))

_brightness_lock = threading.Lock()

def ddc_set_brightness(bus, val):
    """Set brightness via raw DDC/CI over I2C. val is 0-100."""
    v = max(0, min(100, val))
    chk = 0x6e ^ 0x51 ^ 0x84 ^ 0x03 ^ 0x10 ^ 0x00 ^ v
    subprocess.run(
        ["i2ctransfer", "-y", str(bus), "w7@0x37",
         "0x51", "0x84", "0x03", "0x10", "0x00", f"0x{v:02x}", f"0x{chk:02x}"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )

def _apply_brightness(v):
    """Write monitor brightness v (0-100, already mapped/clamped) to DDC monitors and the laptop panel."""
    for bus in I2C_BUSES:
        ddc_set_brightness(bus, v)
    # # ddcutil (slow, ~2.7s per call):
    # subprocess.run(["ddcutil", "--display", "1", "setvcp", "10", str(v)],
    #                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # subprocess.run(["ddcutil", "--display", "2", "setvcp", "10", str(v)],
    #                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["sudo", "brightnessctl", "set", f"{v}%"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

def set_monitors_brightness(val):
    """Set brightness on all monitors from an ambient % in a background thread. Skips if previous update still running."""
    if not _brightness_lock.acquire(blocking=False):
        return
    def _run():
        try:
            v = compute_monitor_brightness(val)
            print(f"{time.strftime('%H:%M:%S')}  ambient={val:.0f}%  monitor={v}%")
            _apply_brightness(v)
        finally:
            _brightness_lock.release()
    threading.Thread(target=_run, daemon=True).start()

def set_monitors_brightness_manual(pct):
    """Set brightness on all monitors to an exact percent, bypassing the ambient gamma mapping."""
    if not _brightness_lock.acquire(blocking=False):
        return
    def _run():
        try:
            v = max(0, min(100, int(round(pct))))
            print(f"{time.strftime('%H:%M:%S')}  manual monitor={v}%")
            _apply_brightness(v)
        finally:
            _brightness_lock.release()
    threading.Thread(target=_run, daemon=True).start()

def setup_camera():
    global EXPOSURE_VALUE
    if not FIX_EXPOSURE:
        return
    if EXPOSURE_VALUE is None:
        current = v4l2_get("exposure_time_absolute")
        EXPOSURE_VALUE = current if current is not None else 312
        print(f"Auto-detected exposure value: {EXPOSURE_VALUE}")
    v4l2_set("auto_exposure", 1)
    v4l2_set("exposure_time_absolute", EXPOSURE_VALUE)
    v4l2_set("white_balance_automatic", 0)
    print(f"Exposure locked at {EXPOSURE_VALUE}.")

class LightIndicator:
    def __init__(self):
        self.running = True
        self.gamma = BRIGHTNESS_GAMMA
        self.last_ambient = None
        icon_dir, icon_name = render_gauge_icon(0)
        self.indicator = AppIndicator3.Indicator.new(
            "light-level",
            icon_name,
            AppIndicator3.IndicatorCategory.HARDWARE
        )
        self.indicator.set_icon_theme_path(icon_dir)
        self.indicator.set_status(AppIndicator3.IndicatorStatus.ACTIVE)
        self.indicator.set_label("...", "100%")

        menu = Gtk.Menu()

        # Brightness submenu with 0-100% presets for manual control (always available,
        # independent of whether a camera was detected)
        brightness_item = Gtk.MenuItem(label="Brightness")
        brightness_sub = Gtk.Menu()
        group = []
        for val in range(0, 101, 10):
            radio = Gtk.RadioMenuItem.new_with_label(group, f"{val}%")
            group = radio.get_group()
            radio.connect("toggled", self._on_brightness_selected, val)
            brightness_sub.append(radio)
        brightness_item.set_submenu(brightness_sub)
        menu.append(brightness_item)

        menu.append(Gtk.SeparatorMenuItem())

        # Gamma submenu with 0.2–4.0 radio items
        gamma_item = Gtk.MenuItem(label="Gamma")
        gamma_sub = Gtk.Menu()
        self.gamma_radios = []
        group = []
        for i in range(1, 21):
            val = i * 0.2
            radio = Gtk.RadioMenuItem.new_with_label(group, f"{val:.1f}")
            group = radio.get_group()
            if abs(val - self.gamma) < 0.05:
                radio.set_active(True)
            radio.connect("toggled", self._on_gamma_selected, val)
            gamma_sub.append(radio)
            self.gamma_radios.append(radio)
        gamma_item.set_submenu(gamma_sub)
        menu.append(gamma_item)

        menu.append(Gtk.SeparatorMenuItem())

        item_quit = Gtk.MenuItem(label="Quit")
        item_quit.connect("activate", self.quit)
        menu.append(item_quit)
        menu.show_all()
        self.indicator.set_menu(menu)

    def _on_brightness_selected(self, radio, val):
        if radio.get_active():
            set_monitors_brightness_manual(val)
            icon_dir, icon_name = render_gauge_icon(val)
            self._apply_update(icon_dir, icon_name, val, val)

    def _on_gamma_selected(self, radio, val):
        global BRIGHTNESS_GAMMA
        if radio.get_active():
            self.gamma = val
            BRIGHTNESS_GAMMA = val
            print(f"Gamma changed to {val:.1f}")
            if self.last_ambient is not None:
                set_monitors_brightness(self.last_ambient)

    def update(self, pct):
        mon = compute_monitor_brightness(pct)
        icon_dir, icon_name = render_gauge_icon(pct)
        GLib.idle_add(self._apply_update, icon_dir, icon_name, pct, mon)

    def _apply_update(self, icon_dir, icon_name, pct, mon):
        self.indicator.set_icon_theme_path(icon_dir)
        self.indicator.set_icon_full(icon_name, f"{pct:.0f}%")
        self.indicator.set_label(f"{pct:.0f}%\u2192{mon}%", "100%\u2192100%")
        self.indicator.set_title(f"Ambient: {pct:.0f}%  Monitor: {mon}%")

    def quit(self, _):
        self.running = False
        Gtk.main_quit()

def capture_loop(indicator):
    setup_camera()

    cap = cv2.VideoCapture(DEVICE)
    if not cap.isOpened():
        print(f"Error: could not open {DEVICE}", file=sys.stderr)
        GLib.idle_add(Gtk.main_quit)
        return

    print(f"Warming up camera ({WARMUP_FRAMES} frames)...", end="", flush=True)
    for _ in range(WARMUP_FRAMES):
        cap.read()
    print(" ready.")

    kalman = make_kalman(q=0.05, r=10.0)
    last_brightness_update = 0
    last_brightness_val = None

    try:
        while indicator.running:
            start = time.time()

            ret, frame = cap.read()
            if ret:
                gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                raw = float(np.mean(gray)) / 255 * 100
                filtered = kalman(raw)
                indicator.update(filtered)
                print(f"{time.strftime('%H:%M:%S')}  raw={raw:7.3f}%  filtered={filtered:7.3f}%")

                if start - last_brightness_update >= BRIGHTNESS_INTERVAL:
                    if last_brightness_val is None or abs(filtered - last_brightness_val) >= BRIGHTNESS_THRESHOLD:
                        indicator.last_ambient = filtered
                        set_monitors_brightness(filtered)
                        last_brightness_val = filtered
                    last_brightness_update = start

            elapsed = time.time() - start
            time.sleep(max(0, INTERVAL - elapsed))
    finally:
        cap.release()

def main():
    global I2C_BUSES
    I2C_BUSES = discover_i2c_buses()
    if I2C_BUSES:
        print(f"DDC monitor(s) found on I2C bus: {I2C_BUSES}")
    else:
        print("Warning: no DDC monitor found on any I2C bus (0x37 not ACKed).", file=sys.stderr)

    indicator = LightIndicator()

    if camera_available():
        # Run capture in background thread
        t = threading.Thread(target=capture_loop, args=(indicator,), daemon=True)
        t.start()
    else:
        print(f"No camera at {DEVICE} — manual brightness mode only.")

    def handle_sigint(_sig, _frame):
        Gtk.main_quit()
    signal.signal(signal.SIGINT, handle_sigint)
    Gtk.main()

if __name__ == "__main__":
    main()
