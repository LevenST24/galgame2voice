import asyncio
import json
import re
import struct
import wave
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate, VoiceProfileUpdate
from galgame2voice.database.session import get_database_path, get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.audio_identity import AudioIdentity
from galgame2voice.services.character_manager import CharacterManager, get_character_manager
from galgame2voice.services.chat_pipelines.tts_pipeline import TtsStreamPipeline
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.reference_origin import ReferenceOrigin, classify_reference_origin
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_service import TtsService
from galgame2voice.services.voice_resolver import VoiceProfileResolver, get_voice_resolver
from galgame2voice.utils.path_guard import resolve_existing_audio_path
from tests.test_character_identity import install

NO_VOICE = "尚未配置角色包或参考音频，请在「设置中心 → 角色与会话」导入角色包或创建自定义音色后重试。"
SHIKI_GENTLE = "四季夏目、よろしくお願いします。（gentle）"


def _create_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 16000, freq: int = 440) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    step = max(1, sample_rate // (freq * 2))
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"".join(
            struct.pack("<h", 2000 if (i // step) % 2 == 0 else -2000) for i in range(int(sample_rate * duration_sec))
        ))
    return path


def _write_wav(path: Path, seconds: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(8000)
        w.writeframes(b"\x01\x00" * 8000 * seconds)
    return path


def _make_package(char_dir: Path, name: str, emotions: dict, *, gpt_name="char.ckpt", sovits_name="char.pth",
                  gpt_bytes=b"synthetic gpt weights", sovits_bytes=b"synthetic sovits weights", **manifest_extra):
    wavs = {emo: _create_wav(char_dir / "refs" / f"{emo}.wav", freq=freq) for emo, (_, freq) in emotions.items()}
    gpt_file, sovits_file = char_dir / "weights" / gpt_name, char_dir / "weights" / sovits_name
    gpt_file.parent.mkdir(parents=True, exist_ok=True)
    gpt_file.write_bytes(gpt_bytes)
    sovits_file.write_bytes(sovits_bytes)
    manifest = {
        "id": char_dir.name, "name": name, "version": "1.0.0", **manifest_extra,
        "gpt_weights": f"weights/{gpt_name}", "sovits_weights": f"weights/{sovits_name}",
        "emotions": {emo: {"audio": f"refs/{emo}.wav", "text": text, "lang": "ja"} for emo, (text, _) in emotions.items()},
    }
    (char_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return SimpleNamespace(dir=char_dir, wavs=wavs, gpt=gpt_file, sovits=sovits_file)


def _set_env(monkeypatch, root: Path, db_file: Path | None = None):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    monkeypatch.setenv("GALGAME2VOICE_CHARACTERS_DIR", str(root / "characters"))
    monkeypatch.setenv("GALGAME2VOICE_AUDIO_DIR", str(root / "audio"))
    if db_file is not None:
        monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(db_file))
        monkeypatch.setenv("GALGAME_DB_PATH", str(db_file))
    monkeypatch.setenv("GALGAME2VOICE_SKIP_MEM_CHECK", "1")
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    get_voice_resolver().invalidate()


def _triplet(value):
    keys = ("ref_audio_path", "prompt_text", "prompt_lang")
    return tuple(value[k] if isinstance(value, dict) else getattr(value, k) for k in keys)


class DummyEngine:
    async def handle_request(self, method, path, **kwargs):
        return SimpleNamespace(status_code=200, json=lambda: {"code": 0})


async def _create_profile(env, ref_audio_path, prompt_text, prompt_lang="zh", *, name="四季夏目",
                          gpt_path=None, sovits_path=None, sync=False):
    async with get_db(env.db_path) as conn:
        profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name=name,
            gpt_weights_path=str(gpt_path or env.gpt_file),
            sovits_weights_path=str(sovits_path or env.sovits_file),
            ref_audio_path=str(ref_audio_path),
            prompt_text=prompt_text,
            prompt_lang=prompt_lang,
            text_lang="ja",
        ))
        if sync:
            await env.mgr.sync_with_db(conn)
        return profile


# --- API, rescan and resolver contracts (two packages, production and stand-in clients) ---


@pytest.fixture
async def origin_env(tmp_path, monkeypatch):
    db_file = tmp_path / "voices.db"
    _set_env(monkeypatch, tmp_path, db_file)
    shiki = _make_package(tmp_path / "characters" / "shiki", "四季夏目", {"gentle": (SHIKI_GENTLE, 440)})
    other = _make_package(
        tmp_path / "characters" / "other", "其他角色", {"joy": ("楽しいです！（joy）", 880)},
        gpt_bytes=b"other synthetic gpt", sovits_bytes=b"other synthetic sovits",
    )
    mgr = get_character_manager(characters_dir=tmp_path / "characters")
    assert len(mgr.discover_characters()) == 2
    await init_db(db_file)

    http_async_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"code": 0, "message": "OK"})),
        base_url="http://127.0.0.1:9880",
    )
    client_prod = GptSovitsClient(server=None, client=http_async_client)
    client_standin = GptSovitsClient(server=DummyEngine())
    cache = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_file))
    services = [
        TtsService(client=c, cache_manager=cache, db_path=str(db_file), audio_dir=tmp_path / "audio")
        for c in (client_prod, client_standin)
    ]
    assert str(get_database_path()) == str(db_file)
    assert [str(s.db_path) for s in services] == [str(db_file)] * 2

    yield SimpleNamespace(
        root=tmp_path, chars_dir=shiki.dir, other_dir=other.dir, other_wav=other.wavs["joy"], db_path=db_file,
        gentle_wav=shiki.wavs["gentle"], gpt_file=shiki.gpt, sovits_file=shiki.sovits, mgr=mgr, cache=cache,
        service_prod=services[0], services=services, app=create_app(),
    )
    await cache.aclose()
    await client_prod.aclose()
    await client_standin.aclose()
    await http_async_client.aclose()
    CharacterManager.reset_instance()
    get_voice_resolver().invalidate()


