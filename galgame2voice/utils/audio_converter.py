"""
Audio conversion utilities wrapping ffmpeg asynchronously for galgame2voice.
Converts WAV audio to OGG/Opus audio.
Includes persistent executable discovery, caching, process cleanup, and format short-circuiting.
"""

import asyncio
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Callable

from galgame2voice.errors import AudioTranscodeFailed, FFmpegUnavailable

logger = logging.getLogger("galgame2voice.utils.audio_converter")

_cached_ffmpeg_bin: str | None = None


def reset_ffmpeg_cache() -> None:
    """Clears the cached ffmpeg executable path (useful for testing)."""
    global _cached_ffmpeg_bin
    _cached_ffmpeg_bin = None


def _find_ffmpeg_in_python_env(exe_name: str, scripts_dir: str) -> str | None:
    """Checks isolated virtualenv or Conda Python scripts directories for ffmpeg binary."""
    system_prefixes = {Path("/"), Path("/usr"), Path("/usr/local")} if sys.platform != "win32" else set()
    for prefix in (sys.prefix, sys.base_prefix):
        if not prefix:
            continue
        prefix_path = Path(prefix)
        try:
            resolved_prefix = prefix_path.resolve()
        except OSError:
            resolved_prefix = prefix_path
        if resolved_prefix in system_prefixes or prefix_path in system_prefixes:
            continue
        candidate = prefix_path / scripts_dir / exe_name
        if candidate.is_file():
            return str(candidate.resolve())
    return None


def _find_ffmpeg_in_project_dirs(exe_name: str) -> str | None:
    """Checks project root and bundled tool directories for ffmpeg binary."""
    from galgame2voice.runtime_paths import get_install_root

    candidate_roots: list[Path] = [get_install_root()]
    try:
        from galgame2voice.config import get_settings

        candidate_roots.append(get_settings().project_root)
    except Exception:
        pass

    seen: set[Path] = set()
    for root in candidate_roots:
        resolved_root = Path(root).resolve()
        if resolved_root in seen:
            continue
        seen.add(resolved_root)

        for candidate_dir in ("tools", "runtime", "bin", "ffmpeg"):
            bundled = resolved_root / candidate_dir / exe_name
            if bundled.is_file():
                return str(bundled.resolve())
    return None


def _resolve_ffmpeg_setting(value: str, exe_name: str) -> str | None:
    """Accepts the ffmpeg program itself or the folder that holds it.

    People commonly point FFMPEG_PATH at the unzipped ``ffmpeg\\bin`` folder,
    sometimes copied with the quotes Explorer's "Copy as path" adds.
    """
    clean = value.strip().strip('"').strip("'").strip()
    if not clean:
        return None
    candidate = Path(clean)
    if candidate.is_dir():
        for inner in (candidate / exe_name, candidate / "bin" / exe_name):
            if inner.is_file():
                return str(inner.resolve())
        return None
    return shutil.which(clean) or (str(candidate.resolve()) if candidate.is_file() else None)


