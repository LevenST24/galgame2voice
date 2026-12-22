"""Regression tests for keeping configured voice weights across pack updates and clearing dead paths."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import zipfile

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.services import (
    character_package_import as cpi,
    character_package_staging as cps,
)
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager
from galgame2voice.services.portrait_manifest import clear_portrait_manifest_cache
from tests.helpers.audio import make_test_wav_bytes, write_test_wav

BASE_URL = "http://127.0.0.1:8080"
_WEIGHT_ISSUE_CODES = frozenset({
    "weight_missing",
    "profile_weight_missing",
    "text_only_no_weights",
    "weight_empty",
    "weight_outside_pack",
    "pack_path_escape",
})


def _setup_app(root: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    monkeypatch.setenv("GALGAME2VOICE_DB_PATH", str(root / "data" / "galgame2voice.db"))
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "1")
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_cache()
    clear_portrait_manifest_cache()
    return create_app()


def _make_pack_zip(
    pkg_id: str,
    name: str,
    *,
    prefix: str = "",
    system_prompt: str = "你是测试角色",
    ref_text: str = "こんにちは。",
    gpt_weights: object = None,
    sovits_weights: object = None,
    include_gpt_key: bool = False,
    include_sovits_key: bool = False,
    weights_included: bool | None = None,
    weight_files: dict[str, bytes] | None = None,
    valid: bool = True,
) -> bytes:
    manifest: dict[str, object] = {
        "manifest_version": "2.0",
        "id": pkg_id,
        "name": name,
        "system_prompt": system_prompt,
    }
    if valid:
        manifest["emotions"] = {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": ref_text,
                "lang": "ja",
            }
        }
    if include_gpt_key or gpt_weights is not None:
        manifest["gpt_weights"] = gpt_weights
    if include_sovits_key or sovits_weights is not None:
        manifest["sovits_weights"] = sovits_weights
    if weights_included is not None:
        manifest["weights_included"] = weights_included

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            f"{prefix}manifest.json",
            json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        if valid:
            zf.writestr(
                f"{prefix}refs/gentle.wav",
                make_test_wav_bytes(duration_sec=4.0, sample_rate=8000, amplitude=2),
            )
        for rel, content in (weight_files or {}).items():
            zf.writestr(f"{prefix}{rel}", content)
    return buf.getvalue()


async def _install_and_configure_light_pack(
    client: AsyncClient,
    root: Path,
    *,
    filename: str = "light_alice.zip",
    pkg_id: str = "light_alice",
    name: str = "轻包爱丽丝",
    gpt_rel: str = "gpt.ckpt",
    sovits_rel: str = "sovits.pth",
    gpt_bytes: bytes = b"MY_GPT_DATA" * 64,
    sovits_bytes: bytes = b"MY_SOVITS_DATA" * 64,
) -> tuple[int, Path]:
    light_v1 = _make_pack_zip(
        pkg_id,
        name,
        system_prompt="第一版人设",
        ref_text="はじめまして。",
        weights_included=False,
    )
    res = await client.post("/api/characters/import", params={"filename": filename}, content=light_v1)
    assert res.status_code == 200, res.text
    item = res.json()["imported"][0]
    folder_name = item["folder"]
    profile_id = int(item["profile_id"])
    pack_dir = root / "characters" / folder_name

    # User follows the UI hint: place weights in the pack folder, fill manifest, rescan.
    gpt_path = pack_dir / gpt_rel
    sovits_path = pack_dir / sovits_rel
    gpt_path.parent.mkdir(parents=True, exist_ok=True)
    sovits_path.parent.mkdir(parents=True, exist_ok=True)
    gpt_path.write_bytes(gpt_bytes)
    sovits_path.write_bytes(sovits_bytes)

    manifest_path = pack_dir / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["gpt_weights"] = gpt_rel
    manifest["sovits_weights"] = sovits_rel
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    rescan = await client.post("/api/characters/rescan")
    assert rescan.status_code == 200, rescan.text
    voices = (await client.get("/api/voice/profiles")).json()["profiles"]
    prof = next(p for p in voices if p["id"] == profile_id)
    assert prof["text_only"] is False
    return profile_id, pack_dir


async def _get_db_row(profile_id: int) -> dict:
    async with get_db() as conn:
        cursor = await conn.execute("SELECT * FROM voice_profiles WHERE id = ?;", (profile_id,))
        row = await cursor.fetchone()
        assert row is not None
        return dict(row)


def _assert_no_temp_trash() -> None:
    temp_dir = get_settings().data_dir / "character_import"
    assert not temp_dir.exists() or list(temp_dir.iterdir()) == []


@pytest.mark.asyncio
async def test_light_pack_overwrite_preserves_configured_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    gpt_bytes = b"MY_GPT_DATA" * 64
    sovits_bytes = b"MY_SOVITS_DATA" * 64

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        profile_id, pack_dir = await _install_and_configure_light_pack(
            client,
            tmp_path,
            gpt_bytes=gpt_bytes,
            sovits_bytes=sovits_bytes,
        )
        folder = pack_dir.name
        expected_gpt = f"characters/{folder}/gpt.ckpt"
        expected_sovits = f"characters/{folder}/sovits.pth"

        v2 = _make_pack_zip(
            "light_alice",
            "轻包爱丽丝",
            system_prompt="第二版人设",
            ref_text="こんにちは、新版です。",
            weights_included=False,
        )
        upd = await client.post(
            "/api/characters/import",
            params={"filename": "light_alice.zip", "overwrite": "1"},
            content=v2,
        )
        assert upd.status_code == 200, upd.text
        body = upd.json()
        assert body["imported"][0]["missing_voice_weights"] is False

        # Weight files kept intact in new pack folder
        assert (pack_dir / "gpt.ckpt").read_bytes() == gpt_bytes
        assert (pack_dir / "sovits.pth").read_bytes() == sovits_bytes

        # Newly installed manifest.json is not rewritten
        new_manifest = json.loads((pack_dir / "manifest.json").read_text(encoding="utf-8"))
        assert "gpt_weights" not in new_manifest
        assert "sovits_weights" not in new_manifest
        assert new_manifest["weights_included"] is False
        assert new_manifest["system_prompt"] == "第二版人设"

        # DB paths preserved, persona & ref transcript updated, text_only False
        row = await _get_db_row(profile_id)
        assert row["gpt_weights_path"] == expected_gpt
        assert row["sovits_weights_path"] == expected_sovits
        assert row["system_prompt"] == "第二版人设"
        assert row["prompt_text"] == "こんにちは、新版です。"

        chars = (await client.get("/api/characters")).json()["characters"]
        char_entry = next(c for c in chars if c["id"] == profile_id)
        assert char_entry["text_only"] is False

        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        voice_entry = next(p for p in voices if p["id"] == profile_id)
        assert voice_entry["text_only"] is False

        # Pack check reports no weight issues
        chk = await client.get(f"/api/characters/{profile_id}/check")
        assert chk.status_code == 200, chk.text
        chk_body = chk.json()
        assert chk_body["ok"] is True
        issue_codes = {i["code"] for i in chk_body["issues"]}
        assert issue_codes.isdisjoint(_WEIGHT_ISSUE_CODES), chk_body["issues"]

        # Backup folder remains whole
        backups = list((get_settings().data_dir / "replaced_characters").glob(f"{folder}-*"))
        assert len(backups) == 1
        assert (backups[0] / "gpt.ckpt").read_bytes() == gpt_bytes
        assert (backups[0] / "sovits.pth").read_bytes() == sovits_bytes


@pytest.mark.asyncio
async def test_two_consecutive_light_pack_overwrites_keep_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    gpt_bytes = b"UNIQUE_GPT_V1" * 40
    sovits_bytes = b"UNIQUE_SOVITS_V1" * 40

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        profile_id, pack_dir = await _install_and_configure_light_pack(
            client,
            tmp_path,
            gpt_bytes=gpt_bytes,
            sovits_bytes=sovits_bytes,
        )
        folder = pack_dir.name

        for ver in ("第二版人设", "第三版人设"):
            upd_zip = _make_pack_zip(
                "light_alice",
                "轻包爱丽丝",
                system_prompt=ver,
                weights_included=False,
            )
            upd = await client.post(
                "/api/characters/import",
                params={"filename": "light_alice.zip", "overwrite": "1"},
                content=upd_zip,
            )
            assert upd.status_code == 200, upd.text
            assert upd.json()["imported"][0]["missing_voice_weights"] is False

        assert (pack_dir / "gpt.ckpt").read_bytes() == gpt_bytes
        assert (pack_dir / "sovits.pth").read_bytes() == sovits_bytes
        row = await _get_db_row(profile_id)
        assert row["gpt_weights_path"] == f"characters/{folder}/gpt.ckpt"
        assert row["sovits_weights_path"] == f"characters/{folder}/sovits.pth"
        assert row["system_prompt"] == "第三版人设"

        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        voice_entry = next(p for p in voices if p["id"] == profile_id)
        assert voice_entry["text_only"] is False

        chk = (await client.get(f"/api/characters/{profile_id}/check")).json()
        assert chk["ok"] is True
        assert {i["code"] for i in chk["issues"]}.isdisjoint(_WEIGHT_ISSUE_CODES)

        backups = list((get_settings().data_dir / "replaced_characters").glob(f"{folder}-*"))
        assert len(backups) == 1
        assert (backups[0] / "gpt.ckpt").read_bytes() == gpt_bytes
        assert (backups[0] / "sovits.pth").read_bytes() == sovits_bytes


@pytest.mark.asyncio
@pytest.mark.parametrize("undeclared_sovits", [None, "", "   "])
async def test_partial_manifest_update_uses_declared_weight_and_keeps_undeclared_weight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    undeclared_sovits: object,
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    old_gpt = b"OLD_GPT" * 40
    old_sovits = b"OLD_SOVITS" * 40
    new_gpt = b"NEW_GPT" * 40

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        profile_id, pack_dir = await _install_and_configure_light_pack(
            client,
            tmp_path,
            gpt_rel="old_gpt.ckpt",
            sovits_rel="old_sovits.pth",
            gpt_bytes=old_gpt,
            sovits_bytes=old_sovits,
        )
        folder = pack_dir.name

        partial_zip = _make_pack_zip(
            "light_alice",
            "轻包爱丽丝",
            system_prompt="部分更新",
            gpt_weights="new_gpt.ckpt",
            sovits_weights=undeclared_sovits,
            include_sovits_key=(undeclared_sovits is not None),
            weight_files={"new_gpt.ckpt": new_gpt},
        )
        upd = await client.post(
            "/api/characters/import",
            params={"filename": "light_alice.zip", "overwrite": "1"},
            content=partial_zip,
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["imported"][0]["missing_voice_weights"] is False

        assert (pack_dir / "new_gpt.ckpt").read_bytes() == new_gpt
        assert (pack_dir / "old_sovits.pth").read_bytes() == old_sovits
        assert not (pack_dir / "old_gpt.ckpt").exists()

        row = await _get_db_row(profile_id)
        assert row["gpt_weights_path"] == f"characters/{folder}/new_gpt.ckpt"
        assert row["sovits_weights_path"] == f"characters/{folder}/old_sovits.pth"

        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        voice_entry = next(p for p in voices if p["id"] == profile_id)
        assert voice_entry["text_only"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("new_name", ["鲍勃", "爱丽丝"])
async def test_different_character_id_in_same_folder_does_not_inherit_old_weights(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    new_name: str,
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        _alice_id, pack_dir = await _install_and_configure_light_pack(
            client,
            tmp_path,
            filename="shared_slot.zip",
            pkg_id="alice",
            name="爱丽丝",
        )
        assert pack_dir.name == "shared_slot"

        bob_zip = _make_pack_zip(
            "bob",
            new_name,
            system_prompt="新角色人设",
            weights_included=False,
        )
        res = await client.post(
            "/api/characters/import",
            params={"filename": "shared_slot.zip", "overwrite": "1"},
            content=bob_zip,
        )
        assert res.status_code == 200, res.text
        item = res.json()["imported"][0]
        assert item["missing_voice_weights"] is True
        bob_id = int(item["profile_id"])

        # A character of another name goes to a folder of its own; one of the same name replaces the old one.
        landed = pack_dir.parent / item["folder"]
        assert (landed == pack_dir) is (new_name == "爱丽丝")
        assert not (landed / "gpt.ckpt").exists()
        assert not (landed / "sovits.pth").exists()

        row = await _get_db_row(bob_id)
        assert row["gpt_weights_path"] == ""
        assert row["sovits_weights_path"] == ""

        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        bob_entry = next(p for p in voices if p["id"] == bob_id)
        assert bob_entry["text_only"] is True


@pytest.mark.asyncio
async def test_custom_voice_sharing_weights_both_survive_light_pack_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    gpt_bytes = b"SHARED_GPT" * 40
    sovits_bytes = b"SHARED_SOVITS" * 40

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        alice_id, pack_dir = await _install_and_configure_light_pack(
            client,
            tmp_path,
            gpt_bytes=gpt_bytes,
            sovits_bytes=sovits_bytes,
        )
        folder = pack_dir.name
        own_ref = write_test_wav(tmp_path / "audio" / "custom_ref.wav", duration_sec=4.0, sample_rate=8000, amplitude=3)
        made = await client.post(
            "/api/voice/profiles",
            json={
                "name": "自建共享音色",
                "gpt_weights_path": str(pack_dir / "gpt.ckpt"),
                "sovits_weights_path": str(pack_dir / "sovits.pth"),
                "ref_audio_path": str(own_ref),
                "prompt_text": "カスタム音声。",
            },
        )
        assert made.status_code in (200, 201), made.text
        custom_id = made.json()["id"]

        v2 = _make_pack_zip(
            "light_alice",
            "轻包爱丽丝",
            system_prompt="新版人设",
            weights_included=False,
        )
        upd = await client.post(
            "/api/characters/import",
            params={"filename": "light_alice.zip", "overwrite": "1"},
            content=v2,
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["imported"][0]["missing_voice_weights"] is False

        assert (pack_dir / "gpt.ckpt").read_bytes() == gpt_bytes
        assert (pack_dir / "sovits.pth").read_bytes() == sovits_bytes

        alice_row = await _get_db_row(alice_id)
        custom_row = await _get_db_row(custom_id)
        expected_gpt = f"characters/{folder}/gpt.ckpt"
        expected_sovits = f"characters/{folder}/sovits.pth"
        assert (alice_row["gpt_weights_path"], alice_row["sovits_weights_path"]) == (expected_gpt, expected_sovits)
        assert (custom_row["gpt_weights_path"], custom_row["sovits_weights_path"]) == (expected_gpt, expected_sovits)

        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        alice_entry = next(p for p in voices if p["id"] == alice_id)
        assert alice_entry["text_only"] is False


@pytest.mark.asyncio
async def test_rescan_clears_deleted_in_pack_weights_when_manifest_undeclared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        profile_id, pack_dir = await _install_and_configure_light_pack(client, tmp_path)

        # User deletes weight files and clears manifest fields, then rescans.
        (pack_dir / "gpt.ckpt").unlink()
        (pack_dir / "sovits.pth").unlink()
        manifest_path = pack_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["gpt_weights"] = ""
        manifest.pop("sovits_weights", None)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        rescan1 = await client.post("/api/characters/rescan")
        assert rescan1.status_code == 200, rescan1.text

        row = await _get_db_row(profile_id)
        assert row["gpt_weights_path"] == ""
        assert row["sovits_weights_path"] == ""

        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        voice_entry = next(p for p in voices if p["id"] == profile_id)
        assert voice_entry["text_only"] is True

        # Second rescan is idempotent.
        rescan2 = await client.post("/api/characters/rescan")
        assert rescan2.status_code == 200, rescan2.text
        assert rescan2.json()["synced_count"] == 0


@pytest.mark.asyncio
async def test_external_missing_weights_preserved_on_rescan_and_light_overwrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        profile_id, pack_dir = await _install_and_configure_light_pack(client, tmp_path)
        ext_gpt = str(tmp_path / "external_drive" / "gpt.ckpt")
        ext_sovits = str(tmp_path / "external_drive" / "sovits.pth")
        assert not Path(ext_gpt).exists()
        assert not Path(ext_sovits).exists()

        async with get_db() as conn:
            await conn.execute(
                "UPDATE voice_profiles SET gpt_weights_path = ?, sovits_weights_path = ? WHERE id = ?;",
                (ext_gpt, ext_sovits, profile_id),
            )
            await conn.commit()

        # Remove weights from manifest and rescan.
        manifest_path = pack_dir / "manifest.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest.pop("gpt_weights", None)
        manifest.pop("sovits_weights", None)
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        rescan = await client.post("/api/characters/rescan")
        assert rescan.status_code == 200, rescan.text
        row_after_rescan = await _get_db_row(profile_id)
        assert row_after_rescan["gpt_weights_path"] == ext_gpt
        assert row_after_rescan["sovits_weights_path"] == ext_sovits

        # Overwrite with a light pack.
        v2 = _make_pack_zip(
            "light_alice",
            "轻包爱丽丝",
            system_prompt="新版人设",
            weights_included=False,
        )
        upd = await client.post(
            "/api/characters/import",
            params={"filename": "light_alice.zip", "overwrite": "1"},
            content=v2,
        )
        assert upd.status_code == 200, upd.text
        assert upd.json()["imported"][0]["missing_voice_weights"] is True

        row_after_overwrite = await _get_db_row(profile_id)
        assert row_after_overwrite["gpt_weights_path"] == ext_gpt
        assert row_after_overwrite["sovits_weights_path"] == ext_sovits


@pytest.mark.asyncio
async def test_failed_light_pack_overwrite_rolls_back_weights_and_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = _setup_app(tmp_path, monkeypatch)
    await init_db()
    gpt_bytes = b"ROLLBACK_GPT" * 40
    sovits_bytes = b"ROLLBACK_SOVITS" * 40

    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        profile_id, pack_dir = await _install_and_configure_light_pack(
            client,
            tmp_path,
            gpt_bytes=gpt_bytes,
            sovits_bytes=sovits_bytes,
        )
        before_row = await _get_db_row(profile_id)
        before_files = {p.relative_to(pack_dir).as_posix(): p.read_bytes() for p in pack_dir.rglob("*") if p.is_file()}

        # Case 1: Invalid light pack rejected during post-placement validation.
        bad_zip = _make_pack_zip(
            "light_alice",
            "轻包爱丽丝",
            system_prompt="坏包人设",
            weights_included=False,
            valid=False,
        )
        res_bad = await client.post(
            "/api/characters/import",
            params={"filename": "light_alice.zip", "overwrite": "1"},
            content=bad_zip,
        )
        assert res_bad.status_code == 422, res_bad.text
        assert {p.relative_to(pack_dir).as_posix(): p.read_bytes() for p in pack_dir.rglob("*") if p.is_file()} == before_files
        after_bad_row = await _get_db_row(profile_id)
        assert after_bad_row["gpt_weights_path"] == before_row["gpt_weights_path"]
        assert after_bad_row["sovits_weights_path"] == before_row["sovits_weights_path"]
        assert after_bad_row["system_prompt"] == before_row["system_prompt"]
        _assert_no_temp_trash()

        # Case 2: Simulated mid-import error after _place_packages.
        real_validate = cpi._validate_placed_packages

        def _boom(*args, **kwargs):
            raise cpi._ImportValidationError("simulated mid-import failure")

        monkeypatch.setattr(cpi, "_validate_placed_packages", _boom)
        v2_zip = _make_pack_zip(
            "light_alice",
            "轻包爱丽丝",
            system_prompt="中途失败人设",
            weights_included=False,
        )
        res_boom = await client.post(
            "/api/characters/import",
            params={"filename": "light_alice.zip", "overwrite": "1"},
            content=v2_zip,
        )
        monkeypatch.setattr(cpi, "_validate_placed_packages", real_validate)
        assert res_boom.status_code == 422, res_boom.text

        assert {p.relative_to(pack_dir).as_posix(): p.read_bytes() for p in pack_dir.rglob("*") if p.is_file()} == before_files
        after_boom_row = await _get_db_row(profile_id)
        assert after_boom_row["gpt_weights_path"] == before_row["gpt_weights_path"]
        assert after_boom_row["sovits_weights_path"] == before_row["sovits_weights_path"]
        assert after_boom_row["system_prompt"] == before_row["system_prompt"]
        voices = (await client.get("/api/voice/profiles")).json()["profiles"]
        assert next(p for p in voices if p["id"] == profile_id)["text_only"] is False
        _assert_no_temp_trash()


def test_keep_left_out_files_edge_cases(tmp_path: Path) -> None:
    # 1. Both sides missing id: own_weights must NOT be linked back.
    target_no_id = tmp_path / "no_id_target"
    backup_no_id = tmp_path / "no_id_backup"
    target_no_id.mkdir()
    backup_no_id.mkdir()
    (target_no_id / "manifest.json").write_text('{"name": "无ID"}', encoding="utf-8")
    (backup_no_id / "manifest.json").write_text('{"name": "无ID"}', encoding="utf-8")
    (backup_no_id / "gpt.ckpt").write_bytes(b"g")
    carried_no_id: set[Path] = set()
    cps._keep_left_out_files(
        target_no_id,
        backup_no_id,
        set(),
        carried_no_id,
        {"gpt_weights": "gpt.ckpt"},
    )
    assert not (target_no_id / "gpt.ckpt").exists()
    assert carried_no_id == set()

    # 2. Same id, null/empty/whitespace treated as undeclared, overlapping used_elsewhere excluded from carried.
    target = tmp_path / "target"
    backup = tmp_path / "backup"
    target.mkdir()
    backup.mkdir()
    (target / "manifest.json").write_text(
        json.dumps({"id": "alice", "name": "Alice", "gpt_weights": None, "sovits_weights": "   "}),
        encoding="utf-8",
    )
    (backup / "manifest.json").write_text(
        json.dumps({"id": "alice", "name": "Alice"}),
        encoding="utf-8",
    )
    (backup / "gpt.ckpt").write_bytes(b"g")
    (backup / "sovits.pth").write_bytes(b"s")
    (backup / "other.wav").write_bytes(b"o")
    carried: set[Path] = set()
    cps._keep_left_out_files(
        target,
        backup,
        {"gpt.ckpt", "other.wav"},
        carried,
        {"gpt_weights": "gpt.ckpt", "sovits_weights": "sovits.pth"},
    )
    assert (target / "gpt.ckpt").read_bytes() == b"g"
    assert (target / "sovits.pth").read_bytes() == b"s"
    assert (target / "other.wav").read_bytes() == b"o"
    assert carried == {(target / "other.wav").resolve()}

    # 3. Symlink in backup must not be carried over (skip if OS disallows symlink creation).
    sym_target = tmp_path / "sym_target"
    sym_backup = tmp_path / "sym_backup"
    outside = tmp_path / "outside.ckpt"
    outside.write_bytes(b"secret")
    sym_target.mkdir()
    sym_backup.mkdir()
    (sym_target / "manifest.json").write_text('{"id": "alice", "name": "Alice"}', encoding="utf-8")
    (sym_backup / "manifest.json").write_text('{"id": "alice", "name": "Alice"}', encoding="utf-8")
    try:
        os.symlink(outside, sym_backup / "gpt.ckpt")
    except OSError:
        return
    sym_carried: set[Path] = set()
    cps._keep_left_out_files(
        sym_target,
        sym_backup,
        set(),
        sym_carried,
        {"gpt_weights": "gpt.ckpt"},
    )
    assert not (sym_target / "gpt.ckpt").exists()