async def _post_voice_profile(client, name, gpt_path, sovits_path, ref_audio_path, prompt_text, prompt_lang,
                              refer_language=None):
    payload = {
        "name": name,
        "gpt_weights_path": str(gpt_path),
        "sovits_weights_path": str(sovits_path),
        "ref_audio_path": ref_audio_path,
        "prompt_text": prompt_text,
        "prompt_lang": prompt_lang,
        "text_lang": "ja",
    }
    if refer_language is not None:
        payload["refer_language"] = refer_language
    resp = await client.post("/api/voice/profiles", json=payload)
    assert resp.status_code in (200, 201)
    return resp.json()["profile"]


@pytest.mark.asyncio
async def test_api_create_and_update_with_external_references(origin_env):
    async with AsyncClient(transport=ASGITransport(app=origin_env.app), base_url="http://127.0.0.1:8080") as client:
        p1 = await _post_voice_profile(
            client, "四季夏目", origin_env.gpt_file, origin_env.sovits_file,
            "audio/custom_remote_ref.wav", "远端参考音频文本", "zh", refer_language="zh",
        )
        pid = p1["id"]
        assert (p1["ref_audio_path"], p1["prompt_text"]) == ("audio/custom_remote_ref.wav", "远端参考音频文本")
        expected = ("audio/custom_remote_ref.wav", "远端参考音频文本", "zh")
        async with get_db(origin_env.service_prod.db_path) as conn:
            db_row = await crud.get_voice_profile(conn, pid)
            assert db_row.id == pid
            assert _triplet(db_row) == expected
        for service in origin_env.services:
            assert _triplet(await service._populate_voice_profile_opts({"voice_profile_id": pid})) == expected

        resp2 = await client.put(f"/api/voice/profiles/{pid}", json={
            "ref_audio_path": "refs/engine_only.wav", "prompt_text": "引擎端独立参考文本", "prompt_lang": "zh",
        })
        assert resp2.status_code == 200
        p2 = resp2.json()["profile"]
        assert (p2["ref_audio_path"], p2["prompt_text"]) == ("refs/engine_only.wav", "引擎端独立参考文本")
        async with get_db(origin_env.service_prod.db_path) as conn:
            assert _triplet(await crud.get_voice_profile(conn, pid)) == ("refs/engine_only.wav", "引擎端独立参考文本", "zh")
        get_voice_resolver().invalidate(profile_id=pid, db_path=str(origin_env.db_path))
        for service in origin_env.services:
            opts = await service._populate_voice_profile_opts({"voice_profile_id": pid})
            assert (opts["ref_audio_path"], opts["prompt_text"]) == ("refs/engine_only.wav", "引擎端独立参考文本")

        resp_bad = await client.put(f"/api/voice/profiles/{pid}", json={"ref_audio_path": "../../etc/shadow.wav"})
        assert resp_bad.status_code == 400


