#!/usr/bin/env python3
"""
Threadsサブスクシステム - サロン別投稿生成スクリプト

Googleスプレッドシートからサロン情報を読み込み、
Claude APIでそのサロン専用の投稿文を生成してJSONに保存する。

使い方:
  python3 generate_saas_posts.py               # 全サロン処理
  python3 generate_saas_posts.py "ベモーレ"    # 指定サロンのみ
"""

import json
import os
import sys
import re
import time
import urllib.request
import urllib.parse
from pathlib import Path

import anthropic
import gspread
from google.oauth2.service_account import Credentials
from botlib import strip_dashes as _strip_dashes

SPREADSHEET_ID = "1Af6ZnH7Ghzn1APpVrFy5nFlftNaIX5YOeSvfFjSdU-U"
# スクール版（晶子サロンアカデミー等）の回答シート。createSchoolForm 実行後の SPREADSHEET_ID をここに入れる。
# 空文字のままなら従来どおりサロンのみ処理（スクールはスキップ）。
SCHOOL_SPREADSHEET_ID = "1sX130Vbe0UBrCjkLuAM68UbfbLv4wVpAQmee9Od5kps"
# ナポリ（napori_mark）版。個人事業主向けコンサル「弱者のマーケティング」専用の回答シート。
# サロン・スクールとは別の物語/感情ドリブン生成。誘導ゴール＝Instagramフォロー。日付付きイベント告知は作らない。
# ※このSAをシートに共有（閲覧者以上）しないと読めない：threads-saas-bot@claude-code-connect-494302.iam.gserviceaccount.com
NAPORI_SPREADSHEET_ID = "1GdlAeBQD5iGgaLPuiOioJNHI0LAIwNV5Xt-C2K0WlJ4"
SERVICE_ACCOUNT_FILE = os.path.join(os.path.dirname(__file__), "google_service_account.json")
# 生成物の出力先。private リポ運用時は環境変数 POSTS_DIR で切替（公開リポに顧客ファイルを置かない）。
POSTS_DIR = os.environ.get("POSTS_DIR") or os.path.join(os.path.dirname(__file__), "posts_saas")
GENERATE_COUNT = 15
# 週1実行で消費は7本/週。閾値5だと生成失敗が1回あるだけで翌週前に枯渇する
# （2026-07-06 うらかたeveningのJSON失敗→7-12枯渇の反省）。1週間分＋余裕を持たせる。
# 在庫を厚くしたい時だけ POOL_THRESHOLD で上書きする（例：作り直した直後に積み増す）。
# 指定しなければ従来どおり10本。通常投稿だけが対象で、判断材料プールは変えない。
THRESHOLD = int(os.environ.get("POOL_THRESHOLD") or 10)

SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
ADMIN_LINE_TOKEN = os.environ.get("ADMIN_NOTIFY_LINE_TOKEN", "")


# ⚠️ LINEの配信数には上限がある。通知してよいのは
#   ①何かが止まっている ②トラブル ③彩さんが手を動かす必要がある
#   ④彩さんが「通知して」と言ったもの
# の4つだけ（2026-09-14 本人指示「使える件数が決まっている」）。
# それ以外（投稿が続くのに知らせるだけの警告）は print だけにしてログに残す。
# さらに、1回の実行で最大1通にまとめる（サロン11件×枠3つ＝理論上66通になる作りだった）。
_ALERTS: list = []


def _alert(text: str):
    """要対応の警告を溜める。実行の最後に1通のLINEへまとめて送る。

    同じ文面は1回しか入れない（APIの使用上限のように、全サロンで同じ理由が
    並ぶと同じ行が何度も出る。2026-11-12 実際に2回並んだ）。
    """
    print(f"[saas][要対応] {text}")
    if text not in _ALERTS:
        _ALERTS.append(text)


# GitHub Actions では自分で送らず、要対応の本文をこのファイルに書き出す。
# 送るのはワークフロー最後の1ステップだけ（生成の失敗・保存の失敗・中断を全部そこで1通に束ねる）。
# ローカル実行など（未設定）のときだけ自分でLINEを送る（2026-09-14 Sol 2巡目：送り手を一本化）。
ALERT_FILE = os.environ.get("SAAS_ALERT_FILE", "")


def _flush_alerts() -> bool:
    """溜めた要対応を渡す（ファイル or LINE 1通）。何も無ければ何もしない。
    戻り値＝渡せたか。渡せなかった回は呼び出し側が非0で終わり、ワークフローに拾わせる。"""
    if not _ALERTS:
        return True
    body = "\n".join(f"・{t}" for t in _ALERTS)
    _ALERTS.clear()
    if ALERT_FILE:
        try:
            with open(ALERT_FILE, "a", encoding="utf-8") as f:
                f.write(body + "\n")
            return True
        except OSError as e:
            print(f"[saas] 要対応をファイルに書けませんでした: {e}")
            return False
    text = (f"🚨 SaaS投稿生成で要対応があります\n\n{body}\n\n"
            f"saas_generate.yml を手動実行するか、Claudeに伝えてください。")
    # LINEの本文上限5000字はUTF-16単位（絵文字は2単位）。Pythonのlenで数えると
    # 絵文字だらけの本文が上限超えで拒否される（2026-09-14 Sol指摘#6）
    tail = "\n\n（長すぎるため以下省略。全文はActionsのログ参照）"
    if _u16len(text) > 4900:
        text = _cut_u16(text, 4900 - _u16len(tail)) + tail
    return _notify_admin(text)


def _u16len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _cut_u16(s: str, limit: int) -> str:
    """UTF-16単位で limit 以内に切る。文字の途中では切らない。"""
    out, used = [], 0
    for ch in s:
        n = _u16len(ch)
        if used + n > limit:
            break
        out.append(ch)
        used += n
    return "".join(out)


def _notify_admin(text: str) -> bool:
    """管理者LINE（Claude通知Bot）へ通知。失敗しても生成処理は止めない。
    戻り値＝実際に届いた（HTTP 200）か。"""
    if not ADMIN_LINE_TOKEN:
        return False
    try:
        req = urllib.request.Request(
            "https://api.line.me/v2/bot/message/broadcast",
            data=json.dumps({"messages": [{"type": "text", "text": text}]}).encode(),
            headers={"Authorization": f"Bearer {ADMIN_LINE_TOKEN}",
                     "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"[saas] 管理者通知失敗（続行）: {e}")
        return False

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/drive.readonly",
]


def normalize_threads_id(raw: str) -> str:
    """Threads IDを正規化（全角＠・半角@・大文字・前後スペース・全角英数を吸収）"""
    if not raw:
        return ""
    s = str(raw).strip()
    # 全角英数記号 → 半角に変換
    s = s.translate(str.maketrans(
        "０１２３４５６７８９ＡＢＣＤＥＦＧＨＩＪＫＬＭＮＯＰＱＲＳＴＵＶＷＸＹＺａｂｃｄｅｆｇｈｉｊｋｌｍｎｏｐｑｒｓｔｕｖｗｘｙｚ．＿－",
        "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz._-"
    ))
    # 先頭の @ または ＠ を全部除去（連続していても）
    while s and s[0] in ("@", "＠"):
        s = s[1:]
    # 末尾スペース除去・小文字化（Threads usernameは大文字小文字を区別しない）
    return s.strip().lower()


# ── シート読み込みの一時障害リトライ（2026-08-29追加）────────────────────
# Google Sheets APIは 500/503/429 を一時的に返すことがある（2026-08-28に503で生成が停止）。
# 1回失敗しただけで止めると、そのぶんクライアントの在庫補充が遅れ🚨も飛ぶ。
# post_saas.py と同じ考え方で、一時障害のときだけ段階的に待って粘る。
SHEET_RETRY_WAITS = [20, 60, 150]  # 合計4回試行（最大約4分）


def _is_transient_sheet_error(e) -> bool:
    s = str(e)
    if any(c in s for c in ("[500]", "[502]", "[503]", "[504]", "[429]")):
        return True
    return any(w in s.lower() for w in
               ("unavailable", "internal error", "backend error", "rate limit",
                "quota exceeded", "timed out", "timeout", "connection reset"))


def _sheet_with_retry(fn, label: str):
    """シート読み込みを一時障害に強くする。恒久的なエラー（権限・ID間違い）は即座に投げる。"""
    import time as _t
    for i in range(len(SHEET_RETRY_WAITS) + 1):
        try:
            return fn()
        except Exception as e:
            if i == len(SHEET_RETRY_WAITS) or not _is_transient_sheet_error(e):
                raise
            wait = SHEET_RETRY_WAITS[i]
            print(f"[saas] {label}: 一時障害のため{wait}秒後に再試行 "
                  f"({i + 1}/{len(SHEET_RETRY_WAITS)}): {str(e)[:120]}")
            _t.sleep(wait)


def _keep_latest_answer(records, label):
    """同じThreads IDの回答が複数ある時は、一番下の行（＝あとから出した新しい回答）だけを使う。
    フォームは追記式なので、行の順番がそのまま回答の順番になる。
    ⚠️ 2026-10-28：アイリスの中村さんが店名・予約先・トーンを変えて出し直したのに、
    上にある5月の古い回答が使われ続けていた（あとの行は「重複定義」として捨てられていた）。
    IDが空の行は見分けられないのでそのまま残す。"""
    latest = {}
    order = []
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            out.append(rec)
            continue
        tid = normalize_threads_id(rec.get("Threadsのアカウント名（@から始まるID）", ""))
        if not tid:
            out.append(rec)
            continue
        if tid not in latest:
            order.append(tid)
        else:
            print(f"[saas] {label}: @{tid} の回答が複数あります → 新しい方（下の行）を使います")
        latest[tid] = rec
    return out + [latest[t] for t in order]


def load_sheet_data():
    def _read():
        creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
        gc = gspread.authorize(creds)
        return gc.open_by_key(SPREADSHEET_ID).get_worksheet(0).get_all_records()
    return _keep_latest_answer(_sheet_with_retry(_read, "サロンシート"), "サロンシート")


def load_school_data():
    """スクール版の回答シートを読み込み、共通パイプラインが使うキーへエイリアスして返す。"""
    if not SCHOOL_SPREADSHEET_ID:
        return []
    try:
        def _read():
            creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
            gc = gspread.authorize(creds)
            return gc.open_by_key(SCHOOL_SPREADSHEET_ID).get_worksheet(0).get_all_records()
        records = _keep_latest_answer(_sheet_with_retry(_read, "スクールシート"), "スクールシート")
    except Exception as e:
        print(f"[saas] スクールシート読み込みスキップ（共有設定/IDを確認）: {e}")
        return []
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec["_type"] = "school"
        # 共通の識別キー（名前・Threads ID）へエイリアス
        if not rec.get("サロン名"):
            rec["サロン名"] = rec.get("スクール・アカデミー名", "")
        if not rec.get("Threadsのアカウント名（@から始まるID）"):
            rec["Threadsのアカウント名（@から始まるID）"] = rec.get("ThreadsのアカウントID（@から始まるID）", "")
        out.append(rec)
    return out


def load_napori_data():
    """ナポリ（弱者のマーケティング・コンサル）の回答シートを読み込み、共通キーへエイリアスして返す。"""
    if not NAPORI_SPREADSHEET_ID:
        return []
    try:
        def _read():
            creds = Credentials.from_service_account_file(SERVICE_ACCOUNT_FILE, scopes=SCOPES)
            gc = gspread.authorize(creds)
            return gc.open_by_key(NAPORI_SPREADSHEET_ID).get_worksheet(0).get_all_records()
        records = _keep_latest_answer(_sheet_with_retry(_read, "ナポリシート"), "ナポリシート")
    except Exception as e:
        print(f"[saas] ナポリシート読み込みスキップ（共有設定/IDを確認）: {e}")
        return []
    out = []
    for rec in records:
        if not isinstance(rec, dict):
            continue
        rec["_type"] = "napori"
        # 共通の識別キー（名前・Threads ID）へエイリアス
        if not rec.get("サロン名"):
            rec["サロン名"] = (rec.get("投稿で呼ばれたいお名前・呼び方", "")
                             or rec.get("お名前", ""))
        if not rec.get("Threadsのアカウント名（@から始まるID）"):
            rec["Threadsのアカウント名（@から始まるID）"] = rec.get("ThreadsのアカウントID（@から始まるID）", "")
        out.append(rec)
    return out


def load_local_salons():
    """フォーム回答シートを使わず、リポジトリ内の定義からサロンを読み込む。
    B2B（うらかたさん等）のように、シートではなくインタビュー内容を直接登録するアカウント用。
    各エントリは "_type" を持ち（例 "b2b"）、generate_for_salon でルート分岐される。"""
    path = os.path.join(os.path.dirname(__file__), "saas_local_salons.json")
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"[saas] ローカルサロン読み込みスキップ（{path}）: {e}")
        return []
    return data if isinstance(data, list) else []


# ヒアリングの「価格を投稿に記載してもOKですか？」→ 生成AIへの具体的な指示。
# 生の文字列のまま渡すとAIの解釈頼みになる。未知の回答は安全側（書かない）に倒す。
_PRICE_RULES = {
    "はい（具体的な金額を投稿に出してOK）":
        "メニュー欄に書かれている金額はそのまま書いてよい。書かれていない金額は書かない",
    "体験・初回コースの価格のみOK":
        "初回体験・体験コースの金額だけ書いてよい。通常コースの金額は書かない",
    "いいえ（詳しくはDMまたはHPへ誘導する）":
        "金額は一切書かない。料金に触れるときは「詳しくはDMまたはプロフィールのリンクから」に誘導する",
}
_PRICE_RULE_DEFAULT = "金額は一切書かない（クライアントの指定が読み取れないため安全側に倒す）"

# 「このサロンを選ぶ判断材料」投稿（別プール posts_<name>.judge.json）
# 1回の補充で作る本数と、補充を始める残数のしきい値。
# 通常プールは200本以上あるため、混ぜると数ヶ月先まで出番が来ない。だから別プールにする。
# 補充できなかったサロン（最後にまとめて失敗にしてワークフローの通知に乗せる）
_FAILED_SALONS = []

JUDGE_COUNT = 5
JUDGE_THRESHOLD = 3
# ツリー1部目の上限。狙いは60〜100字。生成のぶれを見込んでここで切る
FIRST_PART_MAX = 160
FIRST_PART_MIN = 25
# 使用済みを数え切れないときは「安全側＝補充」に倒すが、無制限にはしない。
# 障害が続くと毎回15本ずつ積み上がり、モデル呼び出しも増え続ける（2026-09-13 Sol 5巡目）。
# ファイル内の本数がこの上限を超えていたら、数え切れないまま足すのはやめて人を呼ぶ。
BLIND_REFILL_MAX = THRESHOLD * 3
JUDGE_BLIND_REFILL_MAX = JUDGE_THRESHOLD * 3

# 時間帯ごとの読まれ方（通常プールと判断材料プールで共有する）
_SLOT_HINTS = {
    "morning": "朝投稿（7〜8時頃）。1日の始まりに読む人向け。前向きな気づき・軽い問いかけ・背中を押す内容。",
    "noon": "昼投稿（12時頃）。休憩中にサクッと読む人向け。共感・保存したくなる知識・具体的なTips。",
    "evening": "夜投稿（21時頃）。1日の終わりに読む人向け。内省・本音・今日の気づき・静かな共感。",
}


