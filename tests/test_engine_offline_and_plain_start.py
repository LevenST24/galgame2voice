"""Engine actions when nothing registered a launcher, and quiet logs when the engine is off."""

import logging
import socket

import httpx
import pytest

from galgame2voice.services import engine_supervisor
from galgame2voice.services.engine_process_helpers import is_port_in_use
from galgame2voice.services.gpt_sovits_client import GptSovitsClient


def test_port_check_works_without_a_registered_launcher(monkeypatch):
    """`python -m galgame2voice.main` registers no launcher; starting the engine answered 500."""
    monkeypatch.setattr(engine_supervisor, "_RUNTIME_HOST", None)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert is_port_in_use(port) is True
    assert is_port_in_use(port) is False


@pytest.mark.asyncio
async def test_switching_while_the_engine_is_off_logs_no_traceback(tmp_path, monkeypatch, caplog):
    for name in ("a.ckpt", "a.pth"):
        (tmp_path / name).write_bytes(b"x")
    client = GptSovitsClient(base_url="http://127.0.0.1:9")

    async def refuse(*_args, **_kwargs):
        raise httpx.ConnectError("All connection attempts failed")

    monkeypatch.setattr(client, "_request_model_state", refuse)
    with caplog.at_level(logging.WARNING):
        ok = await client.switch_voice_profile({
            "id": 1, "name": "离线角色",
            "gpt_weights_path": str(tmp_path / "a.ckpt"), "sovits_weights_path": str(tmp_path / "a.pth"),
        })
    assert ok is False
    records = [r for r in caplog.records if "离线角色" in r.getMessage()]
    assert records
    assert not any(r.exc_info for r in records)
