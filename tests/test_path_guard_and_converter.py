"""Path guard, FFmpeg discovery/conversion, TTS cache disk tracking and DB path telemetry."""

import asyncio
import glob
import io
import os
import struct
import sys
import tempfile
import wave
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import imageio_ffmpeg
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from galgame2voice.config import get_settings
from galgame2voice.database.session import init_db
from galgame2voice.main import create_app
from galgame2voice.routers.health import _resolve_rel_db_path, router as health_router
from galgame2voice.routers.voice import _scan_models_sync
from galgame2voice.utils.path_guard import (
    PathTraversalError,
    contains_traversal_payload,
    discover_gpt_sovits_roots,
    get_authorized_roots,
    get_effective_sovits_dir,
    is_windows_device_name,
    validate_path_containment,
    validate_voice_profile_paths,
)
from galgame2voice.utils.audio_converter import (
    _find_ffmpeg_in_project_dirs,
    _find_ffmpeg_in_python_env,
    convert_wav_to_ogg,
    find_ffmpeg,
    is_ffmpeg_available,
    reset_ffmpeg_cache,
)
from galgame2voice.services.tts_cache_manager import TtsCacheManager


def _create_wav(sample_rate: int = 16000, channels: int = 1, duration_s: float = 0.1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        num_frames = int(sample_rate * duration_s)
        wf.writeframes(struct.pack(f"<{num_frames * channels}h", *([0] * (num_frames * channels))))
    return buf.getvalue()


def test_windows_device_names():
    for name in ("CON", "prn.txt", "aux.wav", "NUL", "COM1", "lpt9.bin"):
        assert is_windows_device_name(name)
    for name in ("console.wav", "gentle.ogg"):
        assert not is_windows_device_name(name)


def test_contains_traversal_payload():
    for payload in (
        "../etc/passwd", "..\\windows\\system32", "audio/../../secret.txt", "%2e%2e/passwd",
        "audio\x00/file.wav", r"\\remote-server\share\audio.wav", "//remote-server/share/audio.wav",
        r" \\remote-server\share\audio.wav", r'"\\remote-server\share\audio.wav"', ' "../etc/passwd" ',
    ):
        assert contains_traversal_payload(payload)
    assert not contains_traversal_payload("audio/references/natsume/gentle.ogg")
    assert not contains_traversal_payload("nat002_032.ogg")


def test_validate_path_containment_valid():
    ref_audio = get_settings().project_root / "audio" / "references" / "natsume" / "gentle.ogg"
    if ref_audio.is_file():
        assert validate_path_containment("audio/references/natsume/gentle.ogg") == ref_audio.resolve()


@pytest.mark.parametrize("path", ["../../windows/system32/cmd.exe", r"\\192.168.1.100\share\evil.wav", "CON"])
def test_validate_path_containment_rejection(path):
    with pytest.raises(PathTraversalError):
        validate_path_containment(path)


class _NetworkInstallPath(PureWindowsPath):
    """Windows path semantics on any OS; records what was resolved (which would reach the server)."""

    resolved: list[str] = []

    def resolve(self, strict=False):
        type(self).resolved.append(str(self))
        return self


# An install on a mapped drive or \\NAS\share: every folder resolves to its UNC form.
_NETWORK_ROOTS = [r"\\nas\games\g2v", r"\\nas\games\g2v\data", r"\\nas\games\GPT-SoVITS"]


@pytest.mark.parametrize(
    "weights",
    [
        r"\\nas\games\GPT-SoVITS\GPT_weights_v2\hero-e15.ckpt",
        "//nas/games/GPT-SoVITS/SoVITS_weights_v2/hero_e8.pth",
        r"\\NAS\Games\g2v\characters\hero\model.pth",
    ],
)
def test_unc_path_inside_an_authorised_network_folder_is_allowed(monkeypatch, weights):
    from galgame2voice.utils import path_guard

    monkeypatch.setattr(path_guard, "Path", _NetworkInstallPath)

    assert path_guard.validate_path_containment(weights, allowed_roots=_NETWORK_ROOTS) == PureWindowsPath(weights)


@pytest.mark.parametrize(
    "outside",
    [
        r"\\evil\share\payload.ckpt",
        r"\\nas\games\g2v-other\model.pth",
        r"\\nas\games\g2v\..\private\model.pth",
        r"\\nas\games\g2v\%2e%2e\model.pth",
        r'"\\nas\games\g2v\model.pth"',
    ],
)
def test_unc_path_outside_authorised_folders_is_still_rejected(monkeypatch, outside):
    from galgame2voice.utils import path_guard

    monkeypatch.setattr(path_guard, "Path", _NetworkInstallPath)
    _NetworkInstallPath.resolved = []

    with pytest.raises(PathTraversalError):
        path_guard.validate_path_containment(outside, allowed_roots=_NETWORK_ROOTS)
    # Never resolved, so the app never contacts a server it was not installed on.
    assert outside not in _NetworkInstallPath.resolved


def test_validate_voice_profile_paths_rejection():
    with pytest.raises(PathTraversalError):
        validate_voice_profile_paths(gpt_weights_path="../../secret.ckpt", sovits_weights_path="models/model.pth")


def _create_dummy_voice_assets(directory: Path, suffix: str, *, with_wav: bool = True) -> tuple[Path, ...]:
    directory.mkdir(parents=True, exist_ok=True)
    ckpt = directory / f"model_{suffix}.ckpt"
    pth = directory / f"model_{suffix}.pth"
    ckpt.write_bytes(f"ckpt_{suffix}".encode())
    pth.write_bytes(f"pth_{suffix}".encode())
    if not with_wav:
        return ckpt, pth
    wav = directory / f"ref_{suffix}.wav"
    wav.write_bytes(b"RIFF\x00\x00\x00\x00WAVE" + suffix.encode())
    return ckpt, pth, wav


def _validate_assets(ckpt, pth, wav):
    validate_voice_profile_paths(gpt_weights_path=str(ckpt), sovits_weights_path=str(pth), ref_audio_path=str(wav))


def _scanned_gpt_paths():
    return {item["path"] for item in _scan_models_sync()["gpt_weights"]}


async def test_multi_drive_and_nested_gpt_sovits_discovery_and_guard(tmp_path, monkeypatch):
    """GPT-SoVITS on another drive, in the parent dir (single/nested) or a hint file is discovered,
    scanned, authorized and accepted by POST /api/voice/profiles; outside paths stay rejected."""
    project_root = tmp_path / "workspace" / "project"
    project_root.mkdir(parents=True)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("DATA_DIR_NAME", "data")
    monkeypatch.delenv("GPT_SOVITS_DIR", raising=False)
    get_settings.cache_clear()
    await init_db(get_settings().db_path)
    d_drive_single = tmp_path / "mock_d_drive" / "GPT-SoVITS-v2pro"
    d_drive_nested = d_drive_single / "GPT-SoVITS-v2pro"
    d_assets = _create_dummy_voice_assets(d_drive_nested, "d")
    p_parent_single = project_root.parent / "GPT-SoVITS-parent-single"
    ps_assets = _create_dummy_voice_assets(p_parent_single, "ps")
    p_parent_nested = project_root.parent / "GPT-SoVITS-parent-nested" / "GPT-SoVITS-inner"
    pn_assets = _create_dummy_voice_assets(p_parent_nested, "pn")
    p_in_sovits = project_root / "GPT-SoVITS"
    in_ckpt, _ = _create_dummy_voice_assets(p_in_sovits, "in", with_wav=False)
    custom_engine = tmp_path / "custom_configured_engine"
    (project_root / "data").mkdir(parents=True, exist_ok=True)
    (project_root / "data" / "sovits_dir.txt").write_text(str(custom_engine), encoding="utf-8")
    ce_ckpt, _ = _create_dummy_voice_assets(custom_engine, "ce", with_wav=False)
    orig_glob = glob.glob
    def mock_glob(pattern, *args, **kwargs):
        if "D:\\GPT-SoVITS*\\GPT-SoVITS*" in pattern or "D:/GPT-SoVITS*/GPT-SoVITS*" in pattern:
            return [str(d_drive_nested)]
        if "D:\\GPT-SoVITS*" in pattern or "D:/GPT-SoVITS*" in pattern:
            return [str(d_drive_single)]
        return orig_glob(pattern, *args, **kwargs)
    monkeypatch.setattr(glob, "glob", mock_glob)
    monkeypatch.setattr("galgame2voice.utils.path_guard.glob.glob", mock_glob, raising=False)
    assert get_effective_sovits_dir(project_root) == custom_engine.resolve()
    discovered = discover_gpt_sovits_roots(project_root)
    roots = get_authorized_roots(include_sovits=True)
    for expected in (custom_engine, p_in_sovits, p_parent_single, p_parent_nested, d_drive_single, d_drive_nested):
        assert expected.resolve() in discovered
        assert expected.resolve() in roots, f"{expected} must be in get_authorized_roots()"
    scanned = _scanned_gpt_paths()
    for ckpt in (d_assets[0], ps_assets[0], pn_assets[0], in_ckpt, ce_ckpt):
        assert str(ckpt) in scanned
    for assets in (d_assets, ps_assets, pn_assets):
        _validate_assets(*assets)
    d_ckpt, d_pth, d_wav = d_assets
    async with AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:8080") as client:
        resp = await client.post("/api/voice/profiles", json={
            "name": "MultiDriveVoice", "gpt_weights_path": str(d_ckpt), "sovits_weights_path": str(d_pth),
            "ref_audio_path": str(d_wav), "prompt_text": "你好",
        })
    assert resp.status_code == 201, resp.text
    created = resp.json()
    assert created["name"] == "MultiDriveVoice"
    assert created["profile"]["gpt_weights_path"] == str(d_ckpt)
    unauthorized = tmp_path / "private_stolen_dir"
    unauthorized.mkdir(parents=True)
    unauth_ckpt = unauthorized / "evil.ckpt"
    unauth_ckpt.write_bytes(b"evil")
    with pytest.raises(PathTraversalError):
        validate_voice_profile_paths(gpt_weights_path=str(unauth_ckpt), sovits_weights_path=str(d_pth))


async def test_sovits_dir_hint_priority_and_coexistence_with_env_var(tmp_path, monkeypatch):
    """sovits_dir.txt beats GPT_SOVITS_DIR (which is the fallback), both are discovered/authorized,
    and an explicit project_root uses its own data/sovits_dir.txt."""
    project_root = tmp_path / "workspace" / "project"
    project_root.mkdir(parents=True)
    monkeypatch.setenv("GALGAME2VOICE_PROJECT_ROOT", str(project_root))
    monkeypatch.setenv("DATA_DIR_NAME", "data")
    env_engine = tmp_path / "env_configured_engine"
    env_assets = _create_dummy_voice_assets(env_engine, "env")
    hint_engine = tmp_path / "web_saved_engine"
    hint_assets = _create_dummy_voice_assets(hint_engine, "hint")
    monkeypatch.setenv("GPT_SOVITS_DIR", str(env_engine))
    (project_root / "data").mkdir(parents=True, exist_ok=True)
    hint_file = project_root / "data" / "sovits_dir.txt"
    hint_file.write_text(str(hint_engine), encoding="utf-8")
    get_settings.cache_clear()
    await init_db(get_settings().db_path)
    assert get_effective_sovits_dir(project_root) == hint_engine.resolve()
    discovered = discover_gpt_sovits_roots(project_root)
    roots = get_authorized_roots(include_sovits=True)
    scanned = _scanned_gpt_paths()
    for engine, assets in ((hint_engine, hint_assets), (env_engine, env_assets)):
        assert engine.resolve() in discovered
        assert engine.resolve() in roots
        assert str(assets[0]) in scanned
        _validate_assets(*assets)
    other_root = tmp_path / "other_project"
    other_engine = tmp_path / "other_project_engine"
    other_engine.mkdir(parents=True)
    (other_root / "data").mkdir(parents=True, exist_ok=True)
    (other_root / "data" / "sovits_dir.txt").write_text(str(other_engine), encoding="utf-8")
    assert get_effective_sovits_dir(other_root) == other_engine.resolve()
    hint_file.unlink()
    assert get_effective_sovits_dir(project_root) == env_engine.resolve()


def test_find_ffmpeg_caching():
    reset_ffmpeg_cache()
    found1 = find_ffmpeg()
    assert found1 == find_ffmpeg()
    if found1:
        assert Path(found1).is_file() or Path(f"{found1}.exe").is_file()


async def test_convert_wav_to_ogg_with_mocked_ffmpeg(monkeypatch):
    """convert_wav_to_ogg runs the conversion pipeline and cleans up its temp files."""
    mock_ogg = b"OggS" + b"\x00" * 32
    monkeypatch.setattr("galgame2voice.utils.audio_converter.find_ffmpeg", lambda path=None: "/mock/ffmpeg")
    captured_paths: list[Path] = []
    async def fake_run_ffmpeg(*cmd_args, **kwargs):
        out_path = Path(cmd_args[-1])
        in_path = Path(cmd_args[cmd_args.index("-i") + 1])
        assert in_path.exists()
        out_path.write_bytes(mock_ogg)
        captured_paths.extend([in_path, out_path])
    monkeypatch.setattr("galgame2voice.utils.audio_converter.run_ffmpeg_command", fake_run_ffmpeg)
    assert await convert_wav_to_ogg(_create_wav()) == mock_ogg
    assert len(captured_paths) == 2
    for p in captured_paths:
        assert not p.exists()


def _clear_ffmpeg_env(monkeypatch, *, path_value: str | None = "", stub_internal_finders: bool = False) -> None:
    reset_ffmpeg_cache()
    if path_value is not None:
        monkeypatch.setenv("PATH", path_value)
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFMPEG_BIN", raising=False)
    if stub_internal_finders:
        monkeypatch.setattr("galgame2voice.utils.audio_converter._find_ffmpeg_in_python_env", lambda *a: None)
        monkeypatch.setattr("galgame2voice.utils.audio_converter._find_ffmpeg_in_project_dirs", lambda *a: None)


def _setup_ffmpeg_precedence(
    monkeypatch, tmp_path: Path, *, bundled=False, venv=False, system=False, project_root_tools=False, patch_venv_none=False,
) -> SimpleNamespace:
    _clear_ffmpeg_env(monkeypatch, path_value=None)
    exe_name = "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg"
    install_root = tmp_path / ("portable_root" if bundled else ("empty_install" if project_root_tools else "empty_root"))
    install_root.mkdir(parents=True)
    def fake_bin(path: Path, content: bytes) -> Path:
        path.parent.mkdir(parents=True)
        path.write_bytes(content)
        return path
    bundled_bin = fake_bin(install_root / "tools" / exe_name, b"fake bundled binary") if bundled else None
    project_root = install_root
    if project_root_tools:
        project_root = tmp_path / "project_root"
        bundled_bin = fake_bin(project_root / "tools" / exe_name, b"fake")
    venv_bin = fake_bin(tmp_path / "venv_bin" / exe_name, b"fake venv binary") if venv else None
    system_bin = fake_bin(tmp_path / "system_bin" / exe_name, b"fake system binary") if system else None
    monkeypatch.setattr("galgame2voice.runtime_paths.get_install_root", lambda: install_root)
    monkeypatch.setattr(get_settings(), "project_root", project_root)
    if venv_bin is not None:
        monkeypatch.setattr("galgame2voice.utils.audio_converter._find_ffmpeg_in_python_env", lambda *a: str(venv_bin.resolve()))
    elif patch_venv_none:
        monkeypatch.setattr("galgame2voice.utils.audio_converter._find_ffmpeg_in_python_env", lambda *a: None)
    if system_bin is not None:
        monkeypatch.setattr("shutil.which", lambda cmd: str(system_bin.resolve()) if "ffmpeg" in cmd else None)
    return SimpleNamespace(
        exe_name=exe_name, install_root=install_root, bundled_bin=bundled_bin, venv_bin=venv_bin, system_bin=system_bin,
    )


@pytest.mark.requires_piped_subprocess
def test_find_ffmpeg_path_stripped_discovers_bundled_imageio(monkeypatch):
    _clear_ffmpeg_env(monkeypatch, stub_internal_finders=True)
    expected_bin = imageio_ffmpeg.get_ffmpeg_exe()
    assert Path(expected_bin).is_file(), f"imageio_ffmpeg binary missing at {expected_bin}"
    discovered = find_ffmpeg()
    assert discovered is not None
    assert Path(discovered).is_file()
    assert Path(discovered).resolve() == Path(expected_bin).resolve()
    assert is_ffmpeg_available() is True
    assert find_ffmpeg() == discovered


@pytest.mark.requires_piped_subprocess
def test_find_ffmpeg_custom_path_override(tmp_path):
    reset_ffmpeg_cache()
    assert find_ffmpeg(str(tmp_path / "non_existent_binary")) is None
    fake_bin = tmp_path / "custom_ffmpeg"
    fake_bin.touch(mode=0o755)
    assert find_ffmpeg(str(fake_bin)) == str(fake_bin.resolve())


def test_find_ffmpeg_in_python_env_skips_posix_system_prefixes(monkeypatch, tmp_path):
    venv_dir = tmp_path / "isolated_venv"
    (venv_dir / "bin").mkdir(parents=True)
    fake_ffmpeg = venv_dir / "bin" / "ffmpeg"
    fake_ffmpeg.write_text("#!/bin/sh\n")
    monkeypatch.setattr("sys.platform", "linux")
    monkeypatch.setattr("sys.prefix", "/usr")
    monkeypatch.setattr("sys.base_prefix", "/usr")
    assert _find_ffmpeg_in_python_env("ffmpeg", "bin") is None
    monkeypatch.setattr("sys.prefix", str(venv_dir))
    assert _find_ffmpeg_in_python_env("ffmpeg", "bin") == str(fake_ffmpeg.resolve())


@pytest.mark.requires_piped_subprocess
def test_find_ffmpeg_prefers_bundled_tools_over_system_path(monkeypatch, tmp_path):
    env = _setup_ffmpeg_precedence(monkeypatch, tmp_path, bundled=True, system=True)
    from scripts import desktop_entry
    monkeypatch.setattr(desktop_entry, "get_install_root", lambda: env.install_root)
    discovered = find_ffmpeg()
    assert discovered is not None
    assert Path(discovered).resolve() == env.bundled_bin.resolve()
    assert Path(discovered).resolve() != env.system_bin.resolve()
    mock_tkinter = MagicMock()
    mock_tkinter.Tcl.return_value.eval.return_value = "2"
    with patch.dict(sys.modules, {"tkinter": mock_tkinter}), \
         patch("galgame2voice.utils.audio_converter.convert_wav_to_ogg", return_value=b"OggS_fake_stream"):
        desktop_entry.verify_portable_runtime()


@pytest.mark.requires_piped_subprocess
@pytest.mark.parametrize(
    ("layout", "winner", "loser"),
    [
        ({"bundled": True, "venv": True, "system": True}, "bundled_bin", None),
        ({"venv": True, "system": True}, "venv_bin", "system_bin"),
        ({"system": True, "patch_venv_none": True}, "system_bin", None),
    ],
    ids=["bundled-over-venv-and-system", "venv-over-system", "system-when-bundled-missing"],
)
def test_find_ffmpeg_precedence(monkeypatch, tmp_path, layout, winner, loser):
    env = _setup_ffmpeg_precedence(monkeypatch, tmp_path, **layout)
    discovered = find_ffmpeg()
    assert discovered is not None
    assert Path(discovered).resolve() == getattr(env, winner).resolve()
    if loser:
        assert Path(discovered).resolve() != getattr(env, loser).resolve()


@pytest.mark.requires_piped_subprocess
def test_find_ffmpeg_in_project_dirs_checks_both_install_root_and_project_root(monkeypatch, tmp_path):
    env = _setup_ffmpeg_precedence(monkeypatch, tmp_path, project_root_tools=True)
    found = _find_ffmpeg_in_project_dirs(env.exe_name)
    assert found is not None
    assert Path(found).resolve() == env.bundled_bin.resolve()


@pytest.mark.requires_piped_subprocess
async def test_audio_converter_wav_to_ogg_with_bundled_imageio(monkeypatch):
    _clear_ffmpeg_env(monkeypatch)
    converted_ogg = await convert_wav_to_ogg(_create_wav(duration_s=0.2))
    assert len(converted_ogg) > 0
    assert converted_ogg.startswith(b"OggS")


@pytest.mark.requires_piped_subprocess
@pytest.mark.parametrize("path_value", [None, "/nonexistent/dir:/dev/null/notdir"], ids=["unset", "garbage"])
def test_find_ffmpeg_bad_path_still_discovers_binary(monkeypatch, path_value):
    monkeypatch.delenv("FFMPEG_PATH", raising=False)
    monkeypatch.delenv("FFMPEG_BIN", raising=False)
    if path_value is None:
        monkeypatch.delenv("PATH", raising=False)
    else:
        monkeypatch.setenv("PATH", path_value)
    reset_ffmpeg_cache()
    discovered = find_ffmpeg()
    assert discovered is not None, f"Discovery failed under PATH={path_value}"
    assert Path(discovered).is_file()
    assert is_ffmpeg_available() is True


@pytest.mark.requires_piped_subprocess
def test_find_ffmpeg_directory_and_nonexecutable_custom_paths(tmp_path):
    reset_ffmpeg_cache()
    sub_dir = tmp_path / "not_a_binary_dir"
    sub_dir.mkdir()
    assert find_ffmpeg(str(sub_dir)) is None
    script = tmp_path / "fake_ffmpeg.sh"
    script.write_text("#!/bin/sh\necho not ffmpeg")
    script.chmod(0o644)
    assert find_ffmpeg(str(script)) == str(script.resolve())


@pytest.mark.requires_piped_subprocess
def test_find_ffmpeg_imageio_generic_exception_and_missing_path(monkeypatch):
    _clear_ffmpeg_env(monkeypatch, stub_internal_finders=True)
    for kwargs in ({"side_effect": Exception("Simulated DLL missing")}, {"return_value": "/nonexistent/ffmpeg/bin"}):
        reset_ffmpeg_cache()
        with patch("imageio_ffmpeg.get_ffmpeg_exe", **kwargs):
            assert find_ffmpeg() is None
            assert is_ffmpeg_available() is False


@pytest.mark.requires_piped_subprocess
async def test_find_ffmpeg_concurrent_probes_with_cache_resets():
    results, errors = [], []
    async def worker(idx: int):
        try:
            if idx % 10 == 0:
                reset_ffmpeg_cache()
            results.append(await asyncio.to_thread(find_ffmpeg))
        except Exception as exc:
            errors.append(exc)
    await asyncio.gather(*(worker(i) for i in range(50)))
    assert len(errors) == 0, f"Encountered errors during concurrent probes: {errors}"
    assert len(results) == 50
    assert all(r is not None for r in results)


async def test_tts_cache_manager_in_memory_tracking(tmp_path):
    db_path = tmp_path / "test.db"
    await init_db(db_path)
    mgr = TtsCacheManager(cache_dir=tmp_path / "cache", db_path=db_path, max_cache_mb=10, max_entries=50)
    assert mgr._disk_bytes_total is None
    assert mgr._stats_initialized is False
    await mgr.get_stats()
    assert (mgr._disk_bytes_total, mgr._disk_files_total, mgr._stats_initialized) == (0, 0, True)
    total = 0
    for n, size in ((1, 40), (2, 100)):
        data = b"RIFF" + b"\x00" * size
        total += len(data)
        await mgr.put(cache_key=f"key{n}", text=f"text{n}", clean_text=f"text{n}", voice_profile_id=1,
                      params_hash=f"hash{n}", audio_bytes=data)
        assert mgr._disk_bytes_total == total
        assert mgr._disk_files_total == n
    await mgr.clear()
    assert (mgr._disk_bytes_total, mgr._disk_files_total, mgr._stats_initialized) == (0, 0, True)


@pytest.mark.parametrize(
    "simulated_project_root,simulated_db_path,expected_relative_path",
    [
        (Path("C:/Users/JIYIF/Documents/New project/galgame2voice"),
         Path("C:/Users/JIYIF/Documents/New project/galgame2voice/data/galgame2voice.db"), "data/galgame2voice.db"),
        (Path("C:/Users/JIYIF/Documents/New project/galgame2voice"),
         Path("C:/Users/JIYIF/Documents/New project/galgame2voice/custom_data/app.db"), "custom_data/app.db"),
        (Path("/home/user/workspace/galgame2voice"),
         Path("/home/user/workspace/galgame2voice/data/galgame2voice.db"), "data/galgame2voice.db"),
        # Outside the project root -> fallback to data/<name>
        (Path("C:/Users/JIYIF/galgame2voice"), Path("D:/external_data/test_db.sqlite3"), "data/test_db.sqlite3"),
        (Path("/app/galgame2voice"), Path("/tmp/pytest-of-root/temp.db"), "data/temp.db"),
        pytest.param(
            Path("C:/galgame2voice"), Path(r"\\remote-server\share\data.db"), "data/data.db",
            marks=pytest.mark.skipif(
                sys.platform != "win32",
                reason="UNC path parsing is Windows-specific; POSIX treats backslashes as literal characters",
            ),
        ),
    ],
)
def test_path_normalization_logic(simulated_project_root, simulated_db_path, expected_relative_path):
    rel_db_path = _resolve_rel_db_path(simulated_db_path, simulated_project_root, "data")
    assert rel_db_path == expected_relative_path


async def test_run_ffmpeg_transcode_offloads_filesystem_io(monkeypatch):
    import asyncio
    from galgame2voice.utils import audio_converter

    to_thread_calls = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", repr(func)))
        return await real_to_thread(func, *args, **kwargs)

    async def fake_run_ffmpeg(*cmd, timeout=30.0):
        Path(cmd[-1]).write_bytes(b"OggS\x00\x02")  # noqa: ASYNC240
        return b""

    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)
    monkeypatch.setattr(audio_converter, "find_ffmpeg", lambda _path=None: "ffmpeg")
    monkeypatch.setattr(audio_converter, "run_ffmpeg_command", fake_run_ffmpeg)

    result = await audio_converter._run_ffmpeg_transcode(
        input_bytes=b"RIFF\x00\x00\x00\x00WAVE",
        in_suffix=".wav",
        out_suffix=".ogg",
        build_args=lambda i, o: ["-i", i, o],
        expected_header=b"OggS",
        header_error="Invalid OGG output",
    )

    assert result == b"OggS\x00\x02"
    assert to_thread_calls.count("_create_temp_path") == 2
    assert "read_bytes" in to_thread_calls
    assert to_thread_calls.count("_unlink_if_exists") == 2


