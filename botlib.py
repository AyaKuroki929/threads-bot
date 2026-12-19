#!/usr/bin/env python3
"""threads-bot 共通基盤（botlib）

LINE通知・JSON状態ファイルなど、各スクリプトに重複していた処理を集約する。
標準ライブラリのみに依存（pip追加インストール不要＝どのワークフローからも使える）。

移行済み: like_auto.py / oauth_reminder.py / research_threads.py /
  post_saas.py（_notify_line）/ post_api.py（状態JSON3関数）
移行しない（意図的）:
- generate_posts.py / generate_saas_posts.py … 投稿プールのJSON読み込みは
  「壊れていたら落とす」設計が正（黙って空データで続行するとプールを壊すため）。
  load_json のデフォルト返却とは意味が異なるので置き換えない
- preview_gen.py … LINE/状態JSONを持たない
- saas_app/（Vercel関数）… デプロイ単位が別のため対象外
"""
from __future__ import annotations

import json
import os
import re
import sys
import http.client
import time
import urllib.error
import urllib.request

LINE_API = "https://api.line.me/v2/bot/message"


# ── JSON状態ファイル ──────────────────────────────────────────
# 一時的な通信エラー。相手（Supabase / Square / LINE / Threads）の数分の不調を、
# こちらの「失敗」に変換しないための共通の待ち方。
# ⚠️ 再試行0回だと、1回の502でスクリプトが落ちて無駄な🚨LINEが飛ぶ
# （2026-09-14 22:28 watchdogで実際に起きた。Supabaseは数分で回復していた）。
# 待ち時間は 5→20→60秒（合計85秒）。単発の502だけでなく「1〜2分続いて自然に戻る」
# 不調まで吸収するため（2026-09-15 Sol指摘#3。0/5/10秒では10秒で諦めていた）。
_RETRY_CODES = (429, 500, 502, 503, 504)
_RETRY_WAITS = (5, 20, 60)
_RETRY_ERRORS = (urllib.error.URLError, TimeoutError, OSError, http.client.IncompleteRead)


# 実行全体の持ち時間。再試行の待ちが対象件数ぶん積み上がって、ジョブの制限時間を
# 超える（＝cancelled になり失敗通知からも外れる）のを防ぐ。
# 各スクリプトが main の先頭で start_run() を呼び、ジョブ上限より短い値を入れる。
_RUN_DEADLINE = 0.0


def start_run(budget_sec: int):
    """この実行に使ってよい秒数を決める（ワークフローのジョブ上限より短くすること）。"""
    global _RUN_DEADLINE
    _RUN_DEADLINE = time.monotonic() + budget_sec
    print(f"[budget] この実行の持ち時間：{budget_sec}秒")


def run_time_left() -> float:
    """残り秒数。start_run を呼んでいなければ無制限を意味する大きな値。"""
    return (_RUN_DEADLINE - time.monotonic()) if _RUN_DEADLINE else float("inf")


def urlopen_retry(req, *, timeout: int = 20, waits=_RETRY_WAITS, label: str = "",
                  deadline: float = 0.0, budget=None):
    """urlopen の再試行つき版。返り値は body（bytes）。
    待っても直らないもの（401/403/404・URL間違いなど）は再試行せず即失敗させる。
    持ち時間（start_run / deadline）を超える通信も待ちもしない。"""
    name = label or "通信"
    # budget＝「今から何秒使ってよいか」。呼び出し側が自分の時計（テストで差し替えられる等）で
    # 残り時間を持っている場合はこちらを使う。monotonic を呼ぶのは botlib 側だけにする。
    # ⚠️ 0 を「制限なし」と解釈してはいけない。持ち時間を使い切った状態で再試行を
    # 続けると、締切を越えてから投稿要求を送る＝二重投稿の防止が効かなくなる
    # （2026-09-19 テスト㊴㊸で実際に検出）。None のときだけ制限なし
    if budget is not None and not deadline:
        deadline = time.monotonic() + max(float(budget), 0.0)
    last = None
    for i, wait in enumerate((*waits, None)):
        left = min(run_time_left(),
                   (deadline - time.monotonic()) if deadline else float("inf"))
        if left <= 0:
            raise RuntimeError(f"{name}：持ち時間を使い切りました（{type(last).__name__ if last else '未通信'}）") from last
        try:
            # ⚠️ 残り時間より長いtimeoutを指定しない。1回の遅い応答で持ち時間を
            # 食い潰すと、保存や通知の時間が残らない（2026-09-15 Sol指摘#2）。
            # 持ち時間の指定が無いとき left は無限大なので、int にせずそのまま通す
            t = timeout if left == float("inf") else min(timeout, max(1, int(left)))
            with urllib.request.urlopen(req, timeout=t) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code not in _RETRY_CODES:
                raise
            last = e
        except _RETRY_ERRORS as e:
            last = e
        if wait is None:
            break
        if min(run_time_left(), (deadline - time.monotonic()) if deadline else float("inf")) <= wait:
            print(f"[retry] {name}：残り時間が足りないので再試行を打ち切ります")
            break
        print(f"[retry] {name} 一時不調（{i + 1}/{len(waits) + 1}）: {last}"
              f" → {wait}秒待って再試行")
        time.sleep(wait)
    raise RuntimeError(f"{name}に失敗: {type(last).__name__}: {last}") from last


def json_retry(req, **kw):
    """urlopen_retry の結果をJSONとして読む。
    ⚠️ 空ボディを None で返さない。呼び出し側が「0件」と誤読して、連携済みの人を
    未連携と判断したり、ページングを途中で打ち切ったりする（2026-09-15 Sol指摘#1）。"""
    label = kw.get("label") or "通信"
    body = urlopen_retry(req, **kw)
    if not body or not body.strip():
        raise RuntimeError(f"{label}：中身が空の応答が返りました（0件と区別できません）")
    return json.loads(body)


def line_post_retry(req, *, timeout: int = 10, label: str = "LINE送信"):
    """LINE送信の再試行。⚠️ 同じ X-Line-Retry-Key を付けたリクエストを使い回すこと。
    受理済みなのに応答だけ失われた場合、再送すると 409 と x-line-accepted-request-id が
    返る＝「もう届いている」。これを失敗にすると、無駄な🚨が飛び、次の実行で
    新しいキーの同じ通知を二重に送ってしまう（2026-09-15 Sol指摘#2）。"""
    try:
        return urlopen_retry(req, timeout=timeout, label=label)
    except urllib.error.HTTPError as e:
        if e.code == 409 and e.headers is not None \
                and e.headers.get("x-line-accepted-request-id"):
            print(f"[retry] {label}：すでに受理済みでした（409・二重送信しません）")
            return b""
        raise


def json_list_retry(req, **kw):
    """一覧を取る用。配列で返ってくることまで確かめる（辞書のエラー応答を0件にしない）。"""
    data = json_retry(req, **kw)
    if not isinstance(data, list):
        raise RuntimeError(f"{kw.get('label') or '通信'}：一覧のはずが {type(data).__name__} が返りました")
    return data


def load_json(path: str, default):
    """JSONファイルを読む。無い場合は default。壊れている場合も default だが、
    「ファイルなし」と区別できるよう stderr に警告を出す（静かな状態巻き戻りの検知用）。"""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:
        print(f"[botlib] JSON破損を検出（defaultで継続）: {path}: {e}", file=sys.stderr)
        return default


def save_json(path: str, data) -> None:
    """一時ファイル→os.replace のアトミック書き込み。
    直書きだと書き込み途中の kill でファイルが壊れ、次回読み込みが黙って
    初期状態に巻き戻る（used_posts喪失→過去ネタの重複投稿の温床）。"""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ── 生成コンテンツの最終バリデーション ─────────────────────────
