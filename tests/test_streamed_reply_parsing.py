"""What the model writes -> what the player sees and hears, wherever the stream happens to be cut."""
import json

import pytest

from galgame2voice.services.chat_pipelines.line_scanner import LineScanner
from galgame2voice.services.chat_pipelines.text_pipeline import TextSegmentationPipeline
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts
from galgame2voice.utils.text_splitter import split_japanese_sentences

HELLO = '{"zh": "你好。", "ja": "こんにちは。"}'
BYE = '{"zh": "再见。", "ja": "またね。"}'
ARRAY = "[" + HELLO + ", " + BYE + "]"
REPLY = '{"lines": ' + ARRAY + "}"
TTS = '{"tts": {"speed": 1.0, "emotion": "happy"}}'
HELLO_LINE, BYE_LINE = ("你好。", "こんにちは。"), ("再见。", "またね。")
BOTH = [HELLO_LINE, BYE_LINE]
BOTH_HAPPY = [(*line, "happy", {}) for line in BOTH]
SMILE = {"face": "smile"}


def _read(raw, step=None, name=None):
    """Streams ``raw`` in pieces of ``step`` characters; returns (shown, zh, ja, voiced, parser)."""
    pipe = TextSegmentationPipeline(StreamingBilingualParser(speaker_name=name))
    shown, voiced = "", []
    for i in range(0, len(raw), step or len(raw)):
        delta, sentences, _ = pipe.feed_token(raw[i:i + (step or len(raw))])
        shown += delta
        voiced += sentences
    zh, ja, rest, tail, _ = pipe.finalize()
    return shown + rest, zh, ja, voiced + tail, pipe.parser


def _lines(parser):
    return [(line["zh"], line["ja"], line["emotion"], line["act"]) for line in parser.normalized_lines()]


def _full(line):
    return (*line, *("gentle", {})[len(line) - 2:])


