"""V92：日線 TSMOM 雙門檻遲滯帶＋波動目標化＋平方根次線性複利只做多腿＋Q20W30 固定風險現行腿。
事前登記：doc/research_results/v92/v92_plan.md（commit a8d3a70）。
用法：.venv\\Scripts\\python.exe backtest/research/v92_run.py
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

OUT = os.path.join(C.ROOT, 'doc', 'research_results', 'v92')
os.makedirs(OUT, exist_ok=True)

LATEST = '2026-11-13 23:00'
MAIN_CFG = dict(Ls=(10, 20, 40, 60), enter_s=0.75, exit_s=0.50, g=0.30, target_vol=0.65, band=0.20, sizing='sqrt', day_offset_h=0)


def trend_basis(eq, wal, cap, mode, sizing, fixed_basis):
    if fixed_basis:
        return cap
    base_val = wal if mode == 'hold' else eq
    if sizing == 'sqrt':
        return base_val if base_val <= cap else cap * np.sqrt(base_val / cap)
    return base_val


def replay_v92(df, fund, base=None, base_mode=('fixed', 4000.0, 20.0), sleeve=None, cap=E.CAP, cross=False, start=None, end=None, fixed_basis=False):
    """與 v70_account.replay 逐字對齊，僅支援 sleeve['sizing']=='sqrt' 的平方根次線性複利。"""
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
    E_arr[0] = EW[0] = WL[0] = cap
    sizing = sleeve.get('sizing', 'linear') if sleeve else 'linear'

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

        for p in [p for p in op.values() if p['leg'] == 'base' and p['x_i'] == i]:
            close(p, i, p['x_px'], p['x_reason'])

        if i in act:
            fv = abs(act[i])
            v = int(np.sign(act[i]))
            cur = sl['s'] if sl is not None and sl['id'] in op else 0
            basis = trend_basis(eq, wal, cap, sleeve['mode'], sizing, fixed_basis)
            if v != cur:
                if cur != 0:
                    close(sl, i, c[i], 'TREND')
                    sl = None
                if v != 0:
                    q = E.rq(sleeve['g'] * fv * basis / c[i])
                    if q * c[i] >= MIN_NTL:
                        used = sum(p['mg'] for p in op.values())
                        if eq - used >= q * c[i] / sleeve['lev']:
                            sl = opn(i, 'trend', v, q, sleeve['lev'], 'TREND')
                        else:
                            skips.append(dict(t=idx[i], leg='trend', side='L' if v > 0 else 'S', 原因='可用保證金不足', 權益=round(eq, 1), 已占用=round(used, 1), 需要=round(q * c[i] / sleeve['lev'], 1)))
            elif cur != 0 and sleeve['mode'] == 'rebal':
                tgt = sleeve['g'] * fv * basis
                now = sl['q'] * c[i]
                if tgt > 0 and abs(now / tgt - 1) > sleeve['band']:
                    dq = E.rq(tgt / c[i]) - sl['q']
                    if abs(dq) * c[i] >= MIN_NTL and sl['q'] + dq > 0:
                        cost = HC * abs(dq) * c[i]
                        sl['cost'] += cost
                        eq -= cost
                        wal -= cost
                        sl['nfill'] += 1
                        if dq > 0:
                            sl['avg'] = (sl['avg'] * sl['q'] + c[i] * dq) / (sl['q'] + dq)
                        else:
                            wal += sl['s'] * (-dq) * (c[i] - sl['avg'])
                        sl['q'] += dq
                        sl['mg'] = sl['q'] * sl['avg'] / sl['lev']
                        sl['maxntl'] = max(sl['maxntl'], sl['q'] * c[i])
                        fills.append((idx[i], sl['id'], 'trend', sl['s'], dq, c[i]))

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

    tr = pd.DataFrame([{k: p.get(k) for k in ('id', 'leg', 'side', 't_in', 't_out', 'ep', 'xp', 'reason', 'ntl', 'maxntl', 'lev', 'gross', 'cost', 'fund', 'net', 'liq', 'nfill', 'snm', 'ref', 'wallet')} for p in done]).sort_values(['t_out', 't_in']).reset_index(drop=True)
    acc = pd.DataFrame(dict(equity=E_arr, equity_intrahour=EW, wallet=WL, unrealized=UP, margin=MG, notional=NT), index=idx).iloc[1:]
    acc['free'] = acc['equity'] - acc['margin']
    return dict(tr=tr, acc=acc, skips=pd.DataFrame(skips), fills=pd.DataFrame(fills, columns=['t', 'id', 'leg', 's', 'dq', 'px']), liq_acct=liq_acct, cross=cross)


def mk_sleeve(sig, g=0.30, band=0.20, sizing='sqrt'):
    return dict(sig=sig, mode='rebal', g=g, band=band, lev=5.0, delay=1, sizing=sizing)


def eval_run(name, X, base_key='q20', sleeve=None, cross=True, mode=None, fixed=False):
    kw = dict(cross=cross, fixed_basis=fixed)
    if base_key:
        kw.update(base=X[base_key], base_mode=mode or ('risk', 0.03, 5.0))
    if sleeve:
        kw.update(sleeve=sleeve)
    R = replay_v92(X['df'], X['fund'], **kw)
    R['tr'] = RC.tag(R['tr'], X['st'])
    d = E.summary(name, R, X['df'])
    G = RN.gates(d)
    d['G全過'] = all(G.values())
    d['未過項'] = '、'.join(k for k, v in G.items() if not v)
    t = R['tr']
    tr_t = t[t['leg'] == 'trend']
    bs_t = t[t['leg'] == 'base']
    mx, c4 = R71.sstats(t) if len(t) else (0, 0)
    pos_sum = t[t['net'] > 0]['net'].sum() if len(t) else 0.0
    neg_sum = -t[t['net'] < 0]['net'].sum() if len(t) else 0.0
    d.update(
        多單腿段數=len(tr_t),
        多單腿勝率=round(float((tr_t['net'] > 0).mean() * 100), 2) if len(tr_t) else None,
        多單腿淨=round(float(tr_t['net'].sum()), 1) if len(tr_t) else 0.0,
        多單腿成交次數=int(tr_t['nfill'].sum() + len(tr_t)) if len(tr_t) else 0,
        現行腿淨=round(float(bs_t['net'].sum()), 1) if len(bs_t) else 0.0,
        連敗4以上段數=c4,
        PF=round(float(pos_sum / neg_sum), 2) if neg_sum > 0 else None,
    )
    return R, d


if __name__ == '__main__':
    print('=== 1. 資料載入、零前視稽核與 V70 引擎對帳 ===', flush=True)
    X = R89.setup('2026-11-01')
    h0_la = R91.audit_zero_lookahead(X['df'], MAIN_CFG, seed=92)
    print('H0 零前視截斷稽核:', h0_la, flush=True)

    sig_main = R91.tsmom_hysteresis_sig(X['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'], exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'], day_offset_h=MAIN_CFG['day_offset_h'])

    # 引擎對帳（linear 模式與 v70_account.replay 逐位元一致）
    R_ref_lin = E.replay(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), sleeve=R89.mk_sleeve(sig_main, g=0.25, band=0.20), cross=True)
    R_chk_lin = replay_v92(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), sleeve=mk_sleeve(sig_main, g=0.25, band=0.20, sizing='linear'), cross=True)
    diff_lin = abs(float(R_ref_lin['acc']['equity'].iloc[-1] - R_chk_lin['acc']['equity'].iloc[-1]))
    print(f'引擎對帳 diff_linear={diff_lin:.10f}', flush=True)
    assert diff_lin < 1e-8

    R0, d0 = eval_run('現行原配置', X, base_key='base', sleeve=None, cross=False, mode=('fixed', 4000.0, 20.0))
    Rq, dq = eval_run('Q20W30＋固定風險(V77)', X, base_key='q20', sleeve=None, cross=True)
    BASE_NET = d0['淨利']

    sl_main = mk_sleeve(sig_main, g=MAIN_CFG['g'], band=MAIN_CFG['band'], sizing=MAIN_CFG['sizing'])

    print('\n=== 2. V92 主候選與獨立多單腿 ===', flush=True)
    Rm, dm = eval_run('V92 主候選（遲滯帶+Sqrt複利, g=0.30）', X, base_key='q20', sleeve=sl_main)
    R_only, d_only = eval_run('V92 僅多單腿（Sqrt複利）', X, base_key=None, sleeve=sl_main)
    R_only_fx, d_only_fx = eval_run('V92 僅多單腿（固定1500U基數）', X, base_key=None, sleeve=sl_main, fixed=True)
    mc = E.merged_check(Rm, X['df'])
    print('合併部位檢查 merged_check:', mc, flush=True)
    h0_mc = all(v['減倉超量次數'] == 0 and abs(v['合併已實現'] - v['分腿毛損益']) < 0.05 for v in mc.values())
    H0 = (h0_la['mismatches'] == 0) and h0_mc and (diff_lin < 1e-8)

    # 最新截止 2026-11-13
    X2 = R89.setup('2026-11-14')
    sig_lat = R91.tsmom_hysteresis_sig(X2['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'], exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'], day_offset_h=MAIN_CFG['day_offset_h'])
    R0_lat = replay_v92(X2['df'], X2['fund'], base=X2['base'], base_mode=('fixed', 4000.0, 20.0), cross=False, end=LATEST)
    Rm_lat = replay_v92(X2['df'], X2['fund'], base=X2['q20'], base_mode=('risk', 0.03, 5.0), sleeve=mk_sleeve(sig_lat, g=MAIN_CFG['g'], band=MAIN_CFG['band'], sizing=MAIN_CFG['sizing']), cross=True, end=LATEST)
    b0_lat = R89.brief('現行原配置(最新)', R0_lat)
    bm_lat = R89.brief('V92 主候選(最新)', Rm_lat)
    HL = bool(bm_lat['淨利'] >= b0_lat['淨利'] and bm_lat['逐年'][2026] > 0 and bm_lat['最低權益'] >= 1000 and bm_lat['最大百分比回撤'] <= 40)
    H1 = bool(dm['G全過'] and dm['淨利'] >= BASE_NET and HL)

    summary_rows = [d0, dq, dm, d_only, d_only_fx]
    for r in summary_rows:
        print(f"  {r['版本']:<38} 淨利={r['淨利']:+7.1f} | 21={r['y2021']:+6.1f} 22={r['y2022']:+6.1f} 23={r['y2023']:+6.1f} 24={r['y2024']:+6.1f} 25={r['y2025']:+6.1f} 26={r['y2026']:+6.1f} | WR={r['勝率']}% n={r['筆數']} (多腿{r['多單腿段數']}段 WR={r['多單腿勝率']}% {r['多單腿淨']:+.1f}) MDD%={r['最大百分比回撤']}% minEq={r['最低權益']} PF={r['PF']} 未過={r['未過項']}", flush=True)
    print('最新截止(2026-11-13): 現行', b0_lat['淨利'], 'vs V92', bm_lat['淨利'], '逐年:', bm_lat['逐年'], 'HL=', HL, flush=True)

    print('\n=== 3. H2 鄰域穩健性（6 組） ===', flush=True)
    nb_specs = [
        ('鄰域 Ls=(7,14,28,56)', dict(MAIN_CFG, Ls=(7, 14, 28, 56))),
        ('鄰域 Ls=(15,30,60,90)', dict(MAIN_CFG, Ls=(15, 30, 60, 90))),
        ('鄰域 g=0.25', dict(MAIN_CFG, g=0.25)),
        ('鄰域 g=0.35', dict(MAIN_CFG, g=0.35)),
        ('鄰域 target_vol=0.50', dict(MAIN_CFG, target_vol=0.50)),
        ('鄰域 target_vol=0.80', dict(MAIN_CFG, target_vol=0.80)),
    ]
    nb_rows = []
    for nm, cfg in nb_specs:
        sg = R91.tsmom_hysteresis_sig(X['df'], Ls=cfg['Ls'], enter_s=cfg['enter_s'], exit_s=cfg['exit_s'], target_vol=cfg['target_vol'], day_offset_h=cfg['day_offset_h'])
        _, d = eval_run(nm, X, base_key='q20', sleeve=mk_sleeve(sg, g=cfg['g'], band=cfg['band'], sizing=cfg['sizing']))
        nb_rows.append(d)
        summary_rows.append(d)
        print(f"  {nm:<22} 淨利={d['淨利']:+7.1f} | 21={d['y2021']:+6.1f} 22={d['y2022']:+6.1f} 23={d['y2023']:+6.1f} 24={d['y2024']:+6.1f} 25={d['y2025']:+6.1f} 26={d['y2026']:+6.1f} | MDD%={d['最大百分比回撤']}% G全過={d['G全過']} ({d['未過項']})", flush=True)
    h2_y = sum(all(x[f'y{y}'] > 0 for y in range(2021, 2027)) for x in nb_rows)
    h2_a = sum(bool(x['G全過'] and x['淨利'] >= BASE_NET) for x in nb_rows)
    H2 = (h2_y >= 5) and (h2_a >= 4)
    print(f'H2={H2} (年度全正 {h2_y}/6, H1全過 {h2_a}/6)', flush=True)

    print('\n=== 4. H4 集中度（移除多單腿最大 3 段） ===', flush=True)
    tr_df = Rm['tr'][Rm['tr']['leg'] == 'trend']
    top3 = tr_df.sort_values('net', ascending=False).head(3)
    sig_h4 = sig_main.copy()
    for r in top3.itertuples():
        t0 = r.t_in - pd.Timedelta(hours=1)
        t1 = r.t_out - pd.Timedelta(hours=1)
        sig_h4[(sig_h4.index >= t0) & (sig_h4.index <= t1)] = 0.0
    _, d4 = eval_run('H4 移除多單腿前3段', X, base_key='q20', sleeve=mk_sleeve(sig_h4, g=MAIN_CFG['g'], band=MAIN_CFG['band'], sizing=MAIN_CFG['sizing']))
    H4 = bool(d4['多單腿淨'] > 0 and all(d4[f'y{y}'] > 0 for y in range(2021, 2027)))
    print(f"  前3段: {top3[['t_in', 't_out', 'net']].round(1).astype(str).to_dict('records')}")
    print(f"  總段數={len(tr_df)}, 移除後 淨利={d4['淨利']:+.1f}, 多單腿淨={d4['多單腿淨']:+.1f}, 逐年={[d4[f'y{y}'] for y in range(2021, 2027)]}, H4={H4}", flush=True)

    print('\n=== 5. H5 固定 1500U 基數：多頭年（2021/2023/2024）增量 ===', flush=True)
    _, fq = eval_run('固定基數 V77', X, base_key='q20', sleeve=None, fixed=True)
    _, fm = eval_run('固定基數 V92', X, base_key='q20', sleeve=sl_main, fixed=True)
    bull_inc = {y: round(fm[f'y{y}'] - fq[f'y{y}'], 1) for y in (2021, 2023, 2024)}
    bull_sum = round(sum(bull_inc.values()), 1)
    H5 = bool(all(v >= 0 for v in bull_inc.values()) and bull_sum > 300.0 and d_only_fx['淨利'] > 0)
    print(f"  固定基數 V77={fq['淨利']:+.1f} vs V92={fm['淨利']:+.1f} | 多頭年增量(21/23/24)={bull_inc} (合計 {bull_sum:+.1f}) | 單腿固定={d_only_fx['淨利']:+.1f} | H5={H5}", flush=True)

    print('\n=== 6. H6 成本壓力（每邊 +5bp，來回 +10bp） ===', flush=True)
    hc_old = E.HC
    E.HC = hc_old + 0.0005
    s0 = R89.brief('成本壓力：現行原配置', replay_v92(X['df'], X['fund'], base=X['base'], base_mode=('fixed', 4000.0, 20.0), cross=False))
    sm = R89.brief('成本壓力：V92 主候選', replay_v92(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), sleeve=sl_main, cross=True))
    E.HC = hc_old
    H6 = bool(all(sm['逐年'][y] > 0 for y in range(2021, 2027)) and sm['淨利'] >= s0['淨利'])
    print(f"  成本壓力 現行={s0['淨利']:+.1f} vs V92={sm['淨利']:+.1f} 逐年={sm['逐年']} H6={H6}", flush=True)

    print('\n=== 7. H7 日線切點偏移穩健性（UTC 08:00 / UTC 16:00） ===', flush=True)
    ph_rows = []
    for off in (8, 16):
        sg_o = R91.tsmom_hysteresis_sig(X['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'], exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'], day_offset_h=off)
        sl_o = mk_sleeve(sg_o, g=MAIN_CFG['g'], band=MAIN_CFG['band'], sizing=MAIN_CFG['sizing'])
        _, dp = eval_run(f'日切 UTC+{off:02d} 組合', X, base_key='q20', sleeve=sl_o)
        _, dp_only = eval_run(f'日切 UTC+{off:02d} 單腿固定', X, base_key=None, sleeve=sl_o, fixed=True)
        ph_rows.append(dict(offset_h=off, combo_net=dp['淨利'], combo_y_all_pos=all(dp[f'y{y}'] > 0 for y in range(2021, 2027)),
                            combo_years=[dp[f'y{y}'] for y in range(2021, 2027)], only_fx_net=dp_only['淨利'], only_n=dp_only['筆數']))
        print(f"  UTC+{off:02d}: 組合={dp['淨利']:+.1f} 逐年={[dp[f'y{y}'] for y in range(2021, 2027)]} | 單腿固定={dp_only['淨利']:+.1f} ({dp_only['筆數']}段)", flush=True)
    H7 = bool(all(x['only_fx_net'] > 0 for x in ph_rows) and all(x['combo_y_all_pos'] for x in ph_rows))
    print(f'H7={H7}', flush=True)

    print('\n=== 8. H3 啟動日敏感度（34 個月初啟動日，啟動日空手重起狀態機） ===', flush=True)
    sd = []
    for st in pd.date_range('2021-01-01', '2023-10-01', freq='MS'):
        en = st + pd.DateOffset(months=36) - pd.Timedelta(hours=1)
        sg_st = R91.tsmom_hysteresis_sig(X['df'], Ls=MAIN_CFG['Ls'], enter_s=MAIN_CFG['enter_s'], exit_s=MAIN_CFG['exit_s'], target_vol=MAIN_CFG['target_vol'], day_offset_h=MAIN_CFG['day_offset_h'], start_flat_at=st)
        Ra = replay_v92(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), sleeve=mk_sleeve(sg_st, g=MAIN_CFG['g'], band=MAIN_CFG['band'], sizing=MAIN_CFG['sizing']), cross=True, start=st, end=en)
        Rc = replay_v92(X['df'], X['fund'], base=X['q20'], base_mode=('risk', 0.03, 5.0), cross=True, start=st, end=en)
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
    Rm['tr'].to_csv(os.path.join(OUT, 'v92_main_trades.csv'), index=False)
    R_only_fx['tr'].to_csv(os.path.join(OUT, 'v92_trend_only_fixed_trades.csv'), index=False)
    pd.DataFrame(summary_rows).to_csv(os.path.join(OUT, 'v92_summary.csv'), index=False)
    T_sd.to_csv(os.path.join(OUT, 'v92_start_date_sensitivity.csv'), index=False)

    gates = dict(H0=H0, H1=H1, H2=H2, H3=H3, H4=H4, H5=H5, H6=H6, H7=H7, HL=HL)
    verdict = 'PASS' if all(gates.values()) else ('REJECTED' if (not H0 or not H1) else 'HISTORICAL_PASS_ROBUSTNESS_FAIL')
    out_json = dict(
        verdict=verdict,
        gates=gates,
        h0_lookahead=h0_la,
        diff_linear=diff_lin,
        merged_check=mc,
        main_cfg=MAIN_CFG,
        orig_net=BASE_NET,
        v77_net=dq['淨利'],
        v92_net=dm['淨利'],
        v92_years={y: dm[f'y{y}'] for y in range(2021, 2027)},
        v92_only_fixed_net=d_only_fx['淨利'],
        v92_only_fixed_years={y: d_only_fx[f'y{y}'] for y in range(2021, 2027)},
        bull_inc_fixed=bull_inc,
        h2=dict(year_all_pos=h2_y, h1_pass=h2_a),
        h3=h3,
        h4_after=dict(net=d4['淨利'], trend_net=d4['多單腿淨'], years={y: d4[f'y{y}'] for y in range(2021, 2027)}),
        h6=dict(orig=s0, v92=sm),
        h7_offsets=ph_rows,
        latest=dict(orig=b0_lat, v92=bm_lat),
    )
    with open(os.path.join(OUT, 'v92_verdict.json'), 'w', encoding='utf-8') as f:
        json.dump(out_json, f, ensure_ascii=False, indent=2, default=str)

    print('\n=== FINAL V92 VERDICT ===', flush=True)
    print(json.dumps(dict(verdict=verdict, gates=gates), ensure_ascii=False), flush=True)
