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
    with patch("poweradjust3.subprocess.run", return_value=mock_result) as mock_run:
        temp = poweradjust3.read_gpu_temp("0")
    assert temp == 60.0
    mock_run.assert_called_once()
    cmd = mock_run.call_args[0][0]
    assert "nvidia-smi" in cmd
    assert "--id=0" in cmd


def test_read_gpu_temp_failure():
    mock_result = MagicMock()
    mock_result.returncode = 1
    mock_result.stderr = "GPU is not available\n"
    with patch("poweradjust3.subprocess.run", return_value=mock_result):
        with pytest.raises(RuntimeError, match="nvidia-smi failed"):
            poweradjust3.read_gpu_temp("0")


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
