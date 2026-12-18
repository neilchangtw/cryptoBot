"""V102 獨立驗算。從行情和輸出逐筆重建，不使用 V102 路徑或帳本函式。"""
from pathlib import Path
import sys
import numpy as np
import pandas as pd

project = Path(__file__).resolve().parents[2]
data = (Path(sys.argv[1]) if len(sys.argv) > 1 else project) / 'data'
out = project / 'doc/research_results/v102'
hour = pd.Timedelta(hours=1)


def read(name):
    return pd.read_csv(out / (name + '.csv'))


def check(a, b, tol=0.0001):
    np.testing.assert_allclose(a, b, rtol=0, atol=tol)


bars = pd.read_csv(data / 'ETHUSDT_1h_2020_2026.csv', parse_dates=['datetime'])
bars.index = bars.datetime + hour
prev = bars.close.shift()
tr = np.maximum(bars.high, prev) - np.minimum(bars.low, prev)
vol = (tr.rolling(14).mean() / bars.close).shift().rolling(720).median()
rank = vol.rolling(730 * 24).rank(pct=True) * 100
mark = pd.read_csv(data / 'ETHUSDT_mark_1h.csv')
mark.index = pd.to_datetime(mark.open_time_utc) + 8 * hour
fund = pd.read_csv(data / 'ETHUSDT_funding_2020_2026.csv')
fund.index = (pd.to_datetime(fund.calc_time, unit='ms') + 8 * hour).dt.round('h')
funding = fund.last_funding_rate * mark.o.reindex(fund.index).fillna(
    bars.open.shift(-1).reindex(fund.index))
cuts = read('cuts')
assert (pd.to_datetime(cuts['last']).dt.year < cuts.year).all()
assert (read('reference').mismatch == 0).all()
trades = read('trades')
trades.entry = pd.to_datetime(trades.entry)
trades.exit = pd.to_datetime(trades.exit)
summary = read('summary').query("window == 'common'").set_index('name')
months = read('monthly').query("window == 'common'")
for key, group in trades.groupby('name'):
    assert group.exit.is_monotonic_increasing
    assert (group.entry < group.exit).all()
    check(group.ep, bars.close.loc[group.entry])
    assert group.margin.isin([300] if key in 'AC' else [180, 270, 450]).all()
    if key in 'CDE':
        assert (rank.loc[group.entry] >= 20).all()
    fees = group.margin * 20 * 0.001
    check(fees, group.fee)
    for t in group.itertuples():
        side = 1 if t.side == 'L' else -1
        qty = side * t.margin * 20 / t.ep
        cost = funding.loc[t.entry + hour:t.exit].sum() * qty
        check(cost, t.funding)
        check(qty * (t.xp - t.ep) - cost - t.fee - 5, t.net)
        if t.reason == 'TP':
            last = bars.loc[t.exit]
            limit = t.target * (1 if key == 'E' else 1 + side / 10000)
            assert (last.high >= limit if side == 1 else last.low <= limit)
            check(t.xp, last.close if key == 'E' else t.target)
    pnl = group.net.to_numpy()
    eq = np.r_[0, pnl.cumsum()]
    check(summary.loc[key, 'mdd'], (np.maximum.accumulate(eq) - eq).max())
    check(summary.loc[key, 'net'], pnl.sum())
    daily = group.groupby(group.exit.dt.strftime('%Y-%m')).net.sum()
    table = months[months.name == key]
    assert len(table) == 48
    check(daily.reindex(table.month, fill_value=0), table.net)
    check(table.net.rolling(12).sum().min(), summary.loc[key, 'worst12'])
    assert table.mh.sum() == (group.reason == 'MaxHold').sum()
    check(table.mh_net.sum(), summary.loc[key, 'mh_loss'])
    print(key, len(group), round(pnl.sum(), 2))

pairs = read('tp_pairs')
check(pairs.limit_net - pairs.market_net, pairs.delta_D)
check(read('tp_matched').gap.sum(), summary.loc['D', 'net'] - summary.loc['E', 'net'])
check(read('tp_summary').delta_D.iloc[0], pairs.delta_D.sum())
assert len(read('starts')) == 5 * (37 + 10)
assert len(read('random')) == 5 * 2 * 7
assert len(read('gates')) == 12
print('逐筆成交、低波門檻、資金費、月合計、回撤及止盈差額驗算完成。')