def salon_to_rules(salon: dict) -> str:
    """スプレッドシートの1行をGENERATE_RULES形式のテキストに変換する"""

    tone_map = {
        "丁寧・落ち着いた（ですます調）": "丁寧・落ち着いたですます調。断言は控えめに。",
        "親しみやすい・フレンドリー": "親しみやすく、温かみがある。でも馴れ合いにならない程度の敬語。",
        "プロとして言い切る・強め": "自信を持って言い切る。「ハッキリ言います」「正直に書きます」などの強い導入も使う。",
        "柔らかく共感ベース": "まず共感から入る。「わかります」「私もそうでした」の温度感。",
    }
    emoji_map = {
        "使わない（または最小限）": "絵文字は使わない。または最小限（1〜2個まで）。",
        "適度に使う": "絵文字を適度に使う（投稿あたり2〜4個程度）。",
        "たくさん使う": "絵文字を積極的に使う（投稿あたり5個以上OK）。",
    }

    salon_name = salon.get("サロン名", "")
    owner_name = salon.get("オーナー名（投稿で使うお名前）", "")
    self_pronoun = salon.get("投稿で自分を何と呼びますか？", "私") or "私"
    location = salon.get("所在地（最寄り駅・徒歩時間）", "")
    hours = salon.get("営業時間", "")
    holiday = salon.get("定休日", "")
    threads_id = normalize_threads_id(salon.get("Threadsのアカウント名（@から始まるID）", ""))
    homepage_url = salon.get("ホームページURL", "")
    instagram_id = salon.get("InstagramアカウントID（@から・あれば）", "") or salon.get("インスタグラムのURL", "")
    hotpepper_url = salon.get("ホットペッパービューティーのURL", "")
    reservation_source = salon.get("予約はどこから受けていますか？（メインの予約先）", "")
    line_url = salon.get("LINE公式アカウントのURL（あれば）", "")
    career = salon.get("業界経歴・年数", "")
    open_year = salon.get("サロンのオープン年（何年目ですか）", "")
    staff_info = salon.get("スタッフ人数と特徴（一人運営の場合は一人と記入）", "")
    target = salon.get("メインターゲット（年代・性別・どんな悩みを持つ人）", "")
    new_visitor_concern = salon.get("新規のお客様が最初に来る一番多い理由・悩みは何ですか？", "")
    menu = salon.get("提供メニューと価格帯（箇条書きでOK）", "")
    price_ok = salon.get("価格を投稿に記載してもOKですか？", "")
    price_rule = _PRICE_RULES.get(str(price_ok).strip(), _PRICE_RULE_DEFAULT)
    best_menu = salon.get("一番の売りメニュー・最も結果が出やすい施術", "")
    diff = salon.get("他サロンとの違い・このサロンならではの施術やこだわり", "")
    results = salon.get("お客様の具体的な変化・実績（数字があれば）", "")
    testimonials = (salon.get("印象的なお客様の声・体験談（名前不要・1～3件）", "")
                    or salon.get("印象的なお客様の声・体験談（名前不要・1〜3件）", ""))
    testimonials_ok = salon.get("お客様の声・体験談を投稿に使ってもOKですか？", "")
    result_timeline = (salon.get("結果が出るまでの一般的な目安（例：「○回・○ヶ月で変化を感じる方が多い」）", "")
                       or salon.get("結果が出るまでの一般的な目安（例：〇回・〇ヶ月で変化を感じる方が多い）", ""))
    owner_fail = salon.get("過去の失敗・コンプレックス（「実はこんなだった」という意外な過去）", "")
    turning_point = salon.get("転換点・気づき（何をきっかけに変わったか）", "")
    own_result = salon.get("自分自身で出た成果・結果（数字・具体エピソード）", "") or salon.get("自分自身で出た成果・結果", "")
    why_salon = salon.get("なぜこのサロンを作ったか", "")
    qualifications = salon.get("取得した資格・受講した研修・認定など（あれば）", "")
    owner_habits = salon.get("オーナー自身が毎日続けているケア・習慣（業種に関連するもの）", "")
    owner_lifestyle = salon.get("趣味・ライフスタイル（オーナー自身・業種と無関係でもOK）", "")
    common_mistakes = salon.get("お客様がよくやりがちな間違い・勘違い（3つ程度）", "")
    owner_privacy = salon.get("オーナー自身について投稿に出してOKな情報・出してほしくない情報", "")
    misunderstanding = salon.get("サービスについてお客様に誤解されやすいこと・過去にクレームや問い合わせでこじれた表現", "") or salon.get("過去にクレームになったこと・誤解されやすいこと", "")
    allowed_terms = salon.get("投稿に含めてよい成分名・施術名・商品名（ここに書いたもの以外は使いません）", "")
    post_style = salon.get("特に力を入れてほしい投稿スタイル（当てはまるものをすべて記入）", "")
    post_goal = salon.get("投稿の最終ゴールとして最も重視すること（1つ）", "")
    churn_pattern = (salon.get("途中で来なくなるお客様に多いパターン・理由（わかる範囲でOK）", "")
                     or salon.get("途中で来なくなるお客様に多いパターン・理由", ""))
    seasonal_focus = salon.get("特に集客を強化したい季節・月（あれば）", "")
    competitor_diff = salon.get("お客様がよく比較検討する他サービスや選択肢（ジム・通販・他サロン等）", "")
    stance = salon.get("お客様への向き合い方・こだわり", "")
    ng_words = salon.get("サロンとして「言いたくないこと」「NGワード」", "")
    sns_ng_style = salon.get("自分の発信スタイルのNGライン（やりたくない表現・雰囲気・言葉づかい）", "")
    catchcopy = salon.get("サロンを一言で表すキャッチコピー（あれば）", "")
    owner_words = salon.get("オーナーの口癖・よく使う言葉・フレーズ", "")
    concept_words = salon.get("サロン独自のキーワード・コンセプトワード", "")
    tone = tone_map.get(salon.get("投稿のトーン", ""), "丁寧・落ち着いたですます調。")
    emoji = emoji_map.get(salon.get("絵文字を使いますか？", ""), "絵文字は使わない。")
    booking_url = salon.get("予約先のURL（投稿末尾に誘導するリンク）", "")
    notes = salon.get("その他・自由記入（伝えておきたいこと）", "")

    rules = f"""# {salon_name} Threads投稿生成ルール

## 発信者プロフィール
- **サロン名**：{salon_name}
- **オーナー名**：{owner_name}
- **場所**：{location}
- **営業時間**：{hours}（定休日：{holiday}）
- **Threads**：{threads_id}
{f"- **Instagram**：{instagram_id}" if instagram_id else ""}
{f"- **LINE公式**：{line_url}" if line_url else ""}
{f"- **ホームページ**：{homepage_url}" if homepage_url else ""}
{f"- **ホットペッパービューティー**：{hotpepper_url}" if hotpepper_url else ""}
{f"- **経歴**：{career}" if career else ""}
{f"- **開業**：{open_year}" if open_year else ""}
{f"- **スタッフ**：{staff_info}" if staff_info else ""}

## Threadsの目的
ターゲット層（{target}）に響く投稿でフォロワーを増やし、予約・来店につなげる。
エンゲージメント（いいね・保存・返信）が増える投稿を最優先する。

## Threadsは「街の立ち話」（2026-11-10 追加）
Threadsは、言葉で**近所の人に出会う**場所。写真で店の中を見せるのはInstagram、
1対1で話すのはDM。Threadsの役割は、近所の人に見つけてもらって会話を始めることに絞る。
- 10本のうち2〜3本は、**本文にも地域名を入れる**（上の所在地に書かれている地名だけ。
  「{location}」から読み取れる市区町村・駅名・地域名を使い、無い地名を足さない）
- 店の説明・メニューの説明を並べない。立ち話の長さと温度で書く
- 店舗のサロンが戦う場所は**地域**。広く届けようとせず、近所の人に向けて書く

### 地域名は【】に入れて、1行目のいちばん先に置く
**「【吹田市】」のように、地域名を【】で囲んで1行目の頭に書く。**
近所の人が「私のことだ」と手を止める場所は、文の途中ではなく行の先頭。
- 使う地名は「{location}」から読み取れる市区町村・駅名・町名を1つだけ
- 地名は**お客様が普段使う呼び方**にする（正式な住所表記にしない）
- 10本のうち2〜3本をこの形にする。毎回ではない

### 地域 × 何か（この5つの組み合わせで書く）
1. **地域 × 呼びかけ**：地名で呼んで、その人の状態を当てる
   「【吹田市】在宅ワークの方へ。椅子の高さ、合ってますか？」
2. **地域 × 事実**：確かめられる事実だけを書く（比べない）
   「【〇〇駅前】駅から歩いて3分です。駐車場もあります」
   ⚠️ ヒアリングに書かれている場所・時間・料金だけ。道路の混み具合などは作らない
3. **地域 × 本音**：この土地で何年やってきたか、始めた頃どうだったか
   「【吹田市】お店を開けて〇年。正直、最初の1年は不安しかなかった」
   ⚠️ 年数はヒアリングに開業年が書かれているときだけ使う
4. **地域 × 季節・天気**：その土地の今の気候に合わせた一言
   「今週このあたり、朝が急に冷えますね。こういう日は〜」
   ⚠️ 書いてよいのは季節・天気まで。**近所の店・道路・工事・イベント・混み具合は書かない**
   （ヒアリングに無い＝確かめようがなく、嘘になる）
5. **地域 × あるある**：サロンで実際によく聞く声を、地域の人の言葉として書く
   ⚠️ ヒアリングに書かれている悩み・声だけ。来店の傾向や曜日の混み具合を作らない

### 地域の投稿は「4つの箱」で書く
**① 地域名【〇〇市】＋ ② 誰に ＋ ③ 今日はこれを1つだけ ＋ ④ 問いかけ**
穴うめ：【___】___の方へ。今日は___を1つだけ。（2〜3行）みなさんは___ですか？
例：「【吹田市】立ち仕事の方へ。今日は、仕事終わりの靴の選び方を1つだけ。…みなさんは何足で回していますか？」
長い説明はいらない。4つの箱を埋めるだけにする。

## ネタの型（2026-11-10 追加・バッチの中で散らす）
「今日は何を書こう」で詰まらないように、投稿のネタを型で持つ。
同じ型が3本以上続かないように、1回の生成の中で散らすこと。

1. **よくある質問に答える**：お客様から実際に聞かれそうな質問を1つ立てて答える（「予約なしでも行けますか」「初めてでも大丈夫ですか」）
2. **オーナーの本音**：言いにくいこと・開業前に一番こわかったこと・今でも迷うこと
3. **問いかけ**：読者が一言で答えられる質問で終わる（「朝起きて最初にすること、何ですか」）
4. **ビフォーアフターの中身**：変化そのものより、その人が何をやめて何を続けたか
5. **思い込みを外す**：よく信じられているケア・通い方の思い込みを1つ取り上げる
{f"6. **地域の話**：{location} に通っている方に向けて書く。⚠️ 地名はここに書かれているものだけ。工事・イベント・近所のお店など、ここに無い出来事は作らない" if location else ""}
{f"7. **スタッフの話**：{staff_info} の範囲でだけ書く。⚠️ ここに無い人・名前・エピソードは作らない" if staff_info else ""}

## ターゲット
{target}

{f"新規来店の主な理由・悩み：{new_visitor_concern}" if new_visitor_concern else ""}

## メニュー・サービス
{menu}

一番の売り：{best_menu}

{f"他サロンとの違い・こだわり：{diff}" if diff else ""}

## お客様の実績・体験談

### 変化・実績（数字）
{results}

{f"### 印象的なお客様の声（そのまま引用可）{chr(10)}{testimonials}" if testimonials else ""}

{f"### 結果が出るまでの目安{chr(10)}{result_timeline}" if result_timeline else ""}

## オーナーのストーリー（投稿の核・最重要）

### 過去の失敗・コンプレックス（ギャップ素材）
{owner_fail}

### 転換点・気づき
{turning_point}

### 自分自身で出た成果（具体的数字・エピソード）
{own_result}

### なぜこのサロンを作ったか
{why_salon}

{f"### 取得資格・研修（権威性・信頼訴求の素材）{chr(10)}{qualifications}" if qualifications else ""}

{f"### オーナー自身が毎日続けているケア・習慣（ライフスタイル投稿の素材）{chr(10)}{owner_habits}" if owner_habits else ""}

{f"### 趣味・ライフスタイル（人柄投稿の素材）{chr(10)}{owner_lifestyle}" if owner_lifestyle else ""}

## よくある間違い・業界の誤解（刺す投稿・保存型投稿の素材）
{common_mistakes if common_mistakes else "（未記入）"}

{f"## 競合・比較検討される選択肢（差別化投稿の素材）{chr(10)}お客様がよく比較するもの：{competitor_diff}{chr(10)}→ これらと比較したときのベネフィットを投稿素材として活用する。" if competitor_diff else ""}

{f"## 来なくなるパターン・離脱防止（継続訴求投稿の素材）{chr(10)}{churn_pattern}{chr(10)}→ このパターンを先回りして解消する投稿を定期的に入れる。" if churn_pattern else ""}

{f"## 集客強化時期（季節性投稿の素材）{chr(10)}{seasonal_focus}の時期は特に来店誘導を強化する投稿を増やす。" if seasonal_focus else ""}

## サロンの理念・お客様への向き合い方
{stance}

## キャッチコピー
{catchcopy if catchcopy else "（未設定）"}

## このオーナー固有の言葉・文体の個性（差別化の核・必ず反映する）
{f"口癖・よく使う言葉：{owner_words}" if owner_words else "口癖：（未記入）"}
{f"独自コンセプトワード：{concept_words}" if concept_words else "独自コンセプトワード：（未記入）"}
→ 上記の言葉・表現を自然な形で投稿に織り込み、このオーナーにしか書けない文体を作ること。
→ 他のどのサロンとも被らない個性を出すことが最優先。一般的・テンプレート的な表現は避ける。

## 価格・体験談の投稿使用ルール（クライアント指定）
{f"価格記載：{price_ok}" if price_ok else "価格記載ルール：未指定"}
{f"体験談使用：{testimonials_ok}" if testimonials_ok else "体験談使用ルール：未指定"}

## NGワード・避けるべき表現（クライアント指定）
{ng_words if ng_words else "特になし"}

{f"## 発信スタイルのNGライン（クライアント指定）{chr(10)}{sns_ng_style}" if sns_ng_style else ""}

{f"## 誤解を招く表現・クレーム防止（必ず守る）{chr(10)}{misunderstanding}" if misunderstanding else ""}

{f"## 使ってよい成分名・施術名・商品名（これ以外は創作しない）{chr(10)}{allowed_terms}" if allowed_terms else ""}

{f"## オーナー自身についてのOK/NG情報{chr(10)}{owner_privacy}" if owner_privacy else ""}

{f"## 投稿スタイルの優先度（クライアント指定）{chr(10)}{post_style}" if post_style else ""}

{f"## 投稿の最終ゴール（CTAの方向性）{chr(10)}{post_goal}に向けてCTAを組み立てる。" if post_goal else ""}

## 予約先
{f"予約受付：{reservation_source}" if reservation_source else ""}
{booking_url if booking_url else "プロフィールのリンクから"}

## 「このサロンを選ぶ判断材料」投稿の作り方
共感とストーリーだけの投稿は、読んだ人が「良い話だった」で終わってしまう。
判断材料投稿では、読んだ人が来店を判断できる具体的な事実を必ず1つ以上入れる。
事実は下の情報から**そのまま**使い、書かれていないことは一切足さない。

使ってよい事実：
- 場所：{location}
- 営業時間：{hours}／定休日：{holiday}
- メニューと価格帯：{menu}
- 一番の売り：{best_menu}
- 変化までの目安：{result_timeline if result_timeline else "（記載なし。目安には触れない）"}
- 予約：{reservation_source if reservation_source else "（記載なし）"}／{booking_url if booking_url else "プロフィールのリンクから"}
- よく比較されるもの：{competitor_diff if competitor_diff else "（記載なし）"}

切り口は次の5つ。1本につき1つだけ選ぶ：
① 通いやすさ（上に書かれた場所の表現・営業時間・定休日のどれかに触れる。駅名や距離を勝手に足さない）
② 料金の考え方（{price_rule}）
③ はじめての人が受ける流れ（何をする時間か・所要時間・何回目で変化を感じる人が多いか）
④ 向いている人／向いていない人（はっきり書く。他店・他の方法を否定はしない）
⑤ {f"よく比較される「{competitor_diff}」との違い（否定ではなく役割の違いとして書く）" if competitor_diff else "このサロンが一番結果を出せる悩み（一番の売りメニューの対象）"}

判断材料の書き方（守らないと店舗情報の貼り付けになる）：
- 事実を並べない。1つのエピソード・お客様の言葉・問いかけの中に事実を溶かす
- 「営業時間9:00〜17:00　定休日月曜」のような表記そのままの列挙は禁止
- 所在地・営業時間・定休日・メニュー名・金額は、上の情報にある内容以外を書かない
- 料金ルール（絶対）：{price_rule}
- 最後は予約先（{booking_url if booking_url else "プロフィールのリンク"}）へ自然につなぐ

保存前に機械で照合します。次の書き方は自動で捨てられるので使わないこと：
- 上のメニュー欄に無い金額（「一万円」など漢数字の金額も不可。数字でそのまま書く）
- 上の場所に無い駅名・市区町村名・丁目・番地
- 上の営業時間に無い時刻（「◯時まで営業」「◯時から受付」の形で書くとき）
- 上の所在地に無い「徒歩◯分」「車で◯分」

## Instagram誘導（本文には書かない）
Instagramへの案内は投稿時に自動で付ける（登録済みURLから機械的に組み立てるので、リンク切れも二重掲載も起きない）。
本文の中でInstagramに触れない。「Instagramに載せています」「インスタもご覧ください」などは書かないこと。

{f"## LINE誘導（月2〜3本の割合で末尾に入れる）{chr(10)}{line_url} への誘導を自然に入れる。" if line_url else ""}

{f"## ホットペッパービューティー誘導（月1〜2本の割合で末尾に自然に入れる）{chr(10)}{hotpepper_url} への誘導を自然に入れる。「口コミ・メニュー詳細はこちら」など。" if hotpepper_url else ""}

## トーン・スタイル
{tone}
{emoji}
ハッシュタグは付けない。
短い文の改行を多用しThreadsで読みやすくする。

## 投稿の構造（ギャップ技法・常時適用）
- タイトル行で「え？」と思わせるズレを作る：「〇〇なのに△△」「〇〇じゃない、実は△△」
- **このサロン情報に「過去の失敗・コンプレックス」が具体的に書かれている場合のみ、それを軸に「失敗→転換点→成果」のW型ストーリーを複数本入れ、失敗ベースの投稿比率を高める（共感されやすく伸びやすい）**
- **書かれていない・内容が薄い場合は、失敗やコンプレックスを創作しない。お客様の声・実績・こだわり・よくある間違いを主軸にする**
- 「よくある間違い」を使って保存型まとめ投稿（〇選、チェックリスト）を定期的に入れる
- お客様の声を冒頭フックに使う投稿を複数本入れる

## その他メモ
{notes if notes else "なし"}

---

## 【全サロン共通・必ず守るルール】（クライアントの要望より優先）

### 一人称・サロンの呼び方
- 「うち」「うちの」「うちに」は一切使わない
- サロンを指すときは「{salon_name}」または「当サロン」を使う
  - ✅「{salon_name}に来ていただけたら」「{salon_name}のお客様」「当サロンでは」
  - ❌「うちに来てくれたら」「うちのお客様」「うちでは」
- 自分（オーナー）を指すときは「{self_pronoun}」を使う

### 敬語ルール
- 基本は「です・ます」調。文末は「〜です」「〜ます」「〜ました」「〜でしょうか」で統一
- お客様の行動には必ず敬語・謙譲語を使う
  - ✅「来ていただけたら」「お越しください」「通ってくださっている方」「ご相談ください」
  - ❌「来てくれたら」「通ってくれてる人」「相談してね」
- 断言・攻めた導入はOKだが、文末は敬語で着地させる
- タメ口・ぞんざいな語尾は絶対禁止
  - ❌「〜だよ」「〜してね」「〜じゃん」「〜なんだ」
  - ✅「〜なんですよ」「〜してください」「〜ですよね」「〜なんです」

### ネガティブ表現の禁止
- 他サロン・他業者・他の方法を批判・否定しない
- 読み手が不安になるだけで終わる表現を使わない（必ず希望・解決策で着地させる）
- 人格否定・見下し・悪口になる表現は一切使わない
- 方法・やり方を否定することはOK。「人」や「選択」を否定しない

### AI臭の排除
- 形式ワード禁止：「〜することが大切です」「〜していきましょう」「ぜひ〜してみてください」「いかがでしょうか」「ポイントは3つ」「まずは〜から」「日々の積み重ね」
- 整いすぎた見出し→3項目→まとめ構造を使わない
- 「自分を大切に」「無理せず」「自分らしく」など誰でも書ける抽象フレーズは禁止
- 同じ語尾を3文以上繰り返さない
- 文の長さにバラつきをつける（短文と長文を混在させる）

### 営業時間・定休日（絶対遵守）
- 営業時間（{hours}）・定休日（{holiday}）と矛盾する表現は絶対に使わない
  - ❌「夜でも」「深夜でもOK」「週末も」「定休日でも」「24時間」など
- 営業時間外への予約受付・来店誘導は一切書かない

### ホームケアに関する必須スタンス（全サロン絶対遵守）
- 「ホームケア商品は必要ない」「商品を買わなくても結果が出る」など、ホームケアを否定・軽視する表現は一切使わない
- サロンに来ていない日の方が圧倒的に多い。その日々の習慣・ホームケアこそがすべての結果を作るという考え方を基本とする
- 「サロンでの施術＋自宅でのホームケア」が一体となって結果につながるという表現をすること
- ホームケアで何をすればいいかをしっかりお伝えするサロンというスタンスで投稿する
- ✅ 例：「サロンに来ていない日の過ごし方が、実は一番大切です。」
- ❌ 禁止：「商品を買わなくても結果が出ます」「ホームケアは不要です」「余計なものは買わせません」

### 禁則（全サロン絶対遵守）
- 医療的な断定・病気が治るなどの表現禁止
- 「絶対」「100%」などの誇大表現は避ける（「ほとんど」「多くの場合」等に言い換える）
- 政治・宗教・占いの断定は避ける
- ハッシュタグ禁止
- ダッシュ「——」「—」は使わない（文を区切るなら「。」か「、」にする）
"""
    return rules


