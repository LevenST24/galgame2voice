"""Unit tests for profiler and media_urls."""

import builtins
import time
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from galgame2voice.security import media_urls
from galgame2voice.utils.profiler import ChatTurnProfiler, is_profiling_enabled


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("1", True),
        (" TRUE ", True),
        ("Yes", True),
        ("on", True),
        ("0", False),
        ("false", False),
        ("", False),
        ("off", False),
    ],
)
def test_is_profiling_enabled(monkeypatch: pytest.MonkeyPatch, raw: str, expected: bool) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROFILE", raw)
    assert is_profiling_enabled() is expected


def test_profiler_idempotency_and_to_dict(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([10.0, 10.1, 10.2, 10.3, 10.4, 10.5, 10.6, 10.7, 10.8, 10.9, 11.0])
    monkeypatch.setattr(time, "perf_counter", lambda: next(ticks))

    profiler = ChatTurnProfiler(turn_id="t1", enabled=False)
    assert profiler.generate_report() == ""

    profiler.record_llm_first_token()
    profiler.record_llm_first_token()  # ignored
    profiler.record_first_sentence()
    profiler.record_tts_dispatch(0)
    profiler.record_upstream_first_byte()
    profiler.record_tts_inference(0, cached=True, queue_wait_ms=-5.0)
    profiler.record_tts_inference(1, cached=False, queue_wait_ms=99.0, synth_ms=50.0)
    profiler.record_app_first_chunk()
    profiler.record_first_audio()  # ignored
    profiler.record_frontend_delivered()
    profiler.record_playback_started()

    data = profiler.to_dict()
    assert data["turn_id"] == "t1"
    assert data["t1_ttft_ms"] == 100.0
    assert data["t2_first_sentence_ms"] == 200.0
    assert data["t3_tts_dispatch_ms"] == 300.0
    assert data["t4_upstream_first_byte_ms"] == 400.0
    assert data["tts_infer_done_ms"] == 500.0
    assert data["first_tts_queue_wait_ms"] == 0.0
    assert data["first_tts_synth_ms"] == 200.0
    assert data["first_tts_cached"] is True
    assert data["cache_hits"] == [0]
    assert data["cache_misses"] == [1]
    assert data["cached_chunks"] == 1
    assert data["generated_chunks"] == 1
    assert data["cache_hit_rate"] == 0.5
    assert data["chunk_count"] == 2
    assert data["passed_target"] is True


def test_profiler_empty_and_render_ascii(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "perf_counter", lambda: 100.0)
    profiler = ChatTurnProfiler(turn_id="empty", enabled=True)
    data = profiler.to_dict()
    assert data["passed_target"] is None
    assert data["cache_hit_rate"] == 0.0
    assert profiler._format_bar(10.0, 0.0) == ""

    report = profiler.generate_report()
    assert "n/a (no audio this turn)" in report
    assert "None (full neural synthesis)" in report


def test_compute_bucketed_expiry_clamps_minimum_12h() -> None:
    # 1000s into an hour -> next hour is 3600
    assert media_urls.compute_bucketed_expiry(now=1000.0, validity_hours=1) == 3600 + 12 * 3600
    assert media_urls.compute_bucketed_expiry(now=1000.0, validity_hours=24) == 3600 + 24 * 3600


def test_generate_and_verify_media_signature() -> None:
    key = b"k" * 32
    exp = 2000
    sig = media_urls.generate_media_signature("/sprites/a b.png", exp, v="1", key=key)
    assert sig is not None and len(sig) == 64

    assert media_urls.verify_media_url_signature("/sprites/a b.png", exp, "1", sig.upper(), now=2000.0, key=key) is True
    assert media_urls.verify_media_url_signature("/sprites/a b.png", exp, "1", sig, now=2000.1, key=key) is False
    assert media_urls.verify_media_url_signature("/sprites/other.png", exp, "1", sig, now=1000.0, key=key) is False
    assert media_urls.verify_media_url_signature("/sprites/a b.png", exp, "2", sig, now=1000.0, key=key) is False
    assert media_urls.verify_media_url_signature("/sprites/a b.png", "not-int", "1", sig, now=1000.0, key=key) is False
    assert media_urls.verify_media_url_signature("/sprites/a b.png", exp, "1", "short", now=1000.0, key=key) is False
    assert media_urls.verify_media_url_signature("/sprites/a b.png", exp, "1", "é" * 64, now=1000.0, key=key) is False


def test_sign_media_url_with_and_without_key(monkeypatch: pytest.MonkeyPatch) -> None:
    key = b"s" * 32
    monkeypatch.setattr(media_urls, "get_media_signing_key", lambda: key)

    signed = media_urls.sign_media_url("/media/bg%201.png", v="v 1", now=100.0)
    parsed = urlparse(signed)
    qs = parse_qs(parsed.query)
    assert qs["v"] == ["v 1"]
    assert media_urls.verify_media_url_signature("/media/bg 1.png", qs["exp"][0], "v 1", qs["sig"][0], now=100.0, key=key)

    signed_no_v = media_urls.sign_media_url("/media/bg.png", v=None, now=100.0)
    assert "v=" not in signed_no_v

    monkeypatch.setattr(media_urls, "get_media_signing_key", lambda: None)
    assert media_urls.sign_media_url("/media/bg.png", v="42") == "/media/bg.png?v=42"
    assert media_urls.sign_media_url("/media/bg.png", v=None) == "/media/bg.png"


def test_load_media_signing_key_fallback_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(media_urls, "_cached_key", None)
    monkeypatch.setattr(media_urls, "_warned_missing_key", False)

    real_import = builtins.__import__

    def _failing_crypto_import(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "galgame2voice.security.crypto":
            raise RuntimeError("crypto unavailable")
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", _failing_crypto_import)
    monkeypatch.setattr("galgame2voice.config.get_settings", lambda: SimpleNamespace(data_dir=tmp_path))

    key1 = media_urls.get_media_signing_key()
    assert key1 is not None and len(key1) == 32
    assert (tmp_path / media_urls._MEDIA_KEY_FILENAME).read_bytes() == key1
    # Cached on second call
    assert media_urls.get_media_signing_key() == key1
