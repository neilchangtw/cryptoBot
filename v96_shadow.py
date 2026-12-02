"""V96 獨立前瞻觀察（SHADOW）引擎 — 完全不影響現行實盤下單、倉位或帳本。

規格 100% 對齊 V96（10/10 過關）與 V97（E1～E8 零誤差驗證）：
  - 短線腿：V14+R+V25-D + Q20W30 低波動擋單 + 3% 固定風險 5x 全倉
  - 波段多腿：日線 TSMOM 遲滯帶 Ls=(10,20,40,60), enter>=0.75, exit<0.50,
              w_vol=clip(0.65/rv20, 0.25, 1.60), 平方根次線性複利,
              三層硬止損金字塔（試單 g1=0.28 / -8%安全網；+8%加碼2x地板0%；
              +18%加碼3x地板+8%；Layer 1/2 啟用創高收盤 -12% 動態追蹤止盈）
  - 雙向單邊成本 11.25bp（來回 22.5bp）＋ 8h 實際公開資金費率

環境變數（.env 可隨時調整，重啟生效）：
  - V96_SHADOW_ENABLED=Y       是否啟用（預設 Y；設 N 完全停用）
  - V96_SHADOW_CAPITAL=1500    模擬本金 USD（預設 1500，可自行調成 2000、1000、500 等）
  - V96_SHADOW_NOTIFY=N        開平／加碼時是否額外私聊推播 Telegram（預設 N，改 Y 開啟）
"""
from __future__ import annotations

import csv
import json
import logging
import math
import os
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

import data_feed
import entry_overlays
import paths
import strategy

logger = logging.getLogger("v96_shadow")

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
        logger.warning("V96_SHADOW_CAPITAL=%r 無效，退回預設 1500", raw)
        return 1500.0


def floor_qty(q: float) -> float:
    return math.floor(max(0.0, q) / STEP + 1e-9) * STEP


def trend_basis(equity: float, cap: float) -> float:
    if equity <= 0:
        return 0.0
    if equity <= cap:
        return equity
    return cap * math.sqrt(equity / cap)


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
    """抓取截至 bar_close_utc（UTC 00:00 收盤）前已收盤之日線收盤價（至少 70 天）。"""
    df_1d = data_feed.fetch_klines("ETHUSDT", "1d", limit=85)
    # data_feed['datetime'] 為開盤時間 UTC+8 → 開盤 UTC = datetime - 8h，收盤 UTC = 開盤 UTC + 24h
    close_utc = df_1d["datetime"] - pd.Timedelta(hours=8) + pd.Timedelta(hours=24)
    target_naive = bar_close_utc.replace(tzinfo=None)
    closed = df_1d[close_utc <= target_naive]
    return [float(x) for x in closed["close"].tolist()]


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
    os.replace(tmp, path)


