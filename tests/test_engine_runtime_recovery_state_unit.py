"""Unit tests for engine_runtime, engine_recovery, engine_state, and sovits_installation."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from galgame2voice.services import engine_recovery, engine_runtime, engine_state, sovits_installation
from galgame2voice.services.sovits_endpoint import parse_sovits_endpoint


# ---------------------------------------------------------------------------
# engine_runtime.py
# ---------------------------------------------------------------------------


def test_prepare_engine_entrypoint_rewrites_legacy_temp(tmp_path: Path) -> None:
    engine_dir = tmp_path / "engine"
    engine_dir.mkdir()
    cache_dir = tmp_path / "cache"
    api_file = engine_dir / "api_v2.py"
    api_file.write_text(
        'import os\nnow_dir = os.getcwd()\n_temp_dir = os.path.join(now_dir, "TEMP")\nprint(_temp_dir)\n',
        encoding="utf-8-sig",
    )

    result = engine_runtime.prepare_engine_entrypoint(engine_dir, cache_dir)
    assert result != api_file
    assert result.parent == cache_dir
    assert result.name.startswith("api_v2-")
    content = result.read_text(encoding="utf-8")
    assert 'os.environ.get("TMPDIR") or os.path.join(now_dir, "TEMP")' in content


def test_prepare_engine_entrypoint_returns_original_when_no_match(tmp_path: Path) -> None:
    engine_dir = tmp_path / "engine"
    engine_dir.mkdir()
    cache_dir = tmp_path / "cache"
    api_file = engine_dir / "api_v2.py"
    api_file.write_text("print('hello')\n", encoding="utf-8")

    result = engine_runtime.prepare_engine_entrypoint(engine_dir, cache_dir)
    assert result == api_file
    assert not cache_dir.exists()


def test_write_engine_guard_creates_file(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache" / "nested"
    guard = engine_runtime.write_engine_guard(cache_dir)
    assert guard == cache_dir / "engine_guard.py"
    assert guard.is_file()
    text = guard.read_text(encoding="utf-8")
    assert "class EngineGuardMiddleware" in text


def test_engine_launch_dataclass_is_frozen() -> None:
    launch = engine_runtime.EngineLaunch(
        process=object(),
        host="127.0.0.1",
        port=9880,
        device="cuda",
        is_half=True,
    )
    assert launch.started_at is None
    with pytest.raises(AttributeError):
        launch.port = 9881  # type: ignore[misc]


# ---------------------------------------------------------------------------
# engine_recovery.py
# ---------------------------------------------------------------------------


def test_decode_log_tail_handles_utf8_and_gb18030() -> None:
    utf8_line = "正常日志".encode("utf-8")
    gbk_line = "中文路径".encode("gb18030")
    raw = utf8_line + b"\n" + gbk_line
    decoded = engine_recovery._decode_log_tail(raw)
    assert "正常日志" in decoded
    assert "中文路径" in decoded


def test_engine_failure_message_missing_file_returns_generic(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.log"
    assert engine_recovery.engine_failure_message(missing) == engine_recovery.ENGINE_GENERIC_FAILURE_MESSAGE


@pytest.mark.parametrize(
    ("log_text", "expected_substr"),
    [
        ("OSError: [WinError 1455] The paging file is too small", "页面文件"),
        ("RuntimeError: DefaultCPUAllocator: not enough memory", "系统内存不足"),
        ("MemoryError: unable to allocate", "系统内存不足"),
        ("CUDA out of memory. Tried to allocate", "显存不足"),
        (
            f"{engine_recovery.ENGINE_ON_HOST_PYTHON}\nModuleNotFoundError: No module named 'torch'",
            "本程序自己的 Python",
        ),
        ("ModuleNotFoundError: No module named 'torch'", "运行环境不完整"),
        ("DLL load failed while importing _C", "运行环境不完整"),
        ("FileNotFoundError: [Errno 2] No such file or directory: 'model.pth'", "缺少模型或配置文件"),
        ("PermissionError: [Errno 13] Permission denied", "无法读写当前目录"),
        ("Some unknown crash happened", "语音引擎未能启动"),
    ],
)
def test_engine_failure_message_classifies_errors(tmp_path: Path, log_text: str, expected_substr: str) -> None:
    log_path = tmp_path / "gpt_sovits.log"
    log_path.write_text(
        f"{engine_recovery.ENGINE_LOG_START}\nold error\n{engine_recovery.ENGINE_LOG_START}\n{log_text}\n",
        encoding="utf-8",
    )
    msg = engine_recovery.engine_failure_message(log_path)
    assert expected_substr in msg


def test_engine_failure_message_uses_only_last_start_marker(tmp_path: Path) -> None:
    log_path = tmp_path / "gpt_sovits.log"
    log_path.write_text(
        f"{engine_recovery.ENGINE_LOG_START}\nCUDA out of memory\n{engine_recovery.ENGINE_LOG_START}\nClean exit\n",
        encoding="utf-8",
    )
    assert engine_recovery.engine_failure_message(log_path) == engine_recovery.ENGINE_GENERIC_FAILURE_MESSAGE


# ---------------------------------------------------------------------------
# engine_state.py
# ---------------------------------------------------------------------------


def test_engine_restart_lock_and_guard() -> None:
    ep = parse_sovits_endpoint("http://127.0.0.1:9880", source="default")
    assert not engine_state.is_restarting_endpoint(ep)

    lock = engine_state.try_begin_engine_restart("http://127.0.0.1:9880")
    assert lock is not None
    try:
        assert engine_state.is_restarting_endpoint(ep)
        assert engine_state.try_begin_engine_restart("http://127.0.0.1:9880") is None
    finally:
        engine_state.finish_engine_restart(lock)

    assert not engine_state.is_restarting_endpoint(ep)

    with engine_state.engine_restart_guard("http://127.0.0.1:9880"):
        assert engine_state.is_restarting_endpoint(ep)
    assert not engine_state.is_restarting_endpoint(ep)


@pytest.mark.asyncio
async def test_probe_gpt_sovits_invalid_scheme() -> None:
    res = await engine_state.probe_gpt_sovits("ftp://127.0.0.1:9880")
    assert res.status == "unreachable"
    assert "Invalid base_url" in (res.error or "")


@pytest.mark.asyncio
async def test_probe_gpt_sovits_default_client_reachable_and_marks_ready() -> None:
    mock_client = MagicMock()
    mock_client.base_url = "http://127.0.0.1:9880"
    mock_client.check_health = AsyncMock(
        return_value={"connected": True, "url": "http://127.0.0.1:9880", "status": "ok"}
    )
    get_launch = MagicMock(return_value="launch-obj")
    mark_ready = MagicMock()
    engine_state.register_launch_state_hooks(get_launch, mark_ready)
    try:
        with patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", return_value=mock_client):
            res = await engine_state.probe_gpt_sovits("http://127.0.0.1:9880")
        assert res.status == "reachable"
        assert res.error is None
        get_launch.assert_called_once_with("http://127.0.0.1:9880")
        mark_ready.assert_called_once_with("launch-obj", "http://127.0.0.1:9880")
    finally:
        engine_state.register_launch_state_hooks(lambda _u: None, lambda _l, _u: None)


@pytest.mark.asyncio
async def test_probe_gpt_sovits_default_client_busy() -> None:
    mock_client = MagicMock()
    mock_client.base_url = "http://127.0.0.1:9880"
    mock_client.check_health = AsyncMock(
        return_value={"connected": False, "url": "http://127.0.0.1:9880", "status": "busy", "error": "busy"}
    )
    with patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", return_value=mock_client):
        res = await engine_state.probe_gpt_sovits("http://127.0.0.1:9880")
    assert res.status == "busy"
    assert res.error == "busy"


@pytest.mark.asyncio
async def test_probe_gpt_sovits_custom_target_reachable_and_read_timeout() -> None:
    mock_client = MagicMock()
    mock_client.base_url = "http://127.0.0.1:9880"

    ok_resp = SimpleNamespace(status_code=200)
    mock_one_shot = MagicMock()
    mock_one_shot.__aenter__ = AsyncMock(return_value=mock_one_shot)
    mock_one_shot.__aexit__ = AsyncMock(return_value=False)
    mock_one_shot.get = AsyncMock(return_value=ok_resp)

    with (
        patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", return_value=mock_client),
        patch("galgame2voice.services.engine_state.httpx.AsyncClient", return_value=mock_one_shot),
    ):
        res = await engine_state.probe_gpt_sovits("http://127.0.0.1:9881")
    assert res.status == "reachable"

    mock_one_shot.get = AsyncMock(side_effect=httpx.ReadTimeout("timeout"))
    with (
        patch("galgame2voice.services.gpt_sovits_client.get_gpt_sovits_client", return_value=mock_client),
        patch("galgame2voice.services.engine_state.httpx.AsyncClient", return_value=mock_one_shot),
    ):
        res_busy = await engine_state.probe_gpt_sovits("http://127.0.0.1:9881")
    assert res_busy.status == "busy"
    assert "ReadTimeout" in (res_busy.error or "")


# ---------------------------------------------------------------------------
# sovits_installation.py
# ---------------------------------------------------------------------------


def _make_valid_engine(engine_dir: Path, *, with_python: bool = True) -> None:
    engine_dir.mkdir(parents=True, exist_ok=True)
    (engine_dir / "api_v2.py").write_text("# api", encoding="utf-8")
    cfg = engine_dir / "GPT_SoVITS" / "configs"
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "tts_infer.yaml").write_text("version: 2\n", encoding="utf-8")
    pretrained = engine_dir / "GPT_SoVITS" / "pretrained_models"
    pretrained.mkdir(parents=True, exist_ok=True)
    (pretrained / "dummy.ckpt").write_bytes(b"ckpt")
    if with_python:
        if sys.platform == "win32":
            rt = engine_dir / "runtime"
            rt.mkdir(parents=True, exist_ok=True)
            (rt / "python.exe").write_bytes(b"exe")
        else:
            rt = engine_dir / ".venv" / "bin"
            rt.mkdir(parents=True, exist_ok=True)
            (rt / "python").write_bytes(b"py")


def test_read_sovits_directory_hint_utf8_bom_and_gbk(tmp_path: Path) -> None:
    f1 = tmp_path / "utf8.txt"
    f1.write_bytes(b'\xef\xbb\xbf  "C:\\sovits\\dir"  \n')
    assert sovits_installation.read_sovits_directory_hint(f1) == r"C:\sovits\dir"

    f2 = tmp_path / "gbk.txt"
    f2.write_bytes("D:\\语音引擎".encode("gb18030"))
    assert sovits_installation.read_sovits_directory_hint(f2) == "D:\\语音引擎"


def test_read_sovits_directory_resolves_relative_and_missing(tmp_path: Path) -> None:
    assert sovits_installation.read_sovits_directory(tmp_path) is None
    hint = tmp_path / "data" / "sovits_dir.txt"
    hint.parent.mkdir(parents=True)
    hint.write_text("   ", encoding="utf-8")
    assert sovits_installation.read_sovits_directory(tmp_path) is None

    hint.write_text("../my_engine", encoding="utf-8")
    resolved = sovits_installation.read_sovits_directory(tmp_path)
    assert resolved == (tmp_path / "../my_engine").resolve()


def test_missing_engine_parts_and_inspect_sovits_directory(tmp_path: Path) -> None:
    project_root = tmp_path / "app"
    project_root.mkdir()
    assert sovits_installation.inspect_sovits_directory(project_root)["valid"] is False

    engine_dir = tmp_path / "GPT-SoVITS"
    _make_valid_engine(engine_dir, with_python=True)
    saved = sovits_installation.save_sovits_directory(project_root, str(engine_dir))
    assert saved["valid"] is True
    assert saved["runtime_available"] is True

    # Remove pretrained_models contents -> incomplete
    for p in (engine_dir / "GPT_SoVITS" / "pretrained_models").iterdir():
        p.unlink()
    incomplete = sovits_installation.inspect_sovits_directory(project_root)
    assert incomplete["valid"] is False
    assert "pretrained_models" in incomplete["message"]


def test_save_sovits_directory_validation_errors(tmp_path: Path) -> None:
    project_root = tmp_path / "app"
    project_root.mkdir()

    with pytest.raises(ValueError, match="有效的引擎文件夹"):
        sovits_installation.save_sovits_directory(project_root, "   ")

    with pytest.raises(ValueError, match="有效的引擎文件夹"):
        sovits_installation.save_sovits_directory(project_root, "bad\x00path")

    # The folder a package was extracted into stands for the engine inside it
    outer = tmp_path / "outer"
    inner = outer / "GPT-SoVITS-v2"
    _make_valid_engine(inner)
    saved = sovits_installation.save_sovits_directory(project_root, str(outer))
    assert os.path.samefile(saved["directory"], inner)

    # Subfolder inside engine
    sub = inner / "GPT_SoVITS"
    with pytest.raises(ValueError, match="改选"):
        sovits_installation.save_sovits_directory(project_root, str(sub))

    # Passing api_v2.py file path directly resolves to parent
    res = sovits_installation.save_sovits_directory(project_root, str(inner / "api_v2.py"))
    assert res["valid"] is True
    assert os.path.samefile(res["directory"], inner)
