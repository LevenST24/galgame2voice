"""Tests for pre-export character package check (GET /api/characters/{character_id}/check & /export gate)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import character_package_export as cpe
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.character_package_check import check_character_package_sync
from galgame2voice.services.portrait_manifest import clear_portrait_manifest_cache
from tests.helpers.audio import write_test_wav

BASE_URL = "http://127.0.0.1:8080"
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _make_clean_pack(
    chars_dir: Path,
    folder_name: str = "clean_char",
    *,
    char_id: str = "clean_char",
    name: str = "晴空",
    manifest_overrides: dict | None = None,
    manifest_removals: tuple[str, ...] = (),
    create_weights: bool = True,
    audio_duration: float = 4.0,
    with_portrait: bool = True,
    with_behavior: bool = True,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=audio_duration, sample_rate=8000)

    if create_weights:
        (pack_dir / "gpt.ckpt").write_bytes(b"G" * 256)
        (pack_dir / "sovits.pth").write_bytes(b"S" * 256)

    if with_portrait:
        portrait_dir = pack_dir / "portrait"
        (portrait_dir / "default").mkdir(parents=True, exist_ok=True)
        (portrait_dir / "default" / "gentle.png").write_bytes(_TINY_PNG)
        (portrait_dir / "manifest.json").write_text(
            json.dumps({
                "default_costume": "default",
                "costumes": [{"id": "default", "name": "默认服装"}],
                "sprites": {"default": {"gentle": {"file": "default/gentle.png"}}},
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    manifest: dict = {
        "manifest_version": "2.0", "id": char_id, "name": name, "version": "1.0.0",
        "description": "测试用合成角色包", "system_prompt": f"你是{name}。",
        "default_emotion": "gentle", "gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "こんにちは、今日はいい天気ですね。", "lang": "ja"}},
    }
    if with_portrait:
        manifest["portrait"] = {"default_costume": "default"}
    if manifest_overrides:
        manifest.update(manifest_overrides)
    for key in manifest_removals:
        manifest.pop(key, None)
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    if with_behavior:
        (pack_dir / "behavior.json").write_text(
            json.dumps({
                "version": "1.0", "inherit_default_compliments": True,
                "base_turn_points": 1, "max_turn_points": 10, "min_turn_points": -10,
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return pack_dir


def _make_v3_layers(layer_names: list[str], *, default_outfit: str = "uniform", default_face: str = "gentle") -> dict:
    layers = {
        lid: {
            "canvas": "main",
            "file": f"layers/main/{lid}.png",
            "rect": {"x": 0, "y": 0, "width": 100, "height": 100},
            "z": idx,
            "opacity": 1.0,
        }
        for idx, lid in enumerate(layer_names)
    }
    body_id = layer_names[0]
    face_layers = layer_names[1:] or [body_id]
    return {
        "version": 3,
        "defaultOutfit": default_outfit,
        "defaultPose": "stand",
        "canvases": {"main": {"width": 100, "height": 100}},
        "outfits": {"uniform": {"name": "校服"}},
        "poses": {"stand": {"name": "站姿", "canvas": "main"}},
        "faces": {"gentle": {"label": "温柔", "emotion": "gentle"}},
        "looks": {
            "stand/uniform": {
                "pose": "stand",
                "outfit": "uniform",
                "crop": {"left": 0, "top": 0, "width": 100, "height": 100},
                "faceRect": {"x": 10, "y": 10, "width": 40, "height": 40},
                "headAnchor": {"x": 50, "y": 20},
                "body": [body_id],
                "defaultFace": default_face,
                "faces": {
                    "gentle": {"layers": face_layers, "eyesClosed": False},
                },
            }
        },
        "layers": layers,
    }


def _dummy_profile(name: str = "晴空", char_id: int = 1, package_id: str | None = "clean_char") -> SimpleNamespace:
    return SimpleNamespace(
        id=char_id,
        name=name,
        description="测试描述",
        system_prompt=f"你是{name}。",
        gpt_weights_path="",
        sovits_weights_path="",
        ref_audio_path="",
        prompt_text="",
        package_id=package_id,
    )


async def _bootstrap_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, auth_enabled: bool = False):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "data" / "galgame2voice.db"))
    if auth_enabled:
        monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
        monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "test-secret-token")
    else:
        monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_cache()
    clear_portrait_manifest_cache()
    app = create_app()
    await init_db()
    return app


async def _register_profile_for_pack(client: AsyncClient, name: str, package_id: str) -> int:
    rescan = await client.post("/api/characters/rescan")
    assert rescan.status_code == 200, rescan.text
    listing = await client.get("/api/characters")
    for item in listing.json()["characters"]:
        if item["name"] == name:
            return int(item["id"])
    async with get_db() as conn:
        prof = await crud.create_voice_profile(
            conn,
            VoiceProfileCreate(
                name=name,
                description="测试角色",
                gpt_weights_path="",
                sovits_weights_path="",
                ref_audio_path="",
                prompt_text="",
                system_prompt=f"你是{name}。",
            ),
        )
        await conn.execute("UPDATE voice_profiles SET package_id = ? WHERE id = ?", (package_id, prof.id))
        await conn.commit()
        return int(prof.id)


def _issue_codes(report: dict, severity: str | None = None) -> list[str]:
    return [
        item["code"]
        for item in report["issues"]
        if severity is None or item["severity"] == severity
    ]


# ---------------------------------------------------------------------------
# Unit tests for every check rule
# ---------------------------------------------------------------------------


def test_clean_pack_passes_with_zero_issues(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir)
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir, include_assets=True)
    data = report.to_dict()
    assert data == {
        "character_id": 1,
        "ok": True,
        "errors": 0,
        "warnings": 0,
        "issues": [],
        "weights_bytes": 512,
    }


def test_error_manifest_missing(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir)
    (pack_dir / "manifest.json").unlink()
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is False
    assert "manifest_missing" in _issue_codes(report, "error")


def test_error_manifest_invalid_json(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir)
    (pack_dir / "manifest.json").write_text("{ broken json", encoding="utf-8")
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is False
    assert "manifest_invalid_json" in _issue_codes(report, "error")


def test_error_manifest_invalid_schema(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(
        chars_dir,
        manifest_overrides={"emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "ok", "lang": "xx_invalid"}}},
    )
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is False
    assert "manifest_invalid_schema" in _issue_codes(report, "error")


def test_error_unsupported_manifest_version(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir, manifest_overrides={"manifest_version": "3.0"})
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is False
    assert "unsupported_manifest_version" in _issue_codes(report, "error")


def test_error_missing_weight_files(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir, create_weights=False)
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir, include_assets=True).to_dict()
    assert report["ok"] is False
    weight_issues = [i for i in report["issues"] if i["code"] == "weight_missing" and i["severity"] == "error"]
    assert {i["path"] for i in weight_issues} == {"gpt.ckpt", "sovits.pth"}

    # include_assets=False skips resource file existence checks
    meta_report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir, include_assets=False).to_dict()
    assert "weight_missing" not in _issue_codes(meta_report)
    assert meta_report["ok"] is True


def test_error_emotion_audio_missing_unreadable_and_bad_duration(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"

    # 1. Missing audio
    p1 = _make_clean_pack(chars_dir, "emo_missing")
    (p1 / "refs" / "gentle.wav").unlink()
    r1 = check_character_package_sync(1, _dummy_profile(), p1, chars_dir, include_assets=True).to_dict()
    assert r1["ok"] is False
    assert "emotion_audio_missing" in _issue_codes(r1, "error")
    assert check_character_package_sync(1, _dummy_profile(), p1, chars_dir, include_assets=False).ok is True

    # 2. Unreadable audio (corrupt bytes)
    p2 = _make_clean_pack(chars_dir, "emo_corrupt")
    (p2 / "refs" / "gentle.wav").write_bytes(b"NOT_A_VALID_WAV_HEADER")
    r2 = check_character_package_sync(1, _dummy_profile(), p2, chars_dir, include_assets=True).to_dict()
    assert r2["ok"] is False
    assert "emotion_audio_unreadable" in _issue_codes(r2, "error")

    # 3. Too short (< 3s)
    p3 = _make_clean_pack(chars_dir, "emo_short", audio_duration=1.5)
    r3 = check_character_package_sync(1, _dummy_profile(), p3, chars_dir, include_assets=True).to_dict()
    assert r3["ok"] is False
    assert "emotion_audio_duration" in _issue_codes(r3, "error")

    # 4. Too long (> 10s)
    p4 = _make_clean_pack(chars_dir, "emo_long", audio_duration=12.0)
    r4 = check_character_package_sync(1, _dummy_profile(), p4, chars_dir, include_assets=True).to_dict()
    assert r4["ok"] is False
    assert "emotion_audio_duration" in _issue_codes(r4, "error")


def test_error_emotion_text_empty(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(
        chars_dir,
        manifest_overrides={
            "emotions": {
                "gentle": {"audio": "refs/gentle.wav", "text": "   ", "lang": "ja"},
            }
        },
    )
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is False
    assert "emotion_text_empty" in _issue_codes(report, "error")


def test_error_symlink_and_path_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir, "sym_pack")

    # 1. Symlink inside pack (context-manager wrapper so both direct iter and `with os.scandir(...)` work)
    orig_scandir = os.scandir

    class _ScandirCtx:
        def __init__(self, items):
            self._items = items

        def __enter__(self):
            return self._items

        def __exit__(self, *_args):
            return False

        def __iter__(self):
            return iter(self._items)

    def fake_scandir(path):
        with orig_scandir(path) as raw_entries:
            entries = list(raw_entries)
        if Path(path).resolve() == (pack_dir / "refs").resolve():
            entries.append(
                SimpleNamespace(
                    name="evil.txt",
                    path=str(pack_dir / "refs" / "evil.txt"),
                    is_symlink=lambda: True,
                    is_dir=lambda follow_symlinks=False: False,
                    is_file=lambda follow_symlinks=False: False,
                )
            )
        return _ScandirCtx(entries)

    monkeypatch.setattr(cpe.os, "scandir", fake_scandir)
    r_sym = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir, include_assets=True).to_dict()
    assert r_sym["ok"] is False
    assert "pack_symlink" in _issue_codes(r_sym, "error")
    monkeypatch.undo()

    # 2. Pack directory outside characters_dir
    escaped_dir = tmp_path / "outside_pack"
    _make_clean_pack(tmp_path, "outside_pack")
    r_esc = check_character_package_sync(1, _dummy_profile(), escaped_dir, chars_dir).to_dict()
    assert r_esc["ok"] is False
    assert "pack_path_escape" in _issue_codes(r_esc, "error")


def test_error_export_too_large_and_too_many_files(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir, "cap_pack")

    r_bytes = check_character_package_sync(
        1, _dummy_profile(), pack_dir, chars_dir, include_assets=True, max_bytes=128
    ).to_dict()
    assert r_bytes["ok"] is False
    assert "export_too_large" in _issue_codes(r_bytes, "error")

    r_files = check_character_package_sync(
        1, _dummy_profile(), pack_dir, chars_dir, include_assets=True, max_files=2
    ).to_dict()
    assert r_files["ok"] is False
    assert "export_too_many_files" in _issue_codes(r_files, "error")


def test_missing_manifest_version_is_silent_and_version_format_warns(tmp_path: Path) -> None:
    # The export writes manifest_version 2.0 itself, so a missing one needs no notice.
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(
        chars_dir,
        manifest_removals=("manifest_version",),
        manifest_overrides={"version": "1.0"},
    )
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is True
    assert report["errors"] == 0
    assert set(_issue_codes(report, "warning")) == {"version_format"}


def test_weights_outside_the_pack_only_warn(tmp_path: Path) -> None:
    # Weights kept in the GPT-SoVITS folder: the export drops those paths and the pack still imports.
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(
        chars_dir,
        create_weights=False,
        manifest_overrides={"gpt_weights": "C:/GPT-SoVITS/GPT_weights/x.ckpt", "sovits_weights": "../shared/x.pth"},
    )
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is True, report
    outside = [i for i in report["issues"] if i["code"] == "weight_outside_pack"]
    assert [i["severity"] for i in outside] == ["warning", "warning"]
    assert all("对方需要自己配置" in i["message"] for i in outside)


def test_encoded_traversal_weight_path_is_still_an_error(tmp_path: Path) -> None:
    # The export keeps this value as written (it has no literal ".." part), so it must not pass as "outside".
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir, manifest_overrides={"gpt_weights": "%2e%2e/%2e%2e/gpt.ckpt"})
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is False
    assert "pack_path_escape" in _issue_codes(report, "error")


def test_warning_default_emotion_not_in_emotions(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir, manifest_overrides={"default_emotion": "angry"})
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is True
    assert "default_emotion_missing" in _issue_codes(report, "warning")


def test_warning_behavior_invalid_mentions_omitted_on_export(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(chars_dir)
    (pack_dir / "behavior.json").write_text("{ not valid json", encoding="utf-8")
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is True
    beh_issues = [i for i in report["issues"] if i["code"] == "behavior_invalid"]
    assert len(beh_issues) == 1
    assert beh_issues[0]["severity"] == "warning"
    assert beh_issues[0]["path"] == "behavior.json"
    assert "导出时会被略去" in beh_issues[0]["message"]


def test_warning_portrait_invalid_missing_layers_and_bad_defaults(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"

    # 1. Invalid portrait manifest
    p1 = _make_clean_pack(chars_dir, "p_invalid", with_portrait=False)
    (p1 / "portrait").mkdir(parents=True, exist_ok=True)
    (p1 / "portrait" / "layers.json").write_text("{ broken", encoding="utf-8")
    r1 = check_character_package_sync(1, _dummy_profile(), p1, chars_dir).to_dict()
    assert r1["ok"] is True
    assert "portrait_manifest_invalid" in _issue_codes(r1, "warning")

    # 2. V3 portrait with many missing layer files -> merged into one warning with count
    p2 = _make_clean_pack(chars_dir, "p_missing_layers", with_portrait=False)
    p2_dir = p2 / "portrait"
    (p2_dir / "layers" / "main").mkdir(parents=True, exist_ok=True)
    layer_names = ["body", "f1", "f2", "f3", "f4", "f5"]
    (p2_dir / "layers" / "main" / "body.png").write_bytes(_TINY_PNG)
    (p2_dir / "layers.json").write_text(json.dumps(_make_v3_layers(layer_names)), encoding="utf-8")
    r2 = check_character_package_sync(1, _dummy_profile(), p2, chars_dir, include_assets=True).to_dict()
    assert r2["ok"] is True
    missing_issues = [i for i in r2["issues"] if i["code"] == "portrait_assets_missing"]
    assert len(missing_issues) == 1
    assert "5" in missing_issues[0]["message"]

    # include_assets=False skips missing portrait file warnings
    r2_meta = check_character_package_sync(1, _dummy_profile(), p2, chars_dir, include_assets=False).to_dict()
    assert "portrait_assets_missing" not in _issue_codes(r2_meta)

    # 3. Legacy portrait with missing default costume & default face
    p3 = _make_clean_pack(chars_dir, "p_bad_default", with_portrait=True)
    (p3 / "portrait" / "manifest.json").write_text(
        json.dumps(
            {
                "default_costume": "summer",
                "default_face": "angry",
                "costumes": [{"id": "default", "name": "默认服装"}],
                "sprites": {"default": {"gentle": {"file": "default/gentle.png"}}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    r3 = check_character_package_sync(1, _dummy_profile(), p3, chars_dir).to_dict()
    assert r3["ok"] is True
    default_issues = [i for i in r3["issues"] if i["code"] == "portrait_default_missing"]
    assert len(default_issues) >= 2


def test_warning_text_only_without_weights(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_clean_pack(
        chars_dir,
        create_weights=False,
        manifest_removals=("gpt_weights", "sovits_weights"),
    )
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is True
    text_only_issues = [i for i in report["issues"] if i["code"] == "text_only_no_weights"]
    assert len(text_only_issues) == 1
    assert text_only_issues[0]["severity"] == "warning"
    assert "导出后只能文字聊天" in text_only_issues[0]["message"]


# ---------------------------------------------------------------------------
# HTTP API tests: /check & /export gate
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_check_endpoint_404_and_auth_and_payload_shape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch, auth_enabled=True)
    _make_clean_pack(tmp_path / "characters", "auth_char", char_id="auth_char", name="鉴权角色")

    headers = {"Authorization": "Bearer test-secret-token"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        # Unauthenticated request rejected (same auth as /export)
        r_unauth = await client.get("/api/characters/1/check")
        assert r_unauth.status_code == 401

        # Missing character -> 404
        r_missing = await client.get("/api/characters/99999/check", headers=headers)
        assert r_missing.status_code == 404
        r_zero = await client.get("/api/characters/0/check", headers=headers)
        assert r_zero.status_code == 404

        # Valid character -> 200 with full contract shape
        await client.post("/api/characters/rescan", headers=headers)
        chars = (await client.get("/api/characters", headers=headers)).json()["characters"]
        cid = next(int(c["id"]) for c in chars if c["name"] == "鉴权角色")
        r_ok = await client.get(f"/api/characters/{cid}/check", headers=headers)
        assert r_ok.status_code == 200, r_ok.text
        payload = r_ok.json()
        assert set(payload.keys()) == {"character_id", "ok", "errors", "warnings", "issues", "weights_bytes"}
        assert payload["character_id"] == cid
        assert payload["ok"] is True
        assert payload["errors"] == 0
        assert payload["warnings"] == 0
        assert payload["issues"] == []


@pytest.mark.asyncio
async def test_export_blocks_errors_with_422_and_allows_warnings_with_200(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    chars_dir = tmp_path / "characters"

    # 1. Pack with severe error (missing gpt_weights file + bad audio duration)
    err_pack = _make_clean_pack(
        chars_dir,
        "broken_pack",
        char_id="broken_pack",
        name="残缺角色",
        create_weights=False,
        audio_duration=4.0,
    )
    # 2. Pack with warnings only (no weights -> text-only, invalid behavior.json)
    warn_pack = _make_clean_pack(
        chars_dir,
        "warn_pack",
        char_id="warn_pack",
        name="提示角色",
        create_weights=False,
        manifest_removals=("gpt_weights", "sovits_weights", "manifest_version"),
    )
    (warn_pack / "behavior.json").write_text("{ invalid", encoding="utf-8")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        err_id = await _register_profile_for_pack(client, "残缺角色", "broken_pack")
        warn_id = await _register_profile_for_pack(client, "提示角色", "warn_pack")

        # Also corrupt reference audio duration on disk after registration
        write_test_wav(err_pack / "refs" / "gentle.wav", duration_sec=1.2, sample_rate=8000)

        # /check reports errors
        chk_err = await client.get(f"/api/characters/{err_id}/check")
        assert chk_err.status_code == 200
        chk_err_data = chk_err.json()
        assert chk_err_data["ok"] is False
        assert chk_err_data["errors"] >= 2
        for item in chk_err_data["issues"]:
            assert set(item.keys()) == {"severity", "code", "message", "path"}
            assert item["severity"] in ("error", "warning")

        # /export refuses with 422, does NOT return zip, includes Chinese summary + issues in detail
        exp_err = await client.get(f"/api/characters/{err_id}/export")
        assert exp_err.status_code == 422, exp_err.text
        assert exp_err.headers.get("content-type", "").startswith("application/json")
        detail = exp_err.json()["detail"]
        assert isinstance(detail, dict)
        assert isinstance(detail["message"], str) and any("\u4e00" <= ch <= "\u9fff" for ch in detail["message"])
        assert isinstance(detail["issues"], list) and len(detail["issues"]) >= 2

        # /check on warning-only pack -> ok=True, errors=0, warnings>=2
        chk_warn = await client.get(f"/api/characters/{warn_id}/check")
        assert chk_warn.status_code == 200
        chk_warn_data = chk_warn.json()
        assert chk_warn_data["ok"] is True
        assert chk_warn_data["errors"] == 0
        assert chk_warn_data["warnings"] >= 2

        # /export on warning-only pack -> 200 with valid ZIP (and invalid behavior.json omitted)
        exp_warn = await client.get(f"/api/characters/{warn_id}/export")
        assert exp_warn.status_code == 200, exp_warn.text
        assert exp_warn.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(exp_warn.content), "r") as zf:
            assert "manifest.json" in zf.namelist()
            assert "behavior.json" not in zf.namelist()


# ---------------------------------------------------------------------------
# Voice-profile-configured weights fallback tests
# ---------------------------------------------------------------------------


def _profile_with_weights(
    name: str = "晴空",
    char_id: int = 1,
    package_id: str | None = "clean_char",
    gpt: str = "",
    sovits: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        id=char_id,
        name=name,
        description="测试描述",
        system_prompt=f"你是{name}。",
        gpt_weights_path=gpt,
        sovits_weights_path=sovits,
        ref_audio_path="",
        prompt_text="",
        package_id=package_id,
    )


def _create_link_or_junction(link_path: Path, target_dir: Path) -> bool:
    import subprocess

    try:
        os.symlink(target_dir, link_path, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        proc = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link_path), str(target_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0 and link_path.exists()
    return False


def test_profile_weights_inside_pack_relative_and_absolute_and_empty_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from galgame2voice.utils.path_guard import to_project_relative_path

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    try:
        chars_dir = tmp_path / "characters"
        # 1. Manifest omits weights; profile uses project-relative path and absolute path.
        p_omit = _make_clean_pack(
            chars_dir,
            "prof_in_omit",
            create_weights=True,
            manifest_removals=("gpt_weights", "sovits_weights"),
        )
        gpt_rel = to_project_relative_path(p_omit / "gpt.ckpt")
        assert not Path(gpt_rel).is_absolute()
        prof_omit = _profile_with_weights(gpt=gpt_rel, sovits=str((p_omit / "sovits.pth").resolve()))
        r_omit = check_character_package_sync(1, prof_omit, p_omit, chars_dir, include_assets=True).to_dict()
        assert r_omit == {"character_id": 1, "ok": True, "errors": 0, "warnings": 0, "issues": [], "weights_bytes": 512}

        # 2. Manifest has empty string and null.
        p_blank = _make_clean_pack(
            chars_dir,
            "prof_in_blank",
            create_weights=True,
            manifest_overrides={"gpt_weights": "   ", "sovits_weights": None},
        )
        prof_blank = _profile_with_weights(
            gpt=to_project_relative_path(p_blank / "gpt.ckpt"),
            sovits=to_project_relative_path(p_blank / "sovits.pth"),
        )
        r_blank = check_character_package_sync(1, prof_blank, p_blank, chars_dir, include_assets=True).to_dict()
        assert r_blank == {"character_id": 1, "ok": True, "errors": 0, "warnings": 0, "issues": [], "weights_bytes": 512}

        # 3. Empty (0-byte) weight file inside pack configured via profile -> error weight_empty.
        p_empty = _make_clean_pack(
            chars_dir,
            "prof_in_empty",
            create_weights=False,
            manifest_removals=("gpt_weights", "sovits_weights"),
        )
        (p_empty / "gpt.ckpt").write_bytes(b"")
        (p_empty / "sovits.pth").write_bytes(b"S" * 128)
        prof_empty = _profile_with_weights(
            gpt=to_project_relative_path(p_empty / "gpt.ckpt"),
            sovits=to_project_relative_path(p_empty / "sovits.pth"),
        )
        r_empty = check_character_package_sync(1, prof_empty, p_empty, chars_dir, include_assets=True).to_dict()
        assert r_empty["ok"] is False
        empty_issues = [i for i in r_empty["issues"] if i["code"] == "weight_empty"]
        assert len(empty_issues) == 1
        assert empty_issues[0]["severity"] == "error"
        assert empty_issues[0]["path"] == "gpt.ckpt"

        # include_weights=False skips it.
        r_light = check_character_package_sync(
            1, prof_empty, p_empty, chars_dir, include_assets=True, include_weights=False
        ).to_dict()
        assert r_light["ok"] is True
        assert "weight_empty" not in _issue_codes(r_light)
    finally:
        get_settings.cache_clear()


def test_profile_weights_outside_pack_and_symlink_junction_escape(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path / "app"))
    get_settings.cache_clear()
    try:
        chars_dir = tmp_path / "app" / "characters"
        secret_dir = tmp_path / "secret_host_weights"
        secret_dir.mkdir(parents=True, exist_ok=True)
        ext_gpt = secret_dir / "amane.ckpt"
        ext_sovits = secret_dir / "amane.pth"
        ext_gpt.write_bytes(b"G" * 128)
        ext_sovits.write_bytes(b"S" * 128)

        pack_dir = _make_clean_pack(
            chars_dir,
            "prof_out",
            create_weights=False,
            manifest_removals=("gpt_weights", "sovits_weights"),
        )
        prof = _profile_with_weights(gpt=str(ext_gpt), sovits=str(ext_sovits))
        report = check_character_package_sync(1, prof, pack_dir, chars_dir, include_assets=True).to_dict()
        assert report["ok"] is True
        assert report["errors"] == 0
        assert "text_only_no_weights" not in _issue_codes(report)
        outside = [i for i in report["issues"] if i["code"] == "weight_outside_pack"]
        assert len(outside) == 2
        assert all(i["severity"] == "warning" for i in outside)
        assert all("对方需要自己配置" in i["message"] for i in outside)
        assert {i["path"] for i in outside} == {"amane.ckpt", "amane.pth"}
        for item in outside:
            assert "secret_host_weights" not in item["message"]
            assert "secret_host_weights" not in (item["path"] or "")
            assert str(tmp_path) not in item["message"]
            assert str(tmp_path) not in (item["path"] or "")
            assert ":" not in (item["path"] or "")

        # Symlink or directory junction pointing outside the pack is treated as outside_pack.
        link_dir = pack_dir / "linked_models"
        created = _create_link_or_junction(link_dir, secret_dir)
        assert created, "Expected symlink or directory junction creation to succeed"
        try:
            prof_link = _profile_with_weights(
                gpt=str(link_dir / "amane.ckpt"),
                sovits=str(link_dir / "amane.pth"),
            )
            r_link = check_character_package_sync(1, prof_link, pack_dir, chars_dir, include_assets=True).to_dict()
            assert "text_only_no_weights" not in _issue_codes(r_link)
            link_outside = [i for i in r_link["issues"] if i["code"] == "weight_outside_pack"]
            assert len(link_outside) == 2
            assert all(i["severity"] == "warning" for i in link_outside)
            assert {i["path"] for i in link_outside} == {"amane.ckpt", "amane.pth"}
            # Tree walker still rejects symlinks/junctions present inside the pack folder.
            assert _issue_codes(r_link, "error") in (["pack_symlink"], ["pack_path_escape"])
            # Normalized manifest must not write the linked target either.
            from galgame2voice.services.character_package_manifest import _build_normalized_manifest

            built = _build_normalized_manifest(prof_link, {}, pack_dir, include_assets=True, include_weights=True)
            assert "gpt_weights" not in built
            assert "sovits_weights" not in built
        finally:
            if link_dir.is_symlink():
                link_dir.unlink()
            elif link_dir.exists():
                os.rmdir(link_dir)
    finally:
        get_settings.cache_clear()


def test_profile_weight_inside_pack_missing_warns_without_host_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    try:
        chars_dir = tmp_path / "characters"
        pack_dir = _make_clean_pack(
            chars_dir,
            "prof_missing",
            create_weights=False,
            manifest_removals=("gpt_weights", "sovits_weights"),
        )
        prof = _profile_with_weights(
            gpt="characters/prof_missing/missing_gpt.ckpt",
            sovits=str(pack_dir / "missing_sovits.pth"),
        )
        report = check_character_package_sync(1, prof, pack_dir, chars_dir, include_assets=True).to_dict()
        assert report["ok"] is True
        assert report["errors"] == 0
        assert "text_only_no_weights" not in _issue_codes(report)
        missing = [i for i in report["issues"] if i["code"] == "profile_weight_missing"]
        assert len(missing) == 2
        assert all(i["severity"] == "warning" for i in missing)
        assert {i["path"] for i in missing} == {"missing_gpt.ckpt", "missing_sovits.pth"}
        for item in missing:
            assert "找不到" in item["message"]
            assert "不含" in item["message"]
            assert "characters/" not in item["message"]
            assert str(tmp_path) not in item["message"]
            assert "/" not in (item["path"] or "")
            assert "\\" not in (item["path"] or "")
    finally:
        get_settings.cache_clear()


def test_profile_and_manifest_mixed_single_side_and_override_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from galgame2voice.utils.path_guard import to_project_relative_path

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    try:
        chars_dir = tmp_path / "characters"

        # 1. One side in manifest, other side in profile -> complete, zero warnings.
        p_mixed = _make_clean_pack(
            chars_dir,
            "prof_mixed",
            create_weights=True,
            manifest_removals=("sovits_weights",),
        )
        prof_mixed = _profile_with_weights(sovits=to_project_relative_path(p_mixed / "sovits.pth"))
        r_mixed = check_character_package_sync(1, prof_mixed, p_mixed, chars_dir, include_assets=True).to_dict()
        assert r_mixed == {"character_id": 1, "ok": True, "errors": 0, "warnings": 0, "issues": [], "weights_bytes": 512}

        # 2. Only GPT in profile, nothing in manifest -> single-side warning naming sovits_weights.
        p_one = _make_clean_pack(
            chars_dir,
            "prof_one",
            create_weights=True,
            manifest_removals=("gpt_weights", "sovits_weights"),
        )
        prof_one = _profile_with_weights(gpt=to_project_relative_path(p_one / "gpt.ckpt"))
        r_one = check_character_package_sync(1, prof_one, p_one, chars_dir, include_assets=True).to_dict()
        assert r_one["ok"] is True
        text_only = [i for i in r_one["issues"] if i["code"] == "text_only_no_weights"]
        assert len(text_only) == 1
        assert "sovits_weights" in text_only[0]["message"]

        # 3. Neither source has weights -> still reports text_only_no_weights.
        p_none = _make_clean_pack(
            chars_dir,
            "prof_none",
            create_weights=False,
            manifest_removals=("gpt_weights", "sovits_weights"),
        )
        r_none = check_character_package_sync(1, _profile_with_weights(), p_none, chars_dir, include_assets=True).to_dict()
        assert "text_only_no_weights" in _issue_codes(r_none, "warning")

        # 4. Manifest already declares both -> profile pointing elsewhere does NOT change result.
        p_decl = _make_clean_pack(chars_dir, "prof_decl", create_weights=True)
        prof_other = _profile_with_weights(
            gpt=str(tmp_path / "elsewhere" / "other.ckpt"),
            sovits=str(tmp_path / "elsewhere" / "other.pth"),
        )
        r_decl = check_character_package_sync(1, prof_other, p_decl, chars_dir, include_assets=True).to_dict()
        assert r_decl == {"character_id": 1, "ok": True, "errors": 0, "warnings": 0, "issues": [], "weights_bytes": 512}
    finally:
        get_settings.cache_clear()


def test_no_pack_folder_with_and_without_profile_weights(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    try:
        chars_dir = tmp_path / "characters"
        chars_dir.mkdir(parents=True, exist_ok=True)

        prof_with = _profile_with_weights(
            package_id=None,
            gpt=str(tmp_path / "secret_dir" / "voice.ckpt"),
            sovits=str(tmp_path / "secret_dir" / "voice.pth"),
        )
        r_with = check_character_package_sync(1, prof_with, None, chars_dir, include_assets=True).to_dict()
        assert r_with["ok"] is True
        assert "text_only_no_weights" not in _issue_codes(r_with)
        outside = [i for i in r_with["issues"] if i["code"] == "weight_outside_pack"]
        assert len(outside) == 2
        assert {i["path"] for i in outside} == {"voice.ckpt", "voice.pth"}
        assert all("secret_dir" not in i["message"] for i in outside)

        prof_without = _profile_with_weights(package_id=None)
        r_without = check_character_package_sync(1, prof_without, None, chars_dir, include_assets=True).to_dict()
        assert r_without["ok"] is True
        assert "text_only_no_weights" in _issue_codes(r_without, "warning")
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Unused emotion name warnings (emotion_name_unused)
# ---------------------------------------------------------------------------


def _make_pack_with_emotions(
    chars_dir: Path,
    folder_name: str,
    emotion_names: list[str],
    *,
    default_emotion: str,
    name: str | None = None,
) -> Path:
    pack_dir = _make_clean_pack(chars_dir, folder_name, char_id=folder_name, name=name or folder_name)
    emotions: dict = {}
    for idx, emo_name in enumerate(emotion_names):
        rel_wav = f"refs/e_{idx}.wav"
        # Use distinct sample rates/durations so duplicate-hash check does not trigger.
        write_test_wav(pack_dir / rel_wav, duration_sec=4.0 + idx * 0.25, sample_rate=8000)
        emotions[emo_name] = {"audio": rel_wav, "text": f"台词 {idx}", "lang": "zh"}
    manifest_path = pack_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["default_emotion"] = default_emotion
    manifest["emotions"] = emotions
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return pack_dir


def test_warning_emotion_name_unused_for_alias_and_unknown_names(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    pack_dir = _make_pack_with_emotions(
        chars_dir,
        "unused_emos",
        ["gentle", "开心", "surprised"],
        default_emotion="gentle",
    )
    report = check_character_package_sync(1, _dummy_profile(), pack_dir, chars_dir).to_dict()
    assert report["ok"] is True
    assert report["errors"] == 0

    unused = [i for i in report["issues"] if i["code"] == "emotion_name_unused"]
    assert len(unused) == 2
    assert all(i["severity"] == "warning" for i in unused)

    happy_issue = next(i for i in unused if "开心" in i["message"])
    assert "不会用到" in happy_issue["message"]
    assert "happy" in happy_issue["message"]

    surprised_issue = next(i for i in unused if "surprised" in i["message"])
    assert "不会用到" in surprised_issue["message"]
    for code in ("gentle", "happy", "shy", "tsundere", "cool", "sad", "angry"):
        assert code in surprised_issue["message"]


def test_emotion_name_unused_case_insensitive_and_all_seven_clean(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"

    # Case-insensitive standard name "Happy" does not warn
    p_case = _make_pack_with_emotions(chars_dir, "case_emo", ["gentle", "Happy"], default_emotion="gentle")
    r_case = check_character_package_sync(1, _dummy_profile(), p_case, chars_dir).to_dict()
    assert "emotion_name_unused" not in _issue_codes(r_case)

    # All 7 canonical names produce zero warnings
    p_all = _make_pack_with_emotions(
        chars_dir,
        "all_seven",
        ["gentle", "happy", "shy", "tsundere", "cool", "sad", "angry"],
        default_emotion="gentle",
    )
    r_all = check_character_package_sync(1, _dummy_profile(), p_all, chars_dir).to_dict()
    assert r_all["ok"] is True
    assert r_all["warnings"] == 0
    assert "emotion_name_unused" not in _issue_codes(r_all)


def test_emotion_name_unused_skips_effective_default_emotion(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"

    # Single emotion named "normal" and set as default_emotion
    p_only = _make_pack_with_emotions(chars_dir, "normal_only", ["normal"], default_emotion="normal")
    r_only = check_character_package_sync(1, _dummy_profile(), p_only, chars_dir).to_dict()
    assert "emotion_name_unused" not in _issue_codes(r_only)

    # "normal" is default_emotion alongside "gentle" -> first candidate is "normal", so still no warning
    p_with_gentle = _make_pack_with_emotions(
        chars_dir, "normal_default", ["normal", "gentle"], default_emotion="normal"
    )
    r_with_gentle = check_character_package_sync(1, _dummy_profile(), p_with_gentle, chars_dir).to_dict()
    assert "emotion_name_unused" not in _issue_codes(r_with_gentle)


@pytest.mark.asyncio
async def test_export_succeeds_with_only_emotion_name_unused_warnings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    _make_pack_with_emotions(
        tmp_path / "characters",
        "unused_export",
        ["gentle", "开心", "surprised"],
        default_emotion="gentle",
        name="情绪提示角色",
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _register_profile_for_pack(client, "情绪提示角色", "unused_export")
        chk = await client.get(f"/api/characters/{cid}/check")
        assert chk.status_code == 200
        chk_data = chk.json()
        assert chk_data["ok"] is True
        assert chk_data["errors"] == 0
        assert _issue_codes(chk_data) == ["emotion_name_unused", "emotion_name_unused"]

        exp = await client.get(f"/api/characters/{cid}/export")
        assert exp.status_code == 200, exp.text
        assert exp.headers["content-type"] == "application/zip"
        with zipfile.ZipFile(io.BytesIO(exp.content), "r") as zf:
            assert "manifest.json" in zf.namelist()


def test_a_light_export_carries_no_weights(tmp_path):
    chars_dir = tmp_path / "characters"
    pack = _make_clean_pack(chars_dir, "light", create_weights=True)
    full = check_character_package_sync(1, _profile_with_weights(), pack, chars_dir)
    light = check_character_package_sync(1, _profile_with_weights(), pack, chars_dir, include_weights=False)
    assert full.weights_bytes == 512 and light.weights_bytes == 0
