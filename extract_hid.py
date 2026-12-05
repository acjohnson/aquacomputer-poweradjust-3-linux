#!/usr/bin/env python3
"""Extract HID SET_REPORT/GET_REPORT payloads from USBPcap .pcapng files via tshark PDML."""

import subprocess
import sys
import tempfile
import os
import xml.etree.ElementTree as ET


def run_tshark_pdml(pcapng_path: str) -> str:
    """Run tshark and return PDML XML output."""
    result = subprocess.run(
        ["tshark", "-r", pcapng_path, "-T", "pdml"],
        capture_output=True, text=True, timeout=120,
    )
    return result.stdout


def parse_pdml(xml_text: str):
    """Parse PDML XML and yield (frame_num, fields_dict) for each packet."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".xml", delete=False) as f:
        f.write(xml_text)
        tmp_path = f.name
    try:
        tree = ET.parse(tmp_path)
    finally:
        os.unlink(tmp_path)

    root = tree.getroot()
    for pkt in root.findall("packet"):
        num = pkt.get("num", "?")
        info = {}
        for proto in pkt.findall("proto"):
            for field in proto.iter("field"):
                name = field.get("name", "")
                value = field.get("value", "")
                show = field.get("show", "")
                if name:
                    info[name] = {"value": value, "show": show}
        yield num, info


def extract_hid_packets(xml_text: str, bus: int = 3, addr: int = 3):
    """Extract HID GET_REPORT/SET_REPORT packets for the target device."""
    results = []
    for num, fields in parse_pdml(xml_text):
        bus_id = fields.get("usb.bus_id", {}).get("value", "")
        dev_addr = fields.get("usb.device_address", {}).get("value", "")
        if not bus_id or not dev_addr:
            continue
        try:
            # Values are 2-byte little-endian hex (e.g. "0300" = 3)
            b = int.from_bytes(bytes.fromhex(bus_id), "little")
            a = int.from_bytes(bytes.fromhex(dev_addr), "little")
        except ValueError:
            continue
        if b != bus or a != addr:
            continue

        b_request = fields.get("usbhid.setup.bRequest", {}).get("value", "")
        if not b_request:
            continue

        req_type = int(b_request, 16)
        if req_type == 0x01:
            req_name = "GET_REPORT"
        elif req_type == 0x09:
            req_name = "SET_REPORT"
        else:
            continue

        w_value = fields.get("usbhid.setup.wValue", {}).get("value", "")
        # wValue value attr: first byte = ReportID, second byte = ReportType
        # e.g. "0403" → ReportID=4, ReportType=3 (Feature)
        if len(w_value) >= 4:
            report_id = int(w_value[0:2], 16)
            report_type = int(w_value[2:4], 16)
        else:
            report_id = 0
            report_type = 0

        w_length = fields.get("usb.setup.wLength", {}).get("value", "")
        length = int.from_bytes(bytes.fromhex(w_length), "little") if w_length else 0

        data_frag = fields.get("usb.data_fragment", {}).get("value", "")
        data_bytes = bytes.fromhex(data_frag) if data_frag else b""

        ep = fields.get("usb.endpoint_address", {}).get("value", "")

        results.append({
            "frame": num,
            "request": req_name,
            "report_id": report_id,
            "report_type": report_type,
            "w_length": length,
            "data": data_bytes,
            "endpoint": ep,
        })
    return results


def main():
    if len(sys.argv) < 2:
        files = [
            "/tmp/pa3_40pct.pcapng",
            "/tmp/pa3_80pct.pcapng",
            "/tmp/wireshark-usbpcap3-100-to-20-percent.pcapng",
            "/tmp/wireshark-usbpcap3-100-to-50-percent.pcapng",
            "/tmp/wireshark-usbpcap3-20-to-100-percent.pcapng",
            "/tmp/wireshark-usbpcap3-50-to-100-percent.pcapng",
        ]
    else:
        files = sys.argv[1:]

    all_set_reports = {}

    for f in files:
        if not os.path.exists(f):
            print(f"SKIP (not found): {f}")
            continue
        print(f"\n{'='*70}")
        print(f"FILE: {os.path.basename(f)}")
        print(f"{'='*70}")

        print("  Running tshark...", end=" ", flush=True)
        xml_text = run_tshark_pdml(f)
        print(f"({len(xml_text)} bytes PDML)")

        packets = extract_hid_packets(xml_text)
        print(f"  Found {len(packets)} HID packets (bus=3, addr=3)")

        set_reports = [p for p in packets if p["request"] == "SET_REPORT"]
        get_reports = [p for p in packets if p["request"] == "GET_REPORT"]
        print(f"  SET_REPORT: {len(set_reports)}, GET_REPORT: {len(get_reports)}")

        if set_reports:
            print(f"\n  --- SET_REPORT payloads ---")
            for i, p in enumerate(set_reports):
                print(f"  [{i}] frame={p['frame']} report_id={p['report_id']} "
                      f"len={p['w_length']} data_len={len(p['data'])}")
                print(f"      {p['data'].hex()}")
            all_set_reports[os.path.basename(f)] = set_reports

        if get_reports:
            report_ids = set(p["report_id"] for p in get_reports)
            print(f"\n  --- GET_REPORT summary ---")
            print(f"  Report IDs used: {sorted(report_ids)}")
            for p in get_reports[:2]:
                if p["data"]:
                    print(f"  [frame {p['frame']}] report_id={p['report_id']} "
                          f"len={p['w_length']} data={p['data'].hex()}")

    # Diff SET_REPORT payloads across files
    if len(all_set_reports) >= 2:
        print(f"\n{'='*70}")
        print("DIFF ANALYSIS: SET_REPORT payloads across captures")
        print(f"{'='*70}")

        all_payloads = {}
        for fname, reports in all_set_reports.items():
            for i, p in enumerate(reports):
                key = p["data"].hex()
                if key not in all_payloads:
                    all_payloads[key] = []
                all_payloads[key].append(f"{fname}[{i}]")

        print(f"\n  {len(all_payloads)} unique SET_REPORT payloads found:")
        for i, (hex_data, sources) in enumerate(all_payloads.items()):
            data = bytes.fromhex(hex_data)
            print(f"\n  Payload {i}: {len(data)} bytes")
            print(f"  {hex_data}")
            print(f"  Found in: {', '.join(sources)}")

        if len(all_payloads) > 1:
            print(f"\n  --- Byte-level diff ---")
            payloads = list(all_payloads.keys())
            ref = bytes.fromhex(payloads[0])
            for other_hex in payloads[1:]:
                other = bytes.fromhex(other_hex)
                if len(ref) != len(other):
                    print(f"  Length differs: {len(ref)} vs {len(other)}")
                    continue
                diffs = []
                for j in range(len(ref)):
                    if ref[j] != other[j]:
                        diffs.append((j, ref[j], other[j]))
                if diffs:
                    print(f"\n  Ref vs {other_hex[:32]}...:")
                    for j, r, o in diffs:
                        print(f"    offset 0x{j:02X}: {r:02X} -> {o:02X}")
                else:
                    print(f"\n  {other_hex[:32]}... is identical to ref")


if __name__ == "__main__":
    main()
