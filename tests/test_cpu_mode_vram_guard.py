"""The model-load guard only checks memory the voice engine actually uses.

A player on CPU 模式 (4 GB card, or Ollama / a game holding the GPU) must still
be able to switch voices when the NVIDIA card has almost no free VRAM, and an
engine on another computer does not load models into this computer's memory.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.main import create_app
from galgame2voice.services import engine_supervisor as sup
from galgame2voice.services.engine_runtime import EngineLaunch
from galgame2voice.services.voice_manager import VoiceManager, set_voice_manager
from galgame2voice.services.voice_resources import InsufficientMemoryError, VoiceResourceGuard


class _AliveProc:
    pid = 4242
    returncode = None

    def poll(self):
        return None


@pytest.fixture
async def temp_db_path(isolate_test_database):
    from galgame2voice.database.session import init_db

    await init_db(isolate_test_database)
    return isolate_test_database


def _manage_engine(monkeypatch, device):
    proc = _AliveProc()
    monkeypatch.setattr(sup, "_RUNTIME_HOST", None)
    monkeypatch.setattr(sup, "_SPAWNED_SOVITS_PROC", proc)
    monkeypatch.setattr(sup, "_SPAWNED_SOVITS_LAUNCH", EngineLaunch(proc, "127.0.0.1", 9880, device, False, 0.0))


def _low_vram(monkeypatch):
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_SKIP_MEM_CHECK", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_MIN_FREE_MEM_GB", raising=False)
    monkeypatch.delenv("GALGAME2VOICE_MIN_FREE_VRAM_GB", raising=False)
    monkeypatch.setattr("galgame2voice.services.voice_manager.get_system_memory_status", lambda: (32.0, 16.0))
    monkeypatch.setattr("galgame2voice.services.voice_manager.get_gpu_vram_status", lambda: (4.0, 0.2))


async def _switch(mock_gpt_sovits, sample_voice_profile, temp_db_path):
    manager = VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=temp_db_path)
    set_voice_manager(manager)
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=sample_voice_profile)
        assert created.status_code == 201, created.text
        return await client.post("/api/voice/switch", json={"profile_id": created.json()["id"]})


@pytest.mark.asyncio
async def test_cpu_engine_switches_voice_despite_busy_gpu(
    temp_db_path, mock_gpt_sovits, sample_voice_profile, monkeypatch
):
    _low_vram(monkeypatch)
    _manage_engine(monkeypatch, "cpu")

    response = await _switch(mock_gpt_sovits, sample_voice_profile, temp_db_path)

    assert response.status_code == 200, response.text
    assert any(call["endpoint"] == "/set_gpt_weights" for call in mock_gpt_sovits.call_history)


@pytest.mark.asyncio
async def test_gpu_engine_still_refuses_switch_on_low_vram(
    temp_db_path, mock_gpt_sovits, sample_voice_profile, monkeypatch
):
    _low_vram(monkeypatch)
    _manage_engine(monkeypatch, "cuda")

    response = await _switch(mock_gpt_sovits, sample_voice_profile, temp_db_path)

    assert response.status_code == 503, response.text
    assert "显存不足" in response.json()["detail"]
    assert mock_gpt_sovits.call_history == []


def _starved_guard(engine_url):
    return VoiceResourceGuard(memory_status=lambda: (16.0, 0.2), gpu_status=lambda: (4.0, 0.2),
                              release=lambda: None, engine_url=engine_url)


def test_remote_engine_skips_this_computers_memory(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_SKIP_MEM_CHECK", raising=False)
    _starved_guard("http://192.168.1.50:9880").check()


def test_unmanaged_local_engine_keeps_both_checks(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_SKIP_MEM_CHECK", raising=False)
    monkeypatch.setattr(sup, "_RUNTIME_HOST", None)
    monkeypatch.setattr(sup, "_SPAWNED_SOVITS_LAUNCH", None)
    with pytest.raises(InsufficientMemoryError, match="内存不足"):
        _starved_guard("http://127.0.0.1:9880").check()
    guard = VoiceResourceGuard(memory_status=lambda: (16.0, 8.0), gpu_status=lambda: (4.0, 0.2),
                               release=lambda: None, engine_url="http://127.0.0.1:9880")
    with pytest.raises(InsufficientMemoryError, match="显存不足"):
        guard.check()


def test_cpu_engine_keeps_ram_check(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_SKIP_MEM_CHECK", raising=False)
    _manage_engine(monkeypatch, "cpu")
    with pytest.raises(InsufficientMemoryError, match="内存不足"):
        _starved_guard("http://127.0.0.1:9880").check()
    VoiceResourceGuard(memory_status=lambda: (16.0, 8.0), gpu_status=lambda: (4.0, 0.2),
                       release=lambda: None, engine_url="http://127.0.0.1:9880").check()
