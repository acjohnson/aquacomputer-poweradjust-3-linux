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
"""

import argparse
import fcntl
import os
import select
import struct
import sys
import time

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

# Config read offsets (50-byte report, byte 0 = report ID)
CFG_FAN_MODE_OFFSET = 0x08
CFG_FAN_SPEED_OFFSET = 0x09    # u16 BE: 0..10000

# Status report offsets (50-byte input report)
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


def write_speed(fd: int, percent: float) -> None:
    """
    Set fan speed by writing a ReportID 4 payload (46 bytes) followed by
    a ReportID 1 commit (6 bytes). Speed is 0-255 (255 = 100%).
    """
    if not 0 <= percent <= 100:
        raise ValueError(f"Speed must be 0-100, got {percent}")

    raw_speed = int(round(percent / 100.0 * 255))
    raw_speed = max(0, min(255, raw_speed))

    # Build 46-byte ReportID 4 payload: [0x04, 0x01, speed, zeros...]
    report = bytearray(CONFIG_WRITE_LENGTH)
    report[0] = REPORT_ID_CONFIG_WRITE  # 0x04
    report[1] = 0x01                     # flag (observed in all captures)
    report[2] = raw_speed                # speed 0-255

    os.write(fd, bytes(report))

    # Commit: ReportID 1, 6 bytes
    commit = bytes([0x01, 0x02, 0x00, 0x00, 0x00, 0x00])
    os.write(fd, commit)


def read_status(fd: int, timeout: float = 2.0) -> bytes:
    """
    Read the status report (ID 0x01) from the interrupt endpoint.
    The device may not push reports when idle — this will timeout if no
    data arrives.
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
    try:
        st = read_status(fd)
    except TimeoutError:
        print("  (No status data — device not pushing input reports)")
        print("  Use --read-config to see current settings instead.")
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
    mode = config[CFG_FAN_MODE_OFFSET]
    mode_names = {0: "Manual", 1: "PID", 2: "Curve", 3: "Follow 1", 4: "Follow 2",
                  5: "Follow 3", 6: "Follow 4", 7: "Follow 5", 8: "Follow 6",
                  9: "Follow 7", 10: "Follow 8"}
    raw_speed = (config[CFG_FAN_SPEED_OFFSET] << 8) | config[CFG_FAN_SPEED_OFFSET + 1]
    print(f"  Mode:  0x{mode:02X} ({mode_names.get(mode, 'Unknown')})")
    print(f"  Speed: {raw_speed} ({raw_speed / 100:.1f}%)")
    print(f"  Raw:   {config.hex()}")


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

    args = parser.parse_args()

    if not args.set_speed and not args.status and not args.read_config and not args.monitor:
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
    finally:
        os.close(fd)


if __name__ == '__main__':
    main()
