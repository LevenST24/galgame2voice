import struct

import pytest

from galgame2voice.services.emotion_classifier import classify_emotion, extract_bracketed_emotion
from galgame2voice.services.gpt_sovits_client import extract_wav_duration
from galgame2voice.services.streaming_parser import StreamingBilingualParser
from galgame2voice.utils.japanese_phonetics import clean_japanese_parentheses, extract_stage_directions_and_emotion


@pytest.mark.parametrize("raw,expected_clean,expected_emo", [
    ("（脸红）那、那个……我才没有想你呢！", "那、那个……我才没有想你呢！", "shy"),
    ("（叹了口气）真是拿你没办法……", "真是拿你没办法……", "sad"),
    ("（微微一笑）今天过得怎么样？", "今天过得怎么样？", "happy"),
    ("（双手叉腰）大笨蛋！", "大笨蛋！", "tsundere"),
    ("（害羞地低下头）其实……我喜欢你。", "其实……我喜欢你。", "shy"),
    ("（鼓起腮帮子）哼，理你才怪！", "哼，理你才怪！", "tsundere"),
    ("（别过脸去）谁要你管啊！", "谁要你管啊！", "shy"),
    ("（轻笑）真是个可爱的人呢。", "真是个可爱的人呢。", "happy"),
    ("（气鼓鼓地跺脚）讨厌讨厌！", "讨厌讨厌！", "tsundere"),
    ("（深呼吸）呼……终于放松下来了。", "呼……终于放松下来了。", "gentle"),
    ("*blushes* べ、別に！", "べ、別に！", "shy"),
    ("*sighs* 困ったものですね", "困ったものですね", "sad"),
    ("*giggles* あなたって本当に面白い人ね", "あなたって本当に面白い人ね", "happy"),
    ("(tsundere) バカ！", "バカ！", "tsundere"),
    ("【害羞】あ、あのね……", "あ、あのね……", "shy"),
])
def test_stage_direction_stripping_and_emotion(raw, expected_clean, expected_emo):
    assert extract_stage_directions_and_emotion(raw) == (expected_clean, expected_emo)


@pytest.mark.parametrize("text,expected", [
    ("（本当にこれでいいの？）", "本当にこれでいいの？"),
    ("（……どうしよう、緊張してきた）", "……どうしよう、緊張してきた"),
    ("あなたが、私の（探している人ですか？）", "あなたが、私の探している人ですか？"),
    ("[happy] 今日もいい天気ですね！", "今日もいい天気ですね！"),
    ("【ため息】（微笑）[sigh]こんにちは！", "こんにちは！"),
    ("【未完了の指示 こんにちは", "未完了の指示 こんにちは"),
    ("〖ため息〗〔ため息〕【ため息】[ため息]（ため息）(ため息)こんにちは！", "こんにちは！"),
])
def test_clean_japanese_parentheses(text, expected):
    assert clean_japanese_parentheses(text) == expected


@pytest.mark.parametrize("args,kwargs,expected", [
    (("（脸红）那、那个……我才没有想你呢！",), {}, "shy"),
    (("（双手叉腰）大笨蛋！",), {}, "tsundere"),
    (("*sighs* 真是拿你没办法",), {}, "sad"),
    (("（微微一笑）早安！",), {}, "happy"),
    ((), {"chinese": "【害羞】えっと……"}, "shy"),
    ((), {"japanese": "[tsundere] べ、別に！"}, "tsundere"),
    ((), {"chinese": "（愤怒）ふざけるな！"}, "angry"),
])
def test_classify_emotion_uses_stage_cues(args, kwargs, expected):
    assert classify_emotion(*args, **kwargs) == expected


def _streaming_options(chunk, sentence_text, *, base_options=None, adaptive_enabled=True) -> dict:
    parser = StreamingBilingualParser()
    parser.feed_chunk(chunk)
    return parser.get_dynamic_tts_options(
        base_options={} if base_options is None else base_options,
        adaptive_enabled=adaptive_enabled, sentence_text=sentence_text,
    )


def test_streaming_parser_plain_dialogue_adaptive_prosody():
    opts = _streaming_options("「（脸红）那、那个……我才没有想你呢！」", "那、那个……我才没有想你呢！")
    assert opts["emotion"] == "shy"
    assert {"speed", "temperature", "top_k", "top_p", "fragment_interval"} <= set(opts)
    # Shy baseline 0.96 minus the trailing-ellipsis deceleration.
    assert opts["speed"] <= 0.95
    assert opts["fragment_interval"] >= 0.35


