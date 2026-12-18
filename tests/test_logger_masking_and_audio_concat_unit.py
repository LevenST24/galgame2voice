"""Unit tests for galgame2voice.utils.logger and galgame2voice.utils.audio_concat."""

from __future__ import annotations

import errno
import io
import logging
import sqlite3
import sys
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from galgame2voice.utils import audio_concat
from galgame2voice.utils.logger import (
    DATABASE_BUSY_MESSAGE,
    DISK_FULL_MESSAGE,
    FILE_IN_USE_MESSAGE,
    NO_WRITE_PERMISSION_MESSAGE,
    READ_ONLY_MESSAGE,
    MaskingFilter,
    MaskingFormatter,
    _QuietRotatingFileHandler,
    describe_database_write_error,
    describe_storage_error,
    resolve_log_level,
    sanitize_error_detail,
    setup_logger,
)


def _write_wav(
    path: Path,
    *,
    nchannels: int = 1,
    sampwidth: int = 2,
    framerate: int = 16000,
    frames: bytes = b"\x10\x00" * 400,
) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(nchannels)
        w.setsampwidth(sampwidth)
        w.setframerate(framerate)
        w.writeframes(frames)
    return path


class TestMaskingFilterAndFormatter:
    @pytest.mark.parametrize(
        ("raw", "expected_absent", "expected_present"),
        [
            ("", None, ""),
            ("sk-abc123456789xyz1", "123456789", "sk-abc****xyz1"),
            ("sk-12345678", "12345678", "sk-****[MASKED]"),
            (f"AIzaSyABCD{'x' * 26}WXYZ", "x" * 10, "AIzaSyABCD****WXYZ"),
            ("AIzaSy12345678", "12345678", "AIzaSy****[MASKED]"),
            (f"hf_abc{'z' * 16}1234", "z" * 10, "hf_abc****1234"),
            ("hf_12345678", "12345678", "hf_****[MASKED]"),
            ("Authorization: Bearer secret_token_12345", "secret_token_12345", "Bearer [MASKED_TOKEN]"),
            (
                "https://api.telegram.org/bot123456789:ABCDEFghij1234567890/getMe",
                "ABCDEFghij",
                "https://api.telegram.org/bot[MASKED_TELEGRAM_TOKEN]/getMe",
            ),
            (
                "bot 123456789:ABCDEFghij1234567890_xyz",
                "ABCDEFghij",
                "123456789:[MASKED_TELEGRAM_TOKEN]",
            ),
            ("https://example.com/cb?api_key=mysecret&ok=1", "mysecret", "api_key=[MASKED]&ok=1"),
            ('{"api_key": "supersecret"}', "supersecret", '"api_key": "****"'),
            ("Console token: my_secret_99", "my_secret_99", "Console token: ****"),
            ("socks5://alice:hunter2@proxy.local:1080", "hunter2", "socks5://alice:****@proxy.local:1080"),
            ("xai-1234567890", "1234567890", "xai-****[MASKED]"),
            (f"{'a' * 32}.secretpart123", "secretpart123", "****[MASKED]"),
            ("Incorrect API key provided: sk-wrongkey99", "wrongkey99", "Incorrect API key provided: ****"),
        ],
    )
    def test_sanitize_masks_secrets(self, raw: str, expected_absent: str | None, expected_present: str) -> None:
        sanitized = MaskingFilter.sanitize(raw)
        assert expected_present in sanitized if expected_present else sanitized == ""
        if expected_absent:
            assert expected_absent not in sanitized

    def test_filter_sanitizes_msg_and_tuple_or_dict_args(self) -> None:
        flt = MaskingFilter()
        rec_tuple = logging.LogRecord("test", logging.INFO, __file__, 1, "key=%s n=%d", ("sk-12345678", 42), None)
        assert flt.filter(rec_tuple) is True
        assert rec_tuple.args == ("sk-****[MASKED]", 42)

        rec_dict = logging.LogRecord("test", logging.INFO, __file__, 1, "tok=%(t)s", ({"t": "Bearer abcdefghij"},), None)
        assert flt.filter(rec_dict) is True
        assert rec_dict.args == {"t": "Bearer [MASKED_TOKEN]"}

    def test_formatter_sanitizes_message_exception_and_stack(self) -> None:
        fmt = MaskingFormatter("%(levelname)s:%(message)s")
        try:
            raise RuntimeError("failed with sk-12345678")
        except RuntimeError:
            ei = sys.exc_info()
            rec = logging.LogRecord(
                "test",
                logging.ERROR,
                __file__,
                10,
                "Bearer secret_tok_999",
                (),
                ei,
                sinfo="stack with xai-abcdefgh",
            )
        rendered = fmt.format(rec)
        assert "12345678" not in rendered
        assert "secret_tok_999" not in rendered
        assert "abcdefgh" not in rendered
        assert "sk-****[MASKED]" in rendered


