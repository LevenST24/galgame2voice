"""One line of a reply: its text, acting and emotion, and a plain reply cut into such lines."""
import pytest

from galgame2voice.services.chat_pipelines.line_builder import (
    MAX_LINE_LENGTH,
    build_lines,
    split_chinese_sentences,
    split_overlong_text,
)
from galgame2voice.services.chat_pipelines.line_scanner import strip_speaker_label, validate_line
from galgame2voice.services.emotion_classifier import classify_emotion, extract_bracketed_emotion
from galgame2voice.utils.japanese_phonetics import extract_stage_directions_and_emotion
from galgame2voice.utils.prosody import calculate_adaptive_prosody


@pytest.mark.parametrize(("fields", "zh", "ja", "emotion"), [
    ({"zh": "你好", "ja": "やあ", "emotion": " Happy "}, "你好", "やあ", "happy"),
    ({"zh": "你到底去哪了？", "ja": "どこ？", "emotion": "生气"}, "你到底去哪了？", "どこ？", "angry"),
    # A leading emotion tag is hidden; the declared emotion wins over it.
    ({"zh": "【伤心】别走……", "ja": "【悲しい】行かないで……"}, "别走……", "行かないで……", "sad"),
    ({"zh": "【开心】好耶！", "ja": "やった！", "emotion": "tsundere"}, "好耶！", "やった！", "tsundere"),
    ({"zh": "【芳乃】早。", "ja": "【心の声：嬉しい】ふん。", "emotion": "dancing"}, "【芳乃】早。", "【心の声：嬉しい】ふん。", None),
    # Actions in asterisks show as brackets, Markdown marks disappear, sums stay.
    ({"zh": "*脸红*我*真的*生气了", "ja": "*照れ*もう", "emotion": "shy"}, "（脸红）我真的生气了", "（照れ）もう", "shy"),
    ({"zh": "我等了3**个小时**，**真的**好累！", "ja": "**本当**に", "emotion": "sad"}, "我等了3个小时，真的好累！", "本当に", "sad"),
    ({"zh": "2*3*4 = 24，2**3**4？", "ja": "2*3*4は24", "emotion": "cool"}, "2*3*4 = 24，2**3**4？", "2*3*4は24", "cool"),
    ({"zh": "【害羞】别看我", "ja": "見ないで"}, "别看我", "見ないで", "shy"),
    ({"zh": "「【傲娇】哼」", "ja": "[ツンデレ]「ふん」"}, "「哼」", "「ふん」", "tsundere"),
    # One language missing or of the wrong type leaves the other.
    ({"zh": 123, "ja": "うん", "emotion": "cool"}, "", "うん", "cool"),
])
def test_line_text_and_emotion(fields, zh, ja, emotion):
    line, _ = validate_line(fields)
    assert (line.zh, line.ja, line.emotion) == (zh, ja, emotion)


@pytest.mark.parametrize("junk", ["text", None, {}, {"zh": " ", "ja": ""}, {"zh": 1, "ja": []}])
def test_an_entry_without_text_is_not_a_line(junk):
    line, issues = validate_line(junk)
    assert line is None and len(issues) >= 1


def test_a_very_long_line_is_capped():
    line, _ = validate_line({"zh": "哈" * 2200, "ja": "あ" * 2200, "emotion": "happy"})
    assert (len(line.zh), len(line.ja)) == (2000, 2000)