def test_streaming_parser_exclamation_acceleration():
    opts = _streaming_options("「（高兴）太棒了！终于做到了！」", "太棒了！终于做到了！")
    assert opts["emotion"] == "happy"
    assert opts["speed"] >= 1.05
    assert opts["temperature"] >= 0.85


def test_streaming_parser_user_pinned_options_and_adaptive_disabled():
    pinned = _streaming_options("「（脸红）那、那个……」", "那、那个……",
                                base_options={"speed": 1.45, "temperature": 0.55, "top_k": 30})
    assert (pinned["speed"], pinned["temperature"], pinned["top_k"], pinned["emotion"]) == (1.45, 0.55, 30, "shy")
    disabled = _streaming_options("「（脸红）那、那个……」", "那、那个……", base_options={"speed": 1.0}, adaptive_enabled=False)
    assert disabled.get("speed") == 1.0
    assert "top_k" not in disabled
    assert disabled.get("ai_adaptive_voice") is False


def make_mock_wav(sample_rate: int = 32000, num_samples: int = 32000) -> bytes:
    data_size = num_samples * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + data_size, b"WAVE", b"fmt ", 16, 1, 1,
        sample_rate, sample_rate * 2, 2, 16, b"data", data_size,
    )
    return header + struct.pack(f"<{num_samples}h", *([500] * num_samples))


@pytest.mark.parametrize("sample_rate,num_samples,seconds", [(32000, 32000, 1.0), (44100, 110250, 2.5), (48000, 24000, 0.5)])
def test_extract_wav_duration_across_sample_rates(sample_rate, num_samples, seconds):
    dur = extract_wav_duration(make_mock_wav(sample_rate=sample_rate, num_samples=num_samples))
    assert dur is not None
    assert pytest.approx(dur, 0.01) == seconds


def test_extract_wav_duration_invalid_payload_fallback():
    assert extract_wav_duration(b"") is None
    assert extract_wav_duration(b"too_short") is None
    # A corrupt header falls back to a 64000 byte-rate.
    dur = extract_wav_duration(b"X" * 64044)
    assert dur is not None
    assert pytest.approx(dur, 0.05) == 1.0


@pytest.mark.parametrize("text,expected_emo,expected_clean", [
    ("【傲娇】才不是因为喜欢你呢！", "tsundere", "才不是因为喜欢你呢！"),
    ("（害羞）あの、手をつないでもいいですか？", "shy", "あの、手をつないでもいいですか？"),
    ("[happy] 今天真开心！", "happy", "今天真开心！"),
    ("(cool) くだらない。", "cool", "くだらない。"),
    ("【难过】呜呜，怎么会这样……", "sad", "呜呜，怎么会这样……"),
    ("（生气）吵死了，笨蛋！", "angry", "吵死了，笨蛋！"),
    ("【温柔】没关系的，有我在呢。", "gentle", "没关系的，有我在呢。"),
    ("【ツンデレ】べ、別にアンタのためじゃないわよ！", "tsundere", "べ、別にアンタのためじゃないわよ！"),
    ("普通の一日ですね。", None, "普通の一日ですね。"),
    ("", None, ""),
    ("「【傲娇】才不是因为喜欢你呢！」", "tsundere", "「才不是因为喜欢你呢！」"),
    ("【情绪：害羞】那个……", "shy", "那个……"),
    ("【恥ずかしい】見ないでください……", "shy", "見ないでください……"),
    ("才不是因为喜欢你呢！【傲娇】", "tsundere", "才不是因为喜欢你呢！"),
    ("那个……【害羞】手をつないでもいい？", "shy", "那个……手をつないでもいい？"),
    ("〖傲娇〗べ、別に！", "tsundere", "べ、別に！"),
    ("〔高兴〕やったー！", "happy", "やったー！"),
])
def test_extract_bracketed_emotion(text, expected_emo, expected_clean):
    assert extract_bracketed_emotion(text) == (expected_emo, expected_clean)


@pytest.mark.parametrize("payload,expected", [
    ('{"chinese": "【害羞】あの……手をつないでいい？", "japanese": "あの……手をつないでいい？"}', "shy"),
    ('{"chinese": "没事的哦", "japanese": "【優しい】大丈夫ですよ"}', "gentle"),
])
def test_parser_extracts_bracketed_emotion(payload, expected):
    parser = StreamingBilingualParser()
    parser.feed_chunk(payload)
    assert parser.emotion_extracted == expected
    assert parser.tts_emotion == expected
    assert parser.get_dynamic_tts_options().get("emotion") == expected
    if expected == "shy":
        assert parser.get_emotion() == "shy"
