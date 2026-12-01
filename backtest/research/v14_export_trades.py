"""
V14+R ETH Backtest Trade Export
================================
Run V14+R backtest on ETHUSDT and export every trade to Excel.
Includes: entry/exit datetime & price, PnL, MAE/MFE, exit reason, cumulative equity.

V14+R = V14 + asymmetric SMA200-slope regime gate:
  - L blocked when slope > +4.5% (strong uptrend)
  - S blocked when |slope| < 1.0% (sideways)
"""

import pandas as pd
import numpy as np
import os
from collections import defaultdict

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(SCRIPT_DIR, '..', '..', 'data')
OUT_DIR = os.path.join(SCRIPT_DIR, '..', '..', 'doc')

# =========================================================================
# V14 Parameters (LOCKED)
# =========================================================================

NOTIONAL = 4000
FEE = 4
WARMUP = 310  # V14+R: SMA200 + 100-bar slope + buffer

# V14+R Regime Gate
R_SMA_WIN = 200
R_SLOPE_WIN = 100
R_TH_UP = 0.045    # L blocked when slope > +4.5%
R_TH_SIDE = 0.010  # S blocked when |slope| < 1.0%

# L strategy
L_GK_S, L_GK_L = 5, 20
L_GK_TH = 25
L_BRK = 15
L_TP = 0.035
L_SN = 0.035
L_SN_SLIP = 0.25
L_MH = 6
L_EXT = 2
L_MFE_ACT = 0.010
L_MFE_TR = 0.008
L_CMH_BAR = 2
L_CMH_TH = -0.010
L_CMH_MH = 5
L_CD = 6
L_CAP = 20
L_BLK_H = {0, 1, 2, 12}
L_BLK_D = {5, 6}

# S strategy
S_GK_S, S_GK_L = 10, 30
S_GK_TH = 35
S_BRK = 15
S_TP = 0.020
S_SN = 0.040
S_SN_SLIP = 0.25
S_MH = 10
S_EXT = 2
S_CD = 8
S_CAP = 20
S_BLK_H = {0, 1, 2, 12}
S_BLK_D = {0, 5, 6}

# Circuit breakers
CB_DAILY = -200
CB_L_MONTH = -75
CB_S_MONTH = -150
CB_CONSEC = 4
CB_CONSEC_CD = 24

# =========================================================================
# V25-D: regime 條件出場（與線上實盤一致）
# 優先用 strategy.py 的同一份查表 + classify_regime（單一來源，避免漂移）；
# 獨立執行（import 失敗）時用等值 fallback。classify 用固定 0.045/0.010，
# 與 strategy.R_TH_UP/R_TH_SIDE 一致，不受 dashboard 對 R 門檻的 what-if patch 影響。
# =========================================================================
try:
    from strategy import (classify_regime as _classify_regime,
                          L_TP_BY_REGIME as _L_TP_BR,
                          L_MH_BY_REGIME as _L_MH_BR,
                          S_MH_BY_REGIME as _S_MH_BR)
except Exception:  # standalone fallback（值同 strategy.py）
    _L_TP_BR, _L_MH_BR, _S_MH_BR = {"DOWN": 0.040}, {"MILD_UP": 7}, {"UP": 8}

    def _classify_regime(s):
        try:
            if s is None or np.isnan(s):
                return "NA"
        except TypeError:
            return "NA"
        s = float(s)
        if s > 0.045:
            return "UP"
        if abs(s) < 0.010:
            return "SIDE"
        if s < -0.010:
            return "DOWN"
        return "MILD_UP"


def rolling_pctile(vals, window):
    """與 strategy.py _rank_pctile 完全一致：strict < 且 /（n-1）"""
    out = np.full(len(vals), np.nan)
    for i in range(window - 1, len(vals)):
        w = vals[i - window + 1: i + 1]
        valid = w[~np.isnan(w)]
        if len(valid) < window:
            continue  # strategy.py rolling(window) 同樣要求完整有效窗口
        if len(valid) <= 1:
            out[i] = 50.0  # fallback，與 strategy.py 一致
            continue
        out[i] = np.sum(valid < vals[i]) / (len(valid) - 1) * 100
    return out