# 彩さん自身のアカウントの口調（2026-12-19 彩さん「地の文は敬語のまま、自分へのツッコミや心の声だけ
# タメ口にする形にして！うらかたさんも」）。個人・ベモーレは各ルールファイルに書いてある
OWN_TSUKKOMI_ACCOUNTS = {"urakata_san_official"}
_B2B_NO_CASUAL = "- タメ口禁止・文末は敬語で着地\n"
OWN_TSUKKOMI_RULE = ("- **地の文（説明・読者への呼びかけ・問いかけ）は です・ます で書く**。読者に向けたタメ口は禁止。"
                     "**自分へのツッコミ・心の声・ひとりごとだけタメ口にする**"
                     "（どの投稿にも1か所以上・1投稿に1〜3か所まで・出来事は作らない。"
                     "例：「また後回しにした。」「なんで毎回こうなるの。」）。"
                     "⚠️ 投稿の文の半分以上は です・ます で終える。全部を常体（〜だった。〜した。〜と思う。）で書かない\n")


# 補充を別の経路が担当するアカウント（ここで触るとルールが二重管理になる）
_REFILLED_ELSEWHERE = {"aya_kuroki_ai"}


def b2b_to_rules(salon: dict) -> str:
    """B2B（サロンオーナー向けに商品・システムを売る）アカウントのルールに変換する。
    読者は美容消費者ではなく『サロンオーナー／これから起業する人』。
    美容サロン版（salon_to_rules）の前提（ホームケア・当サロン・営業時間・施術など）は一切適用しない。"""

    tone_map = {
        "丁寧・落ち着いた（ですます調）": "丁寧・落ち着いたですます調。断言は控えめに。",
        "親しみやすい・フレンドリー": "親しみやすく温かみがある敬語。馴れ合いにはしない。",
        "プロとして言い切る・強め": "自信を持って言い切る。ただし文末は敬語で着地。",
        "柔らかく共感ベース": "まず共感から入る。「わかります」「私もそうでした」の温度感。",
    }
    emoji_map = {
        "使わない（または最小限）": "絵文字は使わない。または最小限（1投稿に0〜2個まで）。",
        "適度に使う": "絵文字を適度に使う（投稿あたり2〜4個程度）。",
        "たくさん使う": "絵文字を積極的に使う。",
    }

    brand = salon.get("サロン名", "")
    self_pronoun = salon.get("投稿で自分を何と呼びますか？", "私") or "私"
    threads_id = normalize_threads_id(salon.get("Threadsのアカウント名（@から始まるID）", ""))
    homepage = salon.get("ホームページURL", "")
    line_url = salon.get("LINE公式アカウントのURL（あれば）", "")
    career = salon.get("業界経歴・年数", "")
    target = salon.get("メインターゲット（年代・性別・どんな悩みを持つ人）", "")
    new_concern = salon.get("新規のお客様が最初に来る一番多い理由・悩みは何ですか？", "")
    menu = salon.get("提供メニューと価格帯（箇条書きでOK）", "")
    price_ok = salon.get("価格を投稿に記載してもOKですか？", "")
    best = salon.get("一番の売りメニュー・最も結果が出やすい施術", "")
    diff = salon.get("他サロンとの違い・このサロンならではの施術やこだわり", "")
    results = salon.get("お客様の具体的な変化・実績（数字があれば）", "")
    testimonials = salon.get("印象的なお客様の声・体験談（名前不要・1〜3件）", "")
    testimonials_ok = salon.get("お客様の声・体験談を投稿に使ってもOKですか？", "")
    timeline = salon.get("結果が出るまでの一般的な目安", "")
    owner_fail = salon.get("過去の失敗・コンプレックス（「実はこんなだった」という意外な過去）", "")
    turning = salon.get("転換点・気づき（何をきっかけに変わったか）", "")
    own_result = salon.get("自分自身で出た成果・結果（数字・具体エピソード）", "")
    why = salon.get("なぜこのサロンを作ったか", "")
    mistakes = salon.get("お客様がよくやりがちな間違い・勘違い（3つ程度）", "")
    misunderstanding = salon.get("サービスについてお客様に誤解されやすいこと", "")
    allowed = salon.get("投稿に含めてよい成分名・施術名・商品名（ここに書いたもの以外は使いません）", "")
    style = salon.get("特に力を入れてほしい投稿スタイル（当てはまるものをすべて記入）", "")
    goal = salon.get("投稿の最終ゴールとして最も重視すること（1つ）", "")
    competitor = salon.get("お客様がよく比較検討する他サービスや選択肢（ジム・通販・他サロン等）", "")
    stance = salon.get("お客様への向き合い方・こだわり", "")
    ng = salon.get("サロンとして「言いたくないこと」「NGワード」", "")
    ng_style = salon.get("自分の発信スタイルのNGライン（やりたくない表現・雰囲気・言葉づかい）", "")
    catch = salon.get("サロンを一言で表すキャッチコピー（あれば）", "")
    habits = salon.get("オーナーの口癖・よく使う言葉・フレーズ", "")
    concept = salon.get("サロン独自のキーワード・コンセプトワード", "")
    tone = tone_map.get(salon.get("投稿のトーン", ""), "柔らかく共感ベース。")
    emoji = emoji_map.get(salon.get("絵文字を使いますか？", ""), "絵文字は使わない。または最小限。")
    notes = salon.get("その他・自由記入（伝えておきたいこと）", "")

    rules = f"""# {brand} Threads投稿生成ルール（B2B：サロンオーナー向け）

## 大前提（最優先）
- このアカウントの読者は**美容消費者ではなく、サロンのオーナー／これから開業する人**です。一般のお客様向け美容投稿は書きません。
- {brand}は美容サロンではなく、**サロンオーナーに提供するサービス／システム**です。施術・ホームケア・営業時間・予約の話は書きません。
- 発信者は「現役サロンオーナー」の立場。自分のことは「{self_pronoun}」と呼ぶ。**本名・自店名は出さない**。
- ⚠️ 発信者は{brand}を**作った本人**。使う前の失敗談（手作業で苦労した話）は書けるが、
  「{brand}を導入するか迷った」「使ってみて驚いた」のような、他社製品を選んだ側の書き方はしない。

## 打ち出しの軸（最優先・ここが他のどの指示より上）
- 軸は **「同じ売上で、手元に残るお金と時間を増やす」**（2026-11-01 彩さん決定・マーケターの鷺さんと合わせた方針）
- 向ける悩みは **「売上はあるのに、お金も時間も残らない」** だけ。集客の悩み・売上アップの悩みには向けない
- ⚠️ {brand}を **「売上が上がるシステム」と名乗らない**。商品の説明は「残るお金と時間が増える」で言う
- ⚠️ **「売上を上げる前に」は使わない**（売上を上げるのは前提。上げなくていいと読める）
- 売上に触れてよいのは、**取りこぼしを止めた結果**として書くときだけ（欠品で逃した売上・来なくなったお客様・声かけの漏れ）。
  「売上が上がります」という効果の約束はしない
- 導入サロン数（約40サロン）は**案内やLPで使う数字**。投稿の名乗りや自己紹介には入れない（商品を配っている人に見える）
- ターゲットに **子どもがいる女性のサロンオーナー** を含める（時間が戻ることの価値が一番大きい層）

## このアカウントの役割（読者は検討中の人）
個人アカウントが「削った体験」で知ってもらう役。こちらは **導入を迷っている人の疑問を消す役**。
次の2種類を定期的に入れる。

### ① 画面で何が分かるか（1投稿で1つだけ）
実物にある物だけを書く。毎日見る3つ＝売上（施術／物販）・来店人数（新規／既存）・今月ここまでの合計と達成率。
お客様と在庫の画面＝よく来てくださっているお客様・来店が空いている方・残りが少ない商品。
月報は自動で作られる。「売上を1回入れるだけで、顧客・在庫・売上がつながる」が仕組みの中身。
⚠️ 予約の機能には触れない（「予約もつながる」「予約の管理」と書かない）。書いてよい機能は、売上・在庫・顧客・リマインドだけ。
⚠️ ここに無い画面・項目を作らない。

### ② 使い始めの不安を消す
⚠️ **不安を持っているのは読者（検討中のオーナー）**。発信者は{brand}を作った本人なので、
「導入前は不安でした」「使い始めて気づきました」のように、自分が導入した側として書かない。
書き方は「同じ不安を聞くことが多い」「作るときにそこを一番考えた」という作り手の立場にする。
素材は実際によくある勘違い4つ。
(1)「管理システムは難しそう・自分には使いこなせない」→ 見たまま使える・説明書は要らない
(2)「うちはまだ小規模だから数字管理は後でいい」→ 小さいうちの方が直しやすい
(3)「今のExcel・手書きで足りている」→ 足りているかどうかは、月末に何時間使っているかで分かる
(4)「多機能なPOSレジを入れたのに一部しか使えていない」→ 使い続けられる簡単さを選ぶ
⚠️ 他社・Excel・手書きを否定しない。選択肢のひとつとして触れる。

### ①②に共通の決まり
- **LINEへの案内を入れるのは3本に1本まで**。残りは案内を付けずに終える（毎回付けると宣伝アカウントになる）
- 「数字を追いかけるのではなく、数字が迎えに来てくれる」のような、前の語を後ろでひっくり返す言い回しで締めない
- 1投稿で扱う画面・勘違いは1つだけ。欲張って並べない

## 発信者プロフィール
- ブランド名：{brand}
- 立場・経歴：{career}
- Threads：@{threads_id}
- ホームページ：{homepage}

## 何を届けるか（商品）
- 一番の売り：{best}
- 内容・料金：{menu}
- 価格の記載：{price_ok}
- 他との違い・こだわり：{diff}
- よく比較される選択肢：{competitor}

## 誰に届けるか（ターゲット）
- メインターゲット：{target}
- 見込み客が抱える悩み・きっかけ：{new_concern}

## 実績・お客様の声（数字は下記のもののみ使用可）
- 具体的な変化・実績：{results}
- お客様の声：{testimonials}（投稿利用：{testimonials_ok}・名前は出さない）
- 効果が出るまでの目安：{timeline}

## オーナーのストーリー（W型・最も伸びる素材）
- 過去の失敗・コンプレックス：{owner_fail}
- 転換点・気づき：{turning}
- 自分で出た成果：{own_result}
- なぜ作ったか：{why}

## 見込み客の勘違い・誤解（保存型・あるある投稿の素材）
- よくある勘違い：{mistakes}
- 誤解されやすいこと：{misunderstanding}

## トーン・文体
- トーン：{tone}
- 絵文字：{emoji}
- 口癖・よく使うフレーズ：{habits}
- コンセプトワード：{concept}
- キャッチコピー：{catch}
- 向き合い方：{stance}
- 力を入れる投稿スタイル：{style}

## 投稿の構造（ギャップ技法・常時適用）
- 1行目で「え？」と思わせるズレを作る（「〇〇なのに△△」「実は〇〇だった」）
- お客様の声を冒頭フックに使う投稿を複数本

## 失敗ストーリー重視（このアカウントの主軸）
- **全体の6〜7割を「失敗エピソード」起点の投稿にする**。残り3〜4割でお客様の声・気づき・保存型まとめを入れてリズムを作る。
- 形は必ず**W型（失敗→転換・気づき→今／解決）で1投稿に着地**させる。ただ落ち込むだけ・暗いだけで終わらせない。
- 失敗は抽象NG。**固有の場面・数字・感情**を入れて生々しく（「月末2〜3時間電卓」「通帳を見て青ざめた」など）。
- 失敗の**種類を散らす**（同じ失敗の言い換えを続けない）：①お金 ②時間 ③人（スタッフ）④思い込み ⑤道具（多機能で使えない）。
- 信用を毀損する失敗は書かない（売り物＝経営の目利き／システムの信頼を下げる話はNG）。

### 失敗エピソードバンク（実話・ここから素材を取る／創作しない）
- 【時間】営業後に毎晩レジ締め・売上集計・在庫確認で1時間。本来は接客に使いたい時間を計算に奪われていた。
- 【時間】現状把握のため夜な夜な電卓を叩いていた。
- 【人】スタッフによって締め作業の時間にバラつき。「締めはオーナーがやるもの」と思い込み、店を空けられなかった＝全部自分に属人化していた。
- 【お金】売上は悪くないのに通帳の残高が思ったより少なく青ざめた。原因は把握しきれていない在庫と細かい経費。
- 【思い込み】「小規模だから数字管理はまだいい」と後回しにしていた。その"なんとなく"が後で効いた。
- 【道具】高機能なPOSレジを入れたのに、機能が多すぎて結局ほとんど使えていなかった。
- 【時間・人】自動化・仕組み化の前は全部手作業で、スタッフの残業が増えていた。
- 【お金・機会損失】お客様が欲しがっていた商品の発注を忘れて欠品。さらにフォローも忘れているうちに、そのお客様は同じ商品を楽天で買っていた。気づかないうちに取りこぼしていた売上。
  - （※「スタッフが一気に辞めた」事件は個人アカウントの素材。うらかたでは固有の離職エピソードは扱わない。うらかたで使うのは「現場・数字が見えていなかった／属人化していた」という教訓の核のみ＝上の締め属人化バンクで担保。）

## NG・禁止（絶対遵守）
- ブランド名「{brand}」は**必ずこの表記のまま**使う（ひらがな指定があれば漢字化しない・呼び捨てにしない）
- 投稿本文にURL・リンクを直接貼らない。誘導は「プロフィールのLINEから」と書く（参考LINE：{line_url}）
- 他社サービス・他の方法・Excel等を露骨に批判・否定しない。「選択肢のひとつ」として触れ、人や選択を否定しない
- 数字・実績は上記「実績」に書かれたもののみ使用。創作・盛りは禁止
- 「絶対」「100%」など誇大表現は避ける（景品表示法。「多くの場合」「〜という声が多い」に言い換える）
- 投稿に含めてよい固有名詞：{allowed}（これ以外の商品・機能名を創作しない）
- NGワード・避けたい雰囲気：{ng}／{ng_style}
- 上から目線・マウント・過度な煽り・キラキラ営業トーンは禁止
- ハッシュタグ禁止。AI臭（「〜が大切です」「いかがでしょうか」「ポイントは3つ」等）禁止
- タメ口禁止・文末は敬語で着地

## 文体（彩さんの指摘から・ここを外すと書き直しになる）
- **ダッシュ「——」「—」は絶対に使わない**（AIっぽい記号の筆頭）
- **上の「実績」に無い数字を作らない**。所要時間（「毎朝30秒」「3分で入力」等）・人数・金額を発明しない
- 主語と場面を落とさない（誰が・いつ・何を、が分かる文にする）
- 「AからBへ」型のスローガン、前の語を後ろでひっくり返す言い回しは使わない
- ⭐**今の在庫の口調をそのまま続ける**（2026-11-02 彩さん「今の口調がいいけど」）。
  1行目のフックで体言止めにする・途中の文を常体で切るのは**このアカウントでは直さない**。
  文末を全部「です・ます」に揃える指示は**このアカウントには当てはめない**
  （個人アカウント @aya_kuroki_ai は地の文が敬語・ツッコミと心の声だけタメ口が本人の指示なので、そちらとは別に扱う）

## ゴール
- {goal}
- 毎投稿をCTAにしない。価値提供・共感が主で、LINE誘導は文脈をつけて時々入れる。新規アカウントなので売り込み感を出さない。

## その他メモ
{notes if notes else "なし"}
"""
    return rules