# Claude生成の投稿がプールに入る直前の防波堤。プロンプト側で禁止していても
# 生成グリッチ・指示逸脱は起きるため、コード側で機械的に落とす。
NG_CONTENT_PATTERNS = (
    # 薬機法・景表法系の断定/保証（エステ・ダイエット商材で特にリスク）
    r"治[るりしせ]|治療|完治",
    r"(シミ|しみ|シワ|しわ|セルライト)が消え",
    r"絶対(に)?(痩せ|効果|結果|変わ)",
    r"必ず(痩せ|効果|結果)",
    r"100\s*[%％]痩せ|１００\s*[%％]",
    r"効果を保証|保証します",
    # 生成失敗・プロンプト漏れの痕跡
    r"申し訳ありません|作成できません|できかねます|As an AI|I cannot",
    # ハングル等のグリッチ（音節・字母・互換字母）
    r"[ᄀ-ᇿ㄰-㆏ꥠ-꥿가-퟿]",
    # ダッシュ（彩さん「絶対に使わない」・AIっぽい記号の筆頭。媒体を問わず全アカウント共通）
    r"——|—",
)


import re as _re_dash

DASH_RE = _re_dash.compile(r"[—–―]{1,3}")


def strip_dashes(post):
    """ダッシュ（——・—）を取り除く。**捨てずに直して通す**。

    生成AIはダッシュを自然に使うため、NG語として落とすだけだと1回分（15本）が
    全滅して在庫が補充できない（2026-11-06 ファミリエの morning が全件落ちた）。
    彩さんの「ダッシュは絶対に使わない」は守りつつ、投稿そのものは活かす。
    文末・行末にあるものは削除し、文中にあるものは「、」に置き換える。"""
    def fix(text):
        def rep(m):
            after = text[m.end():m.end() + 1]
            return "" if after in ("", "\n", "。", "、", "！", "？") else "、"
        return DASH_RE.sub(rep, text)
    if isinstance(post, list):
        return [fix(x) if isinstance(x, str) else x for x in post]
    return fix(post) if isinstance(post, str) else post


def validate_post_content(post, *, min_len: int = 20, max_len: int = 500,
                          tree_parts: tuple = (2, 3)) -> str:
    """投稿1本（str または ツリー=list[str]）を検証し、問題なければ "" を、
    問題があれば理由を返す。呼び出し側は理由が返ったらプールに入れない。"""
    import re as _re
    parts = post if isinstance(post, list) else [post]
    if isinstance(post, list) and not (tree_parts[0] <= len(parts) <= tree_parts[1]):
        return f"ツリーのpart数が不正({len(parts)})"
    for p in parts:
        if not isinstance(p, str):
            return f"文字列でない要素({type(p).__name__})"
        s = p.strip()
        if len(s) < min_len:
            return f"短すぎる({len(s)}字)"
        if len(s) > max_len:
            return f"長すぎる({len(s)}字)"
        for pat in NG_CONTENT_PATTERNS:
            m = _re.search(pat, s)
            if m:
                return f"NG表現「{m.group(0)}」"
    return ""


# ── LINE通知 ──────────────────────────────────────────────────
def _default_token() -> str:
    """管理者通知の既定トークン: Claude通知Bot優先 → とうこさんLINEにフォールバック"""
    return os.environ.get("ADMIN_NOTIFY_LINE_TOKEN") or os.environ.get("LINE_CHANNEL_ACCESS_TOKEN", "")


# とうこさんLINEチャンネルでの管理者(黒木さん)User ID。
# broadcast禁止時のpush宛先。Secret LINE_ADMIN_USER_ID があれば優先し、
# 無い場合のフォールバック値は SAAS_SPEC.md に記載済みの公開情報（トークン無しでは何もできないID）。
_ADMIN_UID_FALLBACK = "Ucf261a250763ff136250262e4639e9ee"


def line_broadcast(text: str, token: str = "", *, timeout: int = 10) -> bool:
    """管理者向けLINE通知。失敗しても例外を投げず、ログを残して False。
    token 未指定時は ADMIN_NOTIFY_LINE_TOKEN → LINE_CHANNEL_ACCESS_TOKEN の順で解決。

    ⚠️ broadcastを使うのは Claude通知Bot（友だち=管理者のみ）の時だけ。
    とうこさんLINE等の顧客が友だちにいるチャンネルでは、broadcastすると
    管理者アラートが顧客全員に配信されてしまうため、管理者への push に自動で切り替える
    （2026-07-12 総点検指摘「broadcast→push化」対応）。"""
    token = token or _default_token()
    if not token:
        print(f"[line] トークン無しのため未送信: {text[:60]}", file=sys.stderr)
        return False
    try:
        admin_bot = os.environ.get("ADMIN_NOTIFY_LINE_TOKEN", "")
        if admin_bot and token == admin_bot:
            # Claude通知Bot: 友だちは管理者1人だけなのでbroadcastで安全
            url = f"{LINE_API}/broadcast"
            payload = {"messages": [{"type": "text", "text": text}]}
        else:
            # 顧客が友だちにいるチャンネル（とうこさんLINE等）: 管理者へ直接push
            uid = os.environ.get("LINE_ADMIN_USER_ID", "") or _ADMIN_UID_FALLBACK
            url = f"{LINE_API}/push"
            payload = {"to": uid, "messages": [{"type": "text", "text": text}]}
        body = json.dumps(payload).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=timeout)
        # 障害通知(🚨/⚠️/🔑)を送れた印。workflowの failure() 通知ステップは
        # この印があれば重複送信をスキップする（1障害＝broadcast複数通の浪費を防ぐ）
        try:
            if any(m in text for m in ("🚨", "⚠️", "🔑")):
                with open(".line_notified", "w") as f:
                    f.write("1")
        except Exception:
            pass
        # 2経路目：GITHUB_ENV。印ファイルが書けなかった回に workflow の汎用通知と
        # 二重で届くのを防ぐ（2026-09-14 Sol 4巡目）
        try:
            env_path = os.environ.get("GITHUB_ENV")
            if env_path and any(m in text for m in ("🚨", "⚠️", "🔑")):
                with open(env_path, "a", encoding="utf-8") as f:
                    f.write("line_notified=1\n")
        except Exception:
            pass
        return True
    except Exception as e:
        print(f"::error::[line] 通知送信失敗（処理は継続・通知は届いていない）: {e}", file=sys.stderr)
        return False


