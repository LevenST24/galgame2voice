"""Where a voice's model and reference files are found, also after folders moved, and which paths are refused."""

import json
import os
from pathlib import Path, PureWindowsPath
import shutil

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.config import get_settings
from galgame2voice.database.migrations import auto_heal_voice_profiles
from galgame2voice.database.session import get_db
from galgame2voice.main import create_app
from galgame2voice.services.sovits_installation import write_sovits_directory_hint
from galgame2voice.utils import path_guard
from galgame2voice.utils.path_guard import (
    PathTraversalError,
    discover_gpt_sovits_roots,
    get_effective_sovits_dir,
    is_missing_character_file,
    resolve_existing_audio_path,
    resolve_explicit_audio_path,
    resolve_weight_file_path,
    to_project_relative_path,
    validate_path_containment,
)
from tests.test_character_identity import catalog, install

ENGINE_FILES = ("GPT_weights_v2/mine-e15.ckpt", "SoVITS_weights_v2/mine_e8.pth", "output/slicer_opt/ref.wav")
VOICE_FILES = "SELECT gpt_weights_path, sovits_weights_path, ref_audio_path FROM voice_profiles WHERE name = 'mine'"


def _file(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"RIFF\0\0\0\0WAVE")
    return path


@pytest.fixture
def use_root(monkeypatch):
    def use(root):
        root.mkdir(parents=True, exist_ok=True)
        monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(root))
        monkeypatch.setenv("AUDIO_DIR_NAME", "audio")
        monkeypatch.delenv("GPT_SOVITS_DIR", raising=False)
        get_settings.cache_clear()
        return root.resolve()

    return use


# --- Refused paths ---


@pytest.mark.parametrize("path", [
    "", "../secret.wav", "..\\secret.wav", "a/b\\..\\../secret.wav", "%2e%2e/secret.wav", "%252e%252e%252fsecret.wav",
    "audio\0.wav", "audio%00.wav", "\\\\evil\\share\\f.wav", "//evil/share/f.wav", "/\\evil\\share",
    "CON", "nul.wav", "sub/com1.txt", "LPT9",
])
def test_paths_that_leave_the_allowed_folder_or_name_a_device_are_refused(tmp_path, path):
    with pytest.raises(PathTraversalError):
        validate_path_containment(path, allowed_roots=[tmp_path], base_dir=tmp_path)


def test_a_path_is_judged_by_where_it_really_leads(tmp_path, use_root):
    root = use_root(tmp_path / "app")
    inside, outside = _file(root / "voice" / "a.wav"), _file(tmp_path / "outside" / "b.wav")
    assert validate_path_containment(inside, allowed_roots=[root]) == inside
    assert validate_path_containment("．．/b.wav", allowed_roots=[root], base_dir=root).is_relative_to(root)
    with pytest.raises(PathTraversalError):
        validate_path_containment(outside, allowed_roots=[root])
    # Without a folder of its own a relative path is looked up in audio/, then in the program folder.
    assert validate_path_containment("voice/a.wav") == inside
    clip = _file(root / "audio" / "voice" / "a.wav")
    assert validate_path_containment("voice/a.wav") == clip
    assert validate_path_containment("a..b/new.wav") == root / "audio" / "a..b" / "new.wav"
    try:
        os.symlink(outside, root / "voice" / "link.wav")
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot create links")
    with pytest.raises(PathTraversalError):
        validate_path_containment(root / "voice" / "link.wav", allowed_roots=[root])


def test_an_install_on_a_network_share_may_use_its_own_folders(monkeypatch):
    class SharePath(PureWindowsPath):
        def resolve(self):
            return self

    monkeypatch.setattr(path_guard, "Path", SharePath)
    root = r"\\NAS\games\app"
    assert str(validate_path_containment(root + r"\audio\a.wav", allowed_roots=[root])) == root + r"\audio\a.wav"
    with pytest.raises(PathTraversalError):
        validate_path_containment(r"\\evil\share\a.wav", allowed_roots=[root])