class TestStorageAndDatabaseErrors:
    def test_describe_storage_error_variants(self) -> None:
        assert describe_storage_error(None) is None
        assert describe_storage_error(OSError(errno.ENOSPC, "no space")) == DISK_FULL_MESSAGE
        assert describe_storage_error(OSError(errno.EROFS, "ro")) == READ_ONLY_MESSAGE

        win_full = OSError("disk full")
        win_full.winerror = 112
        assert describe_storage_error(win_full) == DISK_FULL_MESSAGE

        assert describe_storage_error("WinError 39 occurred") == DISK_FULL_MESSAGE
        assert describe_storage_error("errno=28") == DISK_FULL_MESSAGE
        assert describe_storage_error("attempt to write a readonly database") == READ_ONLY_MESSAGE
        assert describe_storage_error("errno: 30") == READ_ONLY_MESSAGE
        assert describe_storage_error("some other error") is None

    def test_describe_database_write_error_variants(self) -> None:
        assert describe_database_write_error(ValueError("bad")) is None
        assert describe_database_write_error(OSError(errno.ENOSPC, "full")) == DISK_FULL_MESSAGE

        in_use = OSError("sharing violation")
        in_use.winerror = 32
        assert describe_database_write_error(in_use) == FILE_IN_USE_MESSAGE
        assert describe_database_write_error(PermissionError("denied")) == NO_WRITE_PERMISSION_MESSAGE
        assert describe_database_write_error(sqlite3.OperationalError("database is locked")) == DATABASE_BUSY_MESSAGE
        assert (
            describe_database_write_error(sqlite3.OperationalError("unable to open database file"))
            == NO_WRITE_PERMISSION_MESSAGE
        )
        assert describe_database_write_error(sqlite3.OperationalError("syntax error")) is None

    def test_sanitize_error_detail(self) -> None:
        assert sanitize_error_detail(None) == ""
        assert "sk-****[MASKED]" in sanitize_error_detail("bad key sk-12345678")
        err = OSError(errno.ENOSPC, "no space left on device sk-12345678")
        detail = sanitize_error_detail(err)
        assert detail.startswith(DISK_FULL_MESSAGE)
        assert "12345678" not in detail


class TestLoggerSetupAndLevel:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("debug", (logging.DEBUG, "DEBUG")),
            (" warn ", (logging.WARNING, "WARNING")),
            ("FATAL", (logging.CRITICAL, "CRITICAL")),
            ("40", (logging.ERROR, "ERROR")),
            ("invalid", (logging.INFO, None)),
            (None, (logging.INFO, None)),
        ],
    )
    def test_resolve_log_level(self, raw: object, expected: tuple[int, str | None]) -> None:
        assert resolve_log_level(raw) == expected

    def test_quiet_rotating_file_handler_reports_once_per_failure_streak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        log_file = tmp_path / "app.log"
        handler = _QuietRotatingFileHandler(str(log_file), maxBytes=1024, backupCount=1, encoding="utf-8")
        stderr_buf = io.StringIO()
        monkeypatch.setattr(sys, "stderr", stderr_buf)

        rec = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
        handler.handleError(rec)
        handler.handleError(rec)
        assert stderr_buf.getvalue().count("[提示] 没能写入日志文件") == 1

        handler.emit(rec)
        assert handler._failure_reported is False
        handler.close()

    def test_setup_logger_with_file_and_invalid_level(self, tmp_path: Path) -> None:
        root = logging.getLogger()
        orig_handlers = root.handlers[:]
        try:
            logger = setup_logger(log_level="BOGUS", logs_dir=tmp_path, log_to_file=True)
            assert logger.name == "galgame2voice"
            assert (tmp_path / "galgame2voice.log").exists()
            assert logging.getLogger("httpx").level == logging.WARNING
        finally:
            for h in root.handlers[:]:
                root.removeHandler(h)
                h.close()
            for h in orig_handlers:
                root.addHandler(h)


