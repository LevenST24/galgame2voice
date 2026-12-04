"""The keyword fallback must not read a negated or flipped keyword as that emotion.
Its result picks the line's reference audio, sprite face and prosody."""
import json

import pytest

from galgame2voice.services.emotion_classifier import classify_emotion, detect_emotion_cue
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.utils.japanese_phonetics import extract_stage_directions_and_emotion


@pytest.mark.parametrize(
    "zh, ja",
    [
        ("我一点也不开心。", "全然嬉しくない。"),
        ("你这样我很不高兴！", ""),
        ("我不太开心。", ""),
        ("我不是太开心。", ""),
        ("我不是特别开心。", ""),
        ("", "嬉しくない。"),
    ],
)
def test_negated_happy_is_not_happy(zh, ja):
    assert classify_emotion(zh, ja) != "happy"


@pytest.mark.parametrize("zh", ["她苦笑了一下。", "他冷笑着说：滚。", "别嘲笑我。", "真可笑。", "你又在取笑我。", "你在说笑吧？", "别开玩笑了。", "你在开玩笑吧？"])
def test_bitter_or_cold_smile_is_not_happy(zh):
    assert classify_emotion(zh, "") != "happy"


@pytest.mark.parametrize("zh", ["每一个人都会来的。", "你是第一个人这么说。", "那是另一个人啦。", "原来是同一个人。"])
def test_every_or_another_person_is_not_lonely(zh):
    assert classify_emotion(zh, "") != "sad"


def test_being_alone_is_still_sad():
    assert classify_emotion("又只剩我一个人了。", "") == "sad"


def test_cold_smile_reads_as_cool():
    assert classify_emotion("他冷笑着说。", "") == "cool"


def test_gentle_smile_is_gentle():
    assert classify_emotion("她微笑着看你。", "") == "gentle"


@pytest.mark.parametrize(
    "zh, ja",
    [
        ("别难过了。", "悲しまないで。"),
        ("我不难过。", "悲しくないよ。"),
        ("别生气嘛。", "怒らないでよ。"),
        ("我没生气。", "怒ってないよ。"),
    ],
)
def test_comforting_lines_are_not_read_as_the_negated_emotion(zh, ja):
    assert classify_emotion(zh, ja) not in {"sad", "angry"}


def test_negated_shy_in_japanese_is_not_shy():
    assert classify_emotion("我不害羞。", "恥ずかしくない。") != "shy"


@pytest.mark.parametrize(
    "zh, expected",
    [("我今天特别开心！", "happy"), ("我特别难过。", "sad"), ("我特别不开心。", "sad")],
)
def test_tebie_intensifier_is_not_treated_as_negation(zh, expected):
    assert classify_emotion(zh, "") == expected


def test_unhappy_reads_as_sad():
    assert classify_emotion("我好不开心。", "") == "sad"


@pytest.mark.parametrize(
    "zh, expected",
    [("太好了，我好开心！", "happy"), ("哈哈，真好笑。", "happy"), ("我好难过。", "sad"), ("我生气了！", "angry")],
)
def test_plain_keywords_still_match(zh, expected):
    assert classify_emotion(zh, "") == expected


def test_keyword_counts_when_one_occurrence_is_affirmed():
    assert detect_emotion_cue("不是不开心，是真的开心。") == "happy"
    assert detect_emotion_cue("我不太开心，但见到你还是开心。") == "happy"
    assert detect_emotion_cue("她先是苦笑，后来真的笑了。") == "happy"
    assert detect_emotion_cue("别哭，我很开心。") == "happy"


def test_streamed_line_without_emotion_is_not_happy_when_negated():
    parser = StreamingBilingualParser()
    reply = {"lines": [{"zh": "我一点也不高兴。", "ja": "全然嬉しくない。"}]}
    parser.feed_chunk(json.dumps(reply, ensure_ascii=False))
    parser.finalize()
    assert parser.normalized_lines()[0]["emotion"] != "happy"


def test_double_negated_unhappy_is_not_sad():
    assert classify_emotion("我不是不开心，只是有点累。", "") != "sad"


def test_negated_fennu_is_not_angry():
    assert classify_emotion("我不愤怒。", "") != "angry"


@pytest.mark.parametrize("zh", ["我最讨厌虫子了！", "讨厌下雨天。"])
def test_disliking_something_is_not_shy(zh):
    assert classify_emotion(zh, "") != "shy"


@pytest.mark.parametrize("zh", ["讨厌啦~", "讨厌，别看我。", "讨厌死了！", "真讨厌！"])
def test_a_standalone_taoyan_is_still_shy(zh):
    assert classify_emotion(zh, "") == "shy"


