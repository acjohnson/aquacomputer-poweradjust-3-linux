#!/usr/bin/env python3
"""Render the Poweradjust3 UI offscreen with simulated multi-fan data and save PNGs."""
import os
import sys
import math
import random
from datetime import datetime, timedelta

os.environ["QT_QPA_PLATFORM"] = "offscreen"

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from PySide6.QtWidgets import QApplication
from PySide6.QtCore import Qt
import pyqtgraph as pg

import importlib.util

_spec = importlib.util.spec_from_file_location(
    "poweradjust3_ui",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "poweradjust3-ui.py"),
)
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

PoweradjustUI = _mod.PoweradjustUI
DARK_QSS = _mod.DARK_QSS
MAX_POINTS = _mod.MAX_POINTS


def make_fake_fans() -> dict:
    """Return a fans dict shaped like the daemon's /api/status response."""
    return {
        "pa3": {
            "target": {
                "name": "PA3",
                "min_pct": 0,
                "max_pct": 100,
                "pci": "0000:83:00.0",
            },
            "state": {
                "gpu_temp": 68.0,
                "fan_pct": 62.0,
                "mode": "auto",
                "is_idle": False,
                "manual_pct": 0,
            },
        },
        "gtx1080ti": {
            "target": {
                "name": "GTX 1080 Ti",
                "min_pct": 0,
                "max_pct": 100,
                "pci": "0000:05:00.0",
            },
            "state": {
                "gpu_temp": 44.0,
                "fan_pct": 35.0,
                "mode": "auto",
                "is_idle": False,
                "manual_pct": 0,
            },
        },
    }


def inject_data(window: PoweradjustUI, n_points: int = 200):
    """Populate per-fan graph buffers with realistic curves."""
    random.seed(42)
    now = datetime.now()
    interval = 1.5  # seconds between points

    for i in range(n_points):
        t = now - timedelta(seconds=(n_points - 1 - i) * interval)
        window.timestamps.append(t)

        progress = i / n_points
        # PA3: workload ramp from 35 to 72, then plateau
        pa3_temp = 35 + 37 * (1 - math.exp(-3 * progress)) + random.gauss(0, 0.8)
        pa3_fan = max(47, min(100, 47 + (pa3_temp - 35) * (100 - 47) / (80 - 35) + random.gauss(0, 1.5)))

        # GTX 1080 Ti: lighter load, 30 to 48
        gtx_temp = 30 + 18 * (1 - math.exp(-2.5 * progress)) + random.gauss(0, 0.6)
        gtx_fan = max(30, min(100, 30 + (gtx_temp - 30) * (100 - 30) / (80 - 30) + random.gauss(0, 1.0)))

        window._fan_temps["pa3"].append(pa3_temp)
        window._fan_speeds["pa3"].append(pa3_fan)
        window._fan_temps["gtx1080ti"].append(gtx_temp)
        window._fan_speeds["gtx1080ti"].append(gtx_fan)

    # Update fan card labels to show latest values
    window._fan_temp_labels["pa3"].setText(f"{window._fan_temps['pa3'][-1]:.0f}°C")
    window._fan_pct_labels["pa3"].setText(f"{window._fan_speeds['pa3'][-1]:.0f}%")
    window._fan_mode_labels["pa3"].setText("auto")
    window._fan_mode_labels["pa3"].setStyleSheet("color: #00d4aa;")

    window._fan_temp_labels["gtx1080ti"].setText(f"{window._fan_temps['gtx1080ti'][-1]:.0f}°C")
    window._fan_pct_labels["gtx1080ti"].setText(f"{window._fan_speeds['gtx1080ti'][-1]:.0f}%")
    window._fan_mode_labels["gtx1080ti"].setText("auto")
    window._fan_mode_labels["gtx1080ti"].setStyleSheet("color: #00d4aa;")

    # Update control panel for selected fan (first fan = pa3)
    window._control_fan_label.setText("PA3")
    window.slider.blockSignals(True)
    window.slider.setValue(int(window._fan_speeds["pa3"][-1]))
    window.slider.blockSignals(False)
    window.slider_value.setText(f"{window._fan_speeds['pa3'][-1]:.0f}%")

    # Update status label
    window.status_label.setText("Connected — 2 fans")

    # Update graph curves
    window._update_graph()


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("Poweradjust3")
    app.setStyleSheet(DARK_QSS)
    pg.setConfigOption("background", "#0d1117")
    pg.setConfigOption("foreground", "#e6edf3")

    window = PoweradjustUI()
    window.resize(860, 680)
    window.show()

    # Stop the poller so it doesn't interfere
    window.poller.stop()

    # Populate fan selector (creates cards, graphs, curves)
    fans = make_fake_fans()
    window._populate_fan_selector(fans)

    # Inject realistic data
    inject_data(window)

    # Process events to let the UI render
    for _ in range(30):
        app.processEvents()

    # Save auto-mode screenshot
    docs_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs")
    os.makedirs(docs_dir, exist_ok=True)

    out_path = os.path.join(docs_dir, "screenshot.png")
    pixmap = window.grab()
    pixmap.save(out_path)
    print(f"Saved: {out_path} ({pixmap.width()}x{pixmap.height()})")

    # Manual mode variant: enable manual on selected fan, set to 75%
    window.mode_toggle.setChecked(True)
    window.slider.setEnabled(True)
    window.slider.setValue(75)
    window.slider_value.setText("75%")
    window._fan_mode_labels["pa3"].setText("manual")
    window._fan_mode_labels["pa3"].setStyleSheet("color: #ff9f43;")
    for _ in range(10):
        app.processEvents()

    out_path2 = os.path.join(docs_dir, "screenshot_manual.png")
    pixmap2 = window.grab()
    pixmap2.save(out_path2)
    print(f"Saved: {out_path2} ({pixmap2.width()}x{pixmap2.height()})")


if __name__ == "__main__":
    main()
