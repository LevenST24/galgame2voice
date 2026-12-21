"""End-to-end integration test for the character creation workflow.

Chains together the full author -> consumer lifecycle across two completely
isolated application instances (Instance A = author, Instance B = consumer):

1. Wizard create (PR #1687 ``agy/v314-pack-maker``):
   ``POST /api/characters/create`` (multipart) with 3 distinct 4–6 s sine-wave
   reference audio clips and a tiny default portrait PNG.
2. Voice audition (main):
   Attach external dummy ``.ckpt`` / ``.pth`` weights via
   ``PUT /api/voice/profiles/{id}``, verify ``GET /api/characters/{id}/voice-audition``
   reports all 3 emotions as playable, and run ``POST`` audition against the
   in-process ``MockGptSovitsServer`` stand-in.
3. Layered portrait tuning (PR #1682 ``agy/v314-portrait-tuner``):
   Add a synthetic v3 ``portrait/layers.json`` + layer PNGs, call
   ``POST /api/characters/rescan``, save offsets with
   ``PUT /api/characters/{id}/portrait/layer-offsets``, and read them back via
   ``GET /api/characters/{id}/portrait``.
4. Story event editing and preview (PR #1689, merged in ``main``):
   Save a behavior config with a story event via
   ``PUT /api/characters/{id}/behavior``, then verify
   ``POST /api/characters/{id}/behavior/story-preview`` reports ``level_low``
   at level 1 and triggers at level 2 with the matching keyword.
5. Pre-export check (PR #1690 ``agy/v314-voice-weights`` + ``main``):
   Call ``GET /api/characters/{id}/check`` (expect no errors and
   ``weight_outside_pack`` hint because weights sit outside the pack) and
   again with ``include_weights=false`` (expect no weight-related hints).
6. Light character pack export (main):
   Call ``GET /api/characters/{id}/export?include_weights=false`` and inspect
   the ZIP for stripped weights, ``weights_included: false``, absence of
   weight path keys, all 3 reference audio files, layered portrait assets,
   ``portrait/layer_offsets.json``, and ``behavior.json``.
7. Clean import on Instance B (main):
   Import the exported ZIP into a fresh isolated instance and verify profile
   metadata, emotion count, ``is_text_only_profile``, audition bench status
   (``is_builtin: false``, 3 emotions, all ``playable: false``), portrait
   offsets, story preview parity, and zero check errors.
8. Duplicate import handling on Instance B (main):
   Re-import the same ZIP and assert 409 conflict with no leftover partial
   directories under Instance B's characters folder.
"""

from __future__ import annotations

import io
import json
import math
from pathlib import Path
import struct
import wave
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import character_voice_catalog, gpt_sovits_client
from galgame2voice.services.builtin_characters import is_text_only_profile
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.character_package import _AUDIO_PROBE_CACHE
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.portrait_manifest import clear_portrait_manifest_cache
from galgame2voice.services.voice_manager import get_voice_manager, set_voice_manager
from tests.conftest import MockGptSovitsServer

BASE_URL = "http://127.0.0.1:8080"

_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x02\x00\x00\x00\x03"
    b"\x08\x06\x00\x00\x00\x94\xa9\xd8\x17\x00\x00\x00\x11IDATx\x9cc\xf8\xcf"
    b"\xc0\xf0\x1f\x84\x19\x00\x00\x00\x00\xff\xff\x03\x00\x05\x00\x01\x01"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)

_WEIGHT_ISSUE_CODES = frozenset({
    "weight_outside_pack",
    "weight_missing",
    "weight_empty",
    "text_only_no_weights",
    "profile_weight_missing",
    "pack_path_escape",
})


def _make_sine_wav_bytes(
    *,
    duration_sec: float,
    freq_hz: float,
    sample_rate: int = 8000,
    amplitude: int = 4000,
) -> bytes:
    """Build a mono 16-bit PCM WAV containing a sine wave of the given frequency."""
    num_frames = int(sample_rate * duration_sec)
    step = 2.0 * math.pi * freq_hz / sample_rate
    samples = (int(amplitude * math.sin(i * step)) for i in range(num_frames))
    pcm = struct.pack(f"<{num_frames}h", *samples)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm)
    return buf.getvalue()


