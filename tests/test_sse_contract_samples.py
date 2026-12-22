"""Shared backend contract tests for /api/chat/stream SSE frames and /api/chat/turn-reply."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace
import time
from typing import Any, AsyncIterator, List, Optional
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, LLMResponse, TestResult, _notify_stream_progress
from galgame2voice.database import crud
from galgame2voice.database.models import MessageResponse, ReplyLineRecord, decode_lines
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import (
    ChatRequest,
    chat_stream_endpoint,
    get_turn_reply,
    set_chat_service,
    sse_event_formatter,
)
from galgame2voice.services.chat_pipelines import turn_ownership
from galgame2voice.services.chat_pipelines.line_scanner import FX, MOTIONS, MOVES
from galgame2voice.services.chat_pipelines.stream_coordinator import StreamCoordinator
from galgame2voice.services.chat_pipelines.turn_ownership import _turn_lock
from galgame2voice.services.chat_service import ChatService, SseKeepAlive
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils.error_diagnostics import StreamTruncatedError
from galgame2voice.utils.sse import format_sse_frame
from scripts import package_release

CONTRACT_PATH = Path(__file__).resolve().parent / "contracts" / "sse_turn_reply_v1.json"


def load_contract() -> dict[str, Any]:
    return json.loads(CONTRACT_PATH.read_text(encoding="utf-8"))


def parse_sse_frame(frame: str) -> dict[str, Any]:
    """Parse a serialized SSE frame back into an ``{"event": ..., "data": ...}`` dict."""
    if not isinstance(frame, str) or not frame.strip():
        raise ValueError("Empty SSE frame")
    event_type = "message"
    data_lines: list[str] = []
    for raw_line in frame.splitlines():
        if raw_line.startswith("event:"):
            event_type = raw_line[6:].strip()
        elif raw_line.startswith("data:"):
            data_lines.append(raw_line[5:].strip())
    if not data_lines:
        raise ValueError(f"SSE frame missing data field: {frame!r}")
    data_str = "\n".join(data_lines)
    return {
        "event": event_type,
        "data": json.loads(data_str),
    }


def _iter_sse_samples(node: Any, prefix: str = "") -> list[tuple[str, dict[str, Any]]]:
    found: list[tuple[str, dict[str, Any]]] = []
    if isinstance(node, dict):
        if isinstance(node.get("event"), str) and isinstance(node.get("data"), dict):
            found.append((prefix, {"event": node["event"], "data": node["data"]}))
        for key, value in node.items():
            if key in ("event", "data", "expected"):
                continue
            child_prefix = f"{prefix}.{key}" if prefix else key
            found.extend(_iter_sse_samples(value, child_prefix))
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            found.extend(_iter_sse_samples(item, f"{prefix}[{idx}]"))
    return found


def _is_nonneg_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0.0


def _assert_telemetry_matches_contract(
    actual: dict[str, Any],
    expected: dict[str, Any],
    *,
    expect_voiced: bool,
) -> None:
    assert set(actual.keys()) == set(expected.keys())
    assert actual["turn_id"] == expected["turn_id"]
    assert _is_nonneg_number(actual["t0_start_s"])
    assert _is_nonneg_number(actual["t1_ttft_ms"])
    assert _is_nonneg_number(actual["t2_first_sentence_ms"])
    assert actual["t4_upstream_first_byte_ms"] is None
    assert actual["t6_frontend_delivered_ms"] is None
    assert actual["t7_playback_ms"] is None
    for key in ("cache_hits", "cache_misses", "cached_chunks", "generated_chunks", "cache_hit_rate", "chunk_count"):
        assert actual[key] == expected[key], key
    if expect_voiced:
        for key in (
            "t3_tts_dispatch_ms",
            "t5_app_ttfa_ms",
            "tts_infer_done_ms",
            "first_tts_queue_wait_ms",
            "first_tts_synth_ms",
        ):
            assert _is_nonneg_number(actual[key]), f"{key}={actual[key]!r}"
        assert actual["first_tts_cached"] is expected["first_tts_cached"]
        assert isinstance(actual["passed_target"], bool)
    else:
        if expected["t3_tts_dispatch_ms"] is None:
            assert actual["t3_tts_dispatch_ms"] is None
        for key in (
            "t5_app_ttfa_ms",
            "tts_infer_done_ms",
            "first_tts_queue_wait_ms",
            "first_tts_synth_ms",
            "first_tts_cached",
            "passed_target",
        ):
            assert actual[key] is None, f"{key}={actual[key]!r}"


async def _init_contract_user_turn(db_path: Path, session_id: str = "sess_contract_1", user_msg_id: int = 101) -> MessageResponse:
    await init_db(db_path)
    async with get_db(db_path) as conn:
        await crud.get_or_create_session(conn, session_id)
        await conn.execute(
            "INSERT INTO messages (id, session_id, role, content_chinese) VALUES (?, ?, 'user', '早安');",
            (user_msg_id, session_id),
        )
        await conn.commit()
        cur = await conn.execute("SELECT * FROM messages WHERE id = ?;", (user_msg_id,))
        user_row = await cur.fetchone()
        return MessageResponse(**dict(user_row))


def test_contract_schema_version_and_release_packaging():
    contract = load_contract()
    assert contract["schema_version"] == "sse_turn_reply_v1"
    assert package_release.should_include(Path("tests/contracts/sse_turn_reply_v1.json")) is True
    event_types = {sample["event"] for sample in contract["sse_events"].values()}
    assert event_types == {
        "turn_started",
        "progress",
        "text",
        "line",
        "voice_job",
        "audio_chunk",
        "audio_chunk_error",
        "line_audio",
        "done",
        "error",
    }
    voiced_tel = contract["sse_events"]["done_complete"]["data"]["telemetry"]
    cached_tel = contract["sse_events"]["done_voiced_cached"]["data"]["telemetry"]
    no_voice_tel = contract["sse_events"]["done_no_voice"]["data"]["telemetry"]
    assert _is_nonneg_number(voiced_tel["first_tts_queue_wait_ms"])
    assert _is_nonneg_number(voiced_tel["first_tts_synth_ms"])
    assert voiced_tel["first_tts_cached"] is False
    assert _is_nonneg_number(cached_tel["first_tts_queue_wait_ms"])
    assert _is_nonneg_number(cached_tel["first_tts_synth_ms"])
    assert cached_tel["first_tts_cached"] is True
    assert no_voice_tel["first_tts_queue_wait_ms"] is None
    assert no_voice_tel["first_tts_synth_ms"] is None
    assert no_voice_tel["first_tts_cached"] is None


async def test_sse_events_and_edge_cases_roundtrip_through_real_formatter():
    contract = load_contract()
    samples = (
        _iter_sse_samples(contract["sse_events"], "sse_events")
        + _iter_sse_samples(contract["edge_cases"], "edge_cases")
    )
    assert len(samples) >= 35
    for name, sample in samples:
        frame = format_sse_frame(sample)
        assert frame.startswith(f"event: {sample['event']}\ndata: "), f"Invalid frame prefix for {name}"
        assert frame.endswith("\n\n"), f"Frame must end with double newline for {name}"
        roundtripped = parse_sse_frame(frame)
        assert roundtripped == sample, f"Roundtrip mismatch for {name}"
    async def _event_source():
        for sample in contract["sse_events"].values():
            yield sample
    formatted_frames = [frame async for frame in sse_event_formatter(_event_source())]
    assert [parse_sse_frame(f) for f in formatted_frames] == list(contract["sse_events"].values())


def test_done_lines_and_persisted_message_validate_against_pydantic_models():
    contract = load_contract()
    done_complete_lines = contract["sse_events"]["done_complete"]["data"]["lines"]
    done_voiced_cached_lines = contract["sse_events"]["done_voiced_cached"]["data"]["lines"]
    done_no_voice_lines = contract["sse_events"]["done_no_voice"]["data"]["lines"]
    done_truncated_lines = contract["sse_events"]["done_truncated"]["data"]["lines"]
    done_story_lines = contract["sse_events"]["done_with_story_and_choices"]["data"]["lines"]
    for line in done_complete_lines + done_voiced_cached_lines + done_no_voice_lines + done_truncated_lines + done_story_lines:
        assert ReplyLineRecord.model_validate(line).model_dump(exclude_unset=True) == line
    assert decode_lines(done_complete_lines) == done_complete_lines
    assert decode_lines(json.dumps(done_complete_lines, ensure_ascii=False)) == done_complete_lines
    assert decode_lines(done_voiced_cached_lines) == done_voiced_cached_lines
    assert decode_lines(done_no_voice_lines) == done_no_voice_lines
    assert decode_lines(done_truncated_lines) == done_truncated_lines
    persisted_sample = contract["persisted_assistant_message"]
    assert MessageResponse.model_validate(persisted_sample).model_dump() == persisted_sample


async def test_real_stream_coordinator_emits_contract_matching_events(tmp_path):
    contract = load_contract()
    ev = contract["sse_events"]
    db_path = tmp_path / "coordinator_contract.db"
    user_msg = await _init_contract_user_turn(db_path)
    wav_path = tmp_path / "contract_0.wav"
    wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")
    release_line2_tts = asyncio.Event()

    async def synthesize_to_file(sentence: str, **kwargs: Any):
        if sentence == "おはよう。":
            return "/audio/cache/contract_0.wav", wav_path, {}
        await asyncio.wait_for(release_line2_tts.wait(), timeout=5.0)
        raise RuntimeError("GPT-SoVITS timeout")

    tts_service = SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize_to_file))
    line0 = {
        "zh": "早安。",
        "ja": "おはよう。",
        "emotion": "happy",
        "act": {"face": "smile", "motion": "nod", "blush": False, "fx": None},
    }
    line1 = {"zh": "（轻轻挥手）", "ja": "", "emotion": "gentle", "act": {"motion": None, "blush": False, "fx": None}}
    line2 = {
        "zh": "听得到吗？",
        "ja": "聞こえる？",
        "emotion": "cool",
        "act": {"motion": None, "blush": False, "fx": "question"},
    }

    async def stream_tokens(*args: Any, **kwargs: Any):
        yield "<think>整理问候语"
        yield f'</think>{{"lines":[{json.dumps(line0, ensure_ascii=False)},'
        yield f"{json.dumps(line1, ensure_ascii=False)},{json.dumps(line2, ensure_ascii=False)}]}}"

    acting_menu = {"faces": ["smile"], "poses": [], "blush": True, "motions": list(MOTIONS), "moves": list(MOVES), "fx": list(FX)}
    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=stream_tokens, api_key="synthetic"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="早安",
        user_msg=user_msg,
        tts_service=tts_service,
        db_path=str(db_path),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
        acting_menu=acting_menu,
        on_voice_tail=release_line2_tts.set,
    )
    events = [event async for event in coordinator]
    assert events[0] == ev["turn_started"]
    assert [e for e in events if e["event"] == "progress"] == [
        ev["progress_thinking"],
        ev["progress_voice"],
    ]
    assert [e for e in events if e["event"] == "text"] == [
        ev["text_delta_0"],
        ev["text_delta_1"],
    ]
    emitted_lines = [e for e in events if e["event"] == "line"]
    expected_lines = [ev["line_0"], ev["line_1"], ev["line_2"]]
    assert len(emitted_lines) == len(expected_lines)
    for actual_line, expected_line in zip(emitted_lines, expected_lines, strict=True):
        for key in ("index", "zh", "ja"):
            assert actual_line["data"][key] == expected_line["data"][key], key
        assert actual_line["data"]["act"] == {
            k: v for k, v in expected_line["data"]["act"].items() if v != ""
        }
    assert [e for e in events if e["event"] == "voice_job"] == [
        ev["voice_job_0_started"],
        ev["voice_job_0_finished"],
        ev["voice_job_2_started"],
        ev["voice_job_2_finished"],
    ]
    audio_chunks = [e for e in events if e["event"] == "audio_chunk"]
    assert len(audio_chunks) == 1
    for key in ("index", "line", "sentence", "audio_url", "emotion"):
        assert audio_chunks[0]["data"][key] == ev["audio_chunk_0"]["data"][key]
    assert [e for e in events if e["event"] == "audio_chunk_error"] == [ev["audio_chunk_error_2"]]
    assert [e for e in events if e["event"] == "line_audio"] == [
        ev["line_audio_ready"],
        ev["line_audio_skipped"],
        ev["line_audio_failed"],
    ]
    done_event = events[-1]
    expected_done = ev["done_complete"]["data"]
    assert done_event["event"] == "done"
    for key in ("chinese", "japanese", "audio_url", "total_audio_url", "chunks"):
        assert done_event["data"][key] == expected_done[key], key
    assert done_event["data"]["truncated"] is False
    assert done_event["data"]["message_id"] == expected_done["message_id"] == 102
    assert [line["audio"] for line in done_event["data"]["lines"]] == [line["audio"] for line in expected_done["lines"]]
    assert isinstance(done_event["data"]["latency_ms"], int) and done_event["data"]["latency_ms"] >= 0
    _assert_telemetry_matches_contract(
        done_event["data"]["telemetry"],
        expected_done["telemetry"],
        expect_voiced=True,
    )


async def test_real_stream_coordinator_emits_done_telemetry_for_cached_and_no_voice_turns(tmp_path):
    contract = load_contract()
    ev = contract["sse_events"]
    acting_menu = {"faces": ["smile"], "poses": [], "blush": True, "motions": list(MOTIONS), "moves": list(MOVES), "fx": list(FX)}

    # 1. Voiced cache hit -> first_tts_cached is True and queue/synth timings are non-negative numbers.
    cached_db = tmp_path / "cached_contract.db"
    cached_user = await _init_contract_user_turn(cached_db)
    wav_path = tmp_path / "contract_0.wav"
    wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

    async def synthesize_cached(sentence: str, options: dict[str, Any] | None = None, **kwargs: Any):
        if isinstance(options, dict) and isinstance(options.get("_cache_outcome"), dict):
            options["_cache_outcome"]["cached"] = True
        return "/audio/cache/contract_0.wav", wav_path, {}

    async def cached_tokens(*args: Any, **kwargs: Any):
        yield json.dumps(
            {
                "lines": [
                    {
                        "zh": "早安。",
                        "ja": "おはよう。",
                        "emotion": "happy",
                        "act": {"face": "smile", "motion": "nod", "blush": False, "fx": None},
                    }
                ]
            },
            ensure_ascii=False,
        )

    cached_coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=cached_tokens, api_key="synthetic"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="早安",
        user_msg=cached_user,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=synthesize_cached)),
        db_path=str(cached_db),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
        acting_menu=acting_menu,
    )
    cached_events = [e async for e in cached_coord]
    cached_done = cached_events[-1]
    expected_cached = ev["done_voiced_cached"]["data"]
    assert cached_done["event"] == "done"
    for key in ("chinese", "japanese", "audio_url", "total_audio_url", "chunks", "lines"):
        assert cached_done["data"][key] == expected_cached[key], key
    _assert_telemetry_matches_contract(
        cached_done["data"]["telemetry"],
        expected_cached["telemetry"],
        expect_voiced=True,
    )

    # 2. Silent no-voice turn -> granular TTS telemetry fields are strictly None.
    silent_db = tmp_path / "silent_contract.db"
    silent_user = await _init_contract_user_turn(silent_db)

    async def silent_tokens(*args: Any, **kwargs: Any):
        yield json.dumps(
            {"lines": [{"zh": "（轻轻挥手）", "ja": "", "emotion": "gentle", "act": {"motion": None, "blush": False, "fx": None}}]},
            ensure_ascii=False,
        )

    silent_tts = SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=AssertionError("silent line must not call TTS")))
    silent_coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=silent_tokens, api_key="synthetic"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="打个招呼",
        user_msg=silent_user,
        tts_service=silent_tts,
        db_path=str(silent_db),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
        acting_menu=acting_menu,
    )
    silent_events = [e async for e in silent_coord]
    assert silent_tts.synthesize_to_file.await_count == 0
    assert [e for e in silent_events if e["event"] in ("voice_job", "audio_chunk", "audio_chunk_error")] == []
    silent_done = silent_events[-1]
    expected_no_voice = ev["done_no_voice"]["data"]
    assert silent_done["event"] == "done"
    for key in ("chinese", "japanese", "audio_url", "total_audio_url", "chunks", "lines"):
        assert silent_done["data"][key] == expected_no_voice[key], key
    _assert_telemetry_matches_contract(
        silent_done["data"]["telemetry"],
        expected_no_voice["telemetry"],
        expect_voiced=False,
    )

    # 3. All-TTS-failed turn -> emits audio_chunk_error and still leaves granular telemetry strictly None.
    failed_db = tmp_path / "failed_tts_contract.db"
    failed_user = await _init_contract_user_turn(failed_db)

    async def failed_tokens(*args: Any, **kwargs: Any):
        yield json.dumps(
            {"lines": [{"zh": "听得到吗？", "ja": "聞こえる？", "emotion": "cool", "act": {"motion": None, "blush": False, "fx": "question"}}]},
            ensure_ascii=False,
        )

    failed_coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=failed_tokens, api_key="synthetic"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="测试语音失败",
        user_msg=failed_user,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock(side_effect=RuntimeError("GPT-SoVITS timeout"))),
        db_path=str(failed_db),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "serious"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
        acting_menu=acting_menu,
    )
    failed_events = [e async for e in failed_coord]
    assert [e for e in failed_events if e["event"] == "audio_chunk_error"] == [
        {
            "event": "audio_chunk_error",
            "data": {"index": 0, "line": 0, "sentence": "聞こえる？", "error": "GPT-SoVITS timeout"},
        }
    ]
    failed_tel = failed_events[-1]["data"]["telemetry"]
    assert set(failed_tel.keys()) == set(expected_no_voice["telemetry"].keys())
    assert failed_tel["t5_app_ttfa_ms"] is None
    assert failed_tel["first_tts_queue_wait_ms"] is None
    assert failed_tel["first_tts_synth_ms"] is None
    assert failed_tel["first_tts_cached"] is None


async def test_real_stream_coordinator_and_router_emit_error_queued_progress_and_headers(tmp_path, monkeypatch):
    contract = load_contract()
    ev = contract["sse_events"]
    acting_menu = {"faces": ["smile"], "poses": [], "blush": True, "motions": list(MOTIONS), "moves": list(MOVES), "fx": list(FX)}

    # 1. Empty reply -> exact error_empty_reply contract event.
    empty_db = tmp_path / "empty_error_contract.db"
    empty_user = await _init_contract_user_turn(empty_db)

    async def empty_tokens(*args: Any, **kwargs: Any):
        if False:
            yield ""

    empty_coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=empty_tokens, api_key="synthetic"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="空回复",
        user_msg=empty_user,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock()),
        db_path=str(empty_db),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        reply_format="lines",
        acting_menu=acting_menu,
    )
    empty_events = [e async for e in empty_coord]
    assert empty_events[-1] == ev["error_empty_reply"]

    # 2. StreamTruncatedError after line 0 -> holds error until line 0 audio settles, emits error_stream_truncated + truncated done.
    trunc_db = tmp_path / "trunc_error_contract.db"
    trunc_user = await _init_contract_user_turn(trunc_db)
    wav_path = tmp_path / "contract_0.wav"
    wav_path.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

    async def trunc_tokens(*args: Any, **kwargs: Any):
        line0 = {
            "zh": "早安。",
            "ja": "おはよう。",
            "emotion": "happy",
            "act": {"face": "smile", "motion": "nod", "blush": False, "fx": None},
        }
        yield f'{{"lines":[{json.dumps(line0, ensure_ascii=False)},'
        raise StreamTruncatedError()

    trunc_coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=trunc_tokens, api_key="synthetic"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="截断回复",
        user_msg=trunc_user,
        tts_service=SimpleNamespace(
            audio_dir=tmp_path,
            synthesize_to_file=AsyncMock(return_value=("/audio/cache/contract_0.wav", wav_path, {})),
        ),
        db_path=str(trunc_db),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
        reply_format="lines",
        acting_menu=acting_menu,
    )
    trunc_events = [e async for e in trunc_coord]
    error_idx = next(i for i, e in enumerate(trunc_events) if e["event"] == "error")
    line_audio_idx = next(i for i, e in enumerate(trunc_events) if e["event"] == "line_audio")
    assert line_audio_idx < error_idx, "held truncation error must wait for settled line_audio"
    assert trunc_events[error_idx] == ev["error_stream_truncated"]
    assert trunc_events[-1]["event"] == "done"
    assert trunc_events[-1]["data"]["truncated"] is True

    # 3. TurnUnavailableError when originating user row was deleted mid-turn -> exact error_turn_unavailable.
    gone_db = tmp_path / "gone_error_contract.db"
    gone_user = await _init_contract_user_turn(gone_db)

    async def deleting_tokens(*args: Any, **kwargs: Any):
        async with get_db(gone_db) as conn:
            await conn.execute("DELETE FROM messages WHERE id = 101;")
            await conn.commit()
        yield json.dumps({"lines": [{"zh": "（轻轻挥手）", "ja": "", "emotion": "gentle", "act": {}}]}, ensure_ascii=False)

    gone_coord = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=deleting_tokens, api_key="synthetic"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="中途清空",
        user_msg=gone_user,
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock()),
        db_path=str(gone_db),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        reply_format="lines",
        acting_menu=acting_menu,
    )
    gone_events = [e async for e in gone_coord]
    assert gone_events[-1] == ev["error_turn_unavailable"]

    # 4. progress_queued from real serialize_stream_turn when the session turn lock is busy.
    monkeypatch.setattr(turn_ownership, "_KEEPALIVE_SECONDS", 0.01)

    class _DummyTurnService:
        def __init__(self, path: Path) -> None:
            self.db_path = path

        @turn_ownership.serialize_stream_turn
        async def stream_chat(self, prompt: str, session_id: str = "default", **kwargs: Any):
            yield ev["done_no_voice"]

    queued_db = tmp_path / "queued_contract.db"
    dummy_svc = _DummyTurnService(queued_db)
    lock = _turn_lock(queued_db, "sess_contract_1")
    collected_queued: list[dict[str, Any]] = []
    async with lock:
        async def _consume_queued() -> None:
            async for event in dummy_svc.stream_chat("排队测试", session_id="sess_contract_1"):
                collected_queued.append(event)

        waiter = asyncio.create_task(_consume_queued())
        for _ in range(50):
            if collected_queued:
                break
            await asyncio.sleep(0.01)
        assert collected_queued and collected_queued[0] == ev["progress_queued"]
    await asyncio.wait_for(waiter, timeout=2.0)
    assert collected_queued[-1] == ev["done_no_voice"]

    # 5. /api/chat/stream advertises the exact progress-policy headers locked in contract["stream_headers"].
    async def _stub_stream_chat(**kwargs: Any):
        yield ev["done_no_voice"]

    set_chat_service(SimpleNamespace(stream_chat=_stub_stream_chat))
    resp = None
    try:
        resp = await chat_stream_endpoint(
            ChatRequest(prompt="早安", session_id="sess_contract_1"),
            request=None,  # type: ignore[arg-type]
        )
        for header_name, expected_val in contract["stream_headers"].items():
            assert resp.headers[header_name] == expected_val, header_name
    finally:
        if resp is not None:
            await resp.body_iterator.aclose()
        set_chat_service(None)


async def test_turn_reply_route_matches_all_contract_statuses(tmp_path, monkeypatch):
    contract = load_contract()
    expected_responses = contract["turn_reply_responses"]
    persisted_sample = contract["persisted_assistant_message"]
    db_path = tmp_path / "turn_reply_contract.db"
    await init_db(db_path)
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_path))
    set_chat_service(None)
    app = create_app()
    transport = ASGITransport(app=app)
    try:
        async with get_db(db_path) as conn:
            await crud.get_or_create_session(conn, "sess_contract_1")
            await conn.execute(
                "INSERT INTO messages (id, session_id, role, content_chinese) VALUES (101, 'sess_contract_1', 'user', '早安');"
            )
            await conn.commit()
        async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
            async def assert_turn_reply(status, user_message_id=101):
                assert await get_turn_reply(session_id="sess_contract_1", user_message_id=user_message_id) == expected_responses[status]
                resp = await client.get(
                    "/api/chat/turn-reply", params={"session_id": "sess_contract_1", "user_message_id": user_message_id},
                )
                assert resp.status_code == 200
                assert resp.json() == expected_responses[status]
            async with _turn_lock(db_path, "sess_contract_1"):
                await assert_turn_reply("pending")  # user message 101 exists, no assistant reply yet, its turn still runs
            await assert_turn_reply("unanswered")  # same rows, but no turn runs for the session (app closed mid-turn)
            await assert_turn_reply("gone", 999)
            # ready: one committed assistant reply (id=102) linked to user message 101
            columns = ("id", "session_id", "role", "content_chinese", "content_japanese", "audio_url", "latency_ms",
                       "lines_json", "reply_to_message_id", "created_at")
            values = [persisted_sample[c] for c in columns if c != "lines_json"]
            values.insert(columns.index("lines_json"), json.dumps(persisted_sample["lines"], ensure_ascii=False))
            async with get_db(db_path) as conn:
                await conn.execute(
                    f"INSERT INTO messages ({', '.join(columns)}) VALUES ({', '.join('?' * len(columns))});", values,
                )
                await conn.commit()
            await assert_turn_reply("ready")
            resp_history = await client.get("/api/chat/history", params={"session_id": "sess_contract_1", "limit": 100})
            assert resp_history.status_code == 200
            assert resp_history.json()["messages"][-1] == persisted_sample
            # ambiguous: a second assistant reply linked to the same user message
            async with get_db(db_path) as conn:
                await conn.execute(
                    "INSERT INTO messages (id, session_id, role, content_chinese, reply_to_message_id) "
                    "VALUES (103, 'sess_contract_1', 'assistant', '分叉回复', 101);"
                )
                await conn.commit()
            await assert_turn_reply("ambiguous")
            # 5. unavailable: database locked by exclusive transaction
            sync_conn = sqlite3.connect(str(db_path), timeout=0.0)
            try:
                sync_conn.execute("PRAGMA locking_mode = EXCLUSIVE;")
                sync_conn.execute("BEGIN EXCLUSIVE;")
                direct_unavailable = await asyncio.wait_for(
                    get_turn_reply(session_id="sess_contract_1", user_message_id=101),
                    timeout=2.0,
                )
                assert direct_unavailable == expected_responses["unavailable"]
                resp_unavailable = await asyncio.wait_for(
                    client.get(
                        "/api/chat/turn-reply",
                        params={"session_id": "sess_contract_1", "user_message_id": 101},
                    ),
                    timeout=2.0,
                )
                assert resp_unavailable.status_code == 200
                assert resp_unavailable.json() == expected_responses["unavailable"]
            finally:
                sync_conn.rollback()
                sync_conn.close()
    finally:
        set_chat_service(None)


async def test_sse_event_formatter_keep_alive_dict():
    async def dummy_gen():
        yield {"event": "text", "data": {"delta_chinese": "你好"}}
        yield SseKeepAlive()
        yield {"comment": ": keep-alive\n\n"}
        yield ": keep-alive\n\n"
        yield {"event": "done", "data": {"truncated": False}}
    formatted = [chunk async for chunk in sse_event_formatter(dummy_gen())]
    assert len(formatted) == 5
    assert formatted[0] == 'event: text\ndata: {"delta_chinese": "你好"}\n\n'
    assert formatted[1:4] == [': keep-alive\n\n'] * 3
    assert 'event: done' in formatted[4]


class MockPausingLLMAdapter(BaseLLMAdapter):
    """Adapter that pauses mid-stream to trigger SSE keep-alive heartbeats."""

    def __init__(self, pause_seconds: float = 0.6):
        super().__init__(api_key="sk-mock-pause", base_url="http://mock-pause")
        self.pause_seconds = pause_seconds
        self.paused_event = asyncio.Event()

    async def chat(self, messages: List[ChatMessage], model: str, **kwargs: Any) -> LLMResponse:
        return LLMResponse(content='{"chinese": "你好", "japanese": "こんにちは"}')

    async def stream_chat(self, messages: List[ChatMessage], model: str, **kwargs: Any) -> AsyncIterator[str]:
        yield '{"chinese": "你好", "japanese": "'
        self.paused_event.set()
        await asyncio.sleep(self.pause_seconds)
        yield 'こんにちは！"}'

    async def test_connection(self, model: Optional[str] = None) -> TestResult:
        return TestResult(success=True, message="OK", latency_ms=1.0)

    async def list_models(self) -> List[str]:
        return ["mock-pause-model"]


class TestR3SseKeepAlive:
    """Verifies W3C SSE keep-alive comment frames (: keep-alive\\n\\n) on silence."""

    async def test_r3_sse_keep_alive_on_queue_silence(self, temp_db_path, mock_gpt_sovits, monkeypatch):
        """Verifies stream_chat emits SseKeepAlive with ': keep-alive\\n\\n' on silence."""
        client = GptSovitsClient(server=mock_gpt_sovits)
        tts_service = TtsService(client=client, db_path=temp_db_path)
        chat_service = ChatService(tts_service=tts_service, db_path=temp_db_path)
        adapter = MockPausingLLMAdapter(pause_seconds=0.8)
        async def _mock_adapter_getter(conn=None, provider_id=None):
            return adapter, "mock-pause-model", "mock-prov"
        chat_service._get_active_llm_adapter = _mock_adapter_getter
        # Accelerate monotonic time during pause so queue timeout (0.5s) triggers >= 5.0s jump
        real_monotonic = time.monotonic
        time_offset = 0.0
        def accelerated_monotonic():
            return real_monotonic() + time_offset
        monkeypatch.setattr(time, "monotonic", accelerated_monotonic)
        # Task to shift virtual clock during queue silence after the first token is consumed
        async def _shift_clock():
            await adapter.paused_event.wait()
            await asyncio.sleep(0.05)
            nonlocal time_offset
            time_offset = 6.0
        shift_task = asyncio.create_task(_shift_clock())
        try:
            # 1. Test stream_chat yields SseKeepAlive frame
            events = []
            async for ev in chat_service.stream_chat(prompt="测试保活心跳", session_id="ka_sess_1"):
                events.append(ev)
            keep_alive_events = [ev for ev in events if isinstance(ev, SseKeepAlive) or ev == ": keep-alive\n\n"]
            assert len(keep_alive_events) >= 1, "stream_chat must yield SseKeepAlive frame during silence"
            assert keep_alive_events[0].get("comment") == ": keep-alive\n\n"
        finally:
            if not shift_task.done():
                shift_task.cancel()
            await asyncio.gather(shift_task, return_exceptions=True)


@pytest.mark.parametrize("style", ["think_tag", "reasoning_field", "no_thinking"])
async def test_done_telemetry_says_how_long_the_model_thought_first(tmp_path, style):
    """The page offers to turn thinking down when it is what the player waited for."""
    reply = json.dumps({"lines": [{"zh": "（挥手）", "ja": "", "emotion": "gentle"}]}, ensure_ascii=False)

    async def tokens(*args: Any, **kwargs: Any):
        if style == "think_tag":
            yield "<think>让我想想"
            await asyncio.sleep(0.1)
            yield "</think>"
        elif style == "reasoning_field":
            _notify_stream_progress({"choices": [{"delta": {"reasoning_content": "让我想想"}}]})
            await asyncio.sleep(0.1)
        yield reply

    db = tmp_path / "thinking.db"
    coordinator = StreamCoordinator(
        adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic", reasoning_effort="low"),
        messages=[],
        model_name="contract-test-model",
        actual_provider_id="custom",
        session_id="sess_contract_1",
        prompt="打个招呼",
        user_msg=await _init_contract_user_turn(db),
        tts_service=SimpleNamespace(audio_dir=tmp_path, synthesize_to_file=AsyncMock()),
        db_path=str(db),
        metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
        affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "gentle"})),
        concat_wav_fn=lambda *args: True,
        reply_format="lines",
    )
    telemetry = [e async for e in coordinator][-1]["data"]["telemetry"]
    assert telemetry["reasoning_effort"] == "low"
    if style == "no_thinking":
        assert telemetry["llm_thinking_ms"] is None
    else:
        # asyncio's clock ticks every ~15.6 ms on Windows, so a 100 ms sleep may end a tick or two early.
        assert 60 <= telemetry["llm_thinking_ms"] <= telemetry["t1_ttft_ms"]
