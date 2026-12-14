#!/usr/bin/env python3
"""
K10 Pro Studio v4.0 - All-in-one Radio Workbench for F4HWN UV-K10 Pro.
Includes:
- Hardened HTTP server (Host allowlist, CSRF/Origin checks, CSP, Rate/Size limits, Range WAV)
- Exclusive serial client with mandatory CRC-16 validation & auto-discovery
- Resilient BleAudioManager (generation lock, BlueZ stale-link recovery, OOM-safe segmented WAV)
- Adaptive Signal Radar + Dual-gate Single-Freq Watcher + Live Doppler Satellite Tracker
- Real-time multimon-ng Decoder (APRS/DTMF/POCSAG) + Robot36/PD120 SSTV Gallery
- Read-only APRS-IS horizon blind-spot comparator + SondeHub nearby radiosondes
"""

import argparse
import asyncio
import base64
import collections
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import math
import os
import queue
import re
import socket
import struct
import subprocess
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

from k10_proto import (
    BLE_NOTIFY_UUID,
    BLE_WRITE_UUID,
    ID_AUDIO_CMD,
    ID_AUDIO_DATA,
    ID_AUDIO_REP,
    atomic_write_bytes,
    atomic_write_json,
    build_wav_header,
    crc16_8408,
    crc16_xmodem,
    decode_ima_adpcm,
    enrich_aprs_records,
    ensure_private_dir,
    find_port,
    F4HWNSerialClient,
    make_plain_k10_packet,
    sanitize_channel_name,
    sanitize_csv_cell,
    validate_mode,
    xor16,
)
from sat_tracker import SAT_BY_ID, SatelliteDopplerTracker, TleStore
from decoders import AprsIsWatcher, DigitalDecoderManager, SondeHubClient, SstvEngine

try:
    from bleak import BleakClient, BleakScanner
    BLEAK_AVAILABLE = True
except Exception:
    BLEAK_AVAILABLE = False

DATA_ROOT = os.environ.get("K10_DATA_ROOT", os.path.expanduser("~/.local/share/k10pro-studio"))
RECORDINGS_DIR = os.path.join(DATA_ROOT, "recordings")
SSTV_DIR = os.path.join(DATA_ROOT, "sstv_gallery")
SSTV_META_PATH = os.path.join(DATA_ROOT, "sstv_gallery.json")
STATION_CONFIG_PATH = os.path.join(DATA_ROOT, "station_config.json")
RF_LOG_PATH = os.path.join(DATA_ROOT, "rf_activity_log.jsonl")
APRS_CACHE_PATH = os.path.join(DATA_ROOT, "aprs_cache.json")
TLE_CACHE_PATH = os.path.join(DATA_ROOT, "tle_cache.json")
BLE_DEVICE_PATH = os.path.join(DATA_ROOT, "ble_device.json")
STATIC_DIR = os.path.dirname(os.path.abspath(__file__))

DEFAULT_STATION = {"lat": 39.9042, "lon": 116.4074, "label": "本地接收点"}

MAX_JSON_BODY = 64 * 1024
MAX_WAV_UPLOAD = 15 * 1024 * 1024
MAX_REC_BYTES = 16000 * 300        # 5 minutes (~4.8 MB) per WAV segment
MAX_REC_FILES = 200
MAX_REC_TOTAL_BYTES = 300 * 1024 * 1024
MAX_AUDIO_SUBSCRIBERS = 8
MAX_HTTP_CONNS = 32
_CONN_SEM = threading.BoundedSemaphore(MAX_HTTP_CONNS)

PRESETS = [
    {
        "id": "air_emergency",
        "title": "民航应急与通用航空（118–137 MHz AM）",
        "badge": "航空参考",
        "description": "国际通用民航应急频道（121.500）、空对空通联（123.450）及常见民航 AM 塔台/进近/ATIS 参考频点，请按当地机场频率自行调整。",
        "channels": [
            {"freq_mhz": 121.5000, "mode": "AM", "name": "航空应急"},
            {"freq_mhz": 123.4500, "mode": "AM", "name": "空对空"},
            {"freq_mhz": 122.8000, "mode": "AM", "name": "通用通播"},
            {"freq_mhz": 121.7500, "mode": "AM", "name": "地面参考"},
            {"freq_mhz": 118.1000, "mode": "AM", "name": "塔台参考"},
            {"freq_mhz": 119.1000, "mode": "AM", "name": "进近参考"},
            {"freq_mhz": 124.5000, "mode": "AM", "name": "区调参考"},
            {"freq_mhz": 127.8000, "mode": "AM", "name": "ATIS参考"},
        ],
    },
    {
        "id": "public_409",
        "title": "公众 409 对讲（商场/物业/户外）",
        "badge": "易出人声",
        "description": "中国免执照公众对讲机 409 MHz 常用频点，白天和傍晚在窗边扫一扫常能听到附近通话。",
        "channels": [
            {"freq_mhz": 409.7500, "mode": "NFM", "name": "PUB-01"},
            {"freq_mhz": 409.7625, "mode": "NFM", "name": "PUB-02"},
            {"freq_mhz": 409.7750, "mode": "NFM", "name": "PUB-03"},
            {"freq_mhz": 409.7875, "mode": "NFM", "name": "PUB-04"},
            {"freq_mhz": 409.8000, "mode": "NFM", "name": "PUB-05"},
            {"freq_mhz": 409.8125, "mode": "NFM", "name": "PUB-06"},
            {"freq_mhz": 409.8250, "mode": "NFM", "name": "PUB-07"},
            {"freq_mhz": 409.8375, "mode": "NFM", "name": "PUB-08"},
        ],
    },
    {
        "id": "iss_sat",
        "title": "国际空间站 ISS & 气象卫星",
        "badge": "太空信号",
        "description": "ISS 空间站语音/SSTV 下行、APRS 信标、5 阶多普勒中继下行与 NOAA 气象卫星下行。",
        "channels": [
            {"freq_mhz": 145.8000, "mode": "FM", "name": "ISS语音"},
            {"freq_mhz": 145.8250, "mode": "FM", "name": "ISS信标"},
            {"freq_mhz": 437.8100, "mode": "FM", "name": "ISS+10k"},
            {"freq_mhz": 437.8050, "mode": "FM", "name": "ISS+5k"},
            {"freq_mhz": 437.8000, "mode": "FM", "name": "ISS中继"},
            {"freq_mhz": 437.7950, "mode": "FM", "name": "ISS-5k"},
            {"freq_mhz": 437.7900, "mode": "FM", "name": "ISS-10k"},
            {"freq_mhz": 436.7950, "mode": "FM", "name": "SO50下行"},
            {"freq_mhz": 137.1000, "mode": "FM", "name": "NOAA-19"},
            {"freq_mhz": 137.6200, "mode": "FM", "name": "NOAA-15"},
            {"freq_mhz": 137.9125, "mode": "FM", "name": "NOAA-18"},
        ],
    },
    {
        "id": "marine_ham",
        "title": "海事 CH16 & 业余常规守听（含 APRS 144.640）",
        "badge": "参考频点",
        "description": "包含中国 APRS 信标频率 144.640（适合挂机守听与视野测绘）、海事 16 频道与 V/U 段业余呼叫频点。",
        "channels": [
            {"freq_mhz": 144.6400, "mode": "FM", "name": "APRS-CN"},
            {"freq_mhz": 156.8000, "mode": "FM", "name": "海事CH16"},
            {"freq_mhz": 145.0000, "mode": "FM", "name": "2m呼叫"},
            {"freq_mhz": 438.5000, "mode": "FM", "name": "70cm直频"},
            {"freq_mhz": 439.8875, "mode": "FM", "name": "U段呼叫"},
        ],
    },
]


def _build_radar_profiles() -> dict:
    general_mix = PRESETS[0]["channels"] + PRESETS[1]["channels"]
    pub_409_all = [
        {"freq_mhz": round(409.7500 + i * 0.0125, 5), "mode": "NFM", "name": f"PUB-{i + 1:02d}"}
        for i in range(20)
    ]

    air_map = {
        round(118.0 + i * 0.5, 3): {"freq_mhz": round(118.0 + i * 0.5, 3), "mode": "AM", "name": f"{118.0 + i * 0.5:.1f}"}
        for i in range(22)
    }
    air_map[121.5] = {"freq_mhz": 121.5000, "mode": "AM", "name": "航空应急"}
    air_map[123.45] = {"freq_mhz": 123.4500, "mode": "AM", "name": "空对空"}
    air_band = [air_map[k] for k in sorted(air_map.keys())]

    ham_map = {}
    for i in range(29):
        f = round(430.0 + i * 0.3, 4)
        ham_map[f] = {"freq_mhz": f, "mode": "FM", "name": f"{f:.1f}"}
    for f, n in ((437.8000, "ISS中继"), (438.5000, "70cm直频"), (439.8875, "U段呼叫")):
        ham_map[f] = {"freq_mhz": f, "mode": "FM", "name": n}
    ham_70cm = [ham_map[k] for k in sorted(ham_map.keys())]

    return {
        "general_mix": {
            "id": "general_mix",
            "title": "通用全能巡航 (16 点 · 航空+公众409)",
            "points": general_mix,
        },
        "pub_409_all": {
            "id": "pub_409_all",
            "title": "公众 409 全 20 频段巡航 (20 点)",
            "points": pub_409_all,
        },
        "air_band": {
            "id": "air_band",
            "title": "民航航空波段巡航 (24 点 · 118–128.5 MHz)",
            "points": air_band,
        },
        "ham_70cm": {
            "id": "ham_70cm",
            "title": "业余 70cm 波段巡航 (31 点 · 430–440 MHz)",
            "points": ham_70cm,
        },
    }


