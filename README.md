# Poweradjust 3 — Linux Fan Controller

Multi-fan GPU cooling controller for Linux. Manages the Aquacomputer Poweradjust 3
(USB HID) and built-in GPU fans (via NVML / nvidia-ml-py) as independent, first-class targets.
No Aquasuite required.

![Poweradjust 3 UI](docs/screenshot.png)

## What it does

- **Multi-fan daemon** — each fan target has its own GPU source, fan curve, idle policy, and output (HID or NVML). All fans run independently in a single process.
- **Idle mode** — per-fan: drops to a configurable idle speed after sustained low GPU utilization (<5%) and cool temp (<45°C)
- **Desktop UI** — per-fan dual-axis graphs, fan selector, speed slider and manual/auto toggle for the selected fan, tray icon, dark theme
- **CLI** — one-shot speed changes, config reads, status monitoring
- **HTTP API** — per-fan endpoints for state, speed, and mode control

## Quick Start

```bash
# 1. Grant device access (one-time, then log out/in)
sudo usermod -aG plugdev $USER

# 2. Install the udev rule
sudo tee /etc/udev/rules.d/99-aquacomputer.rules <<'EOF'
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="0c70", ATTRS{idProduct}=="f0bd", MODE="0660", GROUP="plugdev"
EOF
sudo udevadm control --reload-rules && sudo udevadm trigger

# 3. Generate a starter config (auto-detects PA3 + NVIDIA GPUs with fans)
make init-config
#    Then edit config.json to set source_gpu_id and tune temps/pcts
$EDITOR config.json

# 4. Run the daemon
python3 poweradjust3.py --daemon --config config.json

# 5. Launch the UI (auto-installs PySide6 into .venv on first run)
make ui
```

Or install as a systemd service: `make install`

## CLI

```bash
python3 poweradjust3.py --init-config           # auto-detect hardware, write config.json
python3 poweradjust3.py --set-speed 75          # set PA3 fan to 75%
python3 poweradjust3.py --status                # read live status (temp, fan %, mode)
python3 poweradjust3.py --daemon --config config.json   # run multi-fan daemon
```

### Daemon options

| Flag | Default | Description |
|------|---------|-------------|
| `--config` | — | JSON config file with fan targets (see below) |
| `--poll-interval` | `2.0` | Poll interval in seconds |
| `--api-port` | `8765` | HTTP API port (0 = disable) |

#### Backward-compat single-fan flags

For a single HID fan without a config file:

| Flag | Default | Description |
|------|---------|-------------|
| `--gpu-id` | — | GPU PCI bus ID to monitor (e.g. `0000:83:00.0`) |
| `--min-temp` / `--max-temp` | `30` / `80` | Temp range mapped to fan range |
| `--min-pct` / `--max-pct` | `25` / `100` | Fan % at min/max temp |
| `--idle-timeout` | `600` | Seconds of low utilization (<5%) and cool temp (<45°C) before idle (0 = disable) |
| `--idle-pct` | *(same as `--min-pct`)* | Fan % during idle mode |

## Config File

The daemon reads fan targets from a JSON file (`--config`). Each fan is fully independent.
Run `make init-config` (or `python3 poweradjust3.py --init-config`) to auto-detect your hardware and generate a starter file.

```json
{
  "fans": [
    {
      "id": "pa3",
      "name": "Poweradjust 3",
      "source_gpu_id": "0000:83:00.0",
      "output_type": "hid",
      "min_temp": 30,
      "max_temp": 80,
      "min_pct": 47,
      "max_pct": 100,
      "idle_timeout": 600,
      "idle_pct": 47,
      "mode": "auto",
      "manual_pct": 50
    },
    {
      "id": "gtx1080ti",
      "name": "GTX 1080 Ti",
      "source_gpu_id": "0000:05:00.0",
      "output_type": "nvidia-smi",
      "min_temp": 30,
      "max_temp": 80,
      "min_pct": 20,
      "max_pct": 100,
      "idle_timeout": 600,
      "idle_pct": 20,
      "mode": "auto",
      "manual_pct": 50
    }
  ]
}
```

