"""
V14 執行引擎 — 持倉管理 + 狀態持久化 + 風控熔斷

支持雙策略：
  L（做多）：sub_strategy="L", maxTotal=1
  S（做空）：sub_strategy="S", maxTotal=1

Paper mode: 用計算的價格模擬成交
Live mode:  呼叫 binance_trade.py 下單

風控熔斷：
  日虧 -$200 停 / L 月虧 -$75 停 / S 月虧 -$150 停
  連虧 4 筆 → 24 bar 冷卻

V14 新增：L 持倉新增 running_mfe / mh_reduced 欄位（MFE Trailing + Conditional MH）。
狀態持久化到 eth_state.json，重啟後可恢復。
"""
import os
import json
import copy
import logging
import random
import threading
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from dotenv import load_dotenv

import strategy
import entry_overlays
import recorder
import labels  # 中文(英文)詞彙對照
import paths  # 多實例路徑（INSTANCE_DIR 分流狀態檔）
from telegram_notify import send_telegram_message, wrap_private

load_dotenv()

PAPER_TRADING = os.getenv("PAPER_TRADING", "true").lower() == "true"
PREPLACE_TP_LIMIT = os.getenv("PREPLACE_TP_LIMIT", "false").lower() == "true"
SYMBOL = os.getenv("SYMBOL", "ETHUSDT")
INITIAL_BALANCE = float(os.getenv("INITIAL_BALANCE", "1000.0"))
logger = logging.getLogger("executor")

ENTRY_NOTIFICATION_HEADERS = (
    "🕹️ 新副本開打！",
    "🚀 訊號點火，這單出發！",
    "🎣 魚餌下水，等行情上鉤！",
    "🥊 選手進場，市場請接招！",
    "🧭 座標鎖定，準備探險！",
)

LOSS_NOTIFICATION_HEADERS = (
    "🫠 這局被市場反殺了…",
    "🎓 市場收了一筆學費…",
    "🥲 這回合市場技高一籌…",
    "🧹 被行情掃地出門了…",
    "🎮 殘念，這關沒有通過…",
)

