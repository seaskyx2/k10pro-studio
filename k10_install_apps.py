#!/usr/bin/env python3
"""
Install F4HWN K10 Pro overlay apps (.app, FAP1 format) to external flash.
Aligned with f0c/uv-k10-pro-flasher/index.html.
"""

import argparse
import os
import struct
import time
import zlib

import serial
import serial.tools.list_ports

KEY16 = bytes.fromhex("166c14e62e910d402135d5401303e980")

ID_K5_HELLO = 0x0514
ID_K5_HREP = 0x0515

ID_AP_INFO = 0x0730
ID_AP_IREP = 0x0731
ID_AP_ERASE = 0x0732
ID_AP_EREP = 0x0733
ID_AP_WRITE = 0x0734
ID_AP_WREP = 0x0735
ID_AP_VALID = 0x0736
ID_AP_VREP = 0x0737

APP_MAGIC = 0x31504146  # 'FAP1'
APP_ASSET_OFFSET = 0x0100
APP_ASSET_MAX = 0x0F00
APP_CODE_OFFSET = 0x1000
APP_OVERLAY_MAX = 0x1000
CHUNK_SIZE = 128


def xor16(data: bytes) -> bytes:
    return bytes(b ^ KEY16[i % 16] for i, b in enumerate(data))


def crc16_xmodem(data: bytes) -> int:
    c = 0
    for b in data:
        c ^= (b << 8)
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if (c & 0x8000) else ((c << 1) & 0xFFFF)
    return c


