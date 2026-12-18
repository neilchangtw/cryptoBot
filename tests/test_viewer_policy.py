"""合成資料，無需交易所或實盤連線。"""
import csv
import json
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import viewer_policy as p
import vps_viewer as v

NOW = datetime(2026,12,18,11,35,tzinfo=p.TZ)
STATE = dict(last_bar_time="2026-12-18 10:00:00", entry_policy=p.EXPECTED,
             edge_health=dict(cusum=1344.63))
ROW = dict(trade_id="t", entry_time_utc8="2026-12-04 04:00:00",
           exit_time_utc8="2026-12-04 09:00:00", exit_type="MaxHold", sub_strategy="S",
           entry_margin=180, entry_margin_mult=.6, entry_notional=3600, gross_pnl_usd=-6.4,
           net_pnl_usd=-10, commission_usd=3.6, mae_pct=-1, mfe_pct=.5)
META = dict(version=p.VERSION, policy=p.EXPECTED, start=p.START, through="2026-12-18 11:00:00",
            initial_state="live_before_switch", warmup=18254, intrabar_ok=True,
            basis="commission_only",tp="limit",rows=[ROW])


class PolicyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root/".env").write_text("PREPLACE_TP_LIMIT=true",encoding="utf-8")
        state = self.root/"state.json"
        state.write_text(json.dumps(STATE),encoding="utf-8")
        self.backtest = self.root/"old.csv"
        self.meta = self.root/p.SNAPSHOT
        self.meta.write_text(json.dumps(META),encoding="utf-8")
        pat = patch.multiple(v, LIVE_DIR=self.root, STATE_PATH=state, INSTANCE_DIR=self.root,
                             _utcnow=lambda: NOW)
        pat.start()
        self.addCleanup(pat.stop)
        env = patch.dict("os.environ",{"VIEWER_BACKTEST_PATH":str(self.backtest)})
        env.start()
        self.addCleanup(env.stop)
        self.store = v.DataStore(allow_network=False)
        self.write([ROW],self.backtest)
        self.write([ROW])

    def write(self,rows,path=None):
        with (path or self.root/"trades.csv").open("w",encoding="utf-8",newline="") as fh:
            writer = csv.DictWriter(fh,fieldnames=list(ROW))
            writer.writeheader()
            writer.writerows(rows)

    def compare(self):
        return self.store.analysis(source="live",start_date="2026-12-04",
                                   end_date="2026-12-04")["comparison"]

    def test_current_filter_entry_instead_of_exit(self):
        prev = dict(ROW, trade_id="before", entry_time_utc8="2026-11-30 22:00:00",
                    exit_time_utc8="2026-12-01 03:00:00")
        self.write([prev, ROW])
        self.store.klines = lambda *args: []
        dates = dict(start_date="2026-12-01", end_date="2026-12-04")
        for method, key in ((self.store.data, "stats"), (self.store.analysis, "summary")):
            self.assertEqual(method(**dates)[key]["trades"], 2)
            self.assertEqual(method(**dates, current_only=True)[key]["trades"], 1)
            self.assertEqual(method(**dates, current_only=True, side="L")[key]["trades"], 0)

    def test_mh_windows_and_sizing(self):
        self.write([dict(ROW, trade_id=str(i), exit_type=reason)
                    for i,reason in enumerate(["MaxHold"]*10+["MH-ext","TP"])])
        m = self.store.edge()["policy"]
        self.assertEqual(m["mh_longest"],10)
        self.assertEqual(m["mh_extended"],1)
        self.assertEqual(m["mh_windows"][0],dict(count=10,size=10,mh=8))
        self.assertEqual(m["mh_windows"][2]["count"],12)
        self.assertEqual(m["n1"]["actual"],-120)
        self.assertEqual(m["n1"]["fixed"],-200)
        self.assertEqual(m["n1"]["delta"],80)

    def test_fees_and_exclusion(self):
        self.write([dict(ROW,commission_usd=1,gross_pnl_usd=-9),
                    dict(ROW,trade_id="bad",entry_margin_mult=None)])
        m = self.store.edge()["policy"]
        self.assertEqual(m["low_fee"],1)
        self.assertEqual(m["fee_review"][0]["id"],"t")
        self.assertEqual(m["n1"]["excluded"],1)
        self.assertEqual(m["n1"]["count"],1)
        self.assertEqual(m["n1"]["groups"][0]["mh"],1)

    def test_no_mixed_versions(self):
        old = dict(ROW, entry_time_utc8="2026-11-30 22:00:00",exit_time_utc8="2026-12-01 05:00:00")
        self.write([dict(old,trade_id=str(i)) for i in range(24)]
                   + [dict(ROW,trade_id="d"+str(i)) for i in range(6)])
        x = self.store.edge()
        self.assertEqual(x["v29"]["level"],"red")
        self.assertIsNone(x["current"])
        self.assertEqual(x["policy"]["total"]["count"],6)
        self.assertEqual(x["policy"]["sides"]["S"]["mh_net"],-60)
        self.assertEqual(x["policy"]["issues"],[])
        self.assertEqual(x["monthly"][-1]["closed_in_month"],6)
        self.assertEqual(x["non_green_streak"],0)
        self.assertIsNone(self.store._rolling_metrics("live")["d5"]["rolling_mfe"])

    def test_archived_months_are_fixed_and_do_not_set_current_alert(self):
        def old(month, i):
            return dict(ROW, trade_id=f"{month}-{i}",
                        entry_time_utc8=f"2026-{month:02d}-02 01:00:00",
                        exit_time_utc8=f"2026-{month:02d}-02 06:00:00")
        self.write([old(m,i) for m in [6,8,9,10,11] for i in range(10)] + [ROW])
        x = self.store.edge()
        history = x["legacy_monthly"]
        self.assertEqual([r["month"] for r in history], [f"2026-{i:02d}" for i in range(6,12)])
        self.assertEqual(history[0]["sample"],10)
        self.assertEqual(history[1]["closed_in_month"],0)
        self.assertIsNone(history[1]["light"])
        self.assertEqual(history[-1]["sample"],30)
        self.assertEqual(history[-1]["closed_in_month"],10)
        self.assertEqual(history[-1]["light"],"red")
        self.assertEqual(len(history[-1]["items"]),3)
        self.assertEqual(x["non_green_streak"],0)
        self.assertEqual(x["policy"]["total"]["count"],1)
        self.assertIsNone(x["monthly"][-1]["light"])
        self.assertEqual(self.store.edge("backtest")["legacy_monthly"],[])
        with patch.object(v,"_utcnow",return_value=NOW.replace(year=2027,month=4)):
            self.assertEqual(self.store.edge()["legacy_monthly"],history)

    def test_maxhold_loss_note_excludes_wins_flat_and_other_exits(self):
        self.write([ROW,dict(ROW,trade_id="win",net_pnl_usd=15,gross_pnl_usd=18.6),
                    dict(ROW,trade_id="flat",net_pnl_usd=0,gross_pnl_usd=3.6),
                    dict(ROW,trade_id="loss",exit_type="SafeNet")])
        t = self.store.edge()["policy"]["total"]
        self.assertEqual((t["wins"],t["losses"],t["mh"],t["mh_net"]),(1,2,3,5))
        self.assertEqual((t["mh_losses"],t["mh_loss_net"]),(1,-10))

    def test_month_freeze(self):
        rows = [dict(exit_time_display="2026-12-10 01:00")]*30
        rows += [dict(exit_time_display="2027-02-10 01:00"),dict(exit_time_display="2027-03-10 01:00")]
        def check(part):
            return dict(overall_light="yellow",overall_hp=35,avg_pnl_200u=5)
        months,count = p.months(rows,NOW.replace(year=2027,month=3),check)
        self.assertEqual(count,2)
        self.assertEqual(months[-3]["status"],"無平倉")
        self.assertEqual(months[-1]["status"],"預覽")

    def test_complete_window(self):
        self.write([dict(ROW,trade_id=str(i)) for i in range(30)])
        x = self.store.edge()
        self.assertEqual(x["current"]["trades"],30)
        self.assertEqual(x["policy"]["sample"],20)
        self.assertEqual(x["policy"]["mae"],-1)
        self.assertTrue(x["policy"]["ready"])
        json.dumps(x,allow_nan=False)

    def test_snapshot_overrides_old_and_reloads(self):
        c = self.compare()
        self.assertEqual(c["policy_issues"],[])
        self.assertEqual(c["backtest"]["trades"],1)
        self.assertEqual(c["matched_pnl_gap"],0)
        self.meta.unlink()
        c = self.compare()
        self.assertTrue(c["policy_issues"])
        self.assertIsNone(c["matched_pnl_gap"])
        self.assertEqual(c["backtest"]["trades"],0)

    def test_bad_snapshot(self):
        for change in [dict(policy=dict(p.EXPECTED,base=200)),dict(tp="market"),
                       dict(through="2026-12-18 09:00:00"),dict(warmup=17520),
                       dict(intrabar_ok=False),dict(initial_state=None)]:
            self.assertTrue(p.snapshot_error(dict(META,**change),STATE,NOW))

    def test_fee_and_size_gate(self):
        self.write([dict(ROW,commission_usd=1.8,gross_pnl_usd=-8.2)])
        self.assertEqual(self.store.edge()["policy"]["low_fee"],1)
        self.assertIsNone(self.compare()["matched_pnl_gap"])
        self.assertTrue(p.runtime(dict(STATE,entry_policy={}),self.root,NOW))
        self.assertTrue(p.runtime(STATE,self.root,NOW+timedelta(hours=4)))


if __name__ == "__main__":
    unittest.main()
