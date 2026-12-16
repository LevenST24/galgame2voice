"""E2E FastAPI + SQLite tests for session search, cursor paging, forking, renaming, and deleting."""

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.main import create_app
from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db


def _make_client() -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=create_app()),
        base_url="http://127.0.0.1:8080",
    )


async def _seed_messages(session_id: str, count: int, *, prefix: str = "msg") -> list[int]:
    ids: list[int] = []
    async with get_db() as conn:
        for i in range(1, count + 1):
            role = "user" if i % 2 == 1 else "assistant"
            msg = await crud.add_message(
                conn,
                MessageCreate(
                    session_id=session_id,
                    role=role,
                    content_chinese=f"{prefix} 中文内容 {i}",
                    content_japanese=f"{prefix} 日本語 {i}",
                ),
            )
            ids.append(msg.id)
    return ids


@pytest.mark.asyncio
async def test_session_list_paging_rename_and_delete():
    async with _make_client() as client:
        for idx in range(4):
            resp = await client.post(
                "/api/chat/sessions",
                json={"id": f"sess-page-{idx}", "title": f"Session {idx}"},
            )
            assert resp.status_code == 200

        page1 = await client.get("/api/chat/sessions", params={"limit": 2, "offset": 0})
        assert page1.status_code == 200
        data1 = page1.json()
        assert data1["count"] == 2
        assert data1["has_more"] is True

        page2 = await client.get("/api/chat/sessions", params={"limit": 2, "offset": 2})
        assert page2.status_code == 200
        data2 = page2.json()
        assert data2["count"] == 2
        assert data2["has_more"] is False

        ids_p1 = {s["id"] for s in data1["sessions"]}
        ids_p2 = {s["id"] for s in data2["sessions"]}
        assert ids_p1.isdisjoint(ids_p2)

        renamed = await client.patch(
            "/api/chat/sessions/sess-page-0",
            json={"title": "Renamed Title"},
        )
        assert renamed.status_code == 200
        assert renamed.json()["title"] == "Renamed Title"

        deleted = await client.delete("/api/chat/sessions/sess-page-0")
        assert deleted.status_code == 200
        assert deleted.json()["success"] is True

        missing_rename = await client.patch(
            "/api/chat/sessions/sess-page-0",
            json={"title": "Ghost"},
        )
        assert missing_rename.status_code == 404

        missing_delete = await client.delete("/api/chat/sessions/sess-page-0")
        assert missing_delete.status_code == 200
        assert missing_delete.json()["success"] is False
        assert missing_delete.json()["status"] == "not_found"


@pytest.mark.asyncio
async def test_history_before_id_cursor_pagination():
    session_id = "sess-cursor"
    async with _make_client() as client:
        await client.post("/api/chat/sessions", json={"id": session_id, "title": "Cursor"})
        seeded_ids = await _seed_messages(session_id, 5, prefix="turn")

        p1 = await client.get("/api/chat/history", params={"session_id": session_id, "limit": 2})
        assert p1.status_code == 200
        d1 = p1.json()
        assert d1["count"] == 2
        assert d1["has_more"] is True
        assert [m["id"] for m in d1["messages"]] == seeded_ids[3:5]
        assert d1["oldest_id"] == seeded_ids[3]

        p2 = await client.get(
            "/api/chat/history",
            params={"session_id": session_id, "limit": 2, "before_id": d1["oldest_id"]},
        )
        assert p2.status_code == 200
        d2 = p2.json()
        assert d2["count"] == 2
        assert d2["has_more"] is True
        assert [m["id"] for m in d2["messages"]] == seeded_ids[1:3]
        assert d2["oldest_id"] == seeded_ids[1]

        p3 = await client.get(
            "/api/chat/history",
            params={"session_id": session_id, "limit": 2, "before_id": d2["oldest_id"]},
        )
        assert p3.status_code == 200
        d3 = p3.json()
        assert d3["count"] == 1
        assert d3["has_more"] is False
        assert [m["id"] for m in d3["messages"]] == seeded_ids[0:1]


