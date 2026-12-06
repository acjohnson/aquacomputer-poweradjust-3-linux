#!/usr/bin/env python3
"""
Poweradjust 3 — Desktop UI (PySide6 + PyQtGraph).

Connects to the running daemon via its HTTP API (127.0.0.1:8765) to display
real-time GPU temperature and fan speed, and to control fan speed via slider.

Usage:
    python3 poweradjust3-ui.py            # normal window
    python3 poweradjust3-ui.py --tray     # start minimized to system tray
"""

import os
import sys

# Bootstrap: re-exec with project venv if PySide6 isn't in the current interpreter
try:
    import PySide6  # noqa: F401
except ImportError:
    _venv_py = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".venv", "bin", "python")
    if os.path.exists(_venv_py):
        os.execv(_venv_py, [_venv_py] + sys.argv)
    sys.exit("PySide6 not found. Run 'make ui-deps' first to set up the environment.")

import argparse
import json
import shutil
import time
import urllib.request
from collections import deque
from datetime import datetime, timedelta

from PySide6.QtCore import Qt, QSettings, QThread, QTimer, Signal, QSize
from PySide6.QtGui import QAction, QActionGroup, QIcon, QKeySequence, QPixmap, QPainter, QColor
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QSlider, QGroupBox, QSystemTrayIcon, QMenu, QSizePolicy,
    QFrame, QGridLayout, QCheckBox, QMenuBar,
)
import pyqtgraph as pg

# ─── Constants ───────────────────────────────────────────────────────────────
API_HOST = "127.0.0.1"
API_PORT = 8765
POLL_INTERVAL_MS = 1500
GRAPH_WINDOW = timedelta(minutes=5)
MAX_POINTS = 900  # 15 min at 1s intervals (worst case for graph window)

MIN_FAN_PCT = 47
MAX_FAN_PCT = 100


def _load_icon() -> QIcon:
    """Load icon from the script directory (SVG preferred), falling back to programmatic."""
    base = os.path.dirname(os.path.abspath(__file__))
    for name in ("icon.svg", "icon.png"):
        path = os.path.join(base, name)
        if os.path.exists(path):
            return QIcon(path)
    # Fallback: draw a simple fan icon
    pix = QPixmap(64, 64)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor("#00d4aa"))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawEllipse(22, 22, 20, 20)
    painter.setBrush(QColor("#00b894"))
    for angle in range(0, 360, 120):
        painter.save()
        painter.translate(32, 32)
        painter.rotate(angle)
        painter.drawRoundedRect(10, -4, 22, 8, 4, 4)
        painter.restore()
    painter.end()
    return QIcon(pix)

# ─── Dark theme QSS ──────────────────────────────────────────────────────────
DARK_QSS = """
QMainWindow, QWidget {
    background-color: #0d1117;
    color: #e6edf3;
    font-family: "Segoe UI", "Inter", "Helvetica Neue", sans-serif;
    font-size: 13px;
}

QGroupBox {
    background-color: #161b22;
    border: 1px solid #21262d;
    border-radius: 8px;
    margin-top: 12px;
    padding-top: 16px;
    font-weight: bold;
}

QGroupBox::title {
    subcontrol-origin: margin;
    left: 12px;
    padding: 0 6px;
    color: #00d4aa;
}

QLabel {
    background: transparent;
}

QLabel#tempValue, QLabel#fanValue {
    font-size: 28px;
    font-weight: bold;
    color: #00d4aa;
}

QLabel#fanValue {
    color: #ff9f43;
}

QLabel#statusLabel {
    font-size: 11px;
    color: #8b949e;
}

QSlider::groove:horizontal {
    border: 1px solid #21262d;
    border-radius: 4px;
    height: 6px;
    background: #21262d;
}

QSlider::sub-page:horizontal {
    background: qlineargradient(x1:0, y1:0, x2:1, y2:0,
        stop:0 #00d4aa, stop:1 #00b894);
    border-radius: 4px;
}

QSlider::add-page:horizontal {
    background: #21262d;
    border-radius: 4px;
}

QSlider::handle:horizontal {
    background: #e6edf3;
    border: 2px solid #00d4aa;
    border-radius: 8px;
    width: 16px;
    height: 16px;
    margin: -6px 0;
}

QSlider::handle:horizontal:hover {
    background: #ffffff;
    border-color: #00ffcc;
}

QMenu {
    background-color: #161b22;
    border: 1px solid #21262d;
    border-radius: 6px;
    padding: 4px;
}

QMenu::item {
    padding: 6px 24px;
    border-radius: 4px;
}

QMenu::item:selected {
    background-color: #21262d;
    color: #00d4aa;
}

QCheckBox {
    spacing: 8px;
    font-weight: bold;
}

QCheckBox::indicator {
    width: 18px;
    height: 18px;
    border: 2px solid #21262d;
    border-radius: 4px;
    background: #21262d;
}

QCheckBox::indicator:checked {
    background: #00d4aa;
    border-color: #00d4aa;
}

QCheckBox::indicator:hover {
    border-color: #00ffcc;
}
"""