def find_ffmpeg(custom_path: str | None = None) -> str | None:
    """
    Discovers and caches the ffmpeg executable location.
    Checks:
    1. custom_path (if provided and resolvable)
    2. Cached path from previous discovery
    3. Environment variable FFMPEG_PATH or FFMPEG_BIN
    4. Project root & bundled tools directories (tools/ffmpeg, runtime/ffmpeg, etc.)
    5. Local isolated virtualenv (sys.prefix/Scripts/ffmpeg.exe or bin/ffmpeg)
    6. System PATH via shutil.which("ffmpeg")
    7. imageio-ffmpeg bundled binary fallback
    """
    if custom_path:
        # 1. Explicit custom_path: check directly without caching as global default
        resolved = shutil.which(custom_path)
        if resolved:
            return resolved
        p = Path(custom_path)
        if p.is_file():
            return str(p.resolve())
        return None

    global _cached_ffmpeg_bin
    # 2. Cached path from previous discovery
    if _cached_ffmpeg_bin is not None:
        return _cached_ffmpeg_bin

    is_win = sys.platform == "win32"
    exe_name = "ffmpeg.exe" if is_win else "ffmpeg"
    scripts_dir = "Scripts" if is_win else "bin"

    # 3. Environment variables FFMPEG_PATH or FFMPEG_BIN
    for env_var in ("FFMPEG_PATH", "FFMPEG_BIN"):
        resolved = _resolve_ffmpeg_setting(os.environ.get(env_var, ""), exe_name)
        if resolved:
            _cached_ffmpeg_bin = resolved
            return _cached_ffmpeg_bin
        if os.environ.get(env_var, "").strip():
            logger.warning(
                "%s=%r does not point to ffmpeg; looking for ffmpeg elsewhere.",
                env_var,
                os.environ[env_var],
            )

    # 4. Project root & bundled tools directories
    bundled_ffmpeg = _find_ffmpeg_in_project_dirs(exe_name)
    if bundled_ffmpeg:
        _cached_ffmpeg_bin = bundled_ffmpeg
        return _cached_ffmpeg_bin

    # 5. Local isolated virtualenv scripts
    py_env_ffmpeg = _find_ffmpeg_in_python_env(exe_name, scripts_dir)
    if py_env_ffmpeg:
        _cached_ffmpeg_bin = py_env_ffmpeg
        return _cached_ffmpeg_bin

    # 6. System PATH
    system_ffmpeg = shutil.which("ffmpeg") or (shutil.which("ffmpeg.exe") if sys.platform == "win32" else None)
    if system_ffmpeg:
        _cached_ffmpeg_bin = system_ffmpeg
        return _cached_ffmpeg_bin

    # 7. imageio-ffmpeg bundled binary fallback
    try:
        import imageio_ffmpeg

        candidate = imageio_ffmpeg.get_ffmpeg_exe()
        if candidate and Path(candidate).is_file():
            _cached_ffmpeg_bin = candidate
            return _cached_ffmpeg_bin
    except Exception:
        pass

    return None


def is_ffmpeg_available(ffmpeg_path: str | None = None) -> bool:
    """Checks if ffmpeg executable is installed and available."""
    return find_ffmpeg(ffmpeg_path) is not None


def _is_known_non_audio(data: bytes) -> bool:
    """Checks if payload starts with distinct non-audio file magic headers."""
    if not data:
        return True
    return data.startswith((
        b"\x89PNG",
        b"<!DOCTYPE",
        b"<html",
        b"{\n",
        b'{"',
        b"\x7fELF",
        b"PK\x03\x04",
        b"%PDF",
    ))


async def _terminate_subprocess(proc: asyncio.subprocess.Process, timeout: float = 3.0) -> None:
    """Defensively terminates a subprocess and waits for exit."""
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=timeout)
    except (asyncio.TimeoutError, ProcessLookupError, OSError):
        pass


