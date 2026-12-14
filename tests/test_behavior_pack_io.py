"""Tests for Character Behavior Pack (behavior.json) packaging, archive import, rescan cache reload, and creator guide."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import tarfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app
from galgame2voice.schemas.character_behavior import MAX_BEHAVIOR_BYTES, CharacterBehaviorConfig
from galgame2voice.services.affection_service import AffectionService
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR,
    clear_behavior_config_cache,
    load_character_behavior,
    resolve_character_behavior,
)
from galgame2voice.services.character_manager import CharacterManager
from scripts.tools.character_packager import cmd_install, cmd_pack, cmd_validate
from tests.helpers.audio import make_test_wav_bytes, write_test_wav

BASE_URL = "http://127.0.0.1:8080"
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _sample_behavior(keyword: str = "海边晚霞", delta: int = 4, reason: str = "seaside_theme") -> dict:
    return {
        "version": "1.0",
        "inherit_default_compliments": True,
        "base_turn_points": 1,
        "max_turn_points": 10,
        "min_turn_points": -8,
        "positive_keywords": [
            {"id": "pref_1", "keywords": [keyword], "delta": delta, "reason": reason, "cooldown_turns": 1}
        ],
        "negative_keywords": [
            {"id": "neg_1", "keywords": ["真无聊"], "delta": -3, "reason": "bored"}
        ],
        "easter_eggs": [
            {
                "id": "egg_bookmark",
                "title": "押花书签",
                "triggers": ["押花书签"],
                "bonus_delta": 2,
                "emotion": "shy",
                "min_level": 1,
            }
        ],
        "relationship_stages": [
            {"min_score": 0, "title": "海风初遇", "prompt_guidance": "温和礼貌"},
            {"min_score": 30, "title": "堤岸同行", "prompt_guidance": "自然亲近"},
        ],
        "milestones": [
            {"id": "ms_1", "level": 2, "title": "黄昏散步", "prompt_unlock": "允许邀请一起看海"}
        ],
    }


def _create_pack_dir(
    root: Path,
    folder_name: str = "shiori",
    *,
    char_id: str = "shiori",
    name: str = "澄川栞",
    behavior_filename: str = "behavior.json",
    behavior_content: dict | str | bytes | None = None,
) -> Path:
    pack_dir = root / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    write_test_wav(pack_dir / "refs" / "gentle.wav", duration_sec=4.0, sample_rate=8000, amplitude=1)
    manifest = {
        "id": char_id,
        "name": name,
        "system_prompt": f"你是{name}。",
        "emotions": {
            "gentle": {"audio": "refs/gentle.wav", "text": "こんにちは。", "lang": "ja"},
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if behavior_content is not None:
        target = pack_dir / behavior_filename
        if isinstance(behavior_content, bytes):
            target.write_bytes(behavior_content)
        elif isinstance(behavior_content, str):
            target.write_text(behavior_content, encoding="utf-8")
        else:
            target.write_text(json.dumps(behavior_content, ensure_ascii=False), encoding="utf-8")
    return pack_dir


def _build_archive(fmt: str, entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    if fmt == "zip":
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path, content in entries.items():
                zf.writestr(path, content)
    else:
        with tarfile.open(fileobj=buf, mode="w", format=tarfile.USTAR_FORMAT) as tf:
            for path, content in entries.items():
                info = tarfile.TarInfo(name=path)
                info.size = len(content)
                info.mode = 0o644
                tf.addfile(info, io.BytesIO(content))
    return buf.getvalue()


def _make_import_package(
    fmt: str,
    pkg_id: str,
    name: str,
    *,
    prefix: str = "",
    valid_manifest: bool = True,
    behavior_filename: str | None = "behavior.json",
    behavior_content: dict | str | bytes | None = None,
    extra_entries: dict[str, bytes] | None = None,
) -> bytes:
    manifest: dict[str, object] = {
        "id": pkg_id,
        "name": name,
        "system_prompt": f"你是{name}。",
    }
    entries: dict[str, bytes] = {}
    if valid_manifest:
        manifest.update(
            {
                "gpt_weights": "gpt.ckpt",
                "sovits_weights": "sovits.pth",
                "emotions": {
                    "gentle": {
                        "audio": "refs/gentle.wav",
                        "text": f"{name}の声。",
                        "lang": "ja",
                    }
                },
            }
        )
        entries[f"{prefix}refs/gentle.wav"] = make_test_wav_bytes(duration_sec=4.0, sample_rate=8000, amplitude=1)
        entries[f"{prefix}gpt.ckpt"] = b"g" * 512
        entries[f"{prefix}sovits.pth"] = b"s" * 512
    entries[f"{prefix}manifest.json"] = json.dumps(manifest, ensure_ascii=False).encode("utf-8")

    if behavior_content is not None and behavior_filename:
        if isinstance(behavior_content, bytes):
            raw_behavior = behavior_content
        elif isinstance(behavior_content, str):
            raw_behavior = behavior_content.encode("utf-8")
        else:
            raw_behavior = json.dumps(behavior_content, ensure_ascii=False).encode("utf-8")
        entries[f"{prefix}{behavior_filename}"] = raw_behavior

    if extra_entries:
        entries.update(extra_entries)
    return _build_archive(fmt, entries)


@pytest.fixture
async def import_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_config_cache()
    await init_db()
    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        async def post(content: bytes, filename: str = "pkg.zip", overwrite: bool = False):
            params: dict[str, str] = {"filename": filename}
            if overwrite:
                params["overwrite"] = "1"
            return await client.post("/api/characters/import", params=params, content=content)

        yield SimpleNamespace(root=tmp_path, client=client, post=post)
    CharacterManager.reset_instance()
    clear_behavior_config_cache()


class TestCharacterPackagerBehaviorSupport:
    def test_validate_pack_and_install_include_valid_behavior_json(self, tmp_path: Path, capsys):
        pkg = _create_pack_dir(tmp_path / "src", "shiori", behavior_content=_sample_behavior())
        assert cmd_validate(pkg) == 0
        out = capsys.readouterr().out
        assert "behavior.json" in out
        assert "正向 1" in out

        out_zip = tmp_path / "dist" / "shiori.zip"
        assert cmd_pack(pkg, out_zip) == 0
        with zipfile.ZipFile(out_zip, "r") as zf:
            names = sorted(zf.namelist())
        assert "behavior.json" in names
        assert "manifest.json" in names

        install_root = tmp_path / "characters"
        assert cmd_install(out_zip, install_root) == 0
        installed_dir = install_root / "澄川栞"
        assert (installed_dir / "behavior.json").is_file()
        loaded = load_character_behavior(installed_dir)
        assert loaded is not None
        assert loaded.positive_keywords[0].keywords == ["海边晚霞"]
        assert loaded.easter_eggs[0].id == "egg_bookmark"

    def test_pack_and_install_canonicalize_case_variant_behavior_filename(self, tmp_path: Path):
        pkg = _create_pack_dir(
            tmp_path / "src",
            "shiori_case",
            behavior_filename="Behavior.json",
            behavior_content=_sample_behavior(),
        )
        out_zip = tmp_path / "dist" / "shiori_case.zip"
        assert cmd_pack(pkg, out_zip) == 0
        with zipfile.ZipFile(out_zip, "r") as zf:
            assert "behavior.json" in zf.namelist()
            assert "Behavior.json" not in zf.namelist()

        install_root = tmp_path / "characters"
        assert cmd_install(out_zip, install_root) == 0
        assert (install_root / "澄川栞" / "behavior.json").is_file()

    @pytest.mark.parametrize(
        "bad_payload,expected_hint",
        [
            ("{broken json", "不是有效的 JSON"),
            (json.dumps(["not", "an", "object"]), "根节点必须是 JSON 对象"),
            (json.dumps({"positive_keywords": [{"keywords": ["甜点"], "delta": -2}]}), "positive_keywords.0.delta"),
            (json.dumps({"easter_eggs": [{"id": "dup", "triggers": ["a"]}, {"id": "dup", "triggers": ["b"]}]}), "duplicate"),
            ("{" + (" " * (MAX_BEHAVIOR_BYTES + 32)) + "}", "超过大小上限"),
        ],
        ids=["broken_json", "non_object_root", "negative_positive_delta", "duplicate_egg_id", "oversized"],
    )
    def test_validate_and_pack_reject_malformed_behavior_json(
        self, tmp_path: Path, capsys, bad_payload: str, expected_hint: str
    ):
        pkg = _create_pack_dir(tmp_path / "src", "bad_pkg", behavior_content=bad_payload)
        assert cmd_validate(pkg) == 1
        err = capsys.readouterr().err
        assert "behavior.json" in err
        assert expected_hint in err

        out_zip = tmp_path / "dist" / "bad.zip"
        assert cmd_pack(pkg, out_zip) == 1
        assert not out_zip.exists()

    def test_pack_force_warns_and_install_without_force_rejects_malformed_behavior(self, tmp_path: Path, capsys):
        pkg = _create_pack_dir(tmp_path / "src", "force_pkg", behavior_content="{bad")
        out_zip = tmp_path / "dist" / "forced.zip"
        assert cmd_pack(pkg, out_zip, force=True) == 0
        assert "[WARN]" in capsys.readouterr().err
        assert out_zip.is_file()

        install_root = tmp_path / "characters"
        assert cmd_install(out_zip, install_root, force=False) == 1
        assert "behavior.json" in capsys.readouterr().err
        assert not (install_root / "澄川栞").exists()

    def test_ambiguous_case_variant_behavior_files_are_rejected_and_not_packed(
        self, tmp_path: Path, monkeypatch, capsys
    ):
        from galgame2voice.services import character_behavior as cb_mod

        pkg = _create_pack_dir(tmp_path / "src", "ambiguous_pkg", behavior_content="{broken")
        # Simulate a case-sensitive filesystem (e.g. Linux) containing both Behavior.json and BEHAVIOR.JSON.
        monkeypatch.setattr(cb_mod, "_match_path_ignoring_case", lambda _base, _rel: (None, True))

        cfg, bpath, err = cb_mod.validate_behavior_file(pkg)
        assert cfg is None and bpath is None
        assert err is not None and "大小写" in err

        assert cmd_validate(pkg) == 1
        assert "大小写" in capsys.readouterr().err

        out_zip = tmp_path / "dist" / "ambiguous.zip"
        assert cmd_pack(pkg, out_zip) == 1
        assert not out_zip.exists()


class TestBehaviorPackArchiveImport:
    @pytest.mark.parametrize("fmt", ["zip", "tar"])
    async def test_import_valid_behavior_json_extracts_and_activates_immediately(self, import_env, fmt: str):
        payload = _make_import_package(
            fmt,
            "shiori",
            "澄川栞",
            prefix="shiori/",
            behavior_content=_sample_behavior("海风诗集", delta=5, reason="poetry_lover"),
        )
        res = await import_env.post(payload, f"shiori.{fmt}")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["status"] == "ok"
        assert body["catalog_warning"] is None
        assert body["behavior_warnings"] == []
        assert body["imported"][0]["has_behavior"] is True

        installed_behavior = import_env.root / "characters" / "shiori" / "behavior.json"
        assert installed_behavior.is_file()

        cfg = resolve_character_behavior("澄川栞")
        assert cfg.positive_keywords[0].reason == "poetry_lover"
        svc = AffectionService(":memory:")
        pts, reasons = svc.calculate_turn_points("今天一起读海风诗集吧", character_name="澄川栞")
        assert pts == 1 + 5
        assert "poetry_lover" in reasons

    async def test_import_case_variant_behavior_filename_canonicalizes_to_lowercase(self, import_env):
        payload = _make_import_package(
            "zip",
            "shiori_upper",
            "澄川栞",
            prefix="shiori_upper/",
            behavior_filename="Behavior.json",
            behavior_content=_sample_behavior("防波堤"),
        )
        res = await import_env.post(payload, "shiori_upper.zip")
        assert res.status_code == 200, res.text
        assert res.json()["imported"][0]["has_behavior"] is True

        installed_dir = import_env.root / "characters" / "shiori_upper"
        entries = [entry.name for entry in installed_dir.iterdir()]
        assert "behavior.json" in entries
        cfg = load_character_behavior(installed_dir)
        assert cfg is not None and cfg.positive_keywords[0].keywords == ["防波堤"]

    @pytest.mark.parametrize(
        "bad_behavior",
        [
            "{not valid json",
            json.dumps({"positive_keywords": [{"keywords": ["甜点"], "delta": 99}]}),
            json.dumps({"relationship_stages": [{"min_score": 20, "title": "NoBase", "prompt_guidance": "x"}]}),
            b"{" + (b" " * (MAX_BEHAVIOR_BYTES + 64)) + b"}",
        ],
        ids=["malformed_json", "delta_out_of_range", "missing_base_stage", "oversized"],
    )
    async def test_import_invalid_or_oversized_behavior_skips_with_nonfatal_warning(
        self, import_env, caplog, bad_behavior
    ):
        payload = _make_import_package(
            "zip",
            "shiori_warn",
            "澄川栞",
            prefix="shiori_warn/",
            behavior_content=bad_behavior,
        )
        with caplog.at_level(logging.WARNING, logger="galgame2voice.services.character_package_import"):
            res = await import_env.post(payload, "shiori_warn.zip")

        assert res.status_code == 200, res.text
        body = res.json()
        assert body["imported"][0]["name"] == "澄川栞"
        assert body["imported"][0]["has_behavior"] is False
        assert len(body["behavior_warnings"]) == 1
        assert "behavior.json" in body["behavior_warnings"][0]
        assert body["catalog_warning"] and "behavior.json" in body["catalog_warning"]
        assert not (import_env.root / "characters" / "shiori_warn" / "behavior.json").exists()
        assert resolve_character_behavior("澄川栞") == GENERIC_DEFAULT_BEHAVIOR
        assert any("behavior.json" in rec.message for rec in caplog.records)

    async def test_import_overwrite_and_rollback_refresh_behavior_cache(self, import_env):
        v1 = _make_import_package("zip", "shiori", "澄川栞", prefix="shiori/", behavior_content=_sample_behavior("旧词", delta=2, reason="v1_rule"))
        assert (await import_env.post(v1, "shiori.zip")).status_code == 200
        assert resolve_character_behavior("澄川栞").positive_keywords[0].reason == "v1_rule"

        # Failed overwrite (invalid manifest) rolls back cleanly and preserves v1 behavior.json
        broken = _make_import_package(
            "zip",
            "shiori",
            "澄川栞",
            prefix="shiori/",
            valid_manifest=False,
            behavior_content=_sample_behavior("坏包词", delta=6, reason="broken_rule"),
        )
        assert (await import_env.post(broken, "shiori.zip", overwrite=True)).status_code == 422
        assert resolve_character_behavior("澄川栞").positive_keywords[0].reason == "v1_rule"

        # Valid overwrite updates behavior.json and immediately invalidates cache
        v2 = _make_import_package("zip", "shiori", "澄川栞", prefix="shiori/", behavior_content=_sample_behavior("新词", delta=6, reason="v2_rule"))
        assert (await import_env.post(v2, "shiori.zip", overwrite=True)).status_code == 200
        assert resolve_character_behavior("澄川栞").positive_keywords[0].reason == "v2_rule"

        # Overwrite without behavior.json removes old behavior and clears cache
        v3 = _make_import_package("zip", "shiori", "澄川栞", prefix="shiori/", behavior_content=None)
        res_v3 = await import_env.post(v3, "shiori.zip", overwrite=True)
        assert res_v3.status_code == 200
        assert res_v3.json()["imported"][0]["has_behavior"] is False
        assert not (import_env.root / "characters" / "shiori" / "behavior.json").exists()
        assert resolve_character_behavior("澄川栞") == GENERIC_DEFAULT_BEHAVIOR

    async def test_import_rejects_behavior_path_traversal_and_symlinks(self, import_env):
        traversal = _make_import_package(
            "zip",
            "evil",
            "恶意包",
            prefix="evil/",
            extra_entries={"../behavior.json": b"{}"},
        )
        assert (await import_env.post(traversal, "evil.zip")).status_code == 400
        assert not (import_env.root / "behavior.json").exists()

        sym_buf = io.BytesIO()
        with zipfile.ZipFile(sym_buf, "w") as zf:
            zi = zipfile.ZipInfo("evil/behavior.json")
            zi.create_system = 3
            zi.external_attr = 0o120777 << 16
            zf.writestr(zi, "../secret.json")
        assert (await import_env.post(sym_buf.getvalue(), "sym.zip")).status_code == 400

    async def test_import_skips_ambiguous_case_variant_behavior_files_with_warning(
        self, import_env, monkeypatch
    ):
        from galgame2voice.services import character_behavior as cb_mod

        payload = _make_import_package(
            "zip",
            "shiori_ambig",
            "澄川栞",
            prefix="shiori_ambig/",
            behavior_filename="Behavior.json",
            behavior_content=_sample_behavior(),
        )
        monkeypatch.setattr(cb_mod, "_match_path_ignoring_case", lambda _base, _rel: (None, True))

        res = await import_env.post(payload, "shiori_ambig.zip")
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["imported"][0]["has_behavior"] is False
        assert len(body["behavior_warnings"]) == 1
        assert "大小写" in body["behavior_warnings"][0]
        assert not (import_env.root / "characters" / "shiori_ambig" / "behavior.json").exists()


class TestCharacterManagerRescanClearsBehaviorCache:
    async def test_rescan_clears_behavior_cache_even_when_mtime_and_size_match(self, import_env):
        pack_dir = _create_pack_dir(
            import_env.root / "characters",
            "shiori",
            behavior_content={"positive_keywords": [{"keyword": "红茶", "delta": 2, "reason": "rule_a"}]},
        )
        res = await import_env.client.post("/api/characters/rescan")
        assert res.status_code == 200, res.text
        assert resolve_character_behavior("澄川栞").positive_keywords[0].reason == "rule_a"

        # Rewrite behavior.json with identical byte size and restored mtime_ns so an mtime-only
        # cache would return stale data unless CharacterManager clears the behavior cache on rescan.
        behavior_path = pack_dir / "behavior.json"
        orig_stat = behavior_path.stat()
        updated_text = json.dumps(
            {"positive_keywords": [{"keyword": "绿茶", "delta": 5, "reason": "rule_b"}]},
            ensure_ascii=False,
        )
        assert len(updated_text.encode("utf-8")) == orig_stat.st_size
        behavior_path.write_text(updated_text, encoding="utf-8")
        os.utime(behavior_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns))

        # Still cached before rescan
        assert resolve_character_behavior("澄川栞").positive_keywords[0].reason == "rule_a"

        # Rescan clears cache -> updated rule takes effect immediately
        res2 = await import_env.client.post("/api/characters/rescan")
        assert res2.status_code == 200, res2.text
        reloaded = resolve_character_behavior("澄川栞")
        assert reloaded.positive_keywords[0].reason == "rule_b"
        assert reloaded.positive_keywords[0].delta == 5


class TestCreatorGuideDoc:
    def test_creator_guide_exists_and_example_json_validates(self):
        guide_path = PROJECT_ROOT / "docs" / "guides" / "character-behavior-pack.md"
        assert guide_path.is_file()
        text = guide_path.read_text(encoding="utf-8")
        for required_term in (
            "positive_keywords",
            "negative_keywords",
            "easter_eggs",
            "relationship_stages",
            "milestones",
            "512 KiB",
            "澄川 栞",
            "character_packager.py",
        ):
            assert required_term in text, f"Missing '{required_term}' in creator guide"

        json_blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
        assert json_blocks, "Creator guide must include a copy-paste JSON example"
        parsed = json.loads(json_blocks[0])
        cfg = CharacterBehaviorConfig.model_validate(parsed)
        assert cfg.positive_keywords
        assert cfg.negative_keywords
        assert cfg.easter_eggs
        assert cfg.relationship_stages and cfg.relationship_stages[0].min_score == 0
        assert cfg.milestones
