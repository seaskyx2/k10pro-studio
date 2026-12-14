#!/usr/bin/env python3
"""
Offline unit & integration test suite for K10 Pro Studio v4.0 and CLI tools.
Zero hardware or external network calls required.
"""

import atexit
import http.client
import json
import os
import shutil
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import wave

import numpy as np
from PIL import Image
from sgp4.api import Satrec

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STUDIO = os.path.join(ROOT, "k10pro-studio")
sys.path.insert(0, ROOT)
sys.path.insert(0, STUDIO)

# Isolate DATA_ROOT during test imports
_TEST_TMP = tempfile.mkdtemp(prefix="k10_test_data_")
atexit.register(lambda: shutil.rmtree(_TEST_TMP, ignore_errors=True))
os.environ["K10_DATA_ROOT"] = _TEST_TMP

import k10_backup
import k10_dfu_flash
import k10_proto
import sat_tracker
import decoders
import server


class TestK10ProtocolAndCli(unittest.TestCase):
    def test_framebuffer_rejects_corrupt_crc_and_resyncs(self):
        fb = k10_proto.FrameBuffer()
        good = k10_proto.make_packet(b"\x14\x05\x04\x00test", mode="k5")
        bad = bytearray(good)
        bad[5] ^= 0x01  # flip 1 bit inside XOR body
        fb.push(b"\xab\xcd\x00\xff" + bytes(bad) + good)
        pkt = fb.fetch(crc_mode="k5")
        self.assertEqual(pkt, b"\x14\x05\x04\x00test")
        self.assertIsNone(fb.fetch(crc_mode="k5"))

    def test_backup_rejects_0xffff_crc_and_resyncs(self):
        fb = k10_backup.FrameBuffer()
        # (a) Corrupt non-0xFFFF CRC frame must be rejected and resynced
        bad_real = bytearray(k10_backup.frame(b"\xbd\x02\x04\x00abcd"))
        bad_real[6] ^= 0x11
        # (b) Mismatched inner-length 0xFFFF sentinel frame (n=6, plen=99) must be rejected and resynced
        fake_pay = struct.pack("<HH", 0x02C5, 99) + b"\x00\x00"
        fake_wire = k10_backup.xor16(fake_pay + b"\xff\xff")
        fake_frame = b"\xab\xcd" + struct.pack("<H", len(fake_pay)) + fake_wire + b"\xdc\xba"
        # (c) Valid firmware 0xFFFF response frame with matching inner length (4 + 4 == 8) must be accepted
        fw_pay = struct.pack("<HH", 0x02BD, 4) + b"abcd"
        fw_frame = b"\xab\xcd" + struct.pack("<H", len(fw_pay)) + k10_backup.xor16(fw_pay + b"\xff\xff") + b"\xdc\xba"
        fb.push(b"\xab\xcd\x99\x99" + bytes(bad_real) + fake_frame + fw_frame)
        self.assertEqual(fb.fetch(), fw_pay)
        self.assertIsNone(fb.fetch())

        # Also verify k10_proto.FrameBuffer accepts firmware 0xFFFF responses with valid inner length in k5/k10 modes
        pfb = k10_proto.FrameBuffer()
        for mode_name in ("k5", "k10", "auto"):
            pfb.push(fake_frame + fw_frame)
            self.assertEqual(pfb.fetch(crc_mode=mode_name), fw_pay)
            self.assertIsNone(pfb.fetch(crc_mode=mode_name))

    def test_dfu_loader_vector_table_checks(self):
        with tempfile.TemporaryDirectory() as td:
            bad_path = os.path.join(td, "bad_thumb.bin")
            # SP valid, RV even (non-Thumb -> rejected)
            bad_img = struct.pack("<II", 0x20004000, 0x08002100) + b"\x00" * 512
            with open(bad_path, "wb") as f:
                f.write(bad_img)
            with self.assertRaises(ValueError):
                k10_dfu_flash.load_k10_image(bad_path)

            good_path = os.path.join(td, "good.bin")
            good_img = struct.pack("<II", 0x20004000, 0x08002101) + b"\x00" * 512
            with open(good_path, "wb") as f:
                f.write(good_img)
            img, pages, assets = k10_dfu_flash.load_k10_image(good_path)
            self.assertEqual(pages, 3)
            self.assertIsNone(assets)


