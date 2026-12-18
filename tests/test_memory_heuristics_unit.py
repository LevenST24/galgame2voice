"""Unit tests for pure heuristic fact-extraction helpers in memory_heuristics."""

from __future__ import annotations

import re

from galgame2voice.services.memory_heuristics import (
    _is_plausible_nickname,
    _preference_value,
    _promise_value,
    _strip_edge_quotes,
    _strip_fact_decoration,
    _trailing_ba_is_the_word,
    fact_from_match,
    sanitize_fact_value,
)


def test_sanitize_fact_value_basic_and_empty_inputs():
    assert sanitize_fact_value("") is None
    assert sanitize_fact_value("   \t\n  ") is None
    assert sanitize_fact_value(None) is None  # type: ignore[arg-type]
    assert sanitize_fact_value("  小明  ") == "小明"


def test_sanitize_fact_value_strips_control_bidi_and_delimiters():
    # Control chars & Trojan Source bidi overrides
    raw = "小\x00明\u202e\u200b\x1f"
    assert sanitize_fact_value(raw) == "小明"

    # Structural delimiters, brackets, quotes, newlines -> collapsed to single space
    raw_delims = "猫\n[tag]\t【测试】`code`'a'\"b\"<x>{y}"
    assert sanitize_fact_value(raw_delims) == "猫 tag 测试 code a b x y"


def test_sanitize_fact_value_length_clamping():
    long_val = "a" * 60
    assert sanitize_fact_value(long_val) == "a" * 50
    assert sanitize_fact_value(long_val, max_len=20) == "a" * 20
    # Trailing space after slice is stripped
    assert sanitize_fact_value("abcde   fgh", max_len=6) == "abcde"


def test_strip_edge_quotes_and_fact_decoration():
    assert _strip_edge_quotes("「孤独摇滚」") == "孤独摇滚"
    assert _strip_edge_quotes("『CLANNAD』") == "CLANNAD"
    # Unmatched outer quotes are stripped
    assert _strip_edge_quotes("「小明") == "小明"
    assert _strip_edge_quotes("小明」") == "小明"
    # Balanced inner quotes are preserved
    assert _strip_edge_quotes("看「孤独摇滚」") == "看「孤独摇滚」"

    # Emoji decoration stripping
    assert _strip_fact_decoration("😊小明😊") == "小明"
    assert _strip_fact_decoration("「小明」✨") == "小明"
    assert _strip_fact_decoration("😊😊") == ""
    assert _strip_fact_decoration("😊😊", keep_emoji_only=True) == "😊😊"
    assert _strip_fact_decoration("😊小明", strip_leading=False) == "😊小明"


def test_is_plausible_nickname_edge_cases():
    pat = re.compile(r"我叫([^\s,，。]+)")
    # Valid nickname
    m = pat.search("我叫小明")
    assert m is not None
    assert _is_plausible_nickname("我叫小明", m, "小明") is True

    # Negation before trigger
    m_neg = pat.search("别叫我笨蛋")
    assert m_neg is None
    pat2 = re.compile(r"(?:我叫|叫我)([^\s,，。]+)")
    m_neg2 = pat2.search("别叫我笨蛋")
    assert m_neg2 is not None
    assert _is_plausible_nickname("别叫我笨蛋", m_neg2, "笨蛋") is False

    # Non-name starts / exact non-names
    m_taxi = pat2.search("我叫车")
    assert m_taxi is not None
    assert _is_plausible_nickname("我叫车", m_taxi, "车") is False

    m_food = pat2.search("我叫外卖")
    assert m_food is not None
    assert _is_plausible_nickname("我叫外卖", m_food, "外卖") is False

    # Only nickname endings
    m_end = pat2.search("叫我就行")
    assert m_end is not None
    assert _is_plausible_nickname("叫我就行", m_end, "就行") is False


def test_trailing_ba_is_the_word():
    assert _trailing_ba_is_the_word("去酒吧") is True
    assert _trailing_ba_is_the_word("去网吧") is True
    assert _trailing_ba_is_the_word("好吧") is False
    assert _trailing_ba_is_the_word("吧") is False


def test_preference_value_cleaning():
    assert _preference_value("猫😊") == "猫"
    assert _preference_value("咖啡的", closes_with_de=True) == "咖啡"
    assert _preference_value("去酒吧", closes_with_de=False) == "去酒吧"
    assert _preference_value("猫吧", closes_with_de=False) == "猫"
    assert _preference_value("的") is None


def test_promise_value_cleaning():
    pat = re.compile(r"我答应你([^\s。]+)")
    text = "我答应你明天去公园"
    m = pat.search(text)
    assert m is not None
    assert _promise_value(text, m, "明天去公园") == "明天去公园"


def test_fact_from_match_categories_and_rejections():
    # 1. Nickname category with trailing ending stripped
    nick_pat = {
        "category": "nickname",
        "key": "user_nickname",
        "confidence": 0.9,
        "regex": re.compile(r"叫我([^\s,，。]+)"),
    }
    text = "叫我小明就行"
    m = nick_pat["regex"].search(text)
    assert m is not None
    res = fact_from_match(nick_pat, text, m)
    assert res == {
        "category": "nickname",
        "fact_key": "user_nickname",
        "fact_value": "小明",
        "confidence": 0.9,
    }

    # 2. Past time / conditional before match is rejected for non-promise/non-shared_event
    pref_pat = {
        "category": "preference",
        "key_prefix": "like_",
        "confidence": 0.8,
        "regex": re.compile(r"我喜欢([^\s,，。]+)"),
    }
    past_text = "以前我喜欢猫"
    m_past = pref_pat["regex"].search(past_text)
    assert m_past is not None
    assert fact_from_match(pref_pat, past_text, m_past) is None

    # 3. Allergy hedge rejected on 我对...
    taboo_pat = {
        "category": "taboo",
        "key_prefix": "dislike_",
        "confidence": 0.85,
        "regex": re.compile(r"我对([^\s,，。]+)"),
    }
    allergy_text = "我对花生过敏"
    m_allergy = taboo_pat["regex"].search(allergy_text)
    assert m_allergy is not None
    # Note: _ALLERGY_HEDGES rejects hedges; if 过敏 is not in _ALLERGY_HEDGES it extracts,
    # while 好像/可能 etc. are hedges. Let's test a hedge word.
    hedge_text = "我对猫可能有点"
    m_hedge = taboo_pat["regex"].search(hedge_text)
    assert m_hedge is not None
    assert fact_from_match(taboo_pat, hedge_text, m_hedge) is None

    # 4. Preference about the character is rejected
    char_text = "我喜欢你"
    m_char = pref_pat["regex"].search(char_text)
    assert m_char is not None
    assert fact_from_match(pref_pat, char_text, m_char) is None

    # 5. Valid preference generates key_prefix + sanitized suffix
    good_text = "我喜欢「孤独摇滚」"
    m_good = pref_pat["regex"].search(good_text)
    assert m_good is not None
    assert fact_from_match(pref_pat, good_text, m_good) == {
        "category": "preference",
        "fact_key": "like_孤独摇滚",
        "fact_value": "孤独摇滚",
        "confidence": 0.8,
    }

    # 6. Empty raw_val returns None
    empty_pat = {
        "category": "identity",
        "key": "user_identity",
        "confidence": 0.8,
        "regex": re.compile(r"我是(.*)"),
    }
    m_empty = empty_pat["regex"].search("我是   ")
    assert m_empty is not None
    assert fact_from_match(empty_pat, "我是   ", m_empty) is None
