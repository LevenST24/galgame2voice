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


class _SqlSpyConnection:
    """Thin proxy around aiosqlite.Connection that records executed SQL statements."""

    def __init__(self, conn):
        self._conn = conn
        self.executed_sqls: list[str] = []

    @property
    def row_factory(self):
        return self._conn.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._conn.row_factory = value

    async def execute(self, sql, parameters=()):
        self.executed_sqls.append(sql)
        return await self._conn.execute(sql, parameters)


@pytest.mark.asyncio
async def test_search_past_end_offset_runs_single_query_without_second_count(search_env):
    """When offset > total, search_messages must not run a second SELECT COUNT(*) scan."""
    async with get_db(search_env["db_path"]) as conn:
        spy = _SqlSpyConnection(conn)
        res = await crud.search_messages(spy, "星星", limit=2, offset=10)

    assert res["total"] == 3
    assert res["results"] == []
    assert res["has_more"] is False
    assert res["next_cursor"] is None
    assert res["offset"] == 10
    assert len(spy.executed_sqls) == 1, f"Expected 1 SQL query, got {len(spy.executed_sqls)}: {spy.executed_sqls}"


@pytest.mark.asyncio
async def test_search_parses_lines_json_once_per_row_and_avoids_redundant_sql_json_extract(
    search_env,
    monkeypatch,
):
    """Happy-path search must use single-parse JSON traversal (no json_valid/json_extract) and parse lines_json once per row in Python."""
    import json as std_json
    from galgame2voice.database.crud_modules import session_search

    loads_calls: list[str] = []
    real_loads = std_json.loads

    def _counting_loads(s, *args, **kwargs):
        loads_calls.append(s)
        return real_loads(s, *args, **kwargs)

    monkeypatch.setattr(session_search.json, "loads", _counting_loads)

    async with get_db(search_env["db_path"]) as conn:
        spy = _SqlSpyConnection(conn)
        res = await crud.search_messages(spy, "流星群")

    assert res["total"] == 1
    assert len(res["results"]) == 1
    assert len(loads_calls) == 1
    assert len(spy.executed_sqls) == 1
    sql_lower = spy.executed_sqls[0].lower()
    assert "json_extract" not in sql_lower, f"Unexpected json_extract in SQL: {spy.executed_sqls[0]}"
    assert "json_valid" not in sql_lower, f"Unexpected json_valid on happy path SQL: {spy.executed_sqls[0]}"


