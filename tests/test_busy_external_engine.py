"""A GPT-SoVITS the player runs themselves is busy, not gone, while it synthesizes a long line."""

from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import threading
import time

import httpx
import pytest

from galgame2voice.routers import health
from galgame2voice.services import gpt_sovits_client
from galgame2voice.services.engine_supervisor import DefaultEngineSupervisor
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint


class BlockingApiV2:
    """Like api_v2: /tts runs inference on the server's only loop, so /control waits behind it."""

    def __init__(self) -> None:
        self.loop = threading.Lock()
        self.synthesizing = threading.Event()
        self.release = threading.Event()
        engine = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self, code: int, body: bytes) -> None:
                try:
                    self.send_response(code)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the probe gave up waiting, as it should

            def do_GET(self):
                with engine.loop:
                    self._answer(400, b'{"message": "command is required"}')

            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                with engine.loop:
                    engine.synthesizing.set()
                    engine.release.wait(10)
                    self._answer(200, b"RIFF")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


class PlayerRunEngine:
    """Supervisor for an engine this app did not launch, probing it the production way."""

    def __init__(self, url: str) -> None:
        self.endpoint = parse_sovits_endpoint(url, source="db")

    async def resolve_endpoint(self):
        return self.endpoint

    def is_restarting(self, endpoint):
        return False

    def get_managed_launch(self, endpoint):
        return None

    async def probe_endpoint(self, base_url):
        return await DefaultEngineSupervisor().probe_endpoint(base_url)

    def monotonic(self):
        return time.monotonic()

    def engine_log_path(self):
        return None


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(gpt_sovits_client, "HEALTH_TIMEOUT", httpx.Timeout(connect=1.0, read=0.3, write=1.0, pool=1.0))
    fake = BlockingApiV2()
    yield fake
    fake.close()


def _request(url: str):
    from types import SimpleNamespace
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(engine_supervisor=PlayerRunEngine(url))))


@pytest.mark.parametrize("probe_url_is_client_url", [True, False], ids=["client-url", "other-url"])
async def test_player_run_engine_reads_as_busy_while_a_line_is_synthesizing(engine, probe_url_is_client_url):
    if probe_url_is_client_url:
        await gpt_sovits_client.get_gpt_sovits_client().set_base_url(engine.url)
    request = _request(engine.url)
    assert (await health.engine_status_endpoint(request))["state"] == "ready"

    line = asyncio.create_task(asyncio.to_thread(httpx.post, engine.url + "/tts", json={"text": "こんにちは"}, timeout=15))
    try:
        assert await asyncio.to_thread(engine.synthesizing.wait, 5)
        busy = await health.engine_status_endpoint(request)
        assert busy["state"] == "checking" and busy["ready"] is False
        assert "可能正在合成较长的语音" in busy["message"] and busy.get("was_ready") is True
        assert await health._answers_like_sovits(engine.url) is True
    finally:
        engine.release.set()
        await line
    assert (await health.engine_status_endpoint(request))["state"] == "ready"


async def test_closed_port_is_still_unavailable(monkeypatch):
    monkeypatch.setattr(gpt_sovits_client, "HEALTH_TIMEOUT", httpx.Timeout(connect=1.0, read=0.3, write=1.0, pool=1.0))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{s.getsockname()[1]}"
    await gpt_sovits_client.get_gpt_sovits_client().set_base_url(url)
    status = await health.engine_status_endpoint(_request(url))
    assert status["state"] == "unavailable"
    assert await health._answers_like_sovits(url) is False
