#!/usr/bin/env python3
"""
Strict read-only backup tool for Quansheng UV-K10 Pro over USB-C serial.
Only sends CONN_REQ (700) and READ_REQ (707). No write/reboot/factory cmds.
"""

import argparse
import hashlib
import json
import os
import struct
import sys
import time
from datetime import datetime

import serial
import serial.tools.list_ports

PORT_CANDIDATES = [
    "/dev/ttyACM0",
    "/dev/ttyACM1",
]
BAUDRATE = 38400
KEY16 = bytes.fromhex("166c14e62e910d402135d5401303e980")

CONN_REQ, CONN_RSP = 700, 701
READ_REQ, READ_RSP = 707, 708

CPS_SIZE = 0xD7000
NUM_CHANNELS = 999
CH_BASE = 0x00000
FLAG_BASE = 0x11000
SETTINGS_BLOCKS = [
    (0x13000, 296),   # GEN_BASE
    (0x14000, 112),   # GEN2_BASE
    (0x10000, 896),   # VFO_BASE
    (0x12000, 2832),  # FM_BASE
    (0x16000, 4096),  # SCAN_BASE
    (0x1A000, 384),   # DTMF_BASE
    (0x1A800, 384),   # TONE5_BASE
    (0x1E000, 256),   # APRS_BASE
    (0x2E000, 16384), # APRS_MSG_BASE
    (0x45000, 1032),  # BLK_45000
]

CALIB_ADDR = 0x020000
CALIB_SIZE = 0x1000
SI4732_ADDR = 0x0A0000
SI4732_SIZE = 0x6000
DEVINFO_ADDR = 0x1FF000
DEVINFO_SIZE = 0x1000
FLASH_2M_SIZE = 0x200000


class FrameError(Exception):
    pass


def xor16(b: bytes) -> bytes:
    return bytes(x ^ KEY16[i % 16] for i, x in enumerate(b))


def crc16_x25(d: bytes) -> int:
    c = 0xFFFF
    for b in d:
        c ^= b
        for _ in range(8):
            c = (c >> 1) ^ 0x8408 if c & 1 else c >> 1
    return ~c & 0xFFFF


def frame(payload: bytes) -> bytes:
    body = payload + struct.pack("<H", crc16_x25(payload))
    return b"\xab\xcd" + struct.pack("<H", len(payload)) + xor16(body) + b"\xdc\xba"


class FrameBuffer:
    """XOR-16 + CRC-16/X.25 validated stream framer with resync on bad frames."""

    def __init__(self):
        self.buf = bytearray()

    def push(self, chunk: bytes):
        if chunk:
            self.buf.extend(chunk)

    def fetch(self) -> bytes | None:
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
            body = xor16(bytes(self.buf[idx + 4:idx + 6 + n]))
            payload, crc = body[:n], struct.unpack("<H", body[n:n + 2])[0]
            inner_ok = len(payload) >= 4 and (4 + struct.unpack_from("<H", payload, 2)[0]) in (n, n - 1)
            if crc != crc16_x25(payload) and not (crc == 0xFFFF and inner_ok):
                del self.buf[:idx + 2]
                continue
            del self.buf[:idx + 8 + n]
            return payload


def msg_conn_req(magic: int, utc: int) -> bytes:
    return struct.pack("<HHII4B3I", CONN_REQ, 4, magic, utc, 0, 0, 0, 0, 0, 0, 0)


def parse_conn_rsp(p: bytes) -> dict:
    if len(p) < 23:
        raise FrameError(f"short connect response ({len(p)} B)")
    t = struct.unpack_from("<H", p)[0]
    if t != CONN_RSP:
        raise FrameError(f"unexpected connect response type {t}")
    ver = p[4:20].split(b"\0")[0].decode("utf-8", "replace")
    pwd, lock, params_version = p[20], p[21], p[22]
    return {
        "version": ver,
        "password_set": pwd == 1,
        "start_lock": lock == 1,
        "params_version": params_version,
    }


def msg_read_req(addr: int, length: int, magic: int) -> bytes:
    return struct.pack("<HHIHHI", READ_REQ, 12, addr, length, 0, magic)


