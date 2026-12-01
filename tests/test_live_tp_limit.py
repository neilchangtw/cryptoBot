import sys
import unittest
from unittest.mock import Mock, patch

import executor
import strategy


class LiveTakeProfitTest(unittest.TestCase):
    def setUp(self):
        self.bot = executor.Executor.__new__(executor.Executor)
        self.pos = dict(side="short", sub_strategy="S", trade_id="test",
                        qty=2, tp_limit_id="tp_test", entry_order_id=50, tp_start_ms=123)
        self.exchange = Mock()
        self.exchange.cancel_all_orders.return_value = True
        modules = patch.dict(sys.modules, {"binance_trade": self.exchange})
        modules.start()
        self.addCleanup(modules.stop)

    @staticmethod
    def fill(qty, price, fee):
        return dict(qty=qty, price=price, commission=fee, commissionAsset="USDT")

    def test_resting_limit_replaces_hourly_touch_rule(self):
        args = dict(entry_price=100, entry_bar_counter=0, current_bar_counter=2,
                    bar_high=100.5, bar_low=97, bar_close=99)
        self.assertEqual(strategy.check_exit_short(**args)["reason"], "TP")
        self.assertFalse(strategy.check_exit_short(**args, allow_tp=False)["exit"])

    def test_filled_limit_settles_without_second_close(self):
        self.exchange.get_tp_limit.return_value = {"status": "FILLED"}
        self.exchange.get_positions.return_value = []
        self.exchange.get_exit_fills.return_value = [self.fill(2, 98, .08)]
        self.assertEqual(self.bot._settle_tp_limit(self.pos, "External-close", True), (98, .08, "TP"))
        self.exchange.place_order.assert_not_called()
        self.exchange.cancel_all_orders.assert_called_once_with(executor.SYMBOL, position_side="SHORT")

    def test_partial_fill_cancels_limit_and_closes_only_remaining_qty(self):
        self.exchange.get_tp_limit.side_effect = [{"status": "PARTIALLY_FILLED"}, {"status": "CANCELED"}]
        self.exchange.get_positions.side_effect = [[{"position_side": "SHORT", "size": 1.5}], []]
        self.exchange.get_exit_fills.return_value = [self.fill(.5, 98, .02), self.fill(1.5, 100, .06)]
        self.assertEqual(self.bot._settle_tp_limit(self.pos, "MaxHold", False), (99.5, .08, "MaxHold"))
        self.assertEqual(self.exchange.place_order.call_args.kwargs["qty"], 1.5)
        self.exchange.cancel_tp_limit.assert_called_once()

    def test_unknown_cancel_state_preserves_stop_and_skips_market(self):
        self.exchange.get_tp_limit.return_value = {"status": "NEW"}
        self.exchange.cancel_tp_limit.side_effect = TimeoutError()
        with self.assertRaisesRegex(RuntimeError, "cancellation not confirmed"):
            self.bot._settle_tp_limit(self.pos, "MaxHold", False)
        self.exchange.place_order.assert_not_called()
        self.exchange.cancel_all_orders.assert_not_called()