@pytest.mark.parametrize(("raw", "expected"), [
    # Wrappers around the reply: fences, chatter, stray braces and tags.
    ("好的，这是回复：\n```json\n" + REPLY + "\n```\n希望对您有帮助！", BOTH),
    ("```json" + ARRAY + "```", BOTH),
    ("```json note\n" + REPLY, BOTH),
    ("``" + REPLY, BOTH),
    ("<x" + REPLY, BOTH),
    ("<t" + REPLY, BOTH),
    (ARRAY[:-1] + ', "x"]', BOTH),
    ("{oops} " + REPLY, BOTH),
    ("{" + REPLY, BOTH),
    (REPLY + " <br> <notthink", BOTH),
    # Reasoning before, after, between and inside the lines.
    ('<think>Let me format {"lines": [{"zh": "草稿", "ja": "下書き"}]}</think>\n' + REPLY, BOTH),
    ('<think a="{1}">外层 <thought id="t1" /> <thought>内层</thought> <b>结束</b></think>\n' + REPLY, BOTH),
    ("```<think>草稿</think>" + REPLY, BOTH),
    ('<thought id="empty"/>' + REPLY, BOTH),
    ("{<think>草稿</think>" + REPLY, BOTH),
    ('用户夸我可爱，选动作 {"face": "害羞", "blush": true}，害羞地回一句。\n</think>\n' + REPLY, BOTH),
    (REPLY + "\n<think>补充一点思考</think>", BOTH),
    ('{"lines": [' + HELLO + ", <think>思考第二句</think> " + BYE + "]}", BOTH),
    ('{"lines": [' + HELLO + ", <think/> " + BYE + "]}", BOTH),
    ('{"lines": [{"zh": "你好。", <think>思考翻译</think> "ja": "こんにちは。"}, ' + BYE + "]}", BOTH),
    # Other shapes than {"lines": [...]}.
    (HELLO + "\n" + BYE, BOTH),
    (TTS + "\n" + HELLO + "\n" + BYE, BOTH_HAPPY),
    (TTS + ",\n" + ARRAY, BOTH_HAPPY),
    ('{"meta": {"tags": ["a", ["b"]], "n": {"m": {}}, "ok": true}, '
     '"tts": {"speed": 1.0, "extra": {"pitch": 0.2}}, "lines": ' + ARRAY + ', "tail": "x"}', BOTH),
    ('{"thought": "她问\\"走吗}\\"]，先想{一下}", "note": ["a]", {"b": "}"}], "lines": ' + ARRAY + "}", BOTH),
    ('{"tts": "gentle", "lines": ' + ARRAY + "}", BOTH),
    ('{"tts": {not_valid}, "lines": ' + ARRAY + "}", BOTH),
    ('{"li\\u006ees": ' + ARRAY + ', "bad\\q": 1}', BOTH),
    ('{"lines": [[1, [2, {"k": "v"}]], 123, "str \\"q\\" \\\\", ' + HELLO + ", " + BYE + ", [9, 8]]}", BOTH),
    ('{"lines": [{"zh": " ", "ja": ""}, ' + HELLO + ", " + BYE + "]}", BOTH),
    ('{"lines": [{"chinese": "你好。", "japanese": "こんにちは。", "extra": [1, {"zh": "nested"}]}]}', [HELLO_LINE]),
    ('{"lines": {"zh": "bad"}, "tts": {"speed": 1.0}}', []),
    ("前言\n```json\n" + '{"tts": {"speed": 1.05, "temp": 0.95, "emotion": "gentle"}, "lines": []}' + "\n```尾声", []),
    # A line without its own emotion takes the one its text shows.
    ('{"lines": [{"zh": "我不管了！", "ja": "＊ため息＊もう知らない！"}]}', [("我不管了！", "＊ため息＊もう知らない！", "sad", {})]),
    # JSON the model got slightly wrong.
    ('{"lines":[\n' + HELLO + ", // 打招呼\n" + BYE + " // 挥手\n]}", BOTH),
    ('{"lines": [' + HELLO + "， " + BYE + "]}", BOTH),
    ('{"lines": [{"zh": "嗯，\n好。", "ja": "うん。"}]}', [("嗯，\n好。", "うん。")]),
    ('{"lines": [{"zh": "屏幕是6\\"的。", "ja": "6インチだよ。"}, ' + BYE + "]}", [('屏幕是6"的。', "6インチだよ。"), BYE_LINE]),
    ('{"lines": [{"zh": "他说"好"。", "ja": "うん。", "emotion": "shy", "act": {"motion": ["nod"]}}, ' + BYE + "]}",
     [('他说"好"。', "うん。", "shy", {"motion": "nod"}), BYE_LINE]),
    ('{"tts":{"speed":1.0,},"lines":[{"zh":"嗯，好。","ja":"うん、\nいいよ。","emotion":"happy","act":{"face":"smile",},}]}',
     [("嗯，好。", "うん、\nいいよ。", "happy", SMILE)]),
    (HELLO + '\n{"zh": "他说"早上好"就走了。"，"ja": "彼は"おはよう"と言った。"}\n' + BYE,
     [HELLO_LINE, ('他说"早上好"就走了。', '彼は"おはよう"と言った。'), BYE_LINE]),
    ('{"zh": "他说\\"嗯\\"又说"好"。", "ja": "うん。"}', [('他说"嗯"又说"好"。', "うん。")]),
    ('{"lines": [{"zh": “要不要放松一下？", "ja": "気分転換しませんか？", "act": {"face": "smile"}}, '
     '{"zh": “他说“好”就走了。”， "ja": “「うん」って。”, "act": {"face": "smile"}}]}',
     [("要不要放松一下？", "気分転換しませんか？", "gentle", SMILE), ("他说“好”就走了。", "「うん」って。", "gentle", SMILE)]),
    ('{"zh": "嗯。", "ja": "うん。", oops}\n' + BYE, [BYE_LINE]),
    (HELLO + '\n{"zh": "早。", "ja": "彼は"おはよう"と言った。"}\n' + BYE, [HELLO_LINE, ("早。", '彼は"おはよう"と言った。'), BYE_LINE]),
    ('{"lines":[{"zh":"他说"早上好"就走了。","ja" "「おはよう」"}]}', []),
    # A line that is never closed must not swallow the lines after it.
    ('{\n  "lines": [\n' + HELLO + ',\n{"zh": "嗯。", "ja": "うん。", "emotion": "shy", "act": {"face": "smile"},\n'
     + BYE + ",\n]\n}\n希望对您有帮助！",
     [HELLO_LINE, ("嗯。", "うん。", "shy", SMILE), BYE_LINE]),
    ('{"lines": [' + HELLO + ', {"zh": "嗯。", "ja": "うん。", "emotion": "shy", "act": {"face": "smile"}]}',
     [HELLO_LINE, ("嗯。", "うん。", "shy", SMILE)]),
    ('[{"zh": "他说“明天见"就走了。", "ja": "彼は帰った。"},\n' + BYE + "]", [("他说“明天见\"就走了。", "彼は帰った。"), BYE_LINE]),
    ('{"lines": [' + HELLO + ', {"zh": broken, ' + BYE + '], "tts": {"speed": 1.1}}', BOTH),
    # Stage instructions written as a line are not dialogue.
    ('{"lines": [' + HELLO + ', {"zh": "scene: builtin_shiori/seaside_sunset"}, '
     '{"zh": "motion：点头", "ja": "motion: nod"}, ' + BYE + "]}", BOTH),
])
def test_every_line_of_a_reply_is_kept_and_nothing_else_is_shown(raw, expected):
    for step in (None, 1, 5):
        shown, zh, ja, voiced, parser = _read(raw, step)
        assert _lines(parser) == [_full(line) for line in expected], step
        assert shown == zh == "".join(line[0] for line in expected), step
        assert ja == "".join(line[1] for line in expected)
        assert voiced == [], "lines are voiced one by one, not through the sentence splitter"
        assert parser.lines_truncated is False


