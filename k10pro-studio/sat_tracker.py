#!/usr/bin/env python3
"""
Satellite pass predictor, Skyplot trajectory builder, and live Doppler tracker
using CelesTrak TLE + sgp4 for K10 Pro Studio v4.0.
"""

import json
import math
import os
import threading
import time
import urllib.request
from datetime import datetime, timezone

from sgp4.api import Satrec, jday

from k10_proto import atomic_write_json

CELESTRAK_URLS = (
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=amateur&FORMAT=tle",
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=weather&FORMAT=tle",
)

SAT_CATALOG = [
    {"id": "iss_voice", "norad": 25544, "name": "ISS 空间站语音", "freq_mhz": 145.8000, "mode": "FM", "kind": "语音/SSTV"},
    {"id": "iss_aprs", "norad": 25544, "name": "ISS 空间站 APRS", "freq_mhz": 145.8250, "mode": "FM", "kind": "APRS信标"},
    {"id": "iss_repeater", "norad": 25544, "name": "ISS 跨段语音中继", "freq_mhz": 437.8000, "mode": "FM", "kind": "FM中继下行"},
    {"id": "so50", "norad": 27607, "name": "SO-50 业余卫星", "freq_mhz": 436.7950, "mode": "FM", "kind": "FM语音中继"},
    {"id": "ao91", "norad": 43017, "name": "AO-91 业余卫星", "freq_mhz": 145.9600, "mode": "FM", "kind": "FM语音中继"},
    {"id": "noaa15", "norad": 25338, "name": "NOAA-15 气象卫星", "freq_mhz": 137.6200, "mode": "FM", "kind": "APT气象云图"},
    {"id": "noaa18", "norad": 28654, "name": "NOAA-18 气象卫星", "freq_mhz": 137.9125, "mode": "FM", "kind": "APT气象云图"},
    {"id": "noaa19", "norad": 33591, "name": "NOAA-19 气象卫星", "freq_mhz": 137.1000, "mode": "FM", "kind": "APT气象云图"},
]

SAT_BY_ID = {s["id"]: s for s in SAT_CATALOG}
_OMEGA_EARTH = 7.2921150e-5
_SPEED_OF_LIGHT_KMS = 299792.458


def _parse_tle_text(text: str, out: dict):
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    i = 0
    while i + 2 < len(lines):
        if lines[i + 1].startswith("1 ") and lines[i + 2].startswith("2 "):
            l0, l1, l2 = lines[i], lines[i + 1], lines[i + 2]
            try:
                norad = int(l1[2:7].strip())
                out[str(norad)] = {"name": l0, "l1": l1, "l2": l2}
            except ValueError:
                pass
            i += 3
        else:
            i += 1


def _gmst_rad(jd: float, fr: float) -> float:
    tut1 = (jd + fr - 2451545.0) / 36525.0
    gmst_sec = (
        67310.54841
        + (876600.0 * 3600.0 + 8640184.812866) * tut1
        + 0.093104 * (tut1 ** 2)
        - 6.2e-6 * (tut1 ** 3)
    )
    deg = (gmst_sec % 86400.0) / 240.0
    return math.radians(deg)


def _observer_ecef(lat_deg: float, lon_deg: float, alt_km: float = 0.02):
    a = 6378.137
    f = 1.0 / 298.257223563
    e2 = f * (2.0 - f)
    lat = math.radians(lat_deg)
    lon = math.radians(lon_deg)
    sin_lat, cos_lat = math.sin(lat), math.cos(lat)
    sin_lon, cos_lon = math.sin(lon), math.cos(lon)
    n = a / math.sqrt(1.0 - e2 * sin_lat * sin_lat)
    rx = (n + alt_km) * cos_lat * cos_lon
    ry = (n + alt_km) * cos_lat * sin_lon
    rz = (n * (1.0 - e2) + alt_km) * sin_lat
    return (rx, ry, rz), lat, lon


