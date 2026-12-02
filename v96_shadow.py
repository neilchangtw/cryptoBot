"""V96 獨立前瞻觀察（SHADOW）引擎 — 完全不影響現行實盤下單、倉位或帳本。

規格 100% 對齊 V96（10/10 過關）與 V97（E1～E8 零誤差驗證）：
  - 短線策略：V14+R+V25-D + Q20W30 低波動擋單 + 3% 固定風險 5x 全倉
  - 波段多單：日線 TSMOM 遲滯帶 Ls=(10,20,40,60), enter>=0.75, exit<0.50,
              w_vol=clip(0.65/rv20, 0.25, 1.60), 平方根次線性複利,
              三層硬止損金字塔（試單 g1=0.28 / -8%安全網；+8%加碼2x地板0%；
              +18%加碼3x地板+8%；Layer 1/2 啟用創高收盤 -12% 動態追蹤止盈）
  - 雙向單邊成本 11.25bp（來回 22.5bp）＋ 8h 實際公開資金費率

環境變數（.env 可隨時調整，重啟生效）：
  - V96_SHADOW_ENABLED=Y       是否啟用（預設 Y；設 N 完全停用）
  - V96_SHADOW_CAPITAL=1500    模擬本金 USD（預設 1500，可自行調成 2000、3000 等）
  - V96_SHADOW_RISK_PCT=3      短線單筆風險百分比（預設 3；設 5 為方案 #7：短線 5%＋波段試單 g1 同放大為 0.4667）
  - V96_SHADOW_NOTIFY=N        開平／加碼時是否額外私聊推播 Telegram（預設 N，改 Y 開啟）
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

import data_feed
import entry_overlays
import paths
import strategy

logger = logging.getLogger("v96_shadow")
_SHADOW_LOCK = threading.Lock()
_shadow_q20_history = None

UTC8 = timezone(timedelta(hours=8))

# ── V96 鎖定常數（嚴格對應 v96_plan.md / v97_core.py）──
STEP = 0.001
MIN_NTL = 20.0
LEV = 5.0
HC = 0.001125
MMR = 0.005

BASE_RISK_F = 0.03
STOP_D = {"L": 0.035, "S": 0.040}

TREND_LS = (10, 20, 40, 60)
TREND_ENTER_S = 0.75
TREND_EXIT_S = 0.50
TREND_TARGET_VOL = 0.65
TREND_VOL_WIN = 20
TREND_VOL_LO = 0.25
TREND_VOL_HI = 1.60
TREND_G1 = 0.28
TREND_STOP0_D = 0.08
TREND_T1 = 0.08
TREND_T2 = 0.18
TREND_STOP1_MULT = 1.00
TREND_STOP2_MULT = 1.08
TREND_TRAIL_D = 0.12

FUNDING_URL = "https://fapi.binance.com/fapi/v1/fundingRate"

TRADES_HEADER = [
    "trade_id", "leg", "side", "layer",
    "entry_time_utc8", "exit_time_utc8", "hold_hours",
    "entry_price", "exit_price", "move_pct",
    "init_notional", "max_notional", "fills", "exit_reason",
    "gross_usd", "cost_usd", "funding_usd", "net_usd",
    "cum_net_usd", "equity_after_usd", "capital_base_usd",
]

BARS_HEADER = [
    "bar_time_utc8", "close", "wallet_usd", "equity_usd",
    "unrealized_usd", "used_margin_usd", "mdd_pct",
    "q20_rank", "q20_paused", "trend_s", "trend_rv20", "trend_in_pos",
    "base_open_count", "trend_layer", "trend_stop_px",
]


def is_enabled() -> bool:
    return os.getenv("V96_SHADOW_ENABLED", "Y").strip().upper() in ("Y", "YES", "TRUE", "1", "ON")


def notify_enabled() -> bool:
    return os.getenv("V96_SHADOW_NOTIFY", "N").strip().upper() in ("Y", "YES", "TRUE", "1", "ON")


def configured_capital() -> float:
    raw = os.getenv("V96_SHADOW_CAPITAL", "1500").strip()
    try:
        val = float(raw)
        if not math.isfinite(val) or val <= 0:
            raise ValueError("non-positive")
        return round(val, 2)
    except ValueError:
        logger.info("[V96 SHADOW] V96_SHADOW_CAPITAL=%r 無效，退回預設 1500", raw)
        return 1500.0


def configured_risk_pct() -> float:
    """讀取 V96_SHADOW_RISK_PCT（有效範圍 (0, 10]，預設 3.0；設 5 即方案 #7）。"""
    raw = os.getenv("V96_SHADOW_RISK_PCT", "3").strip()
    try:
        val = float(raw)
        if not math.isfinite(val) or val <= 0 or val > 10.0:
            raise ValueError("out-of-range")
        return round(val, 2)
    except ValueError:
        logger.info("[V96 SHADOW] V96_SHADOW_RISK_PCT=%r 無效，退回預設 3.0", raw)
        return 3.0


def effective_sizing(risk_pct: float | None = None) -> tuple[float, float, float]:
    """回傳 (risk_pct, base_risk_f, trend_g1)；波段試單係數隨短線風險同比例放大。"""
    if risk_pct is None:
        rp = configured_risk_pct()
    else:
        try:
            raw_rp = float(risk_pct)
            rp = round(raw_rp, 2) if (math.isfinite(raw_rp) and 0 < raw_rp <= 10.0) else 3.0
        except (TypeError, ValueError):
            rp = 3.0
    risk_f = rp / 100.0
    trend_g1 = round(TREND_G1 * (rp / 3.0), 4)
    return rp, risk_f, trend_g1


def floor_qty(q: float) -> float:
    return math.floor(max(0.0, q) / STEP + 1e-9) * STEP


def trend_basis(equity: float, cap: float) -> float:
    if equity <= 0:
        return 0.0
    if equity <= cap:
        return equity
    return cap * math.sqrt(equity / cap)


def compute_trend_detail(daily_closes: list[float]) -> dict | None:
    """純因果計算日線 4 窗口動能細節（供進場條件面板逐條顯示，不影響倉位狀態）。"""
    need_len = max(max(TREND_LS) + 1, TREND_VOL_WIN + 1)
    if len(daily_closes) < need_len:
        return None
    c_now = float(daily_closes[-1])
    rets = {}
    pos_cnt = 0
    for L in TREND_LS:
        prev = float(daily_closes[-1 - L])
        r = (c_now / prev - 1.0) if prev > 0 else 0.0
        rets[f"r{L}"] = round(r * 100.0, 2)
        if r > 0.0:
            pos_cnt += 1
    s = pos_cnt / len(TREND_LS)
    arr = np.asarray(daily_closes[-(TREND_VOL_WIN + 1):], dtype=float)
    lr = np.log(arr[1:] / arr[:-1])
    rv20 = float(np.std(lr, ddof=1) * math.sqrt(365.0))
    if not math.isfinite(rv20) or rv20 <= 0:
        rv20 = None
        w_vol = None
    else:
        w_vol = round(min(TREND_VOL_HI, max(TREND_VOL_LO, TREND_TARGET_VOL / rv20)), 3)
        rv20 = round(rv20, 4)
    return {
        "daily_close": round(c_now, 2),
        "pos_cnt": pos_cnt,
        "total_win": len(TREND_LS),
        "s": round(s, 4),
        "rv20": rv20,
        "w_vol": w_vol,
        **rets,
    }