@pytest.mark.parametrize(("extra", "act"), [
    ({"act": {"face": "smile_1", "motion": "Head_Shake", "move": "close-up", "fx": ["heart"], "blush": "true"}},
     {"face": "smile_1", "motion": "head-shake", "move": "closeup", "fx": "heart", "blush": True}),
    ({"act": {"pose": "bad/pose", "scene": "room/night_1", "outfit": "casual", "x": 1}}, {"scene": "room/night_1"}),
    ({"act": {"scene": 5, "blush": 1}}, {}),
    ({"act": {"scene": " 水族馆 "}}, {"scene": "水族馆"}),
    ({"act": {"scene": "../<b>"}}, {}),
    ({"act": {"face": "bad/face", "pose": "sit", "motion": "dance", "blush": "maybe", "fx": 9}}, {"pose": "sit"}),
    ({"act": {"motion": ["nod"], "fx": [], "blush": False}}, {"motion": "nod", "fx": None, "blush": False}),
    ({"act": None}, {}),
    ({"act": "bad"}, {}),
    # Acting written beside "act" counts, unless "act" is there too.
    ({"face": "微笑", "pose": "a", "motion": "Nod", "scene": "公园"}, {"face": "微笑", "pose": "a", "motion": "nod"}),
    ({"act": {"face": "生气"}, "face": "微笑"}, {"face": "生气"}),
])
def test_only_acting_the_stage_can_play_is_kept(extra, act):
    line, _ = validate_line({"zh": "嗯", "ja": "うん", "emotion": "happy", **extra})
    assert line.act == act


@pytest.mark.parametrize(("zh", "ja", "name", "expected"), [
    ("丛雨：你好", "ムラサメ：こんにちは", "丛雨", ("你好", "こんにちは")),
    ("【芳乃】 : 早上好", "芳乃：おはよう", "芳乃", ("早上好", "おはよう")),
    ("丛雨：现在是 12:30", "12:30です", "丛雨", ("现在是 12:30", "12:30です")),
    ("[丛雨]早", "【ムラサメ】おはよう", "丛雨", ("早", "おはよう")),
    ("芳乃：丛雨：早", "丛雨：おはよう", "芳乃", ("丛雨：早", "丛雨：おはよう")),
    ("芳乃：早", "よしの：   ", "芳乃", ("早", "よしの：   ")),
    ("早上好", "ムラサメ：おはよう", "芳乃", ("早上好", "ムラサメ：おはよう")),
    ("芳乃：早", "よしの：おは", None, ("芳乃：早", "よしの：おは")),
])
def test_only_the_speakers_own_name_label_is_removed(zh, ja, name, expected):
    assert strip_speaker_label(zh, ja, name) == expected


@pytest.mark.parametrize(("zh", "ja", "emotion"), [
    # Tags and stage directions, in either language.
    ("（脸红）那、那个……我才没有想你呢！", "", "shy"),
    ("（不开心）你走吧。", "", "sad"),
    ("*sighs* 真是拿你没办法", "", "sad"),
    ("(very happy) Yes!", "", "happy"),
    ("", "[tsundere] べ、別に！", "tsundere"),
    # Words that carry a feeling.
    ("哼哼~今天也很开心。", "", "happy"),
    ("真讨厌！", "", "shy"),
    ("", "ふんだ！", "cool"),
    ("", "よし、やったね！", "happy"),
    ("", "寂しいよ。", "sad"),
    ("无所谓。", "", "cool"),
    ("笨蛋！", "", "shy"),
    ("（开心，不生气）嗯", "", "happy"),
    ("", "怒るよ！", "angry"),
    ("", "大好き！", "happy"),
    ("", "勘違いしないでよね！", "tsundere"),
    # The same words negated, forbidden or used in another sense do not.
    ("我不开心。", "", "sad"),
    ("（一点也不害羞）怎样？", "", "gentle"),
    ("(not happy) Fine.", "", "gentle"),
    ("讨厌下雨天。", "", "gentle"),
    ("别难过，有我在。", "", "gentle"),
    ("", "泣くなよ。", "gentle"),
    ("", "もうやったよ。", "gentle"),
    ("", "ふんふん♪", "gentle"),
    ("我最讨厌虫子了。", "", "gentle"),
    ("不太好。", "", "gentle"),
    ("(unhappy) Hm.", "", "gentle"),
    ("", "怒られた。勘違いしてた。", "gentle"),
    ("", "宿題やった？", "gentle"),
    ("", "嬉しくない。", "gentle"),
    ("", "あなたが何よりも大切なの。", "gentle"),
])
def test_emotion_read_from_the_text(zh, ja, emotion):
    assert classify_emotion(zh, ja) == emotion
    # A feeling the model named wins; one that does not exist is ignored.
    assert (classify_emotion(zh, ja, " 害羞 "), classify_emotion(zh, ja, "dancing")) == ("shy", emotion)


