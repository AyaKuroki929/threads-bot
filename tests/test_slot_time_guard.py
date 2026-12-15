#!/usr/bin/env python3
"""前の日の実行が遅れて今日動いても、本来の時刻より前に投稿を出さないこと。

2026-12-15：夜の予備（21:30の設定）がGitHub側で約22時間遅れて翌日19:11に動き、
全9アカウントの夜の分が19:13に出た（本来21:10）。
2026-12-16：朝の確認（11:00の設定）が約19時間遅れて5:55に動き、まだ出る前の朝の分を
「出ていない」と判断して、ベモーレと個人の朝の分を5:56に出した（本来7:10）。
"""
import os, re, sys
sys.argv = ["post_saas.py", "morning"]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("SUPABASE_URL", "https://x.test")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "k")
import post_saas as ps
import post_state

FAILS = []
POST_HOUR = {"morning": 7, "noon": 12, "evening": 21}    # 本来出す時刻（cron-job.org が動かす時刻）


def check(label, ok, detail=""):
    print(f"  {'OK' if ok else 'NG'} {label} {detail if not ok else ''}")
    if not ok:
        FAILS.append(label)


print("投稿する側：出してよい時間帯の始まり")
for slot, h in POST_HOUR.items():
    win = ps.SLOT_JST_WINDOWS.get(slot)
    check(f"{slot} は {h}時より前に始まらない", win is not None and win.start >= h, win)
check("夜の分は19時には出さない（12/15の再現）", ps.slot_not_yet("evening", 19) is True)
check("朝の分は5時には出さない（12/16の再現）", ps.slot_not_yet("morning", 5) is True)
check("夜の分は21時には出す", ps.slot_not_yet("evening", 21) is False)
check("朝の分は7時には出す", ps.slot_not_yet("morning", 7) is False)
check("昼の分は12時には出す", ps.slot_not_yet("noon", 12) is False)

print("\n投稿する側：main() の関所（アカウントを1つ指定した出し直しも通す）")
import contextlib, io
_real_dt = ps.datetime


class FakeNow:
    def __init__(self, hour):
        self.hour = hour

    def now(self, tz=None):
        return _real_dt.now(tz).replace(hour=self.hour)

    def __getattr__(self, name):
        return getattr(_real_dt, name)


called = []
ps.get_active_salons = lambda: (called.append("salons") or [{"id": "A", "salon_name": "a.b", "created_at": "2026-06-01T00:00:00+00:00"}])
ps.mark_paused_slots = lambda: 0
ps.recover_open_attempts = lambda *a, **k: 0
ps.post_for_salon = lambda *a, **k: called.append("post")
post_state.force_memory()


def run_main(slot, hour, only="", dry=False):
    called.clear()
    ps.SLOT, ps.SALON_FILTER, ps.DRY_RUN = slot, only, dry
    ps.datetime = FakeNow(hour)
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            ps.main()
    except SystemExit:
        pass
    except Exception as e:           # 関所を通った先は差し替えていないので、ここまで来たら「通った」
        out.write(f"\n[通過後の例外] {type(e).__name__}")
    finally:
        ps.datetime = _real_dt
    return out.getvalue()


o = run_main("evening", 19)
check("全アカウントの実行：夜の分を19時に出さない", "まだ時間前" in o and "post" not in called, o[-200:])
o = run_main("morning", 5, only="a.b")
check("1つ指定した出し直し：朝の分を5時に出さない", "まだ時間前" in o and "post" not in called, o[-200:])
o = run_main("morning", 7, only="a.b")
check("1つ指定した出し直し：7時なら関所を通る", "まだ時間前" not in o, o[-200:])
o = run_main("evening", 22)
check("全アカウントの実行：22時なら関所を通る", "まだ時間前" not in o, o[-200:])

print("\n埋め合わせ：今日の時刻前の枠を「出ていない」と数えない")
ps.supabase_get = lambda table, params=None: []
ps._out_of_time = lambda *a, **k: False
SAL = [{"id": "A", "salon_name": "a.b", "created_at": "2026-06-01T00:00:00+00:00"}]
TODAY = _real_dt.now(ps.JST).strftime("%Y-%m-%d")


def gaps_today(slot, hour):
    ps.SLOT, ps._run_jst_date = slot, TODAY
    ps.datetime = FakeNow(hour)
    try:
        return sorted(g[2] for g in ps._scan_gaps(SAL, 1) if g[1] == TODAY)
    finally:
        ps.datetime = _real_dt


check("夜の実行が翌朝6時に動いても、今日の朝・昼を埋めない", gaps_today("evening", 6) == [], gaps_today("evening", 6))
check("夜の実行が翌朝8時に動いたら、今日の朝だけ見る（昼はまだ）", gaps_today("evening", 8) == ["morning"], gaps_today("evening", 8))
check("夜の実行が21時台に動いたら、今日の朝と昼を見る", gaps_today("evening", 21) == ["morning", "noon"], gaps_today("evening", 21))
check("昼の実行が12時台に動いたら、今日の朝を見る", gaps_today("noon", 12) == ["morning"], gaps_today("noon", 12))

print("\n確かめる側（heartbeat.yml）：確認してよい時間帯の始まり")
src = open(os.path.join(ROOT, ".github", "workflows", "heartbeat.yml"), encoding="utf-8").read()
found = {}
for m in re.finditer(r'SLOT="(\w+)";\s*VALID_START=(\d+);', src):
    # 同じ枠の決まりが複数ある時は、いちばん早い始まりを見る（1つでも早ければ、そこから出てしまう）
    found[m.group(1)] = min(found.get(m.group(1), 99), int(m.group(2)))
check("朝・昼・夜の3つの決まりが読める", set(found) >= set(POST_HOUR), found)
for slot, h in POST_HOUR.items():
    check(f"{slot} の確認は、投稿の時刻の1時間後（{h + 1}時）より前に始まらない",
          found.get(slot, -1) >= h + 1, found.get(slot))

sys.exit(1 if FAILS else 0)
