"""Deterministic regression tests for TTS pipeline and portrait caching performance optimizations."""

from __future__ import annotations

import array
import asyncio
import json
import os
import struct
import threading
import time
import urllib.request
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import MessageCreate, VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.routers import characters as characters_router
from galgame2voice.security.media_urls import sign_media_url
from galgame2voice.services import (
    gpt_sovits_client as client_mod,
    portrait_manifest,
    tts_cache_manager as cache_mod,
    tts_options as tts_options_mod,
    tts_service as tts_service_mod,
)
from galgame2voice.services.chat_pipelines import (
    stream_coordinator as coord_mod,
    tts_pipeline as tts_pipeline_mod,
)
from galgame2voice.services.chat_pipelines.stream_coordinator import SseKeepAlive, StreamCoordinator
from galgame2voice.services.chat_pipelines.stream_lifecycle import _SENTINEL
from galgame2voice.services.gpt_sovits_client import (
    GptSovitsClient,
    _IncrementalWavPeakScanner,
)
from galgame2voice.services.portrait_manifest import (
    clear_portrait_manifest_cache,
    load_portrait_manifest,
)
from galgame2voice.services.tts_cache_manager import TtsCacheManager
from galgame2voice.services.tts_scheduler import TtsScheduler
from galgame2voice.services.tts_service import TtsService
from galgame2voice.utils import audio_concat, http_client, japanese_phonetics
from galgame2voice.utils.audio_concat import _apply_micro_fade, concat_wav_files
from galgame2voice.utils.audio_spec import SILENT_AUDIO_ERROR, wav_peak_amplitude

TINY_WEBP = b"RIFF\x18\x00\x00\x00WEBPVP8L\x0c\x00\x00\x00/\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_v3_portrait_pack(root: Path, layer_ids: tuple[str, ...] = ("1001", "1002", "1003")) -> dict:
    layers_dir = root / "layers" / "A"
    layers_dir.mkdir(parents=True, exist_ok=True)
    for lid in layer_ids:
        (layers_dir / f"{lid}.webp").write_bytes(TINY_WEBP)

    layers = {
        f"A/{lid}": {
            "canvas": "A",
            "file": f"layers/A/{lid}.webp",
            "rect": {"x": 10, "y": 10, "width": 100, "height": 100},
            "z": idx,
            "opacity": 1,
        }
        for idx, lid in enumerate(layer_ids)
    }
    faces_in_look = {
        "01": {"layers": [f"A/{layer_ids[1]}"], "eyesClosed": False},
    }
    top_faces = {
        "01": {"label": "平常", "emotion": "gentle", "weights": {"gentle": 3}},
    }
    if len(layer_ids) >= 3:
        faces_in_look["02"] = {"layers": [f"A/{layer_ids[2]}"], "eyesClosed": False}
        top_faces["02"] = {"label": "微笑", "emotion": "happy", "weights": {"happy": 3}}

    data = {
        "version": 3,
        "defaultOutfit": "uniform",
        "defaultPose": "a",
        "canvases": {"A": {"width": 1000, "height": 1000}},
        "outfits": {"uniform": {"name": "校服", "icon": "🎒"}},
        "poses": {"a": {"name": "站姿", "canvas": "A"}},
        "faces": top_faces,
        "looks": {
            "a/uniform": {
                "pose": "a",
                "outfit": "uniform",
                "crop": {"left": 0, "top": 0, "width": 1000, "height": 1000},
                "faceRect": {"x": 10, "y": 10, "width": 100, "height": 100},
                "headAnchor": {"x": 50, "y": 50},
                "body": [f"A/{layer_ids[0]}"],
                "defaultFace": "01",
                "faces": faces_in_look,
            }
        },
        "layers": layers,
    }
    (root / "layers.json").write_text(json.dumps(data), encoding="utf-8")
    return data