@pytest.mark.parametrize(("text", "emotion", "clean"), [
    ("【情绪：害羞】那个……", "shy", "那个……"),
    ("才不是因为喜欢你呢！【傲娇】", "tsundere", "才不是因为喜欢你呢！"),
    ("「【傲娇】才不是呢！」", "tsundere", "「才不是呢！」"),
    ("（有点担心）你没事吧？", "sad", "你没事吧？"),
    ("嗯 （叹气） 好吧", "sad", "嗯 好吧"),
    ("*脸红* 你好", "shy", "你好"),
    ("【恥ずかしい】見ないで……", "shy", "見ないで……"),
    ("【不生气】好吧。", None, "【不生气】好吧。"),
    ("(uncaring) 随你便。", None, "(uncaring) 随你便。"),
    ("普通の一日ですね。", None, "普通の一日ですね。"),
])
def test_an_emotion_tag_is_taken_out_of_the_text(text, emotion, clean):
    assert extract_bracketed_emotion(text) == (emotion, clean)


@pytest.mark.parametrize(("text", "clean", "emotion"), [
    ("*giggles* 面白い人ね", "面白い人ね", "happy"),
    ("（害羞地低下头）其实……我喜欢你。", "其实……我喜欢你。", "shy"),
    ("(not angry) Fine.", "not angry Fine.", None),
    ("(giggles softly) うん", "うん", "happy"),
    ("＊ため息＊ もう……", "もう……", "sad"),
])
def test_a_stage_direction_sets_the_voice_emotion(text, clean, emotion):
    assert extract_stage_directions_and_emotion(text) == (clean, emotion)


@pytest.mark.parametrize(("zh", "ja", "expected"), [
    ("*脸红*笨蛋！我*真的*生气了。", "*照れ*ばか！*本当*に怒ってるんだから。",
     [("（脸红）笨蛋！", "（照れ）ばか！", "shy"), ("我真的生气了。", "本当に怒ってるんだから。", "angry")]),
    ('她小声说"别走。""求你了。"', "彼女は小声で言った「行かないで。」「お願い。」",
     [('她小声说"别走。"', "彼女は小声で言った「行かないで。」", "shy"), ('"求你了。"', "「お願い。」", "shy")]),
    ("第一句。第二句。", "", [("第一句。", "", "shy"), ("第二句。", "", "shy")]),
    ("", "おはよう。元気？", [("", "おはよう。", "shy"), ("", "元気？", "shy")]),
    ('他笑着说\n"我们走吧"', "彼は笑って言った\n「行こう」", [("他笑着说", "彼は笑って言った", "happy"), ('"我们走吧"', "「行こう」", "shy")]),
    ("诶？！", "！？", [("诶？！", "！？", "shy")]),
    # More sentences on one side: the rest stays with the last line.
    ("你好。", "やあ。元気？どう？", [("你好。", "やあ。元気？どう？", "shy")]),
    # An overlong sentence is cut without shifting the translation of the next one.
    ("哈" * MAX_LINE_LENGTH + "嗯。早安。", "あ" * MAX_LINE_LENGTH + "ん。おはよう。",
     [("哈" * MAX_LINE_LENGTH, "あ" * MAX_LINE_LENGTH, "shy"), ("嗯。", "ん。", "shy"), ("早安。", "おはよう。", "shy")]),
    (f"「早安。{'哈' * 6000}，{'嘿' * 5000}。", "おはよう。",
     [("「早安。", "おはよう。", "shy"), (f"{'哈' * 6000}，", "", "shy"), (f"{'嘿' * 5000}。", "", "shy")]),
])
def test_a_plain_reply_becomes_lines_with_matching_text_and_voice(zh, ja, expected):
    lines = build_lines(zh, ja, "shy", with_audio=True)
    assert [(line["zh"], line["ja"], line["emotion"]) for line in lines] == expected
    assert [line["index"] for line in lines] == list(range(len(expected)))
    assert "audio" not in build_lines("嗯。", "うん。")[0]
    assert all(line["act"] == {} and line["audio"] == {"status": "skipped", "chunks": []} for line in lines)


