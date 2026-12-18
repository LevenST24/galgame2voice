"""Unit tests for galgame2voice.services.audio_cleaner and galgame2voice.services.tts_options."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
import pytest

from galgame2voice.services import audio_cleaner
from galgame2voice.services.tts_options import (
    DEFAULT_LANGUAGE,
    DEFAULT_PRESET,
    DEFAULT_SPLIT_METHOD,
    TTS_PRESETS,
    VoiceProfileWeightSpec,
    _extract_weight_spec,
    resolve_default_text_split_method,
    resolve_tts_options,
    validate_user_tts_options,
)


def _set_mtime(path: Path, mtime: float) -> None:
    os.utime(path, (mtime, mtime))


# ============================================================================
# audio_cleaner tests
# ============================================================================


def test_cache_scan_and_clean_missing_dir(tmp_path: Path) -> None:
    cleaned, keys = audio_cleaner._cache_scan_and_clean(tmp_path / "nonexistent", time.time())
    assert cleaned == 0
    assert keys == []


def test_cache_scan_and_clean_legacy_mode_respects_cutoff_ext_and_protected(tmp_path: Path) -> None:
    now = time.time()
    cutoff = now - 100

    old_wav = tmp_path / "old_key.wav"
    old_wav.write_bytes(b"wav")
    _set_mtime(old_wav, now - 200)

    fresh_mp3 = tmp_path / "fresh_key.mp3"
    fresh_mp3.write_bytes(b"mp3")
    _set_mtime(fresh_mp3, now - 10)

    old_txt = tmp_path / "notes.txt"
    old_txt.write_text("keep", encoding="utf-8")
    _set_mtime(old_txt, now - 200)

    protected_opus = tmp_path / "Protected_Ref.opus"
    protected_opus.write_bytes(b"opus")
    _set_mtime(protected_opus, now - 200)

    cleaned, keys = audio_cleaner._cache_scan_and_clean(
        tmp_path,
        cutoff=cutoff,
        active_cache_keys=None,
        protected_audio_names={"protected_ref.opus"},
    )
    assert cleaned == 1
    assert keys == ["old_key"]
    assert not old_wav.exists()
    assert fresh_mp3.exists()
    assert old_txt.exists()
    assert protected_opus.exists()


def test_cache_scan_and_clean_active_keys_only_removes_old_orphans(tmp_path: Path) -> None:
    now = time.time()

    active_old = tmp_path / "active1.wav"
    active_old.write_bytes(b"a")
    _set_mtime(active_old, now - 7200)

    recent_orphan = tmp_path / "orphan_recent.ogg"
    recent_orphan.write_bytes(b"r")
    _set_mtime(recent_orphan, now - 600)

    old_orphan = tmp_path / "orphan_old.wav"
    old_orphan.write_bytes(b"o")
    _set_mtime(old_orphan, now - 7200)

    cleaned, keys = audio_cleaner._cache_scan_and_clean(
        tmp_path,
        cutoff=now,
        active_cache_keys={"active1"},
        protected_audio_names=set(),
    )
    assert cleaned == 1
    assert keys == ["orphan_old"]
    assert active_old.exists()
    assert recent_orphan.exists()
    assert not old_orphan.exists()


def test_scan_and_clean_protects_ogg_references_and_user_files(tmp_path: Path) -> None:
    now = time.time()
    cutoff = now - 60
    cache_cutoff = now - 3600

    (tmp_path / "references").mkdir()
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()

    # Generated files
    expired_chunk = tmp_path / "chunk_001.wav"
    expired_chunk.write_bytes(b"1")
    _set_mtime(expired_chunk, now - 120)

    fresh_repair = tmp_path / "repair_001.wav"
    fresh_repair.write_bytes(b"2")
    _set_mtime(fresh_repair, now - 120)  # younger than cache_cutoff

    expired_repair = tmp_path / "repair_002.wav"
    expired_repair.write_bytes(b"3")
    _set_mtime(expired_repair, now - 7200)  # older than cache_cutoff

    # Protected files
    ref_ogg = tmp_path / "chunk_ref.ogg"
    ref_ogg.write_bytes(b"ogg")
    _set_mtime(ref_ogg, now - 7200)

    user_wav = tmp_path / "custom_voice.wav"
    user_wav.write_bytes(b"user")
    _set_mtime(user_wav, now - 7200)

    protected_gen = tmp_path / "voice_hero.wav"
    protected_gen.write_bytes(b"hero")
    _set_mtime(protected_gen, now - 7200)

    # Cache orphan
    cache_orphan = cache_dir / "orphan.wav"
    cache_orphan.write_bytes(b"c")
    _set_mtime(cache_orphan, now - 7200)

    with (
        patch.object(audio_cleaner, "is_generated_audio_name", side_effect=lambda name: name.startswith(("chunk_", "repair_", "voice_"))),
        patch.object(audio_cleaner, "is_repair_audio_name", side_effect=lambda name: name.startswith("repair_")),
    ):
        cleaned, unlinked = audio_cleaner._scan_and_clean(
            tmp_path,
            protected_audio_names={"voice_hero.wav"},
            cutoff=cutoff,
            cache_cutoff=cache_cutoff,
            active_cache_keys=set(),
        )
    assert cleaned == 3
    assert unlinked == ["orphan"]
    assert not expired_chunk.exists()
    assert fresh_repair.exists()
    assert not expired_repair.exists()
    assert ref_ogg.exists()
    assert user_wav.exists()
    assert protected_gen.exists()
    assert not cache_orphan.exists()


def test_unlink_expired_cache_files_handles_outside_paths_and_protected(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    outside_file = tmp_path / "outside.wav"
    outside_file.write_bytes(b"keep")

    live_k1 = cache_dir / "k1.wav"
    live_k1.write_bytes(b"k1")

    live_k2 = cache_dir / "k2.wav"
    live_k2.write_bytes(b"k2")

    protected_k3 = cache_dir / "k3.wav"
    protected_k3.write_bytes(b"k3")

    rows = [
        ("k1", str(outside_file)),  # outside cache_root -> falls back to cache_dir/k1.wav
        ("k2", None),  # None -> cache_dir/k2.wav
        ("k3", "k3.wav"),  # protected -> skipped
    ]
    unlinked = audio_cleaner._unlink_expired_cache_files(
        cache_dir, rows, protected_audio_names={"k3.wav"}
    )
    assert unlinked == ["k1", "k2"]
    assert outside_file.exists()
    assert not live_k1.exists()
    assert not live_k2.exists()
    assert protected_k3.exists()


def test_cleanup_interval_seconds_clamps_minimum() -> None:
    audio_cleaner._cleanup_interval_seconds.cache_clear()
    assert audio_cleaner._cleanup_interval_seconds(0) == audio_cleaner.MIN_CLEANUP_INTERVAL_SECONDS
    assert audio_cleaner._cleanup_interval_seconds(-10) == audio_cleaner.MIN_CLEANUP_INTERVAL_SECONDS
    assert audio_cleaner._cleanup_interval_seconds(120) == 120


@pytest.mark.asyncio
async def test_clean_lru_cache_from_db_and_fetch_protected(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    old_file = cache_dir / "old_k.wav"
    old_file.write_bytes(b"old")
    new_file = cache_dir / "new_k.wav"
    new_file.write_bytes(b"new")

    old_ts = (datetime.now(timezone.utc) - timedelta(days=10)).strftime("%Y-%m-%d %H:%M:%S")
    new_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    async with aiosqlite.connect(":memory:") as conn:
        await conn.execute("CREATE TABLE tts_cache_entries (cache_key TEXT PRIMARY KEY, file_path TEXT, last_accessed_at TEXT)")
        await conn.execute("CREATE TABLE voice_profiles (id INTEGER PRIMARY KEY, ref_audio_path TEXT)")
        await conn.execute("INSERT INTO tts_cache_entries VALUES (?, ?, ?)", ("old_k", str(old_file), old_ts))
        await conn.execute("INSERT INTO tts_cache_entries VALUES (?, ?, ?)", ("new_k", str(new_file), new_ts))
        await conn.execute("INSERT INTO voice_profiles (ref_audio_path) VALUES (?)", ("/some/dir/Ref_Voice.WAV",))
        await conn.execute("INSERT INTO voice_profiles (ref_audio_path) VALUES (?)", (None,))
        await conn.commit()

        protected = await audio_cleaner._fetch_protected_audio_names(conn)
        assert protected == {"ref_voice.wav"}

        cutoff = time.time() - (7 * 86400)
        evicted_count, evicted_keys = await audio_cleaner._clean_lru_cache_from_db(conn, cache_dir, cutoff, protected)
        assert evicted_count == 1
        assert evicted_keys == ["old_k"]
        assert not old_file.exists()
        assert new_file.exists()

        cur = await conn.execute("SELECT cache_key FROM tts_cache_entries")
        remaining = [r[0] for r in await cur.fetchall()]
        assert remaining == ["new_k"]


@pytest.mark.asyncio
async def test_run_audio_cleanup_cycle_skips_when_db_unavailable(tmp_path: Path) -> None:
    async def failing_get_db():
        raise RuntimeError("db down")
        yield  # pragma: no cover

    with (
        patch.object(audio_cleaner, "_flush_pending_cache_touches", new=AsyncMock()),
        patch.object(audio_cleaner, "_resolve_get_db", return_value=failing_get_db),
        patch.object(audio_cleaner, "_scan_and_clean") as scan_mock,
    ):
        await audio_cleaner._run_audio_cleanup_cycle(tmp_path)
        scan_mock.assert_not_called()


# ============================================================================
# tts_options tests
# ============================================================================


def test_validate_user_tts_options_valid_and_empty() -> None:
    assert validate_user_tts_options(None) == {}
    assert validate_user_tts_options({}) == {}
    valid = {
        "speed_factor": 1.2,
        "top_k": 20,
        "top_p": 0.9,
        "temperature": 0.8,
        "batch_size": 4,
        "seed": -1,
        "voice_profile_id": 10,
        "text_lang": "ja",
        "preset": "balanced",
    }
    assert validate_user_tts_options(valid) == valid


@pytest.mark.parametrize(
    ("bad_options", "err_match"),
    [
        (["not", "a", "dict"], "必须是对象"),
        ({f"k{i}": i for i in range(26)}, "参数数量超限"),
        ({"unknown_param": 1}, "禁止未知或非法的 TTS 参数"),
        ({"speed_factor": "abc"}, "必须是数字"),
        ({"speed_factor": 0.05}, "超出允许范围"),
        ({"speed_factor": 3.5}, "超出允许范围"),
        ({"top_k": 0}, "超出允许范围"),
        ({"voice_profile_id": "bad"}, "必须是整数"),
        ({"voice_profile_id": 0}, "超出允许范围"),
        ({"text_lang": "x" * 33}, "长度超限"),
        ({"prompt_text": "hello\x00world"}, "非法控制字符"),
    ],
)
def test_validate_user_tts_options_failures(bad_options: object, err_match: str) -> None:
    with pytest.raises(ValueError, match=err_match):
        validate_user_tts_options(bad_options)  # type: ignore[arg-type]


def test_resolve_default_text_split_method() -> None:
    assert resolve_default_text_split_method(None, None) == DEFAULT_SPLIT_METHOD
    assert resolve_default_text_split_method("短い", {"cut_option": "  CUT3  "}) == "cut3"
    assert resolve_default_text_split_method("短い", {"how_to_cut": "   "}) == "cut0"
    assert resolve_default_text_split_method("あ" * 80, None) == "cut0"
    assert resolve_default_text_split_method("あ" * 81, None) == "cut2"


def test_resolve_tts_options_presets_aliases_clamping_and_adaptive() -> None:
    defaults = resolve_tts_options(None)
    assert defaults["speed_factor"] == TTS_PRESETS[DEFAULT_PRESET]["speed_factor"]
    assert defaults["text_lang"] == DEFAULT_LANGUAGE
    assert defaults["ai_adaptive_voice"] is False

    # Adaptive mode clamps tighter than static ranges
    adaptive = resolve_tts_options(
        {
            "preset": "High Quality",
            "speed": 5.0,
            "temp": 0.1,
            "top_k": 99,
            "top_p": 0.1,
            "fragment_interval": 4.0,
            "batch_size": 8,
            "aiAdaptiveVoice": True,
            "stream_mode": 2,
            "refer_audio_path": "ref.wav",
            "refer_text": "hello",
            "refer_language": "zh",
            "text_language": "en",
        }
    )
    assert adaptive["speed_factor"] == 1.5
    assert adaptive["temperature"] == 0.6
    assert adaptive["top_k"] == 50
    assert adaptive["top_p"] == 0.5
    assert adaptive["fragment_interval"] == 1.0
    assert adaptive["batch_size"] == 8
    assert adaptive["streaming_mode"] == 2
    assert adaptive["ref_audio_path"] == "ref.wav"
    assert adaptive["prompt_text"] == "hello"
    assert adaptive["prompt_lang"] == "zh"
    assert adaptive["text_lang"] == "en"


def test_extract_weight_spec_from_dict_object_and_invalid() -> None:
    with patch("galgame2voice.services.tts_options.resolve_weight_file_path", side_effect=lambda p: f"/abs/{p}"):
        spec_dict = _extract_weight_spec(
            {
                "name": "Alice",
                "gpt_weights_path": "a.ckpt",
                "sovits_weights_path": "b.pth",
                "ref_audio_path": "ref.wav",
                "prompt_text": "hi",
                "prompt_lang": "ja",
                "text_lang": "zh",
            }
        )
        assert isinstance(spec_dict, VoiceProfileWeightSpec)
        assert spec_dict.gpt_weights_path == "/abs/a.ckpt"
        assert spec_dict.refer_audio_path == "ref.wav"
        assert spec_dict.text_language == "zh"

        obj = SimpleNamespace(
            name="Bob",
            gpt_weights_path="c.ckpt",
            sovits_weights_path="d.pth",
            refer_audio_path="bob.wav",
            refer_text="yo",
        )
        spec_obj = _extract_weight_spec(obj)
        assert spec_obj.name == "Bob"
        assert spec_obj.sovits_weights_path == "/abs/d.pth"
        assert spec_obj.refer_language == DEFAULT_LANGUAGE

    with pytest.raises(ValueError, match="Cannot extract weight spec"):
        _extract_weight_spec(12345)