@pytest.mark.parametrize("zh,emotion", [("哼哼~今天也很开心。", "happy"), ("她哼着歌走了。", "gentle")])
def test_humming_is_not_tsundere(zh, emotion):
    assert classify_emotion(zh, "") == emotion


def test_a_huff_is_still_tsundere():
    assert classify_emotion("哼，才不是为了你。", "") == "tsundere"


@pytest.mark.parametrize("ja", ["ふんふん♪", "ふんふーん、いい天気。", "ふん♪"])
def test_japanese_humming_is_not_cool(ja):
    assert classify_emotion("", ja) != "cool"


def test_a_japanese_huff_is_still_cool():
    assert classify_emotion("", "ふん、くだらないわね。") == "cool"


@pytest.mark.parametrize("ja", ["辛いものが好きなの。", "辛いカレーは苦手かも。", "甘辛いタレがいいね。"])
def test_spicy_food_is_not_sad(ja):
    assert classify_emotion("", ja) != "sad"


def test_a_hard_time_is_still_sad():
    assert classify_emotion("", "辛いね、ずっと一人で頑張ってたんだ。") == "sad"


@pytest.mark.parametrize("ja", ["笑わせないで。", "笑わせるなよ。"])
def test_dont_make_me_laugh_is_not_happy(ja):
    assert classify_emotion("", ja) != "happy"


def test_a_laugh_is_still_happy():
    assert classify_emotion("", "笑って笑って！") == "happy"


@pytest.mark.parametrize("ja", ["今日は特別に教えてあげるね。", "特別にあんたにだけ見せてあげる。", "格別においしいね。"])
def test_tokubetsu_ni_is_not_cool(ja):
    assert classify_emotion("", ja) not in ("cool", "tsundere")


def test_a_cold_betsuni_is_still_cool():
    assert classify_emotion("", "別に、どうでもいいけど。") == "cool"


@pytest.mark.parametrize("ja,emotion", [
    ("さっき来たばかりだよ。", "shy"), ("ゲームばかりしてないで。", "shy"), ("ばかばかしい。", "shy"),
    ("怒涛の展開だね。", "angry"),
])
def test_bakari_and_dotou_are_not_a_feeling(ja, emotion):
    assert classify_emotion("", ja) != emotion


def test_a_shy_baka_is_still_shy():
    assert classify_emotion("", "ばか！見ないでよ。") == "shy"


@pytest.mark.parametrize("ja,emotion", [
    ("あなたが何よりも大切なの。", "tsundere"), ("ふんわりしたパンだね。", "cool"),
    ("宿題やったの？", "happy"), ("前にやったことあるよ。", "happy"), ("もうやったよ。", "happy"),
])
def test_everyday_words_that_contain_a_cue_are_not_that_feeling(ja, emotion):
    assert classify_emotion("", ja) != emotion


@pytest.mark.parametrize("ja,emotion", [
    ("何よ、その顔。", "tsundere"), ("やった！", "happy"), ("よし、やったね！", "happy"), ("ふんだ！", "cool"),
])
def test_the_cue_itself_still_counts(ja, emotion):
    assert classify_emotion("", ja) == emotion


@pytest.mark.parametrize("ja,emotion", [
    ("笑えない冗談はやめて。", "happy"),
    ("嬉しくなんかないんだから！", "happy"), ("恥ずかしくなんかないもん。", "shy"), ("嬉しくもないよ。", "happy"),
    ("今日の最高気温は35度だって。", "happy"), ("先生に怒られちゃった。", "angry"),
    ("あ、ごめん、勘違いしてた。", "tsundere"), ("私の勘違いだったみたい。", "tsundere"),
    ("笑い事じゃないよ。", "happy"), ("みんなに笑われちゃう。", "happy"), ("ばかにしないで！", "shy"),
    ("ふふん、どう？すごいでしょ。", "cool"), ("泣くもんか！", "sad"),
])
def test_not_okay_not_funny_and_got_scolded_are_not_that_feeling(ja, emotion):
    assert classify_emotion("", ja) != emotion


def test_not_okay_is_no_gentle_cue():
    # Without a cue the line keeps the reply's own feeling instead of the gentle smile.
    assert detect_emotion_cue("", "全然大丈夫じゃないよ。") is None


@pytest.mark.parametrize("ja,emotion", [
    ("心配しないで、大丈夫だよ。", "gentle"), ("最高！", "happy"), ("笑ってよ。", "happy"),
    ("怒ってるの？", "angry"), ("嬉しい！", "happy"), ("勘違いしないでよね！", "tsundere"),
])
def test_okay_the_best_laugh_and_anger_still_count(ja, emotion):
    assert classify_emotion("", ja) == emotion


