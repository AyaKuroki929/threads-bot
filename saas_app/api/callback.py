from http.server import BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
import json
import os
import urllib.request
import urllib.parse

APP_ID = os.environ.get("THREADS_APP_ID", "985270787180212")
APP_SECRET = os.environ.get("META_APP_SECRET", "")
CALLBACK_URL = os.environ.get("CALLBACK_URL", "")
SUPABASE_URL = os.environ.get("SUPABASE_URL", "")
SUPABASE_KEY = os.environ.get("SUPABASE_SERVICE_KEY", "")
LINE_TOKEN = os.environ.get("ADMIN_NOTIFY_LINE_TOKEN", "")
GITHUB_PAT = os.environ.get("GITHUB_PAT", "")


def _notify_admin_line(text: str):
    """管理者LINE（Claude通知Bot）へ通知。失敗してもエラーを伝播しない。"""
    if not LINE_TOKEN:
        return
    try:
        req = urllib.request.Request(
            "https://api.line.me/v2/bot/message/broadcast",
            data=json.dumps({"messages": [{"type": "text", "text": text}]}).encode(),
            headers={"Authorization": f"Bearer {LINE_TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


def trigger_saas_generate(username: str):
    if not GITHUB_PAT:
        _notify_admin_line(
            f"⚠️ workflow_dispatch失敗（GITHUB_PAT未設定）\n\n"
            f"Threads ID：@{username}\n"
            f"OAuthは完了しているが、投稿生成が自動実行されていない。\n"
            f"手動で saas_generate.yml を実行してください。"
        )
        return
    payload = json.dumps({
        "ref": "main",
        "inputs": {"salon_name": username},
    }).encode()
    req = urllib.request.Request(
        "https://api.github.com/repos/AyaKuroki929/threads-bot/actions/workflows/saas_generate.yml/dispatches",
        data=payload,
        headers={
            "Authorization": f"Bearer {GITHUB_PAT}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception as e:
        _notify_admin_line(
            f"⚠️ workflow_dispatch失敗\n\n"
            f"Threads ID：@{username}\n"
            f"エラー：{type(e).__name__}: {e}\n\n"
            f"OAuthは完了しているが、投稿生成が自動実行されていない。\n"
            f"手動で saas_generate.yml を実行してください。\n"
            f"https://github.com/AyaKuroki929/threads-bot/actions/workflows/saas_generate.yml"
        )


def line_notify_oauth_complete(username: str):
    if not LINE_TOKEN:
        return
    text = (
        f"✅ とうこさん OAuth完了！\n\n"
        f"Threads ID：@{username}\n\n"
        f"投稿生成を自動実行しました。"
    )
    req = urllib.request.Request(
        "https://api.line.me/v2/bot/message/broadcast",
        data=json.dumps({"messages": [{"type": "text", "text": text}]}).encode(),
        headers={"Authorization": f"Bearer {LINE_TOKEN}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


def exchange_code(code):
    data = urllib.parse.urlencode({
        "client_id": APP_ID,
        "client_secret": APP_SECRET,
        "redirect_uri": CALLBACK_URL,
        "code": code,
        "grant_type": "authorization_code",
    }).encode()
    req = urllib.request.Request(
        "https://graph.threads.net/oauth/access_token",
        data=data,
        method="POST"
    )
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise Exception(f"exchange_code HTTP {e.code}: {body} | redirect_uri={CALLBACK_URL!r} | app_id={APP_ID!r}")


def get_long_lived_token(short_token):
    params = urllib.parse.urlencode({
        "grant_type": "th_exchange_token",
        "client_secret": APP_SECRET,
        "access_token": short_token,
    })
    url = f"https://graph.threads.net/access_token?{params}"
    try:
        with urllib.request.urlopen(url) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise Exception(f"get_long_lived_token HTTP {e.code}: {body}")


def get_user_info(token):
    url = f"https://graph.threads.net/me?fields=id,username&access_token={urllib.parse.quote(token)}"
    try:
        with urllib.request.urlopen(url) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise Exception(f"get_user_info HTTP {e.code}: {body}")


def get_instagram_url(customer_id: str) -> str:
    """line_usersテーブルからフォーム回答時に保存したinstagram_urlを取得。"""
    if not customer_id:
        return ""
    try:
        url = (f"{SUPABASE_URL}/rest/v1/line_users"
               f"?stripe_customer_id=eq.{urllib.parse.quote(customer_id)}"
               f"&select=instagram_url&limit=1")
        req = urllib.request.Request(url, headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            rows = json.loads(resp.read())
        return (rows[0].get("instagram_url") or "").strip() if rows else ""
    except Exception:
        return ""


def get_expected_threads_id(customer_id: str) -> str:
    """line_usersテーブルからフォーム回答時に保存したexpected_threads_idを取得。"""
    if not customer_id:
        return ""
    try:
        url = (f"{SUPABASE_URL}/rest/v1/line_users"
               f"?stripe_customer_id=eq.{urllib.parse.quote(customer_id)}"
               f"&select=expected_threads_id&limit=1")
        req = urllib.request.Request(url, headers={
            "apikey": SUPABASE_KEY,
            "Authorization": f"Bearer {SUPABASE_KEY}",
        })
        with urllib.request.urlopen(req, timeout=10) as resp:
            rows = json.loads(resp.read())
        return (rows[0].get("expected_threads_id") or "").strip().lower() if rows else ""
    except Exception:
        return ""


def save_to_supabase(user_id, username, access_token, stripe_customer_id=""):
    base_headers = {
        "apikey": SUPABASE_KEY,
        "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json",
        "Prefer": "return=minimal",
    }

    # 既存レコードを確認
    check_url = f"{SUPABASE_URL}/rest/v1/salons?threads_user_id=eq.{urllib.parse.quote(str(user_id))}&select=id"
    check_req = urllib.request.Request(check_url, headers={k: v for k, v in base_headers.items() if k != "Prefer"})
    try:
        with urllib.request.urlopen(check_req) as resp:
            existing = json.loads(resp.read())
    except urllib.error.HTTPError as e:
        raise Exception(f"Supabase check failed HTTP {e.code}: {e.read().decode()}")

    # ── アカウントの引っ越し（2026-12-11 nicoさん：@nico.lymph → @nico.skin.oita）──
    # お客様が別のThreadsアカウントへ移ると、新しいアカウントのIDでは行が見つからない。
    # そのまま新しい行を作ると、①投稿の記録（post_logs）が古い行に残り、古いアカウントで
    # 出した投稿が新しいアカウントにもう一度出る ②同じ顧客IDの行が2つになり、解約のときに
    # 片方しか止まらない。同じ顧客IDの行がちょうど1つあれば、その行を新しいアカウントに付け替える。
    # （別人のアカウントでないことは、この関数の前の「フォーム記載との照合」で確かめてある）
    migrate = False
    if not existing and stripe_customer_id:
        by_cus_url = (f"{SUPABASE_URL}/rest/v1/salons?stripe_customer_id=eq."
                      f"{urllib.parse.quote(str(stripe_customer_id))}&select=id,salon_name")
        by_cus_req = urllib.request.Request(by_cus_url, headers={k: v for k, v in base_headers.items() if k != "Prefer"})
        try:
            with urllib.request.urlopen(by_cus_req) as resp:
                same_customer = json.loads(resp.read())
        except urllib.error.HTTPError as e:
            raise Exception(f"Supabase check(customer) failed HTTP {e.code}: {e.read().decode()}")
        if len(same_customer) == 1:
            existing = same_customer
            migrate = True
            # LINEでは知らせない（付け替えは、こちらで申込みの記録を新しいアカウント名に
            # 変えた時にしか通らない＝彩さんが知っている操作。通知の枠を使わない）
            print(f"[callback] アカウントの付け替え: @{same_customer[0].get('salon_name')} → @{username}")
        elif len(same_customer) > 1:
            raise Exception(f"同じ顧客IDの行が{len(same_customer)}件あり、どれを付け替えるか決められません")

    instagram_url = get_instagram_url(stripe_customer_id)

    payload = {
        "salon_name": username,
        "access_token": access_token,
        "is_active": True,
    }
    if stripe_customer_id:
        payload["stripe_customer_id"] = stripe_customer_id
    if instagram_url:
        payload["instagram_url"] = instagram_url

    if existing:
        # 再認証：既存レコードをPATCH
        salon_id = existing[0]["id"]
        if migrate:
            payload["threads_user_id"] = str(user_id)
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/salons?id=eq.{salon_id}",
            data=json.dumps(payload).encode(),
            headers=base_headers,
            method="PATCH"
        )
    else:
        # 新規登録：INSERT
        payload["threads_user_id"] = str(user_id)
        req = urllib.request.Request(
            f"{SUPABASE_URL}/rest/v1/salons",
            data=json.dumps(payload).encode(),
            headers=base_headers,
            method="POST"
        )

    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status
    except urllib.error.HTTPError as e:
        raise Exception(f"Supabase save failed HTTP {e.code}: {e.read().decode()}")


# Meta審査の録画用（英語）。/review → /connect?insights=1&lang=en から来たときだけ使う
SUCCESS_HTML_EN = """<!DOCTYPE html>
<html lang="en">
<head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1"><meta name="robots" content="noindex,nofollow"><title>Connected</title>
<style>body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;margin:0;display:flex;align-items:center;justify-content:center;min-height:100vh;color:#111}}
.card{{max-width:520px;padding:40px 28px;text-align:center}}h1{{font-size:24px}}p{{color:#444;line-height:1.7}}
.btn{{display:inline-block;background:#111;color:#fff;text-decoration:none;padding:14px 28px;border-radius:8px;font-weight:600}}</style></head>
<body><div class="card">
<h1>✅ Connected</h1>
<p>Your Threads account <strong>@{username}</strong> is now linked to Threads Auto Post.<br>
Open the dashboard to see your recent posts and, with <strong>threads_manage_insights</strong>, how they performed.</p>
<a class="btn" href="/dashboard?account={username}">Open the dashboard</a>
</div></body></html>"""

SUCCESS_HTML = """<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><title>接続完了</title>
<style>body{font-family:sans-serif;text-align:center;padding:60px;background:#f9f9f9;}
h1{color:#333;}p{color:#666;}</style>
</head>
<body>
<h1>✅ 接続が完了しました</h1>
<p>Threadsアカウントの自動投稿設定が完了しました。<br>
初回の投稿は設定完了後に自動的に開始されます。</p>
</body></html>"""

ERROR_HTML = """<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><title>エラー</title></head>
<body><h1>❌ エラーが発生しました</h1><p>{message}</p></body></html>"""

PENDING_APPROVAL_HTML = """<!DOCTYPE html>
<html lang="ja">
<head><meta charset="UTF-8"><title>連携できません</title>
<style>
body{{font-family:sans-serif;text-align:left;padding:30px 20px;background:#fff8e1;max-width:560px;margin:0 auto;}}
h1{{color:#e65100;margin-bottom:16px;text-align:center;font-size:22px;}}
h2{{color:#1565c0;margin-top:24px;font-size:18px;border-bottom:2px solid #1565c0;padding-bottom:6px;}}
p{{color:#444;line-height:1.7;font-size:15px;}}
.box{{background:#fff;border:2px solid #ffb74d;border-radius:12px;padding:20px;margin:16px 0;}}
.btn{{display:block;background:#ff9800;color:#fff;padding:14px 24px;border-radius:8px;text-decoration:none;font-weight:bold;font-size:16px;margin:20px auto;text-align:center;max-width:280px;}}
.btn:hover{{background:#f57c00;}}
.steps{{background:#f5f5f5;padding:14px 18px;border-radius:8px;margin-top:8px;}}
.case{{background:#e3f2fd;border-left:4px solid #1565c0;padding:12px 16px;margin:12px 0;}}
strong.warn{{color:#d32f2f;}}
</style>
</head>
<body>
<h1>❌ 連携できませんでした</h1>
<div class="box">
<p>主な原因は <strong>2つ</strong> あります。<br>当てはまる方を確認してください👇</p>

<h2>🅰️ 別アカウントでログイン中</h2>
<div class="case">
<p><strong class="warn">これが一番ありがちです</strong>。<br>
ブラウザで<strong>別のInstagramアカウント</strong>に
既にログインしていると、そのアカウントで承認しようとして
失敗します。</p>
<div class="steps">
<strong>解決方法（シークレットモードを使う）：</strong><br>
① スマホのブラウザアプリを開く<br>
② 「シークレットタブ/プライベートタブ」を開く<br>
　📍Safari：右下のタブアイコン → 左下「プライベート」<br>
　📍Chrome：右下「︙」→「新しいシークレットタブ」<br>
③ そのタブに連携URLを貼って開く<br>
④ Threads用のアカウントでログイン → 承認
</div>
<p style="margin-top:12px;color:#d32f2f;font-weight:bold;">
🚫 InstagramアプリやThreadsアプリはログアウトしないでください！<br>
（普段の利用に影響します）
</p>
</div>

<h2>🅱️ STEP1の承認反映待ち</h2>
<div class="case">
<p>Threadsアプリで【同意する】を押した直後の場合、<br>
Meta側で反映に<strong>5〜10分</strong>かかります。</p>
<div class="steps">
<strong>確認してほしいこと：</strong><br>
① Threadsアプリの【Invites】タブで【同意する】を押しましたか？<br>
② 押してから5分以上経っていますか？
</div>
</div>

<p style="margin-top:24px;text-align:center;">解決したら、もう一度こちらをタップしてください👇</p>
<a class="btn" href="{retry_url}">🔄 もう一度試す</a>
</div>
<p style="font-size:13px;color:#888;text-align:center;">それでも解決しない場合は、サポートまでご連絡ください。</p>
</body></html>"""


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        query = parse_qs(urlparse(self.path).query)
        code = query.get("code", [None])[0]

        if not code:
            self.send_response(400)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(ERROR_HTML.format(message="認証コードがありません").encode())
            return

        try:
            # state に customer_id が入っている（審査録画の "review-en" は顧客IDではないので空にする）
            customer_id = query.get("state", [""])[0]
            review_en = customer_id == "review-en"
            if review_en:
                customer_id = ""

            token_data = exchange_code(code)
            short_token = token_data["access_token"]

            long_token_data = get_long_lived_token(short_token)
            access_token = long_token_data["access_token"]

            user_info = get_user_info(access_token)
            username = user_info.get("username", "")

            # ⭐ OAuth で取得したThreadsアカウントが、フォームに記載されたThreads IDと一致するか確認
            # 不一致なら他人のアカウントで承認した可能性 → 拒否＋管理者通知
            expected_id = get_expected_threads_id(customer_id)
            actual_id = (username or "").strip().lower()
            if expected_id and actual_id and expected_id != actual_id:
                _notify_admin_line(
                    f"🚨 OAuthアカウント不一致を検出！\n\n"
                    f"フォーム記載：@{expected_id}\n"
                    f"OAuth承認：@{actual_id}\n"
                    f"Stripe顧客：{customer_id}\n\n"
                    f"⚠️ 他人のアカウントで承認した可能性。\n"
                    f"Supabaseへの保存・投稿生成は中断しました。\n"
                    f"クライアントに正しいアカウントで再認証してもらってください。"
                )
                # クライアントに表示するエラー
                self.send_response(403)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(ERROR_HTML.format(
                    message=(
                        f"承認したアカウント（@{actual_id}）が、お申込み時に記載されたアカウント（@{expected_id}）と異なります。<br><br>"
                        f"正しいThreadsアカウントでログインし直してから、もう一度STEP2のリンクをタップしてください。"
                    )
                ).encode())
                return

            save_to_supabase(
                user_id=user_info["id"],
                username=username,
                access_token=access_token,
                stripe_customer_id=customer_id,
            )
            trigger_saas_generate(username)

            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write((SUCCESS_HTML_EN.format(username=username) if review_en else SUCCESS_HTML).encode())

        except Exception as e:
            import logging, traceback
            logging.error("callback error: %s", e)
            detail = f"{type(e).__name__}: {e}"

            # STEP1 承認反映待ちエラーを検知してクライアント向けの分かりやすい画面を出す
            err_str = str(e)
            is_pending = (
                "threads_basic permission" in err_str
                or '"error_subcode":10' in err_str
                or "list of Threads testers" in err_str
            )
            if is_pending:
                customer_id = query.get("state", [""])[0]
                retry_url = f"https://saas.shikisai.work/api/connect?customer_id={urllib.parse.quote(customer_id)}" if customer_id else "#"
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.end_headers()
                self.wfile.write(PENDING_APPROVAL_HTML.format(retry_url=retry_url).encode())
                return

            self.send_response(500)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(ERROR_HTML.format(message=f"認証処理中にエラーが発生しました。<br><br><code>{detail}</code>").encode())