class Executor:
    def __init__(self, state_path: str = None):
        if state_path is None:
            # 依 PAPER_TRADING 切 eth_state.json / eth_state_live.json（多實例放 INSTANCE_DIR 下）
            state_path = paths.state_file(PAPER_TRADING)
        self.state_path = state_path
        self.entry_market = {}

        # 核心狀態
        self.positions = {}          # {trade_id: position_dict}，所有未平倉持倉
        self.last_exits = {          # 各策略最後出場的 bar_counter（cooldown 用）
            "L": -9999, "S": -9999
        }
        self.account_balance = None  # USDT 帳戶餘額
        self.bar_counter = 0         # 已處理的 bar 數
        self.last_bar_time = None    # 最後處理的 bar 時間（防重複）
        self.trade_number = 0        # 累計交易編號
        self.daily_stats = {}        # 每日統計 {date_str: {...}}

        # 風控熔斷狀態
        self.monthly_pnl = {"L": 0.0, "S": 0.0}     # 當月各策略已實現 PnL
        self.monthly_entries = {"L": 0, "S": 0}       # 當月各策略進場筆數
        self.monthly_key = None                        # 當前月份 key "YYYY-MM"
        self.daily_pnl = 0.0                           # 當日 PnL
        self.daily_key = None                          # 當日 key "YYYY-MM-DD"
        self.consec_losses = 0                         # 連續虧損筆數
        self.consec_loss_cooldown_until = 0            # 連虧冷卻結束的 bar_counter
        self.paused = False                            # Telegram /pause 暫停開倉
        self.last_daily_date = None                    # 最後一次 daily_summary flush 的 UTC+8 日期 (YYYY-MM-DD)

        # V29 策略健康度（Edge 衰退警報，CUSUM；200U 基準 R 單位，doc/v29_research.md）
        self.edge_cusum = None                         # None = 尚未初始化（state 或 trades.csv 回放）
        self.edge_level = "green"                      # green / yellow / red

        # Thread safety: main loop 與 Telegram listener daemon thread 並發存取
        # positions/daily_stats/paused 等狀態。RLock 允許同一 thread 重入
        # （例如 open_position 內呼叫 save_state）。
        self._lock = threading.RLock()

        self._load_state()
        if self.edge_cusum is None:
            self._init_edge_from_history()  # 首次啟用：從 trades.csv 回放重建
        self._init_balance()

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # 狀態持久化
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def _backfill_safenet_price(self):
        """舊持倉缺 safenet_price → 由 trades.csv 的訊號 K 收盤重建（僅供顯示，不動掛單）。"""
        missing = [tid for tid, pos in self.positions.items() if "safenet_price" not in pos]
        if not missing:
            return
        try:
            closes = {r.get("trade_id"): r.get("entry_signal_bar_close") for r in recorder.read_trades()}
        except Exception as e:
            logger.warning(f"safenet_price backfill skipped: {e}")
            return
        for tid in missing:
            try:
                ref = float(closes.get(tid) or 0)
            except (TypeError, ValueError):
                ref = 0.0
            if ref <= 0:
                continue
            pos = self.positions[tid]
            if pos.get("sub_strategy") == "L":
                pos["safenet_price"] = round(ref * (1 - strategy.L_SAFENET_PCT), 2)
            else:
                pos["safenet_price"] = round(ref * (1 + strategy.S_SAFENET_PCT), 2)

    def _load_state(self):
        """從 eth_state.json 載入狀態"""
        if not os.path.exists(self.state_path):
            logger.info("No state file found, starting fresh")
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                state = json.load(f)
            self.positions = state.get("positions", {})
            self.account_balance = state.get("account_balance", None)
            self.bar_counter = state.get("bar_counter", 0)
            self.last_bar_time = state.get("last_bar_time", None)
            prior_policy = state.get("entry_policy") or {}
            if (prior_policy.get("q20w30") == strategy.Q20W30_ENABLED
                    and prior_policy.get("ct5") == strategy.CT5_ENABLED):
                self.entry_market = prior_policy.get("market") or {}
            self.trade_number = state.get("trade_number", 0)
            self.daily_stats = state.get("daily_stats", {})

            # 載入 last_exits，支持 v6 → V10 遷移
            raw_exits = state.get("last_exits", {})
            if "S1" in raw_exits or "S2" in raw_exits:
                # v6 格式：S1-S4 → 合併為 S（取最新的）
                logger.info("Migrating last_exits from v6 format (S1-S4 → S)")
                s_vals = [raw_exits.get(k, -9999) for k in ["S1", "S2", "S3", "S4"]]
                self.last_exits = {
                    "L": raw_exits.get("L", -9999),
                    "S": max(s_vals),
                }
            elif "long" in raw_exits or "short" in raw_exits:
                # 更舊的格式
                logger.info("Migrating last_exits from legacy format")
                self.last_exits = {
                    "L": raw_exits.get("long", -9999),
                    "S": raw_exits.get("short", -9999),
                }
            else:
                self.last_exits = {
                    "L": raw_exits.get("L", -9999),
                    "S": raw_exits.get("S", -9999),
                }

            # 遷移 positions: S1-S4 → S; V25-D: 補 entry_regime
            for tid, pos in list(self.positions.items()):
                sub = pos.get("sub_strategy", "")
                if sub in ("S1", "S2", "S3", "S4"):
                    pos["sub_strategy"] = "S"
                    logger.info(f"Migrated position {tid}: {sub} → S")
                elif sub == "" and pos.get("side") == "long":
                    pos["sub_strategy"] = "L"
                elif sub == "" and pos.get("side") == "short":
                    pos["sub_strategy"] = "S"
                # V25-D: 舊持倉缺 entry_regime → "NA"（落到 V14 default 出場）
                if "entry_regime" not in pos:
                    pos["entry_regime"] = "NA"

            self._backfill_safenet_price()

            # 載入風控熔斷狀態
            cb = state.get("circuit_breaker", {})
            self.monthly_pnl = cb.get("monthly_pnl", {"L": 0.0, "S": 0.0})
            self.monthly_entries = cb.get("monthly_entries", {"L": 0, "S": 0})
            self.monthly_key = cb.get("monthly_key", None)
            self.daily_pnl = cb.get("daily_pnl", 0.0)
            self.daily_key = cb.get("daily_key", None)
            self.consec_losses = cb.get("consec_losses", 0)
            self.consec_loss_cooldown_until = cb.get("consec_loss_cooldown_until", 0)

            # 載入暫停狀態
            self.paused = state.get("paused", False)

            # 載入 last_daily_date（V14+R fix: 防止跨午夜重啟漏 flush / 重複 flush）
            self.last_daily_date = state.get("last_daily_date", None)

            # V29 策略健康度
            eh = state.get("edge_health")
            if eh is not None:
                self.edge_cusum = float(eh.get("cusum", 0.0))
                self.edge_level = eh.get("level", "green")

            logger.info(f"State loaded: {len(self.positions)} positions, "
                        f"bar_counter={self.bar_counter}"
                        + (" PAUSED" if self.paused else ""))
        except Exception as e:
            logger.error(f"Failed to load state: {e}")

    def _init_balance(self):
        """從幣安帳戶取得實際 USDT 錢包餘額（每次啟動都同步）"""
        try:
            import binance_trade
            balance = binance_trade.get_wallet_balance()
            if balance > 0:
                self.account_balance = balance
                logger.info(f"Balance from Binance: ${balance:.2f}")
            else:
                if self.account_balance is None:
                    self.account_balance = 0.0
                logger.warning(f"Binance returned 0 wallet balance, keeping ${self.account_balance:.2f}")
        except Exception as e:
            logger.error(f"Failed to fetch balance from Binance: {e}")
            if self.account_balance is None:
                self.account_balance = 0.0

    def _sync_balance(self):
        """同步幣安實際錢包餘額"""
        try:
            import binance_trade
            balance = binance_trade.get_wallet_balance()
            if balance > 0:
                old = self.account_balance
                self.account_balance = balance
                logger.info(f"Balance synced: ${old:.2f} → ${balance:.2f}")
        except Exception as e:
            logger.error(f"Balance sync failed: {e}")

    def entry_policy_status(self):
        return {
            "enabled": strategy.GK_MARGIN_ENABLED,
            "base": strategy.MARGIN,
            "leverage": strategy.LEVERAGE,
            "tiers": {side: {"cuts": list(cuts), "mults": list(strategy.GK_MARGIN_MULT[side])}
                      for side, cuts in strategy.GK_MARGIN_CUTS.items()},
            "q20w30": strategy.Q20W30_ENABLED,
            "ct5": strategy.CT5_ENABLED,
            "daily_loss_limit": strategy.DAILY_LOSS_LIMIT,
            "monthly_loss_caps": {"L": strategy.L_MONTHLY_LOSS_CAP, "S": strategy.S_MONTHLY_LOSS_CAP},
            "market": self.entry_market,
        }

    def save_state(self):
        """儲存狀態到 eth_state.json（持鎖深拷貝 + atomic replace）"""
        # 持鎖 deepcopy 兩層嵌套 dict（positions / daily_stats value 都是 dict），
        # 避免鎖外 json.dump 期間其他 thread 改 pos 內部欄位污染序列化結果。
        # 其他 dict value 都是 primitive，淺拷貝 dict(...) 已足夠。
        with self._lock:
            state = {
                "positions": copy.deepcopy(self.positions),
                "last_exits": dict(self.last_exits),
                "account_balance": round(self.account_balance, 4),
                "bar_counter": self.bar_counter,
                "last_bar_time": self.last_bar_time,
                "entry_policy": self.entry_policy_status(),
                "trade_number": self.trade_number,
                "daily_stats": copy.deepcopy(self.daily_stats),
                "circuit_breaker": {
                    "monthly_pnl": dict(self.monthly_pnl),
                    "monthly_entries": dict(self.monthly_entries),
                    "monthly_key": self.monthly_key,
                    "daily_pnl": self.daily_pnl,
                    "daily_key": self.daily_key,
                    "consec_losses": self.consec_losses,
                    "consec_loss_cooldown_until": self.consec_loss_cooldown_until,
                },
                "paused": self.paused,
                "last_daily_date": self.last_daily_date,
                "edge_health": {
                    "cusum": round(self.edge_cusum if self.edge_cusum is not None else 0.0, 2),
                    "level": self.edge_level,
                },
            }
        tmp_path = self.state_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False, default=str)
        os.replace(tmp_path, self.state_path)

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # V29 策略健康度（Edge 衰退警報，doc/v29_research.md）
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def edge_health_pct(self) -> float:
        """健康度%：滿分 100，虧單扣分、贏單回補，歸零 = 紅燈。"""
        s = self.edge_cusum if self.edge_cusum is not None else 0.0
        return max(0.0, (strategy.EDGE_CUSUM_RED - s) / strategy.EDGE_CUSUM_RED * 100)

    @staticmethod
    def _edge_level_of(s: float) -> str:
        if s > strategy.EDGE_CUSUM_RED:
            return "red"
        if s > strategy.EDGE_CUSUM_YELLOW:
            return "yellow"
        return "green"

    def _init_edge_from_history(self):
        """首次啟用：從 trades.csv 回放已平倉交易重建 CUSUM。
        正規化：net_pnl_pct 是「pnl / 平倉當時保證金」×100 → ×2 即 200U 基準 R。"""
        self.edge_cusum = 0.0
        try:
            import csv as _csv
            path = os.path.join(paths.data_dir(PAPER_TRADING), "trades.csv")
            rows = []
            if os.path.exists(path):
                with open(path, "r", encoding="utf-8") as f:
                    for r in _csv.DictReader(f):
                        pct = (r.get("net_pnl_pct") or "").strip()
                        if pct and (r.get("exit_type") or "").strip():
                            rows.append((r.get("exit_time_utc8") or "", float(pct)))
            rows.sort(key=lambda x: x[0])
            s = 0.0
            for _, pct in rows:
                s = max(0.0, s + (strategy.EDGE_CUSUM_K - pct * 2.0))
            self.edge_cusum = s
            self.edge_level = self._edge_level_of(s)
            logger.info(f"Edge health initialized from {len(rows)} closed trades: "
                        f"S={s:.1f} → {self.edge_health_pct():.0f}% ({self.edge_level})")
        except Exception as e:
            logger.warning(f"Edge health init from trades.csv failed, start S=0: {e}")
            self.edge_level = "green"

    def _update_edge_health(self, pnl_usd, entry_price, qty):
        """交易出場時更新健康度。R 正規化用該筆實際名目（qty×entry_price），
        之後複利/調保證金都不會讓刻度失真。回傳 (舊燈號, 新燈號)。"""
        notional = qty * entry_price
        pnl_r = pnl_usd * (4000.0 / notional) if notional > 0 else pnl_usd
        if self.edge_cusum is None:
            self.edge_cusum = 0.0
        self.edge_cusum = max(0.0, self.edge_cusum + (strategy.EDGE_CUSUM_K - pnl_r))
        old = self.edge_level
        self.edge_level = self._edge_level_of(self.edge_cusum)
        logger.info(f"Edge health: S={self.edge_cusum:.1f} → {self.edge_health_pct():.0f}% "
                    f"({self.edge_level})")
        return old, self.edge_level

    def _notify_edge_transition(self, old_level, new_level):
        """燈號變化時發 Telegram 告警（只在轉換那一刻發，不重複轟炸）。"""
        pct = self.edge_health_pct()
        if new_level == "yellow" and old_level == "green":
            send_telegram_message(
                "<b>💛 策略健康度警戒（黃燈）</b>\n"
                "━━━━━━━━━━━━━━━\n"
                f"健康度降至 {pct:.0f}%：近期交易表現持續低於正常水準\n"
                "（歷史兩年最低到過 30%，黃燈不必然 = 失效）\n"
                "📌 建議：凍結複利加碼——保證金維持現值，不再上調\n"
                "回升至 25% 以上會另行通知")
        elif new_level == "red":
            send_telegram_message(
                "<b>🔴 策略健康度歸零（紅燈）</b>\n"
                "━━━━━━━━━━━━━━━\n"
                "⚠️ Edge 可能已失效！歷史兩年從未觸發過此警報\n"
                "📌 建議步驟：\n"
                "  1. .env 的 MARGIN_PER_TRADE 退回 200 並重啟\n"
                "  2. 檢視 doc/v29_research.md 紅燈程序\n"
                "  3. 200U 觀察：滾動 40 筆累計轉正後才恢復加碼")
        elif new_level == "yellow" and old_level == "red":
            send_telegram_message(f"💛 策略健康度回升至 {pct:.0f}%（仍黃燈，暫勿加碼）")
        elif new_level == "green":
            send_telegram_message(f"💚 策略健康度回升至 {pct:.0f}%，解除警戒")

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # 風控熔斷
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def update_period_keys(self, dt_utc8: datetime):
        """更新月/日 key，跨月/日時重置計數器"""
        month_key = dt_utc8.strftime("%Y-%m")
        day_key = dt_utc8.strftime("%Y-%m-%d")

        if self.monthly_key != month_key:
            if self.monthly_key is not None:
                logger.info(f"Month rollover: {self.monthly_key} → {month_key} | "
                            f"L: ${self.monthly_pnl['L']:.2f} ({self.monthly_entries['L']}t), "
                            f"S: ${self.monthly_pnl['S']:.2f} ({self.monthly_entries['S']}t)")
            self.monthly_key = month_key
            self.monthly_pnl = {"L": 0.0, "S": 0.0}
            self.monthly_entries = {"L": 0, "S": 0}

        if self.daily_key != day_key:
            if self.daily_key is not None:
                logger.info(f"Day rollover: {self.daily_key} → {day_key} | "
                            f"Daily PnL: ${self.daily_pnl:.2f}")
            self.daily_key = day_key
            self.daily_pnl = 0.0

    def check_circuit_breaker(self, side: str) -> tuple:
        """
        檢查風控熔斷是否允許進場。

        Args:
            side: "L" or "S"

        Returns:
            (allowed: bool, reason: str)
        """
        # 1. 連虧冷卻
        if self.consec_losses >= strategy.CONSEC_LOSS_PAUSE:
            if self.bar_counter < self.consec_loss_cooldown_until:
                remaining = self.consec_loss_cooldown_until - self.bar_counter
                return False, f"連虧{self.consec_losses}筆冷卻中（剩{remaining}bar）"

        # 2. 日虧上限
        if self.daily_pnl <= strategy.DAILY_LOSS_LIMIT:
            return False, f"日虧${self.daily_pnl:.0f}已達上限${strategy.DAILY_LOSS_LIMIT}"

        # 3. 月虧上限（per-strategy）
        if side == "L":
            cap = strategy.L_MONTHLY_LOSS_CAP
            pnl = self.monthly_pnl.get("L", 0.0)
        else:
            cap = strategy.S_MONTHLY_LOSS_CAP
            pnl = self.monthly_pnl.get("S", 0.0)
        if pnl <= cap:
            return False, f"{side}月虧${pnl:.0f}已達上限${cap}"

        # 4. 月度進場上限
        if side == "L":
            entry_cap = strategy.L_MONTHLY_ENTRY_CAP
            entries = self.monthly_entries.get("L", 0)
        else:
            entry_cap = strategy.S_MONTHLY_ENTRY_CAP
            entries = self.monthly_entries.get("S", 0)
        if entries >= entry_cap:
            return False, f"{side}月進場{entries}筆已達上限{entry_cap}"

        return True, ""

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # 持倉操作
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def open_position(self, side: str, sub_strategy: str, entry_price: float,
                      bar_counter: int, signal_indicators: dict,
                      bar_data: dict, btc_context: dict) -> str:
        """
        開倉。

        Args:
            side: "long" or "short"
            sub_strategy: "L" or "S"
            entry_price: 進場價
            bar_counter: 當前 bar 計數器
            signal_indicators: 信號觸發時的指標快照
            bar_data: 信號 bar 的數據
            btc_context: {"btc_close": float}

        Returns:
            trade_id or None
        """
        with self._lock:
            return self._open_position_locked(side, sub_strategy, entry_price,
                                              bar_counter, signal_indicators,
                                              bar_data, btc_context)

    def _open_position_locked(self, side, sub_strategy, entry_price, bar_counter,
                               signal_indicators, bar_data, btc_context):
        gk_multiplier = strategy.gk_margin_mult(
            sub_strategy, signal_indicators.get("gk_pctile_s" if sub_strategy == "S" else "gk_pctile"))
        market = bar_data.get("entry_overlay_market", entry_overlays.EntryMarket())
        margin_mult, blocked = entry_overlays.entry_multiplier(
            sub_strategy, gk_multiplier, market,
            ct5=strategy.CT5_ENABLED, q20w30=strategy.Q20W30_ENABLED)
        if blocked:
            logger.info("ENTRY SKIP %s | %s", sub_strategy, blocked)
            return None

        self.trade_number += 1
        dt_utc8 = bar_data["datetime"]
        dt_utc = dt_utc8 - timedelta(hours=8) if isinstance(dt_utc8, datetime) else dt_utc8
        trade_id = f"{dt_utc8.strftime('%Y%m%d_%H%M%S')}_{sub_strategy}"

        margin = strategy.MARGIN * margin_mult
        qty = strategy.NOTIONAL * margin_mult / entry_price

        # 決定 SafeNet 價格
        if side == "long":
            safenet_pct = strategy.L_SAFENET_PCT
            safenet_price = entry_price * (1 - safenet_pct)
        else:
            safenet_pct = strategy.S_SAFENET_PCT
            safenet_price = entry_price * (1 + safenet_pct)

        # 實際下單
        try:
            import binance_trade
            order_side = "BUY" if side == "long" else "SELL"
            position_side = "LONG" if side == "long" else "SHORT"

            # 防疊倉：檢查 Binance 實際倉位
            bn_positions = binance_trade.get_positions(SYMBOL)
            bn_same_side = [p for p in bn_positions
                           if p.get("position_side") == position_side and p["size"] > 0]
            if bn_same_side:
                bn_size = bn_same_side[0]["size"]
                internal_same = sum(1 for p in self.positions.values()
                                   if ("LONG" if p["side"] == "long" else "SHORT") == position_side)
                if internal_same == 0:
                    # Binance 有倉位但內部沒有 → 孤兒倉位，不可開新倉
                    logger.error(
                        f"BLOCKED: Binance has orphaned {position_side} position "
                        f"(size={bn_size}) not in internal state. "
                        f"Cannot open new {sub_strategy}. Manual cleanup required."
                    )
                    send_telegram_message(
                        f"<b>🚨 開倉被擋！</b>\n"
                        f"⚠️ Binance 有孤兒 {position_side} 倉位（{bn_size}）\n"
                        f"❌ 內部狀態無此倉位\n"
                        f"🔧 需手動清理後才能開新倉"
                    )
                    self.trade_number -= 1
                    return None

            # 只有該方向第一筆持倉時才掛 SL（closePosition=true 覆蓋整個方向）
            existing_same_side = sum(1 for p in self.positions.values()
                                    if ("LONG" if p["side"] == "long" else "SHORT") == position_side)
            sl_price = safenet_price if existing_same_side == 0 else None
            result = binance_trade.place_order(
                SYMBOL, order_side, qty=qty, stop_loss=sl_price,
                strategy_id=f"eth_v10_{sub_strategy}",
                position_side=position_side,
            )
            if result is None:
                logger.error(f"Order failed for {trade_id}")
                self.trade_number -= 1
                return None
            avg_price = float(result.get("avgPrice", 0))
            if avg_price > 0:
                entry_price = avg_price
            qty = float(result.get("executedQty", qty))
            # 取得實際手續費
            entry_order_id = result.get("orderId")
            entry_commission = 0.0
            if entry_order_id:
                comm = binance_trade.get_order_commission(SYMBOL, entry_order_id)
                if comm is not None:
                    entry_commission = comm
                    logger.info(f"Entry commission: ${comm:.4f}")
        except Exception as e:
            logger.error(f"Order exception: {e}")
            self.trade_number -= 1
            return None

        # 計算進場指標（V13: S 用自己的 GK）
        if sub_strategy == "S":
            gk_pctile = signal_indicators.get("gk_pctile_s")
            gk_ratio = signal_indicators.get("gk_ratio_s")
        else:
            gk_pctile = signal_indicators.get("gk_pctile")
            gk_ratio = signal_indicators.get("gk_ratio")
        ema20 = signal_indicators.get("ema20")
        signal_close = signal_indicators.get("close")
        brk_max = signal_indicators.get("breakout_15bar_max")
        brk_min = signal_indicators.get("breakout_15bar_min")

        if side == "long" and brk_max and brk_max > 0:
            brk_strength = (entry_price - brk_max) / brk_max * 100
        elif side == "short" and brk_min and brk_min > 0:
            brk_strength = (brk_min - entry_price) / brk_min * 100
        else:
            brk_strength = None

        ema20_dist = (entry_price - ema20) / entry_price * 100 if ema20 and entry_price > 0 else None

        btc_close = btc_context.get("btc_close")
        eth_btc = entry_price / btc_close if btc_close and btc_close > 0 else None
        eth_24h = bar_data.get("eth_24h_change_pct")
        bars_since = bar_counter - self.last_exits.get(sub_strategy, -9999)

        # 更新月度進場計數
        self.monthly_entries[sub_strategy] = self.monthly_entries.get(sub_strategy, 0) + 1

        # V25-D: 判定 entry regime（出場參數查表用）
        entry_regime = strategy.classify_regime(signal_indicators.get("sma_slope"))

        # 建立持倉記錄（V14: 含 extension + MFE trail + conditional MH 欄位；V25-D: +entry_regime）
        position = {
            "trade_id": trade_id,
            "side": side,
            "sub_strategy": sub_strategy,
            "entry_price": entry_price,
            "entry_time_utc": str(dt_utc),
            "entry_time_utc8": str(dt_utc8),
            "entry_bar_counter": bar_counter,
            "qty": qty,
            "margin": margin,
            "margin_mult": margin_mult,
            "bars_held": 0,
            "mae_pct": 0.0,
            "mfe_pct": 0.0,
            "mae_time_bar": 0,
            "mfe_time_bar": 0,
            "extension_active": False,
            "extension_start_bar": 0,
            "running_mfe": 0.0,
            "mh_reduced": False,
            "entry_regime": entry_regime,
            # 幣安實際掛的 SafeNet 觸發價（以訊號 K 收盤計，非成交均價）；顯示層一律讀這個
            "safenet_price": round(safenet_price, 2),
            "entry_order_id": entry_order_id,
            "entry_commission": entry_commission,
        }
        self.positions[trade_id] = position

        # 記錄到 trades.csv
        exit_cd = strategy.L_EXIT_CD if sub_strategy == "L" else strategy.S_EXIT_CD
        trade_record = {
            "trade_id": trade_id,
            "trade_number": self.trade_number,
            "entry_time_utc": str(dt_utc),
            "entry_time_utc8": str(dt_utc8),
            "entry_weekday": dt_utc8.weekday() if isinstance(dt_utc8, datetime) else "",
            "entry_hour_utc8": dt_utc8.hour if isinstance(dt_utc8, datetime) else "",
            "direction": side.upper(),
            "sub_strategy": sub_strategy,
            "entry_price": round(entry_price, 4),
            "entry_margin": margin,
            "entry_margin_mult": margin_mult,
            "entry_notional": round(entry_price * qty, 8),
            "entry_signal_bar_close": round(signal_close, 4) if signal_close else "",
            "gk_pctile_at_entry": round(gk_pctile, 2) if gk_pctile is not None else "",
            "gk_ratio_at_entry": round(gk_ratio, 6) if gk_ratio is not None else "",
            "breakout_bar_close": round(signal_close, 4) if signal_close else "",
            "breakout_10bar_max": round(brk_max, 4) if brk_max else "",
            "breakout_10bar_min": round(brk_min, 4) if brk_min else "",
            "breakout_strength_pct": round(brk_strength, 4) if brk_strength is not None else "",
            "ema20_at_entry": round(ema20, 4) if ema20 else "",
            "ema20_distance_pct": round(ema20_dist, 2) if ema20_dist is not None else "",
            "was_cooldown_trade": bars_since == exit_cd,
            "bars_since_last_exit": bars_since,
            "btc_close_at_entry": round(btc_close, 2) if btc_close else "",
            "eth_btc_ratio_at_entry": round(eth_btc, 6) if eth_btc is not None else "",
            "eth_24h_change_pct": round(eth_24h, 2) if eth_24h is not None else "",
            "entry_regime": entry_regime,
        }
        recorder.record_trade_open(trade_record)

        if PREPLACE_TP_LIMIT and not PAPER_TRADING and entry_order_id and existing_same_side == 0:
            tp_pct = strategy.get_l_tp(entry_regime) if side == "long" else -strategy.S_TP_PCT
            position["tp_limit_id"] = f"tp_{trade_id}"
            position["tp_start_ms"] = int(dt_utc.replace(tzinfo=timezone.utc).timestamp() * 1000)
            position["tp_limit_resting"] = True  # 回應不明時，下輪按 client ID 核對。
            self.save_state()
            try:
                if position_side not in (binance_trade.get_active_sl_sides(SYMBOL) or set()):
                    raise RuntimeError("SafeNet order not confirmed")
                tp_price = Decimal(str(entry_price)) * (1 + Decimal(str(tp_pct)))
                binance_trade.place_tp_limit(SYMBOL, position_side, qty, tp_price,
                                             position["tp_limit_id"])
                logger.info("Placed TP limit for %s", trade_id)
            except Exception as exc:
                logger.warning("TP limit submission unconfirmed for %s: %s", trade_id, exc)
                send_telegram_message(f"⚠️ {trade_id} 限價止盈掛單待確認，將以交易所回報核對。")

        # 同步幣安實際餘額
        self._sync_balance()

        # Telegram 通知
        env = "模擬" if PAPER_TRADING else "實戰"
        if sub_strategy == "L":
            direction = "做多 📈"
            sub_label = "L 多單"
            action = "🐂 衝啊！壓縮突破做多"
        else:
            direction = "做空 📉"
            sub_label = "S 空單"
            action = "🐻 空它！壓縮突破做空"
        sn_price = safenet_price
        if sub_strategy == "L":
            tp_pct = strategy.get_l_tp(entry_regime)
            max_hold = strategy.get_l_mh(entry_regime)
        else:
            tp_pct = strategy.S_TP_PCT
            max_hold = strategy.get_s_mh(entry_regime)
        entry_header = random.choice(ENTRY_NOTIFICATION_HEADERS)
        msg = (
            f"<b>{entry_header}（{env}）</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"{action}\n"
            f"🏷 策略：{sub_label}\n"
            f"💲 進場價：${entry_price:.2f}\n"
            f"🎯 止盈 (TP)：${entry_price * (1 + tp_pct) if sub_strategy == 'L' else entry_price * (1 - tp_pct):.2f}"
            f"（{tp_pct*100:.1f}%）｜ ⏰ MaxHold（最多持倉時間） {max_hold}h\n"
            f"🛡 安全網 (SafeNet)：${sn_price:.2f}（{safenet_pct*100:.1f}%）\n"
            f"📊 進場趨勢：{labels.regime_label(entry_regime)}\n"
            f"🔋 壓縮能量：{gk_pctile:.1f}\n"
            + (f"💵 保證金：{margin:.0f}U（× {margin_mult:g}）\n"
               if strategy.GK_MARGIN_ENABLED or strategy.CT5_ENABLED else "") +
            f"📝 第 {self.trade_number} 筆" + wrap_private(f" ｜ 💰 金庫 ${self.account_balance:.2f}")
        )
        # 開單是群組需要知道的事件；後續心跳由主循環在仍有持倉時送到群組。
        send_telegram_message(msg, include_groups=True)

        logger.info(f"Opened {sub_strategy} {side} @ ${entry_price:.2f} | {trade_id} | "
                    f"margin {margin:.0f}U (x{margin_mult:g})")
        self.save_state()
        return trade_id

    def close_position(self, trade_id: str, exit_price: float, exit_reason: str,
                       bar_counter: int, bar_data: dict,
                       btc_context: dict) -> dict:
        """平倉。平倉失敗時保留持倉狀態，下一 bar 重試。"""
        with self._lock:
            return self._close_position_locked(trade_id, exit_price, exit_reason,
                                               bar_counter, bar_data, btc_context)

    def reconcile_tp_limit(self, trade_id, bar_counter, bar_data, btc_context):
        """每小時先查已有掛單及倉位，再決定是否評估策略出場。"""
        import binance_trade as bt

        with self._lock:
            pos = self.positions[trade_id]
            position_side = pos["side"].upper()
            order = bt.get_tp_limit(SYMBOL, pos["tp_limit_id"])
            pos["tp_limit_resting"] = bool(order and order["status"] in ("NEW", "PARTIALLY_FILLED"))
            positions = bt.get_positions(SYMBOL, on_error="none")
            if positions is None:
                raise ConnectionError("Cannot reconcile TP position")
            if any(p["position_side"] == position_side and p["size"] > 0 for p in positions):
                return None
            return self._close_position_locked(trade_id, bar_data["close"], "External-close",
                                               bar_counter, bar_data, btc_context, already_flat=True)

    def _settle_tp_limit(self, pos, exit_reason, already_flat):
        """先撤 TP，再按交易所剩餘數量市價平倉，最後以全部成交回報結算。"""
        import binance_trade as bt

        position_side = pos["side"].upper()
        close_side = "SELL" if position_side == "LONG" else "BUY"
        client_id = pos["tp_limit_id"]
        order = bt.get_tp_limit(SYMBOL, client_id)
        if order and order["status"] in ("NEW", "PARTIALLY_FILLED"):
            try:
                bt.cancel_tp_limit(SYMBOL, client_id)
            except Exception:
                # 撤單與成交競態，必須再查詢終態後才能市價處理。
                pass
            order = bt.get_tp_limit(SYMBOL, client_id)
            if not order or order["status"] not in ("CANCELED", "FILLED", "EXPIRED", "EXPIRED_IN_MATCH"):
                raise RuntimeError("TP cancellation not confirmed")

        def remaining_qty():
            positions = bt.get_positions(SYMBOL, on_error="none")
            if positions is None:
                raise ConnectionError("Position query failed")
            return sum(p["size"] for p in positions if p["position_side"] == position_side)

        left = remaining_qty()
        if left > 0:
            if already_flat or left > pos["qty"] + 1e-8:
                raise RuntimeError("Exchange position changed during TP reconciliation")
            bt.place_order(SYMBOL, close_side, qty=left, reduce_only=True,
                           strategy_id=f"eth_v10_{pos['sub_strategy']}", position_side=position_side)
            if remaining_qty() > 0:
                raise RuntimeError("Market close not confirmed")

        fills = bt.get_exit_fills(SYMBOL, position_side, pos["entry_order_id"], pos["tp_start_ms"])
        qty = sum(float(fill["qty"]) for fill in fills)
        if qty <= 0 or abs(qty - pos["qty"]) > 1e-8:
            raise RuntimeError("Exit fill quantity does not match entry")
        if not bt.cancel_all_orders(SYMBOL, position_side=position_side):
            raise RuntimeError("Residual order cleanup not confirmed")
        if order and order["status"] == "FILLED":
            exit_reason = "TP"
        price = sum(float(fill["qty"]) * float(fill["price"]) for fill in fills) / qty
        commission = sum(float(fill["commission"]) for fill in fills if fill.get("commissionAsset") == "USDT")
        if any(fill.get("commissionAsset") != "USDT" and float(fill["commission"]) for fill in fills):
            logger.warning("Non-USDT exit fee omitted from USD accounting for %s", pos["trade_id"])
        return price, commission, exit_reason

    def _close_position_locked(self, trade_id, exit_price, exit_reason,
                                bar_counter, bar_data, btc_context, already_flat=False):
        pos = self.positions.get(trade_id)
        if pos is None:
            logger.warning(f"close_position: {trade_id} not found")
            return None

        side = pos["side"]
        sub_strategy = pos.get("sub_strategy", "L")
        entry_price = pos["entry_price"]

        # 實際平倉（含重試）
        actual_exit_price = exit_price  # fallback: 策略計算價
        exit_commission = 0.0
        close_confirmed = False
        try:
            if pos.get("tp_limit_id"):
                actual_exit_price, exit_commission, exit_reason = self._settle_tp_limit(
                    pos, exit_reason, already_flat)
            else:
                import binance_trade
                import time as _time
                close_side = "SELL" if side == "long" else "BUY"
                position_side = "LONG" if side == "long" else "SHORT"

                # 嘗試平倉（最多 2 次）
                close_result = None
                for attempt in range(2):
                    close_result = binance_trade.place_order(
                        SYMBOL, close_side, qty=pos["qty"], reduce_only=True,
                        strategy_id=f"eth_v10_{sub_strategy}",
                        position_side=position_side,
                    )
                    if close_result is not None:
                        break
                    logger.warning(f"Close order attempt {attempt+1} failed for {trade_id}, retrying...")
                    _time.sleep(1)

                if close_result is None:
                    # 確認 Binance 上倉位是否仍在（可能超時但實際已成交）
                    bn_positions = binance_trade.get_positions(SYMBOL)
                    still_open = any(
                        p.get("position_side") == position_side and p["size"] > 0
                        for p in bn_positions
                    )
                    if still_open:
                        logger.error(
                            f"CRITICAL: Close order FAILED for {trade_id} after 2 attempts. "
                            f"Binance {position_side} position still open. "
                            f"Keeping position in state, will retry next bar."
                        )
                        send_telegram_message(
                            f"<b>🚨 平倉失敗！</b>\n"
                            f"🏷 {trade_id}\n"
                            f"⚠️ Binance 仍有 {position_side} 持倉\n"
                            f"🔄 下一根 bar 將自動重試"
                        )
                        # 標記本倉位為 pending_exit，下一 bar main loop 會直接以 MARKET
                        # 強制平倉、不再檢查策略條件（避免 TP 區間已偏離導致漏接出場）
                        pos["pending_exit"] = exit_reason
                        self.save_state()
                        return None  # 不刪除持倉，不取消 SL，下一 bar 重試
                    else:
                        logger.warning(
                            f"Close order returned None but Binance {position_side} "
                            f"appears closed. Proceeding with strategy exit price."
                        )
                        close_confirmed = True
                else:
                    close_confirmed = True

                # 使用實際成交價
                if close_result:
                    avg = float(close_result.get("avgPrice", 0))
                    if avg > 0:
                        actual_exit_price = avg
                        logger.info(f"Actual exit price: ${avg:.4f} (strategy: ${exit_price:.4f})")
                    # 查詢實際手續費
                    close_order_id = close_result.get("orderId")
                    if close_order_id:
                        comm = binance_trade.get_order_commission(SYMBOL, close_order_id)
                        if comm is not None:
                            exit_commission = comm
                            logger.info(f"Exit commission: ${comm:.4f}")

                # 只有平倉確認後才取消 SL
                if close_confirmed:
                    remaining = sum(1 for p in self.positions.values()
                                   if p.get("trade_id") != trade_id
                                   and (("LONG" if p["side"] == "long" else "SHORT") == position_side))
                    if remaining == 0:
                        binance_trade.cancel_all_orders(SYMBOL, position_side=position_side)
        except Exception as e:
            if pos.get("tp_limit_id"):
                pos["pending_exit"] = exit_reason
                self.save_state()
            logger.error(f"Close order exception: {e}")
            send_telegram_message(f"<b>🚨 平倉異常！</b>\n{trade_id}\n{str(e)[:200]}")
            return None  # 異常時也不刪除持倉

        # 使用實際成交價和手續費計算 PnL
        exit_price = actual_exit_price
        entry_commission = pos.get("entry_commission", 0.0)
        total_commission = entry_commission + exit_commission
        actual_qty = pos.get("qty", strategy.NOTIONAL / entry_price)
        if side == "long":
            gross_pnl = (exit_price - entry_price) * actual_qty
        else:
            gross_pnl = (entry_price - exit_price) * actual_qty
        pnl_usd = round(gross_pnl - total_commission, 4)
        pnl_pct = round(pnl_usd / pos.get("margin", strategy.MARGIN) * 100, 4)
        bars_held = bar_counter - pos["entry_bar_counter"]

        # 同步幣安實際餘額
        self._sync_balance()
        self.last_exits[sub_strategy] = bar_counter

        # 更新風控熔斷狀態
        self.daily_pnl += pnl_usd
        self.monthly_pnl[sub_strategy] = self.monthly_pnl.get(sub_strategy, 0.0) + pnl_usd

        # V29 策略健康度更新（出場時才動；R 正規化依該筆實際名目）
        edge_old, edge_new = self._update_edge_health(pnl_usd, entry_price, actual_qty)

        if pnl_usd < 0:
            self.consec_losses += 1
            if self.consec_losses >= strategy.CONSEC_LOSS_PAUSE:
                self.consec_loss_cooldown_until = bar_counter + strategy.CONSEC_LOSS_COOLDOWN
                logger.warning(f"連虧 {self.consec_losses} 筆！冷卻至 bar {self.consec_loss_cooldown_until}")
        else:
            self.consec_losses = 0

        dt_utc8 = bar_data["datetime"]
        dt_utc = dt_utc8 - timedelta(hours=8) if isinstance(dt_utc8, datetime) else dt_utc8

        # 更新 trades.csv
        exit_data = {
            "exit_time_utc": str(dt_utc),
            "exit_time_utc8": str(dt_utc8),
            "exit_type": exit_reason,
            "exit_price": round(exit_price, 4),
            "exit_trigger_bar": bars_held,
            "hold_bars": bars_held,
            "hold_hours": bars_held,
            "max_adverse_excursion_pct": round(pos.get("mae_pct", 0), 2),
            "max_adverse_excursion_usd": round(pos.get("mae_pct", 0) / 100 * strategy.position_notional(pos), 2),
            "max_favorable_excursion_pct": round(pos.get("mfe_pct", 0), 2),
            "max_favorable_excursion_usd": round(pos.get("mfe_pct", 0) / 100 * strategy.position_notional(pos), 2),
            "mae_time_bar": pos.get("mae_time_bar", ""),
            "mfe_time_bar": pos.get("mfe_time_bar", ""),
            "pnl_at_bar7": "",
            "pnl_at_bar12": "",
            "gross_pnl_usd": round(gross_pnl, 4),
            "commission_usd": round(total_commission, 4),
            "net_pnl_usd": round(pnl_usd, 4),
            "net_pnl_pct": round(pnl_pct, 2),
            "win_loss": "WIN" if pnl_usd > 0 else ("LOSS" if pnl_usd < 0 else "BREAKEVEN"),
        }
        recorder.record_trade_close(trade_id, exit_data)

        # Telegram
        env = "模擬" if PAPER_TRADING else "實戰"
        sub_label = "L 多單" if sub_strategy == "L" else "S 空單"
        exit_map = {
            "SafeNet": "🆘 安全網接住了",
            "TP": "🎯 精準止盈，完美收割",
            "MFE-trail": "📐 浮盈回吐，鎖利出場",
            "MaxHold": "⏰ 時間到，強制下課",
            "MH-ext": "⏰ 延長賽結束，收工",
            "BE": "🔄 平保出場，保本離場",
            "External-close": "🔄 交易所已平倉",
        }
        exit_text = exit_map.get(exit_reason, exit_reason)
        if pnl_usd > 0:
            result_header = "💵 印到鈔票了！"
            # 私聊保留美元金額；群組移除 [[HIDE]] 段，只顯示「賺 +x.x%」。
            result_text = (
                "賺 "
                + wrap_private(f"${abs(pnl_usd):.2f}（")
                + f"{pnl_pct:+.1f}%"
                + wrap_private("）")
            )
        elif pnl_usd < 0:
            result_header = random.choice(LOSS_NOTIFICATION_HEADERS)
            result_text = (
                "虧 "
                + wrap_private(f"${abs(pnl_usd):.2f}（")
                + f"{pnl_pct:+.1f}%"
                + wrap_private("）")
            )
        else:
            result_header = "😐 白忙一場"
            result_text = f"打平（{pnl_pct:+.1f}%）"

        cb_info = ""
        # 進場冷卻（連虧 24h 優先；否則顯示同側 L=6h / S=8h）
        if self.consec_losses >= strategy.CONSEC_LOSS_PAUSE:
            cd_bars = strategy.CONSEC_LOSS_COOLDOWN
            cb_info = f"\n⚠️ 連虧{self.consec_losses}筆，L+S 冷卻 {cd_bars}h"
        else:
            exit_cd = strategy.L_EXIT_CD if sub_strategy == "L" else strategy.S_EXIT_CD
            cb_info = f"\n⏱ {sub_strategy} 進場冷卻 {exit_cd}h（避免反覆進出）"
        if self.daily_pnl <= strategy.DAILY_LOSS_LIMIT:
            cb_info += (
                "\n🚫 日虧"
                + wrap_private(f"${self.daily_pnl:.0f}，")
                + "已達上限，今日停工"
            )

        edge_emoji = {"green": "💚", "yellow": "💛", "red": "🔴"}.get(self.edge_level, "💚")
        msg = (
            f"<b>{result_header}（{env}）</b>\n"
            f"━━━━━━━━━━━━━━━\n"
            f"🏷 {sub_label}：${pos['entry_price']:.2f} → ${exit_price:.2f}\n"
            f"📋 {exit_text}\n"
            f"💰 {result_text}\n"
            f"⏱ 抱了 {bars_held}h ｜ 最慘 -{abs(pos.get('mae_pct', 0)):.1f}%\n"
            + wrap_private(f"🏦 金庫：${self.account_balance:.2f}\n")
            + f"{edge_emoji} 策略健康度 {self.edge_health_pct():.0f}%{cb_info}"
        )
        # 平倉是群組需要知道的交易事件；與進場通知一致發送到群組。
        send_telegram_message(msg, include_groups=True)

        # 健康度燈號轉換告警（只在轉換那一刻發一次）
        if edge_new != edge_old:
            self._notify_edge_transition(edge_old, edge_new)

        del self.positions[trade_id]
        logger.info(f"Closed {trade_id} | {exit_reason} | PnL ${pnl_usd:.2f} | "
                    f"consec_losses={self.consec_losses} daily=${self.daily_pnl:.2f} "
                    f"monthly_L=${self.monthly_pnl['L']:.2f} monthly_S=${self.monthly_pnl['S']:.2f}")
        self.save_state()

        return {"pnl_usd": pnl_usd, "pnl_pct": pnl_pct, "exit_reason": exit_reason,
                "bars_held": bars_held, "trade_id": trade_id,
                "commission": total_commission}

    def update_tracking(self, trade_id: str, bar_data: dict, bar_counter: int):
        """每 bar 更新持倉追蹤：MAE/MFE。"""
        # 持鎖寫 pos 內部欄位，避免與 Telegram listener /status iterate positions 並發
        with self._lock:
            pos = self.positions.get(trade_id)
            if pos is None:
                return

            entry_price = pos["entry_price"]
            if not entry_price or entry_price <= 0:
                logger.error(f"update_tracking: {trade_id} has invalid entry_price={entry_price}, skipping")
                return

            side = pos["side"]
            bars_held = bar_counter - pos["entry_bar_counter"]
            pos["bars_held"] = bars_held

            bar_high = bar_data["high"]
            bar_low = bar_data["low"]

            if side == "long":
                adverse = (bar_low - entry_price) / entry_price * 100
                favorable = (bar_high - entry_price) / entry_price * 100
            else:
                adverse = (entry_price - bar_high) / entry_price * 100
                favorable = (entry_price - bar_low) / entry_price * 100

            if adverse < pos.get("mae_pct", 0):
                pos["mae_pct"] = adverse
                pos["mae_time_bar"] = bars_held

            if favorable > pos.get("mfe_pct", 0):
                pos["mfe_pct"] = favorable
                pos["mfe_time_bar"] = bars_held

    def get_open_positions(self) -> list:
        """回傳所有持倉的 list"""
        return list(self.positions.values())

    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
    # 每日統計
    # ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

    def _today_key(self) -> str:
        # 用 UTC+8 確保與 main_eth.py 的日結 rollover (flush_daily_summary) 對齊；
        # 舊版用 datetime.utcnow() 會讓 00:00-08:00 UTC+8 的交易被歸到前一 UTC+8 日，
        # daily_summary.csv 日期攤銷會錯 8 小時。
        return (datetime.utcnow() + timedelta(hours=8)).strftime("%Y-%m-%d")

    def _ensure_daily(self):
        key = self._today_key()
        if key not in self.daily_stats:
            self.daily_stats[key] = {
                "trades_opened": 0, "trades_closed": 0,
                "wins": 0, "losses": 0,
                "pnl": 0.0, "signals_fired": 0, "signals_blocked": 0,
                "safenet_count": 0,
                "tp_count": 0, "mfe_trail_count": 0, "maxhold_count": 0,
                "mh_ext_count": 0, "be_count": 0,
                "hold_hours_sum": 0, "max_hold_hours": 0,
            }

    def record_signal(self, fired: bool):
        self._ensure_daily()
        key = self._today_key()
        if fired:
            self.daily_stats[key]["signals_fired"] += 1
        else:
            self.daily_stats[key]["signals_blocked"] += 1

    def record_open(self):
        self._ensure_daily()
        self.daily_stats[self._today_key()]["trades_opened"] += 1

    def record_close(self, pnl_usd: float, exit_reason: str, hold_bars: int, commission: float = 0.0):
        self._ensure_daily()
        d = self.daily_stats[self._today_key()]
        d["total_commission"] = d.get("total_commission", 0) + commission
        d["trades_closed"] += 1
        d["pnl"] += pnl_usd
        if pnl_usd > 0:
            d["wins"] += 1
        elif pnl_usd < 0:
            d["losses"] += 1
        reason_map = {
            "SafeNet": "safenet_count",
            "TP": "tp_count",
            "MFE-trail": "mfe_trail_count",
            "MaxHold": "maxhold_count",
            "MH-ext": "mh_ext_count",
            "BE": "be_count",
        }
        reason_key = reason_map.get(exit_reason)
        if reason_key and reason_key in d:
            d[reason_key] += 1
        d["hold_hours_sum"] += hold_bars
        d["max_hold_hours"] = max(d["max_hold_hours"], hold_bars)

    def flush_daily_summary(self, date_str: str):
        """把某天的統計寫入 daily_summary.csv"""
        if date_str not in self.daily_stats:
            return
        d = self.daily_stats[date_str]
        n_closed = d["trades_closed"]
        avg_hold = d["hold_hours_sum"] / n_closed if n_closed > 0 else 0

        # 計算持倉狀態
        l_count = sum(1 for p in self.positions.values() if p.get("sub_strategy") == "L")
        s_count = sum(1 for p in self.positions.values() if p.get("sub_strategy") == "S")
        open_pos = f"L:{l_count} S:{s_count}" if (l_count + s_count) > 0 else ""

        stats = {
            "date": date_str,
            "total_trades": d["trades_opened"],
            "long_trades": "",
            "short_trades": "",
            "wins": d["wins"],
            "losses": d["losses"],
            "gross_pnl": round(d["pnl"] + d.get("total_commission", 0), 2),
            "net_pnl": round(d["pnl"], 2),
            "safenet_count": d["safenet_count"],
            "earlyStop_count": 0,
            "trail_count": 0,
            "tp_count": d.get("tp_count", 0),
            # V14 新增出場類型：MFE-trail（浮盈回吐鎖利），過去漏填此欄永遠為空
            "mfe_trail_count": d.get("mfe_trail_count", 0),
            "maxhold_count": d.get("maxhold_count", 0),
            "mh_ext_count": d.get("mh_ext_count", 0),
            "be_count": d.get("be_count", 0),
            "avg_hold_hours": round(avg_hold, 1),
            "longest_hold_hours": d["max_hold_hours"],
            "account_balance": round(self.account_balance, 2),
            "cumulative_pnl": round(self.account_balance - INITIAL_BALANCE, 2),
            "open_position": open_pos,
            "system_alerts": 0,
        }
        recorder.record_daily_summary(stats)
        # 刪除已 flush 的日期，避免跨午夜重啟時被 startup 邏輯重複寫入 CSV
        # （record_daily_summary 是純 append，無 dedup）
        with self._lock:
            self.daily_stats.pop(date_str, None)
