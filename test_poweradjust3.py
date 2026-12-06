"""Tests for poweradjust3.py — pure logic, no hardware required."""

import pytest
from unittest.mock import patch, MagicMock

import poweradjust3


# ─── Speed byte calculation ──────────────────────────────────────────────────

def test_speed_byte_0():
    assert poweradjust3._pct_to_raw(0) == 0


def test_speed_byte_100():
    assert poweradjust3._pct_to_raw(100) == 255


def test_speed_byte_50():
    assert poweradjust3._pct_to_raw(50) == 128  # round(127.5) = 128


def test_speed_byte_25():
    assert poweradjust3._pct_to_raw(25) == 64   # round(63.75) = 64


def test_speed_byte_75():
    assert poweradjust3._pct_to_raw(75) == 191  # round(191.25) = 191


def test_speed_byte_47():
    assert poweradjust3._pct_to_raw(47) == 120  # round(119.85) = 120


def test_speed_byte_clamps_low():
    assert poweradjust3._pct_to_raw(-10) == 0


def test_speed_byte_clamps_high():
    assert poweradjust3._pct_to_raw(200) == 255


# ─── write_speed validation ──────────────────────────────────────────────────

def test_write_speed_rejects_negative():
    with pytest.raises(ValueError, match="Speed must be 0-100"):
        poweradjust3.write_speed(0, -1)


def test_write_speed_rejects_over_100():
    with pytest.raises(ValueError, match="Speed must be 0-100"):
        poweradjust3.write_speed(0, 101)


def test_write_speed_writes_correct_bytes():
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 50.0)

    calls = mock_fd.call_args_list
    assert len(calls) == 2

    # First write: 46-byte report
    report = calls[0][0][1]
    assert len(report) == 46
    assert report[0] == 0x04
    assert report[1] == 0x01
    assert report[2] == 128  # 50% → raw 128

    # Second write: 6-byte commit
    commit = calls[1][0][1]
    assert commit == bytes([0x01, 0x02, 0x00, 0x00, 0x00, 0x00])


def test_write_speed_clamps_below_minimum():
    """Speeds below 47% are clamped to 47% (fan stops below this)."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 25.0)

    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 120  # 47% → raw 120


def test_write_speed_at_minimum():
    """47% passes through unchanged."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 47.0)

    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 120


def test_write_speed_zero_clamped():
    """0% is clamped to 47% minimum."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 0.0)

    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 120


# ─── read_speed ──────────────────────────────────────────────────────────────

def test_read_speed_returns_offset_13():
    """read_speed extracts byte at offset 13 from the config report."""
    fake_config = bytearray(50)
    fake_config[13] = 128  # 50%
    with patch("poweradjust3.hidioctl_feature_read", return_value=bytes(fake_config)):
        speed = poweradjust3.read_speed(99)
    assert speed == 128


def test_read_speed_zero():
    fake_config = bytearray(50)
    fake_config[13] = 0
    with patch("poweradjust3.hidioctl_feature_read", return_value=bytes(fake_config)):
        speed = poweradjust3.read_speed(99)
    assert speed == 0


def test_read_speed_max():
    fake_config = bytearray(50)
    fake_config[13] = 255
    with patch("poweradjust3.hidioctl_feature_read", return_value=bytes(fake_config)):
        speed = poweradjust3.read_speed(99)
    assert speed == 255


# ─── Linear temp→pct mapping (daemon logic) ─────────────────────────────────

def test_map_temp_below_range():
    assert poweradjust3._map_temp_to_pct(20, 30, 80, 47, 100) == 47


def test_map_temp_above_range():
    assert poweradjust3._map_temp_to_pct(90, 30, 80, 47, 100) == 100


def test_map_temp_at_min():
    assert poweradjust3._map_temp_to_pct(30, 30, 80, 47, 100) == 47


def test_map_temp_at_max():
    assert poweradjust3._map_temp_to_pct(80, 30, 80, 47, 100) == 100


def test_map_temp_midpoint():
    # (55-30)/(80-30) = 0.5 → 47 + 0.5*(100-47) = 73.5
    assert poweradjust3._map_temp_to_pct(55, 30, 80, 47, 100) == pytest.approx(73.5)


def test_map_temp_quarter():
    # (42.5-30)/(80-30) = 0.25 → 47 + 0.25*53 = 60.25
    assert poweradjust3._map_temp_to_pct(42.5, 30, 80, 47, 100) == pytest.approx(60.25)


# ─── Quantized change detection ──────────────────────────────────────────────

def test_change_detection_same_speed():
    """No write when raw byte doesn't change."""
    # 60°C → pct 78.8 → raw 201
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3._daemon_tick(99, 60, 30, 80, 47, 100, last_raw=201)
    mock_fd.assert_not_called()


