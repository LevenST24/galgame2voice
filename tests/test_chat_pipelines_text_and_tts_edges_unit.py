"""Deep boundary and concurrency tests for text_pipeline and tts_pipeline."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from galgame2voice.services.chat_pipelines.text_pipeline import TextSegmentationPipeline
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline


# ---------------------------------------------------------------------------
# text_pipeline.py
# ---------------------------------------------------------------------------


class TestTextSegmentationPipeline:
    def test_incremental_token_buffering_and_finalize(self):
        pipeline = TextSegmentationPipeline(speaker_name="芳乃")
        # Stream a bilingual reply with [ZH] / [JA] tags
        tokens = [
            "[EMOTION: happy]\n",
            "[ZH]早上好！",
            "今天天气真好。[/ZH]\n",
            "[JA]おはよう！",
            "いい天気だね。[/JA]",
        ]

        all_ch = []
        all_ja_sentences = []
        for tok in tokens:
            delta_ch, completed, _ = pipeline.feed_token(tok)
            if delta_ch:
                all_ch.append(delta_ch)
            all_ja_sentences.extend(completed)

        full_ch, full_ja, rem_ch, rem_sentences, final_emotion = pipeline.finalize()
        all_ja_sentences.extend(rem_sentences)

        assert "".join(all_ch) + rem_ch == full_ch
        assert "早上好！" in full_ch
        assert "おはよう！" in "".join(all_ja_sentences)
        assert final_emotion == "happy"
        assert pipeline.emotion_extracted == "happy"
        assert pipeline.chinese_extracted == full_ch
        assert pipeline.japanese_extracted == full_ja
        assert pipeline.current_emotion() == "happy"

    def test_feed_token_classifies_emotion_when_not_explicitly_extracted(self):
        mock_parser = MagicMock()
        mock_parser.feed_chunk.return_value = ("你好", [])
        mock_parser.emotion_extracted = None
        mock_parser.chinese_extracted = "你好"
        mock_parser.japanese_extracted = "こんにちは"

        pipeline = TextSegmentationPipeline(parser=mock_parser)
        with patch(
            "galgame2voice.services.chat_pipelines.text_pipeline.classify_emotion",
            return_value="gentle",
        ) as mock_cls:
            delta_ch, completed, emotion = pipeline.feed_token("tok")

        assert delta_ch == "你好"
        assert completed == []
        assert emotion == "gentle"
        mock_cls.assert_called_once_with("你好", "こんにちは")

    def test_finalize_returns_unemitted_chinese_tail_and_delegates_properties(self):
        mock_parser = MagicMock()
        mock_parser.finalize.return_value = ("一二三四", "いちに", ["いちに"])
        mock_parser.emitted_chinese_len = 2
        mock_parser.emotion_extracted = None
        mock_parser.tts_speed = 1.1
        mock_parser.tts_temperature = 0.8
        mock_parser.tts_emotion = "happy"
        mock_parser.get_dynamic_tts_options.return_value = {"speed": 1.1}

        pipeline = TextSegmentationPipeline(parser=mock_parser)
        with patch(
            "galgame2voice.services.chat_pipelines.text_pipeline.classify_emotion",
            return_value="happy",
        ):
            full_ch, full_ja, rem_ch, rem_sents, final_emo = pipeline.finalize()

        assert full_ch == "一二三四"
        assert full_ja == "いちに"
        assert rem_ch == "三四"
        assert rem_sents == ["いちに"]
        assert final_emo == "happy"
        assert pipeline.tts_speed == 1.1
        assert pipeline.tts_temperature == 0.8
        assert pipeline.tts_emotion == "happy"
        assert pipeline.get_dynamic_tts_options(adaptive_enabled=True) == {"speed": 1.1}


# ---------------------------------------------------------------------------
# tts_pipeline.py
# ---------------------------------------------------------------------------


class TestTtsStreamPipelineOptions:
    @pytest.mark.parametrize("text", [None, "", "   ", "……", "！？"])
    def test_non_vocal_sentences_return_none(self, text):
        assert TtsStreamPipeline.normalize_vocal_sentence(text) is None
        assert TtsStreamPipeline.is_vocal_sentence(text) is False

    def test_vocal_sentence_normalized(self):
        assert TtsStreamPipeline.is_vocal_sentence("おはよう！") is True

    def test_lead_line_priority_and_reset(self):
        tts = MagicMock()
        pipe = TtsStreamPipeline(tts, generation_id="gen-1")

        # Even if chunk_index is 2 (e.g. chunks 0 and 1 were silent), first prepared is lead (_priority=0)
        opts_first = pipe.prepare_chunk_options({}, None, chunk_index=2, sentence="おはよう")
        opts_second = pipe.prepare_chunk_options({}, None, chunk_index=3, sentence="元気？")
        assert opts_first["_priority"] == 0
        assert opts_second["_priority"] == 1
        assert opts_first["_generation_id"] == "gen-1"

        pipe.reset_lead_line()
        opts_after_reset = pipe.prepare_chunk_options({}, None, chunk_index=1, sentence="ただいま")
        assert opts_after_reset["_priority"] == 0

    def test_cut_method_by_length_and_explicit_override(self):
        tts = MagicMock()
        pipe = TtsStreamPipeline(tts, generation_id="gen-2")

        short_opts = pipe.prepare_chunk_options({}, {"id": 5, "name": "Murasame"}, 0, "あ" * 10)
        assert short_opts["text_split_method"] == "cut0"
        assert short_opts["voice_profile_id"] == 5
        assert short_opts["character_name"] == "Murasame"

        long_opts = pipe.prepare_chunk_options({}, SimpleNamespace(id=6, name="Yoshino"), 1, "あ" * 85)
        assert long_opts["text_split_method"] == "cut2"
        assert long_opts["voice_profile_id"] == 6

        explicit_opts = pipe.prepare_chunk_options({"text_split_method": "cut5"}, None, 2, "あ" * 10)
        assert explicit_opts["text_split_method"] == "cut5"


class TestTtsStreamPipelineConcurrencyAndRecovery:
    @pytest.mark.asyncio
    async def test_synthesize_chunk_success_records_profiler(self):
        tts = MagicMock()

        async def fake_synth(sentence, options, filename_prefix):
            options["_cache_outcome"]["cached"] = True
            return ("/audio/c0.wav", "C:/tmp/c0.wav", 1.2)

        tts.synthesize_to_file = AsyncMock(side_effect=fake_synth)
        pipe = TtsStreamPipeline(tts, generation_id="gen-ok")
        profiler = MagicMock()

        chunk, err = await pipe.synthesize_chunk("おはよう", 0, {}, profiler=profiler)
        assert err is None
        assert chunk is not None
        assert chunk["index"] == 0
        assert chunk["audio_url"] == "/audio/c0.wav"
        assert chunk["is_cached"] is True
        profiler.record_tts_dispatch.assert_called_once_with(0)
        profiler.record_tts_inference.assert_called_once()
        profiler.record_first_audio.assert_called_once()

    @pytest.mark.asyncio
    async def test_error_isolation_does_not_drop_subsequent_chunks(self):
        tts = MagicMock()
        tts.client = None
        tts.synthesize_to_file = AsyncMock(
            side_effect=[
                RuntimeError("engine hiccup"),
                ("/audio/c1.wav", "C:/tmp/c1.wav", 0.5),
            ]
        )
        pipe = TtsStreamPipeline(tts, generation_id="gen-err")

        chunk0, err0 = await pipe.synthesize_chunk("第一句", 0, {})
        chunk1, err1 = await pipe.synthesize_chunk("第二句", 1, {})

        assert chunk0 is None
        assert err0 is not None and "engine hiccup" in err0
        assert err1 is None
        assert chunk1 is not None and chunk1["index"] == 1

    @pytest.mark.asyncio
    async def test_timeout_returns_friendly_error_without_raising(self):
        tts = MagicMock()

        async def slow_synth(*args, **kwargs):
            await asyncio.sleep(5)
            return ("/audio/slow.wav", "C:/tmp/slow.wav", 1.0)

        tts.synthesize_to_file = AsyncMock(side_effect=slow_synth)
        pipe = TtsStreamPipeline(tts, generation_id="gen-to")

        with patch("galgame2voice.services.chat_pipelines.tts_pipeline.TTS_JOB_TIMEOUT_SECONDS", 0.02):
            chunk, err = await pipe.synthesize_chunk("遅い文", 0, {})

        assert chunk is None
        assert err is not None
        assert "超时" in err

    @pytest.mark.asyncio
    async def test_cancellation_propagates_and_drains_inner_task(self):
        tts = MagicMock()
        started = asyncio.Event()
        cancelled_inner = asyncio.Event()

        async def cancellable_synth(*args, **kwargs):
            started.set()
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled_inner.set()
                raise

        tts.synthesize_to_file = AsyncMock(side_effect=cancellable_synth)
        pipe = TtsStreamPipeline(tts, generation_id="gen-cancel")

        task = asyncio.create_task(pipe.synthesize_chunk("キャンセル", 0, {}))
        await started.wait()
        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled_inner.is_set()
