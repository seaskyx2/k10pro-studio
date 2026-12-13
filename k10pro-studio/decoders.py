#!/usr/bin/env python3
"""
Digital radio decoders (multimon-ng APRS/DTMF/POCSAG), memory-bounded chunked
NumPy/Pillow Robot36 & PD120 SSTV decoder + test generator, read-only APRS-IS
watcher, and SondeHub nearby radiosonde fetcher for K10 Pro Studio v4.0.
"""

import collections
import io
import json
import math
import os
import queue
import re
import socket
import subprocess
import threading
import time
import urllib.request
import wave
from datetime import datetime

import numpy as np
from PIL import Image, ImageDraw

from k10_proto import (
    atomic_write_bytes,
    atomic_write_json,
    ensure_private_dir,
    haversine_bearing,
    parse_tnc2_aprs_line,
)


class DigitalDecoderManager:
    """Streams 8 kHz BLE PCM (or .wav files) through sox -> multimon-ng safely."""

    def __init__(self, state_ref):
        self.state = state_ref
        self._lock = threading.Lock()
        self._stop_event = None
        self._thread = None
        self._gen = 0
        self.running = False
        self.events = collections.deque(maxlen=200)
        self.last_error = None
        self.counts = {"APRS": 0, "DTMF": 0, "POCSAG": 0}
        self._dtmf_buf = ""
        self._dtmf_last_ts = 0.0

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "running": self.running,
                "events": list(reversed(self.events)),
                "counts": dict(self.counts),
                "dtmf_recent": self._dtmf_buf,
                "last_error": self.last_error,
            }

    def clear(self):
        with self._lock:
            self.events.clear()
            self.counts = {"APRS": 0, "DTMF": 0, "POCSAG": 0}
            self._dtmf_buf = ""

    def start(self):
        with self._lock:
            if self.running:
                return
            if self._thread and self._thread.is_alive():
                raise RuntimeError("解码器正在停止，请稍后再试")
            self._gen += 1
            gen = self._gen
            ev = threading.Event()
            self._stop_event = ev
            self.running = True
            self.last_error = None
            th = threading.Thread(target=self._run, args=(ev, gen), daemon=True)
            self._thread = th
        th.start()

    def stop(self):
        with self._lock:
            gen = self._gen
            ev = self._stop_event
            th = self._thread
        if ev:
            ev.set()
        if th and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=3.5)
        with self._lock:
            if self._gen == gen and (th is None or not th.is_alive()):
                self.running = False

    def _ingest_line(self, line: str, source_name: str = "live_ble"):
        line = (line or "").strip()
        if not line:
            return
        now_str = datetime.now().strftime("%H:%M:%S")
        home = self.state.station

        if line.startswith("APRS:"):
            raw = line[5:].strip()
            try:
                parsed = parse_tnc2_aprs_line(
                    raw,
                    home["lat"],
                    home["lon"],
                    source_tag="live_rx" if source_name == "live_ble" else "wav_decode",
                    seq=int(time.time()),
                )
            except Exception:
                parsed = None
            if parsed:
                self.state.add_live_aprs(parsed)
                summary = f"{parsed['src']} | {parsed['emoji']} {parsed['kind']} | " + (
                    f"{parsed['distance_km']}km {parsed['dir_cn']}" if parsed["distance_km"] is not None else "无坐标"
                )
            else:
                summary = raw[:120]
            with self._lock:
                self.counts["APRS"] += 1
                self.events.append({
                    "ts": now_str,
                    "proto": "APRS",
                    "source": source_name,
                    "summary": summary,
                    "raw": raw,
                })
            return

        if line.startswith("DTMF:"):
            digit = line[5:].strip()
            if not digit:
                return
            now = time.monotonic()
            with self._lock:
                if now - self._dtmf_last_ts > 2.5:
                    self._dtmf_buf = ""
                self._dtmf_buf = (self._dtmf_buf + digit)[-32:]
                self._dtmf_last_ts = now
                self.counts["DTMF"] += 1
                self.events.append({
                    "ts": now_str,
                    "proto": "DTMF",
                    "source": source_name,
                    "summary": f"按键序列: {self._dtmf_buf}",
                    "raw": line,
                })
            return

        if line.startswith("POCSAG"):
            m = re.match(r"^(POCSAG\d+):\s*Address:\s*(\d+)\s+Function:\s*(\d+)\s*(.*)$", line)
            if m:
                proto, addr, func, rest = m.groups()
                text = rest.strip()
                with self._lock:
                    self.counts["POCSAG"] += 1
                    self.events.append({
                        "ts": now_str,
                        "proto": proto,
                        "source": source_name,
                        "summary": f"寻呼地址 {addr} (F{func}): {text or '(空载荷/Tone)'}",
                        "raw": line,
                    })

    def _run(self, stop_ev: threading.Event, gen: int):
        sox_proc = None
        mm_proc = None
        r_th = None
        q = self.state.ble.subscribe()
        try:
            sox_cmd = ["sox", "-t", "raw", "-r", "8000", "-e", "signed", "-b", "16", "-c", "1", "-", "-r", "22050", "-t", "raw", "-"]
            mm_cmd = ["multimon-ng", "-q", "-t", "raw", "-a", "AFSK1200", "-a", "DTMF", "-a", "POCSAG512", "-a", "POCSAG1200", "-a", "POCSAG2400", "-"]
            sox_proc = subprocess.Popen(sox_cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            mm_proc = subprocess.Popen(
                mm_cmd,
                stdin=sox_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            sox_proc.stdout.close()

            def _reader():
                try:
                    for ln in mm_proc.stdout:
                        if stop_ev.is_set():
                            break
                        try:
                            self._ingest_line(ln, "live_ble")
                        except Exception:
                            continue
                except Exception as exc:
                    with self._lock:
                        if self._gen == gen:
                            self.last_error = f"解码读线程异常: {exc}"
                finally:
                    if not stop_ev.is_set():
                        stop_ev.set()

            r_th = threading.Thread(target=_reader, daemon=True)
            r_th.start()

            silence = b"\x00" * 640
            flushed_tail = True
            last_audio_ts = 0.0
            while not stop_ev.is_set():
                if mm_proc.poll() is not None or sox_proc.poll() is not None:
                    raise RuntimeError("解码子进程 (sox/multimon-ng) 意外退出")
                try:
                    pcm = q.get(timeout=0.25)
                    sox_proc.stdin.write(pcm)
                    sox_proc.stdin.flush()
                    last_audio_ts = time.monotonic()
                    flushed_tail = False
                except queue.Empty:
                    if not flushed_tail and last_audio_ts and (time.monotonic() - last_audio_ts) > 0.6:
                        for _ in range(8):
                            sox_proc.stdin.write(silence)
                        sox_proc.stdin.flush()
                        flushed_tail = True
        except Exception as exc:
            with self._lock:
                if self._gen == gen:
                    self.last_error = str(exc)
        finally:
            stop_ev.set()
            self.state.ble.unsubscribe(q)
            for p in (sox_proc, mm_proc):
                if not p:
                    continue
                for stream in (p.stdin, p.stdout):
                    if stream:
                        try:
                            stream.close()
                        except Exception:
                            pass
                try:
                    if p.poll() is None:
                        p.terminate()
                        p.wait(timeout=1.0)
                except Exception:
                    try:
                        p.kill()
                        p.wait(timeout=1.0)
                    except Exception:
                        pass
            if r_th and r_th.is_alive():
                r_th.join(timeout=1.0)
            with self._lock:
                if self._gen == gen:
                    self.running = False

    def decode_wav_file(self, wav_path: str, label: str = "wav") -> list:
        sox_cmd = ["sox", "-t", "wav", "--", wav_path, "-r", "22050", "-c", "1", "-e", "signed", "-b", "16", "-t", "raw", "-"]
        mm_cmd = ["multimon-ng", "-q", "-t", "raw", "-a", "AFSK1200", "-a", "DTMF", "-a", "POCSAG512", "-a", "POCSAG1200", "-a", "POCSAG2400", "-"]
        sox_p = None
        mm_p = None
        try:
            sox_p = subprocess.Popen(sox_cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            mm_p = subprocess.Popen(
                mm_cmd,
                stdin=sox_p.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            sox_p.stdout.close()
            out, _ = mm_p.communicate(timeout=20)
            sox_rc = sox_p.wait(timeout=2)
            if sox_rc != 0:
                raise RuntimeError(f"sox 转换 WAV 失败 (exit={sox_rc})")
            lines = [ln.strip() for ln in out.splitlines() if ln.strip()]
            for ln in lines:
                try:
                    self._ingest_line(ln, label)
                except Exception:
                    continue
            return lines
        finally:
            for p in (mm_p, sox_p):
                if not p:
                    continue
                try:
                    if p.stdout:
                        p.stdout.close()
                except Exception:
                    pass
                try:
                    if p.poll() is None:
                        p.kill()
                    p.wait(timeout=1.0)
                except Exception:
                    pass


class SstvEngine:
    """Memory-bounded float32 chunked Robot36 (VIS=8) & PD120 (VIS=95) SSTV decoder."""

    MODES = {
        8: "robot36",
        95: "pd120",
    }
    MAX_DURATION_SEC = 180.0
    MAX_SAMPLES = 2_200_000

    def __init__(self, gallery_dir: str, meta_path: str):
        self.gallery_dir = gallery_dir
        self.meta_path = meta_path
        self.lock = threading.Lock()
        self._decode_sem = threading.BoundedSemaphore(2)
        ensure_private_dir(gallery_dir)
        self.items = []
        if os.path.exists(meta_path):
            try:
                with open(meta_path, "r", encoding="utf-8") as f:
                    self.items = json.load(f)
            except Exception:
                self.items = []

    def list_gallery(self) -> list:
        with self.lock:
            valid = [it for it in self.items if os.path.isfile(os.path.join(self.gallery_dir, it.get("image", "")))]
            return list(reversed(valid))[:60]

    def _save_image_entry(self, img: Image.Image, mode: str, source_name: str, note: str = "") -> dict:
        ts = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:22]
        fname = f"sstv_{mode}_{ts}.png"
        fpath = os.path.join(self.gallery_dir, fname)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        atomic_write_bytes(fpath, buf.getvalue(), mode=0o600)

        entry = {
            "image": fname,
            "mode": mode.upper(),
            "width": img.width,
            "height": img.height,
            "source": source_name,
            "note": note,
            "ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self.lock:
            self.items.append(entry)
            while len(self.items) > 60:
                old = self.items.pop(0)
                old_p = os.path.join(self.gallery_dir, old.get("image", ""))
                try:
                    if os.path.isfile(old_p):
                        os.remove(old_p)
                except OSError:
                    pass
            atomic_write_json(self.meta_path, self.items)
        return entry

    @classmethod
    def generate_test_robot36_wav(
        cls,
        out_path: str,
        label: str = "K10 PRO ISS",
        sample_rate: int = 8000,
        vertical_bars: bool = False,
        omit_vis: bool = False,
    ):
        """Generate a valid standard Robot36 (320x240, VIS=8) WAV file for testing."""
        w, h = 320, 240
        im = Image.new("RGB", (w, h), (12, 24, 48))
        dr = ImageDraw.Draw(im)
        if vertical_bars:
            bars = [
                (235, 235, 235), (235, 235, 20), (20, 235, 235), (20, 220, 20),
                (235, 20, 235), (235, 20, 20), (20, 20, 235), (20, 20, 20),
            ]
            bw = w // len(bars)
            for idx, col in enumerate(bars):
                dr.rectangle([idx * bw, 0, (idx + 1) * bw - 1, h - 1], fill=col)
        else:
            for y in range(h):
                r = int(20 + 180 * (y / h))
                g = int(40 + 120 * math.sin(y / 30.0) ** 2)
                b = int(220 - 150 * (y / h))
                dr.line([(0, y), (w, y)], fill=(r, g, b))
            dr.rectangle([16, 16, w - 16, h - 16], outline=(255, 255, 255), width=3)
            dr.ellipse([110, 50, 210, 150], fill=(250, 204, 21), outline=(255, 255, 255), width=2)
            dr.text((52, 175), label[:18], fill=(255, 255, 255))
            dr.text((52, 198), "SSTV TEST 145.800", fill=(180, 255, 200))

        rgb = np.asarray(im, dtype=np.float64)
        R, G, B = rgb[:, :, 0], rgb[:, :, 1], rgb[:, :, 2]
        Y = np.clip(0.299 * R + 0.587 * G + 0.114 * B, 0, 255)
        Cb = np.clip(128.0 - 0.168736 * R - 0.331264 * G + 0.5 * B, 0, 255)
        Cr = np.clip(128.0 + 0.5 * R - 0.418688 * G - 0.081312 * B, 0, 255)

        freq_curve = []

        def push_const(f_hz: float, dur_s: float):
            n = int(round(dur_s * sample_rate))
            freq_curve.append(np.full(n, f_hz, dtype=np.float64))

        def push_scan(vals_1d: np.ndarray, dur_s: float):
            n = int(round(dur_s * sample_rate))
            idx = np.linspace(0, len(vals_1d) - 1, n)
            v = np.interp(idx, np.arange(len(vals_1d)), vals_1d)
            freq_curve.append(1500.0 + (v / 255.0) * 800.0)

        if not omit_vis:
            push_const(1500.0, 0.10)
            push_const(1900.0, 0.30)
            push_const(1200.0, 0.01)
            push_const(1900.0, 0.30)
            push_const(1200.0, 0.03)
            vis = 8
            parity = bin(vis).count("1") % 2
            for b in range(7):
                push_const(1100.0 if ((vis >> b) & 1) else 1300.0, 0.03)
            push_const(1100.0 if parity else 1300.0, 0.03)
            push_const(1200.0, 0.03)
        else:
            # Mid-transmission capture offset without VIS header
            push_const(1700.0, 0.06)

        for row in range(h):
            push_const(1200.0, 0.009)
            push_const(1500.0, 0.003)
            push_scan(Y[row], 0.088)
            if row % 2 == 0:
                cr_pair = 0.5 * (Cr[row] + Cr[min(h - 1, row + 1)])
                push_const(1500.0, 0.0045)
                push_const(1900.0, 0.0015)
                push_scan(cr_pair, 0.044)
            else:
                cb_pair = 0.5 * (Cb[max(0, row - 1)] + Cb[row])
                push_const(2300.0, 0.0045)
                push_const(1900.0, 0.0015)
                push_scan(cb_pair, 0.044)

        push_const(1500.0, 0.05)
        freqs = np.concatenate(freq_curve)
        phases = np.cumsum(2.0 * np.pi * freqs / sample_rate)
        pcm = np.clip(np.sin(phases) * 22000.0, -32767, 32767).astype("<i2")

        with wave.open(out_path, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm.tobytes())

    @classmethod
    def _read_wav_mono(cls, wav_path: str) -> tuple[np.ndarray, int]:
        with wave.open(wav_path, "rb") as wf:
            nch = wf.getnchannels()
            sw = wf.getsampwidth()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            if nch < 1 or nch > 2:
                raise ValueError(f"不支持的声道数: {nch}")
            if sr < 6000 or sr > 48000:
                raise ValueError(f"WAV 采样率 {sr} Hz 超出支持范围 (6000–48000 Hz)")
            dur = nframes / float(sr)
            if dur < 2.0:
                raise ValueError("音频过短（不足 2 秒），无法解码 SSTV 图像")
            if dur > cls.MAX_DURATION_SEC:
                raise ValueError(f"音频过长（{dur:.1f}s > {cls.MAX_DURATION_SEC:.0f}s 上限）")
            raw = wf.readframes(nframes)

        if sw == 2:
            arr = np.frombuffer(raw, dtype="<i2").astype(np.float32)
        elif sw == 1:
            arr = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
        else:
            raise ValueError(f"不支持的 WAV 位深: {sw * 8}-bit")

        if nch == 2:
            arr = 0.5 * (arr[0::2] + arr[1::2])

        # Downsample high-rate audio (e.g. 44.1/48 kHz) to 12 kHz to keep memory bounded
        if sr > 16000:
            target_sr = 12000
            new_n = int(round(len(arr) * target_sr / float(sr)))
            xs = np.linspace(0.0, len(arr) - 1.0001, new_n, dtype=np.float64)
            i0 = xs.astype(np.int64)
            frac = (xs - i0).astype(np.float32)
            arr = arr[i0] * (1.0 - frac) + arr[i0 + 1] * frac
            sr = target_sr

        if len(arr) > cls.MAX_SAMPLES:
            raise ValueError("音频采样点过多，超出安全上限")
        return arr, sr

    @classmethod
    def _demod_inst_freq(cls, sig: np.ndarray, sr: int) -> tuple[np.ndarray, int]:
        """Chunked overlap-save float32 bandpass + analytic instantaneous frequency."""
        n = len(sig)
        sig = sig - float(np.mean(sig))
        up = max(1, min(4, int(math.ceil(24000.0 / sr))))
        sr_up = sr * up

        block_core = 32768
        pad = 2048
        n_fft = block_core + 2 * pad  # 36864 -> power-friendly? round to 65536
        n_fft = 65536
        block_core = n_fft - 2 * pad

        freqs = np.fft.rfftfreq(n_fft, d=1.0 / sr)
        bp_mask = ((freqs >= 950.0) & (freqs <= 2550.0)).astype(np.float32)

        out_chunks = []
        n_fft_up = n_fft * up
        kmax = len(freqs) - 1

        pos = 0
        while pos < n:
            s0 = pos - pad
            s1 = pos + block_core + pad
            left_z = max(0, -s0)
            right_z = max(0, s1 - n)
            seg = sig[max(0, s0):min(n, s1)]
            if left_z or right_z:
                seg = np.pad(seg, (left_z, right_z), mode="constant")
            if len(seg) < n_fft:
                seg = np.pad(seg, (0, n_fft - len(seg)), mode="constant")

            spec = np.fft.rfft(seg) * bp_mask
            z_spec = np.zeros(n_fft_up, dtype=np.complex64)
            z_spec[0] = spec[0]
            z_spec[1:kmax] = 2.0 * spec[1:kmax]
            z_spec[kmax] = spec[kmax]
            analytic = np.fft.ifft(z_spec)

            # Take 1 extra sample before valid region so dphi matches across chunks
            u0 = pad * up - 1
            valid_n = min(block_core, n - pos) * up
            u1 = pad * up + valid_n
            sub = analytic[u0:u1]
            dphi = np.angle(sub[1:] * np.conj(sub[:-1])).astype(np.float32)
            inst_hz = np.clip(dphi * np.float32(sr_up / (2.0 * math.pi)), 950.0, 2600.0)
            out_chunks.append(inst_hz)
            pos += block_core

        inst = np.concatenate(out_chunks)
        win = max(3, int(round(0.0004 * sr_up)))
        csum = np.cumsum(inst, dtype=np.float64)
        csum = np.insert(csum, 0, 0.0)
        smooth = ((csum[win:] - csum[:-win]) / win).astype(np.float32)
        rem = len(inst) - len(smooth)
        if rem > 0:
            smooth = np.pad(smooth, (rem // 2, rem - rem // 2), mode="edge")
        return smooth, sr_up

    @classmethod
    def _find_vis_and_start(cls, f_hz: np.ndarray, sr_up: int) -> tuple[int | None, int]:
        """Scan up to first 30s for VIS header and align to row-0 sync edge."""
        step = max(1, int(0.005 * sr_up))
        max_scan = min(len(f_hz) - int(0.45 * sr_up), int(30.0 * sr_up))
        for idx in range(0, max(1, max_scan), step):
            s_lead1 = float(np.mean(f_hz[idx:idx + int(0.12 * sr_up)]))
            if not (1800.0 <= s_lead1 <= 2000.0):
                continue
            search_end = min(len(f_hz) - int(0.32 * sr_up), idx + int(0.68 * sr_up))
            candidates = []
            for j in range(idx + int(0.20 * sr_up), search_end, max(1, int(0.002 * sr_up))):
                st_mean = float(np.mean(f_hz[j + int(0.005 * sr_up):j + int(0.025 * sr_up)]))
                stop_j = j + int(0.270 * sr_up)
                sp_mean = float(np.mean(f_hz[stop_j + int(0.005 * sr_up):stop_j + int(0.025 * sr_up)]))
                if not (1120.0 <= st_mean <= 1280.0 and 1120.0 <= sp_mean <= 1280.0):
                    continue
                bits = []
                ok_bits = True
                for b in range(8):
                    bs = j + int((0.030 * (b + 1) + 0.006) * sr_up)
                    be = j + int((0.030 * (b + 1) + 0.024) * sr_up)
                    bm = float(np.mean(f_hz[bs:be]))
                    if 1030.0 <= bm <= 1190.0:
                        bits.append(1)
                    elif 1210.0 <= bm <= 1380.0:
                        bits.append(0)
                    else:
                        ok_bits = False
                        break
                if not ok_bits or sum(bits) % 2 != 0:
                    continue
                vis = sum((bits[b] << b) for b in range(7))
                if vis in cls.MODES:
                    # Prefer j whose 29ms-wide bit edges sit cleanly on 1200 Hz
                    score = abs(st_mean - 1200.0) + abs(sp_mean - 1200.0)
                    candidates.append((score, vis, j))
            if candidates:
                # Choose center/best candidate, then align via row-0 1200->1500Hz rising edge
                candidates.sort(key=lambda x: x[0])
                _, vis, best_j = candidates[0]
                sync_dur = 0.009 if cls.MODES[vis] == "robot36" else 0.020
                approx_start = (best_j + int(0.300 * sr_up)) / float(sr_up)
                edge_lo = max(0, int((approx_start + sync_dur - 0.009) * sr_up))
                edge_hi = min(len(f_hz) - 2, int((approx_start + sync_dur + 0.012) * sr_up))
                if edge_hi > edge_lo + int(0.004 * sr_up):
                    seg = f_hz[edge_lo:edge_hi]
                    crossings = np.where((seg[:-1] <= 1360.0) & (seg[1:] > 1360.0))[0]
                    if len(crossings) > 0:
                        c = int(crossings[-1])
                        row0_t = (edge_lo + c) / float(sr_up) - sync_dur
                        return vis, max(0, int(round(row0_t * sr_up)))
                return vis, best_j + int(0.300 * sr_up)
        return None, 0

    @classmethod
    def _locate_first_sync(cls, f_hz: np.ndarray, sr_up: int, sync_dur_s: float, period_s: float) -> int:
        """Wide-window search for first complete 1200 Hz horizontal sync when VIS is absent."""
        pulse_n = max(4, int(sync_dur_s * sr_up))
        porch_n = max(2, int(0.002 * sr_up))
        search_limit = min(len(f_hz) - pulse_n - porch_n - 1, int(min(1.5 * period_s, 1.0) * sr_up))
        if search_limit <= 0:
            return 0
        seg = f_hz[:search_limit + pulse_n + porch_n]
        cs = np.cumsum(seg, dtype=np.float64)
        cs = np.insert(cs, 0, 0.0)
        sync_means = (cs[pulse_n:pulse_n + search_limit] - cs[:search_limit]) / pulse_n
        porch_means = (cs[pulse_n + porch_n:pulse_n + porch_n + search_limit] - cs[pulse_n:pulse_n + search_limit]) / porch_n
        # Must be a low sync (~1200Hz) followed immediately by higher porch (~1500Hz)
        score = np.where((sync_means <= 1320.0) & (porch_means >= 1400.0), sync_means, 9999.0)
        best_i = int(np.argmin(score))
        if score[best_i] < 9000.0:
            return best_i
        best_i = int(np.argmin(sync_means))
        return best_i if sync_means[best_i] <= 1320.0 else 0

    @staticmethod
    def _ycbcr_to_rgb_image(Y: np.ndarray, Cb: np.ndarray, Cr: np.ndarray) -> Image.Image:
        R = np.clip(Y + 1.402 * (Cr - 128.0), 0, 255)
        G = np.clip(Y - 0.344136 * (Cb - 128.0) - 0.714136 * (Cr - 128.0), 0, 255)
        B = np.clip(Y + 1.772 * (Cb - 128.0), 0, 255)
        rgb = np.stack([R, G, B], axis=-1).astype(np.uint8)
        return Image.fromarray(rgb, mode="RGB")

    @staticmethod
    def _sample_scanline(f_hz: np.ndarray, t0: float, dur_s: float, sr_up: int, width: int) -> np.ndarray:
        s0 = t0 * sr_up
        s1 = (t0 + dur_s) * sr_up
        xs = np.linspace(s0, max(s0, s1 - 1.0), width, dtype=np.float64)
        xs = np.clip(xs, 0.0, len(f_hz) - 1.0001)
        i0 = xs.astype(np.int64)
        frac = (xs - i0).astype(np.float32)
        hz = f_hz[i0] * (1.0 - frac) + f_hz[i0 + 1] * frac
        return np.clip((hz - 1500.0) / 800.0 * 255.0, 0.0, 255.0)

    @classmethod
    def _sync_refine(cls, f_hz: np.ndarray, expected_t: float, sync_dur_s: float, sr_up: int, allow_left: bool = True) -> float:
        left_win = 0.006 if allow_left else 0.001
        right_win = 0.006
        w_start = max(0, int((expected_t - left_win) * sr_up))
        w_end = min(len(f_hz) - int(sync_dur_s * sr_up) - 1, int((expected_t + right_win) * sr_up))
        if w_end <= w_start:
            return expected_t
        pulse_n = max(4, int(sync_dur_s * sr_up))
        seg = f_hz[w_start:w_end + pulse_n]
        cs = np.cumsum(seg, dtype=np.float64)
        cs = np.insert(cs, 0, 0.0)
        means = (cs[pulse_n:] - cs[:-pulse_n]) / pulse_n
        best_i = int(np.argmin(means))
        if means[best_i] <= 1320.0:
            return (w_start + best_i) / sr_up
        return expected_t

    @classmethod
    def _decode_robot36(cls, f_hz: np.ndarray, start_idx: int, sr_up: int, has_vis: bool = True) -> Image.Image:
        w, h = 320, 240
        Y = np.zeros((h, w), dtype=np.float32)
        Cb = np.full((h, w), 128.0, dtype=np.float32)
        Cr = np.full((h, w), 128.0, dtype=np.float32)

        t = start_idx / sr_up
        total_sec = len(f_hz) / sr_up
        for row in range(h):
            if t + 0.145 > total_sec:
                break
            t = cls._sync_refine(f_hz, t, 0.009, sr_up, allow_left=not (has_vis and row == 0))
            Y[row] = cls._sample_scanline(f_hz, t + 0.012, 0.088, sr_up, w)

            sep_s = int((t + 0.1005) * sr_up)
            sep_e = int((t + 0.1040) * sr_up)
            sep_hz = float(np.mean(f_hz[sep_s:sep_e])) if sep_e > sep_s and sep_e < len(f_hz) else (1500.0 if row % 2 == 0 else 2300.0)
            chroma = cls._sample_scanline(f_hz, t + 0.106, 0.044, sr_up, w)
            if sep_hz < 1900.0:
                Cr[row] = chroma
                if row + 1 < h:
                    Cr[row + 1] = chroma
            else:
                Cb[row] = chroma
                if row > 0:
                    Cb[row - 1] = chroma
            t += 0.150

        return cls._ycbcr_to_rgb_image(Y, Cb, Cr)

    @classmethod
    def _decode_pd120(cls, f_hz: np.ndarray, start_idx: int, sr_up: int, has_vis: bool = True) -> Image.Image:
        w, h = 640, 496
        Y = np.zeros((h, w), dtype=np.float32)
        Cb = np.full((h, w), 128.0, dtype=np.float32)
        Cr = np.full((h, w), 128.0, dtype=np.float32)

        t = start_idx / sr_up
        total_sec = len(f_hz) / sr_up
        for pair in range(h // 2):
            if t + 0.500 > total_sec:
                break
            t = cls._sync_refine(f_hz, t, 0.020, sr_up, allow_left=not (has_vis and pair == 0))
            t0 = t + 0.02208
            y0 = cls._sample_scanline(f_hz, t0, 0.1216, sr_up, w)
            cr = cls._sample_scanline(f_hz, t0 + 0.1216, 0.1216, sr_up, w)
            cb = cls._sample_scanline(f_hz, t0 + 0.2432, 0.1216, sr_up, w)
            y1 = cls._sample_scanline(f_hz, t0 + 0.3648, 0.1216, sr_up, w)
            r0, r1 = pair * 2, pair * 2 + 1
            Y[r0], Y[r1] = y0, y1
            Cr[r0], Cr[r1] = cr, cr
            Cb[r0], Cb[r1] = cb, cb
            t += 0.50848

        return cls._ycbcr_to_rgb_image(Y, Cb, Cr)

    def decode_wav(self, wav_path: str, mode: str = "auto", source_name: str = "upload") -> dict:
        if not self._decode_sem.acquire(blocking=False):
            raise RuntimeError("SSTV 解码繁忙，请等待当前图片解码完成")
        try:
            sig, sr = self._read_wav_mono(wav_path)
            f_hz, sr_up = self._demod_inst_freq(sig, sr)
            vis, start_idx = self._find_vis_and_start(f_hz, sr_up)
            has_vis = vis is not None

            chosen = mode.lower().strip()
            if chosen == "auto":
                if vis in self.MODES:
                    chosen = self.MODES[vis]
                else:
                    dur = len(sig) / sr
                    chosen = "pd120" if dur > 55.0 else "robot36"

            if chosen == "robot36":
                if not has_vis:
                    start_idx = self._locate_first_sync(f_hz, sr_up, 0.009, 0.150)
                img = self._decode_robot36(f_hz, start_idx, sr_up, has_vis=has_vis)
            elif chosen == "pd120":
                if not has_vis:
                    start_idx = self._locate_first_sync(f_hz, sr_up, 0.020, 0.50848)
                img = self._decode_pd120(f_hz, start_idx, sr_up, has_vis=has_vis)
            else:
                raise ValueError(f"不支持的 SSTV 模式: {mode} (支持 auto/robot36/pd120)")

            note = f"VIS={vis}" if vis is not None else "无VIS头，按行同步强制解调"
            return self._save_image_entry(img, chosen, source_name, note=note)
        finally:
            self._decode_sem.release()

    def run_selftest(self) -> dict:
        tmp_wav = os.path.join(self.gallery_dir, f"_selftest_{os.getpid()}_{time.monotonic_ns()}.wav")
        try:
            self.generate_test_robot36_wav(tmp_wav, label="K10 PRO SSTV TEST")
            return self.decode_wav(tmp_wav, mode="auto", source_name="selftest_robot36")
        finally:
            try:
                if os.path.exists(tmp_wav):
                    os.remove(tmp_wav)
            except OSError:
                pass


class AprsIsWatcher:
    """Strictly read-only APRS-IS feed for local horizon blind-spot comparison."""

    MAX_LINE_BYTES = 65536

    def __init__(self, state_ref, host: str | None = None, port: int = 14580):
        self.state = state_ref
        self.host = host or os.environ.get("K10_APRS_IS_HOST", "rotate.aprs2.net")
        self.port = port
        self._lock = threading.Lock()
        self._stop_event = None
        self._thread = None
        self._gen = 0
        self.running = False
        self.connected = False
        self.packets_rx = 0
        self.last_error = None
        self.stations = {}

    def snapshot(self) -> dict:
        now = time.time()
        with self._lock:
            stale = [k for k, v in self.stations.items() if now - v.get("rx_ts", 0) > 7200]
            for k in stale:
                del self.stations[k]
            return {
                "running": self.running,
                "connected": self.connected,
                "host": f"{self.host}:{self.port}",
                "packets_rx": self.packets_rx,
                "station_count": len(self.stations),
                "last_error": self.last_error,
            }

    def get_stations_list(self) -> list:
        now = time.time()
        with self._lock:
            return [dict(v) for v in self.stations.values() if now - v.get("rx_ts", 0) <= 7200]

    def start(self):
        with self._lock:
            if self.running:
                return
            if self._thread and self._thread.is_alive():
                raise RuntimeError("APRS-IS 连接正在关闭，请稍后再试")
            self._gen += 1
            gen = self._gen
            ev = threading.Event()
            self._stop_event = ev
            self.running = True
            self.connected = False
            self.last_error = None
            th = threading.Thread(target=self._loop, args=(ev, gen), daemon=True)
            self._thread = th
        th.start()

    def stop(self):
        with self._lock:
            gen = self._gen
            ev = self._stop_event
            th = self._thread
        if ev:
            ev.set()
        if th and th.is_alive() and threading.current_thread() is not th:
            th.join(timeout=3.5)
        with self._lock:
            if self._gen == gen and (th is None or not th.is_alive()):
                self.running = False
                self.connected = False

    def _loop(self, stop_ev: threading.Event, gen: int):
        backoff = 2.0
        while not stop_ev.is_set():
            sock = None
            try:
                home = self.state.station
                sock = socket.create_connection((self.host, self.port), timeout=8.0)
                sock.settimeout(2.0)
                login = f"user N0CALL pass -1 vers K10ProStudio 4.0 filter r/{home['lat']:.2f}/{home['lon']:.2f}/150\r\n"
                sock.sendall(login.encode("ascii"))
                with self._lock:
                    if self._gen == gen:
                        self.connected = True
                        self.last_error = None
                backoff = 2.0
                last_rx_m = time.monotonic()

                buf = bytearray()
                while not stop_ev.is_set():
                    try:
                        chunk = sock.recv(4096)
                        if not chunk:
                            raise ConnectionError("APRS-IS 连接被远端关闭")
                        last_rx_m = time.monotonic()
                        buf.extend(chunk)
                        if len(buf) > self.MAX_LINE_BYTES and b"\n" not in buf:
                            buf.clear()
                            continue
                        while b"\n" in buf:
                            idx = buf.find(b"\n")
                            raw_line = bytes(buf[:idx])
                            del buf[:idx + 1]
                            line = raw_line.decode("utf-8", "replace").strip()
                            if not line or line.startswith("#"):
                                continue
                            try:
                                parsed = parse_tnc2_aprs_line(
                                    line,
                                    home["lat"],
                                    home["lon"],
                                    source_tag="aprs_is",
                                    seq=int(time.time()),
                                )
                            except Exception:
                                continue
                            if parsed and parsed.get("lat") is not None:
                                parsed["rx_ts"] = time.time()
                                with self._lock:
                                    if self._gen == gen:
                                        self.packets_rx += 1
                                        if len(self.stations) >= 300 and parsed["src"] not in self.stations:
                                            oldest = min(self.stations.items(), key=lambda kv: kv[1].get("rx_ts", 0))[0]
                                            del self.stations[oldest]
                                        self.stations[parsed["src"]] = parsed
                    except socket.timeout:
                        if time.monotonic() - last_rx_m > 90.0:
                            raise ConnectionError("APRS-IS 心跳超时 (90s 无数据)")
                        continue
            except Exception as exc:
                with self._lock:
                    if self._gen == gen:
                        self.connected = False
                        self.last_error = str(exc)
                stop_ev.wait(backoff)
                backoff = min(60.0, backoff * 2.0)
            finally:
                if sock:
                    try:
                        sock.close()
                    except Exception:
                        pass
                with self._lock:
                    if self._gen == gen:
                        self.connected = False

        with self._lock:
            if self._gen == gen:
                self.running = False
                self.connected = False


class SondeHubClient:
    """60s cached query to SondeHub v2 API for nearby meteorological radiosondes."""

    MAX_RESPONSE_BYTES = 4 * 1024 * 1024

    def __init__(self):
        self._lock = threading.Lock()
        self._cache = {}
        self._cache_ts = 0.0
        self._cache_key = None

    @staticmethod
    def _safe_float(val, default=None):
        if val is None or isinstance(val, bool):
            return default
        try:
            f = float(val)
            return f if math.isfinite(f) else default
        except (TypeError, ValueError):
            return default

    def fetch_nearby(self, home_lat: float, home_lon: float, distance_km: int = 500, force: bool = False) -> dict:
        key = (round(home_lat, 2), round(home_lon, 2), int(distance_km))
        with self._lock:
            if not force and self._cache_key == key and (time.time() - self._cache_ts) < 60.0:
                return dict(self._cache)

        dist_m = max(50_000, min(1_000_000, int(distance_km) * 1000))
        url = f"https://api.v2.sondehub.org/sondes?lat={home_lat:.4f}&lon={home_lon:.4f}&distance={dist_m}"
        req = urllib.request.Request(url, headers={"User-Agent": "K10ProStudio/4.0"})
        with urllib.request.urlopen(req, timeout=8.0) as r:
            raw_bytes = r.read(self.MAX_RESPONSE_BYTES + 1)
        if len(raw_bytes) > self.MAX_RESPONSE_BYTES:
            raise OverflowError("SondeHub 响应体超出大小限制")
        raw = json.loads(raw_bytes.decode("utf-8"))

        sondes = []
        if isinstance(raw, dict):
            for serial_id, obj in raw.items():
                if not isinstance(obj, dict):
                    continue
                try:
                    lat = self._safe_float(obj.get("lat"))
                    lon = self._safe_float(obj.get("lon"))
                    if lat is None or lon is None:
                        continue
                    dist, brng, dcn = haversine_bearing(home_lat, home_lon, lat, lon)
                    freq_val = self._safe_float(obj.get("frequency"))
                    alt_val = self._safe_float(obj.get("alt"), 0.0)
                    temp_val = self._safe_float(obj.get("temp"))
                    sondes.append({
                        "serial": str(serial_id),
                        "type": str(obj.get("type") or obj.get("subtype") or "Radiosonde"),
                        "freq_mhz": round(freq_val, 4) if freq_val else None,
                        "alt_m": round(alt_val, 1),
                        "temp_c": round(temp_val, 1) if temp_val is not None else None,
                        "lat": round(lat, 5),
                        "lon": round(lon, 5),
                        "distance_km": dist,
                        "bearing": brng,
                        "dir_cn": dcn,
                        "datetime": str(obj.get("datetime") or ""),
                        "uploader": str(obj.get("uploader_callsign") or ""),
                    })
                except Exception:
                    continue
        sondes.sort(key=lambda x: x["distance_km"])
        res = {
            "ok": True,
            "count": len(sondes),
            "sondes": sondes[:30],
            "updated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self._lock:
            self._cache = res
            self._cache_ts = time.time()
            self._cache_key = key
        return dict(res)