RADAR_PROFILES = _build_radar_profiles()


def _sanitize_error_msg(msg: str) -> str:
    return re.sub(r"/(?:home|Users|tmp|var|etc|opt)/[^\s:'\"]+", "<path>", str(msg or ""))


class RfActivityLogger:
    MAX_LINES = 2000
    KEEP_LINES = 1500

    def __init__(self, path: str = RF_LOG_PATH):
        self.path = path
        self.lock = threading.Lock()
        self.entries = collections.deque(maxlen=300)
        ensure_private_dir(os.path.dirname(os.path.abspath(self.path)))
        if os.path.exists(self.path):
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        self.entries.append(json.loads(line))
                    except Exception:
                        continue

    def _rotate_if_needed(self):
        try:
            if not os.path.exists(self.path):
                return
            with open(self.path, "r", encoding="utf-8", errors="replace") as f:
                lines = [ln.strip() for ln in f if ln.strip()]
            if len(lines) > self.MAX_LINES:
                tail = "\n".join(lines[-self.KEEP_LINES:]) + "\n"
                atomic_write_bytes(self.path, tail.encode("utf-8"), mode=0o600)
        except Exception:
            pass

    def append(self, entry: dict):
        line = (json.dumps(entry, ensure_ascii=False) + "\n").encode("utf-8")
        with self.lock:
            self.entries.append(entry)
            fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "ab") as f:
                f.write(line)
                f.flush()
            self._rotate_if_needed()

    def list_entries(self, limit: int = 120) -> dict:
        with self.lock:
            items = list(reversed(self.entries))[:limit]
            total = len(self.entries)
            total_dur = round(sum(float(x.get("duration_sec", 0)) for x in self.entries), 1)
            best_dbm = max((int(x.get("peak_dbm", -130)) for x in self.entries), default=-130)
        return {
            "entries": items,
            "summary": {
                "total_events": total,
                "total_duration_sec": total_dur,
                "best_dbm": best_dbm,
            },
        }

    def export_csv(self) -> bytes:
        with self.lock:
            items = list(reversed(self.entries))
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["开始时间", "结束时间", "持续秒数", "频率MHz", "模式", "名称", "峰值dBm", "来源", "电池ADC", "关联录音"])
        for x in items:
            w.writerow([
                sanitize_csv_cell(x.get("ts_start", "")),
                sanitize_csv_cell(x.get("ts_end", "")),
                x.get("duration_sec", 0),
                x.get("freq_mhz", ""),
                sanitize_csv_cell(x.get("mode", "")),
                sanitize_csv_cell(x.get("name", "")),
                x.get("peak_dbm", ""),
                sanitize_csv_cell(x.get("source", "")),
                x.get("battery_adc", ""),
                sanitize_csv_cell(x.get("recording", "")),
            ])
        return buf.getvalue().encode("utf-8-sig")

    def clear(self):
        with self.lock:
            self.entries.clear()
            atomic_write_bytes(self.path, b"", mode=0o600)


