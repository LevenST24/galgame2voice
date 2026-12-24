"""A reply reaches the page line by line: order, text, acting, voice of each line, and what is saved."""

import asyncio
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from galgame2voice.adapters.base import _notify_stream_progress, validate_stream_completion
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db
from galgame2voice.services.chat_pipelines import stream_coordinator
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES
from galgame2voice.services.tts_scheduler import TtsPriority
from galgame2voice.utils.prosody import calculate_adaptive_prosody
from tests.stream_kit import collect, coordinator_factory as coordinator_factory
from tests.stream_kit import data_of, forever, read_until, reply, rows, saved_reply, tokens_of

CONTRACT = Path(__file__).resolve().parent / "contracts" / "sse_turn_reply_v1.json"
EMPTY_ACT = {"motion": None, "blush": False, "fx": None}


def assert_lifecycle(events):
    """Every line comes once and in order, then its own audio, and `done` repeats exactly that."""
    done = events[-1]
    lines, audio = data_of(events, "line"), data_of(events, "line_audio")
    assert done["event"] == "done" and "error" not in [event["event"] for event in events]
    assert [line["index"] for line in lines] == [item["line"] for item in audio] == list(range(len(lines)))
    for line, settled in zip(lines, audio, strict=True):
        shown = events.index({"event": "line", "data": line})
        settled_at = events.index({"event": "line_audio", "data": settled})
        assert shown < settled_at
        chunks = [chunk for chunk in data_of(events[:settled_at], "audio_chunk") if chunk["line"] == line["index"]]
        assert settled["chunks"] == [
            {key: chunk[key] for key in ("index", "line", "audio_url", "sentence")} for chunk in chunks]
    assert done["data"]["lines"] == [
        {**line, "audio": {"status": item["status"], "chunks": item["chunks"]}}
        for line, item in zip(lines, audio, strict=True)]
    return lines, audio


def voiced(tts):
    return [call.args[0] for call in tts.synthesize_to_file.await_args_list]


async def test_a_reply_sends_the_events_the_page_was_built_against(coordinator_factory, tmp_path):
    contract = json.loads(CONTRACT.read_text(encoding="utf-8"))["sse_events"]
    last_line_may_fail = asyncio.Event()

    async def synthesize(sentence, **kwargs):
        if sentence == "おはよう。":
            return "/audio/cache/contract_0.wav", tmp_path / "contract_0.wav", {}
        await asyncio.wait_for(last_line_may_fail.wait(), 5)
        raise RuntimeError("GPT-SoVITS timeout")

    script = reply(
        ("早安。", "おはよう。", "happy", {**EMPTY_ACT, "face": "smile", "motion": "nod"}),
        ("（轻轻挥手）", "", "gentle", EMPTY_ACT),
        ("听得到吗？", "聞こえる？", "cool", {**EMPTY_ACT, "fx": "question"}),
    )
    first_line_ends = script.index('{"zh": "（')
    coordinator, _, _ = coordinator_factory(
        tokens=tokens_of("<think>整理问候语", f"</think>{script[:first_line_ends]}", script[first_line_ends:]),
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize)),
        acting_menu={"faces": ["smile"], "poses": [], "blush": True,
                     "motions": list(MOTIONS), "moves": list(MOVES), "fx": list(FX)},
        on_voice_tail=last_line_may_fail.set,
    )
    events = await collect(coordinator)
    assert events[0] == {"event": "turn_started", "data": {"session_id": "lines", "user_message_id": 1}}
    for names in (
        ("progress_thinking", "progress_voice"), ("text_delta_0", "text_delta_1"), ("audio_chunk_error_2",),
        ("voice_job_0_started", "voice_job_0_finished", "voice_job_2_started", "voice_job_2_finished"),
        ("line_audio_ready", "line_audio_skipped", "line_audio_failed"),
    ):
        assert data_of(events, contract[names[0]]["event"]) == [contract[name]["data"] for name in names]
    for index, line in enumerate(data_of(events, "line")):
        expected = contract[f"line_{index}"]["data"]
        assert (line["index"], line["zh"], line["ja"]) == (expected["index"], expected["zh"], expected["ja"])
        assert line["act"] == {key: value for key, value in expected["act"].items() if value != ""}
    [chunk] = data_of(events, "audio_chunk")
    assert chunk.items() >= {
        key: contract["audio_chunk_0"]["data"][key] for key in ("index", "line", "sentence", "audio_url", "emotion")
    }.items()
    done, expected = events[-1]["data"], contract["done_complete"]["data"]
    for key in ("chinese", "japanese", "audio_url", "total_audio_url", "chunks", "truncated"):
        assert done[key] == expected[key], key
    assert done["message_id"] == 2 and done["latency_ms"] >= 0
    assert [line["audio"] for line in done["lines"]] == [line["audio"] for line in expected["lines"]]
    telemetry = done["telemetry"]
    assert telemetry.keys() == expected["telemetry"].keys()
    for key in ("cache_hits", "cache_misses", "cached_chunks", "generated_chunks", "chunk_count", "first_tts_cached"):
        assert telemetry[key] == expected["telemetry"][key], key
    for key in ("t1_ttft_ms", "t2_first_sentence_ms", "t3_tts_dispatch_ms", "t5_app_ttfa_ms", "first_tts_synth_ms"):
        assert telemetry[key] >= 0, key
    counted = coordinator.metrics_collector.record_chat_turn.await_args.kwargs
    assert counted.items() >= {"provider_id": "custom", "model_name": "test", "chinese": done["chinese"],
                               "tts_cached_chunks": 0, "tts_generated_chunks": 1}.items()
    assert 0 < counted["ttft_ms"] <= counted["tts_first_chunk_ms"] <= counted["total_latency_ms"] + 1


