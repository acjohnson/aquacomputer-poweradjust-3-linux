# Aquacomputer Poweradjust 3 — Linux Fan Speed Controller

Control an Aquacomputer Poweradjust 3 (USB HID) from Linux. Reverse-engineered
from USBPcap captures of the official Aquasuite software (Windows).

## Hardware

- **Device:** Aquacomputer Poweradjust 3
- **USB ID:** `0x0C70:0xF0BD`
- **Linux driver:** `aquacomputer_d5next`
- **Interface:** `/dev/hidraw0` (or whichever hidraw node is assigned)
- **Use case:** Voltage-controlled (non-PWM) blower fan

## Requirements

- Linux with `hidraw` support (standard on most distros)
- Python 3.8+
- Access to the HID device (either `root` or membership in the `plugdev` group)

### Installation

Add your user to the `plugdev` group (required for non-root access):

```bash
sudo usermod -aG plugdev $USER
```

Log out and back in for the group change to take effect.

### udev rule

Create `/etc/udev/rules.d/99-aquacomputer.rules`:

```
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0c70", ATTRS{idProduct}=="f0bd", MODE="0660", GROUP="plugdev"
```

Then reload:

```bash
sudo udevadm control --reload-rules
sudo udevadm trigger
```

## Usage

```bash
# Set fan speed (0-100%)
python3 poweradjust3.py --set-speed 75

# Read current config (raw hex dump)
python3 poweradjust3.py --read-config

# Try to read live status (RPM, temp, voltage)
python3 poweradjust3.py --status

# Monitor status (polls every N seconds)
python3 poweradjust3.py --monitor 5

# Use a different device node
python3 poweradjust3.py --device /dev/hidraw1 --set-speed 50

# Combine: set speed then read config
python3 poweradjust3.py --set-speed 50 --read-config

# Daemon: map GPU temperature to fan speed
python3 poweradjust3.py --daemon --gpu-id 0 --min-temp 30 --max-temp 80

# Daemon with custom fan range, poll interval, and HTTP API
python3 poweradjust3.py --daemon --gpu-id 0 --min-temp 40 --max-temp 75 \
    --min-pct 25 --max-pct 100 --interval 3 --api-port 8765
```

## Protocol

The Poweradjust 3 exposes a USB HID interface. The report descriptor defines
four Input reports (no Feature or Output reports), which means:

- **Writes** must go through the output endpoint (`os.write()` on the hidraw fd)
- **Reads** of config use `HIDIOCGFEATURE` ioctl (the kernel still supports
  feature report reads even when the descriptor marks them as Input)

### Write: Set Fan Speed

Two sequential writes via `os.write()`:

1. **Speed command** — ReportID `0x04`, 46 bytes:

   | Offset | Size | Value | Description |
   |--------|------|-------|-------------|
   | 0 | 1 | `0x04` | Report ID |
   | 1 | 1 | `0x01` | Flag (always 1 in captures) |
   | 2 | 1 | `0x00`–`0xFF` | Speed (0 = off, 255 = 100%) |
   | 3–45 | 43 | `0x00` | Unused (zeros for minimal write) |

2. **Commit** — ReportID `0x01`, 6 bytes:

   ```
   01 02 00 00 00 00
   ```

   Sent after every speed write. Likely an acknowledgment/apply trigger.

### Read: Config State

`HIDIOCGFEATURE` ioctl with ReportID `0x03`, 50 bytes.

The config read shows the *stored* configuration. The active speed set via
ReportID 4 is not reflected here (offset 9–10 remains `0x0000` even while the
fan is running). Field offsets beyond the report ID are not yet decoded.

### Speed Mapping

The write uses a 0–255 scale:

| Percent | Raw byte |
|---------|----------|
| 0% | `0x00` |
| 20% | `0x33` |
| 50% | `0x7F` |
| 80% | `0xCC` |
| 100% | `0xFF` |

## Daemon Mode

`--daemon` polls GPU temperature via `nvidia-smi` and maps it linearly to fan
speed. The device is only written when the quantized 0–255 speed byte changes,
avoiding unnecessary USB traffic.

```
temp ≤ min-temp  →  min-pct
temp ≥ max-temp  →  max-pct
in between       →  linear interpolation
```

| Option | Default | Description |
|--------|---------|-------------|
| `--gpu-id` | `0` | GPU index or PCI bus ID for `nvidia-smi --id=` (e.g. `0000:83:00.0`) |
| `--min-temp` | `30` | GPU temp (°C) mapped to min-pct |
| `--max-temp` | `80` | GPU temp (°C) mapped to max-pct |
| `--min-pct` | `25` | Fan speed % at min-temp |
| `--max-pct` | `100` | Fan speed % at max-temp |
| `--interval` | `5` | Poll interval in seconds |
| `--api-port` | `8765` | HTTP API port (0 to disable) |
| `--mode` | `auto` | Initial mode: `auto` (temp-based) or `manual` (fixed speed) |
| `--manual-pct` | `50` | Fan speed % when in manual mode |

Requires `nvidia-smi` (NVIDIA driver installed).

