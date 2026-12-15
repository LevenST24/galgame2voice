"""Unit tests for galgame2voice.services.tts_cache_key and engine_state."""

from __future__ import annotations

import asyncio
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from galgame2voice.services import engine_state
from galgame2voice.services import tts_cache_key as cache_mod
from galgame2voice.services.sovits_endpoint import SovitsEndpoint


# ---------------------------------------------------------------------------
# tts_cache_key: WAV integrity, profile extraction, atomic write, cache key
# ---------------------------------------------------------------------------


def test_is_corrupt_cached_wav():
    assert cache_mod._is_corrupt_cached_wav(b"RIFF\x00\x00\x00\x00WAVE", 0) is True
    assert cache_mod._is_corrupt_cached_wav(b"\x00\x00\x00\x00" + b"12345678", 100) is True

    # Valid RIFF header: riff_size = 36, total file_size = 44
    valid_hdr = b"RIFF" + struct.pack("<I", 36) + b"WAVE"
    assert cache_mod._is_corrupt_cached_wav(valid_hdr, 44) is False
    assert cache_mod._is_corrupt_cached_wav(valid_hdr, 43) is True
    assert cache_mod._is_corrupt_cached_wav(valid_hdr, 20) is True

    # Non-RIFF non-zero header with positive size is not flagged as corrupt WAV
    assert cache_mod._is_corrupt_cached_wav(b"OggS\x00\x02\x00\x00\x00\x00\x00\x00", 128) is False


def test_cached_wav_intact_sync(tmp_path: Path):
    good = tmp_path / "good.wav"
    good.write_bytes(b"RIFF" + struct.pack("<I", 36) + b"WAVE" + b"\x00" * 32)
    assert cache_mod._cached_wav_intact_sync(good, good.stat().st_size) is True
    assert good.exists()

    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"\x00" * 16)
    assert cache_mod._cached_wav_intact_sync(bad, 16) is False
    assert not bad.exists()

    assert cache_mod._cached_wav_intact_sync(tmp_path / "missing.wav", 64) is False


def test_get_prof_val_and_extract_fields():
    assert cache_mod._get_prof_val(None, "x", "d") == "d"
    assert cache_mod._get_prof_val({"x": 1}, "x", "d") == 1
    assert cache_mod._get_prof_val(SimpleNamespace(x=2), "x", "d") == 2

    prof = SimpleNamespace(
        id=7,
        gpt_weights_path="p.ckpt",
        sovits_weights_path="p.pth",
        ref_audio_path="p.wav",
        prompt_text="prof_prompt",
        prompt_lang="ja",
        text_lang="ja",
    )
    fields = cache_mod._extract_voice_profile_cache_fields(
        {"_profile_prompt_resolved": True, "prompt_text": ""},
        prof,
    )
    assert fields["voice_profile_id"] == 7
    assert fields["gpt_weights"] == "p.ckpt"
    assert fields["prompt_text"] == ""


def test_write_audio_file_sync_atomic_and_retry(tmp_path: Path):
    target = tmp_path / "nested" / "out.wav"
    cache_mod._write_audio_file_sync(target, b"RIFFdata")
    assert target.read_bytes() == b"RIFFdata"
    assert list(target.parent.glob("*.tmp.wav")) == []

    # Transient PermissionError then success
    attempts = {"n": 0}
    orig_replace = Path.replace

    def flaky_replace(self: Path, dst: Path) -> Path:
        attempts["n"] += 1
        if attempts["n"] < 2:
            raise PermissionError("locked")
        return orig_replace(self, dst)

    target2 = tmp_path / "out2.wav"
    with patch.object(Path, "replace", flaky_replace):
        cache_mod._write_audio_file_sync(target2, b"OK")
    assert target2.read_bytes() == b"OK"

    # Exhausts 5 retries and cleans up temp file
    with patch.object(Path, "replace", side_effect=PermissionError("locked")):
        with pytest.raises(PermissionError):
            cache_mod._write_audio_file_sync(tmp_path / "fail.wav", b"FAIL")
    assert list(tmp_path.glob("*.tmp.wav")) == []


def test_compute_tts_cache_key_determinism_and_sensitivity(tmp_path: Path):
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"

    k1, clean1, h1 = cache_mod.compute_tts_cache_key(
        "  hello  ",
        options={"speed_factor": 1.0, "seed": 42},
        db_path=db_a,
        normalize_fn=lambda s: s.strip(),
    )
    k2, clean2, h2 = cache_mod.compute_tts_cache_key(
        "  hello  ",
        options={"speed_factor": 1.0, "seed": 42},
        db_path=db_a,
        normalize_fn=lambda s: s.strip(),
    )
    assert (k1, clean1, h1) == (k2, clean2, h2)

    # Cached normalized text used when source matches
    k_cached, clean_cached, _ = cache_mod.compute_tts_cache_key(
        "raw",
        options={"_normalized_text": "hello", "_normalized_source_text": "raw", "speed_factor": 1.0, "seed": 42},
        db_path=db_a,
        normalize_fn=lambda _: pytest.fail("should not normalize"),
    )
    assert k_cached == k1 and clean_cached == "hello"

    # Different db_path, speed, or >80 char text changes key
    k_db, _, _ = cache_mod.compute_tts_cache_key("hello", {"speed_factor": 1.0, "seed": 42}, db_path=db_b, normalize_fn=str.strip)
    k_spd, _, _ = cache_mod.compute_tts_cache_key("hello", {"speed_factor": 1.2, "seed": 42}, db_path=db_a, normalize_fn=str.strip)
    k_long, _, _ = cache_mod.compute_tts_cache_key("a" * 81, {"seed": 42}, db_path=db_a, normalize_fn=str.strip)
    assert len({k1, k_db, k_spd, k_long}) == 4


