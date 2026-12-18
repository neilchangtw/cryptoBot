"""唯讀的版本分流原型。以 --instance 指定實例，只輸出匯總，不讀金鑰、不連網。"""
from pathlib import Path
import sys
import argparse
import csv
import json
import math
from datetime import datetime, timedelta, timezone

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import vps_viewer as viewer
import pandas as pd
from v103_monitor import check, month_step, cusum

POLICY = dict(enabled=True, base=300, leverage=20, q20w30=True, ct5=False,
              daily_loss_limit=-300, monthly_loss_caps={'L': -112.5, 'S': -225},
              tiers={'L': dict(cuts=[7.766667,17.2], mults=[.6,.9,1.5]),
                     'S': dict(cuts=[11.1,24.2], mults=[1.5,.9,.6])})
TZ = timezone(timedelta(hours=8))


def compatible(actual):
    return isinstance(actual,dict) and all(actual.get(k)==v for k,v in POLICY.items())


def snapshot_issues(meta, tp, start, last):
    """未來快照需附上版本及可比範圍。舊快照沒有這些欄位，只能當背景參考。"""
    errors = []
    if not compatible(meta.get('policy')):
        errors.append('進場設定')
    if tp not in ('D','E') or meta.get('tp') != tp:
        errors.append('止盈模式')
    if (meta.get('continuous_warmup',0) < 18254 or not meta.get('continuous')
            or not meta.get('intrabar_ok') and tp == 'D'):
        errors.append('行情或暖機')
    if (meta.get('start')!=start or meta.get('through')!=last or not meta.get('state_at_start')):
        errors.append('區間或初始狀態')
    if meta.get('basis')!='commission_only':
        errors.append('費用口徑')
    return errors


def numeric(a):
    try:
        return math.isfinite(float(a))
    except (TypeError, ValueError):
        return False


def split(rows, start, now):
    kept, issues, old = [], [], 0
    seen = set()
    for i, raw in enumerate(rows):
        row = viewer._trade_row(raw, i)
        if not row:
            issues.append('時間缺漏')
            continue
        if not raw.get('exit_time_utc8') and not raw.get('exit_dt'):
            if raw.get('exit_type') or raw.get('net_pnl_usd'):
                issues.append('缺平倉時間')
            continue
        if not row['closed']:
            issues.append('平倉紀錄不完整')
            continue
        entry = datetime.fromisoformat(row['entry_time_utc']).astimezone(TZ)
        exit_at = datetime.fromisoformat(row['exit_time_utc']).astimezone(TZ)
        if exit_at > now:
            continue
        if entry < start:
            old += 1
            continue
        if exit_at < entry or row['id'] in seen:
            issues.append('時序或重複')
            continue
        seen.add(row['id'])
        n, m, mult = (row[k] for k in ['entry_notional','entry_margin','entry_margin_mult'])
        if (row['side'] not in ('L','S') or mult not in (.6,.9,1.5) or m!=300*mult
                or not numeric(n) or n <= 0 or abs(n/(20*m)-1) > .01):
            issues.append('進場金額或版本待查')
            continue
        fee = raw.get('commission_usd')
        if (not all(numeric(x) for x in [fee,row['pnl'],row['gross_pnl']]) or float(fee)<=0
                or abs(row['gross_pnl']-float(fee)-row['pnl'])>.001):
            issues.append('費用待核')
            continue
        if viewer._exit_code(row['exit_reason']) not in ('TP','MH','MHx','MFE','SN','BE'):
            issues.append('未知出場')
            continue
        kept.append(dict(exit=exit_at,reason=row['exit_reason'],r=row['pnl']*4000/n,
                         mfe=row['mfe_pct'],mae=row['mae_pct'],
                         fee_bp=float(fee)*10000/n, actual=row['pnl'],side=row['side']))
    return sorted(kept,key=lambda x:x['exit']), issues, old