def parse_read_rsp(p: bytes, addr: int, length: int) -> bytes:
    if len(p) < 12 + length:
        raise FrameError(f"short read response ({len(p)} < {12 + length})")
    t, _, a, n = struct.unpack_from("<HHIH", p)
    if t != READ_RSP or a != addr or n != length:
        raise FrameError(f"unexpected read response type={t} addr=0x{a:X} len={n}!={length}")
    return p[12:12 + length]


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class K10ReadOnlyClient:
    def __init__(self, port: str):
        self.ser = serial.Serial(
            port=port,
            baudrate=BAUDRATE,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.05,
            write_timeout=2.0,
            exclusive=True,
        )
        self.fb = FrameBuffer()
        self.magic = int.from_bytes(os.urandom(4), "little") & 0x7FFFFFFF

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def _xfer(self, payload: bytes, timeout: float = 2.0) -> bytes:
        self.fb.buf.clear()
        self.ser.write(frame(payload))
        self.ser.flush()
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            p = self.fb.fetch()
            if p is not None:
                return p
            chunk = self.ser.read(512)
            if chunk:
                self.fb.push(chunk)
            else:
                time.sleep(0.004)
        raise TimeoutError("no valid response frame from radio")

    def connect(self) -> dict:
        self.ser.reset_input_buffer()
        p = self._xfer(msg_conn_req(self.magic, int(time.time())), timeout=2.0)
        return parse_conn_rsp(p)

    def read_range(self, addr: int, total_len: int, progress_label: str = "") -> bytes:
        out = bytearray()
        a = addr
        end = addr + total_len
        t_start = time.monotonic()
        last_log = t_start
        while a < end:
            k = min(128, end - a)
            chunk = None
            last_err = None
            for attempt in range(3):
                try:
                    self.ser.reset_input_buffer()
                    rsp = self._xfer(msg_read_req(a, k, self.magic), timeout=2.0)
                    chunk = parse_read_rsp(rsp, a, k)
                    if len(chunk) != k:
                        raise FrameError(f"short read {len(chunk)} != {k}")
                    break
                except Exception as exc:
                    last_err = exc
                    time.sleep(0.05)
            if chunk is None:
                raise RuntimeError(f"read failed at 0x{a:06X}: {last_err}")
            out.extend(chunk)
            a += k
            now = time.monotonic()
            if progress_label and now - last_log >= 5.0:
                pct = (len(out) / total_len) * 100.0
                rate = len(out) / max(now - t_start, 1e-6) / 1024.0
                print(f"[{progress_label}] {len(out)}/{total_len} bytes ({pct:.1f}%) @ {rate:.2f} KB/s", flush=True)
                last_log = now
        return bytes(out)


def pick_port(explicit_port: str | None = None) -> str:
    if explicit_port:
        if os.path.exists(explicit_port):
            return explicit_port
        raise FileNotFoundError(f"Specified serial port not found: {explicit_port}")
    env_port = os.environ.get("K10_PORT")
    if env_port and os.path.exists(env_port):
        return env_port
    for p in serial.tools.list_ports.comports():
        desc = f"{p.manufacturer or ''} {p.product or ''} {p.description or ''}".upper()
        if (p.vid == 0x36B7 and p.pid == 0xFFFF) or "QUANSHENG" in desc or "PUYA" in desc:
            if os.path.exists(p.device):
                return p.device
    for p in PORT_CANDIDATES:
        if os.path.exists(p):
            return p
    raise FileNotFoundError(f"No K10 Pro serial device found in {PORT_CANDIDATES}")


def _atomic_write(path: str, data: bytes):
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def parse_channels_summary(img: bytes) -> dict:
    flags = img[FLAG_BASE:FLAG_BASE + NUM_CHANNELS]
    programmed = []
    for ch in range(NUM_CHANNELS):
        if flags[ch] < 7:
            rec = img[ch * 64:(ch + 1) * 64]
            rx_freq_raw = struct.unpack_from("<I", rec, 0)[0]
            freq_diff_raw = struct.unpack_from("<I", rec, 4)[0]
            raw_name = rec[24:40]
            # Strip at first 0x00 or 0xFF
            name_bytes = bytearray()
            for b in raw_name:
                if b in (0x00, 0xFF):
                    break
                name_bytes.append(b)
            try:
                name = name_bytes.decode("utf-8")
            except UnicodeDecodeError:
                name = name_bytes.decode("gbk", "replace")
            programmed.append({
                "channel": ch + 1,
                "flag": int(flags[ch]),
                "rx_freq_raw": rx_freq_raw,
                "rx_freq_mhz_if_10hz": round(rx_freq_raw / 100000.0, 6),
                "rx_freq_mhz_if_1hz": round(rx_freq_raw / 1000000.0, 6),
                "freq_diff_raw": freq_diff_raw,
                "name": name,
            })
    return {
        "programmed_count": len(programmed),
        "first_10_channels": programmed[:10],
    }


