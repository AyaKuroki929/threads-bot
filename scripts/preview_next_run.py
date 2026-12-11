#!/usr/bin/env python3
"""次の自動投稿で「出ていない枠」として埋める・知らせるものを、先に見る（読むだけ・何も書き換えない）。

アカウントを止める・再開する・名前や連携先を変える、の前と後に回す。
2026-12-11：nicoさんのアカウントを夜に止めて朝に再開したら、昼の実行が朝の分を埋めて
⚠️のLINEが1通出た。止める前に「再開したら次の実行で何が起きるか」を見ていれば分かった。

使い方：
  python3 scripts/preview_next_run.py                     今の状態で、次の朝・昼・夜の実行が何をするか
  python3 scripts/preview_next_run.py --resume nico.skin.oita
                                                           そのアカウントを今再開したとしたら、を足して見る
"""
import argparse, os, sys
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENV = os.path.join(ROOT, "session_server", ".env")
if os.path.exists(ENV) and not os.environ.get("SUPABASE_URL"):
    for line in open(ENV, encoding="utf-8"):
        if "=" in line and not line.strip().startswith("#"):
            k, v = line.strip().split("=", 1)
            os.environ.setdefault(k, v.strip().strip('"').strip("'"))
os.environ.setdefault("SUPABASE_KEY", os.environ.get("SUPABASE_SERVICE_KEY", ""))

ap = argparse.ArgumentParser()
ap.add_argument("--resume", default="", help="今再開したと仮定するアカウント名")
a = ap.parse_args()
sys.argv = ["post_saas.py", "morning"]
sys.path.insert(0, ROOT)
import post_saas as ps   # noqa: E402

JST = timezone(timedelta(hours=9))
now = datetime.now(JST)
today = now.strftime("%Y-%m-%d")
TIMES = {"morning": 7, "noon": 12, "evening": 21}

salons = ps.get_active_salons()
print(f"いま動いているアカウント：{len(salons)}件")
paused = ps.paused_salons()
print("一時的に止めているアカウント：" + ("、".join(s["salon_name"] for s in paused) or "なし"))
if a.resume:
    extra = ps.supabase_get("salons", {"salon_name": f"eq.{a.resume}",
                                       "select": "id,salon_name,threads_user_id,access_token,instagram_url,created_at"})
    if not extra:
        sys.exit(f"❌ {a.resume} という名前のアカウントがありません")
    if all(s["id"] != extra[0]["id"] for s in salons):
        salons = salons + extra
    print(f"→ {a.resume} を今再開したと仮定して見ます")

ps._out_of_time = lambda *x, **k: False
total = 0
for slot in ("morning", "noon", "evening"):
    if now.hour >= TIMES[slot] + 1:
        continue                    # 今日のこの枠の実行はもう終わっている
    ps.SLOT, ps._run_jst_date = slot, today
    gaps = ps._scan_gaps(salons, 2)
    names = {"morning": "朝", "noon": "昼", "evening": "夜"}
    if not gaps:
        print(f"今日の{names[slot]}の実行：出ていない枠は 0件（埋め合わせ・⚠️の通知なし）")
        continue
    total += len(gaps)
    print(f"今日の{names[slot]}の実行：出ていない枠が {len(gaps)}件 → 埋め合わせの投稿か⚠️の通知が出ます")
    for g in gaps:
        print(f"   ・{g[0].get('salon_name')}  {g[1]} の{names[g[2]]}")
print("\n" + ("✅ 次の実行で、埋め合わせも通知も出ません" if total == 0 else
              f"⚠️ このままだと {total}件が埋め合わせ・通知の対象です（止めていた枠なら、止めている間の実行が印を付けるまで再開を待つ）"))
print(f"preview_next_run：確認済み（埋め合わせ・通知の対象 {total}件）")
