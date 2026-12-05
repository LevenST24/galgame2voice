"""End-to-end turn reply and line audio repair roundtrip test.

Verifies the business contract across real HTTP endpoints, SQLite storage,
and browser state transitions:
  stop -> pending -> release -> ready -> unique repair POST -> persisted true
  -> history reload -> valid RIFF/WAVE audio GET.
"""

import asyncio
from contextlib import AsyncExitStack
import io
import json
import socket
from types import SimpleNamespace
from unittest.mock import AsyncMock
import wave

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
import httpx
import pytest
import uvicorn

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.routers import chat, voice
from galgame2voice.routers.chat import get_chat_service, set_chat_service
from galgame2voice.services.audio_artifacts import REPAIR_AUDIO_PREFIX
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_scheduler import TtsScheduler
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.voice_manager import get_voice_manager, set_voice_manager

SESSION_ID = "turn_roundtrip_test"
ALL_COLUMNS = """
    SELECT id, session_id, role, content_chinese, content_japanese, audio_url, latency_ms, lines_json, reply_to_message_id
    FROM messages WHERE session_id = ? ORDER BY id ASC
"""


def create_pcm_wav(amplitude=100, duration_seconds=4.0):
    output = io.BytesIO()
    with wave.open(output, "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(8000)
        wav_file.writeframes(amplitude.to_bytes(2, "little", signed=True) * int(8000 * duration_seconds))
    return output.getvalue()


async def _all_rows(db_file):
    async with get_db(str(db_file)) as conn:
        return [dict(r) for r in await (await conn.execute(ALL_COLUMNS, (SESSION_ID,))).fetchall()]


async def _seed(db_file, ref_wav):
    """A voice profile and 202 alternating historical messages."""
    async with get_db(str(db_file)) as conn:
        profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="测试音色", gpt_weights_path="models/synthetic.ckpt", sovits_weights_path="models/synthetic.pth",
            ref_audio_path=str(ref_wav), prompt_text="こんにちは", prompt_lang="ja",
        ))
        await crud.set_active_voice_profile(conn, profile.id)
        await crud.upsert_session(conn, session_id=SESSION_ID, title="端到端轮次会话", voice_profile_id=profile.id,
                                  settings_json=json.dumps({"voiceProfileId": profile.id}), update_voice_binding=True)
        for i in range(1, 203):
            role = "user" if i % 2 == 1 else "assistant"
            lines = None if role == "user" else [{
                "index": 0, "zh": f"历史中文{i}。", "ja": f"歴史日本語{i}。", "emotion": "neutral", "act": {},
                "audio": {"status": "ready", "voice_profile_id": profile.id, "voice_name": "测试音色",
                          "generated_at": 1000000 + i,
                          "chunks": [{"index": 0, "line": 0, "audio_url": f"/audio/hist_{i}.wav", "sentence": f"歴史日本語{i}。"}]},
            }]
            await crud.add_message(conn, MessageCreate(
                session_id=SESSION_ID, role=role, content_chinese=f"历史中文{i}。",
                content_japanese=f"歴史日本語{i}。" if role == "assistant" else "", lines=lines,
            ))
    return profile