@pytest.mark.parametrize("raw", [
    '{"lines":[{"zh":"草稿","ja":"下書き","emotion":"sad"}]}</think>' + REPLY,
    '{"lines": [{"zh": "草稿", "ja": "下書き"} </think>\n' + REPLY,
])
def test_a_draft_closed_by_a_lone_think_tag_is_replaced_by_the_real_reply(raw):
    for step in (1, 5):
        *_, parser = _read(raw, step)
        assert _lines(parser) == [_full(line) for line in BOTH]
        assert parser.line_scanner.orphan_resets == parser.reply_generation == 1


def test_a_reply_cut_at_any_character_keeps_the_finished_lines():
    first = ('{"index": 900, "zh": "你好，\\"小猫\\"。\\\\路径\\n下一句😀 [1]}", "ja": "猫です。次です。😀", "emotion": "shy", '
             '"act": {"face": "smile", "motion": "nod", "blush": false}}')
    raw = '{"lines":[' + first + "," + BYE + "]}"
    lines = [('你好，"小猫"。\\路径\n下一句😀 [1]}', "猫です。次です。😀", "shy",
              {"face": "smile", "motion": "nod", "blush": False}), _full(BYE_LINE)]
    ends = [len('{"lines":[' + first), len(raw) - 2]
    for end in range(len('{"lines"'), len(raw) + 1):
        shown, zh, ja, voiced, parser = _read(raw[:end], 1)
        expected = lines[:sum(end >= boundary for boundary in ends)]
        assert _lines(parser) == expected
        assert (shown, ja, voiced) == (zh, "".join(line[1] for line in expected), [])
        assert parser.lines_truncated == (end < len(raw))
        # The same reply split in two anywhere gives the same result.
        parser = StreamingBilingualParser()
        assert parser.feed_chunk(raw[:end])[0] + parser.feed_chunk(raw[end:])[0] == lines[0][0] + BYE_LINE[0]


def test_a_line_is_handed_over_as_soon_as_it_is_written():
    scanner = LineScanner()
    assert [line.zh for line in scanner.feed('{"lines": [' + HELLO)] == ["你好。"]
    assert [line.zh for line in scanner.feed(", " + BYE + "]}")] == ["再见。"]
    result = scanner.finish()
    assert ([line.ordinal for line in result.lines], result.truncated) == ([0, 1], False)


