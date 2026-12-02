"""V96 SHADOW 風險倍率（V96_SHADOW_RISK_PCT）與實盤隔離回歸測試。"""
import json
import logging
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd

import data_feed
import strategy
import v96_shadow
import vps_viewer


def _make_dummy_df(n=40, price=2000.0):
    t0 = datetime(2026, 12, 2, 0, 0, 0)
    rows = []
    for i in range(n):
        rows.append({
            "datetime": t0 + timedelta(hours=i),
            "open": price,
            "high": price * 1.005,
            "low": price * 0.995,
            "close": price,
            "gk_pctile": 10.0,
            "gk_pctile_s": 10.0,
            "breakout_long": False,
            "breakout_short": False,
            "breakout_15bar_max": price * 1.02,
            "breakout_15bar_min": price * 0.98,
            "sma_slope": 0.02,
            "regime_block_l": False,
            "regime_block_s": False,
            "session_ok_l": True,
            "session_ok_s": True,
            "hour_utc8": (t0 + timedelta(hours=i)).hour,
            "weekday_utc8": (t0 + timedelta(hours=i)).weekday(),
        })
    return pd.DataFrame(rows)


class TestV96ShadowRiskScaling(unittest.TestCase):
    def test_effective_sizing_values(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("V96_SHADOW_RISK_PCT", None)
            self.assertEqual(v96_shadow.effective_sizing(), (3.0, 0.03, 0.28))

        with mock.patch.dict(os.environ, {"V96_SHADOW_RISK_PCT": "5"}):
            rp, rf, g1 = v96_shadow.effective_sizing()
            self.assertEqual(rp, 5.0)
            self.assertAlmostEqual(rf, 0.05, places=6)
            self.assertEqual(g1, 0.4667)

        with mock.patch.dict(os.environ, {"V96_SHADOW_RISK_PCT": "4"}):
            rp, rf, g1 = v96_shadow.effective_sizing()
            self.assertEqual(rp, 4.0)
            self.assertAlmostEqual(rf, 0.04, places=6)
            self.assertEqual(g1, 0.3733)

    def test_invalid_risk_pct_fallback_no_warning(self):
        records = []

        class _CapHandler(logging.Handler):
            def emit(self, record):
                records.append(record.levelno)

        h = _CapHandler()
        v96_shadow.logger.addHandler(h)
        try:
            for bad in ("0", "-3", "15", "abc", "nan", "inf"):
                with mock.patch.dict(os.environ, {"V96_SHADOW_RISK_PCT": bad}):
                    self.assertEqual(v96_shadow.configured_risk_pct(), 3.0)
        finally:
            v96_shadow.logger.removeHandler(h)

        # 不可寫入 WARNING 以上日誌，避免污染實盤 alerts.log
        self.assertTrue(all(lv <= logging.INFO for lv in records))

    def test_short_and_trend_sizing_at_5pct(self):
        with tempfile.TemporaryDirectory() as td:
            st_p = os.path.join(td, "state.json")
            tr_p = os.path.join(td, "trades.csv")
            br_p = os.path.join(td, "bars.csv")

            eng = v96_shadow.V96ShadowEngine(st_p, tr_p, br_p, capital=1500.0, risk_pct=5.0)
            self.assertEqual(eng.state["risk_pct"], 5.0)
            self.assertEqual(eng.state["trend_g1"], 0.4667)

            # 1) 驗證短線 L 開倉張數 = floor_qty((0.05 * 1500 / 0.035) / 2000)
            df = _make_dummy_df(n=10, price=2000.0)
            # 選台北 10:00（UTC 02:00）避免觸發 UTC 00/01 日線步驟
            df.loc[5, "datetime"] = datetime(2026, 12, 2, 9, 0, 0)  # 收盤 10:00 UTC+8 (UTC 02:00)
            daily_flat = [2000.0] * 70
            with mock.patch.object(strategy, "evaluate_long_signal", return_value={"indicators": {"sma_slope": 0.02}}), \
                 mock.patch.object(strategy, "evaluate_short_signal", return_value=None):
                events = eng.process_bar(df, 5, q20_vol_rank=60.0, funding_rate=0.0, daily_closes=daily_flat)

            self.assertTrue(any("短線 L 開倉" in e for e in events))
            pos_l = eng.state["base_positions"]["L"]
            expected_q = v96_shadow.floor_qty((0.05 * 1500.0 / 0.035) / 2000.0)
            self.assertAlmostEqual(pos_l["q"], expected_q, places=6)

            # 2) 驗證波段多單 L0 開倉使用 g1=0.4667，且 L1 加碼維持同比例 q0
            eng2 = v96_shadow.V96ShadowEngine(
                os.path.join(td, "s2.json"), os.path.join(td, "t2.csv"), os.path.join(td, "b2.csv"),
                capital=1500.0, risk_pct=5.0,
            )
            # 構造單調上漲日線（70 天，4 窗口全正 → s=1.0 >= 0.75）
            daily_up = [1500.0 * (1.004 ** i) for i in range(70)]
            _, expected_wv, _, _ = v96_shadow.compute_trend_step(daily_up, False)
            self.assertIsNotNone(expected_wv)

            df2 = _make_dummy_df(n=10, price=2000.0)
            # idx 0: 台北 07:00 開盤 → 08:00 收盤 = UTC 00:00（算日線訊號）
            df2.loc[0, "datetime"] = datetime(2026, 12, 2, 7, 0, 0)
            # idx 1: 台北 08:00 開盤 → 09:00 收盤 = UTC 01:00（執行波段 L0 開倉）
            df2.loc[1, "datetime"] = datetime(2026, 12, 2, 8, 0, 0)
            # idx 2: 台北 09:00 開盤 → 10:00 收盤，漲 +9% 觸發 L1 金字塔加碼
            df2.loc[2, "datetime"] = datetime(2026, 12, 2, 9, 0, 0)
            df2.loc[2, "open"] = 2000.0
            df2.loc[2, "high"] = 2190.0
            df2.loc[2, "low"] = 1995.0
            df2.loc[2, "close"] = 2180.0

            with mock.patch.object(strategy, "evaluate_long_signal", return_value=None), \
                 mock.patch.object(strategy, "evaluate_short_signal", return_value=None):
                eng2.process_bar(df2, 0, q20_vol_rank=60.0, funding_rate=0.0, daily_closes=daily_up)
                ev1 = eng2.process_bar(df2, 1, q20_vol_rank=60.0, funding_rate=0.0, daily_closes=daily_up)
                ev2 = eng2.process_bar(df2, 2, q20_vol_rank=60.0, funding_rate=0.0, daily_closes=daily_up)

            self.assertTrue(any("波段 L 試單開倉(L0)" in e for e in ev1))
            self.assertTrue(any("金字塔加碼(L1 2x)" in e for e in ev2))
            tp = eng2.state["trend_position"]
            expected_q0 = v96_shadow.floor_qty(0.4667 * expected_wv * 1500.0 / 2000.0)
            self.assertAlmostEqual(tp["q0"], expected_q0, places=6)
            self.assertAlmostEqual(tp["q"], round(expected_q0 * 2.0, 6), places=6)
            self.assertEqual(tp["layer"], 1)

    def test_format_status_report_readonly_and_viewer_payload(self):
        orig_hist = data_feed._entry_history
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            st_path = td_path / "v96_shadow_state.json"
            tr_path = td_path / "v96_shadow_trades.csv"
            br_path = td_path / "v96_shadow_bars.csv"

            eng = v96_shadow.V96ShadowEngine(str(st_path), str(tr_path), str(br_path), capital=1500.0, risk_pct=5.0)
            before_bytes = st_path.read_bytes()

            with mock.patch.dict(os.environ, {"V96_SHADOW_CAPITAL": "1500", "V96_SHADOW_RISK_PCT": "5"}), \
                 mock.patch.object(v96_shadow, "shadow_paths", return_value={
                     "dir": td, "state": str(st_path), "trades": str(tr_path), "bars": str(br_path)
                 }):
                report = v96_shadow.format_status_report(paper=False, html=False)

            self.assertEqual(st_path.read_bytes(), before_bytes)
            self.assertIn("短線 5% 固定風險", report)
            self.assertIn("g1=0.4667", report)
            self.assertIs(data_feed._entry_history, orig_hist)

            # 驗證 Viewer API payload 正確回傳 5% 與 g1=0.4667
            store = vps_viewer.DataStore()
            with mock.patch.object(vps_viewer, "LIVE_DIR", td_path), \
                 mock.patch.object(store, "_read_env_vars", return_value={
                     "V96_SHADOW_ENABLED": "Y",
                     "V96_SHADOW_CAPITAL": "1500",
                     "V96_SHADOW_RISK_PCT": "5",
                     "V96_SHADOW_NOTIFY": "N",
                 }):
                payload = store.v96_shadow()

            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["env_risk_pct"], 5.0)
            self.assertEqual(payload["env_trend_g1"], 0.4667)
            self.assertEqual(payload["risk_pct"], 5.0)
            self.assertEqual(payload["trend_g1"], 0.4667)
            self.assertTrue(payload["readonly"])


if __name__ == "__main__":
    unittest.main()
