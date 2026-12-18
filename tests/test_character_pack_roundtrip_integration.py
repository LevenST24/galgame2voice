"""Integration tests for full character pack export -> extract -> staging -> import -> rescan roundtrip."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services.character_behavior import (
    BEHAVIOR_FILENAME,
    clear_behavior_cache,
    validate_behavior_file,
)
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.character_package_import import extract_archive_safely
from tests.helpers.audio import write_test_wav

BASE_URL = "http://127.0.0.1:8080"


def _sample_behavior() -> dict:
    return {
        "version": "1.0",
        "inherit_default_compliments": True,
        "base_turn_points": 2,
        "max_turn_points": 10,
        "min_turn_points": -6,
        "positive_keywords": [
            {
                "id": "pos_seaside",
                "keywords": ["海边", "晚霞"],
                "delta": 3,
                "reason": "favorite_scene",
                "check_teasing": False,
                "cooldown_turns": 1,
                "daily_cap": 9,
            }
        ],
    }


def _create_source_character_pack(chars_dir: Path, folder_name: str) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)

    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=4.0, sample_rate=8000)
    write_test_wav(pack_dir / "refs" / "happy.wav", duration_sec=4.5, sample_rate=8000)
    (pack_dir / "gpt.ckpt").write_bytes(b"G" * 512)
    (pack_dir / "sovits.pth").write_bytes(b"S" * 512)

    portrait_dir = pack_dir / "portrait"
    (portrait_dir / "default").mkdir(parents=True, exist_ok=True)
    (portrait_dir / "default" / "gentle.png").write_bytes(b"\x89PNG\r\n\x1a\nGENTLEPNG")
    (portrait_dir / "default" / "happy.png").write_bytes(b"\x89PNG\r\n\x1a\nHAPPYPNG")
    (portrait_dir / "manifest.json").write_text(
        json.dumps(
            {
                "default_costume": "default",
                "sprites": {
                    "default": {
                        "gentle": {"file": "default/gentle.png"},
                        "happy": {"file": "default/happy.png"},
                    }
                },
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    manifest = {
        "manifest_version": "2.0",
        "id": "roundtrip_heroine",
        "name": "汐里",
        "version": "1.5.0",
        "description": "Roundtrip integration test character",
        "system_prompt": "你是汐里，喜欢海边和晚霞。",
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "海风很温柔呢。",
                "lang": "zh",
            },
            "happy": {
                "audio": "refs/happy.wav",
                "text": "今天天气真好！",
                "lang": "zh",
            },
        },
    }
    (pack_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (pack_dir / BEHAVIOR_FILENAME).write_text(
        json.dumps(_sample_behavior(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return pack_dir


def _setup_isolated_env(root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    get_settings.cache_clear()
    clear_behavior_cache()
    CharacterManager.reset_instance()
    return create_app()


@pytest.mark.asyncio
async def test_character_pack_export_extract_import_rescan_roundtrip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source_root = tmp_path / "source_env"
    source_chars = source_root / "characters"
    source_pack = _create_source_character_pack(source_chars, "roundtrip_heroine")

    source_app = _setup_isolated_env(source_root, monkeypatch)
    await init_db()
    async with get_db() as conn:
        cursor = await conn.execute(
            """
            INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text, prompt_lang, text_lang, system_prompt)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "汐里",
                str(source_pack / "gpt.ckpt"),
                str(source_pack / "sovits.pth"),
                str(source_pack / "refs" / "gentle.wav"),
                "海风很温柔呢。",
                "zh",
                "zh",
                "你是汐里，喜欢海边和晚霞。",
            ),
        )
        char_id = cursor.lastrowid
        await conn.commit()

    async with AsyncClient(transport=ASGITransport(app=source_app), base_url=BASE_URL) as client:
        export_resp = await client.get(f"/api/characters/{char_id}/export")

    assert export_resp.status_code == 200, export_resp.text
    async with get_db() as conn:
        await conn.execute("DELETE FROM voice_profiles WHERE id = ?", (char_id,))
        await conn.commit()
    archive_bytes = export_resp.content
    assert len(archive_bytes) > 0

    # Verify archive extraction into an isolated staging directory
    staging_dir = tmp_path / "staging_extract"
    staging_dir.mkdir(parents=True, exist_ok=True)
    archive_file = tmp_path / "exported.zip"
    archive_file.write_bytes(archive_bytes)
    extract_archive_safely(archive_file, "zip", staging_dir)
    assert any(p.name == "manifest.json" for p in staging_dir.rglob("manifest.json"))

    # Import into a completely fresh target environment
    target_root = tmp_path / "target_env"
    target_app = _setup_isolated_env(target_root, monkeypatch)
    await init_db()

    async with AsyncClient(transport=ASGITransport(app=target_app), base_url=BASE_URL) as client:
        import_resp = await client.post(
            "/api/characters/import",
            params={"filename": "roundtrip_heroine.zip", "own_voice_conflict": "replace"},
            content=archive_bytes,
        )

    assert import_resp.status_code == 200, import_resp.text
    import_payload = import_resp.json()
    assert import_payload.get("status") == "ok"

    # Rescan and verify all package contents & metadata fidelity
    CharacterManager.reset_instance()
    CharacterManager.get_instance()
    dest_dir = next(
        d
        for d in (target_root / "characters").iterdir()
        if d.is_dir() and (d / "manifest.json").is_file()
        and json.loads((d / "manifest.json").read_text(encoding="utf-8")).get("id") == "roundtrip_heroine"
    )
    dest_manifest = json.loads((dest_dir / "manifest.json").read_text(encoding="utf-8"))
    assert dest_manifest["id"] == "roundtrip_heroine"
    assert dest_manifest["name"] == "汐里"
    assert dest_manifest["version"] == "1.5.0"
    assert dest_manifest["description"] == "Roundtrip integration test character"
    assert dest_manifest["system_prompt"] == "你是汐里，喜欢海边和晚霞。"
    assert set(dest_manifest["emotions"].keys()) == {"gentle", "happy"}

    # Voice refs & weights fidelity
    assert (dest_dir / "refs" / "gentle.wav").read_bytes() == (source_pack / "refs" / "gentle.wav").read_bytes()
    assert (dest_dir / "refs" / "happy.wav").read_bytes() == (source_pack / "refs" / "happy.wav").read_bytes()
    assert (dest_dir / "gpt.ckpt").read_bytes() == b"G" * 512
    assert (dest_dir / "sovits.pth").read_bytes() == b"S" * 512

    # Portraits / expressions fidelity
    assert (dest_dir / "portrait" / "default" / "gentle.png").read_bytes() == b"\x89PNG\r\n\x1a\nGENTLEPNG"
    assert (dest_dir / "portrait" / "default" / "happy.png").read_bytes() == b"\x89PNG\r\n\x1a\nHAPPYPNG"
    portrait_manifest = json.loads((dest_dir / "portrait" / "manifest.json").read_text(encoding="utf-8"))
    assert "default" in portrait_manifest["sprites"]
    assert "gentle" in portrait_manifest["sprites"]["default"]
    assert "happy" in portrait_manifest["sprites"]["default"]

    # Behavior config fidelity
    behavior_path = dest_dir / BEHAVIOR_FILENAME
    assert behavior_path.is_file()
    validate_behavior_file(behavior_path)
    behavior_data = json.loads(behavior_path.read_text(encoding="utf-8"))
    assert behavior_data["version"] == _sample_behavior()["version"]
    assert behavior_data["base_turn_points"] == _sample_behavior()["base_turn_points"]
    assert behavior_data["positive_keywords"] == _sample_behavior()["positive_keywords"]

    # DB voice profile created for own voice
    async with get_db() as conn:
        cursor = await conn.execute("SELECT name, ref_audio_path, gpt_weights_path, sovits_weights_path FROM voice_profiles")
        rows = await cursor.fetchall()
    assert len(rows) >= 1
    assert await asyncio.to_thread(
        lambda: any((target_root / row["ref_audio_path"]).is_file() for row in rows if row["ref_audio_path"])
    )