@pytest.mark.parametrize(("lines", "statuses"), [
    ([("第一句。", "一番です。"), ("第二句。", "二番です。"), ("第三句。", "三番です。")], ["ready"] * 3),
    ([("第一句。", "一番です。"), ("第二句。", "失敗です。"), ("第三句。", "三番です。")], ["ready", "failed", "ready"]),
    ([("沉默……", "……"), ("（点头）", ""), ("好。", "はい。")], ["skipped", "skipped", "ready"]),
    ([("只有中文。", "")], ["skipped"]),
    ([("", "一番です。")], ["ready"]),
])
async def test_each_line_gets_its_own_voice_status_and_is_saved_with_it(
    coordinator_factory, tmp_path, lines, statuses,
):
    coordinator, tts, database = coordinator_factory(tokens=tokens_of(reply(*lines), size=8))
    events = await collect(coordinator)
    shown, audio = assert_lifecycle(events)
    assert [(line["zh"], line["ja"]) for line in shown] == lines
    assert [item["status"] for item in audio] == statuses
    assert len(data_of(events, "audio_chunk_error")) == statuses.count("failed")
    assert all("显存不足" in item["error"] for item in audio if item["status"] == "failed")
    assert voiced(tts) == [ja for (_, ja), status in zip(lines, statuses, strict=True) if status != "skipped"]
    # The first line that has a voice is the one on stage, so it goes ahead of other replies' later lines.
    priorities = [TtsPriority.from_options(c.kwargs["options"]) for c in tts.synthesize_to_file.await_args_list]
    assert priorities == [TtsPriority.HIGH, *[TtsPriority.NORMAL] * 2][:len(priorities)]
    done, saved = events[-1]["data"], await saved_reply(database)
    assert saved.lines == done["lines"] and saved.audio_url == done["audio_url"]
    # The whole reply is replayed from one file, or from the only chunk there is.
    recordings = [chunk["audio_url"] for item in audio for chunk in item["chunks"]]
    if len(recordings) > 1:  # the engine already ends every sentence with its pause, so none is added
        assert done["audio_url"].startswith("/audio/full_")
        samples = [(tmp_path / url.rsplit("/", 1)[1]).stat().st_size - 44 for url in (done["audio_url"], *recordings)]
        assert samples[0] == sum(samples[1:])
    else:
        assert done["audio_url"] == "".join(recordings)


