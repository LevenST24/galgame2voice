"""Cross-machine deployment: nested engine discovery, reference fallback, path healing and preflight."""

import struct
import wave
from pathlib import Path
from types import SimpleNamespace

import aiosqlite
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.services.tts_service import TtsService
from scripts.run_server import (
    _check_sovits_dir,
    build_gpt_sovits_env,
    check_python_environment,
)


def create_synthetic_wav(path: Path, duration_sec: float, sample_rate: int = 16000) -> Path:
    n_frames = int(sample_rate * duration_sec)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(b"".join(struct.pack("<h", 2000 if (i // 80) % 2 == 0 else -2000) for i in range(n_frames)))
    return path


@pytest.fixture
async def fallback_voice(tmp_path):
    """Reference fallback requires a configured voice, supplied by this test."""
    from galgame2voice.database.models import VoiceProfileCreate
    from galgame2voice.database.session import get_db, init_db
    await init_db()
    reference = create_synthetic_wav(tmp_path / "fallback_reference.wav", duration_sec=5.0)
    async with get_db() as conn:
        profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="Fallback test voice", gpt_weights_path="test.ckpt", sovits_weights_path="test.pth",
            ref_audio_path=str(reference), prompt_text="Test reference", prompt_lang="ja",
        ))
        assert await crud.set_active_voice_profile(conn, profile.id)
    return reference


def test_nested_gpt_sovits_discovery(tmp_path):
    """A double-nested folder (zip extraction output) is found from the outer folder."""
    outer = tmp_path / "GPT-SoVITS-v2pro-20250604"
    inner = outer / "GPT-SoVITS-v2pro-20250604"
    inner.mkdir(parents=True, exist_ok=True)
    (inner / "api_v2.py").write_text("# mock api", encoding="utf-8")
    (inner / "GPT_SoVITS" / "configs").mkdir(parents=True)
    (inner / "GPT_SoVITS" / "configs" / "tts_infer.yaml").write_text("custom:\n  device: cuda\n  is_half: true\n")
    (inner / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base").mkdir(parents=True)
    assert _check_sovits_dir(outer) == inner


async def test_tts_service_duration_fallback_long_audio(tmp_path, fallback_voice):
    """Reference audio over 10.0s falls back to the active voice's reference."""
    long_wav = create_synthetic_wav(tmp_path / "long_12s.wav", duration_sec=12.0)
    dur = TtsService.get_audio_duration(long_wav)
    assert dur is not None and dur > 10.0
    tts = TtsService(audio_dir=tmp_path)
    populated = await tts._populate_voice_profile_opts({"ref_audio_path": str(long_wav), "ai_adaptive_voice": False})
    assert populated["ref_audio_path"] != str(long_wav)
    assert populated["ref_audio_path"] == str(fallback_voice)


async def test_database_auto_healing_legacy_and_missing_paths(tmp_path, monkeypatch):
    """Startup healing never swaps a broken reference for another voice."""
    # The bundled reference audio is git-ignored, so use an isolated project root that has it.
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(tmp_path))
    get_settings.cache_clear()
    bundled_ref = tmp_path / "audio" / "references" / "natsume" / "gentle.ogg"
    bundled_ref.parent.mkdir(parents=True, exist_ok=True)
    bundled_ref.write_bytes(b"OggS" + b"\x00" * 64)
    db_path = tmp_path / "test_heal.db"
    async with aiosqlite.connect(str(db_path)) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("""
            CREATE TABLE voice_profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                ref_audio_path TEXT NOT NULL,
                prompt_text TEXT NOT NULL DEFAULT '',
                prompt_lang TEXT NOT NULL DEFAULT 'ja',
                text_lang TEXT NOT NULL DEFAULT 'ja',
                gpt_weights_path TEXT NOT NULL DEFAULT '',
                sovits_weights_path TEXT NOT NULL DEFAULT '',
                is_default INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
        """)
        await conn.execute("""
            INSERT INTO voice_profiles (id, name, ref_audio_path) VALUES
            (1, 'Dev Profile', 'E:/yuzusoft/cafeStella/sikivoice/nat002_032.ogg'),
            (2, 'Missing Profile', 'C:/non_existent_folder/missing.wav'),
            (3, 'Empty Profile', ''),
            (4, 'Valid Profile', 'audio/references/natsume/gentle.ogg');
        """)
        await conn.commit()
        healed_count = await crud.auto_heal_voice_profiles(conn)
        await conn.commit()
        # No in-project path needs canonicalizing; foreign, missing and empty
        # references keep their value until a unique package match repairs them.
        assert healed_count == 0
        cur = await conn.execute("SELECT id, ref_audio_path FROM voice_profiles ORDER BY id;")
        rows = await cur.fetchall()
        assert [r["ref_audio_path"] for r in rows] == [
            "E:/yuzusoft/cafeStella/sikivoice/nat002_032.ogg",
            "C:/non_existent_folder/missing.wav",
            "",
            "audio/references/natsume/gentle.ogg",
        ]


async def test_crud_auto_heal_canonicalizes_absolute_project_paths(tmp_path):
    """auto_heal rewrites absolute in-project paths as portable relative paths."""
    settings = get_settings()
    abs_gentle = (settings.project_root / "audio" / "references" / "natsume" / "gentle.ogg").resolve()
    created_dummy = False
    if not abs_gentle.is_file():
        abs_gentle.parent.mkdir(parents=True, exist_ok=True)
        abs_gentle.write_bytes(b"OGG_DUMMY_AUDIO")
        created_dummy = True
    try:
        db_path = tmp_path / "test_heal_canonicalize.db"
        async with aiosqlite.connect(str(db_path)) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("""
                CREATE TABLE voice_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    ref_audio_path TEXT NOT NULL,
                    gpt_weights_path TEXT NOT NULL DEFAULT '',
                    sovits_weights_path TEXT NOT NULL DEFAULT '',
                    is_default INTEGER NOT NULL DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            await conn.execute("""
                INSERT INTO voice_profiles (id, name, ref_audio_path) VALUES
                (1, 'Absolute In-Project Voice', ?);
            """, (str(abs_gentle),))
            await conn.commit()
            healed = await crud.auto_heal_voice_profiles(conn)
            assert healed == 1, "Absolute path in project root should be canonicalized to relative!"
            cur = await conn.execute("SELECT ref_audio_path FROM voice_profiles WHERE id = 1;")
            assert (await cur.fetchone())["ref_audio_path"] == "audio/references/natsume/gentle.ogg"
    finally:
        if created_dummy and abs_gentle.exists():
            try:
                abs_gentle.unlink()
            except OSError:
                pass


def test_gpt_sovits_process_isolation_env(tmp_path, monkeypatch):
    """is_half is set explicitly, with no GPU-name matching."""
    monkeypatch.setattr("scripts.run_server.PROJECT_ROOT", tmp_path)
    sovits_dir = tmp_path / "mock_sovits"
    sovits_dir.mkdir()
    env_fp32 = build_gpt_sovits_env(sovits_dir, is_half=False)
    assert env_fp32["is_half"] == "False"
    assert "no_proxy" in env_fp32
    assert build_gpt_sovits_env(sovits_dir, is_half=True)["is_half"] == "True"


def test_preflight_diagnostics_calibration_notice(capsys, monkeypatch, tmp_path):
    import scripts.run_server as rs
    monkeypatch.setattr(rs, "read_precision_cache", lambda root: None)
    monkeypatch.setattr(rs, "detect_gpu_capability", lambda: (True, "NVIDIA GeForce RTX 3080", 1))
    diag = rs.run_hardware_diagnostics()
    assert "[精度校准]" in capsys.readouterr().out
    assert diag["has_nvidia"] is True


def test_low_vram_notice_points_to_settings_center_cpu_mode(capsys, monkeypatch):
    import scripts.run_server as rs
    monkeypatch.setattr(rs, "read_precision_cache", lambda root: None)
    monkeypatch.setattr(rs, "detect_gpu_capability", lambda: (True, "NVIDIA GeForce GTX 1650", 1))
    monkeypatch.setattr(rs, "get_gpu_vram_status", lambda: (4.0, 2.5))
    rs.run_hardware_diagnostics()
    out = capsys.readouterr().out
    assert "设置中心 → 语音服务 → 计算方式" in out and "CPU 模式" in out and "控制面板" not in out and "CPU 稳定模式" not in out


def test_preflight_python_and_deps_check():
    assert check_python_environment() is True


async def test_switch_voice_profile_resolves_relative_reference_path(monkeypatch, tmp_path):
    """switch_voice_profile sends GPT-SoVITS the resolved absolute reference path."""
    from galgame2voice.services.gpt_sovits_client import GptSovitsClient
    # The bundled media is git-ignored, so resolve against an isolated root that has the file.
    from galgame2voice.utils import audio_spec
    monkeypatch.setattr(audio_spec, "_PROJECT_ROOT", tmp_path)
    reference = tmp_path / "audio" / "references" / "natsume" / "gentle.ogg"
    reference.parent.mkdir(parents=True, exist_ok=True)
    reference.write_bytes(b"OggS" + b"\x00" * 64)
    recorded_params = {}
    class MockServer:
        async def handle_request(self, method, path, json_data=None, params=None):
            recorded_params[path] = params or {}
            return SimpleNamespace(status_code=200, text="ok")
    client = GptSovitsClient(server=MockServer())
    profile = {
        "name": "Natsume Test",
        "gpt_weights_path": "GPT_weights/test.ckpt",
        "sovits_weights_path": "SoVITS_weights/test.pth",
        "refer_audio_path": "audio/references/natsume/gentle.ogg",
        "refer_text": "test text",
        "refer_language": "ja",
    }
    assert await client.switch_voice_profile(profile, force=True) is True
    assert "/set_refer_audio" in recorded_params
    sent_path = recorded_params["/set_refer_audio"]["refer_audio_path"]
    assert Path(sent_path).is_absolute()
    assert sent_path.endswith("gentle.ogg")