def compute_trend_step(daily_closes: list[float], prev_in_pos: bool) -> tuple[bool, float | None, float | None, float | None]:
    """逐日單步因果決策，回傳 (new_in_pos, w_vol_or_zero_or_none, s_val, rv20)。"""
    need_len = max(max(TREND_LS) + 1, TREND_VOL_WIN + 1)
    if len(daily_closes) < need_len:
        return prev_in_pos, None, None, None
    c_now = float(daily_closes[-1])
    pos_cnt = sum(1.0 for L in TREND_LS if c_now > float(daily_closes[-1 - L]))
    s = pos_cnt / len(TREND_LS)
    arr = np.asarray(daily_closes[-(TREND_VOL_WIN + 1):], dtype=float)
    lr = np.log(arr[1:] / arr[:-1])
    rv20 = float(np.std(lr, ddof=1) * math.sqrt(365.0))
    if not math.isfinite(rv20) or rv20 <= 0:
        return prev_in_pos, None, s, None
    w_vol = min(TREND_VOL_HI, max(TREND_VOL_LO, TREND_TARGET_VOL / rv20))
    if not prev_in_pos:
        if s >= TREND_ENTER_S:
            return True, float(w_vol), s, rv20
        return False, 0.0, s, rv20
    else:
        if s < TREND_EXIT_S:
            return False, 0.0, s, rv20
        return True, float(w_vol), s, rv20


def fetch_latest_funding_rate(bar_close_utc: datetime) -> float:
    """僅於 8h 結算點（UTC 00/08/16）向 Binance 公開端點取實際資金費率；失敗退回 0.0。"""
    if bar_close_utc.hour not in (0, 8, 16) or bar_close_utc.minute != 0:
        return 0.0
    try:
        resp = requests.get(FUNDING_URL, params={"symbol": "ETHUSDT", "limit": 3}, timeout=5)
        resp.raise_for_status()
        items = resp.json()
        target_ms = int(bar_close_utc.timestamp() * 1000)
        for it in reversed(items):
            ft = int(it.get("fundingTime", 0))
            if abs(ft - target_ms) <= 120_000:
                return float(it.get("fundingRate", 0.0))
        if items:
            return float(items[-1].get("fundingRate", 0.0))
    except Exception as exc:
        logger.debug("V96 Shadow 取得資金費率失敗（以 0.0 計）：%s", exc)
    return 0.0


def fetch_closed_daily_closes(bar_close_utc: datetime) -> list[float]:
    """獨立輕量抓取截至 bar_close_utc 前已收盤之日線收盤價（不共用 data_feed 快取與鎖，最長 12s）。"""
    last_err = None
    data = None
    for attempt in range(2):
        try:
            resp = requests.get(
                data_feed.FUTURES_KLINES_URL,
                params={"symbol": "ETHUSDT", "interval": "1d", "limit": 85},
                timeout=6,
            )
            resp.raise_for_status()
            data = resp.json()
            break
        except Exception as exc:
            last_err = exc
            if attempt == 0:
                time.sleep(1)
    if not data:
        raise ConnectionError(f"V96 Shadow 日線抓取失敗：{last_err}")

    target_ms = int(bar_close_utc.timestamp() * 1000)
    closes = []
    for row in data:
        open_ms = int(row[0])
        close_ms = open_ms + 86_400_000  # 1d 收盤時間（UTC ms）
        if close_ms <= target_ms:
            closes.append(float(row[4]))
    return closes


def _fetch_isolated_q20_rank(eth_closed: pd.DataFrame) -> float | None:
    """獨立維護 Shadow 專用 Q20W30 歷史快取，絕不修改 data_feed._entry_history。"""
    global _shadow_q20_history
    cols = ["datetime", "high", "low", "close"]
    count = entry_overlays.Q20W30_HISTORY
    end = eth_closed["datetime"].iloc[-1]
    hours = pd.date_range(end=end, periods=count, freq="h")
    if _shadow_q20_history is None:
        cache_path = os.path.join(paths.CODE_DIR, "data", "ETHUSDT_1h_latest730d.csv")
        try:
            _shadow_q20_history = pd.read_csv(cache_path, usecols=cols, parse_dates=["datetime"])
        except (OSError, ValueError):
            _shadow_q20_history = eth_closed[cols].iloc[:0].copy()

    def _merge(rows):
        return (
            pd.concat([_shadow_q20_history, rows[cols]], ignore_index=True)
            .drop_duplicates("datetime", keep="last")
            .set_index("datetime")
            .reindex(hours)
            .rename_axis("datetime")
            .reset_index()
        )

    _shadow_q20_history = _merge(eth_closed)
    # 最多補 2 頁（約 2,000h），避免無快取時阻塞主循環；不足則安全退回 None
    for _ in range(2):
        missing = _shadow_q20_history[cols[1:]].isna().any(axis=1)
        if not missing.any():
            break
        start = _shadow_q20_history.loc[missing, "datetime"].iloc[0]
        utc_start = (start - timedelta(hours=8)).tz_localize("UTC")
        limit = min(999, int((end - start) / entry_overlays.HOUR) + 1)
        page = data_feed._fetch_from_binance(
            "ETHUSDT", "1h", limit, 1,
            start_ms=int(utc_start.timestamp() * 1000), timeout=4,
        )
        page = page[page["datetime"].isin(_shadow_q20_history.loc[missing, "datetime"])]
        if page.empty:
            break
        _shadow_q20_history = _merge(page)
    return entry_overlays.market_series(_shadow_q20_history, ct5=False, q20w30=True)[-1].vol_rank


def shadow_paths(paper: bool) -> dict[str, str]:
    ddir = paths.data_dir(paper)
    return {
        "dir": ddir,
        "state": os.path.join(ddir, "v96_shadow_state.json"),
        "trades": os.path.join(ddir, "v96_shadow_trades.csv"),
        "bars": os.path.join(ddir, "v96_shadow_bars.csv"),
    }


def _atomic_write_json(path: str, data: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    for attempt in range(4):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.02)


def _append_csv(path: str, header: list[str], row: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    exists = os.path.exists(path) and os.path.getsize(path) > 0
    with open(path, "a", encoding="utf-8-sig" if not exists else "utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=header)
        if not exists:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in header})


