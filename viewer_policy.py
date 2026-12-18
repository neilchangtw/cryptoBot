"""V103 唯讀監控。版本依台北進場成交時間切分，原 V29 不重設。"""
import math
from datetime import datetime, timedelta, timezone

import viewer_gk_margin

START = "2026-12-01 00:00"
VERSION = "20261201-D"
SNAPSHOT = "viewer_current_policy.json"
TZ = timezone(timedelta(hours=8))
EXPECTED = dict(enabled=True, base=300, leverage=20, q20w30=True, ct5=False,
                daily_loss_limit=-300, monthly_loss_caps={"L": -112.5, "S": -225},
                tiers={"L": dict(cuts=[7.766667, 17.2], mults=[.6, .9, 1.5]),
                       "S": dict(cuts=[11.1, 24.2], mults=[1.5, .9, .6])})


def runtime(state, instance, now):
    actual = (state or {}).get("entry_policy") or {}
    issues = []
    if not isinstance(actual, dict) or any(actual.get(k) != v for k, v in EXPECTED.items()):
        issues.append("實盤政策缺漏或已變更")
    settings = viewer_gk_margin.read_settings(instance / ".env", {"PREPLACE_TP_LIMIT"})
    if settings.get("PREPLACE_TP_LIMIT", "").lower() != "true":
        issues.append("預掛 TP 設定未確認")
    try:
        last = datetime.fromisoformat(state["last_bar_time"])
        if not last.tzinfo:
            last = last.replace(tzinfo=TZ)
        if not timedelta(hours=1) <= now - last <= timedelta(hours=2, minutes=15):
            issues.append("實盤狀態時間異常")
    except (TypeError, ValueError, KeyError):
        issues.append("缺實盤時間")
    return issues


def current(row):
    return str(row.get("entry_time_display") or "") >= START


def valid_number(value):
    return isinstance(value, (int, float)) and math.isfinite(value)


def audit(rows):
    errors, ids, low_fee = set(), set(), 0
    for r in rows:
        if r["id"] in ids:
            errors.add("重複交易")
        ids.add(r["id"])
        m, n, mult = r.get("margin"), r.get("notional"), r.get("recorded_mult")
        if (r["side"] not in ("L", "S") or mult not in (.6, .9, 1.5)
                or not valid_number(m) or m != 300 * mult or not valid_number(n)
                or r.get("size_source") != "實戰記錄" or abs(n/(m*20)-1) > .01):
            errors.add("名目或 N1 金額待核")
            continue
        fee, gross, pnl = r.get("commission"), r.get("gross_record"), r.get("pnl_actual")
        if (not all(map(valid_number, (fee, gross, pnl))) or fee <= 0
                or abs(gross - fee - pnl) > .001):
            errors.add("手續費或淨額缺漏")
        elif fee / n < .0006:
            low_fee += 1
    return sorted(errors), low_fee


def summarize(rows, issues, low_fee, code, k):
    def stats(part):
        mh = [r for r in part if code(r["exit_reason"]) == "MH"]
        mh_losses = [r["pnl"] for r in mh if r["pnl"] < 0]
        return dict(count=len(part), wins=sum(r["pnl"] > 0 for r in part),
                    losses=sum(r["pnl"] < 0 for r in part),
                    mh_losses=len(mh_losses), mh_loss_net=round(sum(mh_losses), 2),
                    net=round(sum(r["pnl"] for r in part), 2), mh=len(mh),
                    mh_net=round(sum(r["pnl"] for r in mh), 2))

    s = 0.
    for row in rows:
        if valid_number(row.get("pnl_200u")):
            s = max(0., s + k - row["pnl_200u"])
    recent = rows[-30:]
    codes = [code(r["exit_reason"]) for r in recent]
    if set(codes) - {"TP", "MH", "MHx", "MFE", "BE", "SN"}:
        issues = issues + ["未知出場原因"]
    sample = [r for r in rows[-20:] if valid_number(r.get("mfe_pct")) and valid_number(r.get("mae_pct"))]
    return dict(version=VERSION, start=START, issues=issues, low_fee=low_fee,
                total=stats(rows), sides={x: stats([r for r in rows if r["side"] == x]) for x in "LS"},
                tp=codes.count("TP"), mh=codes.count("MH"), sn=codes.count("SN"),
                effective=codes.count("TP")+codes.count("MH"), sample=len(sample),
                mfe=sum(r["mfe_pct"] for r in sample)/20 if len(sample)==20 else None,
                mae=sum(r["mae_pct"] for r in sample)/20 if len(sample)==20 else None,
                ready=len(rows)>=30 and not issues, cusum=round(s,2) if rows and not issues else None,
                since=recent[0]["exit_time_display"] if recent else None,
                last=recent[-1]["exit_time_display"] if recent else None)


