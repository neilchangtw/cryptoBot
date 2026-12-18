"""只用合成交易測試版本切換、資料缺口及顯示規則。"""
import csv
import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

from v103_check import (POLICY, TZ, compatible, inspect, snapshot_issues, split,
                        month_step, cusum, check, pd)

START = datetime(2026,12,1,tzinfo=TZ)
NOW = datetime(2027,2,5,11,30,tzinfo=TZ)
ROW = dict(trade_id='a', entry_time_utc8='2026-11-30 23:00:00',
           exit_time_utc8='2026-12-01 02:00:00', sub_strategy='L',
           entry_margin='180', entry_margin_mult='0.6', entry_notional='3600',
           exit_type='MaxHold', net_pnl_usd='-9', gross_pnl_usd='-5.4', commission_usd='3.6')


class MonitorTest(unittest.TestCase):
    def test_version(self):
        prior = dict(ROW, trade_id='b', entry_time_utc8='2026-11-30 22:00:00')
        kept, issues, old = split([prior,ROW],START,NOW)
        self.assertEqual((old,issues,len(kept)), (1,[],1))
        self.assertEqual(kept[0]['r'],-10)
        self.assertAlmostEqual(cusum([-10, 99, -6],14.3)[-1],20.3)

    def test_held_and_bad_rows(self):
        self.assertEqual(split([dict(ROW,exit_time_utc8='',exit_type='',net_pnl_usd='')],
                               START,NOW),([],[],0))
        for change in [dict(entry_notional=''),dict(entry_margin=200),dict(commission_usd=0),
                       dict(gross_pnl_usd=0),dict(exit_type='?'),dict(net_pnl_usd='')]:
            self.assertTrue(split([dict(ROW,**change)],START,NOW)[1])
        self.assertTrue(split([ROW,ROW],START,NOW)[1])

    def test_months(self):
        self.assertEqual(month_step(1,30,0,False,'黃'),('無新增平倉',1))
        self.assertEqual(month_step(1,30,3,True,'綠'),('當月預覽',1))
        self.assertEqual(month_step(1,30,3,False,'綠'),('綠',0))
        self.assertEqual(month_step(1,30,2,False,'紅'),('紅',2))
        self.assertEqual(month_step(0,29,2,False,'黃'),('樣本不足',0))

    def test_mh(self):
        z = pd.DataFrame(dict(reason=['MaxHold']*4+['MH-ext']*26,r=[-1.]*30))
        self.assertIsNone(check(z)['cont_hp'])
        z.loc[5,'reason'] = 'TP'
        self.assertEqual(check(z)['ratio'],.2)

    def test_snapshot(self):
        meta = dict(policy=POLICY, tp='D', continuous_warmup=18254, continuous=True,
                    intrabar_ok=True, start='a', through='b', state_at_start=True,
                    basis='commission_only')
        self.assertEqual(snapshot_issues(meta,'D','a','b'),[])
        for change in [dict(policy=dict(POLICY,base=200)), dict(tp='E'), dict(through='z'),
                       dict(continuous_warmup=17520), dict(intrabar_ok=False),dict(basis='model')]:
            self.assertTrue(snapshot_issues(dict(meta,**change),'D','a','b'))
        self.assertFalse(compatible(dict(POLICY,ct5=True)))
        self.assertTrue(snapshot_issues({},None,'a','b'))

    def test_readonly(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as temp:
            root = Path(temp)
            (root/'data_live').mkdir()
            state = dict(entry_policy=POLICY, last_bar_time='2027-02-05 10:00:00',
                         edge_health=dict(cusum=1100))
            (root/'eth_state_live.json').write_text(json.dumps(state),encoding='utf-8')
            path = root/'data_live/trades.csv'
            with path.open('w',newline='',encoding='utf-8') as file:
                w = csv.DictWriter(file,fieldnames=list(ROW))
                w.writeheader()
                w.writerow(ROW)
            self.assertEqual(inspect(root,START,None,NOW)['判讀'],'待核對')
            one = inspect(root,START,'D',NOW)
            self.assertEqual(one['判讀'],'觀察中')
            self.assertEqual(one['全歷史CUSUM'],1100)
            with path.open('a',newline='',encoding='utf-8') as file:
                w = csv.DictWriter(file,fieldnames=list(ROW))
                for i in range(29):
                    w.writerow(dict(ROW,trade_id=str(i)))
            original = path.read_bytes()
            full = inspect(root,START,'D',NOW)
            self.assertEqual(full['最近30筆']['mh'],30)
            self.assertEqual([r[-1] for r in full['月份_新增_狀態_連續有效警戒月']],[1,1,1])
            self.assertEqual(original,path.read_bytes())
            json.dumps(full,allow_nan=False)


if __name__=='__main__':
    unittest.main()
