#!/usr/bin/env python3
"""
Poweradjust 3 — Desktop UI (PySide6 + PyQtGraph).

Multi-fan control panel. Connects to the running daemon via its HTTP API
(127.0.0.1:8765) to display real-time GPU temperatures and fan speeds for
all configured fan targets, and to control each fan independently.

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
import urllib.request
from collections import deque
from datetime import datetime, timedelta

from PySide6.QtCore import Qt, QSettings, QThread, Signal, QLoggingCategory, QLockFile, QStandardPaths
from PySide6.QtGui import QAction, QActionGroup, QIcon, QKeySequence, QPixmap, QPainter, QColor
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QSlider, QGroupBox, QSystemTrayIcon, QMenu, QSizePolicy,
    QFrame, QCheckBox, QMenuBar, QRadioButton, QButtonGroup,
)
import pyqtgraph as pg

# ─── Constants ───────────────────────────────────────────────────────────────
API_HOST = "127.0.0.1"
API_PORT = 8765
POLL_INTERVAL_MS = 1500
GRAPH_WINDOW = timedelta(minutes=5)
MAX_POINTS = 900

FAN_COLORS = ["#00d4aa", "#58a6ff", "#bc8cff", "#f778ba", "#ffd43b", "#69db7c"]


def _load_icon() -> QIcon:
    base = os.path.dirname(os.path.abspath(__file__))
    for name in ("icon.svg", "icon.png"):
        path = os.path.join(base, name)
        if os.path.exists(path):
            return QIcon(path)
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

QFrame#fanCard {
    background-color: #161b22;
    border: 2px solid #21262d;
    border-radius: 8px;
    padding: 8px;
}

QFrame#fanCard[selected="true"] {
    border-color: #00d4aa;
    background-color: #0d2624;
}

QFrame#fanCard:hover {
    border-color: #30363d;
}

QFrame#fanCard[selected="true"]:hover {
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
class PoweradjustUI(QMainWindow):
    def __init__(self, poller: DaemonPoller | None = None,
                 on_destroyed=None, history: dict | None = None):
        super().__init__()
        self.setWindowTitle("Poweradjust 3")
        self.setWindowIcon(_load_icon())
        self.setMinimumSize(720, 560)
        self.resize(860, 620)

        self.settings = QSettings("Aquacomputer", "Poweradjust3")
        self._daemon_connected = False
        self._quitting = False
        self._last_speed_set = 0.0

        # Per-fan data buffers for the graph (shared across window instances)
        if history is not None:
            self.timestamps = history["timestamps"]
            self._fan_temps = history["fan_temps"]
            self._fan_speeds = history["fan_speeds"]
        else:
            self.timestamps: deque[datetime] = deque(maxlen=MAX_POINTS)
            self._fan_temps: dict[str, deque] = {}
            self._fan_speeds: dict[str, deque] = {}

        # Fan selector state
        self._fan_ids: list[str] = []
        self._fan_names: dict[str, str] = {}
        self._fan_targets: dict[str, dict] = {}
        self._fan_graphs: dict[str, pg.PlotWidget] = {}
        self._fan_curves: dict[str, object] = {}
        self._fan_speed_curves: dict[str, object] = {}
        self._fan_cards: dict[str, QFrame] = {}
        self._fan_temp_labels: dict[str, QLabel] = {}
        self._fan_pct_labels: dict[str, QLabel] = {}
        self._fan_mode_labels: dict[str, QLabel] = {}
        self._fan_buttons: dict[str, QRadioButton] = {}
        self._fan_button_group: QButtonGroup | None = None
        self._selected_fan_id: str = ""

        self._on_destroyed = on_destroyed

        self._build_ui()
        self._build_menubar()
        self._connect_signals()

        # Poller is owned by main(); we just connect to its signals
        self.poller = poller
        if self.poller:
            self.poller.data_received.connect(self._on_data)
            self.poller.error_occurred.connect(self._on_poll_error)

    # ── UI construction ─────────────────────────────────────────────────────
    def _build_ui(self):
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        # ── Fan selector ──
        self.fan_selector = QGroupBox("Fans")
        self._fan_layout = QHBoxLayout(self.fan_selector)
        self._fan_layout.setSpacing(10)
        self._fan_layout.setContentsMargins(8, 4, 8, 4)
        self._fan_button_group = QButtonGroup(self)
        self._fan_button_group.setExclusive(True)
        layout.addWidget(self.fan_selector)

        # ── Graphs (one per fan, created dynamically) ──
        self._graph_layout = QVBoxLayout()
        self._graph_layout.setSpacing(6)
        layout.addLayout(self._graph_layout, stretch=1)

        # ── Fan speed control (per selected fan) ──
        control = QGroupBox("Fan Speed Control")
        clayout = QHBoxLayout(control)
        clayout.setSpacing(12)

        self._control_fan_label = QLabel("")
        self._control_fan_label.setStyleSheet(
            "font-weight: bold; font-size: 13px; color: #8b949e;"
        )
        self._control_fan_label.setMinimumWidth(100)

        self.mode_toggle = QCheckBox("Manual")
        self.mode_toggle.setToolTip(
            "Enable manual mode to set a fixed fan speed.\n"
            "Disable to let the daemon control speed based on GPU temperature."
        )
        self.mode_toggle.setChecked(False)

        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 100)
        self.slider.setValue(0)
        self.slider.setSingleStep(1)
        self.slider.setPageStep(5)
        self.slider.setTracking(True)
        self.slider.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.slider.setEnabled(False)

        self.slider_value = QLabel("0%")
        self.slider_value.setStyleSheet(
            "font-size: 18px; font-weight: bold; color: #ff9f43;"
        )
        self.slider_value.setMinimumWidth(60)
        self.slider_value.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        clayout.addWidget(self._control_fan_label)
        clayout.addWidget(self.mode_toggle)
        clayout.addWidget(self.slider, stretch=1)
        clayout.addWidget(self.slider_value)
        layout.addWidget(control)

        # ── Status bar ──
        self.status_label = QLabel("Connecting to daemon...")
        self.status_label.setObjectName("statusLabel")
        layout.addWidget(self.status_label)

    # ── Menu bar ────────────────────────────────────────────────────────────
    def _build_menubar(self):
        mb = self.menuBar()

        file_menu = mb.addMenu("&File")
        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence.StandardKey.Quit)
        quit_action.triggered.connect(self._force_quit)
        file_menu.addAction(quit_action)

        settings_menu = mb.addMenu("&Settings")

        self._close_to_tray_action = QAction("Close to Tray", self)
        self._close_to_tray_action.setCheckable(True)
        self._close_to_tray_action.setChecked(
            self.settings.value("close_to_tray", True, type=bool)
        )
        self._close_to_tray_action.toggled.connect(self._on_close_to_tray_toggled)
        settings_menu.addAction(self._close_to_tray_action)

        self._start_in_tray_action = QAction("Start in Tray", self)
        self._start_in_tray_action.setCheckable(True)
        self._start_in_tray_action.setChecked(
            self.settings.value("start_in_tray", False, type=bool)
        )
        self._start_in_tray_action.toggled.connect(self._on_start_in_tray_toggled)
        settings_menu.addAction(self._start_in_tray_action)

        self._autostart_action = QAction("Autostart", self)
        self._autostart_action.setCheckable(True)
        self._autostart_action.setChecked(self._autostart_enabled())
        self._autostart_action.toggled.connect(self._on_autostart_toggled)
        settings_menu.addAction(self._autostart_action)

        settings_menu.addSeparator()

        poll_menu = settings_menu.addMenu("Poll Interval")
        poll_group = QActionGroup(self)
        poll_group.setExclusive(True)
        current_ms = self.settings.value("poll_interval_ms", POLL_INTERVAL_MS, type=int)
        for ms, label in [(500, "0.5s"), (1000, "1s"), (1500, "1.5s"), (3000, "3s"), (5000, "5s")]:
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(ms == current_ms)
            act.triggered.connect(lambda _=False, m=ms: self._set_poll_interval(m))
            poll_group.addAction(act)
            poll_menu.addAction(act)

        graph_menu = settings_menu.addMenu("Graph Window")
        graph_group = QActionGroup(self)
        graph_group.setExclusive(True)
        current_min = self.settings.value("graph_window_min", 5, type=int)
        for mins, label in [(1, "1 min"), (5, "5 min"), (15, "15 min"), (30, "30 min")]:
            act = QAction(label, self)
            act.setCheckable(True)
            act.setChecked(mins == current_min)
            act.triggered.connect(lambda _=False, m=mins: self._set_graph_window(m))
            graph_group.addAction(act)
            graph_menu.addAction(act)

    # ── Settings handlers ───────────────────────────────────────────────────
    def _on_close_to_tray_toggled(self, checked: bool):
        self.settings.setValue("close_to_tray", checked)

    def _on_start_in_tray_toggled(self, checked: bool):
        self.settings.setValue("start_in_tray", checked)

    def _autostart_enabled(self) -> bool:
        autostart_dir = os.path.expanduser("~/.config/autostart")
        return os.path.exists(os.path.join(autostart_dir, "poweradjust3-ui.desktop"))

    def _on_autostart_toggled(self, checked: bool):
        autostart_dir = os.path.expanduser("~/.config/autostart")
        desktop_file = os.path.join(autostart_dir, "poweradjust3-ui.desktop")
        if checked:
            os.makedirs(autostart_dir, exist_ok=True)
            script = os.path.abspath(__file__)
            content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                "Name=Poweradjust 3 UI\n"
                f"Exec={shutil.which('python3') or sys.executable} {script}\n"
                "Terminal=false\n"
                "X-GNOME-Autostart-enabled=true\n"
            )
            with open(desktop_file, "w") as f:
                f.write(content)
        else:
            if os.path.exists(desktop_file):
                os.remove(desktop_file)

    def _set_poll_interval(self, ms: int):
        self.settings.setValue("poll_interval_ms", ms)
        self.poller.set_interval(ms)

    def _set_graph_window(self, minutes: int):
        self.settings.setValue("graph_window_min", minutes)
        now_ts = datetime.now().timestamp()
        x_range = (now_ts - minutes * 60, now_ts)
        for graph in self._fan_graphs.values():
            graph.setXRange(*x_range, padding=0)

    # ── Signal connections ──────────────────────────────────────────────────
    def _connect_signals(self):
        self.slider.valueChanged.connect(self._on_slider_changed)
        self.mode_toggle.toggled.connect(self._on_mode_toggled)

    # ── Data handling ───────────────────────────────────────────────────────
    def _on_data(self, data: dict):
        self._daemon_connected = True
        fans = data.get("fans", {})

        # Populate fan selector on first data
        if not self._fan_ids:
            self._populate_fan_selector(fans)

        # Update fan card labels
        for fid, fan_data in fans.items():
            state = fan_data.get("state", {})
            target = fan_data.get("target", {})
            temp = state.get("gpu_temp")
            pct = state.get("fan_pct")
            mode = state.get("mode", "auto")
            is_idle = state.get("is_idle", False)

            if fid in self._fan_temp_labels:
                self._fan_temp_labels[fid].setText(f"{temp:.0f}°C" if temp is not None else "--")
            if fid in self._fan_pct_labels:
                self._fan_pct_labels[fid].setText(f"{pct:.0f}%" if pct is not None else "--")
            if fid in self._fan_mode_labels:
                if is_idle:
                    self._fan_mode_labels[fid].setText("idle")
                    self._fan_mode_labels[fid].setStyleSheet("color: #8b949e;")
                elif mode == "manual":
                    self._fan_mode_labels[fid].setText("manual")
                    self._fan_mode_labels[fid].setStyleSheet("color: #ff9f43;")
                else:
                    self._fan_mode_labels[fid].setText("auto")
                    self._fan_mode_labels[fid].setStyleSheet("color: #00d4aa;")

        # Update control panel for selected fan
        if self._selected_fan_id and self._selected_fan_id in fans:
            fan_data = fans[self._selected_fan_id]
            state = fan_data.get("state", {})
            target = fan_data.get("target", {})
            self._fan_targets[self._selected_fan_id] = target

            min_pct = target.get("min_pct", 0)
            max_pct = target.get("max_pct", 100)
            self.slider.setRange(min_pct, max_pct)

            mode = state.get("mode", "auto")
            manual_pct = state.get("manual_pct", 0)
            fan_pct = state.get("fan_pct", 0)

            # Sync mode toggle (block signals to avoid feedback loop)
            self.mode_toggle.blockSignals(True)
            self.mode_toggle.setChecked(mode == "manual")
            self.mode_toggle.blockSignals(False)

            # Sync slider
            self.slider.blockSignals(True)
            if mode == "manual":
                self.slider.setEnabled(True)
                self.slider.setValue(int(manual_pct))
            else:
                self.slider.setEnabled(False)
                self.slider.setValue(int(fan_pct) if fan_pct is not None else 0)
            self.slider.blockSignals(False)

            self.slider_value.setText(f"{self.slider.value()}%")
            self._control_fan_label.setText(self._fan_names.get(self._selected_fan_id, ""))

        # Update graph curves
        self._update_graph()

        # Update status label
        fan_count = len(fans)
        idle_fans = [fid for fid, fd in fans.items() if fd.get("state", {}).get("is_idle")]
        idle_str = f"  ({len(idle_fans)} idle)" if idle_fans else ""
        self.status_label.setText(
            f"Connected — {fan_count} fan{'s' if fan_count != 1 else ''}{idle_str}"
        )


    def _on_poll_error(self, msg: str):
        self._daemon_connected = False
        self.status_label.setText(f"Disconnected — {msg}")

    # ── Graph update ────────────────────────────────────────────────────────
    def _update_graph(self):
        if not self.timestamps:
            return
        ts = [t.timestamp() for t in self.timestamps]
        for fid in self._fan_ids:
            temps = self._fan_temps.get(fid, deque())
            speeds = self._fan_speeds.get(fid, deque())
            if not temps:
                continue
            # Align to timestamps length (buffers may be shorter initially)
            offset = len(ts) - len(temps)
            t_slice = ts[max(0, offset):]
            if fid in self._fan_curves:
                self._fan_curves[fid].setData(t_slice, list(temps))
            if fid in self._fan_speed_curves:
                s_offset = len(ts) - len(speeds)
                s_slice = ts[max(0, s_offset):]
                self._fan_speed_curves[fid].setData(s_slice, list(speeds))

        # Set x-range to graph window
        window_min = self.settings.value("graph_window_min", 5, type=int)
        now_ts = datetime.now().timestamp()
        x_range = (now_ts - window_min * 60, now_ts)
        for graph in self._fan_graphs.values():
            graph.setXRange(*x_range, padding=0)

    # ── Fan selector ────────────────────────────────────────────────────────
    def _populate_fan_selector(self, fans: dict):
        self._fan_ids = list(fans.keys())
        for i, fid in enumerate(self._fan_ids):
            fan_data = fans[fid]
            target = fan_data.get("target", {})
            name = target.get("name", fid)
            color = FAN_COLORS[i % len(FAN_COLORS)]
            self._fan_names[fid] = name
            self._fan_targets[fid] = target
            self._fan_temps.setdefault(fid, deque(maxlen=MAX_POINTS))
            self._fan_speeds.setdefault(fid, deque(maxlen=MAX_POINTS))

            # Create fan card
            card = self._make_fan_card(fid, name, color)
            self._fan_cards[fid] = card
            self._fan_layout.addWidget(card)

            # Create a dedicated graph for this fan (dual Y-axis: temp left, speed right)
            graph = pg.PlotWidget()
            graph.setBackground("#0d1117")
            graph.setLabel("left", "Temp (°C)", color="#69db7c")
            graph.setLabel("right", "Speed (%)", color="#ffd43b")
            graph.getAxis("right").setPen(pg.mkPen("#ffd43b"))
            graph.getAxis("left").setPen(pg.mkPen("#69db7c"))
            graph.getAxis("bottom").setPen(pg.mkPen("#888"))
            graph.getAxis("left").setPen(pg.mkPen("#888"))
            graph.setTitle(f"  {name}", color="#ccc")
            graph.setYRange(0, 100)

            # Custom time axis: show HH:MM:SS instead of raw epoch
            time_axis = pg.DateAxisItem(orientation="bottom")
            time_axis.setPen(pg.mkPen("#888"))
            graph.setAxisItems({"bottom": time_axis})

            self._graph_layout.addWidget(graph)
            self._fan_graphs[fid] = graph

            # Legend must exist before plot() for auto-population
            legend = graph.addLegend(offset=(8, 8))
            legend.setPen(pg.mkPen("#888"))
            legend.setBrush(pg.mkBrush("#161b22"))

            # Temp curve (solid green, left axis)
            temp_pen = pg.mkPen("#69db7c", width=2)
            curve = graph.plot(pen=temp_pen, name="Temp")
            self._fan_curves[fid] = curve

            # Speed curve (dashed yellow, right axis)
            speed_pen = pg.mkPen("#ffd43b", width=2, style=Qt.DashLine)
            speed_curve = graph.plot(pen=speed_pen, name="Speed")
            self._fan_speed_curves[fid] = speed_curve

            # Color the legend text to match the curves
            temp_label = legend.getLabel("Temp")
            if temp_label:
                temp_label.setColor("#69db7c")
            speed_label = legend.getLabel("Speed")
            if speed_label:
                speed_label.setColor("#ffd43b")

        # Select first fan by default
        if self._fan_ids:
            first = self._fan_ids[0]
            self._selected_fan_id = first
            if first in self._fan_buttons:
                self._fan_buttons[first].setChecked(True)
            self._on_fan_card_toggled(first, True)

    def _make_fan_card(self, fan_id: str, name: str, color: str) -> QFrame:
        card = QFrame()
        card.setObjectName("fanCard")
        card.setProperty("selected", "false")
        card.setCursor(Qt.CursorShape.PointingHandCursor)
        card.setFixedHeight(72)
        card.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)

        vlayout = QVBoxLayout(card)
        vlayout.setContentsMargins(10, 6, 10, 6)
        vlayout.setSpacing(2)

        # Top row: color dot + name
        top_row = QHBoxLayout()
        top_row.setSpacing(6)
        dot = QLabel()
        dot.setFixedSize(10, 10)
        dot.setStyleSheet(
            f"background-color: {color}; border-radius: 5px;"
        )
        name_label = QLabel(name)
        name_label.setStyleSheet("font-weight: bold; font-size: 12px;")
        top_row.addWidget(dot)
        top_row.addWidget(name_label)
        top_row.addStretch()
        vlayout.addLayout(top_row)

        # Bottom row: temp + pct + mode
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)
        temp_label = QLabel("--")
        temp_label.setStyleSheet("font-size: 11px; color: #e6edf3;")
        pct_label = QLabel("--")
        pct_label.setStyleSheet("font-size: 11px; color: #ff9f43;")
        mode_label = QLabel("auto")
        mode_label.setStyleSheet("font-size: 11px; color: #00d4aa;")
        bottom_row.addWidget(temp_label)
        bottom_row.addWidget(pct_label)
        bottom_row.addWidget(mode_label)
        bottom_row.addStretch()
        vlayout.addLayout(bottom_row)

        # Hidden radio button for selection
        btn = QRadioButton()
        btn.setVisible(False)
        btn.toggled.connect(lambda checked, fid=fan_id: self._on_fan_card_toggled(fid, checked))
        self._fan_button_group.addButton(btn)
        self._fan_buttons[fan_id] = btn
        vlayout.addWidget(btn)

        # Store labels
        self._fan_temp_labels[fan_id] = temp_label
        self._fan_pct_labels[fan_id] = pct_label
        self._fan_mode_labels[fan_id] = mode_label

        # Click to select
        card.mousePressEvent = lambda e, fid=fan_id: self._select_fan(fid)
        return card

    def _select_fan(self, fan_id: str):
        if fan_id in self._fan_buttons:
            self._fan_buttons[fan_id].setChecked(True)

    def _on_fan_card_toggled(self, fan_id: str, checked: bool):
        if checked:
            self._selected_fan_id = fan_id
        for fid, card in self._fan_cards.items():
            card.setProperty("selected", "true" if fid == fan_id else "false")
            card.style().unpolish(card)
            card.style().polish(card)

    # ── Control handlers ────────────────────────────────────────────────────
    def _on_slider_changed(self, value: int):
        self.slider_value.setText(f"{value}%")
        if self.mode_toggle.isChecked() and self._selected_fan_id:
            self._send_speed(value)

    def _on_mode_toggled(self, checked: bool):
        if self._selected_fan_id:
            self._send_mode("manual" if checked else "auto")
        self.slider.setEnabled(checked)

    def _send_speed(self, pct: int):
        if not self._selected_fan_id:
            return
        url = f"http://{API_HOST}:{API_PORT}/api/fans/{self._selected_fan_id}/speed"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps({"pct": pct}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=3)
        except Exception:
            pass

    def _send_mode(self, mode: str):
        if not self._selected_fan_id:
            return
        url = f"http://{API_HOST}:{API_PORT}/api/fans/{self._selected_fan_id}/mode"
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps({"mode": mode}).encode(),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            urllib.request.urlopen(req, timeout=3)
        except Exception:
            pass

    # ── Window events ───────────────────────────────────────────────────────
    def closeEvent(self, event):
        if self._quitting:
            event.accept()
            return
        if self._close_to_tray_action.isChecked():
            if self._on_destroyed:
                self._on_destroyed()
            self.deleteLater()
            event.accept()
        else:
            self._force_quit()
            event.accept()

    def _force_quit(self):
        self._quitting = True
        QApplication.quit()

    # ── Icon helper ─────────────────────────────────────────────────────────
    def _make_icon(self) -> QIcon:
        return _load_icon()


# ─── Entry point ─────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(description="Poweradjust 3 UI")
    parser.add_argument("--tray", action="store_true", help="Start minimized to system tray")
    args = parser.parse_args()

    QLoggingCategory.setFilterRules("qt.qpa.services=false")

    app = QApplication(sys.argv)
    app.setApplicationName("Poweradjust3")
    app.setDesktopFileName("poweradjust3")
    app.setStyleSheet(DARK_QSS)
    app.setQuitOnLastWindowClosed(False)

    lock = QLockFile(os.path.join(QStandardPaths.writableLocation(QStandardPaths.TempLocation), "poweradjust3-ui.lock"))
    if not lock.tryLock(100):
        print("Poweradjust 3 UI is already running.")
        sys.exit(0)

    settings = QSettings("Aquacomputer", "Poweradjust3")
    start_in_tray = args.tray or settings.value("start_in_tray", False, type=bool)

    # Tray icon and menu are owned here (parented to app) so they survive
    # window destruction. The window is created/destroyed on demand.
    tray = QSystemTrayIcon(_load_icon(), app)
    tray.setToolTip("Poweradjust 3")
    tray_menu = QMenu()

    poller = DaemonPoller()
    state = {"window": None, "fan_actions": {}}
    history = {"timestamps": deque(maxlen=MAX_POINTS), "fan_temps": {}, "fan_speeds": {}}

    def _record_data(data: dict):
        """Append poll data to shared history buffers (runs continuously)."""
        fans = data.get("fans", {})
        if not fans:
            return
        history["timestamps"].append(datetime.now())
        for fid, fan_data in fans.items():
            st = fan_data.get("state", {})
            temp = st.get("gpu_temp")
            pct = st.get("fan_pct")
            if temp is not None:
                history["fan_temps"].setdefault(fid, deque(maxlen=MAX_POINTS)).append(temp)
            if pct is not None:
                history["fan_speeds"].setdefault(fid, deque(maxlen=MAX_POINTS)).append(pct)

    def _update_tray_fan_status(data: dict):
        """Update tray menu fan status lines and tooltip from poller data."""
        fans = data.get("fans", {})
        if not fans:
            return
        # Find the first separator to insert before
        first_sep = None
        for act in tray_menu.actions():
            if act.isSeparator():
                first_sep = act
                break
        # Update or create fan actions (keyed by fan ID)
        tooltip_parts = []
        seen_ids = set()
        for fid, fan_data in fans.items():
            seen_ids.add(fid)
            st = fan_data.get("state", {})
            target = fan_data.get("target", {})
            name = target.get("name", fid)
            temp = st.get("gpu_temp")
            pct = st.get("fan_pct")
            line = f"{name}: {temp:.0f}°C / {pct:.0f}%" if temp is not None and pct is not None else f"{name}: --"
            tooltip_parts.append(line)
            if fid in state["fan_actions"]:
                state["fan_actions"][fid].setText(line)
            else:
                act = QAction(line, tray_menu)
                act.setEnabled(False)
                if first_sep:
                    tray_menu.insertAction(first_sep, act)
                else:
                    tray_menu.addAction(act)
                state["fan_actions"][fid] = act
        # Remove actions for fans that no longer exist
        for fid in list(state["fan_actions"]):
            if fid not in seen_ids:
                tray_menu.removeAction(state["fan_actions"].pop(fid))
        if tooltip_parts:
            tray.setToolTip(" | ".join(tooltip_parts))

    def _show_window():
        if state["window"] is not None:
            state["window"].show()
            state["window"].activateWindow()
            return
        w = PoweradjustUI(
            poller=poller,
            on_destroyed=lambda: state.update(window=None),
            history=history,
        )
        state["window"] = w
        w.show()

    def _quit():
        if state["window"] is not None:
            state["window"]._quitting = True
            state["window"].deleteLater()
            state["window"] = None
        poller.stop()
        app.quit()

    def _reset_tray_menu():
        """Reset tray menu to default state (no window open)."""
        tray_menu.clear()
        action = QAction("Poweradjust 3", tray_menu)
        action.setEnabled(False)
        tray_menu.addAction(action)
        tray_menu.addSeparator()
        show_action = QAction("Show", tray_menu)
        show_action.triggered.connect(_show_window)
        tray_menu.addAction(show_action)
        tray_menu.addSeparator()
        quit_action = QAction("Quit", tray_menu)
        quit_action.triggered.connect(_quit)
        tray_menu.addAction(quit_action)

    def _on_tray_activated(reason):
        if reason == QSystemTrayIcon.ActivationReason.Trigger:
            _show_window()

    _reset_tray_menu()
    tray.setContextMenu(tray_menu)
    tray.activated.connect(_on_tray_activated)
    tray.show()

    poller.data_received.connect(_record_data)
    poller.data_received.connect(_update_tray_fan_status)
    poller.start()

    if not start_in_tray:
        _show_window()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