class V96ShadowEngine:
    """完全獨立的 V96 短線＋波段多單前瞻模擬引擎（支援動態調整 V96_SHADOW_CAPITAL / V96_SHADOW_RISK_PCT）。"""

    def __init__(
        self,
        state_path: str,
        trades_csv: str,
        bars_csv: str,
        capital: float | None = None,
        risk_pct: float | None = None,
    ):
        self.state_path = state_path
        self.trades_csv = trades_csv
        self.bars_csv = bars_csv
        self.target_capital = float(capital) if capital is not None else configured_capital()
        self.risk_pct, self.risk_f, self.trend_g1 = effective_sizing(risk_pct)
        self.state = self._load_or_init()
        self._sync_capital_from_env()
        self._sync_risk_from_env()

    def _default_state(self, cap: float) -> dict:
        now_str = datetime.now(UTC8).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "version": "V96_SHADOW_1.0",
            "started_at_utc8": now_str,
            "capital_base": cap,
            "initial_capital": cap,
            "risk_pct": self.risk_pct,
            "trend_g1": self.trend_g1,
            "net_capital_flow": 0.0,
            "capital_adjustments": [],
            "wallet": cap,
            "peak_equity": cap,
            "max_mdd_pct": 0.0,
            "min_equity": cap,
            "cum_net_usd": 0.0,
            "bar_counter": 0,
            "last_bar_time": None,
            "trade_seq": 0,
            "base_positions": {},        # "L" / "S" -> dict
            "base_last_exits": {"L": -9999, "S": -9999},
            "trend_in_pos": False,       # 日線遲滯狀態機（冷啟動從 False 開始，不追溯歷史）
            "trend_stopped_lock": False,
            "trend_position": None,      # None or dict
            "last_daily_signal_date": None,
            "pending_daily_wv": None,    # UTC 00:00 算出、待 UTC 01:00 執行的 w_vol
            "last_trend_s": None,
            "last_trend_rv20": None,
            "last_trend_detail": None,
            "entry_conditions": None,
            "last_q20_rank": None,
            "last_q20_paused": None,
            "last_close": None,
            "stats": {
                "total_trades": 0, "wins": 0, "losses": 0,
                "base_trades": 0, "base_net": 0.0,
                "trend_trades": 0, "trend_net": 0.0,
                "skips": 0,
            },
        }

    def _load_or_init(self) -> dict:
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception as exc:
                logger.info("[V96 SHADOW] 讀取狀態檔失敗，重新初始化：%s", exc)
        st = self._default_state(self.target_capital)
        _atomic_write_json(self.state_path, st)
        return st

    def _sync_capital_from_env(self):
        """若使用者修改了 .env 的 V96_SHADOW_CAPITAL，自動安全套用。"""
        old_cap = float(self.state.get("capital_base", 1500.0))
        new_cap = self.target_capital
        if abs(new_cap - old_cap) < 1e-6:
            return
        st = self.state
        has_activity = (
            st["stats"]["total_trades"] > 0
            or bool(st["base_positions"])
            or st["trend_position"] is not None
        )
        now_str = datetime.now(UTC8).strftime("%Y-%m-%d %H:%M:%S")
        if not has_activity:
            st["capital_base"] = new_cap
            st["initial_capital"] = new_cap
            st["wallet"] = new_cap
            st["peak_equity"] = new_cap
            st["min_equity"] = new_cap
            st["max_mdd_pct"] = 0.0
            st["capital_adjustments"].append({
                "time_utc8": now_str, "old_cap": old_cap, "new_cap": new_cap, "mode": "init_update",
            })
            logger.info("V96 Shadow 尚未有交易，已將模擬本金由 %.2f 更新為 %.2f USD", old_cap, new_cap)
        else:
            delta = round(new_cap - old_cap, 2)
            st["wallet"] = round(st["wallet"] + delta, 6)
            st["capital_base"] = new_cap
            st["net_capital_flow"] = round(st.get("net_capital_flow", 0.0) + delta, 2)
            st["peak_equity"] = max(st["peak_equity"] + max(0.0, delta), st["wallet"])
            st["capital_adjustments"].append({
                "time_utc8": now_str, "old_cap": old_cap, "new_cap": new_cap, "delta": delta, "mode": "adjust_flow",
            })
            logger.info("V96 Shadow 偵測到本金調整 %.2f → %.2f USD（差額 %+.2f 已計入錢包）", old_cap, new_cap, delta)
        self.save()

    def _sync_risk_from_env(self):
        """同步記錄目前生效的風險百分比與波段試單係數（僅影響後續新倉，不改動既有持倉）。"""
        st = self.state
        old_rp = st.get("risk_pct")
        old_g1 = st.get("trend_g1")
        if old_rp == self.risk_pct and old_g1 == self.trend_g1:
            return
        st["risk_pct"] = self.risk_pct
        st["trend_g1"] = self.trend_g1
        logger.info(
            "V96 Shadow 風險倍率同步：短線 %.2g%% 固定風險｜波段試單 g1=%.4f（對實盤零影響）",
            self.risk_pct,
            self.trend_g1,
        )
        self.save()

    def save(self):
        _atomic_write_json(self.state_path, self.state)

    def reset(self, capital: float | None = None, risk_pct: float | None = None):
        cap = float(capital) if capital is not None else configured_capital()
        self.target_capital = cap
        self.risk_pct, self.risk_f, self.trend_g1 = effective_sizing(risk_pct)
        for p in (self.trades_csv, self.bars_csv):
            if os.path.exists(p):
                os.remove(p)
        self.state = self._default_state(cap)
        self.save()

    def _used_margin(self) -> float:
        m = sum(float(p["mg"]) for p in self.state["base_positions"].values())
        tp = self.state["trend_position"]
        if tp is not None:
            m += float(tp["mg"])
        return m

    def equity(self, mark: float) -> float:
        upnl = 0.0
        for p in self.state["base_positions"].values():
            sg = 1.0 if p["side"] == "L" else -1.0
            upnl += sg * float(p["q"]) * (mark - float(p["avg"]))
        tp = self.state["trend_position"]
        if tp is not None:
            upnl += float(tp["q"]) * (mark - float(tp["avg"]))
        return float(self.state["wallet"]) + upnl

    def _record_closed_trade(self, rec: dict, mark: float):
        st = self.state
        st["cum_net_usd"] = round(st["cum_net_usd"] + rec["net_usd"], 4)
        st["stats"]["total_trades"] += 1
        if rec["net_usd"] > 0:
            st["stats"]["wins"] += 1
        elif rec["net_usd"] < 0:
            st["stats"]["losses"] += 1
        if rec["leg"] == "base":
            st["stats"]["base_trades"] += 1
            st["stats"]["base_net"] = round(st["stats"]["base_net"] + rec["net_usd"], 4)
        else:
            st["stats"]["trend_trades"] += 1
            st["stats"]["trend_net"] = round(st["stats"]["trend_net"] + rec["net_usd"], 4)

        rec["cum_net_usd"] = round(st["cum_net_usd"], 2)
        rec["equity_after_usd"] = round(self.equity(mark), 2)
        rec["capital_base_usd"] = round(st["capital_base"], 2)
        _append_csv(self.trades_csv, TRADES_HEADER, rec)

    def _close_base(self, side: str, exit_px: float, reason: str, bar_time_str: str, mark: float) -> dict:
        st = self.state
        p = st["base_positions"].pop(side)
        sg = 1.0 if side == "L" else -1.0
        q = float(p["q"])
        ep = float(p["ep"])
        gross = sg * q * (exit_px - ep)
        exit_cost = HC * float(p["cn"])
        total_cost = float(p["cost"]) + exit_cost
        fund = float(p["fund"])
        net = gross - total_cost - fund
        st["wallet"] = float(st["wallet"]) + gross - exit_cost
        st["base_last_exits"][side] = st["bar_counter"]

        t_in = datetime.strptime(p["entry_time_utc8"][:19], "%Y-%m-%d %H:%M:%S")
        t_out = datetime.strptime(bar_time_str[:19], "%Y-%m-%d %H:%M:%S")
        hold_h = max(1, int(round((t_out - t_in).total_seconds() / 3600.0)))
        rec = {
            "trade_id": p["id"], "leg": "base", "side": side, "layer": "-",
            "entry_time_utc8": p["entry_time_utc8"], "exit_time_utc8": bar_time_str,
            "hold_hours": hold_h,
            "entry_price": round(ep, 2), "exit_price": round(exit_px, 2),
            "move_pct": round(sg * (exit_px / ep - 1.0) * 100.0, 2),
            "init_notional": round(float(p["ntl"]), 1), "max_notional": round(float(p["ntl"]), 1),
            "fills": 2, "exit_reason": reason,
            "gross_usd": round(gross, 2), "cost_usd": round(total_cost, 2),
            "funding_usd": round(fund, 2), "net_usd": round(net, 2),
        }
        self._record_closed_trade(rec, mark)
        return rec

    def _close_trend(self, exit_px: float, reason: str, bar_time_str: str, mark: float) -> dict:
        st = self.state
        p = st["trend_position"]
        st["trend_position"] = None
        q = float(p["q"])
        ep = float(p["ep"])
        avg = float(p["avg"])
        gross = q * (exit_px - avg)
        exit_cost = HC * q * exit_px
        total_cost = float(p["cost"]) + exit_cost
        fund = float(p["fund"])
        net = gross - total_cost - fund
        st["wallet"] = float(st["wallet"]) + gross - exit_cost

        t_in = datetime.strptime(p["entry_time_utc8"][:19], "%Y-%m-%d %H:%M:%S")
        t_out = datetime.strptime(bar_time_str[:19], "%Y-%m-%d %H:%M:%S")
        hold_h = max(1.0, round((t_out - t_in).total_seconds() / 3600.0, 1))
        rec = {
            "trade_id": p["id"], "leg": "trend", "side": "L", "layer": f"L{p['layer']}",
            "entry_time_utc8": p["entry_time_utc8"], "exit_time_utc8": bar_time_str,
            "hold_hours": hold_h,
            "entry_price": round(ep, 2), "exit_price": round(exit_px, 2),
            "move_pct": round((exit_px / ep - 1.0) * 100.0, 2),
            "init_notional": round(float(p["ntl"]), 1), "max_notional": round(float(p["maxntl"]), 1),
            "fills": int(p["nfill"]) + 1, "exit_reason": reason,
            "gross_usd": round(gross, 2), "cost_usd": round(total_cost, 2),
            "funding_usd": round(fund, 2), "net_usd": round(net, 2),
        }
        self._record_closed_trade(rec, mark)
        return rec

    def process_bar(
        self,
        df_ind: pd.DataFrame,
        idx: int,
        q20_vol_rank: float | None,
        funding_rate: float = 0.0,
        daily_closes: list[float] | None = None,
    ) -> list[str]:
        """以最新已收盤小時 K 線推進一步（冪等，重複同根 bar 直接略過）。回傳本根事件文字列表。"""
        row = df_ind.iloc[idx]
        bar_open_utc8 = pd.Timestamp(row["datetime"]).to_pydatetime()
        bar_close_utc8 = bar_open_utc8 + timedelta(hours=1)
        bar_close_utc = (bar_close_utc8 - timedelta(hours=8)).replace(tzinfo=timezone.utc)
        bar_time_str = bar_close_utc8.strftime("%Y-%m-%d %H:%M:%S")

        st = self.state
        if st.get("last_bar_time") == bar_time_str:
            return []

        o_px = float(row["open"])
        h_px = float(row["high"])
        l_px = float(row["low"])
        c_px = float(row["close"])
        st["bar_counter"] += 1
        bc = st["bar_counter"]
        events: list[str] = []

        # 0. 記錄資金費（於 8h 結算點）
        if funding_rate != 0.0:
            for p in st["base_positions"].values():
                sg = 1.0 if p["side"] == "L" else -1.0
                pay = sg * funding_rate * float(p["q"]) * c_px
                p["fund"] = float(p["fund"]) + pay
                st["wallet"] = float(st["wallet"]) - pay
            tp = st["trend_position"]
            if tp is not None:
                pay = funding_rate * float(tp["q"]) * c_px
                tp["fund"] = float(tp["fund"]) + pay
                st["wallet"] = float(st["wallet"]) - pay

        # 1. 短線策略出場檢查（沿用現行 strategy.check_exit_long / short，與回測一致）
        for side in ("L", "S"):
            if side not in st["base_positions"]:
                continue
            p = st["base_positions"][side]
            if side == "L":
                ex = strategy.check_exit_long(
                    entry_price=float(p["ep"]),
                    entry_bar_counter=int(p["entry_bar"]),
                    current_bar_counter=bc,
                    bar_high=h_px, bar_low=l_px, bar_close=c_px,
                    extension_active=bool(p["ext_active"]),
                    extension_start_bar=int(p["ext_start"]),
                    running_mfe=float(p["running_mfe"]),
                    mh_reduced=bool(p["mh_reduced"]),
                    entry_regime=p["entry_regime"],
                )
                p["running_mfe"] = float(ex.get("running_mfe", p["running_mfe"]))
                p["mh_reduced"] = bool(ex.get("mh_reduced", p["mh_reduced"]))
            else:
                ex = strategy.check_exit_short(
                    entry_price=float(p["ep"]),
                    entry_bar_counter=int(p["entry_bar"]),
                    current_bar_counter=bc,
                    bar_high=h_px, bar_low=l_px, bar_close=c_px,
                    extension_active=bool(p["ext_active"]),
                    extension_start_bar=int(p["ext_start"]),
                    entry_regime=p["entry_regime"],
                )
            if ex.get("start_extension") and not p["ext_active"]:
                p["ext_active"] = True
                p["ext_start"] = bc
            if ex.get("exit"):
                rsn = str(ex["reason"])
                # 貼近實盤（realistic=True）：僅盤中 SafeNet 用觸發價，其餘每小時收盤巡檢以收盤市價成交
                xp_real = float(ex["exit_price"]) if rsn == "SafeNet" else c_px
                rec = self._close_base(side, xp_real, rsn, bar_time_str, c_px)
                events.append(f"短線 {side} 平倉({rec['exit_reason']}) @ ${rec['exit_price']:.2f} | 淨 {rec['net_usd']:+.2f} USD")

        # 2. 波段多單盤中硬止損檢查（同根衝突一律先判止損，零上帝視角）
        stopped_this_bar = False
        tp = st["trend_position"]
        if tp is not None and tp.get("stop_px") is not None and bc >= int(tp["stop_armed_bar"]):
            if l_px <= float(tp["stop_px"]):
                xp = min(o_px, float(tp["stop_px"]))
                tag = "PYR-TRAIL" if tp.get("stop_is_trail") else "PYR-STOP"
                rec = self._close_trend(xp, f"{tag}-L{tp['layer']}", bar_time_str, c_px)
                st["trend_stopped_lock"] = True
                stopped_this_bar = True
                events.append(f"波段 L 止損({rec['exit_reason']}) @ ${rec['exit_price']:.2f} | 淨 {rec['net_usd']:+.2f} USD")

        # 3. 日線 TSMOM 訊號判定與執行：
        #    - UTC 00:00（台北 08:00）收盤算日線訊號 → 存於 pending_daily_wv
        #    - UTC 01:00（台北 09:00）收盤執行開／平倉（與 V96/V97 delay=1h 100% 一致）
        if bar_close_utc.hour == 0:
            day_key = bar_close_utc.strftime("%Y-%m-%d")
            if st.get("last_daily_signal_date") != day_key:
                closes_1d = daily_closes if daily_closes is not None else fetch_closed_daily_closes(bar_close_utc)
                new_in, wv, s_val, rv20 = compute_trend_step(closes_1d, bool(st["trend_in_pos"]))
                st["trend_in_pos"] = bool(new_in)
                st["last_daily_signal_date"] = day_key
                st["last_trend_s"] = round(s_val, 4) if s_val is not None else None
                st["last_trend_rv20"] = round(rv20, 4) if rv20 is not None else None
                st["last_trend_detail"] = compute_trend_detail(closes_1d)
                st["pending_daily_wv"] = wv
        elif bar_close_utc.hour == 1:
            # 容錯：若於 UTC 00:00～01:00 間重啟錯過 UTC 00:00 計算，自動補抓截至 UTC 00:00 已收盤日線
            day_key = bar_close_utc.strftime("%Y-%m-%d")
            if st.get("pending_daily_wv") is None and st.get("last_daily_signal_date") != day_key:
                closes_1d = daily_closes if daily_closes is not None else fetch_closed_daily_closes(bar_close_utc - timedelta(hours=1))
                new_in, wv_calc, s_val, rv20 = compute_trend_step(closes_1d, bool(st["trend_in_pos"]))
                st["trend_in_pos"] = bool(new_in)
                st["last_daily_signal_date"] = day_key
                st["last_trend_s"] = round(s_val, 4) if s_val is not None else None
                st["last_trend_rv20"] = round(rv20, 4) if rv20 is not None else None
                st["last_trend_detail"] = compute_trend_detail(closes_1d)
                st["pending_daily_wv"] = wv_calc
            if st.get("pending_daily_wv") is not None:
                wv = float(st["pending_daily_wv"])
                st["pending_daily_wv"] = None
                if wv <= 0.0:
                    st["trend_stopped_lock"] = False
                    if st["trend_position"] is not None:
                        layer_now = st["trend_position"]["layer"]
                        rec = self._close_trend(c_px, f"TREND-L{layer_now}", bar_time_str, c_px)
                        events.append(f"波段 L 動能出場({rec['exit_reason']}) @ ${rec['exit_price']:.2f} | 淨 {rec['net_usd']:+.2f} USD")
                else:
                    if st["trend_position"] is None and not st["trend_stopped_lock"]:
                        eq_now = self.equity(c_px)
                        basis = trend_basis(eq_now, float(st["capital_base"]))
                        q = floor_qty(self.trend_g1 * wv * basis / c_px)
                        ntl = q * c_px
                        free = eq_now - self._used_margin()
                        if ntl >= MIN_NTL and free >= ntl / LEV - 1e-9:
                            st["trade_seq"] += 1
                            cost = HC * ntl
                            st["wallet"] = float(st["wallet"]) - cost
                            stop0 = c_px * (1.0 - TREND_STOP0_D)
                            st["trend_position"] = {
                                "id": f"V96T-{st['trade_seq']:04d}",
                                "entry_time_utc8": bar_time_str,
                                "ep": c_px, "avg": c_px, "q": q, "q0": q,
                                "ntl": ntl, "maxntl": ntl, "mg": ntl / LEV,
                                "cost": cost, "fund": 0.0, "nfill": 1,
                                "layer": 0, "peak_c": c_px,
                                "stop_px": stop0, "stop_is_trail": False,
                                "stop_armed_bar": bc + 1,
                            }
                            events.append(f"波段 L 試單開倉(L0) {q:.3f} ETH @ ${c_px:.2f}（名目 ${ntl:.0f}，安全網 ${stop0:.2f}）")
                        elif q > 0:
                            st["stats"]["skips"] += 1

        # 4. 每小時收盤：更新創高價、檢查波段金字塔加碼、更新只升不降之追蹤止損（次根生效）
        tp = st["trend_position"]
        if (not stopped_this_bar) and tp is not None:
            if c_px > float(tp["peak_c"]):
                tp["peak_c"] = c_px
            ep = float(tp["ep"])
            q0 = float(tp["q0"])
            eq_now = self.equity(c_px)
            free = eq_now - self._used_margin()
            if tp["layer"] == 0 and c_px >= ep * (1.0 + TREND_T1):
                dq = min(q0, floor_qty(max(0.0, free * LEV / c_px)))
                if dq * c_px >= MIN_NTL - 1e-9:
                    cost = HC * dq * c_px
                    st["wallet"] = float(st["wallet"]) - cost
                    tp["cost"] = float(tp["cost"]) + cost
                    new_q = round(float(tp["q"]) + dq, 6)
                    tp["avg"] = (float(tp["avg"]) * float(tp["q"]) + c_px * dq) / new_q
                    tp["q"] = new_q
                    tp["mg"] = new_q * float(tp["avg"]) / LEV
                    tp["maxntl"] = max(float(tp["maxntl"]), new_q * c_px)
                    tp["nfill"] = int(tp["nfill"]) + 1
                    tp["layer"] = 1
                    tp["stop_armed_bar"] = min(int(tp["stop_armed_bar"]), bc + 1)
                    events.append(f"波段 L 金字塔加碼(L1 2x) +{dq:.3f} ETH @ ${c_px:.2f}（總倉 {new_q:.3f} ETH）")
            elif tp["layer"] == 1 and c_px >= ep * (1.0 + TREND_T2):
                dq = min(q0, floor_qty(max(0.0, free * LEV / c_px)))
                if dq * c_px >= MIN_NTL - 1e-9:
                    cost = HC * dq * c_px
                    st["wallet"] = float(st["wallet"]) - cost
                    tp["cost"] = float(tp["cost"]) + cost
                    new_q = round(float(tp["q"]) + dq, 6)
                    tp["avg"] = (float(tp["avg"]) * float(tp["q"]) + c_px * dq) / new_q
                    tp["q"] = new_q
                    tp["mg"] = new_q * float(tp["avg"]) / LEV
                    tp["maxntl"] = max(float(tp["maxntl"]), new_q * c_px)
                    tp["nfill"] = int(tp["nfill"]) + 1
                    tp["layer"] = 2
                    tp["stop_armed_bar"] = min(int(tp["stop_armed_bar"]), bc + 1)
                    events.append(f"波段 L 金字塔加碼(L2 3x) +{dq:.3f} ETH @ ${c_px:.2f}（總倉 {new_q:.3f} ETH）")

            if tp["layer"] >= 1:
                floor_px = ep * (TREND_STOP1_MULT if tp["layer"] == 1 else TREND_STOP2_MULT)
                trail_px = float(tp["peak_c"]) * (1.0 - TREND_TRAIL_D)
                cand = max(floor_px, trail_px)
                if tp.get("stop_px") is None or cand > float(tp["stop_px"]):
                    tp["stop_px"] = cand
                    tp["stop_is_trail"] = bool(trail_px > floor_px + 1e-9)

        # 5. 短線策略開倉（強制套用 Q20W30 低波動擋單 ＋ 3% 固定風險 5x）
        q20_paused = (q20_vol_rank is None) or entry_overlays.is_paused(q20_vol_rank)
        st["last_q20_rank"] = round(float(q20_vol_rank), 2) if q20_vol_rank is not None else None
        st["last_q20_paused"] = bool(q20_paused)

        if not q20_paused:
            # 構建給 strategy.evaluate_* 用的虛擬持倉字典（僅需 sub_strategy）
            open_map = {f"shadow_{k}": {"sub_strategy": k} for k in st["base_positions"]}
            for side in ("L", "S"):
                if side in st["base_positions"]:
                    continue
                if side == "L":
                    sig = strategy.evaluate_long_signal(
                        df=df_ind, idx=idx, open_positions=open_map,
                        last_exits=st["base_last_exits"], bar_counter=bc,
                        monthly_pnl_l=0.0, monthly_entries_l=0,
                    )
                else:
                    sig = strategy.evaluate_short_signal(
                        df=df_ind, idx=idx, open_positions=open_map,
                        last_exits=st["base_last_exits"], bar_counter=bc,
                        monthly_pnl_s=0.0, monthly_entries_s=0,
                    )
                if sig:
                    wal = float(st["wallet"])
                    q = floor_qty((self.risk_f * wal / STOP_D[side]) / c_px)
                    ntl = q * c_px
                    eq_now = self.equity(c_px)
                    free = eq_now - self._used_margin()
                    if ntl >= MIN_NTL and free >= ntl / LEV - 1e-9:
                        st["trade_seq"] += 1
                        cost = HC * ntl
                        st["wallet"] = wal - cost
                        rg = strategy.classify_regime(sig["indicators"].get("sma_slope"))
                        st["base_positions"][side] = {
                            "id": f"V96B-{st['trade_seq']:04d}",
                            "side": side, "entry_time_utc8": bar_time_str,
                            "entry_bar": bc, "ep": c_px, "avg": c_px, "q": q,
                            "ntl": ntl, "cn": ntl, "mg": ntl / LEV,
                            "cost": cost, "fund": 0.0,
                            "ext_active": False, "ext_start": 0,
                            "running_mfe": 0.0, "mh_reduced": False,
                            "entry_regime": rg,
                        }
                        events.append(f"短線 {side} 開倉 {q:.3f} ETH @ ${c_px:.2f}（名目 ${ntl:.0f}，保證金 ${ntl/LEV:.0f}）")
                    else:
                        st["stats"]["skips"] += 1

        # 5b. 若首次啟動尚未經過 UTC 00:00，補抓一次已收盤日線細節（純供顯示還缺什麼條件，不觸發開倉）
        if st.get("last_trend_detail") is None:
            try:
                last_utc0 = bar_close_utc.replace(hour=0, minute=0, second=0, microsecond=0)
                closes_preview = daily_closes if daily_closes is not None else fetch_closed_daily_closes(last_utc0)
                detail = compute_trend_detail(closes_preview)
                if detail is not None:
                    st["last_trend_detail"] = detail
                    if st.get("last_trend_s") is None:
                        st["last_trend_s"] = detail["s"]
                    if st.get("last_trend_rv20") is None:
                        st["last_trend_rv20"] = detail["rv20"]
            except Exception as exc:
                logger.info("[V96 SHADOW] 預覽日線動能略過：%s", exc)

        # 5c. 產出逐條進場條件檢查（短線 L / 短線 S / 波段多單，供 Viewer 與 /v96 顯示還缺什麼條件）
        st["entry_conditions"] = self._build_entry_conditions(df_ind, idx, q20_vol_rank, c_px)

        # 6. 更新權益、MDD 與每小時快照
        eq_end = self.equity(c_px)
        unr = eq_end - float(st["wallet"])
        st["last_close"] = c_px
        st["last_bar_time"] = bar_time_str
        st["peak_equity"] = max(float(st["peak_equity"]), eq_end)
        st["min_equity"] = min(float(st["min_equity"]), eq_end)
        dd_pct = (st["peak_equity"] - eq_end) / st["peak_equity"] * 100.0 if st["peak_equity"] > 0 else 0.0
        st["max_mdd_pct"] = max(float(st["max_mdd_pct"]), dd_pct)
        self.save()

        tp_now = st["trend_position"]
        _append_csv(self.bars_csv, BARS_HEADER, {
            "bar_time_utc8": bar_time_str,
            "close": round(c_px, 2),
            "wallet_usd": round(float(st["wallet"]), 2),
            "equity_usd": round(eq_end, 2),
            "unrealized_usd": round(unr, 2),
            "used_margin_usd": round(self._used_margin(), 2),
            "mdd_pct": round(dd_pct, 2),
            "q20_rank": st["last_q20_rank"],
            "q20_paused": st["last_q20_paused"],
            "trend_s": st["last_trend_s"],
            "trend_rv20": st["last_trend_rv20"],
            "trend_in_pos": st["trend_in_pos"],
            "base_open_count": len(st["base_positions"]),
            "trend_layer": f"L{tp_now['layer']}" if tp_now else "-",
            "trend_stop_px": round(float(tp_now["stop_px"]), 2) if tp_now and tp_now.get("stop_px") else "",
        })
        return events

    def _build_entry_conditions(
        self,
        df_ind: pd.DataFrame,
        idx: int,
        q20_vol_rank: float | None,
        c_px: float,
    ) -> dict:
        """構建短線 L / 短線 S / 波段多單之逐條進場條件清單（明確標示還缺哪些條件）。"""
        st = self.state
        row = df_ind.iloc[idx]
        bc = int(st["bar_counter"])
        q20_ok = (q20_vol_rank is not None) and (not entry_overlays.is_paused(q20_vol_rank))
        q20_detail = (
            f"排名 {q20_vol_rank:.1f}（需 ≥ 20）" if q20_vol_rank is not None else "歷史 K 線不足（暫擋）"
        )

        # 15 根突破距離（下一根 close 基準或當根比對）
        brk_max = row.get("breakout_15bar_max")
        brk_min = row.get("breakout_15bar_min")
        slope = row.get("sma_slope")
        slope_ok_val = slope is not None and not (isinstance(slope, float) and math.isnan(slope))
        slope_pct = float(slope) * 100.0 if slope_ok_val else None

        sides_out = {}
        for side in ("L", "S"):
            gates = []
            # 1. Q20W30 低波動
            gates.append({"label": "Q20W30 低波動", "ok": q20_ok, "detail": q20_detail})

            # 2. GK 壓縮
            gk_col = "gk_pctile" if side == "L" else "gk_pctile_s"
            gk_th = strategy.L_GK_THRESH if side == "L" else strategy.S_GK_THRESH
            gk_v = row.get(gk_col)
            gk_valid = gk_v is not None and not (isinstance(gk_v, float) and math.isnan(gk_v))
            gk_ok = bool(gk_valid and float(gk_v) < gk_th)
            gates.append({
                "label": f"GK 壓縮（<{gk_th}）",
                "ok": gk_ok,
                "detail": f"目前 {float(gk_v):.1f}" if gk_valid else "暖機中",
            })

            # 3. 15 根突破
            if side == "L":
                brk_ok = bool(row.get("breakout_long", False))
                if brk_max is not None and not (isinstance(brk_max, float) and math.isnan(brk_max)):
                    b_lv = float(brk_max)
                    dist = (b_lv - c_px) / c_px * 100.0 if c_px > 0 else 0.0
                    brk_det = f"收盤 ${c_px:.2f} vs 高點 ${b_lv:.2f}（{'已突破' if brk_ok else f'差 {dist:+.2f}%'}）"
                else:
                    brk_det = "暖機中"
                gates.append({"label": "15 根向上突破", "ok": brk_ok, "detail": brk_det})
            else:
                brk_ok = bool(row.get("breakout_short", False))
                if brk_min is not None and not (isinstance(brk_min, float) and math.isnan(brk_min)):
                    b_lv = float(brk_min)
                    dist = (b_lv - c_px) / c_px * 100.0 if c_px > 0 else 0.0
                    brk_det = f"收盤 ${c_px:.2f} vs 低點 ${b_lv:.2f}（{'已跌破' if brk_ok else f'差 {dist:+.2f}%'}）"
                else:
                    brk_det = "暖機中"
                gates.append({"label": "15 根向下跌破", "ok": brk_ok, "detail": brk_det})

            # 4. SMA200 趨勢斜率過濾
            if side == "L":
                rg_ok = not bool(row.get("regime_block_l", False))
                rg_det = f"斜率 {slope_pct:+.2f}%（需 ≤ +4.5%）" if slope_pct is not None else "暖機中"
            else:
                rg_ok = not bool(row.get("regime_block_s", False))
                rg_det = f"斜率 {slope_pct:+.2f}%（需 |斜率| ≥ 1.0%）" if slope_pct is not None else "暖機中"
            gates.append({"label": "趨勢斜率過濾", "ok": rg_ok, "detail": rg_det})

            # 5. 時段與星期
            sess_ok = bool(row.get("session_ok_l" if side == "L" else "session_ok_s", False))
            h8 = int(row.get("hour_utc8", -1))
            w8 = int(row.get("weekday_utc8", -1))
            wk_names = ["一", "二", "三", "四", "五", "六", "日"]
            wk_str = wk_names[w8] if 0 <= w8 <= 6 else "?"
            gates.append({
                "label": "交易時段與星期",
                "ok": sess_ok,
                "detail": f"週{wk_str} {h8:02d}:00（{'可開單' if sess_ok else '封鎖時段/日'}）",
            })

            # 6. 持倉與冷卻
            has_pos = side in st["base_positions"]
            cd_need = strategy.L_EXIT_CD if side == "L" else strategy.S_EXIT_CD
            last_ex = int(st["base_last_exits"].get(side, -9999))
            cd_rem = max(0, cd_need - (bc - last_ex)) if last_ex > -9999 else 0
            pos_cd_ok = (not has_pos) and (cd_rem == 0)
            if has_pos:
                pos_cd_det = "已有同向持倉（上限 1 筆）"
            elif cd_rem > 0:
                pos_cd_det = f"出場冷卻剩 {cd_rem}/{cd_need} 小時"
            else:
                pos_cd_det = "空手且無冷卻"
            gates.append({"label": "持倉與冷卻", "ok": pos_cd_ok, "detail": pos_cd_det})

            blocked = [g["label"] for g in gates if not g["ok"]]
            sides_out[side] = {
                "can_open": len(blocked) == 0,
                "gates": gates,
                "blocked_by": blocked,
            }

        # 波段多單（日線 TSMOM＋金字塔）進場／加碼條件
        td = st.get("last_trend_detail")
        tp = st.get("trend_position")
        t_gates = []
        if td:
            for L in TREND_LS:
                rv = td.get(f"r{L}")
                ok_r = rv is not None and float(rv) > 0.0
                t_gates.append({
                    "label": f"日線 {L} 日動能",
                    "ok": ok_r,
                    "detail": f"{float(rv):+.2f}%（需 > 0%）" if rv is not None else "暖機中",
                })
            pos_cnt = int(td.get("pos_cnt", 0))
            s_val = float(td.get("s", 0.0))
            if tp is None:
                s_ok = s_val >= TREND_ENTER_S
                t_gates.append({
                    "label": "綜合動能門檻（≥ 3/4）",
                    "ok": s_ok,
                    "detail": f"目前 {pos_cnt}/4（s={s_val:.2f}，每日 08:00 判定、09:00 進場）",
                })
                lock_ok = not bool(st.get("trend_stopped_lock"))
                t_gates.append({
                    "label": "止損鎖定狀態",
                    "ok": lock_ok,
                    "detail": "未鎖定（可開新倉）" if lock_ok else "本段已止損，待日線動能 < 2/4 重置",
                })
                t_blocked = []
                if not s_ok:
                    t_blocked.append(f"日線動能 {pos_cnt}/4（還缺 {max(0, 3 - pos_cnt)} 個窗口翻正）")
                if not lock_ok:
                    t_blocked.append("本段已止損鎖定")
                t_mode = "entry"
                t_can = (len(t_blocked) == 0)
            else:
                ep = float(tp["ep"])
                layer = int(tp["layer"])
                hold_ok = s_val >= TREND_EXIT_S
                t_gates.append({
                    "label": "續抱動能門檻（≥ 2/4）",
                    "ok": hold_ok,
                    "detail": f"目前 {pos_cnt}/4（跌破 2/4 則次日 09:00 平倉）",
                })
                if layer == 0:
                    tgt = ep * (1.0 + TREND_T1)
                    dist = (tgt - c_px) / c_px * 100.0 if c_px > 0 else 0.0
                    t_gates.append({
                        "label": "加碼至 2x（L1，+8%）",
                        "ok": False,
                        "detail": f"需收盤 ≥ ${tgt:.2f}（目前差 {dist:+.2f}%）",
                    })
                elif layer == 1:
                    tgt = ep * (1.0 + TREND_T2)
                    dist = (tgt - c_px) / c_px * 100.0 if c_px > 0 else 0.0
                    t_gates.append({
                        "label": "加碼至 3x（L2，+18%）",
                        "ok": False,
                        "detail": f"需收盤 ≥ ${tgt:.2f}（目前差 {dist:+.2f}%）",
                    })
                else:
                    t_gates.append({"label": "金字塔層級", "ok": True, "detail": "已達滿倉 L2（3x），12% 高點追蹤保護中"})
                t_blocked = [] if hold_ok else ["日線動能已跌破 2/4（待 09:00 出場）"]
                t_mode = f"holding_L{layer}"
                t_can = True
        else:
            t_gates.append({"label": "日線動能資料", "ok": False, "detail": "等待日線資料載入"})
            t_blocked = ["日線動能資料尚未載入"]
            t_mode = "waiting"
            t_can = False

        return {
            "short_L": sides_out["L"],
            "short_S": sides_out["S"],
            "trend_L": {
                "mode": t_mode,
                "can_open": t_can,
                "gates": t_gates,
                "blocked_by": t_blocked,
            },
        }


