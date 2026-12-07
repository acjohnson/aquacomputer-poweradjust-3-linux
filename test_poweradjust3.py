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
    assert poweradjust3._pct_to_raw(50) == 128


def test_speed_byte_25():
    assert poweradjust3._pct_to_raw(25) == 64


def test_speed_byte_75():
    assert poweradjust3._pct_to_raw(75) == 191


def test_speed_byte_47():
    assert poweradjust3._pct_to_raw(47) == 120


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
    report = calls[0][0][1]
    assert len(report) == 46
    assert report[0] == 0x04
    assert report[1] == 0x01
    assert report[2] == 128
    commit = calls[1][0][1]
    assert commit == bytes([0x01, 0x02, 0x00, 0x00, 0x00, 0x00])


def test_write_speed_clamps_below_minimum():
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 25.0)
    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 120


def test_write_speed_at_minimum():
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 47.0)
    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 120


def test_write_speed_zero_clamped():
    mock_fd = MagicMock()
    with patch("poweradjust3.os.write", side_effect=mock_fd):
        poweradjust3.write_speed(99, 0.0)
    report = mock_fd.call_args_list[0][0][1]
    assert report[2] == 120


# ─── read_speed ──────────────────────────────────────────────────────────────

def test_read_speed_returns_offset_13():
    fake_config = bytearray(50)
    fake_config[13] = 128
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


# ─── Linear temp→pct mapping ─────────────────────────────────────────────────

def test_map_temp_below_range():
    assert poweradjust3._map_temp_to_pct(20, 30, 80, 47, 100) == 47


def test_map_temp_above_range():
    assert poweradjust3._map_temp_to_pct(90, 30, 80, 47, 100) == 100


def test_map_temp_at_min():
    assert poweradjust3._map_temp_to_pct(30, 30, 80, 47, 100) == 47


def test_map_temp_at_max():
    assert poweradjust3._map_temp_to_pct(80, 30, 80, 47, 100) == 100


def test_map_temp_midpoint():
    assert poweradjust3._map_temp_to_pct(55, 30, 80, 47, 100) == pytest.approx(73.5)


def test_map_temp_quarter():
    assert poweradjust3._map_temp_to_pct(42.5, 30, 80, 47, 100) == pytest.approx(60.25)


# ─── FanTarget serialization ─────────────────────────────────────────────────

def test_fan_target_to_dict():
    t = poweradjust3.FanTarget(
        id="pa3", name="Poweradjust 3", source_gpu_id="0000:83:00.0",
        output_type="hid", min_temp=30.0, max_temp=80.0,
        min_pct=47.0, max_pct=100.0, idle_timeout=600, idle_pct=25.0,
    )
    d = t.to_dict()
    assert d["id"] == "pa3"
    assert d["name"] == "Poweradjust 3"
    assert d["source_gpu_id"] == "0000:83:00.0"
    assert d["output_type"] == "hid"
    assert d["min_temp"] == 30.0
    assert d["max_temp"] == 80.0
    assert d["min_pct"] == 47.0
    assert d["max_pct"] == 100.0
    assert d["idle_timeout"] == 600
    assert d["idle_pct"] == 25.0
    assert d["mode"] == "auto"
    assert d["manual_pct"] == 50.0


def test_fan_target_from_dict():
    d = {
        "id": "gpu0", "name": "GTX 1080 Ti", "source_gpu_id": "0000:05:00.0",
        "output_type": "nvidia-smi", "min_temp": 40.0, "max_temp": 85.0,
        "min_pct": 30.0, "max_pct": 100.0, "idle_timeout": 300,
        "idle_pct": 20.0, "mode": "manual", "manual_pct": 65.0,
    }
    t = poweradjust3.FanTarget.from_dict(d)
    assert t.id == "gpu0"
    assert t.name == "GTX 1080 Ti"
    assert t.source_gpu_id == "0000:05:00.0"
    assert t.output_type == "nvidia-smi"
    assert t.min_temp == 40.0
    assert t.max_temp == 85.0
    assert t.min_pct == 30.0
    assert t.max_pct == 100.0
    assert t.idle_timeout == 300
    assert t.idle_pct == 20.0
    assert t.mode == "manual"
    assert t.manual_pct == 65.0


