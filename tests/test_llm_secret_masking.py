"""Keys and tokens never reach the log, the console or an error the page shows; disk errors explain themselves."""

import errno
import logging
import sqlite3

import httpx
import pytest

from galgame2voice.database.crud import is_masked_key, mask_api_key
from galgame2voice.services.chat_service import ChatService
from galgame2voice.utils.log_masking import (
    DATABASE_BUSY_MESSAGE, DISK_FULL_MESSAGE, FILE_IN_USE_MESSAGE, NO_WRITE_PERMISSION_MESSAGE, READ_ONLY_MESSAGE,
    describe_database_write_error, sanitize_error_detail,
)
from galgame2voice.utils.logger import setup_logger
from tests.llm_support import RELAY, app, chat, only, slept, upstream

BOT = "1234567890:AAH_abcdefghijklmnopqrstuvwxyz12345"
# (what is written, what stays readable of it, the secret in it)
SECRETS = [
    ("key sk-proj-1234567890abcdefghij used", "key sk-pro****ghij used", "4567890abc"),
    ("AIzaSyD_abcdefghijklmnopqrstuvwxyz12345", "AIzaSyD_ab****2345", "cdefghijkl"),
    ("AIzaSyD12345678", "AIzaSy****[MASKED]", "D12345678"),
    ("hf_abcdefghijklmnopqrstuvwxyz12345678", "hf_abc****5678", "defghijkl"),
    ("hf_abcdefgh1", "hf_****[MASKED]", "abcdefgh1"),
    ("Rejected xai-live-secret-key-9876543210", "Rejected xai-****[MASKED]", "9876543210"),
    ("Unauthorized a1b2c3d4e5f60123456789abcdef0123.GlmSecret987654", "Unauthorized ****[MASKED]", "GlmSecret"),
    ("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9.e30.t-IDcSemACt8", "Bearer [MASKED_TOKEN]", "eyJhbGci"),
    (f"https://api.telegram.org/bot{BOT}/getMe", "bot[MASKED_TELEGRAM_TOKEN]/getMe", "AAH_abc"),
    (f"token {BOT}", "1234567890:[MASKED_TELEGRAM_TOKEN]", "AAH_abc"),
    ("/v1?key=mysecretkey1&user=a&password=pw999999", "?key=[MASKED]&user=a&password=[MASKED]", "mysecretkey1"),
    ('{"api_key": "sec_json_77777", "x": 1}', '{"api_key": "****", "x": 1}', "sec_json"),
    ("Config: {client_secret: clnt_sec_11223344, user: alice}", "user: alice}", "clnt_sec"),
    ("Incorrect API key provided: relay_custom_998877. Check it.", "provided: ****. Check it.", "relay_custom"),
]


@pytest.fixture
def real_log(tmp_path, capsys):
    """Starts the app's own logger and reads back everything it wrote: the file and the console."""
    root = logging.getLogger()
    level, handlers = root.level, root.handlers[:]

    def start():
        return setup_logger(log_level="INFO", logs_dir=tmp_path / "logs", log_to_file=True)

    def read():
        return (tmp_path / "logs/galgame2voice.log").read_text(encoding="utf-8"), capsys.readouterr().out
    yield start, read
    for handler in [handler for handler in root.handlers if handler not in handlers]:
        root.removeHandler(handler)
        handler.close()
    root.handlers[:] = handlers
    root.setLevel(level)


def test_no_kind_of_secret_is_logged(real_log):
    start, read = real_log
    logger = start()
    plain = "Invalid API key for grok-4.7; Incorrect API key provided. Model check complete."
    logger.info(plain)
    for written, _, _ in SECRETS:
        logger.info(written)
        logger.info("as an argument: %s %d", written, 5)
        logger.info("by name: %(value)s", {"value": written})
        try:
            raise ValueError(written)
        except ValueError:
            logger.exception("as a traceback")
    logger.info("with the stack", stack_info=True)
    for output in read():
        assert plain in output and "Traceback" in output and "Stack (most recent call last)" in output
        for written, readable, secret in SECRETS:
            assert readable in output, written
            assert secret not in output, written


async def test_a_key_the_provider_echoes_is_masked_for_the_page_and_the_log(app, upstream, real_log):
    start, read = real_log
    start()
    key = "relay_custom_secret_998877"
    upstream.answer(httpx.Response(401, json={"error": {"message": f"Incorrect API key provided: {key}."}}))
    body = {"id": "custom", "api_key": key, "base_url": RELAY}
    tested = await app.post("/api/providers/test", json=body)
    upstream.answer(httpx.ConnectError(f"failed for {RELAY}?key={key}"))
    failed = await app.post("/api/providers/test", json={**body, "id": "anthropic"})
    assert key not in tested.text and key not in failed.text and "key=[MASKED]" in failed.json()["message"]
    for output in read():
        assert key not in output and "Incorrect API key provided: ****" in output


@pytest.mark.parametrize(("error", "shown"), [
    (RuntimeError("lost sk-proj-1234567890abcdefghij"), "lost sk-pro****ghij"),
    (sqlite3.OperationalError("database is locked"), DATABASE_BUSY_MESSAGE),
])
async def test_a_crash_in_the_chat_is_explained_without_the_key(app, monkeypatch, error, shown):
    async def crash(*_args, **_kwargs):
        raise error
        yield

    monkeypatch.setattr(ChatService, "stream_chat", crash)
    assert only(await chat(app), "error") == [{"error": shown}]


@pytest.mark.parametrize(("key", "shown"), [
    (None, ""), ("   ", ""), ("1234", "********"), ("sk-1234", "********"), ("12345678", "********"),
    ("sk-123456", "sk-****3456"), ("0123456789", "012****6789"), ("sk-秘密のキーTokyo2026", "sk-****2026"),
])
def test_how_a_saved_key_is_shown(key, shown):
    assert mask_api_key(key) == shown
    assert is_masked_key(shown) is bool(shown) and is_masked_key(key) is False


def _os_error(kind, code, winerror=None):
    error = kind(code, "x")
    error.winerror = winerror
    return error


@pytest.mark.parametrize(("error", "message"), [
    (OSError(errno.ENOSPC, "No space left on device"), DISK_FULL_MESSAGE),
    (_os_error(OSError, 0, 112), DISK_FULL_MESSAGE),
    (OSError(errno.EROFS, "Read-only file system"), READ_ONLY_MESSAGE),
    (_os_error(PermissionError, 13, 32), FILE_IN_USE_MESSAGE),
    (PermissionError(13, "Permission denied"), NO_WRITE_PERMISSION_MESSAGE),
    (ValueError("database is locked"), None),
])
def test_file_errors_are_explained(error, message):
    assert describe_database_write_error(error) == message
    detail = sanitize_error_detail(error)
    assert detail == (f"{message}（{error}）" if message in (DISK_FULL_MESSAGE, READ_ONLY_MESSAGE) else str(error))
    assert sanitize_error_detail(detail) == detail


def test_file_errors_that_arrive_as_text_are_explained_too():
    assert sanitize_error_detail("[WinError 39] 磁盘已满。").startswith(DISK_FULL_MESSAGE)
    assert sanitize_error_detail("[Errno 30] 只读文件系统").startswith(READ_ONLY_MESSAGE)
    assert sanitize_error_detail(None) == ""
