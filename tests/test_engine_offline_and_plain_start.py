"""Engine actions when nothing registered a launcher, and quiet logs when the engine is off."""

import logging
import socket
import sys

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


@pytest.mark.skipif(sys.platform == "win32", reason="the stand-in engine Python is a shell script")
def test_engine_starts_without_a_registered_launcher(tmp_path, monkeypatch):
    """The start got past the port check, then failed on the launcher's clock and left the engine unmanaged."""
    for name in ("_SPAWNED_SOVITS_PROC", "_SPAWNED_SOVITS_LAUNCH", "_SPAWNED_SOVITS_STARTED_AT"):
        monkeypatch.setattr(engine_supervisor, name, None)
    monkeypatch.setattr(engine_supervisor, "_RUNTIME_HOST", None)
    engine = tmp_path / "engine"
    (engine / "runtime").mkdir(parents=True)
    python = engine / "runtime" / "python"
    python.write_text("#!/bin/sh\nexec sleep 30\n")
    python.chmod(0o755)
    (engine / "api_v2.py").write_text("")
    (engine / "GPT_SoVITS" / "configs").mkdir(parents=True)
    (engine / "GPT_SoVITS" / "configs" / "tts_infer.yaml").write_text("custom:\n  device: cpu\n")
    proc = engine_supervisor._spawn_sovits_process(engine, "127.0.0.1", 9880, False, device="cpu", project_root=tmp_path)
    try:
        assert engine_supervisor._SPAWNED_SOVITS_PROC is proc
        assert proc.poll() is None
    finally:
        proc.kill()
        proc.wait()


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