def _build_wav(
    samples: bytes,
    *,
    bits: int = 16,
    audio_format: int = 1,
    sample_rate: int = 32000,
    channels: int = 1,
    extra_chunks: tuple[tuple[bytes, bytes], ...] = (),
    streaming_size: bool = False,
) -> bytes:
    block_align = channels * (bits // 8)
    fmt = struct.pack(
        "<HHIIHH",
        audio_format,
        channels,
        sample_rate,
        sample_rate * block_align,
        block_align,
        bits,
    )
    body = b""
    for cid, payload in extra_chunks:
        body += cid + struct.pack("<I", len(payload)) + payload
        if len(payload) % 2:
            body += b"\x00"
    body += b"fmt " + struct.pack("<I", len(fmt)) + fmt
    data_size = 0xFFFFFFFF if streaming_size else len(samples)
    body += b"data" + struct.pack("<I", data_size) + samples
    if not streaming_size and len(samples) % 2:
        body += b"\x00"
    riff_size = 0xFFFFFFFF if streaming_size else 4 + len(body)
    return b"RIFF" + struct.pack("<I", riff_size) + b"WAVE" + body


def _build_extensible_wav(samples: bytes, *, subformat: int, bits: int, sample_rate: int = 32000) -> bytes:
    block_align = bits // 8
    guid = struct.pack("<H", subformat) + b"\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71"
    fmt = (
        struct.pack("<HHIIHH", 0xFFFE, 1, sample_rate, sample_rate * block_align, block_align, bits)
        + struct.pack("<HHI", 22, bits, 0)
        + guid
    )
    body = b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", len(samples)) + samples
    if len(samples) % 2:
        body += b"\x00"
    return b"RIFF" + struct.pack("<I", 4 + len(body)) + b"WAVE" + body


def _write_wav_file(path: Path, samples: bytes, *, framerate: int = 16000, channels: int = 1, sampwidth: int = 2) -> None:
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(framerate)
        wf.writeframes(samples)


def _reference_apply_micro_fade(raw_frames: bytes, base_params: wave._wave_params) -> bytes:
    """Original full-array micro-fade reference used to prove byte-identical output."""
    if base_params.sampwidth != 2 or len(raw_frames) % (2 * base_params.nchannels) != 0:
        return raw_frames
    total_frames = len(raw_frames) // (base_params.sampwidth * base_params.nchannels)
    fade_frames = min(int(base_params.framerate * 0.005), total_frames // 4)
    if fade_frames <= 0:
        return raw_frames
    samples = array.array("h")
    samples.frombytes(raw_frames)
    n_ch = base_params.nchannels
    for i in range(fade_frames):
        factor = i / fade_frames
        for c in range(n_ch):
            idx_start = i * n_ch + c
            samples[idx_start] = int(samples[idx_start] * factor)
            idx_end = (total_frames - 1 - i) * n_ch + c
            samples[idx_end] = int(samples[idx_end] * factor)
    return samples.tobytes()


# ============================================================================
# 1. Portrait manifest cache + non-mutation + mtime/file invalidation + offloading
# ============================================================================


def test_portrait_manifest_cache_hits_invalidates_and_prevents_mutation(tmp_path, monkeypatch):
    clear_portrait_manifest_cache()
    root = tmp_path / "portrait"
    data = _make_v3_portrait_pack(root)

    read_calls = 0
    real_read_object = portrait_manifest._read_object

    def counting_read_object(path: Path):
        nonlocal read_calls
        read_calls += 1
        return real_read_object(path)

    monkeypatch.setattr(portrait_manifest, "_read_object", counting_read_object)

    first = load_portrait_manifest(root)
    assert first is not None
    reads_after_cold = read_calls
    assert reads_after_cold >= 1

    # Mutate returned manifest deeply; cached entry must stay intact.
    first["layers"]["A/1001"]["file"] = "MUTATED_URL"
    first["costumes"].append({"id": "injected"})

    second = load_portrait_manifest(root)
    assert second is not None
    assert read_calls == reads_after_cold, "second load should hit portrait manifest cache"
    assert second["layers"]["A/1001"]["file"] == "layers/A/1001.webp"
    assert len(second["costumes"]) == 1

    # Deleting a layer file invalidates the cache immediately.
    (root / "layers" / "A" / "1003.webp").unlink()
    after_unlink = load_portrait_manifest(root)
    assert after_unlink is not None
    assert read_calls > reads_after_cold
    assert "02" not in after_unlink["faces"]
    reads_after_unlink = read_calls

    # Editing layers.json (mtime/size change) invalidates the cache immediately.
    (root / "layers" / "A" / "1003.webp").write_bytes(TINY_WEBP)
    data["outfits"]["uniform"]["name"] = "新校服名"
    layers_json = root / "layers.json"
    layers_json.write_text(json.dumps(data), encoding="utf-8")
    st = layers_json.stat()
    os.utime(layers_json, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))

    after_edit = load_portrait_manifest(root)
    assert after_edit is not None
    assert read_calls > reads_after_unlink
    assert after_edit["costumes"][0]["name"] == "新校服名"
    reads_after_edit = read_calls

    # Explicit cache clear forces reload from disk.
    clear_portrait_manifest_cache()
    after_clear = load_portrait_manifest(root)
    assert after_clear is not None
    assert read_calls > reads_after_edit


def test_portrait_manifest_cache_reloads_an_image_replaced_in_place(tmp_path, monkeypatch):
    clear_portrait_manifest_cache()
    root = tmp_path / "portrait"
    _make_v3_portrait_pack(root)

    read_calls = 0
    real_read_object = portrait_manifest._read_object

    def counting_read_object(path: Path):
        nonlocal read_calls
        read_calls += 1
        return real_read_object(path)

    monkeypatch.setattr(portrait_manifest, "_read_object", counting_read_object)

    assert load_portrait_manifest(root) is not None
    reads_after_cold = read_calls

    # Overwriting a layer under the same name keeps the folder's mtime on NTFS;
    # restore it here so only the file itself shows the change.
    canvas_dir = root / "layers" / "A"
    dir_stat = canvas_dir.stat()
    layer = canvas_dir / "1001.webp"
    layer_stat = layer.stat()
    layer.write_bytes(TINY_WEBP + b"\x00" * 16)
    os.utime(layer, ns=(layer_stat.st_atime_ns, layer_stat.st_mtime_ns + 5_000_000))
    os.utime(canvas_dir, ns=(dir_stat.st_atime_ns, dir_stat.st_mtime_ns))

    assert load_portrait_manifest(root) is not None
    assert read_calls > reads_after_cold, "a replaced image must not be served from the stale manifest"
    clear_portrait_manifest_cache()


def test_portrait_manifest_cache_lru_bound(tmp_path, monkeypatch):
    clear_portrait_manifest_cache()
    monkeypatch.setattr(portrait_manifest, "_PORTRAIT_MANIFEST_CACHE_MAX", 2)

    roots = [tmp_path / f"char_{i}" / "portrait" for i in range(3)]
    for r in roots:
        _make_v3_portrait_pack(r)

    assert load_portrait_manifest(roots[0]) is not None
    assert load_portrait_manifest(roots[1]) is not None
    # Touch roots[0] so roots[1] becomes LRU.
    assert load_portrait_manifest(roots[0]) is not None
    assert load_portrait_manifest(roots[2]) is not None

    assert len(portrait_manifest._PORTRAIT_MANIFEST_CACHE) == 2
    assert os.fspath(roots[0].resolve()) in portrait_manifest._PORTRAIT_MANIFEST_CACHE
    assert os.fspath(roots[2].resolve()) in portrait_manifest._PORTRAIT_MANIFEST_CACHE
    assert os.fspath(roots[1].resolve()) not in portrait_manifest._PORTRAIT_MANIFEST_CACHE


@pytest.mark.asyncio
async def test_character_portrait_endpoints_offload_to_thread_and_avoid_per_layer_get_db(
    isolate_test_database, tmp_path, monkeypatch
):
    clear_portrait_manifest_cache()
    layer_ids = tuple(str(1000 + i) for i in range(12))
    pkg_dir = tmp_path / "characters" / "LayeredPerfHeroine"
    _make_v3_portrait_pack(pkg_dir / "portrait", layer_ids=layer_ids)
    (pkg_dir / "portrait" / "uniform").mkdir(parents=True, exist_ok=True)
    (pkg_dir / "portrait" / "uniform" / "01.png").write_bytes(TINY_PNG)

    pkg_obj = SimpleNamespace(
        folder=pkg_dir,
        manifest=SimpleNamespace(id="layered_perf", name="LayeredPerfHeroine", work="perf_work"),
        is_valid=True,
    )
    fake_mgr = SimpleNamespace(
        get_character=lambda name: pkg_obj if name == "LayeredPerfHeroine" else None,
        catalog_warning=None,
    )
    monkeypatch.setattr(characters_router, "get_character_manager", lambda: fake_mgr)

    async with get_db(isolate_test_database) as conn:
        profile = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="LayeredPerfHeroine",
                gpt_weights_path="p.ckpt",
                sovits_weights_path="p.pth",
                ref_audio_path="p.wav",
                prompt_text="テスト",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )

    # 1. Verify list_characters and get_character_portrait run _resolve_character_portrait off the event loop thread.
    main_thread_id = threading.get_ident()
    resolve_threads: list[int] = []
    real_resolve = characters_router._resolve_character_portrait

    def spy_resolve(char_name: str, character_id: int | None = None, **kwargs):
        resolve_threads.append(threading.get_ident())
        return real_resolve(char_name, character_id, **kwargs)

    monkeypatch.setattr(characters_router, "_resolve_character_portrait", spy_resolve)

    # 2. Verify serving 12 concurrent v3 layers does NOT call characters_router.get_db() per layer.
    router_db_calls = 0
    real_router_get_db = characters_router.get_db

    def counting_router_get_db(*args, **kwargs):
        nonlocal router_db_calls
        router_db_calls += 1
        return real_router_get_db(*args, **kwargs)

    monkeypatch.setattr(characters_router, "get_db", counting_router_get_db)

    profile_lookup_calls = 0
    real_get_voice_profile = crud.get_voice_profile

    async def counting_get_voice_profile(conn, pid):
        nonlocal profile_lookup_calls
        profile_lookup_calls += 1
        return await real_get_voice_profile(conn, pid)

    monkeypatch.setattr(crud, "get_voice_profile", counting_get_voice_profile)

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        list_resp = await client.get("/api/characters?user_id=perf_user")
        assert list_resp.status_code == 200
        portrait_resp = await client.get(f"/api/characters/{profile.id}/portrait")
        assert portrait_resp.status_code == 200
        assert portrait_resp.json()["version"] == 3

        assert resolve_threads, "_resolve_character_portrait should have been called"
        assert all(tid != main_thread_id for tid in resolve_threads), (
            "portrait resolution must be offloaded off the event loop thread"
        )

        # Reset counters before fetching 12 layers + signed layer + sprite endpoints.
        router_db_calls = 0
        profile_lookup_calls = 0

        layer_urls = [f"/api/characters/{profile.id}/portrait/layers/A/{lid}.webp" for lid in layer_ids]
        signed_layer_url = sign_media_url(f"/api/media/portrait/{profile.id}/layers/A/{layer_ids[0]}.webp")
        signed_sprite_url = sign_media_url(f"/api/media/portrait/{profile.id}/uniform/01.png")
        legacy_sprite_url = f"/api/characters/{profile.id}/portrait/file/uniform/01.png"

        responses = await asyncio.gather(
            *(client.get(url) for url in (*layer_urls, signed_layer_url, signed_sprite_url, legacy_sprite_url))
        )
        assert all(r.status_code == 200 for r in responses)
        assert router_db_calls == 0, "layer and sprite fetches must not open get_db() directly in router"
        assert profile_lookup_calls == 0, "warm VoiceProfileResolver cache should serve all 15 fetches with 0 DB lookups"

        # 404 semantics for nonexistent and invalid character IDs remain intact.
        assert (await client.get("/api/characters/999999/portrait/layers/A/1000.webp")).status_code == 404
        assert (await client.get("/api/characters/0/portrait/layers/A/1000.webp")).status_code == 404

        # Deleting the profile invalidates VoiceProfileResolver immediately on commit.
        async with real_router_get_db(isolate_test_database) as conn:
            await crud.delete_voice_profile(conn, profile.id)
        assert (await client.get(f"/api/characters/{profile.id}/portrait/layers/A/1000.webp")).status_code == 404