@pytest.mark.parametrize(("element", "zh"), [
    ('{"zh": "屏幕是6\\"的{,}。", "ja": "うん。",}', '屏幕是6"的{,}。'),
    ('{"zh": "他说"好"。", "ja": "うん。", "act": {"motion": ["nod"]}}', '他说"好"。'),
])
def test_quotes_inside_a_line_do_not_hold_it_back(element, zh):
    assert [line.zh for line in LineScanner().feed('{"lines": [' + element)] == [zh]


def test_the_characters_own_name_label_is_not_shown_or_voiced():
    raw = ('{"lines": [{"zh": "芳乃：他说“早"安", "ja": "よしの：おはよう", "emotion": "happy"}, {"zh": broken, '
           '{"zh": "芳乃：再见。", "ja": "よしの：またね。"}, {"zh": "丛雨：你好", "ja": "ムラサメ：こんにちは"}]}')
    *_, parser = _read(raw, 3, "芳乃")
    assert [line[:2] for line in _lines(parser)] == [('他说“早"安', "おはよう"), BYE_LINE, ("丛雨：你好", "ムラサメ：こんにちは")]


LEGACY = '{"tts": {"speed": 1.1, "temp": 0.9, "emotion": "happy"}, "chinese": "你好。", "japanese": "今日は、元気？"}'
MORNING = ("早上好呀，今天也要加油哦！", "おはよう、今日も頑張ろうね！", "gentle")
SCOLD = ("笨蛋，别突然凑过来啦！真是拿你没办法呢！", "バカ、急に近づかないでよ！", "tsundere")