| Field | Description |
|-------|-------------|
| `id` | Unique identifier (used in API paths) |
| `name` | Display name |
| `source_gpu_id` | PCI bus ID of the GPU whose temp drives this fan |
| `output_type` | `"hid"` (Poweradjust 3) or `"nvidia-smi"` (built-in GPU fan) |
| `min_temp` / `max_temp` | Temp range (°C) mapped to fan range |
| `min_pct` / `max_pct` | Fan % at min/max temp |
| `idle_timeout` | Seconds of low utilization + cool temp before idle (0 = disable) |
| `idle_pct` | Fan % during idle mode |
| `mode` | `"auto"` or `"manual"` (initial mode) |
| `manual_pct` | Fixed speed in manual mode |

> **Note:** NVML fan control requires root (the daemon service runs as root).

### Temperature sources

GPU temperatures are read from hwmon (`/sys/class/hwmon/`) when available, falling back to `nvidia-smi` if the GPU doesn't expose a hwmon interface. Both sources are auto-detected at startup; no configuration needed.

## Desktop UI

PySide6 + PyQtGraph app that connects to the daemon's HTTP API.

![Manual mode](docs/screenshot_manual.png)

**Features:** per-fan dual-axis graphs (1/5/15/30 min window), fan selector,
speed slider and manual/auto toggle for the selected fan, tray icon with live tooltip,
configurable poll interval, dark theme.

```bash
make ui          # normal window
make ui-tray     # start in tray
make install-ui  # add desktop launcher entry
```

Settings (poll interval, graph window, tray behavior) persist via QSettings
to `~/.config/Aquacomputer/Poweradjust3.conf`.

## HTTP API

Available when the daemon runs with `--api-port` (default 8765):

| Method | Path | Body | Description |
|--------|------|------|-------------|
| `GET` | `/api/status` | — | Full daemon state: all fans, targets, GPU info |
| `GET` | `/api/fans` | — | List of fan IDs and names |
| `GET` | `/api/fans/{id}/state` | — | Per-fan state: temp, fan %, mode, idle, utilization |
| `POST` | `/api/fans/{id}/speed` | `{"pct": 75}` | Set speed (auto-switches to manual) |
| `POST` | `/api/fans/{id}/mode` | `{"mode": "auto"}` | Switch mode |

```bash
# Get all fans
curl http://127.0.0.1:8765/api/fans

# Get PA3 fan state
curl http://127.0.0.1:8765/api/fans/pa3/state

# Set GTX 1080 Ti fan to 75%
curl -X POST http://127.0.0.1:8765/api/fans/gtx1080ti/speed \
  -H 'Content-Type: application/json' -d '{"pct": 75}'

# Switch PA3 back to auto mode
curl -X POST http://127.0.0.1:8765/api/fans/pa3/mode \
  -H 'Content-Type: application/json' -d '{"mode": "auto"}'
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
| `config.json` | Fan target configuration |
| `poweradjust3.service` | systemd unit |
| `poweradjust3.desktop` | Desktop launcher |
| `Makefile` | Build/install targets (`make ui`, `make install`, etc.) |
| `extract_hid.py` | Dev tool: extract HID packets from .pcapng |
| `analyze_pcapng.py` | Dev tool: analyze USBPcap captures |
| `take_screenshot.py` | Dev tool: render UI offscreen for docs |
| `test_poweradjust3.py` | Test suite |

## Limitations

- Direct HID status reads (`--status` without daemon) timeout when the device is idle (no periodic input reports)
- Only the speed setpoint is writable; full config (curves, modes) not yet supported
- NVML fan control requires root (the daemon service runs as root)

## License

MIT — see [LICENSE](LICENSE).
