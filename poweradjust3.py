#!/usr/bin/env python3
"""
Aquacomputer Poweradjust 3 — Linux fan speed controller.

Protocol reverse-engineered from USBPcap captures of Aquasuite (Windows).

Write protocol (via os.write on /dev/hidrawN):
  1. ReportID 4, 46 bytes: [0x04, 0x01, speed(0-255), 0x00 × 43]
  2. ReportID 1, 6 bytes:  [0x01, 0x02, 0x00, 0x00, 0x00, 0x00]  (commit)

Read protocol (via HIDIOCGFEATURE ioctl):
  ReportID 3, 50 bytes: full config state

Usage:
    python3 poweradjust3.py --set-speed 75
    python3 poweradjust3.py --status
    python3 poweradjust3.py --read-config
    python3 poweradjust3.py --set-speed 50 --read-config
    python3 poweradjust3.py --daemon --gpu-id 0 --min-temp 30 --max-temp 80
"""

import argparse
import fcntl
import json
import os
import select
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

# ─── HID ioctl definitions ───────────────────────────────────────────────────
_IOC_READ = 2
_IOC_WRITE = 1


def _ioc(direction: int, type_char: str, nr: int, size: int) -> int:
    return (direction << 30) | (size << 16) | (ord(type_char) << 8) | nr


def hidioctl_feature_read(fd: int, report_id: int, length: int) -> bytes:
    """Read a HID feature report via HIDIOCGFEATURE."""
    buf = bytearray(length)
    buf[0] = report_id
    ioctl_nr = _ioc(_IOC_READ | _IOC_WRITE, 'H', 0x07, length)
    return fcntl.ioctl(fd, ioctl_nr, bytes(buf))


# ─── Report constants ────────────────────────────────────────────────────────
REPORT_ID_STATUS = 0x01
REPORT_ID_CONFIG_READ = 0x03   # 50 bytes, read via ioctl
REPORT_ID_CONFIG_WRITE = 0x04  # 46 bytes, write via os.write
CONFIG_READ_LENGTH = 50
CONFIG_WRITE_LENGTH = 46

# Config report offset for current fan speed (raw 0-255)
CONFIG_SPEED_OFFSET = 13

# Below this percentage the fan physically stops spinning
MIN_FAN_PCT = 47.0

# GPU utilization (%) below which the GPU is considered inactive
IDLE_UTIL_THRESHOLD = 5

# Temperature (°C) above which idle mode is never entered (safety floor)
IDLE_TEMP_FLOOR = 45.0

# Snap to min_pct when computed value is within this many percentage points
SNAP_THRESHOLD_PCT = 8.0

# Log level: PA3_LOG_LEVEL env var — "debug", "info" (default), or "warn"
LOG_LEVEL = os.environ.get("PA3_LOG_LEVEL", "info").lower()
_LOG_THRESHOLDS = {"debug": 0, "info": 1, "warn": 2}
_LOG_THRESHOLD = _LOG_THRESHOLDS.get(LOG_LEVEL, 1)


def _log(level: str, msg: str) -> None:
    """Print msg if level meets the configured threshold."""
    if _LOG_THRESHOLDS.get(level, 1) >= _LOG_THRESHOLD:
        ts = time.strftime("%H:%M:%S")
        print(f"  [{ts}]  {msg}", flush=True)

# Status report offsets (50-byte input report) — unverified, device rarely pushes
ST_TEMP1_OFFSET = 0x01
ST_TEMP2_OFFSET = 0x03
ST_FLOW_OFFSET = 0x09
ST_FAN_RPM_OFFSET = 0x0B
ST_FAN_VOLTAGE_OFFSET = 0x07
ST_FAN_CURRENT_OFFSET = 0x05
ST_FIRMWARE_OFFSET = 0x21


# ─── Device operations ───────────────────────────────────────────────────────
def open_device(path: str) -> int:
    """Open the HID device and return an int file descriptor."""
    try:
        fd = os.open(path, os.O_RDWR)
    except PermissionError:
        print(f"Error: Permission denied on {path}", file=sys.stderr)
        print(f"Ensure you're in the 'plugdev' group:  sudo usermod -aG plugdev $USER", file=sys.stderr)
        print(f"Or run with: sudo python3 {sys.argv[0]} ...", file=sys.stderr)
        sys.exit(1)
    except FileNotFoundError:
        print(f"Error: {path} not found. Is the Poweradjust 3 connected?", file=sys.stderr)
        sys.exit(1)
    return fd