def months(rows, now, evaluate, blocked=False):
    last = now.astimezone(TZ)
    def index(stamp):
        return int(stamp[:4])*12 + int(stamp[5:7])-1
    end = last.year*12 + last.month-1
    start = index(START)
    result, streak, closed = [], 0, []
    groups = {}
    for row in rows:
        groups.setdefault(index(row["exit_time_display"]), []).append(row)
    for i in range(min(start, end-5), end+1):
        added = groups.get(i, [])
        closed.extend(added)
        score = None
        if i < start:
            label = "舊版"
        elif blocked:
            label = "待核對"
        elif not added:
            label = "無平倉"
        elif len(closed) < 30:
            label = "觀察中"
        else:
            score = evaluate(closed[-30:])
            label = "預覽" if i == end else "已結算"
            if score and i < end:
                streak = streak+1 if score["overall_light"] in ("yellow","red") else 0
        result.append(dict(month=f"{i//12:04d}-{i%12+1:02d}", in_progress=i==end, status=label,
                           closed_in_month=len(added), overall_hp=score["overall_hp"] if score else None,
                           light=score["overall_light"] if score else None,
                           avg_pnl_200u=score["avg_pnl_200u"] if score else None))
    return result[-6:], streak


def snapshot_error(meta, state, now):
    if not meta or meta.get("version") != VERSION or meta.get("policy") != EXPECTED:
        return "缺少現行策略快照或版本不符"
    if (meta.get("tp") != "limit" or meta.get("start") != START or
            meta.get("basis") != "commission_only" or not meta.get("initial_state")
            or not meta.get("intrabar_ok") or meta.get("warmup",0) < 18254):
        return "快照暖機、止盈、初始狀態或成本設定不符"
    try:
        through = datetime.fromisoformat(meta["through"])
        last = datetime.fromisoformat(state["last_bar_time"]).replace(tzinfo=None) + timedelta(hours=1)
        age = now.astimezone(TZ).replace(tzinfo=None) - through
        if through < last or not timedelta(0) <= age < timedelta(minutes=75):
            return "快照落後或時間異常"
    except (KeyError, ValueError, TypeError):
        return "快照時間待核"
    return None


def monitor(rows, code):
    """V104 只讀分版平倉紀錄。時間由舊到新，不改燈號或下單判斷。"""
    codes = [code(r["exit_reason"]) for r in rows]
    longest = run = 0
    for reason in codes:
        run = run + 1 if reason == "MH" else 0
        longest = max(longest, run)
    windows = [{"size": n, "count": len(codes[-n:]), "mh": codes[-n:].count("MH")}
               for n in (10, 20, 30)]
    fees, eligible = [], []
    for row in rows:
        errors, low = audit([row])
        if low:
            fees.append(dict(id=row["id"], number=row.get("number"),
                             entry=row.get("entry_time_display"), exit=row.get("exit_time_display"),
                             fee=row["commission"], bp=row["commission"] / row["notional"] * 10000))
        if not errors:
            eligible.append(row)
    groups = []
    for margin in (180, 270, 450):
        part = [r for r in eligible if r["margin"] == margin]
        groups.append(dict(margin=margin, count=len(part),
                           wins=sum(r["pnl_actual"] > 0 for r in part),
                           mh=sum(code(r["exit_reason"]) == "MH" for r in part),
                           net=round(sum(r["pnl_actual"] for r in part), 2)))
    actual = sum(r["pnl_actual"] for r in eligible)
    fixed = sum(r["pnl_actual"] * 6000 / r["notional"] for r in eligible)
    duplicate = len({r["id"] for r in rows}) != len(rows)
    return dict(mh_windows=windows, mh_longest=longest, mh_extended=codes.count("MHx"),
                fee_review=fees, n1=None if duplicate else dict(
                    groups=groups, count=len(eligible), excluded=len(rows) - len(eligible),
                    actual=round(actual, 2), fixed=round(fixed, 2), delta=round(actual - fixed, 2)))