def test_sentences_keep_their_closing_quotes_and_dashes():
    text = "开头……——继续。\n「一！\n二？」结束！\n第二句？！）尾巴"
    assert split_chinese_sentences(text) == ["开头……——继续。", "「一！\n二？」结束！", "第二句？！）", "尾巴"]


@pytest.mark.parametrize(("text", "limit", "parts"), [
    ("第一句。”第二句很长很长", 6, ["第一句。”", "第二句很长很", "长"]),
    ("第一句。第二句，第三句", 6, ["第一句。", "第二句，", "第三句"]),
    ("甲，乙丙", 3, ["甲，", "乙丙"]),
    ("", 3, []),
])
def test_an_overlong_text_is_cut_at_the_best_mark(text, limit, parts):
    assert split_overlong_text(text, max_length=limit) == parts


PINNED = {"speed_factor": 1.05, "temp": 0.77, "top_k": 25, "top_p": 0.88, "fragment_interval": 0.45}


@pytest.mark.parametrize(("text", "emotion", "base", "voice"), [
    # speed, temperature, top_k, top_p, pause
    ("君がやったの", "gentle", {}, (0.98, 0.78, 15, 0.85, 0.32)),
    ("君がやったの", "nonsense", {}, (0.98, 0.78, 15, 0.85, 0.32)),
    ("あの……本は……どこですか〜……", "shy", {}, (0.84, 0.69, 10, 0.74, 0.44)),
    *((text, "shy", {}, (0.84, 0.69, 10, 0.74, 0.44)) for text in (
        "あの…本はどこですか", "あの‥本はどこですか", "あの・・・本はどこですか", "那个。。。书在哪里")),
    ("これはとても長い文章のテストであり、音声合成の速度がわずかに上がることを確認するためのものです。", "gentle", {},
     (1.01, 0.78, 15, 0.85, 0.32)),
    ("あ、あの、べ、別にそんなことないから", "gentle", {}, (1.01, 0.82, 15, 0.85, 0.32)),
    ("本当ですか！？…あ、あの！", "angry", PINNED, (1.05, 0.77, 25, 0.88, 0.45)),
    ("本当に行くのですか？", "gentle", {}, (0.98, 0.8, 17, 0.85, 0.32)),
    ("わーい！本当に？", "happy", {}, (1.17, 1.01, 25, 0.95, 0.18)),
    ("あ、雨だよね、すごい", "gentle", {}, (1.01, 0.82, 15, 0.85, 0.32)),
    ("うん", "shy", {}, (0.88, 0.72, 10, 0.78, 0.38)),
    ("ふう……", "sad", {}, (0.78, 0.62, 8, 0.66, 0.48)),
    ("別にいいけど", "tsundere", {}, (1.15, 0.92, 14, 0.88, 0.2)),
    ("どうでもいいわ", "cool", {}, (0.94, 0.68, 10, 0.72, 0.28)),
    ("いいかげんにしなさいよ、何度言ったら分かるの、もう本当に怒ったんだからね、今日は絶対に許さないんだから", "angry", {},
     (1.22, 0.9, 12, 0.85, 0.16)),
    ("うん", "gentle", {"speed": 99, "temperature": "x", "top_k": 0, "top_p": float("nan")}, (1.5, 0.78, 1, 0.85, 0.32)),
])
def test_voice_pace_follows_emotion_and_text_within_limits(text, emotion, base, voice):
    options = calculate_adaptive_prosody(text, emotion=emotion, base_params=base)
    assert tuple(options[key] for key in ("speed", "temperature", "top_k", "top_p", "fragment_interval")) == voice
