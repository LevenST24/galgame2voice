"""Shared setup of the voice tests: the app on a stand-in engine, voices, character packs, engine folders."""

import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

import httpx

from galgame2voice.config import get_settings
from galgame2voice.main import create_app
from galgame2voice.services import sovits_installation, tts_scheduler, voice_manager
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from tests.conftest import MockGptSovitsServer
from tests.helpers.audio import write_test_wav

ENGINE_URL = "http://127.0.0.1:9880"


class Engine(MockGptSovitsServer):
    """Notes which models voiced each line, can hold one request, and can drop connections."""

    def __init__(self):
        super().__init__()
        self.lines = []
        self.held = None
        self.error = None

    def hold(self, path, part=""):
        """Pause the next request to ``path`` whose parameters contain ``part``."""
        self.held = (path, part, asyncio.Event(), asyncio.Event())
        return self.held[2:]

    def restart(self):
        self.current_gpt_weights = self.current_sovits_weights = self.current_refer_audio = "engine-default"

    def loads(self):
        return [call["payload"]["weights_path"] for call in self.call_history if "weights" in call["endpoint"]]

    async def handle_request(self, method, path, json_data=None, params=None):
        if self.error:
            raise self.error("Synthetic connection loss")
        sent = json_data or params or {}
        if self.held and path == self.held[0] and self.held[1] in str(sent):
            (_, _, entered, release), self.held = self.held, None
            entered.set()
            await release.wait()
        if path == "/tts":
            self.lines.append(SimpleNamespace(
                gpt=self.current_gpt_weights, sovits=self.current_sovits_weights, **sent))
        return await super().handle_request(method, path, json_data=json_data, params=params)


def engine_client(engine, url=ENGINE_URL):
    async def handle(request):
        engine.last_url = str(request.url)
        body = json.loads(request.content) if request.content else None
        return await engine.handle_request(request.method, request.url.path, body, dict(request.url.params))
    return GptSovitsClient(base_url=url, client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))


def api(**transport):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(), **transport),
                             base_url="http://127.0.0.1:8080", timeout=15)


@asynccontextmanager
async def voice_app(monkeypatch):
    """The real app, voice manager and engine client talking to a stand-in engine."""
    engine = Engine()
    client = engine_client(engine)
    manager = voice_manager.VoiceManager(client, db_path=str(get_settings().db_path))
    scheduler = tts_scheduler.TtsScheduler()
    monkeypatch.setattr(tts_scheduler, "get_tts_scheduler", lambda: scheduler)
    monkeypatch.setattr(voice_manager, "_global_voice_manager", manager)
    async with api() as http:
        try:
            yield SimpleNamespace(http=http, engine=engine, client=client, manager=manager)
        finally:
            await manager.aclose()
            await scheduler.aclose()
            await client.aclose()


async def settle(manager):
    """Wait out the background warm-up of a switch."""
    while pending := [task for task in manager._bg_tasks if not task.done()]:
        await asyncio.wait(pending, timeout=5)


def voice(name, /, **fields):
    return {"name": name, "gpt_weights_path": f"weights/{name}.ckpt", "sovits_weights_path": f"weights/{name}.pth",
            "ref_audio_path": f"ref/{name}.wav", "prompt_text": f"{name}です", "prompt_lang": "ja", **fields}


async def add_voice(http, name, /, **fields):
    created = await http.post("/api/voice/profiles", json=voice(name, **fields))
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def switch(http, profile_id, endpoint="voice"):
    field = "profile_id" if endpoint == "voice" else "character_id"
    return await http.post(f"/api/{endpoint}/switch", json={field: profile_id})


def use_project_root(monkeypatch, root):
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    get_settings.cache_clear()


def install_pack(root, package_id, name, aliases=()):
    package = root / "characters" / package_id
    package.mkdir(parents=True)
    write_test_wav(package / "gentle.wav", duration_sec=4, sample_rate=8000, amplitude=1)
    for weights in ("gpt.ckpt", "sovits.pth"):
        (package / weights).write_bytes(b"x" * 5000)
    (package / "manifest.json").write_text(json.dumps({
        "id": package_id, "name": name, "aliases": list(aliases), "gpt_weights": "gpt.ckpt",
        "sovits_weights": "sovits.pth", "system_prompt": f"{name}的人设",
        "emotions": {"gentle": {"audio": "gentle.wav", "text": name, "lang": "zh"}},
    }, ensure_ascii=False), encoding="utf-8")
    return package


def make_engine_folder(path):
    path.mkdir(parents=True)
    (path / "api_v2.py").write_text("# stand-in engine\n", encoding="utf-8")
    (path / "runtime").mkdir()
    python = "python.exe" if sovits_installation.sys.platform == "win32" else "python"
    (path / "runtime" / python).write_bytes(b"never executed")
    (path / "GPT_SoVITS" / "configs").mkdir(parents=True)
    (path / "GPT_SoVITS" / "configs" / "tts_infer.yaml").write_text("custom:\n  device: cpu\n", encoding="utf-8")
    (path / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base").mkdir(parents=True)
    return path
