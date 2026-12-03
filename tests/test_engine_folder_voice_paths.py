"""Custom voices made from files in the GPT-SoVITS engine folder must keep working
after the documented moves (docs/WINDOWS_PORTABLE.md): moving the engine and the
Galgame2Voice folder together with their parent folder, and upgrading into a new
folder, then re-selecting the engine folder."""

import shutil
from pathlib import Path

import httpx
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.migrations import auto_heal_voice_profiles
from galgame2voice.database.session import get_db
from galgame2voice.services.gpt_sovits_client import GptSovitsClient
from galgame2voice.services.sovits_installation import write_sovits_directory_hint
from galgame2voice.utils.audio_spec import resolve_reference_audio_path
from galgame2voice.utils.path_guard import (
    get_effective_sovits_dir,
    resolve_existing_audio_path,
    resolve_weight_file_path,
    to_project_relative_path,
)

ENGINE_FILES = ("GPT_weights_v2/mine-e15.ckpt", "SoVITS_weights_v2/mine_e8.pth", "output/slicer_opt/ref.wav")


def _use_root(monkeypatch, root: Path) -> None:
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
    get_settings.cache_clear()


def _make_engine(engine: Path) -> None:
    for rel in ("api_v2.py", *ENGINE_FILES):
        (engine / rel).parent.mkdir(parents=True, exist_ok=True)
        (engine / rel).write_bytes(b"x")


async def _store_voice(paths: list[str]) -> None:
    async with get_db() as conn:
        await conn.execute(
            "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)"
            " VALUES ('mine', ?, ?, ?, 'x');",
            paths,
        )
        await conn.commit()


async def _stored_voice(heal: bool) -> tuple[str, str, str]:
    async with get_db() as conn:
        if heal:
            await auto_heal_voice_profiles(conn)
        cursor = await conn.execute(
            "SELECT gpt_weights_path, sovits_weights_path, ref_audio_path FROM voice_profiles WHERE name = 'mine';"
        )
        return tuple(await cursor.fetchone())


def _assert_voice_loads(row: tuple[str, str, str], engine: Path) -> None:
    gpt, sovits, ref = row
    assert Path(resolve_weight_file_path(gpt)) == engine / ENGINE_FILES[0]
    assert Path(resolve_weight_file_path(sovits)) == engine / ENGINE_FILES[1]
    assert resolve_existing_audio_path(ref) == engine / ENGINE_FILES[2]
    assert Path(resolve_reference_audio_path(ref)) == engine / ENGINE_FILES[2]
    # What the engine is told to read for the voice's own reference clip.
    assert Path(GptSovitsClient._resolve_payload_ref_audio(ref, profile_resolved=True)) == engine / ENGINE_FILES[2]


class _FileCheckingEngineServer:
    """Rejects /set_* requests whose target file does not exist on disk, like api_v2.py."""

    def __init__(self) -> None:
        self.seen: dict[str, Path] = {}

    async def handle_request(self, method: str, path: str, params=None, json_data=None) -> httpx.Response:
        key = "refer_audio_path" if path == "/set_refer_audio" else "weights_path"
        raw = (params or {}).get(key, "")
        target = Path(raw)
        if not raw or not target.is_file():
            return httpx.Response(400, json={"message": "failed", "Exception": f"[Errno 2] No such file or directory: {raw!r}"})
        self.seen[path] = target.resolve()
        return httpx.Response(200, json={"message": "success"})


@pytest.mark.asyncio
async def test_voice_from_sibling_engine_survives_moving_the_parent_folder(tmp_path, monkeypatch):
    monkeypatch.delenv("GPT_SOVITS_DIR", raising=False)
    old_app, old_engine = tmp_path / "Games_old" / "Galgame2Voice", tmp_path / "Games_old" / "GPT-SoVITS-v2pro"
    old_app.mkdir(parents=True)
    _make_engine(old_engine)
    _use_root(monkeypatch, old_app)
    write_sovits_directory_hint(old_app, old_engine)
    # What creating a custom voice stores for files picked from the engine folder.
    await _store_voice([to_project_relative_path(str(old_engine / rel)) for rel in ENGINE_FILES])

    shutil.move(str(tmp_path / "Games_old"), str(tmp_path / "Games_new"))
    new_app, new_engine = tmp_path / "Games_new" / "Galgame2Voice", tmp_path / "Games_new" / "GPT-SoVITS-v2pro"
    _use_root(monkeypatch, new_app)
    assert get_effective_sovits_dir() == new_engine.resolve()

    _assert_voice_loads(await _stored_voice(heal=False), new_engine.resolve())
    healed = await _stored_voice(heal=True)
    assert healed == tuple(str(new_engine.resolve() / rel) for rel in ENGINE_FILES)
    _assert_voice_loads(healed, new_engine.resolve())


