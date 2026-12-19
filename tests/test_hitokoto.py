"""昼の「ひとこと」と遊び・本音の回（2026-12-19 彩さん決定）の試験。通信しない。

    python3 tests/test_hitokoto.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import botlib            # noqa: E402
import post_concept      # noqa: E402
import generate_posts    # noqa: E402

ME, OTHER = "aya_kuroki_ai", "bemolle_diet"
HITO = "ゴミ捨て場まで来た。\nゴミ、持ってない。\nAIで何でも効率化してる人間が、これです。"
TREE = ["閉店後も残ってる方！\n以前の私は全部手作業でした。", "2部目の本文です。" * 5]
fails = []


def check(name, cond):
    print(("✅ " if cond else "❌ ") + name)
    if not cond:
        fails.append(name)


# 形の検査
check("見本のひとことは通る", botlib.hitokoto_reason(HITO) is None)
check("長すぎるひとことは落ちる", botlib.hitokoto_reason("あ" * 91) is not None)
check("短すぎるひとことは落ちる", botlib.hitokoto_reason("ゴミ、ない。") is not None)
check("呼びかけで始まると落ちる",
      botlib.hitokoto_reason("忘れっぽいサロンオーナーさん！\nゴミを持たずにゴミ捨て場に来ました。") is not None)
check("名乗りが入ると落ちる",
      botlib.hitokoto_reason("サロンオーナーを早く帰らせたい黒木です。\nゴミ、持ってない。なんで。") is not None)
check("2部の配列は落ちる", botlib.hitokoto_reason(["ゴミ捨て場まで来た。ゴミ、持ってない。", "続き"]) is not None)

# 配信の直前：ひとことには名乗りも1行空けも付けない／ツリーには今までどおり付く
check("個人のひとこと＝名乗りを入れない", post_concept.add_signature(ME, [HITO]) == [HITO])
check("個人のひとこと＝名乗りなしで通る", post_concept.has_signature(ME, [HITO]))
got = post_concept.add_signature(ME, post_concept.ensure_opening_gap(TREE))
check("個人のツリー＝名乗りが入る", "黒木です" in got[0] and post_concept.has_signature(ME, got))
check("個人のツリー＝名乗りが無ければ止まる", not post_concept.has_signature(ME, TREE))
long_single = ["月曜の夜の案内です。" + "あ" * 100]
check("個人の長い1部（宣伝文など）＝ひとこと扱いにしない", not post_concept.is_hitokoto(ME, long_single))
check("個人の長い1部＝名乗りが入る", "黒木です" in post_concept.add_signature(ME, long_single)[0])
check("ほかのアカウントの短い1部＝ひとこと扱いにしない", not post_concept.is_hitokoto(OTHER, [HITO]))
check("お客様のアカウント＝ひとこと扱いにしない", not post_concept.is_hitokoto("some_client", [HITO]))

# 作る側：昼だけひとことの指示になる
rules = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "GENERATE_RULES_personal.md"), encoding="utf-8").read()
_, noon = generate_posts.build_saas_prompts(ME, rules, "noon", [HITO], 12)
sysm, morning = generate_posts.build_saas_prompts(ME, rules, "morning", [TREE], 12)
sysn, _ = generate_posts.build_saas_prompts(ME, rules, "noon", [HITO], 12)
check("個人の昼＝ひとことの依頼文", "ひとこと" in noon and "交流の回" not in noon)
check("個人の昼＝出力は文字列", "1本の投稿の文字列" in sysn[1]["text"] and "ちょうど2要素" not in sysn[1]["text"])
check("個人の昼＝在庫のひとことを渡す", "ゴミ捨て場まで来た" in noon)
check("個人の朝＝ツリーのまま", "ちょうど2要素" in sysm[1]["text"])
check("個人の朝＝遊び・本音の回の指定が入る", "遊び・本音の回" in morning and "【遊び1】" in morning)
_, b_noon = generate_posts.build_saas_prompts(OTHER, "ルール", "noon", [TREE], 12)
sysb, _ = generate_posts.build_saas_prompts(OTHER, "ルール", "noon", [TREE], 12)
check("ベモーレの昼＝ツリーのまま・遊びの指定なし",
      "ちょうど2要素" in sysb[1]["text"] and "遊び・本音の回" not in b_noon)

# 遊びの話の割り振り
ev = botlib.play_events(rules)
check("遊び・本音の素材が7つ読める", len(ev) == 7)
picked = [e for s in ("morning", "noon", "evening") for e in botlib.assign_events(ev, s, 4, seed="2026-12-19")]
check("朝・昼・夜で同じ話が重ならない", len(picked) == len(set(picked)) == 7)
check("10本に3本", botlib.play_quota(10) == 3 and botlib.play_quota(12) == 4)
check("交流の回の出来事は今までどおり読める", len(botlib.interact_events(rules)) >= 3)

if fails:
    print(f"\n❌ {len(fails)}件 失敗")
    sys.exit(1)
print("\n✅ 全項目パス")