@pytest.mark.asyncio
async def test_search_cjk_like_escaping_and_filters():
    async with _make_client() as client:
        async with get_db() as conn:
            vp = await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name="Natsume",
                    gpt_weights_path="w.ckpt",
                    sovits_weights_path="w.pth",
                    ref_audio_path="r.wav",
                    prompt_text="hi",
                ),
            )
            vp_id = vp.id
            await crud.upsert_session(conn, "sess-search-1", title="Search 1", voice_profile_id=vp_id)
            await crud.upsert_session(conn, "sess-search-2", title="Search 2")
            await crud.add_message(
                conn,
                MessageCreate(
                    session_id="sess-search-1",
                    role="user",
                    content_chinese="折扣 50% 优惠",
                    content_japanese="50% 割引",
                ),
            )
            await crud.add_message(
                conn,
                MessageCreate(
                    session_id="sess-search-1",
                    role="assistant",
                    content_chinese="普通文本 500 元",
                    content_japanese="普通のテキスト",
                ),
            )
            await crud.add_message(
                conn,
                MessageCreate(
                    session_id="sess-search-2",
                    role="user",
                    content_chinese="file_name_test",
                    content_japanese="fileXnameXtest",
                ),
            )

        # Escaped '%' should match literal '50%' only, not '500'
        pct = await client.get("/api/chat/search", params={"q": "50%"})
        assert pct.status_code == 200
        pct_items = pct.json()["results"]
        assert len(pct_items) == 1
        assert "50%" in pct_items[0]["snippet"]

        # Escaped '_' should match literal 'file_name_test' only, not 'fileXnameXtest'
        und = await client.get("/api/chat/search", params={"q": "file_name"})
        assert und.status_code == 200
        und_items = und.json()["results"]
        assert len(und_items) == 1
        assert "file_name_test" in und_items[0]["snippet"]

        # CJK + character_id + role filter
        cjk = await client.get(
            "/api/chat/search",
            params={"q": "优惠", "character_id": vp_id, "role": "user"},
        )
        assert cjk.status_code == 200
        assert len(cjk.json()["results"]) == 1

        # Validation errors
        empty_q = await client.get("/api/chat/search", params={"q": "   "})
        assert empty_q.status_code == 422

        bad_role = await client.get("/api/chat/search", params={"q": "优惠", "role": "system"})
        assert bad_role.status_code == 422


@pytest.mark.asyncio
async def test_fork_session_anchor_and_isolation():
    orig_id = "sess-orig"
    async with _make_client() as client:
        await client.post("/api/chat/sessions", json={"id": orig_id, "title": "Main Route"})
        msg_ids = await _seed_messages(orig_id, 4, prefix="route")

        # Fork up to the 2nd message with a custom title
        fork_resp = await client.post(
            f"/api/chat/sessions/{orig_id}/fork",
            json={"up_to_message_id": msg_ids[1], "title": "Branch A"},
        )
        assert fork_resp.status_code == 200
        fork_data = fork_resp.json()
        fork_id = fork_data["session"]["id"]
        assert fork_id != orig_id
        assert fork_data["session"]["title"] == "Branch A"

        fork_hist = await client.get("/api/chat/history", params={"session_id": fork_id})
        assert fork_hist.status_code == 200
        assert fork_hist.json()["count"] == 2

        # Mutating the fork does not affect the original session
        await _seed_messages(fork_id, 1, prefix="branch-only")
        orig_hist = await client.get("/api/chat/history", params={"session_id": orig_id})
        assert orig_hist.status_code == 200
        assert orig_hist.json()["count"] == 4

        # Deleting the fork leaves the original intact
        del_fork = await client.delete(f"/api/chat/sessions/{fork_id}")
        assert del_fork.status_code == 200
        assert del_fork.json()["success"] is True

        orig_hist_after = await client.get("/api/chat/history", params={"session_id": orig_id})
        assert orig_hist_after.json()["count"] == 4

        # Forking non-existent session or anchor returns 404
        missing_sess = await client.post("/api/chat/sessions/no-such-session/fork", json={})
        assert missing_sess.status_code == 404

        missing_anchor = await client.post(
            f"/api/chat/sessions/{orig_id}/fork",
            json={"up_to_message_id": 999999},
        )
        assert missing_anchor.status_code == 404