# ============================================================================
# 2. Reduced normalize_japanese_for_tts calls, prosody skip, & phonetics pass
# ============================================================================


@pytest.mark.asyncio
async def test_tts_sentence_normalizes_once_across_pipeline_service_cache_and_client(
    tmp_path, monkeypatch
):
    db_path = tmp_path / "norm_perf.db"
    await init_db(db_path)
    cache = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=db_path)
    scheduler = TtsScheduler()
    monkeypatch.setattr(tts_service_mod, "get_tts_scheduler", lambda: scheduler)

    norm_calls: list[str] = []
    real_norm = japanese_phonetics.normalize_japanese_for_tts

    def counting_norm(text: str) -> str:
        norm_calls.append(text)
        return real_norm(text)

    for mod in (
        japanese_phonetics,
        tts_pipeline_mod,
        tts_service_mod,
        cache_mod,
        client_mod,
        tts_options_mod,
    ):
        monkeypatch.setattr(mod, "normalize_japanese_for_tts", counting_norm)

    wav_payload = _build_wav(struct.pack("<h", 8000) * 800)

    class _StubServer:
        async def handle_request(self, method, path, json_data=None, params=None):
            return httpx.Response(status_code=200, content=wav_payload, headers={"Content-Type": "audio/wav"})

    client = GptSovitsClient(base_url="http://127.0.0.1:9880", server=_StubServer())
    tts_svc = TtsService(client=client, audio_dir=tmp_path / "audio", cache_manager=cache, db_path=str(db_path))

    try:
        # A. Full StreamCoordinator -> TtsStreamPipeline -> TtsService -> TtsCacheManager -> GptSovitsClient path
        async with get_db(db_path) as conn:
            user_msg = await crud.add_message(
                conn, MessageCreate(session_id="norm_sess", role="user", content_chinese="你好")
            )

        async def tokens(*args, **kwargs):
            yield '{"lines": [{"zh": "早上好。", "ja": "（微笑む）乃愛ちゃん、おはよう！", "emotion": "happy", "act": {}}]}'

        coord = StreamCoordinator(
            adapter=SimpleNamespace(stream_chat=tokens, api_key="synthetic"),
            messages=[],
            model_name="test",
            actual_provider_id="synthetic",
            session_id="norm_sess",
            prompt="你好",
            user_msg=user_msg,
            tts_service=tts_svc,
            db_path=str(db_path),
            metrics_collector=SimpleNamespace(record_chat_turn=AsyncMock(return_value={})),
            affection_service=SimpleNamespace(handle_turn_affection=AsyncMock(return_value={"emotion": "happy"})),
            tts_options={"_pre_resolved": True, "ref_audio_path": "dummy.wav", "prompt_text": "dummy"},
            concat_wav_fn=lambda *args: True,
            reply_format="lines",
        )
        events = [ev async for ev in coord.stream()]
        assert any(e.get("event") == "audio_chunk" for e in events)
        assert len(norm_calls) == 1, f"expected 1 normalization per sentence across full pipeline, got {len(norm_calls)}"

        # B. Direct TtsService.synthesize (cache miss + reused options dict across different sentence)
        norm_calls.clear()
        shared_opts = {"_pre_resolved": True, "ref_audio_path": "dummy.wav", "prompt_text": "dummy"}
        await tts_svc.synthesize("（微笑む）こんにちは。", options=shared_opts)
        assert len(norm_calls) == 1

        norm_calls.clear()
        await tts_svc.synthesize("（微笑む）さようなら。", options=shared_opts)
        assert len(norm_calls) == 1
        assert norm_calls[0] == "（微笑む）さようなら。"

        # C. Direct client.synthesize without pre-normalized options still normalizes
        norm_calls.clear()
        await client.synthesize("（ため息）ありがとう。", options={"ref_audio_path": "dummy.wav", "prompt_text": "dummy"})
        assert len(norm_calls) == 1

        # D. Standalone compute_cache_key normalizes only once (not twice via resolve_default_text_split_method)
        norm_calls.clear()
        cache.compute_cache_key("テスト台詞です。")
        assert len(norm_calls) == 1
    finally:
        await scheduler.aclose()
        await cache.aclose()