async def _reference_search_messages(
    conn,
    query: str,
    *,
    character_id: int | None = None,
    role: str | None = None,
    limit: int = 30,
    offset: int = 0,
    cursor: str | None = None,
) -> dict:
    """Exact pre-optimization search_messages implementation kept as an equivalence oracle."""
    import sqlite3

    import aiosqlite

    from galgame2voice.database.crud_modules.session_search import (
        _RE_WHITESPACE,
        _build_search_snippet,
        _decode_cursor,
        _empty_page,
        _encode_cursor,
        _escape_like_pattern,
        _normalize_iso_timestamp,
    )

    trimmed = (query or "").strip()
    after = _decode_cursor(cursor) if cursor else None
    if not trimmed:
        return _empty_page("", limit, offset, 0)

    pattern = _escape_like_pattern(trimmed)
    where_clauses = [
        "("
        "LOWER(COALESCE(m.content_chinese, '')) LIKE LOWER(?) ESCAPE '\\' "
        "OR LOWER(COALESCE(m.content_japanese, '')) LIKE LOWER(?) ESCAPE '\\' "
        "OR ("
        "m.lines_json IS NOT NULL "
        "AND json_valid(m.lines_json) "
        "AND EXISTS ("
        "SELECT 1 FROM json_each(m.lines_json) AS je "
        "WHERE LOWER(COALESCE(CASE WHEN je.type = 'object' THEN json_extract(je.value, '$.zh') END, '')) LIKE LOWER(?) ESCAPE '\\' "
        "OR LOWER(COALESCE(CASE WHEN je.type = 'object' THEN json_extract(je.value, '$.ja') END, '')) LIKE LOWER(?) ESCAPE '\\'"
        ")"
        ")"
        ")"
    ]
    params = [pattern, pattern, pattern, pattern]

    if character_id is not None:
        where_clauses.append("s.voice_profile_id = ?")
        params.append(character_id)
    if role is not None:
        where_clauses.append("m.role = ?")
        params.append(role)
    if after is not None:
        where_clauses.append("(m.created_at < ? OR (m.created_at = ? AND m.id < ?))")
        params.extend([after[0], after[0], after[1]])

    where_sql = " AND ".join(where_clauses)
    total_sql = "NULL" if after is not None else "COUNT(*) OVER ()"
    page_offset = 0 if after is not None else offset
    conn.row_factory = aiosqlite.Row
    try:
        rows_cur = await conn.execute(
            f"""
            SELECT
                m.id AS message_id,
                m.session_id AS session_id,
                s.title AS session_title,
                (SELECT fm.content_chinese
                 FROM messages fm
                 WHERE fm.session_id = s.id AND fm.role = 'user'
                 ORDER BY fm.id ASC LIMIT 1) AS first_user_message,
                s.voice_profile_id AS character_id,
                m.role AS role,
                m.content_chinese AS content_chinese,
                m.content_japanese AS content_japanese,
                m.lines_json AS lines_json,
                m.created_at AS created_at,
                {total_sql} AS total_matches
            FROM messages m
            INNER JOIN sessions s ON s.id = m.session_id
            WHERE {where_sql}
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT ? OFFSET ?;
            """,
            [*params, limit + 1, page_offset],
        )
        rows = list(await rows_cur.fetchall())
    except (sqlite3.OperationalError, aiosqlite.OperationalError) as exc:
        if "no such table" in str(exc).lower():
            return _empty_page(trimmed, limit, offset, None if after is not None else 0)
        raise

    total = None
    if after is None:
        if rows:
            total = int(rows[0]["total_matches"])
        elif offset > 0:
            count_cur = await conn.execute(
                f"""
                SELECT COUNT(*) AS cnt
                FROM messages m
                INNER JOIN sessions s ON s.id = m.session_id
                WHERE {where_sql};
                """,
                params,
            )
            count_row = await count_cur.fetchone()
            total = int(count_row["cnt"]) if count_row else 0
        else:
            total = 0

    has_more = len(rows) > limit
    rows = rows[:limit]

    results = []
    for row in rows:
        title = str(row["session_title"] or "").strip()
        if not title:
            first_user = str(row["first_user_message"] or "").strip()
            title = _RE_WHITESPACE.sub(" ", first_user).strip()[:24] if first_user else "新对话"
        snippet = _build_search_snippet(
            trimmed,
            row["content_chinese"],
            row["content_japanese"],
            row["lines_json"],
        )
        results.append(
            {
                "message_id": int(row["message_id"]),
                "session_id": str(row["session_id"]),
                "session_title": title,
                "character_id": int(row["character_id"]) if row["character_id"] is not None else None,
                "role": str(row["role"]),
                "snippet": snippet,
                "created_at": _normalize_iso_timestamp(row["created_at"]),
            }
        )

    next_cursor = _encode_cursor(rows[-1]["created_at"], rows[-1]["message_id"]) if has_more and rows else None
    return {
        "query": trimmed,
        "total": total,
        "limit": limit,
        "offset": page_offset,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "results": results,
    }