def compute_indicators(df):
    o = df['open'].values
    h = df['high'].values
    l = df['low'].values
    c = df['close'].values

    log_hl = np.log(h / np.maximum(l, 1e-10))
    co_ratio = c / np.maximum(o, 1e-10)
    co_ratio = np.maximum(co_ratio, 1e-10)
    log_co = np.log(co_ratio)
    gk = 0.5 * log_hl**2 - (2 * np.log(2) - 1) * log_co**2

    gk_s = pd.Series(gk)
    close_s = pd.Series(c)

    gk_mean_5 = gk_s.rolling(L_GK_S, min_periods=L_GK_S).mean()
    gk_mean_20 = gk_s.rolling(L_GK_L, min_periods=L_GK_L).mean()
    ratio_L = (gk_mean_5 / gk_mean_20.replace(0, np.nan)).values
    shifted_L = np.roll(ratio_L, 1)
    shifted_L[0] = np.nan
    pctile_L = rolling_pctile(shifted_L, 100)

    gk_mean_10 = gk_s.rolling(S_GK_S, min_periods=S_GK_S).mean()
    gk_mean_30 = gk_s.rolling(S_GK_L, min_periods=S_GK_L).mean()
    ratio_S = (gk_mean_10 / gk_mean_30.replace(0, np.nan)).values
    shifted_S = np.roll(ratio_S, 1)
    shifted_S[0] = np.nan
    pctile_S = rolling_pctile(shifted_S, 100)

    shifted_close = np.roll(c, 1)
    shifted_close[0] = np.nan
    high_15 = pd.Series(shifted_close).rolling(L_BRK, min_periods=L_BRK).max().values
    low_15 = pd.Series(shifted_close).rolling(S_BRK, min_periods=S_BRK).min().values
    brk_up = c > high_15
    brk_dn = c < low_15

    dt = pd.to_datetime(df['datetime'])
    hours = dt.dt.hour.values
    dows = dt.dt.dayofweek.values
    months = (dt.dt.year * 100 + dt.dt.month).values
    days = (dt.dt.year * 10000 + dt.dt.month * 100 + dt.dt.day).values

    # V14+R Regime Gate: SMA200 100-bar 相對斜率（shift(1) 防前瞻）
    sma200 = close_s.rolling(R_SMA_WIN, min_periods=R_SMA_WIN).mean()
    slope = (sma200 - sma200.shift(R_SLOPE_WIN)) / sma200.shift(R_SLOPE_WIN)
    slope_use = slope.shift(1).values  # 用昨日斜率
    regime_block_l = (slope_use > R_TH_UP) & (~np.isnan(slope_use))
    regime_block_s = (np.abs(slope_use) < R_TH_SIDE) & (~np.isnan(slope_use))

    return {
        'o': o, 'h': h, 'l': l, 'c': c,
        'pctile_L': pctile_L, 'pctile_S': pctile_S,
        'brk_up': brk_up, 'brk_dn': brk_dn,
        'hours': hours, 'dows': dows, 'months': months, 'days': days,
        'regime_block_l': regime_block_l, 'regime_block_s': regime_block_s,
        'slope': slope_use,  # V25-D: 進場 regime 分類用（昨日斜率，與 gate 同源）
    }