# ---------------------------------------------------------------------------
# engine_state: restart lock/guard & probe_gpt_sovits
# ---------------------------------------------------------------------------


def test_engine_restart_lock_and_guard():
    ep_match = SovitsEndpoint(base_url="http://127.0.0.1:9880", host="127.0.0.1", port=9880, scheme="http", source="default")
    ep_other = SovitsEndpoint(base_url="http://127.0.0.1:9881", host="127.0.0.1", port=9881, scheme="http", source="default")

    assert engine_state.is_restarting_endpoint(ep_match) is False

    lock = engine_state.try_begin_engine_restart("http://127.0.0.1:9880")
    assert lock is not None
    try:
        assert engine_state.try_begin_engine_restart("http://127.0.0.1:9880") is None
        assert engine_state.is_restarting_endpoint(ep_match) is True
        assert engine_state.is_restarting_endpoint(ep_other) is False
    finally:
        engine_state.finish_engine_restart(lock)

    assert engine_state.is_restarting_endpoint(ep_match) is False

    with pytest.raises(RuntimeError):
        with engine_state.engine_restart_guard("http://127.0.0.1:9880"):
            assert engine_state.is_restarting_endpoint(ep_match) is True
            raise RuntimeError("boom")
    assert engine_state.is_restarting_endpoint(ep_match) is False


def test_probe_gpt_sovits_invalid_scheme():
    res = asyncio.run(engine_state.probe_gpt_sovits("ftp://127.0.0.1:9880"))
    assert res.status == "unreachable"
    assert "scheme must be http or https" in (res.error or "")


def test_probe_gpt_sovits_default_client_and_hooks():
    fake_client = MagicMock()
    fake_client.base_url = "http://127.0.0.1:9880"
    fake_client.check_health = AsyncMock(
        return_value={"connected": True, "url": "http://127.0.0.1:9880", "error": None}
    )

    get_launch = MagicMock(return_value="launch-obj")
    mark_ready = MagicMock()
    engine_state.register_launch_state_hooks(get_launch, mark_ready)

    try:
        with patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", return_value=fake_client):
            res = asyncio.run(engine_state.probe_gpt_sovits("http://127.0.0.1:9880"))
        assert res.status == "reachable"
        mark_ready.assert_called_once_with("launch-obj", "http://127.0.0.1:9880")

        fake_client.check_health = AsyncMock(
            return_value={"connected": False, "status": "busy", "error": "busy"}
        )
        with patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", return_value=fake_client):
            res_busy = asyncio.run(engine_state.probe_gpt_sovits("http://127.0.0.1:9880"))
        assert res_busy.status == "busy"
    finally:
        engine_state._get_managed_launch_for_url = None
        engine_state._mark_engine_launch_ready = None


def test_probe_gpt_sovits_custom_target_variants():
    fake_client = MagicMock()
    fake_client.base_url = "http://127.0.0.1:9880"

    mock_http = AsyncMock()
    mock_http.__aenter__.return_value = mock_http
    mock_http.__aexit__.return_value = None

    with (
        patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", return_value=fake_client),
        patch.object(httpx, "AsyncClient", return_value=mock_http),
    ):
        mock_http.get = AsyncMock(return_value=SimpleNamespace(status_code=200))
        res_ok = asyncio.run(engine_state.probe_gpt_sovits("http://127.0.0.1:9881"))
        assert res_ok.status == "reachable"

        mock_http.get = AsyncMock(return_value=SimpleNamespace(status_code=503))
        res_503 = asyncio.run(engine_state.probe_gpt_sovits("http://127.0.0.1:9881"))
        assert res_503.status == "unreachable"
        assert "503" in (res_503.error or "")

        mock_http.get = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
        res_busy = asyncio.run(engine_state.probe_gpt_sovits("http://127.0.0.1:9881"))
        assert res_busy.status == "busy"

        mock_http.get = AsyncMock(side_effect=httpx.ConnectError("refused"))
        res_conn = asyncio.run(engine_state.probe_gpt_sovits("http://127.0.0.1:9881"))
        assert res_conn.status == "unreachable"
        assert "ConnectError" in (res_conn.error or "")