def test_fan_target_roundtrip():
    t = poweradjust3.FanTarget(
        id="x", name="Test", source_gpu_id="0", output_type="nvidia-smi",
        min_temp=35.0, max_temp=90.0, min_pct=20.0, max_pct=95.0,
        idle_timeout=120, idle_pct=15.0, mode="manual", manual_pct=42.0,
    )
    t2 = poweradjust3.FanTarget.from_dict(t.to_dict())
    assert t2 == t


def test_fan_target_from_dict_defaults():
    d = {"id": "a", "source_gpu_id": "0"}
    t = poweradjust3.FanTarget.from_dict(d)
    assert t.name == "a"
    assert t.output_type == "hid"
    assert t.min_temp == 30.0
    assert t.max_temp == 80.0
    assert t.min_pct == 25.0
    assert t.max_pct == 100.0
    assert t.idle_timeout == 600
    assert t.idle_pct is None
    assert t.mode == "auto"
    assert t.manual_pct == 50.0


# ─── DaemonState ─────────────────────────────────────────────────────────────

def _make_target(fan_id="pa3", output_type="hid", **kwargs):
    defaults = dict(
        id=fan_id, name=fan_id, source_gpu_id="0000:83:00.0",
        output_type=output_type, min_temp=30.0, max_temp=80.0,
        min_pct=47.0, max_pct=100.0,
    )
    defaults.update(kwargs)
    return poweradjust3.FanTarget(**defaults)


def _make_state(targets=None, **kwargs):
    if targets is None:
        targets = [_make_target()]
    state = poweradjust3.DaemonState(targets)
    for k, v in kwargs.items():
        setattr(state, k, v)
    return state


def test_daemon_state_init():
    t1 = _make_target("pa3")
    t2 = _make_target("gpu0", output_type="nvidia-smi")
    state = poweradjust3.DaemonState([t1, t2])
    assert "pa3" in state.targets
    assert "gpu0" in state.targets
    assert "pa3" in state.states
    assert "gpu0" in state.states
    assert state.states["pa3"].mode == "auto"
    assert state.states["gpu0"].mode == "auto"
    assert state.fd is None
    assert state.running is False


def test_daemon_state_get_set():
    state = _make_state()
    s = state.get_state("pa3")
    assert s is not None
    s.gpu_temp = 65.0
    state.set_state("pa3", s)
    assert state.get_state("pa3").gpu_temp == 65.0


def test_daemon_state_get_missing():
    state = _make_state()
    assert state.get_state("nonexistent") is None


def test_daemon_state_snapshot():
    t = _make_target("pa3")
    state = poweradjust3.DaemonState([t])
    state.states["pa3"].gpu_temp = 55.0
    state.states["pa3"].fan_pct = 73.5
    state.states["pa3"].last_raw = 187
    snap = state.snapshot()
    assert "fans" in snap
    assert "pa3" in snap["fans"]
    assert snap["fans"]["pa3"]["target"]["id"] == "pa3"
    assert snap["fans"]["pa3"]["state"]["gpu_temp"] == 55.0
    assert snap["fans"]["pa3"]["state"]["fan_pct"] == 73.5
    assert snap["fans"]["pa3"]["state"]["last_raw"] == 187


# ─── _daemon_tick ────────────────────────────────────────────────────────────

def _make_tick_state(temp=60.0, util=80.0):
    """Build a DaemonState with one HID target and a GPU entry for tick testing."""
    target = _make_target("pa3")
    state = poweradjust3.DaemonState([target])
    gpu = poweradjust3.GpuInfo(
        id="0000:83:00.0", name="Test GPU",
        sources=["nvidia-smi"],
    )
    state.gpus["0000:83:00.0"] = gpu
    state.states["pa3"].gpu_temp = temp
    state.states["pa3"].gpu_utilization = util
    return state