def crc32_ieee(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def make_packet_k5(payload: bytes) -> bytes:
    p = payload + (b"\x00" if len(payload) % 2 != 0 else b"")
    wire = xor16(p + struct.pack("<H", crc16_xmodem(p)))
    return b"\xab\xcd" + struct.pack("<H", len(p)) + wire + b"\xdc\xba"


class FrameBuffer:
    def __init__(self):
        self.buf = bytearray()

    def push(self, chunk: bytes):
        if chunk:
            self.buf.extend(chunk)

    def fetch(self):
        while True:
            idx = self.buf.find(b"\xab\xcd")
            if idx < 0:
                if len(self.buf) > 1:
                    self.buf = self.buf[-1:]
                return None
            if len(self.buf) < idx + 4:
                return None
            n = struct.unpack_from("<H", self.buf, idx + 2)[0]
            if n == 0 or n > 1024:
                del self.buf[:idx + 2]
                continue
            if len(self.buf) < idx + 8 + n:
                return None
            if self.buf[idx + 6 + n] != 0xDC or self.buf[idx + 7 + n] != 0xBA:
                del self.buf[:idx + 2]
                continue
            raw = bytes(self.buf[idx + 4:idx + 6 + n])
            dec = xor16(raw)
            payload, crc = dec[:n], struct.unpack_from("<H", dec, n)[0]
            inner_ok = len(payload) >= 4 and (4 + struct.unpack_from("<H", payload, 2)[0]) in (n, n - 1)
            if crc != crc16_xmodem(payload) and not (crc == 0xFFFF and inner_ok):
                del self.buf[:idx + 2]
                continue
            del self.buf[:idx + 8 + n]
            return payload


def parse_app_file(path: str) -> dict:
    buf = open(path, "rb").read()
    if len(buf) < 64:
        raise ValueError(f"{path}: file smaller than 64 B")
    magic, hdr_ver = struct.unpack_from("<IH", buf, 0)
    if magic != APP_MAGIC:
        raise ValueError(f"{path}: magic is not FAP1")
    if hdr_ver != 1:
        raise ValueError(f"{path}: unsupported header version {hdr_ver}")
    code_size, code_crc = struct.unpack_from("<II", buf, 8)
    name = buf[20:36].split(b"\x00")[0].decode("latin1", "replace").strip()
    version = buf[36:52].split(b"\x00")[0].decode("latin1", "replace").strip()
    asset_size, asset_crc = struct.unpack_from("<HH", buf, 60)

    if code_size == 0 or code_size > APP_OVERLAY_MAX:
        raise ValueError(f"{path}: code size out of range ({code_size})")
    if asset_size > APP_ASSET_MAX:
        raise ValueError(f"{path}: asset size out of range ({asset_size})")
    if 64 + code_size + asset_size != len(buf):
        raise ValueError(f"{path}: length mismatch")

    header = buf[:64]
    code = buf[64:64 + code_size]
    assets = buf[64 + code_size:64 + code_size + asset_size]
    if crc32_ieee(code) != code_crc:
        raise ValueError(f"{path}: code CRC32 mismatch")
    if asset_size > 0 and (crc32_ieee(assets) & 0xFFFF) != asset_crc:
        raise ValueError(f"{path}: asset CRC16 mismatch")

    return {
        "path": path,
        "name": name or os.path.basename(path),
        "version": version or "1.0",
        "header": header,
        "code": code,
        "assets": assets,
    }


def send_and_wait(ser: serial.Serial, fb: FrameBuffer, payload: bytes, want_id: int, timeout: float = 4.0) -> bytes:
    ser.write(make_packet_k5(payload))
    ser.flush()
    dl = time.monotonic() + timeout
    while time.monotonic() < dl:
        p = fb.fetch()
        if p is not None:
            if len(p) >= 4 and struct.unpack_from("<H", p, 0)[0] == want_id:
                return p[4:]
            continue
        chunk = ser.read(256)
        if chunk:
            fb.push(chunk)
        else:
            time.sleep(0.005)
    raise TimeoutError(f"Timed out waiting for reply 0x{want_id:04X}")


def _find_port(explicit_port: str | None) -> str:
    if explicit_port:
        if os.path.exists(explicit_port):
            return explicit_port
        raise FileNotFoundError(f"Serial port not found: {explicit_port}")
    env_port = os.environ.get("K10_PORT")
    if env_port and os.path.exists(env_port):
        return env_port
    for p in serial.tools.list_ports.comports():
        desc = f"{p.manufacturer or ''} {p.product or ''} {p.description or ''}".upper()
        if (p.vid == 0x36B7 and p.pid == 0xFFFF) or "QUANSHENG" in desc or "PUYA" in desc:
            if os.path.exists(p.device):
                return p.device
    if os.path.exists("/dev/ttyACM0"):
        return "/dev/ttyACM0"
    raise FileNotFoundError("No K10 Pro serial port found")


def main():
    parser = argparse.ArgumentParser(description="Install F4HWN K10 Pro .app files")
    parser.add_argument("apps", nargs="+", help="Paths to .app files")
    parser.add_argument("--port", default=None)
    parser.add_argument("--max-slots", type=int, default=32, help="Slot scan range (default 32, max 64)")
    parser.add_argument("--force", action="store_true", help="Proceed even if firmware banner check differs")
    args = parser.parse_args()

    max_slots = max(1, min(64, args.max_slots))
    parsed_apps = [parse_app_file(p) for p in args.apps]
    port = _find_port(args.port)
    ser = serial.Serial(port, 38400, timeout=0.05, write_timeout=2.0, exclusive=True)
    ser.dtr = True
    ser.rts = True
    fb = FrameBuffer()

    try:
        ser.reset_input_buffer()
        ts = int(time.time()) & 0xFFFFFFFF
        hrep = send_and_wait(ser, fb, struct.pack("<HHI", ID_K5_HELLO, 4, ts), ID_K5_HREP, 3.0)
        fw_ver = hrep[:16].split(b"\x00")[0].decode("latin1", "replace").strip()
        print(f"Connected firmware: {fw_ver}", flush=True)
        if "F4HWN" not in fw_ver.upper() and not args.force:
            raise RuntimeError(f"Unexpected firmware '{fw_ver}' (expected F4HWN; pass --force to override)")

        slots = [None] * max_slots
        for s in range(max_slots):
            r = send_and_wait(ser, fb, struct.pack("<HHBB", ID_AP_INFO, 2, s, 0), ID_AP_IREP, 2.0)
            if len(r) < 2 or r[0] != s:
                raise RuntimeError(f"Invalid ID_AP_IREP for slot {s}: len={len(r)} head={r[:4].hex()}")
            if r[1] == 0:
                if len(r) < 66:
                    raise RuntimeError(f"Truncated slot {s} header: len={len(r)}")
                hdr = r[2:66]
                name = hdr[20:36].split(b"\x00")[0].decode("latin1", "replace").strip()
                ver = hdr[36:52].split(b"\x00")[0].decode("latin1", "replace").strip()
                slots[s] = {"slot": s, "name": name, "version": ver}
            elif r[1] == 2:
                slots[s] = {"slot": s, "empty": True}
            else:
                raise RuntimeError(f"Unexpected slot {s} query status={r[1]} (refusing to guess empty)")

        occupied = [(x["slot"], x["name"], x["version"]) for x in slots if x and not x.get("empty")]
        print(f"Existing slots 0..{max_slots - 1} ({len(occupied)} installed):", occupied, flush=True)

        for app in parsed_apps:
            target = next((x["slot"] for x in slots if x and not x.get("empty") and x["name"] == app["name"]), None)
            is_update = target is not None
            if target is None:
                target = next((x["slot"] for x in slots if x and x.get("empty")), None)
            if target is None:
                raise RuntimeError(f"No free slot in 0..{max_slots - 1}")

            mode_str = "update" if is_update else "install"
            print(f"[Slot {target}] {mode_str} {app['name']} {app['version']} ({len(app['code'])}B code, {len(app['assets'])}B assets)...", flush=True)

            er = send_and_wait(
                ser, fb,
                struct.pack("<HHBBI", ID_AP_ERASE, 6, target, 0 if is_update else 1, ts),
                ID_AP_EREP, 5.0
            )
            if len(er) < 2 or er[0] != target or er[1] != 0:
                raise RuntimeError(f"Slot {target} erase failed: reply={er[:4].hex()}")

            def write_block(base_off: int, data: bytes):
                for off in range(0, len(data), CHUNK_SIZE):
                    chunk = data[off:off + CHUNK_SIZE]
                    pkt = struct.pack("<HHBBIHI", ID_AP_WRITE, 12 + len(chunk), target, 0, base_off + off, len(chunk), ts) + chunk
                    wr = send_and_wait(ser, fb, pkt, ID_AP_WREP, 4.0)
                    if len(wr) < 2 or wr[0] != target or wr[1] != 0:
                        raise RuntimeError(f"Slot {target} write at 0x{base_off+off:X} failed: reply={wr[:4].hex()}")

            write_block(APP_CODE_OFFSET, app["code"])
            if app["assets"]:
                write_block(APP_ASSET_OFFSET, app["assets"])
            write_block(0, app["header"])

            vr = send_and_wait(ser, fb, struct.pack("<HHBB", ID_AP_VALID, 2, target, 0), ID_AP_VREP, 4.0)
            if len(vr) < 2 or vr[0] != target or vr[1] != 0:
                raise RuntimeError(f"Slot {target} validate failed: reply={vr[:4].hex()}")

            slots[target] = {"slot": target, "name": app["name"], "version": app["version"]}
            print(f"[Slot {target}] {app['name']} {app['version']} OK", flush=True)

        print("ALL_APPS_INSTALLED_OK", flush=True)
    finally:
        ser.close()


if __name__ == "__main__":
    main()