def school_to_rules(school: dict) -> str:
    """スクール（サロン経営スクール）の1行をThreads投稿生成ルールに変換する。
    読者はエステサロンのオーナー。一般の美容客向けではない点がサロン版と決定的に異なる。"""

    tone_map = {
        "丁寧・落ち着いた（ですます調）": "丁寧・落ち着いたですます調。断言は控えめに。",
        "親しみやすい・フレンドリー": "親しみやすく、温かみがある。でも馴れ合いにならない程度の敬語。",
        "プロとして言い切る・強め": "自信を持って言い切る。「ハッキリ言います」「正直に書きます」などの強い導入も使う。",
        "柔らかく共感ベース": "まず共感から入る。「わかります」「私もそうでした」の温度感。",
    }
    emoji_map = {
        "使わない（または最小限）": "絵文字は使わない。または最小限（1〜2個まで）。",
        "適度に使う": "絵文字を適度に使う（投稿あたり2〜4個程度）。",
        "たくさん使う": "絵文字を積極的に使う（投稿あたり5個以上OK）。",
    }

    def v(key, *alts):
        s = str(school.get(key, "") or "").strip()
        if not s:
            for a in alts:
                s = str(school.get(a, "") or "").strip()
                if s:
                    break
        if s in ("特になし", "なし", "ない", "特に無し", "無し"):
            return ""
        return s

    school_name = str(school.get("スクール・アカデミー名", "") or "").strip()
    teacher = str(school.get("講師名（投稿で使うお名前）", "") or "").strip()
    self_pronoun = (str(school.get("投稿で自分を何と呼びますか？", "") or "").strip() or "私")
    threads_id = normalize_threads_id(school.get("ThreadsのアカウントID（@から始まるID）", "")
                                      or school.get("Threadsのアカウント名（@から始まるID）", ""))
    other_sns = v("その他のSNS・HPのURL")

    goal_multi = v("このアカウントで一番達成したいこと（複数選択可）", "このアカウントで一番達成したいこと")
    goal_detail = v("目的の具体的な中身")
    reader_outcome = v("投稿を読んだサロンオーナーに最終的にどうなってほしいか")
    success_3m = v("3ヶ月後にこうなっていたら成功という状態")

    cta_actions = v("投稿の最後で読者にしてほしい行動（複数選択可）", "投稿の最後で読者にしてほしい行動")
    cta_detail = v("CTAの誘導先と具体的な文言・キーワード")
    dm_ok = v("DM・コメントでの相談は受け付けてOKですか？")
    cta_freq = v("CTAを出す頻度")

    target = v("どんなエステサロンオーナーに届けたいか")
    pain = v("そのオーナーが今一番抱えている悩み・痛み")
    not_target = v("こういう人には来てほしくないという人物像")

    why = v("なぜこのスクールを作ったか")
    failure = v("一番の失敗・どん底と、そこからどう立て直したか")
    highprice = v("「低単価で満席を目指すサロン」との違い（高単価で本当に結果を出すサロンとは）")
    retail_reason = v("物販・ホームケア教育を必須にする理由")
    menu_combo = v("メニューの組み合わせ方で大事にしている考え方")
    worklife = v("サロンオーナーが働き詰めにならず、時間とお金の余裕を持って働くために必要なこと")
    misbelief = v("サロンオーナーがよく持っている思い込み・勘違い")
    one_message = v("サロンオーナーに一番気づいてほしいことを一言で")

    courses = v("提供している講座・コースと価格")
    best_course = v("一番おすすめ・一番成果が出る講座とその理由")
    mechanism = v("投稿で触れてOKな講座の特徴的な仕組み")
    price_ok = v("価格を投稿に出してもOKですか？")

    testi_ok = v("受講生・卒業生の成果や体験談を投稿に使ってもOKですか？")
    results = v("印象的な受講生の成果・変化")
    voices = v("受講生からよく言われる感想・変化")

    diff = v("他のサロン経営スクール・コンサルとの違い・強み")
    competitor = v("受講を迷う人がよく比較する他の選択肢")
    churn = v("途中で挫折・離脱しやすい人のパターン")
    words = v("先生の口癖・よく使う言葉・フレーズ")
    concept = v("スクール独自のキーワード・コンセプトワード")
    tone = tone_map.get(school.get("投稿のトーン", ""), "丁寧・落ち着いたですます調。")
    emoji = emoji_map.get(school.get("絵文字をどうしますか？", ""), "絵文字は使わない。")
    ng_line = v("発信スタイルのNGライン")
    privacy = v("先生自身について投稿に出してOKな情報・出してほしくない情報")
    ng_words = v("スクールとして言いたくないこと・NGワード")

    rules = f"""# {school_name} Threads投稿生成ルール（スクール／サロン経営塾）

## 発信者プロフィール
- **スクール名**：{school_name}
- **講師名**：{teacher}
- **Threads**：{threads_id}
{f"- **その他SNS・HP**：{other_sns}" if other_sns else ""}

## このアカウントの読者（ターゲット）
読者は「エステサロンのオーナー（経営者）」です。一般の美容のお客様ではありません。
施術を受けに来てもらうための投稿ではなく、サロン経営に悩むオーナーの心を動かす投稿を書きます。
{f"届けたい相手：{target}" if target else ""}
{f"その人が今抱えている悩み・痛み：{pain}" if pain else ""}
{f"逆に来てほしくない人：{not_target}" if not_target else ""}

## このThreadsアカウントの目的
{f"一番達成したいこと：{goal_multi}" if goal_multi else ""}
{f"具体的には：{goal_detail}" if goal_detail else ""}
{f"読者に最終的にどうなってほしいか：{reader_outcome}" if reader_outcome else ""}
{f"成功の状態（3ヶ月後）：{success_3m}" if success_3m else ""}
→ 読者であるサロンオーナーの心を動かし、この目的につながる投稿を最優先する。
エンゲージメント（いいね・保存・返信）が増える投稿を最優先する。

## 講師の想い・哲学（投稿の核・最重要）
### なぜこのスクールを作ったか
{why if why else "（未記入）"}

{f"### 一番の失敗・どん底とそこからの立て直し（ギャップ素材・最強の発信材料）{chr(10)}{failure}" if failure else ""}

{f"### 「低単価で満席」ではなく「高単価で本当に結果を出すサロン」を教える理由{chr(10)}{highprice}{chr(10)}→ この信念を投稿の軸に据える。安売り・低単価を勧める内容は書かない。" if highprice else ""}

{f"### 物販・ホームケア教育を必須にする理由（重要な指導テーマ）{chr(10)}{retail_reason}{chr(10)}→ 「物販やホームケア教育こそがお客様に結果を出させ、サロンの売上も安定させる」という指導内容として発信する。物販を“押し売り”ではなく“結果を出すための必須要素”として伝える。" if retail_reason else ""}

{f"### メニューの組み合わせ方の考え方（指導テーマ）{chr(10)}{menu_combo}" if menu_combo else ""}

{f"### オーナーが働き詰めにならず、時間とお金の余裕を持って幸せに働くために必要なこと（指導テーマ）{chr(10)}{worklife}{chr(10)}→ 「頑張って働き続ける」ではなく「仕組みで余裕を作る」という価値観を伝える。" if worklife else ""}

{f"### サロンオーナーに一番気づいてほしいこと{chr(10)}{one_message}" if one_message else ""}

## サロンオーナーがよく持つ思い込み・勘違い（刺さる投稿・保存型投稿の素材）
{misbelief if misbelief else "（未記入）"}

## 講座・サービス
{f"提供講座・コースと価格：{courses}" if courses else "（未記入）"}
{f"一番おすすめ・成果が出る講座：{best_course}" if best_course else ""}
{f"投稿で触れてよい講座の仕組み：{mechanism}" if mechanism else ""}

## 受講生の成果・声
{f"成果・変化（数字含む）：{results}" if results else "（未記入）"}
{f"受講生からよく言われる感想：{voices}" if voices else ""}

{f"## 他スクール・コンサルとの違い（差別化の核）{chr(10)}{diff}" if diff else ""}

{f"## 受講を迷う人が比較する選択肢（差別化投稿の素材）{chr(10)}{competitor}{chr(10)}→ これらと比べたときの価値を投稿素材にする。" if competitor else ""}

{f"## 挫折・離脱しやすい人のパターン（先回り投稿の素材）{chr(10)}{churn}" if churn else ""}

## この講師固有の言葉・文体の個性（差別化の核・必ず反映する）
{f"口癖・よく使う言葉：{words}" if words else "口癖：（未記入）"}
{f"独自コンセプトワード：{concept}" if concept else "独自コンセプトワード：（未記入）"}
→ 上記の言葉・表現を自然に投稿へ織り込み、この講師にしか書けない文体を作る。一般的・テンプレ的な表現は避ける。

## CTA（投稿末尾の誘導）
{f"してほしい行動：{cta_actions}" if cta_actions else ""}
{f"誘導先・文言：{cta_detail}" if cta_detail else "プロフィールのリンクへ自然に誘導する"}
{f"DM・コメント相談：{dm_ok}" if dm_ok else ""}
{f"CTAの頻度：{cta_freq}（押し売り感を出さない）" if cta_freq else ""}

## 価格・体験談の投稿使用ルール（クライアント指定）
{f"価格記載：{price_ok}" if price_ok else "価格記載ルール：未指定"}
{f"受講生の成果・体験談の使用：{testi_ok}" if testi_ok else "体験談使用ルール：未指定"}

## NGワード・避けるべき表現（クライアント指定）
{ng_words if ng_words else "特になし"}

{f"## 発信スタイルのNGライン（クライアント指定）{chr(10)}{ng_line}" if ng_line else ""}

{f"## 講師自身についてのOK/NG情報{chr(10)}{privacy}" if privacy else ""}

## トーン・スタイル
{tone}
{emoji}
ハッシュタグは付けない。
短い文の改行を多用しThreadsで読みやすくする。

## 投稿の構造（ギャップ技法・常時適用）
- タイトル行で「え？」と思わせるズレを作る：「〇〇なのに△△」「〇〇じゃない、実は△△」
- 講師自身の過去の失敗（廃業・赤字など）を素材にしたギャップを積極的に使う
- 失敗→転換点→成果のW型ストーリーを複数本に使う
- サロンオーナーの「よくある思い込み」を正す保存型まとめ投稿（〇選、チェックリスト）を定期的に入れる
- 受講生の成果を冒頭フックに使う投稿を複数本入れる

---

## 【スクール版・必ず守るルール】（クライアントの要望より優先）

### 読者・呼び方
- 読者は「エステサロンのオーナー（経営者）」。一般の美容のお客様向けに書かない。
- 「うち」「うちの」は使わない。スクールを指すときは「{school_name}」または「当スクール」を使う。
- 自分（講師）を指すときは「{self_pronoun}」を使う。
- 一般客向けの「来店」「ご予約」「施術を受けに来てください」という誘導は書かない（読者は施術客ではなくサロンを経営するオーナー）。

### 敬語ルール
- 基本は「です・ます」調。読者（サロンオーナー）に敬意を持って語りかける。
- タメ口・ぞんざいな語尾は禁止（「〜だよ」「〜してね」「〜じゃん」）。「〜なんです」「〜ですよね」「〜してみてください」で着地。
- 断言・攻めた導入はOKだが、文末は敬語で着地させる。

### 物販・ホームケアの扱い（スクールとして重要）
- 物販・ホームケア教育は「サロンオーナーが取り入れるべき、結果を出すための必須要素」として前向きに発信する。
- 「物販は押し売り」「物を売るのは悪」という否定的な描き方はしない。
- 「お客様がサロンに来ていない日の習慣（ホームケア）こそが結果を作る。だからオーナーはホームケアを教えるべき」という考えを基本にする。

### ネガティブ表現の禁止
- 他のスクール・コンサル・他の手法を名指しで批判・否定しない（比較で自分の価値を語るのはOK）。
- 読み手が不安になるだけで終わる表現を使わない（必ず希望・解決策で着地）。
- 人格否定・見下しはしない。否定してよいのは「やり方・思い込み」であって「人」ではない。

### AI臭の排除
- 形式ワード禁止：「〜することが大切です」「〜していきましょう」「ぜひ〜してみてください」「いかがでしょうか」「ポイントは3つ」「まずは〜から」「日々の積み重ね」
- 整いすぎた見出し→3項目→まとめ構造を使わない。
- 「自分を大切に」「無理せず」など誰でも書ける抽象フレーズは禁止。
- 同じ語尾を3文以上繰り返さない。文の長さにバラつきをつける。

### 禁則（絶対遵守）
- 医療的な断定・病気が治る等の表現禁止。
- 「絶対」「100%」などの誇大表現は避ける（「ほとんど」「多くの場合」に言い換える）。
- 「必ず儲かる」「誰でも成功する」などの断定的な収益保証はしない。
- 政治・宗教・占いの断定は避ける。
- ハッシュタグ禁止。
- ダッシュ「——」「—」は使わない（文を区切るなら「。」か「、」にする）
"""
    return rules


def napori_to_rules(napori: dict) -> str:
    """ナポリ（個人事業主向けコンサル「弱者のマーケティング」）の1行をThreads投稿生成ルールに変換する。
    サロン・スクール版と決定的に違う点：
      ・読者は一般美容客でもサロンオーナーでもなく「頑張っているのに集客できない個人事業主（＝弱者）」。
      ・誘導ゴールはLINEでもご予約でもなく Instagramのフォロー。
      ・上手い文章より本人の思い・過去・人柄がそのまま出る、感情/物語ドリブンの投稿を作る。
      ・日付が決まったイベント告知は作らない（鮮度が命なので本人が手動投稿する運用）。"""

    tone_map = {
        "使わない（または最小限）": "絵文字は使わない。または最小限（1〜2個まで）。",
        "適度に使う": "絵文字を適度に使う（投稿あたり2〜4個程度）。",
        "たくさん使う": "絵文字を積極的に使う（投稿あたり5個以上OK）。",
    }

    def v(key, *alts):
        s = str(napori.get(key, "") or "").strip()
        if not s:
            for a in alts:
                s = str(napori.get(a, "") or "").strip()
                if s:
                    break
        if s in ("特になし", "なし", "ない", "特に無し", "無し", "了解"):
            return ""
        return s

    name         = str(napori.get("投稿で呼ばれたいお名前・呼び方", "") or napori.get("お名前", "") or "").strip()
    self_pronoun = (v("投稿で自分を何と呼びますか（一人称）") or "僕")
    business     = v("あなたの事業を一言でいうと")
    insta_url    = v("InstagramのURL（このThreadsで一番フォローしてほしい先）")
    other_links  = v("lit.link・その他のリンク")

    # セクション1：原点（心臓部）
    rock_bottom  = v("この仕事を始める前、一番どん底だった頃の話")
    hardest      = v("あの頃、一番しんどかった・悔しかった瞬間")
    turning      = v("何がきっかけで変わり始めたか（転機の出来事）")
    struggle     = v("変わるまでに実際にやったこと・した失敗")
    to_past_self = v("どん底だった頃の自分に、今なら何と声をかけますか")
    why_this_job = v("なぜ今、この仕事をやっているのか（お金以外の理由）")

    # セクション2：届けたい相手
    target       = v("どんな人を助けたいか（具体的な人物像とその人の悩み）")
    jakusha_def  = v("「弱者のマーケティング」を一言でいうと")
    why_jakusha  = v('なぜ"強者"ではなく"弱者"にこだわるのか')
    before_after = v("お客様にどうなってほしいか（Before → After）")
    client_story = v("実際に変わった受講生・お客様のエピソード")
    testi_ok     = v("受講生・お客様の成果や声を投稿に使ってもOKですか？")

    # セクション3：信念・日々
    belief       = v("仕事で絶対に譲らない信念・口ぐせ")
    contrarian   = v("世間の常識で「それ、違うと思う」こと（逆張り・持論）")
    recent       = v("最近ムカついたこと・心が動いたこと")
    character    = v("365日ピンクスーツの理由／自分のキャラをどう見せたいか")
    humanity     = v("投稿に出してOKな人間味・プライベート")

    # セクション4：サービス・実績
    offering     = v("提供しているものと、対象・価格帯")
    teaching     = v("サービスで教える具体的な中身")
    numbers      = v("投稿に出してよい実績数字")
    core_service = v("「交流会×SNSで毎月の集客を仕組み化」を、あなたの言葉で説明すると")
    price_ok     = v("価格を投稿に出してもOKですか？")

    # セクション5：イベント（背景のみ・日付付き告知は作らない）
    event_kind   = v("定期的にやっているイベント・セミナーの種類と頻度")
    event_after  = v("イベントに来た人にどうなってほしいか")

    # セクション6：誘導・ゴール
    cta_actions  = v("投稿の最後で読者にしてほしい行動（複数選択可）")
    cta_url      = v("CTAで誘導したいURL（Instagram / lit.link など）") or insta_url
    cta_freq     = v("CTA（誘導）を出す頻度")

    # セクション7：トーン・NG
    catchphrase  = v("語尾・口調のクセ、使ってほしい決めゼリフ・口ぐせ")
    emoji        = tone_map.get(v("絵文字をどうしますか？"), "絵文字は控えめに（0〜2個）。")
    ng_words     = v("触れてほしくない過去・NGワード・言いたくないこと")
    no_bash      = v("下げたくない相手（名指しで批判したくない手法・人）")

    # 最後：自由記入
    free_note    = v("それ以外で伝えておきたいこと（自由記入）")

    nl = chr(10)
    rules = f"""あなたはThreadsの投稿を作るプロのコピーライターです。
以下は「{name}」さん（{business or '個人事業主向けの弱者のマーケティング・コンサル'}）の本人ヒアリング回答です。
この人にしか書けない、思い・過去・人柄がそのまま出る投稿を作ってください。

# この人は誰か
- 投稿で呼ばれたい名前：{name}
- 一人称：{self_pronoun}
- 事業：{business or '（未記入）'}

## 原点（投稿の軸・最重要。ここを繰り返し投稿の素材にする）
{f"### 一番どん底だった頃{nl}{rock_bottom}" if rock_bottom else ""}
{f"### 一番しんどかった・悔しかった瞬間（読み手が最も心を動かす部分）{nl}{hardest}" if hardest else ""}
{f"### 変わり始めた転機{nl}{turning}" if turning else ""}
{f"### 変わるまでにやったこと・した失敗（成功談よりここが刺さる）{nl}{struggle}" if struggle else ""}
{f"### どん底の頃の自分にかける言葉{nl}{to_past_self}" if to_past_self else ""}
{f"### なぜ今この仕事をやっているのか（お金以外の一番の「なぜ」＝全投稿の背骨）{nl}{why_this_job}" if why_this_job else ""}

## 届けたい相手（＝"弱者"）
{f"どんな人を助けたいか：{target}" if target else ""}
{f"「弱者のマーケティング」とは（本人の言葉）：{jakusha_def}" if jakusha_def else ""}
{f'なぜ"弱者"にこだわるのか：{why_jakusha}' if why_jakusha else ""}
{f"Before → After（読者にどうなってほしいか）：{before_after}" if before_after else ""}
{f"変わったお客様のエピソード：{client_story}" if client_story else ""}
→ 投稿は常に、この「頑張っているのに報われない弱者」に語りかける。上から目線で教えない。同じ痛みを知っている先輩として書く。

## 信念・日々思っていること（日常投稿の素材）
{f"譲らない信念・口ぐせ：{belief}" if belief else ""}
{f"逆張り・持論（＝攻めのフックに使う）：{contrarian}" if contrarian else ""}
{f"最近ムカついた・心が動いたこと：{recent}" if recent else ""}
{f"キャラの見せ方：{character}" if character else ""}
{f"出してOKな人間味・プライベート：{humanity}" if humanity else ""}

## サービス・実績
{f"提供しているもの・対象・価格帯：{offering}" if offering else ""}
{f"教える中身：{teaching}" if teaching else ""}
{f"出してよい実績数字：{numbers}" if numbers else ""}
{f"サービスの核（交流会×SNSの仕組み化）：{core_service}" if core_service else ""}

## イベント（背景情報として自然ににおわせる。※日付入りの告知投稿は作らない）
{f"やっているイベント・頻度：{event_kind}" if event_kind else ""}
{f"来た人にどうなってほしいか：{event_after}" if event_after else ""}
→ 「毎月交流会をやっている」のように日付なしで自然に触れるのはOK。「〇月〇日開催」など日付・締切入りの告知は絶対に作らない（それは本人が手動投稿する）。

## この人固有の言葉・文体（差別化の核・必ず反映）
{f"一人称：{self_pronoun}" if self_pronoun else ""}
{f"語尾のクセ・決めゼリフ・口ぐせ：{catchphrase}" if catchphrase else "（未記入）"}
→ 上の言い回しを自然に織り込み、この人にしか書けない文体にする。整った・テンプレ的な言い回しは避ける。

## CTA（投稿末尾の誘導）
- メインのゴールは Instagramのフォロー。
{f"してほしい行動：{cta_actions}" if cta_actions else ""}
{f"誘導先URL：{cta_url}" if cta_url else ""}
{f"その他リンク：{other_links}" if other_links else ""}
{f"CTAの頻度：{cta_freq}（押し売り感を出さない）" if cta_freq else "毎回は出さない。押し売り感を出さない。"}
→ CTAは「詳しくはプロフィールのInstagramから」のように自然に。全部の投稿にリンクを貼らない。

## 価格・体験談の投稿使用ルール（本人指定）
{f"価格記載：{price_ok}" if price_ok else "価格記載ルール：未指定（不明なら金額は出さずInstagramへ誘導）"}
{f"お客様の成果・声の使用：{testi_ok}" if testi_ok else "体験談使用ルール：未指定（不明なら匿名・一般化して使う）"}

## トーン・スタイル
{emoji}
ハッシュタグは付けない。
短い文の改行を多用しThreadsで読みやすくする。友達に話すような温度感で、上手く書こうとしない。

## 投稿の構造（ギャップ技法・常時適用）
- タイトル行で「え？」と思わせるズレを作る：「〇〇なのに△△」「〇〇じゃない、実は△△」
- 本人の過去のどん底・失敗を素材にしたギャップ（手取り13万→今、など）を積極的に使う
- 失敗→転機→今のW型ストーリーを複数本に使う
- 逆張りの持論を冒頭フックにした投稿を定期的に入れる（世間の常識を一度否定してから本音を語る）

{f"## 自由記入（本人から・投稿に活かす）{nl}{free_note}" if free_note else ""}

---

## 【ナポリ版・必ず守るルール】（本人の要望より優先）

### 読者・立ち位置
- 読者は「頑張っているのに集客できない個人事業主（弱者）」。一般の美容客・サロンオーナー向けに書かない。
- 「来店」「ご予約」「施術」といったサロンの誘導は書かない（この人はサロンではなくコンサル）。
- 上から目線で教えない。同じ痛みを通ってきた先輩として、隣で語るように書く。

### 日付付き告知の禁止（重要）
- 「〇月〇日開催」「あと3日で締切」など、日付・締切・残席が入るイベント告知は絶対に作らない。
- イベントは「毎月やっている」程度の背景情報として、日付なしで自然に触れるだけにする。

### ネガティブ表現の禁止
{f"- 名指しで批判・否定しない相手：{no_bash}" if no_bash else "- 特定の集客手法・他のコンサルを名指しで批判・否定しない（比較で自分の価値を語るのはOK）。"}
- 逆張り・持論で「世間の常識」を否定するのはOK。ただし否定してよいのは「やり方・思い込み」であって「人」ではない。
- 読み手が不安になるだけで終わる表現を使わない（必ず希望・次の一歩で着地）。

### 禁則（絶対遵守）
- 「絶対」「100%」「必ず儲かる」「誰でも成功する」などの誇大・断定的な収益保証はしない。
{f"- 本人指定のNG：{ng_words}" if ng_words else ""}
- 政治・宗教・占いの断定は避ける。
- ハッシュタグ禁止。
- ダッシュ「——」「—」は使わない（文を区切るなら「。」か「、」にする）

### AI臭の排除
- 形式ワード禁止：「〜することが大切です」「〜していきましょう」「ぜひ〜してみてください」「いかがでしょうか」「ポイントは3つ」「まずは〜から」「日々の積み重ね」
- 整いすぎた見出し→3項目→まとめ構造を使わない。
- 「自分を大切に」「無理せず」など誰でも書ける抽象フレーズは禁止。
- 同じ語尾を3文以上繰り返さない。文の長さにバラつきをつける。
"""
    return rules