def _append_csv(path: str, header: list[str], row: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    exists = os.path.exists(path) and os.path.getsize(path) > 0
    with open(path, "a", encoding="utf-8-sig" if not exists else "utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=header)
        if not exists:
            writer.writeheader()
        writer.writerow({k: row.get(k, "") for k in header})


class V96ShadowEngine:
    """完全獨立的 V96 雙腿前瞻模擬引擎（支援動態調整 V96_SHADOW_CAPITAL 環境變數）。"""

    def __init__(self, state_path: str, trades_csv: str, bars_csv: str, capital: float | None = None):
        self.state_path = state_path
        self.trades_csv = trades_csv
        self.bars_csv = bars_csv
        self.target_capital = float(capital) if capital is not None else configured_capital()
        self.state = self._load_or_init()
        self._sync_capital_from_env()

    def _default_state(self, cap: float) -> dict:
        now_str = datetime.now(UTC8).strftime("%Y-%m-%d %H:%M:%S")
        return {
            "version": "V96_SHADOW_1.0",
            "started_at_utc8": now_str,
            "capital_base": cap,
            "initial_capital": cap,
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
                logger.warning("讀取 V96 Shadow 狀態檔失敗，重新初始化：%s", exc)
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

    def save(self):
        _atomic_write_json(self.state_path, self.state)

    def reset(self, capital: float | None = None):
        cap = float(capital) if capital is not None else configured_capital()
        self.target_capital = cap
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

        # 1. 短線腿出場檢查（沿用現行 strategy.check_exit_long / short，與回測一致）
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

        # 2. 波段多腿盤中硬止損檢查（同根衝突一律先判止損，零上帝視角）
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
                        q = floor_qty(TREND_G1 * wv * basis / c_px)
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

        # 5. 短線腿開倉（強制套用 Q20W30 低波動擋單 ＋ 3% 固定風險 5x）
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
                    q = floor_qty((BASE_RISK_F * wal / STOP_D[side]) / c_px)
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


def run_hourly_hook(
    df_ind: pd.DataFrame,
    idx: int,
    eth_closed: pd.DataFrame,
    paper: bool,
    existing_market=None,
    notify_fn=None,
):
    """供 main_eth.py 每小時主循環尾端呼叫（完整 try/except 隔離，絕不影響實盤）。"""
    if not is_enabled():
        return []
    sp = shadow_paths(paper)
    eng = V96ShadowEngine(sp["state"], sp["trades"], sp["bars"])

    q20_rank = None
    if existing_market is not None and getattr(existing_market, "vol_rank", None) is not None:
        q20_rank = existing_market.vol_rank
    else:
        try:
            mkt = data_feed.fetch_entry_market(eth_closed, ct5=False, q20w30=True)
            q20_rank = mkt.vol_rank
        except Exception as exc:
            logger.warning("V96 Shadow 無法取得 Q20W30 排名（本小時保守略過短線新倉）：%s", exc)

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
    """產出 V96 Shadow 狀態報表（供 CLI 與 Telegram /v96 共用）。"""
    sp = shadow_paths(paper)
    if not os.path.exists(sp["state"]):
        return (
            "🧪 V96 SHADOW 尚未啟動或尚無紀錄。\n"
            f"設定：V96_SHADOW_ENABLED={'Y' if is_enabled() else 'N'}｜"
            f"V96_SHADOW_CAPITAL=${configured_capital():.0f}"
        )
    eng = V96ShadowEngine(sp["state"], sp["trades"], sp["bars"])
    st = eng.state
    mark = float(st.get("last_close") or 0.0)
    eq = eng.equity(mark) if mark > 0 else float(st["wallet"])
    unr = eq - float(st["wallet"])
    net_total = eq - float(st["initial_capital"]) - float(st.get("net_capital_flow", 0.0))
    ret_pct = net_total / max(float(st["capital_base"]), 1.0) * 100.0
    stats = st["stats"]
    wr = (stats["wins"] / stats["total_trades"] * 100.0) if stats["total_trades"] > 0 else 0.0

    rv20_text = f"{st['last_trend_rv20']*100:.1f}%" if st.get("last_trend_rv20") else "N/A"
    s_text = st.get("last_trend_s") if st.get("last_trend_s") is not None else "待UTC00:00"
    b = (lambda s: f"<b>{s}</b>") if html else (lambda s: s)
    lines = [
        b("🧪 V96 SHADOW 前瞻觀察報表（純模擬）"),
        "━━━━━━━━━━━━━━━",
        f"啟用狀態：{'🟢 開啟' if is_enabled() else '⏸ 關閉'}｜開始：{st['started_at_utc8'][:16]}",
        f"最新 K 線：{st.get('last_bar_time') or '尚未推進'}（ETH ${mark:.2f}）",
        f"環境變數本金：${st['capital_base']:.0f}（V96_SHADOW_CAPITAL，可隨時調整）",
        "",
        b("💰 模擬績效"),
        f"  權益：${eq:.2f}（錢包 ${st['wallet']:.2f}｜浮盈 {unr:+.2f}）",
        f"  累計淨利：{net_total:+.2f} USD（{ret_pct:+.2f}%）｜最大回撤：{st['max_mdd_pct']:.2f}%",
        f"  已平倉：{stats['total_trades']} 筆（{stats['wins']}W {stats['losses']}L，勝率 {wr:.1f}%）",
        f"  分腿淨利：短線 {stats['base_net']:+.2f}（{stats['base_trades']}筆）｜波段 {stats['trend_net']:+.2f}（{stats['trend_trades']}筆）",
        "",
        b("📡 市場與信號狀態"),
        f"  Q20W30 波動排名：{st.get('last_q20_rank') if st.get('last_q20_rank') is not None else 'N/A'}（{'🔴 暫停短線' if st.get('last_q20_paused') else '🟢 允許短線'}）",
        f"  日線 TSMOM：s={s_text}｜20d波動={rv20_text}｜狀態={'📈 多頭' if st['trend_in_pos'] else '🏖 空手'}",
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

    if recent_trades > 0 and os.path.exists(sp["trades"]):
        try:
            with open(sp["trades"], "r", encoding="utf-8-sig") as f:
                rows = list(csv.DictReader(f))
            if rows:
                lines.append("")
                lines.append(b(f"📝 最近 {min(recent_trades, len(rows))} 筆平倉"))
                for r in rows[-recent_trades:]:
                    leg_lb = "波段" if r["leg"] == "trend" else "短線"
                    lines.append(
                        f"  • {r['exit_time_utc8'][5:16]} {leg_lb}{r['side']}({r['exit_reason']}) "
                        f"${r['entry_price']}→${r['exit_price']} 淨 {float(r['net_usd']):+.2f}"
                    )
        except Exception:
            pass

    return "\n".join(lines)
