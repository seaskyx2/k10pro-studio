#!/usr/bin/env python3
"""
Protocol framing, serial client, atomic persistence, sanitization, and APRS/ADPCM helpers
for K10 Pro Studio v4.0.
"""

import math
import os
import re
import struct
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

# K5 / F4HWN command IDs (crc16_xmodem)
ID_K5_HELLO, ID_K5_HREP = 0x0514, 0x0515
ID_AP_INFO, ID_AP_IREP = 0x0730, 0x0731
ID_LIVE_TUNE, ID_LIVE_TREP = 0x07D0, 0x07D1
ID_AUDIO_CMD, ID_AUDIO_REP = 0x07E0, 0x07E1
ID_AUDIO_DATA = 0x07E6

# K10 protocol command IDs (crc16_8408)
ID_K10_HELLO, ID_K10_HREP = 0x02BC, 0x02BD
ID_K10_READ, ID_K10_RREP = 0x02C3, 0x02C4
ID_K10_RSSI, ID_K10_RSSI_REP = 0x02CF, 0x02D0
ID_K10_BAT, ID_K10_BAT_REP = 0x02D1, 0x02D2

# BLE GATT UUIDs (stock transparent UART service 0xFF12)
BLE_WRITE_UUID = "0000fff2-0000-1000-8000-00805f9b34fb"
BLE_NOTIFY_UUID = "0000fff3-0000-1000-8000-00805f9b34fb"

VALID_MODES = {"FM": 0, "NFM": 0, "AM": 1, "USB": 2, "LSB": 2, "SSB": 2}

KSTEP = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41, 45,
    50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209, 230,
    253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876, 963,
    1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749, 3024, 3327,
    3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630, 9493, 10442, 11487,
    12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623, 27086, 29794, 32767,
)
KINDEX = (-1, -1, -1, -1, 2, 4, 6, 8)

APRS_SYMBOLS = {
    ">": ("🚗", "车台"),
    "k": ("🛻", "越野/皮卡"),
    "u": ("🚚", "货车"),
    "v": ("🚐", "厢车"),
    "_": ("🌦️", "气象站"),
    "-": ("🏠", "固定台"),
    "y": ("🏡", "住宅电台"),
    "[": ("🚶", "徒步/手台"),
    "b": ("🚲", "骑行"),
    "#": ("📡", "数字中继"),
    "r": ("📡", "语音中继"),
    "I": ("🌐", "IGate 网关"),
    "&": ("🌐", "网关"),
    "S": ("🛰️", "卫星"),
    "^": ("✈️", "航空器"),
    "s": ("🚢", "船舶"),
    "Y": ("⛵", "帆船"),
    "$": ("📞", "手台"),
    "`": ("📡", "天线/手持"),
}