@pytest.mark.parametrize(("raw", "zh", "ja", "emotion"), [
    # The two languages told apart by labels, brackets or the old JSON format.
    ("中文：早上好呀，今天也要加油哦！\n日文（Japanese）：おはよう、今日も頑張ろうね！", *MORNING),
    ("日语：おはよう、今日も頑張ろうね！\n中文翻译：早上好呀，今天也要加油哦！", *MORNING),
    ("<think>ok</think>\n早上好呀，今天也要加油哦！\n- 日文：おはよう、今日も頑張ろうね！", *MORNING),
    ("<think>ok</think>\n1. **中文：** 早上好呀，今天也要加油哦！\n2. **日文：** おはよう、今日も頑張ろうね！", *MORNING),
    ("【中文】：早上好呀，今天也要加油哦！\n【日文】：おはよう、今日も頑張ろうね！", *MORNING),
    ("（中文）早上好呀，今天也要加油哦！\n（日文）おはよう、今日も頑張ろうね！", *MORNING),
    ("中文：诶？你来啦。\n日文：え？来たの。\n情绪：害羞", "诶？你来啦。", "え？来たの。", "shy"),
    ("中文：早上好！\n日文：おはよう！\n中文：今天去哪？\n日文：どこ行く？", "早上好！\n今天去哪？", "おはよう！\nどこ行く？", "gentle"),
    ("<think>先想一下怎么回答【テスト】</think>" + SCOLD[0] + "【" + SCOLD[1] + "】", *SCOLD),
    (LEGACY, "你好。", "今日は、元気？", "happy"),
    ("好的～\n```json\n" + LEGACY + "\n```", "你好。", "今日は、元気？", "happy"),
    ('</think>{"chinese": "房租一千日元。", "japanese": "家賃は1,000円です。", "emotion": "cool"}',
     "房租一千日元。", "家賃は1,000円です。", "cool"),
    ('{"chinese": "她说：\\"好！\\"\\n嗯。", "japanese": "「はい！」\\nうん。"}', '她说："好！"\n嗯。', "「はい！」\nうん。", "gentle"),
    ('{"chinese": null, "japanese": "うん。"}', "", "うん。", "gentle"),
    ('{"chinese": "\\u65e9\\u5b89。", "japanese": "おは\\u3088う。"}', "早安。", "おはよう。", "gentle"),
    (LEGACY + "\n{笑}", "你好。", "今日は、元気？", "happy"),
    ("中文：\n日文：こんにちは！", "こんにちは！", "こんにちは！", "gentle"),
    # Plain text is shown and voiced whole.
    ("温度 < 30℃", "温度 < 30℃", "温度 < 30℃", "gentle"),
    ('写成 {"host": "a", "port": 80}，保存即可。',) + ('写成 {"host": "a", "port": 80}，保存即可。',) * 2 + ("gentle",),
    ("第一段思考</think>第二段思考，再斟酌一下怎么温柔安慰用户吧</think>有我在呢。", "有我在呢。", "有我在呢。", "gentle"),
    ("外层思考 <think>内层草稿</think> 继续外层思考，已经超过十五个字了吧</think>有我在呢。", "有我在呢。", "有我在呢。", "gentle"),
    ("[思考] 用户想听安慰的话，温柔一点回答吧。</think>有我在呢。", "有我在呢。", "有我在呢。", "gentle"),
    ("<think>先想想</thought>还在想</think>有我在呢。", "有我在呢。", "有我在呢。", "gentle"),
    ("温度 <",) * 3 + ("gentle",),
    ("<think>ok</think>今天学了两门课：\n1. 中文写作\n2. 日语听力",) + ("今天学了两门课：\n1. 中文写作\n2. 日语听力",) * 2 + ("gentle",),
    # A feeling written as a tag or stage direction sets the emotion and is not read out.
    ("[happy] 今天真开心！", "今天真开心！", "今天真开心！", "happy"),
    ("【微笑】你好呀，要不要一起喝杯茶？", "你好呀，要不要一起喝杯茶？", "你好呀，要不要一起喝杯茶？", "gentle"),
    ("**中文**：**太好了！**\n**日文**：**やった！**", "太好了！", "やった！", "happy"),
    ("【ため息】今天也辛苦了。", "今天也辛苦了。", "今天也辛苦了。", "sad"),
    ("【きょとん】你怎么来啦？", "你怎么来啦？", "你怎么来啦？", "gentle"),
    ("中文：（难过）谢谢你……可是我好寂寞。\n日文：ありがとう……でも、寂しいよ。",
     "（难过）谢谢你……可是我好寂寞。", "ありがとう……でも、寂しいよ。", "sad"),
    ('{"chinese": "【不生气】好吧。", "japanese": "いいよ。"}', "【不生气】好吧。", "いいよ。", "gentle"),
])
def test_a_reply_that_is_not_lines_is_split_into_shown_text_and_voice(raw, zh, ja, emotion):
    for step in (None, 1, 5):
        shown, got_zh, got_ja, voiced, parser = _read(raw, step)
        assert (shown, got_zh, got_ja, parser.get_emotion()) == (zh, zh, ja, emotion), step
        assert "".join("".join(voiced).split()) == "".join(ja.split()), "every sentence is voiced exactly once"
        assert parser.lines_truncated is False


def test_a_draft_in_the_old_format_is_replaced_too():
    for step in (1, 5):
        *_, voiced, parser = _read('{"chinese": "草稿。", "japanese": "下書き。", "emotion": "sad"}</think>' + LEGACY, step)
        assert (parser.chinese_extracted, parser.japanese_extracted, voiced[-1]) == ("你好。", *["今日は、元気？"] * 2)
        # The page and the voice drop what they had once the generation changes.
        assert (parser.reply_generation, parser.get_emotion()) == (1, "happy")