async def _run_node_driver(port):
    proc = await asyncio.create_subprocess_exec(
        "node", "tests/helpers/turn_reply_roundtrip.mjs", str(port), SESSION_ID,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    comm_task = asyncio.create_task(proc.communicate())
    try:
        try:
            stdout_bytes, stderr_bytes = await asyncio.wait_for(asyncio.shield(comm_task), timeout=45.0)
        except asyncio.TimeoutError:
            proc.kill()
            stdout_bytes, stderr_bytes = await comm_task
            raise RuntimeError(f"Node driver timed out after 45s.\nSTDOUT:\n{stdout_bytes.decode(errors='replace')}"
                               f"\nSTDERR:\n{stderr_bytes.decode(errors='replace')}") from None
    finally:
        if proc.returncode is None:
            proc.kill()
            await asyncio.wait_for(proc.wait(), timeout=5.0)
    stdout_text = stdout_bytes.decode("utf-8", errors="replace")
    stderr_text = stderr_bytes.decode("utf-8", errors="replace")
    node_result = next((json.loads(line.removeprefix("__ROUNDTRIP_RESULT__")) for line in stdout_text.splitlines()
                        if line.startswith("__ROUNDTRIP_RESULT__")), None)
    assert node_result is not None, f"Node driver did not emit result JSON.\nSTDERR:\n{stderr_text}\nSTDOUT:\n{stdout_text}"
    return node_result, stderr_text


async def test_turn_reply_repair_roundtrip_business_contract(tmp_path, monkeypatch):
    db_file, audio_dir, cache_dir = tmp_path / "roundtrip.db", tmp_path / "audio", tmp_path / "cache"
    audio_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_file))
    get_settings.cache_clear()
    await init_db(str(db_file))
    ref_wav = tmp_path / "ref.wav"
    ref_wav.write_bytes(create_pcm_wav(100))
    profile = await _seed(db_file, ref_wav)
    baseline_rows = await _all_rows(db_file)
    assert len(baseline_rows) == 202

    cleanup_started, release_cleanup, stream_hang, chat_tts_hang = (asyncio.Event() for _ in range(4))

    async def fake_stream_tokens(*args, **kwargs):
        try:
            # Legal lines format so line_scanner immediately parses and emits line 0
            first_line = {"zh": "第一句中文回复。", "ja": "最初の日本語返答です。", "emotion": "neutral", "act": {}}
            yield '{"lines": [' + json.dumps(first_line, ensure_ascii=False) + "\n"
            await asyncio.wait_for(stream_hang.wait(), timeout=10.0)
        finally:
            cleanup_started.set()
            await asyncio.wait_for(release_cleanup.wait(), timeout=10.0)

    async def fake_engine_synthesize(text, options=None):
        options = options or {}
        # Chat stream generation keeps the voice pending until cancelled.
        if options.get("_priority", 1) > 0 and options.get("filename_prefix") != REPAIR_AUDIO_PREFIX:
            await asyncio.wait_for(chat_tts_hang.wait(), timeout=10.0)
        return create_pcm_wav(200)

    async with AsyncExitStack() as stack:
        chat_tts_scheduler = TtsScheduler()
        stack.push_async_callback(chat_tts_scheduler.aclose)
        chat_tts_cache = TtsCacheManager(cache_dir=cache_dir, db_path=str(db_file))
        stack.push_async_callback(chat_tts_cache.aclose)
        for target in ("tts_service", "chat_pipelines.stream_coordinator", "tts_scheduler"):
            monkeypatch.setattr(f"galgame2voice.services.{target}.get_tts_scheduler", lambda: chat_tts_scheduler)
        engine = SimpleNamespace(calls=[], current_refer_audio=None, current_gpt_weights=None,
                                 current_sovits_weights=None, synthesize=fake_engine_synthesize)
        tts_service = TtsService(client=engine, audio_dir=audio_dir, cache_manager=chat_tts_cache, db_path=str(db_file))
        chat_service = ChatService(db_path=str(db_file), tts_service=tts_service)
        stack.push_async_callback(chat_service.aclose)
        chat_service._get_active_llm_adapter = AsyncMock(return_value=(
            SimpleNamespace(stream_chat=fake_stream_tokens, api_key="synthetic"), "test-model", "custom"))
        chat_service._extract_memory_safe = AsyncMock()
        manager = SimpleNamespace(
            tts_service=tts_service, switch_lock=asyncio.Lock(), is_active_profile=lambda prof, force=False: True,
            switch_profile=AsyncMock(return_value=True), switching_profile_id=None, current_profile=profile,
            get_profile=AsyncMock(return_value=profile),
        )
        set_voice_manager(manager)
        stack.callback(set_voice_manager, None)

        app = FastAPI()
        app.include_router(chat.router)
        app.include_router(voice.router)
        app.mount("/audio", StaticFiles(directory=str(audio_dir)), name="audio")
        app.dependency_overrides[get_voice_manager] = lambda: manager
        app.dependency_overrides[get_chat_service] = lambda: chat_service
        set_chat_service(chat_service)
        stack.callback(set_chat_service, None)

        @app.post("/__test/release-cleanup")
        async def release_cleanup_route():
            release_cleanup.set()
            return {"released": True}

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        stack.callback(sock.close)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(config=uvicorn.Config(app=app, host="127.0.0.1", port=port, log_level="warning"))
        server_task = asyncio.create_task(server.serve(sockets=[sock]))

        async def stop_server():
            server.should_exit = True
            await asyncio.wait_for(server_task, timeout=3.0)

        stack.push_async_callback(stop_server)
        for _ in range(50):
            if server.started:
                break
            await asyncio.sleep(0.05)
        assert server.started, "Uvicorn server failed to start within 2.5s"

        # Unwound first: no stream or synthesis may keep the server from stopping.
        stack.callback(lambda: [event.set() for event in (release_cleanup, stream_hang, chat_tts_hang)])
        node_result, stderr_text = await _run_node_driver(port)

        all_messages = await _all_rows(db_file)
        if len(all_messages) != 204:
            # Seen twice on CI (203 rows); report which rows exist and what the driver saw.
            new_rows = [(r["id"], r["role"], r["reply_to_message_id"]) for r in all_messages if r["id"] > 202]
            pytest.fail(f"Expected 204 messages in DB, got {len(all_messages)}; rows after the baseline: {new_rows}; "
                        f"driver result: {node_result}; driver log tail: {stderr_text[-3000:]}")
        # Historical messages 1..202 are unchanged in every column.
        for i in range(202):
            assert all_messages[i] == baseline_rows[i], f"Historical message {i + 1} changed from baseline"
        user_row, assistant_row = all_messages[202], all_messages[203]
        assert (user_row["id"], user_row["role"], user_row["content_chinese"]) == (203, "user", "测试提问")
        assert (assistant_row["id"], assistant_row["role"], assistant_row["reply_to_message_id"]) == (204, "assistant", 203)
        db_lines = json.loads(assistant_row["lines_json"] or "[]")
        assert len(db_lines) >= 1
        db_audio_url = db_lines[0]["audio"]["chunks"][0]["audio_url"]
        assert db_audio_url.startswith("/audio/repair_")
        audio_filepath = audio_dir / db_audio_url.removeprefix("/audio/")
        assert audio_filepath.exists(), f"Audio file {audio_filepath} does not exist on disk"
        assert audio_filepath.stat().st_size > 44, "Audio file is too small to be a valid WAV"

        # Green release chain
        assert node_result["oldNullPostBranchTaken"] is False, "Candidate incorrectly executed old null POST fallback"
        assert node_result["repairPostCount"] == 1, f"Expected exactly 1 repair POST, got {node_result['repairPostCount']}"
        assert node_result["releaseCleanupCalled"] is True, "release-cleanup was not triggered"
        events_order = node_result["eventsOrder"]
        chain = ["stop", "pending", "release", "ready", "repair_post", "persisted_true"]
        for step in chain:
            assert step in events_order
        indexes = [events_order.index(step) for step in chain]
        assert indexes == sorted(indexes) and len(set(indexes)) == len(indexes), f"Release chain sequence mismatch: {events_order}"

        turn_events = node_result["turnReplyEvents"]
        pending_event = next((e for e in turn_events if e.get("status") == "pending"), None)
        ready_event = next((e for e in turn_events if e.get("status") == "ready"), None)
        assert pending_event is not None, f"No pending status event found in {turn_events}"
        assert ready_event is not None, f"No ready status event found in {turn_events}"
        for event in (pending_event, ready_event):
            assert (event["session_id"], event["user_message_id"]) == (SESSION_ID, 203)

        # Same reply after a refresh
        assert node_result["initialLoadedCount"] == 100
        assert len(node_result["historyCalls"]) == 2, f"Expected 2 history calls, got {node_result['historyCalls']}"
        assert all("limit=100" in url for url in node_result["historyCalls"]), "History calls did not include limit=100"
        reloaded_id = node_result["reloadedServerMessageId"]
        assert isinstance(reloaded_id, int) and reloaded_id > 0, (
            f"reloadedServerMessageId must be a positive integer without fallback, got: {reloaded_id} "
            f"(diagnostic: {node_result.get('diagnosticMsgId')})")
        assert ready_event["message_id"] == node_result["repairRequestMessageId"] == assistant_row["id"] == reloaded_id == 204
        assert node_result["repairAudioUrl"] == node_result["reloadedAudioUrl"] == db_audio_url
        assert not node_result["audioLostAfterReload"]
        assert node_result["audioGetStatus"] == 200
        assert node_result["audioIsRiffWave"] is True
        async with httpx.AsyncClient() as http_client:
            wav_resp = await http_client.get(f"http://127.0.0.1:{port}{db_audio_url}")
        assert wav_resp.status_code == 200
        assert wav_resp.content.startswith(b"RIFF") and b"WAVE" in wav_resp.content[:12]
