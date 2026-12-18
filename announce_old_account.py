#!/usr/bin/env python3
"""古い個人アカウント（@aya_kuroki_0929）に、新しいアカウントの案内を出す。

2026-12-18 彩さん決定：個人の自動投稿は新しいアカウント（@aya_kuroki_ai）へ移し、
古いアカウントには案内だけを「2日に1回・1か月」流す。案内は3種類を順番に。
言い方は鷺さんの助言どおり「引っ越し」ではなく「質問や声が多いので専用に作った」。

  python3 announce_old_account.py --dry-run        今日出す物を見るだけ（投稿しない）
  python3 announce_old_account.py                  今日が出す日なら投稿する
  python3 announce_old_account.py --date 2026-12-21 --dry-run   その日の分を見る

状態のファイルは持たない。出す日と何番目かは日付だけで決まり、
同じ日にもう一度動いても、今日の分が出ていれば出さない（Threads の実物を見る）。

終了コード  0：出した／今日は出す日ではない／期間が終わった／もう出ている
            1：失敗（鍵が無い・別のアカウントの鍵・投稿できなかった）
            4：期間が終わった（ワークフローが自分を止めるための印・--exit-code-when-done の時だけ）
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone

THREADS_API = "https://graph.threads.net/v1.0"
JST = timezone(timedelta(hours=9))

OLD_USERNAME = "aya_kuroki_0929"      # 案内を出す先（ここ以外には出さない）
START = date(2026, 12, 18)            # 最初に出す日（夜21時に出す・2026-12-18 彩さん決定）
END = date(2027, 1, 17)               # 最後の日（この日を含む）
EVERY_DAYS = 2

SIGNATURE = "サロンオーナーを早く帰らせたい黒木です。"

# 1部目＝呼びかけ → 名乗り → 本題（GENERATE_RULES_conversation.md の並び）。2部目＝続き。
ANNOUNCEMENTS = [
    [
        "「AIって、サロンの仕事にどう使うんですか？」と思っているサロンオーナーさん！\n\n"
        + SIGNATURE + "\n\n"
        "最近、この質問をよくいただくので、その話をするアカウントを新しく作りました。",
        "新しいアカウントは @aya_kuroki_ai です。\n"
        "売上の集計や報酬明細のように、私がAIに任せている仕事と、そのやり方をお話ししています。\n"
        "このアカウントの投稿は、これから新しい方で続けます。\n"
        "読んでくださっていた方は、新しい方ものぞいていただけると嬉しいです。",
    ],
    [
        "AIを仕事に使ってみたいサロンオーナーさん！\n\n"
        + SIGNATURE + "\n\n"
        "「どうやって仕事を減らしているんですか？」と聞いていただくことが増えたので、"
        "AIと自動化の話をするためのアカウントを作りました。",
        "@aya_kuroki_ai です。\n"
        "私が毎月AIに払っている金額や、何を任せているのかも、そちらでお話ししています。\n"
        "これからの投稿は新しい方でしていきます。\n"
        "よかったらフォローしてください。",
    ],
    [
        "閉店してからの事務作業を、AIに任せてみたい方はいませんか。\n\n"
        + SIGNATURE + "\n\n"
        "私がどうやって任せているのか、もっと知りたいという声をいただいて、専用のアカウントを作りました。",
        "@aya_kuroki_ai で、毎日投稿しています。\n"
        "こちらのアカウントの投稿はお休みして、これからは新しい方で続けます。\n"
        "気になる方は、のぞいてみてください。",
    ],
]


def plan_for(day: date):
    """その日に出す案内の番号（0〜2）。出す日でなければ None。期間の後は "done"。"""
    if day > END:
        return "done"
    if day < START:
        return None
    n = (day - START).days
    if n % EVERY_DAYS:
        return None
    return (n // EVERY_DAYS) % len(ANNOUNCEMENTS)


def _get(url):
    with urllib.request.urlopen(url, timeout=30) as resp:
        return json.loads(resp.read())


def _post(url, payload):
    data = urllib.parse.urlencode(payload).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        # URL には鍵が入るので出さない。相手の返事だけ出す
        raise RuntimeError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:300]}")


def _wait_ready(creation_id, token, tries=12):
    """コンテナが公開できる状態になるまで待つ（最長1分）。"""
    q = urllib.parse.urlencode({"fields": "status,error_message", "access_token": token})
    for _ in range(tries):
        time.sleep(5)
        try:
            st = _get(f"{THREADS_API}/{creation_id}?{q}")
        except Exception:                      # noqa: BLE001  確かめられない時は待って進む
            continue
        if st.get("status") == "FINISHED":
            return
        if st.get("status") == "ERROR":
            raise RuntimeError(f"コンテナがエラー: {str(st.get('error_message'))[:150]}")


def _publish(user_id, token, text, reply_to_id=None):
    payload = {"media_type": "TEXT", "text": text, "access_token": token}
    if reply_to_id:
        payload["reply_to_id"] = reply_to_id
    creation_id = _post(f"{THREADS_API}/{user_id}/threads", payload)["id"]
    _wait_ready(creation_id, token)
    return _post(f"{THREADS_API}/{user_id}/threads_publish",
                 {"creation_id": creation_id, "access_token": token})["id"]


def _publish_with_retry(user_id, token, text, reply_to_id=None, tries=3):
    """続きの投稿用。コンテナを作る所で失敗した時だけやり直す（公開の要求を出した後は
    出たかどうか分からないので、二重にしないためやり直さない）。"""
    payload = {"media_type": "TEXT", "text": text, "access_token": token}
    if reply_to_id:
        payload["reply_to_id"] = reply_to_id
    last = None
    for n in range(tries):
        try:
            creation_id = _post(f"{THREADS_API}/{user_id}/threads", payload)["id"]
            break
        except Exception as e:                 # noqa: BLE001
            last = e
            time.sleep(10 * (n + 1))
    else:
        raise last
    _wait_ready(creation_id, token)
    return _post(f"{THREADS_API}/{user_id}/threads_publish",
                 {"creation_id": creation_id, "access_token": token})["id"]


def already_posted(user_id, token, day: date, first_line: str) -> bool:
    """今日（日本時間）、同じ1行目の投稿がもう出ているか。確かめられない時は例外を上げる
    （分からないまま出すと二重になるので、出さずに失敗として知らせる）。"""
    q = urllib.parse.urlencode({"fields": "id,text,timestamp", "limit": 50, "access_token": token})
    rows = _get(f"{THREADS_API}/{user_id}/threads?{q}").get("data", [])
    for r in rows:
        ts = r.get("timestamp") or ""
        try:
            when = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%S%z").astimezone(JST).date()
        except ValueError:
            continue
        if when == day and (r.get("text") or "").lstrip().startswith(first_line):
            return True
    return False


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--date", default="", help="この日として見る（YYYY-MM-DD・--dry-run の時だけ）")
    ap.add_argument("--reply-to", default="",
                    help="1部目だけ出て続きが出なかった時に、その1部目の投稿IDを渡して続きだけ出す"
                         "（--announcement と一緒に。日付は見ないので、次の日でも直せる）")
    ap.add_argument("--announcement", type=int, default=0,
                    help="--reply-to の時に、何番の案内の続きかを指定する（1〜3）")
    ap.add_argument("--exit-code-when-done", action="store_true",
                    help="期間が終わっていたら終了コード4で知らせる（ワークフローが自分を止める）")
    a = ap.parse_args(argv)

    if a.date and not a.dry_run:
        # 日付を偽って出すと、期間の外に出たり、同じ日に二重に出たりする（2026-12-18 Sol指摘）
        print("[fatal] --date は --dry-run の時だけ使えます。実際に出す時は今日の日付で動きます")
        return 1
    day = datetime.strptime(a.date, "%Y-%m-%d").date() if a.date else datetime.now(JST).date()
    if a.reply_to:
        # 手直しは日付で決めない（次の日は出す日ではなく、その次の出す日は別の案内になる）。
        # ⚠️ 続きがもう付いているかは、この鍵では確かめられない。Threads の実物を見てから使う
        if a.announcement not in (1, 2, 3):
            print("[fatal] --reply-to には --announcement 1〜3（何番の案内の続きか）を付けてください")
            return 1
        idx = a.announcement - 1
    else:
        idx = plan_for(day)
    if idx == "done":
        print(f"[announce] {day}：案内の期間（〜{END}）が終わりました。何も出しません")
        return 4 if a.exit_code_when_done else 0
    if idx is None:
        print(f"[announce] {day}：今日は案内を出す日ではありません（{START} から{EVERY_DAYS}日に1回）")
        return 0

    parts = ANNOUNCEMENTS[idx]
    print(f"[announce] {day}：案内{idx + 1} を @{OLD_USERNAME} に出します（{len(parts)}部）")
    for i, p in enumerate(parts, 1):
        print(f"---- {i}部目（{len(p)}字）----\n{p}")
    print("--------")

    token = os.environ.get("THREADS_ACCESS_TOKEN", "")
    if not token:
        print("[fatal] THREADS_ACCESS_TOKEN がありません")
        return 1
    try:
        me = _get(f"{THREADS_API}/me?" + urllib.parse.urlencode(
            {"fields": "id,username", "access_token": token}))
    except urllib.error.HTTPError as e:
        print(f"[fatal] 鍵を確かめられません: HTTP {e.code} {e.read().decode('utf-8', 'replace')[:200]}")
        return 1
    user_id, username = str(me.get("id", "")), (me.get("username") or "")
    print(f"[token] 鍵の持ち主：@{username}")
    if username != OLD_USERNAME or not user_id:
        # 新しいアカウントやお店のアカウントに案内が出るのを止める
        print(f"[fatal] この鍵は @{OLD_USERNAME} の物ではありません。出しません")
        return 1

    if a.reply_to:
        # 続きだけを出す（1部目は出たのに2部目が出なかった日の手直し）
        if a.dry_run:
            print(f"[dry-run] 続き（2部目）を {a.reply_to} に付けます。投稿しませんでした")
            return 0
        try:
            reply_id = _publish_with_retry(user_id, token, parts[1], reply_to_id=a.reply_to)
            print(f"[ok] 続き（2部目）を出しました post_id={reply_id}")
            return 0
        except Exception as e:                 # noqa: BLE001
            print(f"[fatal] 続き（2部目）を出せませんでした: {str(e)[:300]}")
            return 1

    first_line = parts[0].split("\n", 1)[0]
    try:
        if already_posted(user_id, token, day, first_line):
            print("[announce] 今日の分はもう出ています。出しません")
            return 0
    except Exception as e:                     # noqa: BLE001
        print(f"[fatal] もう出ているかを確かめられません（二重に出さないため止めます）: {str(e)[:200]}")
        return 1

    if a.dry_run:
        print("[dry-run] 投稿しませんでした")
        return 0

    try:
        post_id = _publish(user_id, token, parts[0])
        print(f"[ok] 1部目を出しました post_id={post_id}")
    except Exception as e:                     # noqa: BLE001
        print(f"[fatal] 1部目を出せませんでした: {str(e)[:300]}")
        return 1
    try:
        reply_id = _publish_with_retry(user_id, token, parts[1], reply_to_id=post_id)
        print(f"[ok] 2部目を出しました post_id={reply_id}")
    except Exception as e:                     # noqa: BLE001
        # 新しいアカウント名は2部目にある。もう一度動かしても1部目が出ているので何も出ない
        # ＝ --reply-to <1部目の投稿ID> で続きだけ出す
        print(f"[fatal] 1部目は出ましたが、続き（2部目）を出せませんでした: {str(e)[:300]}")
        print(f"[fatal] 手直し：python3 announce_old_account.py --reply-to {post_id}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
