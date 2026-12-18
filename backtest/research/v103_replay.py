"""離線重播十二月策略。只寫研究目錄，不載入實盤執行器。"""
import os
import sys
from pathlib import Path
from hashlib import sha256

import pandas as pd
import numpy as np

ROOT = Path(__file__).resolve().parents[2]
OUT = ROOT / 'doc/research_results/v103'
sys.path.insert(0, str(ROOT))
os.environ.update(MARGIN_PER_TRADE='300', LEVERAGE='20', GK_MARGIN_ENABLED='Y',
                  Q20W30_ENABLED='Y', CT5_ENABLED='N', GK_MARGIN_MULT_L='0.6,0.9,1.5',
                  GK_MARGIN_MULT_S='1.5,0.9,0.6')
import strategy as st
from entry_overlays import market_series, entry_multiplier
from v103_monitor import analyse


def inputs(root):
    checks = pd.read_csv(OUT.parent / 'v98/sources.csv')
    for name, digest in checks.itertuples(index=False, name=None):
        if name.startswith(('data/ETHUSDT_1h_', 'data/ETHUSDT_15m_')):
            assert sha256((root / name).read_bytes()).hexdigest() == digest
    bars = pd.read_csv(root / 'data/ETHUSDT_1h_2020_2026.csv', parse_dates=['datetime'])
    small = pd.read_csv(root / 'data/ETHUSDT_15m_2020_2026.csv.gz', parse_dates=['datetime'])
    assert bars.datetime.diff().dropna().eq(pd.Timedelta(hours=1)).all()
    assert small.datetime.diff().dropna().eq(pd.Timedelta(minutes=15)).all()
    assert (small.datetime[::4].values == bars.datetime.values).all()
    assert st.MARGIN == 300 and st.LEVERAGE == 20 and st.Q20W30_ENABLED and not st.CT5_ENABLED
    assert st.GK_MARGIN_ENABLED and st.GK_MARGIN_CUTS == {'L': (7.766667, 17.2), 'S': (11.1, 24.2)}
    assert list(st.GK_MARGIN_MULT['L']) == [.6, .9, 1.5]
    assert list(st.GK_MARGIN_MULT['S']) == [1.5, .9, .6]
    ind = st.compute_indicators(bars)
    market = market_series(bars, ct5=False, q20w30=True)
    assert market[17519].vol_rank is None
    return ind, market, small.high.values, small.low.values


def simulate(data, pre, buffer, annual):
    ind, market, high15, low15 = data
    close, hi, lo = (ind[x].values for x in ('close','high','low'))
    time = pd.DatetimeIndex(ind.datetime) + pd.Timedelta(hours=1)
    cuts = pd.read_csv(OUT.parent / 'v102/cuts.csv').set_index(['year','side'])
    positions, previous, trades = {}, {}, []
    day = month = None
    losses = cooldown = 0
    signals = {'L': st.evaluate_long_signal, 'S': st.evaluate_short_signal}
    exits = {'L': st.check_exit_long, 'S': st.check_exit_short}
    trigger = (ind.breakout_long | ind.breakout_short).values
    for i in range(time.get_loc('2022-11-01 00:00'), time.get_loc('2026-11-01 00:00')):
        bar = ind.datetime.iat[i]
        if bar.month != month:
            month, counts, pnl = bar.month, dict(L=0, S=0), dict(L=0., S=0.)
        if bar.date() != day:
            day, daily = bar.date(), 0.
        for side in 'LS':
            if side not in positions:
                continue
            t = positions[side]
            entry, price, sign = t['i'], t['ep'], t['sign']
            reason = None
            if pre:
                for u in range(i*4, i*4+4):
                    if (low15[u] <= t['sn'] if sign == 1 else high15[u] >= t['sn']):
                        break
                    if (high15[u] >= t['tp']*1.0001 if sign == 1 else low15[u] <= t['tp']*.9999):
                        reason, px = 'TP', t['tp']
                        break
            if not reason:
                res = exits[side](price, entry, i, hi[i], lo[i], close[i], bool(t['ext']),
                                  t['ext'], entry_regime=t['regime'], allow_tp=not pre, **t['args'])
                if not res['exit']:
                    if res['start_extension']:
                        t['ext'] = i
                    if side == 'L':
                        t['args'] = dict(running_mfe=res['running_mfe'], mh_reduced=res['mh_reduced'])
                    continue
                reason = res['reason']
                px = res['exit_price'] if reason == 'SafeNet' else close[i]
            ntl = t['margin'] * st.LEVERAGE
            raw = ntl * (sign * (px - price) / price - .001) - buffer
            trades.append(dict(entry=time[entry], exit=time[i], side=side, ep=price, xp=px,
                               margin=t['margin'], reason=reason, raw=raw, r=raw*4000/ntl))
            daily += raw
            pnl[side] += raw
            previous[side] = i
            del positions[side]
            losses = losses + 1 if raw < 0 else 0
            if losses >= st.CONSEC_LOSS_PAUSE:
                cooldown = i + st.CONSEC_LOSS_COOLDOWN
        if not trigger[i] or daily <= st.DAILY_LOSS_LIMIT or i < cooldown:
            continue
        for side in 'LS':
            sig = signals[side](ind, i, positions, previous, i, pnl[side], counts[side])
            if not sig:
                continue
            gk = sig['indicators']['gk_pctile' if side == 'L' else 'gk_pctile_s']
            size = st.gk_margin_mult(side, gk)
            if annual:
                split = cuts.loc[time[i].year, side]
                size = split.low if gk < split.q1 else split.mid if gk < split.q2 else split.high
            mult, blocked = entry_multiplier(side, size, market[i], ct5=False, q20w30=True)
            if blocked:
                continue
            assert side not in positions
            reg = st.classify_regime(ind.sma_slope.iat[i])
            sign = 1 if side == 'L' else -1
            tp = st.get_l_tp(reg) if sign == 1 else st.S_TP_PCT
            sn = st.L_SAFENET_PCT if sign == 1 else st.S_SAFENET_PCT
            positions[side] = dict(i=i, sub_strategy=side, sign=sign, margin=300*mult, ep=close[i],
                                   sn=close[i]*(1-sign*sn), tp=close[i]*(1+sign*tp), regime=reg,
                                   ext=0, args={})
            counts[side] += 1
    assert not positions
    return pd.DataFrame(trades)


def run(root):
    data = inputs(root)
    ref = pd.read_csv(OUT.parent/'v102/trades.csv', parse_dates=['entry','exit'])
    ledgers = {}
    for name in ('D', 'E'):
        for label, buffer, annual in [('年度',5,True), ('現行',5,False), ('無緩衝',0,False)]:
            frame = simulate(data, name == 'D', buffer, annual)
            if annual:
                prior = ref[ref.name == name].reset_index(drop=True)
                for col in ['entry','exit','side','reason','margin']:
                    assert frame[col].eq(prior[col]).all(), (name, col)
                np.testing.assert_allclose(frame.raw, prior.net+prior.funding, atol=.0001)
            ledgers[name+'_'+label] = frame
            print(name, label, len(frame), round(frame.r.mean(),2), flush=True)
    analyse(ledgers, OUT)


if __name__ == '__main__':
    run(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT)