async def test_a_failure_after_the_reply_is_written_does_not_take_it_away(coordinator_factory):
    broken = Mock(side_effect=RuntimeError("synthetic"))
    coordinator, _, database = coordinator_factory(
        tokens=tokens_of(reply(("去哪？", "どこ？", "happy"), ("走吧。", "行こう。", "happy"))),
        concat_wav_fn=lambda *_: False,
        affection_service=SimpleNamespace(handle_turn_affection=broken),
        on_turn_kept=broken, story_event={"id": "festival", "choices": ["去祭典", "留在家"]})
    done = (await collect(coordinator))[-1]["data"]
    assert broken.call_count == 2 and done["message_id"] == (await saved_reply(database)).id
    assert done["audio_url"] == done["chunks"][0]["audio_url"], "a recording that cannot be joined plays its start"
    assert (done["emotion"], done["affection"]["points_earned"]) == ("happy", 0)
    assert done["choices"] == ["去祭典", "留在家"] and done["story_event"] == {"id": "festival"}


@pytest.mark.parametrize(("raw", "finish_reason", "hint"), [
    ("", "stop", "没有返回任何内容"), ("", "SAFETY", "内容安全过滤"),
    ('{"lines": [{"emotion": "happy", "zh', "length", "思考强度"), ('{"lines": [{"emotion": "happy", "zh', "stop", "格式乱了"),
])
async def test_an_empty_reply_says_why_and_takes_the_question_back(coordinator_factory, raw, finish_reason, hint):
    adapter = SimpleNamespace(stream_chat=tokens_of(raw), api_key="synthetic", last_finish_reason=finish_reason)
    coordinator, _, database = coordinator_factory(adapter=adapter)
    events = await collect(coordinator)
    [error] = data_of(events, "error")
    assert error["error_code"] == "empty_reply" and hint in error["error"] and events[-1]["event"] == "error"
    assert await rows(database, "lines") == []
    coordinator.affection_service.handle_turn_affection.assert_not_awaited()


@pytest.mark.parametrize(("api_key", "code"), [("", "API_KEY_MISSING"), ("synthetic", "AUTH_FAILED")])
async def test_a_refused_model_says_whether_the_key_is_missing_or_wrong(coordinator_factory, api_key, code):
    refused = AsyncMock(side_effect=RuntimeError("HTTP 401 Unauthorized"))
    coordinator, _, database = coordinator_factory(
        adapter=SimpleNamespace(stream_chat=tokens_of(then=refused), api_key=api_key))
    [error] = data_of(await collect(coordinator), "error")
    assert error["error_code"] == code and "密钥" in error["error"] and await rows(database, "lines") == []


@pytest.mark.parametrize(("step", "kept"), [("save_full", ["第一句。第二句。第三句。"]), ("_add_reply", [])])
async def test_a_reply_that_cannot_be_saved_ends_with_a_hint(coordinator_factory, monkeypatch, step, kept):
    coordinator, _, database = coordinator_factory()
    locked = AsyncMock(side_effect=sqlite3.OperationalError("database is locked"))
    monkeypatch.setattr(coordinator.turn_store, step, locked)
    events = await collect(coordinator)
    assert events[-1]["event"] == "error" and "数据库" in events[-1]["data"]["error"]
    assert [text for _, text in await rows(database, "lines")] == ["问题", *kept], "what was shown is kept if it can be"