def line_push(user_id: str, text: str, token: str, *, timeout: int = 10) -> int:
    """特定ユーザーへのLINE push（クライアント宛て等）。失敗時は例外を投げる
    （宛先指定の送信は黙って失敗させない）。戻り値はHTTPステータス。"""
    body = json.dumps({"to": user_id, "messages": [{"type": "text", "text": text}]}).encode()
    req = urllib.request.Request(
        f"{LINE_API}/push",
        data=body,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status


# ── 判断材料投稿の事実照合 ─────────────────────────────────────
# 「このサロンを選ぶ判断材料」投稿は、場所・料金・営業時間という**確かめられる事実**を
# 書く。プロンプトで禁じても生成はときどき逸脱するので、ヒアリング内容と機械で
# 突き合わせて、書いていない数字が客先のアカウントに出ないようにする（2026-09-13 Sol指摘#1）。
# ⚠️ 判定できない書き方（漢数字の金額・住所・駅名）は「通す」ではなく「落とす」。
# 落として困るのは在庫が1本減ることだけだが、通して困るのは客先に嘘が出ること。

_ZEN = str.maketrans("０１２３４５６７８９，：．－−‐―〜～", "0123456789,:.----~~")
# ¥12,000 / 12,000円 / 1万円 / 3千円
# ⚠️ 「1.5万円」を「5万円」と読むと、登録が5万円のサロンで1.5万円が通ってしまう
# （2026-09-13 Sol 6巡目）。数字の途中から拾わないよう (?<![0-9.]) を付ける。
_MONEY_RE = re.compile(
    r"[¥￥]\s*(?<![0-9.])([0-9][0-9,]*)"
    r"|(?<![0-9.])([0-9]+(?:\.[0-9]+)?)\s*万\s*([0-9][0-9,]*)?\s*(千)?\s*(?:円|(?![人回件本歩年台軒名日月分秒個枚色歳倍kgcm]))"
    r"|(?<![0-9.])([0-9]+(?:\.[0-9]+)?)\s*千\s*(?:円|(?![人回件本歩年台軒名日月分秒個枚色歳倍kgcm]))"
    r"|(?<![0-9.])([0-9]+(?:\.[0-9]+)?)\s*百\s*円"
    r"|(?<![0-9.])([0-9][0-9,]*)\s*円")
# 「一万円」「五千円」など、メニュー欄と突き合わせようがない書き方。
# ⚠️ 先頭を漢数字（一〜九・十・百）に限る。そうしないと「1万円」の「万円」にも当たって
# 正しい投稿まで落ち、判断材料が永久に空になる（2026-09-13 Sol 3巡目）。
_KANJI_MONEY_RE = re.compile(
    r"(?<![0-9])[〇一二三四五六七八九十百][〇一二三四五六七八九十百千万億]{0,7}\s*円")
# 「徒歩3分」「車で5分」など、距離の言い切り
_ACCESS_RE = re.compile(r"(徒歩|車で|バスで)\s*(?:約)?\s*([0-9]+)\s*分")
# 時刻（9:30 / 9時 / 9時30分 / 9時半 / 午後6時）
_TIME_RE = re.compile(
    r"(午前|午後)?\s*([0-9]{1,2})\s*(?::\s*([0-9]{2})|時\s*(?:(半)|([0-9]{1,2})\s*分)?)")
# 営業時間の話をしている文か（「受け付ける」も拾う）
_BIZ_WORD_RE = re.compile(r"営業|受付|受け付|オープン|開店|閉店|定休|お待ちして|承って|お受け")
_LASTCALL_WORD_RE = re.compile(r"最終受付|最終のご案内|受付終了|受付|受け付")
_LAST_RE = re.compile(r"最終受付|最終のご案内|受付終了|最後に受け付|最後の受付")
# 「営業時間は9:30〜17:30です」のように、範囲そのものを営業時間だと言っている文
_RANGE_CTX_RE = re.compile(r"営業|受付|受け付|オープン|開店|閉店|承って|お受け|やって|ご案内")
_OPEN_WORD_RE = re.compile(r"営業|オープン|開店|受付|受け付|お待ちして")
_CLOSE_WORD_RE = re.compile(r"営業|オープン|やって|閉店|お待ちして|承って|お受け")
# 「七時」「十時半」など、営業時間欄と突き合わせられない書き方
_KANJI_TIME_RE = re.compile(r"[〇一二三四五六七八九十]{1,3}\s*時")
# 「9時から18時まで」「9:00〜18:00」のような時間の範囲
_TIME_PREFIX = r"(?:午前|午後|朝|昼|夕方|夕|夜|深夜)?\s*"
_TIME_RANGE_RE = re.compile(
    _TIME_PREFIX + r"[0-9]{1,2}\s*(?::[0-9]{2}|時(?:半|[0-9]{1,2}分)?)"
    r"\s*(?:から|〜|~|-|–|ー|より)\s*" + _TIME_PREFIX +
    r"[0-9]{1,2}\s*(?::[0-9]{2}|時(?:半|[0-9]{1,2}分)?)")
# 住所・駅名など、ヒアリングに無ければ確かめようがない場所の言い切り。
# ⚠️ 前の文字を丸ごと巻き込むと「当店は渋谷区」で照合が外れ、末尾だけで照合すると
# 「架空谷区」の「谷区」や「9丁目」の「丁目」で通ってしまう（2026-09-13 Sol 4・5巡目）。
# そこで、地名の語尾から**助詞・句読点に当たるまで前へ1文字ずつ遡って**地名を1つに切り出す。
# 「5-12-18」「99-99」のような番地表記も照合対象にする。
# ⚠️ 「3-5回」「1-2ヶ月」は範囲であって住所ではないので、単位が続く物は除く。
# ⚠️ 「区別」「市販」「町内」のように、語尾の直後に字が続いて別の言葉になる物は地名ではない
_PLACE_RE = re.compile(
    r"[ぁ-んァ-ヶー一-龥々0-9]{1,8}(?:駅|丁目|番地|番[0-9]{1,4}号)"
    r"|[ぁ-んァ-ヶー一-龥々0-9]{1,8}市(?![販場民長立制営議役外])"
    r"|[ぁ-んァ-ヶー一-龥々0-9]{1,8}区(?![別分域画間切内])"
    r"|[ぁ-んァ-ヶー一-龥々0-9]{1,8}町(?![内中会民長工])"
    r"|[ぁ-んァ-ヶー一-龥々0-9]{1,8}村(?![社民長])"
    r"|[0-9]{1,4}(?:-[0-9]{1,4}){1,2}")
# 「3-12回」「10-20分」は範囲であって住所ではない。単位が続く物は住所として見ない
_RANGE_UNIT_RE = re.compile(
    r"^\s*(?:回|本|ヶ月|ヵ月|か月|カ月|分|人|日|週|年|度|割|倍|名|kg|cm|mm|%|％|時|:|万|千|円)")
_HIRAGANA_HEAD_RE = re.compile(r"^[ぁ-ん]+")
# 地名に見えるが地名ではない普通の言葉（落として在庫を減らすだけなので明示的に除く）
_PLACE_STOPWORDS = {
    "都市", "地方都市", "地区", "下町", "市街", "市販", "市場", "区別", "区分",
    "町内", "町中", "村社会", "繁華街", "各市", "各区",
    "この町", "その町", "うちの町", "この市", "この村", "この区",
}


def _money_tokens(text: str) -> set:
    """本文に出てくる金額を、円単位の数字（文字列）の集合で返す。"""
    out = set()
    for m in _MONEY_RE.finditer((text or "").translate(_ZEN)):
        yen, man, man_sub, man_sen, sen, hyaku, plain = m.groups()
        if yen:
            out.add(yen.replace(",", ""))
        elif man:
            v = float(man) * 10000
            if man_sub:
                v += float(man_sub.replace(",", "")) * (1000 if man_sen else 1)
            out.add(str(int(v)))
        elif sen:
            out.add(str(int(float(sen) * 1000)))
        elif hyaku:
            out.add(str(int(float(hyaku) * 100)))
        elif plain:
            out.add(plain.replace(",", ""))
    return out


def _time_tokens(text: str) -> set:
    """本文に出てくる時刻を H:MM の形にそろえて返す。

    「午後6時」「9時半」も、営業時間欄の「18:00」「9:30」と同じ形にしてから比べる
    （そうしないと正しい書き方まで落ちる。2026-09-13 Sol 3巡目）。"""
    out = set()
    for m in _TIME_RE.finditer((text or "").translate(_ZEN)):
        ampm, hh, mm_colon, han, mm_fun = m.groups()
        hour = int(hh)
        minute = 30 if han else int(mm_colon or mm_fun or 0)
        if ampm == "午後" and hour < 12:
            hour += 12
        if hour > 24 or minute > 59:
            continue
        out.add(f"{hour}:{minute:02d}")
    return out


def _place_matches(text: str) -> list:
    """本文の地名らしい部分を「そのまま」返す（前の文字も付いたまま）。

    ⚠️ 「3-12回」「10-20分」は範囲表記。正規表現の否定先読みで外すと、数字を短く
    取り直して「3-1」を住所として拾ってしまう（2026-09-13 Sol 7巡目）。
    だから拾ってから、後ろに単位が続く物を落とす。"""
    text = (text or "").translate(_ZEN)
    out = []
    for m in _PLACE_RE.finditer(text):
        token = m.group(0).strip()
        if token[0].isdigit() and _RANGE_UNIT_RE.match(text[m.end():]):
            continue        # 数字だけの並び＋単位＝範囲表記
        out.append(token)
    return out


# 番地（5-12-18 / 99-99）と丁目・番地表記は、末尾一致を許すと
# 「99-12-18」が登録の「5-12-18」の一部と一致して通ってしまう（2026-09-13 Sol 7巡目）。
# こういう数字の住所は、丸ごと同じでなければ通さない。
_ADDR_NUM_RE = re.compile(r"[0-9]{1,4}-[0-9]{1,4}(?:-[0-9]{1,4})?")
_CHOME_RE = re.compile(r"[0-9]{1,4}\s*(?:丁目|番地|番(?:[0-9]{1,4})号)")


def _place_known(match: str, known_place: str) -> bool:
    """切り出した地名が、ヒアリングの所在地に書かれているか。

    ⚠️ 「当店は渋谷区」のように前の文字が混ざるので末尾から切って照合するが、
    2文字まで許すと「架空谷区」が「谷区」で通ってしまう。
    **3文字以上の切り出しだけ**を見る（元が2文字ならその形のまま照合する）。
    ⚠️ 数字の住所（5-12-18 / 1丁目）は末尾一致を許さず、丸ごと一致だけを通す。"""
    if _ADDR_NUM_RE.fullmatch(match):
        return match in set(_ADDR_NUM_RE.findall(known_place))
    if _CHOME_RE.search(match):
        # ⚠️ 1つ目だけ見ると「渋谷区1丁目99番99号」の 1丁目 だけで通ってしまう。
        # 出てくる番地表記は**全部**登録どおりであることを要求する（Sol 7巡目）
        theirs = {x.replace(" ", "") for x in _CHOME_RE.findall(known_place)}
        for mine in _CHOME_RE.findall(match):
            if mine.replace(" ", "") not in theirs:
                return False
        # 数字が合っていても、その前の地名までそろっているか見る
        head = match[:_CHOME_RE.search(match).start()]
        return not head or any(head[i:] in known_place
                               for i in range(len(head) - min(3, len(head)) + 1))
    # ⚠️ 末尾一致を無条件に許すと「東渋谷区」が「渋谷区」で通る（Sol 7巡目）。
    # 切り出せるのは、直前が助詞（ひらがな）のところだけにする。
    if match in known_place:
        return True
    lowest = min(3, len(match))
    for i in range(1, len(match) - lowest + 1):
        if "ぁ" <= match[i - 1] <= "ん" and match[i:] in known_place:
            return True
    return False


def _ordered_times(text: str) -> list:
    """本文に出てくる時刻を、出てきた順に分（数値）で返す。前後の逆転を見るため。"""
    out = []
    for m in _TIME_RE.finditer((text or "").translate(_ZEN)):
        ampm, hh, mm_colon, han, mm_fun = m.groups()
        hour = int(hh)
        minute = 30 if han else int(mm_colon or mm_fun or 0)
        if ampm == "午後" and hour < 12:
            hour += 12
        if hour > 24 or minute > 59:
            continue
        out.append(hour * 60 + minute)
    return out


def _hours_span(hours: str):
    """営業時間欄（9:30〜18:00 など）を (開始の分, 終了の分) にする。読めなければ None。"""
    times = _ordered_times(hours)
    # ⚠️ 最後の時刻を閉店時刻にしてはいけない。「9:30〜17:30（最終受付16:30）」だと
    # 16:30が閉店になり、正しい17:30が「営業時間の外」で落ちる（2026-09-13 実データで発生）
    if len(times) >= 2 and min(times) < max(times):
        return min(times), max(times)
    return None


def _allowed_money(salon: dict) -> set:
    """このサロンの投稿に書いてよい金額（ヒアリングに実在する数字だけ）。"""
    price_ok = str(salon.get("価格を投稿に記載してもOKですか？", "")).strip()
    menu = " ".join([
        str(salon.get("提供メニューと価格帯（箇条書きでOK）", "")),
        str(salon.get("一番の売りメニュー・最も結果が出やすい施術", "")),
    ])
    if price_ok == "はい（具体的な金額を投稿に出してOK）":
        return _money_tokens(menu)
    if price_ok == "体験・初回コースの価格のみOK":
        # 「初回」「体験」の直後、次の区切りまでに書かれている金額だけを許す。
        # ⚠️ 単純に「40字以内」にすると「初回8,800円／通常14,850円」の通常価格まで
        # 許可に入る（2026-09-13 Sol指摘）。区切り記号と「通常」で必ず切る。
        allowed = set()
        for m in re.finditer(r"(初回|体験)", menu):
            window = menu[m.start():m.start() + 40]
            # ⚠️ 区切りに「,」を入れてはいけない。「8,800円」の中のカンマで切れて
            # 金額そのものが消える（許可がゼロになり、正しい初回価格まで落ちる）
            cut = re.search(r"[／/、・\n（(]|通常|定価|回目|以降|以後", window[2:])
            if cut:
                window = window[:cut.start() + 2]
            allowed |= _money_tokens(window)
        return allowed
    return set()        # 「いいえ」も、読み取れない回答も、金額は書かせない


def _hours_facts(hours: str):
    """営業時間欄を (開店, 閉店, 最終受付 or None) の分数にする。読めなければ None。"""
    h = (hours or "").translate(_ZEN)
    last = None
    m = re.search(r"最終受付|最終のご案内|受付終了", h)
    if m:
        t = _ordered_times(h[m.end():m.end() + 14])
        last = t[0] if t else None
        h = h[:m.start()]
    times = _ordered_times(h)
    # ⚠️ 最後の時刻を閉店にしてはいけない。「9:30〜17:30（最終受付16:30）」で
    # 16:30が閉店になり、正しい17:30が落ちる（2026-09-13 実データで発生）
    if len(times) >= 2 and min(times) < max(times):
        return min(times), max(times), last
    return None


def _fmt(mins: int) -> str:
    return f"{mins // 60}:{mins % 60:02d}"


def _hours_violation(text: str, hours: str):
    """営業時間について書いていることが、ヒアリングと合っているか。

    ⚠️ 文単位で見る。全文をまとめて見ると「朝7時に家を出て」のような生活の時刻まで
    営業時間として落ちる（2026-09-13 Sol指摘）。
    ⚠️ ただし「最終受付についてご案内します。」「夜22時です。」のように
    次の文へ話がまたぐことがある。時刻を含まない営業の文は、次の文へ文脈を持ち越す。
    ⚠️ 「◯時から◯時まで」の範囲表記は、開店・閉店そのものの言い切りとして扱う。"""
    norm = (text or "").translate(_ZEN)
    facts = _hours_facts(hours)
    allowed = _time_tokens(hours)

    def _check(t, kind):
        if facts is None:
            return None if t in allowed else f"ヒアリングに無い時刻（{t}）"
        open_m, close_m, last_m = facts
        if kind == "最終受付":
            if last_m is None:
                return f"ヒアリングに最終受付の記載が無い（{t}）"
            return None if t == _fmt(last_m) else f"ヒアリングと違う最終受付（{t}）"
        if kind == "開店":
            return None if t == _fmt(open_m) else f"ヒアリングと違う開店時刻（{t}）"
        if kind == "閉店":
            return None if t == _fmt(close_m) else f"ヒアリングと違う閉店時刻（{t}）"
        h, mm = t.split(":")
        if not (open_m <= int(h) * 60 + int(mm) <= close_m):
            return f"営業時間の外の時刻（{t}）"
        return None

    carry = False       # 直前の文が「営業の話だが時刻が無い」だったか
    for sent in re.split(r"[。！？\n]", norm):
        if not sent.strip():
            continue
        biz = bool(_BIZ_WORD_RE.search(sent))
        times_here = list(_TIME_RE.finditer(sent))
        if not (biz or carry):
            carry = False
            continue
        # ⚠️ 漢数字の時刻は「時刻が無い文」に見えるので、持ち越し判定より先に見る
        if _KANJI_TIME_RE.search(sent):
            return "漢数字の時刻（営業時間欄と突き合わせられない）"
        if biz and not times_here:
            carry = True            # 「最終受付についてご案内します。」→ 次の文へ持ち越す
            continue
        carry = False

        # 「9:30〜17:30」「9時から18時まで」の範囲表記は開店・閉店の言い切り
        rng = _TIME_RANGE_RE.search(sent)
        if rng and _RANGE_CTX_RE.search(sent):
            # ⚠️ 文字列で並べ替えると "17:30" < "9:30" になり、開店と閉店が入れ替わる
            order = _ordered_times(rng.group(0))
            if len(order) >= 2 and order[0] >= order[-1]:
                return f"時間の前後が逆（{rng.group(0)}）"
            if len(order) >= 2:
                for t, kind in ((_fmt(order[0]), "開店"), (_fmt(order[-1]), "閉店")):
                    r = _check(t, kind)
                    if r:
                        return r
                continue

        for m in times_here:
            got = _time_tokens(m.group(0))
            if not got:
                continue
            t = sorted(got)[0]
            after = sent[m.end():m.end() + 10]
            before = sent[max(0, m.start() - 10):m.start()]
            around = before + after
            kind = None
            if _LAST_RE.search(around) or ("まで" in after and _LASTCALL_WORD_RE.search(after)):
                kind = "最終受付"
            elif re.search(r"開店|オープン|開き|開けて", after[:6]) or \
                    (("から" in after or "より" in after) and _OPEN_WORD_RE.search(sent)):
                kind = "開店"
            elif re.search(r"閉店|終了", after[:6]) or \
                    ("まで" in after and _CLOSE_WORD_RE.search(sent)):
                kind = "閉店"
            r = _check(t, kind)
            if r:
                return r
    return None


# 予約先URLなどのリンク。中に数字とハイフンが入っているため、住所や金額として
# 拾ってしまう（2026-09-13 実害：つばめの巣の予約URL 2008022680-0gNljz7e の
# 「2680-0」を番地と誤認し、判断材料が15本すべて落ちた）
_URL_RE = re.compile(r"https?://\S+|\S+\.(?:jp|com|net|link|ee|me|be|co)\S*", re.I)


def _strip_urls(text: str) -> str:
    return _URL_RE.sub(" ", text or "")


def judge_fact_violation(text: str, salon: dict):
    """判断材料投稿が、ヒアリングに無い事実を書いていないか。違反なら理由を返す。"""
    # ⚠️ リンクの中身は本文の主張ではない。先に外す
    text = _strip_urls(str(text or ""))

    if _KANJI_MONEY_RE.search(text):
        return "漢数字の金額（メニュー欄と突き合わせられない）"
    allowed = _allowed_money(salon)
    for money in _money_tokens(text):
        if money not in allowed:
            return f"ヒアリングに無い金額（{money}円）"

    location = str(salon.get("所在地（最寄り駅・徒歩時間）", ""))
    loc_norm = location.translate(_ZEN)
    loc_access = {(m.group(1), m.group(2))
                  for m in _ACCESS_RE.finditer(loc_norm)}
    for m in _ACCESS_RE.finditer(text.translate(_ZEN)):
        if (m.group(1), m.group(2)) not in loc_access:
            return f"ヒアリングに無い所要時間（{m.group(0)}）"
    # 駅名・丁目・市区町村は、所在地欄に同じ書き方が無ければ確かめようがない
    known_place = loc_norm + " " + str(salon.get("サロン名", ""))
    for place in _place_matches(text):
        # 「この地区」のような普通の言い回しは、先頭のひらがなを外した形で除外語を見る
        stripped = _HIRAGANA_HEAD_RE.sub("", place)
        if place in _PLACE_STOPWORDS or stripped in _PLACE_STOPWORDS:
            continue
        if not _place_known(place, known_place):
            return f"ヒアリングに無い場所（{place}）"

    reason = _hours_violation(text, str(salon.get("営業時間", "")))
    if reason:
        return reason

    if re.search(r"instagram|インスタ", text, re.I):
        return "本文にInstagram誘導が入っている（投稿時に自動で付くため二重になる）"
    return None


def judge_fact_violations(post, salon):
    """単発でもツリーでも使える事実照合。違反理由（無ければ None）。

    ⚠️ 各部を別々に見るだけだと、1部目「最後に受け付けるのは」→
    2部目「夜22時です」のように**部をまたいだ嘘**が通る（2026-09-13 Sol指摘#1）。
    各部に加えて、つなげた全文にも当てる。"""
    parts = [post] if isinstance(post, str) else [x for x in (post or []) if isinstance(x, str)]
    for part in parts:
        reason = judge_fact_violation(part, salon)
        if reason:
            return reason
    if len(parts) > 1:
        return judge_fact_violation("\n\n".join(parts), salon)
    return None


# ── 会話型ルール（全アカウント共通）────────────────────────────────────
# 2026-11-10 鷺さんの指摘（打ち合わせ＋晶子先生へのLINE）で追加。
# 「情報を出す人」ではなく「相談したいと思われる人」になるための書き方を、
# 個人・ベモーレ・うらかたさん公式・クライアント全アカウントの生成に効かせる。
CONVERSATION_RULES_FILE = "GENERATE_RULES_conversation.md"


def load_conversation_rules() -> str:
    """全アカウント共通の会話型ルールを読む。

    ⚠️ 読めなかったら落とす。黙って続けると全アカウントの文体が
    静かに説明型へ戻り、誰も気づけない（沈黙の失敗を作らない）。
    ワークフローの失敗通知に乗せて人に知らせる。
    """
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                        CONVERSATION_RULES_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            text = f.read().strip()
    except OSError as e:
        raise RuntimeError(
            f"会話型ルール {CONVERSATION_RULES_FILE} が読めません（全アカウントの文体が"
            f"元に戻るため生成を中止します）: {e}")
    if len(text) < 500:
        raise RuntimeError(
            f"会話型ルール {CONVERSATION_RULES_FILE} の中身が短すぎます（{len(text)}字）。"
            f"壊れている可能性があるので生成を中止します")
    return text


# ── 1行目が「宣言」になっていないか ───────────────────────────────
# 2026-11-10 彩さん「一言目が話しかけてる感じしない。堅い」。
# 実際に出た例：「予約が埋まってるのに、疲れてる方に聞いてほしい話です。」
# 声に出しては言わない言い方（〜話です／〜書きます）は呼びかけでなく予告。
# 「〜聞いてほしくて。」「〜聞いてほしいです。」も、実際に声をかけるときは使わない
# （2026-11-10 彩さん「またこのパターン。実際こうやって話しかけません」）。
# 「〜に聞いてほしい！」のように言い切る形はOKなので、言いさし・丁寧形だけを止める。
_STIFF_OPENING = re.compile(
    r"(話です|内容です|向けて書きます|お話しします|紹介します|お伝えします|"
    r"書いていきます|書いてみます|書きます|読んでいただきたい内容|"
    r"聞いてほしくて|聞いてほしいです|聞いていただきたいです|読んでほしくて)")


# ── 書くAI（2026-12-15 彩さんOK「ベモーレと個人とうらかたさんだけ変える」）──────────
# この3アカウントの投稿の文は WRITER_MODEL が書く。呼べなかった・読めなかった時は今までのAIで書く。
# クライアントのアカウントは今までどおり。
WRITER_MODEL = "claude-fable-5-2"
# 書く前に考える量。既定（high）だと3本書くのに今のAIの6〜12倍の出力を使い、12本で120〜150秒かかった。
# low は12本で87秒・出力8,756（2026-12-15 見本で実測）。
WRITER_EFFORT = os.environ.get("WRITER_EFFORT") or "low"
WRITER_MAX_TOKENS = 16000
WRITER_ACCOUNTS = {"bemolle_diet", "aya_kuroki_ai", "urakata_san_official"}
DEFAULT_GEN_MODEL = "claude-sonnet-4-6"
# 100万トークンあたりのドル（入力・キャッシュ書込・キャッシュ読込・出力）
_PRICES = {WRITER_MODEL: (8, 10, 0.20, 40), DEFAULT_GEN_MODEL: (3, 3.75, 0.30, 15)}


def writer_model(account: str) -> str:
    """このアカウントの文を書くAI。今までどおりのアカウントは ""。"""
    return WRITER_MODEL if account in WRITER_ACCOUNTS else ""


def usage_usd(model: str, inp: int, cache_write: int, cache_read: int, out: int) -> float:
    p = _PRICES[WRITER_MODEL] if str(model or "").startswith(WRITER_MODEL) else _PRICES[DEFAULT_GEN_MODEL]
    return (inp * p[0] + cache_write * p[1] + cache_read * p[2] + out * p[3]) / 1_000_000


# 「うち」を一人称に使わない（台帳：Threadsは「うち」を使わない＝「私」「ベモーレ」「当サロン」）。
# 読む人の心の声（「」『』の中）と、「小さいうちの方が」「5つのうち3つ」は当てない。
_UCHI = re.compile(r"(?<![ぁ-んァ-ヶ一-龥0-9０-９])うち(?=[はもがのにでを、])")
_QUOTED = re.compile(r"[「『][^」』]*[」』]")


def uchi_reason(post):
    """一人称の「うち」があれば理由を返す。問題なければ None。"""
    parts = post if isinstance(post, (list, tuple)) else [post]
    for part in parts:
        m = _UCHI.search(_QUOTED.sub("", str(part or "")))
        if m:
            return "一人称に「うち」を使っている（「私」「ベモーレ」「当サロン」にする）"
    return None


def stiff_opening_reason(post):
    """1部目の1行目が宣言になっていれば理由を返す。問題なければ None。"""
    if isinstance(post, (list, tuple)):
        head = str(post[0] if post else "")
    else:
        head = str(post or "")
    first = head.split("\n", 1)[0]
    m = _STIFF_OPENING.search(first)
    if m:
        return f"1行目が話しかけでなく宣言になっている（「{m.group(1)}」）"
    return None


# ── 1行目の使い回しを止める ─────────────────────────────────────
# 2026-11-14 在庫を測ると、うらかたさん133本中53本・個人214本中33本が、ほかの投稿と
# 同じ1行目だった。上位はすべて会話型ルールに書いた「呼びかけの例文」の丸写し
# （「ひとりでサロンを回してる方！」8回など）。例文はそのまま使わせず、在庫や
# 同じ回の中で同じ1行目が重なったら保存しない。
def _rule_examples() -> set:
    """会話型ルールに例として書いた「」の中身（呼びかけ・1行目の例）。"""
    try:
        text = load_conversation_rules()
    except Exception:            # noqa: BLE001 読めなければ例文の照合だけ省く
        return set()
    out = set()
    for m in re.finditer(r"「([^「」\n]{6,60}[！？。])」", text):
        out.add(re.sub(r"^【[^】]+】", "", m.group(1)).strip())
    return out


def _first_line(post) -> str:
    head = post[0] if isinstance(post, (list, tuple)) and post else post
    return str(head or "").split("\n", 1)[0].strip()


def drop_reused_openings(new_posts, existing_posts, label: str = "") -> list:
    """例文の丸写し・在庫と同じ1行目・同じ回で重なった1行目の投稿を外して返す。"""
    examples = _rule_examples()
    seen = {_first_line(p) for p in (existing_posts or [])}
    kept, n_example, n_dup = [], 0, 0
    for p in new_posts or []:
        first = _first_line(p)
        bare = re.sub(r"^【[^】]+】", "", first).strip()
        if bare in examples:
            n_example += 1
            continue
        if first in seen:
            n_dup += 1
            continue
        seen.add(first)
        kept.append(p)
    if n_example or n_dup:
        print(f"[openings] {label}: 例文の丸写し{n_example}本・1行目の重複{n_dup}本を除外")
    return kept


# ── 交流の回（2026-11-27 鷺さん「スレッズがずっとノウハウばかりなので、もっと
#    コメントや交流できるような発信も心がけたい」→ 彩さん「個人アカウントと
#    Bemolleのアカウントに反映させて欲しい」）──────────────────────────
# 測ったところ、締めが問いかけで終わる投稿は個人22%（181本中40本）・ベモーレ19%（125本中24本）。
# ツリーの2部目（自分の返信）を除いた他の人からのコメントは、
# 直近60本で個人 約12件・ベモーレ1件だった。
# ルールには「毎バッチに1〜2本」としか書いておらず、本数の指定が弱かった。
INTERACT_ACCOUNTS = {"aya_kuroki_ai", "bemolle_diet"}
INTERACT_SHARE = 2          # 2本に1本を交流の回にする（2026-11-30 彩さん「会話を意識した方向を増やしてほしい」。11/27は3本に1本）
_ASK_END = re.compile(
    r"[？?]\s*$|(ますか|ませんか|ましたか|でしたか|ですか|でしょうか)。?\s*$|"
    r"教えて(ください|いただけ|ほしい|ね)|聞かせて(ください|いただけ|ほしい)")


def closing_line(post) -> str:
    """投稿の最後の1行（URLやInstagramの案内は除く）。"""
    last = post[-1] if isinstance(post, list) else post
    lines = [l.strip() for l in str(last).strip().splitlines()
             if l.strip() and "http" not in l and "instagram.com" not in l and "lin.ee" not in l]
    return lines[-1] if lines else ""


def is_interactive(post) -> bool:
    """相手が答えられる問いかけで終わっているか。"""
    return bool(_ASK_END.search(closing_line(post)))


def interact_quota(count: int) -> int:
    return max(1, count // INTERACT_SHARE)


_EVENT_HEAD = "### 本人が話した場面"
_EVENT_SKIP = "交流の回には使わない"


def interact_events(rules: str) -> list:
    """ルールの「本人が話した場面」の節から、交流の回に使える出来事を取り出す。

    行頭が「- **見出し**」の項目だけを1つの出来事とする（字下げした注意書きは一緒に付ける）。
    「交流の回には使わない」と書いた項目は外す（食べ方・仕組みの良さなど、説明になる素材）。"""
    return _events_under(rules, _EVENT_HEAD)


def _events_under(rules: str, head: str) -> list:
    if not rules or head not in rules:
        return []
    body = rules.split(head, 1)[1]
    body = re.split(r"\n#{2,3} ", body, 1)[0]
    events, cur = [], None
    for line in body.splitlines()[1:]:
        if line.startswith("- **"):
            cur = [line[2:].strip()]
            events.append(cur)
        elif line.startswith("  ") and line.strip() and cur is not None:
            cur.append("  " + line.strip())
        else:
            cur = None
    return ["\n".join(e) for e in events if _EVENT_SKIP not in e[0]]


_SLOT_ORDER = ("morning", "noon", "evening")


def assign_events(events: list, slot: str, n: int, seed=None, slots=None) -> list:
    """朝・昼・夜で出来事が重ならないように割り振る。

    朝・昼・夜は別々に作るので、お互いに何を書いたか分からない。任せると同じ出来事が
    何本も出る（2026-11-30 試し：12本中、在庫の話3本・レジの話2本）。
    同じ日は同じ並びになるよう日付で混ぜ、枠ごとに別の出来事を渡す。"""
    import random
    from datetime import datetime, timedelta, timezone
    slots = tuple(slots or _SLOT_ORDER)      # 割り振る先の枠（ひとことの枠を外す時に渡す）
    if not events or slot not in slots:
        return []
    if seed is None:
        seed = datetime.now(timezone(timedelta(hours=9))).strftime("%Y-%m-%d")
    order = list(events)
    random.Random(str(seed)).shuffle(order)
    return order[slots.index(slot)::len(slots)][:max(0, n)]


# ── 遊び・本音の回／昼の「ひとこと」（2026-12-19 彩さん決定）─────────────────
# 鷺さん 2026-12-18「スレッズとかもみんな真面目にただノウハウを言ってるだけになっちゃってるから
# 誰も集まんなくなっちゃってる」。彩さん：遊び・本音の回は10本に3本／ひとことは昼に1日1本。
PLAY_ACCOUNTS = {"aya_kuroki_ai"}
# 「スクショ保存しておくと便利です」のような保存を促す締めを書かないアカウント（2026-12-19 彩さん決定）
NO_SAVE_CTA_ACCOUNTS = {"aya_kuroki_ai"}
_SAVE_CTA = re.compile(r"スクショ|保存しておくと|保存して(おいて|ください|ね)|見返せるように保存")


def save_cta_reason(salon_name, post):
    if salon_name not in NO_SAVE_CTA_ACCOUNTS:
        return None
    text = "\n".join(post) if isinstance(post, (list, tuple)) else str(post or "")
    return "保存を促す締めが入っている" if _SAVE_CTA.search(text) else None
PLAY_SHARE = 0.3
_PLAY_HEAD = "### 遊び・本音の素材"


def play_quota(count: int) -> int:
    return max(1, round(count * PLAY_SHARE))


def play_events(rules: str) -> list:
    """ルールの「遊び・本音の素材」の節の出来事（行頭が「- **」の項目）。"""
    return _events_under(rules, _PLAY_HEAD)


def _play_pick(rules: str, slot: str, m: int, seed=None, salon_name: str = "") -> list:
    """この枠の遊び・本音の回に使う話。素材が足りない時は、足りないことを記録に出して、ある分だけ返す。"""
    if m <= 0:
        return []
    # ひとことの枠（昼）は遊びの話を別に使うので、割り振る先から外す
    slots = tuple(s for s in _SLOT_ORDER if s != HITOKOTO_SLOT.get(salon_name))
    picked = assign_events(play_events(rules), slot, m, seed, slots=slots)
    if len(picked) < m and slot in slots:
        # 黙って本数を減らさない（2026-12-19 Sol指摘）。素材を足せば埋まる
        print(f"[generate] {salon_name} {slot}: 遊び・本音の素材が足りず {m}本の指定に対して"
              f"{len(picked)}本（素材を足すと埋まります）")
    return picked


def _play_block(n: int, picked: list) -> str:
    if not picked:
        return ""
    lines = "\n".join(f"【遊び{i}】{e}" for i, e in enumerate(picked, 1))
    return f"""

=== 遊び・本音の回（必ず守る・2026-12-19）===
交流の回{n}本のうち **{len(picked)}本は「遊び・本音の回」** にする。サロンの仕事の話ではなく、下の話だけで1本にする。
{lines}

- 上の話1つにつき1本だけ作る。**書いてあるとおりに書く。出来事・数字・時期・人の言葉を足さない**
- 仕事のコツ・削減の話・教訓につなげない。AIの話につなぐなら「AIで効率化しているのに、本人はこれ」という落差の1文だけ
- **自分へのツッコミか心の声をタメ口で1か所以上入れる**（「なんで。」「全く進歩してない。」）。読者への文は敬語のまま
- 熱のある言葉（めちゃくちゃ・本当に・日常茶飯事）は残す。整った説明の文に均さない
- 終わりは、本音のひとことか、一言で答えられる軽い問い（「同じような方、いますか。」）"""


HITOKOTO_SLOT = {"aya_kuroki_ai": "noon"}
# ひとことを在庫へ足すか。False の間は定時の補充がひとことを作らない＝昼は今までの投稿が出る。
# 試し生成（preview_gen）はこの値に関係なく作れる。数と中身を確かめてから True にする
HITOKOTO_REFILL_ON = True       # 2026-12-19 試し生成12本の数と中身・Solの確認（修正してGo→直した）の後に入れた
HITOKOTO_STOCK_MAX = 12         # 未使用のひとことをこれ以上は持たない（同じ話のくり返しを増やさない）
HITOKOTO_MIN, HITOKOTO_MAX, HITOKOTO_LINES = 20, 90, 5
_HITOKOTO_NG = re.compile(r"黒木です|https?://|スクショ|保存して|プロフィール|フォロー|コメント")
_HITOKOTO_CALL = re.compile(r"(方|さん|オーナー)[！!]\s*$|聞いてほしい|聞いてください")


def is_hitokoto_slot(salon_name, slot) -> bool:
    return HITOKOTO_SLOT.get(str(salon_name or "")) == slot


def hitokoto_reason(p):
    """昼の「ひとこと」として保存してよいか。問題があれば理由、よければ None。

    1部だけ・短い・呼びかけも名乗りも案内も無い、自分の場面のひとりごと。"""
    if isinstance(p, (list, tuple)):
        if len(p) != 1:
            return "ひとことは1部だけ"
        p = p[0]
    if not isinstance(p, str) or not p.strip():
        return "文字列でない"
    s = p.strip()
    if not (HITOKOTO_MIN <= len(s) <= HITOKOTO_MAX):
        return f"長さが{len(s)}字（{HITOKOTO_MIN}〜{HITOKOTO_MAX}字）"
    lines = [l for l in s.splitlines() if l.strip()]
    if len(lines) > HITOKOTO_LINES:
        return f"{len(lines)}行ある（{HITOKOTO_LINES}行まで）"
    if _HITOKOTO_NG.search(s):
        return "名乗り・案内・リンクが入っている"
    if _HITOKOTO_CALL.search(lines[0]):
        return "1行目が呼びかけになっている"
    return None


def is_hitokoto_post(salon_name, slot, texts) -> bool:
    """配信の直前に見る。ひとことの枠（個人の昼）の、1部だけの短い投稿か。

    ⚠️ 枠も見る。形だけで決めると、朝・夜で2部目が欠けたツリーまで名乗りなしで出る（2026-12-19 Sol指摘）。
    在庫に文字列で入っていた物かどうかは、選んだ所（post_saas.pick_post）が覚えていて、呼ぶ側が確かめる。"""
    if not is_hitokoto_slot(salon_name, slot):
        return False
    if isinstance(texts, str):
        texts = [texts]
    return bool(texts) and len(texts) == 1 and hitokoto_reason(texts[0]) is None


def keep_hitokoto(arr, label: str = "") -> list:
    """作ったひとことのうち、在庫に入れてよい物だけを返す。本番と試し生成で同じ検査を使う。"""
    out = []
    for x in arr if isinstance(arr, list) else []:
        if isinstance(x, list) and len(x) == 1:
            x = x[0]
        why = hitokoto_reason(x) or validate_post_content(x) or uchi_reason(x)
        if why:
            print(f"[generate] {label}: ひとことの検査で除外 → {why}: {str(x)[:50]}")
        else:
            out.append(x)
    return out


def hitokoto_prompt(count: int, said: list) -> tuple:
    """昼の「ひとこと」を作る時の (出力形式, 依頼文)。本番と試し生成で同じ文を使う。"""
    output_format = f"""=== 出力形式（厳守）===
必ずJSON配列だけを返してください。各要素は **1本の投稿の文字列**（ツリーにしない・配列にしない）です。
["1本目の本文", "2本目の本文"]
※1本は{HITOKOTO_MIN + 5}〜{HITOKOTO_MAX - 10}字・2〜4行。改行は\\nで表現。
JSON配列以外の文字は一切出力しないでください。説明文も不要です。"""
    said_block = "\n".join(f"- {str(x)[:60]}" for x in said[-60:]) or "（まだありません）"
    user_prompt = f"""昼の「ひとこと」を{count}本作ってください。

「ひとこと」は、ノウハウも呼びかけも無い、黒木さん本人のひとりごとです（2026-12-19 彩さん決定）。
読んだ人が「この人、こんな人なんだ」と笑える1本にします。

必ず守ること：
- **呼びかけ・名乗り・読者への質問・コツ・教訓・案内を書かない**。自分の場面と、それへのツッコミだけ
- 素材は、ルールの「遊び・本音の素材」「本人が話した場面」「AIのギャップ」「黒木さん自身のストーリー」に書いてある事実だけ。
  **出来事を作らない。数字・時期・場所・ほかの人の言葉を足さない**
- ⚠️ **素材に無い「その後」「結末」「続きの行動」を足さない**。足してよいのは、その瞬間の心の声だけ
  - ❌「それからキッチンを封印しました」「家に戻ったら、ドアのところにぶら下がっていました」
    「丸一日そのまま過ごしました」「もう取りに行く気力がない」（どれも素材に無い作り話）
  - ⭕「なんで。」「またやった。」「全く進歩してない。」（その瞬間のツッコミ）
- 実況かひとりごとの形で、タメ口で書く（「ゴミ、持ってない。」「なんで。」）。最後の1行だけ敬語で落としてもよい
- 「AIで効率化しているのに、本人はこれ」という落差につなぐのは、{count}本のうち半分まで
- 同じ出来事は{count}本の中で2本まで。2本目は切り口を変える
- 「うち」を使わない（「私」）。移動は自転車。関西弁にしない。絵文字・ハッシュタグなし
- 熱のある言葉（めちゃくちゃ・本当に・日常茶飯事）を残す

形の見本（この文そのものは使わない）：
ゴミ捨て場まで来た。
ゴミ、持ってない。
AIで何でも効率化してる人間が、これです。

すでに出した・在庫にある「ひとこと」（同じ出来事を同じ切り口で書かない）：
{said_block}"""
    return output_format, user_prompt


def interact_prompt(count: int, rules: str = "", slot: str = "", seed=None, salon_name: str = "") -> str:
    """生成の指示文に足す、交流の回の本数指定。本番と試し生成で同じ文を使う。

    ⚠️ 最初は「締めを問いかけにする」と書いたが、実績と合わなかった（2026-11-27 実測）。
    個人アカウントの直近45本で、問いで終わる11本はコメント0件。コメントが付いた3本は
    どれも問いなしで、自分の場面・失敗・生活を開いた投稿だった。
    なので核は「教えない＋自分を開く」。問いは終わり方の1つにすぎない。"""
    n = interact_quota(count)
    # 遊び・本音の回（個人だけ）。素材が足りない・無い時は _play_pick が記録に出す＝黙って省かない
    play = _play_pick(rules, slot, min(n, play_quota(count)), seed, salon_name) if salon_name in PLAY_ACCOUNTS else []
    m = len(play)
    return f"""
=== 交流の回（必ず守る・2026-11-27）===
{count}本のうち **{n}本は「交流の回」** にする。ルール内の「交流の回」の節に従う。
- 交流の回は**教えない**。コツ・手順・答え・一般論・理由の説明を書かない
- 代わりに、**自分の具体的な場面・失敗・生活のひとこま**を1つ開く（ルールに書かれている素材だけ。作らない）
- 終わり方は2つのどちらか：
  (a) 本音や生活のひとことで終える（説明しきらない。教訓にしない）
  (b) 相手が一言で答えられる問いで終える（はい・いいえ／AかB／ひとこと）
  ※ (a) と (b) を半分ずつにする。問いばかりにしない
- 予約・LINE・リンク・保存の案内で終えない
- 「コメントで聞いてください」「次回聞いてください」は使わない（質問の受付は交流ではない）
- 交流の回どうしで、同じ場面・同じ問いを使わない。**同じ出来事は、今回作る全部の中で1本だけ**
- ⚠️ **出来事を作らない・事実を変えない**。その場の自分の動きや心の声を少し足すのはよいが、
  時期・数字・ほかの人の言葉や行動・原因や結末は、ルールに書かれていること以外を足さない
  （例：素材が「発注を忘れて欠品した」なら、「施術中に気づいた」「お客様に『今日買おうと
    思ってたのに』と言われた」は事実が増えるので足さない）
- 素材に合う出来事がもう無いときは、作らずに (b) の「一言で答えられる問い」の回にする
残りの{count - n}本も、教えて終わりにしない（説明しきらず、本音のひとことで終える）。""" + (
        _assigned_block(rules, slot, n - m, seed) + _play_block(n, play))


def _assigned_block(rules: str, slot: str, n: int, seed=None) -> str:
    picked = assign_events(interact_events(rules), slot, n, seed)
    if not picked:
        return ""
    lines = "\n".join(f"【出来事{i}】{e}" for i, e in enumerate(picked, 1))
    rest = n - len(picked)
    return f"""

=== 今回の交流の回で使う出来事（機械が割り振った。これ以外の出来事で交流の回を作らない）===
{lines}

- 上の出来事1つにつき、交流の回を1本だけ作る（{len(picked)}本）。{f"残りの{rest}本は、出来事を使わず (b) の一言で答えられる問いの回にする。" if rest > 0 else ""}
- **出来事そのものは、上に書いてあるとおりに書く。** その場の細部を少し足すのはよい
  （2026-11-30 彩さん「細部を少し足すのはOKです」）。例：「また最初から数え直す」
  「『今日も帰れないな』と思いながら」のような、その場面の自分の動きや心の声
- 足さないもの（事実が変わるもの）：別の出来事、時期（月末・翌朝・何年前）、金額・回数の数字、
  ほかの人の言葉や行動（お客様・スタッフ・主人が言ったこと）、出来事の原因や結末
- 細部は1本に1〜2か所まで。細部で話を作らない
- 別々の出来事を1本に混ぜない。ほかの素材（言われがちなこと・事業の数など）とも混ぜない
- **「今は〜できるようにしています」「仕組みを作ってからは〜」のような、解決した側の文を入れない。**
  しんどかった側・迷っていた側にとどまって終える
- 言葉づかいは、目の前の人に話すときのです・ます調にする（「数えていた。」のような言い切りにしない）"""

# 教える言葉（ノウハウ型の目安）。在庫の測定で参考として数える
_TEACH = re.compile(
    r"しましょう|してください|てみてください|が大切|が大事|ポイント|コツ|方法|おすすめ|"
    r"理由は|原因は|見直し|意識し|スクショ|保存して")


def is_teaching(post) -> bool:
    text = "\n".join(post) if isinstance(post, list) else str(post)
    return bool(_TEACH.search(text))
