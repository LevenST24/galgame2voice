"""Tests for deduplicated, cancellable, single-flight voice switch pre-warmup and route wiring."""

from __future__ import annotations

import asyncio
import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import tts_scheduler, voice_manager
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.voice_manager import (
    WARMUP_PROBE_TEXT,
    VoiceManager,
    get_initialized_voice_manager,
    set_voice_manager,
)

BASE_URL = "http://127.0.0.1:8080"


@pytest.fixture
async def warmup_stack(monkeypatch, mock_gpt_sovits):
    db_path = str(get_settings().db_path)
    await init_db(db_path)
    async with get_db(db_path) as conn:
        profiles = [
            await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name=f"Voice {label}",
                    gpt_weights_path=f"weights/{label}.ckpt",
                    sovits_weights_path=f"weights/{label}.pth",
                    ref_audio_path=f"refs/{label}.wav",
                    prompt_text=f"テスト{label}",
                    prompt_lang="ja",
                ),
            )
            for label in ("A", "B", "C")
        ]
        assert await crud.set_active_voice_profile(conn, profiles[0].id)

    scheduler = tts_scheduler.TtsScheduler()
    monkeypatch.setattr(tts_scheduler, "get_tts_scheduler", lambda: scheduler)

    client = GptSovitsClient(server=mock_gpt_sovits)
    manager = VoiceManager(client, db_path=db_path)
    monkeypatch.setattr(manager, "_check_switch_memory_guard", lambda force: None)
    monkeypatch.setattr(voice_manager, "release_system_memory", lambda: None)

    try:
        yield SimpleNamespace(
            db_path=db_path,
            profiles=profiles,
            a=profiles[0],
            b=profiles[1],
            c=profiles[2],
            client=client,
            manager=manager,
            server=mock_gpt_sovits,
            scheduler=scheduler,
        )
    finally:
        await manager.aclose()
        await scheduler.aclose()
        await client.aclose()


def _gpt_weight_loads(server) -> list[str]:
    return [
        str(call["payload"].get("weights_path", ""))
        for call in server.call_history
        if call["endpoint"] == "/set_gpt_weights"
    ]


def _probe_tts_calls(server) -> list[dict]:
    return [
        call
        for call in server.call_history
        if call["endpoint"] == "/tts" and call["payload"].get("text") == WARMUP_PROBE_TEXT
    ]