def simulate_v14_detailed(ind, datetimes, start_bar=None,
                          realistic=False, slip_bps=0.0, margin_schedule=None,
                          extra_cost=0.0):
    """Run V14 L+S simulation with full trade detail (MAE/MFE/GK pctile).

    Args:
        start_bar: 從此 bar 開始交易（模擬機器人在該時間點啟動）。
                   之前的 bar 不進場/出場，熔斷狀態從零開始。
                   若為 None 則從 WARMUP 開始（完整回測模式）。
        realistic: True = 貼近實盤的成交假設（預設 False，保留理想化結果供研究/儀表板對齊）。
                   實盤機器人沒掛 TP 限價單，是每小時用「市價」平倉，成交在偵測到那根的
                   收盤價而非理論 TP 價；BE 同理（市價平不是剛好平在進場價）。
                   realistic=True 時：
                     - 進場：訊號 bar 收盤價 ± 滑價（市價單成交）
                     - TP / BE / MH / MFE / MHx：用偵測 bar 的「收盤價」± 滑價成交
                     - SafeNet：維持理論止損價 + 25% 穿透（實盤掛真實 stop 單，不變）
        slip_bps: 每次市價成交的逆向滑價（bp，1bp=0.01%）。預設 0（FEE 已含少量滑價估計）。
                  進場：買進付高/賣出收低；出場：賣出收低/買回付高，方向恆不利。
        margin_schedule: 保證金時間表 [("YYYY-MM-DD", 保證金U), ...]（依日期遞增），
                   對齊實盤的 .env MARGIN_PER_TRADE 調整歷史：
                     - 每筆交易名目 = 進場 bar 當時保證金 × 20（qty 進場定死，同實盤）
                     - FEE 與熔斷線（日虧/月虧）依「當下 bar」保證金等比（同線上動態風控）
                   None（預設）= 全程 200U/$4,000，與歷史研究基準完全相同。
        extra_cost: 每筆已實現交易額外扣除的固定美元執行成本；會在日虧、月虧、
                    連虧冷卻更新前扣除。預設 0，保留研究腳本的原始基準。
    """
    extra_cost = float(extra_cost or 0.0)
    if extra_cost < 0:
        raise ValueError("extra_cost 不可為負數")
    slip = slip_bps / 10000.0
    o, h, l, c = ind['o'], ind['h'], ind['l'], ind['c']
    pL, pS = ind['pctile_L'], ind['pctile_S']
    brk_up, brk_dn = ind['brk_up'], ind['brk_dn']
    hours, dows = ind['hours'], ind['dows']
    months, days = ind['months'], ind['days']
    rblk_l = ind.get('regime_block_l')
    rblk_s = ind.get('regime_block_s')
    slope = ind.get('slope')  # V25-D: 進場 regime 分類
    entry_multipliers = ind.get('entry_multipliers')
    n = len(o)

    # 保證金時間表 → 每 bar 的縮放係數（200U 基準；None = 全程 1.0 走原始常數路徑）
    scale_arr = None
    if margin_schedule:
        dts = np.array([str(x) for x in datetimes])
        scale_arr = np.full(n, float(margin_schedule[0][1]) / 200.0)
        for d, m in margin_schedule[1:]:
            scale_arr[dts >= d] = float(m) / 200.0

    sim_start = max(start_bar, WARMUP) if start_bar is not None else WARMUP

    trades = []

    # L position state
    lp_active = False
    lp_entry = 0.0
    lp_ntl = NOTIONAL   # 進場時名目（保證金時間表生效時隨進場 bar 決定）
    lp_fee = FEE
    lp_bar = 0
    lp_held = 0
    lp_mfe = 0.0
    lp_mae = 0.0
    lp_reduced = False
    lp_ext = False
    lp_ext_bars = 0
    lp_gk_pctile = 0.0
    lp_regime = "NA"

    # S position state
    sp_active = False
    sp_entry = 0.0
    sp_ntl = NOTIONAL
    sp_fee = FEE
    sp_bar = 0
    sp_held = 0
    sp_mfe = 0.0
    sp_mae = 0.0
    sp_ext = False
    sp_ext_bars = 0
    sp_gk_pctile = 0.0
    sp_regime = "NA"

    # Cooldowns & caps
    l_last_exit = -999
    s_last_exit = -999
    cur_month = -1
    l_m_entries = 0
    s_m_entries = 0
    l_m_pnl = 0.0
    s_m_pnl = 0.0
    cur_day = -1
    d_pnl = 0.0
    consec = 0
    consec_end = -999

    for i in range(sim_start, n):
        oi, hi, li, ci = o[i], h[i], l[i], c[i]
        hr = hours[i]
        dw = dows[i]
        mk = months[i]
        dk = days[i]

        if mk != cur_month:
            cur_month = mk
            l_m_entries = 0
            s_m_entries = 0
            l_m_pnl = 0.0
            s_m_pnl = 0.0

        if dk != cur_day:
            cur_day = dk
            d_pnl = 0.0

        # --- L EXIT ---
        if lp_active:
            lp_held += 1
            ep = lp_entry
            bh = lp_held

            bar_mfe = (hi - ep) / ep
            bar_mae = (li - ep) / ep  # negative = adverse
            if bar_mfe > lp_mfe:
                lp_mfe = bar_mfe
            if bar_mae < lp_mae:
                lp_mae = bar_mae

            ex_price = 0.0
            ex_reason = ''

            # V25-D: regime 條件 TP/MH（DOWN→TP 4.0%, MILD_UP→MH 7；default=基準值）
            l_tp_eff = _L_TP_BR.get(lp_regime, L_TP)
            l_mh_eff = _L_MH_BR.get(lp_regime, L_MH)

            l_mkt = ci * (1 - slip) if realistic else ci  # L 平倉=市價賣出（收更低）

            sn_lv = ep * (1 - L_SN)
            if li <= sn_lv:
                ex_price = sn_lv - (sn_lv - li) * L_SN_SLIP  # 真實 stop 單，維持理論價+穿透
                ex_reason = 'SN'
            elif hi >= ep * (1 + l_tp_eff):
                # 實盤無 TP 限價單：偵測到觸價後每小時用市價平 → 成交在收盤價
                ex_price = l_mkt if realistic else ep * (1 + l_tp_eff)
                ex_reason = 'TP'
            else:
                cpnl = (ci - ep) / ep

                if lp_mfe >= L_MFE_ACT and (lp_mfe - cpnl) >= L_MFE_TR and bh >= 1:
                    ex_price = l_mkt
                    ex_reason = 'MFE'
                else:
                    if bh == L_CMH_BAR and cpnl <= L_CMH_TH:
                        lp_reduced = True

                    mh = L_CMH_MH if lp_reduced else l_mh_eff
                    if not lp_ext:
                        if bh >= mh:
                            if cpnl > 0:
                                lp_ext = True
                                lp_ext_bars = 0
                            else:
                                ex_price = l_mkt
                                ex_reason = 'MH'
                    else:
                        lp_ext_bars += 1
                        if li <= ep:
                            # 實盤 BE 也是市價平（非剛好平在進場價）
                            ex_price = l_mkt if realistic else ep
                            ex_reason = 'BE'
                        elif lp_ext_bars >= L_EXT:
                            ex_price = l_mkt
                            ex_reason = 'MHx'

            if ex_price > 0:
                pnl_pct = (ex_price - ep) / ep
                gross_pnl = pnl_pct * lp_ntl
                pnl = gross_pnl - lp_fee - extra_cost
                trades.append({
                    'side': 'L',
                    'margin': round(lp_ntl / 20.0, 2),
                    'entry_bar': lp_bar,
                    'exit_bar': i,
                    'entry_dt': datetimes[lp_bar],
                    'exit_dt': datetimes[i],
                    'entry_price': round(ep, 2),
                    'exit_price': round(ex_price, 2),
                    'pnl_pct': round(pnl_pct * 100, 3),
                    'gross_pnl_usd': round(gross_pnl, 2),
                    'fee_usd': round(lp_fee, 2),
                    'extra_cost_usd': round(extra_cost, 2),
                    'pnl_usd': round(pnl, 2),
                    'exit_reason': ex_reason,
                    'bars_held': bh,
                    'mfe_pct': round(lp_mfe * 100, 3),
                    'mae_pct': round(lp_mae * 100, 3),
                    'gk_pctile': round(lp_gk_pctile, 1),
                    'entry_regime': lp_regime,
                })
                lp_active = False
                l_last_exit = i
                l_m_pnl += pnl
                d_pnl += pnl
                if pnl < 0:
                    consec += 1
                else:
                    consec = 0
                if consec >= CB_CONSEC:
                    consec_end = i + CB_CONSEC_CD

        # --- S EXIT ---
        if sp_active:
            sp_held += 1
            ep = sp_entry
            bh = sp_held

            bar_mfe = (ep - li) / ep  # S: low is favorable
            bar_mae = (ep - hi) / ep  # S: high is adverse (negative = adverse)
            if bar_mfe > sp_mfe:
                sp_mfe = bar_mfe
            if bar_mae < sp_mae:
                sp_mae = bar_mae

            ex_price = 0.0
            ex_reason = ''

            # V25-D: regime 條件 MH（UP→8；default=S_MH）
            s_mh_eff = _S_MH_BR.get(sp_regime, S_MH)

            s_mkt = ci * (1 + slip) if realistic else ci  # S 平倉=市價買回（付更高）

            sn_lv = ep * (1 + S_SN)
            if hi >= sn_lv:
                ex_price = sn_lv + (hi - sn_lv) * S_SN_SLIP  # 真實 stop 單，維持理論價+穿透
                ex_reason = 'SN'
            elif li <= ep * (1 - S_TP):
                # 實盤無 TP 限價單：偵測到觸價後每小時用市價平 → 成交在收盤價
                ex_price = s_mkt if realistic else ep * (1 - S_TP)
                ex_reason = 'TP'
            else:
                cpnl = (ep - ci) / ep

                if not sp_ext:
                    if bh >= s_mh_eff:
                        if cpnl > 0:
                            sp_ext = True
                            sp_ext_bars = 0
                        else:
                            ex_price = s_mkt
                            ex_reason = 'MH'
                else:
                    sp_ext_bars += 1
                    if hi >= ep:
                        # 實盤 BE 也是市價平（非剛好平在進場價）
                        ex_price = s_mkt if realistic else ep
                        ex_reason = 'BE'
                    elif sp_ext_bars >= S_EXT:
                        ex_price = s_mkt
                        ex_reason = 'MHx'

            if ex_price > 0:
                pnl_pct = (ep - ex_price) / ep
                gross_pnl = pnl_pct * sp_ntl
                pnl = gross_pnl - sp_fee - extra_cost
                trades.append({
                    'side': 'S',
                    'margin': round(sp_ntl / 20.0, 2),
                    'entry_bar': sp_bar,
                    'exit_bar': i,
                    'entry_dt': datetimes[sp_bar],
                    'exit_dt': datetimes[i],
                    'entry_price': round(ep, 2),
                    'exit_price': round(ex_price, 2),
                    'pnl_pct': round(pnl_pct * 100, 3),
                    'gross_pnl_usd': round(gross_pnl, 2),
                    'fee_usd': round(sp_fee, 2),
                    'extra_cost_usd': round(extra_cost, 2),
                    'pnl_usd': round(pnl, 2),
                    'exit_reason': ex_reason,
                    'bars_held': bh,
                    'mfe_pct': round(sp_mfe * 100, 3),
                    'mae_pct': round(sp_mae * 100, 3),
                    'gk_pctile': round(sp_gk_pctile, 1),
                    'entry_regime': sp_regime,
                })
                sp_active = False
                s_last_exit = i
                s_m_pnl += pnl
                d_pnl += pnl
                if pnl < 0:
                    consec += 1
                else:
                    consec = 0
                if consec >= CB_CONSEC:
                    consec_end = i + CB_CONSEC_CD

        # --- ENTRY CHECKS ---
        # 熔斷線隨當下 bar 的保證金等比（= 線上動態風控 _RISK_SCALE 行為）
        cbs = scale_arr[i] if scale_arr is not None else 1.0
        l_cb = (d_pnl <= CB_DAILY * cbs or l_m_pnl <= CB_L_MONTH * cbs or i < consec_end)
        s_cb = (d_pnl <= CB_DAILY * cbs or s_m_pnl <= CB_S_MONTH * cbs or i < consec_end)
        l_mult, s_mult = entry_multipliers[i] if entry_multipliers is not None else (1.0, 1.0)
        l_cb = l_cb or l_mult <= 0
        s_cb = s_cb or s_mult <= 0

        # L entry: signal bar close 立即進場（與實盤一致）
        if (not lp_active and not l_cb and
            i - l_last_exit >= L_CD and l_m_entries < L_CAP and
            hr not in L_BLK_H and dw not in L_BLK_D and
            not (rblk_l is not None and bool(rblk_l[i])) and
            not np.isnan(pL[i]) and pL[i] < L_GK_TH and brk_up[i]):
            lp_active = True
            lp_entry = ci * (1 + slip) if realistic else ci  # 市價買進付高
            lp_ntl = NOTIONAL * cbs   # 名目/費用在進場 bar 定死（qty 同實盤不變）
            lp_fee = FEE * cbs
            lp_ntl *= l_mult
            lp_fee *= l_mult
            lp_bar = i
            lp_held = 0
            lp_mfe = 0.0
            lp_mae = 0.0
            lp_reduced = False
            lp_ext = False
            lp_ext_bars = 0
            lp_gk_pctile = pL[i]
            lp_regime = _classify_regime(slope[i]) if slope is not None else "NA"
            l_m_entries += 1

        # S entry: signal bar close 立即進場（與實盤一致）
        if (not sp_active and not s_cb and
            i - s_last_exit >= S_CD and s_m_entries < S_CAP and
            hr not in S_BLK_H and dw not in S_BLK_D and
            not (rblk_s is not None and bool(rblk_s[i])) and
            not np.isnan(pS[i]) and pS[i] < S_GK_TH and brk_dn[i]):
            sp_active = True
            sp_entry = ci * (1 - slip) if realistic else ci  # 市價賣出收低
            sp_ntl = NOTIONAL * cbs
            sp_fee = FEE * cbs
            sp_ntl *= s_mult
            sp_fee *= s_mult
            sp_bar = i
            sp_held = 0
            sp_mfe = 0.0
            sp_mae = 0.0
            sp_ext = False
            sp_ext_bars = 0
            sp_gk_pctile = pS[i]
            sp_regime = _classify_regime(slope[i]) if slope is not None else "NA"
            s_m_entries += 1

    return trades


