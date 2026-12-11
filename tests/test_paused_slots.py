#!/usr/bin/env python3
"""投稿をわざと止めていたアカウントを再開したとき、止めていた間の枠を埋めない・知らせないこと。

2026-12-11 nicoさん：夜に止めて朝8時に再開したら、昼の実行が「朝の分が出ていない」と判断して
埋め合わせを出し、⚠️のLINEが1通出た。止まっている間に毎回の実行が印を付ける形にした。
通信は差し替えるので、本番のデータには触らない。
"""
import os, sys
sys.argv = ["post_saas.py", "morning"]
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("SUPABASE_URL", "https://x.test")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "k")
import post_saas as ps
import post_state

FAILS = []


def check(label, ok, detail=""):
    print(f"  {'OK' if ok else 'NG'} {label} {detail if not ok else ''}")
    if not ok:
        FAILS.append(label)


post_state.force_memory()
INACTIVE = [{"id": "PAUSED", "salon_name": "tomete.iru", "is_active": False},    # 一時的に止めている（最近まで投稿あり）
            {"id": "CANCEL", "salon_name": "kaiyaku.zumi", "is_active": False},  # 解約で止めた（再開しない）
            {"id": "TEST", "salon_name": "shiken.you", "is_active": False},      # 30日以上投稿なし
            {"id": "ACTIVE", "salon_name": "ugoite.iru", "is_active": True}]     # 絞り込みが効かずに混ざった、動いているアカウント
RECENT = {"PAUSED", "CANCEL", "ACTIVE"}


def fake_get(table, params=None):
    params = params or {}
    if table == "salons" and params.get("is_active") == "eq.false":
        return list(INACTIVE)
    if table == "post_logs" and params.get("limit") == "1":
        sid = params.get("salon_id", "").replace("eq.", "")
        return [{"id": 1}] if sid in RECENT else []
    if table == "post_logs":
        return []                                   # 誰も今日は投稿していない
    if table == "post_attempts":
        return [{"op_id": r["op_id"], "status": r["status"]} for r in post_state._MEM.values()]
    return []


ps.supabase_get = fake_get
ps.load_stop_dates = lambda: {"kaiyaku.zumi": "2026-11-30"}
ps._out_of_time = lambda *a, **k: False
OLD = "2026-06-01T00:00:00+00:00"
SALON = {"PAUSED": {"id": "PAUSED", "salon_name": "tomete.iru", "created_at": OLD},
         "ACTIVE": {"id": "ACTIVE", "salon_name": "ugoite.iru", "created_at": OLD}}


def gaps(slot, day, who):
    ps.SLOT, ps._run_jst_date = slot, day
    return [(g[0]["id"], g[1], g[2]) for g in ps._scan_gaps([SALON[w] for w in who], 2)]


print("印を付けない場合（今までの動き）")
g = gaps("noon", "2026-12-11", ["PAUSED"])
check("再開した昼に、朝の分が「出ていない」と判定される（＝今回の不具合の再現）",
      ("PAUSED", "2026-12-11", "morning") in g, g)

print("\n止めている間の実行が印を付ける")
ps.SLOT, ps._run_jst_date = "evening", "2026-12-10"
ps.mark_paused_slots()                               # 12/10 夜の実行（止めている）
ps.SLOT, ps._run_jst_date = "morning", "2026-12-11"
n = ps.mark_paused_slots()                           # 12/11 朝の実行（止めている）
marked = {(r["salon_id"], r["jst_date"], r["slot"]) for r in post_state._MEM.values()}
check("一時的に止めているアカウントの朝の枠に印が付く", ("PAUSED", "2026-12-11", "morning") in marked, marked)
check("解約で止めた人には印を付けない", not [m for m in marked if m[0] == "CANCEL"], marked)
check("30日以上投稿していないアカウントには印を付けない", not [m for m in marked if m[0] == "TEST"], marked)
check("動いているアカウントが混ざって返ってきても、印を付けない", not [m for m in marked if m[0] == "ACTIVE"], marked)
check("同じ枠に二重に付けない", ps.mark_paused_slots() == 0)

print("\n再開したあとの点検")
g = gaps("noon", "2026-12-11", ["PAUSED", "ACTIVE"])
check("止めていた枠は「出ていない」に入らない（埋めない・知らせない）",
      not [x for x in g if x[0] == "PAUSED"], g)
check("止めていないアカウントの出し損ねは、これまでどおり見つける",
      ("ACTIVE", "2026-12-11", "morning") in g, g)

print("\nすでに行がある枠には触らない")
post_state._MEM.clear()
op = post_state.make_op_id("PAUSED", "2026-12-11", "morning")
post_state._MEM[op] = {"op_id": op, "salon_id": "PAUSED", "jst_date": "2026-12-11", "slot": "morning",
                       "status": post_state.STATUS_UNKNOWN, "parts": [], "rev": 3, "note": "確認待ち"}
ps.SLOT, ps._run_jst_date = "morning", "2026-12-11"
ps.mark_paused_slots()
check("公開できたか分からない枠を、印で上書きしない",
      post_state._MEM[op]["status"] == post_state.STATUS_UNKNOWN and post_state._MEM[op]["rev"] == 3,
      post_state._MEM[op])

sys.exit(1 if FAILS else 0)
