"""Switching voices: what the engine has loaded, what is saved and what the player is told always agree."""

import asyncio
import re
from unittest.mock import AsyncMock

import httpx
import pytest

from galgame2voice import main
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db
from galgame2voice.services import engine_supervisor, voice_manager
from galgame2voice.services.engine_runtime import EngineLaunch
from galgame2voice.services.voice_manager import WARMUP_PROBE_TEXT
from tests.voice_support import add_voice, settle, switch, voice, voice_app

BOTH_ENDPOINTS = pytest.mark.parametrize("endpoint", ["voice", "characters"])


@pytest.fixture
async def app(monkeypatch):
    async with voice_app(monkeypatch) as app:
        app.default = await add_voice(app.http, "default", is_default=True)
        app.old = await add_voice(app.http, "old")
        app.new = await add_voice(app.http, "new")
        assert (await switch(app.http, app.old)).status_code == 200
        await settle(app.manager)
        app.engine.call_history.clear()
        app.engine.lines.clear()
        yield app


async def assert_enabled(app, profile_id, name):
    """Engine models, reference clip, saved selection and the voice list all name the same voice."""
    engine = app.engine
    assert (engine.current_gpt_weights, engine.current_sovits_weights) == (
        f"weights/{name}.ckpt", f"weights/{name}.pth")
    assert engine.current_refer_audio.replace("\\", "/").endswith(f"ref/{name}.wav")
    assert app.manager.client.active_profile.id == profile_id
    assert (await app.http.get("/api/voice/profiles")).json()["active_profile_id"] == profile_id
    async with get_db() as conn:
        assert (await crud.get_settings_raw(conn)).active_voice_profile_id == profile_id


@BOTH_ENDPOINTS
async def test_switch_loads_saves_and_warms_the_voice_once(app, endpoint):
    response = await switch(app.http, app.new, endpoint)
    assert response.status_code == 200 and response.json()["status"] == "switched"
    await settle(app.manager)
    await assert_enabled(app, app.new, "new")
    again = await asyncio.gather(*(switch(app.http, app.new, endpoint) for _ in range(4)))
    assert {r.status_code for r in again} == {200}
    await settle(app.manager)
    assert app.engine.loads() == ["weights/new.ckpt", "weights/new.pth"]
    assert [(line.text, line.gpt, line.prompt_text) for line in app.engine.lines] == [
        (WARMUP_PROBE_TEXT, "weights/new.ckpt", "newです")]


@pytest.mark.parametrize("field, value", [
    ("prompt_lang", "en"), ("text_lang", "zh"), ("ref_audio_path", "ref/changed.wav"), ("prompt_text", "新しい"),
])
async def test_switching_to_the_edited_current_voice_sends_the_edit_to_the_engine(app, field, value):
    assert (await app.http.put(f"/api/voice/profiles/{app.old}", json={field: value})).status_code == 200
    assert (await switch(app.http, app.old)).status_code == 200
    await settle(app.manager)
    assert getattr(app.engine.lines[-1], field).replace("\\", "/").endswith(value)
    if field == "ref_audio_path":
        assert app.engine.current_refer_audio.replace("\\", "/").endswith(value)


@pytest.mark.parametrize("field", ["gpt_weights_path", "sovits_weights_path", "ref_audio_path"])
async def test_failed_switch_puts_the_previous_voice_back(app, field):
    broken = await add_voice(app.http, "broken", **{field: "invalid-file"})
    response = await switch(app.http, broken)
    assert response.status_code == 502 and "运行状态" in response.json()["detail"]
    await settle(app.manager)
    await assert_enabled(app, app.old, "old")


@pytest.mark.parametrize("failing, engine_after", [
    ("/set_sovits_weights", "answers"), ("/set_refer_audio", "answers"), ("/set_sovits_weights", "is gone"),
    ("/set_sovits_weights", "/set_sovits_weights"), ("/set_sovits_weights", "/set_gpt_weights"),
    ("/set_refer_audio", "/set_refer_audio"),
])
async def test_switch_that_times_out_never_leaves_a_half_loaded_voice(app, failing, engine_after):
    handle, timed_out = app.engine.handle_request, []

    async def slow(method, path, body=None, params=None):
        if path == failing and "new" in str(params):
            timed_out.append(path)
            raise httpx.ReadTimeout("Synthetic slow load")
        if timed_out and engine_after == path:
            return httpx.Response(500)
        if timed_out and engine_after == "is gone":
            raise httpx.ConnectError("Synthetic stopped engine")
        return await handle(method, path, body, params)

    app.engine.handle_request = slow
    assert (await switch(app.http, app.new)).status_code == 502
    app.engine.handle_request = handle
    if engine_after != "answers":
        assert app.client.active_profile is None
        app.engine.restart()
        assert (await switch(app.http, app.old)).status_code == 200
    await settle(app.manager)
    await assert_enabled(app, app.old, "old")


