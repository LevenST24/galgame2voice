"""Tests for portable character pack .zip export (GET /api/characters/{character_id}/export)."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote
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
from tests.helpers.audio import write_test_wav

BASE_URL = "http://127.0.0.1:8080"


def _sample_behavior() -> dict:
    return {
        "version": "1.0",
        "inherit_default_compliments": True,
        "base_turn_points": 1,
        "max_turn_points": 10,
        "min_turn_points": -8,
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
        "story_events": [
            {
                "id": "ev_shiori_bookmark",
                "title": "海风里的旧书签",
                "min_level": 1,
                "max_level": 5,
                "keywords": ["晚霞"],
                "scene": "seaside_sunset",
                "prompt_hint": "拿出夹在诗集里的押花书签，轻声提起初次相遇的心情。",
                "once": True,
                "choices": ["接过书签细看", "顺势聊起初次相遇", "约定下次再来海边"],
            }
        ],
    }


def _create_full_pack(
    chars_dir: Path,
    folder_name: str,
    *,
    char_id: str = "sumikawa_shiori",
    name: str = "澄川栞",
    include_behavior: bool = True,
    include_junk: bool = True,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=4.0, sample_rate=8000)
    (pack_dir / "gpt.ckpt").write_bytes(b"G" * 512)
    (pack_dir / "sovits.pth").write_bytes(b"S" * 512)

    portrait_dir = pack_dir / "portrait"
    (portrait_dir / "default").mkdir(parents=True, exist_ok=True)
    (portrait_dir / "default" / "gentle.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNGDATA")
    (portrait_dir / "manifest.json").write_text(
        json.dumps(
            {
                "default_costume": "default",
                "sprites": {
                    "default": {
                        "gentle": {"file": "default/gentle.png"},
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    manifest = {
        "manifest_version": "2.0",
        "id": char_id,
        "name": name,
        "version": "1.2.0",
        "description": "喜欢海边晚霞与旧书店的少女",
        "system_prompt": f"你是{name}，语气温柔文静。",
        "default_emotion": "gentle",
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "work": "seaside_story",
        "emotions": {
            "gentle": {
                "audio": "refs\\gentle.wav",
                "text": "海風が気持ちいいですね。",
                "lang": "ja",
            }
        },
        "portrait": {"default_costume": "default"},
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    if include_behavior:
        (pack_dir / "behavior.json").write_text(
            json.dumps(_sample_behavior(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    if include_junk:
        (pack_dir / ".DS_Store").write_bytes(b"junk")
        (pack_dir / "Thumbs.db").write_bytes(b"junk")
        (pack_dir / "scratch.tmp").write_text("temp", encoding="utf-8")
        (pack_dir / "__pycache__").mkdir(exist_ok=True)
        (pack_dir / "__pycache__" / "mod.pyc").write_bytes(b"pyc")
        (pack_dir / ".hidden_dir").mkdir(exist_ok=True)
        (pack_dir / ".hidden_dir" / "note.txt").write_text("hidden", encoding="utf-8")
        (pack_dir / "secrets.json").write_text('{"api_key": "sk-secret"}', encoding="utf-8")
        (pack_dir / "memories.json").write_text('[{"fact": "private"}]', encoding="utf-8")
        (pack_dir / "local.sqlite3").write_bytes(b"SQLite format 3\x00")
        (pack_dir / ".env").write_text("OPENAI_API_KEY=sk-123", encoding="utf-8")

    return pack_dir


async def _bootstrap_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(tmp_path / "data" / "galgame2voice.db"))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_cache()
    app = create_app()
    await init_db()
    return app


async def _rescan_and_get_id(client: AsyncClient, name: str) -> int:
    rescan = await client.post("/api/characters/rescan")
    assert rescan.status_code == 200, rescan.text
    listing = await client.get("/api/characters")
    assert listing.status_code == 200, listing.text
    for item in listing.json()["characters"]:
        if item["name"] == name:
            return int(item["id"])
    raise AssertionError(f"Character {name!r} not found after rescan")


@pytest.mark.asyncio
async def test_export_missing_character_returns_404(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        r_missing = await client.get("/api/characters/99999/export")
        assert r_missing.status_code == 404

        r_zero = await client.get("/api/characters/0/export")
        assert r_zero.status_code == 404


@pytest.mark.asyncio
async def test_export_full_and_metadata_only_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    chars_dir = tmp_path / "characters"
    _create_full_pack(chars_dir, "澄川栞")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        char_id = await _rescan_and_get_id(client, "澄川栞")

        # 1. Full export (default include_assets=true)
        resp = await client.get(f"/api/characters/{char_id}/export")
        assert resp.status_code == 200, resp.text
        assert resp.headers["content-type"] == "application/zip"
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert int(resp.headers["content-length"]) == len(resp.content)

        cd = resp.headers["content-disposition"]
        assert "attachment;" in cd
        assert 'filename="sumikawa_shiori.zip"' in cd
        assert "filename*=UTF-8''" in cd
        utf8_part = cd.split("filename*=UTF-8''", 1)[1]
        assert unquote(utf8_part) == "澄川栞.zip"

        with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
            names = zf.namelist()
            assert names == sorted(names)
            assert all("\\" not in n for n in names)
            assert "manifest.json" in names
            assert "behavior.json" in names
            assert "refs/gentle.wav" in names
            assert "portrait/manifest.json" in names
            assert "portrait/default/gentle.png" in names
            assert "gpt.ckpt" in names
            assert "sovits.pth" in names

            # Junk, hidden dirs, secrets, memories, and DBs must never be packed.
            for forbidden in (
                ".DS_Store",
                "Thumbs.db",
                "scratch.tmp",
                "__pycache__/mod.pyc",
                ".hidden_dir/note.txt",
                "secrets.json",
                "memories.json",
                "local.sqlite3",
                ".env",
            ):
                assert forbidden not in names

            manifest_data = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert manifest_data["id"] == "sumikawa_shiori"
            assert manifest_data["name"] == "澄川栞"
            assert manifest_data["emotions"]["gentle"]["audio"] == "refs/gentle.wav"
            assert manifest_data["portrait"] == {"default_costume": "default"}

            behavior_data = json.loads(zf.read("behavior.json").decode("utf-8"))
            assert behavior_data["story_events"][0]["id"] == "ev_shiori_bookmark"
            assert behavior_data["story_events"][0]["choices"] == [
                "接过书签细看",
                "顺势聊起初次相遇",
                "约定下次再来海边",
            ]

        # 2. Metadata-only export (include_assets=false)
        meta_resp = await client.get(f"/api/characters/{char_id}/export", params={"include_assets": "false"})
        assert meta_resp.status_code == 200, meta_resp.text
        with zipfile.ZipFile(io.BytesIO(meta_resp.content), "r") as zf:
            assert zf.namelist() == ["behavior.json", "manifest.json"]


@pytest.mark.asyncio
async def test_export_without_behavior_and_db_only_profile(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    chars_dir = tmp_path / "characters"
    _create_full_pack(chars_dir, "plain_char", char_id="plain_char", name="素白", include_behavior=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        plain_id = await _rescan_and_get_id(client, "素白")
        resp = await client.get(f"/api/characters/{plain_id}/export", params={"include_assets": "false"})
        assert resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(resp.content), "r") as zf:
            assert zf.namelist() == ["manifest.json"]

        # Create a pure DB-only voice profile with no local pack folder.
        async with get_db() as conn:
            db_prof = await crud.create_voice_profile(
                conn,
                VoiceProfileCreate(
                    name="纯音色角色",
                    description="仅存在于数据库的音色",
                    gpt_weights_path="",
                    sovits_weights_path="",
                    ref_audio_path="",
                    prompt_text="",
                    system_prompt="你是纯音色角色。",
                ),
            )

        db_resp = await client.get(f"/api/characters/{db_prof.id}/export")
        assert db_resp.status_code == 200
        with zipfile.ZipFile(io.BytesIO(db_resp.content), "r") as zf:
            assert zf.namelist() == ["manifest.json"]
            data = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert data["name"] == "纯音色角色"
            assert data["description"] == "仅存在于数据库的音色"
            assert data["system_prompt"] == "你是纯音色角色。"


@pytest.mark.asyncio
async def test_export_rejects_symlinks_and_path_escape(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    chars_dir = tmp_path / "characters"
    pack_dir = _create_full_pack(chars_dir, "safe_char", char_id="safe_char", name="安全角色", include_junk=False)
    outside_secret = tmp_path / "outside_secret.txt"
    outside_secret.write_text("TOP_SECRET", encoding="utf-8")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        char_id = await _rescan_and_get_id(client, "安全角色")

        # 1. Real symlink inside pack directory if OS supports creating symlinks; otherwise simulate via os.scandir.
        symlink_path = pack_dir / "refs" / "evil_link.txt"
        created_real_symlink = False
        try:
            os.symlink(outside_secret, symlink_path)
            created_real_symlink = True
        except (OSError, NotImplementedError):
            created_real_symlink = False

        if created_real_symlink:
            resp = await client.get(f"/api/characters/{char_id}/export")
            assert resp.status_code == 400
            symlink_path.unlink(missing_ok=True)
        else:
            orig_scandir = os.scandir

            def fake_scandir(path):
                entries = list(orig_scandir(path))
                if Path(path).resolve() == (pack_dir / "refs").resolve():
                    fake_entry = SimpleNamespace(
                        name="evil_link.txt",
                        path=str(pack_dir / "refs" / "evil_link.txt"),
                        is_symlink=lambda: True,
                        is_dir=lambda follow_symlinks=False: False,
                        is_file=lambda follow_symlinks=False: False,
                    )
                    entries.append(fake_entry)
                return entries

            monkeypatch.setattr(cpe.os, "scandir", fake_scandir)
            resp = await client.get(f"/api/characters/{char_id}/export")
            assert resp.status_code == 400
            monkeypatch.undo()

        # 2. Path escape: pack folder outside characters_dir must be rejected with 400.
        escaped_dir = tmp_path / "escaped_pack"
        escaped_dir.mkdir(exist_ok=True)
        (escaped_dir / "manifest.json").write_text('{"id":"x","name":"安全角色"}', encoding="utf-8")

        fake_mgr = SimpleNamespace(
            characters_dir=chars_dir.resolve(),
            get_character=lambda _name: SimpleNamespace(folder=escaped_dir),
        )
        monkeypatch.setattr(cpe, "get_character_manager", lambda: fake_mgr)
        resp_escape = await client.get(f"/api/characters/{char_id}/export")
        assert resp_escape.status_code == 400


@pytest.mark.asyncio
async def test_export_enforces_file_count_and_size_caps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app = await _bootstrap_env(tmp_path, monkeypatch)
    chars_dir = tmp_path / "characters"
    _create_full_pack(chars_dir, "capped_char", char_id="capped_char", name="限流角色", include_junk=False)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        char_id = await _rescan_and_get_id(client, "限流角色")

        # File count limit exceeded -> 413
        monkeypatch.setattr(cpe, "MAX_EXPORT_FILES", 2)
        orig_export = cpe.export_character_package

        async def _export_small_count(cid: int, *, include_assets: bool = True):
            return await orig_export(cid, include_assets=include_assets, max_files=2)

        monkeypatch.setattr("galgame2voice.routers.characters.export_character_package", _export_small_count)
        r_files = await client.get(f"/api/characters/{char_id}/export")
        assert r_files.status_code == 413

        # Uncompressed byte limit exceeded -> 413
        async def _export_small_bytes(cid: int, *, include_assets: bool = True):
            return await orig_export(cid, include_assets=include_assets, max_bytes=1024)

        monkeypatch.setattr("galgame2voice.routers.characters.export_character_package", _export_small_bytes)
        r_bytes = await client.get(f"/api/characters/{char_id}/export")
        assert r_bytes.status_code == 413


@pytest.mark.asyncio
async def test_export_import_true_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exports a character via GET /export, imports that exact .zip into a clean workspace, and verifies fidelity."""
    src_root = tmp_path / "source_env"
    src_root.mkdir()
    src_app = await _bootstrap_env(src_root, monkeypatch)
    _create_full_pack(src_root / "characters", "澄川栞", char_id="sumikawa_shiori", name="澄川栞")

    async with AsyncClient(transport=ASGITransport(app=src_app), base_url=BASE_URL) as src_client:
        src_id = await _rescan_and_get_id(src_client, "澄川栞")
        export_resp = await src_client.get(f"/api/characters/{src_id}/export")
        assert export_resp.status_code == 200, export_resp.text
        exported_zip_bytes = export_resp.content

    # Boot a brand-new, clean destination environment and import the exact exported ZIP bytes.
    dst_root = tmp_path / "dest_env"
    dst_root.mkdir()
    dst_app = await _bootstrap_env(dst_root, monkeypatch)

    async with AsyncClient(transport=ASGITransport(app=dst_app), base_url=BASE_URL) as dst_client:
        import_resp = await dst_client.post(
            "/api/characters/import",
            params={"filename": "澄川栞.zip"},
            content=exported_zip_bytes,
        )
        assert import_resp.status_code == 200, import_resp.text
        imported_list = import_resp.json()["imported"]
        assert len(imported_list) == 1
        imported_item = imported_list[0]
        assert imported_item["name"] == "澄川栞"
        assert imported_item["has_behavior"] is True
        new_id = int(imported_item["profile_id"])

        # Verify behavior.json and story_events[].choices survived round-trip via API.
        beh_resp = await dst_client.get(f"/api/characters/{new_id}/behavior")
        assert beh_resp.status_code == 200, beh_resp.text
        beh_payload = beh_resp.json()
        assert beh_payload["source"] == "pack"
        assert beh_payload["validation_warning"] is None
        story_events = beh_payload["config"]["story_events"]
        assert len(story_events) == 1
        assert story_events[0]["id"] == "ev_shiori_bookmark"
        assert story_events[0]["choices"] == [
            "接过书签细看",
            "顺势聊起初次相遇",
            "约定下次再来海边",
        ]

        # Verify manifest.json and assets on disk in the clean destination workspace.
        installed_dir = dst_root / "characters" / "澄川栞"
        assert (installed_dir / "manifest.json").is_file()
        assert (installed_dir / "behavior.json").is_file()
        assert (installed_dir / "refs" / "gentle.wav").is_file()
        assert (installed_dir / "portrait" / "manifest.json").is_file()
        assert (installed_dir / "portrait" / "default" / "gentle.png").read_bytes() == (
            b"\x89PNG\r\n\x1a\nFAKEPNGDATA"
        )
        # Junk and secrets from source pack must not exist in destination.
        assert not (installed_dir / ".DS_Store").exists()
        assert not (installed_dir / "secrets.json").exists()
        assert not (installed_dir / "local.sqlite3").exists()


