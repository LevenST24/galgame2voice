"""A player-run engine swapped for another package on the same port must get the voice again."""
import asyncio
import io
import socket
import threading
import time
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import galgame2voice.services.gpt_sovits_client as client_mod
from galgame2voice.services.audio_identity import VoicePreparation
from galgame2voice.services.gpt_sovits_client import GptSovitsClient, watch_player_engine


def _wav():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(32000)
        w.writeframes(b"\x00\x10" * 32000)
    return buf.getvalue()


def _engine_handler(log):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def _send(self, body, ctype="application/json"):
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            log.append(("GET", self.path.split("?")[0]))
            self._send(b'{"message":"success"}')

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            log.append(("POST", self.path))
            self._send(_wav(), "audio/wav")

    return Handler


class _Engine(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def process_request(self, request, client_address):
        self.conns.append(request)
        super().process_request(request, client_address)

    def kill(self):
        """A stopped process closes every socket it held, keep-alive ones included."""
        self.shutdown()
        for conn in self.conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            conn.close()
        self.server_close()


def _serve(port, log):
    srv = _Engine(("127.0.0.1", port), _engine_handler(log))
    srv.conns = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _voice(tmp_path):
    gpt, sovits, ref = tmp_path / "a.ckpt", tmp_path / "a.pth", tmp_path / "ref.wav"
    gpt.write_bytes(b"g")
    sovits.write_bytes(b"s")
    ref.write_bytes(_wav()[:44] + b"\x00\x10" * 32000 * 5)
    profile = {"id": 1, "name": "Test", "gpt_weights_path": str(gpt), "sovits_weights_path": str(sovits),
               "ref_audio_path": str(ref), "prompt_text": "hi"}
    return profile, {**profile, "voice_profile_id": 1, "_voice_preparation": VoicePreparation(name="Test")}


async def _wait_until(predicate, timeout=4.0):
    deadline = time.monotonic() + timeout
    while not predicate() and time.monotonic() < deadline:
        await asyncio.sleep(0.01)


async def test_engine_swapped_on_same_port_gets_character_weights(tmp_path):
    profile, opts = _voice(tmp_path)
    port = _free_port()
    log1, log2 = [], []
    srv1 = _serve(port, log1)
    client = GptSovitsClient(base_url=f"http://127.0.0.1:{port}")
    watcher = asyncio.create_task(watch_player_engine(interval=0.02, client=client))
    srv2 = None
    try:
        assert await client.switch_voice_profile(profile, force=True)
        await client.synthesize("こんにちは", opts)
        requests, connections = len(log1), len(srv1.conns)
        await _wait_until(lambda: len(srv1.conns) >= connections + 3)  # a few watch ticks
        assert len(srv1.conns) >= connections + 3, "the watch never reached the engine"
        assert log1[requests:] == [], "the watch must not show up in the engine's console"
        assert client.current_sovits_weights == profile["sovits_weights_path"]
        srv1.kill()
        await _wait_until(lambda: client.current_sovits_weights is None)  # a few polls
        assert client.current_sovits_weights is None
        srv2 = _serve(port, log2)  # another package: its own default model
        await client.synthesize("こんにちは", opts)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        if srv2 is not None:
            srv2.kill()
        await client.aclose()
    assert ("GET", "/set_sovits_weights") in log2, "line voiced with the new engine's default model"
    assert ("GET", "/set_gpt_weights") in log2


async def test_app_managed_engine_is_not_polled(tmp_path, monkeypatch):
    monkeypatch.setattr(client_mod, "get_managed_launch_for_url", lambda url: object())
    profile, _ = _voice(tmp_path)
    port = _free_port()
    log = []
    srv = _serve(port, log)
    client = GptSovitsClient(base_url=f"http://127.0.0.1:{port}")
    watcher = asyncio.create_task(watch_player_engine(interval=0.01, client=client))
    try:
        assert await client.switch_voice_profile(profile, force=True)
        requests, connections = len(log), len(srv.conns)
        await asyncio.sleep(0.1)
    finally:
        watcher.cancel()
        await asyncio.gather(watcher, return_exceptions=True)
        srv.kill()
        await client.aclose()
    assert log[requests:] == [] and len(srv.conns) == connections
    assert client.current_sovits_weights == profile["sovits_weights_path"]


async def test_localhost_ipv4_engine_keeps_loaded_weights(tmp_path):
    """A player using http://localhost:<port> against an IPv4-only engine must not lose weights."""
    profile, _ = _voice(tmp_path)
    port = _free_port()
    log = []
    srv = _serve(port, log)
    client = GptSovitsClient(base_url=f"http://localhost:{port}")
    try:
        assert await client.switch_voice_profile(profile, force=True)
        requests, connections = len(log), len(srv.conns)
        await client.forget_models_if_engine_stopped()
        assert client.current_sovits_weights == profile["sovits_weights_path"]
        assert client.models_unchanged()
        await _wait_until(lambda: len(srv.conns) >= connections + 1)
        assert len(srv.conns) >= connections + 1
        assert log[requests:] == []
    finally:
        srv.kill()
        await client.aclose()
