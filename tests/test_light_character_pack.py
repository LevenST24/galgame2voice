"""Tests for light character pack export, check, round-trip import, and unweighted text-only mode."""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.adapters.base import BaseLLMAdapter, ChatMessage, TestResult
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.schemas.character_manifest import CharacterManifest
from galgame2voice.services.builtin_characters import (
    BUILTIN_SHIORI_ID,
    is_builtin_profile,
    is_text_only_profile,
    is_unweighted_package_profile,
)
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.character_package_check import check_character_package_sync
from galgame2voice.services.chat_service import ChatService
from galgame2voice.services.portrait_manifest import clear_portrait_manifest_cache
from galgame2voice.services.tts_service import TtsService, VoiceModelMissingError
from tests.helpers.audio import write_test_wav

BASE_URL = "http://127.0.0.1:8080"
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\rIDATx\x9cc`\x00\x00"
    b"\x00\x02\x00\x01\xe2!\xbc3\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeLinesLLM(BaseLLMAdapter):
    def __init__(self, reply_text: str) -> None:
        super().__init__(api_key="test-key", base_url="http://127.0.0.1:1")
        self.reply_text = reply_text

    async def stream_chat(self, messages: list[ChatMessage], model: str, temperature: float = 1.0, **kwargs):
        yield self.reply_text

    async def test_connection(self, model: str | None = None) -> TestResult:
        return TestResult(success=True, message="ok")

    async def list_models(self) -> list[str]:
        return ["fake-model"]


def _create_pack(
    chars_dir: Path,
    folder_name: str = "light_char",
    *,
    char_id: str = "light_char",
    name: str = "星见轻音",
    include_weights_files: bool = True,
    gpt_weights: str | None = "gpt.ckpt",
    sovits_weights: str | None = "sovits.pth",
    extra_files: dict[str, bytes] | None = None,
    manifest_overrides: dict | None = None,
    audio_duration: float = 4.0,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=audio_duration, sample_rate=8000)

    if include_weights_files:
        (pack_dir / "gpt.ckpt").write_bytes(b"G" * 512)
        (pack_dir / "sovits.pth").write_bytes(b"S" * 512)

    portrait_dir = pack_dir / "portrait"
    (portrait_dir / "default").mkdir(parents=True, exist_ok=True)
    (portrait_dir / "default" / "gentle.png").write_bytes(_TINY_PNG)
    (portrait_dir / "manifest.json").write_text(
        json.dumps(
            {
                "default_costume": "default",
                "costumes": [{"id": "default", "name": "默认"}],
                "sprites": {"default": {"gentle": {"file": "default/gentle.png"}}},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    manifest: dict = {
        "manifest_version": "2.0",
        "id": char_id,
        "name": name,
        "version": "1.0.0",
        "description": "合成测试角色包",
        "system_prompt": f"你是{name}。",
        "default_emotion": "gentle",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは、今日もいい天気ですね。",
                "lang": "ja",
            }
        },
        "portrait": {"default_costume": "default"},
    }
    if gpt_weights is not None:
        manifest["gpt_weights"] = gpt_weights
    if sovits_weights is not None:
        manifest["sovits_weights"] = sovits_weights
    if manifest_overrides:
        manifest.update(manifest_overrides)

    (pack_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (pack_dir / "behavior.json").write_text(
        json.dumps(
            {
                "version": "1.0",
                "inherit_default_compliments": True,
                "base_turn_points": 1,
                "max_turn_points": 10,
                "min_turn_points": -10,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    if extra_files:
        for rel, data in extra_files.items():
            target = pack_dir / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
    return pack_dir


async def _bootstrap_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "data" / "galgame2voice.db"))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_cache()
    clear_portrait_manifest_cache()
    app = create_app()
    await init_db()
    return app


async def _rescan_and_get_id(client: AsyncClient, name: str) -> int:
    r = await client.post("/api/characters/rescan")
    assert r.status_code == 200, r.text
    listing = await client.get("/api/characters")
    assert listing.status_code == 200, listing.text
    for item in listing.json()["characters"]:
        if item["name"] == name:
            return int(item["id"])
    raise AssertionError(f"Character {name!r} not found")


def _issue_codes(report: dict, severity: str | None = None) -> set[str]:
    return {
        i["code"]
        for i in report["issues"]
        if severity is None or i["severity"] == severity
    }


def _dummy_profile(name: str = "星见轻音", package_id: str | None = "light_char", gpt: str = "", sovits: str = "") -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        name=name,
        description="测试",
        system_prompt=f"你是{name}。",
        gpt_weights_path=gpt,
        sovits_weights_path=sovits,
        ref_audio_path="",
        prompt_text="",
        package_id=package_id,
    )


def test_manifest_weights_included_field() -> None:
    m_default = CharacterManifest(id="a", name="A")
    assert m_default.weights_included is None
    m_false = CharacterManifest(id="b", name="B", weights_included=False)
    assert m_false.weights_included is False
    m_true = CharacterManifest(id="c", name="C", weights_included=True)
    assert m_true.weights_included is True


@pytest.mark.asyncio
async def test_light_export_excludes_all_weights_and_marks_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    _create_pack(
        tmp_path / "characters",
        "light_char",
        gpt_weights="pointers/gpt_ptr.txt",
        sovits_weights="sovits.pth",
        include_weights_files=True,
        extra_files={
            "pointers/gpt_ptr.txt": b"gpt.ckpt",
            "models/nested.CKPT": b"C" * 128,
            "models/other.Pth": b"P" * 128,
        },
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "星见轻音")

        # Full export of old pack without weights_included keeps existing behavior (no weights_included key).
        full_resp = await client.get(f"/api/characters/{cid}/export")
        assert full_resp.status_code == 200, full_resp.text
        with zipfile.ZipFile(io.BytesIO(full_resp.content), "r") as zf:
            full_names = zf.namelist()
            assert "gpt.ckpt" in full_names
            assert "sovits.pth" in full_names
            full_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert "weights_included" not in full_manifest

        # Light export (include_weights=false) strips weight files & pointers and marks weights_included=false.
        light_resp = await client.get(f"/api/characters/{cid}/export", params={"include_weights": "false"})
        assert light_resp.status_code == 200, light_resp.text
        with zipfile.ZipFile(io.BytesIO(light_resp.content), "r") as zf:
            names = zf.namelist()
            assert "manifest.json" in names
            assert "behavior.json" in names
            assert "refs/gentle.wav" in names
            assert "portrait/manifest.json" in names
            assert "portrait/default/gentle.png" in names
            for n in names:
                assert not n.lower().endswith((".ckpt", ".pth")), f"unexpected weight in zip: {n}"
            assert "pointers/gpt_ptr.txt" not in names

            manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest["weights_included"] is False
            assert "gpt_weights" not in manifest
            assert "sovits_weights" not in manifest

        # Metadata-only export (include_assets=false) also sets weights_included=false.
        meta_resp = await client.get(f"/api/characters/{cid}/export", params={"include_assets": "false"})
        assert meta_resp.status_code == 200, meta_resp.text
        with zipfile.ZipFile(io.BytesIO(meta_resp.content), "r") as zf:
            assert zf.namelist() == ["behavior.json", "manifest.json"]
            meta_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert meta_manifest["weights_included"] is False
            assert "gpt_weights" not in meta_manifest
            assert "sovits_weights" not in meta_manifest


def test_check_with_include_weights_false_skips_only_weight_issues(tmp_path: Path) -> None:
    chars_dir = tmp_path / "characters"
    weight_codes = {"weight_missing", "weight_empty", "weight_outside_pack", "text_only_no_weights", "pack_path_escape"}

    # Missing weights
    p_missing = _create_pack(chars_dir, "p_missing", include_weights_files=False)
    r_full = check_character_package_sync(1, _dummy_profile(), p_missing, chars_dir, include_weights=True).to_dict()
    assert "weight_missing" in _issue_codes(r_full, "error")
    r_light = check_character_package_sync(1, _dummy_profile(), p_missing, chars_dir, include_weights=False).to_dict()
    assert r_light["ok"] is True
    assert _issue_codes(r_light).isdisjoint(weight_codes)

    # Empty (0-byte) weights
    p_empty = _create_pack(chars_dir, "p_empty", include_weights_files=False, extra_files={"gpt.ckpt": b"", "sovits.pth": b""})
    assert "weight_empty" in _issue_codes(check_character_package_sync(1, _dummy_profile(), p_empty, chars_dir).to_dict(), "error")
    r_empty_light = check_character_package_sync(1, _dummy_profile(), p_empty, chars_dir, include_weights=False).to_dict()
    assert r_empty_light["ok"] is True
    assert _issue_codes(r_empty_light).isdisjoint(weight_codes)

    # Outside pack & traversal on weight fields
    p_out = _create_pack(
        chars_dir,
        "p_out",
        include_weights_files=False,
        gpt_weights="C:/external/gpt.ckpt",
        sovits_weights="../escape/sovits.pth",
    )
    r_out_full = check_character_package_sync(1, _dummy_profile(), p_out, chars_dir).to_dict()
    assert "weight_outside_pack" in _issue_codes(r_out_full)
    r_out_light = check_character_package_sync(1, _dummy_profile(), p_out, chars_dir, include_weights=False).to_dict()
    assert r_out_light["ok"] is True
    assert _issue_codes(r_out_light).isdisjoint(weight_codes)

    # No weights configured at all
    p_none = _create_pack(chars_dir, "p_none", include_weights_files=False, gpt_weights=None, sovits_weights=None)
    assert "text_only_no_weights" in _issue_codes(check_character_package_sync(1, _dummy_profile(), p_none, chars_dir).to_dict(), "warning")
    r_none_light = check_character_package_sync(1, _dummy_profile(), p_none, chars_dir, include_weights=False).to_dict()
    assert r_none_light["ok"] is True
    assert _issue_codes(r_none_light).isdisjoint(weight_codes)

    # Non-weight checks still run when include_weights=False
    p_bad_audio = _create_pack(chars_dir, "p_bad_audio", include_weights_files=False, audio_duration=1.0)
    r_bad_audio = check_character_package_sync(1, _dummy_profile(), p_bad_audio, chars_dir, include_weights=False).to_dict()
    assert r_bad_audio["ok"] is False
    assert "emotion_audio_duration" in _issue_codes(r_bad_audio, "error")

    p_escape_audio = _create_pack(
        chars_dir,
        "p_escape_audio",
        include_weights_files=False,
        manifest_overrides={"emotions": {"gentle": {"audio": "../outside.wav", "text": "hello", "lang": "ja"}}},
    )
    r_escape_audio = check_character_package_sync(1, _dummy_profile(), p_escape_audio, chars_dir, include_weights=False).to_dict()
    assert r_escape_audio["ok"] is False
    assert "pack_path_escape" in _issue_codes(r_escape_audio, "error")

    # Size limit ignores excluded weight files
    p_big_w = _create_pack(
        chars_dir,
        "p_big_w",
        include_weights_files=False,
        extra_files={"gpt.ckpt": b"G" * 50_000, "sovits.pth": b"S" * 50_000},
    )
    r_size_full = check_character_package_sync(1, _dummy_profile(), p_big_w, chars_dir, include_weights=True, max_bytes=80_000).to_dict()
    assert "export_too_large" in _issue_codes(r_size_full, "error")
    r_size_light = check_character_package_sync(1, _dummy_profile(), p_big_w, chars_dir, include_weights=False, max_bytes=80_000).to_dict()
    assert "export_too_large" not in _issue_codes(r_size_light)


@pytest.mark.asyncio
async def test_check_and_export_endpoints_allow_light_export_when_weights_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    _create_pack(tmp_path / "characters", "broken_w", char_id="broken_w", name="缺权重角色", include_weights_files=False)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "缺权重角色")

        chk_full = await client.get(f"/api/characters/{cid}/check")
        assert chk_full.status_code == 200
        assert chk_full.json()["ok"] is False
        assert "weight_missing" in _issue_codes(chk_full.json(), "error")

        chk_light = await client.get(f"/api/characters/{cid}/check", params={"include_weights": "false"})
        assert chk_light.status_code == 200
        assert chk_light.json()["ok"] is True
        assert chk_light.json()["issues"] == []

        exp_light = await client.get(f"/api/characters/{cid}/export", params={"include_weights": "false"})
        assert exp_light.status_code == 200, exp_light.text


@pytest.mark.asyncio
async def test_light_pack_import_roundtrip_and_weight_recovery(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_root = tmp_path / "src_env"
    src_root.mkdir()
    src_app = await _bootstrap_env(src_root, monkeypatch)
    _create_pack(src_root / "characters", "star_src", char_id="star_src", name="星见轻音")

    async with AsyncClient(transport=ASGITransport(app=src_app), base_url=BASE_URL) as src_client:
        src_id = await _rescan_and_get_id(src_client, "星见轻音")
        exp_resp = await src_client.get(f"/api/characters/{src_id}/export", params={"include_weights": "false"})
        assert exp_resp.status_code == 200, exp_resp.text
        light_zip = exp_resp.content

    dst_root = tmp_path / "dst_env"
    dst_root.mkdir()
    dst_app = await _bootstrap_env(dst_root, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=dst_app), base_url=BASE_URL) as dst_client:
        imp_resp = await dst_client.post(
            "/api/characters/import",
            params={"filename": "星见轻音.zip"},
            content=light_zip,
        )
        assert imp_resp.status_code == 200, imp_resp.text
        imp_body = imp_resp.json()
        assert imp_body["catalog_warning"] is None
        assert imp_body["behavior_warnings"] == []
        imported_id = int(imp_body["imported"][0]["profile_id"])

        # Re-exporting the imported light pack preserves weights_included: false
        for params in ({}, {"include_weights": "false"}):
            re_exp = await dst_client.get(f"/api/characters/{imported_id}/export", params=params)
            assert re_exp.status_code == 200, re_exp.text
            with zipfile.ZipFile(io.BytesIO(re_exp.content), "r") as zf:
                re_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
                assert re_manifest["weights_included"] is False
                assert "gpt_weights" not in re_manifest
                assert "sovits_weights" not in re_manifest

        # Before adding weights: listed as text_only=True, is_builtin=False
        chars = (await dst_client.get("/api/characters")).json()["characters"]
        star_char = next(c for c in chars if c["id"] == imported_id)
        assert star_char["text_only"] is True
        assert star_char["is_builtin"] is False

        voices = (await dst_client.get("/api/voice/profiles")).json()["profiles"]
        star_voice = next(p for p in voices if p["id"] == imported_id)
        assert star_voice["text_only"] is True
        assert star_voice["is_builtin"] is False

        # Adding weights + updating manifest.json + rescan restores voice automatically
        pack_dir = dst_root / "characters" / "星见轻音"
        (pack_dir / "gpt.ckpt").write_bytes(b"G" * 512)
        (pack_dir / "sovits.pth").write_bytes(b"S" * 512)
        manifest_path = pack_dir / "manifest.json"
        m = json.loads(manifest_path.read_text(encoding="utf-8"))
        m["gpt_weights"] = "gpt.ckpt"
        m["sovits_weights"] = "sovits.pth"
        manifest_path.write_text(json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")

        rescan = await dst_client.post("/api/characters/rescan")
        assert rescan.status_code == 200, rescan.text
        voices_after = (await dst_client.get("/api/voice/profiles")).json()["profiles"]
        star_after = next(p for p in voices_after if p["id"] == imported_id)
        assert star_after["text_only"] is False
        assert star_after["gpt_weights_path"].endswith("gpt.ckpt")
        assert star_after["sovits_weights_path"].endswith("sovits.pth")


def test_text_only_classification_rules() -> None:
    shiori = {"package_id": BUILTIN_SHIORI_ID, "gpt_weights_path": "", "sovits_weights_path": ""}
    assert is_builtin_profile(shiori) is True
    assert is_text_only_profile(shiori) is True
    assert is_unweighted_package_profile(shiori) is False

    pkg_none = {"package_id": "p1", "gpt_weights_path": "", "sovits_weights_path": ""}
    assert is_text_only_profile(pkg_none) is True
    assert is_unweighted_package_profile(pkg_none) is True
    assert is_builtin_profile(pkg_none) is False

    pkg_gpt_only = {"package_id": "p2", "gpt_weights_path": "g.ckpt", "sovits_weights_path": ""}
    assert is_text_only_profile(pkg_gpt_only) is True
    assert is_unweighted_package_profile(pkg_gpt_only) is True

    pkg_sovits_only = {"package_id": "p3", "gpt_weights_path": "", "sovits_weights_path": "s.pth"}
    assert is_text_only_profile(pkg_sovits_only) is True
    assert is_unweighted_package_profile(pkg_sovits_only) is True

    pkg_full = {"package_id": "p4", "gpt_weights_path": "g.ckpt", "sovits_weights_path": "s.pth"}
    assert is_text_only_profile(pkg_full) is False
    assert is_unweighted_package_profile(pkg_full) is False

    custom_empty = {"package_id": None, "gpt_weights_path": "", "sovits_weights_path": ""}
    assert is_text_only_profile(custom_empty) is False
    assert is_unweighted_package_profile(custom_empty) is False


@pytest.mark.asyncio
async def test_custom_voice_without_weights_still_errors_and_unweighted_pack_chat_skips_tts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    _create_pack(
        tmp_path / "characters",
        "text_pack",
        char_id="text_pack",
        name="纯文字包",
        include_weights_files=False,
        gpt_weights=None,
        sovits_weights=None,
    )
    db_path = str(tmp_path / "data" / "galgame2voice.db")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        pack_id = await _rescan_and_get_id(client, "纯文字包")

        custom_ref = tmp_path / "custom_ref.wav"
        write_test_wav(custom_ref, duration_sec=4.0, sample_rate=8000)
        async with get_db(db_path) as conn:
            custom_prof = await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name="旧自定义空权重音色",
                    gpt_weights_path="",
                    sovits_weights_path="",
                    ref_audio_path=str(custom_ref),
                    prompt_text="こんにちは。",
                ),
            )

        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        custom_entry = next(p for p in voices if p["id"] == custom_prof.id)
        pack_entry = next(p for p in voices if p["id"] == pack_id)
        assert custom_entry["text_only"] is False
        assert pack_entry["text_only"] is True

        # Custom voice still fails TTS with VoiceModelMissingError
        tts_service = TtsService(db_path=db_path)
        with pytest.raises(VoiceModelMissingError):
            await tts_service.synthesize_to_file("こんにちは。", {"voice_profile_id": custom_prof.id})

        # Unweighted character pack chat turn streams text without invoking TTS or emitting voice errors
        await client.post(
            "/api/chat/sessions",
            json={"id": "s_light_chat", "title": "轻包聊天", "voice_profile_id": pack_id},
        )
        reply_payload = json.dumps(
            {
                "lines": [
                    {
                        "zh": "你好呀，现在先用文字陪你聊。",
                        "ja": "こんにちは、今は文字でお話ししよう。",
                        "emotion": "gentle",
                        "act": {"face": "gentle"},
                    }
                ]
            },
            ensure_ascii=False,
        )
        fake_llm = _FakeLinesLLM(reply_payload)
        tts_mock = AsyncMock(side_effect=AssertionError("TTS must never be called for unweighted character pack"))
        monkeypatch.setattr(tts_service, "synthesize_to_file", tts_mock)
        chat_service = ChatService(db_path=db_path, tts_service=tts_service)
        monkeypatch.setattr(
            chat_service,
            "_get_active_llm_adapter",
            AsyncMock(return_value=(fake_llm, "fake-model", "custom")),
        )

        events = []
        async for ev in chat_service.stream_chat(
            prompt="你好！",
            session_id="s_light_chat",
            voice_profile_id=pack_id,
        ):
            events.append(ev)

        assert tts_mock.call_count == 0
        raw_events = "\n".join(str(e) for e in events)
        assert "你好呀，现在先用文字陪你聊。" in raw_events
        assert "voice_error" not in raw_events
