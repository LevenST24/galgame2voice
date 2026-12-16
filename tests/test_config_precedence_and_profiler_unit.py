"""Unit tests for galgame2voice/config.py and galgame2voice/utils/profiler.py."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from galgame2voice.config import (  # noqa: E402
    InvalidSettingsError,
    Settings,
    detect_env_file_encoding,
    get_settings,
    require_settings,
)
from galgame2voice.utils.profiler import ChatTurnProfiler, is_profiling_enabled  # noqa: E402


# ---------------------------------------------------------------------------
# galgame2voice/config.py tests
# ---------------------------------------------------------------------------


class TestConfigPrecedence:
    def test_defaults_without_env_file(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.chdir(tmp_path)
        for var in (
            "GALGAME2VOICE_HOST",
            "HOST",
            "GALGAME_HOST",
            "GALGAME2VOICE_PORT",
            "PORT",
            "GALGAME_PORT",
            "GALGAME2VOICE_DEBUG",
            "DEBUG",
        ):
            monkeypatch.delenv(var, raising=False)

        settings = Settings(_env_file=None)
        assert settings.host == "127.0.0.1"
        assert settings.port == 8080
        assert settings.debug is False

    def test_env_var_overrides_dotenv_file(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        env_file = tmp_path / ".env"
        env_file.write_text("PORT=9001\nHOST=0.0.0.0\n", encoding="utf-8")

        monkeypatch.setenv("GALGAME2VOICE_PORT", "9123")
        monkeypatch.delenv("GALGAME2VOICE_HOST", raising=False)
        monkeypatch.delenv("HOST", raising=False)
        monkeypatch.delenv("GALGAME_HOST", raising=False)

        settings = Settings(_env_file=env_file)
        assert settings.port == 9123
        assert settings.host == "0.0.0.0"

    def test_alias_choices_precedence(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("GALGAME_HOST", "10.0.0.2")
        monkeypatch.setenv("HOST", "10.0.0.1")
        monkeypatch.setenv("GALGAME2VOICE_HOST", "127.0.0.9")

        settings = Settings(_env_file=None)
        assert settings.host == "127.0.0.9"

    def test_detect_env_file_encoding(self, tmp_path: Path) -> None:
        missing = tmp_path / "missing.env"
        assert detect_env_file_encoding(missing) == "utf-8"

        utf16_file = tmp_path / "utf16.env"
        utf16_file.write_bytes("PORT=8080\n".encode("utf-16"))
        detected = detect_env_file_encoding(utf16_file)
        assert "utf-16" in detected.lower()

    def test_get_settings_and_require_settings_invalid_value(
        self,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
    ) -> None:
        monkeypatch.chdir(tmp_path)
        get_settings.cache_clear()
        try:
            monkeypatch.setenv("GALGAME2VOICE_PORT", "not_an_int")
            with pytest.raises(InvalidSettingsError):
                get_settings()
            with pytest.raises(SystemExit):
                require_settings()
        finally:
            monkeypatch.delenv("GALGAME2VOICE_PORT", raising=False)
            get_settings.cache_clear()


# ---------------------------------------------------------------------------
# galgame2voice/utils/profiler.py tests
# ---------------------------------------------------------------------------


class TestProfiler:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("1", True),
            ("true", True),
            ("YES", True),
            ("on", True),
            ("0", False),
            ("", False),
        ],
    )
    def test_is_profiling_enabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
        value: str,
        expected: bool,
    ) -> None:
        monkeypatch.setenv("GALGAME2VOICE_PROFILE", value)
        assert is_profiling_enabled() is expected

    def test_profiler_initial_state_and_idempotent_checkpoints(self) -> None:
        profiler = ChatTurnProfiler(turn_id="42", enabled=True)
        initial = profiler.to_dict()
        assert initial["turn_id"] == "42"
        assert initial["t1_ttft_ms"] is None
        assert initial["t5_app_ttfa_ms"] is None
        assert initial["passed_target"] is None
        assert initial["chunk_count"] == 0
        assert initial["cache_hit_rate"] == 0.0

        profiler.record_llm_first_token()
        first_t1 = profiler.t_llm_first_token
        profiler.record_llm_first_token()
        assert profiler.t_llm_first_token == first_t1

        profiler.record_first_sentence()
        profiler.record_tts_dispatch(0)
        profiler.record_upstream_first_byte()
        profiler.record_tts_inference(0, cached=True, queue_wait_ms=-5.0, synth_ms=12.34)
        profiler.record_tts_inference(1, cached=False, queue_wait_ms=99.0, synth_ms=50.0)
        profiler.record_app_first_chunk()
        profiler.record_frontend_delivered()
        profiler.record_playback_started()

        data = profiler.to_dict()
        assert data["chunk_count"] == 2
        assert data["cached_chunks"] == 1
        assert data["generated_chunks"] == 1
        assert data["cache_hit_rate"] == 0.5
        assert data["first_tts_queue_wait_ms"] == 0.0
        assert data["first_tts_synth_ms"] == 12.3
        assert data["first_tts_cached"] is True
        assert data["t5_app_ttfa_ms"] is not None
        assert data["passed_target"] in (True, False)

    def test_render_ascii_and_generate_report_bounds(self) -> None:
        disabled = ChatTurnProfiler(turn_id="off", enabled=False)
        assert disabled.generate_report() == ""
        ascii_out = disabled.render_ascii()
        assert "Chat Turn #off" in ascii_out
        assert "n/a (no audio this turn)" in ascii_out

        enabled = ChatTurnProfiler(turn_id="on", enabled=True)
        enabled.record_first_audio()
        report = enabled.generate_report()
        assert "Chat Turn #on" in report
        assert "PASS (<1000ms)" in report or "WARN (>=1000ms)" in report
