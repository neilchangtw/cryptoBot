"""V97 獨立純決策核心：V96 雙腿（短線 Q20W30+固定風險 ＋ 波段多腿三層硬止損金字塔＋高點 12% 追蹤止盈）。
純函式、無網路連線、不依賴回測引擎，供離線稽核與未來實盤／Shadow 執行器共用同一套規格。"""
import math
import numpy as np

STEP = 0.001
MIN_NTL = 20.0
LEV = 5.0
HC = 0.001125
MMR = 0.005
CAP = 1500.0

# 短線腿常數（同 V77 / V92 / V96）
BASE_RISK_F = 0.03
STOP_D = {'L': 0.035, 'S': 0.040}

# V96 波段多腿常數（鎖定，同 doc/research_results/v96/v96_plan.md）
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


def floor_qty(q: float) -> float:
    return math.floor(max(0.0, q) / STEP + 1e-9) * STEP


def base_order_qty(wallet: float, side: str, ep: float, snm: float = 1.0, risk_f: float = BASE_RISK_F) -> float:
    """短線腿固定風險下單數量。"""
    d = STOP_D[side] * snm
    if wallet <= 0 or ep <= 0 or d <= 0:
        return 0.0
    return floor_qty((risk_f * wallet / d) / ep)


def base_stop_price(side: str, ep: float, snm: float = 1.0) -> float:
    d = STOP_D[side] * snm
    return ep * (1.0 - d) if side == 'L' else ep * (1.0 + d)


def trend_basis(equity: float, cap: float = CAP) -> float:
    """V92/V96 平方根次線性複利基數。"""
    if equity <= 0:
        return 0.0
    if equity <= cap:
        return equity
    return cap * math.sqrt(equity / cap)


def trend_init_qty(equity: float, w_vol: float, px: float, g1: float = TREND_G1, cap: float = CAP) -> float:
    if w_vol <= 0 or px <= 0:
        return 0.0
    return floor_qty(g1 * w_vol * trend_basis(equity, cap) / px)


def trend_initial_stop(ep: float, stop0_d: float = TREND_STOP0_D) -> float:
    return float(ep * (1.0 - stop0_d))


def compute_trend_wvol_step(daily_closes: list[float], prev_in_pos: bool,
                            Ls=TREND_LS, enter_s=TREND_ENTER_S, exit_s=TREND_EXIT_S,
                            target_vol=TREND_TARGET_VOL):
    """逐日單步因果決策（每日 UTC 00:00 收盤呼叫）：僅依歷史收盤價與前日狀態。
    回傳 (new_in_pos, w_vol_or_zero_or_none)。暖機不足回傳 (prev_in_pos, None)。"""
    need_len = max(max(Ls) + 1, TREND_VOL_WIN + 1)
    if len(daily_closes) < need_len:
        return prev_in_pos, None
    c_now = float(daily_closes[-1])
    pos_cnt = sum(1.0 for L in Ls if c_now > float(daily_closes[-1 - L]))
    s = pos_cnt / len(Ls)
    arr = np.asarray(daily_closes[-(TREND_VOL_WIN + 1):], dtype=float)
    lr = np.log(arr[1:] / arr[:-1])
    rv20 = float(np.std(lr, ddof=1) * math.sqrt(365.0))
    if not np.isfinite(rv20) or rv20 <= 0:
        return prev_in_pos, None
    w_vol = min(TREND_VOL_HI, max(TREND_VOL_LO, target_vol / rv20))
    if not prev_in_pos:
        if s >= enter_s:
            return True, float(w_vol)
        return False, 0.0
    else:
        if s < exit_s:
            return False, 0.0
        return True, float(w_vol)


def check_pyramid_add(layer: int, ep: float, q0: float, close_px: float, free_margin: float,
                      lev: float = LEV, t1: float = TREND_T1, t2: float = TREND_T2):
    """每小時收盤檢查是否觸發 Layer 1 / Layer 2 金字塔加碼（每小時至多升一層）。
    回傳 (target_layer, add_qty)。無加碼則回傳 (layer, 0.0)。"""
    if layer == 0 and close_px >= ep * (1.0 + t1):
        max_q = floor_qty(max(0.0, free_margin * lev / close_px))
        dq = min(q0, max_q)
        if dq * close_px >= MIN_NTL - 1e-9:
            return 1, float(round(dq, 6))
    elif layer == 1 and close_px >= ep * (1.0 + t2):
        max_q = floor_qty(max(0.0, free_margin * lev / close_px))
        dq = min(q0, max_q)
        if dq * close_px >= MIN_NTL - 1e-9:
            return 2, float(round(dq, 6))
    return layer, 0.0


def compute_pyramid_stop(layer: int, ep: float, peak_c: float, cur_stop: float,
                         cur_is_trail: bool,
                         stop1_mult: float = TREND_STOP1_MULT,
                         stop2_mult: float = TREND_STOP2_MULT,
                         trail_d: float = TREND_TRAIL_D):
    """計算 Layer 1 / 2 之只升不降保護／追蹤止損價（次根小時 K 線生效）。"""
    if layer < 1:
        return cur_stop, cur_is_trail
    floor_px = ep * (stop1_mult if layer == 1 else stop2_mult)
    trail_px = peak_c * (1.0 - trail_d)
    cand_px = max(floor_px, trail_px)
    if cur_stop is None or cand_px > cur_stop:
        return float(cand_px), bool(trail_px > floor_px + 1e-9)
    return cur_stop, cur_is_trail


def check_open_order(q: float, px: float, equity: float, used_margin: float, lev: float = LEV):
    ntl = q * px
    if q <= 0 or ntl < MIN_NTL:
        return False, '名目低於最小下單額', 0.0
    need = ntl / lev
    if equity - used_margin < need - 1e-9:
        return False, '可用保證金不足', need
    return True, '', need