def read_config(fd: int) -> bytearray:
    """Read the current 50-byte config report (ID 0x03) via ioctl."""
    raw = hidioctl_feature_read(fd, REPORT_ID_CONFIG_READ, CONFIG_READ_LENGTH)
    return bytearray(raw)


def read_speed(fd: int) -> int:
    """Read the current fan speed (raw 0-255) from the config report."""
    config = read_config(fd)
    return config[CONFIG_SPEED_OFFSET]


def _pct_to_raw(percent: float) -> int:
    """Convert a 0-100 percentage to a 0-255 raw speed byte (clamped)."""
    raw = int(round(percent / 100.0 * 255))
    return max(0, min(255, raw))


def write_speed(fd: int, percent: float, bypass_min: bool = False) -> None:
    """
    Set fan speed by writing a ReportID 4 payload (46 bytes) followed by
    a ReportID 1 commit (6 bytes). Speed is 0-255 (255 = 100%).
    Clamps to MIN_FAN_PCT (47%) — below this the fan stops spinning.

    If bypass_min is True, the MIN_FAN_PCT clamp is skipped (used for
    idle mode where the fan is intentionally stopped).
    """
    if not 0 <= percent <= 100:
        raise ValueError(f"Speed must be 0-100, got {percent}")

    if percent < MIN_FAN_PCT and not bypass_min:
        _log("warn", f"Warning: {percent:.0f}% is below the {MIN_FAN_PCT:.0f}% minimum — "
                     f"clamping (fan stops below this).")
        percent = MIN_FAN_PCT

    raw_speed = _pct_to_raw(percent)

    # Build 46-byte ReportID 4 payload: [0x04, 0x01, speed, zeros...]
    report = bytearray(CONFIG_WRITE_LENGTH)
    report[0] = REPORT_ID_CONFIG_WRITE  # 0x04
    report[1] = 0x01                     # flag (observed in all captures)
    report[2] = raw_speed                # speed 0-255

    os.write(fd, bytes(report))

    # Commit: ReportID 1, 6 bytes
    commit = bytes([0x01, 0x02, 0x00, 0x00, 0x00, 0x00])
    os.write(fd, commit)


def read_status(fd: int, timeout: float = 1.0) -> bytes:
    """
    Read the status report (ID 0x01) from the interrupt endpoint.
    The device rarely pushes reports when idle — this will timeout quickly.
    """
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"No status report received within {timeout}s")
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            continue
        data = os.read(fd, 512)
        if len(data) >= 50 and data[0] == REPORT_ID_STATUS:
            return data[:50]
        # Got a different report or short read — keep waiting


def show_status(fd: int) -> None:
    """Read and display the status report."""
    # Always show configured speed (from config report, reliable)
    try:
        raw_speed = read_speed(fd)
        pct = raw_speed / 255.0 * 100.0
        print(f"  Fan speed:      {raw_speed} ({pct:.0f}%)")
    except OSError:
        print("  Fan speed:      (unreadable)")

    try:
        st = read_status(fd)
    except TimeoutError:
        print("  (No live status — device not pushing input reports)")
        return

    temp1 = struct.unpack_from('<H', st, ST_TEMP1_OFFSET)[0] / 10.0
    temp2 = struct.unpack_from('<H', st, ST_TEMP2_OFFSET)[0] / 10.0
    flow = struct.unpack_from('<H', st, ST_FLOW_OFFSET)[0]
    rpm = struct.unpack_from('<H', st, ST_FAN_RPM_OFFSET)[0]
    voltage = struct.unpack_from('<H', st, ST_FAN_VOLTAGE_OFFSET)[0] / 10.0
    current = struct.unpack_from('<H', st, ST_FAN_CURRENT_OFFSET)[0] / 10.0
    firmware = struct.unpack_from('<H', st, ST_FIRMWARE_OFFSET)[0]

    print(f"  Temperature 1:  {temp1:.1f} °C")
    print(f"  Temperature 2:  {temp2:.1f} °C")
    print(f"  Flow rate:      {flow} L/h")
    print(f"  Fan RPM:        {rpm}")
    print(f"  Fan voltage:    {voltage:.1f} V")
    print(f"  Fan current:    {current:.1f} mA")
    print(f"  Firmware:       {firmware}")


