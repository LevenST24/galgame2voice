"""Unit tests for japanese_tts_readings and stage_direction_emotion."""

from __future__ import annotations

import re

from galgame2voice.utils.japanese_tts_readings import (
    _drop_unspoken_decoration,
    normalize_galgame_names_and_readings,
    normalize_japanese_furigana,
)
from galgame2voice.utils.stage_direction_emotion import (
    compile_ascii_emotion_pattern,
    has_affirmed_keyword,
    infer_stage_cue_emotion,
    is_negated_tag,
)


def test_normalize_japanese_furigana_empty_and_basic():
    assert normalize_japanese_furigana("") == ""
    assert normalize_japanese_furigana("乃愛（のあ）") == "のあ"
    assert normalize_japanese_furigana("李空(りく)") == "りく"
    assert normalize_japanese_furigana("乃愛《のあ》") == "のあ"
    assert normalize_japanese_furigana("｜本気《マジ》") == "マジ"
    assert normalize_japanese_furigana("待って（まって）") == "まって"


def test_normalize_japanese_furigana_edge_cases():
    # Stage cue / laugh inside brackets preserves preceding kanji
    assert normalize_japanese_furigana("先生（ふふっ）") == "先生"
    # Reading shorter than kanji run preserves kanji
    assert normalize_japanese_furigana("生徒会長白雪（しらゆき）") == "生徒会長白雪"
    # Particle after kanji noun is not treated as okurigana
    assert normalize_japanese_furigana("先生は（ふふっ）") == "先生は（ふふっ）"


def test_normalize_galgame_names_and_readings():
    assert normalize_galgame_names_and_readings("") == ""
    assert normalize_galgame_names_and_readings("白雪乃愛と谷風天音") == "しらゆきのあとタニカゼアマネ"
    assert normalize_galgame_names_and_readings("在原七海") == "ありはらななみ"
    # Compound exclusion for 来海: 将来海外 should NOT become 将くるみ外
    assert normalize_galgame_names_and_readings("将来海外に行く") == "将来海外に行く"
    assert normalize_galgame_names_and_readings("小雲雀来海") == "こひばりくるみ"
    # Kinship vocatives with exclusions
    assert normalize_galgame_names_and_readings("お兄様") == "おにいさま"
    assert normalize_galgame_names_and_readings("お兄ちゃん") == "お兄ちゃん"
    assert normalize_galgame_names_and_readings("お兄だって") == "おにいだって"


def test_drop_unspoken_decoration():
    assert _drop_unspoken_decoration("おはよう♪") == "おはよう"
    assert _drop_unspoken_decoration("えっ///") == "えっ"
    # Between two vocal words, decoration becomes a short pause
    assert _drop_unspoken_decoration("すごい♪ね") == "すごい、ね"
    assert _drop_unspoken_decoration("😊") == ""


def test_compile_ascii_emotion_pattern():
    pat = compile_ascii_emotion_pattern("sad")
    assert pat.search("sad") is not None
    assert pat.search("sadly") is not None
    assert pat.search("unsad") is None

    pat_sigh = compile_ascii_emotion_pattern("sigh")
    assert pat_sigh.search("sighs") is not None
    assert pat_sigh.search("sighed") is not None


def test_has_affirmed_keyword_negation_and_exclusions():
    # Affirmed vs negated Chinese
    assert has_affirmed_keyword("我很开心", "开心") is True
    assert has_affirmed_keyword("我不开心", "开心") is False
    assert has_affirmed_keyword("别难过", "难过") is False
    assert has_affirmed_keyword("特别是今天开心", "开心") is True

    # Japanese negation suffixes & prohibitive
    assert has_affirmed_keyword("嬉しい", "嬉しい") is True
    assert has_affirmed_keyword("嬉しくない", "嬉しい") is False
    assert has_affirmed_keyword("泣くなよ", "泣く") is False

    # Excluded prefixes & suffixes
    assert has_affirmed_keyword("苦笑", "笑") is False
    assert has_affirmed_keyword("笑わせないで", "笑") is False
    assert has_affirmed_keyword("笑顔", "笑") is True
    assert has_affirmed_keyword("哼哼~", "哼") is False
    assert has_affirmed_keyword("宿題やった？", "やった") is False
    assert has_affirmed_keyword("やった！", "やった") is True


def test_is_negated_tag_ascii_and_cjk():
    assert is_negated_tag("不开心", "开心") is True
    assert is_negated_tag("很开心", "开心") is False
    assert is_negated_tag("not happy", "happy", ascii_pattern=compile_ascii_emotion_pattern("happy")) is True
    assert is_negated_tag("very happy", "happy", ascii_pattern=compile_ascii_emotion_pattern("happy")) is False


def test_infer_stage_cue_emotion():
    bracket_cues_re = re.compile(r"（([^）]+)）|\(([^)]+)\)|\*([^*]+)\*")
    strip_edges_re = re.compile(r"^[\s…・]+|[\s…・]+$")
    punct_strip_re = re.compile(r"[。！!？?…~～]+$")

    assert infer_stage_cue_emotion("普通的话", bracket_cues_re, strip_edges_re, punct_strip_re) is None
    assert infer_stage_cue_emotion("（微笑）你好", bracket_cues_re, strip_edges_re, punct_strip_re) == "happy"
    assert infer_stage_cue_emotion("（不开心）算了", bracket_cues_re, strip_edges_re, punct_strip_re) is None
    assert infer_stage_cue_emotion("*sighs*", bracket_cues_re, strip_edges_re, punct_strip_re) == "sad"