@pytest.mark.asyncio
async def test_rescan_preserves_external_references_with_fresh_connection(origin_env):
    async with AsyncClient(transport=ASGITransport(app=origin_env.app), base_url="http://127.0.0.1:8080") as client:
        p1_id = (await _post_voice_profile(
            client, "四季夏目", origin_env.gpt_file, origin_env.sovits_file,
            "audio/custom_remote_ref.wav", "远端参考文本", "zh", refer_language="zh",
        ))["id"]
        p2_id = (await _post_voice_profile(
            client, "其他角色", origin_env.other_dir / "weights" / "char.ckpt",
            origin_env.other_dir / "weights" / "char.pth", "refs/engine_only.wav", "", "ja",
        ))["id"]
        assert (await client.post("/api/characters/rescan")).status_code == 200

    async with get_db(origin_env.db_path) as new_conn:
        assert _triplet(await crud.get_voice_profile(new_conn, p1_id)) == ("audio/custom_remote_ref.wav", "远端参考文本", "zh")
        assert _triplet(await crud.get_voice_profile(new_conn, p2_id)) == ("refs/engine_only.wav", "", "ja")
        assert await origin_env.mgr.sync_with_db(new_conn) == 0


@pytest.mark.asyncio
async def test_missing_package_owned_and_cross_char_audio_fall_back_to_gentle(origin_env):
    profile = await _create_profile(origin_env, str(origin_env.chars_dir / "refs" / "deleted_ref.wav"), "旧文本")
    resolver = get_voice_resolver()
    ctx = await resolver.resolve_context(str(origin_env.db_path), profile_id=profile.id)
    assert (Path(ctx.ref_audio_path), ctx.prompt_text, ctx.prompt_lang) == (origin_env.gentle_wav, SHIKI_GENTLE, "ja")

    async with get_db(origin_env.db_path) as conn:
        await crud.update_voice_profile(conn, profile.id, VoiceProfileUpdate(
            ref_audio_path=str(origin_env.other_wav), prompt_text="跨角色音频文本", prompt_lang="zh",
        ))
    resolver.invalidate(profile_id=profile.id, db_path=str(origin_env.db_path))
    ctx = await resolver.resolve_context(str(origin_env.db_path), profile_id=profile.id)
    assert (Path(ctx.ref_audio_path), ctx.prompt_text, ctx.prompt_lang) == (origin_env.gentle_wav, SHIKI_GENTLE, "ja")


@pytest.mark.asyncio
async def test_tts_explicit_override_parity_between_prod_and_standin(origin_env):
    profile = await _create_profile(origin_env, str(origin_env.gentle_wav), "温柔默认台词", "ja")
    opts = {
        "voice_profile_id": profile.id,
        "ref_audio_path": "audio/remote_override.wav",
        "prompt_text": "覆盖台词",
        "prompt_lang": "zh",
    }
    for service in origin_env.services:
        assert _triplet(await service._populate_voice_profile_opts(dict(opts))) == (
            "audio/remote_override.wav", "覆盖台词", "zh"
        )


@pytest.mark.asyncio
async def test_local_audio_invalid_duration_triggers_fallback(origin_env):
    short_wav = _create_wav(origin_env.root / "audio" / "short.wav", duration_sec=1.0)
    profile = await _create_profile(origin_env, str(origin_env.gentle_wav), "温柔默认台词", "ja")
    resolved = await origin_env.service_prod._populate_voice_profile_opts({
        "voice_profile_id": profile.id, "ref_audio_path": str(short_wav), "prompt_text": "短音频文本", "prompt_lang": "zh",
    })
    assert Path(resolved["ref_audio_path"]) == origin_env.gentle_wav
    assert (resolved["prompt_text"], resolved["prompt_lang"]) == ("温柔默认台词", "ja")


@pytest.mark.asyncio
async def test_cache_keys_distinguish_external_paths_and_engine_urls(origin_env):
    base = {
        "voice_profile_id": 1,
        "gpt_weights_path": str(origin_env.gpt_file),
        "sovits_weights_path": str(origin_env.sovits_file),
        "prompt_text": "测试台词",
        "prompt_lang": "zh",
        "text": "合成文本",
        "text_lang": "zh",
        "ref_audio_path": "audio/remote_ref1.wav",
        "_engine_url": "http://127.0.0.1:9880",
    }

    def key(**changes):
        return origin_env.cache.compute_cache_key("合成文本", {**base, **changes})[0]

    key1 = key()
    assert key1 == key()
    assert key1 != key(ref_audio_path="audio/remote_ref2.wav")
    assert key1 != key(_engine_url="http://remote-gpu:9880")
    assert key1 != key(prompt_text="不同提示文本")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "ref,text",
    [("refs/engine_only.wav", "引擎端独立参考文本"), ("audio/custom/gentle.wav", "外部同名音频文本")],
)
async def test_unknown_or_undeclared_ref_survives_rescan_and_resolution(origin_env, ref, text):
    if ref == "refs/engine_only.wav":
        _create_wav(origin_env.other_dir / "refs" / "engine_only.wav", freq=550)
        _create_wav(origin_env.root / "characters" / "unregistered" / "engine_only.wav", freq=660)
    profile = await _create_profile(origin_env, ref, text, sync=True)
    async with get_db(origin_env.db_path) as new_conn:
        assert _triplet(await crud.get_voice_profile(new_conn, profile.id)) == (ref, text, "zh")
    ctx = await get_voice_resolver().resolve_context(str(origin_env.db_path), profile_id=profile.id)
    assert _triplet(ctx) == (ref, text, "zh")