def show_config(fd: int) -> None:
    """Dump the current config report (read via ioctl)."""
    config = read_config(fd)
    print(f"  Raw:   {config.hex()}")


# ─── Daemon: GPU-temp-driven fan control ─────────────────────────────────────
_GPU_HWMON_DRIVERS = ("nvidia", "amdgpu", "i915")


@dataclass
class GpuInfo:
    """A discovered GPU with its available temperature sources."""
    id: str              # PCI bus ID, e.g. "0000:83:00.0"
    name: str            # e.g. "Tesla P40"
    sources: list[str]   # available sources: "nvidia-smi", "hwmon"


def _enumerate_nvidia_smi() -> list[GpuInfo]:
    """Discover GPUs via nvidia-smi."""
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=index,name,pci.bus_id",
             "--format=csv,noheader"],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return []
    except (OSError, subprocess.TimeoutExpired):
        return []
    gpus = []
    for line in result.stdout.strip().splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) >= 3:
            gpus.append(GpuInfo(id=parts[2], name=parts[1], sources=["nvidia-smi"]))
    return gpus


def _enumerate_hwmon() -> list[GpuInfo]:
    """Discover GPUs via /sys/class/hwmon."""
    hwmon_base = Path("/sys/class/hwmon")
    if not hwmon_base.is_dir():
        return []
    gpus = []
    for hwmon in sorted(hwmon_base.glob("hwmon*")):
        try:
            name = (hwmon / "name").read_text().strip()
        except OSError:
            continue
        if name not in _GPU_HWMON_DRIVERS:
            continue
        device = hwmon / "device"
        if not device.exists():
            continue
        try:
            pci_path = device.resolve().as_posix()
        except OSError:
            continue
        pci_id = pci_path.rstrip("/").split("/")[-1]
        gpus.append(GpuInfo(id=pci_id, name=name, sources=["hwmon"]))
    return gpus


def enumerate_gpus() -> list[GpuInfo]:
    """Discover all GPUs from all available sources, merging duplicates."""
    seen: dict[str, GpuInfo] = {}
    for gpu in _enumerate_nvidia_smi() + _enumerate_hwmon():
        if gpu.id in seen:
            if "hwmon" not in seen[gpu.id].sources:
                seen[gpu.id].sources.append("hwmon")
            if seen[gpu.id].name in _GPU_HWMON_DRIVERS and gpu.name not in _GPU_HWMON_DRIVERS:
                seen[gpu.id].name = gpu.name
        else:
            seen[gpu.id] = GpuInfo(id=gpu.id, name=gpu.name, sources=list(gpu.sources))
    return list(seen.values())


def read_gpu_temp_hwmon(gpu_id: str) -> float:
    """Read GPU temperature from /sys/class/hwmon. gpu_id should be a PCI bus ID."""
    hwmon_base = Path("/sys/class/hwmon")
    if not hwmon_base.is_dir():
        raise RuntimeError("hwmon not available")
    for hwmon in sorted(hwmon_base.glob("hwmon*")):
        try:
            name = (hwmon / "name").read_text().strip()
        except OSError:
            continue
        if name not in _GPU_HWMON_DRIVERS:
            continue
        device = hwmon / "device"
        if not device.exists():
            continue
        try:
            pci_path = device.resolve().as_posix()
        except OSError:
            continue
        if gpu_id in pci_path:
            try:
                raw = int((hwmon / "temp1_input").read_text().strip())
                return raw / 1000.0
            except (OSError, ValueError) as e:
                raise RuntimeError(f"hwmon read failed for {gpu_id}: {e}")
    raise RuntimeError(f"No hwmon GPU device found matching PCI ID {gpu_id}")


