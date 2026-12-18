"""Unit tests for chat_pipelines builders, continuity, and stream helpers."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from galgame2voice.services.chat_pipelines import audio_concat
from galgame2voice.services.chat_pipelines.emotion_continuity import (
    EmotionalArc,
    build_emotion_continuity_hint,
    extract_emotional_arc,
    format_emotion_continuity_hint,
)
from galgame2voice.services.chat_pipelines.line_builder import (
    build_lines,
    make_line,
    split_chinese_sentences,
    split_overlong_text,
)
from galgame2voice.services.chat_pipelines.llm_pipeline import LlmStreamPipeline
from galgame2voice.services.chat_pipelines.text_pipeline import TextSegmentationPipeline
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline


# ---------------------------------------------------------------------------
# audio_concat.py
# ---------------------------------------------------------------------------


def test_concat_wav_files_delegates_to_util(tmp_path: Path) -> None:
    out = tmp_path / "out.wav"
    with patch(
        "galgame2voice.services.chat_pipelines.audio_concat._util_concat_wav_files",
        return_value=True,
    ) as mock_util:
        ok = audio_concat.concat_wav_files(["a.wav", "b.wav"], out, pause_duration=0.25)

    assert ok is True
    mock_util.assert_called_once_with(["a.wav", "b.wav"], out, 0.25)


@pytest.mark.asyncio
async def test_concat_audio_chunks_empty_and_single(tmp_path: Path) -> None:
    assert await audio_concat.concat_audio_chunks([], audio_dir=tmp_path) == ""

    single = [{"audio_url": "/audio/c0.wav", "local_path": str(tmp_path / "c0.wav")}]
    concat_fn = MagicMock(return_value=True)
    url = await audio_concat.concat_audio_chunks(single, audio_dir=tmp_path, concat_fn=concat_fn)
    assert url == "/audio/c0.wav"
    concat_fn.assert_not_called()


@pytest.mark.asyncio
async def test_concat_audio_chunks_multi_success_and_fallbacks(tmp_path: Path) -> None:
    chunks = [
        {"audio_url": "/audio/c0.wav", "local_path": str(tmp_path / "c0.wav")},
        {"audio_url": "/audio/c1.wav", "local_path": str(tmp_path / "c1.wav")},
    ]

    ok_fn = MagicMock(return_value=True)
    url = await audio_concat.concat_audio_chunks(
        chunks, audio_dir=tmp_path, concat_fn=ok_fn, pause_duration=0.1
    )
    assert url.startswith("/audio/full_") and url.endswith(".wav")
    ok_fn.assert_called_once()
    args = ok_fn.call_args[0]
    assert args[0] == [str(tmp_path / "c0.wav"), str(tmp_path / "c1.wav")]
    assert args[1].parent == tmp_path
    assert args[2] == 0.1

    fail_fn = MagicMock(return_value=False)
    assert (
        await audio_concat.concat_audio_chunks(chunks, audio_dir=tmp_path, concat_fn=fail_fn)
        == "/audio/c0.wav"
    )

    err_fn = MagicMock(side_effect=RuntimeError("boom"))
    assert (
        await audio_concat.concat_audio_chunks(chunks, audio_dir=tmp_path, concat_fn=err_fn)
        == "/audio/c0.wav"
    )


# ---------------------------------------------------------------------------
# emotion_continuity.py
# ---------------------------------------------------------------------------


def test_extract_emotional_arc_variants() -> None:
    assert extract_emotional_arc([]) is None
    assert extract_emotional_arc([{"role": "user", "content": "hi"}]) is None
    assert extract_emotional_arc([{"role": "assistant", "emotion": "happy"}], max_turns=0) is None

    messages = [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "lines": [{"emotion": "开心"}, {"emotion": "shy"}]},
        {
            "role": "assistant",
            "content": json.dumps({"tts": {"emotion": "tsundere"}}),
        },
        SimpleNamespace(role="assistant", lines=None, content="plain", emotion="angry"),
    ]
    arc = extract_emotional_arc(messages, max_turns=3)
    assert arc == EmotionalArc(
        recent_turn_emotions=("shy", "tsundere", "angry"),
        latest_line_emotion="angry",
        previous_line_emotion=None,
    )

    arc_single = extract_emotional_arc(
        [{"role": "assistant", "lines": [{"emotion": "happy"}, {"emotion": "sad"}]}]
    )
    assert arc_single == EmotionalArc(
        recent_turn_emotions=("sad",),
        latest_line_emotion="sad",
        previous_line_emotion="happy",
    )


def test_format_emotion_continuity_hint_branches() -> None:
    assert format_emotion_continuity_hint(EmotionalArc(("gentle",), "gentle", None)) is None

    multi = format_emotion_continuity_hint(EmotionalArc(("happy", "shy"), "shy", None))
    assert multi is not None and "→" in multi and "shy" in multi

    shifted = format_emotion_continuity_hint(EmotionalArc(("shy",), "shy", "happy"))
    assert shifted is not None and "转为" in shifted

    single = format_emotion_continuity_hint(EmotionalArc(("angry",), "angry", None))
    assert single is not None and "angry" in single

    cooled = format_emotion_continuity_hint(EmotionalArc(("angry", "gentle"), "gentle", None))
    assert cooled is not None and "缓和到" in cooled and "angry" in cooled


def test_build_emotion_continuity_hint_budget() -> None:
    msgs = [{"role": "assistant", "emotion": "happy", "content": "今天真开心！"}]
    hint = build_emotion_continuity_hint(msgs, token_budget=10000)
    assert hint is not None and "happy" in hint

    assert build_emotion_continuity_hint(msgs, token_budget=1) is None
    assert build_emotion_continuity_hint(msgs, token_budget=None) == hint


# ---------------------------------------------------------------------------
# line_builder.py
# ---------------------------------------------------------------------------


def test_split_overlong_text() -> None:
    with pytest.raises(ValueError):
        split_overlong_text("abc", max_length=0)

    assert split_overlong_text("") == []
    assert split_overlong_text("短句。", max_length=10) == ["短句。"]
    assert split_overlong_text("第一句。」第二句。", max_length=6) == ["第一句。」", "第二句。"]
    assert split_overlong_text("甲，乙丙", max_length=3) == ["甲，", "乙丙"]
    assert split_overlong_text("abcdef", max_length=2) == ["ab", "cd", "ef"]


def test_split_chinese_sentences_quotes_and_newlines() -> None:
    text = "「你好！世界。」\n第二句？！）第三句"
    assert split_chinese_sentences(text) == ["「你好！世界。」", "第二句？！）", "第三句"]


def test_make_line_and_build_lines() -> None:
    line = make_line(0, "你好", "おはよう", emotion="happy", with_audio=True)
    assert line["index"] == 0
    assert line["audio"] == {"status": "skipped", "chunks": []}
    assert line["emotion"]

    ja_only = build_lines("", "おはよう。元気？")
    assert len(ja_only) == 2
    assert all(item["zh"] == "" for item in ja_only)

    zh_only = build_lines("第一句。第二句。", "")
    assert [item["zh"] for item in zh_only] == ["第一句。", "第二句。"]
    assert all(item["ja"] == "" for item in zh_only)

    merged = build_lines("一。二。三。", "A。B。")
    assert len(merged) == 2
    assert merged[0]["zh"] == "一。" and merged[0]["ja"] == "A。"
    assert merged[1]["zh"] == "二。三。" and merged[1]["ja"] == "B。"


# ---------------------------------------------------------------------------
# llm_pipeline.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_llm_pipeline_stream_tokens_and_cancel() -> None:
    closed = False

    async def fake_gen(messages, **kwargs):
        nonlocal closed
        try:
            assert kwargs == {"model": "gpt-test", "temperature": 0.5}
            yield "a"
            yield "b"
            yield "c"
        finally:
            closed = True

    adapter = SimpleNamespace(stream_chat=fake_gen)
    cancel_event = asyncio.Event()
    pipeline = LlmStreamPipeline(
        adapter=adapter,
        messages=[{"role": "user", "content": "hi"}],
        model_name="gpt-test",
        cancel_event=cancel_event,
        temperature=0.5,
    )

    tokens: list[str] = []
    async for tok in pipeline.stream_tokens():
        tokens.append(tok)
        if tok == "b":
            cancel_event.set()

    assert tokens == ["a", "b"]
    assert closed is True


# ---------------------------------------------------------------------------
# text_pipeline.py
# ---------------------------------------------------------------------------


def test_text_segmentation_pipeline_delegation() -> None:
    parser = MagicMock()
    parser.feed_chunk.return_value = ("你好", ["こんにちは。"])
    parser.emotion_extracted = None
    parser.chinese_extracted = "你好"
    parser.japanese_extracted = "こんにちは。"
    parser.emitted_chinese_len = 2
    parser.finalize.return_value = ("你好呀", "こんにちは。", ["またね。"])
    parser.get_dynamic_tts_options.return_value = {"speed": 1.1}
    parser.get_emotion.return_value = "happy"
    parser.tts_speed = 1.0
    parser.tts_temperature = 0.8
    parser.tts_emotion = "gentle"

    pipe = TextSegmentationPipeline(parser=parser)
    delta, sents, emo = pipe.feed_token("tok")
    assert delta == "你好"
    assert sents == ["こんにちは。"]
    assert emo is not None

    full_ch, full_ja, rem_ch, rem_sents, final_emo = pipe.finalize()
    assert (full_ch, full_ja, rem_ch, rem_sents) == ("你好呀", "こんにちは。", "呀", ["またね。"])
    assert final_emo is not None
    assert pipe.get_dynamic_tts_options(adaptive_enabled=True) == {"speed": 1.1}
    assert pipe.current_emotion() == "happy"
    assert pipe.tts_speed == 1.0
    assert pipe.tts_temperature == 0.8
    assert pipe.tts_emotion == "gentle"


# ---------------------------------------------------------------------------
# tts_pipeline.py
# ---------------------------------------------------------------------------


def test_tts_pipeline_vocal_and_prepare_options() -> None:
    assert TtsStreamPipeline.normalize_vocal_sentence("   ") is None
    assert TtsStreamPipeline.normalize_vocal_sentence("……") is None
    assert TtsStreamPipeline.is_vocal_sentence("おはようございます") is True

    pipe = TtsStreamPipeline(tts_service=MagicMock(), generation_id="gen-1")
    profile = {"id": 7, "name": "Hina"}

    opts0 = pipe.prepare_chunk_options(None, profile, 0, "おはようございます")
    assert opts0["voice_profile_id"] == 7
    assert opts0["character_name"] == "Hina"
    assert opts0["text_split_method"] == "cut0"
    assert opts0["_priority"] == 0
    assert opts0["_generation_id"] == "gen-1"

    opts1 = pipe.prepare_chunk_options({"text_split_method": "cut5"}, profile, 1, "あ" * 100)
    assert opts1["text_split_method"] == "cut5"
    assert opts1["_priority"] == 1

    pipe.reset_lead_line()
    opts2 = pipe.prepare_chunk_options(None, SimpleNamespace(id=8, name="Sora"), 2, "あ" * 90)
    assert opts2["voice_profile_id"] == 8
    assert opts2["text_split_method"] == "cut2"
    assert opts2["_priority"] == 0


@pytest.mark.asyncio
async def test_tts_pipeline_synthesize_chunk_outcomes(tmp_path: Path) -> None:
    tts_service = MagicMock()

    async def ok_synth(sentence, options, filename_prefix):
        options["_cache_outcome"]["cached"] = True
        return "/audio/chunk_0.wav", tmp_path / "chunk_0.wav", 1.2

    tts_service.synthesize_to_file = AsyncMock(side_effect=ok_synth)
    pipe = TtsStreamPipeline(tts_service=tts_service, generation_id="gen-2")
    profiler = MagicMock()

    data, err = await pipe.synthesize_chunk("おはよう", 0, {}, profiler=profiler)
    assert err is None
    assert data is not None and data["audio_url"] == "/audio/chunk_0.wav"
    assert data["is_cached"] is True
    profiler.record_tts_dispatch.assert_called_once_with(0)
    profiler.record_tts_inference.assert_called_once()
    profiler.record_first_audio.assert_called_once()

    tts_service.synthesize_to_file = AsyncMock(side_effect=asyncio.TimeoutError())
    data, err = await pipe.synthesize_chunk("おはよう", 1, {})
    assert data is None and "超时" in (err or "")

    tts_service.synthesize_to_file = AsyncMock(side_effect=RuntimeError("synthesis exploded"))
    data, err = await pipe.synthesize_chunk("おはよう", 2, {})
    assert data is None and "synthesis exploded" in (err or "")

    tts_service.synthesize_to_file = AsyncMock(side_effect=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await pipe.synthesize_chunk("おはよう", 3, {})