# --- Recovery: a fallback reference brings its own transcript and language ---


@pytest.fixture
async def char_env(tmp_path, monkeypatch):
    _set_env(monkeypatch, tmp_path)
    shiki = _make_package(
        tmp_path / "characters" / "shiki", "四季夏目",
        {"gentle": (SHIKI_GENTLE, 440), "joy": ("とても嬉しいです！（joy）", 880)},
        description="测试角色描述",
    )
    custom_wav = _create_wav(tmp_path / "custom" / "valid_custom.wav", freq=220)
    mgr = get_character_manager(characters_dir=tmp_path / "characters")
    discovered = mgr.discover_characters()
    assert len(discovered) == 1 and discovered[0].is_valid
    db_path = tmp_path / "voices.db"
    await init_db(db_path)
    client = GptSovitsClient(server=DummyEngine())
    cache = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_path))
    service = TtsService(client=client, cache_manager=cache, db_path=str(db_path), audio_dir=tmp_path / "audio")

    yield SimpleNamespace(
        root=tmp_path, chars_dir=shiki.dir, db_path=db_path, gentle_wav=shiki.wavs["gentle"],
        custom_wav=custom_wav, gpt_file=shiki.gpt, sovits_file=shiki.sovits, service=service,
    )
    await cache.aclose()
    await client.aclose()
    CharacterManager.reset_instance()
    get_voice_resolver().invalidate()


async def _resolve_both(env, profile):
    resolved = await env.service._populate_voice_profile_opts({"voice_profile_id": profile.id})
    ctx = await get_voice_resolver().resolve_context(str(env.db_path), profile_id=profile.id)
    return resolved, ctx


@pytest.mark.asyncio
async def test_missing_ref_audio_falls_back_to_gentle_with_matching_text_and_lang(char_env):
    profile = await _create_profile(char_env, char_env.chars_dir / "refs" / "deleted_audio.wav", "这是被删除参考的旧文本")
    for result in await _resolve_both(char_env, profile):
        ref, text, lang = _triplet(result)
        assert (Path(ref), text, lang) == (char_env.gentle_wav, SHIKI_GENTLE, "ja")


@pytest.mark.asyncio
async def test_missing_ref_audio_falls_back_to_first_emotion_when_no_gentle(char_env):
    other_dir = char_env.root / "characters" / "other"
    other = _make_package(
        other_dir, "其他角色", {"joy": ("楽しいです！（joy）", 440)},
        gpt_bytes=b"synthetic weights", sovits_bytes=b"synthetic weights",
    )
    get_character_manager(characters_dir=char_env.root / "characters").discover_characters()
    profile = await _create_profile(
        char_env, other_dir / "refs" / "missing.wav", "旧文本（不应保留）", name="其他角色",
        gpt_path=other.gpt, sovits_path=other.sovits,
    )
    resolved = await char_env.service._populate_voice_profile_opts({"voice_profile_id": profile.id})
    assert Path(resolved["ref_audio_path"]) == other.wavs["joy"]
    assert (resolved["prompt_text"], resolved["prompt_lang"]) == ("楽しいです！（joy）", "ja")


@pytest.mark.asyncio
async def test_valid_custom_ref_with_empty_prompt_preserves_empty_transcript(char_env):
    profile = await _create_profile(char_env, char_env.custom_wav, "", "ja")
    for result in await _resolve_both(char_env, profile):
        ref, text, lang = _triplet(result)
        assert (Path(ref), text, lang) == (char_env.custom_wav, "", "ja")


@pytest.mark.asyncio
async def test_valid_custom_ref_audio_preserves_custom_text_and_lang(char_env):
    profile = await _create_profile(char_env, char_env.custom_wav, "自定义有效参考文本")
    resolved = await char_env.service._populate_voice_profile_opts({"voice_profile_id": profile.id})
    assert Path(resolved["ref_audio_path"]) == char_env.custom_wav
    assert (resolved["prompt_text"], resolved["prompt_lang"]) == ("自定义有效参考文本", "zh")


