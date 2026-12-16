"""Integration tests for character pack conflict handling, mid-import rollback, and invalid package rejection."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import character_package_import as cpi
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from tests.helpers.audio import make_test_wav_bytes

BASE_URL = "http://127.0.0.1:8080"


def _make_zip_package(
    pkg_id: str,
    name: str,
    *,
    system_prompt: str = "你是测试角色",
    ref_text: str = "你好呀。",
) -> bytes:
    buf = io.BytesIO()
    manifest = {
        "manifest_version": "2.0",
        "id": pkg_id,
        "name": name,
        "system_prompt": system_prompt,
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": ref_text,
                "lang": "zh",
            }
        },
    }
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False).encode("utf-8"))
        zf.writestr("refs/gentle.wav", make_test_wav_bytes(duration_sec=4.0, sample_rate=8000, amplitude=1))
        zf.writestr("gpt.ckpt", b"G" * 512)
        zf.writestr("sovits.pth", b"S" * 512)
    return buf.getvalue()


def _setup_app(root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    get_settings.cache_clear()
    clear_behavior_cache()
    CharacterManager.reset_instance()
    return create_app()


def _list_staging_trash(chars_dir: Path) -> list[Path]:
    if not chars_dir.exists():
        return []
    return [
        p
        for p in chars_dir.iterdir()
        if p.name.startswith(".import") or p.name.startswith("_import") or p.name.startswith("tmp")
    ]


@pytest.mark.asyncio
async def test_overwrite_conflict_returns_409_and_preserves_existing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()

    v1_bytes = _make_zip_package("conflict_char", "冲突角色", system_prompt="v1 prompt")
    v2_bytes = _make_zip_package("conflict_char", "冲突角色", system_prompt="v2 prompt")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        first = await client.post(
            "/api/characters/import",
            params={"filename": "v1.zip"},
            content=v1_bytes,
        )
        assert first.status_code == 200, first.text

        conflict = await client.post(
            "/api/characters/import",
            params={"filename": "v2.zip"},
            content=v2_bytes,
        )
        assert conflict.status_code == 409, conflict.text

    char_dir = next(
        d
        for d in (tmp_path / "characters").iterdir()
        if d.is_dir() and (d / "manifest.json").is_file()
        and json.loads((d / "manifest.json").read_text(encoding="utf-8")).get("id") == "conflict_char"
    )
    manifest = json.loads((char_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["system_prompt"] == "v1 prompt"
    assert _list_staging_trash(tmp_path / "characters") == []


@pytest.mark.asyncio
async def test_mid_import_failure_rolls_back_directory_and_db_with_no_staging_trash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()

    v1_bytes = _make_zip_package("rollback_char", "回滚角色", system_prompt="original prompt")
    v2_bytes = _make_zip_package("rollback_char", "回滚角色", system_prompt="broken v2 prompt")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        first = await client.post(
            "/api/characters/import",
            params={"filename": "v1.zip"},
            content=v1_bytes,
        )
        assert first.status_code == 200, first.text

    char_dir = next(
        d
        for d in (tmp_path / "characters").iterdir()
        if d.is_dir() and (d / "manifest.json").is_file()
        and json.loads((d / "manifest.json").read_text(encoding="utf-8")).get("id") == "rollback_char"
    )
    marker = char_dir / "preexisting_marker.txt"
    marker.write_text("keep-me-intact", encoding="utf-8")

    async with get_db() as conn:
        cursor = await conn.execute("SELECT id, name, system_prompt FROM voice_profiles ORDER BY id")
        before_rows = [dict(r) for r in await cursor.fetchall()]

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated mid-import failure")

    monkeypatch.setattr(cpi, "_validate_placed_packages", _boom)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        failed = await client.post(
            "/api/characters/import",
            params={"filename": "v2.zip", "overwrite": "1"},
            content=v2_bytes,
        )
    assert failed.status_code >= 400

    # Pre-existing character directory and files must be restored intact
    assert await asyncio.to_thread(char_dir.is_dir)
    assert marker.read_text(encoding="utf-8") == "keep-me-intact"
    restored_manifest = json.loads((char_dir / "manifest.json").read_text(encoding="utf-8"))
    assert restored_manifest["system_prompt"] == "original prompt"

    # Pre-existing DB state must be intact
    async with get_db() as conn:
        cursor = await conn.execute("SELECT id, name, system_prompt FROM voice_profiles ORDER BY id")
        after_rows = [dict(r) for r in await cursor.fetchall()]
    assert after_rows == before_rows

    # Zero leftover staging trash
    assert _list_staging_trash(tmp_path / "characters") == []


@pytest.mark.asyncio
async def test_invalid_and_truncated_packages_rejected_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()

    valid_bytes = _make_zip_package("valid_char", "正常角色")
    truncated_bytes = valid_bytes[: len(valid_bytes) // 2]

    no_manifest_buf = io.BytesIO()
    with zipfile.ZipFile(no_manifest_buf, "w") as zf:
        zf.writestr("readme.txt", b"not a character pack")

    bad_json_buf = io.BytesIO()
    with zipfile.ZipFile(bad_json_buf, "w") as zf:
        zf.writestr("manifest.json", b"{not valid json")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        for name, payload in (
            ("truncated.zip", truncated_bytes),
            ("no_manifest.zip", no_manifest_buf.getvalue()),
            ("bad_json.zip", bad_json_buf.getvalue()),
        ):
            resp = await client.post(
                "/api/characters/import",
                params={"filename": name},
                content=payload,
            )
            assert resp.status_code in (400, 422), (
                f"{name} unexpectedly returned {resp.status_code}: {resp.text}"
            )

    assert _list_staging_trash(tmp_path / "characters") == []