@pytest.mark.asyncio
async def test_export_strips_host_paths_normalizes_case_and_include_assets_false(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1-3: Out-of-pack host paths are stripped, Manifest.json case is preserved, and include_assets=false has no dangling refs."""
    from galgame2voice.services.character_package_export import (
        MAX_EXPORT_FILES,
        MAX_EXPORT_UNCOMPRESSED_BYTES,
    )

    assert MAX_EXPORT_FILES == 50_000
    assert MAX_EXPORT_UNCOMPRESSED_BYTES == 8 * 1024 * 1024 * 1024

    root = tmp_path / "env"
    root.mkdir()
    app = await _bootstrap_env(root, monkeypatch)
    pack_dir = _create_full_pack(root / "characters", "CasePack", char_id="case_pack", name="CasePack")
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "CasePack")

    # Replace manifest.json with mixed-case Manifest.json whose weight and portrait paths are host paths
    # outside the pack (weights kept in the GPT-SoVITS folder are common).
    (pack_dir / "manifest.json").unlink()
    (pack_dir / "Manifest.json").write_text(
        json.dumps(
            {
                "id": "case_pack",
                "name": "CasePack",
                "gpt_weights": "C:/secret/host/gpt.ckpt",
                "portrait": {"base": "C:/secret/host/portrait.png"},
                "emotions": {
                    "gentle": {"audio": "refs/gentle.wav", "text": "你好", "language": "zh"},
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:

        # 1. include_assets=true: weights outside the pack only warn, so this still exports; the host
        #    paths are stripped, the relative ref is kept, and Manifest.json becomes manifest.json.
        r_full = await client.get(f"/api/characters/{cid}/export")
        assert r_full.status_code == 200, r_full.text
        with zipfile.ZipFile(io.BytesIO(r_full.content)) as zf:
            names = zf.namelist()
            assert names.count("manifest.json") == 1
            assert "Manifest.json" not in names
            manifest_text = zf.read("manifest.json").decode("utf-8")
            assert "secret" not in manifest_text
            manifest = json.loads(manifest_text)
            # The character still speaks with the file in the pack, so that one is shipped.
            assert manifest["gpt_weights"] == "gpt.ckpt" and "gpt.ckpt" in names
            assert manifest.get("portrait") == {}
            assert manifest["emotions"]["gentle"]["audio"] == "refs/gentle.wav"

        check = (await client.get(f"/api/characters/{cid}/check")).json()
        assert check["errors"] == 0, check

        # 2. include_assets=false: skips resource existence checks and strips all asset refs cleanly
        r_meta = await client.get(f"/api/characters/{cid}/export", params={"include_assets": "false"})
        assert r_meta.status_code == 200, r_meta.text
        with zipfile.ZipFile(io.BytesIO(r_meta.content)) as zf:
            manifest_meta = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert "gpt_weights" not in manifest_meta
            assert "sovits_weights" not in manifest_meta
            assert "portrait" not in manifest_meta
            assert "audio" not in manifest_meta["emotions"]["gentle"]


@pytest.mark.asyncio
async def test_export_blocks_emotion_audio_outside_the_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An emotion whose reference audio sits outside the pack cannot synthesize after import, so export stops."""
    root = tmp_path / "env"
    root.mkdir()
    app = await _bootstrap_env(root, monkeypatch)
    pack_dir = _create_full_pack(root / "characters", "AudioPack", char_id="audio_pack", name="AudioPack")
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "AudioPack")

    manifest = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))
    manifest["emotions"]["happy"] = {"audio": "C:/secret/host/happy.wav", "text": "好开心", "lang": "zh"}
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        r_full = await client.get(f"/api/characters/{cid}/export")
        assert r_full.status_code == 422, r_full.text
        issues = r_full.json()["detail"]["issues"]
        assert {i["code"] for i in issues if i["severity"] == "error"} == {"emotion_audio_missing"}

    # The archive builder underneath still strips the host audio path rather than leaking it.
    async with get_db() as conn:
        prof = await crud.get_voice_profile(conn, cid)
    archive = cpe._build_export_zip_sync(prof, pack_dir, root / "characters", include_assets=True)
    try:
        with zipfile.ZipFile(archive.fileobj) as zf:
            built = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert "audio" not in built["emotions"]["happy"]
            assert built["gpt_weights"] == "gpt.ckpt"
    finally:
        archive.fileobj.close()


