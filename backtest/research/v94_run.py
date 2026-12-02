"""V94：試單＋兩段浮盈金字塔加碼＋鎖盈硬止損（大賺小賠波段多腿）＋Q20W30 固定風險現行腿。
事前登記：doc/research_results/v94/v94_plan.md（commit 5af5f6e）。
用法：.venv\\Scripts\\python.exe backtest/research/v94_run.py
"""
import os
import sys
import json
import warnings
import numpy as np
import pandas as pd

warnings.filterwarnings('ignore')
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import v53_common as C
import v70_account as E
import v70_recon as RC
import v70_run as RN
import v71_part1 as P1
import v71_run as R71
import q20fr_core as QC
import v89_run as R89
import v91_run as R91
import v92_run as R92

OUT = os.path.join(C.ROOT, 'doc', 'research_results', 'v94')
os.makedirs(OUT, exist_ok=True)

LATEST = '2026-11-13 23:00'
V92_NET = 6588.0
MDD_LIMIT = 35.0

MAIN_CFG = dict(
    Ls=(10, 20, 40, 60),
    enter_s=0.75,
    exit_s=0.50,
    target_vol=0.65,
    g1=0.35,
    t1=0.08,
    t2=0.18,
    stop1_mult=1.00,
    stop2_mult=1.08,
    sizing='sqrt',
    day_offset_h=0,
)


def tsmom_hysteresis_wvol(df, Ls=(10, 20, 40, 60), enter_s=0.75, exit_s=0.50,
                          target_vol=0.65, day_offset_h=0, start_flat_at=None):
    """計算嚴格因果之日線 TSMOM 遲滯狀態 × 20日波動縮放係數 w_vol（零前視）。
    在多頭狀態內輸出 w_vol（clip 0.25~1.60），空手狀態輸出 0.0。"""
    dc = R89.build_daily_close(df, offset_h=day_offset_h)
    parts = []
    for L in Ls:
        r = dc / dc.shift(L) - 1.0
        parts.append((r > 0.0).astype(float).where(r.notna()))
    s = pd.concat(parts, axis=1).mean(axis=1, skipna=False)
    lr = np.log(dc / dc.shift(1))
    rv20 = lr.rolling(20, min_periods=20).std(ddof=1) * np.sqrt(365.0)
    w_vol = (target_vol / rv20).clip(lower=0.25, upper=1.60)

    in_pos = False
    out = np.full(len(s), np.nan, dtype=float)
    s_vals = s.values
    w_vals = w_vol.values
    idx = s.index
    t_reset = pd.Timestamp(start_flat_at) if start_flat_at is not None else None
    for i in range(len(s_vals)):
        if t_reset is not None and idx[i] < t_reset:
            in_pos = False
            out[i] = 0.0
            continue
        sv = s_vals[i]
        wv = w_vals[i]
        if np.isnan(sv) or np.isnan(wv):
            continue
        if not in_pos:
            if sv >= enter_s:
                in_pos = True
                out[i] = float(wv)
            else:
                out[i] = 0.0
        else:
            if sv < exit_s:
                in_pos = False
                out[i] = 0.0
            else:
                out[i] = float(wv)
    return pd.Series(out, index=idx)


def audit_zero_lookahead(df, cfg=MAIN_CFG, n_cuts=40, seed=94):
    """H0 零前視截斷稽核：40 個隨機日切點截斷原始 1h 資料重算。"""
    full = tsmom_hysteresis_wvol(df, Ls=cfg['Ls'], enter_s=cfg['enter_s'],
                                 exit_s=cfg['exit_s'], target_vol=cfg['target_vol'],
                                 day_offset_h=cfg['day_offset_h'])
    t_close_1h = df['datetime'] - pd.Timedelta(hours=7)
    cand = full.index[full.index >= pd.Timestamp('2021-01-01')]
    rng = np.random.default_rng(seed)
    cuts = rng.choice(len(cand), size=min(n_cuts, len(cand)), replace=False)
    mismatches = 0
    for ci in cuts:
        tc = cand[ci]
        sub_df = df[t_close_1h <= tc].reset_index(drop=True)
        part = tsmom_hysteresis_wvol(sub_df, Ls=cfg['Ls'], enter_s=cfg['enter_s'],
                                     exit_s=cfg['exit_s'], target_vol=cfg['target_vol'],
                                     day_offset_h=cfg['day_offset_h'])
        if tc not in part.index:
            mismatches += 1
            continue
        a, b = full.loc[tc], part.loc[tc]
        if (pd.isna(a) != pd.isna(b)) or (not pd.isna(a) and abs(float(a) - float(b)) > 1e-10):
            mismatches += 1
    return dict(cuts=int(len(cuts)), mismatches=int(mismatches))