class TestSingleFlightAndGenerationDeduplication:
    async def test_single_flight_deduplicates_concurrent_warmups_for_same_profile(self, warmup_stack, monkeypatch):
        entered, release = asyncio.Event(), asyncio.Event()
        health_calls = 0

        async def gated_health():
            nonlocal health_calls
            health_calls += 1
            entered.set()
            await release.wait()
            return {"connected": True}

        monkeypatch.setattr(warmup_stack.client, "check_health", gated_health)

        t1 = warmup_stack.manager.schedule_profile_warmup(warmup_stack.a.id)
        assert isinstance(t1, asyncio.Task)
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        # Equivalent identifiers (int id, numeric string, profile model) coalesce onto the same Task.
        t2 = warmup_stack.manager.schedule_profile_warmup(warmup_stack.a.id)
        t3 = warmup_stack.manager.schedule_profile_warmup(str(warmup_stack.a.id))
        t4 = warmup_stack.manager.schedule_profile_warmup(warmup_stack.a)
        assert t2 is t1 and t3 is t1 and t4 is t1
        assert warmup_stack.manager.warmup_generation == 1

        release.set()
        assert await asyncio.wait_for(t1, timeout=5.0) is True
        assert health_calls == 1
        assert _gpt_weight_loads(warmup_stack.server) == ["weights/A.ckpt"]
        assert len(_probe_tts_calls(warmup_stack.server)) == 1

        # Already-warmed profile skips redundant scheduling unless force=True.
        assert warmup_stack.manager.schedule_profile_warmup(warmup_stack.a.id) is None
        assert health_calls == 1

        forced = warmup_stack.manager.schedule_profile_warmup(warmup_stack.a.id, force=True)
        assert isinstance(forced, asyncio.Task)
        assert await asyncio.wait_for(forced, timeout=5.0) is True
        assert health_calls == 2

    @pytest.mark.parametrize("pause_stage", ["health", "scheduler"])
    async def test_rapid_a_to_b_to_c_cancels_stale_warmups_and_only_loads_c(
        self, warmup_stack, monkeypatch, pause_stage: str
    ):
        first_entered, release = asyncio.Event(), asyncio.Event()

        if pause_stage == "health":
            async def gated_health():
                if not first_entered.is_set():
                    first_entered.set()
                    await release.wait()
                return {"connected": True}

            monkeypatch.setattr(warmup_stack.client, "check_health", gated_health)
        else:
            orig_schedule = warmup_stack.scheduler.schedule

            async def gated_schedule(coro_fn, **kwargs):
                if not first_entered.is_set():
                    first_entered.set()
                    await release.wait()
                return await orig_schedule(coro_fn, **kwargs)

            monkeypatch.setattr(warmup_stack.scheduler, "schedule", gated_schedule)

        task_a = warmup_stack.manager.schedule_profile_warmup(warmup_stack.a.id)
        assert isinstance(task_a, asyncio.Task)
        await asyncio.wait_for(first_entered.wait(), timeout=2.0)
        assert warmup_stack.manager.warmup_generation == 1

        # Rapidly switch intent A -> B -> C while A is still pending.
        task_b = warmup_stack.manager.schedule_profile_warmup(warmup_stack.b.id)
        assert isinstance(task_b, asyncio.Task)
        assert warmup_stack.manager.warmup_generation == 2

        task_c = warmup_stack.manager.schedule_profile_warmup(warmup_stack.c.id)
        assert isinstance(task_c, asyncio.Task)
        assert warmup_stack.manager.warmup_generation == 3

        release.set()
        results = await asyncio.wait_for(
            asyncio.gather(task_a, task_b, task_c, return_exceptions=True),
            timeout=5.0,
        )
        assert isinstance(results[0], asyncio.CancelledError)
        assert isinstance(results[1], asyncio.CancelledError)
        assert results[2] is True

        # Only C loaded GPT weights and ran the probe; A and B never touched the engine weights!
        assert _gpt_weight_loads(warmup_stack.server) == ["weights/C.ckpt"]
        assert len(_probe_tts_calls(warmup_stack.server)) == 1
        assert warmup_stack.manager.active_profile.id == warmup_stack.c.id

        # Background warmup never mutates the saved SQLite default active profile.
        async with get_db(warmup_stack.db_path) as conn:
            saved = await crud.get_active_voice_profile(conn)
        assert saved is not None and saved.id == warmup_stack.a.id

    async def test_explicit_switch_profile_cancels_inflight_warmup_paused_in_probe_under_lock(
        self, warmup_stack, monkeypatch
    ):
        probe_entered = asyncio.Event()
        never_released = asyncio.Event()
        orig_synthesize = warmup_stack.client.synthesize

        async def stalled_probe(text, options=None, **kwargs):
            if text == WARMUP_PROBE_TEXT and not probe_entered.is_set():
                probe_entered.set()
                await never_released.wait()
            return await orig_synthesize(text, options=options, **kwargs)

        monkeypatch.setattr(warmup_stack.client, "synthesize", stalled_probe)

        warmup_a = warmup_stack.manager.schedule_profile_warmup(warmup_stack.a.id)
        assert isinstance(warmup_a, asyncio.Task)
        await asyncio.wait_for(probe_entered.wait(), timeout=2.0)
        assert warmup_stack.manager.switch_lock.locked()

        # Explicit switch_profile(B) must cancel the stalled scheduled warmup immediately
        # rather than blocking behind switch_lock waiting for never_released.
        switched = await asyncio.wait_for(
            warmup_stack.manager.switch_profile(warmup_stack.b, persist=False),
            timeout=2.0,
        )
        assert switched is True
        assert warmup_stack.manager.active_profile.id == warmup_stack.b.id
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(warmup_a, timeout=2.0)
        assert not warmup_stack.manager.switch_lock.locked()

        # Also verify the HTTP /api/voice/switch path cancels a stalled scheduled warmup under switch_lock.
        probe_entered.clear()
        set_voice_manager(warmup_stack.manager)
        warmup_b = warmup_stack.manager.schedule_profile_warmup(warmup_stack.b.id, force=True)
        assert isinstance(warmup_b, asyncio.Task)
        await asyncio.wait_for(probe_entered.wait(), timeout=2.0)
        assert warmup_stack.manager.switch_lock.locked()

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as http:
            resp = await asyncio.wait_for(
                http.post("/api/voice/switch", json={"profile_id": warmup_stack.c.id}),
                timeout=2.0,
            )
        assert resp.status_code == 200, resp.text
        assert warmup_stack.manager.active_profile.id == warmup_stack.c.id
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(warmup_b, timeout=2.0)