@pytest.mark.parametrize("style", ["think_tag", "reasoning_field", None])
async def test_the_page_learns_how_long_the_model_thought(coordinator_factory, monkeypatch, style):
    async def tokens(*args, **kwargs):
        for pause, thought in ((0, "<think>让我"), (0, "想想"), (0.4, "，好了")):
            await asyncio.sleep(pause)
            if style == "think_tag":
                yield thought
            elif style:
                _notify_stream_progress({"choices": [{"delta": {"reasoning_content": thought}}]})
        yield ("</think>" if style == "think_tag" else "") + reply(("（挥手）", ""))

    monkeypatch.setattr(stream_coordinator, "REPLY_PROGRESS_MIN_INTERVAL_SECONDS", 0.3)
    coordinator, _, _ = coordinator_factory(tokens=tokens, reasoning_effort="low")
    events = await collect(coordinator)
    telemetry = events[-1]["data"]["telemetry"]
    # A long thought is reported again and again, or the page gives up on the reply.
    assert data_of(events, "progress").count({"stage": "thinking"}) == (2 if style else 0)
    assert telemetry["reasoning_effort"] == "low"
    # A Windows clock ticks every 16 ms, so the pause may look a little shorter.
    assert 360 <= telemetry["llm_thinking_ms"] <= telemetry["t1_ttft_ms"] if style else not telemetry["llm_thinking_ms"]


@pytest.mark.parametrize("line_ends", [True, False])
async def test_a_line_is_voiced_and_shown_while_the_model_still_writes(coordinator_factory, line_ends):
    started, dropped = asyncio.Event(), asyncio.Event()

    async def tokens(*args, **kwargs):
        yield '{"lines":[{"zh":"第一句。","ja":"一番です。","emotion":"happy",'
        await asyncio.wait_for(started.wait(), 5)  # the voice needs only the words, not the acting after them
        if line_ends:
            yield '"act":{}},{"zh":"第'
        await forever()

    async def voice(sentence, **kwargs):
        started.set()
        try:
            return await (synthesize(sentence, **kwargs) if line_ends else forever())
        except asyncio.CancelledError:
            dropped.set()
            raise

    coordinator, tts, _ = coordinator_factory(tokens=tokens)
    synthesize, tts.synthesize_to_file.side_effect = tts.synthesize_to_file.side_effect, voice
    stream = coordinator.stream()
    reading = asyncio.create_task(read_until(stream, "line_audio"))
    await asyncio.wait_for(started.wait(), 5)
    if line_ends:
        events = await reading
        assert [line["zh"] for line in data_of(events, "line")] == ["第一句。"]
        assert events[-1]["data"]["status"] == "ready" and data_of(events, "progress") == []
    reading.cancel()
    await asyncio.gather(reading, return_exceptions=True)
    await stream.aclose()
    assert voiced(tts) == ["一番です。"] and dropped.is_set() is not line_ends


FLAT = {"zh": "早上好。", "ja": "おはよう。", "emotion": "happy", "act": {"motion": "nod"}}
SECOND = {"zh": "今天一起出门吧。", "ja": "今日は一緒に出かけよう。", "emotion": "gentle", "act": {}}


@pytest.mark.parametrize(("raw", "expected"), [
    (json.dumps([FLAT, SECOND], ensure_ascii=False), [FLAT, SECOND]),
    (json.dumps(FLAT, ensure_ascii=False), [FLAT]),
    ('{"tts": {"emotion": "happy"}, "lines": [{"zh": "他说"早上好"就走了。", "ja": "「おはよう」と言って行った。", '
     '"emotion": "happy"}]}',
     [{"zh": '他说"早上好"就走了。', "ja": "「おはよう」と言って行った。", "emotion": "happy", "act": {}}]),
    (reply(("芳乃：早上好呀。", "芳乃：おはよう。"), ("【芳乃】去哪？", "【よしの】どこ行く？"), ("将臣：你好。", "将臣：こんにちは。")),
     [{"zh": "早上好呀。", "ja": "おはよう。", "emotion": "gentle", "act": {}},
      {"zh": "去哪？", "ja": "どこ行く？", "emotion": "gentle", "act": {}},
      {"zh": "将臣：你好。", "ja": "将臣：こんにちは。", "emotion": "gentle", "act": {}}]),
    (json.dumps({"chinese": "芳乃：早上好呀。", "japanese": "よしの：おはよう。", "emotion": "happy"}, ensure_ascii=False),
     [{"zh": "早上好呀。", "ja": "おはよう。", "emotion": "happy", "act": {}}]),
    ("芳乃：早上好呀。", [{"zh": "早上好呀。", "ja": "早上好呀。", "emotion": "gentle", "act": {}}]),
], ids=["bare_array", "single_object", "unescaped_quotes", "own_name_in_front", "one_piece_json", "plain_text"])
async def test_replies_in_other_shapes_are_shown_voiced_and_saved_cleanly(coordinator_factory, raw, expected):
    coordinator, tts, database = coordinator_factory(tokens=tokens_of(raw, size=8), character_name="芳乃")
    events = await collect(coordinator)
    lines, audio = data_of(events, "line"), data_of(events, "line_audio")
    if events[-1]["data"]["reply_format"] == "lines":
        assert_lifecycle(events)
    assert lines == [{"index": index, **line} for index, line in enumerate(expected)]
    assert [item["status"] for item in audio] == ["ready"] * len(expected)
    chinese, japanese = ("".join(line[key] for line in expected) for key in ("zh", "ja"))
    done, saved = events[-1]["data"], await saved_reply(database)
    assert "".join(text["delta_chinese"] for text in data_of(events, "text")).endswith(chinese)
    assert (done["chinese"], done["japanese"], done["truncated"]) == (chinese, japanese, False)
    assert (saved.content_chinese, saved.content_japanese) == (chinese, japanese)
    assert (saved.lines is not None) is (done["reply_format"] == "lines")
    assert voiced(tts) == [line["ja"] for line in expected]