@pytest.mark.asyncio
async def test_standalone_remote_reference_path_is_preserved_without_local_exists_check(char_env):
    remote_path = "/remote/gpt_sovits/audio/ref_remote.wav"
    ctx = get_voice_resolver()._build_context({
        "id": 100,
        "name": "StandaloneRemoteVoice",
        "gpt_weights_path": "/remote/gpt_sovits/models/char.ckpt",
        "sovits_weights_path": "/remote/gpt_sovits/models/char.pth",
        "ref_audio_path": remote_path,
        "prompt_text": "远端参考音频文本",
        "prompt_lang": "zh",
        "text_lang": "zh",
    }, package=None)
    assert _triplet(ctx) == (remote_path, "远端参考音频文本", "zh")


# --- Cache identity under authoritative profile resolution (default package) ---


@pytest.fixture
async def cache_env(tmp_path, monkeypatch):
    db_file = tmp_path / "voices.db"
    _set_env(monkeypatch, tmp_path, db_file)
    shiki = _make_package(tmp_path / "characters" / "shiki", "四季夏目", {"gentle": (SHIKI_GENTLE, 440)}, is_default=True)
    await init_db(db_file)
    env = SimpleNamespace(db_path=db_file, gpt_file=shiki.gpt, sovits_file=shiki.sovits, gentle_wav=shiki.wavs["gentle"])
    env.profile = await _create_profile(env, "refs/gentle.wav", SHIKI_GENTLE, "ja")
    env.cache = TtsCacheManager(cache_dir=tmp_path / "audio" / "cache", db_path=str(db_file))
    env.client = SimpleNamespace(base_url="http://127.0.0.1:9880")
    env.opts = {
        "voice_profile_id": env.profile.id,
        "gpt_weights_path": str(shiki.gpt),
        "sovits_weights_path": str(shiki.sovits),
        "prompt_text": "测试台词",
        "prompt_lang": "zh",
        "text_lang": "ja",
        "_engine_url": "http://127.0.0.1:9880",
        "_profile_prompt_resolved": True,
    }
    yield env
    await env.cache.aclose()


@pytest.mark.asyncio
async def test_different_remote_refs_distinct_cache_keys(cache_env):
    opts_a = {**cache_env.opts, "ref_audio_path": "refs/remote_a/gentle.wav"}
    opts_b = {**cache_env.opts, "ref_audio_path": "refs/remote_b/gentle.wav"}
    id_a, id_b = AudioIdentity.capture(opts_a), AudioIdentity.capture(opts_b)
    assert id_a.reference.fingerprint() != id_b.reference.fingerprint()
    assert id_a.reference.path != id_b.reference.path
    key_a = cache_env.cache.compute_cache_key("合成台词", opts_a)[0]
    assert key_a != cache_env.cache.compute_cache_key("合成台词", opts_b)[0]
    assert key_a == cache_env.cache.compute_cache_key("合成台词", opts_a)[0]


@pytest.mark.asyncio
async def test_default_package_modification_does_not_invalidate_unknown_remote_ref(cache_env):
    opts = {**cache_env.opts, "ref_audio_path": "refs/remote_a/gentle.wav"}
    identity = AudioIdentity.capture(opts)
    await asyncio.sleep(0.01)
    cache_env.gentle_wav.write_bytes(_create_wav(cache_env.gentle_wav, freq=880).read_bytes())
    identity.validate_sources(opts, cache_env.client)


@pytest.mark.asyncio
async def test_legacy_package_fallback_preserved_without_profile_resolved(cache_env):
    resolved = resolve_existing_audio_path("refs/gentle.wav")
    assert resolved is not None and resolved.resolve() == cache_env.gentle_wav.resolve()
    identity = AudioIdentity.capture({
        "ref_audio_path": "refs/gentle.wav",
        "gpt_weights_path": str(cache_env.gpt_file),
        "sovits_weights_path": str(cache_env.sovits_file),
    })
    assert identity.reference.revision is not None


# --- Final engine payload keeps the selected reference ---


@pytest.fixture
def character_env(tmp_path, monkeypatch):
    root = tmp_path / "app_root"
    pkg_dir = root / "characters" / "default_heroine"
    pkg = _make_package(
        pkg_dir, "默认女主角", {"gentle": ("默认角色的提示词", 100)}, is_default=True,
        gpt_name="model.ckpt", sovits_name="model.pth", gpt_bytes=b"dummy gpt weights", sovits_bytes=b"dummy sovits weights",
    )
    _set_env(monkeypatch, root)
    discovered = get_character_manager(characters_dir=root / "characters").discover_characters()
    assert len(discovered) == 1 and discovered[0].is_valid
    yield {"root": root, "default_gentle": pkg.wavs["gentle"]}
    CharacterManager.reset_instance()
    get_voice_resolver().invalidate()