def test_daemon_tick_same_speed_no_log():
    """_daemon_tick always writes, but skips the log when raw == last_raw."""
    state = _make_tick_state(temp=60.0)
    state.states["pa3"].last_raw = 128
    state.states["pa3"].fan_pct = 78.8
    with patch("poweradjust3.read_gpu_temp", return_value=60.0), \
         patch("poweradjust3.read_gpu_utilization", return_value=80.0), \
         patch("poweradjust3._write_fan", return_value=128) as mock_write, \
         patch("poweradjust3._log") as mock_log:
        poweradjust3._daemon_tick(state, state.targets["pa3"])
    mock_write.assert_called_once()
    # No "fan set to" or "fan speed UP/DOWN" log should be emitted
    for call in mock_log.call_args_list:
        assert "fan set to" not in str(call)
        assert "fan speed" not in str(call)


def test_daemon_tick_different_speed_writes():
    state = _make_tick_state(temp=60.0)
    state.states["pa3"].last_raw = 0  # different from computed
    with patch("poweradjust3.read_gpu_temp", return_value=60.0), \
         patch("poweradjust3.read_gpu_utilization", return_value=80.0), \
         patch("poweradjust3._write_fan", return_value=128) as mock_write:
        poweradjust3._daemon_tick(state, state.targets["pa3"])
    mock_write.assert_called_once()
    args = mock_write.call_args[0]
    assert args[0] is state.targets["pa3"]
    # (60-30)/(80-30) * (100-47) + 47 = 78.8
    assert args[1] == pytest.approx(78.8)


def test_daemon_tick_first_tick_writes():
    state = _make_tick_state(temp=60.0)
    state.states["pa3"].last_raw = None
    with patch("poweradjust3.read_gpu_temp", return_value=60.0), \
         patch("poweradjust3.read_gpu_utilization", return_value=80.0), \
         patch("poweradjust3._write_fan", return_value=128) as mock_write:
        poweradjust3._daemon_tick(state, state.targets["pa3"])
    mock_write.assert_called_once()


def test_daemon_tick_gpu_not_found():
    state = _make_tick_state(temp=60.0)
    state.gpus = {}  # no GPU registered
    with patch("poweradjust3._write_fan") as mock_write:
        poweradjust3._daemon_tick(state, state.targets["pa3"])
    mock_write.assert_not_called()


def test_daemon_tick_manual_mode():
    state = _make_tick_state(temp=60.0)
    state.targets["pa3"].mode = "manual"
    state.targets["pa3"].manual_pct = 75.0
    state.states["pa3"].last_raw = 0
    with patch("poweradjust3.read_gpu_temp", return_value=60.0), \
         patch("poweradjust3.read_gpu_utilization", return_value=80.0), \
         patch("poweradjust3._write_fan", return_value=191) as mock_write:
        poweradjust3._daemon_tick(state, state.targets["pa3"])
    mock_write.assert_called_once()
    assert mock_write.call_args[0][1] == pytest.approx(75.0)


def test_daemon_tick_nvidia_smi_output():
    target = _make_target("gpu0", output_type="nvidia-smi", source_gpu_id="0000:05:00.0")
    state = poweradjust3.DaemonState([target])
    gpu = poweradjust3.GpuInfo(
        id="0000:05:00.0", name="GTX 1080 Ti",
        sources=["nvidia-smi"],
    )
    state.gpus["0000:05:00.0"] = gpu
    with patch("poweradjust3.read_gpu_temp", return_value=70.0), \
         patch("poweradjust3.read_gpu_utilization", return_value=90.0), \
         patch("poweradjust3._write_fan", return_value=150) as mock_write:
        poweradjust3._daemon_tick(state, target)
    mock_write.assert_called_once()
    # (70-30)/(80-30) * (100-47) + 47 = 89.4
    assert mock_write.call_args[0][1] == pytest.approx(89.4)


# ─── _normalize_pci_id ───────────────────────────────────────────────────────

def test_normalize_pci_id_8digit_to_4digit():
    assert poweradjust3._normalize_pci_id("00000000:05:00.0") == "0000:05:00.0"


def test_normalize_pci_id_4digit_unchanged():
    assert poweradjust3._normalize_pci_id("0000:05:00.0") == "0000:05:00.0"


def test_normalize_pci_id_nonzero_domain():
    assert poweradjust3._normalize_pci_id("00000001:83:00.0") == "0001:83:00.0"