def test_change_detection_different_speed():
    """Write when raw byte changes."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3._daemon_tick(99, 70, 30, 80, 47, 100, last_raw=178)
    assert mock_fd.call_count == 2  # speed write + commit


def test_change_detection_first_tick():
    """First tick always writes (last_raw is None)."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3._daemon_tick(99, 60, 30, 80, 47, 100, last_raw=None)
    assert mock_fd.call_count == 2


# ─── read_gpu_temp ───────────────────────────────────────────────────────────

def test_read_gpu_temp_success():
    mock_result = MagicMock()
    mock_result.returncode = 0
    mock_result.stdout = "60\n"
    gpu = poweradjust3.GpuInfo(id="0", name="Test GPU", sources=["nvidia-smi"])
    with patch("poweradjust3.subprocess.run", return_value=mock_result) as mock_run:
        temp = poweradjust3.read_gpu_temp(gpu)
    assert temp == 60.0
    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert "nvidia-smi" in cmd
    assert "--id=0" in cmd


def test_read_gpu_temp_failure():
    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stderr = "GPU is not available\n"
    gpu = poweradjust3.GpuInfo(id="0", name="Test GPU", sources=["nvidia-smi"])
    with patch("poweradjust3.subprocess.run", return_value=mock_result):
        with pytest.raises(RuntimeError, match="nvidia-smi failed"):
            poweradjust3.read_gpu_temp(gpu)


# ─── Log level filtering ─────────────────────────────────────────────────────

def test_log_info_shown_at_info_level(capsys):
    with patch.object(poweradjust3, "_LOG_THRESHOLD", 1):
        poweradjust3._log("info", "test message")
    out = capsys.readouterr().out
    assert "test message" in out


def test_log_debug_hidden_at_info_level(capsys):
    with patch.object(poweradjust3, "_LOG_THRESHOLD", 1):
        poweradjust3._log("debug", "hidden message")
    out = capsys.readouterr().out
    assert "hidden message" not in out


def test_log_debug_shown_at_debug_level(capsys):
    with patch.object(poweradjust3, "_LOG_THRESHOLD", 0):
        poweradjust3._log("debug", "visible message")
    out = capsys.readouterr().out
    assert "visible message" in out


def test_log_warn_hidden_at_warn_level(capsys):
    with patch.object(poweradjust3, "_LOG_THRESHOLD", 2):
        poweradjust3._log("info", "suppressed")
    out = capsys.readouterr().out
    assert "suppressed" not in out


def test_log_warn_shown_at_warn_level(capsys):
    with patch.object(poweradjust3, "_LOG_THRESHOLD", 2):
        poweradjust3._log("warn", "warning shown")
    out = capsys.readouterr().out
    assert "warning shown" in out


# ─── HTTP API ────────────────────────────────────────────────────────────────

import io
import json as _json
from http.server import ThreadingHTTPServer
from unittest.mock import patch as _patch


def _make_api_server():
    """Create a bound API handler with a fresh DaemonState."""
    state = poweradjust3.DaemonState()
    state.gpu_temp = 55.0
    state.fan_pct = 73.5
    state.fan_raw = 187
    state.last_update = 1000.0
    state.fd = None
    handler = type("TestHandler", (poweradjust3._APIHandler,), {"state": state})
    return handler, state


