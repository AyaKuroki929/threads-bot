#!/usr/bin/env python3
"""古いアカウントへの案内（announce_old_account.py）の決まりを確かめる。

  python3 tests/test_announce_old_account.py
"""
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import announce_old_account as an   # noqa: E402

fails = []


def check(name, cond):
    print(("✅ " if cond else "❌ ") + name)
    if not cond:
        fails.append(name)


# 出す日：最初の日から2日に1回、最後の日まで
days = []
d = an.START - timedelta(days=3)
while d <= an.END + timedelta(days=5):
    p = an.plan_for(d)
    if isinstance(p, int):
        days.append((d, p))
    d += timedelta(days=1)

check("最初の日に出す", days[0][0] == an.START)
check("2日に1回（続けて出る日が無い）",
      all((b[0] - a[0]).days == 2 for a, b in zip(days, days[1:])))
check("回数は15〜16回", 15 <= len(days) <= 16)
check("3種類を順番に出す", [p for _, p in days[:6]] == [0, 1, 2, 0, 1, 2])
check("最後の日より後は出さない", all(x[0] <= an.END for x in days))
check("始まる前は出さない", an.plan_for(an.START - timedelta(days=1)) is None)
check("期間の後は done", an.plan_for(an.END + timedelta(days=1)) == "done")
check("期間は約1か月", 28 <= (an.END - an.START).days <= 31)

# 文面：2部・500字まで・新しいアカウント名が入る・名乗りの並び
check("案内は3種類", len(an.ANNOUNCEMENTS) == 3)
for i, parts in enumerate(an.ANNOUNCEMENTS, 1):
    check(f"案内{i}：2部", len(parts) == 2)
    check(f"案内{i}：どの部も500字まで", all(len(p) <= 500 for p in parts))
    check(f"案内{i}：新しいアカウント名が入る", "@aya_kuroki_ai" in parts[1])
    lines = parts[0].split("\n")
    check(f"案内{i}：呼びかけ→1行空け→名乗り→1行空け→本題",
          len(lines) >= 5 and lines[1] == "" and lines[2] == an.SIGNATURE and lines[3] == "")
    check(f"案内{i}：使わない記号が無い", not any(x in "".join(parts) for x in ("——", "……", "絶対", "100%")))
check("1行目は3種類とも違う", len({p[0].split("\n")[0] for p in an.ANNOUNCEMENTS}) == 3)

# 実際に出す試験では、今日を最初の日に見せる（--date は見るだけの時しか使えない）
import datetime as _dtmod


class _FakeDT(_dtmod.datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(an.START.year, an.START.month, an.START.day, 12, 0, tzinfo=tz)


an.datetime = _FakeDT

check("日付を指定して実際に出すことはできない", an.main(["--date", an.START.isoformat()]) == 1)

# 出す先：古いアカウントの鍵でなければ出さない
calls = []
an._get = lambda url: ({"id": "1", "username": "aya_kuroki_ai"} if "/me?" in url else {"data": []})
an._post = lambda url, payload: calls.append(url) or {"id": "x"}
os.environ["THREADS_ACCESS_TOKEN"] = "dummy"
rc = an.main([])
check("新しいアカウントの鍵では出さない（終了コード1・投稿0件）", rc == 1 and not calls)

# もう出ている日は出さない
first = an.ANNOUNCEMENTS[0][0]
an._get = lambda url: ({"id": "1", "username": an.OLD_USERNAME} if "/me?" in url else
                       {"data": [{"text": first, "timestamp": f"{an.START.isoformat()}T03:00:10+0000"}]})
calls.clear()
rc = an.main([])
check("今日の分が出ていれば出さない（終了コード0・投稿0件）", rc == 0 and not calls)

# 見るだけの時は出さない
an._get = lambda url: ({"id": "1", "username": an.OLD_USERNAME} if "/me?" in url else {"data": []})
calls.clear()
rc = an.main(["--date", an.START.isoformat(), "--dry-run"])
check("見るだけの時は投稿しない", rc == 0 and not calls)

# 出す日は2部を続きとして出す
an._wait_ready = lambda cid, tok, tries=12: None
sent = []
an._post = lambda url, payload: sent.append((url.rsplit("/", 1)[-1], payload.get("reply_to_id"))) or {"id": "p1"}
rc = an.main([])
check("出す日は2部を出し、2部目は1部目への続き",
      rc == 0 and sent == [("threads", None), ("threads_publish", None),
                           ("threads", "p1"), ("threads_publish", None)])

# 続きが出せなかった日は失敗で終わり、続きだけ出す手直しができる
an.time.sleep = lambda s: None
def _fail_reply(url, payload):
    if payload.get("reply_to_id"):
        raise RuntimeError("HTTP 500")
    return {"id": "p1"}
an._post = _fail_reply
check("続きが出せなければ失敗で終わる（知らせが飛ぶ）", an.main([]) == 1)
sent.clear()
an._post = lambda url, payload: sent.append((url.rsplit("/", 1)[-1], payload.get("reply_to_id"))) or {"id": "p2"}
check("手直しは、何番の案内かを付けないと動かない", an.main(["--reply-to", "p1"]) == 1 and not sent)
an.datetime = type("D2", (_FakeDT,), {"now": classmethod(
    lambda cls, tz=None: cls(an.START.year, an.START.month, an.START.day + 1, 9, 0, tzinfo=tz))})
texts = []
an._post = lambda url, payload: (texts.append(payload.get("text")),
                                 sent.append((url.rsplit("/", 1)[-1], payload.get("reply_to_id"))))[1] or {"id": "p2"}
rc = an.main(["--reply-to", "p1", "--announcement", "1"])
check("次の日（出す日ではない日）でも、その案内の続きだけを出せる",
      rc == 0 and sent == [("threads", "p1"), ("threads_publish", None)] and texts[0] == an.ANNOUNCEMENTS[0][1])
an.datetime = _FakeDT

# 出す日でなければ鍵を使わない
calls.clear()
an._get = lambda url: (_ for _ in ()).throw(AssertionError("出す日ではないのに通信した"))
rc = an.main(["--date", (an.START + timedelta(days=1)).isoformat(), "--dry-run"])
check("出す日でなければ何もしない", rc == 0)
rc = an.main(["--date", (an.END + timedelta(days=1)).isoformat(), "--dry-run", "--exit-code-when-done"])
check("期間の後は終了コード4で知らせる", rc == 4)

if fails:
    print(f"\n❌ {len(fails)}件 失敗")
    sys.exit(1)
print("\n✅ 案内の決まり OK")