@pytest.mark.parametrize("adaptive", [True, False])
async def test_each_line_is_voiced_with_its_own_emotion(coordinator_factory, adaptive):
    script = reply(("我好开心！", "すごく嬉しい！", "happy"), ("好难过……", "悲しいよ……", "sad"))
    coordinator, tts, _ = coordinator_factory(
        tokens=tokens_of(script), tts_options={"speed": 1.1}, ai_adaptive_voice=adaptive)
    await collect(coordinator)
    for call, emotion in zip(tts.synthesize_to_file.await_args_list, ("happy", "sad"), strict=True):
        options = call.kwargs["options"]
        expected = {"speed": 1.1}  # what the player chose always wins
        if adaptive:
            expected = calculate_adaptive_prosody(text=call.args[0], emotion=emotion, base_params=expected)
        assert options["emotion"] == emotion
        for key in ("speed", "top_k", "fragment_interval"):
            assert options.get(key) == expected.get(key), key


DRAFT = reply(("草稿句", "下書きです", "neutral"))
FINAL = reply(("你好呀", "こんにちは", "happy"), ("再见啦", "またね", "happy"))


@pytest.mark.parametrize(("chunks", "sentences", "chinese"), [
    ((DRAFT, f"</think>{FINAL[:10]}", FINAL[10:]), ["こんにちは", "またね"], "你好呀再见啦"),
    ((DRAFT, "</think>", "中文：你好呀。\n日文：こんにちは。"), ["こんにちは。"], "你好呀。"),
    ((FINAL, "</think>"), ["こんにちは", "またね"], "你好呀再见啦"),
], ids=["new_lines", "labelled_text", "nothing_after"])
@pytest.mark.parametrize("draft_voice", ["late", "ready"])
async def test_a_draft_before_a_stray_think_close_is_never_mixed_into_the_reply(
    coordinator_factory, chunks, sentences, chinese, draft_voice,
):
    joined, draft_started, model_finished = [], asyncio.Event(), asyncio.Event()

    async def tokens(*args, **kwargs):
        for index, chunk in enumerate(chunks):
            yield chunk
            await asyncio.sleep(0)
            if index == 0 and chunk is DRAFT:
                await asyncio.wait_for(draft_started.wait(), 2)
                while draft_voice == "ready" and not coordinator.run.audio_chunks:  # noqa: ASYNC110
                    await asyncio.sleep(0.01)
        model_finished.set()

    coordinator, tts, database = coordinator_factory(
        tokens=tokens, concat_wav_fn=lambda paths, *_: joined.append(len(paths)) or True)
    synthesize = tts.synthesize_to_file.side_effect

    async def draft_voice_comes_late(sentence, **kwargs):
        if sentence == "下書きです":
            draft_started.set()
            if draft_voice == "late":
                await asyncio.wait_for(model_finished.wait(), 2)
        return await synthesize(sentence, **kwargs)

    pump = coordinator._pump_events

    async def page_reads_at_the_end(run):
        await asyncio.wait_for(asyncio.gather(run.producer_task, run.worker_task), 5)
        async for event in pump(run):
            yield event

    if draft_voice == "ready":  # everything about the draft still waits to be sent when the reply replaces it
        coordinator._pump_events = page_reads_at_the_end
    tts.synthesize_to_file.side_effect = draft_voice_comes_late
    events = await collect(coordinator)
    done, saved = events[-1]["data"], await saved_reply(database)
    assert events[-1]["event"] == "done" and done["chinese"] == saved.content_chinese == chinese
    assert done["japanese"] == saved.content_japanese == "".join(sentences)
    assert [chunk["sentence"] for chunk in done["chunks"]] == sentences
    assert [chunk["sentence"] for chunk in data_of(events, "audio_chunk")] == sentences
    assert [chunk["sentence"] for item in data_of(events, "line_audio") for chunk in item["chunks"]] == sentences
    [first] = [c.kwargs["options"] for c in tts.synthesize_to_file.await_args_list if c.args[0] == sentences[0]]
    assert TtsPriority.from_options(first) == TtsPriority.HIGH, "a dropped draft does not count as the first line"
    assert joined == [2] * (len(sentences) == 2)
    if done["reply_format"] == "lines":
        assert [line["ja"] for line in saved.lines] == sentences
    if draft_voice == "ready":
        assert "".join(text["delta_chinese"] for text in data_of(events, "text")) == chinese


