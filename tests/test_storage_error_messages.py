"""Storage and database write failures explain themselves in Chinese and never leak secrets."""

import errno
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import aiosqlite
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers.chat import sse_event_formatter
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils.logger import (
    DATABASE_BUSY_MESSAGE,
    DISK_FULL_MESSAGE,
    NO_WRITE_PERMISSION_MESSAGE,
    describe_database_write_error,
    sanitize_error_detail,
)

from tests.test_line_audio_regeneration import repair  # noqa: F401

VOICE_PAYLOAD = {
    "name": "音色", "gpt_weights_path": "weights/a.ckpt", "sovits_weights_path": "weights/a.pth",
    "ref_audio_path": "audio/a.wav", "prompt_text": "こんにちは",
}


@pytest.fixture
async def app_client(isolate_test_database):
    await init_db(isolate_test_database)
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        yield client


def _locked(message="database is locked"):
    return AsyncMock(side_effect=sqlite3.OperationalError(message))


@pytest.mark.parametrize("exc", [
    OSError(errno.ENOSPC, "No space left on device"),
    sqlite3.OperationalError("database or disk is full"),
    "[Errno 28] No space left on device",
    "[Errno 28] 设备上没有空间",
    "There is not enough space on the disk",
    "[WinError 112] 磁盘空间不足。",
    "[WinError 39] 磁盘已满。",
    "[WinError 39] The disk is full.",
    OSError(None, "There is not enough space on the disk", None, 112),
    OSError(None, "The disk is full", None, 39),
])
def test_disk_full_is_described_in_chinese(exc):
    assert "磁盘空间不足" in sanitize_error_detail(exc)


@pytest.mark.parametrize("exc", [
    OSError(errno.EROFS, "Read-only file system"),
    sqlite3.OperationalError("attempt to write a readonly database"),
    "[Errno 30] Read-only file system",
    "[Errno 30] 只读文件系统",
])
def test_read_only_is_described_in_chinese(exc):
    assert "只读" in sanitize_error_detail(exc)


def test_storage_error_keeps_sanitized_original_and_is_idempotent():
    detail = sanitize_error_detail("No space left on device, api_key=abcdef123456")
    assert "磁盘空间不足" in detail and "（No space left on device" in detail
    assert "abcdef123456" not in detail
    once = sanitize_error_detail(OSError(errno.ENOSPC, "No space left on device"))
    assert sanitize_error_detail(once) == once


def test_other_errors_are_unchanged():
    assert sanitize_error_detail(ValueError("boom")) == "boom"
    assert sanitize_error_detail(PermissionError(13, "Permission denied")) == str(PermissionError(13, "Permission denied"))
    for text in ("[WinError 32] The process cannot access the file because it is being used by another process.",
                 "[Errno 13] Permission denied"):
        assert sanitize_error_detail(text) == text


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (sqlite3.OperationalError("database is locked"), DATABASE_BUSY_MESSAGE),
        (sqlite3.OperationalError("unable to open database file"), NO_WRITE_PERMISSION_MESSAGE),
        (PermissionError(errno.EACCES, "Permission denied"), NO_WRITE_PERMISSION_MESSAGE),
        (OSError(errno.ENOSPC, "No space left on device"), DISK_FULL_MESSAGE),
        (sqlite3.OperationalError("no such column: foo"), None),
        (ValueError("database is locked"), None),
        (ValueError("no space left on device"), None),
    ],
)
def test_describe_database_write_error(exc, expected):
    assert describe_database_write_error(exc) == expected


@pytest.mark.parametrize("winerror", [32, 33])
def test_windows_file_in_use_permission_error_is_not_reported_as_no_permission(winerror):
    exc = PermissionError(13, "The process cannot access the file")
    exc.winerror = winerror
    msg = describe_database_write_error(exc)
    assert msg is not None and "被其他程序占用" in msg
    assert describe_database_write_error(PermissionError(13, "Permission denied")) == NO_WRITE_PERMISSION_MESSAGE