def run_hourly_hook(
    df_ind: pd.DataFrame,
    idx: int,
    eth_closed: pd.DataFrame,
    paper: bool,
    existing_market=None,
    notify_fn=None,
):
    """供 main_eth.py 每小時主循環尾端呼叫（獨立鎖＋完整隔離，絕不影響實盤）。"""
    if not is_enabled():
        return []
    with _SHADOW_LOCK:
        sp = shadow_paths(paper)
        eng = V96ShadowEngine(sp["state"], sp["trades"], sp["bars"])

        q20_rank = None
        if existing_market is not None and getattr(existing_market, "vol_rank", None) is not None:
            q20_rank = existing_market.vol_rank
        else:
            try:
                q20_rank = _fetch_isolated_q20_rank(eth_closed)
            except Exception as exc:
                logger.info("[V96 SHADOW] 無法取得 Q20W30 排名（本小時保守略過短線新倉）：%s", exc)

        bar_open_utc8 = pd.Timestamp(df_ind.iloc[idx]["datetime"]).to_pydatetime()
        bar_close_utc = (bar_open_utc8 + timedelta(hours=1) - timedelta(hours=8)).replace(tzinfo=timezone.utc)
        fr = fetch_latest_funding_rate(bar_close_utc)

        events = eng.process_bar(df_ind, idx, q20_vol_rank=q20_rank, funding_rate=fr)
        for ev in events:
            logger.info("[V96 SHADOW] %s", ev)

        if events and notify_enabled() and notify_fn is not None:
            eq = eng.equity(float(df_ind.iloc[idx]["close"]))
            net = eq - float(eng.state["initial_capital"]) - float(eng.state.get("net_capital_flow", 0.0))
            msg = (
                "<b>🧪 V96 SHADOW 動態（純觀察模擬）</b>\n"
                "━━━━━━━━━━━━━━━\n"
                + "\n".join(f"• {e}" for e in events)
                + f"\n💼 模擬權益：${eq:.2f}（累計 {net:+.2f} USD｜本金基準 ${eng.state['capital_base']:.0f}）"
            )
            try:
                notify_fn(msg, include_groups=False)
            except Exception:
                pass
        return events