def _write_v3_layered_portrait(portrait_dir: Path) -> None:
    """Write a minimal valid v3 layered portrait matching manifest default costume/face."""
    layers_dir = portrait_dir / "layers" / "A"
    layers_dir.mkdir(parents=True, exist_ok=True)
    for name in ("body", "eye_open", "eye_closed", "mouth_closed", "mouth_open", "blush"):
        (layers_dir / f"{name}.png").write_bytes(_TINY_PNG)

    manifest = {
        "version": 3,
        "defaultOutfit": "default",
        "defaultPose": "a",
        "canvases": {"A": {"width": 1000, "height": 1500}},
        "outfits": {"default": {"name": "默认服装"}},
        "poses": {"a": {"name": "站姿", "canvas": "A"}},
        "faces": {
            "default": {"label": "平常", "emotion": "gentle", "weights": {"gentle": 3}},
            "02": {"label": "微笑", "emotion": "happy", "weights": {"happy": 3}},
            "14": {"label": "闭眼", "emotion": "sad", "weights": {"sad": 1}},
        },
        "looks": {
            "a/default": {
                "pose": "a",
                "outfit": "default",
                "crop": {"left": 100, "top": 100, "width": 800, "height": 1200},
                "faceRect": {"x": 200, "y": 50, "width": 300, "height": 300},
                "headAnchor": {"x": 350, "y": 60},
                "body": ["A/body"],
                "blush": ["A/blush"],
                "defaultFace": "default",
                "faces": {
                    "default": {
                        "layers": ["A/eye_open", "A/mouth_closed"],
                        "eyesClosed": False,
                        "blink": {"closed": "14"},
                        "mouth": {"closed": "default", "open": "02"},
                    },
                    "02": {"layers": ["A/eye_open", "A/mouth_open"], "eyesClosed": False},
                    "14": {"layers": ["A/eye_closed", "A/mouth_closed"], "eyesClosed": True},
                },
            }
        },
        "layers": {
            "A/body": {
                "canvas": "A",
                "file": "layers/A/body.png",
                "rect": {"x": 150, "y": 150, "width": 600, "height": 1000},
                "z": 0,
                "opacity": 1,
            },
            "A/eye_open": {
                "canvas": "A",
                "file": "layers/A/eye_open.png",
                "rect": {"x": 300, "y": 250, "width": 120, "height": 60},
                "z": 10,
                "opacity": 1,
            },
            "A/eye_closed": {
                "canvas": "A",
                "file": "layers/A/eye_closed.png",
                "rect": {"x": 300, "y": 250, "width": 120, "height": 60},
                "z": 10,
                "opacity": 1,
            },
            "A/mouth_closed": {
                "canvas": "A",
                "file": "layers/A/mouth_closed.png",
                "rect": {"x": 330, "y": 340, "width": 60, "height": 30},
                "z": 12,
                "opacity": 1,
            },
            "A/mouth_open": {
                "canvas": "A",
                "file": "layers/A/mouth_open.png",
                "rect": {"x": 330, "y": 340, "width": 60, "height": 40},
                "z": 12,
                "opacity": 1,
            },
            "A/blush": {
                "canvas": "A",
                "file": "layers/A/blush.png",
                "rect": {"x": 280, "y": 300, "width": 160, "height": 40},
                "z": 15,
                "opacity": 0.8,
            },
        },
    }
    (portrait_dir / "layers.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def _reset_global_singletons() -> None:
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    set_voice_manager(None)
    character_voice_catalog._global_catalog = None
    gpt_sovits_client._global_gpt_sovits_client = None
    clear_behavior_cache()
    clear_portrait_manifest_cache()
    _AUDIO_PROBE_CACHE.clear()


async def _bootstrap_instance(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[object, Path, MockGptSovitsServer]:
    data_dir = root / "data"
    chars_dir = root / "characters"
    audio_dir = root / "audio"
    logs_dir = root / "logs"
    for d in (data_dir, chars_dir, audio_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    monkeypatch.setenv("DATA_DIR_NAME", str(data_dir))
    monkeypatch.setenv("CHARACTERS_DIR_NAME", str(chars_dir))
    monkeypatch.setenv("AUDIO_DIR_NAME", str(audio_dir))
    monkeypatch.setenv("LOGS_DIR_NAME", str(logs_dir))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(data_dir / "galgame2voice.db"))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")

    _reset_global_singletons()
    app = create_app()
    await init_db()

    mock_server = MockGptSovitsServer()
    mock_server.set_online(True)
    # MockGptSovitsServer handles requests in-memory without binding any TCP port.
    mock_client = GptSovitsClient(base_url="http://127.0.0.1:29991", server=mock_server)
    monkeypatch.setattr(gpt_sovits_client, "_global_gpt_sovits_client", mock_client)
    vm = get_voice_manager()
    vm.client = mock_client
    vm.gpt_sovits_client = mock_client
    vm.tts_service.client = mock_client
    return app, chars_dir, mock_server


def _story_behavior_config() -> dict:
    return {
        "version": "1.0",
        "inherit_default_compliments": True,
        "base_turn_points": 1,
        "max_turn_points": 10,
        "min_turn_points": -10,
        "story_events": [
            {
                "id": "ev_rain",
                "title": "雨天共伞",
                "min_level": 2,
                "max_level": 5,
                "keywords": ["下雨"],
                "scene": None,
                "prompt_hint": "一起在屋檐下躲雨",
                "choices": ["递出雨伞", "等雨停"],
                "once": True,
            }
        ],
    }


@pytest.mark.asyncio
async def test_character_creation_end_to_end(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    char_name = "雨音 栞"
    char_package_id = "amane_e2e"
    expected_offsets = {"A/eye_open": {"dx": 6, "dy": -4}}
    emotions_payload = [
        {"name": "gentle", "text": "こんにちは、雨音栞です。", "lang": "ja", "description": "温柔"},
        {"name": "happy", "text": "わあ、とっても嬉しいよ！", "lang": "ja", "description": "开心"},
        {"name": "sad", "text": "少しだけ、寂しいな。", "lang": "ja", "description": "低落"},
    ]

    try:
        # =====================================================================
        # Instance A (author)
        # =====================================================================
        a_root = tmp_path / "instance_a"
        app_a, a_chars_dir, mock_a = await _bootstrap_instance(a_root, monkeypatch)

        async with AsyncClient(transport=ASGITransport(app=app_a), base_url=BASE_URL) as client_a:
            # Step 1: Wizard create package (PR #1687)
            form_data = {
                "name": char_name,
                "character_id": char_package_id,
                "work": "e2e_demo",
                "description": "端到端测试合成角色",
                "system_prompt": f"你是{char_name}，喜欢在下雨天听雨声。",
                "default_emotion": "gentle",
                "emotions": json.dumps(emotions_payload, ensure_ascii=False),
            }
            files = [
                ("portrait_default", ("default.png", _TINY_PNG, "image/png")),
                ("emotion_audio_0", ("gentle.wav", _make_sine_wav_bytes(duration_sec=4.2, freq_hz=330.0), "audio/wav")),
                ("emotion_audio_1", ("happy.wav", _make_sine_wav_bytes(duration_sec=4.8, freq_hz=440.0), "audio/wav")),
                ("emotion_audio_2", ("sad.wav", _make_sine_wav_bytes(duration_sec=5.4, freq_hz=550.0), "audio/wav")),
            ]
            create_resp = await client_a.post("/api/characters/create", data=form_data, files=files)
            assert create_resp.status_code == 200, f"[Step 1] create failed: {create_resp.text}"
            create_body = create_resp.json()
            assert create_body["status"] == "ok", f"[Step 1] unexpected create status: {create_body}"
            a_char_id = int(create_body["character_id"])
            folder_name = create_body["folder"]
            a_pack_dir = a_chars_dir / folder_name
            assert a_pack_dir.is_dir(), f"[Step 1] pack dir missing: {a_pack_dir}"
            assert (a_pack_dir / "manifest.json").is_file(), "[Step 1] manifest.json missing"
            created_manifest = json.loads((a_pack_dir / "manifest.json").read_text(encoding="utf-8"))
            assert set(created_manifest["emotions"].keys()) == {"gentle", "happy", "sad"}, (
                f"[Step 1] expected 3 emotions in manifest: {created_manifest['emotions']}"
            )
            for emo_key, emo_val in created_manifest["emotions"].items():
                assert (a_pack_dir / emo_val["audio"]).is_file(), (
                    f"[Step 1] audio file missing for emotion {emo_key}: {emo_val['audio']}"
                )

            chars_a = await client_a.get("/api/characters")
            assert chars_a.status_code == 200, f"[Step 1] GET /api/characters failed: {chars_a.text}"
            listed_a = [c for c in chars_a.json()["characters"] if c["id"] == a_char_id]
            assert len(listed_a) == 1 and listed_a[0]["name"] == char_name, (
                f"[Step 1] created character not listed in A: {chars_a.json()}"
            )

            # Step 2: Configure external dummy weights & audition via stand-in engine
            ext_weights_dir = a_root / "external_weights"
            ext_weights_dir.mkdir(parents=True, exist_ok=True)
            ext_gpt = ext_weights_dir / "amane.ckpt"
            ext_sovits = ext_weights_dir / "amane.pth"
            ext_gpt.write_bytes(b"mock-gpt-weights" * 32)
            ext_sovits.write_bytes(b"mock-sovits-weights" * 32)

            upd_resp = await client_a.put(
                f"/api/voice/profiles/{a_char_id}",
                json={
                    "gpt_weights_path": str(ext_gpt),
                    "sovits_weights_path": str(ext_sovits),
                },
            )
            assert upd_resp.status_code == 200, f"[Step 2] PUT voice profile failed: {upd_resp.text}"

            aud_get_a = await client_a.get(f"/api/characters/{a_char_id}/voice-audition")
            assert aud_get_a.status_code == 200, f"[Step 2] GET voice-audition failed: {aud_get_a.text}"
            aud_body_a = aud_get_a.json()
            assert aud_body_a["is_builtin"] is False, f"[Step 2] expected non-builtin: {aud_body_a}"
            assert aud_body_a["text_only"] is False, f"[Step 2] expected voiced character: {aud_body_a}"
            assert len(aud_body_a["emotions"]) == 3, f"[Step 2] expected 3 emotions: {aud_body_a}"
            assert all(e["playable"] is True for e in aud_body_a["emotions"]), (
                f"[Step 2] expected all 3 emotions playable: {aud_body_a['emotions']}"
            )

            aud_post_a = await client_a.post(
                f"/api/characters/{a_char_id}/voice-audition",
                json={"emotion": "gentle", "text": "こんにちは、試聴テストです。"},
            )
            assert aud_post_a.status_code == 200, f"[Step 2] POST voice-audition failed: {aud_post_a.text}"
            aud_result = aud_post_a.json()
            assert aud_result["audio_url"].startswith("/audio/"), (
                f"[Step 2] unexpected audio_url: {aud_result}"
            )
            audio_resp = await client_a.get(aud_result["audio_url"])
            assert audio_resp.status_code == 200 and audio_resp.content[:4] == b"RIFF", (
                f"[Step 2] audition audio unreadable: status={audio_resp.status_code}"
            )
            tts_calls = [c for c in mock_a.call_history if c["endpoint"] == "/tts"]
            assert tts_calls, f"[Step 2] mock engine did not receive /tts call: {mock_a.call_history}"

            # Step 3: Add synthetic v3 layered portrait, rescan, save offsets (PR #1682)
            _write_v3_layered_portrait(a_pack_dir / "portrait")
            rescan_a = await client_a.post("/api/characters/rescan")
            assert rescan_a.status_code == 200, f"[Step 3] rescan failed: {rescan_a.text}"

            put_offsets = await client_a.put(
                f"/api/characters/{a_char_id}/portrait/layer-offsets",
                json={"version": 1, "offsets": expected_offsets},
            )
            assert put_offsets.status_code == 200, f"[Step 3] PUT layer-offsets failed: {put_offsets.text}"
            assert put_offsets.json()["layer_offsets"] == expected_offsets, (
                f"[Step 3] unexpected PUT layer-offsets response: {put_offsets.json()}"
            )

            get_portrait_a = await client_a.get(f"/api/characters/{a_char_id}/portrait")
            assert get_portrait_a.status_code == 200, f"[Step 3] GET portrait failed: {get_portrait_a.text}"
            portrait_body_a = get_portrait_a.json()
            assert portrait_body_a["enabled"] is True and portrait_body_a["version"] == 3, (
                f"[Step 3] expected enabled v3 portrait: {portrait_body_a}"
            )
            assert portrait_body_a["layer_offsets"] == expected_offsets, (
                f"[Step 3] portrait did not return saved layer_offsets: {portrait_body_a}"
            )

            # Step 4: Save story event behavior & preview trigger (PR #1689)
            beh_cfg = _story_behavior_config()
            put_beh = await client_a.put(f"/api/characters/{a_char_id}/behavior", json=beh_cfg)
            assert put_beh.status_code == 200, f"[Step 4] PUT behavior failed: {put_beh.text}"
            get_beh = await client_a.get(f"/api/characters/{a_char_id}/behavior")
            assert get_beh.status_code == 200, f"[Step 4] GET behavior failed: {get_beh.text}"
            saved_beh = get_beh.json()["config"]

            prev_low = await client_a.post(
                f"/api/characters/{a_char_id}/behavior/story-preview",
                json={"config": saved_beh, "level": 1, "message": "外面下雨了", "seen_event_ids": []},
            )
            assert prev_low.status_code == 200, f"[Step 4] story-preview (level 1) failed: {prev_low.text}"
            low_body = prev_low.json()
            assert low_body["triggered"] is None, f"[Step 4] level 1 should not trigger: {low_body}"
            low_check = next((c for c in low_body["checks"] if c["id"] == "ev_rain"), None)
            assert low_check is not None and low_check["reason"] == "level_low", (
                f"[Step 4] expected level_low for ev_rain at level 1: {low_body}"
            )

            prev_hit = await client_a.post(
                f"/api/characters/{a_char_id}/behavior/story-preview",
                json={"config": saved_beh, "level": 2, "message": "外面下雨了", "seen_event_ids": []},
            )
            assert prev_hit.status_code == 200, f"[Step 4] story-preview (level 2) failed: {prev_hit.text}"
            hit_body = prev_hit.json()
            assert hit_body["triggered"] is not None and hit_body["triggered"]["id"] == "ev_rain", (
                f"[Step 4] expected ev_rain to trigger at level 2 with keyword 下雨: {hit_body}"
            )
            hit_check = next((c for c in hit_body["checks"] if c["id"] == "ev_rain"), None)
            assert hit_check is not None and hit_check["reason"] == "triggered", (
                f"[Step 4] expected triggered check reason: {hit_body}"
            )

            # Step 5: Pre-export check (with and without include_weights=false, PR #1690)
            chk_full = await client_a.get(f"/api/characters/{a_char_id}/check")
            assert chk_full.status_code == 200, f"[Step 5] GET /check failed: {chk_full.text}"
            chk_full_body = chk_full.json()
            assert chk_full_body["ok"] is True and chk_full_body["errors"] == 0, (
                f"[Step 5] expected no errors in /check: {chk_full_body}"
            )
            full_codes = {i["code"] for i in chk_full_body["issues"]}
            assert "weight_outside_pack" in full_codes, (
                f"[Step 5] expected weight_outside_pack hint for external weights, got: {chk_full_body}"
            )

            chk_light = await client_a.get(
                f"/api/characters/{a_char_id}/check",
                params={"include_weights": "false"},
            )
            assert chk_light.status_code == 200, f"[Step 5] GET /check?include_weights=false failed: {chk_light.text}"
            chk_light_body = chk_light.json()
            assert chk_light_body["ok"] is True and chk_light_body["errors"] == 0, (
                f"[Step 5] expected no errors in light /check: {chk_light_body}"
            )
            light_codes = {i["code"] for i in chk_light_body["issues"]}
            assert light_codes.isdisjoint(_WEIGHT_ISSUE_CODES), (
                f"[Step 5] expected no weight-related issues with include_weights=false, got: {chk_light_body}"
            )

            # Step 6: Export light character pack
            exp_resp = await client_a.get(
                f"/api/characters/{a_char_id}/export",
                params={"include_weights": "false"},
            )
            assert exp_resp.status_code == 200, f"[Step 6] light export failed: {exp_resp.text}"
            light_zip = exp_resp.content

            with zipfile.ZipFile(io.BytesIO(light_zip), "r") as zf:
                names = set(zf.namelist())
                for member in names:
                    assert not member.lower().endswith((".ckpt", ".pth")), (
                        f"[Step 6] weight file leaked into light zip: {member}"
                    )
                exp_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                assert exp_manifest.get("weights_included") is False, (
                    f"[Step 6] expected weights_included=false in exported manifest: {exp_manifest}"
                )
                assert "gpt_weights" not in exp_manifest and "sovits_weights" not in exp_manifest, (
                    f"[Step 6] weight path keys leaked into exported manifest: {exp_manifest}"
                )
                assert len(exp_manifest["emotions"]) == 3, (
                    f"[Step 6] expected 3 emotions in exported manifest: {exp_manifest}"
                )
                for emo_key, emo_val in exp_manifest["emotions"].items():
                    assert emo_val["audio"] in names, (
                        f"[Step 6] missing ref audio for {emo_key}: {emo_val['audio']}"
                    )
                assert "portrait/layers.json" in names, f"[Step 6] missing portrait/layers.json in zip: {sorted(names)}"
                assert "portrait/layer_offsets.json" in names, (
                    f"[Step 6] missing portrait/layer_offsets.json in zip: {sorted(names)}"
                )
                exp_offsets = json.loads(zf.read("portrait/layer_offsets.json").decode("utf-8"))
                assert exp_offsets.get("offsets") == expected_offsets, (
                    f"[Step 6] exported layer_offsets mismatch: {exp_offsets}"
                )
                assert "behavior.json" in names, f"[Step 6] missing behavior.json in zip: {sorted(names)}"
                exp_beh = json.loads(zf.read("behavior.json").decode("utf-8"))
                assert any(ev.get("id") == "ev_rain" for ev in exp_beh.get("story_events", [])), (
                    f"[Step 6] exported behavior.json missing ev_rain: {exp_beh}"
                )

        # =====================================================================
        # Instance B (consumer, brand-new temp dirs, DB, and singletons)
        # =====================================================================
        b_root = tmp_path / "instance_b"
        app_b, b_chars_dir, _mock_b = await _bootstrap_instance(b_root, monkeypatch)

        async with AsyncClient(transport=ASGITransport(app=app_b), base_url=BASE_URL) as client_b:
            # Step 7: Import light pack and verify consumer experience
            imp_resp = await client_b.post(
                "/api/characters/import",
                params={"filename": f"{folder_name}.zip"},
                content=light_zip,
                headers={"Content-Type": "application/zip"},
            )
            assert imp_resp.status_code == 200, f"[Step 7] import failed: {imp_resp.text}"
            imp_body = imp_resp.json()
            assert len(imp_body["imported"]) == 1, f"[Step 7] expected 1 imported package: {imp_body}"
            imp_item = imp_body["imported"][0]
            assert imp_item["name"] == char_name, f"[Step 7] imported name mismatch: {imp_item}"
            b_char_id = int(imp_item["profile_id"])

            async with get_db() as conn:
                b_prof = await crud.get_voice_profile(conn, b_char_id)
            assert b_prof is not None, f"[Step 7] imported profile {b_char_id} missing from DB"
            assert is_text_only_profile(b_prof) is True, (
                f"[Step 7] expected is_text_only_profile(prof) to be True: {b_prof}"
            )

            aud_get_b = await client_b.get(f"/api/characters/{b_char_id}/voice-audition")
            assert aud_get_b.status_code == 200, f"[Step 7] GET voice-audition in B failed: {aud_get_b.text}"
            aud_body_b = aud_get_b.json()
            assert aud_body_b["is_builtin"] is False, f"[Step 7] expected is_builtin=false in B: {aud_body_b}"
            assert len(aud_body_b["emotions"]) == 3, f"[Step 7] expected 3 emotions in B: {aud_body_b}"
            assert all(e["playable"] is False for e in aud_body_b["emotions"]), (
                f"[Step 7] expected all 3 emotions playable=false in B: {aud_body_b['emotions']}"
            )

            get_portrait_b = await client_b.get(f"/api/characters/{b_char_id}/portrait")
            assert get_portrait_b.status_code == 200, f"[Step 7] GET portrait in B failed: {get_portrait_b.text}"
            portrait_body_b = get_portrait_b.json()
            assert portrait_body_b["enabled"] is True and portrait_body_b["version"] == 3, (
                f"[Step 7] expected enabled v3 portrait in B: {portrait_body_b}"
            )
            assert portrait_body_b["layer_offsets"] == expected_offsets, (
                f"[Step 7] portrait layer_offsets mismatch in B: {portrait_body_b}"
            )

            get_beh_b = await client_b.get(f"/api/characters/{b_char_id}/behavior")
            assert get_beh_b.status_code == 200, f"[Step 7] GET behavior in B failed: {get_beh_b.text}"
            b_beh_cfg = get_beh_b.json()["config"]
            b_prev_low = await client_b.post(
                f"/api/characters/{b_char_id}/behavior/story-preview",
                json={"config": b_beh_cfg, "level": 1, "message": "外面下雨了", "seen_event_ids": []},
            )
            assert b_prev_low.status_code == 200, f"[Step 7] story-preview (level 1) in B failed: {b_prev_low.text}"
            b_low_check = next((c for c in b_prev_low.json()["checks"] if c["id"] == "ev_rain"), None)
            assert b_prev_low.json()["triggered"] is None and b_low_check is not None and b_low_check["reason"] == "level_low", (
                f"[Step 7] expected level_low parity in B: {b_prev_low.json()}"
            )

            b_prev_hit = await client_b.post(
                f"/api/characters/{b_char_id}/behavior/story-preview",
                json={"config": b_beh_cfg, "level": 2, "message": "外面下雨了", "seen_event_ids": []},
            )
            assert b_prev_hit.status_code == 200, f"[Step 7] story-preview (level 2) in B failed: {b_prev_hit.text}"
            assert b_prev_hit.json()["triggered"] is not None and b_prev_hit.json()["triggered"]["id"] == "ev_rain", (
                f"[Step 7] expected ev_rain trigger parity in B: {b_prev_hit.json()}"
            )

            chk_b = await client_b.get(f"/api/characters/{b_char_id}/check")
            assert chk_b.status_code == 200, f"[Step 7] GET /check in B failed: {chk_b.text}"
            assert chk_b.json()["ok"] is True and chk_b.json()["errors"] == 0, (
                f"[Step 7] expected zero check errors in B: {chk_b.json()}"
            )

            # Step 8: Re-importing the same zip must return 409 without leaving partial dirs
            dirs_before = sorted(p.name for p in b_chars_dir.iterdir())
            dup_resp = await client_b.post(
                "/api/characters/import",
                params={"filename": f"{folder_name}.zip"},
                content=light_zip,
                headers={"Content-Type": "application/zip"},
            )
            assert dup_resp.status_code == 409, f"[Step 8] expected 409 on duplicate import: {dup_resp.status_code} {dup_resp.text}"
            dup_body = dup_resp.json()
            assert dup_body.get("code") == "package_exists", f"[Step 8] unexpected 409 payload: {dup_body}"
            dirs_after = sorted(p.name for p in b_chars_dir.iterdir())
            assert dirs_after == dirs_before, (
                f"[Step 8] characters dir changed after duplicate import conflict: before={dirs_before}, after={dirs_after}"
            )
    finally:
        _reset_global_singletons()