def ensure_private_dir(path: str):
    """Create directory with owner-only permissions (0700)."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def atomic_write_bytes(path: str, data: bytes, mode: int = 0o600):
    """Write bytes atomically via same-directory temp file + fsync + os.replace."""
    parent = os.path.dirname(os.path.abspath(path))
    ensure_private_dir(parent)
    tmp = f"{path}.tmp.{os.getpid()}.{time.monotonic_ns()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, mode)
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


def atomic_write_json(path: str, obj, mode: int = 0o600):
    import json
    raw = json.dumps(obj, indent=2, ensure_ascii=False).encode("utf-8")
    atomic_write_bytes(path, raw, mode=mode)


def sanitize_csv_cell(val) -> str:
    """Neutralize spreadsheet formula injection prefixes (=, +, -, @, tab, CR)."""
    s = str(val if val is not None else "")
    stripped = s.lstrip()
    if stripped and stripped[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    if s and s[0] in ("\t", "\r"):
        return "'" + s
    return s


def validate_mode(mode: str) -> str:
    m = str(mode or "FM").strip().upper()
    if m not in VALID_MODES:
        raise ValueError(f"不支持的调制模式: {mode} (允许: {', '.join(VALID_MODES.keys())})")
    return m


def sanitize_channel_name(name: str, fallback: str = "") -> str:
    cleaned = re.sub(r"[\x00-\x1f\x7f<>\"'`]", "", str(name or "")).strip()
    return (cleaned[:32] if cleaned else fallback[:32])


def xor16(data: bytes) -> bytes:
    return bytes(b ^ KEY16[i % 16] for i, b in enumerate(data))


def crc16_xmodem(data: bytes) -> int:
    c = 0
    for b in data:
        c ^= (b << 8)
        for _ in range(8):
            c = ((c << 1) ^ 0x1021) & 0xFFFF if (c & 0x8000) else ((c << 1) & 0xFFFF)
    return c


def crc16_8408(data: bytes) -> int:
    c = 0xFFFF
    for b in data:
        c ^= b
        for _ in range(8):
            c = ((c >> 1) ^ 0x8408) if (c & 1) else (c >> 1)
    return (~c) & 0xFFFF


def make_packet(payload: bytes, mode: str = "k5") -> bytes:
    p = payload + (b"\x00" if len(payload) % 2 != 0 else b"")
    crc = crc16_xmodem(p) if mode == "k5" else crc16_8408(p)
    wire = xor16(p + struct.pack("<H", crc))
    return b"\xab\xcd" + struct.pack("<H", len(p)) + wire + b"\xdc\xba"


def make_plain_k10_packet(payload: bytes) -> bytes:
    """Build an un-XORed K10 BLE frame (K10_DIALECT_PLAIN) with CRC-16/0x8408."""
    crc = crc16_8408(payload)
    return b"\xab\xcd" + struct.pack("<H", len(payload)) + payload + struct.pack("<H", crc) + b"\xdc\xba"


class FrameBuffer:
    """Serial stream framer with mandatory CRC-16 validation and resync on bad frames."""

    def __init__(self):
        self.buf = bytearray()

    def push(self, chunk: bytes):
        if chunk:
            self.buf.extend(chunk)

    def fetch(self, crc_mode: str = "auto"):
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
            payload = dec[:n]
            trail_crc = struct.unpack_from("<H", dec, n)[0]

            inner_ok = len(payload) >= 4 and (4 + struct.unpack_from("<H", payload, 2)[0]) in (n, n - 1)
            if crc_mode == "k5":
                valid = (trail_crc == crc16_xmodem(payload)) or (trail_crc == 0xFFFF and inner_ok)
            elif crc_mode == "k10":
                valid = (trail_crc == crc16_8408(payload)) or (trail_crc == 0xFFFF and inner_ok)
            else:
                valid = (trail_crc in (crc16_xmodem(payload), crc16_8408(payload))) or (
                    trail_crc == 0xFFFF and inner_ok
                )

            if not valid:
                del self.buf[:idx + 2]
                continue

            del self.buf[:idx + 8 + n]
            return payload


def find_port():
    env_port = os.environ.get("K10_PORT")
    if env_port and os.path.exists(env_port):
        return env_port
    try:
        for p in serial.tools.list_ports.comports():
            desc = f"{p.manufacturer or ''} {p.product or ''} {p.description or ''}".upper()
            if (p.vid == 0x36B7 and p.pid == 0xFFFF) or "QUANSHENG" in desc or "PUYA" in desc:
                if os.path.exists(p.device):
                    return p.device
    except Exception:
        pass
    for p in PORT_CANDIDATES:
        if os.path.exists(p):
            return p
    return None


def decode_ima_adpcm(pred: int, index: int, adpcm_bytes: bytes) -> bytes:
    index = max(0, min(88, index))
    out = bytearray(len(adpcm_bytes) * 4)
    pos = 0
    for b in adpcm_bytes:
        for nib in (b & 0x0F, (b >> 4) & 0x0F):
            step = KSTEP[index]
            diff = step >> 3
            if nib & 1:
                diff += step >> 2
            if nib & 2:
                diff += step >> 1
            if nib & 4:
                diff += step
            pred = (pred - diff) if (nib & 8) else (pred + diff)
            if pred > 32767:
                pred = 32767
            elif pred < -32768:
                pred = -32768
            index += KINDEX[nib & 7]
            if index < 0:
                index = 0
            elif index > 88:
                index = 88
            struct.pack_into("<h", out, pos, pred)
            pos += 2
    return bytes(out)


def build_wav_header(data_len: int, sample_rate: int = 8000) -> bytes:
    riff_size = 36 + data_len if data_len < 0x70000000 else 0x7FFFFFFF
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", riff_size, b"WAVE",
        b"fmt ", 16, 1, 1, sample_rate, sample_rate * 2, 2, 16,
        b"data", data_len,
    )


def haversine_bearing(lat1: float, lon1: float, lat2: float, lon2: float) -> tuple:
    r = 6371.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2) ** 2
    dist_km = round(2 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a))), 1)

    y = math.sin(dlam) * math.cos(phi2)
    x = math.cos(phi1) * math.sin(phi2) - math.sin(phi1) * math.cos(phi2) * math.cos(dlam)
    brng = (math.degrees(math.atan2(y, x)) + 360.0) % 360.0
    dirs = ("北", "东北", "东", "东南", "南", "西南", "西", "西北")
    dir_cn = dirs[int((brng + 22.5) // 45) % 8]
    return dist_km, round(brng, 1), dir_cn


def _ax25_addr_text(raw7: bytes) -> tuple:
    call = "".join(chr(b >> 1) for b in raw7[:6]).strip()
    ssid = (raw7[6] >> 1) & 0x0F
    repeated = bool(raw7[6] & 0x80)
    last = bool(raw7[6] & 0x01)
    text = f"{call}-{ssid}" if ssid else call
    return text, repeated, last


def _parse_plain_aprs(pos: str):
    m = re.match(r"^(\d{2})(\d{2}\.\d{2})([NS])(.)(\d{3})(\d{2}\.\d{2})([EW])([\x21-\x7e])", pos)
    if not m:
        return None
    lat_d, lat_m, ns, sym_t, lon_d, lon_m, ew, sym_c = m.groups()
    if float(lat_m) >= 60.0 or float(lon_m) >= 60.0:
        return None
    lat = int(lat_d) + float(lat_m) / 60.0
    lon = int(lon_d) + float(lon_m) / 60.0
    if ns == "S":
        lat = -lat
    if ew == "W":
        lon = -lon
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon, sym_t, sym_c


def _parse_compressed_aprs(pos: str):
    if len(pos) < 10:
        return None
    sym_t = pos[0]
    if sym_t not in ("/", "\\") and not ("0" <= sym_t <= "9" or "A" <= sym_t <= "Z" or "a" <= sym_t <= "j"):
        return None
    coords = pos[1:9]
    if any(not (33 <= ord(ch) <= 123) for ch in coords):
        return None
    y = sum((ord(coords[i]) - 33) * (91 ** (3 - i)) for i in range(4))
    x = sum((ord(coords[4 + i]) - 33) * (91 ** (3 - i)) for i in range(4))
    lat = 90.0 - y / 380926.0
    lon = -180.0 + x / 190463.0
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    return lat, lon, sym_t, pos[9]


def _mice_digit_strict(ch: str, allow_ak: bool) -> int | None:
    if "0" <= ch <= "9":
        return ord(ch) - ord("0")
    if "P" <= ch <= "Y":
        return ord(ch) - ord("P")
    if ch in ("L", "Z"):
        return 0
    if allow_ak:
        if "A" <= ch <= "J":
            return ord(ch) - ord("A")
        if ch == "K":
            return 0
    return None


def _parse_mice_aprs(dest_raw: bytes, info: str):
    if len(dest_raw) < 7 or len(info) < 9:
        return None
    dc = [chr(b >> 1) for b in dest_raw[:6]]
    digs = []
    for i, ch in enumerate(dc):
        d = _mice_digit_strict(ch, allow_ak=(i < 3))
        if d is None:
            return None
        digs.append(d)

    lat_deg = digs[0] * 10 + digs[1]
    lat_min = digs[2] * 10 + digs[3] + (digs[4] * 10 + digs[5]) / 100.0
    if lat_deg > 90 or lat_min >= 60.0:
        return None
    lat = lat_deg + lat_min / 60.0
    if not ("P" <= dc[3] <= "Z"):
        lat = -lat

    lon_100 = ("P" <= dc[4] <= "Z")
    west = ("P" <= dc[5] <= "Z")

    b1, b2, b3 = ord(info[1]), ord(info[2]), ord(info[3])
    if not (28 <= b1 <= 127 and 28 <= b2 <= 127 and 28 <= b3 <= 127):
        return None

    lon_deg = (b1 - 28) + (100 if lon_100 else 0)
    if 180 <= lon_deg <= 189:
        lon_deg -= 80
    elif 190 <= lon_deg <= 199:
        lon_deg -= 190

    lon_min_w = b2 - 28
    if lon_min_w >= 60:
        lon_min_w -= 60
    lon_min_h = b3 - 28
    if not (0 <= lon_min_w < 60 and 0 <= lon_min_h < 100):
        return None

    lon = lon_deg + (lon_min_w + lon_min_h / 100.0) / 60.0
    if west:
        lon = -lon

    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    sym_c, sym_t = info[7], info[8]
    if not (0x21 <= ord(sym_c) <= 0x7E and 0x21 <= ord(sym_t) <= 0x7E):
        return None
    return lat, lon, sym_t, sym_c


def _decode_aprs_info_payload(
    info: str,
    src_text: str,
    dest_text: str,
    digis: list,
    dest_raw: bytes,
    home_lat: float,
    home_lon: float,
    *,
    slot: int = 0,
    seq: int = 0,
    utc: int = 0,
    direction: str = "RX",
    source_tag: str = "radio_flash",
) -> dict:
    lat = lon = None
    sym_table = "/"
    sym_code = "-"
    if info:
        dti = info[0]
        if dti in ("`", "'") and len(dest_raw) >= 7:
            res = _parse_mice_aprs(dest_raw, info)
            if res:
                lat, lon, sym_table, sym_code = res
        elif dti in ("!", "=", "/", "@"):
            pos = info[8:] if (dti in ("/", "@") and len(info) > 8) else info[1:]
            res = _parse_plain_aprs(pos) or _parse_compressed_aprs(pos)
            if res:
                lat, lon, sym_table, sym_code = res

    emoji, kind = APRS_SYMBOLS.get(sym_code, ("📍", "台站"))
    dist_km = bearing = None
    dir_cn = ""
    if lat is not None and lon is not None:
        dist_km, bearing, dir_cn = haversine_bearing(home_lat, home_lon, lat, lon)

    time_str = datetime.fromtimestamp(utc).strftime("%m-%d %H:%M:%S") if utc > 1_000_000_000 else f"#{seq}"
    return {
        "slot": slot,
        "seq": seq,
        "utc": utc,
        "time_str": time_str,
        "dir": direction,
        "source_tag": source_tag,
        "src": src_text,
        "dest": dest_text,
        "digis": digis,
        "path_str": ",".join((d["call"] + ("*" if d["repeated"] else "")) for d in digis) or "直连(无中继)",
        "lat": round(lat, 6) if lat is not None else None,
        "lon": round(lon, 6) if lon is not None else None,
        "sym_table": sym_table,
        "sym_code": sym_code,
        "emoji": emoji,
        "kind": kind,
        "distance_km": dist_km,
        "bearing": bearing,
        "dir_cn": dir_cn,
        "info": info,
    }


def _encode_dest_raw_from_call(dest_call: str) -> bytes:
    base = dest_call.split("-", 1)[0].upper().ljust(6, " ")[:6]
    if any(ord(ch) > 0x7F for ch in base):
        return b""
    return bytes((ord(ch) << 1) for ch in base) + b"\x61"


def parse_tnc2_aprs_line(
    line: str,
    home_lat: float,
    home_lon: float,
    *,
    source_tag: str = "live_rx",
    seq: int = 0,
    utc: int | None = None,
) -> dict | None:
    """Parse TNC2 format APRS line: SRC>DEST,DIGI1*,DIGI2:INFO."""
    line = (line or "").strip()
    if ":" not in line or ">" not in line.split(":", 1)[0]:
        return None
    hdr, info = line.split(":", 1)
    src, rest = hdr.split(">", 1)
    parts = [p.strip() for p in rest.split(",") if p.strip()]
    if not src or not parts:
        return None
    dest = parts[0]
    digis = []
    for p in parts[1:]:
        rep = p.endswith("*")
        call = p[:-1] if rep else p
        if call.upper() in ("TCPIP", "TCPIP*", "QAC", "QAR", "QAO", "QAS", "QAZ") or call.lower().startswith("q"):
            continue
        digis.append({"call": call, "repeated": rep})
    dest_raw = _encode_dest_raw_from_call(dest)
    ts = int(time.time()) if utc is None else utc
    return _decode_aprs_info_payload(
        info=info,
        src_text=src.strip(),
        dest_text=dest,
        digis=digis,
        dest_raw=dest_raw,
        home_lat=home_lat,
        home_lon=home_lon,
        slot=0,
        seq=seq,
        utc=ts,
        direction="RX",
        source_tag=source_tag,
    )


def parse_ax25_aprs_record(rec: bytes, home_lat: float, home_lon: float, slot: int = 0) -> dict | None:
    if len(rec) < 24:
        return None
    seq, utc = struct.unpack_from("<II", rec, 0)
    if seq == 0xFFFFFFFF:
        return None
    call_hdr = rec[8:20].split(b"\x00")[0].decode("ascii", "replace").strip()
    direction = "TX" if rec[20] == ord("T") else "RX"
    frame = rec[24:256].split(b"\x00", 1)[0]

    dest_text = ""
    src_text = call_hdr
    digis = []
    info = ""
    dest_raw = b""

    if len(frame) >= 16:
        dest_raw = frame[0:7]
        dest_text, _, last = _ax25_addr_text(dest_raw)
        src_text, _, last = _ax25_addr_text(frame[7:14])
        off = 14
        while not last and off + 7 <= len(frame) and len(digis) < 8:
            d_txt, d_rep, last = _ax25_addr_text(frame[off:off + 7])
            digis.append({"call": d_txt, "repeated": d_rep})
            off += 7
        if off + 2 <= len(frame) and frame[off] == 0x03 and frame[off + 1] == 0xF0:
            off += 2
        info = frame[off:].decode("utf-8", "replace")

    return _decode_aprs_info_payload(
        info=info,
        src_text=src_text or call_hdr,
        dest_text=dest_text,
        digis=digis,
        dest_raw=dest_raw,
        home_lat=home_lat,
        home_lon=home_lon,
        slot=slot,
        seq=seq,
        utc=utc,
        direction=direction,
        source_tag="radio_flash",
    )


def enrich_aprs_records(records: list, home_lat: float, home_lon: float, aprs_is_stations: list | None = None) -> dict:
    enriched = []
    stations_map = {}
    sector_max = [0.0] * 16
    farthest = None

    for r in records:
        item = dict(r)
        if item.get("lat") is not None and item.get("lon") is not None:
            dist_km, brng, dir_cn = haversine_bearing(home_lat, home_lon, item["lat"], item["lon"])
            item["distance_km"] = dist_km
            item["bearing"] = brng
            item["dir_cn"] = dir_cn

            sec = int((brng + 11.25) // 22.5) % 16
            if dist_km > sector_max[sec]:
                sector_max[sec] = dist_km

            if farthest is None or dist_km > farthest["distance_km"]:
                farthest = {
                    "src": item["src"],
                    "distance_km": dist_km,
                    "bearing": brng,
                    "dir_cn": dir_cn,
                    "emoji": item["emoji"],
                    "kind": item["kind"],
                }

            st = stations_map.get(item["src"])
            if not st:
                st = {
                    "src": item["src"],
                    "lat": item["lat"],
                    "lon": item["lon"],
                    "emoji": item["emoji"],
                    "kind": item["kind"],
                    "distance_km": dist_km,
                    "bearing": brng,
                    "dir_cn": dir_cn,
                    "path_str": item["path_str"],
                    "digis": item["digis"],
                    "info": item["info"],
                    "source_tag": item.get("source_tag", "radio_flash"),
                    "last_seq": item["seq"],
                    "time_str": item["time_str"],
                    "count": 0,
                    "trail": [],
                }
                stations_map[item["src"]] = st
            st["count"] += 1
            st["trail"].append([item["lat"], item["lon"]])
            if item["seq"] >= st["last_seq"]:
                st.update({
                    "lat": item["lat"],
                    "lon": item["lon"],
                    "emoji": item["emoji"],
                    "kind": item["kind"],
                    "distance_km": dist_km,
                    "bearing": brng,
                    "dir_cn": dir_cn,
                    "path_str": item["path_str"],
                    "digis": item["digis"],
                    "info": item["info"],
                    "source_tag": item.get("source_tag", "radio_flash"),
                    "last_seq": item["seq"],
                    "time_str": item["time_str"],
                })
        enriched.append(item)

    enriched.sort(key=lambda x: (x.get("utc", 0), x.get("seq", 0)), reverse=True)
    stations = sorted(stations_map.values(), key=lambda x: x["last_seq"], reverse=True)
    best_sec = max(range(16), key=lambda i: sector_max[i])
    sec_names = ("北", "北东北", "东北", "东东北", "东", "东东南", "东南", "南东南", "南", "南西南", "西南", "西西南", "西", "西西北", "西北", "北西北")

    is_out = []
    rf_calls = {s["src"] for s in stations}
    if aprs_is_stations:
        for s in aprs_is_stations:
            if s.get("lat") is None or s.get("lon") is None:
                continue
            d, b, dc = haversine_bearing(home_lat, home_lon, s["lat"], s["lon"])
            item = dict(s)
            item.update({
                "distance_km": d,
                "bearing": b,
                "dir_cn": dc,
                "rf_heard": s["src"] in rf_calls,
            })
            is_out.append(item)
        is_out.sort(key=lambda x: x["distance_km"])

    return {
        "records": enriched,
        "stations": stations,
        "aprs_is_stations": is_out,
        "stats": {
            "total_records": len(enriched),
            "station_count": len(stations),
            "aprs_is_count": len(is_out),
            "farthest": farthest,
            "sector_max_km": sector_max,
            "best_sector_name": sec_names[best_sec] if sector_max[best_sec] > 0 else "--",
            "best_sector_km": sector_max[best_sec],
        },
    }


class F4HWNSerialClient:
    def __init__(self, port: str):
        self.ser = serial.Serial(
            port,
            BAUDRATE,
            timeout=0.04,
            write_timeout=1.5,
            exclusive=True,
        )
        self.ser.dtr = True
        self.ser.rts = True
        self.fb = FrameBuffer()

    def __enter__(self):
        self.ser.reset_input_buffer()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        try:
            self.ser.close()
        except Exception:
            pass

    def xfer(self, payload: bytes, want_id: int, mode: str = "k5", timeout: float = 2.0) -> bytes:
        self.ser.write(make_packet(payload, mode))
        self.ser.flush()
        dl = time.monotonic() + timeout
        while time.monotonic() < dl:
            p = self.fb.fetch(crc_mode=mode)
            if p is not None:
                if len(p) >= 4 and struct.unpack_from("<H", p, 0)[0] == want_id:
                    return p
                continue
            chunk = self.ser.read(256)
            if chunk:
                self.fb.push(chunk)
            else:
                time.sleep(0.004)
        raise TimeoutError(f"等待设备应答 0x{want_id:04X} 超时")

    def hello_k5(self) -> str:
        ts = int(time.time()) & 0xFFFFFFFF
        r = self.xfer(struct.pack("<HHI", ID_K5_HELLO, 4, ts), ID_K5_HREP, "k5", 2.0)
        return r[4:20].split(b"\x00")[0].decode("latin1", "replace").strip()

    def read_rssi(self) -> dict:
        r = self.xfer(struct.pack("<HH", ID_K10_RSSI, 0), ID_K10_RSSI_REP, "k10", 1.5)
        if len(r) < 12:
            raise RuntimeError("RSSI 应答长度不足")
        rssi = struct.unpack_from("<H", r, 4)[0]
        noise = r[6]
        glitch = r[7]
        vfo_a_dbm, vfo_b_dbm = struct.unpack_from("<hh", r, 8)
        return {
            "rssi": rssi,
            "noise": noise,
            "glitch": glitch,
            "vfo_a_dbm": vfo_a_dbm,
            "vfo_b_dbm": vfo_b_dbm,
        }

    def read_battery(self) -> dict:
        r = self.xfer(struct.pack("<HH", ID_K10_BAT, 0), ID_K10_BAT_REP, "k10", 1.5)
        if len(r) < 6:
            raise RuntimeError("电池应答长度不足")
        adc = struct.unpack_from("<H", r, 4)[0]
        est_v = round(adc * 0.004, 2)
        return {"adc": adc, "est_voltage": est_v}

    def live_tune(self, freq_mhz: float, mode: str = "FM", sq: int = 1, vfo: int = 0) -> int:
        rx_hz = int(round(freq_mhz * 1_000_000))
        if rx_hz < 18_000_000 or rx_hz > 1_300_000_000:
            raise ValueError(f"频率 {freq_mhz} MHz 超出支持范围 (18–1300 MHz)")
        m = validate_mode(mode)
        mod_code = VALID_MODES[m]
        bw = 1 if m == "NFM" else 0
        sq_clamped = max(0, min(9, int(sq)))
        flags = ((sq_clamped + 1) & 0x0F) << 4
        payload = struct.pack(
            "<HHIIHHBBBB",
            ID_LIVE_TUNE, 16,
            rx_hz, rx_hz,
            0, 0,
            flags, vfo & 1, mod_code, bw,
        )
        r = self.xfer(payload, ID_LIVE_TREP, "k5", 1.5)
        if len(r) < 5:
            raise RuntimeError("实时调频应答长度不足")
        status = r[4]
        if status != 0:
            raise RuntimeError(f"实时调频返回错误状态 status={status}")
        return status

    def list_apps(self, max_slots: int = 32) -> list:
        apps = []
        for s in range(max_slots):
            r = self.xfer(struct.pack("<HHBB", ID_AP_INFO, 2, s, 0), ID_AP_IREP, "k5", 1.5)
            if len(r) >= 70 and r[4] == s and r[5] == 0:
                hdr = r[6:70]
                name = hdr[20:36].split(b"\x00")[0].decode("latin1", "replace").strip()
                ver = hdr[36:52].split(b"\x00")[0].decode("latin1", "replace").strip()
                apps.append({"slot": s, "name": name, "version": ver})
        return apps

    def _read_flash_128(self, addr: int, session: int) -> bytes:
        last_err = None
        for _ in range(2):
            try:
                r = self.xfer(
                    struct.pack("<HHIHHI", ID_K10_READ, 12, addr, 128, 0, session),
                    ID_K10_RREP, "k10", 1.5,
                )
                if len(r) < 12 + 128:
                    raise RuntimeError(f"Flash 读回包过短: len={len(r)}")
                _, _, resp_addr, resp_len = struct.unpack_from("<HHIH", r, 0)
                if resp_addr != addr or resp_len != 128:
                    raise RuntimeError(f"Flash 回包地址/长度不匹配: 0x{resp_addr:X}/{resp_len}")
                return r[12:12 + 128]
            except Exception as exc:
                last_err = exc
        raise last_err

    def read_aprs_logs_full(self, home_lat: float, home_lon: float) -> list:
        session = int.from_bytes(os.urandom(4), "little") & 0x7FFFFFFF
        self.xfer(
            struct.pack("<HHII4B3I", ID_K10_HELLO, 4, session, int(time.time()), 0, 0, 0, 0, 0, 0, 0),
            ID_K10_HREP, "k10", 1.5,
        )
        records = []
        base = 0x0E1000
        for idx in range(240):
            addr = base + idx * 256
            head = self._read_flash_128(addr, session)
            seq = struct.unpack_from("<I", head, 0)[0]
            if seq == 0xFFFFFFFF:
                continue
            tail = self._read_flash_128(addr + 128, session)
            rec = head + tail
            parsed = parse_ax25_aprs_record(rec, home_lat, home_lon, slot=idx)
            if parsed:
                records.append(parsed)
        return records