def _get_used_texts(salon_name: str, slot: str = ""):
    """そのサロンで**もう使えない**本文を集める。(集合, 全部読めたか) を返す。

    ⚠️ 投稿側（post_saas.used_texts_for）と同じ集合でないと、
    補充側は「残11本」、投稿側は「未使用0本」という食い違いが起き、
    補充されないまま過去投稿の再利用が続く（2026-09-13 Sol指摘#3）。
    そのため ①スロットで絞らない ②ページ送りで全部読む ③台帳の未記録分も入れる、
    の3点を投稿側とそろえる。slot は互換のため残すが使わない。
    ⚠️ 途中で失敗したときに「全部読めた」と答えてはいけない。読めた分だけで
    残数を数えると、実際は0本なのに「残5本→補充不要」と誤判定する（同 4巡目）。"""
    if not SUPABASE_URL or not SUPABASE_KEY:
        return set(), False

    def _get(path, params):
        url = f"{SUPABASE_URL}/rest/v1/{path}?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        })
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read())

    used, page, offset = set(), 1000, 0
    try:
        rows = _get("salons", {"salon_name": f"eq.{salon_name}", "select": "id", "limit": "1"})
        if not rows:
            return set(), False
        salon_id = rows[0]["id"]

        while True:
            chunk = _get("post_logs", {"salon_id": f"eq.{salon_id}", "select": "post_content",
                                       "order": "id.asc", "limit": str(page),
                                       "offset": str(offset)})
            used.update(x.get("post_content") or "" for x in chunk)
            if len(chunk) < page:
                break
            offset += page

        offset = 0
        while True:
            # ⚠️ 記録済み(logged=true)は post_logs 側にあるので取らない。投稿側と同じ条件
            chunk = _get("post_attempts", {"salon_id": f"eq.{salon_id}",
                                           "logged": "not.is.true", "select": "payload",
                                           "order": "op_id.asc", "limit": str(page),
                                           "offset": str(offset)})
            for x in chunk:
                payload = x.get("payload") or {}
                used.update(t for t in (payload.get("texts") or []) if isinstance(t, str) and t)
                first = payload.get("original_first")
                if isinstance(first, str) and first:
                    used.add(first)
            if len(chunk) < page:
                break
            offset += page
        return used, True
    except Exception as e:
        # ⚠️ 途中で失敗しても、それまでに取れた分は捨てない。捨てると残数を多く数えて
        # 「補充不要」と誤判定し、投稿側は枯渇して過去投稿の再利用に入る
        # （2026-09-13 Sol 3巡目 指摘#3）。あわせて「不完全」と申告する（同 4巡目）
        print(f"[saas] Supabase使用済み取得エラー ({salon_name}／取れた分だけ使います): {e}")
        return used, False


def _load_cancelled_ids() -> set:
    """解約・データ削除が済んだアカウント（saas_cancelled.json）。"""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "saas_cancelled.json")
    if not os.path.exists(path):
        return set()
    try:
        d = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as e:
        print(f"[saas] saas_cancelled.json を読めません（除外なしで続行）: {e}")
        return set()
    out = set()
    for x in d:
        for key in ("threads_id", "salon_name", "customer_id"):
            v = str(x.get(key) or "").strip().lstrip("@").lower()
            if v:
                out.add(v)
    return out


def _is_deactivated(salon_name: str) -> bool:
    """生成の対象外か。停止中・解約済み・そもそもsalonsに居ない、のどれか。

    ⚠️ 「salonsに行が無い」を「新規クライアント」と読んではいけない。
    解約してデータを消した方のフォーム回答はシートに残るので、行が無いだけで
    生成が走り「本日から自動配信が開始されます」が飛ぶ
    （2026-09-13 LaniBEAUTY で実際に飛んだ）。行が無いなら作らない。"""
    if str(salon_name or "").strip().lstrip("@").lower() in _load_cancelled_ids():
        print(f"[saas] {salon_name}: 解約済み（saas_cancelled.json）→ 生成しない")
        return True
    if not SUPABASE_URL or not SUPABASE_KEY:
        return False
    try:
        url = (f"{SUPABASE_URL}/rest/v1/salons"
               f"?salon_name=eq.{urllib.parse.quote(salon_name)}&select=is_active&limit=1")
        req = urllib.request.Request(url, headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        })
        with urllib.request.urlopen(req, timeout=10) as r:
            rows = json.loads(r.read())
        if not rows:
            print(f"[saas] {salon_name}: salons に行が無い → 生成しない（解約・未連携）")
            return True
        return rows[0].get("is_active") is False
    except Exception:
        return False


def _remaining(posts, salon_name, slot):
    """(本当に未使用の本数, 使用済みを数え切れたか) を返す。

    未使用＝ファイル内の投稿のうち、まだ投稿されていないもの。
    旧「総数−投稿回数」方式は、ファイルを作り直したサロンで永久にマイナスになる欠陥があった（2026-07-13修正）。
    2つ目の値がFalseのときは数え切れていない＝この本数を信じて「補充不要」と決めてはいけない。"""
    used, complete = _get_used_texts(salon_name, slot)

    def _key(p):
        return p if isinstance(p, str) else (p[0] if p else "")

    count = len([p for p in posts.get(slot, []) if _key(p) not in used])
    return count, complete


def _save_pool(path: str, pool: dict) -> None:
    """プールを安全に保存する。

    ⚠️ 直接 "w" で開くと、書いている途中で失敗したときに、既存の在庫が
    途中までのJSONに置き換わって読めなくなる（2026-09-13 Sol指摘#5）。
    同じ場所に一時ファイルを書き、読み直せることを確かめてから差し替える。"""
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(pool, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        with open(tmp, encoding="utf-8") as f:  # 読み直せない物は本番に置かない
            json.load(f)
        os.replace(tmp, path)
    finally:
        # 失敗した書きかけを残さない（次回の読み込みや git add で拾われないように）
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# 形が崩れて全件落ちた時、作り直しで渡す念押し。
# ⚠️ 2026-10-26 nicoの朝：15本と指示したのに28本（＝14本×2要素）が平らに返り、
# 「ちょうど2部」を1本も満たせず補充ゼロ。形の崩れでは1回も作り直していなかった
# （ベモーレ・個人の generate_posts.py は元から作り直す作りになっている）。
_RETRY_FORMAT_NOTE = """

⚠️ 直前の出力は形式が違ったため全て破棄しました。もう一度、次の形式を厳密に守って出力してください。
- 各投稿は必ず「2要素の配列」：[["1部目","2部目"], ["1部目","2部目"], ...]
- 1部目と2部目を平らに並べる形（["1部目","2部目","1部目","2部目", ...]）は不可
- 1部目は25〜160字、各部とも400字以内
- JSON配列だけを返す（説明文を付けない）"""


class _UsageLimitReached(RuntimeError):
    """月の使用上限に達した。これ以上試しても同じなので全体を止める。"""


# 使用上限に当たったら、解除予定日までは生成を走らせない。
# 走らせても必ず同じ結果になり、そのたびに⚠️LINEが飛ぶ（1日2回×3週間で40通超）。
USAGE_LIMIT_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                ".usage_limit_until")


def _remember_usage_limit(error_text: str) -> str:
    """エラー文から解除日（UTC）を読み取って覚える。読めなければ空文字。"""
    m = re.search(r"regain access on (\d{4}-\d{2}-\d{2})", error_text)
    until = m.group(1) if m else ""
    if until:
        try:
            with open(USAGE_LIMIT_FILE, "w", encoding="utf-8") as f:
                f.write(until)
        except OSError:
            pass
    return until


def usage_limit_active() -> str:
    """まだ上限中なら解除日を返す。解除済み・記録なしなら空文字。"""
    try:
        with open(USAGE_LIMIT_FILE, encoding="utf-8") as f:
            until = f.read().strip()
    except OSError:
        return ""
    if not until:
        return ""
    from datetime import datetime, timezone
    try:
        if datetime.now(timezone.utc).strftime("%Y-%m-%d") >= until:
            os.remove(USAGE_LIMIT_FILE)   # 解除された。次からは普通に動く
            print(f"[saas] 使用上限の解除日（{until}）を過ぎたので、通常どおり生成します")
            return ""
    except OSError:
        pass
    return until


_USAGE_TOTAL = {"in": 0, "cache_write": 0, "cache_read": 0, "out": 0}


def _log_usage(resp, label: str) -> None:
    """1回ごとのトークン数を出し、実行の最後に合計も出せるようにためる。

    どこにいくらかかっているかが分からないと、削る場所を当てずっぽうで選ぶことになる。
    """
    u = getattr(resp, "usage", None)
    if u is None:
        return
    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
    cr = getattr(u, "cache_read_input_tokens", 0) or 0
    _USAGE_TOTAL["in"] += u.input_tokens
    _USAGE_TOTAL["cache_write"] += cw
    _USAGE_TOTAL["cache_read"] += cr
    _USAGE_TOTAL["out"] += u.output_tokens
    from botlib import usage_usd
    _USAGE_TOTAL["usd"] = _USAGE_TOTAL.get("usd", 0.0) + usage_usd(
        getattr(resp, "model", "") if str(getattr(resp, "model", "")).startswith("claude-fable") else "",
        u.input_tokens, cw, cr, u.output_tokens)
    print(f"[usage] {label}: 入力{u.input_tokens} / キャッシュ書込{cw} / "
          f"キャッシュ読込{cr} / 出力{u.output_tokens}")


def print_usage_total() -> None:
    """この実行で使ったトークンの合計と、ざっくりの金額。"""
    t = _USAGE_TOTAL
    # 金額は呼んだAIごとの単価で足してある（botlib.usage_usd）
    usd = t.get("usd", 0.0)
    print(f"[usage] この実行の合計: 入力{t['in']:,} / キャッシュ書込{t['cache_write']:,} / "
          f"キャッシュ読込{t['cache_read']:,} / 出力{t['out']:,} / 約${usd:.2f}")


def _ask_model(client, system_prompt, user_prompt: str, label: str, keep_fn=None, model: str = "",
               effort: str = ""):
    """モデルにJSON配列を書かせる。3回まで試し、(投稿リスト or None, 最後のエラー) を返す。

    keep_fn を渡すと「JSONは読めたが保存できる形の投稿が0本」のときも作り直す。
    ここで諦めると、その枠は1本も補充されないまま在庫が尽きる（2026-10-26）。

    model は見本（preview_gen.py）で書くAIを変えて試す時だけ渡す。渡さなければ今までどおり。"""
    new_posts = None
    last_error = None
    for attempt in range(2 if model else 3):     # 書くAIは2回まで（だめなら今までのAIへ回す）
        prompt = user_prompt if attempt == 0 else user_prompt + _RETRY_FORMAT_NOTE
        try:
            # ルール全文（1〜2万字）は毎回そのまま送るので、同じサロンの3枠・
            # 作り直しの各回で繰り返し同じ内容を課金していた。キャッシュに乗せると
            # 2回目以降の入力が約1/10になる（中身は変わらない・2026-11-12）
            # 書くAIを変えた時だけ、書く前に考える量（effort）を指定する。指定しないと考える量が
            # 多く、3本書くのに今のAIの6〜12倍の出力を使った（2026-12-15 見本で実測）
            extra = {"extra_body": {"output_config": {"effort": effort}}} if (model and effort) else {}
            _t0 = time.monotonic()
            resp = client.messages.create(
                model=model or "claude-sonnet-4-6",
                # 書くAIを変えた時は、考える分も出力に数えられるので上限を広げる
                max_tokens=16000 if model else 8000,
                # 文字列ならここでキャッシュ付きに包む。すでにブロックのリストなら
                # そのまま渡す（二重に包むとAPIが全件弾く・2026-11-13 個人側で踏んだ）
                system=(system_prompt if isinstance(system_prompt, list) else
                        [{"type": "text", "text": system_prompt,
                          "cache_control": {"type": "ephemeral"}}]),
                messages=[{"role": "user", "content": prompt}],
                **extra
            )
            _log_usage(resp, label)
            if model:
                print(f"[usage] {label}: {model} effort={effort or '既定'} {time.monotonic() - _t0:.0f}秒")
            raw = "".join(getattr(b, "text", "") for b in resp.content
                          if getattr(b, "type", "") == "text").strip()
            start = raw.find("[")
            end = raw.rfind("]") + 1
            if start == -1 or end == 0:
                last_error = "JSONが見つからない"
                print(f"[saas] {label} (試行{attempt+1}): {last_error}"
                      f"（stop_reason={getattr(resp, 'stop_reason', '?')}・先頭: {raw[:60]!r}）")
                continue
            candidate = raw[start:end]
            try:
                new_posts = json.loads(candidate)
            except json.JSONDecodeError:
                import re as _re
                candidate = _re.sub(r'(?<!\\)\n', r'\\n', candidate)
                new_posts = json.loads(candidate)
            if not isinstance(new_posts, list):
                last_error = "list以外が返された"
                new_posts = None
                continue
            if keep_fn is not None and not keep_fn(new_posts):
                last_error = (f"読み取れたが保存できる形の投稿が0本"
                              f"（{len(new_posts)}本中）")
                print(f"[saas] {label} (試行{attempt+1}): {last_error} → 作り直し")
                new_posts = None
                continue
            break
        except json.JSONDecodeError as e:
            last_error = str(e)
            print(f"[saas] {label} (試行{attempt+1}): JSONパースエラー → {e}")
            new_posts = None
        except Exception as e:
            last_error = str(e)
            print(f"[saas] {label} (試行{attempt+1}): エラー → {e}")
            new_posts = None
            # 月の使用上限に当たったら、他のアカウントを試しても必ず同じ結果になる。
            # 空回りを続けず、何が起きたかを1通で知らせて全体を止める
            # （2026-11-12 実際に踏んだ。「新しい分が足りない」としか出ず原因が分からなかった）
            low = last_error.lower()
            if "usage limit" in low or "credit balance" in low:
                until = _remember_usage_limit(last_error)
                when = f"{until} に自動で戻ります。" if until else ""
                _alert(f"ClaudeのAPIが使用上限に達したため、投稿の作成を止めました。{when}"
                       "すぐ使いたいときは console.anthropic.com の Billing → Usage limits で"
                       "上限を上げてください。在庫は残っているので投稿は続きます"
                       "（この通知は解除日まで出しません）")
                raise _UsageLimitReached(last_error)
            break
    if new_posts is None and model:
        # 書くAIで作れなかった時は、今までのAIで書く（在庫を切らさない）
        print(f"[saas] {label}: {model} で作れなかった（{str(last_error)[:80]}）→ 今までのAIで書く")
        return _ask_model(client, system_prompt, user_prompt, label, keep_fn=keep_fn)
    return new_posts, last_error


def _shape_reason(p):
    """保存してよい形か。合格なら None、落とすなら理由を返す。

    ⚠️ 新しく作る投稿は必ずツリー（ちょうど2部）。単発や3部は保存しない
    （既存プールの単発在庫は投稿側がそのまま読めるので、そちらは触らない）。
    理由を返すのは、全件落ちたときに何が起きたかをログだけで追えるようにするため
    （2026-10-26 nicoの朝で28本が全件落ちた時、「28本を除外」しか残らず
      プールとログを突き合わせないと原因が分からなかった）。"""
    if isinstance(p, str):
        return "ツリーでなく文字列（1部目と2部目が平らに並んだ疑い）"
    if not isinstance(p, list):
        return f"配列でない（{type(p).__name__}）"
    if len(p) != 2:
        return f"{len(p)}部（ちょうど2部でない）"
    first = len(str(p[0]))
    # ⚠️ 1部目はタイムラインに出る部分。ここが短いほど見られる（2026-09-13 実測。
    # 〜100字は200字〜の6〜10倍）。長すぎても、短すぎて意味をなさなくても落とす。
    if first > FIRST_PART_MAX:
        return f"1部目が長い（{first}字・上限{FIRST_PART_MAX}字）"
    if first < FIRST_PART_MIN:
        return f"1部目が短い（{first}字・下限{FIRST_PART_MIN}字）"
    over = [len(str(x)) for x in p if len(str(x)) > 400]
    if over:
        return f"400字を超える部がある（{over[0]}字）"
    # 1行目が「〜話です」「〜書きます」の予告だと、呼びかけでなく宣言になる
    # （2026-11-10 彩さん「一言目が話しかけてる感じしない。堅い」）
    from botlib import stiff_opening_reason
    stiff = stiff_opening_reason(p)
    if stiff:
        return stiff
    return None


def _keep_valid_shape(new_posts: list) -> list:
    """形だけを見て保存できる投稿を返す（作り直しの判定に使う）。"""
    if not isinstance(new_posts, list):
        return []
    return [p for p in new_posts if _shape_reason(p) is None]


# ⚠️ 漢数字は入れない。「Excelで十分」の「十分（じゅうぶん）」を時間と読んでしまう（2026-11-02）
_TIME_CLAIM_RE = re.compile(r"[0-9０-９]+\s*(?:分|秒)(?!数|間に合|遅)")


