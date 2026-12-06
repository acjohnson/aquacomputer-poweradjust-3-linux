# Poweradjust 3 — Linux Fan Controller

Reverse-engineered control for the Aquacomputer Poweradjust 3 (USB HID) on Linux.
No Aquasuite required.

![PowerAdjust 3 UI](docs/screenshot.png)

## What it does

- **Daemon** — enumerates all GPUs (hwmon + nvidia-smi), polls all temps, maps the selected GPU's temp to fan speed via a linear curve, with an HTTP API
- **Idle mode** — drops fan to a configurable idle speed (default: min-pct) after sustained low GPU utilization (<5%) and cool temp (<45°C)
- **Desktop UI** — live dual-axis graph, speed slider, tray icon, dark theme
- **CLI** — one-shot speed changes, config reads, status monitoring

## Quick Start

```bash
# 1. Grant device access (one-time, then log out/in)
sudo usermod -aG plugdev $USER

# 2. Install the udev rule
sudo tee /etc/udev/rules.d/99-aquacomputer.rules <<'EOF'
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0c70", ATTRS{idProduct}=="f0bd", MODE="0660", GROUP="plugdev"
EOF
sudo udevadm control --reload-rules && sudo udevadm trigger

# 3. Run the daemon (maps 30–80 °C → 47–100% fan)
python3 poweradjust3.py --daemon --gpu-id 0 --min-temp 30 --max-temp 80

# 4. Launch the UI (auto-installs PySide6 into .venv on first run)
make ui
```

Or install as a systemd service: `make install`

## CLI

```bash
python3 poweradjust3.py --set-speed 75          # set fan to 75%
python3 poweradjust3.py --status                # read live status (RPM, temp)
python3 poweradjust3.py --monitor 5             # poll every 5s
python3 poweradjust3.py --read-config           # raw hex config dump
python3 poweradjust3.py --device /dev/hidraw1 --set-speed 50
```

### Daemon options

| Flag | Default | Description |
|------|---------|-------------|
| `--gpu-id` | `0` | Fan control target: GPU index or PCI bus ID (e.g. `0000:83:00.0`). All GPUs are polled; this selects which one drives the fan curve. |
| `--min-temp` / `--max-temp` | `30` / `80` | Temp range mapped to fan range |
| `--min-pct` / `--max-pct` | `25` / `100` | Fan % at min/max temp |
| `--interval` | `5` | Poll interval (seconds) |
| `--api-port` | `8765` | HTTP API port (0 = disable) |
| `--mode` | `auto` | Start in `auto` or `manual` mode |
| `--manual-pct` | `50` | Fixed speed in manual mode |
| `--idle-timeout` | `600` | Seconds of low utilization (<5%) and cool temp (<45°C) before fan drops to idle speed (0 = disable) |
| `--idle-pct` | *(same as `--min-pct`)* | Fan % during idle mode |

## Desktop UI

PySide6 + PyQtGraph app that connects to the daemon's HTTP API.

![Manual mode](docs/screenshot_manual.png)

**Features:** live graph (2–15 min window), fan speed slider, manual/auto toggle,
tray icon with live tooltip, configurable poll interval, dark theme.

```bash
make ui          # normal window
make ui-tray     # start in tray
make install-ui  # add desktop launcher entry
```

Settings (poll interval, graph window, tray behavior) persist via QSettings.

## HTTP API

Available when the daemon runs with `--api-port` (default 8765):

| Method | Path | Body | Description |
|--------|------|------|-------------|
| `GET` | `/api/health` | — | `{"ok": true}` |
| `GET` | `/api/status` | — | `gpu_temp`, `gpu_temps`, `gpu_names`, `gpu_id`, `all_gpu_ids`, `fan_pct`, `fan_raw`, `mode`, `last_update`, `is_idle`, `gpu_utilization` |
| `POST` | `/api/speed` | `{"pct": 75}` | Set speed (auto-switches to manual) |
| `POST` | `/api/mode` | `{"mode": "auto"}` | Switch mode |
| `POST` | `/api/gpu` | `{"gpu_id": "0000:05:00.0"}` | Change fan control target GPU |

```bash
curl -X POST http://127.0.0.1:8765/api/speed -H 'Content-Type: application/json' -d '{"pct": 75}'
```

## Protocol (TL;DR)

The device uses a 46-byte HID write (ReportID `0x04`) with the speed byte at
offset 2 (0–255), followed by a 6-byte commit (ReportID `0x01`). Config reads
use `HIDIOCGFEATURE` with ReportID `0x03`. Reverse-engineered from USBPcap
captures of Aquasuite — see `extract_hid.py` for the extraction tool.

## Files

| File | Purpose |
|------|---------|
| `poweradjust3.py` | CLI + daemon + HTTP API |
| `poweradjust3-ui.py` | Desktop UI |
| `poweradjust3.service` | systemd unit |
| `poweradjust3.desktop` | Desktop launcher |
| `extract_hid.py` | Dev tool: extract HID packets from .pcapng |

## Limitations

- Status reads (`--status`) timeout when the device is idle (no periodic input reports)
- Only the speed setpoint is writable; full config (curves, modes) not yet supported
- Single fan per device
