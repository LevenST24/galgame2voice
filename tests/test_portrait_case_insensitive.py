"""A pack made on Windows or macOS may name portrait/Uniform/01.PNG while expressions.json says
uniform/01.png. Reference audio and weights already allow that, so portraits must too."""

import json
from pathlib import Path
from types import SimpleNamespace
import struct

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.database import crud
from galgame2voice.database.models import VoiceProfileCreate
from galgame2voice.database.session import get_db
from galgame2voice.main import app
from galgame2voice.routers import characters as characters_router
from galgame2voice.services.portrait_manifest import clear_portrait_manifest_cache, load_portrait_manifest


def _png(path: Path, w: int = 64, h: int = 128) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(
        b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", w, h)
        + b"\x08\x06\x00\x00\x00" + b"\x00" * 16
    )


def _case_sensitive(path: Path) -> bool:
    (path / "case_probe").touch()
    return not (path / "CASE_PROBE").exists()


def _write_pack(root: Path, disk_costume: str, disk_file: str) -> None:
    _png(root / disk_costume / disk_file)
    (root / "expressions.json").write_text(json.dumps({
        "default_costume": "uniform",
        "costumes": {"uniform": {"name": "制服", "sprites": {"01": {"file": "01.png"}}}},
        "faces": {"01": {"label": "平常"}},
        "expression_sets": {"gentle": [{"id": "01", "strength": 1}]},
    }, ensure_ascii=False), encoding="utf-8")


@pytest.mark.parametrize("disk_costume,disk_file", [("Uniform", "01.png"), ("uniform", "01.PNG")])
def test_portrait_loads_when_costume_or_file_case_differs_from_disk(tmp_path, disk_costume, disk_file):
    if not _case_sensitive(tmp_path):
        pytest.skip("filesystem is case-insensitive")
    clear_portrait_manifest_cache()
    root = tmp_path / "portrait"
    _write_pack(root, disk_costume, disk_file)

    portrait = load_portrait_manifest(root)

    assert portrait is not None
    assert portrait["sprites"]["uniform"]["01"]["file"] == "01.png"


async def test_sprite_is_served_when_costume_and_file_case_differ(tmp_path, isolate_test_database, monkeypatch):
    if not _case_sensitive(tmp_path):
        pytest.skip("filesystem is case-insensitive")
    clear_portrait_manifest_cache()
    folder = tmp_path / "CaseHeroine"
    _write_pack(folder / "portrait", "Uniform", "01.PNG")
    pkg = SimpleNamespace(folder=folder, manifest=SimpleNamespace(id="caseheroine", name="CaseHeroine"))
    monkeypatch.setattr(characters_router, "get_character_manager", lambda: SimpleNamespace(
        get_character=lambda name: pkg if name == "CaseHeroine" else None,
    ))
    async with get_db(isolate_test_database) as conn:
        profile = await crud.create_voice_profile(conn, VoiceProfileCreate(
            name="CaseHeroine", gpt_weights_path="c.ckpt", sovits_weights_path="c.pth",
            ref_audio_path="c.wav", prompt_text="こんにちは", prompt_lang="ja", text_lang="ja",
        ))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://127.0.0.1:8080") as client:
        for signed in (True, False):
            if not signed:
                monkeypatch.setattr(characters_router, "get_media_signing_key", lambda: None)
            payload = (await client.get(f"/api/characters/{profile.id}/portrait")).json()
            assert payload["enabled"] is True
            url = payload["sprites"]["uniform"]["01"]["file"]
            assert "v=" in url
            served = await client.get(url)
            assert served.status_code == 200, (signed, url)
            assert served.content == (folder / "portrait" / "Uniform" / "01.PNG").read_bytes()