async def test_saving_a_voice_stores_portable_paths_and_refuses_unsafe_ones(tmp_path, use_root):
    root = use_root(tmp_path / "old" / "app")
    engine = root / "GPT-SoVITS"
    files = [str(_file(engine / name)) for name in ENGINE_FILES]
    body = {"name": "mine", "gpt_weights_path": "a.ckpt", "sovits_weights_path": "a.pth", "ref_audio_path": files[2],
            "prompt_text": "今天天气真不错", "prompt_lang": "zh"}
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        created = await client.post("/api/voice/profiles", json=body)
        assert created.status_code == 201, created.text
        url = f"/api/voice/profiles/{created.json()['id']}"
        for field in ("ref_audio_path", "gpt_weights_path"):
            assert (await client.put(url, json={field: "../../etc/shadow"})).status_code == 400
        assert (await client.put(
            url, json={"gpt_weights_path": files[0], "sovits_weights_path": files[1]})).status_code == 200
        saved = (await client.get("/api/voice/profiles")).json()["profiles"][0]
    assert saved["prompt_lang"] == "zh"
    async with get_db() as conn:
        stored = tuple(await (await conn.execute(VOICE_FILES)).fetchone())
    assert stored == tuple(f"GPT-SoVITS/{name}" for name in ENGINE_FILES)
    shutil.move(str(root.parent), str(tmp_path / "new"))
    moved = use_root(tmp_path / "new" / "app") / "GPT-SoVITS"
    assert [Path(resolve_weight_file_path(path)) for path in stored[:2]] == [moved / name for name in ENGINE_FILES[:2]]
    assert resolve_existing_audio_path(stored[2]) == moved / ENGINE_FILES[2]


# --- Reference clips ---


def test_reference_clips_are_found_in_every_place_the_app_stores_them(tmp_path, use_root):
    root = use_root(tmp_path / "app")
    outside = _file(tmp_path / "game" / "voice.ogg")
    in_audio, in_pack = _file(root / "audio" / "ref.ogg"), _file(root / "characters" / "ann" / "a.ogg")
    for stored, found in ((outside, outside), (f'"{outside}"', outside), ("audio/ref.ogg", in_audio),
                          ("ref.ogg", in_audio), ("ann/a.ogg", in_pack), ("characters/ann/a.ogg", in_pack),
                          ("nope/missing.ogg", None), (tmp_path / "gone.ogg", None), ("", None), (None, None)):
        assert resolve_existing_audio_path(stored) == found, stored
    for path, stored in ((in_audio, "audio/ref.ogg"), ("audio/ref.ogg", "audio/ref.ogg"), (outside, str(outside)),
                         ("E:/yuzusoft/voice.ogg", "E:/yuzusoft/voice.ogg"), ("", "")):
        assert to_project_relative_path(path) == stored
    for path, missing in (("characters/ann/gone.ogg", True), ("characters/ann/a.ogg", False), ("audio/x.ogg", False),
                          (str(root / "characters" / "bob" / "b.ogg"), True), ("", False)):
        assert is_missing_character_file(path) is missing


def test_an_old_reference_path_never_borrows_another_characters_clip(tmp_path, use_root, monkeypatch):
    root = use_root(tmp_path / "app")
    ann, bella = install(root, "ann", "Ann", ["Bella"]), install(root, "bella", "Bella")
    for package in (ann, bella):
        _file(package / "refs" / "gentle.wav")
    cathy = install(root, "cathy", "Cathy")
    only_bella = _file(bella / "refs" / "bella.wav")
    manager = catalog(root, monkeypatch)
    for stored, found in (
        ("refs/gentle.wav", None), ("refs/bella.wav", None), ("audio/default/gentle.wav", None),
        ("audio/references/bella/gentle.wav", bella / "refs" / "gentle.wav"),
        ("old/characters/ann/refs/gentle.wav", ann / "refs" / "gentle.wav"), ("ann/bella/gentle.wav", None),
        ("audio/references/ann/none.wav", None), ("audio/references/cathy/gentle.wav", cathy / "gentle.wav"),
    ):
        assert resolve_existing_audio_path(stored) == found, stored
    assert resolve_existing_audio_path("audio/references/bella/gentle.wav", allow_package_search=False) is None
    pack = manager.get_character("ann")
    assert resolve_explicit_audio_path("refs/gentle.wav", pack) == ann / "refs" / "gentle.wav"
    assert resolve_explicit_audio_path(only_bella) == only_bella
    for clip in (only_bella, "characters/bella/refs/bella.wav", "gone.wav", ""):
        assert resolve_explicit_audio_path(clip, pack) is None
    assert resolve_explicit_audio_path(only_bella, exclude_packages_when_unowned=True) is None
    manifest = json.loads((bella / "manifest.json").read_text(encoding="utf-8"))
    (bella / "manifest.json").write_text(json.dumps({**manifest, "is_default": True}), encoding="utf-8")
    catalog(root, monkeypatch)
    assert resolve_existing_audio_path("refs/bella.wav") == only_bella
    shutil.rmtree(bella)
    shutil.rmtree(cathy)
    catalog(root, monkeypatch)
    assert resolve_existing_audio_path("refs/gentle.wav") == ann / "refs" / "gentle.wav"