### Mode Toggle

The daemon supports two operating modes:

- **Auto** (default) — fan speed is mapped from GPU temperature each tick
- **Manual** — fan speed is held at a fixed percentage (`--manual-pct` or
  set via API/UI)

Switching modes at runtime:

```bash
# Switch to manual at 75%
curl -X POST http://127.0.0.1:8765/api/mode \
    -H 'Content-Type: application/json' \
    -d '{"mode": "manual"}'

# Switch back to auto
curl -X POST http://127.0.0.1:8765/api/mode \
    -H 'Content-Type: application/json' \
    -d '{"mode": "auto"}'
```

Setting speed via `POST /api/speed` automatically switches to manual mode.

## Desktop UI

A PySide6 + PyQtGraph desktop application (`poweradjust3-ui.py`) that connects
to the daemon's HTTP API for real-time monitoring and fan speed control.

### Features

- **Live graph** — dual-axis line chart: GPU temperature (°C, left axis) and
  fan speed (%) (right axis), 5-minute rolling window
- **Fan speed slider** — drag to set speed (47–100%); automatically switches
  the daemon to manual mode
- **Manual mode toggle** — checkbox to switch between auto (temp-based) and
  manual (fixed speed) modes; the slider is only enabled in manual mode
- **Readings panel** — current GPU temp, fan speed, and last update time
- **Tray icon** — minimize to system tray on close (toggle via QSettings);
  double-click the tray icon to restore the window
- **Dark theme** — dark background with accent-colored graph lines

### Launching

```bash
# Via make (creates .venv on first run, then launches)
make ui

# Start minimized to tray
make ui-tray

# Or directly (auto-bootstraps into .venv if deps are missing)
./poweradjust3-ui.py
./poweradjust3-ui.py --tray
```

The first run creates a gitignored `.venv/` with PySide6 and pyqtgraph
(installed via `uv`). Subsequent runs are instant.

### Prerequisites

- The daemon must be running with `--api-port` (default 8765) for the UI to
  connect. The UI polls `GET /api/status` every 1.5 s and sends
  `POST /api/speed` when the slider changes and `POST /api/mode` when the
  Manual checkbox is toggled.
- PySide6 and pyqtgraph (auto-installed into `.venv/` by `make ui-deps` or
  on first run of `./poweradjust3-ui.py`)

### Tray Icon Behavior

- Closing the window minimizes to the system tray instead of quitting
  (controlled by the `minimize_to_tray` QSettings key, default `true`)
- Double-click the tray icon to restore the window
- Right-click the tray icon for a context menu (Show / Quit)

## HTTP API

When the daemon runs with `--api-port` (default 8765), it exposes a JSON API
on `127.0.0.1`:

| Method | Path | Description |
|--------|------|-------------|
| `GET` | `/api/health` | Liveness check → `{"ok": true}` |
| `GET` | `/api/status` | Current state: `gpu_temp`, `fan_pct`, `fan_raw`, `mode`, `manual_pct`, `last_update` |
| `POST` | `/api/speed` | Set fan speed (auto-switches to manual). Body: `{"pct": 75}` → `{"ok": true, "pct": 75.0, "raw": 191, "mode": "manual"}` |
| `POST` | `/api/mode` | Switch mode. Body: `{"mode": "auto"}` or `{"mode": "manual"}` → `{"ok": true, "mode": "manual"}` |

### Example

```bash
# Check daemon health
curl http://127.0.0.1:8765/api/health

# Read current status
curl http://127.0.0.1:8765/api/status

# Set fan to 75%
curl -X POST http://127.0.0.1:8765/api/speed \
    -H 'Content-Type: application/json' \
    -d '{"pct": 75}'
```

## How This Was Reverse-Engineered

1. Captured USB traffic on Windows using USBPcap + Wireshark while changing
   fan speed in Aquasuite
2. Extracted HID SET_REPORT payloads using `tshark -T pdml` (see
   `extract_hid.py`)
3. Identified the write pattern: ReportID 4 (46 bytes) + ReportID 1 commit
4. Verified on Linux: `os.write()` with the same payloads changes fan speed

## Files

| File | Purpose |
|------|---------|
| `poweradjust3.py` | Main CLI tool — set speed, read config, monitor, daemon mode, HTTP API |
| `poweradjust3-ui.py` | Desktop UI (PySide6 + PyQtGraph) — live graph, fan speed control, tray icon |
| `poweradjust3.service` | systemd unit for daemon mode |
| `extract_hid.py` | Development tool — extract HID packets from USBPcap .pcapng files |
| `analyze_pcapng.py` | Early prototype (superseded by extract_hid.py) |

## Limitations

- **Status reading:** The device does not push periodic input reports when
  idle. `--status` and `--monitor` will timeout unless the device is actively
  reporting (e.g., during a firmware update or error condition).
- **Config write:** Only the speed setpoint is supported. Writing the full
  config (mode, curve parameters, etc.) is not yet implemented.
- **Single fan:** The Poweradjust 3 drives one fan. Multi-fan control would
  require multiple devices.
