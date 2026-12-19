"""Tests for cross-session global chat search (crud.search_messages & GET /api/chat/search)."""

from __future__ import annotations

import httpx
import pytest
from fastapi import FastAPI

from galgame2voice.database import crud
from galgame2voice.database.migrations import CURRENT_SCHEMA_VERSION
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.routers import chat as chat_router


@pytest.fixture
async def search_env(tmp_path, monkeypatch):
    db_path = tmp_path / "chat_search.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        p1 = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(name="Sakura", gpt_weights_path="", sovits_weights_path="", prompt_text=""),
        )
        p2 = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(name="Yuki", gpt_weights_path="", sovits_weights_path="", prompt_text=""),
        )

        await crud.upsert_session(conn, "s_sakura", title="樱花屋顶", voice_profile_id=p1.id)
        await crud.upsert_session(conn, "s_yuki", title="", voice_profile_id=p2.id)

        m1 = await crud.add_message(
            conn,
            MessageCreate(
                session_id="s_sakura",
                role="user",
                content_chinese="今天傍晚去天台看星星吧",
            ),
        )
        m2 = await crud.add_message(
            conn,
            MessageCreate(
                session_id="s_sakura",
                role="assistant",
                content_chinese="好呀，我们一起数星星！",
                content_japanese="うん、一緒に星を数えよう！",
                lines=[
                    {
                        "index": 0,
                        "zh": "好呀，我们一起数星星！",
                        "ja": "うん、一緒に星を数えよう！",
                        "emotion": "happy",
                        "act": {},
                        "audio": {"status": "skipped", "chunks": []},
                    },
                    {
                        "index": 1,
                        "zh": "听说今晚会有流星雨呢。",
                        "ja": "今夜は流星群が見られるらしいよ。",
                        "emotion": "gentle",
                        "act": {},
                        "audio": {"status": "skipped", "chunks": []},
                    },
                ],
            ),
        )
        m3 = await crud.add_message(
            conn,
            MessageCreate(
                session_id="s_yuki",
                role="user",
                content_chinese="测试特殊字符 100%_raw\\path 以及星星",
            ),
        )
        m4 = await crud.add_message(
            conn,
            MessageCreate(
                session_id="s_yuki",
                role="assistant",
                content_chinese="普通回复没有通配符",
                content_japanese="普通の返事だよ",
                lines=[
                    {
                        "index": 0,
                        "zh": "普通回复没有通配符",
                        "ja": "普通の返事だよ",
                        "emotion": "gentle",
                        "act": {},
                        "audio": {"status": "skipped", "chunks": []},
                    }
                ],
            ),
        )

        # Deterministic timestamps for ordering assertions
        await conn.execute("UPDATE messages SET created_at = '2026-01-01 10:00:00' WHERE id = ?;", (m1.id,))
        await conn.execute("UPDATE messages SET created_at = '2026-01-01 10:01:00' WHERE id = ?;", (m2.id,))
        await conn.execute("UPDATE messages SET created_at = '2026-01-01 10:02:00' WHERE id = ?;", (m3.id,))
        await conn.execute("UPDATE messages SET created_at = '2026-01-01 10:03:00' WHERE id = ?;", (m4.id,))
        await conn.commit()

    orig_get_db = chat_router.get_db
    monkeypatch.setattr(chat_router, "get_db", lambda: orig_get_db(db_path))

    app = FastAPI()
    app.include_router(chat_router.router)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield {
            "client": client,
            "db_path": db_path,
            "p1": p1,
            "p2": p2,
            "messages": (m1, m2, m3, m4),
        }


def test_schema_version_untouched():
    assert CURRENT_SCHEMA_VERSION == 7