def _stale_client(lang=None):
    client = GptSovitsClient(server=None)
    client.current_refer_audio = "/engine/stale_engine_ref.wav"
    client.current_refer_text = "stale engine prompt"
    if lang:
        client.current_refer_language = lang
    return client


@pytest.mark.asyncio
async def test_resolved_profile_reference_not_hijacked_by_default_package(character_env, tmp_path):
    captured_payloads = []
    response_wav = _create_wav(tmp_path / "mock_response.wav", duration_sec=1.0, freq=100).read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tts":
            captured_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, content=response_wav)
        return httpx.Response(200, json={"code": 0})

    client = GptSovitsClient(
        base_url="http://127.0.0.1:9880", server=None, client=httpx.AsyncClient(transport=httpx.MockTransport(handler))
    )
    client.current_refer_audio = "/engine/stale_engine_ref.wav"
    client.current_refer_text = "stale engine prompt"
    client.current_refer_language = "en"
    selected_ref = "refs/remote_sub/gentle.wav"
    options = {"ref_audio_path": selected_ref, "prompt_text": "", "prompt_lang": "ja", "_profile_prompt_resolved": True}
    try:
        assert _triplet(client._build_tts_payload("こんにちは", options=options)) == (selected_ref, "", "ja")
        assert await client.synthesize("こんにちは", options=options)
        assert len(captured_payloads) == 1
        assert _triplet(captured_payloads[0]) == (selected_ref, "", "ja")
    finally:
        await client.aclose()


def test_authoritative_reference_resolves_valid_local_custom_audio(character_env):
    custom_path = _create_wav(character_env["root"] / "custom" / "custom_voice.wav", freq=100)
    payload = GptSovitsClient(server=None)._build_tts_payload("テスト", options={
        "ref_audio_path": "custom/custom_voice.wav",
        "prompt_text": "カスタム音声です",
        "prompt_lang": "ja",
        "_profile_prompt_resolved": True,
    })
    assert _triplet(payload) == (str(custom_path.resolve()), "カスタム音声です", "ja")


def test_legacy_unpinned_fallback_preserves_engine_defaults(character_env):
    payload = _stale_client("zh")._build_tts_payload("テスト", options={})
    assert _triplet(payload) == ("/engine/stale_engine_ref.wav", "stale engine prompt", "zh")


def test_legacy_unpinned_missing_reference_resolves_via_fuzzy_fallback(character_env):
    payload = GptSovitsClient(server=None)._build_tts_payload("テスト", options={"ref_audio_path": "refs/gentle.wav"})
    assert payload["ref_audio_path"] == str(character_env["default_gentle"].resolve())


def test_authoritative_missing_ref_raises_without_borrowing_engine_ref(character_env):
    with pytest.raises(ValueError, match=NO_VOICE):
        _stale_client()._build_tts_payload("テスト", options={"ref_audio_path": "", "_profile_prompt_resolved": True})


@pytest.mark.parametrize("options", [None, {}, {"ref_audio_path": ""}])
def test_build_tts_payload_without_reference_audio_raises_chinese_guidance(options):
    with pytest.raises(ValueError, match=NO_VOICE):
        GptSovitsClient(server=None)._build_tts_payload("テスト", options=options)


@pytest.mark.asyncio
async def test_tts_stream_pipeline_chunk_synthesis_without_voice_returns_chinese_guidance(isolate_test_database):
    service = TtsService(client=GptSovitsClient(server=None), db_path=isolate_test_database)
    pipeline = TtsStreamPipeline(service, "generation_fresh_install")
    chunk_data, err_str = await pipeline.synthesize_chunk(sentence="你好，这是测试台词。", chunk_index=0, options={})
    assert chunk_data is None
    assert err_str == NO_VOICE
    # The frontend's request.js:getErrorMessage shows it only if it matches /[㐀-鿿]/.
    assert re.search(r"[㐀-鿿]", err_str) is not None


# --- Origin classification against discovered packages ---


def _mock_pkg(folder: Path, emotions: dict[str, str], pkg_id: str):
    manifest = SimpleNamespace(
        id=pkg_id, name=pkg_id.title(),
        emotions={k: SimpleNamespace(audio=v, text="Test text", lang="ja") for k, v in emotions.items()},
    )
    return SimpleNamespace(id=pkg_id, name=pkg_id.title(), folder=folder, folder_path=folder, manifest=manifest, is_valid=True)


def _setup_env(tmp_path: Path, monkeypatch, *, characters: bool = False, audio: bool = False) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    if characters:
        monkeypatch.setenv("GALGAME2VOICE_CHARACTERS_DIR", str(tmp_path / "characters"))
    if audio:
        monkeypatch.setenv("GALGAME2VOICE_AUDIO_DIR", str(tmp_path / "audio"))
    get_settings.cache_clear()


