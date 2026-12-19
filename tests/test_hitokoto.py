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

# 配信の直前：ひとことと見なすのは、個人の昼の枠の、1部だけの短い投稿だけ
check("個人の昼のひとこと＝ひとこと", post_concept.is_hitokoto(ME, "noon", [HITO]))
check("個人の朝に来た短い1部＝ひとことにしない（2部目が欠けたツリーを免除しない）",
      not post_concept.is_hitokoto(ME, "morning", [HITO]))
check("個人の夜に来た短い1部＝ひとことにしない", not post_concept.is_hitokoto(ME, "evening", [HITO]))
long_single = ["月曜の夜の案内です。" + "あ" * 100]
check("個人の昼の長い1部＝ひとことにしない", not post_concept.is_hitokoto(ME, "noon", long_single))
check("個人の昼のツリー＝ひとことにしない", not post_concept.is_hitokoto(ME, "noon", TREE))
check("ベモーレの昼の短い1部＝ひとことにしない", not post_concept.is_hitokoto(OTHER, "noon", [HITO]))
check("お客様の昼の短い1部＝ひとことにしない", not post_concept.is_hitokoto("some_client", "noon", [HITO]))
# 名乗りの関数は元のまま（短い1部でも、渡されたら名乗りを入れる・無ければ止める）
check("名乗りの関数は短い1部にも名乗りを入れる", "黒木です" in post_concept.add_signature(ME, [HITO])[0])
check("名乗りの関数は名乗りの無い短い1部を通さない", not post_concept.has_signature(ME, [HITO]))
got = post_concept.add_signature(ME, post_concept.ensure_opening_gap(TREE))
check("個人のツリー＝名乗りが入る", "黒木です" in got[0] and post_concept.has_signature(ME, got))
check("個人のツリー＝名乗りが無ければ止まる", not post_concept.has_signature(ME, TREE))

# 作ったひとことの検査（本番と試し生成で同じ関数）
kept = botlib.keep_hitokoto([HITO, [HITO], "うちのキッチンは大惨事。\nなんで毎回こうなるの。ほんとに。", TREE, "短い"], "test")
check("検査＝よい物だけ残る（1つだけの配列は文字列に直す・「うち」やツリーは落ちる）", kept == [HITO, HITO])

# 投稿を選ぶ所（通信しない・在庫は一時フォルダ）
import json, tempfile                                    # noqa: E402
os.environ.setdefault("SUPABASE_URL", "https://fake.supabase.co")
os.environ.setdefault("SUPABASE_SERVICE_KEY", "fake")
os.environ.setdefault("SLOT", "noon")
import post_saas                                         # noqa: E402

_dir = tempfile.mkdtemp()
post_saas.POSTS_DIR = _dir
post_saas.JUDGE_RATE = 0
post_saas._trigger_generate = lambda name: True
post_concept.mismatch = lambda name, data: None
T1, T2, T3 = (["昼のツリー%d！\n本題です。" % i, "2部目の本文です。"] for i in (1, 2, 3))
M1 = ["朝のツリー！\n本題です。", "2部目の本文です。"]
H2 = "自転車のところに来た。\n鍵、持ってない。\nなんで。"


def pool(salon, **slots):
    post_saas._GENERATE_DISPATCHED.clear()
    del post_saas._REUSED[:]
    with open(os.path.join(_dir, f"posts_{salon}.json"), "w", encoding="utf-8") as f:
        json.dump({"morning": [], "noon": [], "evening": [], **slots}, f, ensure_ascii=False)


pool(ME, morning=[M1], noon=[T1, T2, T3, HITO, H2], evening=[M1])
got = {tuple(post_saas.pick_post(ME, "noon", set())) for _ in range(40)}
check("昼＝未使用のひとことがあれば、ひとことだけが選ばれる", got == {(HITO,), (H2,)})
got = {tuple(post_saas.pick_post(ME, "noon", {HITO})) for _ in range(40)}
check("昼＝使ったひとことは選ばれない", got == {(H2,)})
got = {tuple(post_saas.pick_post(ME, "noon", {HITO, H2})) for _ in range(40)}
check("昼＝ひとことを使い切ったら、今までの投稿（ツリー）が出る", got == {tuple(T1), tuple(T2), tuple(T3)})
check("昼＝ひとことを使い切っても、使った投稿の出し直しにならない", not post_saas._REUSED)
got = {tuple(post_saas.pick_post(ME, "morning", set())) for _ in range(20)}
check("朝＝ひとことは選ばれない", got == {tuple(M1)})
pool(ME, morning=[], noon=[T1, HITO], evening=[M1])
got = {tuple(post_saas.pick_post(ME, "morning", set())) for _ in range(40)}
check("朝が空で昼から借りる時＝ひとことは借りない", got == {tuple(T1)})
pool(ME, morning=[], noon=[HITO], evening=[M1])
got = {tuple(post_saas.pick_post(ME, "morning", set())) for _ in range(20)}
check("朝が空で昼がひとことだけ＝夜から借りる", got == {tuple(M1)})
pool(ME, morning=[M1], noon=[T1, HITO], evening=[M1])
got = post_saas.pick_post(ME, "noon", set())
check("ひとことを選んだ時＝その本文を覚える", got == [HITO] and post_saas._picked_as_hitokoto(ME, "noon", HITO))
got = post_saas.pick_post(ME, "noon", {HITO})
check("ツリーを選んだ時＝前に覚えた分を消す", got == T1 and not post_saas._picked_as_hitokoto(ME, "noon", HITO))
pool(ME, morning=[M1], noon=[[HITO]], evening=[M1])
got = post_saas.pick_post(ME, "noon", set())
check("在庫に配列で入っている短い本文（2部目が欠けたツリー）＝ひとことと覚えない",
      got == [HITO] and not post_saas._picked_as_hitokoto(ME, "noon", HITO))
