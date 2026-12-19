"""本番と同じルールで投稿を試し作りして、ログに出すだけのプレビュー。

ファイルへ書き込まず・コミットせず・投稿もしない。本番プールは汚さない。

  python3 preview_gen.py                         # 既定 urakata_san_official
  python3 preview_gen.py syoko_happy_salon       # Threads ID か サロン名
  python3 preview_gen.py all                     # 運用中の全アカウントを1本ずつ

⚠️ ルール（build_rules）とプロンプト（build_prompts）は本番の generate_saas_posts.py と
同じ関数を呼ぶ。ここで見た形が、そのまま本番で作られる形になる。
B2B（うらかたさん）はシート不要。シート由来（サロン・スクール）は
GOOGLE_SERVICE_ACCOUNT_JSON が要る。
"""
import os
import re
import sys

import anthropic

from generate_saas_posts import (
    build_prompts,
    build_rules,
    load_local_salons,
    load_napori_data,
    load_school_data,
    load_sheet_data,
    normalize_threads_id,
    _ask_model,
    _keep_valid_shape,
)
import post_concept

COUNT = int(os.environ.get("PREVIEW_COUNT") or 2)
SLOTS = (os.environ.get("PREVIEW_SLOTS") or "morning,noon,evening").split(",")
AREA = (os.environ.get("PREVIEW_AREA") or "").strip()
# 書くAIを変えて試す時だけ入れる（空なら本番と同じAI）。2026-12-15 彩さん「見本作って」
MODEL = (os.environ.get("PREVIEW_MODEL") or "").strip()
EFFORT = (os.environ.get("PREVIEW_EFFORT") or "").strip()


def collect_salons():
    salons = []
    for name, fn in (("サロン", load_sheet_data), ("スクール", load_school_data),
                     ("ナポリ", load_napori_data)):
        try:
            got = fn()
        except Exception as e:
            print(f"[preview] {name}のシートが読めません: {str(e)[:100]}")
            continue
        print(f"[preview] {name}のシート: {len(got)}件")
        salons += got
    local = load_local_salons()
    print(f"[preview] ローカル定義: {len(local)}件")
    salons += local
    return salons


def preview_by_rules_file(rules_file, label, client):
    """ファイルのルールだけで作る（generate_posts.py 側の経路＝ベモーレ・個人用）。

    ⚠️ これらは generate_saas_posts ではなく generate_posts.py が補充する。
    指示文は generate_posts.build_saas_prompts（本番と同じ関数）で作る。
    private リポの素材（_private.md）はここでは読まないので、
    主人の実話など非公開の素材を使った投稿は出てこない。
    """
    import os as _os, json as _json
    base = _os.path.dirname(_os.path.abspath(__file__))
    # ⚠️ ルールの読み込みも指示文も、本番（generate_posts.py）と同じ関数を使う。
    # 別の作り方をすると、試しの出来が本番の予測にならない（2026-11-27 個人アカウントの
    # 試しがお店向けの文になっていた）。
    import generate_posts as _gp
    rules = _gp._load_rules(rules_file)
    try:
        _pool = _json.load(open(_os.path.join(base, "posts_saas", f"posts_{label}.json"), encoding="utf-8"))
    except Exception:                                    # noqa: BLE001
        _pool = {}
    print("\n" + "#" * 70)
    print(f"# {label}（{rules_file}）")
    print("#" * 70)
    for slot in SLOTS:
        slot = slot.strip()
        if not slot:
            continue
        system_prompt, user_prompt = _gp.build_saas_prompts(
            label, rules, slot, _pool.get(slot) or [], COUNT)
        from botlib import is_hitokoto_slot, hitokoto_reason
        _hito = is_hitokoto_slot(label, slot)
        # 昼の「ひとこと」は1部だけの文字列。本番（generate_for_saas）と同じ検査で残す
        _keep = ((lambda arr: [x for x in (y[0] if isinstance(y, list) and len(y) == 1 else y for y in arr)
                               if isinstance(x, str) and not hitokoto_reason(x)])
                 if _hito else _keep_valid_shape)
        posts, err = _ask_model(client, system_prompt, user_prompt,
                                f"preview {label} {slot}", keep_fn=_keep, model=MODEL, effort=EFFORT)
        print(f"\n========== {slot} ==========")
        if not posts:
            print(f"（生成できませんでした: {err}）")
            continue
        for i, p in enumerate(posts, 1):
            parts = p if isinstance(p, list) else [p]
            if not post_concept.is_hitokoto(label, parts):
                parts = post_concept.ensure_opening_gap(parts)
            parts = post_concept.add_signature(label, parts)
            print(f"\n--- {i}本目 ---")
            for j, part in enumerate(parts, 1):
                print(f"【{j}部目】{len(part)}字")
                print(part)