if __name__ == '__main__':
    filepath = os.path.join(DATA_DIR, 'ETHUSDT_1h_latest730d.csv')
    df = pd.read_csv(filepath)
    print(f"ETHUSDT: {len(df)} bars, {df['datetime'].iloc[0]} ~ {df['datetime'].iloc[-1]}")

    ind = compute_indicators(df)
    datetimes = df['datetime'].values
    trades = simulate_v14_detailed(ind, datetimes)

    print(f"Total trades: {len(trades)}")

    # Build DataFrame
    tdf = pd.DataFrame(trades)
    tdf.insert(0, 'trade_no', range(1, len(tdf) + 1))

    # Cumulative PnL
    tdf['cum_pnl'] = tdf['pnl_usd'].cumsum().round(2)

    # Win/Loss label
    tdf['result'] = tdf['pnl_usd'].apply(lambda x: 'Win' if x > 0 else 'Loss')

    # IS/OOS label (50/50 split)
    mid = len(df) // 2
    tdf['sample'] = tdf['entry_bar'].apply(lambda b: 'IS' if b < mid else 'OOS')

    # Month label
    tdf['month'] = pd.to_datetime(tdf['entry_dt']).dt.strftime('%Y-%m')

    # Reorder columns
    cols = [
        'trade_no', 'side', 'sample', 'month',
        'entry_dt', 'exit_dt', 'bars_held',
        'entry_price', 'exit_price',
        'pnl_pct', 'pnl_usd', 'cum_pnl', 'result',
        'exit_reason', 'gk_pctile',
        'mfe_pct', 'mae_pct',
    ]
    tdf = tdf[cols]

    # Rename for readability
    tdf.columns = [
        '#', 'Side', 'Sample', 'Month',
        'Entry Time', 'Exit Time', 'Bars Held',
        'Entry Price', 'Exit Price',
        'PnL %', 'PnL $', 'Cum PnL $', 'Result',
        'Exit Reason', 'GK Pctile',
        'MFE %', 'MAE %',
    ]

    # Summary stats
    l_trades = tdf[tdf['Side'] == 'L']
    s_trades = tdf[tdf['Side'] == 'S']
    is_trades = tdf[tdf['Sample'] == 'IS']
    oos_trades = tdf[tdf['Sample'] == 'OOS']

    print(f"\n--- Summary ---")
    print(f"L trades: {len(l_trades)}, PnL: ${l_trades['PnL $'].sum():+.0f}, "
          f"WR: {(l_trades['PnL $'] > 0).mean()*100:.1f}%")
    print(f"S trades: {len(s_trades)}, PnL: ${s_trades['PnL $'].sum():+.0f}, "
          f"WR: {(s_trades['PnL $'] > 0).mean()*100:.1f}%")
    print(f"IS:  {len(is_trades)}t, ${is_trades['PnL $'].sum():+.0f}")
    print(f"OOS: {len(oos_trades)}t, ${oos_trades['PnL $'].sum():+.0f}")
    print(f"Total: {len(tdf)}t, ${tdf['PnL $'].sum():+.0f}")

    # Exit reason distribution
    print(f"\n--- Exit Reasons ---")
    for reason in ['TP', 'SN', 'MH', 'MHx', 'BE', 'MFE']:
        n = (tdf['Exit Reason'] == reason).sum()
        if n > 0:
            avg = tdf.loc[tdf['Exit Reason'] == reason, 'PnL $'].mean()
            print(f"  {reason:4s}: {n:>3} trades, avg ${avg:+.1f}")

    # Export to Excel
    out_path = os.path.join(OUT_DIR, 'V14_backtest_trades.xlsx')

    with pd.ExcelWriter(out_path, engine='openpyxl') as writer:
        # Sheet 1: All trades
        tdf.to_excel(writer, sheet_name='All Trades', index=False)

        # Sheet 2: L trades only
        l_trades.to_excel(writer, sheet_name='Long', index=False)

        # Sheet 3: S trades only
        s_trades.to_excel(writer, sheet_name='Short', index=False)

        # Sheet 4: Monthly summary
        monthly = tdf.groupby(['Month', 'Side']).agg(
            Trades=('PnL $', 'count'),
            PnL=('PnL $', 'sum'),
            WR=('PnL $', lambda x: (x > 0).mean() * 100),
            Avg_PnL=('PnL $', 'mean'),
        ).round(1).reset_index()
        monthly.to_excel(writer, sheet_name='Monthly', index=False)

        # Sheet 5: Summary stats
        summary_data = {
            'Metric': [
                'Total Trades', 'L Trades', 'S Trades',
                'Total PnL', 'L PnL', 'S PnL',
                'Win Rate', 'L Win Rate', 'S Win Rate',
                'IS PnL', 'OOS PnL',
                'IS Trades', 'OOS Trades',
                'Avg PnL/Trade', 'Avg Win', 'Avg Loss',
                'Best Trade', 'Worst Trade',
                'Max MFE %', 'Min MAE %',
                'Account', 'Margin', 'Leverage', 'Notional', 'Fee/Trade',
            ],
            'Value': [
                len(tdf), len(l_trades), len(s_trades),
                f"${tdf['PnL $'].sum():+,.0f}",
                f"${l_trades['PnL $'].sum():+,.0f}",
                f"${s_trades['PnL $'].sum():+,.0f}",
                f"{(tdf['PnL $'] > 0).mean()*100:.1f}%",
                f"{(l_trades['PnL $'] > 0).mean()*100:.1f}%",
                f"{(s_trades['PnL $'] > 0).mean()*100:.1f}%",
                f"${is_trades['PnL $'].sum():+,.0f}",
                f"${oos_trades['PnL $'].sum():+,.0f}",
                len(is_trades), len(oos_trades),
                f"${tdf['PnL $'].mean():+.1f}",
                f"${tdf.loc[tdf['PnL $'] > 0, 'PnL $'].mean():+.1f}",
                f"${tdf.loc[tdf['PnL $'] <= 0, 'PnL $'].mean():+.1f}",
                f"${tdf['PnL $'].max():+.1f}",
                f"${tdf['PnL $'].min():+.1f}",
                f"{tdf['MFE %'].max():.2f}%",
                f"{tdf['MAE %'].min():.2f}%",
                '$1,000', '$200', '20x', '$4,000', '$4',
            ],
        }
        pd.DataFrame(summary_data).to_excel(writer, sheet_name='Summary', index=False)

    print(f"\nExported to: {os.path.abspath(out_path)}")
    print(f"Sheets: All Trades, Long, Short, Monthly, Summary")