@BOTH_ENDPOINTS
async def test_voice_cannot_be_deleted_while_it_is_loading(app, endpoint):
    entered, release = app.engine.hold("/set_gpt_weights", "new")
    pending = asyncio.create_task(switch(app.http, app.new, endpoint))
    await asyncio.wait_for(entered.wait(), 5)
    deleted = await asyncio.wait_for(app.http.delete(f"/api/voice/profiles/{app.new}"), 5)
    release.set()
    assert deleted.status_code == 409 and "正在加载" in deleted.json()["detail"]
    assert (await pending).status_code == 200
    await assert_enabled(app, app.new, "new")


@pytest.mark.parametrize("endpoint, previous", [("voice", True), ("characters", True), ("voice", False)])
async def test_voice_removed_while_loading_never_becomes_the_enabled_voice(app, endpoint, previous):
    if not previous:
        app.client.invalidate_model_state()
    entered, release = app.engine.hold("/set_gpt_weights", "new")
    pending = asyncio.create_task(switch(app.http, app.new, endpoint))
    await asyncio.wait_for(entered.wait(), 5)
    async with get_db() as conn:
        assert await crud.delete_voice_profile(conn, app.new)
    release.set()
    response = await pending
    assert response.status_code == 404 and "已不存在" in response.json()["detail"]
    if previous:
        await assert_enabled(app, app.old, "old")
    else:
        assert app.client.active_profile is None


@BOTH_ENDPOINTS
async def test_unsaved_selection_is_reported_and_retry_does_not_load_again(app, monkeypatch, endpoint):
    save = crud.set_active_voice_profile
    monkeypatch.setattr(crud, "set_active_voice_profile", AsyncMock(return_value=False))
    response = await switch(app.http, app.new, endpoint)
    detail = response.json()["detail"]
    assert response.status_code == 500 and detail["error_code"] == "VOICE_PROFILE_SAVE_FAILED"
    assert "保存" in detail["message"] and "重试" in detail["message"]
    monkeypatch.setattr(crud, "set_active_voice_profile", save)
    loads = len(app.engine.loads())
    assert (await switch(app.http, app.new, endpoint)).status_code == 200
    assert len(app.engine.loads()) == loads
    await assert_enabled(app, app.new, "new")