def read_gpu_temp_nvidia_smi(gpu_id: str) -> float:
    """Read GPU temperature via nvidia-smi. Returns temperature in °C."""
    cmd = [
        "nvidia-smi", f"--id={gpu_id}",
        "--query-gpu=temperature.gpu",
        "--format=csv,noheader,nounits",
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise RuntimeError(f"nvidia-smi failed: {result.stderr.strip()}")
    return float(result.stdout.strip())


def read_gpu_utilization(gpu_id: str) -> float | None:
    """Read GPU utilization (%) via nvidia-smi. Returns None on failure."""
    try:
        cmd = [
            "nvidia-smi", f"--id={gpu_id}",
            "--query-gpu=utilization.gpu",
            "--format=csv,noheader,nounits",
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            return None
        return float(result.stdout.strip())
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def read_gpu_temp(gpu: GpuInfo) -> float:
    """Read GPU temperature, trying each available source (hwmon first, then nvidia-smi)."""
    errors = []
    for source in gpu.sources:
        try:
            if source == "hwmon":
                return read_gpu_temp_hwmon(gpu.id)
            elif source == "nvidia-smi":
                return read_gpu_temp_nvidia_smi(gpu.id)
        except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            errors.append(f"{source}: {e}")
    raise RuntimeError(f"All sources failed for {gpu.id}: {'; '.join(errors)}")


def _map_temp_to_pct(temp: float, min_temp: float, max_temp: float,
                     min_pct: float, max_pct: float) -> float:
    """Map a GPU temperature to a fan percentage via linear interpolation."""
    clamped = max(min_temp, min(max_temp, temp))
    if max_temp == min_temp:
        return min_pct
    frac = (clamped - min_temp) / (max_temp - min_temp)
    pct = min_pct + frac * (max_pct - min_pct)
    if pct - min_pct < SNAP_THRESHOLD_PCT:
        return min_pct
    return pct


def _daemon_tick(fd: int, temp: float, min_temp: float, max_temp: float,
                 min_pct: float, max_pct: float, last_raw: int | None) -> int:
    """
    Compute the target speed for the current temperature and write to the
    device if the raw byte changed. Returns the new raw speed value.
    """
    pct = _map_temp_to_pct(temp, min_temp, max_temp, min_pct, max_pct)
    raw_speed = _pct_to_raw(pct)

    if raw_speed != last_raw:
        if last_raw is None:
            _log("info", f"fan set to {pct:.0f}% (raw {raw_speed})")
        elif raw_speed > last_raw:
            _log("info", f"fan speed UP   {last_raw} → {raw_speed}  ({pct:.0f}%)  GPU {temp:.0f}°C")
        else:
            _log("info", f"fan speed DOWN {last_raw} → {raw_speed}  ({pct:.0f}%)  GPU {temp:.0f}°C")
        write_speed(fd, pct)

    return raw_speed


def run_daemon(fd: int, gpu_id: str, min_temp: float, max_temp: float,
               min_pct: float, max_pct: float, interval: int,
               state: "DaemonState | None" = None,
               idle_timeout: int = 0,
               idle_pct: float | None = None) -> None:
    """
    Poll all GPU temperatures and map the selected GPU's temp linearly to fan speed.
    Only writes to the device when the quantized 0-255 speed byte changes.

    If idle_timeout > 0, the fan is set to idle_pct after GPU utilization stays
    below IDLE_UTIL_THRESHOLD% AND temperature stays below IDLE_TEMP_FLOOR for
    idle_timeout consecutive seconds. Idle exits immediately when utilization
    rises above the threshold or temperature exceeds the floor.
    """
    if idle_pct is None:
        idle_pct = min_pct
    if min_temp >= max_temp:
        raise ValueError("--min-temp must be less than --max-temp")
    if min_pct > max_pct:
        raise ValueError("--min-pct must be less than or equal to --max-pct")

    # Enumerate all GPUs at startup
    all_gpus = enumerate_gpus()
    if not all_gpus:
        _log("warn", "No GPUs detected — daemon will retry each tick")

    # Find the fan-control target GPU
    target_gpu = None
    for gpu in all_gpus:
        if gpu.id == gpu_id or gpu.id.endswith(gpu_id):
            target_gpu = gpu
            break
    if target_gpu is None:
        # Try matching by nvidia-smi index (e.g. "0" matches first GPU)
        if gpu_id.isdigit() and int(gpu_id) < len(all_gpus):
            target_gpu = all_gpus[int(gpu_id)]
    if target_gpu is None and all_gpus:
        _log("warn", f"GPU {gpu_id} not found in enumerated GPUs: "
                     f"{[g.id for g in all_gpus]} — using first GPU")
        target_gpu = all_gpus[0]

    last_raw_speed = None
    idle_since: float | None = None  # monotonic time when idle conditions first became true
    is_idle = False

    idle_msg = f"  idle {idle_timeout}s → {idle_pct:.0f}%" if idle_timeout > 0 else ""
    gpu_desc = f"GPU {target_gpu.id} ({target_gpu.name})" if target_gpu else f"GPU {gpu_id}"
    _log("info", f"Daemon: {gpu_desc}  temp {min_temp:.0f}–{max_temp:.0f}°C → "
                 f"fan {min_pct:.0f}–{max_pct:.0f}%  (poll every {interval}s){idle_msg}")
    if len(all_gpus) > 1:
        _log("info", f"  monitoring {len(all_gpus)} GPUs: "
                     + ", ".join(f"{g.id} ({g.name})" for g in all_gpus))
    _log("info", "Ctrl+C to stop.")

    if state is not None:
        with state.lock:
            state.gpu_names = {g.id: g.name for g in all_gpus}
            state.gpu_id = target_gpu.id if target_gpu else gpu_id
            state.all_gpu_ids = [g.id for g in all_gpus]

    try:
        while True:
            try:
                # Poll all GPUs each tick
                gpu_temps: dict[str, float] = {}
                for gpu in all_gpus:
                    try:
                        gpu_temps[gpu.id] = read_gpu_temp(gpu)
                    except (RuntimeError, OSError) as e:
                        _log("debug", f"GPU {gpu.id} read failed: {e}")

                # Read shared state (allows runtime GPU target switching)
                if state is not None:
                    with state.lock:
                        current_gpu_id = state.gpu_id
                        mode = state.mode
                        manual_pct = state.manual_pct
                else:
                    current_gpu_id = gpu_id
                    mode = "auto"
                    manual_pct = 50.0

                # Resolve target GPU from current_gpu_id each tick
                tick_target = None
                for gpu in all_gpus:
                    if gpu.id == current_gpu_id or gpu.id.endswith(current_gpu_id):
                        tick_target = gpu
                        break
                if tick_target is None and current_gpu_id.isdigit():
                    idx = int(current_gpu_id)
                    if idx < len(all_gpus):
                        tick_target = all_gpus[idx]

                if tick_target is None or tick_target.id not in gpu_temps:
                    _log("warn", f"Target GPU {current_gpu_id} not readable — retrying next tick")
                    time.sleep(interval)
                    continue
                temp = gpu_temps[tick_target.id]

                # Read GPU utilization for idle detection
                util = read_gpu_utilization(tick_target.id)

                if mode == "manual":
                    # Manual mode: exit idle if active
                    if is_idle:
                        _log("info", f"IDLE EXIT (manual mode) — GPU {temp:.0f}°C — restoring fan to {min_pct:.0f}%")
                        write_speed(fd, min_pct, bypass_min=(min_pct < MIN_FAN_PCT))
                        last_raw_speed = _pct_to_raw(min_pct)
                        is_idle = False
                        idle_since = None
                        if state is not None:
                            with state.lock:
                                state.is_idle = False

                    pct = manual_pct
                    raw_speed = _pct_to_raw(pct)
                    if raw_speed != last_raw_speed:
                        if last_raw_speed is None:
                            _log("info", f"fan set to {pct:.0f}% (manual, raw {raw_speed})")
                        else:
                            _log("info", f"fan speed (manual) {last_raw_speed} → {raw_speed}  ({pct:.0f}%)")
                        write_speed(fd, pct)
                        last_raw_speed = raw_speed
                    _log("debug", f"GPU {temp:.0f}°C | manual fan {pct:.0f}% (raw {raw_speed})")
                else:
                    # Auto mode: handle idle logic
                    if idle_timeout > 0:
                        if is_idle:
                            # Exit idle if GPU is active or hot
                            if (util is not None and util >= IDLE_UTIL_THRESHOLD) or temp >= IDLE_TEMP_FLOOR:
                                reason = f"util {util:.0f}%" if (util is not None and util >= IDLE_UTIL_THRESHOLD) else f"temp {temp:.0f}°C"
                                _log("info", f"IDLE EXIT — {reason} — restoring fan to {min_pct:.0f}%")
                                write_speed(fd, min_pct, bypass_min=(min_pct < MIN_FAN_PCT))
                                last_raw_speed = _pct_to_raw(min_pct)
                                is_idle = False
                                idle_since = None
                                if state is not None:
                                    with state.lock:
                                        state.is_idle = False
                                pct = min_pct
                                _log("debug", f"GPU {temp:.0f}°C → fan {pct:.0f}% (raw {last_raw_speed})")
                            else:
                                # Still idle — fan stays at idle_pct
                                pct = idle_pct
                                last_raw_speed = _pct_to_raw(idle_pct)
                                _log("debug", f"GPU {temp:.0f}°C | IDLE (fan {idle_pct:.0f}%)")
                        else:
                            # Not idle — check if GPU is idle (low util + cool)
                            if util is not None and util < IDLE_UTIL_THRESHOLD and temp < IDLE_TEMP_FLOOR:
                                if idle_since is None:
                                    idle_since = time.monotonic()
                                elif (time.monotonic() - idle_since) >= idle_timeout:
                                    current_pct = _map_temp_to_pct(temp, min_temp, max_temp, min_pct, max_pct)
                                    _log("info", f"IDLE ENTER — GPU {temp:.0f}°C, util {util:.0f}% "
                                                 f"for {idle_timeout}s — fan {current_pct:.0f}% → {idle_pct:.0f}%")
                                    write_speed(fd, idle_pct, bypass_min=(idle_pct < MIN_FAN_PCT))
                                    last_raw_speed = _pct_to_raw(idle_pct)
                                    is_idle = True
                                    if state is not None:
                                        with state.lock:
                                            state.is_idle = True
                                    pct = idle_pct
                                    _log("debug", f"GPU {temp:.0f}°C | IDLE (fan {idle_pct:.0f}%)")
                                else:
                                    # Waiting for idle timeout — normal auto mode
                                    last_raw_speed = _daemon_tick(fd, temp, min_temp, max_temp,
                                                                  min_pct, max_pct, last_raw_speed)
                                    pct = _map_temp_to_pct(temp, min_temp, max_temp, min_pct, max_pct)
                                    _log("debug", f"GPU {temp:.0f}°C → fan {pct:.0f}% (raw {last_raw_speed})")
                            else:
                                # GPU is active or hot — reset idle timer
                                idle_since = None
                                last_raw_speed = _daemon_tick(fd, temp, min_temp, max_temp,
                                                              min_pct, max_pct, last_raw_speed)
                                pct = _map_temp_to_pct(temp, min_temp, max_temp, min_pct, max_pct)
                                _log("debug", f"GPU {temp:.0f}°C → fan {pct:.0f}% (raw {last_raw_speed})")
                    else:
                        # No idle timeout configured — normal auto mode
                        last_raw_speed = _daemon_tick(fd, temp, min_temp, max_temp,
                                                      min_pct, max_pct, last_raw_speed)
                        pct = _map_temp_to_pct(temp, min_temp, max_temp, min_pct, max_pct)
                        _log("debug", f"GPU {temp:.0f}°C → fan {pct:.0f}% (raw {last_raw_speed})")

                if state is not None:
                    with state.lock:
                        state.gpu_temp = temp
                        state.gpu_utilization = util
                        state.gpu_temps = gpu_temps
                        state.fan_pct = pct
                        state.fan_raw = last_raw_speed
                        state.last_update = time.monotonic()
            except OSError as e:
                _log("warn", f"device error: {e} — retrying next tick")
            except RuntimeError as e:
                _log("warn", f"GPU read error: {e} — retrying next tick")

            time.sleep(interval)
    except KeyboardInterrupt:
        print("\n  Stopped.")


# ─── HTTP API (for desktop UI) ───────────────────────────────────────────────
class DaemonState:
    """Shared state between the daemon loop and the HTTP API thread."""

    def __init__(self):
        self.lock = threading.Lock()
        self.gpu_temp: float = 0.0
        self.gpu_temps: dict[str, float] = {}
        self.gpu_names: dict[str, str] = {}
        self.fan_pct: float = 0.0
        self.fan_raw: int = 0
        self.last_update: float = 0.0
        self.fd: int | None = None
        self.gpu_id: str = "0"
        self.all_gpu_ids: list[str] = []
        self.mode: str = "auto"       # "auto" or "manual"
        self.manual_pct: float = 50.0  # fixed speed when in manual mode
        self.is_idle: bool = False     # True when fan is at 0% due to idle timeout
        self.gpu_utilization: float | None = None  # GPU utilization % (None if unreadable)


class _APIHandler(BaseHTTPRequestHandler):
    """Minimal JSON API handler for the Poweradjust 3 daemon."""

    state: DaemonState  # set by the server factory

    def _json(self, code: int, obj: dict) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/api/health":
            self._json(200, {"ok": True})
        elif self.path == "/api/status":
            with self.state.lock:
                self._json(200, {
                    "gpu_temp": self.state.gpu_temp,
                    "gpu_temps": self.state.gpu_temps,
                    "gpu_names": self.state.gpu_names,
                    "gpu_id": self.state.gpu_id,
                    "all_gpu_ids": self.state.all_gpu_ids,
                    "fan_pct": self.state.fan_pct,
                    "fan_raw": self.state.fan_raw,
                    "last_update": self.state.last_update,
                    "mode": self.state.mode,
                    "manual_pct": self.state.manual_pct,
                    "is_idle": self.state.is_idle,
                    "gpu_utilization": self.state.gpu_utilization,
                })
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path == "/api/speed":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                pct = float(data["pct"])
            except (json.JSONDecodeError, KeyError, ValueError):
                self._json(400, {"error": "expected JSON body: {\"pct\": 0-100}"})
                return
            if not 0 <= pct <= 100:
                self._json(400, {"error": "pct must be 0-100"})
                return
            with self.state.lock:
                if self.state.fd is None:
                    self._json(503, {"error": "device not available"})
                    return
                try:
                    write_speed(self.state.fd, pct)
                    raw = _pct_to_raw(pct)
                    self.state.fan_pct = pct
                    self.state.fan_raw = raw
                    self.state.manual_pct = pct
                    self.state.mode = "manual"
                    self.state.last_update = time.monotonic()
                    self._json(200, {"ok": True, "pct": pct, "raw": raw, "mode": "manual"})
                except Exception as e:
                    self._json(500, {"error": str(e)})
        elif self.path == "/api/mode":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                mode = data["mode"]
            except (json.JSONDecodeError, KeyError, ValueError):
                self._json(400, {"error": "expected JSON body: {\"mode\": \"auto\"|\"manual\"}"})
                return
            if mode not in ("auto", "manual"):
                self._json(400, {"error": "mode must be 'auto' or 'manual'"})
                return
            with self.state.lock:
                self.state.mode = mode
                self.state.last_update = time.monotonic()
                if mode == "manual":
                    self.state.fan_pct = self.state.manual_pct
                    self.state.fan_raw = _pct_to_raw(self.state.manual_pct)
                self._json(200, {"ok": True, "mode": mode})
        elif self.path == "/api/gpu":
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                data = json.loads(body)
                new_gpu_id = str(data["gpu_id"])
            except (json.JSONDecodeError, KeyError, ValueError):
                self._json(400, {"error": "expected JSON body: {\"gpu_id\": \"...\"}"})
                return
            with self.state.lock:
                valid_ids = self.state.all_gpu_ids
                if valid_ids and new_gpu_id not in valid_ids:
                    # Allow partial match (e.g. "83:00.0" matches "0000:83:00.0")
                    if not any(vid.endswith(new_gpu_id) or new_gpu_id.endswith(vid) for vid in valid_ids):
                        self._json(400, {"error": f"unknown gpu_id '{new_gpu_id}', valid: {valid_ids}"})
                        return
                self.state.gpu_id = new_gpu_id
                self.state.last_update = time.monotonic()
                self._json(200, {"ok": True, "gpu_id": new_gpu_id})
        else:
            self._json(404, {"error": "not found"})

    def log_message(self, format, *args):
        _log("debug", f"API: {format % args}")


def start_api_server(state: DaemonState, port: int) -> ThreadingHTTPServer:
    """Create and start the HTTP API server in a daemon thread."""
    handler = type("BoundHandler", (_APIHandler,), {"state": state})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _log("info", f"API server listening on http://127.0.0.1:{port}")
    return server


# ─── Main ────────────────────────────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Aquacomputer Poweradjust 3 fan speed controller (Linux)"
    )
    parser.add_argument(
        '--device', '-d', default='/dev/hidraw0',
        help="HID device path (default: /dev/hidraw0)"
    )
    parser.add_argument(
        '--set-speed', '-s', type=float, metavar='PCT',
        help="Set fan speed to PCT%% (0-100)"
    )
    parser.add_argument(
        '--status', action='store_true',
        help="Display current status (RPM, temperature, flow)"
    )
    parser.add_argument(
        '--read-config', action='store_true',
        help="Dump the current config report"
    )
    parser.add_argument(
        '--monitor', '-m', type=int, metavar='SECS',
        help="Monitor status every SECS seconds (Ctrl+C to stop)"
    )
    parser.add_argument(
        '--daemon', action='store_true',
        help="Run as daemon: map GPU temp to fan speed"
    )
    parser.add_argument(
        '--gpu-id', default='0',
        help="GPU index or PCI bus ID for nvidia-smi (default: 0, e.g. 0000:83:00.0)"
    )
    parser.add_argument(
        '--min-temp', type=float, default=30.0,
        help="GPU temp (°C) mapped to min-pct (default: 30)"
    )
    parser.add_argument(
        '--max-temp', type=float, default=80.0,
        help="GPU temp (°C) mapped to max-pct (default: 80)"
    )
    parser.add_argument(
        '--min-pct', type=float, default=25.0,
        help="Fan speed %% at min-temp (default: 25)"
    )
    parser.add_argument(
        '--max-pct', type=float, default=100.0,
        help="Fan speed %% at max-temp (default: 100)"
    )
    parser.add_argument(
        '--interval', type=int, default=5,
        help="Daemon poll interval in seconds (default: 5)"
    )
    parser.add_argument(
        '--api-port', type=int, default=8765,
        help="HTTP API port for desktop UI (default: 8765, 0 to disable)"
    )
    parser.add_argument(
        '--mode', choices=['auto', 'manual'], default='auto',
        help="Initial control mode: auto (temp-based) or manual (fixed speed, default: auto)"
    )
    parser.add_argument(
        '--manual-pct', type=float, default=50.0,
        help="Fixed fan speed %% when starting in manual mode (default: 50)"
    )
    parser.add_argument(
        '--idle-timeout', type=int, default=600,
        help="Seconds of low GPU utilization (<5%%) and cool temp (<45°C) before fan drops to idle speed (0 to disable, default: 600)"
    )
    parser.add_argument(
        '--idle-pct', type=float, default=None,
        help="Fan speed %% during idle (default: same as --min-pct)"
    )

    args = parser.parse_args()

    if (args.set_speed is None and not args.status and not args.read_config
            and not args.monitor and not args.daemon):
        parser.print_help()
        sys.exit(0)

    fd = open_device(args.device)
    try:
        if args.set_speed is not None:
            write_speed(fd, args.set_speed)
            print(f"  Fan speed set to {args.set_speed:.0f}%")
            time.sleep(0.2)

        if args.status:
            print("  Status:")
            show_status(fd)

        if args.read_config:
            print("  Config:")
            show_config(fd)

        if args.monitor:
            print(f"  Monitoring every {args.monitor}s (Ctrl+C to stop):")
            print()
            try:
                while True:
                    ts = time.strftime("%H:%M:%S")
                    try:
                        st = read_status(fd, timeout=args.monitor)
                        rpm = struct.unpack_from('<H', st, ST_FAN_RPM_OFFSET)[0]
                        temp1 = struct.unpack_from('<H', st, ST_TEMP1_OFFSET)[0] / 10.0
                        voltage = struct.unpack_from('<H', st, ST_FAN_VOLTAGE_OFFSET)[0] / 10.0
                        print(f"  [{ts}]  RPM: {rpm:>5}  Temp: {temp1:.1f}°C  Voltage: {voltage:.1f}V")
                    except TimeoutError:
                        print(f"  [{ts}]  (no data)")
                    time.sleep(args.monitor)
            except KeyboardInterrupt:
                print("\n  Stopped.")

        if args.daemon:
            state = DaemonState()
            state.fd = fd
            state.gpu_id = args.gpu_id
            state.mode = args.mode
            state.manual_pct = args.manual_pct
            if args.api_port > 0:
                start_api_server(state, args.api_port)
            run_daemon(fd, args.gpu_id, args.min_temp, args.max_temp,
                       args.min_pct, args.max_pct, args.interval, state,
                       idle_timeout=args.idle_timeout,
                       idle_pct=args.idle_pct)
    finally:
        os.close(fd)


if __name__ == '__main__':
    main()
