"""A full disk must not flood the console with logging tracebacks or print unmasked arguments."""

import errno
import io
import logging
import logging.handlers

import pytest

from galgame2voice.utils.logger import setup_logger

API_KEY = "sk-live-abcdefgh12345678"
HINT = "没能写入日志文件"


class FullDiskRaw(io.RawIOBase):
    def __init__(self):
        self.full = True

    def writable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return 0

    def seek(self, *args):
        return 0

    def write(self, data):
        if self.full:
            raise OSError(errno.ENOSPC, "No space left on device")
        return len(data)


@pytest.fixture
def restore_root_logger():
    root = logging.getLogger()
    saved_level, saved_handlers = root.level, root.handlers[:]
    yield root
    for handler in root.handlers[:]:
        root.removeHandler(handler)
        if handler not in saved_handlers:
            raw = getattr(getattr(getattr(handler, "stream", None), "buffer", None), "raw", None)
            if isinstance(raw, FullDiskRaw):
                raw.full = False  # let close() flush the buffered lines
            handler.close()
    for handler in saved_handlers:
        root.addHandler(handler)
    root.setLevel(saved_level)


def _file_handler_on_full_disk(root, tmp_path):
    setup_logger("INFO", logs_dir=tmp_path)
    handler = next(h for h in root.handlers if isinstance(h, logging.handlers.RotatingFileHandler))
    handler.stream.close()
    raw = FullDiskRaw()
    handler.stream = io.TextIOWrapper(io.BufferedWriter(raw), encoding="utf-8")
    return raw


def _log_failed_requests(count):
    log = logging.getLogger("galgame2voice.services.chat_service")
    for _ in range(count):
        log.warning("Provider request failed: %s", RuntimeError(f"Incorrect API key provided: {API_KEY}"))


def test_full_disk_prints_one_chinese_hint_and_no_key(restore_root_logger, tmp_path, capsys):
    _file_handler_on_full_disk(restore_root_logger, tmp_path)
    capsys.readouterr()

    _log_failed_requests(5)

    err = capsys.readouterr().err
    assert "Logging error" not in err
    assert "Traceback" not in err
    assert err.count(HINT) == 1
    assert "磁盘空间不足" in err
    assert API_KEY not in err


def test_hint_is_shown_again_after_the_disk_recovers(restore_root_logger, tmp_path, capsys):
    raw = _file_handler_on_full_disk(restore_root_logger, tmp_path)
    _log_failed_requests(2)
    raw.full = False
    _log_failed_requests(1)
    raw.full = True
    _log_failed_requests(2)

    err = capsys.readouterr().err
    assert err.count(HINT) == 2
    assert "Logging error" not in err
    assert API_KEY not in err