@pytest.mark.parametrize(
    "zh,ja,emotion",
    [
        ("", "いきなり何よ！", "tsundere"),
        ("", "やっぱりばかだね！", "shy"),
        ("", "絶えない笑顔だね。", "happy"),
        ("她看着哼了一声。", "", "tsundere"),
    ],
)
def test_excluded_suffix_before_keyword_does_not_drop_cue(zh, ja, emotion):
    assert detect_emotion_cue(zh, ja) == emotion


def test_smug_fufun_is_no_gentle_cue():
    assert detect_emotion_cue("", "ふふん、どう？すごいでしょ。") is None
    assert detect_emotion_cue("", "ふふっ、そうね。") == "gentle"


@pytest.mark.parametrize(
    "zh",
    [
        "不用难过啦。", "不必伤心。", "用不着生气嘛。", "不准难过哦。", "没必要难过。",
        "何必难过呢。", "别说对不起。", "不用说什么抱歉。", "没什么好抱歉的。", "有什么好难过的。",
        "没什么好开心的。", "有什么好棒的？", "用不着再说什么对不起。", "没什么好说什么抱歉的。",
    ],
)
def test_telling_someone_not_to_feel_it_is_not_that_feeling(zh):
    assert classify_emotion(zh, "") not in {"sad", "angry", "happy"}


@pytest.mark.parametrize(
    "zh, expected",
    [("我好难过。", "sad"), ("不用说，我很开心。", "happy"), ("别说开心了，我现在好难过。", "sad")],
)
def test_the_feeling_itself_still_counts_next_to_a_comfort_word(zh, expected):
    assert classify_emotion(zh, "") == expected


@pytest.mark.parametrize("ja", ["泣くなよ。", "泣くなって！", "笑うな！", "怒るなよ。", "泣くなっ！", "笑うなっ！"])
def test_telling_someone_not_to_in_japanese_is_not_that_feeling(ja):
    assert classify_emotion("", ja) not in {"sad", "happy", "angry"}


@pytest.mark.parametrize("ja, expected", [("泣くなあ……", "sad"), ("寂しいな。", "sad"), ("嬉しいなあ！", "happy")])
def test_a_sentence_final_na_is_not_a_prohibition(ja, expected):
    assert classify_emotion("", ja) == expected


@pytest.mark.parametrize("text, emotion", [
    ("（不开心）你走吧。", "happy"), ("（一点也不害羞）怎样？", "shy"), ("【不生气】好吧。", "angry"),
    ("（不再难过）谢谢你。", "sad"), ("（没有生气）嗯。", "angry"),
    ("(not happy) Fine.", "happy"), ("(unhappy) Fine.", "happy"), ("(no longer sad) Thanks.", "sad"),
])
def test_a_negated_tag_is_not_that_feeling(text, emotion):
    assert detect_emotion_cue(text, "") != emotion


@pytest.mark.parametrize("text, emotion", [
    ("（开心）耶！", "happy"), ("（特别开心）太好了！", "happy"), ("【害羞】那个……", "shy"),
    ("(happy) Yes!", "happy"), ("(very happy) Yes!", "happy"),
])
def test_a_plain_tag_still_sets_the_feeling(text, emotion):
    assert detect_emotion_cue(text, "") == emotion


@pytest.mark.parametrize("text, emotion", [
    ("（不开心）你走吧。", "happy"), ("（一点也不害羞）怎样？", "shy"), ("【不生气】好吧。", "angry"),
    ("（不再难过）谢谢你。", "sad"), ("（没有生气）嗯。", "angry"), ("(not angry) Fine.", "angry"),
])
def test_stage_direction_extractor_skips_negated_tags(text, emotion):
    _, inferred = extract_stage_directions_and_emotion(text)
    assert inferred != emotion


@pytest.mark.parametrize("raw_reply, sentence, emotion", [
    (json.dumps({"chinese": "（不开心）你走吧。", "japanese": "行ってよ。"}, ensure_ascii=False), "行ってよ。", "happy"),
    (json.dumps({"chinese": "（一点也不害羞）怎样？", "japanese": "どう？"}, ensure_ascii=False), "どう？", "shy"),
    (json.dumps({"chinese": "【不生气】好吧。", "japanese": "いいよ。"}, ensure_ascii=False), "いいよ。", "angry"),
    (json.dumps({"chinese": "（不再难过）谢谢你。", "japanese": "ありがとう。"}, ensure_ascii=False), "ありがとう。", "sad"),
    ("（没有生气）うん。", "うん。", "angry"),
])
def test_streaming_dynamic_tts_options_skips_negated_tags(raw_reply, sentence, emotion):
    parser = StreamingBilingualParser()
    parser.feed_chunk(raw_reply)
    parser.finalize()
    opts = parser.get_dynamic_tts_options(base_options={}, adaptive_enabled=True, sentence_text=sentence)
    assert opts.get("emotion") != emotion