@pytest.mark.parametrize(("raw", "shown", "voiced"), [
    ("<think>ok</think>" + SCOLD[0], SCOLD[0], []),
    ("<think>ok</think>" + SCOLD[0] + "【おは", SCOLD[0], []),
    ("<think>ok</think>" + SCOLD[0] + "\n日文：おはよう。はい", SCOLD[0], ["おはよう。"]),
    ("<think>ok</think>" + SCOLD[0] + '\n{"chinese": "早安。", "japanese": "おはよう。"}', SCOLD[0] + "\n早安。", ["おはよう。"]),
    ("中文：早上好呀！\n日", "早上好呀！", []),
    ("中文：早上好呀！\n**日文", "早上好呀！", []),
    ("中文：早上好呀！\n日文：おはよう！今日も", "早上好呀！", ["おはよう！"]),
    ("中文：早上好呀！*笑", "早上好呀！", []),
    ("中文：很**开", "很", []),
    ('{"chinese": "早上好呀，今天', "早上好呀，今天", []),
])
def test_text_and_voice_follow_along_while_the_model_still_writes(raw, shown, voiced):
    for step in (1, 4):
        parser = StreamingBilingualParser()
        pieces = [parser.feed_chunk(raw[i:i + step]) for i in range(0, len(raw), step)]
        assert "".join(delta for delta, _ in pieces) == shown
        assert [sentence for _, sentences in pieces for sentence in sentences] == voiced


@pytest.mark.parametrize(("raw", "zh", "said", "emotion"), [
    ("中文：我*真的*很开心！\n日文：*照れ*もう、ばか！*本当*に嬉しい！", "我真的很开心！", "もう、ばか！本当に嬉しい！", "shy"),
    ("**中文**：*轻轻一笑* 早上好呀！\n**日文**：*ふふっ* おはよう！", "（轻轻一笑） 早上好呀！", "おはよう！", "happy"),
    ("中文：嗯\n日文：*nods, smiling* うん", "嗯", "うん", "gentle"),
])
def test_actions_in_a_plain_reply_are_shown_but_not_said(raw, zh, said, emotion):
    for step in (None, 1, 5):
        shown, _, ja, voiced, parser = _read(raw, step)
        assert (shown, parser.get_emotion()) == (zh, emotion)
        assert normalize_japanese_for_tts(ja).strip() == normalize_japanese_for_tts("".join(voiced)).strip() == said


@pytest.mark.parametrize("sentences", [
    # The first piece may end at a natural pause, so the voice starts sooner; later ones are whole sentences.
    ["こんにちは、", "今日も頑張ろうね！", "一緒に行こう、ね？"],
    ["えっと……、", "もう行くね。"],
    ["今月は1,000円だけ、", "お願い。"],
    ["（大きなため息、ふう）もう、", "知らない！"],
    ["*照れ*もう、", "ばか！", "*本当*に嬉しい！"],
    ["*大きなため息、ふう*もう、", "知らない！"],
    ["「それじゃあ、」", "先輩は笑った。"],
    ["お久しぶりですね、", "元気だった？"],
    # Too short, or a pause that would sound odd.
    ["あの、好きなの。", "ずっと前から、好き。"],
    ["そうですね、私もそう思いますよ。", "でも、少しだけ不安です。"],
    ["今日はいい天気だから、海に行こう。", "うん！"],
    # A quote stays with the verb after it, and its closing mark is never left alone.
    ["「行く」、と言った。", "「好き！」"],
    ["彼女は「こんにちは！」と言った。", "そして笑った。"],
    ["“待って！”って言ったのに、行っちゃった。", "もう！"],
    ['"待って！"って言ったのに。', "もう！"],
    ["「おはよう！", "元気？」"],
])
def test_speech_is_cut_into_natural_sentences(sentences):
    reply = json.dumps({"chinese": "嗯", "japanese": "".join(sentences)}, ensure_ascii=False)
    assert _read(reply, 1)[3] == sentences
    assert split_japanese_sentences("".join(sentences), is_first_chunk=True) == sentences


def test_speech_starts_with_the_first_finished_sentence():
    parser = StreamingBilingualParser()
    assert parser.feed_chunk('{"chinese": "你好', )[1] == []
    assert parser.feed_chunk('", "japanese": "まだ途中')[1] == []
    assert parser.feed_chunk("。「こんにちは！」")[1] == ["まだ途中。"]
    assert parser.feed_chunk("「元")[1] == ["「こんにちは！」"]
    assert parser.feed_chunk("気？」はい")[1] == ["「元気？」"]
    assert parser.finalize()[1:] == ("まだ途中。「こんにちは！」「元気？」はい", ["はい"])