class SingleFreqWatcher:
    def __init__(self, state_ref):
        self.state = state_ref
        self._data_lock = threading.Lock()
        self._stop_event = None
        self._thread = None
        self._gen = 0
        self.running = False
        self.threshold_dbm = -95
        self.auto_margin_db = 8
        self.noise_floor = None
        self.last_noise = 127
        self.events_count = 0
        self.active_event = None
        self.last_dbm = -130
        self.last_error = None

    def _effective_threshold(self) -> int:
        if self.noise_floor is None:
            return self.threshold_dbm
        return max(self.threshold_dbm, int(round(self.noise_floor)) + self.auto_margin_db)

    def snapshot(self) -> dict:
        with self._data_lock:
            return {
                "running": self.running,
                "threshold_dbm": self.threshold_dbm,
                "effective_threshold_dbm": self._effective_threshold(),
                "noise_floor": round(self.noise_floor, 1) if self.noise_floor is not None else None,
                "last_noise": self.last_noise,
                "events_count": self.events_count,
                "active_event": self.active_event is not None,
                "last_dbm": self.last_dbm,
                "tuned": dict(self.state.tuned),
                "last_error": self.last_error,
            }

    def start(self, threshold_dbm: int = -95):
        self.stop()
        ev = threading.Event()
        with self._data_lock:
            self._gen += 1
            gen = self._gen
            self._stop_event = ev
            self.threshold_dbm = int(threshold_dbm)
            self.noise_floor = None
            self.last_noise = 127
            self.active_event = None
            self.last_error = None
            self.running = True
            th = threading.Thread(target=self._loop, args=(ev, gen), daemon=True)
            self._thread = th
        th.start()

    def stop(self):
        with self._data_lock:
            gen = self._gen
            ev = self._stop_event
            th = self._thread
        if ev:
            ev.set()
        if th and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=3.0)
        with self._data_lock:
            if self._gen != gen:
                return
            self.running = False
        self._flush_active()

    def _flush_active(self):
        with self._data_lock:
            ev = self.active_event
            self.active_event = None
        if not ev:
            return
        dur = round(max(0.0, ev["last_active_t"] - ev["t0"]), 1)
        if dur >= 0.6:
            with self._data_lock:
                self.events_count += 1
            try:
                t = ev["tuned"]
                self.state.rf_log.append({
                    "ts_start": ev["ts_start"],
                    "ts_end": ev["last_active_ts"],
                    "duration_sec": dur,
                    "freq_mhz": t["freq_mhz"],
                    "mode": t["mode"],
                    "name": t["name"],
                    "peak_dbm": ev["peak_dbm"],
                    "source": "watcher",
                    "battery_adc": ev["bat_adc"],
                    "recording": "",
                })
            except Exception as exc:
                with self._data_lock:
                    self.last_error = f"日志写入异常: {exc}"

    def _loop(self, stop_ev: threading.Event, gen: int):
        quiet_since = None
        init_samples = []
        last_bat_t = 0.0
        try:
            while not stop_ev.is_set():
                try:
                    port = find_port()
                    if not port:
                        with self._data_lock:
                            if self._gen == gen:
                                self.last_error = "未检测到串口"
                        stop_ev.wait(0.8)
                        continue
                    now_bat_m = time.monotonic()
                    ble_sq_busy = bool(self.state.ble.info().get("squelch_open"))
                    read_bat = (not ble_sq_busy) and (last_bat_t == 0.0 or (now_bat_m - last_bat_t) >= 60.0)
                    with self.state.lock:
                        if stop_ev.is_set():
                            break
                        with F4HWNSerialClient(port) as cli:
                            m = cli.read_rssi()
                            bat = cli.read_battery() if read_bat else dict(self.state.last_bat)
                    cur = int(m["vfo_a_dbm"])
                    noise = int(m["noise"])
                    with self._data_lock:
                        if self._gen != gen:
                            break
                        self.last_dbm = cur
                        self.last_noise = noise
                        self.last_error = None
                    self.state.last_meter = m
                    if read_bat:
                        last_bat_t = now_bat_m
                        self.state.last_bat = bat
                        self.state._last_bat_read_t = now_bat_m

                    with self._data_lock:
                        if self.noise_floor is None:
                            init_samples.append(cur)
                            if len(init_samples) < 5:
                                nf_ready = False
                            else:
                                init_samples.sort()
                                self.noise_floor = float(init_samples[len(init_samples) // 2])
                                nf_ready = True
                        else:
                            nf_ready = True
                        nf_val = self.noise_floor
                        eff_th = self._effective_threshold()

                    if not nf_ready:
                        stop_ev.wait(0.3)
                        continue

                    ble_sq_open = bool(self.state.ble.info().get("squelch_open")) and (self.state._test_sq_orig is None)
                    is_active = (
                        ble_sq_open
                        or (cur >= eff_th and noise < 95)
                        or (cur >= int(round(nf_val)) + 14)
                    )

                    now_m = time.monotonic()
                    now_s = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    if is_active:
                        quiet_since = None
                        with self._data_lock:
                            if self.active_event is None:
                                self.active_event = {
                                    "t0": now_m,
                                    "last_active_t": now_m,
                                    "ts_start": now_s,
                                    "last_active_ts": now_s,
                                    "peak_dbm": cur,
                                    "bat_adc": bat["adc"],
                                    "tuned": dict(self.state.tuned),
                                }
                            else:
                                self.active_event["peak_dbm"] = max(self.active_event["peak_dbm"], cur)
                                self.active_event["last_active_t"] = now_m
                                self.active_event["last_active_ts"] = now_s
                    else:
                        if self.active_event is not None:
                            if quiet_since is None:
                                quiet_since = now_m
                            elif now_m - quiet_since >= 2.5:
                                self._flush_active()
                        elif noise >= 100:
                            with self._data_lock:
                                if self.noise_floor is not None:
                                    self.noise_floor = self.noise_floor * 0.9 + cur * 0.1

                    stop_ev.wait(0.6)
                except Exception as exc:
                    with self._data_lock:
                        if self._gen == gen:
                            self.last_error = str(exc)
                    stop_ev.wait(0.8)
        finally:
            self._flush_active()
            with self._data_lock:
                if self._gen == gen:
                    self.running = False


class RadarScanner:
    def __init__(self, state_ref):
        self.state = state_ref
        self._data_lock = threading.Lock()
        self._stop_event = None
        self._thread = None
        self._gen = 0
        self.running = False
        self.profile_id = "general_mix"
        self.points = list(RADAR_PROFILES["general_mix"]["points"])
        self.latest_dbm = []
        self.peak_dbm = []
        self.noise_floor = -125
        self.threshold_db = 8
        self.auto_hold = True
        self.holding = None
        self.sweep_count = 0
        self.waterfall = collections.deque(maxlen=60)
        self.hits = {}
        self.last_error = None
        self._orig_tuned = None
        self._orig_tune_gen = None
        self._restore_on_stop = True

    def snapshot(self) -> dict:
        with self._data_lock:
            hits_sorted = sorted(
                (dict(v) for v in self.hits.values()),
                key=lambda x: (x.get("last_seen_ts", 0.0), x["peak_dbm"]),
                reverse=True,
            )
            return {
                "running": self.running,
                "profile_id": self.profile_id,
                "points": list(self.points),
                "latest_dbm": list(self.latest_dbm),
                "peak_dbm": list(self.peak_dbm),
                "noise_floor": self.noise_floor,
                "threshold_db": self.threshold_db,
                "auto_hold": self.auto_hold,
                "holding": dict(self.holding) if self.holding else None,
                "sweep_count": self.sweep_count,
                "waterfall": [list(row) for row in self.waterfall],
                "hits": hits_sorted[:30],
                "last_error": self.last_error,
            }

    def start(self, profile_id: str = "general_mix", threshold_db: int = 8, auto_hold: bool = True):
        if profile_id not in RADAR_PROFILES:
            raise ValueError(f"未知雷达方案: {profile_id}")
        self.stop(restore=False)
        ev = threading.Event()
        with self._data_lock:
            self._gen += 1
            gen = self._gen
            self._stop_event = ev
            self.profile_id = profile_id
            self.points = list(RADAR_PROFILES[profile_id]["points"])
            self.threshold_db = max(2, min(30, int(threshold_db)))
            self.auto_hold = bool(auto_hold)
            self.latest_dbm = []
            self.peak_dbm = []
            self.waterfall.clear()
            self.sweep_count = 0
            self.holding = None
            self.last_error = None
            self.running = True
            self._orig_tuned = dict(self.state.tuned)
            self._orig_tune_gen = self.state.tune_gen
            self._restore_on_stop = True
            th = threading.Thread(target=self._loop, args=(ev, gen, list(self.points)), daemon=True)
            self._thread = th
        th.start()

    def stop(self, restore: bool = True):
        with self._data_lock:
            gen = self._gen
            if not restore:
                self._restore_on_stop = False
            ev = self._stop_event
            th = self._thread
        if ev:
            ev.set()
        if th and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=4.0)
        with self._data_lock:
            if self._gen != gen:
                return
            self.running = False
            self.holding = None

    def clear(self):
        with self._data_lock:
            self.hits.clear()
            self.waterfall.clear()
            self.peak_dbm = list(self.latest_dbm) if self.latest_dbm else []

    def _loop(self, stop_ev: threading.Event, gen: int, points: list):
        with self._data_lock:
            last_tgen = self._orig_tune_gen
        try:
            while not stop_ev.is_set():
                try:
                    port = find_port()
                    if not port:
                        with self._data_lock:
                            if self._gen == gen:
                                self.last_error = "未检测到 K10 Pro 串口"
                        stop_ev.wait(0.6)
                        continue

                    sweep_dbm = []
                    with self.state.lock:
                        if stop_ev.is_set():
                            break
                        with F4HWNSerialClient(port) as cli:
                            for pt in points:
                                if stop_ev.is_set():
                                    break
                                cli.live_tune(pt["freq_mhz"], pt["mode"], 1, 0)
                                time.sleep(0.035)
                                m = cli.read_rssi()
                                sweep_dbm.append(int(m["vfo_a_dbm"]))

                    if stop_ev.is_set() or len(sweep_dbm) != len(points):
                        break

                    sorted_vals = sorted(sweep_dbm)
                    nf = sorted_vals[len(sorted_vals) // 2]
                    now_str = datetime.now().strftime("%H:%M:%S")
                    now_ts = time.time()

                    with self._data_lock:
                        if self._gen != gen:
                            break
                        self.noise_floor = nf
                        self.latest_dbm = sweep_dbm
                        if len(self.peak_dbm) != len(sweep_dbm):
                            self.peak_dbm = list(sweep_dbm)
                        else:
                            self.peak_dbm = [max(a, b) for a, b in zip(self.peak_dbm, sweep_dbm)]
                        self.sweep_count += 1
                        self.waterfall.append(sweep_dbm)
                        self.last_error = None

                        cutoff = nf + self.threshold_db
                        best = None
                        best_idx = -1
                        for idx, (pt, dbm) in enumerate(zip(points, sweep_dbm)):
                            if dbm >= cutoff:
                                key = f"{pt['freq_mhz']:.5f}_{pt['mode']}"
                                h = self.hits.get(key)
                                if not h:
                                    h = {
                                        "freq_mhz": pt["freq_mhz"],
                                        "mode": pt["mode"],
                                        "name": pt["name"],
                                        "last_dbm": dbm,
                                        "peak_dbm": dbm,
                                        "hit_count": 0,
                                        "last_seen": now_str,
                                        "last_seen_ts": now_ts,
                                    }
                                    self.hits[key] = h
                                h["last_dbm"] = dbm
                                h["peak_dbm"] = max(h["peak_dbm"], dbm)
                                h["hit_count"] += 1
                                h["last_seen"] = now_str
                                h["last_seen_ts"] = now_ts
                                if best is None or dbm > best["dbm"]:
                                    best = {**pt, "dbm": dbm}
                                    best_idx = idx
                        auto_hold = self.auto_hold
                        thresh_db = self.threshold_db

                    if best is not None and not auto_hold:
                        self.state.rf_log.append({
                            "ts_start": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "ts_end": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "duration_sec": 1.0,
                            "freq_mhz": best["freq_mhz"],
                            "mode": best["mode"],
                            "name": best["name"],
                            "peak_dbm": best["dbm"],
                            "source": "radar",
                            "battery_adc": self.state.last_bat.get("adc", ""),
                            "recording": "",
                        })

                    if auto_hold and best is not None and not stop_ev.is_set():
                        with self._data_lock:
                            self.holding = {**best, "index": best_idx}
                        hold_t0 = time.monotonic()
                        hold_ts_start = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                        hold_peak = best["dbm"]

                        with self.state.lock:
                            if not stop_ev.is_set():
                                with F4HWNSerialClient(port) as cli:
                                    cli.live_tune(best["freq_mhz"], best["mode"], 1, 0)
                                last_tgen = self.state._set_tuned_locked(
                                    float(best["freq_mhz"]), best["mode"], 1, best["name"]
                                )

                        quiet_since = None
                        while not stop_ev.is_set():
                            stop_ev.wait(0.4)
                            if stop_ev.is_set():
                                break
                            with self.state.lock:
                                with F4HWNSerialClient(port) as cli:
                                    m = cli.read_rssi()
                            cur_dbm = int(m["vfo_a_dbm"])
                            hold_peak = max(hold_peak, cur_dbm)
                            with self._data_lock:
                                if self.holding:
                                    self.holding["dbm"] = cur_dbm
                            self.state.last_meter = m
                            if cur_dbm >= (nf + thresh_db - 2):
                                quiet_since = None
                            else:
                                if quiet_since is None:
                                    quiet_since = time.monotonic()
                                elif time.monotonic() - quiet_since >= 3.0:
                                    break
                        self.state.rf_log.append({
                            "ts_start": hold_ts_start,
                            "ts_end": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                            "duration_sec": round(time.monotonic() - hold_t0, 1),
                            "freq_mhz": best["freq_mhz"],
                            "mode": best["mode"],
                            "name": best["name"],
                            "peak_dbm": hold_peak,
                            "source": "radar",
                            "battery_adc": self.state.last_bat.get("adc", ""),
                            "recording": "",
                        })
                        with self._data_lock:
                            self.holding = None

                    stop_ev.wait(0.08)
                except Exception as exc:
                    with self._data_lock:
                        if self._gen == gen:
                            self.last_error = str(exc)
                            self.holding = None
                    stop_ev.wait(0.5)
        finally:
            with self._data_lock:
                is_owner = (self._gen == gen)
                orig = self._orig_tuned
                do_restore = self._restore_on_stop
                if is_owner:
                    self.running = False
                    self.holding = None
            if is_owner and do_restore and orig:
                try:
                    self.state.restore_if_idle(orig, expected_tune_gen=last_tgen)
                except Exception:
                    pass


class BleAudioManager:
    """Resilient BLE ADPCM audio receiver with generation guard, stale-link recovery & segmented recording."""

    def __init__(self, state_ref):
        self.state = state_ref
        self._lifecycle_lock = threading.Lock()
        self._gen = 0
        self.connected = False
        self.connecting = False
        self.device_name = None
        self.device_addr = None
        self.last_error = None
        self.frames_rx = 0
        self.frames_dropped = 0
        self.audio_on = False
        self.capturing = False
        self.hooked = False
        self.radio_sent = 0
        self.radio_dropped = 0
        self.audio_level = 0
        self.last_seq = None
        self.last_frame_ts = 0.0
        self.subscribers = set()
        self.sub_lock = threading.Lock()
        self.loop = None
        self.stop_event = None
        self.thread = None
        self._ack_event = None
        self._ack_status = None
        self._stop_requested = False
        self._rx_buf = bytearray()
        self._rec_buf = bytearray()
        self._rec_start = 0.0
        self._rec_tuned = None
        ensure_private_dir(RECORDINGS_DIR)

        if os.path.exists(BLE_DEVICE_PATH):
            try:
                saved = json.load(open(BLE_DEVICE_PATH, "r", encoding="utf-8"))
                self.device_addr = saved.get("address")
                self.device_name = saved.get("name")
            except Exception:
                pass

    def info(self) -> dict:
        now = time.monotonic()
        squelch_open = (now - self.last_frame_ts) < 0.35 if self.last_frame_ts else False
        if not squelch_open and self.last_frame_ts and (now - self.last_frame_ts) > 0.5:
            self.capturing = False
        return {
            "bleak_available": BLEAK_AVAILABLE,
            "connected": self.connected,
            "connecting": self.connecting,
            "device_name": self.device_name,
            "device_addr": self.device_addr,
            "last_error": self.last_error,
            "frames_rx": self.frames_rx,
            "frames_dropped": self.frames_dropped,
            "audio_on": self.audio_on,
            "capturing": squelch_open,
            "hooked": self.hooked,
            "radio_sent": self.radio_sent,
            "radio_dropped": self.radio_dropped,
            "audio_level": self.audio_level if squelch_open else 0,
            "squelch_open": squelch_open,
            "recording_active": len(self._rec_buf) > 0,
            "subscribers": len(self.subscribers),
        }

    def subscribe(self) -> queue.Queue:
        with self.sub_lock:
            if len(self.subscribers) >= MAX_AUDIO_SUBSCRIBERS:
                raise RuntimeError("音频订阅连接数已达上限")
            q = queue.Queue(maxsize=64)
            self.subscribers.add(q)
            return q

    def unsubscribe(self, q: queue.Queue):
        with self.sub_lock:
            self.subscribers.discard(q)

    def _broadcast_pcm(self, pcm: bytes):
        with self.sub_lock:
            dead = []
            for q in self.subscribers:
                try:
                    if q.full():
                        q.get_nowait()
                    q.put_nowait(pcm)
                except Exception:
                    dead.append(q)
            for q in dead:
                self.subscribers.discard(q)

    @staticmethod
    def _enforce_recordings_quota():
        try:
            files = []
            total = 0
            for name in os.listdir(RECORDINGS_DIR):
                if name.endswith(".wav"):
                    p = os.path.join(RECORDINGS_DIR, name)
                    st = os.stat(p)
                    files.append((st.st_mtime, p, st.st_size))
                    total += st.st_size
            files.sort()  # oldest first
            while len(files) > MAX_REC_FILES or total > MAX_REC_TOTAL_BYTES:
                if not files:
                    break
                _, old_p, sz = files.pop(0)
                os.remove(old_p)
                total -= sz
        except Exception:
            pass

    def _flush_recording(self):
        try:
            if len(self._rec_buf) >= 12800:
                ts = datetime.fromtimestamp(self._rec_start).strftime("%Y%m%d-%H%M%S")
                t = self._rec_tuned or self.state.tuned
                tag = re.sub(r"[^A-Za-z0-9._-]+", "_", f"{t['freq_mhz']:.3f}MHz_{t['mode']}")
                fname = f"rec_{ts}_{tag}.wav"
                path = os.path.join(RECORDINGS_DIR, fname)
                wav_bytes = build_wav_header(len(self._rec_buf), 8000) + bytes(self._rec_buf)
                atomic_write_bytes(path, wav_bytes, mode=0o600)
                dur = round(len(self._rec_buf) / 16000.0, 1)
                self.state.rf_log.append({
                    "ts_start": datetime.fromtimestamp(self._rec_start).strftime("%Y-%m-%d %H:%M:%S"),
                    "ts_end": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "duration_sec": dur,
                    "freq_mhz": t["freq_mhz"],
                    "mode": t["mode"],
                    "name": t.get("name", ""),
                    "peak_dbm": self.state.last_meter.get("vfo_a_dbm", ""),
                    "source": "ble_audio",
                    "battery_adc": self.state.last_bat.get("adc", ""),
                    "recording": fname,
                })
                self._enforce_recordings_quota()
        except Exception as exc:
            self.last_error = f"保存录音失败: {exc}"
        finally:
            self._rec_buf.clear()

    def _handle_notify(self, _sender, data: bytearray):
        self._rx_buf.extend(data)
        while True:
            idx = self._rx_buf.find(b"\xab\xcd")
            if idx < 0:
                if len(self._rx_buf) > 1:
                    self._rx_buf = self._rx_buf[-1:]
                return
            if len(self._rx_buf) < idx + 4:
                return
            n = struct.unpack_from("<H", self._rx_buf, idx + 2)[0]
            if n == 0 or n > 512:
                del self._rx_buf[:idx + 2]
                continue
            if len(self._rx_buf) < idx + 8 + n:
                return
            if self._rx_buf[idx + 6 + n] != 0xDC or self._rx_buf[idx + 7 + n] != 0xBA:
                del self._rx_buf[:idx + 2]
                continue

            raw_and_crc = bytes(self._rx_buf[idx + 4:idx + 6 + n])
            raw_payload = raw_and_crc[:n]
            trail_crc = struct.unpack_from("<H", raw_and_crc, n)[0]

            payload = None
            if crc16_8408(raw_payload) == trail_crc:
                payload = raw_payload
            else:
                dec = xor16(raw_and_crc)
                dec_pay = dec[:n]
                dec_crc = struct.unpack_from("<H", dec, n)[0]
                if dec_crc in (crc16_8408(dec_pay), crc16_xmodem(dec_pay)):
                    payload = dec_pay

            if not payload or len(payload) < 4:
                del self._rx_buf[:idx + 2]
                continue
            del self._rx_buf[:idx + 8 + n]

            cmd_id = struct.unpack_from("<H", payload, 0)[0]
            if cmd_id == ID_AUDIO_REP and len(payload) >= 14:
                st = payload[4]
                on, cap, _seq, _wait, r_drop, r_sent, hooked = struct.unpack_from("<BBBBHHB", payload, 5)
                self._ack_status = st
                self.audio_on = bool(on)
                self.capturing = bool(cap)
                self.radio_dropped = r_drop
                self.radio_sent = r_sent
                self.hooked = bool(hooked)
                if self._ack_event is not None:
                    self._ack_event.set()
            elif cmd_id == ID_AUDIO_DATA and len(payload) >= 169:
                seq, _flags, pred, index = struct.unpack_from("<BBhB", payload, 4)
                if self.last_seq is not None and ((self.last_seq + 1) & 0xFF) != seq:
                    self.frames_dropped += (seq - self.last_seq - 1) & 0xFF
                self.last_seq = seq
                self.frames_rx += 1
                self.audio_on = True
                self.capturing = True
                self.last_frame_ts = time.monotonic()

                pcm = decode_ima_adpcm(pred, index, payload[9:169])
                samples = struct.unpack("<320h", pcm)
                rms = math.sqrt(sum(s * s for s in samples) / 320.0)
                self.audio_level = min(100, max(1, int(rms / 90.0))) if rms > 15 else 0
                self._broadcast_pcm(pcm)

                if not self._rec_buf:
                    self._rec_start = time.time()
                    self._rec_tuned = dict(self.state.tuned)
                self._rec_buf.extend(pcm)
                if len(self._rec_buf) >= MAX_REC_BYTES:
                    self._flush_recording()

    @staticmethod
    def _release_stale_bluez(target_addr: str | None = None):
        """Release any lingering BlueZ connection to a UV-K10 device so advertising resumes."""
        try:
            out = subprocess.check_output(
                ["bluetoothctl", "devices", "Connected"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3.0,
            )
            for line in out.splitlines():
                parts = line.strip().split(None, 2)
                if len(parts) >= 2 and parts[0] == "Device":
                    mac = parts[1]
                    name = parts[2] if len(parts) > 2 else ""
                    if (target_addr and mac.upper() == target_addr.upper()) or name.startswith("UV-K10"):
                        subprocess.run(
                            ["bluetoothctl", "disconnect", mac],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            timeout=4.0,
                        )
        except Exception:
            pass

    def start(self, addr: str | None = None):
        if not BLEAK_AVAILABLE:
            raise RuntimeError("主机未安装 bleak 蓝牙库")
        if addr is not None and not re.match(r"^[0-9A-Fa-f]{2}(:[0-9A-Fa-f]{2}){5}$", addr):
            raise ValueError("蓝牙 MAC 地址格式无效")
        with self._lifecycle_lock:
            if self.connected or self.connecting:
                return
            if self.thread and self.thread.is_alive():
                return
            self._gen += 1
            gen = self._gen
            self.last_error = None
            self._stop_requested = False
            self.audio_on = False
            self.capturing = False
            self.audio_level = 0
            self.connecting = True
            self.thread = threading.Thread(target=self._run_thread, args=(addr, gen), daemon=True)
            self.thread.start()

    def stop(self):
        with self._lifecycle_lock:
            self._stop_requested = True
            lp = self.loop
            ev = self.stop_event
            th = self.thread
        if lp and ev and not lp.is_closed():
            try:
                lp.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass
        if th and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=4.0)

    def _run_thread(self, target_addr: str | None, gen: int):
        asyncio.run(self._async_worker(target_addr, gen))

    async def _async_worker(self, target_addr: str | None, gen: int):
        loop = asyncio.get_running_loop()
        stop_ev = asyncio.Event()
        with self._lifecycle_lock:
            if self._gen != gen:
                return
            self.loop = loop
            self.stop_event = stop_ev
            if self._stop_requested:
                stop_ev.set()

        try:
            addr = target_addr or self.device_addr
            reconnect_failures = 0
            while not stop_ev.is_set() and not self._stop_requested and self._gen == gen:
                try:
                    with self._lifecycle_lock:
                        if self._gen != gen:
                            return
                        self.connected = False
                        self.connecting = True
                        self.audio_on = False
                        self.capturing = False
                        self.audio_level = 0

                    dev = None
                    if addr:
                        dev = await BleakScanner.find_device_by_address(addr, timeout=5.0)
                    if not dev and not target_addr:
                        dev = await BleakScanner.find_device_by_filter(
                            lambda d, a: (a.local_name or d.name or "").startswith("UV-K10"),
                            timeout=7.0,
                        )
                    if not dev:
                        await asyncio.to_thread(self._release_stale_bluez, addr)
                        raise RuntimeError("未扫描到 UV-K10 蓝牙（请在电台长按侧键2 或 MENU -> GNSS/BLE -> BLE 设为 ON）")

                    addr = dev.address
                    self.device_name = dev.name or "UV-K10"
                    self.device_addr = dev.address
                    try:
                        atomic_write_json(BLE_DEVICE_PATH, {"address": self.device_addr, "name": self.device_name})
                    except Exception:
                        pass
                    self._rx_buf.clear()
                    self.last_seq = None

                    async with BleakClient(dev, timeout=12.0) as client:
                        if stop_ev.is_set():
                            return
                        await client.start_notify(BLE_NOTIFY_UUID, self._handle_notify)
                        await asyncio.sleep(0.5)

                        cmd_on = make_plain_k10_packet(struct.pack("<HHB", ID_AUDIO_CMD, 1, 1))
                        enabled = False
                        for _ack_try in range(3):
                            if stop_ev.is_set():
                                break
                            self._ack_status = None
                            self._ack_event = asyncio.Event()
                            await client.write_gatt_char(BLE_WRITE_UUID, cmd_on, response=True)
                            try:
                                await asyncio.wait_for(self._ack_event.wait(), timeout=1.2)
                                if self._ack_status == 0 and self.audio_on:
                                    enabled = True
                                    break
                            except asyncio.TimeoutError:
                                pass
                            await asyncio.sleep(0.35)

                        if not enabled and not stop_ev.is_set():
                            raise RuntimeError("电台未确认开启蓝牙音频 (0x07E1)，请确认电台处于开机接收状态后重试")

                        reconnect_failures = 0
                        with self._lifecycle_lock:
                            if self._gen != gen:
                                return
                            self.connected = True
                            self.connecting = False
                            self.last_error = None

                        while not stop_ev.is_set() and client.is_connected:
                            try:
                                await asyncio.wait_for(stop_ev.wait(), timeout=0.25)
                            except asyncio.TimeoutError:
                                pass
                            if self._rec_buf and self.last_frame_ts and (time.monotonic() - self.last_frame_ts) > 2.0:
                                self._flush_recording()

                        try:
                            if client.is_connected:
                                cmd_off = make_plain_k10_packet(struct.pack("<HHB", ID_AUDIO_CMD, 1, 0))
                                await asyncio.wait_for(
                                    client.write_gatt_char(BLE_WRITE_UUID, cmd_off, response=False),
                                    timeout=1.5,
                                )
                        except Exception:
                            pass

                        if stop_ev.is_set() or self._stop_requested or self._gen != gen:
                            return

                        raise RuntimeError("蓝牙连接意外断开")
                except Exception as exc:
                    if stop_ev.is_set() or self._stop_requested or self._gen != gen:
                        return
                    reconnect_failures += 1
                    self._flush_recording()
                    with self._lifecycle_lock:
                        if self._gen != gen:
                            return
                        self.connected = False
                        self.audio_on = False
                        self.capturing = False
                        self.audio_level = 0
                    if reconnect_failures > 5:
                        with self._lifecycle_lock:
                            if self._gen == gen:
                                self.connecting = False
                        raise exc
                    delay = (1.5, 1.5, 3.0, 5.0, 5.0)[min(reconnect_failures - 1, 4)]
                    with self._lifecycle_lock:
                        if self._gen == gen:
                            self.connecting = True
                            self.last_error = f"蓝牙意外断开，正在第 {reconnect_failures}/5 次自动重连..."
                    await asyncio.to_thread(self._release_stale_bluez, addr)
                    try:
                        await asyncio.wait_for(stop_ev.wait(), timeout=delay)
                    except asyncio.TimeoutError:
                        pass
        except Exception as exc:
            with self._lifecycle_lock:
                if self._gen == gen and not self._stop_requested:
                    self.last_error = str(exc)
        finally:
            self._flush_recording()
            with self._lifecycle_lock:
                if self._gen == gen:
                    self.connected = False
                    self.connecting = False
                    self.audio_on = False
                    self.capturing = False
                    self.audio_level = 0
                    self.loop = None
                    self.stop_event = None
                    self.thread = None


class RadioState:
    def __init__(self):
        ensure_private_dir(DATA_ROOT)
        self.lock = threading.Lock()
        self._mode_lock = threading.Lock()
        self._tune_gen = 0
        self.fw_version = None
        self.apps = []
        self.tuned = {"freq_mhz": 144.6400, "mode": "FM", "sq": 1, "name": "APRS-CN"}
        self.last_meter = {"rssi": 0, "noise": 0, "glitch": 0, "vfo_a_dbm": -130, "vfo_b_dbm": -130}
        self.last_bat = {"adc": 0, "est_voltage": 0.0}
        self._last_bat_read_t = 0.0
        self.last_refresh = None

        self.station = dict(DEFAULT_STATION)
        if os.path.exists(STATION_CONFIG_PATH):
            try:
                self.station = json.load(open(STATION_CONFIG_PATH, "r", encoding="utf-8"))
            except Exception:
                pass

        self.aprs_raw_records = []
        self.aprs_last_sync = None
        self.live_aprs_records = collections.deque(maxlen=100)
        if os.path.exists(APRS_CACHE_PATH):
            try:
                cached = json.load(open(APRS_CACHE_PATH, "r", encoding="utf-8"))
                self.aprs_raw_records = cached.get("records", [])
                self.aprs_last_sync = cached.get("last_sync")
            except Exception:
                pass

        self.rf_log = RfActivityLogger()
        self.ble = BleAudioManager(self)
        self.radar = RadarScanner(self)
        self.watcher = SingleFreqWatcher(self)
        self.tle_store = TleStore(TLE_CACHE_PATH)
        self.doppler = SatelliteDopplerTracker(self, self.tle_store)
        self.decoder = DigitalDecoderManager(self)
        self.sstv = SstvEngine(SSTV_DIR, SSTV_META_PATH)
        self.aprs_is = AprsIsWatcher(self)
        self.sondes = SondeHubClient()
        self._test_sq_token = 0
        self._test_sq_orig = None

    def add_live_aprs(self, parsed: dict):
        with self._mode_lock:
            self.live_aprs_records.append(parsed)

    @property
    def tune_gen(self) -> int:
        with self.lock:
            return self._tune_gen

    def _set_tuned_locked(self, freq_mhz: float, mode: str, sq: int, name: str) -> int:
        self.tuned = {
            "freq_mhz": round(float(freq_mhz), 5),
            "mode": mode,
            "sq": max(0, min(9, int(sq))),
            "name": name,
        }
        self._tune_gen += 1
        return self._tune_gen

    def _stop_conflicting_workers(self, *, keep_radar: bool = False, keep_watcher: bool = False, keep_doppler: bool = False):
        if not keep_radar and self.radar.running:
            self.radar.stop(restore=False)
        if not keep_watcher and self.watcher.running:
            self.watcher.stop()
        if not keep_doppler and self.doppler.running:
            self.doppler.stop(restore=False)
        self._test_sq_token += 1
        self._test_sq_orig = None

    def start_radar(self, profile_id: str = "general_mix", threshold_db: int = 8, auto_hold: bool = True) -> dict:
        with self._mode_lock:
            self._stop_conflicting_workers(keep_radar=True)
            self.radar.start(profile_id, threshold_db, auto_hold)
            return self.radar.snapshot()

    def stop_radar(self) -> dict:
        with self._mode_lock:
            self.radar.stop(restore=True)
            return self.radar.snapshot()

    def start_watcher(self, threshold_dbm: int = -95) -> dict:
        with self._mode_lock:
            self._stop_conflicting_workers(keep_watcher=True)
            self.watcher.start(threshold_dbm)
            return self.watcher.snapshot()

    def stop_watcher(self) -> dict:
        with self._mode_lock:
            self.watcher.stop()
            return self.watcher.snapshot()

    def start_doppler(self, sat_id: str, sq: int = 1) -> dict:
        sat = SAT_BY_ID.get(sat_id)
        if not sat:
            raise ValueError(f"未知卫星 ID: {sat_id}")
        sr = self.tle_store.get_satrec(int(sat["norad"]))
        with self._mode_lock:
            self._stop_conflicting_workers(keep_doppler=True)
            self.doppler.start(sat_id, sq, sr=sr)
            return self.doppler.snapshot()

    def stop_doppler(self) -> dict:
        with self._mode_lock:
            self.doppler.stop(restore=True)
            return self.doppler.snapshot()

    def tune_from_worker(self, freq_mhz: float, mode: str, sq: int, name: str) -> int:
        safe_mode = validate_mode(mode)
        safe_name = sanitize_channel_name(name, f"{freq_mhz:.4f}")
        with self.lock:
            port = find_port()
            if not port:
                raise FileNotFoundError("未检测到电台串口")
            with F4HWNSerialClient(port) as cli:
                cli.live_tune(freq_mhz, safe_mode, sq, 0)
            return self._set_tuned_locked(float(freq_mhz), safe_mode, int(sq), safe_name)

    def restore_if_idle(self, orig_tuned: dict, expected_tune_gen: int | None = None):
        if self.radar.running or self.doppler.running:
            return
        with self.lock:
            if expected_tune_gen is not None and self._tune_gen != expected_tune_gen:
                return
            port = find_port()
            if not port:
                return
            with F4HWNSerialClient(port) as cli:
                cli.live_tune(orig_tuned["freq_mhz"], orig_tuned["mode"], orig_tuned["sq"], 0)
            self.tuned = dict(orig_tuned)
            self._tune_gen += 1

    def test_squelch(self, seconds: float = 2.5) -> dict:
        dur = max(0.5, min(5.0, float(seconds)))
        with self._mode_lock:
            if self.radar.running or self.doppler.running:
                raise RuntimeError("雷达扫描或多普勒追星运行中会不断调频，请先停止后再使用单频试听")
            with self.lock:
                port = find_port()
                if not port:
                    raise FileNotFoundError("未检测到电台串口")
                freq_mhz = float(self.tuned["freq_mhz"])
                mode = self.tuned["mode"]
                with F4HWNSerialClient(port) as cli:
                    cli.live_tune(freq_mhz, mode, 0, 0)
                if self._test_sq_orig is None:
                    self._test_sq_orig = int(self.tuned.get("sq", 1)) or 1
                orig_sq = self._test_sq_orig
                self.tuned["sq"] = 0
                self._test_sq_token += 1
                tok = self._test_sq_token

        def _restore():
            time.sleep(dur)
            with self._mode_lock:
                if self._test_sq_token != tok or self.radar.running or self.doppler.running:
                    return
                self._test_sq_orig = None
                with self.lock:
                    p = find_port()
                    if p:
                        try:
                            with F4HWNSerialClient(p) as c:
                                c.live_tune(float(self.tuned["freq_mhz"]), self.tuned["mode"], orig_sq, 0)
                        except Exception:
                            pass
                    self.tuned["sq"] = orig_sq

        threading.Thread(target=_restore, daemon=True).start()
        return {"ok": True, "seconds": dur, "tuned": dict(self.tuned), "restore_sq": orig_sq}

    def set_station(self, lat: float, lon: float, label: str = "本地接收点") -> dict:
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError("经纬度超出合法范围")
        safe_label = sanitize_channel_name(label, "本地接收点")
        with self._mode_lock:
            self.station = {"lat": round(lat, 6), "lon": round(lon, 6), "label": safe_label}
            atomic_write_json(STATION_CONFIG_PATH, self.station, mode=0o600)
            return dict(self.station)

    def status(self, refresh: bool = False) -> dict:
        port = find_port()
        busy_bg = self.radar.running or self.watcher.running or self.doppler.running
        if port and not busy_bg and (refresh or self.fw_version is None):
            with self.lock:
                port = find_port()
                if port:
                    with F4HWNSerialClient(port) as cli:
                        self.fw_version = cli.hello_k5()
                        self.apps = cli.list_apps(32)
                        self.last_meter = cli.read_rssi()
                        self.last_bat = cli.read_battery()
                        self.last_refresh = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        return {
            "ok": True,
            "online": bool(port),
            "port": port,
            "firmware": self.fw_version,
            "apps": list(self.apps),
            "tuned": dict(self.tuned),
            "meter": dict(self.last_meter),
            "battery": dict(self.last_bat),
            "ble": self.ble.info(),
            "radar_running": self.radar.running,
            "watcher_running": self.watcher.running,
            "doppler_running": self.doppler.running,
            "decoder_running": self.decoder.running,
            "last_refresh": self.last_refresh,
        }

    def meter(self) -> dict:
        if self.radar.running or self.watcher.running or self.doppler.running:
            return {"ok": True, "meter": self.last_meter, "battery": self.last_bat, "ble": self.ble.info()}
        now_m = time.monotonic()
        read_bat = (not self.ble.info().get("squelch_open")) and (
            self._last_bat_read_t == 0.0 or (now_m - self._last_bat_read_t) >= 20.0
        )
        with self.lock:
            port = find_port()
            if not port:
                raise FileNotFoundError("未检测到电台串口")
            with F4HWNSerialClient(port) as cli:
                self.last_meter = cli.read_rssi()
                if read_bat:
                    self.last_bat = cli.read_battery()
                    self._last_bat_read_t = time.monotonic()
        return {"ok": True, "meter": self.last_meter, "battery": self.last_bat, "ble": self.ble.info()}

    def tune(self, freq_mhz: float, mode: str = "FM", sq: int = 1, name: str = "") -> dict:
        safe_mode = validate_mode(mode)
        safe_name = sanitize_channel_name(name, f"{float(freq_mhz):.4f} MHz")
        with self._mode_lock:
            self._stop_conflicting_workers()
            with self.lock:
                port = find_port()
                if not port:
                    raise FileNotFoundError("未检测到电台串口")
                with F4HWNSerialClient(port) as cli:
                    cli.live_tune(freq_mhz, safe_mode, sq, 0)
                    time.sleep(0.06)
                    self.last_meter = cli.read_rssi()
                self._set_tuned_locked(float(freq_mhz), safe_mode, int(sq), safe_name)
                self.last_refresh = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            return {"ok": True, "tuned": dict(self.tuned), "meter": dict(self.last_meter)}

    def scan(self, items: list) -> dict:
        if not items:
            raise ValueError("扫描列表为空")
        items = items[:40]
        results = []
        with self._mode_lock:
            self._stop_conflicting_workers()
            with self.lock:
                port = find_port()
                if not port:
                    raise FileNotFoundError("未检测到电台串口")
                orig = dict(self.tuned)
                with F4HWNSerialClient(port) as cli:
                    try:
                        for it in items:
                            f = float(it["freq_mhz"])
                            m = validate_mode(it.get("mode", "FM"))
                            n = sanitize_channel_name(it.get("name", f"{f:.3f}"), f"{f:.3f}")
                            cli.live_tune(f, m, 1, 0)
                            time.sleep(0.05)
                            meter = cli.read_rssi()
                            results.append({
                                "freq_mhz": round(f, 5),
                                "mode": m,
                                "name": n,
                                "dbm": meter["vfo_a_dbm"],
                                "rssi": meter["rssi"],
                                "noise": meter["noise"],
                            })
                    finally:
                        try:
                            cli.live_tune(orig["freq_mhz"], orig["mode"], orig["sq"], 0)
                        except Exception:
                            pass
        return {"ok": True, "results": results}

    def aprs_map(self, refresh: bool = False, include_is: bool = True) -> dict:
        if refresh:
            with self._mode_lock:
                self._stop_conflicting_workers()
                with self.lock:
                    port = find_port()
                    if not port:
                        raise FileNotFoundError("未检测到电台串口")
                    with F4HWNSerialClient(port) as cli:
                        self.aprs_raw_records = cli.read_aprs_logs_full(
                            self.station["lat"], self.station["lon"]
                        )
                        self.aprs_last_sync = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                    atomic_write_json(
                        APRS_CACHE_PATH,
                        {"last_sync": self.aprs_last_sync, "records": self.aprs_raw_records},
                        mode=0o600,
                    )

        with self._mode_lock:
            combined = list(self.aprs_raw_records)
            seen = {(r.get("src"), r.get("info")) for r in combined}
            for lr in self.live_aprs_records:
                if (lr.get("src"), lr.get("info")) not in seen:
                    combined.append(lr)
                    seen.add((lr.get("src"), lr.get("info")))
            home = dict(self.station)
            sync_ts = self.aprs_last_sync

        is_stations = self.aprs_is.get_stations_list() if include_is else []
        res = enrich_aprs_records(combined, home["lat"], home["lon"], aprs_is_stations=is_stations)
        res["ok"] = True
        res["home"] = home
        res["last_sync"] = sync_ts
        res["aprs_is_status"] = self.aprs_is.snapshot()
        return res


STATE = RadioState()


def _collect_allowed_hosts() -> set:
    hosts = {"localhost", "127.0.0.1", "[::1]", socket.gethostname().lower()}
    hosts.add(f"{socket.gethostname().lower()}.local")
    extra = os.environ.get("K10_ALLOWED_HOSTS", "")
    for item in extra.split(","):
        if item.strip():
            hosts.add(item.strip().lower())
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            hosts.add(info[4][0].lower())
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 80))
            hosts.add(s.getsockname()[0].lower())
        finally:
            s.close()
    except Exception:
        pass
    return hosts