def trend_basis(eq, cap, sizing, fixed_basis):
    if fixed_basis:
        return cap
    if sizing == 'sqrt':
        return eq if eq <= cap else cap * np.sqrt(eq / cap)
    return eq


def replay_v94(df, fund, base=None, base_mode=('risk', 0.03, 5.0), sleeve=None,
               cap=E.CAP, cross=True, start=None, end=None, fixed_basis=False,
               stop_slip_bp=0.0):
    """與 replay_v92 逐字對齊之有限帳戶引擎，支援：
    - sleeve['mode'] == 'pyramid'：試單＋兩段收盤浮盈金字塔加碼＋次根起盤中硬止損＋本段止損鎖定
    - sleeve['mode'] == 'hold_fixed'：去刷單純鎖倉對照組（開倉後不加減碼，至 s<0.50 全平）
    """
    W0 = pd.Timestamp(start) if start is not None else E.W0
    W1 = pd.Timestamp(end) if end is not None else E.W1
    HC = E.HC
    MMR = E.MMR
    MIN_NTL = E.MIN_NTL

    px = C.close_utc(df)
    px = px[(px.index >= W0 - pd.Timedelta(hours=1)) & (px.index <= W1)]
    idx = px.index
    c = px.values
    n = len(idx)

    ct = pd.DatetimeIndex((df['datetime'] - pd.Timedelta(hours=7)).values)
    ohl = pd.DataFrame(dict(o=df['open'].values, h=df['high'].values, l=df['low'].values), index=ct).reindex(idx)
    op_px = ohl['o'].values
    hi = ohl['h'].values
    lo = ohl['l'].values
    fr = fund.reindex(idx).fillna(0.0).values
    ip = {t: i for i, t in enumerate(idx)}

    ent = {}
    if base is not None:
        for k_idx, r in enumerate(base.itertuples()):
            if r.t_in < W0 or r.t_in not in ip:
                continue
            ent.setdefault(ip[r.t_in], []).append((k_idx, r))

    act = {}
    if sleeve:
        for t, v in sleeve['sig'].items():
            te = t + pd.Timedelta(hours=sleeve.get('delay', 1))
            if te in ip and te >= W0 and not np.isnan(v):
                act[ip[te]] = float(v)

    eq = cap
    wal = cap
    E_arr = np.full(n, np.nan)
    EW = np.full(n, np.nan)
    MG = np.zeros(n)
    NT = np.zeros(n)
    WL = np.full(n, np.nan)
    UP = np.zeros(n)
    op = {}
    done = []
    skips = []
    fills = []
    liq_acct = 0
    tid = 0
    sl = None
    stopped_lock = False
    E_arr[0] = EW[0] = WL[0] = cap
    sizing = sleeve.get('sizing', 'sqrt') if sleeve else 'sqrt'

    def close(p, i, xp, reason):
        nonlocal eq, wal
        adj = p['s'] * p['q'] * (xp - c[i])
        p['gross'] += adj
        eq += adj
        cost = HC * (p['cn'] if p['leg'] == 'base' else p['q'] * xp)
        p['cost'] += cost
        eq -= cost
        wal += p['s'] * p['q'] * (xp - p['avg']) - cost
        fills.append((idx[i], p['id'], p['leg'], p['s'], -p['q'], xp))
        p.update(t_out=idx[i], xp=xp, reason=reason, net=p['gross'] - p['cost'] - p['fund'])
        done.append(p)
        del op[p['id']]

    def opn(i, leg, s, q, lev, reason='', snm=1.0, price=None):
        nonlocal eq, wal, tid
        price = c[i] if price is None else price
        ntl = q * price
        cost = HC * ntl
        tid += 1
        adj = s * q * (c[i] - price)
        p = dict(
            id=tid, leg=leg, s=s, side='L' if s > 0 else 'S', q=q, avg=price, ep=price,
            t_in=idx[i], lev=lev, mg=ntl / lev, cn=ntl, ntl=ntl, maxntl=ntl,
            gross=adj, cost=cost, fund=0.0, liq=False, nfill=1, reason=reason, snm=snm,
            q0=q, layer=0, stop_px=None, stop_armed_i=10**9,
        )
        eq += adj - cost
        wal -= cost
        op[tid] = p
        fills.append((idx[i], tid, leg, s, q, price))
        return p

    for i in range(1, n):
        d = c[i] - c[i - 1]
        adv = 0.0
        for p in op.values():
            g_val = p['s'] * p['q'] * d
            p['gross'] += g_val
            eq += g_val
            adv += p['q'] * ((c[i] - lo[i]) if p['s'] > 0 else (hi[i] - c[i]))
            if fr[i] != 0.0:
                pay = p['s'] * fr[i] * p['q'] * c[i]
                p['fund'] += pay
                eq -= pay
                wal -= pay
            if not cross:
                lp = p['avg'] * (1 - p['s'] / p['lev']) / (1 - p['s'] * MMR)
                if (lo[i] <= lp) if p['s'] > 0 else (hi[i] >= lp):
                    p['liq'] = True
        ew = eq - adv
        if cross and op and ew <= MMR * sum(p['q'] * c[i] for p in op.values()):
            liq_acct += 1

        # 1. 短線腿平倉
        for p in [p for p in op.values() if p['leg'] == 'base' and p['x_i'] == i]:
            close(p, i, p['x_px'], p['x_reason'])

        # 2. 波段多腿盤中保護硬止損（同根衝突一律先判止損，最保守）
        stopped_this_bar = False
        if sl is not None and sl['id'] in op and sl['stop_px'] is not None and i >= sl['stop_armed_i']:
            if lo[i] <= sl['stop_px']:
                xp_raw = min(float(op_px[i]), float(sl['stop_px']))
                xp = xp_raw * (1.0 - stop_slip_bp / 10000.0)
                close(sl, i, xp, f"PYR-STOP-L{sl['layer']}")
                sl = None
                stopped_lock = True
                stopped_this_bar = True

        # 3. 日線 TSMOM 訊號檢查（UTC 01:00）
        if i in act:
            wv = abs(act[i])
            v = int(np.sign(act[i]))
            if v == 0:
                stopped_lock = False
                if sl is not None and sl['id'] in op:
                    close(sl, i, c[i], f"TREND-L{sl['layer']}" if sleeve['mode'] == 'pyramid' else 'TREND')
                    sl = None
            elif v > 0:
                if (sl is None or sl['id'] not in op) and (not stopped_lock):
                    basis = trend_basis(eq, cap, sizing, fixed_basis)
                    q = E.rq(sleeve['g1'] * wv * basis / c[i])
                    if q * c[i] >= MIN_NTL:
                        used = sum(p['mg'] for p in op.values())
                        if eq - used >= q * c[i] / sleeve['lev']:
                            sl = opn(i, 'trend', 1, q, sleeve['lev'], 'TREND')
                        else:
                            skips.append(dict(t=idx[i], leg='trend', side='L', 原因='可用保證金不足', 權益=round(eq, 1), 已占用=round(used, 1), 需要=round(q * c[i] / sleeve['lev'], 1)))

        # 4. 每小時收盤金字塔加碼（每小時至多升一層，止損從下一根 K 線起生效）
        if (not stopped_this_bar) and sleeve and sleeve['mode'] == 'pyramid' and sl is not None and sl['id'] in op:
            if sl['layer'] == 0 and c[i] >= sl['ep'] * (1.0 + sleeve['t1']):
                dq = sl['q0']
                used = sum(p['mg'] for p in op.values())
                free = eq - used
                max_q = E.rq(max(0.0, free * sl['lev'] / c[i]))
                dq = min(dq, max_q)
                if dq * c[i] >= MIN_NTL:
                    cost = HC * dq * c[i]
                    sl['cost'] += cost
                    eq -= cost
                    wal -= cost
                    sl['nfill'] += 1
                    sl['avg'] = (sl['avg'] * sl['q'] + c[i] * dq) / (sl['q'] + dq)
                    sl['q'] += dq
                    sl['mg'] = sl['q'] * sl['avg'] / sl['lev']
                    sl['maxntl'] = max(sl['maxntl'], sl['q'] * c[i])
                    sl['layer'] = 1
                    sl['stop_px'] = sl['ep'] * sleeve['stop1_mult']
                    sl['stop_armed_i'] = i + 1
                    fills.append((idx[i], sl['id'], 'trend', 1, dq, c[i]))
            elif sl['layer'] == 1 and c[i] >= sl['ep'] * (1.0 + sleeve['t2']):
                dq = sl['q0']
                used = sum(p['mg'] for p in op.values())
                free = eq - used
                max_q = E.rq(max(0.0, free * sl['lev'] / c[i]))
                dq = min(dq, max_q)
                if dq * c[i] >= MIN_NTL:
                    cost = HC * dq * c[i]
                    sl['cost'] += cost
                    eq -= cost
                    wal -= cost
                    sl['nfill'] += 1
                    sl['avg'] = (sl['avg'] * sl['q'] + c[i] * dq) / (sl['q'] + dq)
                    sl['q'] += dq
                    sl['mg'] = sl['q'] * sl['avg'] / sl['lev']
                    sl['maxntl'] = max(sl['maxntl'], sl['q'] * c[i])
                    sl['layer'] = 2
                    sl['stop_px'] = sl['ep'] * sleeve['stop2_mult']
                    sl['stop_armed_i'] = i + 1
                    fills.append((idx[i], sl['id'], 'trend', 1, dq, c[i]))

        # 5. 短線腿開倉
        for k_idx, r in ent.get(i, []):
            s = 1 if r.side == 'L' else -1
            if base_mode[0] == 'fixed':
                q = base_mode[1] * getattr(r, 'scale', 1.0) / r.ep
            else:
                q = QC.order_qty(cap if fixed_basis else wal, r.side, r.ep, getattr(r, 'snm', 1.0), base_mode[1])
            ntl = q * r.ep
            used = sum(p['mg'] for p in op.values())
            need = ntl / base_mode[2]
            if ntl < MIN_NTL:
                skips.append(dict(t=idx[i], leg='base', side=r.side, 原因='名目低於最小下單額', 權益=round(eq, 1), 已占用=round(used, 1), 需要=round(need, 1)))
                continue
            if eq - used < need:
                skips.append(dict(t=idx[i], leg='base', side=r.side, 原因='可用保證金不足', 權益=round(eq, 1), 已占用=round(used, 1), 需要=round(need, 1)))
                continue
            p = opn(i, 'base', s, q, base_mode[2], snm=getattr(r, 'snm', 1.0), price=r.ep)
            xo = min(r.t_out, W1)
            p.update(x_i=ip[xo], x_px=r.xp if r.t_out <= W1 else c[ip[xo]], x_reason=r.reason if r.t_out <= W1 else 'END', ref=k_idx, wallet=wal)

        if i == n - 1:
            for p in list(op.values()):
                close(p, i, c[i] if p['leg'] != 'base' else p['x_px'], p.get('x_reason', 'TREND') if p['leg'] == 'base' else 'TREND(期末結算)')

        E_arr[i] = eq
        EW[i] = min(ew, eq)
        MG[i] = sum(p['mg'] for p in op.values())
        NT[i] = sum(p['q'] * c[i] for p in op.values())
        WL[i] = wal
        UP[i] = eq - wal

    tr = pd.DataFrame([{k: p.get(k) for k in ('id', 'leg', 'side', 't_in', 't_out', 'ep', 'xp', 'reason', 'ntl', 'maxntl', 'lev', 'gross', 'cost', 'fund', 'net', 'liq', 'nfill', 'snm', 'ref', 'wallet', 'layer')} for p in done]).sort_values(['t_out', 't_in']).reset_index(drop=True)
    acc = pd.DataFrame(dict(equity=E_arr, equity_intrahour=EW, wallet=WL, unrealized=UP, margin=MG, notional=NT), index=idx).iloc[1:]
    acc['free'] = acc['equity'] - acc['margin']
    return dict(tr=tr, acc=acc, skips=pd.DataFrame(skips), fills=pd.DataFrame(fills, columns=['t', 'id', 'leg', 's', 'dq', 'px']), liq_acct=liq_acct, cross=cross)