@pytest.mark.parametrize("configured_folder", ["absolute", "../private"])
def test_external_data_directory_never_leaks_its_location(tmp_path, configured_folder):
    external = tmp_path / "private" / "history.db"
    folder = str(external.parent) if configured_folder == "absolute" else configured_folder
    assert _resolve_rel_db_path(external, tmp_path / "app", folder) == "data/history.db"


async def test_live_system_status_endpoint_returns_normalized_path():
    app = FastAPI()
    app.include_router(health_router)
    with patch("galgame2voice.routers.health.require_auth", return_value="admin"):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.get("/api/system/status", headers={"X-Auth-Token": "test_token"})
    assert response.status_code == 200, f"Health endpoint returned status {response.status_code}: {response.text}"
    path_val = response.json()["database"]["path"]
    settings = get_settings()
    # The isolation fixture keeps the DB outside the repo; the endpoint must conceal that temp path.
    if settings.db_path.is_relative_to(settings.project_root):
        expected = settings.db_path.relative_to(settings.project_root).as_posix()
    else:
        expected = f"data/{settings.db_path.name}"
    assert path_val == expected
    assert "C:" not in path_val
    assert "Users" not in path_val
    assert "\\" not in path_val


@pytest.fixture
def app_client(monkeypatch):
    fd, db_path = tempfile.mkstemp(suffix=".db", prefix="m1_adv_chal_")
    os.close(fd)
    asyncio.run(init_db(db_path))
    monkeypatch.setenv("DATABASE_PATH", db_path)
    with TestClient(create_app(), base_url="http://127.0.0.1:8080") as client:
        yield client
    try:
        os.remove(db_path)
    except OSError:
        pass