def main():
    parser = argparse.ArgumentParser(description="Strict read-only backup tool for Quansheng UV-K10 Pro")
    parser.add_argument("--port", default=None, help="Override serial port")
    parser.add_argument("--out-base", default="./backups", help="Output base directory")
    args = parser.parse_args()

    port = pick_port(args.port)
    base_dir = args.out_base
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = os.path.join(base_dir, f"backup-{ts}")
    os.makedirs(out_dir, mode=0o700, exist_ok=True)

    print(f"Connecting to {port} at {BAUDRATE} baud...", flush=True)
    client = K10ReadOnlyClient(port)
    files_meta = {}

    def save_bin(filename: str, data: bytes) -> str:
        path = os.path.join(out_dir, filename)
        _atomic_write(path, data)
        h = sha256_bytes(data)
        files_meta[filename] = {"bytes": len(data), "sha256": h}
        return h

    try:
        info = client.connect()
        print(f"Handshake OK: {json.dumps(info, ensure_ascii=False)}", flush=True)

        if info["password_set"]:
            print("ERROR: Radio has CPS password set. Aborting.", file=sys.stderr)
            sys.exit(2)
        if info["params_version"] != 0:
            print(f"ERROR: Unsupported params_version={info['params_version']}. Aborting.", file=sys.stderr)
            sys.exit(3)

        # 1. Double-read calibration sector (0x020000, 4 KB)
        t0 = time.monotonic()
        cal1 = client.read_range(CALIB_ADDR, CALIB_SIZE)
        t_cal1 = time.monotonic() - t0
        cal2 = client.read_range(CALIB_ADDR, CALIB_SIZE)
        if cal1 != cal2:
            print("ERROR: Calibration sector double-read mismatch!", file=sys.stderr)
            sys.exit(4)
        if all(b == 0xFF for b in cal1) or all(b == 0x00 for b in cal1):
            print("ERROR: Calibration sector is all 0xFF or 0x00!", file=sys.stderr)
            sys.exit(5)

        cal_sha = save_bin("calibration_0x020000_4k.bin", cal1)
        rate_bps = CALIB_SIZE / max(t_cal1, 1e-6)
        rate_kbps = rate_bps / 1024.0
        print(f"Calibration verified (2x read match): sha256={cal_sha}, speed={rate_kbps:.2f} KB/s", flush=True)

        # 2. Read Si4732 SSB patch (0x0A0000, 24 KB)
        si_data = client.read_range(SI4732_ADDR, SI4732_SIZE, "si4732")
        si_non_ff = sum(1 for b in si_data if b != 0xFF)
        si_sha = save_bin("si4732_ssb_patch_0x0A0000_24k.bin", si_data)
        print(f"Si4732 patch read: {len(si_data)} B, non-0xFF={si_non_ff}, sha256={si_sha}", flush=True)

        # 3. Try read device info (0x1FF000, 4 KB)
        devinfo_readable = False
        devinfo_err = None
        try:
            dev_data = client.read_range(DEVINFO_ADDR, DEVINFO_SIZE)
            devinfo_readable = True
            dev_sha = save_bin("device_info_0x1FF000_4k.bin", dev_data)
            print(f"Device info 0x1FF000 read: {len(dev_data)} B, sha256={dev_sha}", flush=True)
        except Exception as exc:
            devinfo_err = str(exc)
            print(f"Device info 0x1FF000 unreadable (non-fatal): {devinfo_err}", flush=True)

        # 4. Probe 0x200000 (128 B)
        probe_2m = {"readable": False, "all_ff": None, "error": None}
        try:
            p2m = client.read_range(0x200000, 128)
            probe_2m["readable"] = True
            probe_2m["all_ff"] = all(b == 0xFF for b in p2m)
        except Exception as exc:
            probe_2m["error"] = str(exc)
        print(f"Probe 0x200000: {json.dumps(probe_2m)}", flush=True)

        # 5. Full flash or codeplug dump based on measured throughput
        est_2m_sec = FLASH_2M_SIZE / max(rate_bps, 1.0)
        est_cps_sec = CPS_SIZE / max(rate_bps, 1.0)
        print(f"Estimated time: 2MB={est_2m_sec:.1f}s, 880KB={est_cps_sec:.1f}s", flush=True)

        strategy = None
        full_cal_match = None
        if est_2m_sec <= 180.0:
            strategy = "full_2m" if devinfo_readable else "partial_no_devinfo_0x1FF000"
            target_len = FLASH_2M_SIZE if devinfo_readable else DEVINFO_ADDR
            flash_filename = "full_flash_2m.bin" if devinfo_readable else "flash_0x000000_0x1FF000.bin"
            print(f"Reading flash (0x000000..0x{target_len - 1:06X}, {target_len} B)...", flush=True)
            full_data = client.read_range(0x000000, target_len, "full_2m")
            save_bin(flash_filename, full_data)
            full_cal_match = (full_data[CALIB_ADDR:CALIB_ADDR + CALIB_SIZE] == cal1)
            if not full_cal_match:
                print(f"ERROR: Calibration slice in {flash_filename} differs from calibration_0x020000_4k.bin!", file=sys.stderr)
                sys.exit(6)
            cps_img = full_data[:CPS_SIZE]
            save_bin("codeplug_chirp_0xD7000.img", cps_img)
        elif est_cps_sec <= 150.0:
            strategy = "full_cps_0xD7000"
            print(f"Reading full codeplug region (0x000000..0x{CPS_SIZE - 1:06X}, {CPS_SIZE} B)...", flush=True)
            cps_img = client.read_range(0x000000, CPS_SIZE, "cps_880k")
            full_cal_match = (cps_img[CALIB_ADDR:CALIB_ADDR + CALIB_SIZE] == cal1)
            if not full_cal_match:
                print("ERROR: Calibration slice in codeplug differs!", file=sys.stderr)
                sys.exit(6)
            save_bin("codeplug_chirp_0xD7000.img", cps_img)
        else:
            strategy = "sparse_chirp_0xD7000"
            print("Throughput slow; performing sparse CHIRP codeplug read...", flush=True)
            img = bytearray(b"\xff" * CPS_SIZE)
            flags = client.read_range(FLAG_BASE, NUM_CHANNELS)
            img[FLAG_BASE:FLAG_BASE + NUM_CHANNELS] = flags
            active_chs = [ch for ch in range(NUM_CHANNELS) if flags[ch] < 7]
            print(f"Found {len(active_chs)} programmed channels; reading records...", flush=True)
            for ch in active_chs:
                rec = client.read_range(CH_BASE + ch * 64, 64)
                img[ch * 64:(ch + 1) * 64] = rec
            for addr, size in SETTINGS_BLOCKS:
                img[addr:addr + size] = client.read_range(addr, size)
            img[CALIB_ADDR:CALIB_ADDR + CALIB_SIZE] = cal1
            img[SI4732_ADDR:SI4732_ADDR + SI4732_SIZE] = si_data
            cps_img = bytes(img)
            save_bin("codeplug_sparse_0xD7000.img", cps_img)

        ch_summary = parse_channels_summary(cps_img)
        summary = {
            "timestamp": ts,
            "port": port,
            "output_dir": out_dir,
            "handshake": info,
            "measured_rate_kbps": round(rate_kbps, 2),
            "strategy": strategy,
            "restorable_full_codeplug": (strategy != "sparse_chirp_0xD7000"),
            "calibration_double_read_match": True,
            "calibration_full_slice_match": full_cal_match,
            "si4732_non_ff_bytes": si_non_ff,
            "device_info_readable": devinfo_readable,
            "device_info_error": devinfo_err,
            "probe_0x200000": probe_2m,
            "channels": ch_summary,
            "files": files_meta,
        }
        summary_path = os.path.join(out_dir, "summary.json")
        _atomic_write(summary_path, json.dumps(summary, indent=2, ensure_ascii=False).encode("utf-8"))
        print("BACKUP_DONE_DIR=" + out_dir)
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    finally:
        client.close()


if __name__ == "__main__":
    main()