ALLOWED_HOSTS = _collect_allowed_hosts()
API_TOKEN = os.environ.get("K10_API_TOKEN", "")


def _is_host_allowed(host_hdr: str) -> bool:
    if not host_hdr:
        return False
    h = host_hdr.strip().lower()
    if h.startswith("["):
        host_only = h.split("]", 1)[0] + "]"
    elif ":" in h:
        host_only = h.rsplit(":", 1)[0]
    else:
        host_only = h
    if host_only in ALLOWED_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host_only.strip("[]"))
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


def _load_html_with_csp() -> tuple[bytes, str]:
    with open(os.path.join(STATIC_DIR, "index.html"), "rb") as f:
        data = f.read()
    text = data.decode("utf-8", "replace")
    hashes = []
    for m in re.finditer(r"<script>([\s\S]*?)</script>", text):
        digest = hashlib.sha256(m.group(1).encode("utf-8")).digest()
        hashes.append("'sha256-" + base64.b64encode(digest).decode("ascii") + "'")
    script_src = " ".join(["'self'"] + hashes) if hashes else "'self'"
    csp = (
        f"default-src 'self'; "
        f"script-src {script_src}; "
        f"style-src 'self' 'unsafe-inline'; "
        f"img-src 'self' https://*.is.autonavi.com data: blob:; "
        f"media-src 'self' blob:; "
        f"connect-src 'self'; "
        f"object-src 'none'; "
        f"frame-ancestors 'none'; "
        f"base-uri 'self'"
    )
    return data, csp


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def setup(self):
        super().setup()
        try:
            self.request.settimeout(15.0)
        except Exception:
            pass

    def handle(self):
        if not _CONN_SEM.acquire(blocking=False):
            try:
                self.send_response(HTTPStatus.SERVICE_UNAVAILABLE)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()
                self.close_connection = True
            except Exception:
                pass
            return
        try:
            super().handle()
        finally:
            _CONN_SEM.release()

    def _send_sec_headers(self, csp: str | None = None):
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if csp:
            self.send_header("Content-Security-Policy", csp)

    def _send_json(self, obj, code=HTTPStatus.OK):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._send_sec_headers()
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, max_bytes: int = MAX_JSON_BODY) -> bytes:
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            raise ValueError("非法的 Content-Length")
        if length < 0 or length > max_bytes:
            raise OverflowError(f"请求体大小超出限制 ({max_bytes} B)")
        return self.rfile.read(length) if length > 0 else b""

    def _read_json(self) -> dict:
        ctype = (self.headers.get("Content-Type") or "").lower()
        if "application/json" not in ctype:
            raise PermissionError("仅接受 application/json 请求体")
        raw = self._read_body(MAX_JSON_BODY)
        if not raw:
            return {}
        return json.loads(raw.decode("utf-8"))

    def _check_request_guards(self, is_write: bool) -> bool:
        host_hdr = self.headers.get("Host", "")
        if not _is_host_allowed(host_hdr):
            self._send_json({"ok": False, "error": "禁止非法 Host 头访问"}, HTTPStatus.FORBIDDEN)
            return False

        req_path = urlparse(self.path).path
        if API_TOKEN and not (not is_write and req_path in ("/", "/index.html")):
            tok = self.headers.get("X-K10-Token", "")
            if not hmac.compare_digest(tok.encode("utf-8"), API_TOKEN.encode("utf-8")):
                self._send_json({"ok": False, "error": "缺少或无效访问令牌"}, HTTPStatus.FORBIDDEN)
                return False

        if is_write:
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").lower()
            if sec_site and sec_site not in ("same-origin", "none"):
                self._send_json({"ok": False, "error": "拦截跨站写请求 (Sec-Fetch-Site)"}, HTTPStatus.FORBIDDEN)
                return False
            origin = self.headers.get("Origin")
            if origin:
                op = urlparse(origin)
                if op.netloc.lower() != host_hdr.strip().lower():
                    self._send_json({"ok": False, "error": "拦截跨源写请求 (Origin Mismatch)"}, HTTPStatus.FORBIDDEN)
                    return False
        return True

    def _serve_file_stream(self, fpath: str, content_type: str):
        size = os.path.getsize(fpath)
        range_hdr = self.headers.get("Range")
        start, end = 0, size - 1
        status = HTTPStatus.OK

        if range_hdr and range_hdr.startswith("bytes="):
            spec = range_hdr[6:].split(",", 1)[0].strip()
            if "-" in spec:
                s_str, e_str = spec.split("-", 1)
                try:
                    if s_str:
                        start = int(s_str)
                        end = min(size - 1, int(e_str)) if e_str else (size - 1)
                    elif e_str:
                        suffix = int(e_str)
                        if suffix <= 0 or size == 0:
                            start, end = size, -1
                        else:
                            start = max(0, size - suffix)
                            end = size - 1
                    else:
                        start, end = size, -1
                except ValueError:
                    start, end = size, -1
                if 0 <= start <= end < size:
                    status = HTTPStatus.PARTIAL_CONTENT
                else:
                    self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

        length = max(0, end - start + 1)
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self._send_sec_headers()
        self.end_headers()

        with open(fpath, "rb") as f:
            f.seek(start)
            rem = length
            while rem > 0:
                chunk = f.read(min(65536, rem))
                if not chunk:
                    break
                self.wfile.write(chunk)
                rem -= len(chunk)

    def do_GET(self):
        if not self._check_request_guards(is_write=False):
            return
        parsed = urlparse(self.path)
        qs = parse_qs(parsed.query)
        refresh = qs.get("refresh", ["0"])[0] == "1"

        try:
            if parsed.path in ("/", "/index.html"):
                data, csp = _load_html_with_csp()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                self._send_sec_headers(csp=csp)
                self.end_headers()
                self.wfile.write(data)
                return

            if parsed.path == "/api/status":
                self._send_json(STATE.status(refresh=refresh))
                return

            if parsed.path == "/api/meter":
                self._send_json(STATE.meter())
                return

            if parsed.path == "/api/presets":
                self._send_json({"ok": True, "presets": PRESETS})
                return

            if parsed.path == "/api/station":
                self._send_json({"ok": True, "station": STATE.station})
                return

            if parsed.path == "/api/aprs/map":
                include_is = qs.get("aprs_is", ["1"])[0] != "0"
                self._send_json(STATE.aprs_map(refresh=False, include_is=include_is))
                return

            if parsed.path == "/api/aprs":
                data = STATE.aprs_map(refresh=False, include_is=False)
                self._send_json({"ok": True, "logs": data["records"], "last_sync": data["last_sync"]})
                return

            if parsed.path == "/api/rflog":
                res = STATE.rf_log.list_entries()
                res["ok"] = True
                self._send_json(res)
                return

            if parsed.path == "/api/rflog/export.csv":
                raw = STATE.rf_log.export_csv()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="k10pro_rf_audit.csv"')
                self.send_header("Content-Length", str(len(raw)))
                self._send_sec_headers()
                self.end_headers()
                self.wfile.write(raw)
                return

            if parsed.path == "/api/watcher/state":
                st = STATE.watcher.snapshot()
                st["ok"] = True
                self._send_json(st)
                return

            if parsed.path == "/api/radar/profiles":
                profiles = [
                    {"id": v["id"], "title": v["title"], "count": len(v["points"])}
                    for v in RADAR_PROFILES.values()
                ]
                self._send_json({"ok": True, "profiles": profiles})
                return

            if parsed.path == "/api/radar/state":
                snap = STATE.radar.snapshot()
                snap["ok"] = True
                snap["tuned"] = dict(STATE.tuned)
                self._send_json(snap)
                return

            if parsed.path == "/api/ble/status":
                self._send_json({"ok": True, "ble": STATE.ble.info()})
                return

            if parsed.path == "/api/recordings":
                ensure_private_dir(RECORDINGS_DIR)
                files = []
                for name in sorted(os.listdir(RECORDINGS_DIR), reverse=True):
                    if name.endswith(".wav"):
                        p = os.path.join(RECORDINGS_DIR, name)
                        st = os.stat(p)
                        dur = max(0.0, (st.st_size - 44) / 16000.0)
                        files.append({"name": name, "bytes": st.st_size, "duration_sec": round(dur, 1)})
                self._send_json({"ok": True, "recordings": files[:50]})
                return

            if parsed.path.startswith("/api/recordings/"):
                fname = os.path.basename(unquote(parsed.path[len("/api/recordings/"):]))
                fpath = os.path.realpath(os.path.join(RECORDINGS_DIR, fname))
                base_real = os.path.realpath(RECORDINGS_DIR)
                if not fname.endswith(".wav") or not fpath.startswith(base_real + os.sep) or not os.path.isfile(fpath):
                    self._send_json({"ok": False, "error": "录音文件不存在"}, HTTPStatus.NOT_FOUND)
                    return
                self._serve_file_stream(fpath, "audio/wav")
                return

            if parsed.path == "/api/audio/pcm":
                try:
                    q = STATE.ble.subscribe()
                except RuntimeError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                self.close_connection = True
                try:
                    self.request.settimeout(5.0)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self.send_header("X-Sample-Rate", "8000")
                    self.send_header("X-Channels", "1")
                    self.send_header("X-Sample-Format", "s16le")
                    self._send_sec_headers()
                    self.end_headers()
                    self.wfile.flush()
                    keepalive_silence = b"\x00" * 320
                    while True:
                        try:
                            pcm = q.get(timeout=0.20)
                        except queue.Empty:
                            pcm = keepalive_silence
                        self.wfile.write(pcm)
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    STATE.ble.unsubscribe(q)
                return

            if parsed.path == "/api/audio/stream":
                try:
                    q = STATE.ble.subscribe()
                except RuntimeError as exc:
                    self._send_json({"ok": False, "error": str(exc)}, HTTPStatus.SERVICE_UNAVAILABLE)
                    return
                self.close_connection = True
                try:
                    self.request.settimeout(5.0)
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Connection", "close")
                    self._send_sec_headers()
                    self.end_headers()
                    self.wfile.write(build_wav_header(0x7FFFFFF0, 8000))
                    self.wfile.flush()
                    silence = b"\x00" * 640
                    while True:
                        try:
                            pcm = q.get(timeout=0.04)
                        except queue.Empty:
                            pcm = silence
                        self.wfile.write(pcm)
                        self.wfile.flush()
                except OSError:
                    pass
                finally:
                    STATE.ble.unsubscribe(q)
                return

            if parsed.path == "/api/sat/status":
                home = STATE.station
                res = STATE.tle_store.live_status(home["lat"], home["lon"])
                res["ok"] = True
                res["doppler"] = STATE.doppler.snapshot()
                res["tuned"] = dict(STATE.tuned)
                self._send_json(res)
                return

            if parsed.path == "/api/sat/passes":
                home = STATE.station
                hours = int(qs.get("hours", ["24"])[0])
                min_el = float(qs.get("min_el", ["10"])[0])
                passes = STATE.tle_store.predict_passes(home["lat"], home["lon"], hours=hours, min_el=min_el)
                self._send_json({"ok": True, "passes": passes, "doppler": STATE.doppler.snapshot()})
                return

            if parsed.path == "/api/decoder/status":
                snap = STATE.decoder.snapshot()
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/sstv/gallery":
                self._send_json({"ok": True, "items": STATE.sstv.list_gallery()})
                return

            if parsed.path.startswith("/api/sstv/image/"):
                fname = os.path.basename(unquote(parsed.path[len("/api/sstv/image/"):]))
                fpath = os.path.realpath(os.path.join(SSTV_DIR, fname))
                base_real = os.path.realpath(SSTV_DIR)
                if not fname.endswith(".png") or not fpath.startswith(base_real + os.sep) or not os.path.isfile(fpath):
                    self._send_json({"ok": False, "error": "图片不存在"}, HTTPStatus.NOT_FOUND)
                    return
                self._serve_file_stream(fpath, "image/png")
                return

            if parsed.path == "/api/aprs_is/status":
                st = STATE.aprs_is.snapshot()
                st["ok"] = True
                self._send_json(st)
                return

            if parsed.path == "/api/sondes/nearby":
                home = STATE.station
                res = STATE.sondes.fetch_nearby(home["lat"], home["lon"], force=refresh)
                self._send_json(res)
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"ok": False, "error": _sanitize_error_msg(str(exc))}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self):
        if not self._check_request_guards(is_write=True):
            return
        parsed = urlparse(self.path)
        try:
            if parsed.path == "/api/sstv/upload":
                ctype = (self.headers.get("Content-Type") or "").lower()
                if not any(x in ctype for x in ("audio/wav", "audio/x-wav", "application/octet-stream")):
                    raise PermissionError("上传 WAV 请使用 audio/wav 或 application/octet-stream")
                raw = self._read_body(MAX_WAV_UPLOAD)
                if len(raw) < 1000 or raw[:4] != b"RIFF":
                    raise ValueError("无效的 WAV 文件")
                qs = parse_qs(parsed.query)
                mode = qs.get("mode", ["auto"])[0]
                tmp_wav = os.path.join(SSTV_DIR, f"_upload_{os.getpid()}_{time.monotonic_ns()}.wav")
                try:
                    atomic_write_bytes(tmp_wav, raw, mode=0o600)
                    entry = STATE.sstv.decode_wav(tmp_wav, mode=mode, source_name="用户上传WAV")
                finally:
                    try:
                        if os.path.exists(tmp_wav):
                            os.remove(tmp_wav)
                    except OSError:
                        pass
                self._send_json({"ok": True, "item": entry})
                return

            b = self._read_json()

            if parsed.path == "/api/tune":
                res = STATE.tune(
                    float(b["freq_mhz"]),
                    b.get("mode", "FM"),
                    int(b.get("sq", 1)),
                    b.get("name", ""),
                )
                self._send_json(res)
                return

            if parsed.path == "/api/station":
                st = STATE.set_station(float(b["lat"]), float(b["lon"]), b.get("label", "本地接收点"))
                self._send_json({"ok": True, "station": st})
                return

            if parsed.path == "/api/aprs/sync":
                self._send_json(STATE.aprs_map(refresh=True, include_is=bool(b.get("aprs_is", True))))
                return

            if parsed.path == "/api/rflog/clear":
                STATE.rf_log.clear()
                self._send_json({"ok": True})
                return

            if parsed.path == "/api/watcher/start":
                st = STATE.start_watcher(int(b.get("threshold_dbm", -95)))
                st["ok"] = True
                self._send_json(st)
                return

            if parsed.path == "/api/watcher/stop":
                st = STATE.stop_watcher()
                st["ok"] = True
                self._send_json(st)
                return

            if parsed.path == "/api/scan":
                pid = b.get("preset_id")
                if pid:
                    pack = next((p for p in PRESETS if p["id"] == pid), None)
                    if not pack:
                        raise ValueError("未知预设包")
                    items = pack["channels"]
                else:
                    start = float(b["start_mhz"])
                    step_khz = float(b["step_khz"])
                    count = min(40, max(1, int(b.get("count", 20))))
                    mode = validate_mode(b.get("mode", "FM"))
                    items = [
                        {"freq_mhz": start + i * (step_khz / 1000.0), "mode": mode, "name": f"{start + i * (step_khz / 1000.0):.3f}"}
                        for i in range(count)
                    ]
                self._send_json(STATE.scan(items))
                return

            if parsed.path == "/api/radar/start":
                snap = STATE.start_radar(
                    b.get("profile_id", "general_mix"),
                    int(b.get("threshold_db", 8)),
                    bool(b.get("auto_hold", True)),
                )
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/radar/stop":
                snap = STATE.stop_radar()
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/radar/clear":
                STATE.radar.clear()
                snap = STATE.radar.snapshot()
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/ble/connect":
                STATE.ble.start(b.get("address"))
                self._send_json({"ok": True, "ble": STATE.ble.info()})
                return

            if parsed.path == "/api/ble/disconnect":
                STATE.ble.stop()
                self._send_json({"ok": True, "ble": STATE.ble.info()})
                return

            if parsed.path == "/api/audio/test_squelch":
                self._send_json(STATE.test_squelch(float(b.get("seconds", 2.5))))
                return

            if parsed.path == "/api/sat/tle/refresh":
                tles = STATE.tle_store.ensure_fresh(force=True)
                err = STATE.tle_store.last_error
                self._send_json({"ok": not bool(err), "tle_count": len(tles), "error": err})
                return

            if parsed.path == "/api/sat/doppler/start":
                snap = STATE.start_doppler(str(b["sat_id"]), int(b.get("sq", 1)))
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/sat/doppler/stop":
                snap = STATE.stop_doppler()
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/decoder/start":
                STATE.decoder.start()
                snap = STATE.decoder.snapshot()
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/decoder/stop":
                STATE.decoder.stop()
                snap = STATE.decoder.snapshot()
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/decoder/clear":
                STATE.decoder.clear()
                snap = STATE.decoder.snapshot()
                snap["ok"] = True
                self._send_json(snap)
                return

            if parsed.path == "/api/decoder/wav":
                fname = os.path.basename(str(b.get("filename", "")))
                fpath = os.path.realpath(os.path.join(RECORDINGS_DIR, fname))
                if not fname.endswith(".wav") or not fpath.startswith(os.path.realpath(RECORDINGS_DIR) + os.sep) or not os.path.isfile(fpath):
                    raise FileNotFoundError("录音文件不存在")
                lines = STATE.decoder.decode_wav_file(fpath, label=fname)
                self._send_json({"ok": True, "decoded_count": len(lines), "lines": lines})
                return

            if parsed.path == "/api/sstv/decode_recording":
                fname = os.path.basename(str(b.get("filename", "")))
                fpath = os.path.realpath(os.path.join(RECORDINGS_DIR, fname))
                if not fname.endswith(".wav") or not fpath.startswith(os.path.realpath(RECORDINGS_DIR) + os.sep) or not os.path.isfile(fpath):
                    raise FileNotFoundError("录音文件不存在")
                entry = STATE.sstv.decode_wav(fpath, mode=b.get("mode", "auto"), source_name=fname)
                self._send_json({"ok": True, "item": entry})
                return

            if parsed.path == "/api/sstv/selftest":
                entry = STATE.sstv.run_selftest()
                self._send_json({"ok": True, "item": entry})
                return

            if parsed.path == "/api/aprs_is/start":
                STATE.aprs_is.start()
                st = STATE.aprs_is.snapshot()
                st["ok"] = True
                self._send_json(st)
                return

            if parsed.path == "/api/aprs_is/stop":
                STATE.aprs_is.stop()
                st = STATE.aprs_is.snapshot()
                st["ok"] = True
                self._send_json(st)
                return

            self._send_json({"ok": False, "error": "Not found"}, HTTPStatus.NOT_FOUND)
        except OverflowError as exc:
            self._send_json({"ok": False, "error": _sanitize_error_msg(str(exc))}, HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
        except PermissionError as exc:
            self._send_json({"ok": False, "error": _sanitize_error_msg(str(exc))}, HTTPStatus.FORBIDDEN)
        except Exception as exc:
            self._send_json({"ok": False, "error": _sanitize_error_msg(str(exc))}, HTTPStatus.BAD_REQUEST)


def main():
    parser = argparse.ArgumentParser(description="K10 Pro Studio v4.0")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    srv.daemon_threads = True
    print(f"K10 Pro Studio v4.0 listening on http://{args.host}:{args.port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
