"""Chinese-only character forms in a Japanese line reach the voice engine as Japanese ones."""

import pytest

from galgame2voice.utils.custom_readings import set_custom_readings
from galgame2voice.utils.japanese_hanzi import _CHINESE_FORMS, _JAPANESE_FORMS
from galgame2voice.utils.japanese_phonetics import normalize_japanese_for_tts


@pytest.fixture(autouse=True)
def _no_custom_readings():
    set_custom_readings([])
    yield
    set_custom_readings([])


@pytest.mark.parametrize(
    ("written", "sent"),
    [
        ("时间がないの", "時間がないの"),
        ("关系ないでしょ", "関係ないでしょ"),
        ("ちゃんと说って", "ちゃんと言って"),
        ("ちゃんと説明して", "ちゃんと説明して"),
        ("说明して", "説明して"),
        ("声を聽かせて", "声を聞かせて"),
        ("來てくれたの", "来てくれたの"),
        ("她はどこ", "彼女はどこ"),
        ("脸が赤いよ", "顔が赤いよ"),
        ("陈さん、おはよう", "陳さん、おはよう"),
    ],
)
def test_chinese_forms_are_written_the_japanese_way(written, sent):
    assert normalize_japanese_for_tts(written) == sent


def test_a_line_voiced_in_chinese_keeps_its_characters():
    assert normalize_japanese_for_tts("你说时间不够") == "你说时间不够"


def test_a_reading_the_player_gave_wins():
    set_custom_readings([("晓晓", "シャオシャオ")])
    assert normalize_japanese_for_tts("晓晓、ねえ") == "シャオシャオ、ねえ"


def test_every_form_has_one_partner_the_engine_can_encode():
    assert len(_CHINESE_FORMS) == len(_JAPANESE_FORMS) == len(set(_CHINESE_FORMS))
    assert not set(_CHINESE_FORMS) & set(_JAPANESE_FORMS)
    _JAPANESE_FORMS.encode("cp932")