# ─── Daemon poller (QThread) ─────────────────────────────────────────────────
class DaemonPoller(QThread):
    """Polls the daemon HTTP API in a background thread using urllib."""

    data_received = Signal(dict)
    error_occurred = Signal(str)

    def __init__(self, host: str = API_HOST, port: int = API_PORT, parent=None):
        super().__init__(parent)
        self.host = host
        self.port = port
        self._running = True
        self._interval_ms = POLL_INTERVAL_MS

    def set_interval(self, ms: int):
        self._interval_ms = ms

    def run(self):
        url = f"http://{self.host}:{self.port}/api/status"
        while self._running:
            try:
                with urllib.request.urlopen(url, timeout=3) as resp:
                    data = json.loads(resp.read().decode())
                    self.data_received.emit(data)
            except Exception as e:
                self.error_occurred.emit(str(e))
            self.msleep(self._interval_ms)

    def stop(self):
        self._running = False
        self.wait(3000)


# ─── Main window ─────────────────────────────────────────────────────────────
class PowerAdjustUI(QMainWindow):
    def __init__(self, start_in_tray: bool = False):
        super().__init__()
        self.setWindowTitle("Poweradjust 3")
        self.setWindowIcon(self._make_icon())
        self.setMinimumSize(720, 520)
        self.resize(800, 580)

        self.settings = QSettings("Aquacomputer", "PowerAdjust3")
        self._daemon_connected = False
        self._last_speed_set = 0.0
        self._nam = QNetworkAccessManager(self)

        # Data buffers for the graph
        self.timestamps: deque[datetime] = deque(maxlen=MAX_POINTS)
        self.temps: deque[float] = deque(maxlen=MAX_POINTS)
        self.fan_pcts: deque[float] = deque(maxlen=MAX_POINTS)

        self._build_ui()
        self._build_menubar()
        self._build_tray()
        self._connect_signals()

        # Start polling
        self.poller = DaemonPoller()
        self.poller.data_received.connect(self._on_data)
        self.poller.error_occurred.connect(self._on_poll_error)
        self.poller.start()


    # ── UI construction ─────────────────────────────────────────────────────
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # ── Readings panel ──
        readings = QGroupBox("Live Readings")
        rlayout = QGridLayout(readings)
        rlayout.setSpacing(8)

        self.temp_label = QLabel("--")
        self.temp_label.setObjectName("tempValue")
        self.temp_unit = QLabel("°C GPU")
        self.temp_unit.setStyleSheet("color: #8b949e; font-size: 12px;")

        self.fan_label = QLabel("--")
        self.fan_label.setObjectName("fanValue")
        self.fan_unit = QLabel("% fan")
        self.fan_unit.setStyleSheet("color: #8b949e; font-size: 12px;")

        self.status_label = QLabel("Connecting to daemon...")
        self.status_label.setObjectName("statusLabel")

        rlayout.addWidget(self.temp_label, 0, 0)
        rlayout.addWidget(self.temp_unit, 0, 1)
        rlayout.addWidget(self.fan_label, 1, 0)
        rlayout.addWidget(self.fan_unit, 1, 1)
        rlayout.addWidget(self.status_label, 2, 0, 1, 2)

        layout.addWidget(readings)

        # ── Graph ──
        self.graph = pg.PlotWidget()
        self.graph.setBackground("#0d1117")
        self.graph.setLabel("left", "GPU Temp (°C)", color="#00d4aa")
        self.graph.setLabel("right", "Fan Speed (%)", color="#ff9f43")
        self.graph.showGrid(x=True, y=True, alpha=0.15)

        # Use DateAxisItem for human-readable time on x-axis
        self.graph.setAxisItems({"bottom": pg.DateAxisItem(orientation="bottom")})
        self.graph.getAxis("bottom").setStyle(tickFont=pg.QtGui.QFont("monospace", 9))
        self.graph.getAxis("left").setStyle(tickFont=pg.QtGui.QFont("monospace", 9))
        self.graph.getAxis("right").setStyle(tickFont=pg.QtGui.QFont("monospace", 9))

        # Left axis: temperature
        self.graph.setYRange(20, 100)
        self.graph.setLabel("left", "GPU Temp (°C)", color="#00d4aa")

        # Right axis: fan speed (secondary)
        self.fan_curve = self.graph.plot(
            pen=pg.mkPen(color="#ff9f43", width=2),
            name="Fan Speed",
        )
        self.temp_curve = self.graph.plot(
            pen=pg.mkPen(color="#00d4aa", width=2),
            name="GPU Temp",
        )
        self.graph.addLegend(offset=(10, 10), labelSize=11)

        # Enable right axis
        self.graph.showAxis("right")
        self.graph.getAxis("right").setStyle(showValues=True)
        self.graph.getAxis("right").setPen(pg.mkPen("#ff9f43"))
        self.graph.getAxis("left").setPen(pg.mkPen("#00d4aa"))

        layout.addWidget(self.graph, stretch=1)

        # ── Fan speed control ──
        control = QGroupBox("Fan Speed Control")
        clayout = QHBoxLayout(control)
        clayout.setSpacing(12)

        self.mode_toggle = QCheckBox("Manual")
        self.mode_toggle.setToolTip("Enable manual mode to set a fixed fan speed.\nDisable to let the daemon control speed based on GPU temperature.")
        self.mode_toggle.setChecked(False)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(MIN_FAN_PCT, MAX_FAN_PCT)
        self.slider.setValue(MIN_FAN_PCT)
        self.slider.setSingleStep(1)
        self.slider.setPageStep(5)
        self.slider.setTracking(True)
        self.slider.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.slider.setEnabled(False)

        self.slider_value = QLabel(f"{MIN_FAN_PCT}%")
        self.slider_value.setStyleSheet("font-size: 18px; font-weight: bold; color: #ff9f43;")
        self.slider_value.setMinimumWidth(60)
        self.slider_value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        clayout.addWidget(self.mode_toggle)
        clayout.addWidget(self.slider, stretch=1)
        clayout.addWidget(self.slider_value)

        layout.addWidget(control)

    # ── Menu bar ────────────────────────────────────────────────────────────
    def _build_menubar(self):
        menubar = self.menuBar()

        # File menu
        file_menu = menubar.addMenu("&File")
        quit_action = QAction("&Quit", self)
        quit_action.setShortcut(QKeySequence("Ctrl+Q"))
        quit_action.triggered.connect(self._force_quit)
        file_menu.addAction(quit_action)

        # Settings menu
        settings_menu = menubar.addMenu("&Settings")

        # Close to tray (checkable)
        self.close_to_tray_action = QAction("Close to &Tray", self)
        self.close_to_tray_action.setCheckable(True)
        self.close_to_tray_action.setChecked(
            self.settings.value("minimize_to_tray", True, type=bool)
        )
        self.close_to_tray_action.toggled.connect(self._on_close_to_tray_toggled)
        settings_menu.addAction(self.close_to_tray_action)

        # Start in tray (checkable)
        self.start_in_tray_action = QAction("&Start in Tray", self)
        self.start_in_tray_action.setCheckable(True)
        self.start_in_tray_action.setChecked(
            self.settings.value("start_in_tray", False, type=bool)
        )
        self.start_in_tray_action.toggled.connect(self._on_start_in_tray_toggled)
        settings_menu.addAction(self.start_in_tray_action)

        # Autostart (checkable)
        self.autostart_action = QAction("&Autostart", self)
        self.autostart_action.setCheckable(True)
        self.autostart_action.setChecked(self._autostart_enabled())
        self.autostart_action.toggled.connect(self._on_autostart_toggled)
        settings_menu.addAction(self.autostart_action)

        settings_menu.addSeparator()

        # Poll interval submenu
        poll_menu = settings_menu.addMenu("&Poll Interval")
        self._poll_interval_ms = self.settings.value("poll_interval_ms", POLL_INTERVAL_MS, type=int)
        self._poll_group = QActionGroup(self)
        self._poll_group.setExclusive(True)
        self._poll_actions = []
        for label, ms in [("1s", 1000), ("1.5s", 1500), ("2s", 2000), ("3s", 3000), ("5s", 5000)]:
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(ms == self._poll_interval_ms)
            act.triggered.connect(lambda _=False, m=ms: self._set_poll_interval(m))
            self._poll_group.addAction(act)
            poll_menu.addAction(act)
            self._poll_actions.append(act)

        # Graph window submenu
        graph_menu = settings_menu.addMenu("&Graph Window")
        self._graph_window = timedelta(
            seconds=self.settings.value("graph_window_s", GRAPH_WINDOW.total_seconds(), type=int)
        )
        self._graph_group = QActionGroup(self)
        self._graph_group.setExclusive(True)
        self._graph_actions = []
        for label, secs in [("2 min", 120), ("5 min", 300), ("10 min", 600), ("15 min", 900)]:
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(secs == int(self._graph_window.total_seconds()))
            act.triggered.connect(lambda _=False, s=secs: self._set_graph_window(s))
            self._graph_group.addAction(act)
            graph_menu.addAction(act)
            self._graph_actions.append(act)

    def _on_close_to_tray_toggled(self, checked: bool):
        self.settings.setValue("minimize_to_tray", checked)

    def _on_start_in_tray_toggled(self, checked: bool):
        self.settings.setValue("start_in_tray", checked)

    def _autostart_enabled(self) -> bool:
        return os.path.exists(os.path.expanduser("~/.config/autostart/poweradjust3.desktop"))

    def _on_autostart_toggled(self, checked: bool):
        autostart_dir = os.path.expanduser("~/.config/autostart")
        dest = os.path.join(autostart_dir, "poweradjust3.desktop")
        src = os.path.join(os.path.dirname(os.path.abspath(__file__)), "poweradjust3.desktop")
        if checked:
            os.makedirs(autostart_dir, exist_ok=True)
            shutil.copy2(src, dest)
        else:
            if os.path.exists(dest):
                os.remove(dest)

    def _set_poll_interval(self, ms: int):
        self._poll_interval_ms = ms
        self.settings.setValue("poll_interval_ms", ms)
        self.poller.set_interval(ms)

    def _set_graph_window(self, secs: int):
        self._graph_window = timedelta(seconds=secs)
        self.settings.setValue("graph_window_s", secs)

    # ── Tray icon ───────────────────────────────────────────────────────────
    def _build_tray(self):
        self.tray = QSystemTrayIcon(self)
        self.tray.setIcon(self._make_icon())
        self.tray.setToolTip("Poweradjust 3")
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.tray = None
            return

        menu = QMenu()
        self._tray_status = QAction("Poweradjust 3", self)
        self._tray_status.setEnabled(False)
        menu.addAction(self._tray_status)
        menu.addSeparator()

        show_action = QAction("Show", self)
        show_action.triggered.connect(self._show_window)
        menu.addAction(show_action)

        quit_action = QAction("Quit", self)
        quit_action.triggered.connect(self._force_quit)
        menu.addAction(quit_action)

        self.tray.setContextMenu(menu)
        self.tray.activated.connect(self._on_tray_activated)
        self.tray.show()

    def _make_icon(self) -> QIcon:
        return _load_icon()

    def _on_tray_activated(self, reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            self._show_window()

    def _show_window(self):
        self.showNormal()
        self.activateWindow()

    # ── Signal connections ──────────────────────────────────────────────────
    def _connect_signals(self):
        self.slider.valueChanged.connect(self._on_slider_changed)
        self.mode_toggle.toggled.connect(self._on_mode_toggled)

    # ── Data handling ───────────────────────────────────────────────────────
    def _on_data(self, data: dict):
        self._daemon_connected = True
        temp = data.get("gpu_temp", 0.0)
        fan_pct = data.get("fan_pct", 0.0)
        mode = data.get("mode", "auto")
        is_idle = data.get("is_idle", False)

        now = datetime.now()
        self.timestamps.append(now)
        self.temps.append(temp)
        self.fan_pcts.append(fan_pct)

        # Update labels
        self.temp_label.setText(f"{temp:.1f}")
        self.fan_label.setText(f"{fan_pct:.0f}")

        if is_idle:
            self.status_label.setText(f"IDLE — fan at 0%  •  last update {now.strftime('%H:%M:%S')}")
            self.status_label.setStyleSheet("color: #8b949e;")
        else:
            self.status_label.setText(f"Daemon connected  •  last update {now.strftime('%H:%M:%S')}")
            self.status_label.setStyleSheet("")

        # Update tray tooltip + context menu status (GNOME ignores tooltips)
        if self.tray:
            idle_tag = "  •  IDLE" if is_idle else ""
            status_text = f"GPU: {temp:.0f}°C  •  Fan: {fan_pct:.0f}%{idle_tag}"
            self.tray.setToolTip(f"Poweradjust 3\n{status_text}")
            self._tray_status.setText(status_text)

        # Sync mode toggle from daemon (block signals to avoid feedback loop)
        is_manual = (mode == "manual")
        if self.mode_toggle.isChecked() != is_manual:
            self.mode_toggle.blockSignals(True)
            self.mode_toggle.setChecked(is_manual)
            self.mode_toggle.blockSignals(False)
            self.slider.setEnabled(is_manual)

        # Update graph
        if len(self.timestamps) > 1:
            x = [t.timestamp() for t in self.timestamps]
            self.temp_curve.setData(x, list(self.temps))
            self.fan_curve.setData(x, list(self.fan_pcts))

            # Auto-scroll x-axis
            now_ts = now.timestamp()
            self.graph.setXRange(now_ts - self._graph_window.total_seconds(), now_ts, padding=0.02)

        # Update slider if daemon changed speed (not from our slider)
        if abs(fan_pct - self._last_speed_set) > 1.0:
            self.slider.blockSignals(True)
            self.slider.setValue(int(fan_pct))
            self.slider.blockSignals(False)
            self.slider_value.setText(f"{fan_pct:.0f}%")

    def _on_poll_error(self, msg: str):
        if self._daemon_connected:
            self.status_label.setText("Connection lost — retrying...")
            self.status_label.setStyleSheet("color: #f85149;")
        else:
            self.status_label.setText(f"Daemon not reachable ({msg})")
            self.status_label.setStyleSheet("color: #f85149;")

    def _on_slider_changed(self, value: int):
        self.slider_value.setText(f"{value}%")
        self._last_speed_set = float(value)
        self._send_speed(value)

    def _send_speed(self, pct: int):
        """Send speed change to daemon via HTTP POST."""
        url = f"http://{API_HOST}:{API_PORT}/api/speed"
        req = QNetworkRequest(url)
        req.setHeader(QNetworkRequest.ContentTypeHeader, "application/json")
        body = json.dumps({"pct": pct}).encode()
        self._nam.post(req, body)

    def _on_mode_toggled(self, checked: bool):
        """Handle manual/auto mode toggle."""
        mode = "manual" if checked else "auto"
        self.slider.setEnabled(checked)
        self._send_mode(mode)

    def _send_mode(self, mode: str):
        """Send mode change to daemon via HTTP POST."""
        url = f"http://{API_HOST}:{API_PORT}/api/mode"
        req = QNetworkRequest(url)
        req.setHeader(QNetworkRequest.ContentTypeHeader, "application/json")
        body = json.dumps({"mode": mode}).encode()
        self._nam.post(req, body)

    # ── Window events ───────────────────────────────────────────────────────
    def closeEvent(self, event):
        """Minimize to tray instead of closing if setting is enabled."""
        minimize_to_tray = self.settings.value("minimize_to_tray", True, type=bool)
        if minimize_to_tray and self.tray and self.tray.isVisible():
            event.ignore()
            self.hide()
        else:
            self.poller.stop()
            event.accept()

    def _force_quit(self):
        self.poller.stop()
        if self.tray:
            self.tray.hide()
        QApplication.quit()


# ─── Entry point ─────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Poweradjust 3 Desktop UI")
    parser.add_argument("--tray", action="store_true",
                        help="Start minimized to system tray")
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setApplicationName("PowerAdjust3")
    app.setDesktopFileName("poweradjust3")
    app.setWindowIcon(_load_icon())
    app.setStyleSheet(DARK_QSS)

    # PyQtGraph global style
    pg.setConfigOption("background", "#0d1117")
    pg.setConfigOption("foreground", "#e6edf3")

    # Respect saved "start in tray" setting (CLI flag overrides)
    settings = QSettings("Aquacomputer", "PowerAdjust3")
    start_in_tray = args.tray or settings.value("start_in_tray", False, type=bool)

    window = PowerAdjustUI(start_in_tray=start_in_tray)
    if start_in_tray and window.tray:
        window.hide()
    else:
        window.show()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