def key_of(salon):
    tid = normalize_threads_id(salon.get("Threadsのアカウント名（@から始まるID）", ""))
    return tid or salon.get("サロン名", "")


def preview(salon, client):
    file_key = key_of(salon)
    safe_name = re.sub(r"[^\w\-]", "_", file_key)
    rules, _ = build_rules(salon, safe_name, file_key)
    print("\n" + "#" * 70)
    print(f"# {salon.get('サロン名', '')}（@{file_key}） 種別={salon.get('_type') or 'salon'}")
    print("#" * 70)
    sample = {"morning": [], "noon": [], "evening": []}
    for slot in SLOTS:
        slot = slot.strip()
        if not slot:
            continue
        # 本番は在庫の _topic から地名を取る。プレビューは在庫を読まないので PREVIEW_AREA で渡す
        system_prompt, user_prompt = build_prompts(rules, slot, COUNT, area=AREA)
        posts, err = _ask_model(client, system_prompt, user_prompt,
                                f"preview {file_key} {slot}", keep_fn=_keep_valid_shape, model=MODEL, effort=EFFORT)
        print(f"\n========== {slot} ==========")
        if not posts:
            print(f"（生成できませんでした: {err}）")
            continue
        sample.setdefault(slot, []).extend(posts)
        for i, p in enumerate(posts, 1):
            parts = p if isinstance(p, list) else [p]
            # 配信されるときの形（名乗りが入るアカウントは入れて見せる）
            parts = post_concept.ensure_opening_gap(parts)
            parts = post_concept.add_signature(file_key, parts)
            print(f"\n--- {i}本目 ---")
            for j, part in enumerate(parts, 1):
                print(f"【{j}部目】{len(part)}字")
                print(part)
    audit_sample(sample, safe_name)


def audit_sample(sample: dict, safe_name: str) -> None:
    """試しに作った分を数で確かめる。2〜3本を目で見て「良さそう」で決めないため。"""
    try:
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "scripts"))
        import audit_pool
        m = audit_pool.audit(sample, safe_name)
        print("\n[audit] " + audit_pool.line(safe_name, m))
        bad = audit_pool.problems(m)
        for b in bad:
            print(f"[audit]    ⚠️ {b}")
        if m["total"] < 8:
            print(f"[audit]    ⚠️ 試した本数が{m['total']}本しかありません。"
                  f"作り直しを決める前に、8本以上で測ってください")
        elif not bad:
            print("[audit]    問題なし（この数字を見てから作り直しを決める）")
    except Exception as e:              # noqa: BLE001
        print(f"[audit] 検査を実行できませんでした: {str(e)[:100]}")


def main():
    target = sys.argv[1] if len(sys.argv) > 1 else "urakata_san_official"
    # generate_posts.py が補充するアカウント（シートに無い）はルールファイルで作る
    # ⚠️ 個人アカウントは「_rules」を付けなくても本番の作り方（generate_posts.py）で作る。
    # 以前は `aya_kuroki_ai` と指定すると下の「ローカル定義」（お店用の作り方）に流れ、
    # 「プロフィールのリンクからご予約できます」のようなお客様向けの文が出ていた。
    # 本番で個人アカウントを補充するのは generate_posts.py だけなので、試しもそちらに揃える
    # （2026-11-27 同じ間違いで2回試しを無駄にした）。
    BY_RULES = {"bemolle_diet": "GENERATE_RULES.md",
                "aya_kuroki_ai": "GENERATE_RULES_personal.md",
                "aya_kuroki_ai_rules": "GENERATE_RULES_personal.md"}
    if target in BY_RULES:
        preview_by_rules_file(BY_RULES[target], target.replace("_rules", ""),
                              anthropic.Anthropic())
        print("\n################ END PREVIEW ################")
        return
    salons = collect_salons()
    if not salons:
        print("[preview] アカウントが1件も読めませんでした")
        sys.exit(1)
    if target == "all":
        chosen = [s for s in salons if s.get("サロン名")]
    else:
        chosen = [s for s in salons
                  if key_of(s) == target or s.get("サロン名") == target]
    if not chosen:
        print(f"[preview] 見つかりません: {target}")
        print("[preview] 候補: " + ", ".join(sorted({key_of(s) for s in salons if key_of(s)})))
        sys.exit(1)
    client = anthropic.Anthropic()
    seen = set()
    for salon in chosen:
        k = key_of(salon)
        if k in seen:
            continue
        seen.add(k)
        preview(salon, client)
    print("\n################ END PREVIEW ################")


if __name__ == "__main__":
    main()
