"""VPS Viewer 效能優化回歸測試（mtime 快取、stale-while-revalidate 背景刷新、Gzip 壓縮）。"""
import gzip
import json
import os
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.request import Request, urlopen

import vps_viewer


class TestVpsViewerPerf(unittest.TestCase):
    def test_local_klines_and_artifact_mtime_cache(self):
        store = vps_viewer.DataStore(allow_network=False)
        with tempfile.TemporaryDirectory() as td:
            kpath = Path(td) / "ETHUSDT_1h_latest730d.csv"
            kpath.write_text(
                "datetime,open,high,low,close,volume\n"
                "2026-12-01 00:00:00,2000,2010,1990,2005,100\n"
                "2026-12-01 01:00:00,2005,2020,2000,2015,120\n",
                encoding="utf-8",
            )
            with mock.patch.object(vps_viewer, "_parse_local_klines", wraps=vps_viewer._parse_local_klines) as spy:
                rows1 = store._read_local_klines(kpath)
                rows2 = store._read_local_klines(kpath)
                self.assertEqual(len(rows1), 2)
                self.assertIs(rows1, rows2)
                self.assertEqual(spy.call_count, 1)

            apath = Path(td) / "bar_snapshots.csv"
            apath.write_text("bar_time_utc8,close\n2026-12-01 01:00:00,2005\n", encoding="utf-8")
            with mock.patch.object(store, "artifact_path", return_value=apath), \
                 mock.patch.object(vps_viewer, "_read_csv", wraps=vps_viewer._read_csv) as spy_csv:
                r1, e1 = store.read_artifact("live", "bar_snapshots.csv")
                r2, e2 = store.read_artifact("live", "bar_snapshots.csv")
                self.assertIsNone(e1)
                self.assertIsNone(e2)
                self.assertEqual(len(r1), 1)
                self.assertIs(r1, r2)
                self.assertEqual(spy_csv.call_count, 1)

                # 檔案有更新時快取必須自動失效並重讀
                apath.write_text(
                    "bar_time_utc8,close\n2026-12-01 01:00:00,2005\n2026-12-01 02:00:00,2015\n",
                    encoding="utf-8",
                )
                r3, e3 = store.read_artifact("live", "bar_snapshots.csv")
                self.assertIsNone(e3)
                self.assertEqual(len(r3), 2)
                self.assertEqual(spy_csv.call_count, 2)

    def test_signal_stale_while_revalidate_returns_immediately(self):
        store = vps_viewer.DataStore(allow_network=False)
        stale_payload = {"evaluated_bar_time": "2026-12-02 15:00", "stale": False}
        # 模擬 120 秒前的過期快取（> SIGNAL_TTL_SECONDS=60 但 < SIGNAL_STALE_MAX_SECONDS）
        store._signal_cache = (time.time() - 120.0, stale_payload, vps_viewer._mtime(vps_viewer.STATE_PATH))

        bg_started = threading.Event()
        release_bg = threading.Event()

        def slow_compute():
            bg_started.set()
            release_bg.wait(timeout=2.0)
            fresh = {"evaluated_bar_time": "2026-12-02 16:00", "stale": False}
            with store._lock:
                store._signal_cache = (time.time(), fresh, vps_viewer._mtime(vps_viewer.STATE_PATH))
            return fresh

        with mock.patch.object(store, "_compute_signal_sync", side_effect=slow_compute):
            t0 = time.monotonic()
            res = store.signal()
            elapsed = time.monotonic() - t0

            # 必須立刻秒回舊快取並標記 stale=True，絕不阻塞等慢速計算
            self.assertLess(elapsed, 0.2)
            self.assertTrue(res["stale"])
            self.assertEqual(res["evaluated_bar_time"], "2026-12-02 15:00")
            self.assertTrue(bg_started.wait(timeout=1.0))
            release_bg.set()
            time.sleep(0.05)

            # 背景完成後下一次呼叫應拿到最新快取（stale=False）
            res2 = store.signal()
            self.assertFalse(res2["stale"])
            self.assertEqual(res2["evaluated_bar_time"], "2026-12-02 16:00")

    def test_klines_stale_while_revalidate_returns_immediately(self):
        store = vps_viewer.DataStore(allow_network=True)
        key = ("live", None, None)
        old_rows = [{"time_ms": 1700000000000, "close": 2000.0}]
        store._klines_cache[key] = (time.time() - 120.0, old_rows)

        bg_called = threading.Event()

        def fake_sync(source, start_ms, end_ms, cache_key):
            bg_called.set()
            new_rows = [{"time_ms": 1700003600000, "close": 2050.0}]
            with store._lock:
                store._klines_cache[cache_key] = (time.time(), new_rows)
            return new_rows

        with mock.patch.object(store, "_load_klines_sync", side_effect=fake_sync):
            t0 = time.monotonic()
            out = store.klines("live")
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.2)
            self.assertEqual(out, old_rows)
            self.assertTrue(bg_called.wait(timeout=1.0))

    def test_http_gzip_compression_on_html_and_json(self):
        store = vps_viewer.DataStore(allow_network=False)
        server = ThreadingHTTPServer(("127.0.0.1", 0), vps_viewer.make_handler(store))
        port = server.server_address[1]
        th = threading.Thread(target=server.serve_forever, daemon=True)
        th.start()
        try:
            # 1) HTML 帶 Accept-Encoding: gzip 應回傳有效 gzip 壓縮內容且體積大幅縮小
            req_gz = Request(f"http://127.0.0.1:{port}/", headers={"Accept-Encoding": "gzip"})
            with urlopen(req_gz, timeout=5) as resp:
                self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
                compressed = resp.read()
            decompressed = gzip.decompress(compressed)
            self.assertIn(b"v96ShadowPanel", decompressed)
            self.assertLess(len(compressed), len(decompressed) * 0.5)

            # 2) 不帶 gzip 應原樣回傳純文字 HTML
            req_plain = Request(f"http://127.0.0.1:{port}/", headers={"Accept-Encoding": "identity"})
            with urlopen(req_plain, timeout=5) as resp:
                self.assertIsNone(resp.headers.get("Content-Encoding"))
                raw = resp.read()
            self.assertEqual(raw, decompressed)

            # 3) 大 JSON（/api/meta 或 /api/v96shadow）同樣正常可解碼
            with mock.patch.object(store, "meta", return_value={"sources": [{"id": "live", "pad": "x" * 1000}]}):
                req_api = Request(f"http://127.0.0.1:{port}/api/meta", headers={"Accept-Encoding": "gzip"})
                with urlopen(req_api, timeout=5) as resp:
                    self.assertEqual(resp.headers.get("Content-Encoding"), "gzip")
                    body = json.loads(gzip.decompress(resp.read()).decode("utf-8"))
                self.assertEqual(body["sources"][0]["id"], "live")
        finally:
            server.shutdown()
            server.server_close()

    def test_klines_and_signal_refresh_across_hour_boundary(self):
        store = vps_viewer.DataStore(allow_network=True)
        # 假設現在是 17:00:10（timestamp 剛好跨整點），快取是 20 秒前 16:59:50
        now_ts = 1796374810.0  # 整點 + 10 秒 (1796374800 % 3600 == 0)
        cached_ts = now_ts - 20.0  # 上一小時 59:50
        key = ("live", None, None)
        old_rows = [{"time_ms": 1796371200000, "close": 1540.0}]
        store._klines_cache[key] = (cached_ts, old_rows)
        bg_kline = threading.Event()

        def fake_kline_sync(source, start_ms, end_ms, cache_key):
            bg_kline.set()
            return old_rows

        with mock.patch.object(vps_viewer.time, "time", return_value=now_ts), \
             mock.patch.object(store, "_load_klines_sync", side_effect=fake_kline_sync):
            out = store.klines("live")
            self.assertEqual(out, old_rows)
            # 雖然只差 20 秒（< 60s TTL），但因跨整點必須立即觸發背景刷新
            self.assertTrue(bg_kline.wait(timeout=1.0))

        # 同理 signal 跨整點也應立即回傳 stale=True 並觸發背景刷新
        store._signal_cache = (cached_ts, {"evaluated_bar_time": "16:00", "stale": False}, vps_viewer._mtime(vps_viewer.STATE_PATH))
        bg_sig = threading.Event()
        with mock.patch.object(vps_viewer.time, "time", return_value=now_ts), \
             mock.patch.object(store, "_compute_signal_sync", side_effect=lambda: (bg_sig.set(), {"stale": False})[1]):
            res = store.signal()
            self.assertTrue(res["stale"])
            self.assertTrue(bg_sig.wait(timeout=1.0))

    def test_state_includes_taipei_updated_at_display(self):
        store = vps_viewer.DataStore(allow_network=False)
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "eth_state_live.json"
            sp.write_text(json.dumps({"positions": {}, "last_bar_time": "2026-12-04 16:00"}), encoding="utf-8")
            with mock.patch.object(vps_viewer, "STATE_PATH", sp):
                st = store.state()
            self.assertTrue(st["available"])
            self.assertIsNotNone(st["updated_at"])
            self.assertIsNotNone(st["updated_at_display"])
            self.assertRegex(st["updated_at_display"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


if __name__ == "__main__":
    unittest.main()
