"""V93 獨立純決策核心：V92 雙腿（短線 Q20W30+固定風險＋日線 TSMOM 遲滯帶＋波動目標化＋平方根複利）。
純函式、無網路連線、不依賴回測引擎，供回測與實盤執行器共用同一套規格計算。"""
import math
import numpy as np
import pandas as pd

STEP = 0.001
MIN_NTL = 20.0
LEV = 5.0
HC = 0.001125
MMR = 0.005
CAP = 1500.0

# 短線腿常數（同 V77）
BASE_RISK_F = 0.03
STOP_D = {'L': 0.035, 'S': 0.040}

# V92 多頭波段腿常數（鎖定，同 v92_plan.md）
TREND_LS = (10, 20, 40, 60)
TREND_ENTER_S = 0.75
TREND_EXIT_S = 0.50
TREND_TARGET_VOL = 0.65
TREND_VOL_WIN = 20
TREND_VOL_LO = 0.25
TREND_VOL_HI = 1.60
TREND_G = 0.30
TREND_BAND = 0.20


def floor_qty(q: float) -> float:
    return math.floor(max(0.0, q) / STEP + 1e-9) * STEP


def base_order_qty(wallet: float, side: str, ep: float, snm: float = 1.0, risk_f: float = BASE_RISK_F) -> float:
    """短線腿固定風險下單數量（與 q20fr_core.order_qty 完全等價）。"""
    d = STOP_D[side] * snm
    if wallet <= 0 or ep <= 0 or d <= 0:
        return 0.0
    return floor_qty((risk_f * wallet / d) / ep)


def base_stop_price(side: str, ep: float, snm: float = 1.0) -> float:
    d = STOP_D[side] * snm
    return ep * (1.0 - d) if side == 'L' else ep * (1.0 + d)


def trend_basis(equity: float, cap: float = CAP) -> float:
    """V92 平方根次線性保守複利資金基數：虧損線性縮倉、獲利平方根放大。"""
    if equity <= 0:
        return 0.0
    if equity <= cap:
        return equity
    return cap * math.sqrt(equity / cap)


def trend_target_notional(equity: float, fv: float, g: float = TREND_G, cap: float = CAP) -> float:
    if fv <= 0:
        return 0.0
    return g * fv * trend_basis(equity, cap)


def check_open_order(q: float, px: float, equity: float, used_margin: float, lev: float = LEV):
    """下單前硬性檢核：精度、最小名目、可用保證金。"""
    ntl = q * px
    if q <= 0 or ntl < MIN_NTL:
        return False, '名目低於最小下單額', 0.0
    need = ntl / lev
    if equity - used_margin < need - 1e-9:
        return False, '可用保證金不足', need
    return True, '', need


def compute_trend_signal_step(daily_closes: list[float], prev_in_pos: bool,
                              Ls=TREND_LS, enter_s=TREND_ENTER_S, exit_s=TREND_EXIT_S,
                              target_vol=TREND_TARGET_VOL):
    """逐日單步決策函式（實盤每日 UTC 00:00 直接呼叫）：只看截至當日之歷史收盤價與前日狀態。
    回傳 (new_in_pos, fv_or_none)。暖機不足回傳 (prev_in_pos, None)。"""
    need_len = max(max(Ls) + 1, TREND_VOL_WIN + 1)
    if len(daily_closes) < need_len:
        return prev_in_pos, None
    c_now = float(daily_closes[-1])
    pos_cnt = sum(1.0 for L in Ls if c_now > float(daily_closes[-1 - L]))
    s = pos_cnt / len(Ls)
    # 20 日對數報酬年化波動（樣本標準差 ddof=1）
    arr = np.asarray(daily_closes[-(TREND_VOL_WIN + 1):], dtype=float)
    lr = np.log(arr[1:] / arr[:-1])
    rv20 = float(np.std(lr, ddof=1) * math.sqrt(365.0))
    if not np.isfinite(rv20) or rv20 <= 0:
        return prev_in_pos, None
    w_vol = min(TREND_VOL_HI, max(TREND_VOL_LO, target_vol / rv20))
    if not prev_in_pos:
        if s >= enter_s:
            return True, min(TREND_VOL_HI, s * w_vol)
        return False, 0.0
    else:
        if s < exit_s:
            return False, 0.0
        return True, min(TREND_VOL_HI, s * w_vol)