def test_normalize_pci_id_no_colon():
    assert poweradjust3._normalize_pci_id("nvidia.0") == "nvidia.0"


# ─── read_gpu_temp ───────────────────────────────────────────────────────────

def test_read_gpu_temp_nvidia_smi():
    gpu = poweradjust3.GpuInfo(id="0000:83:00.0", name="Tesla P40", sources=["nvidia-smi"])
    with patch("poweradjust3.subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(stdout="55\n", returncode=0)
        temp = poweradjust3.read_gpu_temp(gpu)
    assert temp == 55.0


def test_read_gpu_temp_dispatch_hwmon():
    """read_gpu_temp dispatches to hwmon when hwmon is in sources."""
    gpu = poweradjust3.GpuInfo(id="0000:83:00.0", name="Tesla P40", sources=["hwmon"])
    with patch("poweradjust3.read_gpu_temp_hwmon", return_value=55.0) as mock_hwmon:
        temp = poweradjust3.read_gpu_temp(gpu)
    mock_hwmon.assert_called_once_with("0000:83:00.0")
    assert temp == 55.0


# ─── Log level ───────────────────────────────────────────────────────────────

def test_log_level_default():
    assert poweradjust3.LOG_LEVEL == "info"


def test_log_level_env_var():
    with patch.dict("os.environ", {"PA3_LOG_LEVEL": "DEBUG"}):
        import importlib
        importlib.reload(poweradjust3)
        assert poweradjust3.LOG_LEVEL == "debug"
    import importlib
    importlib.reload(poweradjust3)


def test_log_level_lowercase():
    """LOG_LEVEL is always lowercased regardless of input case."""
    with patch.dict("os.environ", {"PA3_LOG_LEVEL": "WARNING"}):
        import importlib
        importlib.reload(poweradjust3)
        assert poweradjust3.LOG_LEVEL == "warning"
    import importlib
    importlib.reload(poweradjust3)


def test_log_debug_suppressed_by_default():
    """Debug messages are suppressed when LOG_LEVEL is 'info' (default)."""
    with patch("builtins.print") as mock_print:
        poweradjust3._log("debug", "test message")
    mock_print.assert_not_called()


def test_log_info_prints_by_default():
    """Info messages are printed when LOG_LEVEL is 'info' (default)."""
    with patch("builtins.print") as mock_print:
        poweradjust3._log("info", "hello")
    mock_print.assert_called_once()
    assert "hello" in mock_print.call_args[0][0]


# ─── HTTP API ────────────────────────────────────────────────────────────────

def _make_api_state():
    """Build a DaemonState with two fans for API testing."""
    t1 = _make_target("pa3", output_type="hid")
    t2 = _make_target("gpu0", output_type="nvidia-smi", source_gpu_id="0000:05:00.0")
    state = poweradjust3.DaemonState([t1, t2])
    state.states["pa3"].gpu_temp = 55.0
    state.states["pa3"].fan_pct = 73.5
    state.states["gpu0"].gpu_temp = 45.0
    state.states["gpu0"].fan_pct = 30.0
    return state


def _make_api_handler(state, path, method="GET", body=None):
    """Create a mock _APIHandler with the given path and method."""
    handler = poweradjust3._APIHandler.__new__(poweradjust3._APIHandler)
    handler.daemon_state = state
    handler.path = path
    handler.command = method
    handler.requestline = f"{method} {path} HTTP/1.1"
    handler.rfile = MagicMock()
    handler.wfile = MagicMock()
    handler._body = body
    # Capture status code from send_response
    def _capture_send_response(code, *args, **kwargs):
        handler._code = code
    handler.send_response = _capture_send_response
    handler.send_header = MagicMock()
    handler.end_headers = MagicMock()
    # Headers for POST requests
    if body is not None:
        import json as _json
        encoded = _json.dumps(body).encode()
        handler.headers = {"Content-Length": str(len(encoded))}
    else:
        handler.headers = {}
    return handler


def _send_request(handler, body=None):
    """Simulate a request and return (status_code, response_dict)."""
    if body is not None:
        import json as _json
        encoded = _json.dumps(body).encode()
        handler.rfile.read.return_value = encoded
        handler.headers["Content-Length"] = str(len(encoded))
    else:
        handler.rfile.read.return_value = b""
    handler.do_GET() if handler.command == "GET" else handler.do_POST()
    handler.wfile.write.assert_called()
    raw = handler.wfile.write.call_args[0][0]
    import json as _json
    data = _json.loads(raw)
    return handler._code, data


def test_api_status():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/status")
    code, data = _send_request(handler)
    assert code == 200
    assert "fans" in data
    assert "pa3" in data["fans"]
    assert "gpu0" in data["fans"]
    assert data["fans"]["pa3"]["state"]["gpu_temp"] == 55.0
    assert data["fans"]["gpu0"]["state"]["fan_pct"] == 30.0


def test_api_fans_list():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans")
    code, data = _send_request(handler)
    assert code == 200
    assert "fans" in data
    assert "pa3" in data["fans"]
    assert "gpu0" in data["fans"]


def test_api_fan_state():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/pa3/state")
    code, data = _send_request(handler)
    assert code == 200
    assert "target" in data
    assert "state" in data
    assert data["target"]["id"] == "pa3"
    assert data["state"]["gpu_temp"] == 55.0


def test_api_fan_state_not_found():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/nonexistent/state")
    code, data = _send_request(handler)
    assert code == 404
    assert "not found" in data["error"]


def test_api_fan_speed_set():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/pa3/speed", method="POST")
    code, data = _send_request(handler, body={"pct": 75.0})
    assert code == 200
    assert data["ok"] is True
    assert data["fan"] == "pa3"
    assert data["pct"] == 75.0
    assert state.targets["pa3"].mode == "manual"
    assert state.targets["pa3"].manual_pct == 75.0


def test_api_fan_speed_invalid_pct():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/pa3/speed", method="POST")
    code, data = _send_request(handler, body={"pct": 150})
    assert code == 400
    assert "error" in data


def test_api_fan_speed_not_found():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/nonexistent/speed", method="POST")
    code, data = _send_request(handler, body={"pct": 50})
    assert code == 404
    assert "not found" in data["error"]


def test_api_fan_mode_set():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/pa3/mode", method="POST")
    code, data = _send_request(handler, body={"mode": "manual"})
    assert code == 200
    assert data["ok"] is True
    assert data["fan"] == "pa3"
    assert data["mode"] == "manual"
    assert state.targets["pa3"].mode == "manual"


def test_api_fan_mode_auto():
    state = _make_api_state()
    state.targets["pa3"].mode = "manual"
    handler = _make_api_handler(state, "/api/fans/pa3/mode", method="POST")
    code, data = _send_request(handler, body={"mode": "auto"})
    assert code == 200
    assert data["mode"] == "auto"
    assert state.targets["pa3"].mode == "auto"


def test_api_fan_mode_invalid():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/pa3/mode", method="POST")
    code, data = _send_request(handler, body={"mode": "bogus"})
    assert code == 400
    assert "error" in data


def test_api_fan_mode_not_found():
    state = _make_api_state()
    handler = _make_api_handler(state, "/api/fans/nonexistent/mode", method="POST")
    code, data = _send_request(handler, body={"mode": "auto"})
    assert code == 404
    assert "not found" in data["error"]


# ─── Idle detection ──────────────────────────────────────────────────────────

def test_idle_constants():
    assert poweradjust3.IDLE_UTIL_THRESHOLD == 5
    assert poweradjust3.IDLE_TEMP_FLOOR == 45.0


def test_fan_state_is_idle_default():
    t = _make_target("pa3")
    state = poweradjust3.DaemonState([t])
    assert state.states["pa3"].is_idle is False


def test_fan_state_idle_since_default():
    t = _make_target("pa3")
    state = poweradjust3.DaemonState([t])
    assert state.states["pa3"].idle_since is None


# ─── write_gpu_fan / read_gpu_fan (NVML) ─────────────────────────────────────

def _mock_nvml_handle():
    """Return a MagicMock handle for NVML device operations."""
    return MagicMock()


def test_write_gpu_fan_calls_pynvml():
    handle = _mock_nvml_handle()
    with patch("poweradjust3.pynvml") as mock_nvml:
        mock_nvml.nvmlDeviceGetHandleByIndex.return_value = handle
        mock_nvml.nvmlDeviceGetNumFans.return_value = 1
        poweradjust3._nvml_pci_to_index["0000:05:00.0"] = 0
        poweradjust3.write_gpu_fan("0000:05:00.0", 75)
    mock_nvml.nvmlDeviceSetFanSpeed_v2.assert_called_once_with(handle, 0, 75)


def test_write_gpu_fan_multiple_fans():
    handle = _mock_nvml_handle()
    with patch("poweradjust3.pynvml") as mock_nvml:
        mock_nvml.nvmlDeviceGetHandleByIndex.return_value = handle
        mock_nvml.nvmlDeviceGetNumFans.return_value = 2
        poweradjust3._nvml_pci_to_index["0000:05:00.0"] = 0
        poweradjust3.write_gpu_fan("0000:05:00.0", 50)
    assert mock_nvml.nvmlDeviceSetFanSpeed_v2.call_count == 2
    mock_nvml.nvmlDeviceSetFanSpeed_v2.assert_any_call(handle, 0, 50)
    mock_nvml.nvmlDeviceSetFanSpeed_v2.assert_any_call(handle, 1, 50)


def test_write_gpu_fan_pynvml_not_installed():
    with patch("poweradjust3.pynvml", None):
        with pytest.raises(RuntimeError, match="pynvml"):
            poweradjust3.write_gpu_fan("0000:05:00.0", 50)


def test_write_gpu_fan_gpu_not_found():
    with patch("poweradjust3.pynvml") as mock_nvml:
        poweradjust3._nvml_pci_to_index = {}
        with pytest.raises(RuntimeError, match="not found in NVML"):
            poweradjust3.write_gpu_fan("0000:ff:00.0", 50)


def test_write_gpu_fan_no_fans():
    handle = _mock_nvml_handle()
    with patch("poweradjust3.pynvml") as mock_nvml:
        mock_nvml.nvmlDeviceGetHandleByIndex.return_value = handle
        mock_nvml.nvmlDeviceGetNumFans.return_value = 0
        poweradjust3._nvml_pci_to_index["0000:05:00.0"] = 0
        with pytest.raises(RuntimeError, match="no controllable fans"):
            poweradjust3.write_gpu_fan("0000:05:00.0", 50)


def test_read_gpu_fan_returns_speed():
    handle = _mock_nvml_handle()
    with patch("poweradjust3.pynvml") as mock_nvml:
        mock_nvml.nvmlDeviceGetHandleByIndex.return_value = handle
        mock_nvml.nvmlDeviceGetNumFans.return_value = 1
        mock_nvml.nvmlDeviceGetFanSpeed_v2.return_value = 75
        poweradjust3._nvml_pci_to_index["0000:05:00.0"] = 0
        pct = poweradjust3.read_gpu_fan("0000:05:00.0")
    assert pct == 75.0


def test_read_gpu_fan_pynvml_not_installed():
    with patch("poweradjust3.pynvml", None):
        pct = poweradjust3.read_gpu_fan("0000:05:00.0")
    assert pct is None


def test_read_gpu_fan_no_fans():
    handle = _mock_nvml_handle()
    with patch("poweradjust3.pynvml") as mock_nvml:
        mock_nvml.nvmlDeviceGetHandleByIndex.return_value = handle
        mock_nvml.nvmlDeviceGetNumFans.return_value = 0
        poweradjust3._nvml_pci_to_index["0000:05:00.0"] = 0
        pct = poweradjust3.read_gpu_fan("0000:05:00.0")
    assert pct is None


def test_read_gpu_fan_error_returns_none():
    with patch("poweradjust3.pynvml") as mock_nvml:
        mock_nvml.NVMLError = type("NVMLError", (Exception,), {})
        mock_nvml.nvmlDeviceGetHandleByIndex.side_effect = mock_nvml.NVMLError("test")
        poweradjust3._nvml_pci_to_index["0000:05:00.0"] = 0
        pct = poweradjust3.read_gpu_fan("0000:05:00.0")
    assert pct is None


# ─── Config file load/save ───────────────────────────────────────────────────

def test_save_and_load_config_roundtrip(tmp_path):
    targets = [
        poweradjust3.FanTarget(
            id="pa3", name="Poweradjust 3", source_gpu_id="0000:83:00.0",
            output_type="hid", min_temp=30.0, max_temp=80.0,
            min_pct=47.0, max_pct=100.0, idle_timeout=600,
        ),
        poweradjust3.FanTarget(
            id="gpu1", name="GTX 1080 Ti", source_gpu_id="0000:05:00.0",
            output_type="nvidia-smi", min_temp=35.0, max_temp=75.0,
            min_pct=30.0, max_pct=100.0, idle_timeout=300,
        ),
    ]
    path = str(tmp_path / "config.json")
    poweradjust3.save_config(path, targets)
    loaded = poweradjust3.load_config(path)
    assert len(loaded) == 2
    assert loaded[0].id == "pa3"
    assert loaded[0].output_type == "hid"
    assert loaded[0].min_pct == 47.0
    assert loaded[1].id == "gpu1"
    assert loaded[1].output_type == "nvidia-smi"
    assert loaded[1].idle_timeout == 300


def test_load_config_missing_fields_uses_defaults(tmp_path):
    import json
    path = str(tmp_path / "config.json")
    data = {"fans": [{"id": "x", "source_gpu_id": "0"}]}
    with open(path, "w") as f:
        json.dump(data, f)
    targets = poweradjust3.load_config(path)
    assert len(targets) == 1
    assert targets[0].name == "x"  # defaults to id
    assert targets[0].output_type == "hid"
    assert targets[0].min_temp == 30.0
    assert targets[0].max_temp == 80.0


def test_load_config_empty_fans(tmp_path):
    import json
    path = str(tmp_path / "config.json")
    with open(path, "w") as f:
        json.dump({"fans": []}, f)
    targets = poweradjust3.load_config(path)
    assert targets == []


# ─── bypass_min ──────────────────────────────────────────────────────────────

def test_write_fan_hid_bypass_min():
    t = poweradjust3.FanTarget(
        id="pa3", name="PA3", source_gpu_id="0", output_type="hid",
        min_pct=47.0,
    )
    with patch("poweradjust3.write_speed") as mock_ws:
        raw = poweradjust3._write_fan(t, 20.0, fd=3, bypass_min=True)
    mock_ws.assert_called_once_with(3, 20.0, bypass_min=True)
    assert raw == poweradjust3._pct_to_raw(20.0)


def test_write_fan_hid_respects_min_by_default():
    t = poweradjust3.FanTarget(
        id="pa3", name="PA3", source_gpu_id="0", output_type="hid",
        min_pct=47.0,
    )
    with patch("poweradjust3.write_speed") as mock_ws:
        poweradjust3._write_fan(t, 20.0, fd=3)
    # write_speed is called with bypass_min=False (default)
    mock_ws.assert_called_once_with(3, 20.0, bypass_min=False)


def test_write_fan_nvidia_smi_ignores_bypass_min():
    t = poweradjust3.FanTarget(
        id="gpu", name="GPU", source_gpu_id="0", output_type="nvidia-smi",
    )
    with patch("poweradjust3.write_gpu_fan") as mock_wf:
        raw = poweradjust3._write_fan(t, 75.0, bypass_min=True)
    mock_wf.assert_called_once_with("0", 75.0)
    assert raw == 75


def test_write_fan_unknown_type_raises():
    t = poweradjust3.FanTarget(
        id="x", name="X", source_gpu_id="0", output_type="pwm",
    )
    with pytest.raises(ValueError, match="Unknown output_type"):
        poweradjust3._write_fan(t, 50.0)


# ─── Multi-fan scenario ──────────────────────────────────────────────────────

def test_daemon_state_multiple_targets():
    t1 = poweradjust3.FanTarget(
        id="pa3", name="PA3", source_gpu_id="0000:83:00.0",
        output_type="hid", min_pct=47.0,
    )
    t2 = poweradjust3.FanTarget(
        id="gpu1", name="1080Ti", source_gpu_id="0000:05:00.0",
        output_type="nvidia-smi", min_pct=30.0,
    )
    state = poweradjust3.DaemonState([t1, t2])
    assert set(state.targets.keys()) == {"pa3", "gpu1"}
    assert set(state.states.keys()) == {"pa3", "gpu1"}
    snap = state.snapshot()
    assert "pa3" in snap["fans"]
    assert "gpu1" in snap["fans"]
    assert snap["fans"]["pa3"]["target"]["output_type"] == "hid"
    assert snap["fans"]["gpu1"]["target"]["output_type"] == "nvidia-smi"


def test_daemon_tick_independent_fans():
    """Each fan target is controlled independently with its own curve."""
    t1 = poweradjust3.FanTarget(
        id="pa3", name="PA3", source_gpu_id="0000:83:00.0",
        output_type="hid", min_temp=30.0, max_temp=80.0,
        min_pct=47.0, max_pct=100.0,
    )
    t2 = poweradjust3.FanTarget(
        id="gpu1", name="1080Ti", source_gpu_id="0000:05:00.0",
        output_type="nvidia-smi", min_temp=35.0, max_temp=75.0,
        min_pct=30.0, max_pct=100.0,
    )
    state = poweradjust3.DaemonState([t1, t2])
    state.fd = 3
    state.gpus = {
        "0000:83:00.0": poweradjust3.GpuInfo(id="0000:83:00.0", name="Tesla P40", sources=["hwmon"]),
        "0000:05:00.0": poweradjust3.GpuInfo(id="0000:05:00.0", name="GTX 1080 Ti", sources=["nvidia-smi"]),
    }

    # Same temp, different curves → different fan speeds
    with patch("poweradjust3.read_gpu_temp", return_value=60.0), \
         patch("poweradjust3.read_gpu_utilization", return_value=50.0), \
         patch("poweradjust3.write_speed") as mock_ws, \
         patch("poweradjust3.write_gpu_fan") as mock_wf:
        poweradjust3._daemon_tick(state, t1)
        poweradjust3._daemon_tick(state, t2)

    # PA3: temp 60, range 30-80, pct 47-100 → 47 + (30/50)*53 = 78.8
    pa3_pct = mock_ws.call_args[0][1]
    assert abs(pa3_pct - 78.8) < 0.1

    # GPU1: temp 60, range 35-75, pct 30-100 → 30 + (25/40)*70 = 73.75
    gpu1_pct = mock_wf.call_args[0][1]
    assert abs(gpu1_pct - 73.75) < 0.1


def test_daemon_tick_manual_mode_independent():
    """Setting one fan to manual doesn't affect the other."""
    t1 = poweradjust3.FanTarget(
        id="pa3", name="PA3", source_gpu_id="0000:83:00.0",
        output_type="hid", min_pct=47.0,
    )
    t2 = poweradjust3.FanTarget(
        id="gpu1", name="1080Ti", source_gpu_id="0000:05:00.0",
        output_type="nvidia-smi", min_pct=30.0,
    )
    state = poweradjust3.DaemonState([t1, t2])
    state.fd = 3
    state.gpus = {
        "0000:83:00.0": poweradjust3.GpuInfo(id="0000:83:00.0", name="Tesla P40", sources=["hwmon"]),
        "0000:05:00.0": poweradjust3.GpuInfo(id="0000:05:00.0", name="GTX 1080 Ti", sources=["nvidia-smi"]),
    }

    # Set t1 to manual
    t1.mode = "manual"
    t1.manual_pct = 55.0
    state.states["pa3"].mode = "manual"
    state.states["pa3"].manual_pct = 55.0

    with patch("poweradjust3.read_gpu_temp", return_value=60.0), \
         patch("poweradjust3.read_gpu_utilization", return_value=50.0), \
         patch("poweradjust3.write_speed") as mock_ws, \
         patch("poweradjust3.write_gpu_fan") as mock_wf:
        poweradjust3._daemon_tick(state, t1)
        poweradjust3._daemon_tick(state, t2)

    # t1 uses manual pct
    assert mock_ws.call_args[0][1] == 55.0
    # t2 still in auto mode, uses curve
    assert mock_wf.call_args[0][1] != 55.0