class TestOfflineUnconfiguredAndLifecycleCleanup:
    async def test_offline_and_unconfigured_engine_never_raises_or_makes_network_calls(
        self, warmup_stack, monkeypatch
    ):
        # 1. Engine offline -> returns False cleanly, zero weight loads
        warmup_stack.server.set_online(False)
        task = warmup_stack.manager.schedule_profile_warmup(warmup_stack.b.id)
        assert isinstance(task, asyncio.Task)
        assert await asyncio.wait_for(task, timeout=5.0) is False
        assert _gpt_weight_loads(warmup_stack.server) == []
        assert _probe_tts_calls(warmup_stack.server) == []

        # 2. Engine endpoint unconfigured -> never calls check_health or opens network sockets
        check_health_spy = AsyncMock(return_value={"connected": True})
        unconfigured_client = GptSovitsClient(base_url="", server=None)
        monkeypatch.setattr(unconfigured_client, "check_health", check_health_spy)
        vm = VoiceManager(unconfigured_client, db_path=warmup_stack.db_path)
        try:
            task2 = vm.schedule_profile_warmup(warmup_stack.b.id)
            assert isinstance(task2, asyncio.Task)
            assert await asyncio.wait_for(task2, timeout=5.0) is False
            check_health_spy.assert_not_awaited()
        finally:
            await vm.aclose()
            await unconfigured_client.aclose()

    def test_schedule_without_running_loop_and_invalid_targets_are_safe_noops(self, mock_gpt_sovits, temp_db_path):
        vm = VoiceManager(GptSovitsClient(server=mock_gpt_sovits), db_path=temp_db_path)
        assert vm.schedule_profile_warmup(1) is None
        assert vm.schedule_profile_warmup(0) is None
        assert vm.schedule_profile_warmup(-5) is None
        assert vm.schedule_profile_warmup("") is None
        assert vm.schedule_profile_warmup(False) is None

    async def test_aclose_cancels_pending_warmup_and_blocks_post_shutdown_scheduling(
        self, warmup_stack, monkeypatch
    ):
        reported = []
        asyncio.get_running_loop().set_exception_handler(lambda _loop, ctx: reported.append(ctx))

        entered = asyncio.Event()

        async def stalled_health():
            entered.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(warmup_stack.client, "check_health", stalled_health)
        task = warmup_stack.manager.schedule_profile_warmup(warmup_stack.b.id)
        assert isinstance(task, asyncio.Task)
        await asyncio.wait_for(entered.wait(), timeout=2.0)

        await asyncio.wait_for(warmup_stack.manager.aclose(), timeout=2.0)
        assert task.cancelled()
        assert not warmup_stack.manager._bg_tasks
        assert not warmup_stack.manager._warmup_tasks
        assert warmup_stack.manager.schedule_profile_warmup(warmup_stack.c.id) is None

        gc.collect()
        await asyncio.sleep(0)
        assert reported == [], f"Unretrieved background exception leaked: {reported}"