def test_static_audio_path_traversal_attempts(app_client):
    for payload in (
        "/audio/../main.py",
        "/audio/../../galgame2voice/main.py",
        "/audio/..%2f..%2fgalgame2voice%2fmain.py",
        "/audio/..%5c..%5cgalgame2voice%5cmain.py",
        "/audio/%2e%2e%2f%2e%2e%2fmain.py",
        "/audio/....//....//galgame2voice/main.py",
        "/audio/C:/Windows/win.ini",
        "/audio/c:\\windows\\system32\\calc.exe",
        "/audio/cache/../../galgame2voice/routers/config.py",
        "/audio/cache/%2e%2e%2f%2e%2e%2fPROJECT.md",
        "/audio/NUL",
        "/audio/CON",
        "/audio/COM1",
    ):
        resp = app_client.get(payload)
        assert resp.status_code in (400, 404, 405), f"Path traversal succeeded or unhandled on {payload}: {resp.status_code}"
        assert "def create_app" not in resp.text
        assert "M1_SECURITY" not in resp.text


def test_legitimate_audio_file_serving_works(app_client):
    test_wav = get_settings().audio_dir / "valid_test_audio.wav"
    test_wav.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt \x10\x00\x00\x00")
    try:
        resp = app_client.get("/audio/valid_test_audio.wav")
        assert resp.status_code == 200
        assert resp.content.startswith(b"RIFF")
    finally:
        test_wav.unlink(missing_ok=True)


def test_browse_file_api_handles_arbitrary_inputs(app_client):
    pytest.importorskip("tkinter")
    payload = {"file_type": "invalid_type_123", "initial_dir": "C:\\InvalidNonExistentPath9876"}
    with patch("tkinter.filedialog.askopenfilename", side_effect=Exception("Headless mode")):
        resp = app_client.post("/api/voice/browse-file", json=payload)
    assert resp.status_code == 200
    assert resp.json() == {"selected_path": "", "picker_unavailable": True}
