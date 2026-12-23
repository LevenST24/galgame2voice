"""The player's own word readings: checking, applying to voiced lines, and the saved list."""

import pytest
from fastapi.testclient import TestClient

from galgame2voice.services.chat_pipelines.reply_contract import render_lines_contract
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.utils.custom_readings import clean_readings, reading_to_katakana, set_custom_readings
from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts


@pytest.mark.parametrize("typed, kana", [
    ("こさめ", "コサメ"), ("コサメ", "コサメ"), ("kosame", "コサメ"), ("Kosame", "コサメ"),
    ("shinnosuke", "シンノスケ"), ("konnichiwa", "コンニチワ"), ("jun'ichi", "ジュンイチ"),
    ("ryouta", "リョウタ"), ("yūki", "ユーキ"), ("sakka", "サッカ"), ("matcha", "マッチャ"),
    ("sempai", "センパイ"), ("wan shaomin", "ワン・シャオミン"), ("ワン・シャオミン", "ワン・シャオミン"),
    ("ゔぃおら", "ヴィオラ"), ("rin", "リン"), ("ｋｏｓａｍｅ", "コサメ"),
])
def test_reading_becomes_katakana(typed, kana):
    assert reading_to_katakana(typed) == kana


@pytest.mark.parametrize("typed", ["xiaoyu", "小雨", "こ雨", "kosam", "", "ーあ", "!?", "n1"])
def test_reading_that_is_not_japanese_is_refused(typed):
    assert reading_to_katakana(typed) is None


@pytest.mark.parametrize("items, words", [
    ([("小雨", "")], "还没填读音"),
    ([("", "kosame")], "还没填要改的词"),
    ([("小雨", "xiaoyu")], "看不懂"),
    ([("は", "wa")], "只有一个字母或假名"),
    ([("！", "a")], "不是能念出来的词"),
    ([("小雨", "kosame"), ("小雨", "koame")], "两个不同的读音"),
    ([("あ" * 21, "a")], "太长"),
    ([(f"名{i}", "na") for i in range(51)], "最多保存 50"),
])
def test_bad_lists_say_what_to_fix(items, words):
    with pytest.raises(ValueError, match=words):
        clean_readings(items)


def test_blank_rows_are_ignored():
    assert clean_readings([(" ", ""), (" 小雨 ", "kosame")]) == [("小雨", "コサメ")]


@pytest.mark.parametrize("line, voiced", [
    ("小雨、起きて。", "コサメ、起きて。"),
    # The model's own reading after the word is replaced too, not read a second time.
    ("小雨（シャオユー）さん", "コサメさん"),
    ("小雨《こあめ》さん", "コサメさん"),
    # The player's reading wins over a built-in one, and the longer word over the shorter.
    ("天音ちゃん", "テンネちゃん"),
    ("谷風天音です", "タニカゼです"),
    # One kanji is only a name on its own or before a title.
    ("葵、おはよう", "アオイ、おはよう"), ("葵先輩だ", "アオイ先輩だ"), ("向日葵がきれい", "向日葵がきれい"),
    ("Levenは？", "レヴェンは？"), ("Elevenは？", "Elevenは？"),
    ("リンと行く", "リーンと行く"), ("プリンを食べる", "プリンを食べる"),
])
def test_words_are_voiced_as_the_player_wrote(line, voiced):
    set_custom_readings(clean_readings([
        ("小雨", "kosame"), ("天音", "tenne"), ("谷風天音", "tanikaze"), ("葵", "aoi"), ("Leven", "レヴェン"), ("リン", "リーン"),
    ]))
    once = normalize_japanese_for_tts(line)
    assert once == voiced
    assert normalize_japanese_for_tts(once) == once


@pytest.mark.parametrize("typed, voiced", [("ryouta", "リョータ"), ("とうこ", "トーコ"), ("yuuki", "ユウキ"), ("kei", "ケイ")])
def test_a_long_o_is_held_but_shown_as_typed(typed, voiced):
    readings = clean_readings([("名前", typed)])
    set_custom_readings(readings)
    assert readings == [("名前", reading_to_katakana(typed))]
    assert normalize_japanese_for_tts("名前は") == f"{voiced}は"


def test_a_line_spoken_in_chinese_keeps_its_hanzi():
    set_custom_readings([("小雨", "コサメ")])
    assert "小雨" in normalize_japanese_for_tts("小雨，你好吗？")


def test_the_model_is_told_the_readings_the_player_chose():
    assert "指定的读音" not in render_lines_contract(None)
    set_custom_readings(clean_readings([("小雨", "kosame"), ("林", "rin")]))
    assert "这些词用指定的读音：小雨=コサメ、林=リン；" in render_lines_contract(None)


def test_a_changed_reading_does_not_replay_the_old_recording(tmp_path):
    manager = TtsCacheManager(cache_dir=tmp_path)
    before = manager.compute_cache_key("小雨、おはよう")[0]
    set_custom_readings([("小雨", "コサメ")])
    assert manager.compute_cache_key("小雨、おはよう")[0] != before


def test_saved_words_are_used_at_once_and_after_a_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "app.db"))
    monkeypatch.setenv("GALGAME2VOICE_DATA_DIR", str(tmp_path))
    from galgame2voice.config import get_settings
    from galgame2voice.main import create_app

    get_settings.cache_clear()
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        assert client.get("/api/voice/readings").json() == {"readings": []}
        saved = client.put("/api/voice/readings", json={"readings": [{"written": "小雨", "reading": "kosame"}]})
        assert saved.json() == {"readings": [{"written": "小雨", "reading": "コサメ"}]}
        assert normalize_japanese_for_tts("小雨だ") == "コサメだ"

        refused = client.put("/api/voice/readings", json={"readings": [{"written": "小雨", "reading": "xiaoyu"}]})
        assert refused.status_code == 422 and "看不懂" in refused.text
        assert normalize_japanese_for_tts("小雨だ") == "コサメだ"

    set_custom_readings([])
    with TestClient(create_app(), base_url="http://127.0.0.1") as client:
        assert normalize_japanese_for_tts("小雨だ") == "コサメだ"
        assert client.put("/api/voice/readings", json={"readings": []}).json() == {"readings": []}
        assert normalize_japanese_for_tts("小雨だ") == "小雨だ"