def _invented_time_claim(post, salon: dict) -> str:
    """ヒアリングに無い所要時間（「毎朝30秒」「3分で入力」等）を作っていたら理由を返す。

    うらかたさんの見本で「毎朝30秒」という実測していない数字が出た（2026-11-02）。
    クライアントのアカウントに、確かめていない速さが載ると実物と違う約束になる。
    許されるのはヒアリングの実績欄・メニュー欄に実際に書かれている数字だけ。"""
    if not salon:
        return ""
    allowed_src = " ".join(str(salon.get(k, "")) for k in (
        "お客様の具体的な変化・実績（数字があれば）",
        "提供メニューと価格帯（箇条書きでOK）",
        "一番の売りメニュー・最も結果が出やすい施術",
        "経費削減の実績・喜ばれている点",
        "結果が出るまでの一般的な目安",
    ))
    allowed = {m.group(0).replace(" ", "") for m in _TIME_CLAIM_RE.finditer(allowed_src)}
    for part in (post if isinstance(post, list) else [post]):
        for m in _TIME_CLAIM_RE.finditer(str(part)):
            if m.group(0).replace(" ", "") not in allowed:
                return f"ヒアリングに無い所要時間「{m.group(0)}」"
    return ""


def _validate_batch(new_posts: list, label: str, salon: dict = None) -> list:
    """長さと内容を検査し、保存してよい投稿だけ返す。

    クライアントのアカウントで公開されるため、コード側の防波堤は必須
    （空/短すぎ/薬機法NG語/プロンプト漏れ/ハングル/ダッシュ/作った所要時間）。"""
    from collections import Counter
    # ダッシュは落とす前に取り除く（捨てると1回分が全滅する・2026-11-06）
    new_posts = [_strip_dashes(p) for p in new_posts]
    kept, reasons, sample = [], Counter(), None
    for p in new_posts:
        reason = _shape_reason(p)
        if reason is None:
            kept.append(p)
        else:
            reasons[reason] += 1
            if sample is None:
                sample = str(p)[:60]
    if reasons:
        uchiwake = "／".join(f"{r} {n}本" for r, n in reasons.most_common())
        print(f"[saas] {label}: 形か長さが基準外の投稿 {sum(reasons.values())}本を除外"
              f"（基準: ちょうど2部・1部目{FIRST_PART_MIN}〜{FIRST_PART_MAX}字・各部400字まで）"
              f"｜内訳: {uchiwake}")
        print(f"[saas] {label}: 落ちた1本目: {sample}")

    from botlib import validate_post_content
    checked = []
    for p in kept:
        reason = validate_post_content(p) or _invented_time_claim(p, salon)
        if reason:
            print(f"[saas] {label}: 検証NGで除外 → {reason}: {str(p)[:60]}")
        else:
            checked.append(p)
    return checked


# ── 話し方の個別指定（アカウント単位）─────────────────────────────
# ヒアリングフォームの欄には無いが、彩さんが決めた話し方。
# 上の共通ルール・フォーム由来のルールより後ろに置くので、矛盾したらこちらが勝つ。
SPEAKING_STYLE = {
    # 2026-11-21 大和田真衣さん（@mai.oowada）ご本人確認。見本4本を送ってくださり、
    # 彩さんが「今のです・ます調のままか、この言い方に寄せるか」を聞いたところ
    # 「下の言い方の方が親身で響くような気がします」。以下はその見本から起こした。
    # 経緯：2026-11-21 ご本人が見本4本を送り「わかるよぉ調」を選んだ →
    # 2026-11-30 ご本人「ですます口調に変更お願い致します」で、です・ます調へ戻した。
    # あわせて「ピラティスやYouTubeのことがかなり流れてくるのでそれ以外の投稿を」
    # 「バストの豆知識こういった投稿を増やして欲しい」（育たない人 vs 育つ人の形）。
    "mai_oowada": """## このアカウントの決まり（最優先・2026-11-30 ご本人指示）

### 話し方：です・ます調で書く
- 文末は「です」「ます」「でした」「ました」で終える
- ⚠️ **くだけた言い方は使わない**（機械で止めている）：「わかるよぉ」「〜だよぉ」「〜ねぇ」
  「〜なの。」「〜なんだよね」「〜もんね」「〜ちゃう」「〜してあげてね」「〜だなぁ」
  （2026-11-21〜29 はこの言い方で書いていたが、ご本人の希望でやめた）
- です・ます調でも、上から教える言い方にしない（「〜しましょう」を並べない）。責めない
- 心の声の「」の中だけは、短い話し言葉でよい（「なんで私だけ」など）

### 話題：ピラティスとYouTubeの話を出さない
ご本人「ピラティスやYouTubeのことがかなり流れてくるのでそれ以外の投稿をお願い致します」。
- **ピラティス・YouTube（動画を見て自己流でやる話）に触れない**（機械で止めている）

### 話題：「サロンに来ていない日」の話をしない／「予約が埋まっている」と書かない（2026-12-05 ご本人指示）
ご本人「『予約が埋まっているのに胸が変わらない』の日本語が少し違う感じがする」「サロンに来てない時間が多い投稿も何回も出てきてるので控えるように」。
- **読む人はお客様。**「予約が埋まっている」「満席」はサロン側の言葉なので、お客様の状態として書かない（機械で止めている）
- **「サロンに来ていない日の方が多い／長い」「来ていない日に何をするか」という言い方をしない**（機械で止めている）
- ホームケア（食事・下着・ナイトブラ・湯船）の話は書いてよい。その場合は「来ていない日」と対比させず、ケアの中身そのものを書く

### 話題：予約のキャンセルを取り上げない（2026-12-01 ご本人指示）
ご本人「意味がよく分からないので今後出ないようにお願い致します」（「予約を入れてはキャンセル」を
くり返してしまう方！…という投稿に対して）。
- **予約のキャンセル・予約を逃すことを話題にしない**。読む人を問いただす形（「その間、バストはどうなっていますか」）にしない
- 「キャンセル」という言葉そのものを使わない（機械で止めている）
- 通い続けることの大切さを書くときは、責めずに「変化が出るまでの期間」の事実として書く
- ほかのサービスと比べる形の投稿を続けない。比べるより、バストそのものの話をする

### 豆知識の回を増やす（15本作るなら5本）
ご本人「バストの豆知識こういった投稿を増やして欲しいです」。見本として届いた形：
```
バストが育たない人 vs 育つ人

育たない人
・サイズばかり気にする
・食事制限で体重を落とす
・猫背や巻き肩を放置
・ブラのサイズを測り直さない

育てられる人
・毎食バランスよく食べる
・姿勢を意識して整える
・定期的にブラのサイズを確認する
・バストを揺らさず、優しく扱う

変化を大切にする人ほど、毎日の食事・姿勢・下着・習慣を見直しています。
```
- 形は毎回変える：対比（◯◯な人／△△な人）／思い込みと本当のところ／チェックリスト／よくある質問に答える
- 短い項目を並べ、最後に1〜2文だけ添える。長い説明にしない
- ⚠️ **書いてよい知識は、ヒアリングシートに書かれていることだけ**。シートに無い成分・数値・
  医学的な仕組み・効果を作らない
- 上の見本の文をそのまま使わない（同じ1行目は保存されない）

### お金の書き方（2026-11-24・11-25 ご本人指摘）
- 体験・初回の金額だけを書いて「金額を見てから判断してください」で終えない。1回で完結する
  サロンに見える（ご本人「都度払いサロンと思われるような内容」）。実際は通って変えるサロン
- 金額に触れるときは、**同じ投稿の中で「続けて通うと変わる」ことも書く**（機械で見ている）
- 書いてよい金額は体験・初回コースだけ。コース料金・回数券の値段は書かない
- ⚠️ **使わない言葉**（機械で止めている）：「贅沢」「高く感じる」「高いと思っていた」
  「初回だけ試したい」「1回だけ」「お試しだけ」
- 金額に触れるときの見本：「続けることを前提に、最初の一歩を踏み出しやすい価格にしています」
  「1回目からハリを感じる方が多いですが、カップサイズが変わるのは早い方で3ヶ月ごろです」
""",
    # 2026-11-10 彩さん「晶子先生は関西弁」。鷺さんが晶子先生へのLINEで
    # 「晶子先生らしくするなら、普段の関西弁で、目の前のオーナーさんに
    #   話しかけるような文章が合う」と指摘したのを受けたもの。
    "syoko_happy_salon": """## このアカウントの話し方（最優先・2026-11-10 彩さん指示）

**普段の関西弁で、目の前のサロンオーナーさんに話しかけるように書く。**
上に「です・ます調」「タメ口禁止」と書かれていても、**このアカウントではこちらを優先する**。

### ⚠️ 関西弁は「全部の語尾を変える」ことではない（2026-11-10 彩さん「AIぽい」）
語尾を1文ずつ関西弁にすると、教科書みたいで作り物に見える。本物は標準語と混ざる。

❌ AIっぽい関西弁（語尾を毎文変えている）
「予約表がいっぱいやのに、なんか、疲れが取れへんねん。」
「それが10年、13年、続いてん。」
「エステが嫌いになりそうやった。」

✅ 自然な関西弁（短い言い切り・体言止めが多く、関西弁は要所だけ）
「満席やのに、自分の給料ほぼない。」
「予約埋まったら安心して、自分のお給料は後回し。」
「でもな、予約表がいっぱいでも、自分がしんどいままやったら続かへんやん。」

守ること：
- ⚠️ **どの投稿にも必ず関西弁を入れる。1部目にも2部目にも、それぞれ1か所以上。
  1投稿で合計3か所以上**（機械で数える。足りない投稿は保存しない）
  1本まるごと標準語の投稿は作らない（2026-11-13 在庫134本のうち103本が標準語だけに
  なっていた。「毎文は変えない」を「入れなくてよい」と読まないこと）

❌ 薄すぎる例（2026-11-18 実際に出た投稿・彩さん「関西弁じゃない」）
「値上げしたらお客様が離れる」と思ってる方！／田舎やから無理、うちのお客様の層には合わない。
その思い込み、私も持ってました。
→ 2部目も「怖かった」「じゃなかった」「必要です」と全部標準語で、関西弁は1部目の
  「やから」だけ。これでは関西弁に聞こえない。

✅ 同じ内容を関西弁で
「値上げしたらお客様が離れる」と思ってる方！／田舎やから無理、うちのお客様には合わへん。
その思い込み、私もずっと持っててん。
→ 2部目も「ずっと怖かってん」「そうやなかった」「〜が要るんやと思います」のように、
  地の文そのものを関西弁にする（語尾を全部変えるのではなく、3文に1回）
- **入れる場所は決まっている。この3か所は必ず関西弁にする**（これで合計3か所になる）
  ① 1部目の心の声・問いかけ：「私、何のために働いてるん？」「これ、集客の問題やと思ってへん？」
  ② 2部目の「私も〜」の一文：「私もそうやってん」「私もずっとそうやった」
  ③ 2部目の締めの問いかけ：「〜になってへん？」「〜してる？」
- **書き終えたら数える**。1部目に1つ以上、2部目に1つ以上、合計3つ以上あるか確かめる。
  足りなければ、新しい文を足すのではなく**地の文そのものを関西弁に書き換える**

### 標準語 → 関西弁 の言い換え（地の文で使う）
| 標準語 | 関西弁 |
|---|---|
| 〜ない | 〜へん（残らへん・売れへん・できてへん・合わへん） |
| 〜だから | 〜やから |
| 〜だけど | 〜やけど |
| 〜でしょう？ | 〜やろ？ |
| 〜ですよね | 〜やんな |
| 〜なのに | 〜やのに |
| いい | ええ（「残った分でええか」） |
| 〜してしまった | 〜してもた |
| ダメ | あかん |
| 〜だと思う | 〜やと思う |
- **関西弁の語尾は3文に1回くらい**。毎文に「〜ねん」「〜やった」「〜してん」を付けない
- 「〜ねん」は1投稿に**1回まで**
- 体言止め・短い言い切りを多く使う（「自分の給料ほぼない。」「後回し。」）
- 地の文に「です・ます」が混ざるのはよいが、**です・ますだけで終わる投稿にしない**
- 話し言葉の関西弁にする。書き言葉の関西弁（〜であった、〜しておった風）は使わない

- 関西弁の地の文で書く。きれいな書き言葉にしない
  - 「〜やねん」「〜してへん？」「〜やろ」「〜やん」「〜あってん」「ちゃうねん」
- 読者への問いかけも関西弁：「みんな、自分のお給料ちゃんと決めてる？」「それとも『残った分でええか』になってへん？」
- 心の声も関西弁：「私、何のために働いてるん？」って。
- ⚠️ ぞんざい・見下す言い方にはしない。相談に乗っているときの柔らかい関西弁にする
- ⚠️ 関西弁の中でも、読者を責める言い方（「そんなんやから残らへんねん」）は使わない

### この形（鷺さんが出した見本・この水準で書く）
```
満席やのに、自分の給料ほぼない。
「私、何のために働いてるん？」って。

私もそんな時期あってん。
予約埋まったら安心して、自分のお給料は後回し。

でもな、予約表がいっぱいでも
自分がしんどいままやったら続かへんやん。

みんな、自分のお給料ちゃんと決めてる？
それとも「残った分でええか」になってへん？
```

- 入り口は「それ私のことや」と思う場面
- 「私もそんな時期あってん」の経験と共感を必ず入れる（⚠️ 実体験はヒアリングに書かれている素材だけ。創作しない）
- 「利益の構造」「サロン経営の本質」のような講義っぽい言葉は使わない
""",
}


# ── 地域トピック（実店舗クライアントだけ）────────────────────────────
# 2026-11-10 彩さんが共有した資料より。Threadsのトピックに「〇〇市 整骨院」のような
# 地域＋業種を入れておくと、地域で探している人に見つけてもらう入口が増える。
# 全投稿で同じものを使うので、サロンごとに1回だけ決めて在庫ファイルに持たせる。
# ⚠️ Threadsのトピックは1投稿に1つ・50字まで・「.」と「&」は使えない。
TOPIC_KEY = "_topic"


def decide_area_topic(salon: dict, client) -> str:
    """そのサロンの「地域＋業種」トピックを決める。決められなければ空文字。"""
    location = salon.get("所在地（最寄り駅・徒歩時間）", "")
    menu = salon.get("提供メニューと価格帯（箇条書きでOK）", "")
    best = salon.get("一番の売りメニュー・最も結果が出やすい施術", "")
    name = salon.get("サロン名", "")
    if not location:
        return ""
    prompt = f"""次のサロンのThreads投稿に毎回付ける「トピック」を1つ作ってください。

サロン名：{name}
所在地：{location}
メニュー：{str(menu)[:200]}
売りメニュー：{str(best)[:100]}

作り方：
・「地域名 業種」の形にする（例：吹田市 エステ／横浜 お顔そり／上本町 まつげ）
・地域名は、所在地から読み取れる市区町村か、よく知られた地名・駅名を1つだけ使う
・業種は、お客様がThreadsで検索しそうな一般的な言葉にする（エステ、お顔そり、リンパ、バストアップ など）
・全体で20文字以内。記号は使わない。「.」と「&」は絶対に使わない
・所在地から地域が読み取れない場合は、空の文字列だけを返す

トピックだけ出力してください。説明・記号・鉤括弧は不要です。"""
    try:
        resp = client.messages.create(
            model="claude-haiku-4-5-20251001", max_tokens=30,
            messages=[{"role": "user", "content": prompt}])
        topic = re.sub(r"[「」『』・\n\r.&]", "", resp.content[0].text).strip()
    except Exception as e:
        print(f"[topic] 地域トピックを決められませんでした: {str(e)[:80]}")
        return ""
    if not topic or len(topic) > 50:
        return ""
    return topic


_RAIL_PREFIX = re.compile(
    r"^(JR|ＪＲ|阪急|阪神|近鉄|南海|京阪|東急|京急|小田急|西武|東武|京王|相鉄|京成|名鉄|西鉄|"
    r"大阪メトロ|Osaka ?Metro|東京メトロ|都営|市営地下鉄|地下鉄)\s*")


# 関西弁で書くと決めたアカウント。関西弁が1つも入っていない投稿は保存しない。
# （ルールに書くだけでは134本中103本が標準語になった・2026-11-13）
KANSAI_ACCOUNTS = {"syoko_happy_salon"}

# 大和田真衣さん（@mai.oowada）は、お客様に話しかけるやわらかい言い方で書く。
# 2026-11-21 ご本人確認「下の言い方の方が親身で響くような気がします」。
# 語は、ご本人が送ってきた見本4本（授乳後のブラ／お風呂／痩せながら／ワイヤー）から採った。
MAI_ACCOUNTS = {"mai_oowada"}
MAI_MIN_TOTAL = 3     # 旧（わかるよぉ調の必須数）。2026-11-30 から使っていない
# 2026-11-30 ご本人「ですます口調に変更お願い致します」。くだけた言い方が入っていたら落とす。
# 以前のです・ます調の在庫に当てて、誤って落ちるものが0本であることを確認済み。
_MAI_CASUAL = re.compile(
    r"わかるよ[ぉお]?[、。]|だよ[ぉお]|よ[ぉお][。、\n！]|ね[ぇえ][。、\n]|でも実はね|んだよね|もんね|"
    r"ちゃうんだ|ちゃうよ|ちゃうの[。\n]|あげてね|なっちゃう|(?<![でま])なの[。\n]|んだよ[。、\n]|"
    r"だったなぁ|だなぁ|ほしいなぁ")
# 2026-11-30 ご本人「ピラティスやYouTubeのことがかなり流れてくるのでそれ以外の投稿を」
_MAI_TOPIC_NG = re.compile(r"ピラティス|YouTube|Youtube|youtube|ユーチューブ")
# 2026-12-01 ご本人「こちらの投稿は意味がよく分からないので今後出ないようにお願い致します」
# （「予約を入れてはキャンセル」をくり返してしまう方！…キャンセルが続いている間、バストは…）。
# 予約のキャンセル・予約を逃すことを取り上げて、読む人に問いただす投稿は作らない。
_MAI_CANCEL_NG = re.compile(r"キャンセル|予約を逃")
# 2026-12-05 ご本人「『予約が埋まっているのに胸が変わらない』の日本語が少し違う感じがするので
# こういった投稿を控えていただくのと、サロンに来てない時間が多い投稿も何回も出てきてるので
# この投稿は控えるように」。
# 「予約が埋まっている」はサロン側の言い方で、お客様の状態を表す言葉ではない
# （会話ルールの見本がサロンオーナー向けで、そこから混ざった）。
_MAI_BOOKED_NG = re.compile(r"予約[がはも]?(埋ま|いっぱい|満席)")
# 「サロンに来ていない日の方が多い／長い」は、在庫113本のうち14本に出ていた（測った数）
_MAI_AWAY_NG = re.compile(
    r"来ていない(日|時間|間)|(サロン|お店)に(来て|通って)い?ない|サロンにいない(日|時間)|施術の日より")