@pytest.mark.parametrize(("attr", "message", "method", "url", "body", "status", "detail"), [
    ("update_settings", "database is locked", "post", "/api/config", {"audio_retention_minutes": 60}, 503, DATABASE_BUSY_MESSAGE),
    ("upsert_session", "database or disk is full", "post", "/api/chat/sessions", {"id": "s_disk", "title": "T"}, 507, DISK_FULL_MESSAGE),
    # Storage errors on provider saves are not reported as invalid parameters.
    ("update_provider", "unable to open database file", "post", "/api/providers", {"id": "openai", "chat_model": "gpt-4o"},
     503, NO_WRITE_PERMISSION_MESSAGE),
    ("create_provider", "database is locked", "post", "/api/providers", {"id": "brandnew"}, 503, DATABASE_BUSY_MESSAGE),
    ("upsert_session", "no such column: foo", "post", "/api/chat/sessions", {"id": "s_other", "title": "T"},
     500, "Internal Server Error"),
    ("create_voice_profile", "database is locked", "post", "/api/voice/profiles", VOICE_PAYLOAD, 503, DATABASE_BUSY_MESSAGE),
    # Renaming reads the voice first (to keep 404 for missing profiles before name-clash checks), so that read meets the lock.
    ("get_voice_profile", "database is locked", "put", "/api/voice/profiles/1", {"name": "新名称"}, 503, DATABASE_BUSY_MESSAGE),
    # Deleting reads the voice first (to find a package folder), so that read meets the lock.
    ("get_voice_profile", "database is locked", "delete", "/api/voice/profiles/1", None, 503, DATABASE_BUSY_MESSAGE),
], ids=["settings-locked", "session-disk-full", "provider-update", "provider-create", "other-error-500",
        "voice-create", "voice-update", "voice-delete"])
async def test_save_endpoint_storage_errors(app_client, attr, message, method, url, body, status, detail):
    with patch.object(crud, attr, _locked(message)):
        resp = await app_client.request(method, url, json=body)
    assert resp.status_code == status
    assert resp.json()["detail"] == detail


async def test_provider_validation_error_with_storage_text_stays_422(app_client):
    resp = await app_client.post("/api/providers", json={"id": "openai", "reasoning_effort": "read-only file system"})
    assert resp.status_code == 422


async def test_activate_unseeded_preset_reports_storage_error_not_404(app_client):
    assert (await app_client.delete("/api/providers/openai")).status_code == 200
    with patch.object(crud, "create_provider", _locked()):
        resp = await app_client.post("/api/providers/openai/activate")
    assert resp.status_code == 503
    assert resp.json()["detail"] == DATABASE_BUSY_MESSAGE


async def test_create_voice_profile_reports_full_disk(monkeypatch):
    monkeypatch.setattr("galgame2voice.routers.voice.crud.create_voice_profile", _locked("database or disk is full"))
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        response = await client.post("/api/voice/profiles", json=VOICE_PAYLOAD)
    assert response.status_code == 507
    assert "磁盘空间不足" in response.json()["detail"]


async def test_regenerate_line_reports_full_disk_instead_of_engine_hint(repair, monkeypatch):  # noqa: F811
    monkeypatch.setattr(repair.service, "synthesize_to_file",
                        AsyncMock(side_effect=OSError(errno.ENOSPC, "No space left on device")))
    response = await repair.client.post("/api/voice/regenerate-line", json=repair.body)
    assert response.status_code == 507
    detail = response.json()["detail"]
    assert "磁盘空间不足" in detail and "原音频与文字已保留" in detail
    assert "检查语音引擎" not in detail


@pytest.mark.parametrize(
    ("error_msg", "expected_keyword"),
    [("database or disk is full", "磁盘空间不足"), ("attempt to write a readonly database", "只读")],
)
@pytest.mark.parametrize("is_legacy", [False, True])
@pytest.mark.parametrize("fail_stage", ["execute", "commit"])
async def test_regenerate_line_db_storage_error_discards_repair_audio(
    repair, monkeypatch, error_msg, expected_keyword, is_legacy, fail_stage,  # noqa: F811
):
    if is_legacy:
        async with get_db(repair.db) as conn:
            target = await crud.add_message(conn, MessageCreate(
                session_id="repair-session", role="assistant", content_chinese="旧版中文台词",
                content_japanese="旧版の日本語セリフ。", audio_url="/audio/old-full.wav", lines=None))
        body = {"session_id": "repair-session", "message_id": target.id, "line_index": 0,
                "text": "旧版の日本語セリフ。", "voice_profile_id": repair.profiles[1].id}
    else:
        target, body = repair.message, repair.body

    if fail_stage == "execute":
        real_execute = aiosqlite.Connection.execute

        def mock_execute(self_conn, sql, parameters=None):
            if "UPDATE messages" in str(sql):
                raise sqlite3.OperationalError(error_msg)
            return real_execute(self_conn, sql, parameters)

        monkeypatch.setattr(aiosqlite.Connection, "execute", mock_execute)
    else:
        monkeypatch.setattr(aiosqlite.Connection, "commit", AsyncMock(side_effect=sqlite3.OperationalError(error_msg)))

    response = await repair.client.post("/api/voice/regenerate-line", json=body)
    assert response.status_code == 507, response.text
    detail = response.json()["detail"]
    assert expected_keyword in detail and "原音频与文字已保留。" in detail
    assert list((repair.root / "audio").glob("repair_*.wav")) == []

    async with get_db(repair.db) as conn:
        row = await (await conn.execute("SELECT lines_json, audio_url FROM messages WHERE id=?", (target.id,))).fetchone()
    if is_legacy:
        assert (row["lines_json"], row["audio_url"]) == (None, "/audio/old-full.wav")
    else:
        assert json.loads(row["lines_json"]) == repair.lines
        assert (row["audio_url"] or "") == (repair.message.audio_url or "")