def test_sanitize_dynamic_voice_options_skips_prosody_when_all_fields_present(tmp_path, monkeypatch):
    service = TtsService(audio_dir=tmp_path / "audio", db_path=str(tmp_path / "prosody.db"))
    prosody_calls = 0
    real_calc = tts_service_mod.calculate_adaptive_prosody

    def counting_calc(*args, **kwargs):
        nonlocal prosody_calls
        prosody_calls += 1
        return real_calc(*args, **kwargs)

    monkeypatch.setattr(tts_service_mod, "calculate_adaptive_prosody", counting_calc)

    full_opts = {
        "ai_adaptive_voice": True,
        "emotion": "happy",
        "speed": 1.05,
        "temperature": 0.9,
        "top_k": 15,
        "top_p": 0.95,
        "fragment_interval": 0.25,
    }
    sanitized = service._sanitize_dynamic_voice_options(dict(full_opts), text="こんにちは！")
    assert prosody_calls == 0
    assert sanitized["speed_factor"] == 1.05

    partial_opts = {"ai_adaptive_voice": True, "emotion": "happy", "speed": 1.05}
    sanitized_partial = service._sanitize_dynamic_voice_options(dict(partial_opts), text="こんにちは！")
    assert prosody_calls == 1
    assert "temperature" in sanitized_partial and "fragment_interval" in sanitized_partial