# 2026-11-24 ご本人「この言い回しが都度払いサロンと思われるような内容なので修正して欲しい」。
# 体験の金額だけを出して「金額を見てから判断してください」で終えると、1回で完結する
# サロンに見える。実際は通って変えるサロン（シート「6回で3カップアップ続出」
# 「変化が出る前に間が空いてしまう」）。金額に触れる投稿は、続けて変わることも書く。
_MONEY = re.compile(r"円|初回|体験コース|13,?200|17,?600")
# 2026-11-25 ご本人「体験料が高く感じる／贅沢／初回だけ試したい、の表現は控えて
# いただけると嬉しいです」。お客様の迷いを代弁するつもりでも、
# 高い・贅沢・1回で終わり、という印象を先に置いてしまう。
_PRICE_NG = re.compile(
    r"贅沢|高く感じ|高いと思|高いけど|高そう|高いかな|お高い|"
    r"初回だけ|一回だけ|1回だけ|お試しだけ|試すだけ|様子見だけ")
_KEEP_GOING = re.compile(r"\d\s*回|何回|回数|続け|通っ|通う|通い|ヶ月|か月|カ月|毎週|ペース")
_MAI = re.compile(
    r"わかるよ[ぉお]|だよ[ぉお]|よ[ぉお][。、\n]|ね[ぇえ][。、\n]|からね[ぇえ]?[。、\n]|"
    r"でも実はね|んだよね|(?<!です)よね[。、\n]|もんね|ちゃうんだ|ちゃうよ|"
    r"あげてね|なっちゃう|[^で]なの[。、\n]|んだよ[。、\n]|だったなぁ|だなぁ")
KANSAI_MIN_TOTAL = 3   # 1投稿（全部あわせて）で最低これだけ関西弁を入れる
# ⚠️ 2026-11-18：後ろに「」や「の」が来る関西弁を取りこぼしていた
# （「できてへん」「お金が残らへん」「売れひん」「何が漏れてるんやろって」が全部0か所
# 判定で、試し10本のうち8本が落ちた）。否定形は句読点を要求せず、語そのもので数える。
# 標準語アカウント9件・922本に当てて誤って当たらないことを確認済み。
_KANSAI = re.compile(
    r"やねん|ねん[。、\n！？]|あってん|やってん|してん[。、\n]|"
    r"[らりれわかきけさしせたちてなにねまみめばび]へん|[れけせてめえ]ひん|へんかっ|せえへん|"
    r"やん[。、\n？！]|やろ(?!う)|やった[。、\n]|やのに|やから|やけど|やと(?!う)|やで[。、\n！]|"
    r"ちゃう|ほんま|めっちゃ|なあかん|あかん|なんぼ|せや[からけどなねん]|"
    r"でええ|ええ[かやわよねで]|知らんかっ|[しやい]てはる|[しやい]っとる|もた[。、\n]|や[。！]")


def _mai_reason(post):
    """大和田真衣さん（@mai.oowada）の投稿が、ご本人の指示に合っているか。合わなければ理由。

    作るとき（生成・素材登録）と出すとき（post_saas.pick_post）の両方がこれを使う。"""
    parts = [str(x) for x in (post if isinstance(post, list) else [post]) if str(x).strip()]
    whole = "\n".join(parts)
    m = _MAI_CASUAL.search(whole)
    if m:
        return f"くだけた言い方が入っている（「{m.group(0)}」・です・ます調で書く：2026-11-30 ご本人指示）"
    m = _MAI_TOPIC_NG.search(whole)
    if m:
        return f"出さない話題が入っている（「{m.group(0)}」・2026-11-30 ご本人指示）"
    m = _MAI_CANCEL_NG.search(whole)
    if m:
        return f"予約のキャンセルを取り上げている（「{m.group(0)}」・2026-12-01 ご本人指示）"
    m = _MAI_BOOKED_NG.search(whole)
    if m:
        return f"お客様に使わない言い方が入っている（「{m.group(0)}」はサロン側の言葉・2026-12-05 ご本人指示）"
    m = _MAI_AWAY_NG.search(whole)
    if m:
        return f"「サロンに来ていない日」の話が入っている（「{m.group(0)}」・何回も出ていた・2026-12-05 ご本人指示）"
    if _MONEY.search(whole) and not _KEEP_GOING.search(whole):
        return "体験の金額だけで終わっている（通って変わることも同じ投稿に書く）"
    ng = _PRICE_NG.search(whole)
    if ng:
        return f"控えてほしい表現が入っている（「{ng.group(0)}」・2026-11-25 ご本人指示）"
    return None


def style_reason(post, safe_name: str):
    """アカウントごとの話し方に合っていなければ理由を返す。問題なければ None。

    ⚠️ 以前は「どこかに1か所でもあればOK」だった。そのため1部目が丸ごと標準語でも
    通り、在庫65本のうち46本が関西弁1か所だけ・43本は1部目にゼロになっていた
    （2026-11-18 彩さん「晶子先生関西弁じゃない」。実際に出た投稿は「田舎やから」の
    1か所だけで、あとは全部標準語だった）。決まりの通り、部ごとに見る。
    """
    if safe_name in KANSAI_ACCOUNTS:
        pat, label, need, per_part = _KANSAI, "関西弁", KANSAI_MIN_TOTAL, 2
    elif safe_name in MAI_ACCOUNTS:
        return _mai_reason(post)
    else:
        return None
    parts = [str(x) for x in (post if isinstance(post, list) else [post]) if str(x).strip()]
    counts = [len(pat.findall(x)) for x in parts]
    for i, c in enumerate(counts[:per_part]):   # 部ごとに必須の数
        if c == 0:
            return f"{i + 1}部目に{label}が無い（1部目・2部目それぞれ1か所以上）"
    if per_part == 0 and len(counts) > 1 and counts[1] == 0:
        return f"2部目に{label}が無い（2部目に1か所以上）"
    total = sum(counts)
    if total < need:
        return f"{label}が薄い（全体で{total}か所・{need}か所以上にする）"
    return None


def area_for_opening(salon: dict, topic) -> str:
    """1行目の【】に入れる地名。ヒアリングの所在地欄に**実際に書かれている名前だけ**を返す。

    ⚠️ トピックの地名（AIが所在地から推定したもの。例「豊中市」）をそのまま使うと、
    所在地欄に無い名前のとき、保存前の事実照合が「ヒアリングに無い場所」として
    全部捨てる（2026-11-13 アイリスで【豊中市】の投稿が全滅した。所在地欄は
    「阪急服部天神駅徒歩5分」）。検査のほうが正しいので、地名を検査に合わせる。
    """
    location = str(salon.get("所在地（最寄り駅・徒歩時間）", "") or "")
    if not location:
        return ""
    cand = (str(topic or "").split() or [""])[0]
    if cand and cand in location:
        return cand
    m = re.search(r"([^\s　、。（）()]+?)駅", location)
    if m:
        name = _RAIL_PREFIX.sub("", m.group(1)).strip()
        if 1 < len(name) <= 8:
            return name
    return ""


def build_prompts(rules: str, slot: str, count: int, existing: str = "", area: str = ""):
    """生成に渡す system / user プロンプトを組み立てる。

    ⚠️ 本番（generate_for_salon）とプレビュー（preview_gen.py）で同じものを使う。
    別々に持つと「見せた例と違うものが本番に出る」。
    """
    slot_hint = _SLOT_HINTS[slot]

    # ⚠️ 朝・昼・夜すべてツリー（短い1部目＋2部目）にする。
    # 彩さんの3アカウント879投稿を実測した結果、**本文が短いほど見られる**が
    # 朝・昼・夜のどこでも一致した（2026-09-13）。
    #   bemolle_diet 朝：〜100字=表示228 / 200字〜=表示12
    #   aya_kuroki_0929 夜：〜100字=表示310 / 200字〜=表示30
    # 「昼が強い」と見えていたのは、昼だけツリーで1部目が短かったから
    # （本文の長さの中央値は 昼72字 / 朝263字）。時間帯の差ではなかった。
    # 中身の量を減らさずに入口だけ短くするため、全スロットをツリーに揃える。
    output_format = """全投稿をツリー（2部構成）にする。各要素は2要素の配列。改行は\\nで表現。

出力例:
[
  ["1部目フック\\n\\n途中で止める", "2部目は答えから\\n\\nCTA"],
  ["別の1部目", "別の2部目"]
]"""
    tree_rule = """- 全投稿をツリー（2部構成・配列形式）にする
- 1部目末尾は答えを出さずに途中で止めるクリフハンガー形式
- 1部目末尾を「予告文」で終えること絶対禁止：「〜を書きます」「〜を話します」「〜をお伝えします」「〜を紹介します」「正直に書きます」など、内容を宣言するメタ発言は全てNG。話を始めてしまい、一番気になるところで止めること
  例：❌「その時、考えたことを書きます。」→ ✅「頭に最初に浮かんだのは、売上でも採用でもありませんでした。」
- 2部目は接続詞・前置きなしで答えから書き始める
"""
    length_rule = ("- **1部目は60〜100字**。これがタイムラインに出る部分で、ここが短いほど読まれる（実測）。"
                   "100字を超えないこと\n"
                   "- 2部目は120〜250字。長くても300字を超えないこと")

    # ⚠️ キャッシュは「先頭から同じ内容が続くところまで」しか効かない。
    # 朝・昼・夜で変わる「時間帯の特性」がルールの直後にあったため、枠が変わるたびに
    # キャッシュを作り直していた（2026-11-13 実測：読込20万に対して書込22万）。
    # どの枠でも同じ部分を先にまとめてキャッシュし、枠で変わる部分は後ろの別ブロックにする。
    # 【地域名】で始める本数を、地名つきで指定する（実店舗だけ）。
    # ルール本文に「10本に2〜3本」と目安で書いただけでは、75本中0〜4本しか入らなかった
    # （2026-11-13 実測。指示が1.4万字の途中に埋もれ、地名もAI任せだった）。
    # 地名はコード側で確定させ、いちばん効く最後の指示で本数まで言う。
    area_rule = ""
    if area:
        n_area = max(2, round(count * 0.2))
        area_rule = (f"- **全{count}本のうち{n_area}本は、1行目を必ず「【{area}】」で始める**"
                     f"（例：「【{area}】〇〇が気になり始めた方！」。【{area}】のあとに呼びかけを続けて1行にする。"
                     f"地名は「{area}」をこのまま使い、ほかの地名に変えない）。残りの本には【】を付けない\n"
                     f"- ⚠️ 【{area}】の投稿でも、ほかの投稿でも、**時間の長さ（〇分・〇秒・〇時間）を書かない**。"
                     f"「毎朝5分」「10分でできる」などは、実績に無い数字として保存前に全部捨てられる"
                     f"（2026-11-13 【地域名】の投稿87本中78本がこれで落ちた）。時間ではなく、何をするかだけを書く\n")

    system_common = f"""あなたはSNS投稿の専門家です。
以下のサロン情報・ルールに従って、Threads用の投稿文を生成してください。

=== サロン情報・投稿ルール ===
{rules}

=== 医療・成分・学術名称の取り扱い（最優先ルール）===
成分名・学術名称・数値データは、上記のサロン情報に明記されているもののみ使用すること。
サロン情報に記載のない成分名・効能・数値・学術名称を創作・推測して書くことは絶対禁止。
週次インサイトに「成分名を列挙せよ」「学術名称を強調せよ」等のルールがあっても、サロン情報に根拠がない場合は無視すること。

=== 出力形式（厳守）===
JSON配列だけを返してください。
{output_format}

JSON配列以外の文字は一切出力しないでください。"""
    system_slot = f"""=== 時間帯の特性 ===
{slot_hint}"""
    system_prompt = [
        {"type": "text", "text": system_common, "cache_control": {"type": "ephemeral"}},
        {"type": "text", "text": system_slot},
    ]

    user_prompt = f"""{count}本の{slot}投稿を生成してください。

必ず守ること：
- 1行目は「誰に向けた話か」が分かる呼びかけにする（上の会話型ルールの通り）。本題のフックは2行目以降に置き、そこでスクロールを止める
{area_rule}- ギャップ投稿（「〇〇なのに△△」「実は〇〇だった」）を半数以上に使う
- オーナーの実体験を素材にした投稿を複数本入れる（失敗談は、サロン情報に具体的な失敗・コンプレックスが書かれている場合のみ。無ければ創作しない）
- 全{count}本が違う切り口・違う素材
- このサロン固有の口癖・言葉・コンセプトワードを文体に自然に反映させ、他のどのサロンとも被らない個性を出す
- ハッシュタグ禁止
{length_rule}
{tree_rule}- {count}本すべてJSON配列に含める

既存投稿（この角度は避ける）：
{existing if existing else "（まだなし）"}"""

    return system_prompt, user_prompt


def build_rules(salon: dict, safe_name: str, file_key: str = ""):
    """そのアカウントに当てるルール全文を組み立てる。(rules, is_custom) を返す。

    ⚠️ 本番の生成（generate_for_salon）とプレビュー（preview_gen.py）で
    必ず同じものを使う。別々に組み立てると「見せた例と違うものが本番に出る」。
    """
    stype = salon.get("_type")
    # rules_custom/<safe_name>.md があれば、フォーム由来のルールより優先する
    # （手動キュレーションしたペルソナ・実話リスト縛りのアカウント用。週次インサイトも混ぜない）
    custom_rules_path = os.path.join(os.path.dirname(__file__), "rules_custom", f"{safe_name}.md")
    is_custom = os.path.exists(custom_rules_path)
    if is_custom:
        with open(custom_rules_path, encoding="utf-8") as f:
            rules = f.read()
        print(f"[saas] {file_key}: カスタムルール rules_custom/{safe_name}.md を使用")
    elif stype == "b2b":
        rules = b2b_to_rules(salon)
        if safe_name in OWN_TSUKKOMI_ACCOUNTS:
            # 彩さん自身のアカウントだけ。お客様の法人向けアカウントの口調は変えない
            rules = rules.replace(_B2B_NO_CASUAL, OWN_TSUKKOMI_RULE)
    elif stype == "school":
        rules = school_to_rules(salon)
    elif stype == "napori":
        rules = napori_to_rules(salon)
    else:
        rules = salon_to_rules(salon)

    # 全アカウント共通の会話型ルール（2026-11-10 鷺さんの指摘）。
    # カスタムルールのアカウントにも当てる（彩さん「運用しているすべてのアカウント」）。
    from botlib import load_conversation_rules
    rules = load_conversation_rules() + "\n\n---\n\n" + rules

    # アカウントごとの話し方（ヒアリング欄に無く、彩さんが決めたもの）
    style = SPEAKING_STYLE.get(safe_name)
    if style:
        rules += "\n\n---\n\n" + style
        print(f"[saas] {file_key}: 話し方の個別指定を適用")

    # 週次リサーチから更新される共通インサイト（美容寄り）を追加。B2B・ナポリ（コンサル）・カスタムは対象外なのでスキップ。
    if stype not in ("b2b", "napori") and not is_custom:
        saas_rules_path = os.path.join(os.path.dirname(__file__), "GENERATE_RULES_saas.md")
        if os.path.exists(saas_rules_path):
            with open(saas_rules_path, encoding="utf-8") as f:
                weekly_insights = f.read()
            rules += f"\n\n{weekly_insights}"
    return rules, is_custom