class TestBleAndPersistence(unittest.TestCase):
    def test_ble_notify_rejects_corrupt_crc_frames(self):
        mgr = server.STATE.ble
        before_rx = mgr.frames_rx
        # Corrupt plain 0x07E6 payload -> must NOT fall back to unverified xor16
        fake_pay = struct.pack("<HHBBhB", 0x07E6, 165, 1, 1, 0, 0) + b"\x11" * 160
        pkt = bytearray(k10_proto.make_plain_k10_packet(fake_pay))
        pkt[10] ^= 0x55  # corrupt payload byte without updating CRC
        mgr._rx_buf.clear()
        mgr._handle_notify(None, pkt)
        self.assertEqual(mgr.frames_rx, before_rx)

        # Valid plain frame should decode
        valid_pkt = k10_proto.make_plain_k10_packet(fake_pay)
        mgr._handle_notify(None, bytearray(valid_pkt))
        self.assertEqual(mgr.frames_rx, before_rx + 1)
        mgr._rec_buf.clear()

    def test_csv_sanitization_and_jsonl_resilience(self):
        self.assertEqual(k10_proto.sanitize_csv_cell("=1+1"), "'=1+1")
        self.assertEqual(k10_proto.sanitize_csv_cell("  +SUM(A1)"), "'  +SUM(A1)")
        self.assertEqual(k10_proto.sanitize_csv_cell("-100"), "'-100")
        self.assertEqual(k10_proto.sanitize_csv_cell("@cmd"), "'@cmd")
        self.assertEqual(k10_proto.sanitize_csv_cell("正常名称"), "正常名称")

        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "rf.jsonl")
            with open(p, "w", encoding="utf-8") as f:
                f.write('{"ts_start":"1","duration_sec":2.0,"freq_mhz":144.64,"mode":"FM","name":"OK1"}\n')
                f.write('{"ts_start":"BROKEN_HALF_LINE\n')
                f.write('{"ts_start":"2","duration_sec":3.0,"freq_mhz":145.00,"mode":"FM","name":"OK2"}\n')
            logger = server.RfActivityLogger(path=p)
            res = logger.list_entries()
            self.assertEqual(res["summary"]["total_events"], 2)
            self.assertEqual(res["entries"][0]["name"], "OK2")

    def test_watcher_excludes_2500ms_quiet_tail(self):
        w = server.SingleFreqWatcher(server.RadioState())
        now = time.monotonic()
        # Simulated 0.3s short spike that waited 2.5s quiet tail -> must NOT log
        w.active_event = {
            "t0": now - 2.8,
            "last_active_t": now - 2.5,
            "ts_start": "2026-12-14 00:00:00",
            "last_active_ts": "2026-12-14 00:00:00",
            "peak_dbm": -90,
            "bat_adc": 2700,
            "tuned": {"freq_mhz": 144.64, "mode": "FM", "sq": 1, "name": "TEST"},
        }
        w._flush_active()
        self.assertEqual(w.events_count, 0)

        # Simulated 1.5s true signal -> must log 1.5s (not 4.0s)
        w.active_event = {
            "t0": now - 4.0,
            "last_active_t": now - 2.5,
            "ts_start": "2026-12-14 00:00:10",
            "last_active_ts": "2026-12-14 00:00:11",
            "peak_dbm": -88,
            "bat_adc": 2700,
            "tuned": {"freq_mhz": 144.64, "mode": "FM", "sq": 1, "name": "TEST"},
        }
        w._flush_active()
        self.assertEqual(w.events_count, 1)
        self.assertEqual(w.state.rf_log.list_entries()["entries"][0]["duration_sec"], 1.5)


