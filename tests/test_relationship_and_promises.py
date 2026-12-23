"""Tests for Character Relationship Summary, Promise Fulfillment, and Memory Editing API."""

from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import struct
import wave

import aiosqlite
from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.migrations import (
    CURRENT_SCHEMA_VERSION,
    _add_column_if_missing,
    init_schema_and_seeds,
    run_schema_migrations,
)
from galgame2voice.database.models import CharacterAffectionUpdate, UserMemoryCreate, UserMemoryResponse
from galgame2voice.database.session import get_db, get_schema_version, init_db
from galgame2voice.main import create_app
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.chat_pipelines.context_builder import build_chat_context
from galgame2voice.services.memory_service import MemoryService
from galgame2voice.services.session_manager import SessionManager


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * n_frames)


def _create_pack_with_behavior(
    chars_dir: Path,
    folder_name: str,
    *,
    char_id: str,
    name: str,
    behavior_payload: dict | None = None,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav")
    manifest = {
        "id": char_id,
        "name": name,
        "aliases": [],
        "default_emotion": "gentle",
        "system_prompt": f"你是{name}。",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは、今日はいい天気ですね。",
                "lang": "ja",
            }
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if behavior_payload is not None:
        (pack_dir / "behavior.json").write_text(
            json.dumps(behavior_payload, ensure_ascii=False), encoding="utf-8"
        )
    return pack_dir


@pytest.fixture(autouse=True)
def _reset_caches():
    clear_behavior_cache()
    CharacterManager.reset_instance()
    yield
    clear_behavior_cache()
    CharacterManager.reset_instance()


@pytest.fixture
async def client(isolate_test_database):
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        for pid, name in ((1, "芳乃"), (2, "四季夏目")):
            conn.execute(
                "INSERT OR IGNORE INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, "
                "ref_audio_path, prompt_text, is_default) VALUES (?, ?, 'a.ckpt', 'a.pth', 'a.wav', 'テスト', ?);",
                (pid, name, int(pid == 1)),
            )
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as c:
        yield c


async def _say(db: str, text: str, character_id: int | None = 1, session_id: str = "s1", user_id: str = "") -> None:
    async with get_db(db) as conn:
        await crud.upsert_session(conn, session_id=session_id, user_id=user_id, voice_profile_id=character_id)
    effective_user = user_id or "default_user"
    await MemoryService(db_path=db).process_user_message(effective_user, character_id, text)


async def _system_prompt(db: str, user_prompt: str, session_id: str = "s1") -> str:
    async with get_db(db) as conn:
        messages = await build_chat_context(
            conn=conn,
            session_id=session_id,
            user_prompt=user_prompt,
            session_manager=SessionManager(db_path=db),
            memory_service=MemoryService(db_path=db),
        )
    return messages[0].content


class TestAdditiveFulfilledAtMigration:
    async def test_schema_version_stays_7_and_upgrades_existing_v7_db_additively(self, tmp_path):
        assert CURRENT_SCHEMA_VERSION == 7
        db_path = tmp_path / "legacy_v7.db"

        # Simulate a v3.4.0 database: user_version=7, user_memories without fulfilled_at column.
        async with aiosqlite.connect(db_path) as conn:
            await init_schema_and_seeds(conn)
            await conn.execute(
                "INSERT INTO user_memories (user_id, character_id, category, fact_key, fact_value) "
                "VALUES ('default_user', 1, 'promise', 'promise_sea', '周末去看海');"
            )
            await conn.execute("ALTER TABLE user_memories DROP COLUMN fulfilled_at;")
            await conn.commit()

        with closing(sqlite3.connect(db_path)) as raw:
            cols_before = {r[1] for r in raw.execute("PRAGMA table_info(user_memories);").fetchall()}
            assert "fulfilled_at" not in cols_before

        await init_db(db_path)

        async with get_db(db_path) as conn:
            assert await get_schema_version(conn) == 7
            cols_after = {
                r["name"]: (r["type"], r["notnull"], r["dflt_value"])
                for r in await (await conn.execute("PRAGMA table_info(user_memories);")).fetchall()
            }
            assert cols_after["fulfilled_at"] == ("TEXT", 0, "NULL")
            # Idempotent re-run
            assert await _add_column_if_missing(conn, "user_memories", "fulfilled_at", "TEXT DEFAULT NULL") is False
            assert await run_schema_migrations(conn) == 7

            rows = await crud.list_character_memories(conn, "default_user", 1)
            assert len(rows) == 1
            assert rows[0].fact_value == "周末去看海"
            assert rows[0].fulfilled_at is None


class TestPatchMemoryAndPromiseFulfillment:
    async def test_list_memories_includes_fulfilled_flag(self, client, isolate_test_database):
        await _say(isolate_test_database, "我喜欢红茶，我们约好了周末去海边")
        res = await client.get("/api/characters/memories", params={"session_id": "s1"})
        assert res.status_code == 200
        payload = res.json()
        assert len(payload["memories"]) == 2
        for item in payload["memories"]:
            assert {"id", "category", "fact_value", "layer", "fulfilled"} == set(item.keys())
            assert item["fulfilled"] is False

    async def test_patch_edits_fact_value_trims_whitespace_and_updates_db(self, client, isolate_test_database):
        await _say(isolate_test_database, "我喜欢红茶")
        [tea] = (await client.get("/api/characters/memories", params={"session_id": "s1"})).json()["memories"]

        res = await client.patch(
            f"/api/characters/1/memories/{tea['id']}",
            params={"session_id": "s1"},
            json={"fact_value": "  伯爵红茶拿铁  "},
        )
        assert res.status_code == 200
        body = res.json()
        assert body == {
            "id": tea["id"],
            "category": "preference",
            "fact_value": "伯爵红茶拿铁",
            "layer": "profile",
            "fulfilled": False,
        }
        async with get_db(isolate_test_database) as conn:
            stored = await crud.get_memory(conn, tea["id"])
            assert stored is not None and stored.fact_value == "伯爵红茶拿铁"

        prompt = await _system_prompt(isolate_test_database, "今天喝什么茶")
        assert "伯爵红茶拿铁" in prompt

    async def test_patch_nickname_syncs_custom_nickname_and_prompt(self, client, isolate_test_database):
        await _say(isolate_test_database, "你好，我叫小路。")
        [nick] = (await client.get("/api/characters/memories", params={"session_id": "s1"})).json()["memories"]
        assert (nick["category"], nick["fact_value"]) == ("nickname", "小路")

        res = await client.patch(
            f"/api/characters/1/memories/{nick['id']}",
            params={"session_id": "s1"},
            json={"fact_value": "  阿明  "},
        )
        assert res.status_code == 200
        assert res.json()["fact_value"] == "阿明"

        async with get_db(isolate_test_database) as conn:
            aff = await crud.get_character_affection(conn, user_id="default_user", character_id=1)
            assert aff is not None and aff.custom_nickname == "阿明"

        prompt = await _system_prompt(isolate_test_database, "早上好")
        assert "称呼玩家为：阿明" in prompt
        assert "小路" not in prompt

        # Deleting the edited nickname still clears custom_nickname cleanly.
        del_res = await client.delete(f"/api/characters/1/memories/{nick['id']}", params={"session_id": "s1"})
        assert del_res.status_code == 200
        async with get_db(isolate_test_database) as conn:
            aff = await crud.get_character_affection(conn, user_id="default_user", character_id=1)
            assert aff is not None and aff.custom_nickname is None

    async def test_patch_promise_toggle_and_active_prompt_exclusion(self, client, isolate_test_database):
        await _say(isolate_test_database, "我们约好了周末去海边，下次一起看电影")
        memories = (await client.get("/api/characters/memories", params={"session_id": "s1"})).json()["memories"]
        beach = next(m for m in memories if "海边" in m["fact_value"])
        movie = next(m for m in memories if "电影" in m["fact_value"])

        # Both active promises appear before fulfillment.
        before_prompt = await _system_prompt(isolate_test_database, "我们之前约了去海边和看电影吗")
        assert "▸ 未完成约定" in before_prompt
        assert "海边" in before_prompt and "电影" in before_prompt

        # Fulfill beach promise + update its text in one atomic PATCH.
        res_on = await client.patch(
            f"/api/characters/1/memories/{beach['id']}",
            params={"session_id": "s1"},
            json={"fact_value": "周末去海边看晚霞", "fulfilled": True},
        )
        assert res_on.status_code == 200
        assert res_on.json() == {
            "id": beach["id"],
            "category": "promise",
            "fact_value": "周末去海边看晚霞",
            "layer": "promise",
            "fulfilled": True,
        }
        async with get_db(isolate_test_database) as conn:
            stored = await crud.get_memory(conn, beach["id"])
            assert stored is not None and stored.fulfilled_at is not None
            # Valid UTC ISO timestamp
            parsed_ts = datetime.fromisoformat(stored.fulfilled_at)
            assert parsed_ts.tzinfo is not None

        # Fulfilled promise MUST NOT appear under active "未完成约定", while unfulfilled one stays!
        after_prompt = await _system_prompt(isolate_test_database, "海边晚霞和看电影")
        assert "周末去海边看晚霞" not in after_prompt
        assert "▸ 未完成约定" in after_prompt
        assert "电影" in after_prompt

        # Fulfill the second promise too -> "未完成约定" section disappears completely.
        res_movie_on = await client.patch(
            f"/api/characters/1/memories/{movie['id']}",
            params={"session_id": "s1"},
            json={"fulfilled": True},
        )
        assert res_movie_on.status_code == 200
        all_done_prompt = await _system_prompt(isolate_test_database, "海边和电影")
        assert "▸ 未完成约定" not in all_done_prompt

        # Toggling fulfilled back to False clears fulfilled_at and restores it to prompt.
        res_off = await client.patch(
            f"/api/characters/1/memories/{beach['id']}",
            params={"session_id": "s1"},
            json={"fulfilled": False},
        )
        assert res_off.status_code == 200
        assert res_off.json()["fulfilled"] is False
        async with get_db(isolate_test_database) as conn:
            stored = await crud.get_memory(conn, beach["id"])
            assert stored is not None and stored.fulfilled_at is None

        restored_prompt = await _system_prompt(isolate_test_database, "海边晚霞")
        assert "▸ 未完成约定" in restored_prompt
        assert "周末去海边看晚霞" in restored_prompt

    async def test_repeating_fulfilled_promise_in_chat_clears_fulfilled_at(self, client, isolate_test_database):
        await _say(isolate_test_database, "我们约好了周末去海边")
        [promise] = (await client.get("/api/characters/memories", params={"session_id": "s1"})).json()["memories"]
        res = await client.patch(
            f"/api/characters/1/memories/{promise['id']}",
            params={"session_id": "s1"},
            json={"fulfilled": True},
        )
        assert res.status_code == 200 and res.json()["fulfilled"] is True

        # Repeating the same promise in chat reactivates it cleanly.
        await _say(isolate_test_database, "我们约好了周末去海边")
        [reopened] = (await client.get("/api/characters/memories", params={"session_id": "s1"})).json()["memories"]
        assert reopened["id"] == promise["id"]
        assert reopened["fulfilled"] is False
        assert "周末去海边" in await _system_prompt(isolate_test_database, "周末干什么")

    def test_format_memory_prompt_block_directly_excludes_fulfilled_promises(self, isolate_test_database):
        svc = MemoryService(db_path=isolate_test_database)
        memories = [
            UserMemoryResponse(
                id=1,
                user_id="u1",
                character_id=1,
                category="promise",
                fact_key="promise_done",
                fact_value="一起去书店",
                fulfilled_at="2026-12-14T00:00:00+00:00",
            ),
            UserMemoryResponse(
                id=2,
                user_id="u1",
                character_id=1,
                category="promise",
                fact_key="promise_open",
                fact_value="周末去游乐园",
                fulfilled_at=None,
            ),
        ]
        block = svc.format_memory_prompt_block(memories)
        assert "▸ 未完成约定" in block
        assert "周末去游乐园" in block
        assert "一起去书店" not in block

    async def test_patch_validation_422_and_404_cases(self, client, isolate_test_database):
        await _say(isolate_test_database, "我喜欢红茶")
        [tea] = (await client.get("/api/characters/memories", params={"session_id": "s1"})).json()["memories"]

        # 1. Missing both fact_value and fulfilled -> 422
        assert (
            await client.patch(f"/api/characters/1/memories/{tea['id']}", json={})
        ).status_code == 422

        # 2. Blank / whitespace-only fact_value -> 422
        assert (
            await client.patch(f"/api/characters/1/memories/{tea['id']}", json={"fact_value": "   "})
        ).status_code == 422

        # 3. Over-length fact_value (> 200 chars) -> 422
        assert (
            await client.patch(f"/api/characters/1/memories/{tea['id']}", json={"fact_value": "茶" * 201})
        ).status_code == 422

        # 4. Exact 200-char fact_value (with outer whitespace) -> 200
        exact_200 = "茶" * 200
        ok_200 = await client.patch(
            f"/api/characters/1/memories/{tea['id']}",
            json={"fact_value": f"  {exact_200}  "},
        )
        assert ok_200.status_code == 200
        assert ok_200.json()["fact_value"] == exact_200

        # 5. Non-boolean fulfilled -> 422
        assert (
            await client.patch(f"/api/characters/1/memories/{tea['id']}", json={"fulfilled": "yes"})
        ).status_code == 422
        assert (
            await client.patch(f"/api/characters/1/memories/{tea['id']}", json={"fulfilled": 1})
        ).status_code == 422

        # 6. Toggling fulfilled on non-promise memory -> 422 with exact detail, atomic (fact_value untouched)
        bad_toggle = await client.patch(
            f"/api/characters/1/memories/{tea['id']}",
            json={"fact_value": "绿茶", "fulfilled": True},
        )
        assert bad_toggle.status_code == 422
        assert bad_toggle.json()["detail"] == "只有约定类记忆才能标记完成"
        async with get_db(isolate_test_database) as conn:
            assert (await crud.get_memory(conn, tea["id"])).fact_value == exact_200

        # 7. Not found / wrong character / wrong user -> 404 with exact detail
        for url, params in [
            ("/api/characters/1/memories/999999", {}),
            (f"/api/characters/2/memories/{tea['id']}", {}),
        ]:
            res_404 = await client.patch(url, params=params, json={"fact_value": "抹茶"})
            assert res_404.status_code == 404
            assert res_404.json()["detail"] == "这条记忆不存在或已被删除"

        async with get_db(isolate_test_database) as conn:
            await crud.upsert_session(conn, session_id="other_user_sess", user_id="other_user", voice_profile_id=1)
        wrong_user = await client.patch(
            f"/api/characters/1/memories/{tea['id']}",
            params={"session_id": "other_user_sess"},
            json={"fact_value": "抹茶"},
        )
        assert wrong_user.status_code == 404
        assert wrong_user.json()["detail"] == "这条记忆不存在或已被删除"


class TestRelationshipSummaryEndpoint:
    async def test_unbound_chat_relationship_returns_null_affection_and_promise_counts(self, isolate_test_database):
        # No voice_profiles inserted -> unbound chat (character_id=0 in DB, None in API).
        await _say(isolate_test_database, "我们约好了周末去海边，下次一起看电影", character_id=None, session_id="plain")
        async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as c:
            listed = (await c.get("/api/characters/memories", params={"session_id": "plain"})).json()
            assert listed["character_id"] == 0 and listed["character_name"] is None
            first_promise = listed["memories"][0]
            patch_res = await c.patch(
                f"/api/characters/0/memories/{first_promise['id']}",
                params={"session_id": "plain"},
                json={"fulfilled": True},
            )
            assert patch_res.status_code == 200

            rel = await c.get("/api/characters/relationship", params={"session_id": "plain"})
            assert rel.status_code == 200
            assert rel.json() == {
                "character_id": None,
                "character_name": None,
                "has_behavior_pack": False,
                "affection": None,
                "milestones": [],
                "promises": {"active": 1, "fulfilled": 1},
            }

    async def test_the_player_can_start_from_a_closer_relationship(self, client, isolate_test_database):
        url = "/api/characters/1/relationship"
        res = await client.put(url, params={"session_id": "s1"}, json={"level": 4})
        assert res.status_code == 200, res.text
        body = res.json()
        assert (body["affection"]["score"], body["affection"]["level"]) == (60, 4)
        assert body["levels"][3] == body["affection"]["stage_name"] and len(body["levels"]) == 5
        # The next reply is written with the closer manner.
        async with get_db(isolate_test_database) as conn:
            context = await build_chat_context(
                conn, "s1", "早", SessionManager(isolate_test_database), MemoryService(isolate_test_database))
        assert "Lv.4" in context[0].content and "客套距离感" not in context[0].content
        # And it can be taken back.
        res = await client.put(url, params={"session_id": "s1"}, json={"level": 1})
        assert res.json()["affection"]["score"] == 0
        for bad in ({"level": 0}, {"level": 6}, {"level": "3"}, {}):
            assert (await client.put(url, params={"session_id": "s1"}, json=bad)).status_code == 422
        assert (await client.put("/api/characters/999/relationship", json={"level": 2})).status_code == 404

    async def test_bound_character_levels_max_level_and_natsume_builtin_milestones(
        self, client, isolate_test_database
    ):
        # 1. Generic character ("芳乃") at default initial state (no DB affection row yet)
        await _say(isolate_test_database, "我们约好了周末去海边", character_id=1, session_id="s1")
        rel0 = await client.get("/api/characters/relationship", params={"session_id": "s1"})
        assert rel0.status_code == 200
        d0 = rel0.json()
        assert d0["character_id"] == 1
        assert d0["character_name"] == "芳乃"
        assert d0["has_behavior_pack"] is False
        assert d0["affection"] == {
            "score": 0,
            "level": 1,
            "stage_name": "初识/生疏",
            "next_level_score": 20,
            "progress_percent": 0,
            "interaction_count": 0,
        }
        assert d0["milestones"] == []
        assert d0["promises"] == {"active": 1, "fulfilled": 0}

        # 2. Mid-level progression on legacy Natsume ("四季夏目") via browser character_id override
        async with get_db(isolate_test_database) as conn:
            await crud.update_character_affection(
                conn,
                user_id="default_user",
                character_id=2,
                updates=CharacterAffectionUpdate(affection_score=50, interaction_count=12),
            )
            await crud.upsert_memory(
                conn,
                UserMemoryCreate(
                    user_id="default_user",
                    character_id=2,
                    category="promise",
                    fact_key="promise_coffee",
                    fact_value="一起去喝咖啡",
                    fulfilled_at="2026-12-14T00:00:00+00:00",
                ),
            )
            await crud.upsert_memory(
                conn,
                UserMemoryCreate(
                    user_id="default_user",
                    character_id=2,
                    category="promise",
                    fact_key="promise_cake",
                    fact_value="下次吃蛋糕",
                ),
            )

        rel_mid = await client.get("/api/characters/relationship", params={"session_id": "s1", "character_id": 2})
        assert rel_mid.status_code == 200
        dm = rel_mid.json()
        assert dm["character_id"] == 2
        assert dm["character_name"] == "四季夏目"
        assert dm["has_behavior_pack"] is False
        assert dm["affection"] == {
            "score": 50,
            "level": 3,
            "stage_name": "友好/信任",
            "next_level_score": 60,
            "progress_percent": 50,
            "interaction_count": 12,
        }
        assert len(dm["milestones"]) == 5
        assert [m["unlocked"] for m in dm["milestones"]] == [True, True, True, False, False]
        assert all({"level", "title", "unlocked", "description"} == set(m.keys()) for m in dm["milestones"])
        assert all(m["description"] for m in dm["milestones"])
        assert dm["promises"] == {"active": 1, "fulfilled": 1}

        # 3. Max level (score=80 and score=100): next_level_score is None, progress_percent is 100
        for score in (80, 100):
            async with get_db(isolate_test_database) as conn:
                await crud.update_character_affection(
                    conn,
                    user_id="default_user",
                    character_id=2,
                    updates=CharacterAffectionUpdate(affection_score=score),
                )
            rel_max = await client.get("/api/characters/relationship", params={"character_id": 2})
            assert rel_max.status_code == 200
            aff_max = rel_max.json()["affection"]
            assert aff_max["level"] == 5
            assert aff_max["next_level_score"] is None
            assert aff_max["progress_percent"] == 100
            assert all(m["unlocked"] for m in rel_max.json()["milestones"])

    async def test_custom_behavior_pack_sets_has_behavior_pack_custom_stage_and_milestones(
        self, isolate_test_database, tmp_path
    ):
        chars_dir = tmp_path / "characters"
        _create_pack_with_behavior(
            chars_dir,
            "shiori_pack",
            char_id="shiori",
            name="澄川栞",
            behavior_payload={
                "version": "1.0",
                "relationship_stages": [
                    {"min_score": 0, "title": "海风初遇", "prompt_guidance": "礼貌文静"},
                    {"min_score": 25, "title": "堤岸同行", "level_name": "海畔挚友", "prompt_guidance": "自然亲近"},
                    {"min_score": 65, "title": "潮声相守", "prompt_guidance": "柔软依恋"},
                ],
                "milestones": [
                    {
                        "id": "ms_walk",
                        "level": 2,
                        "min_score": 25,
                        "title": "黄昏堤岸散步",
                        "prompt_unlock": "主动邀请一起沿防波堤散步",
                    },
                    {
                        "id": "ms_letter",
                        "level": 4,
                        "min_score": 70,
                        "title": "海风手写信",
                        "prompt_unlock": "分享私藏诗集里的手写信",
                    },
                ],
            },
        )
        CharacterManager.get_instance(chars_dir).discover_characters()

        with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
            conn.execute(
                "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, "
                "ref_audio_path, prompt_text, is_default) VALUES (3, '澄川栞', 'a.ckpt', 'a.pth', 'a.wav', 'テスト', 1);"
            )
        async with get_db(isolate_test_database) as conn:
            await crud.update_character_affection(
                conn,
                user_id="default_user",
                character_id=3,
                updates=CharacterAffectionUpdate(affection_score=30, interaction_count=7),
            )

        async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as c:
            res = await c.get("/api/characters/relationship", params={"character_id": 3})

        assert res.status_code == 200
        data = res.json()
        assert data["character_id"] == 3
        assert data["character_name"] == "澄川栞"
        assert data["has_behavior_pack"] is True
        assert data["affection"] == {
            "score": 30,
            "level": 2,
            "stage_name": "海畔挚友",
            "next_level_score": 40,
            "progress_percent": 50,
            "interaction_count": 7,
        }
        assert data["milestones"] == [
            {
                "level": 2,
                "title": "黄昏堤岸散步",
                "unlocked": True,
                "description": "主动邀请一起沿防波堤散步",
            },
            {
                "level": 4,
                "title": "海风手写信",
                "unlocked": False,
                "description": "分享私藏诗集里的手写信",
            },
        ]