def test_export_single_asset_over_zip64_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A single asset larger than the ZIP64 limit (2 GiB in real archives) must export.

    The limit is lowered so the test writes a few KiB instead of 2 GiB; ``zipfile``
    reads the module-level constant both when opening and when closing an entry.
    """
    monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 4096)
    chars_dir = tmp_path / "characters"
    pack_dir = _create_full_pack(chars_dir, "big_char", char_id="big_char", name="大文件角色", include_junk=False)
    big_payload = os.urandom(3000) * 4  # 12,000 bytes, larger than the lowered limit
    (pack_dir / "sovits.pth").write_bytes(big_payload)

    profile = SimpleNamespace(
        id=1,
        name="大文件角色",
        character_id="big_char",
        gpt_weights_path=None,
        sovits_weights_path=None,
        ref_audio_path=None,
        ref_text=None,
        ref_lang="ja",
        system_prompt=None,
        description=None,
        emotions=None,
        default_emotion=None,
    )
    archive = cpe._build_export_zip_sync(profile, pack_dir, chars_dir, include_assets=True)
    try:
        with zipfile.ZipFile(archive.fileobj) as zf:
            assert zf.read("sovits.pth") == big_payload
    finally:
        archive.fileobj.close()


def _create_manifest_unweighted_pack(
    chars_dir: Path,
    folder_name: str = "amane_pack",
    *,
    char_id: str = "amane_pack",
    name: str = "雨音栞",
    with_weights_files: bool = True,
    weights_included: bool | None = None,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=4.0, sample_rate=8000)

    if with_weights_files:
        (pack_dir / "models").mkdir(parents=True, exist_ok=True)
        (pack_dir / "models" / "amane.ckpt").write_bytes(b"G" * 512)
        (pack_dir / "amane.pth").write_bytes(b"S" * 512)

    portrait_dir = pack_dir / "portrait"
    (portrait_dir / "default").mkdir(parents=True, exist_ok=True)
    (portrait_dir / "default" / "gentle.png").write_bytes(b"\x89PNG\r\n\x1a\nFAKEPNGDATA")
    (portrait_dir / "manifest.json").write_text(
        json.dumps(
            {
                "default_costume": "default",
                "costumes": [{"id": "default", "name": "默认服装"}],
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
        "description": "测试音色权重回填角色包",
        "system_prompt": f"你是{name}。",
        "default_emotion": "gentle",
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは、今日はいい天気ですね。",
                "lang": "ja",
            }
        },
        "portrait": {"default_costume": "default"},
    }
    if weights_included is not None:
        manifest["weights_included"] = weights_included
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (pack_dir / "behavior.json").write_text(
        json.dumps(_sample_behavior(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return pack_dir


@pytest.mark.asyncio
async def test_export_import_roundtrip_with_profile_only_in_pack_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """In-pack weights configured only in voice profile are written to zip manifest and survive import."""
    src_root = tmp_path / "src_env"
    src_root.mkdir()
    src_app = await _bootstrap_env(src_root, monkeypatch)
    src_pack = _create_manifest_unweighted_pack(
        src_root / "characters",
        "amane_pack",
        char_id="amane_pack",
        name="雨音栞",
        with_weights_files=True,
        weights_included=False,
    )
    disk_manifest_before = (src_pack / "manifest.json").read_text(encoding="utf-8")

    async with AsyncClient(transport=ASGITransport(app=src_app), base_url=BASE_URL) as src_client:
        src_id = await _rescan_and_get_id(src_client, "雨音栞")
        put_resp = await src_client.put(
            f"/api/voice/profiles/{src_id}",
            json={
                "gpt_weights_path": str(src_pack / "models" / "amane.ckpt"),
                "sovits_weights_path": str(src_pack / "amane.pth"),
            },
        )
        assert put_resp.status_code == 200, put_resp.text
        assert (src_pack / "manifest.json").read_text(encoding="utf-8") == disk_manifest_before

        chk = await src_client.get(f"/api/characters/{src_id}/check")
        assert chk.status_code == 200, chk.text
        assert chk.json() == {"character_id": src_id, "ok": True, "errors": 0, "warnings": 0, "issues": [], "weights_bytes": 1024}

        exp_resp = await src_client.get(f"/api/characters/{src_id}/export")
        assert exp_resp.status_code == 200, exp_resp.text
        zip_bytes = exp_resp.content

        # Source on-disk manifest.json remains untouched.
        assert (src_pack / "manifest.json").read_text(encoding="utf-8") == disk_manifest_before

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            exported_manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert exported_manifest["gpt_weights"] == "models/amane.ckpt"
            assert exported_manifest["sovits_weights"] == "amane.pth"
            assert exported_manifest["weights_included"] is True
            assert "models/amane.ckpt" in zf.namelist()
            assert "amane.pth" in zf.namelist()

    dst_root = tmp_path / "dst_env"
    dst_root.mkdir()
    dst_app = await _bootstrap_env(dst_root, monkeypatch)
    async with AsyncClient(transport=ASGITransport(app=dst_app), base_url=BASE_URL) as dst_client:
        imp_resp = await dst_client.post(
            "/api/characters/import",
            params={"filename": "雨音栞.zip"},
            content=zip_bytes,
        )
        assert imp_resp.status_code == 200, imp_resp.text
        new_id = int(imp_resp.json()["imported"][0]["profile_id"])

        chars = (await dst_client.get("/api/characters")).json()["characters"]
        char_entry = next(c for c in chars if c["id"] == new_id)
        assert char_entry["text_only"] is False

        voices = (await dst_client.get("/api/voice/profiles")).json()["profiles"]
        voice_entry = next(p for p in voices if p["id"] == new_id)
        assert voice_entry["text_only"] is False

        dst_pack_dir = (dst_root / "characters" / "雨音栞").resolve()
        gpt_target = (dst_root / voice_entry["gpt_weights_path"]).resolve()
        sovits_target = (dst_root / voice_entry["sovits_weights_path"]).resolve()
        assert gpt_target.is_relative_to(dst_pack_dir) and gpt_target.is_file()
        assert sovits_target.is_relative_to(dst_pack_dir) and sovits_target.is_file()


@pytest.mark.asyncio
@pytest.mark.parametrize("manifest_weights", [False, True])
async def test_full_export_carries_the_weights_the_character_speaks_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, manifest_weights: bool
) -> None:
    """Weights chosen in the settings page stay in the engine folder; a full pack still has to speak after import."""
    root = tmp_path / "env"
    root.mkdir()
    app = await _bootstrap_env(root, monkeypatch)
    pack_dir = _create_manifest_unweighted_pack(
        root / "characters", "own_voice", char_id="own_voice", name="自选权重角色", with_weights_files=manifest_weights,
    )
    if manifest_weights:
        manifest = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))
        old = {key: next(pack_dir.rglob(f"*{suffix}")).relative_to(pack_dir).as_posix()
               for key, suffix in (("gpt_weights", ".ckpt"), ("sovits_weights", ".pth"))}
        (pack_dir / "manifest.json").write_text(json.dumps({**manifest, **old}, ensure_ascii=False), encoding="utf-8")
    models = root / "data" / "models"
    models.mkdir(parents=True, exist_ok=True)
    (models / "mine.ckpt").write_bytes(b"G" * 256)
    (models / "mine.pth").write_bytes(b"S" * 256)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "自选权重角色")
        put = await client.put(f"/api/voice/profiles/{cid}", json={
            "gpt_weights_path": str(models / "mine.ckpt"), "sovits_weights_path": str(models / "mine.pth"),
        })
        assert put.status_code == 200, put.text
        check = (await client.get(f"/api/characters/{cid}/check")).json()
        assert check["ok"] is True
        assert [i["path"] for i in check["issues"] if i["code"] == "weight_bundled"] == ["mine.ckpt", "mine.pth"]
        full = await client.get(f"/api/characters/{cid}/export")
        light = await client.get(f"/api/characters/{cid}/export", params={"include_weights": "false"})

    with zipfile.ZipFile(io.BytesIO(full.content)) as zf:
        exported = json.loads(zf.read("manifest.json"))
        assert (exported["gpt_weights"], exported["sovits_weights"]) == ("weights/mine.ckpt", "weights/mine.pth")
        assert zf.read("weights/mine.ckpt") == b"G" * 256
        weights = [n for n in zf.namelist() if n.endswith((".ckpt", ".pth"))]
        assert sorted(weights) == ["weights/mine.ckpt", "weights/mine.pth"], "replaced weights only add size"
        assert exported.get("weights_included") is not False
    with zipfile.ZipFile(io.BytesIO(light.content)) as zf:
        assert not [n for n in zf.namelist() if n.endswith((".ckpt", ".pth"))]


def test_full_export_never_copies_other_files_named_as_weights(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A pack from someone else can name any path on this computer; only model files in model folders are shared."""
    from types import SimpleNamespace

    from galgame2voice.config import get_settings
    from galgame2voice.services.character_package_manifest import resolve_pack_weight

    app_root = tmp_path / "app"
    pack = app_root / "characters" / "p"
    pack.mkdir(parents=True)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(app_root))
    get_settings.cache_clear()
    try:
        for target in (app_root / "data.db", app_root / "empty.ckpt", tmp_path / "private.ckpt", app_root / "voice.pth"):
            target.write_bytes(b"" if target.name.startswith("empty") else b"x")
            profile = SimpleNamespace(gpt_weights_path=str(target), sovits_weights_path="")
            assert resolve_pack_weight("gpt_weights", {}, profile, pack).status == "outside_pack", target
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_export_with_outside_and_missing_profile_weights_never_leaks_host_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copied-in weights are named without their folder; missing in-pack ones are omitted from the manifest."""
    root = tmp_path / "env"
    root.mkdir()
    app = await _bootstrap_env(root, monkeypatch)
    pack_dir = _create_manifest_unweighted_pack(
        root / "characters",
        "ext_pack",
        char_id="ext_pack",
        name="外置权重角色",
        with_weights_files=False,
    )
    ext_dir = root / "host_secret_weights"
    ext_dir.mkdir(parents=True, exist_ok=True)
    ext_gpt = ext_dir / "amane.ckpt"
    ext_sovits = ext_dir / "amane.pth"
    ext_gpt.write_bytes(b"G" * 256)
    ext_sovits.write_bytes(b"S" * 256)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "外置权重角色")
        put_ext = await client.put(
            f"/api/voice/profiles/{cid}",
            json={
                "gpt_weights_path": str(ext_gpt),
                "sovits_weights_path": str(ext_sovits),
            },
        )
        assert put_ext.status_code == 200, put_ext.text

        chk = (await client.get(f"/api/characters/{cid}/check")).json()
        assert chk["ok"] is True
        assert chk["errors"] == 0
        assert "weight_bundled" in {i["code"] for i in chk["issues"] if i["severity"] == "warning"}
        assert "host_secret_weights" not in json.dumps(chk, ensure_ascii=False)

        exp_resp = await client.get(f"/api/characters/{cid}/export")
        assert exp_resp.status_code == 200, exp_resp.text
        with zipfile.ZipFile(io.BytesIO(exp_resp.content), "r") as zf:
            manifest_text = zf.read("manifest.json").decode("utf-8")
            behavior_text = zf.read("behavior.json").decode("utf-8")
            manifest = json.loads(manifest_text)
            assert (manifest["gpt_weights"], manifest["sovits_weights"]) == ("weights/amane.ckpt", "weights/amane.pth")
            for content_text in (manifest_text, behavior_text):
                assert "host_secret_weights" not in content_text
                assert str(tmp_path) not in content_text
                assert str(tmp_path).replace("\\", "/") not in content_text

        # Missing in-pack profile weight is also omitted from exported manifest.json.
        put_missing = await client.put(
            f"/api/voice/profiles/{cid}",
            json={
                "gpt_weights_path": str(pack_dir / "gone.ckpt"),
                "sovits_weights_path": str(pack_dir / "gone.pth"),
            },
        )
        assert put_missing.status_code == 200, put_missing.text
        exp_missing = await client.get(f"/api/characters/{cid}/export")
        assert exp_missing.status_code == 200, exp_missing.text
        with zipfile.ZipFile(io.BytesIO(exp_missing.content), "r") as zf:
            manifest_missing = json.loads(zf.read("manifest.json").decode("utf-8"))
            assert "gpt_weights" not in manifest_missing
            assert "sovits_weights" not in manifest_missing


@pytest.mark.asyncio
async def test_light_export_is_byte_identical_regardless_of_profile_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """include_weights=false produces byte-identical zip before and after configuring profile weights."""
    root = tmp_path / "env"
    root.mkdir()
    app = await _bootstrap_env(root, monkeypatch)
    pack_dir = _create_manifest_unweighted_pack(
        root / "characters",
        "light_same",
        char_id="light_same",
        name="轻量一致角色",
        with_weights_files=True,
    )
    ext_dir = root / "ext_weights"
    ext_dir.mkdir(parents=True, exist_ok=True)
    ext_gpt = ext_dir / "ext.ckpt"
    ext_sovits = ext_dir / "ext.pth"
    ext_gpt.write_bytes(b"G" * 128)
    ext_sovits.write_bytes(b"S" * 128)

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        cid = await _rescan_and_get_id(client, "轻量一致角色")
        zip_before = (await client.get(f"/api/characters/{cid}/export", params={"include_weights": "false"})).content

        put_in = await client.put(
            f"/api/voice/profiles/{cid}",
            json={
                "gpt_weights_path": str(pack_dir / "models" / "amane.ckpt"),
                "sovits_weights_path": str(pack_dir / "amane.pth"),
            },
        )
        assert put_in.status_code == 200, put_in.text
        zip_after_in = (await client.get(f"/api/characters/{cid}/export", params={"include_weights": "false"})).content

        put_out = await client.put(
            f"/api/voice/profiles/{cid}",
            json={
                "gpt_weights_path": str(ext_gpt),
                "sovits_weights_path": str(ext_sovits),
            },
        )
        assert put_out.status_code == 200, put_out.text
        zip_after_out = (await client.get(f"/api/characters/{cid}/export", params={"include_weights": "false"})).content

        assert zip_before == zip_after_in == zip_after_out
