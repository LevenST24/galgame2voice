"""Tests for layered portrait layer_offsets.json loading, caching, PUT API validation, and pack export."""

from __future__ import annotations

import io
import json
import logging
import os
import shutil
import struct
import wave
import zipfile
from pathlib import Path

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.builtin_characters import ensure_builtin_characters
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.portrait_layer_offsets import (
    load_layer_offsets,
    save_layer_offsets,
)
from galgame2voice.services.portrait_manifest import (
    clear_portrait_manifest_cache,
    load_portrait_manifest,
    load_v3_layer_ids,
)

BASE_URL = "http://127.0.0.1:8080"

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    b"\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15c4"
    b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4"
    b"\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * n_frames)


def _build_v3_manifest() -> dict:
    return {
        "version": 3,
        "defaultOutfit": "uniform",
        "defaultPose": "a",
        "canvases": {"A": {"width": 1000, "height": 1500}},
        "outfits": {"uniform": {"name": "校服", "icon": "🎒"}},
        "poses": {"a": {"name": "站姿1", "canvas": "A"}},
        "faces": {
            "01": {"label": "平常", "jp": "通常", "emotion": "gentle", "weights": {"gentle": 3}},
            "02": {"label": "微笑", "jp": "笑顔", "emotion": "happy", "weights": {"happy": 3}},
            "14": {"label": "闭眼", "jp": "目閉じ", "emotion": "gentle", "weights": {"gentle": 1}},
        },
        "looks": {
            "a/uniform": {
                "pose": "a",
                "outfit": "uniform",
                "crop": {"left": 100, "top": 100, "width": 800, "height": 1200},
                "faceRect": {"x": 200, "y": 50, "width": 300, "height": 300},
                "headAnchor": {"x": 350, "y": 60},
                "body": ["A/body"],
                "blush": ["A/blush"],
                "defaultFace": "01",
                "faces": {
                    "01": {
                        "layers": ["A/eye_open", "A/mouth_closed"],
                        "eyesClosed": False,
                        "blink": {"closed": "14"},
                        "mouth": {"closed": "01", "open": "02"},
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


def _write_v3_portrait(portrait_dir: Path) -> Path:
    layers_dir = portrait_dir / "layers" / "A"
    layers_dir.mkdir(parents=True, exist_ok=True)
    for stem in ("body", "eye_open", "eye_closed", "mouth_closed", "mouth_open", "blush"):
        (layers_dir / f"{stem}.png").write_bytes(TINY_PNG)
    layers_json = portrait_dir / "layers.json"
    layers_json.write_text(json.dumps(_build_v3_manifest(), ensure_ascii=False, indent=2), encoding="utf-8")
    return layers_json


def _write_v2_portrait(portrait_dir: Path) -> None:
    costume_dir = portrait_dir / "uniform"
    costume_dir.mkdir(parents=True, exist_ok=True)
    (costume_dir / "01.png").write_bytes(TINY_PNG)
    data = {
        "version": 2,
        "default_costume": "uniform",
        "costumes": {
            "uniform": {
                "name": "校服",
                "crop": {"left": 0, "top": 0, "width": 1, "height": 1},
                "faceRect": {"x": 0, "y": 0, "width": 1, "height": 1},
                "headAnchor": {"x": 0, "y": 0},
                "sprites": {"01": {"file": "01.png", "width": 1, "height": 1}},
            }
        },
        "faces": {"01": {"label": "平常", "primary": "gentle"}},
        "expression_sets": {"gentle": [{"id": "01", "strength": 3}]},
    }
    (portrait_dir / "expressions.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _create_pack(
    chars_dir: Path,
    folder_name: str,
    *,
    char_id: str,
    name: str,
    portrait_mode: str = "v3",
    aliases: list[str] | None = None,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav")
    manifest = {
        "id": char_id,
        "name": name,
        "aliases": aliases or [],
        "default_emotion": "gentle",
        "system_prompt": f"你是{name}。",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは。",
                "lang": "ja",
            }
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if portrait_mode == "v3":
        _write_v3_portrait(pack_dir / "portrait")
    elif portrait_mode == "v2":
        _write_v2_portrait(pack_dir / "portrait")
    return pack_dir


class TestPortraitLayerOffsetsManifest:
    def test_load_applies_offsets_without_mutating_layers_json_and_invalidates_cache(self, tmp_path: Path):
        clear_portrait_manifest_cache()
        portrait_dir = tmp_path / "portrait"
        layers_json = _write_v3_portrait(portrait_dir)
        original_layers_text = layers_json.read_text(encoding="utf-8")

        base = load_portrait_manifest(portrait_dir)
        assert base is not None
        assert base["layer_offsets"] == {}
        assert base["layers"]["A/eye_open"]["rect"]["x"] == 300
        assert base["layers"]["A/eye_open"]["rect"]["y"] == 250

        offsets_path = portrait_dir / "layer_offsets.json"
        offsets_path.write_text(
            json.dumps({"version": 1, "offsets": {"A/eye_open": {"dx": 7, "dy": -4}}}, ensure_ascii=False),
            encoding="utf-8",
        )

        # Cache must automatically invalidate without clear_portrait_manifest_cache()
        shifted = load_portrait_manifest(portrait_dir)
        assert shifted is not None
        assert shifted["layer_offsets"] == {"A/eye_open": {"dx": 7, "dy": -4}}
        assert shifted["layers"]["A/eye_open"]["rect"]["x"] == 307
        assert shifted["layers"]["A/eye_open"]["rect"]["y"] == 246
        assert shifted["layers"]["A/body"]["rect"]["x"] == 150
        assert layers_json.read_text(encoding="utf-8") == original_layers_text

        # Removing layer_offsets.json invalidates cache and restores base coords
        offsets_path.unlink()
        restored = load_portrait_manifest(portrait_dir)
        assert restored is not None
        assert restored["layer_offsets"] == {}
        assert restored["layers"]["A/eye_open"]["rect"]["x"] == 300
        assert restored["layers"]["A/eye_open"]["rect"]["y"] == 250

    @pytest.mark.parametrize(
        "raw_content",
        [
            "{not valid json",
            "[]",
            json.dumps({"version": 2, "offsets": {"A/eye_open": {"dx": 2, "dy": 1}}}),
            json.dumps({"version": 1, "offsets": ["bad"]}),
            json.dumps({"version": 1, "offsets": {"A/eye_open": {"dx": 201, "dy": 0}}}),
            json.dumps({"version": 1, "offsets": {"A/eye_open": {"dx": -201, "dy": 0}}}),
            json.dumps({"version": 1, "offsets": {"A/eye_open": {"dx": 1.5, "dy": 0}}}),
            json.dumps({"version": 1, "offsets": {"A/eye_open": {"dx": True, "dy": 0}}}),
            json.dumps({"version": 1, "offsets": {"A/eye_open": {"dx": "2", "dy": 0}}}),
            json.dumps({"version": 1, "offsets": {"A/unknown": {"dx": 5, "dy": -5}}}),
        ],
    )
    def test_invalid_layer_offsets_file_is_ignored_with_warning(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture, raw_content: str
    ):
        clear_portrait_manifest_cache()
        portrait_dir = tmp_path / "portrait"
        _write_v3_portrait(portrait_dir)
        (portrait_dir / "layer_offsets.json").write_text(raw_content, encoding="utf-8")

        with caplog.at_level(logging.WARNING, logger="galgame2voice.services.portrait_manifest"):
            loaded = load_portrait_manifest(portrait_dir)

        assert loaded is not None
        assert loaded["layer_offsets"] == {}
        assert loaded["layers"]["A/eye_open"]["rect"]["x"] == 300
        assert loaded["layers"]["A/eye_open"]["rect"]["y"] == 250
        assert any(rec.levelno == logging.WARNING for rec in caplog.records)


@pytest.fixture
async def offsets_api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    clear_portrait_manifest_cache()
    chars_dir = tmp_path / "characters"
    chars_dir.mkdir()

    layered_dir = _create_pack(
        chars_dir, "layered_char", char_id="layered_char", name="分层角色", portrait_mode="v3", aliases=["分身别名"]
    )
    whole_dir = _create_pack(
        chars_dir, "whole_char", char_id="whole_char", name="整图角色", portrait_mode="v2"
    )
    no_art_dir = _create_pack(
        chars_dir, "no_art_char", char_id="no_art_char", name="无立绘角色", portrait_mode="none"
    )

    monkeypatch.setenv("CHARACTERS_DIR_NAME", str(chars_dir))
    monkeypatch.setenv("DATA_DIR_NAME", str(tmp_path / "data"))
    monkeypatch.setenv("AUDIO_DIR_NAME", str(tmp_path / "audio"))
    monkeypatch.setenv("LOGS_DIR_NAME", str(tmp_path / "logs"))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "data" / "test.db"))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    get_settings.cache_clear()

    await init_db()
    CharacterManager.reset_instance()
    mgr = CharacterManager(characters_dir=chars_dir)
    monkeypatch.setattr("galgame2voice.services.character_manager.get_character_manager", lambda: mgr)
    monkeypatch.setattr("galgame2voice.routers.characters.get_character_manager", lambda: mgr)
    monkeypatch.setattr("galgame2voice.services.character_package_export.get_character_manager", lambda: mgr)

    async with get_db() as conn:
        await ensure_builtin_characters(conn)
        profiles = await crud.list_voice_profiles(conn)
        builtin_prof = next(p for p in profiles if p.package_id and p.package_id.startswith("builtin_"))

        layered_prof = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="分层角色",
                package_id="layered_char",
                gpt_weights_path="a.ckpt",
                sovits_weights_path="a.pth",
                ref_audio_path=str(layered_dir / "refs" / "gentle.wav"),
                prompt_text="こんにちは。",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
        whole_prof = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="整图角色",
                package_id="whole_char",
                gpt_weights_path="a.ckpt",
                sovits_weights_path="a.pth",
                ref_audio_path=str(whole_dir / "refs" / "gentle.wav"),
                prompt_text="こんにちは。",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
        no_art_prof = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="无立绘角色",
                package_id="no_art_char",
                gpt_weights_path="a.ckpt",
                sovits_weights_path="a.pth",
                ref_audio_path=str(no_art_dir / "refs" / "gentle.wav"),
                prompt_text="こんにちは。",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
        custom_prof = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="自定义音色",
                gpt_weights_path="a.ckpt",
                sovits_weights_path="a.pth",
                ref_audio_path=str(layered_dir / "refs" / "gentle.wav"),
                prompt_text="custom",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )
        lookalike_prof = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name="分身别名",
                gpt_weights_path="a.ckpt",
                sovits_weights_path="a.pth",
                ref_audio_path=str(layered_dir / "refs" / "gentle.wav"),
                prompt_text="alias",
                prompt_lang="ja",
                text_lang="ja",
            ),
        )

    app = create_app()
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=BASE_URL) as client:
        yield {
            "client": client,
            "layered_dir": layered_dir,
            "whole_dir": whole_dir,
            "layered_id": layered_prof.id,
            "whole_id": whole_prof.id,
            "no_art_id": no_art_prof.id,
            "custom_id": custom_prof.id,
            "lookalike_id": lookalike_prof.id,
            "builtin_id": builtin_prof.id,
        }

    CharacterManager.reset_instance()
    clear_portrait_manifest_cache()
    get_settings.cache_clear()


