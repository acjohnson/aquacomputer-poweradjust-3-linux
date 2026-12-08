#!/usr/bin/env python3
"""
Aquacomputer Poweradjust 3 — Linux fan speed controller.

Supports multiple fan targets:
  - Poweradjust 3 via USB HID
  - GPU fans via nvidia-smi

Each fan target is independently configured with its own temperature curve,
idle timeout, and output device.

Usage:
    python3 poweradjust3.py --set-speed 75
    python3 poweradjust3.py --status
    python3 poweradjust3.py --daemon --config fans.json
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
import urllib.request
from dataclasses import dataclass, asdict
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path

try:
    import pynvml
except ImportError:
    pynvml = None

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
REPORT_ID_CONFIG_READ = 0x03
REPORT_ID_CONFIG_WRITE = 0x04
CONFIG_READ_LENGTH = 50
CONFIG_WRITE_LENGTH = 46
CONFIG_SPEED_OFFSET = 13
MIN_FAN_PCT = 47.0
IDLE_UTIL_THRESHOLD = 5
IDLE_TEMP_FLOOR = 45.0
SNAP_THRESHOLD_PCT = 8.0

LOG_LEVEL = os.environ.get("PA3_LOG_LEVEL", "info").lower()
_LOG_THRESHOLDS = {"debug": 0, "info": 1, "warn": 2}
_LOG_THRESHOLD = _LOG_THRESHOLDS.get(LOG_LEVEL, 1)


def _log(level: str, msg: str) -> None:
    if _LOG_THRESHOLDS.get(level, 1) >= _LOG_THRESHOLD:
        ts = time.strftime("%H:%M:%S")
        print(f"  [{ts}]  {msg}", flush=True)

# Status report offsets
ST_TEMP1_OFFSET = 0x01
ST_TEMP2_OFFSET = 0x03
ST_FLOW_OFFSET = 0x09
ST_FAN_RPM_OFFSET = 0x0B
ST_FAN_VOLTAGE_OFFSET = 0x07
ST_FAN_CURRENT_OFFSET = 0x05
ST_FIRMWARE_OFFSET = 0x21

# ─── Device operations ───────────────────────────────────────────────────────
def open_device(path: str) -> int:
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
    raw = hidioctl_feature_read(fd, REPORT_ID_CONFIG_READ, CONFIG_READ_LENGTH)
    return bytearray(raw)


def read_speed(fd: int) -> int:
    config = read_config(fd)
    return config[CONFIG_SPEED_OFFSET]


def _pct_to_raw(percent: float) -> int:
    raw = int(round(percent / 100.0 * 255))
    return max(0, min(255, raw))


def write_speed(fd: int, percent: float, bypass_min: bool = False) -> None:
    if not 0 <= percent <= 100:
        raise ValueError(f"Speed must be 0-100, got {percent}")
    if percent < MIN_FAN_PCT and not bypass_min:
        _log("warn", f"Warning: {percent:.0f}% is below the physical minimum ({MIN_FAN_PCT:.0f}%). "
                     f"Clamping to {MIN_FAN_PCT:.0f}%.")
        percent = MIN_FAN_PCT
    raw = _pct_to_raw(percent)
    payload = bytearray(CONFIG_WRITE_LENGTH)
    payload[0] = REPORT_ID_CONFIG_WRITE
    payload[1] = 0x01
    payload[2] = raw
    os.write(fd, bytes(payload))
    os.write(fd, bytes([REPORT_ID_STATUS, 0x02, 0, 0, 0, 0]))


def read_status(fd: int, timeout: float = 1.0) -> bytes:
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        raise TimeoutError("No status report received")
    return os.read(fd, 64)


def show_status(fd: int) -> None:
    status = read_status(fd)
    temp1 = struct.unpack_from("<H", status, ST_TEMP1_OFFSET)[0] / 10.0
    temp2 = struct.unpack_from("<H", status, ST_TEMP2_OFFSET)[0] / 10.0
    flow = struct.unpack_from("<H", status, ST_FLOW_OFFSET)[0]
    fan_rpm = struct.unpack_from("<H", status, ST_FAN_RPM_OFFSET)[0]
    fan_v = struct.unpack_from("<H", status, ST_FAN_VOLTAGE_OFFSET)[0] / 100.0
    fan_a = struct.unpack_from("<H", status, ST_FAN_CURRENT_OFFSET)[0] / 1000.0
    fw = struct.unpack_from("<H", status, ST_FIRMWARE_OFFSET)[0]
    print(f"  Temp 1:      {temp1:.1f} °C")
    print(f"  Temp 2:      {temp2:.1f} °C")
    print(f"  Flow:        {flow} L/h")
    print(f"  Fan RPM:     {fan_rpm}")
    print(f"  Fan Voltage: {fan_v:.2f} V")
    print(f"  Fan Current: {fan_a:.3f} A")
    print(f"  Firmware:    {fw}")


def show_config(fd: int) -> None:
    config = read_config(fd)
    speed = config[CONFIG_SPEED_OFFSET]
    pct = speed / 255.0 * 100.0
    print(f"  Speed:       {speed} (raw) = {pct:.1f}%")
    print(f"  Full config: {config.hex()}")


# ─── GPU enumeration ─────────────────────────────────────────────────────────
_GPU_HWMON_DRIVERS = ("nvidia", "amdgpu", "i915")


@dataclass
class GpuInfo:
    id: str
    name: str
    sources: list[str]


def _normalize_pci_id(pci_id: str) -> str:
    """Normalize PCI bus ID to 4-digit domain form.

    nvidia-smi reports '00000000:05:00.0' (8-digit domain) but config files
    and hwmon use '0000:05:00.0' (4-digit). Both should match.
    """
    if ":" in pci_id:
        domain, rest = pci_id.split(":", 1)
        # Truncate or pad domain to 4 hex digits
        domain = domain[-4:].zfill(4)
        return f"{domain}:{rest}"
    return pci_id


def _enumerate_nvidia_smi() -> list[GpuInfo]:
    try:
        result = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=index,pci.bus_id,name",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            return []
        gpus = []
        for line in result.stdout.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) >= 3:
                gpus.append(GpuInfo(id=_normalize_pci_id(parts[1]), name=parts[2], sources=["nvidia-smi"]))
        return gpus
    except (subprocess.TimeoutExpired, OSError):
        return []


def _enumerate_hwmon() -> list[GpuInfo]:
    gpus = []
    hwmon_base = Path("/sys/class/hwmon")
    if not hwmon_base.exists():
        return gpus
    for hwmon in sorted(hwmon_base.glob("hwmon*")):
        driver_file = hwmon / "name"
        if not driver_file.exists():
            continue
        try:
            driver = driver_file.read_text().strip()
        except OSError:
            continue
        if driver not in _GPU_HWMON_DRIVERS:
            continue
        temp_files = sorted(hwmon.glob("temp*_input"))
        if not temp_files:
            continue
        pci_file = hwmon.parent / "device" / "uevent"
        pci_id = ""
        if pci_file.exists():
            try:
                for line in pci_file.read_text().splitlines():
                    if line.startswith("PCI_BUS_ID="):
                        pci_id = line.split("=", 1)[1].strip()
                        break
            except OSError:
                pass
        if not pci_id:
            continue
        gpus.append(GpuInfo(id=_normalize_pci_id(pci_id), name=driver.capitalize(), sources=["hwmon"]))
    return gpus


def enumerate_gpus() -> list[GpuInfo]:
    seen: dict[str, GpuInfo] = {}
    for gpu in _enumerate_nvidia_smi():
        seen[gpu.id] = gpu
    for gpu in _enumerate_hwmon():
        if gpu.id in seen:
            if "hwmon" not in seen[gpu.id].sources:
                seen[gpu.id].sources.append("hwmon")
        else:
            seen[gpu.id] = gpu
    return list(seen.values())


def read_gpu_temp_hwmon(gpu_id: str) -> float:
    hwmon_base = Path("/sys/class/hwmon")
    for hwmon in sorted(hwmon_base.glob("hwmon*")):
        pci_file = hwmon.parent / "device" / "uevent"
        if not pci_file.exists():
            continue
        try:
            for line in pci_file.read_text().splitlines():
                if line.startswith("PCI_BUS_ID="):
                    if line.split("=", 1)[1].strip() == gpu_id:
                        temp_file = hwmon / "temp1_input"
                        if temp_file.exists():
                            return int(temp_file.read_text().strip()) / 1000.0
        except OSError:
            continue
    raise RuntimeError(f"hwmon not found for GPU {gpu_id}")


def read_gpu_temp_nvidia_smi(gpu_id: str) -> float:
    result = subprocess.run(
        ["nvidia-smi", f"--id={gpu_id}",
         "--query-gpu=temperature.gpu",
         "--format=csv,noheader,nounits"],
        capture_output=True, text=True, timeout=5)
    if result.returncode != 0:
        raise RuntimeError(f"nvidia-smi failed: {result.stderr.strip()}")
    return float(result.stdout.strip())


def read_gpu_utilization(gpu_id: str) -> float | None:
    try:
        result = subprocess.run(
            ["nvidia-smi", f"--id={gpu_id}",
             "--query-gpu=utilization.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=5)
        if result.returncode != 0:
            return None
        val = result.stdout.strip()
        if val == "[N/A]":
            return None
        return float(val)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return None


def read_gpu_temp(gpu: GpuInfo) -> float:
    if "hwmon" in gpu.sources:
        try:
            return read_gpu_temp_hwmon(gpu.id)
        except RuntimeError:
            pass
    if "nvidia-smi" in gpu.sources:
        return read_gpu_temp_nvidia_smi(gpu.id)
    raise RuntimeError(f"No temperature source for GPU {gpu.id}")


# ─── GPU fan control (NVML) ──────────────────────────────────────────────────
_nvml_initialized = False
_nvml_pci_to_index: dict[str, int] = {}


def _nvml_init() -> None:
    """Initialize NVML and build PCI-bus-ID → device-index mapping."""
    global _nvml_initialized, _nvml_pci_to_index
    if pynvml is None:
        raise RuntimeError("pynvml (nvidia-ml-py) is not installed")
    pynvml.nvmlInit()
    _nvml_initialized = True
    count = pynvml.nvmlDeviceGetCount()
    for i in range(count):
        handle = pynvml.nvmlDeviceGetHandleByIndex(i)
        pci = pynvml.nvmlDeviceGetPciInfo(handle)
        pci_id = _normalize_pci_id(pci.busId)
        _nvml_pci_to_index[pci_id] = i
    _log("info", f"NVML initialized: {count} GPU(s) — {list(_nvml_pci_to_index.keys())}")


def _nvml_shutdown() -> None:
    """Shut down NVML."""
    global _nvml_initialized
    if _nvml_initialized:
        pynvml.nvmlShutdown()
        _nvml_initialized = False


def _nvml_get_handle(gpu_id: str):
    """Get NVML device handle for a normalized PCI bus ID."""
    idx = _nvml_pci_to_index.get(_normalize_pci_id(gpu_id))
    if idx is None:
        raise RuntimeError(f"GPU {gpu_id} not found in NVML")
    return pynvml.nvmlDeviceGetHandleByIndex(idx)


def write_gpu_fan(gpu_id: str, pct: float) -> None:
    """Set GPU fan speed via NVML. Requires root."""
    if pynvml is None:
        raise RuntimeError("pynvml (nvidia-ml-py) is not installed")
    handle = _nvml_get_handle(gpu_id)
    fan_count = pynvml.nvmlDeviceGetNumFans(handle)
    if fan_count == 0:
        raise RuntimeError(f"GPU {gpu_id} has no controllable fans")
    for fan_idx in range(fan_count):
        pynvml.nvmlDeviceSetFanSpeed_v2(handle, fan_idx, int(pct))


def read_gpu_fan(gpu_id: str) -> float | None:
    """Read current GPU fan speed via NVML. Returns None on failure."""
    if pynvml is None:
        return None
    try:
        handle = _nvml_get_handle(gpu_id)
        fan_count = pynvml.nvmlDeviceGetNumFans(handle)
        if fan_count == 0:
            return None
        return float(pynvml.nvmlDeviceGetFanSpeed_v2(handle, 0))
    except (pynvml.NVMLError, RuntimeError):
        return None


# ─── Fan target and state ────────────────────────────────────────────────────
@dataclass
class FanTarget:
    """A single fan control target with its own temperature curve and output."""
    id: str
    name: str
    source_gpu_id: str
    output_type: str  # "hid" or "nvidia-smi"
    min_temp: float = 30.0
    max_temp: float = 80.0
    min_pct: float = 25.0
    max_pct: float = 100.0
    idle_timeout: int = 600
    idle_pct: float | None = None
    mode: str = "auto"
    manual_pct: float = 50.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "FanTarget":
        return cls(
            id=d["id"],
            name=d.get("name", d["id"]),
            source_gpu_id=d["source_gpu_id"],
            output_type=d.get("output_type", "hid"),
            min_temp=d.get("min_temp", 30.0),
            max_temp=d.get("max_temp", 80.0),
            min_pct=d.get("min_pct", 25.0),
            max_pct=d.get("max_pct", 100.0),
            idle_timeout=d.get("idle_timeout", 600),
            idle_pct=d.get("idle_pct"),
            mode=d.get("mode", "auto"),
            manual_pct=d.get("manual_pct", 50.0),
        )


@dataclass
class FanState:
    """Runtime state for a single fan target."""
    gpu_temp: float = 0.0
    fan_pct: float = 0.0
    mode: str = "auto"
    manual_pct: float = 50.0
    is_idle: bool = False
    idle_since: float | None = None
    last_raw: int | None = None
    gpu_utilization: float | None = None
    fan_control_supported: bool = True


# ─── Config file ─────────────────────────────────────────────────────────────
def load_config(path: str) -> list[FanTarget]:
    """Load fan targets from a JSON config file."""
    with open(path) as f:
        data = json.load(f)
    fans = data.get("fans", [])
    return [FanTarget.from_dict(f) for f in fans]


def save_config(path: str, targets: list[FanTarget]) -> None:
    """Save fan targets to a JSON config file."""
    data = {"fans": [t.to_dict() for t in targets]}
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


# ─── Fan output dispatch ─────────────────────────────────────────────────────
def _write_fan(target: FanTarget, pct: float, fd: int | None = None,
               bypass_min: bool = False) -> int:
    """Write fan speed to the appropriate output. Returns the raw value."""
    if target.output_type == "hid":
        if fd is None:
            raise RuntimeError("HID device not available")
        write_speed(fd, pct, bypass_min=bypass_min)
        return _pct_to_raw(pct)
    elif target.output_type == "nvidia-smi":
        write_gpu_fan(_normalize_pci_id(target.source_gpu_id), pct)
        return int(pct)
    else:
        raise ValueError(f"Unknown output_type: {target.output_type}")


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


def _fan_tick(target: FanTarget, temp: float, last_raw: int | None,
              fd: int | None = None) -> int:
    """Compute target speed and write if changed. Returns new raw value."""
    pct = _map_temp_to_pct(temp, target.min_temp, target.max_temp,
                           target.min_pct, target.max_pct)
    raw = _write_fan(target, pct, fd)
    if raw != last_raw:
        if last_raw is None:
            _log("info", f"[{target.id}] fan set to {pct:.0f}% (raw {raw})")
        elif raw > last_raw:
            _log("info", f"[{target.id}] fan speed UP   {last_raw} → {raw}  ({pct:.0f}%)  GPU {temp:.0f}°C")
        else:
            _log("info", f"[{target.id}] fan speed DOWN {last_raw} → {raw}  ({pct:.0f}%)  GPU {temp:.0f}°C")
    return raw


# ─── Daemon state ────────────────────────────────────────────────────────────
class DaemonState:
    """Thread-safe per-fan state for the daemon."""

    def __init__(self, targets: list[FanTarget], config_path: str | None = None):
        self._lock = threading.Lock()
        self.targets = {t.id: t for t in targets}
        self.states: dict[str, FanState] = {t.id: FanState(mode=t.mode, manual_pct=t.manual_pct) for t in targets}
        self.gpus: dict[str, GpuInfo] = {}
        self.fd: int | None = None
        self.running = False
        self.config_path = config_path

    def get_state(self, fan_id: str) -> FanState | None:
        with self._lock:
            return self.states.get(fan_id)

    def set_state(self, fan_id: str, state: FanState) -> None:
        with self._lock:
            self.states[fan_id] = state

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "fans": {
                    fid: {
                        "target": self.targets[fid].to_dict(),
                        "state": asdict(self.states[fid]),
                    }
                    for fid in self.targets
                },
                "gpus": {gid: asdict(g) for gid, g in self.gpus.items()},
            }


# ─── Daemon loop ─────────────────────────────────────────────────────────────
def run_daemon(state: DaemonState, poll_interval: float = 2.0) -> None:
    """Main daemon loop: poll temps, compute fan speeds, write outputs."""
    targets = list(state.targets.values())

    # Open HID device if any target uses it
    hid_targets = [t for t in targets if t.output_type == "hid"]
    if hid_targets:
        state.fd = open_device("/dev/hidraw0")
        _log("info", f"HID device opened for {len(hid_targets)} target(s)")

    # Initialize NVML if any target uses GPU fan control
    nvml_targets = [t for t in targets if t.output_type == "nvidia-smi"]
    if nvml_targets:
        _nvml_init()

    state.running = True
    _log("info", f"Daemon started with {len(targets)} fan target(s), polling every {poll_interval}s")
    for t in targets:
        _log("info", f"  [{t.id}] {t.name}: GPU={t.source_gpu_id} output={t.output_type} "
                     f"curve={t.min_temp:.0f}-{t.max_temp:.0f}°C → {t.min_pct:.0f}-{t.max_pct:.0f}%")

    try:
        while state.running:
            for target in targets:
                _daemon_tick(state, target)
            time.sleep(poll_interval)
    except KeyboardInterrupt:
        pass
    finally:
        state.running = False
        if state.fd is not None:
            os.close(state.fd)
        _nvml_shutdown()
        _log("info", "Daemon stopped")


def _daemon_tick(state: DaemonState, target: FanTarget) -> None:
    """Single tick for one fan target."""
    fan_state = state.states[target.id]

    # Read GPU temperature
    gpu = state.gpus.get(_normalize_pci_id(target.source_gpu_id))
    if gpu is None:
        _log("warn", f"[{target.id}] GPU {target.source_gpu_id} not found, skipping")
        return
    try:
        temp = read_gpu_temp(gpu)
    except RuntimeError as e:
        _log("warn", f"[{target.id}] temp read failed: {e}")
        return

    fan_state.gpu_temp = temp
    fan_state.gpu_utilization = read_gpu_utilization(_normalize_pci_id(target.source_gpu_id))

    # Idle detection
    util = fan_state.gpu_utilization
    if util is not None and util < IDLE_UTIL_THRESHOLD and temp < IDLE_TEMP_FLOOR:
        if fan_state.idle_since is None:
            fan_state.idle_since = time.time()
        if time.time() - fan_state.idle_since >= target.idle_timeout:
            fan_state.is_idle = True
    else:
        fan_state.idle_since = None
        fan_state.is_idle = False

    # Determine target speed
    if target.mode == "manual":
        pct = target.manual_pct
    elif fan_state.is_idle and target.idle_pct is not None:
        pct = target.idle_pct
    else:
        pct = _map_temp_to_pct(temp, target.min_temp, target.max_temp,
                               target.min_pct, target.max_pct)

    # Write fan (or read actual speed if control is unsupported)
    if not fan_state.fan_control_supported:
        actual = read_gpu_fan(_normalize_pci_id(target.source_gpu_id))
        if actual is not None:
            fan_state.fan_pct = actual
    else:
        try:
            raw = _write_fan(target, pct, state.fd)
            fan_state.fan_pct = pct
            if raw != fan_state.last_raw:
                if fan_state.last_raw is None:
                    _log("info", f"[{target.id}] fan set to {pct:.0f}% (raw {raw})")
                elif raw > fan_state.last_raw:
                    _log("info", f"[{target.id}] fan speed UP   {fan_state.last_raw} → {raw}  ({pct:.0f}%)  GPU {temp:.0f}°C")
                else:
                    _log("info", f"[{target.id}] fan speed DOWN {fan_state.last_raw} → {raw}  ({pct:.0f}%)  GPU {temp:.0f}°C")
            fan_state.last_raw = raw
        except (RuntimeError, ValueError, OSError) as e:
            if target.output_type == "nvidia-smi":
                fan_state.fan_control_supported = False
                _log("warn", f"[{target.id}] fan control not supported ({e}); "
                             f"switching to monitor-only mode")
            else:
                _log("warn", f"[{target.id}] fan write failed: {e}")

    state.states[target.id] = fan_state


# ─── HTTP API ────────────────────────────────────────────────────────────────
class _APIHandler(BaseHTTPRequestHandler):
    daemon_state: DaemonState = None  # type: ignore

    def log_message(self, format, *args):
        pass  # suppress default stderr logging

    def _json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def _persist_config(self):
        if self.daemon_state.config_path:
            save_config(self.daemon_state.config_path, list(self.daemon_state.targets.values()))

    def do_GET(self):
        if self.path == "/api/status":
            self._json(self.daemon_state.snapshot())
        elif self.path == "/api/fans":
            snap = self.daemon_state.snapshot()
            self._json({"fans": snap["fans"]})
        elif self.path.startswith("/api/fans/"):
            parts = self.path.split("/")
            if len(parts) == 5 and parts[4] == "state":
                fan_id = parts[3]
                fan = self.daemon_state.snapshot()["fans"].get(fan_id)
                if fan:
                    self._json(fan)
                else:
                    self._json({"error": f"fan '{fan_id}' not found"}, 404)
            else:
                self._json({"error": "not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else {}

        if self.path.startswith("/api/fans/"):
            parts = self.path.split("/")
            if len(parts) >= 5:
                fan_id = parts[3]
                action = parts[4]
                target = self.daemon_state.targets.get(fan_id)
                if target is None:
                    self._json({"error": f"fan '{fan_id}' not found"}, 404)
                    return

                if action == "speed":
                    pct = body.get("pct")
                    if pct is None or not 0 <= pct <= 100:
                        self._json({"error": "pct must be 0-100"}, 400)
                        return
                    target.mode = "manual"
                    target.manual_pct = float(pct)
                    self.daemon_state.states[fan_id].mode = "manual"
                    self.daemon_state.states[fan_id].manual_pct = float(pct)
                    _log("info", f"Manual override: {fan_id} speed set to {pct:.0f}%")
                    self._persist_config()
                    self._json({"ok": True, "fan": fan_id, "pct": pct})
                elif action == "mode":
                    mode = body.get("mode")
                    if mode not in ("auto", "manual"):
                        self._json({"error": "mode must be 'auto' or 'manual'"}, 400)
                        return
                    target.mode = mode
                    self.daemon_state.states[fan_id].mode = mode
                    _log("info", f"Mode change: {fan_id} set to {mode}")
                    self._persist_config()
                    self._json({"ok": True, "fan": fan_id, "mode": mode})
                else:
                    self._json({"error": "not found"}, 404)
            else:
                self._json({"error": "not found"}, 404)
        else:
            self._json({"error": "not found"}, 404)


def start_api_server(state: DaemonState, port: int = 8765) -> threading.Thread:
    _APIHandler.daemon_state = state
    server = ThreadingHTTPServer(("127.0.0.1", port), _APIHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    _log("info", f"API server listening on http://127.0.0.1:{port}")
    return t


# ─── Config auto-generation ──────────────────────────────────────────────────
def _detect_pa3_hid() -> str | None:
    """Detect the Poweradjust 3 HID device. Returns /dev/hidrawN path or None."""
    hidraw_base = Path("/sys/class/hidraw")
    if not hidraw_base.exists():
        return None
    for hidraw in sorted(hidraw_base.iterdir()):
        try:
            device_path = (hidraw / "device").resolve()
            parent = device_path
            for _ in range(5):
                if (parent / "idVendor").exists():
                    vendor = (parent / "idVendor").read_text().strip()
                    product = (parent / "idProduct").read_text().strip()
                    if vendor == "0c70" and product == "f0bd":
                        return f"/dev/{hidraw.name}"
                    break
                parent = parent.parent
        except OSError:
            continue
    return None


def _detect_gpus_with_fans() -> list[dict]:
    """Detect NVIDIA GPUs with controllable fans via NVML."""
    if pynvml is None:
        return []
    try:
        pynvml.nvmlInit()
    except Exception:
        return []
    gpus = []
    try:
        count = pynvml.nvmlDeviceGetCount()
        for i in range(count):
            handle = pynvml.nvmlDeviceGetHandleByIndex(i)
            pci = pynvml.nvmlDeviceGetPciInfo(handle)
            pci_id = _normalize_pci_id(pci.busId)
            name = pynvml.nvmlDeviceGetName(handle)
            fan_count = pynvml.nvmlDeviceGetNumFans(handle)
            if fan_count > 0:
                gpus.append({"id": pci_id, "name": name})
    except Exception:
        pass
    finally:
        pynvml.nvmlShutdown()
    return gpus


def init_config(output_path: str = "config.json") -> None:
    """Auto-detect hardware and write a starter config file."""
    fans = []

    # Detect Poweradjust 3
    pa3_path = _detect_pa3_hid()
    if pa3_path:
        fans.append({
            "id": "pa3",
            "name": "Poweradjust 3",
            "source_gpu_id": None,  # user must set this
            "output_type": "hid",
            "min_temp": 30,
            "max_temp": 80,
            "min_pct": 47,
            "max_pct": 100,
            "idle_timeout": 600,
            "idle_pct": 47,
            "mode": "auto",
            "manual_pct": 50,
        })
        print(f"  [detected] Poweradjust 3 at {pa3_path}")
    else:
        print("  [not found] Poweradjust 3 (USB HID 0c70:f0bd)")

    # Detect NVIDIA GPUs with fans
    gpus = _detect_gpus_with_fans()
    for gpu in gpus:
        # Generate a short ID from the GPU name (lowercase, no spaces)
        gpu_id = gpu["name"].lower().replace(" ", "").replace("(", "").replace(")", "")
        fans.append({
            "id": gpu_id,
            "name": gpu["name"],
            "source_gpu_id": gpu["id"],
            "output_type": "nvidia-smi",
            "min_temp": 30,
            "max_temp": 80,
            "min_pct": 20,
            "max_pct": 100,
            "idle_timeout": 600,
            "idle_pct": 20,
            "mode": "auto",
            "manual_pct": 50,
        })
        print(f"  [detected] {gpu['name']} ({gpu['id']}) — {gpu_id}")

    if not fans:
        print("Error: no fan targets detected. Connect a Poweradjust 3 and/or ensure NVIDIA GPUs are present.", file=sys.stderr)
        sys.exit(1)

    config = {"fans": fans}
    with open(output_path, "w") as f:
        json.dump(config, f, indent=2)
        f.write("\n")

    print(f"\n  Wrote {output_path} with {len(fans)} fan target(s).")
    print("  Edit the file to set source_gpu_id for the PA3 and adjust temp/pct values to taste.")


# ─── CLI ─────────────────────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(
        description="Aquacomputer Poweradjust 3 — Linux fan speed controller")
    parser.add_argument("--set-speed", type=float, metavar="PCT",
                        help="Set fan speed to PCT%% (0-100)")
    parser.add_argument("--status", action="store_true",
                        help="Show current device status")
    parser.add_argument("--config", type=str, metavar="FILE",
                        help="JSON config file with fan targets")
    parser.add_argument("--daemon", action="store_true",
                        help="Run as daemon (polls temps, adjusts fans)")
    parser.add_argument("--poll-interval", type=float, default=2.0,
                        help="Poll interval in seconds (default: 2.0)")
    parser.add_argument("--api-port", type=int, default=8765,
                        help="HTTP API port (default: 8765)")
    # Backward-compat single-fan args
    parser.add_argument("--gpu-id", type=str, default=None,
                        help="GPU PCI bus ID to monitor (single-fan mode)")
    parser.add_argument("--min-temp", type=float, default=30.0,
                        help="Min temp for fan curve (default: 30)")
    parser.add_argument("--max-temp", type=float, default=80.0,
                        help="Max temp for fan curve (default: 80)")
    parser.add_argument("--min-pct", type=float, default=25.0,
                        help="Min fan %% (default: 25)")
    parser.add_argument("--max-pct", type=float, default=100.0,
                        help="Max fan %% (default: 100)")
    parser.add_argument("--idle-timeout", type=int, default=600,
                        help="Idle timeout in seconds (default: 600)")
    parser.add_argument("--idle-pct", type=float, default=None,
                        help="Fan %% when idle (default: min-pct)")
    parser.add_argument("--init-config", type=str, nargs="?", const="config.json",
                        metavar="FILE",
                        help="Auto-detect hardware and write a starter config file (default: config.json)")
    args = parser.parse_args()

    # One-shot commands
    if args.init_config is not None:
        init_config(args.init_config)
        return

    if args.set_speed is not None:
        fd = open_device("/dev/hidraw0")
        write_speed(fd, args.set_speed)
        print(f"Speed set to {args.set_speed:.0f}%")
        os.close(fd)
        return

    if args.status:
        # Try HTTP API first (daemon running), fall back to direct HID
        try:
            with urllib.request.urlopen("http://127.0.0.1:8765/api/status", timeout=2) as resp:
                data = json.loads(resp.read())
            for fan_id, fan in data.get("fans", {}).items():
                target = fan["target"]
                state = fan["state"]
                print(f"  {target['name']} ({fan_id}):")
                print(f"    GPU Temp:  {state['gpu_temp']:.1f} °C")
                print(f"    Fan:       {state['fan_pct']:.0f}%")
                print(f"    Mode:      {state['mode']}")
                if state.get("is_idle"):
                    print(f"    Idle:      yes (since {state['idle_since']})")
            return
        except (urllib.error.URLError, ConnectionRefusedError, OSError):
            pass
        # Direct HID access (daemon not running)
        fd = open_device("/dev/hidraw0")
        show_status(fd)
        os.close(fd)
        return

    # Daemon mode
    if args.daemon:
        if args.config:
            targets = load_config(args.config)
        elif args.gpu_id:
            # Backward compat: build a single HID target from CLI args
            targets = [FanTarget(
                id="pa3",
                name="Poweradjust 3",
                source_gpu_id=args.gpu_id,
                output_type="hid",
                min_temp=args.min_temp,
                max_temp=args.max_temp,
                min_pct=args.min_pct,
                max_pct=args.max_pct,
                idle_timeout=args.idle_timeout,
                idle_pct=args.idle_pct,
            )]
        else:
            parser.error("--daemon requires --config or --gpu-id")

        # Start API server in a thread, then run daemon loop
        state = DaemonState(targets, config_path=args.config)
        gpus = enumerate_gpus()
        state.gpus = {g.id: g for g in gpus}
        start_api_server(state, args.api_port)
        run_daemon(state, args.poll_interval)
        return

    parser.print_help()


if __name__ == "__main__":
    main()