def mk_pyr_sleeve(sig, cfg=MAIN_CFG):
    return dict(
        sig=sig, mode='pyramid', g1=cfg['g1'], t1=cfg['t1'], t2=cfg['t2'],
        stop1_mult=cfg['stop1_mult'], stop2_mult=cfg['stop2_mult'],
        lev=5.0, delay=1, sizing=cfg['sizing'],
    )


def mk_hold_sleeve(sig, g=0.70, sizing='sqrt'):
    return dict(sig=sig, mode='hold_fixed', g1=g, lev=5.0, delay=1, sizing=sizing)


def eval_v94(name, X, base_key='q20', sleeve=None, cross=True, mode=None, fixed=False, stop_slip_bp=0.0, use_v92=False):
    kw = dict(cross=cross, fixed_basis=fixed)
    if base_key:
        kw.update(base=X[base_key], base_mode=mode or ('risk', 0.03, 5.0))
    if sleeve:
        kw.update(sleeve=sleeve)
    if use_v92:
        R = R92.replay_v92(X['df'], X['fund'], **kw)
    else:
        R = replay_v94(X['df'], X['fund'], stop_slip_bp=stop_slip_bp, **kw)
    R['tr'] = RC.tag(R['tr'], X['st'])
    d = E.summary(name, R, X['df'])
    t = R['tr']
    tr_t = t[t['leg'] == 'trend']
    bs_t = t[t['leg'] == 'base']
    mx, c4 = R71.sstats(t) if len(t) else (0, 0)
    pos_sum = t[t['net'] > 0]['net'].sum() if len(t) else 0.0
    neg_sum = -t[t['net'] < 0]['net'].sum() if len(t) else 0.0
    tr_w = tr_t[tr_t['net'] > 0]['net']
    tr_l = tr_t[tr_t['net'] < 0]['net']
    tr_avg_w = float(tr_w.mean()) if len(tr_w) else 0.0
    tr_avg_l = float(-tr_l.mean()) if len(tr_l) else 0.0
    tr_rr = round(tr_avg_w / tr_avg_l, 2) if tr_avg_l > 0 else None
    calmar = round(float(d['淨利']) / max(float(d['最大百分比回撤']), 0.1), 1)
    # V94 門檻檢查（MDD <= 35%）
    yrs_ok = all(d[f'y{y}'] > 0 for y in range(2021, 2027))
    h1_core = bool(
        d['淨利'] > V92_NET
        and (len(tr_t) > 0 and float(tr_t['net'].sum()) > 1500.0)
        and (tr_rr is not None and tr_rr >= 4.0)
        and yrs_ok
        and d['最大百分比回撤'] <= MDD_LIMIT
        and d['最低權益'] >= 1000.0
        and d['強平觸及_全倉帳戶'] == 0
        and d['跳過'] == 0
    )
    d.update(
        多單腿段數=len(tr_t),
        多單腿勝率=round(float((tr_t['net'] > 0).mean() * 100), 2) if len(tr_t) else None,
        多單腿淨=round(float(tr_t['net'].sum()), 1) if len(tr_t) else 0.0,
        多單腿均贏=round(tr_avg_w, 1),
        多單腿均輸=round(-tr_avg_l, 1),
        多單腿盈虧比=tr_rr,
        多單腿成交次數=int(tr_t['nfill'].sum() + len(tr_t)) if len(tr_t) else 0,
        現行腿淨=round(float(bs_t['net'].sum()), 1) if len(bs_t) else 0.0,
        連敗4以上段數=c4,
        PF=round(float(pos_sum / neg_sum), 2) if neg_sum > 0 else None,
        淨利除MDD=calmar,
        年度全正=yrs_ok,
        H1核心過=h1_core,
    )
    return R, d


