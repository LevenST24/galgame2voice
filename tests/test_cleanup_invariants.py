"""Regression invariants for Wave 1 PR D dead-code cleanup, deduplication, and resource fixes."""

from contextlib import closing
import sqlite3
from types import SimpleNamespace
from unittest.mock import AsyncMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice import doctor
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import CharacterAffectionUpdate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers import config as config_router
from galgame2voice.services import voice_resolver
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.session_manager import SessionManager
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils.path_guard import resolve_explicit_audio_path
from galgame2voice.utils.precision import read_db_precision


def test_resolve_explicit_audio_path_unifies_package_isolation(tmp_path, monkeypatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("AUDIO_DIR_NAME", str(tmp_path / "audio"))
    monkeypatch.setenv("GALGAME2VOICE_AUDIO_DIR", str(tmp_path / "audio"))
    get_settings.cache_clear()

    alice_dir = tmp_path / "characters" / "alice"
    bella_dir = tmp_path / "characters" / "bella"
    alice_ref = alice_dir / "refs" / "own.wav"
    bella_ref = bella_dir / "refs" / "bella.wav"
    custom_ref = tmp_path / "audio" / "custom.wav"
    for f in (alice_ref, bella_ref, custom_ref):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"RIFF")

    alice_pkg = SimpleNamespace(id="alice", folder=alice_dir)
    bella_pkg = SimpleNamespace(id="bella", folder=bella_dir)
    fake_mgr = SimpleNamespace(get_available_characters=lambda: [alice_pkg, bella_pkg])
    monkeypatch.setattr(CharacterManager, "get_instance", classmethod(lambda cls, **kw: fake_mgr))
    monkeypatch.setattr("galgame2voice.services.character_manager.get_character_manager", lambda **kw: fake_mgr)

    # Own package relative path resolves; another package's file is blocked.
    assert resolve_explicit_audio_path("refs/own.wav", alice_pkg) == alice_ref.resolve()
    assert resolve_explicit_audio_path(str(bella_ref), alice_pkg) is None
    assert resolve_explicit_audio_path("characters/bella/refs/bella.wav", alice_pkg) is None

    # External custom file resolves for both package-owned and standalone voices.
    assert resolve_explicit_audio_path("custom.wav", alice_pkg) == custom_ref.resolve()
    assert resolve_explicit_audio_path("custom.wav", None, exclude_packages_when_unowned=True) == custom_ref.resolve()

    # Standalone voice semantics: voice_resolver allows explicit package file, TtsService excludes packages.
    assert resolve_explicit_audio_path(str(bella_ref), None) == bella_ref.resolve()
    assert resolve_explicit_audio_path(str(bella_ref), None, exclude_packages_when_unowned=True) is None

    # Deduplicated helpers are no longer duplicated in voice_resolver or TtsService.
    assert not hasattr(voice_resolver, "_resolve_explicit_audio_path")
    assert not hasattr(TtsService, "_resolve_explicit_ref_file")


@pytest.mark.asyncio
@pytest.mark.parametrize("character_name", ["爱丽丝", "宁宁", "千早爱音", "夏目贵志"])
async def test_non_lore_characters_do_not_unlock_natsume_milestones(isolate_test_database, character_name):
    svc = AffectionService(db_path=isolate_test_database)
    user_id = f"u_milestone_{character_name}"
    async with get_db(isolate_test_database) as conn:
        await crud.update_character_affection(
            conn, user_id=user_id, character_id=2,
            updates=CharacterAffectionUpdate(affection_score=59),
        )

    res = await svc.handle_turn_affection(
        user_id=user_id,
        character_id=2,
        user_text="今天天气真好",
        assistant_text="是呀",
        character_name=character_name,
    )
    assert res["level"] == 4
    assert res["level_up"] is True
    assert res["unlocked_count"] == 0

    async with get_db(isolate_test_database) as conn:
        aff = await crud.get_character_affection(conn, user_id=user_id, character_id=2)
        assert aff.unlocked_dialogues == []