def _request(handler_cls, method: str, path: str, body: bytes = b""):
    """Simulate an HTTP request against the handler without a real socket."""
    # Build a fake request/response pair
    rfile = io.BytesIO(body)
    wfile = io.BytesIO()

    # Bypass __init__ (which calls setup() needing a real socket)
    handler = object.__new__(handler_cls)
    handler.rfile = rfile
    handler.wfile = wfile
    handler.path = path
    handler.command = method
    handler.headers = {"Content-Length": str(len(body))}
    handler.request_version = "HTTP/1.1"
    handler.client_address = ("127.0.0.1", 0)
    handler.requestline = f"{method} {path} HTTP/1.1"
    handler.protocol_version = "HTTP/1.1"
    handler.close_connection = True

    if method == "GET":
        handler.do_GET()
    elif method == "POST":
        handler.do_POST()

    wfile.seek(0)
    raw = wfile.read()
    # Parse status line + headers + body
    parts = raw.split(b"\r\n\r\n", 1)
    headers_raw = parts[0].decode()
    resp_body = parts[1] if len(parts) > 1 else b""
    status_line = headers_raw.split("\r\n")[0]
    status_code = int(status_line.split()[1])
    return status_code, _json.loads(resp_body)


def test_api_health():
    handler_cls, _ = _make_api_server()
    code, body = _request(handler_cls, "GET", "/api/health")
    assert code == 200
    assert body == {"ok": True}


def test_api_status():
    handler_cls, state = _make_api_server()
    code, body = _request(handler_cls, "GET", "/api/status")
    assert code == 200
    assert body["gpu_temp"] == 55.0
    assert body["fan_pct"] == 73.5
    assert body["fan_raw"] == 187


def test_api_status_404():
    handler_cls, _ = _make_api_server()
    code, body = _request(handler_cls, "GET", "/api/nonexistent")
    assert code == 404


def test_api_speed_no_device():
    """POST /api/speed returns 503 when no device fd is set."""
    handler_cls, state = _make_api_server()
    state.fd = None
    body = _json.dumps({"pct": 75}).encode()
    code, resp = _request(handler_cls, "POST", "/api/speed", body)
    assert code == 503


def test_api_speed_invalid_json():
    handler_cls, _ = _make_api_server()
    code, body = _request(handler_cls, "POST", "/api/speed", b"not json")
    assert code == 400


def test_api_speed_out_of_range():
    handler_cls, _ = _make_api_server()
    body = _json.dumps({"pct": 150}).encode()
    code, resp = _request(handler_cls, "POST", "/api/speed", body)
    assert code == 400


def test_api_speed_success():
    """POST /api/speed with valid pct calls write_speed and updates state."""
    handler_cls, state = _make_api_server()
    state.fd = 99  # fake fd
    body = _json.dumps({"pct": 75}).encode()
    with _patch("poweradjust3.os.write") as mock_write:
        code, resp = _request(handler_cls, "POST", "/api/speed", body)
    assert code == 200
    assert resp["ok"] is True
    assert resp["pct"] == 75.0
    assert resp["raw"] == 191  # 75% → raw 191
    assert state.fan_pct == 75.0
    assert state.fan_raw == 191
    assert mock_write.call_count == 2  # speed + commit


def test_api_speed_404():
    handler_cls, _ = _make_api_server()
    code, body = _request(handler_cls, "POST", "/api/unknown", b"{}")
    assert code == 404


# ─── Mode toggle ─────────────────────────────────────────────────────────────

def test_daemon_state_defaults():
    """DaemonState initializes with mode='auto' and manual_pct=50.0."""
    state = poweradjust3.DaemonState()
    assert state.mode == "auto"
    assert state.manual_pct == 50.0


