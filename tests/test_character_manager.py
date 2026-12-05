"""Self-contained character packages: manifest schema, discovery, audio validation, emotion resolution, DB sync."""

from contextlib import asynccontextmanager
import hashlib
import json
import shutil
import struct
import wave
from pathlib import Path
import aiosqlite
import pytest

from galgame2voice.config import get_settings
from galgame2voice.utils.path_guard import resolve_existing_audio_path, to_project_relative_path
from galgame2voice.services.character_manager import (
    CharacterManager,
    CharacterManifest,
    get_character_manager,
)
from galgame2voice.services.emotion_references import resolve_emotion_reference
from galgame2voice.schemas.character_manifest import CharacterManifestV2, validate_character_package
import scripts.run_server as rs


def _create_synthetic_wav(path: Path, duration_sec: float, sample_rate: int = 16000, amplitude: int = 2000) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"".join(
            struct.pack("<h", int(amplitude * (1 if (i // 80) % 2 == 0 else -1)))
            for i in range(int(sample_rate * duration_sec))
        ))
    return path


def _discover_temp_character(tmp_path: Path, folder: str, manifest_data: dict, wavs: dict[str, float] | None = None):
    char_dir = tmp_path / folder
    char_dir.mkdir(parents=True, exist_ok=True)
    for fname, duration in (wavs or {}).items():
        _create_synthetic_wav(char_dir / "refs" / fname, duration_sec=duration)
    (char_dir / "manifest.json").write_text(json.dumps(manifest_data), encoding="utf-8")
    mgr = CharacterManager(tmp_path)
    return mgr, mgr.discover_characters()


def test_manifest_schema_valid():
    manifest = CharacterManifest.model_validate({
        "id": "natsume",
        "name": "四季夏目",
        "version": "1.0.0",
        "description": "幼刀附丧神，性格内向、毒舌但温柔",
        "system_prompt": "Prompt test",
        "default_voice_params": {"speed": 1.0, "temperature": 0.8, "top_k": 20, "top_p": 0.9},
        "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth",
        "emotions": {
            "gentle": {"audio": "refs/gentle.ogg", "text": "おはようございます", "lang": "ja"},
            "happy": {"audio": "refs/happy.ogg", "text": "ありがとう", "lang": "ja"},
        },
    })
    assert manifest.id == "natsume"
    assert manifest.name == "四季夏目"
    assert manifest.default_voice_params.speed == 1.0
    assert manifest.default_voice_params.temperature == 0.8
    assert len(manifest.emotions) == 2
    assert manifest.emotions["gentle"].audio == "refs/gentle.ogg"


@pytest.mark.parametrize("data", [{"id": "test_id"}, {"name": "Test Name"}])
def test_manifest_schema_missing_required(data):
    with pytest.raises(Exception):
        CharacterManifest.model_validate(data)


def test_character_manifest_v2_model():
    m = CharacterManifestV2.model_validate({
        "id": "test_heroine",
        "name": "测试女主角",
        "manifest_version": "2.0",
        "default_voice_params": {"speed": 1.05, "temperature": 0.85},
        "emotions": {"gentle": {"audio": "refs/gentle.ogg", "text": "こんにちは、テストです。", "lang": "ja"}},
    })
    assert m.id == "test_heroine"
    assert m.manifest_version == "2.0"
    assert "gentle" in m.emotions
    assert m.default_voice_params.speed == 1.05


def test_character_manager_duration_validation(tmp_path):
    mgr, _ = _discover_temp_character(tmp_path, "test_char", {
        "id": "test_duration",
        "name": "Duration Test Char",
        "version": "1.0.0",
        "emotions": {
            "gentle": {"audio": "refs/valid.wav", "text": "Valid"},
            "sad": {"audio": "refs/too_short.wav", "text": "Short"},
            "angry": {"audio": "refs/too_long.wav", "text": "Long"},
            "missing": {"audio": "refs/not_exists.wav", "text": "Missing"},
        },
    }, {"valid.wav": 4.0, "too_short.wav": 2.0, "too_long.wav": 12.0})
    pkg = mgr.get_character("test_duration")
    assert pkg.is_valid is False
    for fragment in ("too_short", "too_long", "不存在"):
        assert any(fragment in err for err in pkg.validation_errors)


@pytest.mark.requires_character_assets
def test_resolve_emotion_reference_dynamic():
    res = resolve_emotion_reference("四季夏目", "happy")
    assert "happy.ogg" in res["ref_audio_path"]
    assert "ありがとう" in res["prompt_text"]
    assert res["prompt_lang"] == "ja"
    assert res["emotion"] == "happy"

    res_tsun = resolve_emotion_reference("四季夏目", "傲娇")
    assert "tsundere.ogg" in res_tsun["ref_audio_path"]
    assert "angry.ogg" not in res_tsun["ref_audio_path"]
    assert "バカ" in res_tsun["prompt_text"]

    res_angry = resolve_emotion_reference("四季夏目", "angry")
    assert "angry.ogg" in res_angry["ref_audio_path"]
    assert "tsundere.ogg" not in res_angry["ref_audio_path"]

    assert "happy.ogg" in resolve_emotion_reference("natsume", "cheerful")["ref_audio_path"]
    assert "gentle.ogg" in resolve_emotion_reference("四季夏目", "non_existent_emotion")["ref_audio_path"]
    assert "gentle.ogg" in resolve_emotion_reference("四季夏目", None)["ref_audio_path"]
    assert resolve_emotion_reference("Arona_Random_Char", "happy") is None


def test_character_manager_resolve_fallback(tmp_path):
    mgr, _ = _discover_temp_character(tmp_path, "fallback_char", {
        "id": "fallback_char",
        "name": "Fallback Char",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "Default Gentle Text"}},
    }, {"gentle.wav": 4.0})
    res = mgr.resolve_emotion_audio_path("fallback_char", "happy")
    assert "gentle.wav" in res["ref_audio_path"]
    assert res["prompt_text"] == "Default Gentle Text"


def test_build_gpt_sovits_env_fp32_default(tmp_path, monkeypatch):
    monkeypatch.setattr(rs, "PROJECT_ROOT", tmp_path)
    sovits_dir = tmp_path / "mock_sovits"
    sovits_dir.mkdir()
    assert rs.build_gpt_sovits_env(sovits_dir)["is_half"] == "False"
    assert rs.build_gpt_sovits_env(sovits_dir, is_half=False)["is_half"] == "False"
    assert rs.build_gpt_sovits_env(sovits_dir, is_half=True)["is_half"] == "True"


@pytest.mark.requires_character_assets
def test_character_manager_lazy_discovery():
    mgr = CharacterManager()
    assert len(mgr._packages) == 0
    pkg = mgr.get_character("四季夏目")
    assert pkg.is_valid is True
    assert pkg.id == "natsume"
    assert len(mgr.get_available_characters()) >= 1


def test_character_manager_path_traversal_rejection(tmp_path):
    mgr, _ = _discover_temp_character(tmp_path, "bad_char", {
        "id": "bad_traversal",
        "name": "Bad Traversal Char",
        "gpt_weights": "../../../sensitive.ckpt",
        "emotions": {"gentle": {"audio": "../../windows/system32/cmd.exe", "text": "test"}},
    })
    pkg = mgr.get_character("bad_traversal")
    assert pkg.is_valid is False
    assert any("路径穿越" in err for err in pkg.validation_errors)


@pytest.mark.requires_character_assets
@pytest.mark.parametrize("legacy", ["audio/references/natsume/gentle.ogg", "audio/nat002_032.ogg", "refs/gentle.ogg"])
def test_legacy_path_resolution_backward_compatibility(legacy):
    assert resolve_existing_audio_path(legacy).is_file()


@pytest.mark.requires_character_assets
def test_character_manager_discovers_all_eight_characters():
    mgr = CharacterManager(get_settings().characters_dir)
    discovered = mgr.discover_characters()
    assert len(discovered) >= 13, f"Expected at least 13 packages, got {len(discovered)}"

    expected_chars = {
        "natsume": "四季夏目", "kanna": "明月栞那", "kazari": "西园寺风莉", "ayase": "三司绫濑",
        "hazuki": "二条院羽月", "nanami": "在原七海", "mako": "常陆茉子", "murasame": "丛雨",
        "noa": "白雪乃爱", "amane": "谷风天音", "kurumi": "小云雀来海", "kaguya": "星河辉耶",
        "orie": "高楯欧丽叶",
    }
    for char_id, expected_name in expected_chars.items():
        pkg = mgr.get_character(char_id)
        assert pkg is not None, f"Character package {char_id} not found"
        assert pkg.is_valid is True, f"Character package {char_id} is invalid: {pkg.validation_errors}"
        assert pkg.name == expected_name
        assert pkg.id == char_id

        seen_md5s = {}
        for emo in ["gentle", "happy", "angry", "sad", "shy", "tsundere", "cool"]:
            assert emo in pkg.manifest.emotions, f"Emotion {emo} missing from {char_id}"
            audio_p = pkg.resolve_audio_path(pkg.manifest.emotions[emo].audio)
            assert audio_p is not None and audio_p.is_file(), f"Audio for {char_id}/{emo} does not exist"
            h = hashlib.md5(audio_p.read_bytes()).hexdigest()
            assert h not in seen_md5s, (
                f"Duplicate MD5 in character '{char_id}': emotion '{emo}' shares identical MD5 ({h[:8]}) with '{seen_md5s[h]}'"
            )
            seen_md5s[h] = emo

        for weight_type in ("gpt_weights", "sovits_weights"):
            with open(pkg.resolve_weight_path(weight_type), "rb") as f:
                assert not f.read(16).startswith((b"GPT_weights", b"SoVITS_weights"))

        # Anti-hijacking: angry must never return tsundere, tsundere must never return angry.
        res_angry = mgr.resolve_emotion_audio_path(char_id, "angry")
        assert res_angry is not None, f"Failed to resolve angry for {char_id}"
        assert "angry.ogg" in res_angry["ref_audio_path"]
        assert "tsundere.ogg" not in res_angry["ref_audio_path"]
        assert res_angry["prompt_text"] and res_angry["prompt_lang"] == "ja"

        res_tsun = mgr.resolve_emotion_audio_path(char_id, "tsundere")
        assert res_tsun is not None, f"Failed to resolve tsundere for {char_id}"
        assert "tsundere.ogg" in res_tsun["ref_audio_path"]
        assert "angry.ogg" not in res_tsun["ref_audio_path"]


def test_character_manager_rejects_duplicate_audio_md5(tmp_path):
    refs_dir = tmp_path / "dup_char" / "refs"
    _create_synthetic_wav(refs_dir / "audio1.wav", duration_sec=4.0)
    shutil.copy2(refs_dir / "audio1.wav", refs_dir / "audio2.wav")
    mgr, discovered = _discover_temp_character(tmp_path, "dup_char", {
        "id": "dup_char",
        "name": "Duplicate Character",
        "emotions": {
            "gentle": {"audio": "refs/audio1.wav", "text": "Gentle Text"},
            "shy": {"audio": "refs/audio2.wav", "text": "Shy Text with same audio"},
        },
    })
    assert len(discovered) == 0, "Package with duplicate audio MD5 must not be considered valid"
    pkg = mgr.get_character("dup_char")
    assert pkg.is_valid is False
    assert any("重复" in err for err in pkg.validation_errors)


@pytest.mark.requires_character_assets
@pytest.mark.asyncio
async def test_character_manager_sync_with_db_all_characters_and_default(tmp_path):
    db_file = tmp_path / "multi_char_sync.db"
    async with aiosqlite.connect(str(db_file)) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("""
            CREATE TABLE voice_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                gpt_weights_path TEXT NOT NULL DEFAULT '',
                sovits_weights_path TEXT NOT NULL DEFAULT '',
                ref_audio_path TEXT NOT NULL DEFAULT '',
                prompt_text TEXT NOT NULL DEFAULT '',
                prompt_lang TEXT NOT NULL DEFAULT 'ja',
                text_lang TEXT NOT NULL DEFAULT 'ja',
                system_prompt TEXT NOT NULL DEFAULT '',
                is_default INTEGER NOT NULL DEFAULT 0,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        # A user profile that no package owns; sync must never delete it.
        await conn.execute("""
            INSERT INTO voice_profiles (name, gpt_weights_path, ref_audio_path)
            VALUES ('my-custom-voice', 'models/custom.ckpt', 'audio/references/natsume/gentle.ogg');
        """)
        # A stale Kanna profile with wrong audio and external E: weights.
        mgr = CharacterManager(get_settings().characters_dir)
        natsume = mgr.get_character("natsume")
        natsume_ref = to_project_relative_path(natsume.resolve_audio_path(natsume.manifest.emotions["gentle"].audio))
        await conn.execute("""
            INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)
            VALUES ('明月栞那', 'E:\\stale\\kanna.ckpt', 'E:\\stale\\kanna.pth', ?, '');
        """, (natsume_ref,))
        await conn.commit()

        assert await mgr.sync_with_db(conn) >= 2

        cur = await conn.execute("SELECT * FROM voice_profiles WHERE name = 'my-custom-voice';")
        assert (await cur.fetchone()) is not None

        for name in ["四季夏目", "明月栞那", "西园寺风莉"]:
            cur = await conn.execute("SELECT * FROM voice_profiles WHERE name = ?;", (name,))
            row = await cur.fetchone()
            assert row is not None, f"Profile {name} missing from DB"
            for column in ("ref_audio_path", "gpt_weights_path", "sovits_weights_path"):
                assert not Path(row[column]).is_absolute()
            assert bool(row["prompt_text"].strip()), f"Empty prompt_text for {name}"

        cur = await conn.execute("SELECT * FROM voice_profiles WHERE name = '明月栞那';")
        kanna_row = await cur.fetchone()
        assert kanna_row["ref_audio_path"] != natsume_ref
        for column in ("ref_audio_path", "gpt_weights_path", "sovits_weights_path"):
            assert "characters/明月栞那" in kanna_row[column]

        cur = await conn.execute("SELECT * FROM voice_profiles WHERE is_default = 1;")
        default_rows = await cur.fetchall()
        assert len(default_rows) == 1
        assert default_rows[0]["name"] == "四季夏目"
        assert default_rows[0]["ref_audio_path"] == "characters/四季夏目/refs/gentle.ogg"
        await conn.execute(
            "UPDATE voice_profiles SET prompt_text = 'User Custom Text' WHERE id = ?;", (default_rows[0]["id"],),
        )
        await conn.commit()
        assert await mgr.sync_with_db(conn) == 1
        cur = await conn.execute("SELECT prompt_text FROM voice_profiles WHERE id = ?;", (default_rows[0]["id"],))
        assert (await cur.fetchone())["prompt_text"] == natsume.manifest.emotions["gentle"].text
        assert await mgr.sync_with_db(conn) == 0


@pytest.mark.requires_character_assets
def test_character_manager_whitespace_queries():
    mgr = CharacterManager(get_settings().characters_dir)
    for blank in ("", "   ", "\t\n", "   \t  "):
        assert mgr.get_character(blank) is None
    for query, char_id in (("明月 栞那", "kanna"), ("西园寺 风莉", "kazari"), ("四季 夏目", "natsume"), ("  kanna  ", "kanna")):
        assert mgr.get_character(query).id == char_id


@pytest.mark.requires_character_assets
def test_character_switch_api_all_characters_and_aliases():
    from unittest.mock import patch, AsyncMock
    from fastapi.testclient import TestClient
    from galgame2voice.main import app

    client = TestClient(app, base_url="http://127.0.0.1:8080")
    with patch("galgame2voice.services.voice_manager.VoiceManager.switch_profile", new_callable=AsyncMock) as mock_switch:
        mock_switch.return_value = True
        expected_ok = (
            "四季夏目", "natsume", "明月栞那", "kanna", "西园寺风莉", "kazari",
            "三司绫濑", "ayase", "二条院羽月", "hazuki", "在原七海", "nanami",
            "常陆茉子", "mako", "丛雨", "murasame", "白雪乃爱", "noa",
            "谷风天音", "amane", "小云雀来海", "kurumi", "星河辉耶", "kaguya",
            "高楯欧丽叶", "orie",
        )
        for char_query, expected_status in [(q, 200) for q in expected_ok] + [("nonexistent_heroine", 404)]:
            resp = client.post("/api/characters/switch", json={"character_name": char_query})
            assert resp.status_code == expected_status, (
                f"Expected status {expected_status} for '{char_query}', got {resp.status_code}: {resp.text}"
            )
            if expected_status == 200:
                data = resp.json()
                assert data["status"] == "switched"
                assert "character" in data
                assert "character_id" in data


def _same_resolved_path(p1: str | Path, p2: str | Path) -> bool:
    return Path(p1).resolve() == Path(p2).resolve()


@asynccontextmanager
async def _default_emotion_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packages: list[dict]):
    from galgame2voice.database import crud
    from galgame2voice.database.models import VoiceProfileUpdate
    from galgame2voice.database.session import get_db, init_db
    from galgame2voice.services.voice_resolver import VoiceProfileResolver

    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    CharacterManager.reset_instance()
    chars_dir = tmp_path / "characters"
    wavs: dict[str, dict[str, Path]] = {}
    for idx, spec in enumerate(packages):
        pkg_dir = chars_dir / spec["id"]
        emotions_manifest, pkg_wavs = {}, {}
        for emo_idx, (emo, text, *rest) in enumerate(spec["emotions"]):
            fname = rest[0] if rest else f"{emo}.wav"
            pkg_wavs[emo] = _create_synthetic_wav(
                pkg_dir / "refs" / fname, duration_sec=4.0, amplitude=1100 + idx * 200 + emo_idx * 600
            )
            emotions_manifest[emo] = {"audio": f"refs/{fname}", "text": text, "lang": "ja"}
        manifest = {"id": spec["id"], "name": spec["name"], "emotions": emotions_manifest}
        if spec.get("weights"):
            (pkg_dir / "gpt.ckpt").write_bytes(b"synthetic gpt model")
            (pkg_dir / "sovits.pth").write_bytes(b"synthetic sovits model")
            manifest.update(gpt_weights="gpt.ckpt", sovits_weights="sovits.pth")
        if "default_emotion" in spec:
            manifest["default_emotion"] = spec["default_emotion"]
        (pkg_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        wavs[spec["id"]] = pkg_wavs

    mgr = get_character_manager(chars_dir)
    mgr.discover_characters()
    db_path = str(tmp_path / "default_emotion_test.db")
    await init_db(db_path)
    async with get_db(db_path) as conn:
        synced = await mgr.sync_with_db(conn)
        profiles = {p.name: p for p in await crud.list_voice_profiles(conn)}
    resolver = VoiceProfileResolver()

    async def update_and_resolve(profile_id: int, ref_audio_path: str = "", prompt_text: str = ""):
        async with get_db(db_path) as conn:
            await crud.update_voice_profile(
                conn, profile_id, VoiceProfileUpdate(ref_audio_path=ref_audio_path, prompt_text=prompt_text)
            )
        resolver.invalidate(db_path=db_path)
        return await resolver.resolve_context(db_path=db_path, profile_id=profile_id)

    try:
        yield chars_dir, mgr, synced, profiles, wavs, update_and_resolve
    finally:
        CharacterManager.reset_instance()
        get_settings.cache_clear()


def _assert_resolves(mgr, char_id, query, wav, emotion):
    res = mgr.resolve_emotion_audio_path(char_id, query)
    assert res is not None and _same_resolved_path(res["ref_audio_path"], wav)
    assert res["emotion"] == emotion
    return res


@pytest.mark.asyncio
async def test_manifest_default_emotion_respected_in_sync_emotion_resolution_and_voice_resolver(tmp_path, monkeypatch):
    specs = [
        {"id": "calm_heroine", "name": "Calm Heroine", "weights": True, "default_emotion": "calm",
         "emotions": [("angry", "Angry prompt text"), ("gentle", "Gentle prompt text"), ("calm", "Calm prompt text")]},
        {"id": "other_heroine", "name": "Other Heroine", "emotions": [("gentle", "Other prompt text", "other.wav")]},
    ]
    async with _default_emotion_env(tmp_path, monkeypatch, specs) as (_, mgr, synced, profiles, wavs, update_and_resolve):
        calm_wav = wavs["calm_heroine"]["calm"]
        pkg = mgr.get_character("calm_heroine")
        assert pkg is not None and pkg.is_valid is True and pkg.manifest.default_emotion == "calm"
        assert synced == 2

        calm_profile = profiles["Calm Heroine"]
        assert calm_profile.ref_audio_path == "characters/calm_heroine/refs/calm.wav"
        assert calm_profile.prompt_text == "Calm prompt text"

        for query in (None, "unknown_mood"):
            assert _assert_resolves(mgr, "calm_heroine", query, calm_wav, "calm")["prompt_text"] == "Calm prompt text"
        for emo in ("gentle", "angry"):
            res = mgr.resolve_emotion_audio_path("calm_heroine", emo)
            assert res is not None and _same_resolved_path(res["ref_audio_path"], wavs["calm_heroine"][emo])

        for ref_path, prompt in (
            ("", ""),
            ("characters/calm_heroine/refs/deleted_audio.wav", "Stale prompt"),
            (to_project_relative_path(wavs["other_heroine"]["gentle"]), "Other prompt text"),
        ):
            ctx = await update_and_resolve(calm_profile.id, ref_path, prompt)
            assert ctx is not None and _same_resolved_path(ctx.ref_audio_path, calm_wav)
            assert ctx.prompt_text == "Calm prompt text"


@pytest.mark.asyncio
async def test_manifest_default_emotion_case_insensitive_synonym_and_missing_file_fallback(tmp_path, monkeypatch):
    specs = [
        {"id": "case_char", "name": "Case Char", "default_emotion": "CALM",
         "emotions": [("angry", "Angry A"), ("gentle", "Gentle A"), ("calm", "Calm A")]},
        {"id": "synonym_char", "name": "Synonym Char", "default_emotion": "cheerful",
         "emotions": [("angry", "Angry B"), ("gentle", "Gentle B"), ("happy", "Happy B")]},
    ]
    async with _default_emotion_env(tmp_path, monkeypatch, specs) as (_, mgr, _, profiles, wavs, update_and_resolve):
        angry_a, gentle_a, calm_a = wavs["case_char"]["angry"], wavs["case_char"]["gentle"], wavs["case_char"]["calm"]
        _assert_resolves(mgr, "case_char", None, calm_a, "calm")
        _assert_resolves(mgr, "synonym_char", None, wavs["synonym_char"]["happy"], "happy")
        syn_prof = profiles["Synonym Char"]
        assert syn_prof.ref_audio_path == "characters/synonym_char/refs/happy.wav"
        assert syn_prof.prompt_text == "Happy B"

        angry_a.unlink()
        _assert_resolves(mgr, "case_char", "angry", calm_a, "calm")
        calm_a.unlink()
        _assert_resolves(mgr, "case_char", None, gentle_a, "gentle")

        ctx = await update_and_resolve(profiles["Case Char"].id)
        assert ctx is not None
        assert _same_resolved_path(ctx.ref_audio_path, gentle_a)
        assert ctx.prompt_text == "Gentle A"


@pytest.mark.asyncio
async def test_manifest_default_emotion_omitted_or_nonexistent_compatible_fallback(tmp_path, monkeypatch):
    specs = [
        {"id": "omitted_default", "name": "Omitted Default", "emotions": [("angry", "Angry 1"), ("gentle", "Gentle 1")]},
        {"id": "bad_default_with_gentle", "name": "Bad Default With Gentle", "default_emotion": "does_not_exist",
         "emotions": [("angry", "Angry 2"), ("gentle", "Gentle 2")]},
        {"id": "bad_default_no_gentle", "name": "Bad Default No Gentle", "default_emotion": "does_not_exist",
         "emotions": [("angry", "Angry 3"), ("cool", "Cool 3")]},
    ]
    async with _default_emotion_env(tmp_path, monkeypatch, specs) as (chars_dir, mgr, _, profiles, wavs, update_and_resolve):
        for spec in specs:
            ok, errs = validate_character_package(chars_dir / spec["id"])
            assert ok is True, f"Expected {spec['id']} valid, got errors: {errs}"
        assert len(mgr.discover_characters()) == 3
        assert profiles["Omitted Default"].prompt_text == "Gentle 1"
        assert profiles["Bad Default With Gentle"].prompt_text == "Gentle 2"
        assert profiles["Bad Default No Gentle"].prompt_text == "Angry 3"

        for char_id, prof_name, expected_emo in (
            ("omitted_default", "Omitted Default", "gentle"),
            ("bad_default_with_gentle", "Bad Default With Gentle", "gentle"),
            ("bad_default_no_gentle", "Bad Default No Gentle", "angry"),
        ):
            expected_wav = wavs[char_id][expected_emo]
            for query in (None, "unknown_mood"):
                _assert_resolves(mgr, char_id, query, expected_wav, expected_emo)
            ctx = await update_and_resolve(profiles[prof_name].id)
            assert _same_resolved_path(ctx.ref_audio_path, expected_wav)


def test_probe_rejects_oversized_reference_audio_without_reading_or_probing(tmp_path, monkeypatch):
    from galgame2voice.services import character_manager as cm
    from galgame2voice.services.tts_service import TtsService

    monkeypatch.setattr(cm, "MAX_REFERENCE_AUDIO_BYTES", 1024)
    pkg_dir = tmp_path / "huge_audio"
    (pkg_dir / "refs").mkdir(parents=True)
    (pkg_dir / "refs" / "gentle.wav").write_bytes(b"RIFF" + b"\x00" * 2044)
    (pkg_dir / "manifest.json").write_text(json.dumps({
        "id": "huge_audio",
        "name": "超大音频",
        "emotions": {"gentle": {"audio": "refs/gentle.wav", "text": "声。", "lang": "ja"}},
    }, ensure_ascii=False), encoding="utf-8")

    called: list[str] = []

    def _forbid(label: str):
        def _boom(*_args, **_kwargs):
            called.append(label)
            raise AssertionError(f"{label} must not be called")
        return _boom

    monkeypatch.setattr(Path, "read_bytes", _forbid("read_bytes"))
    monkeypatch.setattr(TtsService, "get_audio_duration", staticmethod(_forbid("get_audio_duration")))

    pkg = CharacterManager(characters_dir=tmp_path)._load_and_validate_package(pkg_dir, pkg_dir / "manifest.json")
    assert not pkg.is_valid
    assert called == []
    assert any("文件太大" in err for err in pkg.validation_errors), pkg.validation_errors


def _filesystem_is_case_sensitive(tmp_path: Path) -> bool:
    (tmp_path / "case_probe").touch()
    return not (tmp_path / "CASE_PROBE").exists()


def test_pack_loads_when_manifest_filename_case_differs_from_disk(tmp_path):
    """A pack made on Windows/macOS may say refs/Happy.wav while the file is refs/happy.wav."""
    if not _filesystem_is_case_sensitive(tmp_path):
        pytest.skip("filesystem is case-insensitive")
    char_dir = tmp_path / "yuzu"
    _create_synthetic_wav(char_dir / "refs" / "gentle.wav", 4.0, amplitude=2000)
    _create_synthetic_wav(char_dir / "refs" / "happy.wav", 4.0, amplitude=3000)
    (char_dir / "weights").mkdir()
    (char_dir / "weights" / "yuzu.ckpt").write_bytes(b"\x00" * 8192)
    manifest_data = {
        "id": "yuzu",
        "name": "柚子",
        "gpt_weights": "Weights/Yuzu.ckpt",
        "emotions": {
            "gentle": {"audio": "refs/gentle.wav", "text": "こんにちは"},
            "happy": {"audio": "Refs/Happy.wav", "text": "うれしい"},
        },
    }
    mgr, discovered = _discover_temp_character(tmp_path, "yuzu", manifest_data)

    pkg = mgr.get_character("yuzu")
    assert pkg is not None and pkg.is_valid, pkg.validation_errors if pkg else None
    assert [p.id for p in discovered] == ["yuzu"]
    assert pkg.resolve_audio_path("Refs/Happy.wav") == (char_dir / "refs" / "happy.wav").resolve()
    assert pkg.resolve_weight_path("gpt_weights") == to_project_relative_path(
        (char_dir / "weights" / "yuzu.ckpt").resolve()
    )


def test_pack_with_two_files_differing_only_in_case_explains_linux_case_sensitivity(tmp_path):
    if not _filesystem_is_case_sensitive(tmp_path):
        pytest.skip("filesystem is case-insensitive")
    char_dir = tmp_path / "yuzu"
    _create_synthetic_wav(char_dir / "refs" / "gentle.wav", 4.0, amplitude=2000)
    _create_synthetic_wav(char_dir / "refs" / "happy.wav", 4.0, amplitude=3000)
    _create_synthetic_wav(char_dir / "refs" / "HAPPY.wav", 4.0, amplitude=4000)
    manifest_data = {
        "id": "yuzu",
        "name": "柚子",
        "emotions": {
            "gentle": {"audio": "refs/gentle.wav", "text": "こんにちは"},
            "happy": {"audio": "refs/Happy.wav", "text": "うれしい"},
        },
    }
    mgr, _ = _discover_temp_character(tmp_path, "yuzu", manifest_data)

    pkg = mgr.get_character("yuzu")
    assert pkg is not None and not pkg.is_valid
    assert pkg.resolve_audio_path("refs/Happy.wav") is None
    assert any(
        "refs/Happy.wav" in err and "文件名大小写不一致（Linux 区分大小写）" in err
        for err in pkg.validation_errors
    ), pkg.validation_errors