def test_phonetics_skips_duplicate_name_pass_when_unchanged_but_runs_when_needed(monkeypatch):
    name_pass_calls = 0
    real_names = japanese_phonetics.normalize_galgame_names_and_readings

    def counting_names(text: str) -> str:
        nonlocal name_pass_calls
        name_pass_calls += 1
        return real_names(text)

    monkeypatch.setattr(japanese_phonetics, "normalize_galgame_names_and_readings", counting_names)

    # Plain sentence without decorations/laugh-w: single name normalization pass.
    assert japanese_phonetics.normalize_japanese_for_tts("白雪乃愛さん、こんにちは！") == "しらゆきのあさん、こんにちは！"
    assert name_pass_calls == 1

    # Decoration stripping modifies text: second pass still runs to catch newly exposed patterns.
    name_pass_calls = 0
    assert japanese_phonetics.normalize_japanese_for_tts("乃愛///です") == "のあ、です"
    assert name_pass_calls == 2


# ============================================================================
# 3. Incremental WAV peak scanner matching wav_peak_amplitude
# ============================================================================


@pytest.mark.parametrize("chunk_size", [7, 13, 64, 4095, 4096])
@pytest.mark.parametrize(
    "wav_bytes",
    [
        pytest.param(_build_wav(b"\x00\x00" * 500 + struct.pack("<h", 12345) + b"\x00\x00" * 100), id="pcm16_voice"),
        pytest.param(_build_wav(b"\x00\x00" * 100 + struct.pack("<h", -32768)), id="pcm16_int16_min"),
        pytest.param(_build_wav(b"\x00\x00" * 600), id="pcm16_silent"),
        pytest.param(
            _build_wav(struct.pack("<8f", 0.0, -0.0, 0.0, -0.0, 0.0, 0.25, 0.0, -0.5), bits=32, audio_format=3),
            id="f32_voice",
        ),
        pytest.param(_build_wav(struct.pack("<8f", 0.0, -0.0, 0.0, -0.0, 0.0, -0.0, 0.0, -0.0), bits=32, audio_format=3), id="f32_silent"),
        pytest.param(
            _build_wav(b"\x00\x00\x00\x80" * 4 + b"\x80\x00\x00\x00", bits=32, audio_format=3),
            id="f32_subnormal",
        ),
        pytest.param(
            _build_wav(
                b"\x00\x00" * 50 + struct.pack("<h", 2048),
                extra_chunks=((b"JUNK", b"abc"), (b"LIST", b"123456")),
            ),
            id="extra_odd_and_even_chunks",
        ),
        pytest.param(_build_extensible_wav(b"\x00\x00" * 20 + struct.pack("<h", 4096), subformat=1, bits=16), id="extensible_pcm16"),
        pytest.param(_build_extensible_wav(struct.pack("<4f", 0.0, -0.0, 0.75, 0.0), subformat=3, bits=32), id="extensible_f32"),
        pytest.param(_build_wav(b""), id="empty_data"),
        pytest.param(
            _build_wav(b"\x00\x00" * 40 + struct.pack("<h", 16384), streaming_size=True),
            id="streaming_0xffffffff",
        ),
    ],
)
def test_incremental_wav_peak_scanner_matches_full_buffer(wav_bytes: bytes, chunk_size: int):
    scanner = _IncrementalWavPeakScanner()
    buf = bytearray()
    for offset in range(0, len(wav_bytes), chunk_size):
        buf.extend(wav_bytes[offset : offset + chunk_size])
        got = scanner.scan(buf)
        expected = wav_peak_amplitude(bytes(buf))
        if expected is None:
            assert got is None
        else:
            assert got == pytest.approx(expected, rel=1e-6, abs=1e-12)


