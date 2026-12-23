"""Portable backup & restore tests for companion memories and character affection."""

from __future__ import annotations

from contextlib import closing
import json
import sqlite3
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import UserMemoryCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, immediate_transaction, init_db
from galgame2voice.main import create_app
from galgame2voice.services import chat_backup


async def _init_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    db = tmp_path / name
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db))
    await init_db(db)
    return db


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080")


async def _create_voices(conn, *names: str):
    return [
        await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name=name,
                gpt_weights_path=f"{idx}.ckpt",
                sovits_weights_path=f"{idx}.pth",
            ),
        )
        for idx, name in enumerate(names)
    ]


def _minimal_session(session_id: str = "s_import_companion_1", character_name: str | None = None) -> dict:
    item: dict = {
        "id": session_id,
        "title": "伴侣备份测试",
        "settings": {"temperature": 0.7, "voiceProfileId": None},
        "messages": [
            {"role": "user", "content": "周末一起去看海吧"},
            {"role": "assistant", "content": "好呀，一言为定。", "japanese": "うん、約束だよ。"},
        ],
    }
    if character_name is not None:
        item["characterName"] = character_name
    return item


@pytest.mark.asyncio
async def test_export_includes_bound_unbound_memories_with_fulfilled_at_and_affection_excluding_orphans(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    source_db = await _init_db(tmp_path, monkeypatch, "source.db")
    async with get_db(source_db) as conn:
        [shiori, orphan_voice] = await _create_voices(conn, "澄川 栞", "已删除角色")
        await crud.create_memory(
            conn,
            UserMemoryCreate(
                user_id="default_user",
                character_id=shiori.id,
                category="promise",
                fact_key="promise_weekend",
                fact_value="周末一起看海",
                confidence=0.95,
                fulfilled_at="2026-12-14 04:10:00",
            ),
        )
        await crud.create_memory(
            conn,
            UserMemoryCreate(
                user_id="default_user",
                character_id=0,
                category="preference",
                fact_key="pref_tea",
                fact_value="喜欢乌龙茶",
                confidence=0.8,
            ),
        )
        await crud.create_memory(
            conn,
            UserMemoryCreate(
                user_id="default_user",
                character_id=orphan_voice.id,
                category="preference",
                fact_key="orphan_fact",
                fact_value="不应导出的孤立记忆",
                confidence=1.0,
            ),
        )
        async with immediate_transaction(conn):
            await conn.execute(
                "INSERT INTO character_affection ("
                "user_id, character_id, affection_score, affection_level, current_emotion, "
                "interaction_count, last_interaction_date, unlocked_dialogues, custom_nickname, updated_at"
                ") VALUES (?, ?, 45, 3, 'happy', 12, '2026-12-14', ?, '昂晴', '2026-12-14 04:10:00')",
                ("default_user", shiori.id, json.dumps(["ms_20", "egg_sea"])),
            )
            await conn.execute(
                "INSERT INTO character_affection ("
                "user_id, character_id, affection_score, affection_level, interaction_count"
                ") VALUES (?, ?, 30, 2, 5)",
                ("default_user", orphan_voice.id),
            )
        # Deleting the profile leaves orphan rows (v7 schema removed ON DELETE CASCADE).
        assert await crud.delete_voice_profile(conn, orphan_voice.id) is True

    async with _client() as client:
        resp = await client.get("/api/chat/export")
    assert resp.status_code == 200, resp.text
    backup = resp.json()

    # Backwards-compatible top-level keys preserved.
    assert backup["format"] == "galgame2voice.chat"
    assert backup["version"] == 1
    assert "exportedAt" in backup and "sessions" in backup and "activeId" in backup and "global" in backup

    companion = backup["companion"]
    assert companion["version"] == 1
    by_key = {(m["character_name"], m["fact_key"]): m for m in companion["memories"]}
    assert ("已删除角色", "orphan_fact") not in by_key
    assert len(by_key) == 2

    bound_mem = by_key[("澄川 栞", "promise_weekend")]
    assert bound_mem["user_id"] == "default_user"
    assert bound_mem["category"] == "promise"
    assert bound_mem["fact_value"] == "周末一起看海"
    assert bound_mem["confidence"] == pytest.approx(0.95)
    assert bound_mem["fulfilled_at"] == "2026-12-14 04:10:00"
    assert bound_mem["updated_at"]

    unbound_mem = by_key[(None, "pref_tea")]
    assert unbound_mem["category"] == "preference"
    assert unbound_mem["fact_value"] == "喜欢乌龙茶"
    assert unbound_mem["fulfilled_at"] is None

    assert len(companion["affection"]) == 1
    aff = companion["affection"][0]
    assert aff["user_id"] == "default_user"
    assert aff["character_name"] == "澄川 栞"
    assert aff["score"] == 45
    assert aff["level"] == 3
    assert aff["interaction_count"] == 12
    assert aff["custom_nickname"] == "昂晴"
    assert aff["last_interaction"] == "2026-12-14 04:10:00"
    assert aff["unlocked_dialogues"] == ["ms_20", "egg_sea"]


@pytest.mark.asyncio
async def test_import_restores_into_clean_db_with_changed_profile_ids_and_identity_key_matching(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # 1. Build and export from source DB where 澄川 栞 has id=1.
    source_db = await _init_db(tmp_path, monkeypatch, "source_roundtrip.db")
    async with get_db(source_db) as conn:
        [src_shiori] = await _create_voices(conn, "澄川 栞")
        async with immediate_transaction(conn):
            await conn.execute(
                "INSERT INTO user_memories ("
                "user_id, character_id, category, fact_key, fact_value, confidence, fulfilled_at, updated_at"
                ") VALUES (?, ?, 'promise', 'promise_sea', '一起去看海', 0.9, '2026-12-14 04:10:00', '2026-12-14 04:10:00')",
                ("default_user", src_shiori.id),
            )
            await conn.execute(
                "INSERT INTO user_memories ("
                "user_id, character_id, category, fact_key, fact_value, confidence, updated_at"
                ") VALUES ('default_user', 0, 'identity', 'job', '学生', 1.0, '2026-12-14 03:00:00')"
            )
            await conn.execute(
                "INSERT INTO character_affection ("
                "user_id, character_id, affection_score, affection_level, current_emotion, "
                "interaction_count, last_interaction_date, unlocked_dialogues, custom_nickname, updated_at"
                ") VALUES (?, ?, 62, 4, 'shy', 18, '2026-12-14', ?, '昂晴', '2026-12-14 04:10:00')",
                ("default_user", src_shiori.id, json.dumps(["milestone_60"])),
            )

    async with _client() as client:
        exported = (await client.get("/api/chat/export")).json()

    # Add an identity_key variant (no space: "澄川栞") and an uninstalled character entry.
    companion = exported["companion"]
    companion["memories"].append({
        "user_id": "default_user",
        "character_name": "澄川栞",
        "category": "preference",
        "fact_key": "pref_snack",
        "fact_value": "草莓大福",
        "confidence": 0.85,
        "fulfilled_at": None,
        "updated_at": "2026-12-14 05:00:00",
    })
    companion["memories"].append({
        "user_id": "default_user",
        "character_name": "未安装角色",
        "category": "preference",
        "fact_key": "skip_me",
        "fact_value": "应该安全跳过",
        "confidence": 1.0,
        "fulfilled_at": None,
        "updated_at": "2026-12-14 05:00:00",
    })
    companion["affection"].append({
        "user_id": "default_user",
        "character_name": "未安装角色",
        "score": 80,
        "level": 5,
        "interaction_count": 30,
        "custom_nickname": "Skip",
        "last_interaction": "2026-12-14 05:00:00",
    })

    # 2. Import into a fresh target DB where 澄川 栞 has a DIFFERENT profile id (id=2).
    target_db = await _init_db(tmp_path, monkeypatch, "target_roundtrip.db")
    async with get_db(target_db) as conn:
        [other_char, target_shiori] = await _create_voices(conn, "占位角色", "澄川 栞")
    assert target_shiori.id != src_shiori.id
    assert other_char.id == src_shiori.id

    async with _client() as client:
        imp = await client.post(
            "/api/chat/import",
            json={"sessions": [_minimal_session("s_import_rt_1", "澄川 栞")], "companion": companion},
        )
    assert imp.status_code == 200, imp.text
    body = imp.json()
    assert body["status"] == "ok"
    assert body["count"] == 1
    assert body["restored_sessions"] == [{"id": "s_import_rt_1", "voice_profile_id": target_shiori.id}]
    assert body["restored_memories"] == 3  # promise_sea + pref_snack (identity_key) + unbound job
    assert body["restored_affection"] == 1  # only installed 澄川 栞

    async with get_db(target_db) as conn:
        shiori_mems = {m.fact_key: m for m in await crud.list_character_memories(conn, "default_user", target_shiori.id)}
        assert set(shiori_mems) == {"promise_sea", "pref_snack"}
        assert shiori_mems["promise_sea"].fulfilled_at == "2026-12-14 04:10:00"
        assert shiori_mems["promise_sea"].updated_at == "2026-12-14 04:10:00"
        assert shiori_mems["pref_snack"].fact_value == "草莓大福"

        unbound_mems = await crud.list_character_memories(conn, "default_user", 0)
        assert len(unbound_mems) == 1 and unbound_mems[0].fact_key == "job"

        # Other character must not inherit any memory/affection from old id=1.
        assert await crud.list_character_memories(conn, "default_user", other_char.id) == []
        assert await crud.get_character_affection(conn, "default_user", other_char.id) is None

        aff = await crud.get_character_affection(conn, "default_user", target_shiori.id)
        assert aff is not None
        assert aff.affection_score == 62
        assert aff.affection_level == 4
        assert aff.interaction_count == 18
        assert aff.custom_nickname == "昂晴"
        assert aff.last_interaction_date == "2026-12-14"
        assert aff.unlocked_dialogues == ["milestone_60"]


@pytest.mark.asyncio
async def test_legacy_backup_without_companion_preserves_legacy_response_shape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    await _init_db(tmp_path, monkeypatch, "legacy_v1.db")
    async with _client() as client:
        resp = await client.post("/api/chat/import", json={"sessions": [_minimal_session("s_import_legacy_v1")]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "ok"
    assert body["count"] == 1
    assert "restored_memories" not in body
    assert "restored_affection" not in body


@pytest.mark.asyncio
async def test_import_does_not_regress_newer_existing_memory_or_affection_and_updates_when_newer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = await _init_db(tmp_path, monkeypatch, "non_regress.db")
    async with get_db(db) as conn:
        [shiori] = await _create_voices(conn, "澄川 栞")
        async with immediate_transaction(conn):
            await conn.execute(
                "INSERT INTO user_memories ("
                "user_id, character_id, category, fact_key, fact_value, confidence, fulfilled_at, updated_at"
                ") VALUES (?, ?, 'promise', 'promise_keep', '已完成的最新约定', 1.0, '2026-12-14 10:00:00', '2026-12-14 10:00:00')",
                ("default_user", shiori.id),
            )
            await conn.execute(
                "INSERT INTO user_memories ("
                "user_id, character_id, category, fact_key, fact_value, confidence, fulfilled_at, updated_at"
                ") VALUES (?, ?, 'promise', 'promise_upgrade', '旧版约定', 0.5, NULL, '2026-12-10 08:00:00')",
                ("default_user", shiori.id),
            )
            await conn.execute(
                "INSERT INTO character_affection ("
                "user_id, character_id, affection_score, affection_level, interaction_count, "
                "unlocked_dialogues, custom_nickname"
                ") VALUES (?, ?, 70, 4, 25, ?, '现昵称')",
                ("default_user", shiori.id, json.dumps(["existing_ms"])),
            )

    # 1. Import an older backup -> existing newer memory & higher affection must NOT regress.
    older_companion = {
        "version": 1,
        "memories": [
            {
                "user_id": "default_user",
                "character_name": "澄川 栞",
                "category": "promise",
                "fact_key": "promise_keep",
                "fact_value": "较旧的约定覆盖尝试",
                "confidence": 0.4,
                "fulfilled_at": None,
                "updated_at": "2026-12-14 09:00:00",
            },
            {
                "user_id": "default_user",
                "character_name": "澄川 栞",
                "category": "promise",
                "fact_key": "promise_upgrade",
                "fact_value": "较新的已完成约定",
                "confidence": 0.9,
                "fulfilled_at": "2026-12-14 12:00:00",
                "updated_at": "2026-12-14 12:00:00",
            },
        ],
        "affection": [
            {
                "user_id": "default_user",
                "character_name": "澄川 栞",
                "score": 40,
                "level": 3,
                "interaction_count": 10,
                "custom_nickname": "旧昵称",
                "last_interaction": "2026-12-01 00:00:00",
            }
        ],
    }

    async with _client() as client:
        resp1 = await client.post(
            "/api/chat/import",
            json={"sessions": [_minimal_session("s_import_nr_1")], "companion": older_companion},
        )
    assert resp1.status_code == 200, resp1.text
    assert resp1.json()["restored_memories"] == 1  # only promise_upgrade updated
    assert resp1.json()["restored_affection"] == 0  # older affection skipped

    async with get_db(db) as conn:
        mems = {m.fact_key: m for m in await crud.list_character_memories(conn, "default_user", shiori.id)}
        assert mems["promise_keep"].fact_value == "已完成的最新约定"
        assert mems["promise_keep"].fulfilled_at == "2026-12-14 10:00:00"
        assert mems["promise_upgrade"].fact_value == "较新的已完成约定"
        assert mems["promise_upgrade"].fulfilled_at == "2026-12-14 12:00:00"

        aff = await crud.get_character_affection(conn, "default_user", shiori.id)
        assert aff is not None
        assert aff.affection_score == 70
        assert aff.interaction_count == 25
        assert aff.custom_nickname == "现昵称"

    # 2. Same interaction_count with higher score DOES advance affection and merges unlocked_dialogues.
    higher_score_companion = {
        "version": 1,
        "memories": [],
        "affection": [
            {
                "user_id": "default_user",
                "character_name": "澄川 栞",
                "score": 82,
                "level": 5,
                "interaction_count": 25,
                "custom_nickname": None,
                "last_interaction": "2026-12-14 15:00:00",
                "unlocked_dialogues": ["imported_ms"],
            }
        ],
    }
    async with _client() as client:
        resp2 = await client.post(
            "/api/chat/import",
            json={"sessions": [_minimal_session("s_import_nr_2")], "companion": higher_score_companion},
        )
    assert resp2.status_code == 200, resp2.text
    assert resp2.json()["restored_affection"] == 1

    async with get_db(db) as conn:
        aff2 = await crud.get_character_affection(conn, "default_user", shiori.id)
        assert aff2 is not None
        assert aff2.affection_score == 82
        assert aff2.affection_level == 5
        assert aff2.custom_nickname == "现昵称"  # preserved when imported nickname is None
        assert set(aff2.unlocked_dialogues) == {"existing_ms", "imported_ms"}


@pytest.mark.asyncio
async def test_corrupt_and_oversized_companion_payloads_are_handled_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = await _init_db(tmp_path, monkeypatch, "corrupt_bounds.db")
    async with get_db(db) as conn:
        [shiori] = await _create_voices(conn, "澄川 栞")

    async with _client() as client:
        # 1. Non-dict companion rejected with 422.
        bad_type = await client.post(
            "/api/chat/import",
            json={"sessions": [_minimal_session("s_import_bad_type")], "companion": "not-an-object"},
        )
        assert bad_type.status_code == 422

        # 2. Oversized memories list rejected with 422 (no partial session write).
        monkeypatch.setattr(chat_backup, "MAX_COMPANION_MEMORIES", 2)
        too_many = await client.post(
            "/api/chat/import",
            json={
                "sessions": [_minimal_session("s_import_too_many")],
                "companion": {
                    "version": 1,
                    "memories": [
                        {"category": "preference", "fact_key": f"k{i}", "fact_value": "v", "character_name": None}
                        for i in range(3)
                    ],
                },
            },
        )
        assert too_many.status_code == 422
        monkeypatch.setattr(chat_backup, "MAX_COMPANION_MEMORIES", 5000)

        # 3. Unsupported companion version ignored safely while session still imports.
        future_ver = await client.post(
            "/api/chat/import",
            json={
                "sessions": [_minimal_session("s_import_future_ver")],
                "companion": {
                    "version": 99,
                    "memories": [{"character_name": None, "category": "preference", "fact_key": "x", "fact_value": "y"}],
                },
            },
        )
        assert future_ver.status_code == 200
        assert future_ver.json()["restored_memories"] == 0
        assert future_ver.json()["restored_affection"] == 0

        # 4. Mixed valid and corrupt entries: corrupt ones skipped, valid ones restored & clamped safely.
        mixed = await client.post(
            "/api/chat/import",
            json={
                "sessions": [_minimal_session("s_import_mixed")],
                "companion": {
                    "version": 1,
                    "memories": [
                        "not-a-dict",
                        {"character_name": None, "category": "", "fact_key": "k", "fact_value": "v"},
                        {"character_name": None, "category": "preference", "fact_key": "k_too_long", "fact_value": "x" * 201},
                        {"character_name": None, "category": "preference", "fact_key": "k_bool_conf", "fact_value": "v", "confidence": True},
                        {"character_name": None, "category": "preference", "fact_key": "k_bad_ts", "fact_value": "v", "fulfilled_at": "not-a-date"},
                        {"character_name": "澄川 栞", "category": "preference", "fact_key": "k_valid", "fact_value": "有效记忆", "confidence": 1.8},
                    ],
                    "affection": [
                        "not-a-dict",
                        {"character_name": None, "score": 50, "interaction_count": 3},  # unbound skipped
                        {"character_name": "澄川 栞", "score": True, "interaction_count": 3},  # bool skipped
                        {"character_name": "澄川 栞", "score": 50, "interaction_count": -1},  # negative skipped
                        {"character_name": "澄川 栞", "score": 50, "interaction_count": 3, "custom_nickname": "长" * 65},  # >64 skipped
                        {"character_name": "澄川 栞", "score": 250, "level": 9, "interaction_count": 7, "custom_nickname": "昵称"},  # clamped to 100 / level 5
                    ],
                },
            },
        )
        assert mixed.status_code == 200, mixed.text
        assert mixed.json()["restored_memories"] == 1
        assert mixed.json()["restored_affection"] == 1

    async with get_db(db) as conn:
        mems = await crud.list_character_memories(conn, "default_user", shiori.id)
        assert len(mems) == 1
        assert mems[0].fact_key == "k_valid"
        assert mems[0].confidence == pytest.approx(1.0)

        aff = await crud.get_character_affection(conn, "default_user", shiori.id)
        assert aff is not None
        assert aff.affection_score == 100
        assert aff.affection_level == 5
        assert aff.interaction_count == 7
        assert aff.custom_nickname == "昵称"


@pytest.mark.asyncio
async def test_session_collision_rolls_back_companion_changes_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = await _init_db(tmp_path, monkeypatch, "atomic_rollback.db")
    async with get_db(db) as conn:
        await _create_voices(conn, "澄川 栞")

    async with _client() as client:
        first = await client.post("/api/chat/import", json={"sessions": [_minimal_session("s_import_existing")]})
        assert first.status_code == 200

        collision = await client.post(
            "/api/chat/import",
            json={
                "sessions": [_minimal_session("s_import_existing")],
                "companion": {
                    "version": 1,
                    "memories": [{"character_name": "澄川 栞", "category": "preference", "fact_key": "k1", "fact_value": "v1"}],
                    "affection": [{"character_name": "澄川 栞", "score": 50, "level": 3, "interaction_count": 5}],
                },
            },
        )
        assert collision.status_code == 409

    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM user_memories").fetchone() == (0,)
        assert conn.execute("SELECT COUNT(*) FROM character_affection").fetchone() == (0,)


@pytest.mark.asyncio
async def test_export_degrades_oversized_companion_count_gracefully_without_blocking_chats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = await _init_db(tmp_path, monkeypatch, "export_limit.db")
    monkeypatch.setattr(chat_backup, "MAX_COMPANION_MEMORIES", 1)
    async with get_db(db) as conn:
        async with immediate_transaction(conn):
            await conn.execute("INSERT INTO sessions (id, title) VALUES ('s_keep_chat', '重要聊天')")
            await conn.execute(
                "INSERT INTO messages (session_id, role, content_chinese) VALUES ('s_keep_chat', 'user', '不能丢的记录')"
            )
            await conn.execute(
                "INSERT INTO user_memories (user_id, character_id, category, fact_key, fact_value, updated_at) "
                "VALUES ('default_user', 0, 'preference', 'k_old', '旧记忆', '2026-12-10 00:00:00'), "
                "('default_user', 0, 'preference', 'k_new', '新记忆', '2026-12-14 00:00:00')"
            )
    async with _client() as client:
        resp = await client.get("/api/chat/export")
    assert resp.status_code == 200, resp.text
    backup = resp.json()
    assert [s["id"] for s in backup["sessions"]] == ["s_keep_chat"]
    assert backup["companion"]["truncated"] is True
    assert [m["fact_key"] for m in backup["companion"]["memories"]] == ["k_new"]


@pytest.mark.asyncio
async def test_direct_restore_handles_nan_inf_iso_normalization_and_ambiguous_character_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = await _init_db(tmp_path, monkeypatch, "nan_ambig.db")
    async with get_db(db) as conn:
        [anna_lower, _anna_upper] = await _create_voices(conn, "Anna", "ANNA")
        async with immediate_transaction(conn):
            result = await chat_backup.restore_companion_backup(
                conn,
                {
                    "version": 1,
                    "memories": [
                        {
                            "character_name": None,
                            "category": "preference",
                            "fact_key": "nan_conf",
                            "fact_value": "bad",
                            "confidence": float("nan"),
                        },
                        {
                            "character_name": None,
                            "category": "preference",
                            "fact_key": "inf_conf",
                            "fact_value": "bad",
                            "confidence": float("inf"),
                        },
                        {
                            "character_name": "anna",  # ambiguous via identity_key -> skip safely
                            "category": "preference",
                            "fact_key": "ambig_key",
                            "fact_value": "skip",
                        },
                        {
                            "character_name": "Anna",  # exact trimmed match -> resolves uniquely
                            "category": "promise",
                            "fact_key": "exact_key",
                            "fact_value": "keep",
                            "fulfilled_at": "2026-12-14T12:10:00+08:00",
                            "updated_at": "2026-12-14T12:10:00+08:00",
                        },
                    ],
                    "affection": [
                        {"character_name": "anna", "score": 30, "interaction_count": 2},
                        {
                            "character_name": "Anna",
                            "score": 35,
                            "interaction_count": 4,
                            "last_interaction": "2026-12-14T04:10:00Z",
                        },
                    ],
                },
            )
    assert result["restored_memories"] == 1
    assert result["skipped_memories"] == 3
    assert result["restored_affection"] == 1
    assert result["skipped_affection"] == 1
    async with get_db(db) as conn:
        mems = await crud.list_character_memories(conn, "default_user", anna_lower.id)
        assert [m.fact_key for m in mems] == ["exact_key"]
        assert mems[0].fulfilled_at == "2026-12-14 04:10:00"
        assert mems[0].updated_at == "2026-12-14 04:10:00"
        aff = await crud.get_character_affection(conn, "default_user", anna_lower.id)
        assert aff is not None and aff.affection_score == 35
        assert aff.last_interaction_date == "2026-12-14"
        assert aff.updated_at == "2026-12-14 04:10:00"


@pytest.mark.asyncio
async def test_export_degrades_and_import_enforces_affection_count_and_companion_text_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db = await _init_db(tmp_path, monkeypatch, "aff_text_limits.db")
    async with get_db(db) as conn:
        [char1, char2] = await _create_voices(conn, "角色甲", "角色乙")
        async with immediate_transaction(conn):
            await conn.execute("INSERT INTO sessions (id, title) VALUES ('s_keep_aff', '保留会话')")
            await conn.execute(
                "INSERT INTO messages (session_id, role, content_chinese) VALUES ('s_keep_aff', 'user', '测试')"
            )
            await conn.execute(
                "INSERT INTO character_affection (user_id, character_id, affection_score, interaction_count, updated_at) "
                "VALUES ('default_user', ?, 20, 2, '2026-12-10 00:00:00'), "
                "('default_user', ?, 30, 3, '2026-12-14 00:00:00')",
                (char1.id, char2.id),
            )

    monkeypatch.setattr(chat_backup, "MAX_COMPANION_AFFECTION", 1)
    async with _client() as client:
        exp_aff = await client.get("/api/chat/export")
        assert exp_aff.status_code == 200, exp_aff.text
        exp_aff_body = exp_aff.json()
        assert [s["id"] for s in exp_aff_body["sessions"]] == ["s_keep_aff"]
        assert exp_aff_body["companion"]["truncated"] is True
        assert [a["character_name"] for a in exp_aff_body["companion"]["affection"]] == ["角色乙"]

        oversize_aff = await client.post(
            "/api/chat/import",
            json={
                "sessions": [_minimal_session("s_import_aff_limit")],
                "companion": {
                    "version": 1,
                    "affection": [
                        {"character_name": "角色甲", "score": 10, "interaction_count": 1},
                        {"character_name": "角色乙", "score": 20, "interaction_count": 2},
                    ],
                },
            },
        )
        assert oversize_aff.status_code == 422

    monkeypatch.setattr(chat_backup, "MAX_COMPANION_AFFECTION", 500)
    monkeypatch.setattr(chat_backup, "MAX_COMPANION_TEXT", 320)
    async with _client() as client:
        exp_text = await client.get("/api/chat/export")
        assert exp_text.status_code == 200, exp_text.text
        exp_text_body = exp_text.json()
        assert [s["id"] for s in exp_text_body["sessions"]] == ["s_keep_aff"]
        assert exp_text_body["companion"]["truncated"] is True
        assert len(json.dumps(exp_text_body["companion"], ensure_ascii=False)) <= 320
        # The truncated companion export still passes import size validation cleanly.
        reimp = await client.post(
            "/api/chat/import",
            json={
                "sessions": [_minimal_session("s_import_after_trunc")],
                "companion": exp_text_body["companion"],
            },
        )
        assert reimp.status_code == 200, reimp.text

        oversize_text = await client.post(
            "/api/chat/import",
            json={
                "sessions": [_minimal_session("s_import_text_limit")],
                "companion": {"version": 1, "extra_blob": "x" * 400},
            },
        )
        assert oversize_text.status_code == 422

    # When chat messages already fill MAX_TEXT, export still returns 200 with sessions intact and truncated companion.
    async with get_db(db) as conn:
        rows = list(await (await conn.execute("SELECT content_chinese, content_japanese FROM messages")).fetchall())
    exact_msg_size = sum(len(r["content_chinese"] or "") + len(r["content_japanese"] or "") for r in rows)
    monkeypatch.setattr(chat_backup, "MAX_COMPANION_TEXT", 4_000_000)
    monkeypatch.setattr(chat_backup, "MAX_TEXT", exact_msg_size)
    async with _client() as client:
        tight = await client.get("/api/chat/export")
    assert tight.status_code == 200, tight.text
    tight_body = tight.json()
    assert "s_keep_aff" in [s["id"] for s in tight_body["sessions"]]
    assert tight_body["companion"]["truncated"] is True
    assert tight_body["companion"]["affection"] == []


async def test_the_diary_moves_with_the_backup_and_never_replaces_an_entry(tmp_path, monkeypatch):
    source = await _init_db(tmp_path, monkeypatch, "diary_source.db")
    async with get_db(source) as conn:
        [shiori] = await _create_voices(conn, "澄川 栞")
        async with immediate_transaction(conn):
            for profile_id, day in ((shiori.id, "2026-12-22"), (shiori.id, "2026-12-23"), (999, "2026-12-23")):
                await conn.execute(
                    "INSERT INTO diary_entries (voice_profile_id, day, text, written_at) VALUES (?, ?, ?, '2026-12-23 09:00:00')",
                    (profile_id, day, f"{day} 的日记"),
                )
    async with _client() as client:
        companion = (await client.get("/api/chat/export")).json()["companion"]
    assert [(entry["character_name"], entry["day"]) for entry in companion["diary"]] == [
        ("澄川 栞", "2026-12-23"), ("澄川 栞", "2026-12-22"),
    ]
    companion["diary"] += [
        {"character_name": "未安装角色", "day": "2026-12-20", "text": "x"},
        {"character_name": "澄川 栞", "day": "昨天", "text": "x"}, {"character_name": "澄川 栞", "day": "2026-12-19"}, 7,
    ]

    target = await _init_db(tmp_path, monkeypatch, "diary_target.db")
    async with get_db(target) as conn:
        [_, here] = await _create_voices(conn, "占位角色", "澄川栞")
        async with immediate_transaction(conn):
            await conn.execute(
                "INSERT INTO diary_entries (voice_profile_id, day, text, written_at) VALUES (?, '2026-12-23', '这台电脑上写的', '2026-12-23 08:00:00')",
                (here.id,),
            )
    async with _client() as client:
        done = await client.post("/api/chat/import", json={"sessions": [_minimal_session("s_diary", "澄川 栞")], "companion": companion})
    assert (done.status_code, done.json()["restored_diary"]) == (200, 1)
    async with get_db(target) as conn, conn.execute(
        "SELECT voice_profile_id, day, text, written_at FROM diary_entries ORDER BY day"
    ) as cursor:
        assert [tuple(row) for row in await cursor.fetchall()] == [
            (here.id, "2026-12-22", "2026-12-22 的日记", "2026-12-23 09:00:00"),
            (here.id, "2026-12-23", "这台电脑上写的", "2026-12-23 08:00:00"),
        ]