PROSE = "你好呀。今天天气很好。我们去公园散步吧！" * 10 + "然后我们"
CUT_LINES = reply(*[(f"第{i}句。", f"{i}番目の台詞です。") for i in range(6)])[:-40]


@pytest.mark.parametrize(("raw", "finish_reason", "error_code"), [
    (CUT_LINES, "length", "stream_truncated_on_length"),
    (PROSE, "length", "stream_truncated_on_length"),
    (PROSE, "content_filter", "stream_truncated_content_filtered"),
    (PROSE, None, "stream_incomplete"),
], ids=["lines_too_long", "prose_too_long", "prose_filtered", "prose_dropped"])
async def test_a_reply_cut_short_keeps_its_text_and_voice_before_the_error(
    coordinator_factory, raw, finish_reason, error_code,
):
    async def cut():
        validate_stream_completion(
            yielded_any=True, saw_terminal=finish_reason is not None, finish_reason=finish_reason)

    coordinator, tts, database = coordinator_factory(tokens=tokens_of(raw, size=8, then=cut))
    synthesize = tts.synthesize_to_file.side_effect

    async def slower_than_the_text(sentence, **kwargs):
        await asyncio.sleep(0.02)
        return await synthesize(sentence, **kwargs)

    tts.synthesize_to_file.side_effect = slower_than_the_text
    events = await collect(coordinator)
    kinds, saved = [event["event"] for event in events], await saved_reply(database)
    assert kinds[-2:] == ["error", "done"] and events[-1]["data"]["truncated"] is True
    assert events[-2]["data"]["error_code"] == error_code
    coordinator.affection_service.handle_turn_affection.assert_not_awaited()
    # The page stops reading text at the error, so everything that is kept has to come before it.
    shown = "".join(text["delta_chinese"] for text in data_of(events, "text"))
    assert shown.startswith(saved.content_chinese) and saved.content_chinese.startswith(("第0句。", "你好呀"))
    if raw is CUT_LINES:
        assert [item["status"] for item in data_of(events, "line_audio")] == ["ready"] * 5
        assert [line["audio"]["status"] for line in saved.lines] == ["ready"] * 5


