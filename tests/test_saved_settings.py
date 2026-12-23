"""Settings, model providers, voices and engine precision are saved, masked, changed and restored correctly."""

import os
from pathlib import Path
import sqlite3
from unittest.mock import MagicMock

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.adapters.registry import PROVIDER_PRESETS, RETIRED_CHAT_MODELS
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.crud_modules import voice_profiles
from galgame2voice.database.crud_modules.providers import mask_api_key
from galgame2voice.database.models import (
    ProviderCreate, ProviderUpdate, SettingsUpdate, VoiceProfileCreate, VoiceProfileUpdate,
)
from galgame2voice.database.session import get_database_path, get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import engine_supervisor, gpt_sovits_client, sovits_installation
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils import hardware, precision

KEY = "sk-1234567890abcdef"


@pytest.fixture
async def conn():
    async with get_db() as connection:
        yield connection


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as http:
        yield http


def custom(**fields):
    return ProviderCreate(**{"id": "custom", "name": "Mine", "api_base_url": "https://a.example.com/v1",
                             "api_key": KEY, "chat_model": "m1", **fields})


def voice(name, **fields):
    weights = {"gpt_weights_path": f"{name}.ckpt", "sovits_weights_path": f"{name}.pth"}
    return VoiceProfileCreate(name=name, **weights, **fields)


async def test_provider_key_is_stored_encrypted_and_shown_masked(conn):
    await conn.execute("DELETE FROM providers")
    headers = {"Authorization": "Bearer secret-token-value", "X-Auth-Token": "tok-abcdef123456", "X-Signature": "sig",
               "Accept": "json"}
    made = await crud.create_provider(conn, custom(custom_headers=headers, is_active=True))
    masked = {**headers, "Authorization": "Bea****alue", "X-Auth-Token": "tok****3456", "X-Signature": "********"}
    [listed] = await crud.list_providers(conn)
    for shown in (made, listed, await crud.get_provider(conn, "custom"), await crud.get_active_provider(conn)):
        assert (shown.api_key, shown.custom_headers, shown.is_active) == ("sk-****cdef", masked, True)
    raw = await crud.get_provider_raw(conn, "custom")
    assert (raw.api_key, raw.custom_headers) == (KEY, headers)
    [stored] = await (await conn.execute("SELECT api_key FROM providers")).fetchone()
    assert KEY not in stored and stored.partition(":")[0] in ("enc", "dpapi")
    assert [mask_api_key(key) for key in (None, " ", "12345678", "1234567890:ABCdefGhI")] == [
        "", "", "********", "123****fGhI"]


async def test_saving_the_masked_key_keeps_it_but_a_new_address_drops_it(conn):
    await crud.create_provider(conn, custom(id="other", custom_headers={"X-API-Key": "secret-1234567890"}))
    await crud.update_provider(conn, "other", ProviderUpdate(
        chat_model="m2", api_key="sk-****cdef", reasoning_effort="high", api_base_url="https://b.example.com",
        custom_headers={"X-API-Key": "sec****7890", "X-New": "v2"}))
    raw = await crud.get_provider_raw(conn, "other")
    assert (raw.chat_model, raw.api_key, raw.reasoning_effort) == ("m2", KEY, "high")
    assert raw.custom_headers == {"X-API-Key": "secret-1234567890", "X-New": "v2"}
    assert (await crud.update_provider(conn, "other", ProviderUpdate(reasoning_effort=None))).reasoning_effort is None
    # The custom provider's key belongs to the address it was saved with.
    steps = [("https://A.example.com.:443/v2", "sk-****cdef", KEY), ("https://b.example.com/v1", "", ""),
             ("https://c.example.com/v1", "sk-brand-new-key", "sk-brand-new-key"), ("http://c.example.com", None, "")]
    await crud.update_provider(conn, "custom", ProviderUpdate(api_base_url="https://a.example.com/v1", api_key=KEY))
    for url, key, kept in steps:
        await crud.update_provider(conn, "custom", ProviderUpdate(api_base_url=url, api_key=key))
        assert (await crud.get_provider_raw(conn, "custom")).api_key == kept, url