def inspect(instance, start, tp, now):
    state = json.loads((instance/'eth_state_live.json').read_text(encoding='utf-8-sig'))
    with (instance/'data_live/trades.csv').open(encoding='utf-8-sig',newline='') as fh:
        rows, issues, prior = split(csv.DictReader(fh),start,now)
    if not compatible(state.get('entry_policy')):
        issues.append('載入政策不符或缺漏')
    if tp not in ('D','E'):
        issues.append('TP 模式未核')
    try:
        last = datetime.fromisoformat(state['last_bar_time'])
        if not last.tzinfo:
            last = last.replace(tzinfo=TZ)
        if not timedelta(hours=1) <= now-last <= timedelta(hours=2,minutes=15):
            issues.append('狀態時間待查')
    except (ValueError,TypeError,KeyError):
        issues.append('狀態時間缺漏')
    report = {'舊版已平倉':prior, '新版候選筆數':len(rows),
              '全歷史CUSUM':(state.get('edge_health') or {}).get('cusum'),
              '需覆核':sorted(set(issues)), '判讀':'待核對' if issues else '觀察中',
              '說明':'切版時間和 TP 模式由外部查證。未逐筆對帳，保留原風險告警。'}
    report['有效紀錄SafeNet筆數'] = sum(viewer._exit_code(x['reason'])=='SN' for x in rows)
    report['費用低於6bp待核筆數'] = sum(x['fee_bp']<6 for x in rows)
    if issues:
        return report
    recent = rows[-20:]
    report['近20筆完整MFE與MAE'] = sum(numeric(x['mfe']) and numeric(x['mae']) for x in recent)
    report['實際紀錄淨額'] = round(sum(x['actual'] for x in rows),4)
    report['多空淨額'] = {k:round(sum(x['actual'] for x in rows if x['side']==k),4) for k in 'LS'}
    report['出場分布'] = {k:sum(viewer._exit_code(x['reason'])==k for x in rows)
                      for k in ('TP','MH','MHx','MFE','SN','BE')}
    report['最近30筆突破延續樣本'] = sum(viewer._exit_code(x['reason']) in ('TP','MH')
                                    for x in rows[-30:])
    if rows:
        report['新版試算CUSUM'] = round(float(cusum([x['r'] for x in rows],14.3)[-1]),2)
    if len(rows)>=30:
        sample = check(pd.DataFrame(rows[-30:]))
        report['判讀'] = '舊刻度參考，待前瞻驗證'
        report['最近30筆'] = {k:(None if isinstance(v,float) and not numeric(v) else v)
                          for k,v in sample.items()}
    history, count = [], 0
    for month in pd.date_range(start.replace(day=1,hour=0,minute=0,second=0,microsecond=0),
                               now, freq='MS'):
        end = month+pd.DateOffset(months=1)
        seen = [x for x in rows if x['exit']<end]
        added = sum(x['exit']>=month for x in seen)
        light = check(pd.DataFrame(seen[-30:]))['light'] if len(seen)>=30 else None
        label, count = month_step(count,len(seen),added,end>now,light)
        history.append([month.strftime('%Y-%m'),added,label,count])
    report['月份_新增_狀態_連續有效警戒月'] = history[-6:]
    return report


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--instance',type=Path,required=True)
    parser.add_argument('--start',required=True,help='已確認的版本生效時刻，台北 ISO 8601')
    parser.add_argument('--tp',choices=['D','E'],help='已確認的預掛 D 或收盤市價 E')
    a = parser.parse_args()
    stamp = datetime.fromisoformat(a.start)
    if not stamp.tzinfo:
        stamp = stamp.replace(tzinfo=TZ)
    current = datetime.now(TZ)
    if stamp > current:
        parser.error('切換時間晚於目前時間')
    print(json.dumps(inspect(a.instance,stamp.astimezone(TZ),a.tp,current),
                     ensure_ascii=False,indent=2,allow_nan=False))