@pytest.mark.parametrize(("raw", "sentence", "language"), [
    ("今天天气真好！", "今天天气真好！", "zh"),
    ('{"chinese": "天气真好！", "japanese": "天气真好，我们走吧！"}', "天气真好，我们走吧！", "zh"),
    ('{"chinese": "天气真好！", "japanese": "いい天気だね！"}', "いい天気だね！", None),
    ('{"chinese": "天气真好！", "japanese": "最高！"}', "最高！", None),
    ('{"chinese": "没事吧？", "japanese": "大丈夫？😊"}', "大丈夫？😊", None),
])
def test_chinese_text_is_voiced_as_chinese(raw, sentence, language):
    assert _read(raw, 3)[4].voice_text_lang(sentence) == language


def test_a_short_greeting_is_voiced_at_once():
    parser = StreamingBilingualParser()
    assert parser.feed_chunk('{"tts": {"speed": 1.1, "emotion": "shy"}, "chinese": "早')[0] == "早"
    # The declared emotion is known before the first sentence, so the voice uses it.
    assert parser.get_emotion() == parser.get_dynamic_tts_options({})["emotion"] == "shy"
    assert parser.feed_chunk('", "japanese": "おはよう、')[1] == ["おはよう、"]
    assert parser.feed_chunk('先輩！"}')[1] == ["先輩！"]


@pytest.mark.parametrize(("raw", "speed", "temperature", "emotion"), [
    ('{"tts": {"speed": 1.2, "temp": 0.7, "emotion": "sad"}, "chinese": "再见。", "japanese": "またね。', 1.2, 0.7, "sad"),
    ('{"tts": {"speed": 1.2, "temp": 0.7, "emotion": "sad"}, "lines": [{"zh": "再见。", "ja": "またね。"}', 1.2, 0.7, "sad"),
    ('{"lines": [{"zh": "再见。", "ja": "またね。", "emotion": "angry"}', 1.17, 0.9, "angry"),
    ('{"chinese": "再见。", "japanese": "【悲しい】またね。', 0.82, 0.65, "sad"),
    ("中文：【难过】再见。\n日文：またね。", 0.82, 0.65, "sad"),
])
def test_the_first_sentence_is_voiced_in_the_right_mood_before_the_reply_ends(raw, speed, temperature, emotion):
    parser = StreamingBilingualParser()
    for char in raw:
        parser.feed_chunk(char)
    options = parser.get_dynamic_tts_options({}, sentence_text="またね。")
    assert (options["speed"], options["temperature"], options["emotion"]) == (speed, temperature, emotion)


def test_a_broken_escape_or_a_cut_reasoning_tag_never_shows_as_text():
    parser = StreamingBilingualParser()
    assert parser.feed_chunk('{"chinese": "测试\\')[0] == "测试"
    assert parser.feed_chunk('u4f60好", "japanese": "テスト\\')[0] == "你好"
    assert parser.finalize()[:2] == ("测试你好", "テスト")
    for cut in ("<thi", "<think>没有闭合的思考"):
        shown, zh, ja, voiced, parser = _read(cut, 1)
        assert (shown, zh, ja, voiced, parser.lines_truncated) == ("", "", "", [], True)
    *_, parser = _read('{"chinese": "我喜欢日语：今天有课！", "japanese": "日本語です。', 1)
    assert (parser.chinese_extracted, parser.japanese_extracted) == ("我喜欢日语：今天有课！", "日本語です。")
    assert parser.lines_truncated is True


def test_a_think_tag_quoted_inside_a_line_is_part_of_the_line():
    raw = '{"lines": [{"zh": "不要写</think>", "ja": "テスト</think>だよ"}, ' + BYE + "]}"
    for step in (1, 5):
        assert [line[:2] for line in _lines(_read(raw, step)[4])] == [("不要写</think>", "テスト</think>だよ"), BYE_LINE]