async def test_active_provider_survives_bad_choices_and_a_key_can_be_removed(conn):
    await crud.create_provider(conn, custom(id="mine"))
    assert await crud.set_active_provider(conn, "mine") and not await crud.set_active_provider(conn, "missing")
    assert (await crud.get_active_provider(conn)).id == "mine"
    await conn.execute("UPDATE providers SET is_active = 0")
    assert (await crud.get_active_provider_raw(conn)).id == "mine"
    assert await crud.clear_provider_api_key(conn, "mine") and not await crud.clear_provider_api_key(conn, "missing")
    assert (await crud.get_provider_raw(conn, "mine")).api_key == ""
    await conn.execute("UPDATE providers SET api_key = 'enc:broken', custom_headers = '{bad' WHERE id = 'mine'")
    broken = await crud.get_provider_raw(conn, "mine")
    assert (broken.api_key, broken.api_key_unreadable, broken.custom_headers) == ("", True, {})
    assert [await crud.delete_provider(conn, "mine") for _ in range(2)] == [True, False]
    assert await crud.get_provider(conn, "mine") is None
    assert await crud.update_provider(conn, "mine", ProviderUpdate(name="x")) is None


async def test_model_the_official_service_retired_is_replaced_at_the_next_start(conn):
    for (provider, old), (new, _) in RETIRED_CHAT_MODELS.items():
        official = PROVIDER_PRESETS[provider]["default_base_url"]
        for url, expected in ((official, new), ("https://relay.example.com", old)):
            await crud.update_provider(conn, provider, ProviderUpdate(chat_model=old, api_base_url=url))
            await init_db()
            assert (await crud.get_provider_raw(conn, provider)).chat_model == expected, (provider, old, url)


async def test_invisible_characters_pasted_with_an_address_or_model_are_dropped(client, conn):
    pasted = {"id": "deepseek", "api_base_url": "\ufeffhttps://api.deepseek.com/v1\u200b", "api_key": KEY,
              "chat_model": "\u2060deepseek-flash\u200b"}
    assert (await client.post("/api/providers", json=pasted)).status_code == 200
    saved = await crud.get_provider_raw(conn, "deepseek")
    assert (saved.api_base_url, saved.chat_model) == ("https://api.deepseek.com/v1", "deepseek-flash")
    # Saved by an older version, before the address was cleaned.
    await crud.update_provider(conn, "deepseek", ProviderUpdate(**{**pasted, "is_active": True, "id": None}))
    adapter, model, _ = await ChatService(db_path=get_database_path())._get_active_llm_adapter(provider_id="deepseek")
    assert (adapter.base_url, model) == ("https://api.deepseek.com/v1", "deepseek-flash")


async def test_voice_is_created_chosen_changed_and_deleted(conn):
    assert await crud.get_active_voice_profile(conn) is None
    alice, bob = [await crud.create_voice_profile(conn, voice(name, is_default=True)) for name in ("Alice", "Bob")]
    assert [profile.is_default for profile in await crud.list_voice_profiles(conn)] == [False, True]
    assert (await crud.get_voice_profile_by_name(conn, "Alice")).id == alice.id
    assert (await crud.get_active_voice_profile(conn)).id == bob.id
    assert await crud.set_active_voice_profile(conn, alice.id)
    assert (await crud.get_active_voice_profile(conn)).id == alice.id
    changed = await crud.update_voice_profile(conn, alice.id, VoiceProfileUpdate(name="Alice2", is_default=True))
    assert (changed.name, changed.gpt_weights_path, changed.is_default) == ("Alice2", "Alice.ckpt", True)
    assert (await crud.get_voice_profile(conn, bob.id)).is_default is False
    assert await crud.update_voice_profile(conn, 9999, VoiceProfileUpdate(name="x")) is None
    with pytest.raises(sqlite3.IntegrityError):
        await crud.create_voice_profile(conn, voice("Bob"))
    assert [await crud.delete_voice_profile(conn, alice.id) for _ in range(2)] == [True, False]
    assert (await (await conn.execute("SELECT active_voice_profile_id FROM settings")).fetchone())[0] is None
    assert (await crud.get_active_voice_profile(conn)).id == bob.id