class TestAudioConcat:
    def test_collect_valid_chunks_filters_invalid_and_mismatched(self, tmp_path: Path) -> None:
        c1 = _write_wav(tmp_path / "c1.wav", framerate=16000)
        c_mismatch = _write_wav(tmp_path / "c2.wav", framerate=22050)
        c_corrupt = tmp_path / "corrupt.wav"
        c_corrupt.write_bytes(b"not a wav")
        missing = tmp_path / "missing.wav"

        valid, params = audio_concat._collect_valid_chunks(["", missing, c_corrupt, c1, c_mismatch])
        assert valid == [c1]
        assert params is not None
        assert params.framerate == 16000

    def test_apply_micro_fade_boundary_and_smoothing(self) -> None:
        params_8bit = SimpleNamespace(nchannels=1, sampwidth=1, framerate=16000)
        raw_8 = b"\x80" * 100
        assert audio_concat._apply_micro_fade(raw_8, params_8bit) == raw_8

        params_16 = SimpleNamespace(nchannels=1, sampwidth=2, framerate=16000)
        too_short = b"\x10\x00" * 2
        assert audio_concat._apply_micro_fade(too_short, params_16) == too_short

        unaligned = b"\x10\x00\x01"
        assert audio_concat._apply_micro_fade(unaligned, params_16) == unaligned

        frames = b"\x00\x10" * 400
        faded = audio_concat._apply_micro_fade(frames, params_16)
        assert len(faded) == len(frames)
        assert faded[:2] == b"\x00\x00"
        assert faded[-2:] == b"\x00\x00"

    def test_build_silence_bytes(self) -> None:
        p1 = SimpleNamespace(nchannels=2, sampwidth=1, framerate=1000)
        assert audio_concat._build_silence_bytes(p1, 0.0) == b""
        assert audio_concat._build_silence_bytes(p1, 0.01) == b"\x80" * 20

        p2 = SimpleNamespace(nchannels=1, sampwidth=2, framerate=1000)
        assert audio_concat._build_silence_bytes(p2, 0.01) == b"\x00" * 20

    def test_concat_wav_files_success_and_pause(self, tmp_path: Path) -> None:
        out = tmp_path / "nested" / "out.wav"
        assert audio_concat.concat_wav_files([], out) is False
        assert audio_concat.concat_wav_files([tmp_path / "nope.wav"], out) is False

        c1 = _write_wav(tmp_path / "c1.wav", framerate=1000, frames=b"\x01\x00" * 100)
        c_empty = _write_wav(tmp_path / "c_empty.wav", framerate=1000, frames=b"")
        c2 = _write_wav(tmp_path / "c2.wav", framerate=1000, frames=b"\x02\x00" * 100)

        assert audio_concat.concat_wav_files([c1, c_empty, c2], out, pause_duration=0.05) is True
        with wave.open(str(out), "rb") as w:
            # 100 + 50 (pause) + 50 (pause before c2) + 100 = 300 frames
            assert w.getnframes() == 300

    def test_concat_wav_files_cleans_up_on_write_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        c1 = _write_wav(tmp_path / "c1.wav", framerate=1000, frames=b"\x01\x00" * 100)
        out = tmp_path / "out.wav"

        def boom(*_args: object, **_kwargs: object) -> bytes:
            raise RuntimeError("write failure")

        monkeypatch.setattr(audio_concat, "_apply_micro_fade", boom)
        assert audio_concat.concat_wav_files([c1], out) is False
        assert not out.exists()