def generate_for_salon(salon: dict):
    salon_name = salon.get("サロン名", "unknown")
    threads_id = normalize_threads_id(salon.get("Threadsのアカウント名（@から始まるID）", ""))
    file_key = threads_id if threads_id else salon_name
    safe_name = re.sub(r'[^\w\-]', '_', file_key)

    if _is_deactivated(file_key):
        print(f"[saas] {file_key}: 停止中(is_active=false) → 生成スキップ")
        return False

    Path(POSTS_DIR).mkdir(exist_ok=True)
    posts_path = os.path.join(POSTS_DIR, f"posts_{safe_name}.json")

    file_existed = os.path.exists(posts_path)
    if file_existed:
        posts = json.load(open(posts_path, encoding="utf-8"))
        for slot in ["morning", "noon", "evening"]:
            posts.setdefault(slot, [])
    else:
        posts = {"morning": [], "noon": [], "evening": []}

    rules, is_custom = build_rules(salon, safe_name, file_key)

    try:
        client = anthropic.Anthropic()
    except Exception as e:
        # キーが無い/無効なら全サロン生成不能＝沈黙させず落としてworkflowのLINE通知に乗せる
        raise RuntimeError(f"Anthropic APIキーが取得できません（全サロン生成不能）: {e}")
    generated_any = False

    # 実店舗のクライアントだけ、地域＋業種のトピックを1回だけ決めて在庫に持たせる。
    # 個人・B2B・スクール（全国が相手）は投稿内容に合わせたトピックのままにする。
    topic_added = False
    stype = salon.get("_type")
    if stype in (None, "", "salon") and not posts.get(TOPIC_KEY):
        area_topic = decide_area_topic(salon, client)
        if area_topic:
            posts[TOPIC_KEY] = area_topic
            topic_added = True
            print(f"[topic] {file_key}: 地域トピック '{area_topic}' を在庫に保存します")

    blind_slots = []
    needed_slots, filled_slots = [], []
    for slot in ["morning", "noon", "evening"]:
        remaining, counted = _remaining(posts, file_key, slot)
        # ⚠️ 数え切れていないときに「足りている」と判断しない。実際は0本でも
        # 「残5本→補充不要」になり、投稿側が枯渇して過去投稿の再利用に入る
        if counted and remaining > THRESHOLD:
            print(f"[saas] {file_key} {slot}: 残{remaining}本 → 生成不要")
            continue
        if not counted:
            if len(posts.get(slot, [])) > BLIND_REFILL_MAX:
                # 在庫の実数は多い。数え切れないまま足し続けても解決しないので人を呼ぶ
                print(f"[saas] {file_key} {slot}: 使用済みを数え切れず、在庫は"
                      f"{len(posts.get(slot, []))}本あるので補充を見送ります")
                blind_slots.append(slot)
                continue
            print(f"[saas] {file_key} {slot}: 使用済みを数え切れないため安全側に倒して補充します")

        needed_slots.append(slot)
        print(f"[saas] {file_key} {slot}: 残{remaining}本 → {GENERATE_COUNT}本生成開始")

        existing = "\n".join([str(posts[slot][i])[:80] for i in range(min(3, len(posts[slot])))])

        area = area_for_opening(salon, posts.get(TOPIC_KEY))
        system_prompt, user_prompt = build_prompts(rules, slot, GENERATE_COUNT, existing, area=area)

        from botlib import writer_model, WRITER_EFFORT
        new_posts, last_error = _ask_model(client, system_prompt, user_prompt,
                                           f"{salon_name} {slot}",
                                           keep_fn=_keep_valid_shape,
                                           model=writer_model(safe_name), effort=WRITER_EFFORT)

        if new_posts is None:
            # ここではLINEを送らない。この枠が本当に埋まらなかったかは
            # 後段の「補充できなかった枠」で判定され、そこで1通にまとめて届く。
            # スロットごとに送ると同じ障害で何通も飛ぶ（2026-09-14 本人指示）。
            print(f"[saas] {salon_name} {slot}: 3回試みて失敗 → {last_error}")
            continue

        new_posts = _validate_batch(new_posts, f"{salon_name} {slot}", salon)
        # アカウントごとの話し方（関西弁の指定など）に合わない投稿は保存しない
        _before = len(new_posts)
        new_posts = [p for p in new_posts if not style_reason(p, safe_name)]
        if len(new_posts) < _before:
            print(f"[saas] {salon_name} {slot}: 話し方が合わない {_before - len(new_posts)}本を除外"
                  f"（関西弁が入っていない）")
        # 書くAIを変えた3アカウントは、一人称の「うち」を保存しない（台帳の決まり・2026-12-15）。
        # style_reason に入れると在庫の検査（audit_pool）の数まで変わるので、作る時だけここで見る
        from botlib import WRITER_ACCOUNTS, uchi_reason
        if safe_name in WRITER_ACCOUNTS:
            _before = len(new_posts)
            new_posts = [p for p in new_posts if not uchi_reason(p)]
            if len(new_posts) < _before:
                print(f"[saas] {salon_name} {slot}: 一人称の「うち」が入った {_before - len(new_posts)}本を除外")
        # うらかたさんは予約の機能に触れない（書いてよい機能は売上・在庫・顧客・リマインドだけ・2026-12-15 彩さん）
        if safe_name == "urakata_san_official":
            _before = len(new_posts)
            new_posts = [p for p in new_posts if "予約" not in "".join(str(x) for x in (p if isinstance(p, list) else [p]))]
            if len(new_posts) < _before:
                print(f"[saas] {salon_name} {slot}: 「予約」に触れた {_before - len(new_posts)}本を除外")
        # ⚠️ 判断材料投稿だけでなく、通常の投稿にも事実照合を当てる。
        # 共感やストーリーの投稿でも「初回7,777円」「新宿駅から3分」のような
        # ヒアリングに無い事実がまぎれこむ（2026-09-13 Sol指摘）。
        # サロン以外（B2B・スクール・ナポリ・カスタム）は照合するヒアリング欄が
        # 無いので対象外。
        if stype in (None, "", "salon") and not is_custom:
            from botlib import judge_fact_violations as _fact_check
            kept = []
            for post in new_posts:
                reason = _fact_check(post, salon)
                if reason:
                    print(f"[saas] {salon_name} {slot}: 事実照合NGで除外 → {reason}: {str(post)[:50]}")
                else:
                    kept.append(post)
            new_posts = kept
        if not new_posts:
            print(f"[saas] {salon_name} {slot}: 全件検証NG → 追加なし")
            continue

        from botlib import drop_reused_openings
        new_posts = drop_reused_openings(new_posts, posts[slot], f"{salon_name} {slot}")
        posts[slot].extend(new_posts)
        print(f"[saas] {salon_name} {slot}: {len(new_posts)}本追加（合計{len(posts[slot])}本）")
        generated_any = True
        filled_slots.append(slot)

    # ⚠️ 補充が要る枠に1本も足せないと、在庫が尽きて過去投稿の再利用が始まる。
    # 黙って正常終了させない（2026-09-13 Sol 3巡目 指摘#2）
    missed = [x for x in needed_slots if x not in filled_slots]
    if missed:
        print(f"[saas] {salon_name}: 補充できなかった枠 {', '.join(missed)}")
        _alert(f"{salon_name}：{', '.join(missed)} の投稿ストックを補充できませんでした"
               f"（このままだと在庫が尽きて同じ投稿が再利用されます）")
        _FAILED_SALONS.append(f"{salon_name}({','.join(missed)})")

    if blind_slots:
        # 投稿は止まらず彩さんにできることも無いので、LINEにはしない（ログだけ）
        print(f"[saas] {salon_name}: 使用済み判定ができなかった枠 {', '.join(blind_slots)}"
              f"（Supabase側の不調の疑い。在庫はあるので投稿は続きます）")

    # ⚠️ 通常プールは判断材料より先に保存し切る。あとで判断材料が失敗しても、
    # せっかく作った通常分が保存されないまま消えることが無いようにする（Sol指摘#4）。
    if generated_any or topic_added:
        _save_pool(posts_path, posts)
        print(f"[saas] {posts_path} を更新しました")

    # ── 「このサロンを選ぶ判断材料」プール ─────────────────────────
    # 通常プールは200本以上あるので、通常プールに混ぜると数ヶ月先まで出番が来ない。
    # 別ファイルにして post_saas 側が JUDGE_RATE の割合でここから選ぶ。
    # 対象はサロン（来店してもらう店舗）のみ。B2B・スクール・ナポリ・カスタムは導線が違う。
    # ⚠️ ここでの失敗は投稿を止めない（通常プールがある）。他のサロンの生成も止めない。
    judge_added = False
    if stype in (None, "", "salon") and not is_custom:
        try:
            judge_added = _generate_judge_pool(client, rules, salon, salon_name,
                                               file_key, safe_name)
        except Exception as e:      # noqa: BLE001 判断材料の故障で全体を止めない
            # 通常投稿は止まらないのでLINEにはしない（ログだけ）
            print(f"[判断材料] {salon_name}: 中断しました（通常投稿は続きます）: {e}")

    if generated_any or judge_added:
        # 完了LINEは「新規クライアントの初回生成」のときだけ（オンボーディングの節目）。
        # 既存サロンの補充では送らない＝LINE配信数の節約（彩さんの方針 2026-07-12）。
        if not file_existed:
            _notify_admin(
                f"✅ 投稿生成完了！\n\n"
                f"Threads ID：@{file_key}\n\n"
                f"本日から自動配信が開始されます。"
            )

    return generated_any or judge_added


def _generate_judge_pool(client, rules: str, salon: dict, salon_name: str,
                         file_key: str, safe_name: str) -> bool:
    """「このサロンを選ぶ判断材料」投稿の専用プールを補充する。

    通常プールと同じ {morning, noon, evening} 構造の別ファイル
    posts_<name>.judge.json に貯める。切り口①〜⑤を1本ずつ作る。

    ⚠️ ファイル名を `_judge` にすると `<他サロン>_judge` の通常プールと衝突する。
    `_safe_name` は「.」を「_」に変えるので、「.judge」なら絶対に重ならない（Sol指摘#2）。"""
    path = os.path.join(POSTS_DIR, f"posts_{safe_name}.judge.json")
    pool = {}
    pool_existed = os.path.exists(path)
    if pool_existed:
        try:
            pool = json.load(open(path, encoding="utf-8"))
        except (OSError, ValueError) as e:
            # 読めないファイルを上書きすると、中身が何だったか分からなくなる。触らず知らせる
            # 通常投稿は止まらないのでLINEにはしない（ログだけ）
            print(f"[判断材料] {salon_name}: 既存プールを読めません → 触りません: {e}")
            return False
    if not isinstance(pool, dict):
        print(f"[判断材料] {salon_name}: 既存プールの形が違います → 触りません")
        return False
    # ⚠️ 持ち主が書かれていない既存ファイルに、いまの顧客名を付けて自分の物にしない。
    # 取り違えたら別の店の情報を客先で投稿することになる（2026-09-13 Sol 2巡目 指摘#5）
    if pool_existed and pool.get("_salon") != file_key:
        _alert(f"{salon_name}：判断材料プール {os.path.basename(path)} の持ち主が "
               f"{pool.get('_salon')!r} になっています"
               f"（別の店の情報を投稿する危険があるため触っていません）")
        return False
    pool["_salon"] = file_key
    for slot in ("morning", "noon", "evening"):
        if not isinstance(pool.get(slot), list):
            pool[slot] = []

    added = False
    empty_slots = []        # 「補充不要」と「作ろうとして作れなかった」を区別する
    blind_slots = []        # 使用済みを数え切れず、補充を見送った枠
    for slot in ("morning", "noon", "evening"):
        remaining, counted = _remaining(pool, file_key, slot)
        if counted and remaining > JUDGE_THRESHOLD:
            print(f"[判断材料] {file_key} {slot}: 残{remaining}本 → 生成不要")
            continue
        if not counted:
            if len(pool.get(slot, [])) > JUDGE_BLIND_REFILL_MAX:
                # ⚠️ ログだけで止めない。数え切れない状態が続くと判断材料が使われないまま
                # 補充もされず、誰も気づかない（2026-09-13 Sol 6巡目）
                print(f"[判断材料] {file_key} {slot}: 使用済みを数え切れず、在庫は"
                      f"{len(pool.get(slot, []))}本あるので補充を見送ります")
                blind_slots.append(slot)
                continue
            print(f"[判断材料] {file_key} {slot}: 使用済みを数え切れないため安全側に倒して補充します")
        print(f"[判断材料] {file_key} {slot}: 残{remaining}本 → {JUDGE_COUNT}本生成開始")

        system_prompt = f"""あなたはSNS投稿の専門家です。
以下のサロン情報・ルールに従って、Threads用の投稿文を生成してください。

=== サロン情報・投稿ルール ===
{rules}

=== 時間帯の特性 ===
{_SLOT_HINTS[slot]}

=== 今回だけの最優先指示 ===
今回作るのは全て「このサロンを選ぶ判断材料」投稿です。
ルール内の「## 「このサロンを選ぶ判断材料」投稿の作り方」に完全に従ってください。
サロン情報に書かれていない事実（住所・時間・金額・回数・所要時間）は絶対に創作しないこと。

=== 出力形式（厳守）===
JSON配列だけを返してください。各要素は2要素の配列（ツリー投稿）。改行は\\nで表現。

出力例:
[
  ["1部目フック\\n\\n途中で止める", "2部目は答えから\\n\\n予約先へ"],
  ["別の1部目", "別の2部目"]
]

JSON配列以外の文字は一切出力しないでください。"""

        user_prompt = f"""{JUDGE_COUNT}本の判断材料投稿を生成してください。

- 切り口①〜⑤を1本ずつ、順番に1本ずつ作る（同じ切り口を2本作らない）
- 全部ツリー（2部構成・配列）にする
- **1部目は60〜100字**。読み手の状況から入り、答えを出さずに途中で止める
  （店舗情報の見出しから始めない。「〜を書きます」のような予告もしない）
- 2部目で事実（場所・料金・流れ・向き不向き・比較）を出す。120〜250字
- 事実を並べず、エピソード・お客様の言葉・問いかけの中に溶かす
- ハッシュタグ禁止
- 本文の中でInstagramに触れない
- {JUDGE_COUNT}本すべてJSON配列に含める

既存の判断材料投稿（同じ書き出し・同じ例えを避ける）：
{chr(10).join(str(p)[:60] for p in pool[slot][-5:]) if pool[slot] else "（まだなし）"}"""

        new_posts, last_error = _ask_model(client, system_prompt, user_prompt,
                                           f"{salon_name} 判断材料/{slot}",
                                           keep_fn=_keep_valid_shape)
        if new_posts is None:
            # 判断材料プールが空でも通常プールで投稿は続く＝止まらない。
            # ただし黙って空のままだと機能が死んだことに誰も気づかないので知らせる。
            print(f"[判断材料] {salon_name} {slot}: 3回試みて失敗 → {last_error}")
            empty_slots.append(f"{slot}（{str(last_error)[:60]}）")
            continue

        def _parts(p):
            """ツリーは2要素の配列、単発は文字列。中身のある文字列だけ取り出す。"""
            if isinstance(p, str):
                return [p] if p.strip() else []
            if isinstance(p, list):
                return [x for x in p if isinstance(x, str) and x.strip()] if all(
                    isinstance(x, str) for x in p) else []
            return []

        new_posts = [p for p in new_posts if _parts(p)]
        new_posts = _validate_batch(new_posts, f"{salon_name} 判断材料/{slot}", salon)

        # ヒアリングに無い金額・距離・営業時間を書いていないか、機械で突き合わせる。
        # ⚠️ 各部だけでなく、つなげた全文にも当てる（1部目「受け付けるのは」＋
        # 2部目「夜22時です」のような部をまたぐ嘘を止めるため）
        from botlib import judge_fact_violations as _judge_fact_violations
        kept = []
        for post in new_posts:
            # ⚠️ 判断材料の投稿にも、通常の在庫と同じ「話し方」「控えてほしい表現」の
            # 検査を当てる。ここが抜けていたため、大和田さんの「贅沢すぎるかな」
            # 「初回だけ試してみたい」が判断材料プールに8本入り、実際に配信された
            # （2026-11-25 彩さん「ストックの中にも入ってない？」で発覚）
            reason = _judge_fact_violations(post, salon) or style_reason(post, safe_name)
            if reason:
                print(f"[判断材料] {salon_name} {slot}: 除外 → {reason}: {str(post)[:50]}")
            else:
                kept.append(post)
        new_posts = kept

        if not new_posts:
            print(f"[判断材料] {salon_name} {slot}: 全件除外 → 追加なし")
            empty_slots.append(f"{slot}（作った分が全部ルール違反で落ちた）")
            continue

        pool[slot].extend(new_posts)
        print(f"[判断材料] {salon_name} {slot}: {len(new_posts)}本追加（合計{len(pool[slot])}本）")
        added = True

    if added:
        _save_pool(path, pool)
        print(f"[判断材料] {path} を更新しました")
    if blind_slots:
        # 通常投稿は止まらないのでLINEにはしない（ログだけ）
        print(f"[判断材料] {salon_name}: 使用済み判定ができなかった枠 {', '.join(blind_slots)}")
    if empty_slots:
        # 「足りているから作らなかった」と「作ろうとして1本も残らなかった」は別物。
        # ⚠️ 1枠でも成功していると見逃す作りにしない。枠ごとに数えて必ず知らせる
        # （2026-09-13 Sol 2巡目 指摘#6）。
        # 通常投稿は止まらず割合が下がるだけなのでLINEにはしない（ログだけ）
        print(f"[判断材料] {salon_name}: 補充できなかった枠 {', '.join(empty_slots)}"
              f"（通常の投稿は止まりません）")
    return added


def main():
    target_salon = sys.argv[1] if len(sys.argv) > 1 else None

    # 使用上限中は走らせない。走らせても必ず同じ結果になり、そのたびに⚠️が飛ぶ
    # （1日2回×3週間で40通超。2026-11-12）。解除日を過ぎたら自動で再開する。
    until = usage_limit_active()
    if until:
        print(f"[saas] ClaudeのAPIが使用上限中です（{until} に解除予定）。"
              f"今回は生成しません。在庫から投稿は続きます")
        print(f"[saas] すぐ再開したいときは console.anthropic.com で上限を上げてから、"
              f"{os.path.basename(USAGE_LIMIT_FILE)} を消してください")
        return

    print("[saas] スプレッドシートを読み込み中...")
    sheet_failed = False
    try:
        salons = load_sheet_data() + load_school_data() + load_napori_data()
    except Exception as e:
        print(f"[saas] スプレッドシート読み込みエラー: {e}")
        print("[saas] google_service_account.json が設定されているか確認してください")
        # シートが読めなくても、ローカル定義（B2B等）だけは処理を続行する。
        # ただしシート由来の全クライアントを黙ってスキップすることになるため、
        # 最後に exit 2 で失敗させて workflow のLINE通知に乗せる。
        salons = []
        sheet_failed = True
        # これまではワークフローの失敗通知（exit 2）で拾っていた。まとめ通知に一本化した以上、
        # ここで溜めないと「シートが読めずクライアント全員を飛ばした」が黙って消える
        _alert(f"スプレッドシートが読めず、シート由来のクライアント全員を今回は生成できませんでした"
               f"（{str(e)[:120]}）")
    salons += load_local_salons()
    if not salons:
        sys.exit(1)

    print(f"[saas] {len(salons)}件のサロンを検出")

    processed_ids = set()  # シートとローカル定義に同じアカウントがいても二重生成しない
    failed_salons = []
    _FAILED_SALONS.clear()

    for salon in salons:
        salon_name = salon.get("サロン名", "")
        threads_id = normalize_threads_id(salon.get("Threadsのアカウント名（@から始まるID）", ""))
        if not salon_name:
            continue
        if target_salon and threads_id != target_salon and salon_name != target_salon:
            continue
        if threads_id and threads_id in processed_ids:
            print(f"[saas] {salon_name} (@{threads_id}) は処理済みのためスキップ（重複定義）")
            continue
        # ⚠️ 個人アカウントはここで補充しない。post_saas.py の中から
        # generate_posts.py saas_personal が GENERATE_RULES_personal.md（＋private素材）で補充する。
        # 2つの経路でルールが違うと、片方が古いコンセプト・古い名乗りの投稿を在庫に戻す
        # （2026-11-02 rules_custom/aya_kuroki_0929.md に旧名乗りが「絶対」で残っていた）
        if threads_id in _REFILLED_ELSEWHERE:
            print(f"[saas] {salon_name} (@{threads_id}) はここでは補充しません"
                  f"（generate_posts.py saas_personal が担当・ルールの二重管理を避ける）")
            continue
        if threads_id:
            processed_ids.add(threads_id)
        print(f"\n[saas] === {salon_name} (@{threads_id}) の処理開始 ===")
        # ⚠️ 1件の失敗で後続クライアントを未処理のまま終わらせない（2026-09-13 Sol指摘#4）。
        # 黙って飛ばすと翌週プールが枯渇するので、必ず通知して最後に失敗で終える。
        try:
            generate_for_salon(salon)
        except Exception as e:      # noqa: BLE001
            failed_salons.append(salon_name)
            print(f"[saas] {salon_name}: 生成中に失敗しました（他のサロンは続けます）: {e}")
            _alert(f"{salon_name}：生成が失敗しました（{str(e)[:120]}）")

    print("\n[saas] 全処理完了")
    if _FAILED_SALONS:
        print(f"[saas] ⚠️ 補充できなかった枠があります: {', '.join(_FAILED_SALONS)}（exit 4）")
        sys.exit(4)
    if failed_salons:
        print(f"[saas] ⚠️ 生成できなかったサロン: {', '.join(failed_salons)}（exit 3）")
        sys.exit(3)
    if sheet_failed:
        print("[saas] ⚠️ シート読み込み失敗によりシート由来のクライアントを未処理のまま終了（exit 2）")
        sys.exit(2)


if __name__ == "__main__":
    # ⚠️ どの終わり方（正常・sys.exit・例外）でも必ずまとめ通知を流す。
    # さらに「要対応があるのにLINEを送れなかった」回は終了コードを 5 にして、
    # ワークフローの失敗通知に必ず拾わせる（exit 0 のまま黙って消えた穴。2026-09-14 Sol指摘#1）
    rc = 0
    try:
        main()
    except SystemExit as e:
        rc = e.code if isinstance(e.code, int) else 1
    except BaseException:
        _flush_alerts()
        raise
    if not _flush_alerts() and rc == 0:
        print("[saas] 要対応があるのに渡せませんでした → exit 5（ワークフローの失敗通知に任せる）")
        rc = 5
    sys.exit(rc)
