"""Tests for Character Behavior Pack read/save/reset helpers and /api/characters/{id}/behavior REST API."""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import struct
from types import SimpleNamespace
import wave

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_database_path, init_db
from galgame2voice.main import create_app
from galgame2voice.schemas.character_behavior import MAX_BEHAVIOR_BYTES, CharacterBehaviorConfig
from galgame2voice.services import character_behavior as cb_mod
from galgame2voice.services.character_behavior import (
    GENERIC_DEFAULT_BEHAVIOR,
    NATSUME_BUILTIN_BEHAVIOR,
    clear_behavior_cache,
    inspect_character_behavior,
    reset_character_behavior,
    resolve_character_behavior,
    save_character_behavior,
)
from galgame2voice.services.character_manager import CharacterManager

BASE_URL = "http://127.0.0.1:8080"


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", 0) * n_frames)


def _create_pack(
    chars_dir: Path,
    folder_name: str,
    *,
    char_id: str,
    name: str,
    aliases: list[str] | None = None,
    behavior_filename: str = "behavior.json",
    behavior_content: dict | str | bytes | None = None,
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
                "text": "こんにちは、今日はいい天気ですね。",
                "lang": "ja",
            }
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


def _sample_behavior_dict(keyword: str = "海边晚霞", delta: int = 4, reason: str = "seaside") -> dict:
    return {
        "version": "1.0",
        "inherit_default_compliments": True,
        "base_turn_points": 1,
        "max_turn_points": 12,
        "min_turn_points": -8,
        "positive_keywords": [
            {
                "id": "pos_seaside",
                "keywords": [keyword],
                "delta": delta,
                "reason": reason,
                "check_teasing": False,
                "cooldown_turns": 1,
                "daily_cap": 10,
            }
        ],
        "negative_keywords": [
            {
                "id": "neg_cold",
                "keywords": ["真无聊"],
                "delta": -3,
                "reason": "cold_words",
                "respect_negation": True,
                "cooldown_turns": 0,
                "daily_cap": None,
            }
        ],
        "easter_eggs": [
            {
                "id": "egg_bookmark",
                "title": "押花书签",
                "triggers": ["押花书签"],
                "bonus_delta": 2,
                "one_time_bonus": True,
                "emotion": "shy",
                "min_level": 1,
                "min_score": None,
                "reaction_hint": "轻声笑起来",
                "unlock_note": "解锁了书签彩蛋",
                "chinese": "",
                "japanese": "",
            }
        ],
        "relationship_stages": [
            {"min_score": 0, "title": "海风初遇", "level_name": None, "prompt_guidance": "礼貌温和"},
            {"min_score": 30, "title": "堤岸同行", "level_name": "亲密同伴", "prompt_guidance": "自然亲近"},
        ],
        "milestones": [
            {
                "id": "ms_walk",
                "level": 2,
                "min_score": 25,
                "title": "黄昏散步",
                "prompt_unlock": "允许主动邀请散步",
                "chinese": "",
                "japanese": "",
                "emotion": "gentle",
            }
        ],
        "story_events": [
            {
                "id": "ev_sunset",
                "title": "防波堤的晚霞",
                "min_level": 1,
                "max_level": 5,
                "keywords": ["晚霞"],
                "scene": "seaside_sunset",
                "prompt_hint": "聊起海风与押花书签",
                "once": True,
            }
        ],
    }


