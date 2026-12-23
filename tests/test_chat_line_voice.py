"""What is sent to the voice engine for a line: its language, its emotion, its cut, and a bounded wait."""

import asyncio
import json
import re
from types import SimpleNamespace

import pytest

from galgame2voice.services.chat_pipelines import tts_pipeline
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.voice_manager import VoiceManager
from galgame2voice.utils.japanese_phonetics import is_chinese_voice_text
from tests.stream_kit import collect, coordinator_factory as coordinator_factory
from tests.stream_kit import data_of, make_service, reply, saved_reply, tokens_of


def whole(chinese, japanese, **mood):
    return json.dumps({**mood, "chinese": chinese, "japanese": japanese}, ensure_ascii=False)


@pytest.mark.parametrize("size", [0, 8])
@pytest.mark.parametrize(("raw", "languages"), [
    ("（微笑）你好呀，这次的正确率超过了90%哦，明天气温只有-3℃。", {"zh"}),
    ("中文：你好呀，今天过得怎么样？我一直在等你呢。", {"zh"}),
    (reply(("明白了。", "了解。"), ("真的吗？", "（叹气）本当？"), ("没关系。", "大丈夫（中文：没关系）")), ["ja"] * 3),
    (reply(("早上好！你今天过得怎么样？",) * 2, ("真的吗？", "本当？")), ["zh", "ja"]),
    (whole("你今天过得怎么样？", "（ふふっ）你今天过得怎么样？(・∀・)ノ"), {"zh"}),
    (whole("（叹气）真的吗？", "（叹气）本当？"), ["ja"]),
    (whole("了解。那我们走吧。", "了解。じゃあ行こう。"), {"ja"}),
    (whole("早安！你今天过得怎么样？", "おはよう！你今天过得怎么样？"), ["ja", "zh"]),
])
async def test_each_line_is_read_in_the_language_it_is_written_in(
    tmp_path, configured_voice, isolate_test_database, mock_gpt_sovits, raw, languages, size,
):
    manager = VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=isolate_test_database)
    service = await make_service(tmp_path, tokens_of(raw, size=size), tts_service=manager.tts_service)
    service.db_path = isolate_test_database
    await collect(service.stream_chat("你好", session_id="s", voice_profile_id=configured_voice.id))
    sent = [call["payload"] for call in mock_gpt_sovits.call_history if call["endpoint"] == "/tts"]
    spoken = [payload["text_lang"] for payload in sent]
    assert spoken == languages if isinstance(languages, list) else spoken and set(spoken) == languages
    assert not [p["text"] for p in sent if p["text_lang"] == "zh" and re.search(r"[ぁ-ゖァ-ヺ]", p["text"])]
    if raw.startswith("（微笑）"):
        saved = await saved_reply(isolate_test_database, "s")
        assert saved.content_chinese == saved.content_japanese == raw.removeprefix("（微笑）")
    await service.aclose()


@pytest.mark.parametrize(("text", "chinese"), [
    ("絶対無理！", False), ("憂鬱", False), ("*叹气* 本当？", False), ("<think>让我想想</think>了解。", False),
    ("你喜欢绫地宁宁吗？", True), ("<think>おはよう</think>你今天过得怎么样？", True),
])
def test_kanji_is_not_mistaken_for_chinese(text, chinese):
    assert is_chinese_voice_text(text) is chinese


@pytest.mark.parametrize(("raw", "voices", "portrait"), [
    (whole("天气真好。对不起。", "今日はいい天気ですね。ごめんなさい。", tts={"emotion": "happy"}), ["happy"] * 2, "happy"),
    ("*笑* 对不起，让你久等了。\n日文：ごめんね、待たせちゃって。", ["happy"], "happy"),
    (whole("谢谢你……可是我好寂寞。", "ありがとう……でも、寂しいよ。", emotion="sad"), ["sad"], "sad"),
])
async def test_the_portrait_and_the_voice_follow_the_emotion_of_the_reply(coordinator_factory, raw, voices, portrait):
    coordinator, tts, _ = coordinator_factory(tokens=tokens_of(raw, size=12))
    events = await collect(coordinator)
    assert [call.kwargs["options"]["emotion"] for call in tts.synthesize_to_file.await_args_list] == voices
    assert [line["emotion"] for line in data_of(events, "line")] == [portrait]
    if len(voices) == 2:  # a sentence without a feeling of its own follows the reply
        assert [chunk["emotion"] for chunk in data_of(events, "audio_chunk")] == ["happy", "sad"]
        assert events[-1]["data"]["emotion"] == "happy"


def test_a_line_is_cut_by_its_length_and_keeps_its_character():
    pipeline = TtsStreamPipeline(SimpleNamespace(), "turn")
    short = pipeline.prepare_chunk_options({}, {"id": 5, "name": "ムラサメ"}, 2, "あ" * 80)
    long = pipeline.prepare_chunk_options({}, SimpleNamespace(id=6, name="芳乃"), 3, "あ" * 81)
    chosen = pipeline.prepare_chunk_options({"text_split_method": "cut5", "voice_profile_id": 9}, long, 4, "あ")
    assert [options["text_split_method"] for options in (short, long, chosen)] == ["cut0", "cut2", "cut5"]
    assert [options["voice_profile_id"] for options in (short, long, chosen)] == [5, 6, 9]
    assert (short["character_name"], short["_generation_id"]) == ("ムラサメ", "turn")
    # The first line with a voice goes first, even when silent lines came before it.
    assert [options["_priority"] for options in (short, long)] == [0, 1]
    pipeline.reset_lead_line()
    assert pipeline.prepare_chunk_options({}, None, 5, "あ")["_priority"] == 0
    assert [pipeline.is_vocal_sentence(text) for text in (None, " ", "……", "！？", "はい")] == [False] * 4 + [True]


async def test_a_hung_voice_fails_only_its_line(coordinator_factory, monkeypatch):
    monkeypatch.setattr(tts_pipeline, "TTS_JOB_TIMEOUT_SECONDS", 0.5)
    coordinator, tts, database = coordinator_factory()
    synthesize, closed = tts.synthesize_to_file.side_effect, asyncio.Event()

    async def second_hangs(sentence, **kwargs):
        if sentence != "二番です。":
            kwargs["options"]["_cache_outcome"]["cached"] = True
            return await synthesize(sentence, **kwargs)
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    tts.synthesize_to_file.side_effect = second_hangs
    events = await asyncio.wait_for(collect(coordinator), 5)
    audio = data_of(events, "line_audio")
    assert [item["status"] for item in audio] == ["ready", "failed", "ready"] and closed.is_set()
    assert "超时" in audio[1]["error"] and events[-1]["event"] == "done"
    assert (await saved_reply(database)).content_chinese == "第一句。第二句。第三句。"
    telemetry = events[-1]["data"]["telemetry"]
    assert telemetry["first_tts_cached"] is True and telemetry["cache_hits"] == [0, 2]
