#!/usr/bin/env python3
"""Parse USBPcap .pcapng files to extract HID data from Aquacomputer Poweradjust 3.

USBPcap format:
- Standard pcapng container (SHB, IDB, EPB blocks)
- Each packet has a 28-byte USBPcap pseudoheader before the USB data
- Pseudoheader:
    offset 0:  u32  timestamp (100ns units since boot)
    offset 4:  u32  transfer_type (0=ISO, 1=BULK, 2=INT, 3=CTRL)
    offset 8:  u32  nbytes (total data length)
    offset 12: u32  function (URB function code)
    offset 16: u16  reserved
    offset 18: u8   endpoint
    offset 19: u8   device_address
    offset 20: u8   bus_number
    offset 21: u8   setup_packet (1 if setup follows)
    offset 22: u16  reserved
    offset 24: u32  reserved
"""
import struct
import sys
import os
from pathlib import Path

# USBPcap pseudoheader
USBPCAP_HDR_SIZE = 28

# URB function codes
URB_CTRL_SETUP = 0x00
URB_CTRL_DATA = 0x01
URB_CTRL_STATUS = 0x02
URB_BULK = 0x03
URB_INT = 0x04
URB_ISO = 0x05

# Transfer types
TRANSFER_NAMES = {0: "ISO", 1: "BULK", 2: "INT", 3: "CTRL"}

# HID request types
HID_SET_REPORT = 0x09
HID_GET_REPORT = 0x0A


def parse_pcapng(filepath):
    """Parse a pcapng file and yield (timestamp, usbpcap_header, data) tuples."""
    with open(filepath, "rb") as f:
        data = f.read()

    offset = 0
    packets = []

    while offset < len(data):
        if offset + 8 > len(data):
            break
        block_type = struct.unpack_from("<I", data, offset)[0]
        block_total_len = struct.unpack_from("<I", data, offset + 4)[0]

        if block_total_len < 12 or offset + block_total_len > len(data):
            break

        # Enhanced Packet Block (type 3)
        if block_type == 3:
            if offset + 20 > len(data):
                break
            interface_id = struct.unpack_from("<I", data, offset + 8)[0]
            ts_high = struct.unpack_from("<I", data, offset + 12)[0]
            ts_low = struct.unpack_from("<I", data, offset + 16)[0]
            orig_len = struct.unpack_from("<I", data, offset + 20)[0]
            cap_len = struct.unpack_from("<I", data, offset + 24)[0]
            pkt_data = data[offset + 28: offset + 28 + cap_len]

            if len(pkt_data) >= USBPCAP_HDR_SIZE:
                ts_100ns = struct.unpack_from("<I", pkt_data, 0)[0]
                xfer_type = struct.unpack_from("<I", pkt_data, 4)[0]
                nbytes = struct.unpack_from("<I", pkt_data, 8)[0]
                function = struct.unpack_from("<I", pkt_data, 12)[0]
                endpoint = pkt_data[18]
                dev_addr = pkt_data[19]
                bus_num = pkt_data[20]
                has_setup = pkt_data[21]

                usb_data_start = USBPCAP_HDR_SIZE
                if has_setup:
                    # Setup packet is 8 bytes
                    setup = pkt_data[usb_data_start: usb_data_start + 8]
                    usb_data_start += 8

                usb_data = pkt_data[usb_data_start:]

                packets.append({
                    "ts": ts_100ns,
                    "xfer_type": xfer_type,
                    "function": function,
                    "endpoint": endpoint,
                    "dev_addr": dev_addr,
                    "bus_num": bus_num,
                    "has_setup": has_setup,
                    "setup": pkt_data[USBPCAP_HDR_SIZE:USBPCAP_HDR_SIZE+8] if has_setup else None,
                    "data": usb_data,
                })

        offset += block_total_len

    return packets


def describe_packet(pkt):
    """Return a human-readable description of a USBPcap packet."""
    xfer = TRANSFER_NAMES.get(pkt["xfer_type"], f"unknown({pkt['xfer_type']})")
    ep = pkt["endpoint"]
    addr = pkt["dev_addr"]
    bus = pkt["bus_num"]
    func = pkt["function"]
    direction = "IN" if (ep & 0x80) else "OUT"
    ep_num = ep & 0x0F

    desc = f"bus={bus} addr={addr} ep{ep_num}{direction} xfer={xfer} func={func}"

    if pkt["has_setup"] and pkt["setup"]:
        s = pkt["setup"]
        bmRequestType = s[0]
        bRequest = s[1]
        wValue = struct.unpack_from("<H", s, 2)[0]
        wIndex = struct.unpack_from("<H", s, 4)[0]
        wLength = struct.unpack_from("<H", s, 6)[0]
        desc += f" setup=[rt=0x{bmRequestType:02X} req=0x{bRequest:02X} val=0x{wValue:04X} idx=0x{wIndex:04X} len={wLength}]"

    if pkt["data"]:
        hex_data = pkt["data"].hex()
        if len(hex_data) > 120:
            hex_data = hex_data[:120] + "..."
        desc += f" data({len(pkt['data'])})={hex_data}"

    return desc


def main():
    if len(sys.argv) < 2:
        print(f"Usage: {sys.argv[0]} <pcapng_file> [pcapng_file ...]")
        print(f"  Filters to device on bus 3, address 4 (Poweradjust 3)")
        sys.exit(1)

    for filepath in sys.argv[1:]:
        print(f"\n{'='*80}")
        print(f"FILE: {filepath}")
        print(f"{'='*80}")

        if not os.path.exists(filepath):
            print(f"  ERROR: file not found")
            continue

        packets = parse_pcapng(filepath)
        print(f"  Total packets: {len(packets)}")

        # Filter for our device (bus 3, addr 4)
        our_packets = [p for p in packets if p["bus_num"] == 3 and p["dev_addr"] == 4]
        print(f"  Packets from device (bus=3, addr=4): {len(our_packets)}")

        if not our_packets:
            # Try to find which bus/addr has the most traffic
            from collections import Counter
            addrs = Counter((p["bus_num"], p["dev_addr"]) for p in packets)
            print(f"  Device addresses found: {addrs.most_common(10)}")
            continue

        print(f"\n  --- All packets from device ---")
        for i, pkt in enumerate(our_packets):
            print(f"  [{i:3d}] {describe_packet(pkt)}")


if __name__ == "__main__":
    main()
