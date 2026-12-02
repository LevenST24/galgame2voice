"""Voice-switch prechecks (POST /api/voice/switch -> VoiceResourceGuard.check) honor the RAM/VRAM floors."""

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from galgame2voice.main import create_app
from galgame2voice.services.voice_manager import VoiceManager, set_voice_manager

MEMORY = "galgame2voice.services.voice_manager.get_system_memory_status"


@pytest.fixture
async def temp_db_path(isolate_test_database):
    """REST routes and their manager must use the same initialized database."""
    from galgame2voice.database.session import init_db
    await init_db(isolate_test_database)
    return isolate_test_database


@pytest.fixture
async def client(temp_db_path, mock_gpt_sovits, monkeypatch):
    for name in ("PYTEST_CURRENT_TEST", "GALGAME2VOICE_SKIP_MEM_CHECK", "GALGAME2VOICE_MIN_FREE_MEM_GB"):
        monkeypatch.delenv(name, raising=False)
    set_voice_manager(VoiceManager(gpt_sovits_client_or_server=mock_gpt_sovits, db_path=temp_db_path))
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as c:
        yield c


async def _create_profile(client, profile):
    created = await client.post("/api/voice/profiles", json=profile)
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _arm_vram(monkeypatch, free_vram_gb):
    """Keep RAM plentiful and report a fixed free-VRAM reading to the switch guard."""
    reading = {"free_gb": free_vram_gb}
    monkeypatch.setattr(MEMORY, lambda: (32.0, 16.0))
    monkeypatch.setattr("galgame2voice.services.voice_manager.get_gpu_vram_status", lambda: (8.0, reading["free_gb"]))
    return reading


async def _assert_rejected(client, profile_id, mock_gpt_sovits, *fragments):
    rejected = await client.post("/api/voice/switch", json={"profile_id": profile_id})
    assert rejected.status_code == 503, rejected.text
    for fragment in fragments:
        assert fragment in rejected.json()["detail"]
    assert mock_gpt_sovits.call_history == []


async def test_voice_switch_rejects_when_free_vram_below_env_threshold(
    client, mock_gpt_sovits, sample_voice_profile, monkeypatch
):
    """1.0 GB free is above the 0.45 GB floor but below GALGAME2VOICE_MIN_FREE_VRAM_GB=2.0."""
    monkeypatch.setenv("GALGAME2VOICE_MIN_FREE_VRAM_GB", "2.0")
    _arm_vram(monkeypatch, 1.0)
    profile_id = await _create_profile(client, sample_voice_profile)
    await _assert_rejected(client, profile_id, mock_gpt_sovits, "显存不足", "1.00 GB < 2.00 GB")


async def test_voice_switch_keeps_builtin_vram_floor_without_env(
    client, mock_gpt_sovits, sample_voice_profile, monkeypatch
):
    """Unset env keeps the 0.45 GB floor: 0.40 GB is refused, 1.0 GB is allowed."""
    monkeypatch.delenv("GALGAME2VOICE_MIN_FREE_VRAM_GB", raising=False)
    reading = _arm_vram(monkeypatch, 0.40)
    profile_id = await _create_profile(client, sample_voice_profile)
    await _assert_rejected(client, profile_id, mock_gpt_sovits, "显存不足", "0.40 GB < 0.45 GB")
    reading["free_gb"] = 1.0
    allowed = await client.post("/api/voice/switch", json={"profile_id": profile_id})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["status"] == "switched"
    assert any(call["endpoint"] == "/set_gpt_weights" for call in mock_gpt_sovits.call_history)


async def test_voice_switch_nonexistent_profile_404_precedence(client, monkeypatch):
    """A missing profile is 404, not 503, even when memory is low."""
    monkeypatch.setattr(MEMORY, lambda: (16.0, 0.8))
    resp = await client.post("/api/voice/switch", json={"profile_id": 99999})
    assert resp.status_code == 404, f"Expected 404 for missing profile, got {resp.status_code}: {resp.text}"


async def test_voice_switch_low_memory_error_keeps_two_decimal_places(
    client, mock_gpt_sovits, sample_voice_profile, monkeypatch
):
    """0.87 GB free vs a 0.90 GB threshold (15.0 * 0.06) would read '0.9 GB < 0.9 GB' with one decimal."""
    monkeypatch.setattr(MEMORY, lambda: (15.0, 0.87))
    profile_id = await _create_profile(client, sample_voice_profile)
    await _assert_rejected(client, profile_id, mock_gpt_sovits, "系统空闲内存不足", "0.87 GB < 0.90 GB")


async def test_concurrent_voice_switch_serialization_and_toctou_prevention(client, monkeypatch):
    """Memory drops below the floor after the first check; under switch_lock the second switch gets 503."""
    mem_readings = [2.0, 0.8, 0.8, 0.8]
    monkeypatch.setattr(MEMORY, lambda *a, **k: (16.0, mem_readings.pop(0) if mem_readings else 0.8))
    ids = []
    for key, name, text in (("a", "Character A", "こんにちは"), ("b", "Character B", "さようなら")):
        created = await client.post("/api/voice/profiles", json={
            "name": name,
            "gpt_weights_path": f"{key}.ckpt",
            "sovits_weights_path": f"{key}.pth",
            "refer_audio_path": f"{key}.wav",
            "refer_text": text,
        })
        ids.append(created.json()["id"])
    res_a, res_b = await asyncio.gather(
        *(client.post("/api/voice/switch", json={"profile_id": pid}) for pid in ids),
        return_exceptions=True,
    )
    status_codes = {res_a.status_code, res_b.status_code}
    assert 200 in status_codes, f"Expected at least one 200, got {status_codes}"
    assert 503 in status_codes, f"Expected one 503 from TOCTOU guard, got {status_codes}"