@pytest.mark.asyncio
async def test_search_optimized_matches_reference_on_random_dataset(tmp_path) -> None:
    """Optimized search_messages must match the pre-optimization oracle exactly across all pages and edge cases."""
    import json
    import random

    rng = random.Random(20261221)
    db_path = tmp_path / "search_equiv.db"
    await init_db(db_path)

    async with get_db(db_path) as conn:
        profile_ids = []
        for idx in range(3):
            p = await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name=f"Char{idx}",
                    gpt_weights_path="",
                    sovits_weights_path="",
                    prompt_text="",
                ),
            )
            profile_ids.append(p.id)

        sessions = []
        for i in range(25):
            # Include blank titles and non-ASCII whitespace-only titles
            if i % 5 == 0:
                title = ""
            elif i % 5 == 1:
                title = "\u3000  \t"
            else:
                title = f"会话_{i}"
            char_id = profile_ids[i % len(profile_ids)] if i % 4 != 0 else None
            sessions.append((f"eq_s_{i:02d}", title, char_id))
        await conn.executemany(
            "INSERT INTO sessions (id, title, voice_profile_id) VALUES (?, ?, ?);",
            sessions,
        )

        zh_fragments = [
            "今天天气真好",
            "晚上一起去看星星吧",
            "这是普通对话",
            "100%Match",
            "Alpha_Beta",
            "C:\\Temp\\File",
            'say "hi"',
            "line1\nline2",
            "slash/value",
            "tab\there",
            "corrupt_json",
        ]
        ja_fragments = [
            "今日もいい天気ですね",
            "一緒に星を見よう",
            "普通の返事",
            "秘密の約束",
            "Alpha_Beta",
            "100%Match",
        ]
        non_object_jsons = ['["x"]', '{"zh": "天气真好"}', "[null, 3]", '"天气真好"']
        corrupt_jsons = ["{corrupt_json", "[unclosed"]

        rows = []
        for i in range(2500):
            sid = f"eq_s_{i % 25:02d}"
            role = "assistant" if i % 2 == 1 else "user"
            # Intentionally create frequent equal timestamps to stress tie-breaking
            ts = f"2026-01-{(i // 200) % 28 + 1:02d} {(i // 40) % 24:02d}:{(i // 10) % 60:02d}:00"
            zh = f"{rng.choice(zh_fragments)} {rng.choice(zh_fragments)} #{i}" if rng.random() < 0.7 else ""
            ja = f"{rng.choice(ja_fragments)} #{i}" if (role == "assistant" and rng.random() < 0.7) else ""

            lines_json = None
            if i % 2 == 1:
                pick = rng.random()
                if pick < 0.02:
                    lines_json = rng.choice(corrupt_jsons)
                elif pick < 0.04:
                    lines_json = rng.choice(non_object_jsons)
                else:
                    n_lines = rng.randint(1, 4)
                    lines = []
                    for li in range(n_lines):
                        lzh = rng.choice(zh_fragments)
                        lja = rng.choice(ja_fragments)
                        if i % 73 == 0 and li == n_lines - 1:
                            lzh += " 仅分句中文词"
                        if i % 89 == 0 and li == n_lines - 1:
                            lja += " 分句限定ワード"
                        if i % 97 == 0 and li == 0:
                            lzh += ' escaped\\path "hi"\nnext'
                        if i % 101 == 0 and li == 0:
                            lzh += " slash/escaped"
                        lines.append(
                            {
                                "index": li,
                                "zh": lzh,
                                "ja": lja,
                                "emotion": "gentle",
                                "act": {"face": "smile"},
                                "audio": {"status": "skipped", "chunks": []},
                            }
                        )
                    # Mix ensure_ascii=True (\uXXXX) and ensure_ascii=False
                    ensure_ascii = i % 17 == 0
                    lines_json = json.dumps(lines, ensure_ascii=ensure_ascii)
            elif i % 31 == 0:
                # Non-string zh/ja edge case in lines_json
                lines_json = json.dumps([{"zh": 12345, "ja": True}], ensure_ascii=False)

            rows.append((sid, role, zh, ja, lines_json, ts))

        await conn.executemany(
            """
            INSERT INTO messages (session_id, role, content_chinese, content_japanese, lines_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?);
            """,
            rows,
        )
        await conn.commit()

        queries = [
            "天气真好",
            "秘密の約束",
            "仅分句中文词",
            "分句限定ワード",
            "%",
            "_",
            "\\",
            "c:\\temp\\file",
            'say "hi"',
            "line1\nline2",
            "slash/escaped",
            "alpha_beta",
            "100%match",
            "audio",
            "status",
            "skipped",
            "gentle",
            "face",
            "chunks",
            "corrupt_json",
            "完全不存在_miss_xyz",
            "234",
            "   ",
        ]

        # Full cursor walk + offset (including past-end) across all queries
        for q in queries:
            cursor = None
            while True:
                got = await crud.search_messages(conn, q, limit=17, cursor=cursor)
                exp = await _reference_search_messages(conn, q, limit=17, cursor=cursor)
                assert got == exp, f"Mismatch for query={q!r}, cursor={cursor!r}"
                cursor = got["next_cursor"]
                if not cursor:
                    break

            for off in (0, 10, 5000):
                got = await crud.search_messages(conn, q, limit=15, offset=off)
                exp = await _reference_search_messages(conn, q, limit=15, offset=off)
                assert got == exp, f"Mismatch for query={q!r}, offset={off}"

        # Filter combinations (character_id & role)
        for char_id in (None, profile_ids[0]):
            for role in (None, "user", "assistant"):
                for q in ("天气真好", "alpha_beta", "仅分句中文词"):
                    got = await crud.search_messages(conn, q, character_id=char_id, role=role, limit=13)
                    exp = await _reference_search_messages(conn, q, character_id=char_id, role=role, limit=13)
                    assert got == exp, f"Mismatch for q={q!r}, char={char_id}, role={role}"