@pytest.mark.asyncio
async def test_search_chinese_content_and_ordering(search_env):
    client = search_env["client"]
    resp = await client.get("/api/chat/search", params={"q": "星星"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["query"] == "星星"
    assert body["total"] == 3
    assert body["limit"] == 30
    assert body["offset"] == 0
    assert body["has_more"] is False
    ids = [r["message_id"] for r in body["results"]]
    m1, m2, m3, _ = search_env["messages"]
    assert ids == [m3.id, m2.id, m1.id]

    # Verify inferred session title for untitled session s_yuki and explicit title for s_sakura
    assert body["results"][0]["session_id"] == "s_yuki"
    assert body["results"][0]["session_title"].startswith("测试特殊字符")
    assert body["results"][1]["session_title"] == "樱花屋顶"
    assert body["results"][0]["created_at"].endswith("Z")
    assert "T" in body["results"][0]["created_at"]


@pytest.mark.asyncio
async def test_search_japanese_lines_json_clean_snippet(search_env):
    client = search_env["client"]
    resp = await client.get("/api/chat/search", params={"q": "流星群"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 1
    hit = body["results"][0]
    assert hit["session_id"] == "s_sakura"
    assert hit["role"] == "assistant"
    assert "流星群" in hit["snippet"]
    # Never leak raw JSON syntax in snippet
    assert "{" not in hit["snippet"]
    assert '"ja"' not in hit["snippet"]
    assert '"zh"' not in hit["snippet"]


@pytest.mark.asyncio
async def test_search_like_wildcard_escaping(search_env):
    client = search_env["client"]
    for token in ("100%", "_raw", "\\path"):
        resp = await client.get("/api/chat/search", params={"q": token})
        assert resp.status_code == 200
        body = resp.json()
        assert body["total"] == 1, f"Wildcard token {token!r} should match only literal message"
        assert body["results"][0]["session_id"] == "s_yuki"

    # A lone '%' must NOT match messages that don't contain a literal '%'
    resp_pct = await client.get("/api/chat/search", params={"q": "%"})
    assert resp_pct.status_code == 200
    assert resp_pct.json()["total"] == 1


@pytest.mark.asyncio
async def test_search_character_id_and_role_filters(search_env):
    client = search_env["client"]
    p1 = search_env["p1"]
    p2 = search_env["p2"]

    resp_char = await client.get("/api/chat/search", params={"q": "星星", "character_id": p1.id})
    assert resp_char.status_code == 200
    assert resp_char.json()["total"] == 2
    assert all(r["character_id"] == p1.id for r in resp_char.json()["results"])

    resp_role = await client.get("/api/chat/search", params={"q": "星星", "role": "assistant"})
    assert resp_role.status_code == 200
    assert resp_role.json()["total"] == 1
    assert resp_role.json()["results"][0]["role"] == "assistant"

    resp_both = await client.get(
        "/api/chat/search",
        params={"q": "星星", "character_id": p2.id, "role": "user"},
    )
    assert resp_both.status_code == 200
    assert resp_both.json()["total"] == 1
    assert resp_both.json()["results"][0]["session_id"] == "s_yuki"


@pytest.mark.asyncio
async def test_search_pagination_limit_offset_has_more(search_env):
    client = search_env["client"]
    page1 = (await client.get("/api/chat/search", params={"q": "星星", "limit": 2, "offset": 0})).json()
    assert page1["total"] == 3
    assert len(page1["results"]) == 2
    assert page1["has_more"] is True

    page2 = (await client.get("/api/chat/search", params={"q": "星星", "limit": 2, "offset": 2})).json()
    assert page2["total"] == 3
    assert len(page2["results"]) == 1
    assert page2["has_more"] is False
    assert page1["results"][0]["message_id"] != page2["results"][0]["message_id"]


async def _add_star_message(db_path, created_at: str) -> int:
    async with get_db(db_path) as conn:
        msg = await crud.add_message(
            conn,
            MessageCreate(session_id="s_sakura", role="user", content_chinese="又看到星星了"),
        )
        await conn.execute("UPDATE messages SET created_at = ? WHERE id = ?;", (created_at, msg.id))
        await conn.commit()
    return msg.id


@pytest.mark.asyncio
async def test_search_cursor_page_does_not_repeat_after_new_match(search_env):
    """A match added between pages used to shift OFFSET and repeat the last hit of page 1."""
    client = search_env["client"]
    page1 = (await client.get("/api/chat/search", params={"q": "星星", "limit": 2})).json()
    assert page1["total"] == 3
    assert page1["has_more"] is True
    assert page1["next_cursor"]

    await _add_star_message(search_env["db_path"], "2026-01-01 11:00:00")

    page2 = (
        await client.get("/api/chat/search", params={"q": "星星", "limit": 2, "cursor": page1["next_cursor"]})
    ).json()
    page1_ids = [hit["message_id"] for hit in page1["results"]]
    page2_ids = [hit["message_id"] for hit in page2["results"]]
    m1 = search_env["messages"][0]
    assert page2_ids == [m1.id]
    assert not set(page1_ids) & set(page2_ids)
    assert page2["has_more"] is False
    assert page2["next_cursor"] is None
    assert page2["total"] is None


@pytest.mark.asyncio
async def test_search_cursor_page_does_not_skip_after_deleting_shown_match(search_env):
    """Deleting a match already shown on page 1 used to shift OFFSET and skip an older hit."""
    client = search_env["client"]
    m1, m2, m3, _m4 = search_env["messages"]
    page1 = (await client.get("/api/chat/search", params={"q": "星星", "limit": 2})).json()
    assert [hit["message_id"] for hit in page1["results"]] == [m3.id, m2.id]

    async with get_db(search_env["db_path"]) as conn:
        await conn.execute("DELETE FROM messages WHERE id = ?;", (m3.id,))
        await conn.commit()

    page2 = (
        await client.get("/api/chat/search", params={"q": "星星", "limit": 2, "cursor": page1["next_cursor"]})
    ).json()
    assert [hit["message_id"] for hit in page2["results"]] == [m1.id]


@pytest.mark.asyncio
async def test_search_cursor_breaks_ties_on_equal_timestamps(search_env):
    client = search_env["client"]
    extra_ids = [await _add_star_message(search_env["db_path"], "2026-01-01 12:00:00") for _ in range(3)]
    seen: list[int] = []
    cursor = None
    while True:
        params = {"q": "星星", "limit": 2}
        if cursor:
            params["cursor"] = cursor
        page = (await client.get("/api/chat/search", params=params)).json()
        seen.extend(hit["message_id"] for hit in page["results"])
        cursor = page["next_cursor"]
        if not cursor:
            break
    m1, m2, m3, _m4 = search_env["messages"]
    assert seen == [*sorted(extra_ids, reverse=True), m3.id, m2.id, m1.id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"q": ""},
        {"q": "   \t\n  "},
        {"q": "a" * 201},
        {"q": "星星", "role": "system"},
        {"q": "星星", "role": "invalid"},
        {"q": "星星", "limit": 0},
        {"q": "星星", "limit": 101},
        {"q": "星星", "offset": -1},
        {"q": "星星", "cursor": "not-a-cursor"},
        {"q": "星星", "cursor": "WzEsMl0"},
    ],
)
async def test_search_validation_errors_return_422(search_env, params):
    client = search_env["client"]
    resp = await client.get("/api/chat/search", params=params)
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_search_ignores_json_metadata_keys_and_tolerates_corrupt_lines_json(
    tmp_path,
) -> None:
    """P1-4: Searching JSON keys/values like 'audio', 'status', 'skipped', 'gentle' must not match metadata."""
    import json

    db_path = tmp_path / "search_json.db"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        await crud.upsert_session(conn, session_id="s_meta", title="元数据测试")
        await crud.add_message(
            conn,
            MessageCreate(
                session_id="s_meta",
                role="assistant",
                content_chinese="今天天气真好。",
                content_japanese="今日はいい天気ですね。",
                lines_json=json.dumps(
                    [
                        {
                            "index": 0,
                            "zh": "今天天气真好。",
                            "ja": "今日はいい天気ですね。",
                            "emotion": "gentle",
                            "act": {"face": "smile"},
                            "audio": {"status": "skipped", "chunks": []},
                        }
                    ],
                    ensure_ascii=False,
                ),
            ),
        )
        # Corrupt lines_json row must not break json_each via OperationalError
        await conn.execute(
            "INSERT INTO messages (session_id, role, content_chinese, lines_json) VALUES (?, ?, ?, ?)",
            ("s_meta", "assistant", "损坏记录", "{corrupt_json"),
        )
        await conn.commit()

        for meta_term in ("audio", "status", "skipped", "gentle", "chunks", "face"):
            res = await crud.search_messages(conn, meta_term)
            assert res["total"] == 0, f"Metadata term {meta_term!r} should not match"

        hit_zh = await crud.search_messages(conn, "天气真好")
        assert hit_zh["total"] == 1
        hit_ja = await crud.search_messages(conn, "いい天気")
        assert hit_ja["total"] == 1


@pytest.mark.asyncio
async def test_search_survives_lines_json_whose_items_are_not_objects(tmp_path) -> None:
    """Valid JSON that is not a list of line objects must not turn every search into malformed JSON."""
    db_path = tmp_path / "search_shapes.db"
    await init_db(db_path)
    async with get_db(db_path) as conn:
        await crud.upsert_session(conn, session_id="s_shape", title="形状测试")
        await crud.add_message(
            conn,
            MessageCreate(session_id="s_shape", role="assistant", content_chinese="今天天气真好。"),
        )
        for raw in ('["天气真好"]', '{"zh": "天气真好"}', "[null, 3]", '"天气真好"'):
            await conn.execute(
                "INSERT INTO messages (session_id, role, content_chinese, lines_json) VALUES (?, ?, ?, ?)",
                ("s_shape", "assistant", "旧格式记录", raw),
            )
        await conn.commit()

        hit = await crud.search_messages(conn, "天气真好")
        assert [row["message_id"] for row in hit["results"]] == [1]
        assert (await crud.search_messages(conn, "旧格式"))["total"] == 4
        assert (await crud.search_messages(conn, "没有这句话"))["total"] == 0