class TestRouteWiringAndOfflineIsolation:
    async def test_voice_switch_and_session_routes_trigger_nonblocking_deduplicated_warmup(
        self, warmup_stack, monkeypatch
    ):
        set_voice_manager(warmup_stack.manager)
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow_health():
            entered.set()
            await release.wait()
            return {"connected": True}

        monkeypatch.setattr(warmup_stack.client, "check_health", slow_health)

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as http:
            # 1. Binding a session triggers non-blocking warmup (HTTP 200 returns while health is still blocked).
            up_res = await asyncio.wait_for(
                http.post(
                    "/api/chat/sessions",
                    json={"id": "sess_b", "title": "B会话", "voice_profile_id": warmup_stack.b.id},
                ),
                timeout=2.0,
            )
            assert up_res.status_code == 200, up_res.text
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            in_flight_b = warmup_stack.manager._active_warmup_task
            assert isinstance(in_flight_b, asyncio.Task)

            # 2. Read-only GET /api/chat/history must NOT trigger or supersede GPU warmup!
            hist_b = await asyncio.wait_for(
                http.get("/api/chat/history", params={"session_id": "sess_b"}),
                timeout=2.0,
            )
            assert hist_b.status_code == 200, hist_b.text
            assert warmup_stack.manager._active_warmup_task is in_flight_b

            # 3. Read-only GET /api/chat/history for another session also triggers zero warmup;
            #    explicitly binding via POST /api/chat/sessions supersedes and cancels B's pending warmup!
            async with get_db(warmup_stack.db_path) as conn:
                await crud.upsert_session(
                    conn, session_id="sess_c", title="C会话", voice_profile_id=warmup_stack.c.id,
                    update_voice_binding=True,
                )
            hist_c = await asyncio.wait_for(
                http.get("/api/chat/history", params={"session_id": "sess_c"}),
                timeout=2.0,
            )
            assert hist_c.status_code == 200, hist_c.text
            assert warmup_stack.manager._active_warmup_task is in_flight_b

            up_c = await asyncio.wait_for(
                http.post(
                    "/api/chat/sessions",
                    json={"id": "sess_c", "title": "C会话", "voice_profile_id": warmup_stack.c.id},
                ),
                timeout=2.0,
            )
            assert up_c.status_code == 200, up_c.text
            in_flight_c = warmup_stack.manager._active_warmup_task
            assert isinstance(in_flight_c, asyncio.Task) and in_flight_c is not in_flight_b

            release.set()
            await asyncio.wait_for(
                asyncio.gather(in_flight_b, in_flight_c, return_exceptions=True),
                timeout=5.0,
            )
            assert in_flight_b.cancelled()
            assert _gpt_weight_loads(warmup_stack.server) == ["weights/C.ckpt"]
            assert warmup_stack.manager.active_profile.id == warmup_stack.c.id

            # 4. Pagination (before_id) and title-only session update do not schedule warmups.
            warmup_spy = []
            orig_schedule = warmup_stack.manager.schedule_profile_warmup

            def spy(target=None, **kw):
                warmup_spy.append(target)
                return orig_schedule(target, **kw)

            monkeypatch.setattr(warmup_stack.manager, "schedule_profile_warmup", spy)
            assert (await http.get("/api/chat/history", params={"session_id": "sess_c", "before_id": 99})).status_code == 200
            assert (await http.post("/api/chat/sessions", json={"id": "sess_c", "title": "改名"})).status_code == 200
            assert warmup_spy == []

    async def test_session_routes_succeed_when_gpt_sovits_is_offline(self, warmup_stack):
        set_voice_manager(warmup_stack.manager)
        warmup_stack.server.set_online(False)

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as http:
            r1 = await http.post(
                "/api/chat/sessions",
                json={"id": "sess_offline", "title": "离线测试", "voice_profile_id": warmup_stack.b.id},
            )
            assert r1.status_code == 200, r1.text
            r2 = await http.get("/api/chat/history", params={"session_id": "sess_offline"})
            assert r2.status_code == 200, r2.text

        if warmup_stack.manager._bg_tasks:
            await asyncio.wait_for(
                asyncio.gather(*list(warmup_stack.manager._bg_tasks), return_exceptions=True),
                timeout=5.0,
            )
        assert _gpt_weight_loads(warmup_stack.server) == []

    async def test_offline_route_tests_without_voice_manager_incur_zero_network_calls(
        self, isolate_test_database, monkeypatch
    ):
        """Pure DB/session tests that never initialize VoiceManager must never instantiate it or touch network."""
        await init_db(isolate_test_database)
        async with get_db(isolate_test_database) as conn:
            prof = await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name="OfflineChar",
                    gpt_weights_path="w.ckpt",
                    sovits_weights_path="w.pth",
                ),
            )

        assert get_initialized_voice_manager() is None

        def forbid_voice_manager():
            raise AssertionError("Offline session route must not lazily instantiate VoiceManager")

        async def forbid_health(_self):
            raise AssertionError("Offline session route must not probe GPT-SoVITS health")

        def forbid_http_client(_self):
            raise AssertionError("Offline session route must not open GPT-SoVITS HTTP pool")

        monkeypatch.setattr(voice_manager, "get_voice_manager", forbid_voice_manager)
        monkeypatch.setattr(GptSovitsClient, "check_health", forbid_health)
        monkeypatch.setattr(GptSovitsClient, "_get_http_client", forbid_http_client)

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as http:
            r1 = await http.post(
                "/api/chat/sessions",
                json={"id": "sess_isolated", "title": "隔离会话", "voice_profile_id": prof.id},
            )
            assert r1.status_code == 200, r1.text
            r2 = await http.get("/api/chat/history", params={"session_id": "sess_isolated"})
            assert r2.status_code == 200, r2.text

        assert get_initialized_voice_manager() is None

    async def test_voice_and_character_switch_endpoints_deduplicate_and_supersede_warmups(
        self, warmup_stack, monkeypatch
    ):
        set_voice_manager(warmup_stack.manager)
        entered, release = asyncio.Event(), asyncio.Event()

        async def gated_health():
            entered.set()
            await release.wait()
            return {"connected": True}

        monkeypatch.setattr(warmup_stack.client, "check_health", gated_health)

        app = create_app()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as http:
            r_a = await asyncio.wait_for(
                http.post("/api/voice/switch", json={"profile_id": warmup_stack.a.id}),
                timeout=2.0,
            )
            assert r_a.status_code == 200, r_a.text
            await asyncio.wait_for(entered.wait(), timeout=2.0)
            task_a = warmup_stack.manager._active_warmup_task
            assert isinstance(task_a, asyncio.Task)

            # Switch via /api/characters/switch to B supersedes A's warmup before A probes.
            r_b = await asyncio.wait_for(
                http.post("/api/characters/switch", json={"character_id": warmup_stack.b.id}),
                timeout=2.0,
            )
            assert r_b.status_code == 200, r_b.text
            task_b = warmup_stack.manager._active_warmup_task
            assert isinstance(task_b, asyncio.Task) and task_b is not task_a

            # Re-activating already-active B while its warmup is in flight deduplicates onto task_b.
            r_b2 = await asyncio.wait_for(
                http.post("/api/voice/switch", json={"profile_id": warmup_stack.b.id}),
                timeout=2.0,
            )
            assert r_b2.status_code == 200, r_b2.text
            assert warmup_stack.manager._active_warmup_task is task_b

            release.set()
            res_a, res_b = await asyncio.wait_for(
                asyncio.gather(task_a, task_b, return_exceptions=True),
                timeout=5.0,
            )
            assert isinstance(res_a, asyncio.CancelledError)
            assert res_b is True

            # Only B completed the warmup probe; A's probe was cancelled.
            probes = _probe_tts_calls(warmup_stack.server)
            assert len(probes) == 1
            assert probes[0]["payload"].get("prompt_text") == "テストB"