async def test_character_that_comes_back_gets_its_old_chats_again(conn):
    first = (await crud.create_voice_profile(conn, voice("A"))).id
    other = (await crud.create_voice_profile(conn, voice("B"))).id
    for session, settings in (("s_1", f'{{"voiceProfileId": "{first}"}}'), ("s_2", "{bad"), ("s_moved", None)):
        await crud.upsert_session(conn, session, voice_profile_id=first, settings_json=settings)
    await crud.delete_voice_profile(conn, first)
    await crud.upsert_session(conn, "s_moved", voice_profile_id=other)
    assert await voice_profiles.find_deleted_profile_id(conn, "A") == first
    assert (await crud.create_voice_profile(conn, voice("A"), profile_id=first)).id == first
    await voice_profiles.reclaim_deleted_profile(conn, first)
    rows = await (await conn.execute("SELECT id, voice_profile_id, settings_json FROM sessions ORDER BY id")).fetchall()
    assert [tuple(row) for row in rows] == [
        ("s_1", first, f'{{"voiceProfileId":{first}}}'), ("s_2", first, "{bad"), ("s_moved", other, None)]
    assert await voice_profiles.find_deleted_profile_id(conn, "A") is None


async def test_console_token_is_masked_kept_replaced_and_cleared(conn):
    await crud.update_settings(conn, SettingsUpdate(console_token="  口令-token-1234 ", stt_engine=None,
                                                    allow_private_llm_endpoints=True, max_history_messages=15))
    shown = await crud.get_settings(conn)
    assert (shown.console_token, shown.stt_engine, shown.max_history_messages) == ("口令-****1234", "browser", 15)
    assert shown.allow_private_llm_endpoints is True
    await crud.update_settings(conn, SettingsUpdate(console_token=shown.console_token, speed_factor=1.25))
    raw = await crud.get_settings_raw(conn)
    assert (raw.console_token, raw.speed_factor) == ("口令-token-1234", 1.25)
    checked = [await crud.verify_console_token(conn, token) for token in ("口令-token-1234", "口令-token-β", "")]
    assert checked == [True, False, False]
    await crud.update_settings(conn, SettingsUpdate(console_token="   "))
    assert (await crud.get_settings_raw(conn)).console_token == "" and not await crud.verify_console_token(conn, "x")


async def test_settings_page_saves_valid_values_and_names_the_first_bad_one(client, monkeypatch):
    monkeypatch.setattr(get_settings(), "privacy_mode", True)
    for body, count in (({"audio_retention_minutes": 45, "unknown": 1}, 1),
                        ({"settings": {"top_k": 7, "active_provider_id": "deepseek"}}, 2)):
        saved = (await client.post("/api/config", json=body)).json()
        assert (saved["status"], saved["updated_count"]) == ("success", count)
    for body, hint in (({"temperature": 5}, "「温度」不能大于 2.0"), ({"speed_factor": -1}, "「语速」不能小于"),
                       ({"audio_retention_minutes": 1.5, "top_k": 9}, "「临时语音保留时间（分钟）」需要填写整数"),
                       ({"top_p": "x"}, "「TopP」需要填写数字"), ({"stt_engine": 5}, "格式不对")):
        refused = await client.post("/api/config", json=body)
        assert refused.status_code == 422 and hint in refused.json()["detail"], refused.text
    config = (await client.get("/api/config")).json()
    assert (config["settings"]["audio_retention_minutes"], config["settings"]["top_k"]) == (45, 7)
    assert (config["active_provider"]["id"], config["privacy_mode"]) == ("deepseek", True)
    assert (await client.post("/api/config", json={})).status_code == 200


async def test_new_voice_engine_address_is_checked_and_applied_at_once(client, monkeypatch):
    used, supervisor = [], MagicMock()

    async def reload(url):
        used.append(url)
        if "9999" in url:
            raise RuntimeError("no answer")

    monkeypatch.setattr(gpt_sovits_client, "reload_gpt_sovits_client_base_url", reload)
    monkeypatch.setattr(engine_supervisor, "get_engine_supervisor", lambda: supervisor)
    bad = await client.post("/api/config", json={"gpt_sovits_url": "file:///etc/passwd"})
    assert bad.status_code == 400 and "语音引擎地址格式无效" in bad.json()["detail"] and used == []
    for url in ("http://127.0.0.1:9881", "http://192.168.1.10:9880", "http://127.0.0.1:9999"):
        answer = (await client.post("/api/config", json={"gpt_sovits_url": url})).json()
        assert answer.get("effective_sovits_url") == (None if "9999" in url else url)
        assert answer["settings"]["gpt_sovits_url"] == used[-1] == url
    supervisor.stop_owned_local_engine_for_remote.assert_called_once()  # only for the engine on another computer