@pytest.mark.parametrize(
    ("secret_exception", "expected_masked_substring", "leaked_secret"),
    [
        (ValueError("OpenAI API request failed with key sk-proj-1234567890abcdef1234567890abcdef: quota exceeded"),
         "sk-proj-****cdef", "sk-proj-1234567890abcdef1234567890abcdef"),
        (RuntimeError("Anthropic API Error: sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234567890 invalid auth"),
         "sk-ant-****7890", "sk-ant-api03-abcdefghijklmnopqrstuvwxyz1234567890"),
        (ConnectionError("Failed connecting to https://generativelanguage.googleapis.com/v1beta/models?key=AIzaSyD123456789012345678901234567890123"),
         "AIzaSyD****0123", "AIzaSyD123456789012345678901234567890123"),
        (Exception("HF Hub 401: hf_abcdef1234567890abcdef12345678901234 unauthorized"),
         "hf_abc****1234", "hf_abcdef1234567890abcdef12345678901234"),
        ("httpx.ConnectError: https://api.telegram.org/bot123456789:ABCdef-ghijk_1234567890lmnopqrst/getMe failed",
         "https://api.telegram.org/bot[MASKED_TELEGRAM_TOKEN]/getMe", "123456789:ABCdef-ghijk_1234567890lmnopqrst"),
        ("401 Unauthorized: Bearer eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIn0",
         "Bearer [MASKED_TOKEN]", "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIn0"),
        ("Request failed: https://my-llm.internal/v1/chat?api_key=my_secret_token_12345&secret=topsecret_shhh",
         "?api_key=[MASKED]&secret=[MASKED]", "my_secret_token_12345"),
    ],
)
async def test_sse_event_formatter_catches_and_masks_stream_exceptions(secret_exception, expected_masked_substring, leaked_secret):
    async def failing_stream():
        yield {"event": "text", "data": {"delta_chinese": "开始"}}
        raise RuntimeError(str(secret_exception))

    events = [chunk async for chunk in sse_event_formatter(failing_stream())]
    assert len(events) == 2
    assert "event: text" in events[0]
    assert events[1].startswith("event: error\ndata: ") and events[1].endswith("\n\n")
    data = json.loads(events[1].replace("event: error\ndata: ", "").strip())
    assert "error" in data
    err_msg = data["error"]
    assert leaked_secret not in err_msg
    assert expected_masked_substring in err_msg or "[MASKED" in err_msg or "****" in err_msg


async def test_chat_service_stream_chat_zero_leakage_on_tts_failure():
    secret_key = "sk-proj-99998888777766665555444433332222"
    mock_tts = MagicMock()
    mock_tts.synthesize_to_file = AsyncMock(side_effect=RuntimeError(f"TTS Engine internal error with auth token: {secret_key}"))
    chat_service = ChatService(tts_service=mock_tts, db_path=":memory:")

    async def mock_stream(*args, **kwargs):
        yield '{"chinese": "你好", "japanese": "こんにちは。'
        yield '"}'

    chat_service._get_active_llm_adapter = AsyncMock(return_value=(MagicMock(stream_chat=mock_stream), "gpt-4o-mini", "openai"))
    events = [event async for event in chat_service.stream_chat(prompt="你好")]
    error_events = [e for e in events if e.get("event") == "audio_chunk_error"]
    assert error_events, events
    err = error_events[0]["data"]["error"]
    assert secret_key not in err
    assert "****" in err or "[MASKED" in err