async def test_cancelled_switch_forgets_the_half_loaded_models(app):
    entered, _ = app.engine.hold("/set_sovits_weights", "new")
    task = asyncio.create_task(app.manager.switch_profile(app.new))
    await asyncio.wait_for(entered.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert (await switch(app.http, app.old)).status_code == 200
    await assert_enabled(app, app.old, "old")


async def test_engine_restarted_during_a_load_does_not_confirm_the_old_answer(app):
    entered, release = app.engine.hold("/set_gpt_weights", "new")
    pending = asyncio.create_task(app.client.switch_voice_profile(voice("new")))
    await asyncio.wait_for(entered.wait(), 5)
    await app.client.control("restart")
    app.engine.restart()
    release.set()
    assert await pending is False
    assert app.client.active_profile is None and not app.client.models_unchanged()
    assert app.engine.loads() == ["weights/new.ckpt"]


async def test_new_choice_replaces_a_running_warmup(app):
    entered, _ = app.engine.hold("/tts", WARMUP_PROBE_TEXT)
    warmup = app.manager.schedule_profile_warmup(app.old, force=True)
    await asyncio.wait_for(entered.wait(), 5)
    superseded = app.manager.schedule_profile_warmup(app.default)
    assert (await asyncio.wait_for(switch(app.http, app.new), 5)).status_code == 200
    results = await asyncio.gather(warmup, superseded, return_exceptions=True)
    # Python 3.10's wait_for can swallow a cancel that lands as its work ends; the warm-up then reports False.
    assert all(result is False or isinstance(result, asyncio.CancelledError) for result in results), results
    await settle(app.manager)
    await assert_enabled(app, app.new, "new")
    assert "weights/default.ckpt" not in app.engine.loads()


async def test_deleting_the_enabled_voice_clears_it_everywhere(app):
    entered, release = app.engine.hold("/tts", WARMUP_PROBE_TEXT)
    app.manager.schedule_profile_warmup(app.old, force=True)
    await asyncio.wait_for(entered.wait(), 5)
    assert (await app.http.delete(f"/api/voice/profiles/{app.new}")).status_code == 200
    assert app.manager.active_profile.id == app.old
    deleted = await app.http.delete(f"/api/voice/profiles/{app.old}")
    assert deleted.json() == {"status": "deleted", "profile_id": app.old, "moved_to": None}
    release.set()
    await settle(app.manager)
    assert app.manager.active_profile is None
    settings = (await app.http.get("/api/config")).json()["settings"]
    assert settings["active_voice_profile_id"] is None
    assert (await switch(app.http, app.old)).status_code == 404


@pytest.mark.parametrize("failure", ["offline", "refused", "memory", "timeout"])
async def test_failed_warmup_is_quiet_and_does_not_claim_a_loaded_voice(app, monkeypatch, failure):
    async with get_db() as conn:
        await crud.set_active_voice_profile(conn, app.new)
    app.manager.active_profile = None
    if failure == "offline":
        app.engine.error = httpx.ConnectError
    elif failure == "refused":
        app.engine.fail_on_step("set_gpt_weights")
    elif failure == "memory":
        low_memory(monkeypatch)
    else:
        monkeypatch.setattr(app.client, "synthesize", AsyncMock(side_effect=asyncio.TimeoutError))
    assert await app.manager.warmup_current_profile() is False
    assert (app.client.active_profile is None) == (failure != "timeout")
    assert app.engine.lines == []


async def test_voice_removed_while_warming_up_is_not_enabled_or_spoken(app):
    entered, release = app.engine.hold("/set_sovits_weights", "new")
    warmup = app.manager.schedule_profile_warmup("new")
    await asyncio.wait_for(entered.wait(), 5)
    assert (await app.http.delete(f"/api/voice/profiles/{app.new}")).status_code == 409
    async with get_db() as conn:
        await crud.delete_voice_profile(conn, app.new)
    release.set()
    assert await warmup is False
    assert app.engine.lines == []
    await assert_enabled(app, app.old, "old")


async def test_saved_voice_is_really_loaded_after_a_start(monkeypatch):
    async with voice_app(monkeypatch) as app:
        saved = await add_voice(app.http, "saved", is_default=True)
        async with get_db() as conn:
            await crud.set_active_voice_profile(conn, saved)
        monkeypatch.setattr(main, "get_gpt_sovits_client", lambda: app.client)
        await main._init_gpt_sovits_client(get_settings())
        app.engine.error = httpx.ConnectError
        refused = await switch(app.http, saved)
        assert refused.status_code == 502 and "运行状态" in refused.json()["detail"]
        app.engine.error = None
        assert await app.manager.schedule_profile_warmup() is True  # what the app does by itself when it starts
        await assert_enabled(app, saved, "saved")
        assert (await app.http.delete(f"/api/voice/profiles/{saved}")).status_code == 200


def low_memory(monkeypatch, ram=(32.0, 16.0), vram=(4.0, 0.2)):
    for name in ("GALGAME2VOICE_SKIP_MEM_CHECK", "GALGAME2VOICE_MIN_FREE_MEM_GB", "GALGAME2VOICE_MIN_FREE_VRAM_GB"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(voice_manager, "get_system_memory_status", lambda: ram)
    monkeypatch.setattr(voice_manager, "get_gpu_vram_status", lambda: vram)


@pytest.mark.parametrize("ram, vram, env, told", [
    ((32.0, 16.0), (4.0, 0.2), {}, "显存不足"),
    ((32.0, 16.0), (8.0, 1.0), {"GALGAME2VOICE_MIN_FREE_VRAM_GB": "2.0"}, "1.00 GB < 2.00 GB"),
    ((16.0, 0.5), (8.0, 6.0), {}, "0.50 GB < 0.96 GB"),
    ((16.0, 4.0), (8.0, 6.0), {"GALGAME2VOICE_MIN_FREE_MEM_GB": "100"}, "内存不足"),
])
async def test_switch_is_refused_before_loading_when_memory_is_short(app, monkeypatch, ram, vram, env, told):
    low_memory(monkeypatch, ram, vram)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    response = await switch(app.http, app.new)
    assert response.status_code == 503 and told in response.json()["detail"]
    assert app.engine.loads() == []
    await assert_enabled(app, app.old, "old")
    same_models = await add_voice(app.http, "calm", gpt_weights_path="weights/old.ckpt",
                                  sovits_weights_path="weights/old.pth")
    assert (await switch(app.http, same_models)).status_code == 200
    app.engine.error = httpx.ConnectError  # the engine stopped: these models have to be loaded again after all
    await app.client.check_health()
    assert (await switch(app.http, same_models)).status_code == 503


async def test_memory_that_the_engine_does_not_need_never_blocks_a_switch(app, monkeypatch):
    process = type("Process", (), {"pid": 4242, "poll": lambda self: None})()
    monkeypatch.setattr(engine_supervisor, "_RUNTIME_HOST", None)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_PROC", process)
    monkeypatch.setattr(engine_supervisor, "_SPAWNED_SOVITS_LAUNCH",
                        EngineLaunch(process, "127.0.0.1", 9880, "cpu", False, 0.0))
    low_memory(monkeypatch)
    assert (await switch(app.http, app.new)).status_code == 200
    low_memory(monkeypatch, ram=(16.0, 0.2))
    for skip, status in (("0", 503), ("off", 503), ("1", 200)):
        monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", skip)
        assert (await switch(app.http, app.old)).status_code == status
    monkeypatch.delenv("GALGAME2VOICE_SKIP_MEM_CHECK")
    app.client.base_url = "http://192.168.1.50:9880"
    assert (await switch(app.http, app.new)).status_code == 200


def test_warm_up_line_loads_what_the_engine_needs_for_kanji():
    # Without kanji the engine loads its dictionaries during the first real line, about half a second late.
    assert len(WARMUP_PROBE_TEXT) <= 12
    assert re.search("[\u4e00-\u9fff]", WARMUP_PROBE_TEXT) and re.search("[\u3040-\u30ff]", WARMUP_PROBE_TEXT)