def _discover_manager(tmp_path: Path, monkeypatch) -> CharacterManager:
    mgr = get_character_manager(characters_dir=tmp_path / "characters")
    mgr.discover_characters()
    monkeypatch.setattr(CharacterManager, "_instance", mgr)
    return mgr


def _resolve_alice_profile(mgr: CharacterManager, ref_audio_path: str, prompt_text: str, prompt_lang: str):
    return VoiceProfileResolver()._build_context({
        "id": 1,
        "name": "Alice",
        "gpt_weights_path": "",
        "sovits_weights_path": "",
        "ref_audio_path": ref_audio_path,
        "prompt_text": prompt_text,
        "prompt_lang": prompt_lang,
    }, package=mgr.get_character("alice"))


def _make_default(package: Path):
    manifest = json.loads((package / "manifest.json").read_text("utf-8"))
    manifest["is_default"] = True
    (package / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")


async def _setup_alice_tts_service(tmp_path: Path, monkeypatch, *, install_alice: bool = True, setup_env: bool = True):
    if setup_env:
        _setup_env(tmp_path, monkeypatch, characters=True, audio=True)
    if install_alice:
        install(tmp_path, "alice", "Alice", seconds=4)
    mgr = _discover_manager(tmp_path, monkeypatch)
    db_path = tmp_path / "test.db"
    await init_db(db_path)
    async with aiosqlite.connect(str(db_path)) as conn:
        conn.row_factory = aiosqlite.Row
        await mgr.sync_with_db(conn)
        alice_prof = [p for p in await crud.list_voice_profiles(conn) if p.name == "Alice"][0]
    client = GptSovitsClient("http://127.0.0.1:9880")
    return TtsService(client=client, audio_dir=tmp_path / "audio", db_path=str(db_path)), alice_prof, client


async def _populate_alice_opts(service: TtsService, alice_prof, ref_audio_path: str, **extra_opts):
    return await service._populate_voice_profile_opts(
        {"voice_profile_id": alice_prof.id, "ref_audio_path": ref_audio_path, "prompt_lang": "zh", **extra_opts}
    )


def test_classify_reference_origin_never_claims_foreign_or_unsafe_paths(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch)
    alice_dir, bella_dir = tmp_path / "characters" / "alice", tmp_path / "characters" / "bella"
    alice_dir.mkdir(parents=True)
    (alice_dir / "gentle.wav").write_bytes(b"audio")
    (bella_dir / "refs").mkdir(parents=True)
    (bella_dir / "refs" / "engine_only.wav").write_bytes(b"audio")
    unreg_file = tmp_path / "characters" / "random_unregistered_dir" / "audio.wav"
    unreg_file.parent.mkdir(parents=True)
    unreg_file.write_bytes(b"audio")
    alice = _mock_pkg(alice_dir, {"gentle": "gentle.wav"}, "alice")
    bella = _mock_pkg(bella_dir, {"gentle": "gentle.wav"}, "bella")
    external = ReferenceOrigin.EXTERNAL_OR_CUSTOM
    # No alias rule: the manifest declares gentle.wav, not refs/gentle.wav.
    assert classify_reference_origin("refs/gentle.wav", alice) == external
    # An unregistered folder under characters/ is not another package.
    assert classify_reference_origin(str(unreg_file), alice, known_other_packages=[]) == external
    # A same-named file in Bella does not make Alice's external reference cross-package.
    assert classify_reference_origin("refs/engine_only.wav", alice, known_other_packages=[bella]) == external
    # A traversal path declared in the manifest cannot claim ownership.
    traversal = _mock_pkg(alice_dir, {"bad": "../../escaped.wav"}, "alice")
    assert classify_reference_origin("../../escaped.wav", traversal) == external


def test_resolver_external_or_custom_does_not_borrow_from_other_package(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, characters=True)
    install(tmp_path, "alice", "Alice")
    p_bella = install(tmp_path, "bella", "Bella")
    (p_bella / "refs").mkdir(exist_ok=True)
    (p_bella / "refs" / "engine_only.wav").write_bytes(b"bella engine audio")
    _make_default(p_bella)
    ctx = _resolve_alice_profile(_discover_manager(tmp_path, monkeypatch), "refs/engine_only.wav", "Alice external prompt", "zh")
    assert "bella" not in str(ctx.ref_audio_path).lower()
    assert ctx.ref_audio_path == "refs/engine_only.wav"
    assert ctx.prompt_text == "Alice external prompt"


@pytest.mark.asyncio
async def test_duration_precheck_does_not_borrow_short_audio_from_other_package(tmp_path, monkeypatch):
    _setup_env(tmp_path, monkeypatch, characters=True, audio=True)
    install(tmp_path, "alice", "Alice", seconds=4)
    p_bella = install(tmp_path, "bella", "Bella", seconds=4)
    _write_wav(p_bella / "refs" / "gentle.wav", seconds=1)
    _make_default(p_bella)
    service, alice_prof, _ = await _setup_alice_tts_service(tmp_path, monkeypatch, install_alice=False, setup_env=False)
    res = await _populate_alice_opts(service, alice_prof, "refs/remote_sub/gentle.wav", prompt_text="")
    assert _triplet(res) == ("refs/remote_sub/gentle.wav", "", "zh")


@pytest.mark.asyncio
async def test_unregistered_dir_custom_audio_relative_and_absolute_consistency(tmp_path, monkeypatch):
    service, alice_prof, _ = await _setup_alice_tts_service(tmp_path, monkeypatch)
    short_wav = _write_wav(tmp_path / "characters" / "unregistered" / "short.wav", seconds=1)
    for ref in ("characters/unregistered/short.wav", str(short_wav.resolve())):
        res = await _populate_alice_opts(service, alice_prof, ref, prompt_text="短文本")
        assert "gentle.wav" in res["ref_audio_path"], res["ref_audio_path"]
        assert res["prompt_text"] == "Alice"


@pytest.mark.asyncio
@pytest.mark.parametrize("has_joy", [True, False])
async def test_cross_package_fallback_when_own_gentle_deleted(tmp_path, monkeypatch, has_joy):
    _setup_env(tmp_path, monkeypatch, characters=True)
    p_alice = install(tmp_path, "alice", "Alice", seconds=4)
    if has_joy:
        _write_wav(p_alice / "joy.wav", seconds=5)
        manifest = json.loads((p_alice / "manifest.json").read_text("utf-8"))
        manifest["emotions"]["joy"] = {"audio": "joy.wav", "text": "Alice joy text", "lang": "ja"}
        (p_alice / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    p_bella = install(tmp_path, "bella", "Bella", seconds=4)
    mgr = _discover_manager(tmp_path, monkeypatch)
    (p_alice / "gentle.wav").unlink()

    ctx = _resolve_alice_profile(mgr, str(p_bella / "gentle.wav"), "Bella text", "ja")
    assert "bella" not in str(ctx.ref_audio_path).lower()
    if has_joy:
        assert "joy.wav" in str(ctx.ref_audio_path)
        assert ctx.prompt_text == "Alice joy text"
    else:
        assert (ctx.ref_audio_path, ctx.prompt_text) == ("", "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra,expected_prompt",
    [
        ({"prompt_text": "", "refer_text": "stale alias text"}, ""),
        ({"refer_text": "valid alias text"}, "valid alias text"),
        ({"prompt_text": None, "refer_text": "valid alias text 2"}, "valid alias text 2"),
    ],
)
async def test_populate_voice_profile_opts_prompt_text_alias_precedence(tmp_path, monkeypatch, extra, expected_prompt):
    service, alice_prof, _ = await _setup_alice_tts_service(tmp_path, monkeypatch)
    res = await _populate_alice_opts(service, alice_prof, "refs/unknown_ref.wav", **extra)
    assert res["prompt_text"] == expected_prompt
    if extra.get("prompt_text") == "":
        assert res["ref_audio_path"] == "refs/unknown_ref.wav"


@pytest.fixture
def alice_undeclared_custom_setup(tmp_path, monkeypatch):
    # Synchronous so Path.resolve does not run inside the event loop.
    _setup_env(tmp_path, monkeypatch, characters=True, audio=True)
    p_alice = install(tmp_path, "alice", "Alice", seconds=4)
    custom_wav = _write_wav(p_alice / "refs" / "custom.wav", seconds=4)
    return SimpleNamespace(tmp_path=tmp_path, expected_path=str(custom_wav.resolve()))


@pytest.mark.asyncio
async def test_resolved_valid_package_custom_ref_writes_back_absolute_path_and_captures_identity(
    alice_undeclared_custom_setup, monkeypatch
):
    expected_path = alice_undeclared_custom_setup.expected_path
    service, alice_prof, client = await _setup_alice_tts_service(
        alice_undeclared_custom_setup.tmp_path, monkeypatch, install_alice=False, setup_env=False
    )
    res = await _populate_alice_opts(service, alice_prof, "refs/custom.wav", prompt_text="")
    assert _triplet(res) == (expected_path, "", "zh")
    identity = res.get("_audio_identity")
    assert identity is not None
    assert identity.reference.revision is not None
    assert identity.reference.path.lower() == expected_path.lower()
    assert _triplet(client._build_tts_payload("测试", res)) == (expected_path, "", "zh")
