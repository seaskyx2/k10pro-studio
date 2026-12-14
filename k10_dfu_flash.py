#!/usr/bin/env python3
"""
Quansheng UV-K10 Pro DFU flasher (strictly aligned with f0c/uv-k10-pro-flasher).
Writes application internal flash (0x08002000..0x0801FFFF) only; never touches
bootloader (8 KiB) or external flash calibration (0x020000).
"""

import argparse
import os
import struct
import sys
import time
import zlib

import serial
import serial.tools.list_ports

KEY16 = bytes.fromhex("166c14e62e910d402135d5401303e980")

ID_BEACON = 0x02C0
ID_HELLO = 0x02D8
ID_PAGE = 0x02C1
ID_PAGE_ACK = 0x02C2

APP_BASE = 0x08002000
APP_END = 0x08020000
PAGE_SIZE = 256

FWAT_MAGIC = 0x54415746
FWA_MAGIC = 0x31415746
FWA_MAX = 0x4000


def xor16(data: bytes) -> bytes:
    return bytes(b ^ KEY16[i % 16] for i, b in enumerate(data))


def crc16_8408(data: bytes) -> int:
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c >> 1) ^ 0x8408) if (c & 1) else (c >> 1)
    return (~c) & 0xFFFF


def crc32_ieee(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def make_packet_dfu(payload: bytes) -> bytes:
    p = payload + (b"\x00" if len(payload) % 2 != 0 else b"")
    crc = crc16_8408(p)
    wire = xor16(p + struct.pack("<H", crc))
    return b"\xab\xcd" + struct.pack("<H", len(p)) + wire + b"\xdc\xba"


class FrameBuffer:
    def __init__(self, encrypted: bool = True):
        self.buf = bytearray()
        self.encrypted = encrypted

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
            dec = xor16(raw) if self.encrypted else raw
            payload, crc = dec[:n], struct.unpack_from("<H", dec, n)[0]
            inner_ok = len(payload) >= 4 and (4 + struct.unpack_from("<H", payload, 2)[0]) in (n, n - 1)
            if crc != crc16_8408(payload) and not (crc == 0xFFFF and inner_ok):
                del self.buf[:idx + 2]
                continue
            del self.buf[:idx + 8 + n]
            return payload


def parse_fwa_pack(buf: bytes) -> bytes:
    if len(buf) < 32 or len(buf) > FWA_MAX:
        raise ValueError(f"FWA1 size invalid ({len(buf)} B)")
    magic, ver, hdr_sz, pay_sz, pay_crc = struct.unpack_from("<IHHII", buf, 0)
    if magic != FWA_MAGIC:
        raise ValueError("Not a valid FWA1 asset pack")
    if ver != 1 or hdr_sz != 32:
        raise ValueError(f"Unsupported FWA1 header version ({ver}/{hdr_sz})")
    if 32 + pay_sz != len(buf):
        raise ValueError(f"FWA1 length mismatch ({32 + pay_sz} != {len(buf)})")
    if crc32_ieee(buf[32:]) != pay_crc:
        raise ValueError("FWA1 payload CRC32 failed")
    return buf


def load_k10_image(fw_path: str) -> tuple:
    with open(fw_path, "rb") as f:
        raw = f.read()
    if len(raw) < 256:
        raise ValueError("Firmware file too small")

    asset_pack = None
    if len(raw) > 48 and struct.unpack_from("<I", raw, len(raw) - 16)[0] == FWAT_MAGIC:
        tr_off = len(raw) - 16
        img_sz, pack_sz, tr_crc = struct.unpack_from("<III", raw, tr_off + 4)
        if img_sz + pack_sz + 16 != len(raw):
            raise ValueError("FWAT bundle length field mismatch")
        if crc32_ieee(raw[:tr_off]) != tr_crc:
            raise ValueError("FWAT bundle CRC32 check failed")
        img = raw[:img_sz]
        if len(img) < 256:
            raise ValueError("Stripped FWAT firmware image too small (<256 B)")
        asset_pack = parse_fwa_pack(raw[img_sz:img_sz + pack_sz])
    else:
        img = raw

    if len(img) < 256:
        raise ValueError("Firmware image too small (<256 B)")
    sp, rv = struct.unpack_from("<II", img, 0)
    pages = (len(img) + PAGE_SIZE - 1) // PAGE_SIZE
    rv_addr = rv & ~1
    if (
        (sp & 0xFFF00000) != 0x20000000
        or (sp % 4) != 0
        or (rv & 1) != 1
        or not (APP_BASE <= rv_addr < APP_BASE + len(img))
        or (APP_BASE + pages * PAGE_SIZE > APP_END)
    ):
        raise ValueError(f"Address or size out of range (SP=0x{sp:08X}, RV=0x{rv:08X}, {len(img)} B)")

    if asset_pack is not None:
        out_assets = os.path.join(os.path.dirname(os.path.abspath(fw_path)), "extracted_assets.fwa1.bin")
        fd = os.open(out_assets, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(asset_pack)
            f.flush()
            os.fsync(f.fileno())
        print(f"FWAT bundle detected: stripped {len(asset_pack)} B asset pack -> {out_assets}", flush=True)

    print(f"Image validated: {len(img)} B ({pages} pages), SP=0x{sp:08X}, RV=0x{rv:08X}", flush=True)
    return img, pages, asset_pack


def next_packet(ser: serial.Serial, fb: FrameBuffer, deadline: float):
    while time.monotonic() < deadline:
        p = fb.fetch()
        if p is not None:
            return p
        chunk = ser.read(256)
        if chunk:
            fb.push(chunk)
        else:
            time.sleep(0.005)
    return None


def main():
    parser = argparse.ArgumentParser(description="Quansheng UV-K10 Pro DFU Flasher")
    parser.add_argument("firmware", help="Path to firmware .bin file")
    parser.add_argument("--port", default=None, help="Serial port (auto-detect if omitted)")
    args = parser.parse_args()

    img, pages, asset_pack = load_k10_image(args.firmware)
    port = args.port or os.environ.get("K10_PORT")
    if not port:
        for p in serial.tools.list_ports.comports():
            desc = f"{p.manufacturer or ''} {p.product or ''} {p.description or ''}".upper()
            if (p.vid == 0x36B7 and p.pid == 0xFFFF) or "QUANSHENG" in desc or "PUYA" in desc:
                port = p.device
                break
        port = port or "/dev/ttyACM0"
    if not os.path.exists(port):
        raise FileNotFoundError(f"Serial port not found: {port}")

    ser = serial.Serial(
        port=port,
        baudrate=38400,
        bytesize=serial.EIGHTBITS,
        parity=serial.PARITY_NONE,
        stopbits=serial.STOPBITS_ONE,
        timeout=0.05,
        write_timeout=2.0,
        exclusive=True,
    )
    fb = FrameBuffer(encrypted=True)

    try:
        ser.reset_input_buffer()
        print("Waiting for K10 Bootloader beacon (0x02C0)...", flush=True)
        good = 0
        last_ts = 0.0
        uid_hex = ""
        bl_ver = ""
        deadline = time.monotonic() + 25.0
        while good < 5:
            p = next_packet(ser, fb, deadline)
            if p is None:
                raise TimeoutError("No bootloader beacon within 25s (is radio in DFU mode?)")
            if len(p) < 36 or struct.unpack_from("<H", p, 0)[0] != ID_BEACON:
                continue
            now = time.monotonic()
            if last_ts == 0.0:
                good = 1
                last_ts = now
            else:
                dt = now - last_ts
                if dt < 0.015:
                    continue
                last_ts = now
                good = (good + 1) if dt <= 1.5 else 1
            uid_hex = p[4:20].hex()
            bl_ver = p[20:36].split(b"\x00")[0].decode("latin1", "replace").strip()

        print(f"Bootloader detected: BL={bl_ver}, UID={uid_hex}", flush=True)
        if not bl_ver.startswith("8.01"):
            raise RuntimeError(f"Unsupported bootloader version '{bl_ver}' (expected 8.01.x)")

        hello = struct.pack("<HH", ID_HELLO, 4) + bl_ver[:4].encode("ascii").ljust(4, b"\x00")
        h_frame = make_packet_dfu(hello)
        sent = 0
        hs_deadline = time.monotonic() + 8.0
        while sent < 3:
            p = next_packet(ser, fb, hs_deadline)
            if p is None:
                raise TimeoutError("DFU handshake timed out")
            if len(p) >= 4 and struct.unpack_from("<H", p, 0)[0] == ID_BEACON:
                ser.write(h_frame)
                ser.flush()
                sent += 1
        print("Handshake OK, flashing internal flash...", flush=True)

        x4 = int(time.time() * 100) & 0xFFFFFFFF
        t0 = time.monotonic()
        for page in range(pages):
            chunk = img[page * PAGE_SIZE:(page + 1) * PAGE_SIZE].ljust(PAGE_SIZE, b"\x00")
            msg = struct.pack("<HHIHHI", ID_PAGE, 268, x4, page, pages, 0) + chunk
            pkt = make_packet_dfu(msg)

            ok = False
            for attempt in range(1, 6):
                ser.write(pkt)
                ser.flush()
                ack_dl = time.monotonic() + 2.0
                while time.monotonic() < ack_dl:
                    p = next_packet(ser, fb, ack_dl)
                    if p is None:
                        break
                    if (
                        len(p) >= 12
                        and struct.unpack_from("<H", p, 0)[0] == ID_PAGE_ACK
                        and struct.unpack_from("<I", p, 4)[0] == x4
                        and struct.unpack_from("<H", p, 8)[0] == page
                    ):
                        status = struct.unpack_from("<H", p, 10)[0]
                        if status != 0:
                            raise RuntimeError(
                                f"Page {page} bootloader rejected write with status={status} (x4=0x{x4:08X})"
                            )
                        ok = True
                        break
                if ok:
                    break
                print(f"Page {page}: retry {attempt}/5...", flush=True)

            if not ok:
                raise RuntimeError(
                    f"Page {page} write failed after 5 attempts (x4=0x{x4:08X}, page={page})"
                )

            if (page + 1) % 50 == 0 or page == pages - 1:
                pct = ((page + 1) / pages) * 100.0
                print(f"Progress: {page + 1}/{pages} pages ({pct:.1f}%)", flush=True)

        dt = time.monotonic() - t0
        print(
            f"FLASH_SUCCESS: pages={pages}, bytes={len(img)}, elapsed={dt:.2f}s, "
            f"bl={bl_ver}, fwat_assets={asset_pack is not None}",
            flush=True,
        )
    finally:
        try:
            ser.close()
        except Exception:
            pass


if __name__ == "__main__":
    main()