# --- The engine folder ---


def test_the_engine_folder_is_read_as_the_launcher_reads_it(tmp_path, use_root, monkeypatch):
    root = use_root(tmp_path / "app")
    named, relative = tmp_path / "Engines" / "My Engine", root / "engine-v2"
    nested = tmp_path / "GPT-SoVITS-pack" / "GPT-SoVITS-v2"
    for folder in (named, relative, nested):
        folder.mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    for value, found in ((f' "{named}" ', named), ("engine-v2", relative), ("  ", None), ("not-there", None)):
        monkeypatch.setenv("GPT_SOVITS_DIR", value)
        assert get_effective_sovits_dir(root) == get_effective_sovits_dir() == found
        roots = discover_gpt_sovits_roots(root)
        assert [path in roots for path in (named, relative)] == [found == named, found == relative]
        assert all(path.is_dir() for path in roots)
    assert {nested, nested.parent} <= set(discover_gpt_sovits_roots())
    write_sovits_directory_hint(root, named)
    monkeypatch.setenv("GPT_SOVITS_DIR", "engine-v2")
    assert get_effective_sovits_dir(root) == named


@pytest.mark.parametrize("inside_old_install", [False, True])
async def test_a_voice_made_from_engine_files_works_after_the_folders_moved(tmp_path, use_root, inside_old_install):
    old = use_root(tmp_path / "Games_old" / "app")
    engine = (old if inside_old_install else old.parent) / "GPT-SoVITS-v2pro"
    for name in ENGINE_FILES:
        _file(engine / name)
    write_sovits_directory_hint(old, engine)
    stored = [to_project_relative_path(engine / name) for name in ENGINE_FILES]
    elsewhere = [str(_file(tmp_path / "models" / name)) for name in ENGINE_FILES[:2]]
    async with get_db() as conn:
        await conn.executemany(
            "INSERT INTO voice_profiles (name, gpt_weights_path, sovits_weights_path, ref_audio_path, prompt_text)"
            " VALUES (?, ?, ?, ?, 'x')",
            [("mine", *stored), ("other", *elsewhere, str(tmp_path / "models" / "ref.wav"))])
        await conn.commit()
    if inside_old_install:  # A new version is unzipped, data/ copied over and the old engine folder chosen again.
        shutil.copytree(old / "data", tmp_path / "app-new" / "data")
        write_sovits_directory_hint(use_root(tmp_path / "app-new"), engine)
    else:
        shutil.move(str(tmp_path / "Games_old"), str(tmp_path / "Games_new"))
        use_root(tmp_path / "Games_new" / "app")
        engine = tmp_path / "Games_new" / engine.name
    assert get_effective_sovits_dir() == engine
    expected = [engine / name for name in ENGINE_FILES]
    async with get_db() as conn:
        for _ in ("as stored", "after the start-up repair"):
            gpt, sovits, clip = await (await conn.execute(VOICE_FILES)).fetchone()
            assert [Path(resolve_weight_file_path(path)) for path in (gpt, sovits)] == expected[:2]
            assert resolve_existing_audio_path(clip) == expected[2]
            await auto_heal_voice_profiles(conn)
        other = await (await conn.execute(VOICE_FILES.replace("mine", "other"))).fetchone()
    assert (gpt, sovits, clip) == tuple(map(str, expected))
    # Files with the same names outside the engine folder keep their own paths.
    assert tuple(other) == (*elsewhere, str(tmp_path / "models" / "ref.wav"))
    assert Path(resolve_weight_file_path(ENGINE_FILES[0])) == expected[0]
    assert [resolve_weight_file_path(path) for path in ("models/gone.ckpt", "")] == ["models/gone.ckpt", ""]