@pytest.mark.asyncio
async def test_stream_tts_uses_incremental_scanner_without_calling_wav_peak_amplitude(monkeypatch):
    def _forbid_full_scan(_audio: bytes):
        raise AssertionError("stream_tts must use incremental scanner, not O(N^2) wav_peak_amplitude")

    monkeypatch.setattr(client_mod, "wav_peak_amplitude", _forbid_full_scan)

    leading_silence_wav = _build_wav(b"\x00\x00" * 32000 + struct.pack("<h", 9000) * 4000)
    pure_silence_wav = _build_wav(b"\x00\x00" * 70000)

    class _ChunkStream(httpx.AsyncByteStream):
        def __init__(self, payload: bytes):
            self._chunks = [payload[i : i + 4096] for i in range(0, len(payload), 4096)]

        async def __aiter__(self):
            for c in self._chunks:
                yield c

    for payload, should_raise in ((leading_silence_wav, False), (pure_silence_wav, True)):
        transport = httpx.MockTransport(
            lambda _req, p=payload: httpx.Response(200, headers={"Content-Type": "audio/wav"}, stream=_ChunkStream(p))
        )
        client = GptSovitsClient(base_url="http://mock-engine:9880", client=httpx.AsyncClient(transport=transport))
        opts = {"_pre_resolved": True, "ref_audio_path": "dummy.wav", "prompt_text": "dummy"}
        if should_raise:
            with pytest.raises(RuntimeError) as exc_info:
                _ = [c async for c in client.stream_tts("こんにちは", options=opts, chunk_size=4096)]
            assert str(exc_info.value) == SILENT_AUDIO_ERROR
        else:
            out = b"".join([c async for c in client.stream_tts("こんにちは", options=opts, chunk_size=4096)])
            assert out == payload


# ============================================================================
# 4. Batched TTS cache pruning, buffered stream_cached, and hit recording
# ============================================================================