@pytest.mark.asyncio
@pytest.mark.parametrize("character_name", ["四季夏目", "Natsume", "四季夏目（Natsume）", None])
async def test_natsume_and_unspecified_character_keep_milestone_unlocks(isolate_test_database, character_name):
    svc = AffectionService(db_path=isolate_test_database)
    user_id = f"u_lore_{character_name or 'none'}"
    async with get_db(isolate_test_database) as conn:
        await crud.update_character_affection(
            conn, user_id=user_id, character_id=1,
            updates=CharacterAffectionUpdate(affection_score=59),
        )

    res = await svc.handle_turn_affection(
        user_id=user_id,
        character_id=1,
        user_text="你好",
        assistant_text="你好",
        character_name=character_name,
    )
    assert res["level"] == 4
    assert res["unlocked_count"] == 4

    async with get_db(isolate_test_database) as conn:
        aff = await crud.get_character_affection(conn, user_id=user_id, character_id=1)
        assert set(aff.unlocked_dialogues) == {
            "milestone_lv1", "milestone_lv2", "milestone_lv3", "milestone_lv4",
        }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method_name", "expected_endpoint", "weight_attr", "source_attr"),
    [
        ("set_gpt_weights", "/set_gpt_weights", "current_gpt_weights", "_loaded_gpt_source"),
        ("set_sovits_weights", "/set_sovits_weights", "current_sovits_weights", "_loaded_sovits_source"),
    ],
)
async def test_shared_weight_setter_handles_success_failure_and_exception(
    tmp_path, method_name, expected_endpoint, weight_attr, source_attr,
):
    weight_file = tmp_path / "model.bin"
    weight_file.write_bytes(b"weights")

    calls: list[tuple[str, dict]] = []
    mode = "ok"

    class _StubServer:
        async def handle_request(self, method, path, json_data=None, params=None):
            calls.append((path, params or {}))
            if mode == "ok":
                return SimpleNamespace(status_code=200, text="ok")
            if mode == "fail":
                return SimpleNamespace(status_code=500, text="boom")
            raise RuntimeError("transport failure")

    client = GptSovitsClient(server=_StubServer())
    client._model_state_uncertain = False
    client.active_profile = "active"
    setter = getattr(client, method_name)

    assert await setter(str(weight_file)) is True
    assert calls[-1] == (expected_endpoint, {"weights_path": str(weight_file)})
    assert getattr(client, weight_attr) == str(weight_file)
    assert getattr(client, source_attr) is not None
    assert client._model_state_uncertain is False

    mode = "fail"
    assert await setter(str(weight_file) + ".next") is False
    assert getattr(client, weight_attr) == str(weight_file)
    assert client._model_state_uncertain is True

    mode = "raise"
    with pytest.raises(RuntimeError, match="transport failure"):
        await setter(str(weight_file) + ".err")
    assert client.active_profile is None
    assert client._model_state_uncertain is True


@pytest.mark.asyncio
async def test_config_router_dropped_unused_config_payload_and_keeps_update_contract(isolate_test_database):
    assert not hasattr(config_router, "ConfigPayload")
    assert "ConfigPayload" not in config_router.__all__

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        r_flat = await client.post("/api/config", json={"max_history_messages": 12})
        assert r_flat.status_code == 200
        assert r_flat.json()["settings"]["max_history_messages"] == 12

        r_nested = await client.post("/api/config", json={"settings": {"max_history_messages": 16}})
        assert r_nested.status_code == 200
        assert r_nested.json()["settings"]["max_history_messages"] == 16


@pytest.mark.asyncio
async def test_chat_service_withdraws_orphaned_user_message_before_coordinator(tmp_path):
    assert not hasattr(ChatService, "_prune_orphaned_user_message")
    db_path = tmp_path / "orphan.db"
    await init_db(db_path)

    service = ChatService(db_path=db_path)
    service._extract_memory_safe = AsyncMock()
    events = [
        ev async for ev in service.stream_chat(
            "这条消息不应该留成孤儿",
            session_id="s_orphan_cleanup",
            provider_id="missing_provider_for_cleanup_test",
        )
    ]
    await service.aclose()

    assert events[-1]["event"] == "error"
    assert events[-1]["data"]["error_code"] == "PROVIDER_NOT_FOUND"
    async with get_db(db_path) as conn:
        rows = await crud.get_recent_messages(conn, session_id="s_orphan_cleanup")
        assert rows == []


@pytest.mark.asyncio
async def test_session_manager_uses_messages_only_without_session_messages_probes(tmp_path):
    db_path = tmp_path / "sm_clean.db"
    await init_db(db_path)
    sm = SessionManager(db_path=db_path)

    executed_sql: list[str] = []

    class _SpyConn:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def execute(self, sql, *args, **kwargs):
            executed_sql.append(str(sql))
            return self._inner.execute(sql, *args, **kwargs)

    await sm.add_turn("s1", "user", "你好", "")
    await sm.add_turn("s1", "assistant", "你好呀", "こんにちは")
    async with get_db(db_path) as conn:
        history = await sm.get_history("s1", conn=_SpyConn(conn))
    assert len(history) == 2
    assert sm._table_name == "messages"
    assert all("session_messages" not in sql for sql in executed_sql)

    assert await sm.clear_session("s1") is True
    await sm.aclose()
    assert sm._table_name is None


def test_read_db_precision_and_doctor_close_sqlite_connections(tmp_path, monkeypatch):
    db_path = tmp_path / "wal.db"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, inference_precision TEXT)")
        conn.execute("INSERT INTO settings VALUES (1, 'fp16')")
        conn.commit()

    corrupt_path = tmp_path / "corrupt.db"
    corrupt_path.write_bytes(b"not a valid sqlite database" * 8)

    opened: list[sqlite3.Connection] = []
    real_connect = sqlite3.connect

    def tracking_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        opened.append(conn)
        return conn

    monkeypatch.setattr(sqlite3, "connect", tracking_connect)

    assert read_db_precision(tmp_path, db_path=db_path) == "fp16"

    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_path))
    monkeypatch.setenv("GALGAME_DB_PATH", str(db_path))
    get_settings.cache_clear()
    (ok_check,) = doctor.check_database(get_settings())
    assert ok_check.status == doctor.OK

    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(corrupt_path))
    monkeypatch.setenv("GALGAME_DB_PATH", str(corrupt_path))
    get_settings.cache_clear()
    (bad_check,) = doctor.check_database(get_settings())
    assert bad_check.status == doctor.FAIL

    assert len(opened) >= 3
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")
