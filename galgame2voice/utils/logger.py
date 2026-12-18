"""
Security-hardened logging module for galgame2voice.
Provides zero-leakage masking filter, masking formatter, and traceback sanitization.
"""

import logging
import logging.handlers
import sys
from pathlib import Path
from typing import Any

from galgame2voice.utils.log_masking import (
    DATABASE_BUSY_MESSAGE,
    DISK_FULL_MESSAGE,
    FILE_IN_USE_MESSAGE,
    NO_WRITE_PERMISSION_MESSAGE,
    READ_ONLY_MESSAGE,
    MaskingFilter,
    MaskingFormatter,
    describe_database_write_error,
    describe_storage_error,
    sanitize_error_detail,
)

__all__ = [
    "DATABASE_BUSY_MESSAGE",
    "DISK_FULL_MESSAGE",
    "FILE_IN_USE_MESSAGE",
    "NO_WRITE_PERMISSION_MESSAGE",
    "READ_ONLY_MESSAGE",
    "MaskingFilter",
    "MaskingFormatter",
    "describe_database_write_error",
    "describe_storage_error",
    "resolve_log_level",
    "sanitize_error_detail",
    "setup_logger",
]


class _QuietRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """Reports a failed log-file write once, as one Chinese line, instead of a traceback per record.

    The stdlib handleError prints the traceback and the raw record arguments, which skip masking.
    """

    _failure_reported = False

    def emit(self, record: logging.LogRecord) -> None:
        self._emit_failed = False
        super().emit(record)
        if not self._emit_failed:
            self._failure_reported = False

    def handleError(self, record: logging.LogRecord) -> None:
        self._emit_failed = True
        if self._failure_reported or not sys.stderr:
            return
        self._failure_reported = True
        reason = describe_storage_error(sys.exc_info()[1]) or "日志文件暂时无法写入。"
        try:
            sys.stderr.write(f"[提示] 没能写入日志文件 {self.baseFilename}：{reason}程序会继续运行。\n")
        except Exception:
            pass


_LOG_LEVEL_NAMES = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "WARN": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
    "FATAL": logging.CRITICAL,
}


def resolve_log_level(value: Any) -> tuple[int, str | None]:
    """Return (level, canonical name), or (INFO, None) when the value is not a level.

    Accepts names in any case with surrounding spaces, and the numbers 10 to 50.
    """
    text = str(value if value is not None else "").strip().upper()
    if text in _LOG_LEVEL_NAMES:
        level = _LOG_LEVEL_NAMES[text]
        return level, logging.getLevelName(level)
    if text.isdigit() and int(text) in _LOG_LEVEL_NAMES.values():
        level = int(text)
        return level, logging.getLevelName(level)
    return logging.INFO, None


def setup_logger(
    log_level: str = "INFO",
    logs_dir: Path | None = None,
    log_to_file: bool = True,
) -> logging.Logger:
    """
    Configures and initializes the root logger and Uvicorn loggers with
    the zero-leakage MaskingFilter and MaskingFormatter.
    """
    level, level_name = resolve_log_level(log_level)
    masking_filter = MaskingFilter()

    # Formatter: [Timestamp] [LEVEL] [logger_name]: message (with Zero-Leakage Masking)
    formatter = MaskingFormatter(
        fmt="%(asctime)s [%(levelname)s] [%(name)s]: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    # Root Logger Configuration
    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    # Clear existing handlers to prevent duplicate output
    for handler in root_logger.handlers[:]:
        root_logger.removeHandler(handler)

    # Console Handler (sys.stdout)
    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(level)
    console_handler.setFormatter(formatter)
    console_handler.addFilter(masking_filter)
    root_logger.addHandler(console_handler)

    # File Handler (Optional rotating file in logs/)
    if log_to_file and logs_dir:
        logs_dir = Path(logs_dir)
        logs_dir.mkdir(parents=True, exist_ok=True)
        log_file = logs_dir / "galgame2voice.log"
        file_handler = _QuietRotatingFileHandler(
            filename=str(log_file),
            maxBytes=10 * 1024 * 1024,  # 10 MB per file
            backupCount=5,
            encoding="utf-8",
        )
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        file_handler.addFilter(masking_filter)
        root_logger.addHandler(file_handler)

    # Apply MaskingFilter and MaskingFormatter to Uvicorn Loggers
    for uvicorn_logger_name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        uv_logger = logging.getLogger(uvicorn_logger_name)
        uv_logger.addFilter(masking_filter)
        for h in uv_logger.handlers:
            h.addFilter(masking_filter)
            h.setFormatter(formatter)

    # Suppress chatty external loggers from flooding terminal output
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    logger = logging.getLogger("galgame2voice")
    if level_name is None:
        logger.warning(
            "GALGAME2VOICE_LOG_LEVEL=%r 不是可用的日志级别，已按 INFO 记录。可用：DEBUG、INFO、WARNING、ERROR、CRITICAL。",
            log_level,
        )
        level_name = "INFO"
    logger.info("Logging initialized at level %s with zero-leakage security filter and formatter", level_name)
    return logger