class TestPortraitLayerOffsetsApi:
    async def test_put_saves_atomically_updates_get_immediately_and_exports_file(self, offsets_api_env):
        client = offsets_api_env["client"]
        layered_id = offsets_api_env["layered_id"]
        layered_dir: Path = offsets_api_env["layered_dir"]
        layers_json = layered_dir / "portrait" / "layers.json"
        original_layers_bytes = layers_json.read_bytes()

        # Prime GET portrait cache
        before = await client.get(f"/api/characters/{layered_id}/portrait")
        assert before.status_code == 200
        before_body = before.json()
        assert before_body["writable"] is True
        assert before_body["layer_offsets"] == {}
        assert before_body["layers"]["A/eye_open"]["rect"]["x"] == 300
        assert before_body["layers"]["A/eye_open"]["rect"]["y"] == 250

        # Save offsets (including a 0,0 entry which should be stripped)
        res = await client.put(
            f"/api/characters/{layered_id}/portrait/layer-offsets",
            json={
                "version": 1,
                "offsets": {
                    "A/eye_open": {"dx": 6, "dy": -3},
                    "A/blush": {"dx": 0, "dy": 0},
                },
            },
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["layer_offsets"] == {"A/eye_open": {"dx": 6, "dy": -3}}
        assert body["writable"] is True

        offsets_file = layered_dir / "portrait" / "layer_offsets.json"
        assert offsets_file.is_file()
        assert not list((layered_dir / "portrait").glob(".layer_offsets.*.tmp"))
        assert json.loads(offsets_file.read_text(encoding="utf-8")) == {
            "version": 1,
            "offsets": {"A/eye_open": {"dx": 6, "dy": -3}},
        }
        # layers.json must remain untouched
        assert layers_json.read_bytes() == original_layers_bytes

        # Next GET immediately reflects shifted rect and layer_offsets
        after = await client.get(f"/api/characters/{layered_id}/portrait")
        assert after.status_code == 200
        after_body = after.json()
        assert after_body["layer_offsets"] == {"A/eye_open": {"dx": 6, "dy": -3}}
        assert after_body["layers"]["A/eye_open"]["rect"]["x"] == 306
        assert after_body["layers"]["A/eye_open"]["rect"]["y"] == 247

        # Character pack export includes portrait/layer_offsets.json
        export_res = await client.get(f"/api/characters/{layered_id}/export")
        assert export_res.status_code == 200
        with zipfile.ZipFile(io.BytesIO(export_res.content)) as zf:
            names = zf.namelist()
            assert "portrait/layer_offsets.json" in names, f"layer_offsets.json missing from export: {names}"
            exported_offsets = json.loads(zf.read("portrait/layer_offsets.json").decode("utf-8"))
            assert exported_offsets == {"version": 1, "offsets": {"A/eye_open": {"dx": 6, "dy": -3}}}

        # Resetting all offsets clears the file and restores base coordinates
        reset_res = await client.put(
            f"/api/characters/{layered_id}/portrait/layer-offsets",
            json={"version": 1, "offsets": {}},
        )
        assert reset_res.status_code == 200
        assert reset_res.json()["layer_offsets"] == {}
        assert not offsets_file.exists()

        restored = await client.get(f"/api/characters/{layered_id}/portrait")
        assert restored.status_code == 200
        assert restored.json()["layer_offsets"] == {}
        assert restored.json()["layers"]["A/eye_open"]["rect"]["x"] == 300

    async def test_put_rejects_invalid_offsets_with_422_chinese(self, offsets_api_env):
        client = offsets_api_env["client"]
        layered_id = offsets_api_env["layered_id"]

        invalid_cases = [
            {"version": 1, "offsets": {"A/does_not_exist": {"dx": 1, "dy": 0}}},
            {"version": 1, "offsets": {"A/eye_open": {"dx": 201, "dy": 0}}},
            {"version": 1, "offsets": {"A/eye_open": {"dx": 0, "dy": -201}}},
            {"version": 1, "offsets": {"A/eye_open": {"dx": 1.5, "dy": 0}}},
            {"version": 1, "offsets": {"A/eye_open": {"dx": True, "dy": 0}}},
            {"version": 1, "offsets": {"A/eye_open": {"dx": "2", "dy": 0}}},
            {"version": 1, "offsets": {"A/eye_open": {"dx": 1}}},
            {"version": 2, "offsets": {"A/eye_open": {"dx": 1, "dy": 0}}},
            {"version": 1, "offsets": "bad"},
        ]
        for payload in invalid_cases:
            res = await client.put(f"/api/characters/{layered_id}/portrait/layer-offsets", json=payload)
            assert res.status_code == 422, f"Expected 422 for {payload}, got {res.status_code}: {res.text}"
            detail = res.json().get("detail", "")
            assert isinstance(detail, str) and any("\u4e00" <= ch <= "\u9fff" for ch in detail), detail

        # Oversized body (> 512 KiB) -> 422 with Chinese detail
        huge_payload = {"version": 1, "offsets": {f"A/k{i}": {"dx": 1, "dy": 1} for i in range(20000)}}
        res_big = await client.put(f"/api/characters/{layered_id}/portrait/layer-offsets", json=huge_payload)
        assert res_big.status_code == 422
        assert "512 KiB" in res_big.json()["detail"]

    async def test_put_rejects_unwritable_builtin_non_layered_and_unknown_character(self, offsets_api_env):
        client = offsets_api_env["client"]
        valid = {"version": 1, "offsets": {"A/eye_open": {"dx": 1, "dy": 0}}}

        # Unknown character -> 404
        assert (await client.put("/api/characters/0/portrait/layer-offsets", json=valid)).status_code == 404
        assert (await client.put("/api/characters/99999/portrait/layer-offsets", json=valid)).status_code == 404

        # Non-pack custom voice -> 400 (matches PUT /{id}/behavior)
        res_custom = await client.put(f"/api/characters/{offsets_api_env['custom_id']}/portrait/layer-offsets", json=valid)
        assert res_custom.status_code == 400
        assert "本地角色包" in res_custom.json()["detail"]

        # Lookalike voice -> 400 and does not touch layered_dir
        res_lookalike = await client.put(
            f"/api/characters/{offsets_api_env['lookalike_id']}/portrait/layer-offsets", json=valid
        )
        assert res_lookalike.status_code == 400
        assert not (offsets_api_env["layered_dir"] / "portrait" / "layer_offsets.json").exists()

        # Builtin character -> 404 or 422 with Chinese detail
        res_builtin = await client.put(
            f"/api/characters/{offsets_api_env['builtin_id']}/portrait/layer-offsets", json=valid
        )
        assert res_builtin.status_code in (404, 422)
        assert any("\u4e00" <= ch <= "\u9fff" for ch in res_builtin.json()["detail"])

        # Whole-image (v2) portrait -> 404 or 422 with Chinese detail
        res_whole = await client.put(f"/api/characters/{offsets_api_env['whole_id']}/portrait/layer-offsets", json=valid)
        assert res_whole.status_code in (404, 422)
        assert any("\u4e00" <= ch <= "\u9fff" for ch in res_whole.json()["detail"])

        # Character without portrait -> 404 or 422 with Chinese detail
        res_no_art = await client.put(
            f"/api/characters/{offsets_api_env['no_art_id']}/portrait/layer-offsets", json=valid
        )
        assert res_no_art.status_code in (404, 422)
        assert any("\u4e00" <= ch <= "\u9fff" for ch in res_no_art.json()["detail"])

    async def test_put_rejects_symlink_and_enforces_auth_when_enabled(
        self, offsets_api_env, monkeypatch: pytest.MonkeyPatch
    ):
        client = offsets_api_env["client"]
        layered_id = offsets_api_env["layered_id"]
        layered_dir: Path = offsets_api_env["layered_dir"]
        portrait_dir = layered_dir / "portrait"
        valid = {"version": 1, "offsets": {"A/eye_open": {"dx": 2, "dy": 0}}}

        # Symlink target rejected with 422
        sym_file = portrait_dir / "layer_offsets.json"
        sym_file.write_text("{}", encoding="utf-8")
        orig_is_symlink = Path.is_symlink
        with monkeypatch.context() as mp:
            mp.setattr(
                Path,
                "is_symlink",
                lambda self: True
                if (self.name.lower() == "layer_offsets.json" and self.parent == portrait_dir.resolve())
                else orig_is_symlink(self),
            )
            res_sym = await client.put(f"/api/characters/{layered_id}/portrait/layer-offsets", json=valid)
            assert res_sym.status_code == 422
            assert "符号链接" in res_sym.json()["detail"]
        sym_file.unlink()

        # Auth enabled -> unauthorized PUT returns 401
        monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
        monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "test-secret-token-123456")
        get_settings.cache_clear()
        auth_app = create_app()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=auth_app), base_url=BASE_URL) as auth_client:
            unauth = await auth_client.put(f"/api/characters/{layered_id}/portrait/layer-offsets", json=valid)
            assert unauth.status_code == 401
            authed = await auth_client.put(
                f"/api/characters/{layered_id}/portrait/layer-offsets",
                json=valid,
                headers={"Authorization": "Bearer test-secret-token-123456"},
            )
            assert authed.status_code == 200
            assert authed.json()["layer_offsets"] == {"A/eye_open": {"dx": 2, "dy": 0}}

    async def test_put_and_read_reject_symlinked_portrait_directory(
        self, offsets_api_env, tmp_path: Path
    ):
        client = offsets_api_env["client"]
        layered_id = offsets_api_env["layered_id"]
        layered_dir: Path = offsets_api_env["layered_dir"]
        portrait_dir = layered_dir / "portrait"

        outside_parent = tmp_path / "outside_parent"
        outside_dir = outside_parent / "portrait"
        _write_v3_portrait(outside_dir)
        initial_offsets = {"version": 1, "offsets": {"A/eye_open": {"dx": 9, "dy": 9}}}
        outside_offsets = outside_dir / "layer_offsets.json"
        outside_offsets.write_text(json.dumps(initial_offsets), encoding="utf-8")
        initial_bytes = outside_offsets.read_bytes()

        shutil.rmtree(portrait_dir)
        try:
            os.symlink(outside_dir, portrait_dir, target_is_directory=True)
        except (OSError, NotImplementedError):
            pytest.skip("当前环境无创建目录符号链接权限")

        clear_portrait_manifest_cache()

        # PUT non-empty offsets must be rejected with 422 and leave outside file untouched
        res_write = await client.put(
            f"/api/characters/{layered_id}/portrait/layer-offsets",
            json={"version": 1, "offsets": {"A/eye_open": {"dx": 3, "dy": -2}}},
        )
        assert res_write.status_code == 422, res_write.text
        detail = res_write.json().get("detail", "")
        assert "符号链接" in detail or "边界" in detail, detail
        assert outside_offsets.read_bytes() == initial_bytes

        # PUT empty offsets must be rejected with 422 and NOT delete outside file
        res_clear = await client.put(
            f"/api/characters/{layered_id}/portrait/layer-offsets",
            json={"version": 1, "offsets": {}},
        )
        assert res_clear.status_code == 422, res_clear.text
        assert outside_offsets.exists()
        assert outside_offsets.read_bytes() == initial_bytes

        # PUT when outside file is absent must NOT create it
        outside_offsets.unlink()
        res_create = await client.put(
            f"/api/characters/{layered_id}/portrait/layer-offsets",
            json={"version": 1, "offsets": {"A/eye_open": {"dx": 3, "dy": -2}}},
        )
        assert res_create.status_code == 422, res_create.text
        assert not outside_offsets.exists()

        # Reading must refuse outside files
        outside_offsets.write_bytes(initial_bytes)
        clear_portrait_manifest_cache()
        assert load_layer_offsets(portrait_dir, {"A/eye_open"}, package_root=layered_dir) == {}
        assert load_layer_offsets(portrait_dir, {"A/eye_open"}) == {}
        assert load_portrait_manifest(portrait_dir, package_root=layered_dir) is None
        get_res = await client.get(f"/api/characters/{layered_id}/portrait")
        assert get_res.status_code == 200
        assert get_res.json()["enabled"] is False

        # Intermediate symlink component must also be rejected
        nested_link = layered_dir / "nested"
        os.symlink(outside_parent, nested_link, target_is_directory=True)
        nested_portrait = nested_link / "portrait"
        with pytest.raises(ValueError, match="符号链接|边界"):
            save_layer_offsets(
                nested_portrait,
                {"A/eye_open": {"dx": 1, "dy": 1}},
                package_root=layered_dir,
            )
        with pytest.raises(ValueError, match="符号链接|边界"):
            load_v3_layer_ids(nested_portrait, package_root=layered_dir)
        assert load_layer_offsets(nested_portrait, {"A/eye_open"}, package_root=layered_dir) == {}
        assert outside_offsets.read_bytes() == initial_bytes

    async def test_put_and_helpers_reject_escaped_or_symlinked_portrait_root_without_os_symlink(
        self, offsets_api_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        client = offsets_api_env["client"]
        layered_id = offsets_api_env["layered_id"]
        layered_dir: Path = offsets_api_env["layered_dir"]
        portrait_dir = layered_dir / "portrait"

        outside_portrait = tmp_path / "outside_portrait"
        _write_v3_portrait(outside_portrait)
        initial_offsets = {"version": 1, "offsets": {"A/eye_open": {"dx": 7, "dy": -5}}}
        outside_offsets = outside_portrait / "layer_offsets.json"
        outside_offsets.write_text(json.dumps(initial_offsets), encoding="utf-8")
        initial_bytes = outside_offsets.read_bytes()

        # Out-of-bounds portrait_root relative to package_root must be rejected
        with pytest.raises(ValueError, match="边界"):
            save_layer_offsets(
                outside_portrait,
                {"A/eye_open": {"dx": 1, "dy": 2}},
                package_root=layered_dir,
            )
        assert outside_offsets.read_bytes() == initial_bytes

        with pytest.raises(ValueError, match="边界"):
            save_layer_offsets(outside_portrait, {}, package_root=layered_dir)
        assert outside_offsets.exists()
        assert outside_offsets.read_bytes() == initial_bytes

        with pytest.raises(ValueError, match="边界"):
            load_v3_layer_ids(outside_portrait, package_root=layered_dir)

        assert load_layer_offsets(outside_portrait, {"A/eye_open"}, package_root=layered_dir) == {}
        assert load_portrait_manifest(outside_portrait, package_root=layered_dir) is None

        # Simulated symlinked portrait directory (runs on Windows without symlink privilege)
        local_offsets = portrait_dir / "layer_offsets.json"
        local_offsets.write_bytes(initial_bytes)
        clear_portrait_manifest_cache()
        orig_is_symlink = Path.is_symlink
        target_paths = {portrait_dir, portrait_dir.resolve()}
        with monkeypatch.context() as mp:
            mp.setattr(
                Path,
                "is_symlink",
                lambda self: True if self in target_paths else orig_is_symlink(self),
            )
            res_put = await client.put(
                f"/api/characters/{layered_id}/portrait/layer-offsets",
                json={"version": 1, "offsets": {"A/eye_open": {"dx": 4, "dy": 4}}},
            )
            assert res_put.status_code == 422, res_put.text
            assert "符号链接" in res_put.json().get("detail", "")
            assert local_offsets.read_bytes() == initial_bytes

            clear_portrait_manifest_cache()
            res_get = await client.get(f"/api/characters/{layered_id}/portrait")
            assert res_get.status_code == 200
            assert res_get.json()["enabled"] is False
        local_offsets.unlink()