def propagate_look(sat: Satrec, ts_unix: float, home_lat: float, home_lon: float, nominal_mhz: float) -> dict | None:
    dt = datetime.fromtimestamp(ts_unix, tz=timezone.utc)
    sec = dt.second + dt.microsecond / 1_000_000.0
    jd, fr = jday(dt.year, dt.month, dt.day, dt.hour, dt.minute, sec)
    err, r_teme, v_teme = sat.sgp4(jd, fr)
    if err != 0:
        return None

    gmst = _gmst_rad(jd, fr)
    cg, sg = math.cos(gmst), math.sin(gmst)

    xe = r_teme[0] * cg + r_teme[1] * sg
    ye = -r_teme[0] * sg + r_teme[1] * cg
    ze = r_teme[2]

    vxe = v_teme[0] * cg + v_teme[1] * sg + _OMEGA_EARTH * ye
    vye = -v_teme[0] * sg + v_teme[1] * cg - _OMEGA_EARTH * xe
    vze = v_teme[2]

    (ox, oy, oz), lat, lon = _observer_ecef(home_lat, home_lon)
    dx, dy, dz = xe - ox, ye - oy, ze - oz
    rng = math.sqrt(dx * dx + dy * dy + dz * dz)
    if rng < 1e-6:
        return None

    slat, clat = math.sin(lat), math.cos(lat)
    slon, clon = math.sin(lon), math.cos(lon)

    east = -slon * dx + clon * dy
    north = -slat * clon * dx - slat * slon * dy + clat * dz
    up = clat * clon * dx + clat * slon * dy + slat * dz

    el_deg = math.degrees(math.asin(max(-1.0, min(1.0, up / rng))))
    az_deg = (math.degrees(math.atan2(east, north)) + 360.0) % 360.0

    # Range rate in km/s (negative = approaching = positive Doppler shift)
    range_rate = (dx * vxe + dy * vye + dz * vze) / rng
    doppler_hz = -nominal_mhz * 1_000_000.0 * (range_rate / _SPEED_OF_LIGHT_KMS)
    corrected_mhz = nominal_mhz + doppler_hz / 1_000_000.0

    sub_lon = (math.degrees(math.atan2(ye, xe)) + 180.0) % 360.0 - 180.0
    sub_lat = math.degrees(math.atan2(ze, math.sqrt(xe * xe + ye * ye)))
    alt_km = math.sqrt(xe * xe + ye * ye + ze * ze) - 6371.0

    return {
        "az": round(az_deg, 1),
        "el": round(el_deg, 1),
        "range_km": round(rng, 1),
        "alt_km": round(alt_km, 1),
        "sub_lat": round(sub_lat, 2),
        "sub_lon": round(sub_lon, 2),
        "doppler_hz": int(round(doppler_hz)),
        "corrected_mhz": round(corrected_mhz, 5),
        "visible": el_deg >= 0.0,
    }


