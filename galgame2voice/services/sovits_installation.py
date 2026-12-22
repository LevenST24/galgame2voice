"""Local engine directory hints shared by the launcher, settings and model browser."""

import os
from pathlib import Path
import sys
import tempfile


def read_sovits_directory_hint(file: Path) -> str:
    """Read a hint file as UTF-8 (with optional BOM) or GBK, stripping whitespace and quotes."""
    raw = file.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Notepad's "ANSI" save on Chinese Windows writes the path in GBK.
        text = raw.decode("gb18030")
    return text.strip().strip("\"'")


def read_sovits_directory(project_root: Path, hint_file: Path | None = None) -> Path | None:
    """Resolve quoted/BOM/relative hints against the install root, never the cwd."""
    file = hint_file if hint_file is not None else project_root / "data" / "sovits_dir.txt"
    if not file.is_file():
        return None
    value = read_sovits_directory_hint(file)
    if not value:
        return None
    directory = Path(value).expanduser()
    if not directory.is_absolute():
        directory = project_root / directory
    return directory.resolve()


SOURCE_ENGINE_HINT = (
    "请在 GPT-SoVITS 自己的环境里运行「python api_v2.py -a 127.0.0.1 -p 9880」，再在「语音服务」填写语音服务地址。"
)


def find_engine_python(directory: Path) -> Path | None:
    candidates = (
        (directory / "runtime" / "python.exe", directory / "runtime" / "python",
         directory / "runtime" / "python" / "bin" / "python3")
        if sys.platform == "win32"
        else (directory / "runtime" / "python" / "bin" / "python3", directory / "runtime" / "python",
              # A GPT-SoVITS cloned from git usually brings its own virtualenv instead of runtime/.
              directory / ".venv" / "bin" / "python", directory / "venv" / "bin" / "python")
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def missing_engine_parts(directory: Path) -> list[str]:
    """Parts every complete GPT-SoVITS package ships; a half-extracted folder lacks them."""
    missing = []
    engine = directory / "GPT_SoVITS"
    if not any((folder / "configs" / "tts_infer.yaml").is_file() for folder in (engine, directory)):
        missing.append("GPT_SoVITS/configs/tts_infer.yaml")
    pretrained = engine / "pretrained_models"
    try:
        has_models = pretrained.is_dir() and any(pretrained.iterdir())
    except OSError:
        has_models = False
    if not has_models:
        missing.append("GPT_SoVITS/pretrained_models")
    return missing


def _incomplete_message(missing: list[str]) -> str:
    return (
        f"引擎文件夹不完整，缺少 {'、'.join(missing)}。可能还没解压完，"
        "请等解压完成或重新完整解压 GPT-SoVITS 集成包后再选择。"
    )


def inspect_sovits_directory(project_root: Path) -> dict:
    try:
        directory = read_sovits_directory(project_root)
        if directory is None:
            return {"directory": "", "valid": False, "runtime_available": False, "message": "尚未设置本机语音引擎目录；连接远端引擎时无需设置。"}
        valid = directory.is_dir() and (directory / "api_v2.py").is_file()
        missing = missing_engine_parts(directory) if valid else []
        runtime = find_engine_python(directory) is not None if valid else False
        message = "引擎目录有效。引擎的状态、启动和重启都在「运行状态」里。" if valid else "目录已失效或缺少 api_v2.py，请重新选择解压后的引擎文件夹。"
        if missing:
            valid = False
            message = _incomplete_message(missing)
        elif valid and not runtime and sys.platform != "win32":
            message = f"目录有效，但未找到引擎自己的 Python 环境（.venv 或 venv）。{SOURCE_ENGINE_HINT}"
        elif valid and not runtime:
            message = "目录有效，但未找到引擎自带的 Python；便携版需使用包含 runtime 的完整集成包。"
        return {"directory": str(directory), "valid": valid, "runtime_available": runtime, "message": message}
    except (OSError, ValueError, UnicodeError):
        return {"directory": "", "valid": False, "runtime_available": False, "message": "无法读取引擎目录配置，请重新选择并保存。"}


def write_sovits_directory_hint(project_root: Path, directory: Path | str) -> str:
    """Persist the engine directory hint, preserving sibling portability and atomicity."""
    if isinstance(directory, str):
        directory = directory.strip().strip("\"'")
    dir_path = Path(directory).expanduser()
    if not dir_path.is_absolute():
        dir_path = project_root / dir_path
    resolved_dir = dir_path.resolve()
    resolved_root = project_root.resolve()

    stored = str(resolved_dir)
    try:
        if resolved_dir.is_relative_to(resolved_root.parent):
            stored = os.path.relpath(resolved_dir, resolved_root)
    except (ValueError, OSError):
        pass

    data_dir = project_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=data_dir,
            prefix=".sovits-dir-",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(stored)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, data_dir / "sovits_dir.txt")
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return stored


def _single_nested_engine_name(directory: Path) -> str:
    if not directory.is_dir():
        return ""
    found = ""
    try:
        children = [child for child in directory.iterdir() if child.is_dir()]
    except OSError:
        return ""
    for child in children:
        if not (child / "api_v2.py").is_file():
            continue
        if found:
            return ""
        found = child.name
    return found


def save_sovits_directory(project_root: Path, value: str) -> dict:
    value = value.strip().strip("\"'")
    if not value or "\x00" in value:
        raise ValueError("请选择有效的引擎文件夹。")
    directory = Path(value).expanduser()
    if not directory.is_absolute():
        directory = project_root / directory
    try:
        directory = directory.resolve()
        if directory.is_file() and (directory.parent / "api_v2.py").is_file():
            # Explorer's "复制文件地址" on api_v2.py (or any file in the engine) pastes a file path.
            directory = directory.parent
        if not directory.is_dir() or not (directory / "api_v2.py").is_file():
            # GPT_SoVITS, pretrained_models, a model folder under it, or a file in that folder.
            # Four ancestors reach that file and stop before an unrelated api_v2.py higher up.
            engine = next((up for up in directory.parents[:4] if (up / "api_v2.py").is_file()), None)
            if engine is not None and directory.exists():
                folder = directory if directory.is_dir() else directory.parent
                where = "它的上一级文件夹" if engine == folder.parent else "引擎文件夹"
                raise ValueError(f"你选的是引擎里面的“{folder.name}”，请改选{where}“{engine}”。")
            nested = _single_nested_engine_name(directory)
            if not nested:
                raise ValueError("所选文件夹需包含 api_v2.py。请先完整解压 GPT-SoVITS，再选择引擎目录。")
            # Extracting the package into a folder of its own leaves the engine one level down.
            directory = directory / nested
        if getattr(sys, "frozen", False) and find_engine_python(directory) is None:
            raise ValueError("所选引擎缺少 runtime/python.exe，请选择包含运行环境的完整集成包。")
        missing = missing_engine_parts(directory)
        if missing:
            raise ValueError(_incomplete_message(missing))
    except OSError as exc:
        raise ValueError(
            "无法打开所选文件夹。请确认路径正确、当前账户能打开这个文件夹（网络盘需先连接），再重新选择。"
        ) from exc
    write_sovits_directory_hint(project_root, directory)
    return inspect_sovits_directory(project_root)
