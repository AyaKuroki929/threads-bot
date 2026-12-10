#!/usr/bin/env python3
"""連携（saas_app/api/callback.py）が、行をどう保存するかを確かめる。

2026-12-11 nicoさん（@nico.lymph → @nico.skin.oita）。お客様が別のThreadsアカウントへ移ったとき、
新しい行を作ると ①投稿の記録が古い行に残って同じ投稿がもう一度出る ②同じ顧客IDの行が2つになり
解約で片方しか止まらない。同じ顧客IDの行がちょうど1つなら、その行を付け替えること。
通信は差し替えるので、本番のデータには触らない。
"""
import importlib.util, io, json, os, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("SUPABASE_URL", "https://x.test")
os.environ.setdefault("SUPABASE_KEY", "k")
spec = importlib.util.spec_from_file_location("cb", os.path.join(ROOT, "saas_app", "api", "callback.py"))
cb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cb)

FAILS, calls = [], []


class R(io.BytesIO):
    status = 204

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


def fake(db):
    def urlopen(req, *a, **k):
        url, m = req.full_url, req.get_method()
        if m == "GET" and "threads_user_id=eq." in url:
            return R(json.dumps(db["by_uid"]).encode())
        if m == "GET" and "/salons" in url and "stripe_customer_id=eq." in url:
            return R(json.dumps(db["by_cus"]).encode())
        if m == "GET":
            return R(b"[]")
        calls.append((m, url.split("/rest/v1/")[1], json.loads(req.data) if req.data else {}))
        return R(b"")
    return urlopen


def check(label, ok, detail=""):
    print(f"  {'OK' if ok else 'NG'} {label} {detail if not ok else ''}")
    if not ok:
        FAILS.append(label)


cb._notify_admin_line = lambda t: calls.append(("LINE", t, {}))
cb.get_instagram_url = lambda c: ""


def run(db, cus="cus_1"):
    calls.clear()
    cb.urllib.request.urlopen = fake(db)
    cb.save_to_supabase("NEWID", "newname", "tok", cus)
    return list(calls)


print("連携したとき、どの行に保存するか")
c = run({"by_uid": [{"id": "A"}], "by_cus": [{"id": "A", "salon_name": "old"}]})
check("同じアカウントで連携し直し：その行を更新する", len(c) == 1 and c[0][0] == "PATCH" and c[0][1] == "salons?id=eq.A", c)
check("同じアカウントなら、アカウントのIDは書き換えない", "threads_user_id" not in c[0][2], c)

c = run({"by_uid": [], "by_cus": [{"id": "A", "salon_name": "old"}]})
w = [x for x in c if x[0] != "LINE"]
check("別のアカウントへ引っ越し：新しい行を作らず、同じ契約の行を付け替える",
      len(w) == 1 and w[0][0] == "PATCH" and w[0][1] == "salons?id=eq.A", c)
check("付け替えでは、アカウントのID・名前・稼働を新しくする",
      w and w[0][2].get("threads_user_id") == "NEWID" and w[0][2].get("salon_name") == "newname"
      and w[0][2].get("is_active") is True, c)
check("付け替えでLINEを鳴らさない", not [x for x in c if x[0] == "LINE"], c)

c = run({"by_uid": [], "by_cus": []})
check("初めての連携：新しい行を作る", len(c) == 1 and c[0][0] == "POST" and c[0][2].get("threads_user_id") == "NEWID", c)

c = run({"by_uid": [], "by_cus": [{"id": "A", "salon_name": "old"}]}, cus="")
check("顧客IDが無いときは付け替えない（新しい行を作る）", len(c) == 1 and c[0][0] == "POST", c)

try:
    run({"by_uid": [], "by_cus": [{"id": "A", "salon_name": "a"}, {"id": "B", "salon_name": "b"}]})
    check("同じ顧客IDの行が2つあるときは、決めつけずに止める", False, "止まらなかった")
except Exception:
    check("同じ顧客IDの行が2つあるときは、決めつけずに止める", not [x for x in calls if x[0] in ("PATCH", "POST")], calls)

sys.exit(1 if FAILS else 0)