def test_the_page_can_tell_that_the_model_is_still_thinking():
    parser = StreamingBilingualParser()
    for chunk in ("先想想怎么回复用户的这个问题，", "用温柔一点的语气吧。"):
        assert parser.feed_chunk(chunk) == ("", [])
        assert parser.is_thinking is True
    assert parser.feed_chunk("</think>\n" + REPLY) == ("你好。再见。", [])
    assert parser.is_thinking is False


FULL_TTS = {"speed": 1.12, "temp": 0.88, "top_k": 22, "top_p": 0.92, "fragment_interval": 0.45, "emotion": "傲娇"}
FULL_VOICE = {**FULL_TTS, "temperature": 0.88, "emotion": "tsundere"}
WILD_TTS = {"speed": 5, "temp": -1, "top_k": 999, "top_p": 0.05, "fragment_interval": 10}


@pytest.mark.parametrize(("raw", "sentence", "base", "expected"), [
    # Declared by the model.
    (json.dumps({"tts": FULL_TTS, "chinese": "哼！", "japanese": "ありがとう！"}), "ありがとう！", {}, FULL_VOICE),
    (json.dumps({"tts": {"speed": "-0.5", "temp": "1.8"}, "chinese": "嗯", "japanese": "うん"}), "うん", {},
     {"speed": 0.5, "temperature": 1.2}),
    (json.dumps({"tts": WILD_TTS, "japanese": "うん"}), "うん", {},
     {"speed": 1.5, "temperature": 0.6, "top_k": 50, "top_p": 0.5, "fragment_interval": 1.0}),
    ('{"lines": [{"zh": "他说“明天见"就走了。", "ja": "うん"}, ' + BYE + '], "tts": {"speed": 1.1, "emotion": "happy"}}', "", {},
     {"speed": 1.1, "temperature": 0.95, "emotion": "happy"}),
    # The player's own settings win over the model's mood.
    ("「（脸红）那、那个……」", "那、那个……", {"speed": 1.45, "temperature": 0.55, "top_k": 30},
     {"speed": 1.45, "temperature": 0.55, "top_k": 30, "emotion": "shy"}),
    # Read from the text when nothing is declared, and left alone when there is nothing to go by.
    ('{"chinese": "早安。", "japanese": "おはよう。"}', None, {"speed": 1.1}, {"speed": 1.1, "emotion": None, "top_k": None}),
    ('{"tts": {"speed": 1.2}, "chinese": "早安。", "japanese": "おはよう。"}', None, {}, {"speed": 1.2, "emotion": "gentle"}),
    ("【微笑】你好呀。", "你好呀。", {},
     {"emotion": "gentle", "speed": 0.93, "temperature": 0.78, "top_k": 15, "top_p": 0.85, "fragment_interval": 0.32}),
    ('{"chinese": "再见。", "japanese": "（ため息）またね。"}', "（ため息）またね。", {}, {"emotion": "sad", "speed": 0.82}),
    (REPLY[:-1] + ', "tts": {"speed": 1.05, "temp": 0.95}}', "こんにちは。", {"speed_factor": 1.2},
     {"speed_factor": 1.2, "temperature": 0.95, "emotion": "gentle"}),
    ("「（高兴）太棒了！终于做到了！」", "太棒了！终于做到了！", {}, {"emotion": "happy"}),
    ('{"chinese": "（不开心）你走吧。", "japanese": "行ってよ。"}', "行ってよ。", {}, {"emotion": "sad"}),
])
def test_voice_settings_follow_the_reply_and_the_player(raw, sentence, base, expected):
    parser = _read(raw, 4)[4]
    options = parser.get_dynamic_tts_options(dict(base), adaptive_enabled=True, sentence_text=sentence)
    assert {key: options.get(key) for key in expected} == expected
    fixed = parser.get_dynamic_tts_options({"speed": 0.95}, adaptive_enabled=False, sentence_text=sentence)
    assert (fixed["speed"], fixed.get("emotion"), "top_k" in fixed) == (0.95, None, False)
