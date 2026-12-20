"""E2E tests for Character CRUD lifecycle, persona/behavior persistence, and invalid ID rejection."""

from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import struct
import wave

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.session import get_database_path, init_db
from galgame2voice.main import create_app
from galgame2voice.services.character_behavior import clear_behavior_cache
from galgame2voice.services.character_manager import CharacterManager

BASE_URL = "http://127.0.0.1:8080"


def _write_wav(path: Path, duration_sec: float = 4.0, sample_rate: int = 8000, fill_value: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    n_frames = int(duration_sec * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(struct.pack("<h", fill_value) * n_frames)


def _create_character_pack(
    chars_dir: Path,
    folder_name: str,
    *,
    char_id: str,
    name: str,
    system_prompt: str = "You are a helpful character.",
    behavior: dict | None = None,
) -> Path:
    pack_dir = chars_dir / folder_name
    pack_dir.mkdir(parents=True, exist_ok=True)
    _write_wav(pack_dir / "refs" / "gentle.wav")
    manifest = {
        "id": char_id,
        "name": name,
        "aliases": [folder_name],
        "default_emotion": "gentle",
        "system_prompt": system_prompt,
        "emotions": {
            "gentle": {
                "audio": "refs/gentle.wav",
                "text": "こんにちは。",
                "lang": "ja",
            }
        },
    }
    (pack_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    if behavior is not None:
        (pack_dir / "behavior.json").write_text(json.dumps(behavior, ensure_ascii=False), encoding="utf-8")
    return pack_dir


@pytest.fixture
async def char_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    chars_dir = tmp_path / "characters"
    chars_dir.mkdir(parents=True, exist_ok=True)
    settings = get_settings()
    monkeypatch.setattr(type(settings), "characters_dir", property(lambda _self: chars_dir))
    monkeypatch.setenv("CHARACTERS_DIR", str(chars_dir))
    CharacterManager.reset_instance()
    clear_behavior_cache()

    db_path = get_database_path()
    await init_db(db_path)

    app = create_app()
    async with AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL) as client:
        yield client, chars_dir, db_path

    CharacterManager.reset_instance()
    clear_behavior_cache()


async def test_character_crud_lifecycle_and_persistence(char_env) -> None:
    client, chars_dir, db_path = char_env

    # 1. Initially no characters
    resp = await client.get("/api/characters")
    assert resp.status_code == 200
    assert resp.json()["characters"] == []

    # 2. Create character pack on disk and rescan (create)
    _create_character_pack(
        chars_dir,
        "alice_pack",
        char_id="alice",
        name="Alice",
        system_prompt="Initial Alice persona.",
        behavior={"version": 1, "speaking_style": "polite"},
    )
    rescan_resp = await client.post("/api/characters/rescan")
    assert rescan_resp.status_code == 200

    # 3. List characters (built-in Shiori is also present after sync)
    list_resp = await client.get("/api/characters")
    assert list_resp.status_code == 200
    chars = [c for c in list_resp.json()["characters"] if not c.get("is_builtin")]
    assert len(chars) == 1
    char_id = chars[0]["id"]
    assert chars[0]["name"] == "Alice"

    # 4. Get character behavior & portrait
    beh_resp = await client.get(f"/api/characters/{char_id}/behavior")
    assert beh_resp.status_code == 200
    beh_data = beh_resp.json().get("config", beh_resp.json())
    assert beh_data["version"] == 1

    portrait_resp = await client.get(f"/api/characters/{char_id}/portrait")
    assert portrait_resp.status_code == 200

    # 5. Update system prompt (persona) and verify DB persistence
    sp_resp = await client.put(
        f"/api/characters/{char_id}/system-prompt",
        json={"system_prompt": "Updated Alice persona."},
    )
    assert sp_resp.status_code == 200
    assert sp_resp.json()["system_prompt"] == "Updated Alice persona."

    with closing(sqlite3.connect(db_path)) as conn:
        row = conn.execute("SELECT system_prompt FROM voice_profiles WHERE id = ?", (char_id,)).fetchone()
        assert row is not None
        assert row[0] == "Updated Alice persona."

    # 6. Update behavior config and verify persistence
    put_beh_resp = await client.put(
        f"/api/characters/{char_id}/behavior",
        json={"version": 1},
    )
    assert put_beh_resp.status_code == 200
    put_beh_data = put_beh_resp.json().get("config", put_beh_resp.json())
    assert put_beh_data["version"] == 1

    beh_after = await client.get(f"/api/characters/{char_id}/behavior")
    assert beh_after.status_code == 200
    beh_after_data = beh_after.json().get("config", beh_after.json())
    assert beh_after_data["version"] == 1

    # 7. Delete character behavior (reset)
    del_beh_resp = await client.delete(f"/api/characters/{char_id}/behavior")
    assert del_beh_resp.status_code == 200


async def test_invalid_character_id_rejection(char_env) -> None:
    client, _, _ = char_env

    # Non-existent numeric ID
    for method, url, kwargs in [
        ("GET", "/api/characters/999999/behavior", {}),
        ("PUT", "/api/characters/999999/behavior", {"json": {"version": 1}}),
        ("DELETE", "/api/characters/999999/behavior", {}),
        ("PUT", "/api/characters/999999/system-prompt", {"json": {"system_prompt": "x"}}),
        ("GET", "/api/characters/999999/portrait", {}),
    ]:
        resp = await client.request(method, url, **kwargs)
        assert resp.status_code == 404, f"Expected 404 for {method} {url}, got {resp.status_code}"

    # Non-numeric character ID
    resp_invalid = await client.get("/api/characters/not-an-int/behavior")
    assert resp_invalid.status_code == 422