def fmt_row(d):
    return (
        f"  {d['版本']:<32} 淨利={d['淨利']:+7.0f} | "
        f"21={d['y2021']:+5.0f} 22={d['y2022']:+5.0f} 23={d['y2023']:+5.0f} 24={d['y2024']:+5.0f} 25={d['y2025']:+5.0f} 26={d['y2026']:+5.0f} | "
        f"MDD={d['最大百分比回撤']:4.1f}% minEq={d['最低權益']:4.0f} PF={d['PF']} | "
        f"多腿={d['多單腿淨']:+6.0f}({d['多單腿段數']}段 WR={d['多單腿勝率']}% 賠率={d['多單腿盈虧比']} 均贏={d['多單腿均贏']:+.0f}/均輸={d['多單腿均輸']:+.0f} 成交={d['多單腿成交次數']}) "
        f"Calmar={d['淨利除MDD']} H1={d['H1核心過']}"
    )


if __name__ == '__main__':
    print('=== 1. H0 零前視截斷稽核 ===', flush=True)
    X = R89.setup('2026-11-01')
    h0_la = audit_zero_lookahead(X['df'], cfg=MAIN_CFG, n_cuts=40, seed=94)
    print('H0 零前視截斷稽核:', h0_la, flush=True)

    print('\n=== 2. 主實驗與對照組（2021-01-01 ~ 2026-10-31） ===', flush=True)
    sig_v92 = R91.tsmom_hysteresis_sig(X['df'], Ls=R92.MAIN_CFG['Ls'], enter_s=R92.MAIN_CFG['enter_s'],
                                       exit_s=R92.MAIN_CFG['exit_s'], target_vol=R92.MAIN_CFG['target_vol'])
    sig_v94 = tsmom_hysteresis_wvol(X['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'],
                                    exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'])

    R0, d0 = eval_v94('對照0：現行原配置(200Ux20x)', X, base_key='base', sleeve=None, cross=False, mode=('fixed', 4000.0, 20.0), use_v92=True)
    Rv92, dv92 = eval_v94('對照1：V92主候選(g=0.30調倉)', X, base_key='q20', sleeve=R92.mk_sleeve(sig_v92, g=0.30, band=0.20, sizing='sqrt'), use_v92=True)
    Rctrl2, dctrl2 = eval_v94('對照2：純去刷單+純放大(g=0.70)', X, base_key='q20', sleeve=mk_hold_sleeve(sig_v94, g=0.70, sizing='sqrt'))
    Rm, dm = eval_v94('V94 主候選(金字塔g1=0.35,8%/18%)', X, base_key='q20', sleeve=mk_pyr_sleeve(sig_v94, MAIN_CFG))
    R_only, d_only = eval_v94('V94 僅波段多腿(Sqrt複利)', X, base_key=None, sleeve=mk_pyr_sleeve(sig_v94, MAIN_CFG))
    R_only_fx, d_only_fx = eval_v94('V94 僅波段多腿(固定1500U)', X, base_key=None, sleeve=mk_pyr_sleeve(sig_v94, MAIN_CFG), fixed=True)

    mc = E.merged_check(Rm, X['df'])
    print('merged_check:', mc, flush=True)
    h0_mc = all(v['減倉超量次數'] == 0 and abs(v['合併已實現'] - v['分腿毛損益']) < 0.05 for v in mc.values())
    H0 = bool(h0_la['mismatches'] == 0 and h0_mc)

    # 最新截止 2026-11-13
    X2 = R89.setup('2026-11-14')
    sig_lat = tsmom_hysteresis_wvol(X2['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'],
                                    exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'])
    R0_lat = R92.replay_v92(X2['df'], X2['fund'], base=X2['base'], base_mode=('fixed', 4000.0, 20.0), cross=False, end=LATEST)
    Rm_lat = replay_v94(X2['df'], X2['fund'], base=X2['q20'], base_mode=('risk', 0.03, 5.0), sleeve=mk_pyr_sleeve(sig_lat, MAIN_CFG), cross=True, end=LATEST)
    b0_lat = R89.brief('現行原配置(最新)', R0_lat)
    bm_lat = R89.brief('V94 主候選(最新)', Rm_lat)
    HL = bool(bm_lat['淨利'] >= b0_lat['淨利'] and bm_lat['逐年'][2026] > 0 and bm_lat['最低權益'] >= 1000 and bm_lat['最大百分比回撤'] <= MDD_LIMIT)
    H1 = bool(dm['H1核心過'] and HL)

    summary_rows = [d0, dv92, dctrl2, dm, d_only, d_only_fx]
    for r in summary_rows:
        print(fmt_row(r), flush=True)
    print(f"最新截止(2026-11-13): 現行={b0_lat['淨利']:+.1f} vs V94={bm_lat['淨利']:+.1f} (MDD={bm_lat['最大百分比回撤']}%, 2026={bm_lat['逐年'][2026]:+.1f}) HL={HL} | H0={H0} H1={H1}", flush=True)

    # 檢視 V94 波段多腿的出場原因分布與 2026-07-15 那筆
    tr_v94 = Rm['tr'][Rm['tr']['leg'] == 'trend'].copy()
    print('\n=== V94 波段多腿出場原因分布 ===', flush=True)
    for rsn, grp in tr_v94.groupby('reason'):
        print(f"  {rsn:<16} 筆數={len(grp):2d} 勝率={(grp['net']>0).mean()*100:5.1f}% 合計={grp['net'].sum():+8.1f} 均單={grp['net'].mean():+7.1f} 最大贏={grp['net'].max():+7.1f} 最大虧={grp['net'].min():+7.1f}", flush=True)
    t_jul = tr_v94[tr_v94['t_in'] >= pd.Timestamp('2026-07-01')]
    print('\n=== 2026-07-15 那筆波段多腿在 V94 的表現 ===', flush=True)
    for r in t_jul.itertuples():
        print(f"  進場={r.t_in + pd.Timedelta(hours=8)} @ {r.ep:.2f} -> 出場={r.t_out + pd.Timedelta(hours=8)} @ {r.xp:.2f} | 原因={r.reason} | 起始名目={r.ntl:.0f} 最高名目={r.maxntl:.0f} 成交次={r.nfill+1} | 毛利={r.gross:+.2f} 成本={r.cost:.2f} 資金費={r.fund:+.2f} 淨利={r.net:+.2f}", flush=True)

    print('\n=== 3. H2 鄰域穩健性（6 組） ===', flush=True)
    nb_specs = [
        ('鄰域 T1/T2=6%/14%', dict(MAIN_CFG, t1=0.06, t2=0.14, stop2_mult=1.06)),
        ('鄰域 T1/T2=10%/22%', dict(MAIN_CFG, t1=0.10, t2=0.22, stop2_mult=1.10)),
        ('鄰域 g1=0.25', dict(MAIN_CFG, g1=0.25)),
        ('鄰域 g1=0.45', dict(MAIN_CFG, g1=0.45)),
        ('鄰域 Ls=(7,14,28,56)', dict(MAIN_CFG, Ls=(7, 14, 28, 56))),
        ('鄰域 Ls=(15,30,60,90)', dict(MAIN_CFG, Ls=(15, 30, 60, 90))),
    ]
    nb_rows = []
    for nm, cfg in nb_specs:
        sg = tsmom_hysteresis_wvol(X['df'], Ls=cfg['Ls'], enter_s=cfg['enter_s'], exit_s=cfg['exit_s'], target_vol=cfg['target_vol'])
        _, d = eval_v94(nm, X, base_key='q20', sleeve=mk_pyr_sleeve(sg, cfg))
        nb_rows.append(d)
        summary_rows.append(d)
        print(fmt_row(d), flush=True)
    h2_y = sum(bool(x['年度全正']) for x in nb_rows)
    h2_a = sum(bool(x['H1核心過']) for x in nb_rows)
    H2 = bool(h2_y >= 5 and h2_a >= 4)
    print(f'H2={H2} (年度全正 {h2_y}/6, H1核心過 {h2_a}/6)', flush=True)

    print('\n=== 4. H4 集中度（移除波段多腿最大 3 段） ===', flush=True)
    top3 = tr_v94.sort_values('net', ascending=False).head(3)
    sig_h4 = sig_v94.copy()
    for r in top3.itertuples():
        t0 = r.t_in - pd.Timedelta(hours=1)
        t1 = r.t_out - pd.Timedelta(hours=1)
        sig_h4[(sig_h4.index >= t0) & (sig_h4.index <= t1)] = 0.0
    _, d4 = eval_v94('H4 移除波段多腿前3段', X, base_key='q20', sleeve=mk_pyr_sleeve(sig_h4, MAIN_CFG))
    H4 = bool(d4['多單腿淨'] > 0 and d4['年度全正'])
    print('  前3段:', top3[['t_in', 't_out', 'reason', 'net']].round(1).astype(str).to_dict('records'), flush=True)
    print(fmt_row(d4), f'H4={H4}', flush=True)

    print('\n=== 5. H5 固定 1500U 基數：多頭年（2021/2023/2024）增量 ===', flush=True)
    _, fq = eval_v94('固定基數 V77', X, base_key='q20', sleeve=None, fixed=True, use_v92=True)
    _, fm = eval_v94('固定基數 V94', X, base_key='q20', sleeve=mk_pyr_sleeve(sig_v94, MAIN_CFG), fixed=True)
    bull_inc = {y: round(fm[f'y{y}'] - fq[f'y{y}'], 1) for y in (2021, 2023, 2024)}
    bull_sum = round(sum(bull_inc.values()), 1)
    H5 = bool(all(v >= 0 for v in bull_inc.values()) and bull_sum > 500.0 and d_only_fx['淨利'] > 0)
    print(f"  固定基數 V77={fq['淨利']:+.1f} vs V94={fm['淨利']:+.1f} | 多頭年增量(21/23/24)={bull_inc} (合計 {bull_sum:+.1f}) | 單腿固定={d_only_fx['淨利']:+.1f} | H5={H5}", flush=True)

    print('\n=== 6. H6 成本＋止損滑價壓力（+5bp每邊 & 止損額外-30bp） ===', flush=True)
    hc_old = E.HC
    E.HC = hc_old + 0.0005
    _, d6 = eval_v94('H6 壓力(+5bp,+30bp止損滑價)', X, base_key='q20', sleeve=mk_pyr_sleeve(sig_v94, MAIN_CFG), stop_slip_bp=30.0)
    E.HC = hc_old
    H6 = bool(d6['年度全正'] and d6['淨利'] > 4500.0 and d6['最大百分比回撤'] <= MDD_LIMIT)
    print(fmt_row(d6), f'H6={H6}', flush=True)

    print('\n=== 7. H7 日線切點穩健性（UTC+08 / UTC+16） ===', flush=True)
    off_rows = []
    for off in (8, 16):
        sg = tsmom_hysteresis_wvol(X['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'], exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'], day_offset_h=off)
        _, do = eval_v94(f'切點 UTC+{off:02d}', X, base_key='q20', sleeve=mk_pyr_sleeve(sg, MAIN_CFG))
        off_rows.append(do)
        print(fmt_row(do), flush=True)
    H7 = bool(all(x['年度全正'] and x['最大百分比回撤'] <= MDD_LIMIT for x in off_rows))
    print(f'H7={H7}', flush=True)

    print('\n=== 8. H3 起點敏感度（34 個月度冷啟動起點） ===', flush=True)
    starts = pd.date_range('2021-01-01', '2023-10-01', freq='MS')
    s_rows = []
    for st in starts:
        end_t = st + pd.DateOffset(years=3) - pd.Timedelta(hours=1)
        sg_c = tsmom_hysteresis_wvol(X['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'], exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'], start_flat_at=st - pd.Timedelta(hours=1))
        Rc = replay_v94(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), sleeve=mk_pyr_sleeve(sg_c, MAIN_CFG), cross=True, start=st, end=end_t)
        R0c = R92.replay_v92(X['df'], X['fund'], base=X['base'], base_mode=('fixed', 4000.0, 20.0), cross=False, start=st, end=end_t)
        bc = R89.brief(str(st.date()), Rc)
        b0c = R89.brief(str(st.date()), R0c)
        s_rows.append(dict(start=str(st.date()), net=bc['淨利'], base_net=b0c['淨利'], mdd_pct=bc['最大百分比回撤'], min_eq=bc['最低權益']))
    sdf = pd.DataFrame(s_rows)
    pos_rate = float((sdf['net'] > 0).mean() * 100)
    beat_rate = float((sdf['net'] > sdf['base_net']).mean() * 100)
    med_mdd = float(sdf['mdd_pct'].median())
    max_mdd_s = float(sdf['mdd_pct'].max())
    H3 = bool(pos_rate >= 70.0)
    print(f"  34 起點(冷啟動): 正報酬={pos_rate:.1f}% ({int((sdf['net']>0).sum())}/34), 勝現行={beat_rate:.1f}% ({int((sdf['net']>sdf['base_net']).sum())}/34), 中位淨利={sdf['net'].median():+.1f}, 中位MDD={med_mdd:.1f}%, 最大MDD={max_mdd_s:.1f}%, H3={H3}", flush=True)

    print('\n=== 9. H8 凸性優勢（對照純放大槓桿 g=0.70） ===', flush=True)
    H8 = bool(
        (dm['多單腿盈虧比'] is not None and dctrl2['多單腿盈虧比'] is not None and dm['多單腿盈虧比'] > dctrl2['多單腿盈虧比'])
        or (dm['淨利除MDD'] > dctrl2['淨利除MDD'])
    )
    print(f"  對照2(純放大g=0.70): 淨利={dctrl2['淨利']:+.0f}, MDD={dctrl2['最大百分比回撤']:.1f}%, Calmar={dctrl2['淨利除MDD']}, 多腿賠率={dctrl2['多單腿盈虧比']}", flush=True)
    print(f"  V94主候選(金字塔):   淨利={dm['淨利']:+.0f}, MDD={dm['最大百分比回撤']:.1f}%, Calmar={dm['淨利除MDD']}, 多腿賠率={dm['多單腿盈虧比']} | H8={H8}", flush=True)

    gates_all = dict(H0=H0, H1=H1, H2=H2, H3=H3, H4=H4, H5=H5, H6=H6, H7=H7, H8=H8, HL=HL)
    verdict = 'PASS' if all(gates_all.values()) else 'FAIL'
    print('\n=== 10. 最終判定 ===', flush=True)
    print(gates_all, '=>', verdict, flush=True)

    # 輸出檔案
    pd.DataFrame(summary_rows + [d4, d6] + off_rows).to_csv(os.path.join(OUT, 'v94_summary.csv'), index=False, encoding='utf-8-sig')
    Rm['tr'].to_csv(os.path.join(OUT, 'v94_main_trades.csv'), index=False, encoding='utf-8-sig')
    sdf.to_csv(os.path.join(OUT, 'v94_starts.csv'), index=False, encoding='utf-8-sig')
    res = dict(
        verdict=verdict,
        gates=gates_all,
        h0_lookahead=h0_la,
        merged_check=mc,
        main=dm,
        v92=dv92,
        ctrl_orig=d0,
        ctrl_amp=dctrl2,
        only_trend=d_only,
        only_trend_fixed=d_only_fx,
        latest_orig=b0_lat,
        latest_v94=bm_lat,
        h2_nb=nb_rows,
        h4_drop3=d4,
        h5_bull_inc=bull_inc,
        h5_bull_sum=bull_sum,
        h6_stress=d6,
        h7_offsets=off_rows,
        h3_starts=dict(pos_rate=round(pos_rate, 1), beat_rate=round(beat_rate, 1), median_net=round(float(sdf['net'].median()), 1), median_mdd=round(med_mdd, 1), max_mdd=round(max_mdd_s, 1)),
    )
    with open(os.path.join(OUT, 'v94_results.json'), 'w', encoding='utf-8') as f:
        json.dump(res, f, ensure_ascii=False, indent=2, default=str)
    print('已寫入:', OUT, flush=True)