async def test_saved_precision_decides_the_next_engine_start(client, tmp_path, monkeypatch):
    engine = tmp_path / "sovits"
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    monkeypatch.setattr(sovits_installation, "read_sovits_directory", lambda _root: engine)

    def next_start(directory=engine, **env):
        return precision.resolve_initial_device_and_half(tmp_path, directory, env, db_path=Path(get_database_path()))

    async def save(value):
        saved = (await client.post("/api/config", json={"inference_precision": value})).json()
        assert saved["settings"]["inference_precision"] == value

    monkeypatch.setenv("GPT_SOVITS_PRECISION", "fp32")  # started with --fp32
    assert (await client.get("/api/config")).json()["settings"]["inference_precision"] == "fp32"
    for value, start in (("fp16", ("cuda", True)), ("cpu", ("cpu", False)), ("fp32", ("cuda", False))):
        await save(value)
        assert next_start(GPT_SOVITS_PRECISION="auto") == (*start, "cache")
        assert next_start(GPT_SOVITS_PRECISION="auto", directory=tmp_path / "another engine")[2] == "default"
        assert next_start() == (*start, "db")
        assert precision.resolve_env_precision() == value
    await save("auto")  # forgets the manual choice, so the launcher measures again
    assert "GPT_SOVITS_PRECISION" not in os.environ and "GPT_SOVITS_DEVICE" not in os.environ
    assert precision.read_precision_cache(tmp_path) is None
    precision.write_precision_cache(tmp_path, str(engine), is_half=False)
    await save("auto")
    assert next_start(GPT_SOVITS_PRECISION="auto") == ("cuda", False, "cache")


def test_engine_start_without_a_saved_choice_follows_engine_file_and_graphics_card(tmp_path, monkeypatch):
    def start(gpu=None, **env):
        return precision.resolve_initial_device_and_half(tmp_path, tmp_path, env, gpu_available=gpu)

    assert start(GPT_SOVITS_PRECISION="half") == ("cuda", True, "env")
    assert start(GPT_SOVITS_PRECISION="float32") == ("cuda", False, "env")
    assert start(GPT_SOVITS_DEVICE="CPU", GPT_SOVITS_PRECISION="fp16") == ("cpu", False, "env")
    for has_gpu, expected in ((True, ("cuda", True, "default")), (False, ("cpu", False, "default"))):
        monkeypatch.setattr(hardware, "detect_gpu_capability", lambda: (has_gpu, "", 0))
        assert start() == start(gpu=has_gpu) == expected
    (tmp_path / "data").mkdir()
    for damaged in ("{bad", "[]", '{"is_half": 1}'):
        (tmp_path / "data" / "precision.json").write_text(damaged, encoding="utf-8")
        assert start(gpu=True)[2] == "default"
    config = tmp_path / "GPT_SoVITS" / "configs" / "tts_infer.yaml"
    config.parent.mkdir(parents=True)
    for device in ("cuda", "cpu"):
        config.write_text(f"custom:\n  device: {device}\n  is_half: false\n", encoding="utf-8")
        assert start(gpu=True) == (device, False, "yaml")


def test_precision_option_of_the_launcher_sets_the_engine_environment():
    for options, start, expected in (
        ({"cpu": True, "fp16": True}, {}, {"GPT_SOVITS_PRECISION": "cpu", "GPT_SOVITS_DEVICE": "cpu"}),
        ({"fp16": True, "fp32": True}, {"GPT_SOVITS_DEVICE": "cpu"}, {"GPT_SOVITS_PRECISION": "fp16"}),
        ({"precision": "FP32"}, {}, {"GPT_SOVITS_PRECISION": "fp32"}),
        ({"precision": "auto"}, {"GPT_SOVITS_DEVICE": "cpu"}, {"GPT_SOVITS_PRECISION": "auto"}),
        ({}, {"GPT_SOVITS_DEVICE": "cpu"}, {"GPT_SOVITS_DEVICE": "cpu"}),
    ):
        precision.sync_runtime_precision(**options, environ=start)
        assert start == expected, options