class TleStore:
    MAX_TLE_BYTES = 2 * 1024 * 1024
    FAIL_COOLDOWN_SEC = 180.0

    def __init__(self, cache_path: str):
        self.cache_path = cache_path
        self.lock = threading.Lock()
        self._fetch_lock = threading.Lock()
        self.tles = {}
        self.updated_ts = 0.0
        self._last_fail_ts = 0.0
        self.last_error = None
        if os.path.exists(cache_path):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                self.tles = data.get("tles", {})
                self.updated_ts = float(data.get("updated_ts", 0.0))
            except Exception:
                pass

    def ensure_fresh(self, force: bool = False) -> dict:
        with self.lock:
            now = time.time()
            if not force:
                if self.tles and (now - self.updated_ts) < 6 * 3600:
                    return dict(self.tles)
                if self._last_fail_ts and (now - self._last_fail_ts) < self.FAIL_COOLDOWN_SEC:
                    return dict(self.tles)

        with self._fetch_lock:
            with self.lock:
                now = time.time()
                if not force:
                    if self.tles and (now - self.updated_ts) < 6 * 3600:
                        return dict(self.tles)
                    if self._last_fail_ts and (now - self._last_fail_ts) < self.FAIL_COOLDOWN_SEC:
                        return dict(self.tles)

            new_tles = {}
            errs = []
            for url in CELESTRAK_URLS:
                try:
                    req = urllib.request.Request(url, headers={"User-Agent": "K10ProStudio/4.0"})
                    with urllib.request.urlopen(req, timeout=10.0) as r:
                        raw_bytes = r.read(self.MAX_TLE_BYTES + 1)
                    if len(raw_bytes) > self.MAX_TLE_BYTES:
                        raise OverflowError("TLE 响应超出 2 MB 限制")
                    txt = raw_bytes.decode("utf-8", "replace")
                    _parse_tle_text(txt, new_tles)
                except Exception as exc:
                    errs.append(f"{url}: {exc}")

            with self.lock:
                if new_tles:
                    self.tles.update(new_tles)
                    self.updated_ts = time.time()
                    self._last_fail_ts = 0.0
                    self.last_error = None
                    try:
                        atomic_write_json(self.cache_path, {
                            "updated_ts": self.updated_ts,
                            "updated_str": datetime.fromtimestamp(self.updated_ts).strftime("%Y-%m-%d %H:%M:%S"),
                            "tles": self.tles,
                        })
                    except Exception:
                        pass
                elif errs:
                    self._last_fail_ts = time.time()
                    self.last_error = "; ".join(errs)
                return dict(self.tles)

    def get_satrec(self, norad: int) -> Satrec | None:
        tles = self.ensure_fresh(force=False)
        entry = tles.get(str(norad))
        if not entry:
            return None
        return Satrec.twoline2rv(entry["l1"], entry["l2"])

    def live_status(self, home_lat: float, home_lon: float, ts_unix: float | None = None) -> dict:
        now = time.time() if ts_unix is None else ts_unix
        tles = self.ensure_fresh(force=False)
        items = []
        cache_by_norad = {}
        for sat_cfg in SAT_CATALOG:
            nid = sat_cfg["norad"]
            if nid not in cache_by_norad:
                ent = tles.get(str(nid))
                cache_by_norad[nid] = Satrec.twoline2rv(ent["l1"], ent["l2"]) if ent else None
            sr = cache_by_norad[nid]
            look = propagate_look(sr, now, home_lat, home_lon, sat_cfg["freq_mhz"]) if sr else None
            items.append({**sat_cfg, "look": look})
        with self.lock:
            upd_str = datetime.fromtimestamp(self.updated_ts).strftime("%Y-%m-%d %H:%M:%S") if self.updated_ts else "未拉取"
            err_str = self.last_error
        return {
            "tle_count": len(tles),
            "tle_updated": upd_str,
            "tle_error": err_str,
            "satellites": items,
        }

    def predict_passes(self, home_lat: float, home_lon: float, hours: int = 24, min_el: float = 10.0) -> list:
        tles = self.ensure_fresh(force=False)
        hours = max(1, min(48, int(hours)))
        start_ts = time.time()
        end_ts = start_ts + hours * 3600
        ext_end = end_ts + 1800.0
        step = 30.0

        unique_norads = {}
        for s in SAT_CATALOG:
            unique_norads.setdefault(s["norad"], []).append(s)

        passes = []
        for norad, configs in unique_norads.items():
            ent = tles.get(str(norad))
            if not ent:
                continue
            sr = Satrec.twoline2rv(ent["l1"], ent["l2"])
            in_pass = False
            cur_track = []
            max_el = -90.0
            max_ts = start_ts
            aos_ts = start_ts

            t = start_ts
            while t <= end_ts or (in_pass and t <= ext_end):
                look = propagate_look(sr, t, home_lat, home_lon, configs[0]["freq_mhz"])
                if look and look["el"] >= 0.0:
                    if not in_pass:
                        in_pass = True
                        aos_ts = t
                        cur_track = []
                        max_el = look["el"]
                        max_ts = t
                    if look["el"] > max_el:
                        max_el = look["el"]
                        max_ts = t
                    cur_track.append({"az": look["az"], "el": look["el"]})
                elif in_pass:
                    in_pass = False
                    if max_el >= min_el and len(cur_track) >= 2:
                        stride = max(1, len(cur_track) // 24)
                        sampled = cur_track[::stride]
                        if cur_track[-1] != sampled[-1]:
                            sampled.append(cur_track[-1])
                        for cfg in configs:
                            passes.append({
                                "sat_id": cfg["id"],
                                "name": cfg["name"],
                                "norad": norad,
                                "freq_mhz": cfg["freq_mhz"],
                                "mode": cfg["mode"],
                                "kind": cfg["kind"],
                                "aos_ts": int(aos_ts),
                                "los_ts": int(t),
                                "aos_str": datetime.fromtimestamp(aos_ts).strftime("%m-%d %H:%M"),
                                "max_str": datetime.fromtimestamp(max_ts).strftime("%H:%M"),
                                "los_str": datetime.fromtimestamp(t).strftime("%H:%M"),
                                "duration_min": round((t - aos_ts) / 60.0, 1),
                                "max_el": round(max_el, 1),
                                "start_az": cur_track[0]["az"],
                                "end_az": cur_track[-1]["az"],
                                "track": sampled,
                            })
                    cur_track = []
                t += step

        passes.sort(key=lambda p: p["aos_ts"])
        return passes[:40]


class SatelliteDopplerTracker:
    """Automatic live Doppler tuning worker using per-run stop_event."""

    def __init__(self, state_ref, tle_store: TleStore):
        self.state = state_ref
        self.tle_store = tle_store
        self._lock = threading.Lock()
        self._stop_event = None
        self._thread = None
        self._gen = 0
        self.running = False
        self.sat_id = None
        self.sat_cfg = None
        self.last_look = None
        self.last_error = None
        self.updates = 0
        self._orig_tuned = None
        self._restore_on_stop = True

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "sat_id": self.sat_id,
                "sat": self.sat_cfg,
                "look": dict(self.last_look) if self.last_look else None,
                "updates": self.updates,
                "last_error": self.last_error,
            }

    def start(self, sat_id: str, sq: int = 1, sr: Satrec | None = None):
        if sat_id not in SAT_BY_ID:
            raise ValueError(f"未知卫星编号: {sat_id}")
        self.stop(restore=False)
        if sr is None:
            sr = self.tle_store.get_satrec(SAT_BY_ID[sat_id]["norad"])
        if not sr:
            raise RuntimeError("暂无该卫星的 TLE 轨道数据，请检查网络后刷新 TLE")

        ev = threading.Event()
        with self._lock:
            if self._thread and self._thread.is_alive():
                raise RuntimeError("追星线程正在停止，请稍后再试")
            self._gen += 1
            gen = self._gen
            self._stop_event = ev
            self.running = True
            self.sat_id = sat_id
            self.sat_cfg = dict(SAT_BY_ID[sat_id])
            self.last_look = None
            self.last_error = None
            self.updates = 0
            self._restore_on_stop = True
            orig_tuned = dict(self.state.tuned)
            self._orig_tuned = orig_tuned
            th = threading.Thread(
                target=self._loop,
                args=(ev, gen, self.sat_cfg, sr, max(0, min(9, int(sq))), orig_tuned),
                daemon=True,
            )
            self._thread = th
        th.start()

    def stop(self, restore: bool = True):
        with self._lock:
            gen = self._gen
            if not restore:
                self._restore_on_stop = False
            ev = self._stop_event
            th = self._thread
        if ev:
            ev.set()
        if th and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=3.5)
        with self._lock:
            if self._gen == gen and (th is None or not th.is_alive()):
                self.running = False

    def _loop(self, stop_ev: threading.Event, gen: int, cfg: dict, sr: Satrec, sq: int, orig_tuned: dict):
        last_freq = None
        last_tune_gen = None
        try:
            while not stop_ev.is_set():
                try:
                    home = self.state.station
                    look = propagate_look(sr, time.time(), home["lat"], home["lon"], cfg["freq_mhz"])
                    if look:
                        freq_mhz = look["corrected_mhz"]
                        if last_freq is None or abs(freq_mhz - last_freq) >= 0.00005:
                            last_tune_gen = self.state.tune_from_worker(
                                freq_mhz,
                                cfg["mode"],
                                sq,
                                f"{cfg['name']} ({look['doppler_hz']:+d}Hz)",
                            )
                            last_freq = freq_mhz
                        with self._lock:
                            if self._gen == gen:
                                self.last_look = look
                                self.updates += 1
                                self.last_error = None
                except Exception as exc:
                    with self._lock:
                        if self._gen == gen:
                            self.last_error = str(exc)
                stop_ev.wait(1.0)
        finally:
            with self._lock:
                is_owner = (self._gen == gen)
                should_restore = is_owner and self._restore_on_stop
                if is_owner:
                    self.running = False
            if should_restore and orig_tuned:
                try:
                    self.state.restore_if_idle(orig_tuned, expected_tune_gen=last_tune_gen)
                except Exception:
                    pass