def format_status_report(paper: bool, html: bool = False, recent_trades: int = 5) -> str:
    """純唯讀產出 V96 Shadow 狀態報表（絕不寫檔、絕不干擾實盤或主循環）。"""
    sp = shadow_paths(paper)
    with _SHADOW_LOCK:
        if not os.path.exists(sp["state"]):
            rp_w, _, g1_w = effective_sizing()
            return (
                "🧪 V96 SHADOW 尚未啟動或尚無紀錄。\n"
                f"設定：V96_SHADOW_ENABLED={'Y' if is_enabled() else 'N'}｜"
                f"V96_SHADOW_CAPITAL=${configured_capital():.0f}｜"
                f"V96_SHADOW_RISK_PCT={rp_w:g}%（g1={g1_w:.4f}）"
            )
        with open(sp["state"], "r", encoding="utf-8") as f:
            st = json.load(f)
        recent_rows = []
        if recent_trades > 0 and os.path.exists(sp["trades"]):
            try:
                with open(sp["trades"], "r", encoding="utf-8-sig") as f:
                    recent_rows = list(csv.DictReader(f))[-recent_trades:]
            except Exception:
                recent_rows = []

    mark = float(st.get("last_close") or 0.0)
    upnl = 0.0
    if mark > 0:
        for p in st.get("base_positions", {}).values():
            sg = 1.0 if p["side"] == "L" else -1.0
            upnl += sg * float(p["q"]) * (mark - float(p["avg"]))
        tp_u = st.get("trend_position")
        if tp_u is not None:
            upnl += float(tp_u["q"]) * (mark - float(tp_u["avg"]))
    eq = float(st["wallet"]) + upnl
    unr = upnl
    net_total = eq - float(st["initial_capital"]) - float(st.get("net_capital_flow", 0.0))
    ret_pct = net_total / max(float(st["capital_base"]), 1.0) * 100.0
    stats = st["stats"]
    wr = (stats["wins"] / stats["total_trades"] * 100.0) if stats["total_trades"] > 0 else 0.0

    env_cap = configured_capital()
    cap_note = f"${st['capital_base']:.0f}"
    if abs(env_cap - float(st["capital_base"])) >= 1e-6:
        cap_note += f"（.env 已改為 ${env_cap:.0f}，下根整點生效）"

    env_rp, _, env_g1 = effective_sizing()
    st_rp, _, st_g1_default = effective_sizing(st.get("risk_pct") if st.get("risk_pct") is not None else 3.0)
    raw_g1 = st.get("trend_g1")
    st_g1 = float(raw_g1) if (raw_g1 is not None and math.isfinite(float(raw_g1)) and float(raw_g1) > 0) else st_g1_default
    risk_note = f"短線 {st_rp:g}% 固定風險｜波段試單 g1={st_g1:.4f}"
    if abs(env_rp - st_rp) >= 1e-6:
        risk_note += f"（.env 已改為 {env_rp:g}% / g1={env_g1:.4f}，下根整點生效）"

    rv20_text = f"{st['last_trend_rv20']*100:.1f}%" if st.get("last_trend_rv20") else "N/A"
    s_text = st.get("last_trend_s") if st.get("last_trend_s") is not None else "待UTC00:00"
    b = (lambda s: f"<b>{s}</b>") if html else (lambda s: s)
    lines = [
        b("🧪 V96 SHADOW 前瞻觀察報表（純模擬）"),
        "━━━━━━━━━━━━━━━",
        f"啟用狀態：{'🟢 開啟' if is_enabled() else '⏸ 關閉'}｜開始：{st['started_at_utc8'][:16]}",
        f"最新 K 線：{st.get('last_bar_time') or '尚未推進'}（ETH ${mark:.2f}）",
        f"模擬本金基準：{cap_note}",
        f"風險倍率：{risk_note}",
        "",
        b("💰 模擬績效"),
        f"  權益：${eq:.2f}（錢包 ${st['wallet']:.2f}｜浮盈 {unr:+.2f}）",
        f"  累計淨利：{net_total:+.2f} USD（{ret_pct:+.2f}%）｜最大回撤：{st['max_mdd_pct']:.2f}%",
        f"  已平倉：{stats['total_trades']} 筆（{stats['wins']}W {stats['losses']}L，勝率 {wr:.1f}%）",
        f"  各策略淨利：短線 {stats['base_net']:+.2f}（{stats['base_trades']}筆）｜波段多 {stats['trend_net']:+.2f}（{stats['trend_trades']}筆）",
        "",
        b("📡 市場與信號狀態"),
        f"  Q20W30 波動排名：{st.get('last_q20_rank') if st.get('last_q20_rank') is not None else 'N/A'}（{'🔴 暫停短線' if st.get('last_q20_paused') else '🟢 允許短線'}）",
        f"  日線 TSMOM：s={s_text}｜20d波動={rv20_text}｜狀態={'📈 多頭' if st['trend_in_pos'] else '🏖 空手'}",
    ]
    ec = st.get("entry_conditions")
    if isinstance(ec, dict):
        lines.append("")
        lines.append(b("🎯 進場條件（還缺什麼）"))
        for key, title in (("short_L", "短線做多 L"), ("short_S", "短線做空 S"), ("trend_L", "波段多單")):
            blk = (ec.get(key) or {}).get("blocked_by") or []
            if not blk:
                lines.append(f"  • {title}：✅ 條件已滿足")
            else:
                lines.append(f"  • {title}：❌ 缺 {'、'.join(blk)}")
    lines += [
        "",
        b("🎰 當前模擬持倉"),
    ]

    has_pos = False
    for side in ("L", "S"):
        p = st["base_positions"].get(side)
        if p:
            has_pos = True
            sg = 1.0 if side == "L" else -1.0
            pnl_u = sg * float(p["q"]) * (mark - float(p["avg"])) if mark > 0 else 0.0
            lines.append(
                f"  • 短線 {side}：{p['q']:.3f} ETH @ ${p['ep']:.2f}（名目 ${p['ntl']:.0f}｜保證金 ${p['mg']:.0f}｜浮盈 {pnl_u:+.2f}）"
            )
    tp = st.get("trend_position")
    if tp:
        has_pos = True
        pnl_u = float(tp["q"]) * (mark - float(tp["avg"])) if mark > 0 else 0.0
        next_add = (
            f"L1 @ ${tp['ep']*(1+TREND_T1):.2f}" if tp["layer"] == 0
            else (f"L2 @ ${tp['ep']*(1+TREND_T2):.2f}" if tp["layer"] == 1 else "已滿 3x")
        )
        lines.append(
            f"  • 波段 L (L{tp['layer']})：{tp['q']:.3f} ETH 均價 ${tp['avg']:.2f}（名目 ${tp['q']*mark:.0f}｜浮盈 {pnl_u:+.2f}）"
        )
        lines.append(
            f"    🛡 止損 ${tp['stop_px']:.2f}（{'12%追蹤' if tp.get('stop_is_trail') else '地板/安全網'}）｜⬆️ 下層加碼：{next_add}"
        )
    if not has_pos:
        lines.append("  空手待命中 🏖")

    if recent_rows:
        lines.append("")
        lines.append(b(f"📝 最近 {len(recent_rows)} 筆平倉"))
        for r in recent_rows:
            leg_lb = "波段" if r["leg"] == "trend" else "短線"
            lines.append(
                f"  • {r['exit_time_utc8'][5:16]} {leg_lb}{r['side']}({r['exit_reason']}) "
                f"${r['entry_price']}→${r['exit_price']} 淨 {float(r['net_usd']):+.2f}"
            )

    return "\n".join(lines)