async def test_a_reply_that_breaks_off_without_a_reason_is_marked_as_cut(coordinator_factory):
    coordinator, _, database = coordinator_factory(
        tokens=tokens_of(CUT_LINES), story_event={"id": "festival", "choices": ["去祭典", "留在家"]})
    done = (await collect(coordinator))[-1]["data"]
    assert done["truncated"] is True and "choices" not in done
    assert done["lines"] == (await saved_reply(database)).lines and len(done["lines"]) == 5


@pytest.mark.parametrize(("stored", "acts", "expected"), [
    (None, [{"pose": "b"}, {"face": "b-only"}], [{"pose": "b"}, {"face": "b-only"}]),
    ("b", [{"face": "b-only"}, {"face": "a-only"}], [{"face": "b-only"}, {"face": "a-only", "pose": "a"}]),
    ("retired", [{"face": "b-only"}, {"face": "a-only"}],
     [{"face": "b-only", "pose": "b"}, {"face": "a-only", "pose": "a"}]),
], ids=["within_reply", "from_last_reply", "pose_no_longer_exists"])
async def test_the_character_keeps_the_pose_unless_a_face_needs_another(coordinator_factory, stored, acts, expected):
    menu = {"faces": [], "poses": ["a", "b"], "default_pose": "a", "blush": False,
            "look_faces": {"a": ["a-only"], "b": ["b-only"]}}
    script = reply(*[("你好。", "こんにちは。", "gentle", act) for act in acts])
    draft = reply(("草稿。", "", "gentle", {"pose": "a"}))  # its pose never reached the stage for good
    coordinator, _, database = coordinator_factory(tokens=tokens_of(draft, "</think>", script), acting_menu=menu)
    if stored:
        line = {"index": 0, "zh": "以前。", "ja": "", "emotion": "gentle", "act": {"pose": stored},
                "audio": {"status": "skipped", "chunks": []}}
        async with get_db(database) as conn:
            await crud.add_message(conn, MessageCreate(
                session_id="lines", role="assistant", content_chinese="以前。", lines=[line]))
    events = await collect(coordinator)
    assert [line["act"] for line in data_of(events, "line")][-2:] == expected
    assert [line["act"] for line in events[-1]["data"]["lines"]] == expected


async def test_a_guest_speaks_with_their_own_voice_and_the_characters_is_loaded_again(coordinator_factory, monkeypatch):
    manager = Mock()
    monkeypatch.setattr("galgame2voice.services.voice_manager.get_initialized_voice_manager", lambda: manager)
    host = SimpleNamespace(id=1, name="栞", voice_lang="ja", gpt_weights_path="a", sovits_weights_path="b")
    guest = SimpleNamespace(id=2, name="夏目", voice_lang="zh", gpt_weights_path="c", sovits_weights_path="d")
    lines = [
        {"zh": "你来啦。", "ja": "来たんだ。", "emotion": "happy", "act": {}},
        {"by": "栞", "zh": "坐这里吧。", "ja": "ここに座って。", "emotion": "gentle"},
        {"by": "夏目", "zh": "打扰了。", "emotion": "cool"},
        {"zh": "夏目：坐哪儿？", "ja": "", "emotion": "gentle", "act": {"face": "smile"}},
    ]
    messages = type("Messages", (list,), {"guest": guest})()
    coordinator, tts, database = coordinator_factory(
        tokens=tokens_of(json.dumps({"lines": lines}, ensure_ascii=False), size=8), active_prof=host, messages=messages,
        tts_options={"voice_profile_id": 1, "character_name": "栞"})
    shown, _ = assert_lifecycle(await collect(coordinator))
    assert [line["act"].get("by") for line in shown] == [None, None, "夏目", "夏目"]
    read = [(call.args[0], call.kwargs["options"]["voice_profile_id"], call.kwargs["options"].get("text_lang"))
            for call in tts.synthesize_to_file.await_args_list]
    assert read == [("来たんだ。", 1, None), ("ここに座って。", 1, None), ("打扰了。", 2, "zh"), ("坐哪儿？", 2, "zh")]
    assert (await saved_reply(database)).content_chinese == "你来啦。坐这里吧。（夏目：打扰了。）（夏目：坐哪儿？）"
    manager.schedule_profile_warmup.assert_called_once_with(host)