@pytest.mark.asyncio
async def test_tts_cache_prune_batches_sqlite_deletions_in_one_transaction(tmp_path, monkeypatch):
    db_path = str(tmp_path / "prune_batch.db")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    await init_db(db_path)

    payload = b"RIFF" + (40).to_bytes(4, "little") + b"WAVE" + b"\x01" * 36
    async with get_db(db_path) as conn:
        for i in range(50):
            fp = cache_dir / f"prune_key_{i:03d}.wav"
            fp.write_bytes(payload)
            await crud.upsert_tts_cache_entry(
                conn, f"prune_key_{i:03d}", f"t{i}", f"t{i}", 1, "h", str(fp), len(payload)
            )

    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_entries=100, max_cache_mb=100)
    tx_count = 0
    real_imm_tx = cache_mod.immediate_transaction

    def counting_imm_tx(conn, *args, **kwargs):
        nonlocal tx_count
        tx_count += 1
        return real_imm_tx(conn, *args, **kwargs)

    monkeypatch.setattr(cache_mod, "immediate_transaction", counting_imm_tx)

    try:
        pruned = await mgr.prune(max_entries=10, max_mb=100)
        assert pruned == 42
        assert tx_count == 1, f"expected 1 batched transaction for 42 pruned rows, got {tx_count}"
        assert (await mgr.get_stats())["total_files"] == 8
    finally:
        await mgr.aclose()


@pytest.mark.asyncio
async def test_stream_cached_batches_disk_reads_while_preserving_chunk_size(tmp_path, monkeypatch):
    db_path = str(tmp_path / "stream_read.db")
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    await init_db(db_path)

    mgr = TtsCacheManager(cache_dir=cache_dir, db_path=db_path, max_mem_mb=1)
    audio = b"RIFF" + (200_000).to_bytes(4, "little") + b"WAVE" + (b"ABCD" * 50_000)
    await mgr.put("stream_big_key", "text", "text", 1, "h", audio)
    mgr._mem_cache_discard("stream_big_key")

    read_sizes: list[int] = []
    real_open = open

    class _CountingHandle:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def read(self, size=-1):
            read_sizes.append(size)
            return self._inner.read(size)

    def tracking_open(path, *args, **kwargs):
        h = real_open(path, *args, **kwargs)
        if Path(path) == cache_dir / "stream_big_key.wav":
            return _CountingHandle(h)
        return h

    monkeypatch.setattr("builtins.open", tracking_open)

    try:
        chunks = [c async for c in mgr.stream_cached("stream_big_key", chunk_size=4096)]
        assert b"".join(chunks) == audio
        assert all(0 < len(c) <= 4096 for c in chunks)
        # First read is 4096, subsequent reads are 64 KiB -> <= 6 reads total (vs 50+ reads at 4 KiB).
        assert read_sizes[0] == 4096
        assert len(read_sizes) <= 6, f"expected batched disk reads, saw {len(read_sizes)} reads: {read_sizes}"
    finally:
        await mgr.aclose()


@pytest.mark.asyncio
async def test_record_hit_locked_skips_dead_throttle_touch(tmp_path, monkeypatch):
    db_path = str(tmp_path / "hit_touch.db")
    await init_db(db_path)
    mgr = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=db_path)
    monkeypatch.setattr(mgr, "_throttle_touch", lambda _k: (_ for _ in ()).throw(AssertionError("dead throttle called")))

    try:
        await mgr.put("k1", "text", "text", 1, "h", b"AUDIO")
        for _ in range(4):
            assert await mgr.get("k1") is not None
        assert mgr._dirty_touches["k1"] == 4
        assert mgr._hits == 4
    finally:
        await mgr.aclose()


# ============================================================================
# 5. Single-open concat_wav_files and boundary-slice _apply_micro_fade
# ============================================================================


@pytest.mark.parametrize(
    ("framerate", "channels", "n_frames"),
    [
        (16000, 1, 400),
        (32000, 1, 2000),
        (44100, 2, 1500),
        (16000, 2, 12),
        (16000, 1, 3),
    ],
)
def test_apply_micro_fade_is_byte_identical_to_full_array_reference(framerate: int, channels: int, n_frames: int):
    params = wave._wave_params(channels, 2, framerate, n_frames, "NONE", "not compressed")
    samples = array.array("h", [((i * 131 - 32768) % 65536) - 32768 for i in range(n_frames * channels)])
    raw = samples.tobytes()
    assert _apply_micro_fade(raw, params) == _reference_apply_micro_fade(raw, params)


def test_concat_wav_files_opens_each_input_once(tmp_path, monkeypatch):
    chunks = []
    for idx in range(3):
        p = tmp_path / f"chunk_{idx}.wav"
        samples = array.array("h", [5000 * (idx + 1)] * 320).tobytes()
        _write_wav_file(p, samples, framerate=16000, channels=1, sampwidth=2)
        chunks.append(p)

    read_opens: list[str] = []
    real_wave_open = wave.open

    def counting_wave_open(f, mode=None):
        if mode == "rb":
            read_opens.append(str(f))
        return real_wave_open(f, mode)

    monkeypatch.setattr(audio_concat.wave, "open", counting_wave_open)

    out = tmp_path / "merged.wav"
    assert concat_wav_files(chunks, out, pause_duration=0.1) is True
    assert len(read_opens) == 3, f"expected 1 open per input WAV (3 total), got {len(read_opens)}"

    with real_wave_open(str(out), "rb") as w:
        assert w.getnframes() == 320 * 3 + int(16000 * 0.1) * 2