class TestAprsSatAndSstv(unittest.TestCase):
    def test_aprs_plain_compressed_and_strict_mice(self):
        p1 = k10_proto.parse_tnc2_aprs_line("N0CALL-9>APRS,WIDE1-1*:!3954.25N/11624.44E>Demo Car", 39.9042, 116.4074)
        self.assertIsNotNone(p1)
        self.assertAlmostEqual(p1["lat"], 39.904167, places=3)
        self.assertAlmostEqual(p1["lon"], 116.407333, places=3)
        self.assertEqual(p1["emoji"], "🚗")

        # Invalid Mic-E destination ("APRS") must be rejected -> lat/lon None
        bad_mice = k10_proto.parse_tnc2_aprs_line("N0BAD>APRS:`abc1234>", 39.9042, 116.4074)
        self.assertIsNone(bad_mice["lat"])

        # Valid Mic-E packet test vector ("351PR0")
        mice_line = "N0MIC-9>351PR0:`+!&   >/Demo"
        p2 = k10_proto.parse_tnc2_aprs_line(mice_line, 39.9042, 116.4074)
        self.assertAlmostEqual(p2["lat"], 35 + 10.20 / 60.0, places=3)
        self.assertAlmostEqual(p2["lon"], 115 + 5.10 / 60.0, places=3)

    def test_sgp4_propagation_and_doppler_sign(self):
        l1 = "1 25544U 98067A   24340.50000000  .00016717  00000-0  30113-3 0  9995"
        l2 = "2 25544  51.6400 220.0000 0006000  90.0000 270.0000 15.49500000485000"
        sat = Satrec.twoline2rv(l1, l2)
        ts = 1733400000.0
        l_a = sat_tracker.propagate_look(sat, ts, 39.9042, 116.4074, 145.800)
        l_b = sat_tracker.propagate_look(sat, ts + 2.0, 39.9042, 116.4074, 145.800)
        self.assertIsNotNone(l_a)
        self.assertTrue(350.0 <= l_a["alt_km"] <= 480.0)
        # If range decreased, Doppler shift must be positive; if increased, negative
        if l_b["range_km"] < l_a["range_km"]:
            self.assertGreater(l_a["doppler_hz"], 0)
        else:
            self.assertLess(l_a["doppler_hz"], 0)

    def test_sstv_robot36_synth_decode_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            eng = decoders.SstvEngine(td, os.path.join(td, "meta.json"))
            wav_p = os.path.join(td, "test_r36.wav")
            decoders.SstvEngine.generate_test_robot36_wav(wav_p, label="TEST R36")
            entry = eng.decode_wav(wav_p, mode="auto", source_name="unit_test")
            self.assertEqual(entry["mode"], "ROBOT36")
            self.assertEqual(entry["width"], 320)
            self.assertEqual(entry["height"], 240)
            self.assertIn("VIS=8", entry["note"])

            im = Image.open(os.path.join(td, entry["image"]))
            arr = np.asarray(im, dtype=np.float64)
            # Top region in generator is high B, low R; bottom region is high R, lower B
            top_b = np.mean(arr[30:45, 50:100, 2])
            top_r = np.mean(arr[30:45, 50:100, 0])
            bot_r = np.mean(arr[205:220, 50:100, 0])
            self.assertGreater(top_b, top_r + 30)
            self.assertGreater(bot_r, top_r + 30)

    def test_http_security_guards(self):
        self.assertTrue(server._is_host_allowed("127.0.0.1:8765"))
        self.assertTrue(server._is_host_allowed("192.168.1.100:8765"))
        self.assertFalse(server._is_host_allowed("evil.attacker.com:8765"))
        html, csp = server._load_html_with_csp()
        self.assertIn(b"K10 Pro Studio v4.0", html)
        self.assertIn("sha256-", csp)
        self.assertIn("frame-ancestors 'none'", csp)

    def test_sstv_alignment_visless_and_bad_sr(self):
        with tempfile.TemporaryDirectory() as td:
            eng = decoders.SstvEngine(td, os.path.join(td, "meta.json"))
            wav_p = os.path.join(td, "test_bars.wav")
            decoders.SstvEngine.generate_test_robot36_wav(wav_p, vertical_bars=True, omit_vis=False)
            entry = eng.decode_wav(wav_p, mode="robot36", source_name="align_full")
            arr = np.asarray(Image.open(os.path.join(td, entry["image"])), dtype=np.float64)
            # 8 SMPTE-like vertical bars: white(left) .. yellow(40:80) .. red(200:240) .. black(280:320)
            left_luma = np.mean(arr[40:200, 10:30, :])
            right_luma = np.mean(arr[40:200, 290:310, :])
            self.assertGreater(left_luma - right_luma, 100.0)
            bar_red = np.mean(arr[40:200, 205:235, :], axis=(0, 1))
            self.assertGreater(bar_red[0] - bar_red[2], 80.0)

            # VIS-less vertical-bar WAV must still lock sync and keep left/right horizontal alignment
            visless_p = os.path.join(td, "visless_bars.wav")
            decoders.SstvEngine.generate_test_robot36_wav(visless_p, vertical_bars=True, omit_vis=True)
            entry_vl = eng.decode_wav(visless_p, mode="robot36", source_name="visless")
            self.assertEqual((entry_vl["width"], entry_vl["height"]), (320, 240))
            arr_vl = np.asarray(Image.open(os.path.join(td, entry_vl["image"])), dtype=np.float64)
            self.assertGreater(np.mean(arr_vl[40:200, 10:30, :]) - np.mean(arr_vl[40:200, 290:310, :]), 100.0)

            # Unsupported sample rate (1000 Hz) must be rejected cleanly
            bad_wav = os.path.join(td, "bad_sr.wav")
            with wave.open(bad_wav, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(1000)
                wf.writeframes(b"\x00\x00" * 1000)
            with self.assertRaises(ValueError):
                eng.decode_wav(bad_wav, mode="robot36")

    def test_aprs_non_ascii_callsign_no_crash(self):
        # Must not crash on non-ASCII Mic-E destination/callsign
        res = k10_proto.parse_tnc2_aprs_line("N0CALL>测试呼号:`+!&   >/Demo", 39.9042, 116.4074)
        self.assertTrue(res is None or res.get("lat") is None)

    def test_sondehub_null_alt_and_non_numeric_temp(self):
        payload = json.dumps({
            "S999": {"type": "RS41", "lat": 39.95, "lon": 116.45, "alt": None, "temp": "<img src=x>", "frequency": None}
        }).encode("utf-8")

        class _FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, *_a): return payload

        cli = decoders.SondeHubClient()
        with mock.patch("decoders.urllib.request.urlopen", return_value=_FakeResp()):
            res = cli.fetch_nearby(39.9042, 116.4074, force=True)
        self.assertEqual(len(res["sondes"]), 1)
        self.assertEqual(res["sondes"][0]["alt_m"], 0)
        self.assertIsNone(res["sondes"][0]["temp_c"])

    def test_tle_cooldown_and_predict_passes_wrap(self):
        with tempfile.TemporaryDirectory() as td:
            store = sat_tracker.TleStore(os.path.join(td, "tle.json"))
            with mock.patch("sat_tracker.urllib.request.urlopen", side_effect=OSError("offline")) as m_open:
                store.ensure_fresh(force=False)
                first_calls = m_open.call_count
                store.ensure_fresh(force=False)
                self.assertEqual(first_calls, len(sat_tracker.CELESTRAK_URLS))
                self.assertEqual(m_open.call_count, first_calls)
                self.assertIsNotNone(store.last_error)

            # Seed ISS TLE and verify a pass straddling window end completes to LOS
            l1 = "1 25544U 98067A   24340.50000000  .00016717  00000-0  30113-3 0  9995"
            l2 = "2 25544  51.6400 220.0000 0006000  90.0000 270.0000 15.49500000485000"
            store.tles["25544"] = {"name": "ISS", "l1": l1, "l2": l2}
            store.updated_ts = time.time()
            # Find first pass from base_ts, then set hours so end_ts lands inside pass
            base_ts = 1733400000.0
            with mock.patch("sat_tracker.time.time", return_value=base_ts):
                full = store.predict_passes(39.9042, 116.4074, hours=12, min_el=10.0)
                self.assertTrue(full, "Expected at least one ISS pass within 12h")
                p0 = full[0]
                mid_ts = (p0["aos_ts"] + p0["los_ts"]) / 2.0
                mid_hours = max(0.05, (mid_ts - base_ts) / 3600.0)
                wrapped = store.predict_passes(39.9042, 116.4074, hours=mid_hours, min_el=10.0)
                match = [p for p in wrapped if p["sat_id"] == p0["sat_id"] and p["aos_ts"] == p0["aos_ts"]]
                self.assertTrue(match, "Pass crossing end_ts must be preserved until LOS")
                self.assertGreater(match[0]["los_ts"], base_ts + mid_hours * 3600.0 - 1.0)

    def test_http_api_security_and_get_no_side_effect(self):
        srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        srv.daemon_threads = True
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        orig_tok = server.API_TOKEN
        try:
            # 1. GET /api/aprs/map?refresh=1 must NOT trigger serial refresh / failure
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/aprs/map?refresh=1")
            r1 = conn.getresponse()
            body1 = json.loads(r1.read().decode("utf-8"))
            self.assertEqual(r1.status, 200)
            self.assertTrue(body1.get("ok"))
            conn.close()

            # 2. Empty-body POST without application/json must return 403
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/rflog/clear", body=b"", headers={"Content-Type": "text/plain", "Content-Length": "0"})
            r2 = conn.getresponse()
            r2.read()
            self.assertEqual(r2.status, 403)
            conn.close()

            # 3. Sec-Fetch-Site: same-site must be rejected on writes
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request(
                "POST", "/api/rflog/clear", body=b"{}",
                headers={"Content-Type": "application/json", "Content-Length": "2", "Sec-Fetch-Site": "same-site"},
            )
            r3 = conn.getresponse()
            r3.read()
            self.assertEqual(r3.status, 403)
            conn.close()

            # 4. API_TOKEN allows '/' HTML shell, blocks '/api/*' without header, allows with header
            server.API_TOKEN = "k10-test-secret"
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/")
            r_root = conn.getresponse()
            r_root.read()
            self.assertEqual(r_root.status, 200)
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/presets")
            r_denied = conn.getresponse()
            r_denied.read()
            self.assertEqual(r_denied.status, 403)
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/presets", headers={"X-K10-Token": "k10-test-secret"})
            r_ok = conn.getresponse()
            r_ok.read()
            self.assertEqual(r_ok.status, 200)
            conn.close()
        finally:
            server.API_TOKEN = orig_tok
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