@pytest.mark.asyncio
async def test_voice_from_engine_inside_old_install_works_after_upgrade(tmp_path, monkeypatch):
    monkeypatch.delenv("GPT_SOVITS_DIR", raising=False)
    old_app = tmp_path / "Galgame2Voice-1.4"
    engine = old_app / "GPT-SoVITS"
    _make_engine(engine)
    _use_root(monkeypatch, old_app)
    write_sovits_directory_hint(old_app, engine)
    stored = [to_project_relative_path(str(engine / rel)) for rel in ENGINE_FILES]
    assert stored == [f"GPT-SoVITS/{rel}" for rel in ENGINE_FILES]
    await _store_voice(stored)

    # Unzip the new release, copy data/ over, then re-select the old engine folder.
    new_app = tmp_path / "Galgame2Voice-1.5"
    shutil.copytree(old_app / "data", new_app / "data")
    _use_root(monkeypatch, new_app)
    write_sovits_directory_hint(new_app, engine)

    _assert_voice_loads(await _stored_voice(heal=False), engine.resolve())
    healed = await _stored_voice(heal=True)
    assert healed == tuple(str(engine.resolve() / rel) for rel in ENGINE_FILES)
    _assert_voice_loads(healed, engine.resolve())


@pytest.mark.asyncio
async def test_voice_outside_install_and_engine_keeps_its_paths(tmp_path, monkeypatch):
    monkeypatch.delenv("GPT_SOVITS_DIR", raising=False)
    app, engine = tmp_path / "Games" / "Galgame2Voice", tmp_path / "Games" / "GPT-SoVITS"
    app.mkdir(parents=True)
    _make_engine(engine)
    _use_root(monkeypatch, app)
    write_sovits_directory_hint(app, engine)
    # Same file names as in the engine folder, but elsewhere; the last one is gone.
    elsewhere = tmp_path / "models"
    for rel in ENGINE_FILES[:2]:
        (elsewhere / rel).parent.mkdir(parents=True, exist_ok=True)
        (elsewhere / rel).write_bytes(b"x")
    stored = [str(elsewhere / rel) for rel in ENGINE_FILES]
    await _store_voice(stored)

    assert await _stored_voice(heal=True) == tuple(stored)
    assert resolve_weight_file_path(stored[0]) == stored[0]
    assert resolve_existing_audio_path(stored[2]) is None
    assert resolve_reference_audio_path(stored[2]) == stored[2]


@pytest.mark.asyncio
async def test_switch_voice_profile_resolves_moved_engine_ref_audio_before_heal(tmp_path, monkeypatch):
    """Switching to a custom voice right after re-selecting the engine folder (before
    startup auto-heal runs) must resolve /set_refer_audio to the moved engine clip."""
    monkeypatch.delenv("GPT_SOVITS_DIR", raising=False)
    old_app = tmp_path / "Galgame2Voice-1.4"
    engine = old_app / "GPT-SoVITS"
    _make_engine(engine)
    _use_root(monkeypatch, old_app)
    write_sovits_directory_hint(old_app, engine)
    stored = [to_project_relative_path(str(engine / rel)) for rel in ENGINE_FILES]
    await _store_voice(stored)

    new_app = tmp_path / "Galgame2Voice-1.5"
    shutil.copytree(old_app / "data", new_app / "data")
    _use_root(monkeypatch, new_app)
    write_sovits_directory_hint(new_app, engine)

    gpt, sovits, ref = await _stored_voice(heal=False)
    server = _FileCheckingEngineServer()
    client = GptSovitsClient(server=server)
    ok = await client.switch_voice_profile(
        {
            "id": 1,
            "name": "mine",
            "gpt_weights_path": gpt,
            "sovits_weights_path": sovits,
            "ref_audio_path": ref,
            "prompt_text": "x",
        }
    )
    assert ok is True, client.last_switch_error
    resolved_engine = engine.resolve()
    assert server.seen == {
        "/set_gpt_weights": resolved_engine / ENGINE_FILES[0],
        "/set_sovits_weights": resolved_engine / ENGINE_FILES[1],
        "/set_refer_audio": resolved_engine / ENGINE_FILES[2],
    }
