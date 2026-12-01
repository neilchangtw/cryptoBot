"""V88：4h 波段 Donchian 突破做多＋Chandelier ATR 追蹤硬止損腿＋Q20W30 固定風險現行腿。
事前登記：doc/research_results/v88/v88_plan.md（commit a88ff09）。
用法：.venv\\Scripts\\python.exe backtest/research/v88_run.py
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
import v57b_lowvol as V
import v69a as A
import v69b as B
import v69_baseline as S69
import v70_account as E
import v70_recon as RC
import v70_run as RN
import v71_part1 as P1
import v71_run as R71
import q20fr_core as QC

OUT = os.path.join(C.ROOT, 'doc', 'research_results', 'v88')
os.makedirs(OUT, exist_ok=True)

LATEST = '2026-11-13 23:00'
BASE_KW = dict(base_mode=('risk', 0.03, 5.0))
MAIN_CFG = dict(N=20, M=120, k=3.0, risk_pct=0.02, max_ntl_pct=0.50, phase=0)


def setup(end):
    df = C.load_1h(end=end)
    fund = C.load_funding()
    sim = A.build_sim()
    ind0 = V.B.eng.compute_indicators(df)
    ones = np.ones(len(df), bool)
    okq = ~(V.vol_rank(df) < 20)
    st = S69.states(df)
    st['m'] = pd.Series(A.V66.vol_mult(df, 99.0), index=st.index)
    return dict(
        df=df,
        fund=fund,
        st=st,
        base=A.ref_book(df, ind0, sim, ones),
        q20=A.ref_book(df, ind0, sim, okq),
    )


def build_4h_bars(df, phase=0):
    """嚴格因果由 1h K 棒合成 4h K 棒，回傳以 4h 收盤 UTC 時間為 index 的 DataFrame。"""
    t_open = df['datetime'] - pd.Timedelta(hours=8)
    t_close = t_open + pd.Timedelta(hours=1)
    # 以距 1970-01-01 的小時數減 phase 整除 4 分組（不受 pandas ns/us 解析度影響）
    ep_h = ((t_open - pd.Timestamp('1970-01-01')) // pd.Timedelta(hours=1)) - phase
    grp = ep_h // 4
    tmp = pd.DataFrame(dict(
        grp=grp.values,
        t_open=t_open.values,
        t_close=t_close.values,
        open=df['open'].values,
        high=df['high'].values,
        low=df['low'].values,
        close=df['close'].values,
    ))
    g = tmp.groupby('grp', sort=True).agg(
        cnt=('close', 'count'),
        t_open=('t_open', 'first'),
        t_close=('t_close', 'last'),
        open=('open', 'first'),
        high=('high', 'max'),
        low=('low', 'min'),
        close=('close', 'last'),
    )
    # 只保留完整 4 根 1h（且無缺根，首尾相距 4 小時）
    valid = (g['cnt'] == 4) & ((g['t_close'] - g['t_open']) == pd.Timedelta(hours=4))
    g = g[valid].set_index('t_close')[['open', 'high', 'low', 'close']]
    return g


def compute_4h_signals(df, N=20, M=120, k=3.0, phase=0):
    """計算 4h 突破與 ATR14 指標（零前視）。"""
    b4 = build_4h_bars(df, phase=phase)
    prev_c = b4['close'].shift(1)
    tr = pd.concat([
        b4['high'] - b4['low'],
        (b4['high'] - prev_c).abs(),
        (b4['low'] - prev_c).abs(),
    ], axis=1).max(axis=1)
    atr14 = tr.rolling(14, min_periods=14).mean()
    hh_prev = b4['high'].shift(1).rolling(N, min_periods=N).max()
    sma_m = b4['close'].rolling(M, min_periods=M).mean()
    entry_sig = (b4['close'] > hh_prev) & (b4['close'] > sma_m) & atr14.notna() & hh_prev.notna() & sma_m.notna()
    out = b4.copy()
    out['atr14'] = atr14
    out['hh_prev'] = hh_prev
    out['sma_m'] = sma_m
    out['entry_sig'] = entry_sig
    return out


def audit_zero_lookahead(df, cfg=MAIN_CFG, n_cuts=40, seed=88):
    """H0 零前視稽核：40 個隨機截點截斷原始 1h 資料重算，核對所有指標與訊號完全一致。"""
    full = compute_4h_signals(df, N=cfg['N'], M=cfg['M'], k=cfg['k'], phase=cfg['phase'])
    t_close_1h = df['datetime'] - pd.Timedelta(hours=7)
    rng = np.random.default_rng(seed)
    # 選在暖機之後的 40 個 4h 收盤時點
    cand = full.index[full.index >= pd.Timestamp('2021-01-01')]
    cuts = rng.choice(len(cand), size=min(n_cuts, len(cand)), replace=False)
    mismatches = 0
    for ci in cuts:
        tc = cand[ci]
        sub_df = df[t_close_1h <= tc].reset_index(drop=True)
        part = compute_4h_signals(sub_df, N=cfg['N'], M=cfg['M'], k=cfg['k'], phase=cfg['phase'])
        if tc not in part.index:
            mismatches += 1
            continue
        r_full = full.loc[tc]
        r_part = part.loc[tc]
        for col in ('high', 'low', 'close', 'atr14', 'hh_prev', 'sma_m'):
            a, b = r_full[col], r_part[col]
            if (pd.isna(a) != pd.isna(b)) or (not pd.isna(a) and abs(float(a) - float(b)) > 1e-10):
                mismatches += 1
        if bool(r_full['entry_sig']) != bool(r_part['entry_sig']):
            mismatches += 1
    return dict(cuts=int(len(cuts)), mismatches=int(mismatches))


def replay_with_swing(
    df,
    fund,
    base=None,
    base_mode=('fixed', 4000.0, 20.0),
    swing_bars=None,
    swing_cfg=None,
    cap=E.CAP,
    cross=False,
    start=None,
    end=None,
    fixed_basis=False,
    exclude_swing_entries=None,
    entry_delay_h=0,
):
    """與 v70_account.replay 逐字對齊的逐小時有限帳戶引擎，新增 4h 波段做多腿（盤中 1h 硬止損＋25% 穿價）。"""
    W0 = pd.Timestamp(start) if start is not None else E.W0
    W1 = pd.Timestamp(end) if end is not None else E.W1
    HC = E.HC
    MMR = E.MMR
    MIN_NTL = E.MIN_NTL
    excl = set(exclude_swing_entries or ())

    px = C.close_utc(df)
    px = px[(px.index >= W0 - pd.Timedelta(hours=1)) & (px.index <= W1)]
    idx = px.index
    c = px.values
    n = len(idx)

    ct = pd.DatetimeIndex((df['datetime'] - pd.Timedelta(hours=7)).values)
    hl = pd.DataFrame(dict(h=df['high'].values, l=df['low'].values), index=ct).reindex(idx)
    hi = hl['h'].values
    lo = hl['l'].values
    fr = fund.reindex(idx).fillna(0.0).values
    ip = {t: i for i, t in enumerate(idx)}

    ent = {}
    if base is not None:
        for k_idx, r in enumerate(base.itertuples()):
            if r.t_in < W0 or r.t_in not in ip:
                continue
            ent.setdefault(ip[r.t_in], []).append((k_idx, r))

    sw_map = {}
    sw_entry_map = {}
    if swing_bars is not None and swing_cfg is not None:
        for t, r in swing_bars.iterrows():
            if t in ip and t >= W0:
                sw_map[ip[t]] = r
            te = t + pd.Timedelta(hours=entry_delay_h)
            if bool(r['entry_sig']) and te in ip and te >= W0 and te not in excl:
                sw_entry_map[ip[te]] = r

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
    sw = None
    E_arr[0] = EW[0] = WL[0] = cap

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
            g = p['s'] * p['q'] * d
            p['gross'] += g
            eq += g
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

        # 1) 波段多單腿常駐硬止損檢查（每根 1h K 棒盤中 low 觸及立即停損，保守 25% 穿價）
        if sw is not None and sw['id'] in op:
            if lo[i] <= sw['sl']:
                sl_px = sw['sl']
                xp = min(sl_px, sl_px - 0.25 * (sl_px - lo[i]))
                close(sw, i, xp, 'SWING_SL')
                sw = None

        # 2) 現行腿出場
        for p in [p for p in op.values() if p['leg'] == 'base' and p['x_i'] == i]:
            close(p, i, p['x_px'], p['x_reason'])

        # 3) 波段多單腿：4h 收盤時更新追蹤止損（只升不降，供下一小時起生效）
        if sw is not None and sw['id'] in op and i in sw_map:
            r4 = sw_map[i]
            sw['peak_high'] = max(sw['peak_high'], float(r4['high']))
            if not pd.isna(r4['atr14']):
                new_sl = sw['peak_high'] - swing_cfg['k'] * float(r4['atr14'])
                if new_sl > sw['sl']:
                    sw['sl'] = new_sl

        # 4) 波段多單腿進場
        if sw is None and i in sw_entry_map:
            r4 = sw_entry_map[i]
            atr_val = float(r4['atr14'])
            ep = c[i]
            d0 = float(np.clip(swing_cfg['k'] * atr_val / ep, 0.03, 0.15))
            basis = cap if fixed_basis else wal
            max_ntl = swing_cfg['max_ntl_pct'] * basis
            raw_ntl = min(swing_cfg['risk_pct'] * basis / d0, max_ntl)
            q = E.rq(raw_ntl / ep)
            ntl = q * ep
            if ntl < MIN_NTL:
                skips.append(dict(t=idx[i], leg='swing', side='L', 原因='名目低於最小下單額', 權益=round(eq, 1)))
            else:
                used = sum(p['mg'] for p in op.values())
                need = ntl / 5.0
                if eq - used < need:
                    skips.append(dict(t=idx[i], leg='swing', side='L', 原因='可用保證金不足', 權益=round(eq, 1), 已占用=round(used, 1), 需要=round(need, 1)))
                else:
                    sw = opn(i, 'swing', 1, q, 5.0, 'SWING')
                    sw['sl'] = ep * (1.0 - d0)
                    sw['peak_high'] = ep

        # 5) 現行腿進場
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

        # 6) 期末平倉
        if i == n - 1:
            for p in list(op.values()):
                close(p, i, c[i] if p['leg'] != 'base' else p['x_px'], p.get('x_reason', 'END') if p['leg'] == 'base' else 'SWING_END')
            sw = None

        E_arr[i] = eq
        EW[i] = min(ew, eq)
        MG[i] = sum(p['mg'] for p in op.values())
        NT[i] = sum(p['q'] * c[i] for p in op.values())
        WL[i] = wal
        UP[i] = eq - wal

    tr = pd.DataFrame([{k: p.get(k) for k in ('id', 'leg', 'side', 't_in', 't_out', 'ep', 'xp', 'reason', 'ntl', 'maxntl', 'lev', 'gross', 'cost', 'fund', 'net', 'liq', 'nfill', 'snm', 'ref', 'wallet')} for p in done]).sort_values(['t_out', 't_in']).reset_index(drop=True)
    acc = pd.DataFrame(dict(equity=E_arr, equity_intrahour=EW, wallet=WL, unrealized=UP, margin=MG, notional=NT), index=idx).iloc[1:]
    acc['free'] = acc['equity'] - acc['margin']
    return dict(tr=tr, acc=acc, skips=pd.DataFrame(skips), fills=pd.DataFrame(fills, columns=['t', 'id', 'leg', 's', 'dq', 'px']), liq_acct=liq_acct, cross=cross)


def yearly(e, cap=E.CAP):
    ye = e.groupby(e.index.year).last()
    y = ye.diff()
    y.iloc[0] = ye.iloc[0] - cap
    return {int(k): round(float(v), 1) for k, v in y.items()}


def brief(nm, R):
    e = R['acc']['equity']
    t = R['tr']
    pk = np.maximum(e.cummax(), E.CAP)
    mx, _ = R71.sstats(t) if len(t) else (0, 0)
    return dict(
        版本=nm,
        截止=str(e.index[-1]),
        淨利=round(float(e.iloc[-1] - E.CAP), 1),
        逐年=yearly(e),
        最低權益=round(float(e.min()), 1),
        小時內保守最低=round(float(R['acc']['equity_intrahour'].min()), 1),
        最大百分比回撤=round(float(((pk - e) / pk).max() * 100), 1),
        MDD金額=round(float((pk - e).max()), 1),
        筆數=len(t),
        勝率=round(float((t['net'] > 0).mean() * 100), 2) if len(t) else None,
        最長連敗=mx,
        強平=R['liq_acct'] if R['cross'] else int(t['liq'].sum()),
        跳過=len(R['skips']),
    )


def eval_run(name, X, base_key='q20', cfg=None, cross=True, mode=None, fixed=False, exclude_entries=None, delay_h=0):
    sw_bars = compute_4h_signals(X['df'], N=cfg['N'], M=cfg['M'], k=cfg['k'], phase=cfg['phase']) if cfg else None
    kw = dict(cross=cross, fixed_basis=fixed, exclude_swing_entries=exclude_entries, entry_delay_h=delay_h)
    if base_key:
        kw.update(base=X[base_key], base_mode=mode or ('risk', 0.03, 5.0))
    if cfg:
        kw.update(swing_bars=sw_bars, swing_cfg=cfg)
    R = replay_with_swing(X['df'], X['fund'], **kw)
    R['tr'] = RC.tag(R['tr'], X['st'])
    d = E.summary(name, R, X['df'])
    G = RN.gates(d)
    d['G全過'] = all(G.values())
    d['未過項'] = '、'.join(k for k, v in G.items() if not v)
    t = R['tr']
    sw_t = t[t['leg'] == 'swing']
    bs_t = t[t['leg'] == 'base']
    mx, c4 = R71.sstats(t) if len(t) else (0, 0)
    pos_sum = t[t['net'] > 0]['net'].sum() if len(t) else 0.0
    neg_sum = -t[t['net'] < 0]['net'].sum() if len(t) else 0.0
    d.update(
        多單腿筆數=len(sw_t),
        多單腿勝率=round(float((sw_t['net'] > 0).mean() * 100), 2) if len(sw_t) else None,
        多單腿淨=round(float(sw_t['net'].sum()), 1) if len(sw_t) else 0.0,
        現行腿淨=round(float(bs_t['net'].sum()), 1) if len(bs_t) else 0.0,
        連敗4以上段數=c4,
        PF=round(float(pos_sum / neg_sum), 2) if neg_sum > 0 else None,
    )
    return R, d


if __name__ == '__main__':
    print('=== 1. 載入資料並核對基準引擎與 V70 完全一致 ===', flush=True)
    X = setup('2026-11-01')

    # H0a：零前視截斷重算
    h0_la = audit_zero_lookahead(X['df'], MAIN_CFG)
    print('H0 零前視截斷稽核:', h0_la, flush=True)

    # 引擎對帳：與 v70_account.replay 比對 orig 與 q20risk
    R0_ref = E.replay(X['df'], X['fund'], base=X['base'], base_mode=('fixed', 4000.0, 20.0), cross=False)
    Rq_ref = E.replay(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), cross=True)

    R0, d0 = eval_run('現行原配置', X, base_key='base', cfg=None, cross=False, mode=('fixed', 4000.0, 20.0))
    Rq, dq = eval_run('Q20W30＋固定風險(V77)', X, base_key='q20', cfg=None, cross=True)

    diff_orig = abs(float(R0['acc']['equity'].iloc[-1] - R0_ref['acc']['equity'].iloc[-1]))
    diff_q20 = abs(float(Rq['acc']['equity'].iloc[-1] - Rq_ref['acc']['equity'].iloc[-1]))
    print(f'引擎一致性對帳 diff_orig={diff_orig:.8f}, diff_q20={diff_q20:.8f}', flush=True)
    assert diff_orig < 1e-6 and diff_q20 < 1e-6, '與 v70_account.replay 不一致！'
    BASE_NET = d0['淨利']

    print('\n=== 2. V88 主候選與單獨多單腿 ===', flush=True)
    Rm, dm = eval_run('V88 主候選（4h Donchian20+SMA120+ATR3x, 2%風險）', X, base_key='q20', cfg=MAIN_CFG)
    R_only, d_only = eval_run('V88 僅多單腿（複利）', X, base_key=None, cfg=MAIN_CFG)
    R_only_fx, d_only_fx = eval_run('V88 僅多單腿（固定1500U基數）', X, base_key=None, cfg=MAIN_CFG, fixed=True)
    mc = E.merged_check(Rm, X['df'])
    print('合併部位檢查 merged_check:', mc, flush=True)
    h0_mc = all(v['減倉超量次數'] == 0 and abs(v['合併已實現'] - v['分腿毛損益']) < 0.05 for v in mc.values())
    H0 = (h0_la['mismatches'] == 0) and h0_mc

    # 最新截止 2026-11-13
    X2 = setup('2026-11-14')
    R0_lat = replay_with_swing(X2['df'], X2['fund'], base=X2['base'], base_mode=('fixed', 4000.0, 20.0), cross=False, end=LATEST)
    sw_lat = compute_4h_signals(X2['df'], N=MAIN_CFG['N'], M=MAIN_CFG['M'], k=MAIN_CFG['k'], phase=MAIN_CFG['phase'])
    Rm_lat = replay_with_swing(X2['df'], X2['fund'], base=X2['q20'], base_mode=('risk', 0.03, 5.0), swing_bars=sw_lat, swing_cfg=MAIN_CFG, cross=True, end=LATEST)
    b0_lat = brief('現行原配置(最新)', R0_lat)
    bm_lat = brief('V88 主候選(最新)', Rm_lat)
    HL = bool(bm_lat['淨利'] >= b0_lat['淨利'] and bm_lat['逐年'][2026] > 0 and bm_lat['最低權益'] >= 1000 and bm_lat['最大百分比回撤'] <= 40)
    H1 = bool(dm['G全過'] and dm['淨利'] >= BASE_NET and HL)

    summary_rows = [d0, dq, dm, d_only, d_only_fx]
    for r in summary_rows:
        print(f"  {r['版本']:<42} 淨利={r['淨利']:+7.1f} | 21={r['y2021']:+6.1f} 22={r['y2022']:+6.1f} 23={r['y2023']:+6.1f} 24={r['y2024']:+6.1f} 25={r['y2025']:+6.1f} 26={r['y2026']:+6.1f} | WR={r['勝率']}% n={r['筆數']} (多腿{r['多單腿筆數']}筆 {r['多單腿淨']:+.1f}) MDD%={r['最大百分比回撤']}% minEq={r['最低權益']} PF={r['PF']} 未過={r['未過項']}", flush=True)
    print('最新截止(2026-11-13):', b0_lat['淨利'], 'vs V88:', bm_lat['淨利'], '逐年:', bm_lat['逐年'], 'HL=', HL, flush=True)

    print('\n=== 3. H2 鄰域穩健性（6 組） ===', flush=True)
    nb_cfgs = [
        ('鄰域 N=15', dict(MAIN_CFG, N=15)),
        ('鄰域 N=30', dict(MAIN_CFG, N=30)),
        ('鄰域 k=2.5', dict(MAIN_CFG, k=2.5)),
        ('鄰域 k=3.5', dict(MAIN_CFG, k=3.5)),
        ('鄰域 risk=1.5%', dict(MAIN_CFG, risk_pct=0.015)),
        ('鄰域 risk=2.5%', dict(MAIN_CFG, risk_pct=0.025)),
    ]
    nb_rows = []
    for nm, cfg in nb_cfgs:
        _, d = eval_run(nm, X, base_key='q20', cfg=cfg)
        nb_rows.append(d)
        summary_rows.append(d)
        print(f"  {nm:<16} 淨利={d['淨利']:+7.1f} | 21={d['y2021']:+6.1f} 22={d['y2022']:+6.1f} 23={d['y2023']:+6.1f} 24={d['y2024']:+6.1f} 25={d['y2025']:+6.1f} 26={d['y2026']:+6.1f} | MDD%={d['最大百分比回撤']}% G全過={d['G全過']} ({d['未過項']})", flush=True)
    h2_y = sum(all(x[f'y{y}'] > 0 for y in range(2021, 2027)) for x in nb_rows)
    h2_a = sum(bool(x['G全過'] and x['淨利'] >= BASE_NET) for x in nb_rows)
    H2 = (h2_y >= 5) and (h2_a >= 4)
    print(f'H2={H2} (年度全正 {h2_y}/6, H1全過 {h2_a}/6)', flush=True)

    print('\n=== 4. H4 集中度（移除多單腿最大 3 筆） ===', flush=True)
    sw_tr = Rm['tr'][Rm['tr']['leg'] == 'swing']
    top3 = sw_tr.sort_values('net', ascending=False).head(3)
    _, d4 = eval_run('H4 移除多單腿前3筆', X, base_key='q20', cfg=MAIN_CFG, exclude_entries=list(top3['t_in']))
    H4 = bool(d4['多單腿淨'] > 0 and all(d4[f'y{y}'] > 0 for y in range(2021, 2027)))
    print(f"  前3筆: {top3[['t_in', 't_out', 'net']].round(1).astype(str).to_dict('records')}")
    print(f"  移除後 淨利={d4['淨利']:+.1f}, 多單腿淨={d4['多單腿淨']:+.1f}, 逐年={[d4[f'y{y}'] for y in range(2021, 2027)]}, H4={H4}", flush=True)

    print('\n=== 5. H5 固定 1500U 基數：多頭年（2021/2023/2024）增量 ===', flush=True)
    _, fq = eval_run('固定基數 V77', X, base_key='q20', cfg=None, fixed=True)
    _, fm = eval_run('固定基數 V88', X, base_key='q20', cfg=MAIN_CFG, fixed=True)
    bull_inc = {y: round(fm[f'y{y}'] - fq[f'y{y}'], 1) for y in (2021, 2023, 2024)}
    bull_sum = round(sum(bull_inc.values()), 1)
    H5 = bool(all(v >= 0 for v in bull_inc.values()) and bull_sum > 300.0 and d_only_fx['淨利'] > 0)
    print(f"  固定基數 V77={fq['淨利']:+.1f} vs V88={fm['淨利']:+.1f} | 多頭年增量(21/23/24)={bull_inc} (合計 {bull_sum:+.1f}) | 多單腿獨立固定基數={d_only_fx['淨利']:+.1f} | H5={H5}", flush=True)

    print('\n=== 6. H6 成本壓力（每邊 +5bp，來回 +10bp） ===', flush=True)
    hc_old = E.HC
    E.HC = hc_old + 0.0005
    s0 = brief('成本壓力：現行原配置', replay_with_swing(X['df'], X['fund'], base=X['base'], base_mode=('fixed', 4000.0, 20.0), cross=False))
    sw_main = compute_4h_signals(X['df'], N=MAIN_CFG['N'], M=MAIN_CFG['M'], k=MAIN_CFG['k'], phase=MAIN_CFG['phase'])
    sm = brief('成本壓力：V88 主候選', replay_with_swing(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), swing_bars=sw_main, swing_cfg=MAIN_CFG, cross=True))
    E.HC = hc_old
    H6 = bool(all(sm['逐年'][y] > 0 for y in range(2021, 2027)) and sm['淨利'] >= s0['淨利'])
    print(f"  成本壓力 現行={s0['淨利']:+.1f} vs V88={sm['淨利']:+.1f} 逐年={sm['逐年']} H6={H6}", flush=True)

    print('\n=== 7. H7 4h 相位穩健性（+1h / +2h / +3h）與 T+1h 延遲 ===', flush=True)
    ph_rows = []
    for ph in (1, 2, 3):
        cfg_p = dict(MAIN_CFG, phase=ph)
        _, dp = eval_run(f'相位 +{ph}h 組合', X, base_key='q20', cfg=cfg_p)
        _, dp_only = eval_run(f'相位 +{ph}h 單腿固定基數', X, base_key=None, cfg=cfg_p, fixed=True)
        ph_rows.append(dict(phase=ph, combo_net=dp['淨利'], combo_y_all_pos=all(dp[f'y{y}'] > 0 for y in range(2021, 2027)),
                            combo_years=[dp[f'y{y}'] for y in range(2021, 2027)], only_fx_net=dp_only['淨利'], only_n=dp_only['筆數']))
        print(f"  phase=+{ph}h: 組合={dp['淨利']:+.1f} 逐年={[dp[f'y{y}'] for y in range(2021, 2027)]} | 單腿固定={dp_only['淨利']:+.1f} ({dp_only['筆數']}筆)", flush=True)
    _, d_del = eval_run('T+1h 延遲成交組合', X, base_key='q20', cfg=MAIN_CFG, delay_h=1)
    print(f"  T+1h 延遲成交: 組合={d_del['淨利']:+.1f} 逐年={[d_del[f'y{y}'] for y in range(2021, 2027)]}", flush=True)
    H7 = bool(all(x['only_fx_net'] > 0 for x in ph_rows) and sum(x['combo_y_all_pos'] for x in ph_rows) >= 2)
    print(f'H7={H7}', flush=True)

    print('\n=== 8. H3 啟動日敏感度（34 個月初啟動日） ===', flush=True)
    sd = []
    for st in pd.date_range('2021-01-01', '2023-10-01', freq='MS'):
        en = st + pd.DateOffset(months=36) - pd.Timedelta(hours=1)
        Ra = replay_with_swing(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), swing_bars=sw_main, swing_cfg=MAIN_CFG, cross=True, start=st, end=en)
        Rc = replay_with_swing(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), cross=True, start=st, end=en)
        a = P1.quick(Ra)
        c_res = P1.quick(Rc)
        sd.append(dict(啟動日=str(st.date()), **{f'a_{k}': v for k, v in a.items()}, **{f'對照_{k}': v for k, v in c_res.items()}))
    T_sd = pd.DataFrame(sd)
    h3 = {}
    for pfx in ('a', '對照'):
        h3[pfx] = dict(
            第1年為正=round(float((T_sd[f'{pfx}_第1年'] > 0).mean() * 100), 1),
            三段全正=round(float(((T_sd[f'{pfx}_第1年'] > 0) & (T_sd[f'{pfx}_第2年'] > 0) & (T_sd[f'{pfx}_第3年'] > 0)).mean() * 100), 1),
            淨利中位=float(T_sd[f'{pfx}_淨利'].median()),
            淨利最低=float(T_sd[f'{pfx}_淨利'].min()),
            最低權益最小=float(T_sd[f'{pfx}_最低權益'].min()),
            最大回撤最大=float(T_sd[f'{pfx}_最大百分比回撤'].max()),
        )
    H3 = bool(h3['a']['第1年為正'] >= 80 and h3['a']['三段全正'] >= 70 and h3['a']['第1年為正'] > h3['對照']['第1年為正'] and h3['a']['三段全正'] > h3['對照']['三段全正'])
    print('H3=', H3, json.dumps(h3, ensure_ascii=False), flush=True)

    # 儲存結果
    Rm['tr'].to_csv(os.path.join(OUT, 'v88_main_trades.csv'), index=False)
    Rm['acc'].to_csv(os.path.join(OUT, 'v88_main_account_hourly.csv'))
    R_only_fx['tr'].to_csv(os.path.join(OUT, 'v88_swing_only_fixed_trades.csv'), index=False)
    pd.DataFrame(summary_rows).to_csv(os.path.join(OUT, 'v88_summary.csv'), index=False)
    T_sd.to_csv(os.path.join(OUT, 'v88_start_date_sensitivity.csv'), index=False)

    gates = dict(H0=H0, H1=H1, H2=H2, H3=H3, H4=H4, H5=H5, H6=H6, H7=H7, HL=HL)
    verdict = 'PASS' if all(gates.values()) else ('REJECTED' if (not H0 or not H1) else 'HISTORICAL_PASS_ROBUSTNESS_FAIL')
    out_json = dict(
        verdict=verdict,
        gates=gates,
        h0_lookahead=h0_la,
        merged_check=mc,
        main_cfg=MAIN_CFG,
        orig_net=BASE_NET,
        v77_net=dq['淨利'],
        v88_net=dm['淨利'],
        v88_years={y: dm[f'y{y}'] for y in range(2021, 2027)},
        v88_only_fixed_net=d_only_fx['淨利'],
        v88_only_fixed_years={y: d_only_fx[f'y{y}'] for y in range(2021, 2027)},
        bull_inc_fixed=bull_inc,
        h2=dict(year_all_pos=h2_y, h1_pass=h2_a),
        h3=h3,
        h4_after=dict(net=d4['淨利'], swing_net=d4['多單腿淨'], years={y: d4[f'y{y}'] for y in range(2021, 2027)}),
        h6=dict(orig=s0, v88=sm),
        h7_phases=ph_rows,
        delay_1h=dict(net=d_del['淨利'], years={y: d_del[f'y{y}'] for y in range(2021, 2027)}),
        latest=dict(orig=b0_lat, v88=bm_lat),
    )
    with open(os.path.join(OUT, 'v88_verdict.json'), 'w', encoding='utf-8') as f:
        json.dump(out_json, f, ensure_ascii=False, indent=2, default=str)

    print('\n=== FINAL V88 VERDICT ===', flush=True)
    print(json.dumps(dict(verdict=verdict, gates=gates), ensure_ascii=False), flush=True)