async def run_ffmpeg_command(*args: str, timeout: float = 30.0) -> None:
    """
    Runs ffmpeg command asynchronously with bounded timeout and process cleanup.
    Raises RuntimeError on nonzero exit, or TimeoutError if execution exceeds timeout.
    """
    cmd_args = list(args)
    if cmd_args and cmd_args[0] == "ffmpeg":
        discovered = find_ffmpeg()
        if discovered:
            cmd_args[0] = discovered

    if "-nostdin" not in cmd_args and len(cmd_args) > 1:
        cmd_args.insert(1, "-nostdin")

    proc = await asyncio.create_subprocess_exec(
        *cmd_args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except (asyncio.TimeoutError, TimeoutError) as exc:
        logger.error("ffmpeg conversion timed out after %.1f seconds: %s", timeout, cmd_args[:4])
        await _terminate_subprocess(proc)
        raise TimeoutError(f"ffmpeg conversion timed out after {timeout} seconds") from exc
    except asyncio.CancelledError:
        await _terminate_subprocess(proc)
        raise
    except BaseException:
        try:
            proc.kill()
        except (ProcessLookupError, OSError):
            pass
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except Exception:
            pass
        raise

    if proc.returncode != 0:
        err_msg = stderr.decode("utf-8", errors="replace")
        logger.error("ffmpeg failed (code %d): %s", proc.returncode, err_msg)
        raise AudioTranscodeFailed(f"ffmpeg conversion failed (code {proc.returncode}): {err_msg[:200]}")


def _require_ffmpeg_bin(ffmpeg_path: str | None = None) -> str:
    """Discovers the ffmpeg binary or raises FFmpegUnavailable with an informative message."""
    ffmpeg_bin = find_ffmpeg(ffmpeg_path)
    if not ffmpeg_bin:
        raise FFmpegUnavailable(
            f"ffmpeg executable not found: '{ffmpeg_path or 'ffmpeg'}'. "
            "Install ffmpeg and ensure it is on PATH, or provide ffmpeg_path."
        )
    return ffmpeg_bin


def _unlink_if_exists(path: Path) -> None:
    """Unlinks path if it exists."""
    if path.exists():
        path.unlink(missing_ok=True)


def _create_temp_path(suffix: str, data: bytes | None = None) -> Path:
    """Creates a named temporary file, optionally writing initial bytes."""
    with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp_file:
        path = Path(tmp_file.name)
    if data is not None:
        path.write_bytes(data)
    return path


async def _cleanup_temp_paths(*paths: Path | None) -> None:
    """Unlinks temporary paths with retry logic to handle file locking on Windows/Linux."""
    for p in paths:
        if p is not None:
            for _ in range(10):
                try:
                    await asyncio.to_thread(_unlink_if_exists, p)
                    break
                except OSError:
                    await asyncio.sleep(0.02)


async def _run_ffmpeg_transcode(
    input_bytes: bytes,
    in_suffix: str,
    out_suffix: str,
    build_args: Callable[[str, str], list[str]],
    expected_header: bytes,
    header_error: str,
    ffmpeg_path: str | None = None,
    timeout: float = 30.0,
) -> bytes:
    """Executes ffmpeg transcode across temporary files with validation and auto-cleanup."""
    ffmpeg_bin = _require_ffmpeg_bin(ffmpeg_path)
    in_path: Path | None = None
    out_path: Path | None = None
    try:
        in_path = await asyncio.to_thread(_create_temp_path, in_suffix, input_bytes)
        out_path = await asyncio.to_thread(_create_temp_path, out_suffix)

        cmd = [ffmpeg_bin, "-y", *build_args(str(in_path), str(out_path))]
        await run_ffmpeg_command(*cmd, timeout=timeout)
        result_bytes = await asyncio.to_thread(out_path.read_bytes)
        if not result_bytes or not result_bytes.startswith(expected_header):
            raise ValueError(header_error)
        return result_bytes
    except (RuntimeError, TimeoutError, ValueError) as exc:
        # AudioTranscodeFailed keeps ValueError as a base, so callers that catch
        # ValueError for conversion problems keep working; the semantic type and
        # its .code are additive. FFmpegUnavailable is raised before this block
        # and therefore still reaches callers as a dependency error.
        raise AudioTranscodeFailed(f"Audio conversion failed: {exc}") from exc
    finally:
        await _cleanup_temp_paths(in_path, out_path)


async def convert_wav_to_ogg(
    wav_bytes: bytes,
    bitrate: str = "64k",
    ffmpeg_path: str | None = None,
    timeout: float = 30.0,
) -> bytes:
    """
    Converts WAV audio bytes to OGG/Opus bytes.
    Raises ValueError if input bytes are invalid, corrupt, or empty.
    """
    if not wav_bytes:
        raise ValueError("WAV bytes cannot be empty")
    if len(wav_bytes) < 12:
        raise ValueError("Audio payload is empty or too short")

    # Fast passthrough if already Ogg Opus
    if wav_bytes.startswith(b"OggS"):
        return wav_bytes

    if _is_known_non_audio(wav_bytes):
        raise ValueError("Corrupted or unsupported audio format")

    return await _run_ffmpeg_transcode(
        input_bytes=wav_bytes,
        in_suffix=".wav",
        out_suffix=".ogg",
        build_args=lambda inp, outp: [
            "-i", inp,
            "-c:a", "libopus",
            "-b:a", str(bitrate),
            "-f", "ogg",
            outp,
        ],
        expected_header=b"OggS",
        header_error="ffmpeg output is not valid OGG audio",
        ffmpeg_path=ffmpeg_path,
        timeout=timeout,
    )



__all__ = [
    "find_ffmpeg",
    "reset_ffmpeg_cache",
    "is_ffmpeg_available",
    "run_ffmpeg_command",
    "convert_wav_to_ogg",
]
