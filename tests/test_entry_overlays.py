import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd

import data_feed
import entry_overlays as overlays
import main_eth
import signal_status
from viewer_lowvol_shadow import vol_state


def bars(count):
    close = 100 + np.linspace(0, 30, count)
    return pd.DataFrame({"datetime": pd.date_range("2024-07-01", periods=count, freq="h"),
                         "close": close, "high": close + 1, "low": close - 1})


class EntryOverlayTests(unittest.TestCase):
    def test_hourly_cache_fetched_before_boundary_is_not_reused_after_boundary(self):
        old, fresh = bars(2), bars(3)
        with patch.object(data_feed, "_cache", {("ETHUSDT", "1h"): {"time": 3599, "df": old}}), \
                patch.object(data_feed, "_SHARED", False), \
                patch.object(data_feed.time, "time", return_value=3610), \
                patch.object(data_feed, "_fetch_from_binance", return_value=fresh) as fetch:
            result = data_feed.fetch_klines("ETHUSDT", "1h", 2)
        self.assertTrue(result.equals(fresh))
        fetch.assert_called_once()

    def test_signal_reports_live_low_volatility_and_daily_loss_blocks(self):
        frame = pd.DataFrame([{
            "datetime": pd.Timestamp("2026-12-01 09:00"), "close": 101.0,
            "gk_pctile": 5.0, "breakout_long": True, "breakout_15bar_max": 100.0,
            "session_ok_l": True, "regime_block_l": False, "sma_slope": 0.02,
        }])
        market = {"bar_time": "2026-12-01 09:00", "vol_rank": 19.999}
        policy = {"q20w30": True, "ct5": False, "market": market,
                  "daily_loss_limit": -300, "monthly_loss_caps": {"L": -112.5, "S": -225}}
        executor = SimpleNamespace(
            bar_counter=0, last_exits={}, monthly_entries={}, monthly_pnl={}, daily_pnl=0,
            positions={}, consec_losses=0, consec_loss_cooldown_until=0, paused=False,
            entry_policy_status=lambda: policy,
        )
        state = main_eth._signal_state(executor)
        blocked = signal_status.build_signal_payload(frame, 0, state)["sides"]["L"]
        self.assertFalse(blocked["can_open"])
        self.assertIn("Q20W30 低波動暫停", blocked["blocked_by"])
        market["vol_rank"] = 20.0
        ready = signal_status.build_signal_payload(frame, 0, state)["sides"]["L"]
        self.assertTrue(ready["can_open"])
        self.assertEqual(ready["risk"]["monthly_loss_cap"], -112.5)
        market["vol_rank"] = 57.4429
        for side in ("L", "S"):
            gates, _ = signal_status._side_gates(side, frame.iloc[0], main_eth._signal_state(executor))
            self.assertIn((True, "Q20W30 低波動暫停", "百分位 57.4429"), gates)
        state["daily_pnl"] = -300
        stopped = signal_status.build_signal_payload(frame, 0, state)["sides"]["L"]
        self.assertFalse(stopped["can_open"])
        self.assertTrue(any("日虧" in reason for reason in stopped["blocked_by"]))

    def test_full_rank_matches_shadow_and_uses_only_past_bars(self):
        frame = bars(overlays.Q20W30_HISTORY)
        series = overlays.market_series(frame, ct5=True, q20w30=True)
        _, shadow_ranks = vol_state(frame["high"].tolist(), frame["low"].tolist(), frame["close"].tolist())
        market = series[-1]
        self.assertIsNone(series[-2].vol_rank)
        self.assertEqual(market.vol_rank, shadow_ranks[-1])
        self.assertAlmostEqual(market.past_return, frame["close"].iloc[-2] / frame["close"].iloc[-722] - 1)
        frame.loc[frame.index[-1], ["high", "low", "close"]] = [301, 299, 300]
        self.assertEqual(overlays.market_series(frame, ct5=True, q20w30=True)[-1], market)
        frame = frame.drop(frame.index[-500])
        self.assertEqual(overlays.market_series(frame, ct5=True, q20w30=True)[-1], overlays.EntryMarket())

    def test_ct5_uses_the_inclusive_15_percent_limit_for_both_sides(self):
        for side, change in (("L", 0.85 - 1), ("S", 1.15 - 1)):
            market = overlays.EntryMarket(change)
            self.assertEqual(overlays.entry_multiplier(side, 0.9, market, ct5=True, q20w30=False),
                             (0.45, ""))
        self.assertEqual(overlays.entry_multiplier("L", 0.9, overlays.EntryMarket(-0.151),
                                                   ct5=True, q20w30=False), (0.9, ""))

    def test_live_uses_cached_history_and_fills_only_missing_hour(self):
        frame = bars(overlays.CT5_HISTORY)
        cached = frame.iloc[:-3]
        first_missing = frame.iloc[-3]
        current = frame.iloc[-2:]
        page = frame.iloc[-3:].assign(close=999.0)
        page.loc[first_missing.name, "close"] = first_missing["close"]
        with patch.object(data_feed, "_entry_history", None), \
                patch.object(data_feed.pd, "read_csv", return_value=cached), \
                patch.object(data_feed, "_fetch_from_binance", return_value=page) as fetch:
            live = data_feed.fetch_entry_market(current, ct5=True, q20w30=False)
            self.assertEqual(live, overlays.market_series(frame, ct5=True, q20w30=False)[-1])
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.kwargs["start_ms"],
                             int((first_missing["datetime"] - pd.Timedelta(hours=8))
                                 .tz_localize("UTC").timestamp() * 1000))
