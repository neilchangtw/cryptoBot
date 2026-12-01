"""V44 進場覆蓋：共用 SHADOW 的 CT5/Q20W30 公式。"""

from dataclasses import dataclass
from datetime import timedelta
from math import isfinite

from viewer_lowvol_shadow import ATR_BARS, RANK_BARS, WINDOW_DAYS, is_paused, vol_state
from viewer_stack_shadow import R_BARS, ct_mult

HOUR = timedelta(hours=1)
CT5_HISTORY = R_BARS + 2
Q20W30_HISTORY = RANK_BARS + WINDOW_DAYS * 24 + ATR_BARS


@dataclass(frozen=True)
class EntryMarket:
    past_return: float | None = None
    vol_rank: float | None = None


def market_series(frame, *, ct5, q20w30):
    """依訊號 K 棒開盤時間對齊。缺棒後重新暖機，只用訊號棒之前的價格。"""
    times = frame["datetime"].tolist()
    highs = frame["high"].tolist()
    lows = frame["low"].tolist()
    closes = frame["close"].tolist()
    ranks = [None] * len(times)
    returns = [None] * len(times)

    def compute_run(start, end):
        if ct5:
            for i in range(start + CT5_HISTORY - 1, end):
                returns[i] = closes[i - 1] / closes[i - 1 - R_BARS] - 1
        first_rank = start + Q20W30_HISTORY - 1
        if q20w30 and first_rank < end:
            _, values = vol_state(highs[start:end], lows[start:end], closes[start:end])
            ranks[first_rank:end] = values[Q20W30_HISTORY - 1:]

    start = 0
    for i, time in enumerate(times):
        if not all(isfinite(price) and price > 0 for price in (highs[i], lows[i], closes[i])):
            compute_run(start, i)
            start = i + 1
        elif i > start and time - times[i - 1] != HOUR:
            compute_run(start, i)
            start = i
    compute_run(start, len(times))
    return [EntryMarket(past_return, rank) for past_return, rank in zip(returns, ranks)]


def entry_multiplier(side, gk_multiplier, market, *, ct5, q20w30):
    """回傳實際進場倍數與略過原因。資料不足時只阻擋新倉。"""
    if q20w30:
        if market.vol_rank is None:
            return 0.0, "Q20W30 歷史 K 線不足"
        if is_paused(market.vol_rank):
            return 0.0, f"Q20W30 百分位 {market.vol_rank:.4f} < 20"
    if ct5:
        if market.past_return is None:
            return 0.0, "CT5 歷史 K 線不足"
        return gk_multiplier * ct_mult(side, market.past_return), ""
    return gk_multiplier, ""