pool(OTHER, morning=[M1], noon=[HITO], evening=[M1])
post_saas.pick_post(OTHER, "noon", set())
check("ほかのアカウントの文字列の投稿＝ひとことと覚えない", not post_saas._picked_as_hitokoto(OTHER, "noon", HITO))
# ほかのアカウントは、昼に文字列の投稿が混ざっていても選び方が変わらない
pool(OTHER, morning=[M1], noon=[T1, T2, HITO], evening=[M1])
got = {tuple(post_saas.pick_post(OTHER, "noon", set())) for _ in range(80)}
check("ベモーレの昼＝文字列もツリーも今までどおり全部が候補", got == {tuple(T1), tuple(T2), (HITO,)})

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
picked = [e for s in ("morning", "evening")
          for e in botlib.assign_events(ev, s, 4, seed="2026-12-19", slots=("morning", "evening"))]
check("朝・夜で同じ話が重ならず、7つ全部が使われる", len(picked) == len(set(picked)) == 7)
_, ev_prompt = generate_posts.build_saas_prompts(ME, rules, "evening", [TREE], 12)
n_m, n_e = morning.count("【遊び"), ev_prompt.count("【遊び")
check("12本作る時の遊びの話＝朝と夜で合わせて7本（素材の数まで）", n_m + n_e == 7 and min(n_m, n_e) >= 3)
import io, contextlib                                    # noqa: E402
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    _p0 = botlib.interact_prompt(12, "### 遊び・本音の素材\n説明\n", "morning", salon_name=ME)
check("遊びの素材が0件の時も、足りないことを記録に出す", "素材が足りず" in _buf.getvalue())
check("遊びの素材が0件の時＝遊びの回の指定は入れない", "遊び・本音の回" not in _p0)
_buf = io.StringIO()
with contextlib.redirect_stdout(_buf):
    botlib.interact_prompt(12, rules, "morning", salon_name=OTHER)
check("ベモーレ＝遊びの素材の記録は出ない", "素材が足りず" not in _buf.getvalue())

# 判断材料プールは、個人の昼では抽選しない（昼はひとことの枠）
pool(ME, morning=[M1], noon=[T1, HITO], evening=[M1])
post_saas.JUDGE_RATE = 1.0
post_saas._judge_candidates = lambda name, slot, used: ["判断材料の投稿です。これは判断材料の本文。"]
got = {tuple(post_saas.pick_post(ME, "noon", set())) for _ in range(20)}
check("個人の昼＝判断材料より先にひとことが出る", got == {(HITO,)})
got = {tuple(post_saas.pick_post(ME, "morning", set())) for _ in range(20)}
check("個人の朝＝判断材料の抽選は今までどおり", got == {("判断材料の投稿です。これは判断材料の本文。",)})
pool(OTHER, morning=[M1], noon=[T1], evening=[M1])
got = {tuple(post_saas.pick_post(OTHER, "noon", set())) for _ in range(20)}
check("ベモーレの昼＝判断材料の抽選は今までどおり", got == {("判断材料の投稿です。これは判断材料の本文。",)})
post_saas.JUDGE_RATE = 0

old3 = [e for s in ("morning", "noon", "evening") for e in botlib.assign_events(ev, s, 9, seed="x")]
check("枠を渡さない時の割り振りは今までどおり（朝・昼・夜の3つに分ける）", sorted(old3) == sorted(ev))
check("10本に3本", botlib.play_quota(10) == 3 and botlib.play_quota(12) == 4)
check("交流の回の出来事は今までどおり読める", len(botlib.interact_events(rules)) >= 3)

# 保存を促す締め（個人だけやめた・2026-12-19）
check("個人の朝の依頼文＝保存を促す締めを書かない指示", "は書かない" in morning and "を入れる\n" not in morning.split("保存型投稿")[1][:120])
check("ベモーレの依頼文＝今までどおり", "末尾に「スクショ保存しておくと便利です」を入れる" in b_noon)
check("個人＝保存を促す締めの投稿は落ちる", botlib.save_cta_reason(ME, ["1部目", "まとめ。\nスクショ保存しておくと便利です。"]) is not None)
check("ベモーレ＝落とさない", botlib.save_cta_reason(OTHER, ["1部目", "スクショ保存しておくと便利です。"]) is None)

if fails:
    print(f"\n❌ {len(fails)}件 失敗")
    sys.exit(1)
print("\n✅ 全項目パス")