def test_api_status_includes_mode():
    """GET /api/status returns mode and manual_pct fields."""
    handler_cls, state = _make_api_server()
    code, body = _request(handler_cls, "GET", "/api/status")
    assert code == 200
    assert body["mode"] == "auto"
    assert body["manual_pct"] == 50.0


def test_api_mode_set_manual():
    """POST /api/mode with mode='manual' updates state."""
    handler_cls, state = _make_api_server()
    body = _json.dumps({"mode": "manual"}).encode()
    code, resp = _request(handler_cls, "POST", "/api/mode", body)
    assert code == 200
    assert resp["ok"] is True
    assert resp["mode"] == "manual"
    assert state.mode == "manual"


def test_api_mode_set_auto():
    """POST /api/mode with mode='auto' updates state."""
    handler_cls, state = _make_api_server()
    state.mode = "manual"
    body = _json.dumps({"mode": "auto"}).encode()
    code, resp = _request(handler_cls, "POST", "/api/mode", body)
    assert code == 200
    assert resp["ok"] is True
    assert resp["mode"] == "auto"
    assert state.mode == "auto"


def test_api_mode_invalid():
    """POST /api/mode with invalid mode returns 400."""
    handler_cls, _ = _make_api_server()
    body = _json.dumps({"mode": "turbo"}).encode()
    code, resp = _request(handler_cls, "POST", "/api/mode", body)
    assert code == 400
    assert "mode must be" in resp["error"]


def test_api_mode_invalid_json():
    """POST /api/mode with malformed JSON returns 400."""
    handler_cls, _ = _make_api_server()
    code, resp = _request(handler_cls, "POST", "/api/mode", b"not json")
    assert code == 400


def test_api_speed_auto_switches_to_manual():
    """POST /api/speed automatically switches mode to manual."""
    handler_cls, state = _make_api_server()
    state.fd = 99
    body = _json.dumps({"pct": 75}).encode()
    with _patch("poweradjust3.os.write"):
        code, resp = _request(handler_cls, "POST", "/api/speed", body)
    assert code == 200
    assert resp["mode"] == "manual"
    assert state.mode == "manual"
    assert state.manual_pct == 75.0


# ─── Idle mode ───────────────────────────────────────────────────────────────

def test_write_speed_bypass_min_zero():
    """bypass_min=True allows writing 0% without clamping."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 0.0, bypass_min=True)

    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 0  # 0% → raw 0


def test_write_speed_bypass_min_25():
    """bypass_min=True allows writing 25% without clamping to 47%."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 25.0, bypass_min=True)

    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 64  # 25% → raw 64


def test_write_speed_no_bypass_still_clamps():
    """Without bypass_min, 0% is still clamped to 47%."""
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 0.0)

    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 120  # 47% → raw 120


def test_daemon_state_is_idle_default():
    """DaemonState initializes with is_idle=False."""
    state = poweradjust3.DaemonState()
    assert state.is_idle is False


def test_api_status_includes_is_idle():
    """GET /api/status returns is_idle field."""
    handler_cls, state = _make_api_server()
    code, body = _request(handler_cls, "GET", "/api/status")
    assert code == 200
    assert body["is_idle"] is False


def test_api_status_is_idle_true():
    """GET /api/status reflects is_idle=True when set."""
    handler_cls, state = _make_api_server()
    state.is_idle = True
    code, body = _request(handler_cls, "GET", "/api/status")
    assert code == 200
    assert body["is_idle"] is True


def test_api_status_includes_gpu_utilization():
    """GET /api/status returns gpu_utilization field."""
    handler_cls, state = _make_api_server()
    state.gpu_utilization = 42.0
    code, body = _request(handler_cls, "GET", "/api/status")
    assert code == 200
    assert body["gpu_utilization"] == 42.0


def test_idle_constants():
    """IDLE_UTIL_THRESHOLD and IDLE_TEMP_FLOOR are defined with expected values."""
    assert poweradjust3.IDLE_UTIL_THRESHOLD == 5
    assert poweradjust3.IDLE_TEMP_FLOOR == 45.0