# ============================================================================
# 6. Event pump task reuse without leaking waiters
# ============================================================================


@pytest.mark.asyncio
async def test_pump_events_reuses_waiter_tasks_across_timeouts_and_cleans_up(monkeypatch):
    real_monotonic = time.monotonic
    offset = 0.0
    monkeypatch.setattr(coord_mod.time, "monotonic", lambda: real_monotonic() + offset)

    created_coro_names: list[str] = []
    real_create_task = asyncio.create_task

    def counting_create_task(coro, *args, **kwargs):
        created_coro_names.append(getattr(coro, "__qualname__", str(coro)))
        return real_create_task(coro, *args, **kwargs)

    # Reduce the 0.5s wait timeout slightly? No — drive 2 ticks cleanly with fast sleep.
    event_queue: asyncio.Queue = asyncio.Queue()
    cancel_event = asyncio.Event()
    run = SimpleNamespace(event_queue=event_queue, cancel_event=cancel_event, obsolete_before=0, announced_lines=[])
    coordinator = StreamCoordinator.__new__(StreamCoordinator)

    existing_tasks = set(asyncio.all_tasks())
    monkeypatch.setattr(coord_mod.asyncio, "create_task", counting_create_task)

    pump = coordinator._pump_events(run)

    async def _driver():
        nonlocal offset
        await asyncio.sleep(0.05)
        offset = 6.0  # Trigger keep-alive on first 0.5s wakeup
        await asyncio.sleep(0.6)
        await event_queue.put({"event": "text", "data": {"delta_chinese": "hello"}})
        await event_queue.put(_SENTINEL)
        await event_queue.put(_SENTINEL)

    driver = real_create_task(_driver())
    emitted = []
    try:
        async for ev in pump:
            emitted.append(ev)
    finally:
        await driver
        await pump.aclose()

    assert any(isinstance(ev, SseKeepAlive) for ev in emitted)
    assert any(isinstance(ev, dict) and ev.get("event") == "text" for ev in emitted)
    # 1 Queue.get + 1 Event.wait reused across the timeout + keep-alive (not recreated on every poll).
    assert len(created_coro_names) == 2, f"expected 2 reused waiter tasks, created: {created_coro_names}"
    leaked = set(asyncio.all_tasks()) - existing_tasks - {asyncio.current_task()}
    assert not leaked, f"leaked waiter tasks: {leaked}"


# ============================================================================
# 7. HTTP proxy key caches OS registry lookup while reflecting env immediately
# ============================================================================


def test_http_client_caches_os_system_proxy_within_ttl_and_reads_env_immediately(monkeypatch):
    # getproxies_environment() reads every *_proxy variable (DOCKER_HTTPS_PROXY too).
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name, raising=False)

    os_calls = 0
    fake_now = 100.0
    registry_state = {"https": "http://127.0.0.1:7890"}

    def fake_registry():
        nonlocal os_calls
        os_calls += 1
        return dict(registry_state)

    monkeypatch.setattr(urllib.request, "getproxies_registry", fake_registry, raising=False)
    monkeypatch.setattr(http_client, "_ORIG_GETPROXIES_REGISTRY", fake_registry)
    monkeypatch.setattr(http_client, "_system_proxy_cache", None)
    monkeypatch.setattr(http_client.time, "monotonic", lambda: fake_now)

    # Repeated lookups within 2.0s TTL hit cache (1 OS call).
    k1 = http_client._current_proxy_key()
    k2 = http_client._current_proxy_key()
    assert k1 == k2 == (("https", "http://127.0.0.1:7890"),)
    assert os_calls == 1

    # Environment variable changes bypass the OS cache immediately (0s delay).
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    k_env = http_client._current_proxy_key()
    assert k_env == (("https", "http://127.0.0.1:9999"),)
    assert os_calls == 1

    # Clearing env returns to cached OS proxy until TTL expires, then refreshes.
    monkeypatch.delenv("HTTPS_PROXY")
    assert http_client._current_proxy_key() == (("https", "http://127.0.0.1:7890"),)
    assert os_calls == 1

    registry_state["https"] = "http://127.0.0.1:7891"
    fake_now = 102.5
    assert http_client._current_proxy_key() == (("https", "http://127.0.0.1:7891"),)
    assert os_calls == 2
