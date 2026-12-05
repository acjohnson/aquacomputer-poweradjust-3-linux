#!/usr/bin/env python3
"""Render the PowerAdjust3 UI offscreen with simulated data and save a PNG."""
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

PowerAdjustUI = _mod.PowerAdjustUI
DARK_QSS = _mod.DARK_QSS
MAX_POINTS = _mod.MAX_POINTS


def inject_data(window: PowerAdjustUI, n_points: int = 120):
    """Populate the graph with a realistic GPU temp / fan speed curve."""
    random.seed(42)
    now = datetime.now()
    interval = 1.5  # seconds between points

    for i in range(n_points):
        t = now - timedelta(seconds=(n_points - 1 - i) * interval)
        # Simulate a workload ramp: temp rises from 35 to 72, then plateaus
        progress = i / n_points
        base_temp = 35 + 37 * (1 - math.exp(-3 * progress))
        noise = random.gauss(0, 0.8)
        temp = base_temp + noise

        # Fan follows temp with a slight lag and deadband
        fan_target = 47 + (temp - 35) * (100 - 47) / (80 - 35)
        fan = max(47, min(100, fan_target + random.gauss(0, 1.5)))

        window.timestamps.append(t)
        window.temps.append(temp)
        window.fan_pcts.append(fan)

    # Update labels to show the latest values
    window.temp_label.setText(f"{window.temps[-1]:.1f}")
    window.fan_label.setText(f"{window.fan_pcts[-1]:.0f}")
    window.status_label.setText(f"Daemon connected  •  last update {now.strftime('%H:%M:%S')}")
    window.status_label.setStyleSheet("")

    # Update graph curves
    x = [t.timestamp() for t in window.timestamps]
    window.temp_curve.setData(x, list(window.temps))
    window.fan_curve.setData(x, list(window.fan_pcts))

    # Set x-axis range
    now_ts = now.timestamp()
    window.graph.setXRange(now_ts - window._graph_window.total_seconds(), now_ts, padding=0.02)

    # Set slider to current fan value
    window.slider.blockSignals(True)
    window.slider.setValue(int(window.fan_pcts[-1]))
    window.slider.blockSignals(False)
    window.slider_value.setText(f"{window.fan_pcts[-1]:.0f}%")


def main():
    app = QApplication(sys.argv)
    app.setApplicationName("PowerAdjust3")
    app.setStyleSheet(DARK_QSS)
    pg.setConfigOption("background", "#0d1117")
    pg.setConfigOption("foreground", "#e6edf3")

    window = PowerAdjustUI()
    window.resize(800, 580)
    window.show()

    # Inject realistic data
    inject_data(window)

    # Process events to let the UI render
    for _ in range(20):
        app.processEvents()

    # Grab and save
    out_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "screenshot.png")
    pixmap = window.grab()
    pixmap.save(out_path)
    print(f"Saved: {out_path} ({pixmap.width()}x{pixmap.height()})")

    # Also grab a "manual mode" variant
    window.mode_toggle.setChecked(True)
    window.slider.setValue(75)
    window.slider_value.setText("75%")
    for _ in range(10):
        app.processEvents()

    out_path2 = os.path.join(os.path.dirname(os.path.abspath(__file__)), "screenshot_manual.png")
    pixmap2 = window.grab()
    pixmap2.save(out_path2)
    print(f"Saved: {out_path2} ({pixmap2.width()}x{pixmap2.height()})")


if __name__ == "__main__":
    main()
