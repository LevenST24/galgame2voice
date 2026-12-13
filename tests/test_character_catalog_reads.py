"""Catalog-owned profile reads and the list endpoint's manifest speech speed."""

from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

from httpx import ASGITransport, AsyncClient

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import app
from galgame2voice.services.character_voice_catalog import get_character_voice_catalog


def _profile(name: str, *, is_default: bool = False) -> VoiceProfileCreate:
    return VoiceProfileCreate(
        name=name, gpt_weights_path=f"{name}.ckpt", sovits_weights_path=f"{name}.pth", ref_audio_path=f"{name}.wav",
        prompt_text="テスト", prompt_lang="ja", text_lang="ja", is_default=is_default,
    )


async def test_catalog_reads_profiles_from_the_given_database(tmp_path):
    """Reads must open the caller's database, not whatever get_db() points at."""
    database = tmp_path / "catalog-reads.db"
    await init_db(database)
    async with get_db(database) as conn:
        kept = await crud.create_voice_profile(conn, _profile("保留音色"))
        active = await crud.create_voice_profile(conn, _profile("当前音色", is_default=True))
        assert await crud.set_active_voice_profile(conn, active.id)

    catalog = get_character_voice_catalog()
    fetched = await catalog.get_profile(kept.id, db_factory=lambda: get_db(database))
    current = await catalog.get_active_profile(db_factory=lambda: get_db(database))

    assert fetched is not None and fetched.id == kept.id and fetched.name == "保留音色"
    assert current is not None and current.id == active.id and current.name == "当前音色"


def test_default_tts_speed_reads_a_valid_manifest_only(monkeypatch):
    def package(is_valid, **manifest):
        return SimpleNamespace(is_valid=is_valid, manifest=SimpleNamespace(**manifest))

    packages = {
        "有包": package(True, default_voice_params=SimpleNamespace(speed=0.88)),
        "坏包": package(False, default_voice_params=SimpleNamespace(speed=0.5)),
        "无语速字段": package(True, id="no_speed", name="无语速字段"),
    }
    monkeypatch.setattr(
        "galgame2voice.services.character_manager.get_character_manager",
        lambda: SimpleNamespace(get_character=lambda name: packages.get(name)),
    )
    from galgame2voice.services.character_manager import get_character_default_tts_speed

    assert get_character_default_tts_speed("有包") == 0.88
    for name in ("坏包", "无语速字段", "没有", ""):
        assert get_character_default_tts_speed(name) is None


async def test_profile_list_exposes_manifest_default_tts_speed(monkeypatch):
    def fake_speed(char_name: str, **_):
        return 0.88 if char_name == "有默认语速" else None

    for target in ("galgame2voice.services.character_manager", "galgame2voice.routers.voice"):
        monkeypatch.setattr(f"{target}.get_character_default_tts_speed", fake_speed, raising=False)
    await init_db()
    async with get_db() as conn:
        await crud.create_voice_profile(conn, _profile("有默认语速"))
        await crud.create_voice_profile(conn, _profile("没有角色包"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        response = await client.get("/api/voice/profiles")

    assert response.status_code == 200
    by_name = {item["name"]: item for item in response.json()["profiles"]}
    assert by_name["有默认语速"]["default_tts_speed"] == 0.88
    assert by_name["没有角色包"]["default_tts_speed"] is None


def test_catalog_imports_cleanly_in_fresh_subprocess():
    """Importing the catalog service first must not trigger a circular import with routers."""
    result = subprocess.run(
        [sys.executable, "-c", "import galgame2voice.services.character_voice_catalog"],
        cwd=Path(__file__).resolve().parent.parent, capture_output=True, text=True,
    )
    assert result.returncode == 0, f"exit={result.returncode}\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}"