def _make_oversized_valid_behavior_dict() -> dict:
    """Constructs a schema-valid CharacterBehaviorConfig whose serialized JSON exceeds 512 KiB."""
    rules = []
    for idx in range(95):
        kws = [f"超长专属词_{idx:02d}_{k:02d}_" + ("栞" * 40) for k in range(45)]
        rules.append({"id": f"big_{idx}", "keywords": kws, "delta": 2, "reason": "bulk"})
    payload = {"version": "1.0", "positive_keywords": rules}
    cfg = CharacterBehaviorConfig.model_validate(payload)
    serialized = json.dumps(cfg.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n"
    assert len(serialized.encode("utf-8")) > MAX_BEHAVIOR_BYTES
    return payload


def _try_symlink(link_path: Path, target_path: Path) -> bool:
    try:
        os.symlink(target_path, link_path)
        return True
    except (OSError, NotImplementedError):
        return False


@pytest.fixture
async def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    clear_behavior_cache()

    chars_dir = tmp_path / "characters"
    shiori_dir = _create_pack(
        chars_dir,
        "shiori",
        char_id="shiori",
        name="澄川 栞",
        aliases=["小栞"],
        behavior_content=_sample_behavior_dict(),
    )
    natsume_dir = _create_pack(
        chars_dir,
        "natsume",
        char_id="natsume",
        name="四季夏目",
    )
    alice_dir = _create_pack(
        chars_dir,
        "alice",
        char_id="alice",
        name="爱丽丝",
    )
    broken_dir = _create_pack(
        chars_dir,
        "broken",
        char_id="broken",
        name="坏包角色",
        behavior_content="{not valid json",
    )

    await init_db()
    mgr = CharacterManager.get_instance(chars_dir)
    mgr.discover_characters()

    db_path = get_database_path()
    with closing(sqlite3.connect(db_path)) as conn, conn:
        rows = [
            (1, "澄川 栞", 1),
            (2, "四季夏目", 0),
            (3, "爱丽丝", 0),
            (4, "坏包角色", 0),
            (5, "自定义纯音色", 0),
            (6, "小栞", 0),  # lookalike custom voice matching alias of shiori while 澄川 栞 exists
        ]
        for pid, name, is_default in rows:
            conn.execute(
                "INSERT INTO voice_profiles (id, name, gpt_weights_path, sovits_weights_path, ref_audio_path, "
                "prompt_text, is_default) VALUES (?, ?, 'a.ckpt', 'a.pth', 'a.wav', 'テスト', ?);",
                (pid, name, is_default),
            )

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        yield SimpleNamespace(
            root=tmp_path,
            client=client,
            shiori_dir=shiori_dir,
            natsume_dir=natsume_dir,
            alice_dir=alice_dir,
            broken_dir=broken_dir,
        )

    CharacterManager.reset_instance()
    clear_behavior_cache()
    get_settings.cache_clear()


class TestCharacterBehaviorHelpers:
    def test_inspect_sources_and_warning_fallbacks(self, tmp_path: Path):
        valid_dir = tmp_path / "valid_pack"
        valid_dir.mkdir()
        (valid_dir / "behavior.json").write_text(
            json.dumps(_sample_behavior_dict("防波堤", delta=5)),
            encoding="utf-8",
        )
        cfg, source, warning = inspect_character_behavior("澄川 栞", pack_dir=valid_dir)
        assert source == "pack"
        assert warning is None
        assert cfg.positive_keywords[0].keywords == ["防波堤"]

        empty_dir = tmp_path / "empty_pack"
        empty_dir.mkdir()
        cfg_n, src_n, warn_n = inspect_character_behavior("四季夏目", pack_dir=empty_dir)
        assert (cfg_n, src_n, warn_n) == (NATSUME_BUILTIN_BEHAVIOR, "builtin_natsume", None)

        cfg_none, src_none, warn_none = inspect_character_behavior(None, pack_dir=empty_dir)
        assert (cfg_none, src_none, warn_none) == (GENERIC_DEFAULT_BEHAVIOR, "default", None)

        cfg_legacy_none, src_legacy_none, warn_legacy_none = inspect_character_behavior(None)
        assert (cfg_legacy_none, src_legacy_none, warn_legacy_none) == (
            NATSUME_BUILTIN_BEHAVIOR,
            "builtin_natsume",
            None,
        )

        # Invalid schema in a Natsume pack must still fall back to GENERIC_DEFAULT_BEHAVIOR with warning.
        bad_dir = tmp_path / "bad_natsume"
        bad_dir.mkdir()
        (bad_dir / "behavior.json").write_text(
            json.dumps({"positive_keywords": [{"keywords": ["甜点"], "delta": -4}]}),
            encoding="utf-8",
        )
        cfg_b, src_b, warn_b = inspect_character_behavior("四季夏目", pack_dir=bad_dir)
        assert cfg_b == GENERIC_DEFAULT_BEHAVIOR
        assert src_b == "default"
        assert warn_b is not None and "positive_keywords.0.delta" in warn_b

        # Oversized file produces a concise Chinese warning.
        huge_dir = tmp_path / "huge_pack"
        huge_dir.mkdir()
        (huge_dir / "behavior.json").write_text("{" + (" " * (MAX_BEHAVIOR_BYTES + 32)) + "}", encoding="utf-8")
        cfg_h, src_h, warn_h = inspect_character_behavior("爱丽丝", pack_dir=huge_dir)
        assert cfg_h == GENERIC_DEFAULT_BEHAVIOR
        assert src_h == "default"
        assert warn_h is not None and "512 KiB" in warn_h

    def test_save_atomic_canonical_case_and_cache_invalidation(self, tmp_path: Path):
        pack_dir = tmp_path / "case_pack"
        pack_dir.mkdir()
        (pack_dir / "Behavior.json").write_text(
            json.dumps({"positive_keywords": [{"keywords": ["旧词"], "delta": 2}]}),
            encoding="utf-8",
        )
        assert resolve_character_behavior("澄川 栞", pack_dir=pack_dir).positive_keywords[0].keywords == ["旧词"]

        new_cfg = CharacterBehaviorConfig.model_validate(_sample_behavior_dict("新海风", delta=6))
        written = save_character_behavior(pack_dir, new_cfg)
        assert written == pack_dir.resolve() / "behavior.json"
        assert written.is_file()

        entries = [p.name for p in pack_dir.iterdir()]
        assert entries == ["behavior.json"]
        assert written.read_text(encoding="utf-8").endswith("\n")

        # Cache cleared immediately so resolve_character_behavior sees new config.
        resolved = resolve_character_behavior("澄川 栞", pack_dir=pack_dir)
        assert resolved.positive_keywords[0].keywords == ["新海风"]
        assert resolved.positive_keywords[0].delta == 6

    def test_save_cleans_up_temp_file_on_replace_failure(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        pack_dir = tmp_path / "fail_replace"
        pack_dir.mkdir()
        cfg = CharacterBehaviorConfig.model_validate(_sample_behavior_dict())

        def _boom(_src, _dst):
            raise OSError("disk full")

        monkeypatch.setattr(cb_mod.os, "replace", _boom)
        with pytest.raises(OSError, match="disk full"):
            save_character_behavior(pack_dir, cfg)

        assert list(pack_dir.iterdir()) == []

    def test_save_and_reset_reject_symlink_escape_directory_and_ambiguous(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        pack_dir = tmp_path / "sec_pack"
        pack_dir.mkdir()
        outside = tmp_path / "secret.json"
        outside.write_text('{"keep": true}', encoding="utf-8")
        cfg = CharacterBehaviorConfig.model_validate(_sample_behavior_dict())

        # Directory named behavior.json rejected
        dir_pack = tmp_path / "dir_pack"
        dir_pack.mkdir()
        (dir_pack / "behavior.json").mkdir()
        with pytest.raises(ValueError, match="普通文件"):
            save_character_behavior(dir_pack, cfg)
        with pytest.raises(ValueError, match="普通文件"):
            reset_character_behavior(dir_pack)

        # Real symlink test if OS allows symlinks; otherwise verify via monkeypatched is_symlink
        symlink_path = pack_dir / "behavior.json"
        if _try_symlink(symlink_path, outside):
            cfg_i, src_i, warn_i = inspect_character_behavior("爱丽丝", pack_dir=pack_dir)
            assert cfg_i == GENERIC_DEFAULT_BEHAVIOR and src_i == "default"
            assert warn_i is not None and "符号链接" in warn_i
            with pytest.raises(ValueError, match="符号链接"):
                save_character_behavior(pack_dir, cfg)
            with pytest.raises(ValueError, match="符号链接"):
                reset_character_behavior(pack_dir)
            assert outside.read_text(encoding="utf-8") == '{"keep": true}'
            assert symlink_path.is_symlink()
        else:
            symlink_path.write_text("{}", encoding="utf-8")
            orig_is_symlink = Path.is_symlink

            def _fake_symlink(self: Path) -> bool:
                if self.name.lower() == "behavior.json" and self.parent == pack_dir.resolve():
                    return True
                return orig_is_symlink(self)

            monkeypatch.setattr(Path, "is_symlink", _fake_symlink)
            with pytest.raises(ValueError, match="符号链接"):
                save_character_behavior(pack_dir, cfg)
            with pytest.raises(ValueError, match="符号链接"):
                reset_character_behavior(pack_dir)
            monkeypatch.undo()
            symlink_path.unlink()

        # Path escape check (resolved target outside pack_root)
        escape_pack = tmp_path / "escape_pack"
        escape_pack.mkdir()
        escape_file = escape_pack / "behavior.json"
        escape_file.write_text("{}", encoding="utf-8")
        orig_resolve = Path.resolve

        def _fake_resolve(self: Path, *args, **kwargs) -> Path:
            if self.name.lower() == "behavior.json" and self.parent == orig_resolve(escape_pack):
                return orig_resolve(outside)
            return orig_resolve(self, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", _fake_resolve)
        with pytest.raises(ValueError, match="超出角色包目录边界"):
            save_character_behavior(escape_pack, cfg)
        with pytest.raises(ValueError, match="超出角色包目录边界"):
            reset_character_behavior(escape_pack)
        monkeypatch.undo()

        # Ambiguous case variants rejected
        monkeypatch.setattr(cb_mod, "_match_path_ignoring_case", lambda _base, _rel: (None, True))
        with pytest.raises(ValueError, match="大小写"):
            save_character_behavior(pack_dir, cfg)
        with pytest.raises(ValueError, match="大小写"):
            reset_character_behavior(pack_dir)

    def test_save_rejects_oversized_and_missing_dir(self, tmp_path: Path):
        cfg = CharacterBehaviorConfig.model_validate(_make_oversized_valid_behavior_dict())
        pack_dir = tmp_path / "oversize_pack"
        pack_dir.mkdir()
        with pytest.raises(ValueError, match="512 KiB"):
            save_character_behavior(pack_dir, cfg)
        assert not (pack_dir / "behavior.json").exists()

        with pytest.raises(ValueError, match="不存在"):
            save_character_behavior(tmp_path / "does_not_exist", GENERIC_DEFAULT_BEHAVIOR)
        with pytest.raises(ValueError, match="不存在"):
            reset_character_behavior(tmp_path / "does_not_exist")

    def test_reset_removes_case_variant_and_is_idempotent(self, tmp_path: Path):
        pack_dir = tmp_path / "reset_pack"
        pack_dir.mkdir()
        (pack_dir / "Behavior.json").write_text(json.dumps(_sample_behavior_dict()), encoding="utf-8")

        assert reset_character_behavior(pack_dir) is True
        assert list(pack_dir.iterdir()) == []
        assert reset_character_behavior(pack_dir) is False


class TestCharacterBehaviorRestApi:
    async def test_get_behavior_covers_pack_natsume_default_corrupted_custom_lookalike_and_404(self, api_env):
        # 1. Pack with valid behavior.json -> source="pack"
        res_pack = await api_env.client.get("/api/characters/1/behavior")
        assert res_pack.status_code == 200
        body_pack = res_pack.json()
        assert body_pack["character_id"] == 1
        assert body_pack["character_name"] == "澄川 栞"
        assert body_pack["source"] == "pack"
        assert body_pack["has_pack_folder"] is True
        assert body_pack["writable"] is True
        assert body_pack["validation_warning"] is None
        assert body_pack["config"]["positive_keywords"][0]["keywords"] == ["海边晚霞"]
        assert body_pack["config"]["story_events"][0]["id"] == "ev_sunset"

        # 2. Legacy Natsume pack without behavior.json -> source="builtin_natsume"
        res_natsume = await api_env.client.get("/api/characters/2/behavior")
        assert res_natsume.status_code == 200
        body_natsume = res_natsume.json()
        assert body_natsume["source"] == "builtin_natsume"
        assert body_natsume["has_pack_folder"] is True
        assert body_natsume["writable"] is True
        assert body_natsume["validation_warning"] is None
        assert body_natsume["config"] == NATSUME_BUILTIN_BEHAVIOR.model_dump(mode="json")

        # 3. Generic pack without behavior.json -> source="default"
        res_default = await api_env.client.get("/api/characters/3/behavior")
        assert res_default.status_code == 200
        body_default = res_default.json()
        assert body_default["source"] == "default"
        assert body_default["has_pack_folder"] is True
        assert body_default["writable"] is True
        assert body_default["validation_warning"] is None
        assert body_default["config"] == GENERIC_DEFAULT_BEHAVIOR.model_dump(mode="json")

        # 4. Pack with corrupted behavior.json -> source="default" + non-null Chinese warning
        res_broken = await api_env.client.get("/api/characters/4/behavior")
        assert res_broken.status_code == 200
        body_broken = res_broken.json()
        assert body_broken["source"] == "default"
        assert body_broken["has_pack_folder"] is True
        assert body_broken["writable"] is True
        assert body_broken["validation_warning"] is not None
        assert "JSON" in body_broken["validation_warning"]
        assert body_broken["config"] == GENERIC_DEFAULT_BEHAVIOR.model_dump(mode="json")

        # 5. Custom non-pack voice -> has_pack_folder=False, writable=False
        res_custom = await api_env.client.get("/api/characters/5/behavior")
        assert res_custom.status_code == 200
        body_custom = res_custom.json()
        assert body_custom["source"] == "default"
        assert body_custom["has_pack_folder"] is False
        assert body_custom["writable"] is False
        assert body_custom["validation_warning"] is None
        assert body_custom["config"] == GENERIC_DEFAULT_BEHAVIOR.model_dump(mode="json")

        # 6. Lookalike custom voice (alias of shiori while 澄川 栞 exists) -> non-pack, default
        res_lookalike = await api_env.client.get("/api/characters/6/behavior")
        assert res_lookalike.status_code == 200
        body_lookalike = res_lookalike.json()
        assert body_lookalike["source"] == "default"
        assert body_lookalike["has_pack_folder"] is False
        assert body_lookalike["writable"] is False
        assert body_lookalike["config"] == GENERIC_DEFAULT_BEHAVIOR.model_dump(mode="json")

        # 7. Invalid / unknown character IDs -> 404
        assert (await api_env.client.get("/api/characters/0/behavior")).status_code == 404
        assert (await api_env.client.get("/api/characters/-5/behavior")).status_code == 404
        assert (await api_env.client.get("/api/characters/9999/behavior")).status_code == 404

    async def test_put_behavior_saves_atomically_and_invalidates_cache_immediately(self, api_env):
        # Prime cache for 爱丽丝 (id=3) and 澄川 栞 (id=1)
        assert resolve_character_behavior("爱丽丝") == GENERIC_DEFAULT_BEHAVIOR
        assert resolve_character_behavior("澄川 栞").positive_keywords[0].keywords == ["海边晚霞"]

        payload = _sample_behavior_dict("草莓蛋糕", delta=5, reason="favorite_cake")
        res = await api_env.client.put("/api/characters/3/behavior", json=payload)
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["character_id"] == 3
        assert body["character_name"] == "爱丽丝"
        assert body["source"] == "pack"
        assert body["has_pack_folder"] is True
        assert body["writable"] is True
        assert body["validation_warning"] is None
        assert body["path"] == "behavior.json"
        assert body["config"]["positive_keywords"][0]["keywords"] == ["草莓蛋糕"]

        saved_file = api_env.alice_dir / "behavior.json"
        assert saved_file.is_file()
        assert not list(api_env.alice_dir.glob(".behavior.*.tmp"))

        # Subsequent GET and runtime resolver immediately reflect the saved config
        get_after = await api_env.client.get("/api/characters/3/behavior")
        assert get_after.status_code == 200
        assert get_after.json()["source"] == "pack"
        assert get_after.json()["config"]["positive_keywords"][0]["keywords"] == ["草莓蛋糕"]
        resolved = resolve_character_behavior("爱丽丝")
        assert resolved.positive_keywords[0].keywords == ["草莓蛋糕"]
        assert resolved.positive_keywords[0].delta == 5

        # Updating an existing behavior.json also invalidates cache immediately
        updated_payload = _sample_behavior_dict("潮汐诗集", delta=7, reason="updated_rule")
        res_upd = await api_env.client.put("/api/characters/1/behavior", json=updated_payload)
        assert res_upd.status_code == 200
        assert resolve_character_behavior("澄川 栞").positive_keywords[0].reason == "updated_rule"

        # Saving over a corrupted behavior.json repairs it cleanly
        res_repair = await api_env.client.put("/api/characters/4/behavior", json=payload)
        assert res_repair.status_code == 200
        get_repaired = await api_env.client.get("/api/characters/4/behavior")
        assert get_repaired.status_code == 200
        assert get_repaired.json()["source"] == "pack"
        assert get_repaired.json()["validation_warning"] is None

    async def test_put_behavior_rejects_non_pack_lookalike_404_invalid_oversized_symlink_and_oserror(
        self, api_env, monkeypatch: pytest.MonkeyPatch
    ):
        valid_payload = _sample_behavior_dict()

        # Non-pack custom voice -> 400
        res_custom = await api_env.client.put("/api/characters/5/behavior", json=valid_payload)
        assert res_custom.status_code == 400
        assert "未关联本地角色包" in res_custom.json()["detail"]

        # Lookalike custom voice -> 400 (must NOT overwrite 澄川 栞's behavior.json)
        orig_shiori = (api_env.shiori_dir / "behavior.json").read_text(encoding="utf-8")
        res_lookalike = await api_env.client.put(
            "/api/characters/6/behavior", json=_sample_behavior_dict("被篡改的词", delta=9)
        )
        assert res_lookalike.status_code == 400
        assert (api_env.shiori_dir / "behavior.json").read_text(encoding="utf-8") == orig_shiori

        # Invalid / unknown character_id -> 404
        assert (await api_env.client.put("/api/characters/0/behavior", json=valid_payload)).status_code == 404
        assert (await api_env.client.put("/api/characters/9999/behavior", json=valid_payload)).status_code == 404

        # Invalid Pydantic payloads -> 422
        invalid_payloads = [
            {"positive_keywords": [{"keywords": ["糖"], "delta": -1}]},
            {"positive_keywords": [{"keywords": ["糖"], "delta": True}]},
            {"positive_keywords": [{"keywords": [], "delta": 2}]},
            {"negative_keywords": [{"keywords": ["烦"], "delta": 3}]},
            {"easter_eggs": [{"id": "dup", "triggers": ["a"]}, {"id": "dup", "triggers": ["b"]}]},
            {"milestones": [{"id": "m1", "level": 1}, {"id": "m1", "level": 2}]},
            {"story_events": [
                {"id": "ev1", "title": "A", "prompt_hint": "h1"},
                {"id": "ev1", "title": "B", "prompt_hint": "h2"},
            ]},
            {"relationship_stages": [{"min_score": 20, "title": "NoBase", "prompt_guidance": "x"}]},
            {"min_turn_points": 5, "max_turn_points": 2},
        ]
        for bad in invalid_payloads:
            res_bad = await api_env.client.put("/api/characters/3/behavior", json=bad)
            assert res_bad.status_code == 422, f"Expected 422 for {bad}, got {res_bad.status_code}"

        # Oversized (> 512 KiB) valid payload -> 422
        oversized = _make_oversized_valid_behavior_dict()
        res_big = await api_env.client.put("/api/characters/3/behavior", json=oversized)
        assert res_big.status_code == 422
        assert "512 KiB" in res_big.json()["detail"]

        # Symlink target -> 422
        outside = api_env.root / "outside_put.json"
        outside.write_text('{"untouched": true}', encoding="utf-8")
        sym_path = api_env.alice_dir / "behavior.json"
        if _try_symlink(sym_path, outside):
            res_sym = await api_env.client.put("/api/characters/3/behavior", json=valid_payload)
            assert res_sym.status_code == 422
            assert "符号链接" in res_sym.json()["detail"]
            assert outside.read_text(encoding="utf-8") == '{"untouched": true}'
            sym_path.unlink()
        else:
            sym_path.write_text("{}", encoding="utf-8")
            orig_is_symlink = Path.is_symlink
            monkeypatch.setattr(
                Path,
                "is_symlink",
                lambda self: True if (self.name.lower() == "behavior.json" and self.parent == api_env.alice_dir.resolve()) else orig_is_symlink(self),
            )
            res_sym = await api_env.client.put("/api/characters/3/behavior", json=valid_payload)
            assert res_sym.status_code == 422
            assert "符号链接" in res_sym.json()["detail"]
            monkeypatch.undo()
            sym_path.unlink()

        # Filesystem OSError -> 500
        def _raise_oserror(_pack_dir, _cfg):
            raise PermissionError("read-only")

        monkeypatch.setattr("galgame2voice.routers.characters.save_character_behavior", _raise_oserror)
        res_500 = await api_env.client.put("/api/characters/3/behavior", json=valid_payload)
        assert res_500.status_code == 500
        assert "写入权限" in res_500.json()["detail"]

    async def test_delete_behavior_resets_to_fallback_and_handles_errors(
        self, api_env, monkeypatch: pytest.MonkeyPatch
    ):
        # 1. Generic pack with behavior.json -> DELETE removes file, clears cache, falls back to "default"
        assert resolve_character_behavior("澄川 栞").positive_keywords[0].keywords == ["海边晚霞"]
        res_del = await api_env.client.delete("/api/characters/1/behavior")
        assert res_del.status_code == 200
        body_del = res_del.json()
        assert body_del["character_id"] == 1
        assert body_del["character_name"] == "澄川 栞"
        assert body_del["removed"] is True
        assert body_del["source"] == "default"
        assert body_del["has_pack_folder"] is True
        assert body_del["writable"] is True
        assert body_del["validation_warning"] is None
        assert body_del["config"] == GENERIC_DEFAULT_BEHAVIOR.model_dump(mode="json")
        assert not (api_env.shiori_dir / "behavior.json").exists()
        assert resolve_character_behavior("澄川 栞") == GENERIC_DEFAULT_BEHAVIOR

        # 2. Idempotent second DELETE when already absent -> removed=False
        res_del2 = await api_env.client.delete("/api/characters/1/behavior")
        assert res_del2.status_code == 200
        assert res_del2.json()["removed"] is False
        assert res_del2.json()["source"] == "default"

        # 3. Legacy Natsume pack: save custom behavior -> DELETE falls back to "builtin_natsume"
        custom_natsume = _sample_behavior_dict("抹茶拿铁", delta=5, reason="matcha")
        assert (await api_env.client.put("/api/characters/2/behavior", json=custom_natsume)).status_code == 200
        assert resolve_character_behavior("四季夏目").positive_keywords[0].reason == "matcha"

        res_n_del = await api_env.client.delete("/api/characters/2/behavior")
        assert res_n_del.status_code == 200
        body_n = res_n_del.json()
        assert body_n["removed"] is True
        assert body_n["source"] == "builtin_natsume"
        assert body_n["validation_warning"] is None
        assert body_n["config"] == NATSUME_BUILTIN_BEHAVIOR.model_dump(mode="json")
        assert resolve_character_behavior("四季夏目") == NATSUME_BUILTIN_BEHAVIOR

        # 4. Non-pack custom voice & lookalike voice -> 400
        res_custom = await api_env.client.delete("/api/characters/5/behavior")
        assert res_custom.status_code == 400
        assert "未关联本地角色包" in res_custom.json()["detail"]

        res_lookalike = await api_env.client.delete("/api/characters/6/behavior")
        assert res_lookalike.status_code == 400

        # 5. Invalid / unknown character_id -> 404
        assert (await api_env.client.delete("/api/characters/0/behavior")).status_code == 404
        assert (await api_env.client.delete("/api/characters/9999/behavior")).status_code == 404

        # 6. Symlink rejection -> 422 (target and link untouched)
        outside = api_env.root / "outside_del.json"
        outside.write_text('{"keep": true}', encoding="utf-8")
        sym_path = api_env.alice_dir / "behavior.json"
        if _try_symlink(sym_path, outside):
            res_sym = await api_env.client.delete("/api/characters/3/behavior")
            assert res_sym.status_code == 422
            assert "符号链接" in res_sym.json()["detail"]
            assert sym_path.is_symlink()
            assert outside.read_text(encoding="utf-8") == '{"keep": true}'
            sym_path.unlink()
        else:
            sym_path.write_text("{}", encoding="utf-8")
            orig_is_symlink = Path.is_symlink
            monkeypatch.setattr(
                Path,
                "is_symlink",
                lambda self: True if (self.name.lower() == "behavior.json" and self.parent == api_env.alice_dir.resolve()) else orig_is_symlink(self),
            )
            res_sym = await api_env.client.delete("/api/characters/3/behavior")
            assert res_sym.status_code == 422
            assert "符号链接" in res_sym.json()["detail"]
            monkeypatch.undo()
            sym_path.unlink()

        # 7. Filesystem OSError -> 500
        monkeypatch.setattr(
            "galgame2voice.routers.characters.reset_character_behavior",
            lambda _pack_dir: (_ for _ in ()).throw(PermissionError("locked")),
        )
        res_500 = await api_env.client.delete("/api/characters/3/behavior")
        assert res_500.status_code == 500
        assert "写入权限" in res_500.json()["detail"]
