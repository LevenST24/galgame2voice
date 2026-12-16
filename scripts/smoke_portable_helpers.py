"""Helper utilities and probes for Windows portable smoke testing."""

from contextlib import contextmanager
import errno
import hashlib
from html.parser import HTMLParser
from pathlib import Path
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import wave
import zipfile


class _PortableUiProbe(HTMLParser):
    """Observe the DOM created by JavaScript, rather than copy in index.html."""

    def __init__(self):
        super().__init__()
        self.root = self.stage = self.home = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set(attrs.get("class", "").split())
        visible = "hidden" not in attrs and "hidden" not in classes
        if attrs.get("id") == "advRoot":
            self.root = visible
        if {"adv-stage", "is-home"} <= classes and visible:
            self.stage = True
        if "adv-title-screen" in classes and visible:
            self.home = True


def check_browser(browser: Path, base_url: str, env: dict[str, str], root: Path, scratch: Path) -> None:
    """Verify the portable UI initializes in an isolated headless browser."""
    # The host may already isolate child processes. This browser
    # only visits our temporary loopback fixture with fake data.
    timeout = 60
    for attempt in (1, 2):
        try:
            # Keep Chrome cache paths short even when the app fixture exercises a
            # Unicode/spaces install path. No existing browser profile is used.
            with tempfile.TemporaryDirectory(
                prefix="g2v-browser-",
                dir=scratch.parent,
                ignore_cleanup_errors=True,
            ) as profile:
                rendered = subprocess.run(
                    [
                        str(browser), "--headless", "--no-sandbox", "--disable-gpu",
                        "--no-first-run", "--disable-sync", "--no-proxy-server",
                        "--disable-background-networking", "--dump-dom",
                        "--virtual-time-budget=5000", f"--user-data-dir={profile}", base_url,
                    ],
                    env=env,
                    capture_output=True,
                    timeout=timeout,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
        except subprocess.TimeoutExpired as failure:
            (scratch / f"browser-attempt-{attempt}-stdout.log").write_bytes(failure.stdout or b"")
            (scratch / f"browser-attempt-{attempt}-stderr.log").write_bytes(failure.stderr or b"")
            print(f"Browser attempt {attempt} timed out after {timeout} seconds; diagnostics saved in {scratch}")
            if attempt == 2:
                raise RuntimeError(
                    f"Browser initialization timed out after 2 attempts ({timeout} seconds each); "
                    f"diagnostics saved in {scratch}"
                ) from failure
            continue
        page = _PortableUiProbe()
        page.feed(rendered.stdout.decode("utf-8", errors="replace"))
        if rendered.returncode or not (page.root and page.stage and page.home):
            (scratch / "browser-rendered.html").write_bytes(rendered.stdout)
            (scratch / "browser-errors.log").write_bytes(rendered.stderr)
            print(f"Browser exit status: {rendered.returncode}; diagnostics saved in {scratch}")
            raise RuntimeError("The real browser did not initialize the portable chat interface")
        print("Portable browser initialization passed with an isolated headless profile.")
        return


@contextmanager
def _preserve_diagnostics_on_error(root: Path, scratch: Path):
    """Copy launcher logs into scratch/diagnostics if a smoke step fails."""
    try:
        yield root
    except Exception:
        install = root / "Galgame2Voice"
        candidates = (
            root / "launch.log",
            install / "logs" / "launcher_error.log",
            root / "updated-launch.log",
            root / "recovered-launch.log",
        )
        existing = [path for path in candidates if path.is_file()]
        if existing:
            diagnostics = scratch / "diagnostics"
            diagnostics.mkdir(parents=True, exist_ok=True)
            for path in existing:
                shutil.copy2(path, diagnostics / path.name)
        raise


def verify_archive_checksum(archive: Path) -> None:
    """Verify that the release ZIP matches its sidecar .zip.sha256 file."""
    with archive.open("rb") as handle:
        digest = hashlib.sha256()
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
        actual_hash = digest.hexdigest()
    expected_hash = archive.with_suffix(".zip.sha256").read_text().split()[0]
    if actual_hash != expected_hash:
        raise RuntimeError("Release checksum does not match")


def extract_archive_safely(archive: Path, destination: Path) -> None:
    """Extract a release ZIP after verifying all entries stay inside destination."""
    resolved_dest = destination.resolve()
    with zipfile.ZipFile(archive) as bundle:
        for entry in bundle.infolist():
            (destination / entry.filename).resolve().relative_to(resolved_dest)
        bundle.extractall(destination)


def build_isolated_env(root: Path) -> dict[str, str]:
    """Build a minimal child environment without Python or FFmpeg on PATH."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {
            "SYSTEMROOT", "WINDIR", "COMSPEC", "PROGRAMDATA",
            "USERPROFILE", "APPDATA", "LOCALAPPDATA",
        }
    }
    env.update({
        "PATH": str(Path(os.environ["SystemRoot"]) / "System32"),
        "TEMP": str(root),
        "TMP": str(root),
        "GALGAME2VOICE_GPT_SOVITS_BASE_URL": "http://127.0.0.1:1",
        "GALGAME2VOICE_AUTH_DISABLED": "1",
    })
    return env


def reserve_high_loopback_port() -> int:
    """Reserve an unused high loopback port that Chromium will not refuse."""
    with socket.socket() as reservation:
        # Windows may assign port 0 from a range containing ports Chromium
        # refuses. Keep the temporary app on an unused high loopback port.
        for _ in range(50):
            try:
                reservation.bind(("127.0.0.1", 20000 + secrets.randbelow(10000)))
                break
            except OSError as exc:
                if exc.errno not in (errno.EADDRINUSE, 10048):
                    raise
        else:
            raise RuntimeError("Could not reserve a high loopback port for portable smoke")
        return reservation.getsockname()[1]


def verify_ffmpeg_conversion(ffmpeg: Path, root: Path, env: dict[str, str]) -> None:
    """Verify bundled FFmpeg can run and transcode WAV to Opus."""
    subprocess.run([str(ffmpeg), "-version"], env=env, check=True, capture_output=True, timeout=10)
    reference = root / "reference.wav"
    with wave.open(str(reference), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(16000)
        audio.writeframes(b"\x00\x00" * 16000)
    subprocess.run(
        [
            str(ffmpeg), "-hide_banner", "-loglevel", "error", "-i", str(reference),
            "-c:a", "libopus", str(root / "converted.ogg"),
        ],
        env=env,
        check=True,
        capture_output=True,
        timeout=15,
    )


def create_fake_engine(engine: Path) -> Path:
    """Create a minimal GPT-SoVITS directory marker fixture and return its weight path."""
    # Only validate directory markers; never run this fake engine.
    (engine / "runtime").mkdir(parents=True)
    (engine / "api_v2.py").write_text("# smoke marker, never executed\n")
    (engine / "runtime" / "python.exe").write_bytes(b"smoke marker, never executed")
    (engine / "GPT_SoVITS" / "configs").mkdir(parents=True)
    (engine / "GPT_SoVITS" / "configs" / "tts_infer.yaml").write_text("custom:\n  device: cuda\n  is_half: true\n")
    (engine / "GPT_SoVITS" / "pretrained_models" / "chinese-hubert-base").mkdir(parents=True)
    (engine / "GPT_weights").mkdir()
    weight = engine / "GPT_weights" / "smoke.ckpt"
    weight.write_bytes(b"smoke marker, never executed")
    return weight


@contextmanager
def running_portable_server(
    executable: Path,
    root: Path,
    env: dict[str, str],
    opener: urllib.request.OpenerDirector,
    base_url: str,
    port: int,
    log_path: Path,
    label: str = "Portable application",
):
    """Launch the portable server, wait for /api/health, and clean up on exit."""
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [str(executable), "--no-engine", "--no-browser", "--port", str(port)],
            cwd=root,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    raise RuntimeError(f"{label} exited early")
                try:
                    with opener.open(base_url + "/api/health", timeout=2) as response:
                        if response.status == 200:
                            break
                except (OSError, urllib.error.URLError):
                    time.sleep(0.25)
            else:
                raise RuntimeError(f"{label} did not become ready")
            yield process
        except Exception:
            log.flush()
            print(log_path.read_text(encoding="utf-8", errors="replace"))
            raise
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=15)


def verify_launcher_prechecks(
    executable: Path,
    install: Path,
    ffmpeg: Path,
    root: Path,
    env: dict[str, str],
) -> None:
    """Run --check-only, launcher wrapper, --portable-check, and missing-FFmpeg diagnostic."""
    dependency_check = subprocess.run(
        [str(executable), "--check-only"], cwd=root, env=env,
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if dependency_check.returncode:
        raise RuntimeError(f"Portable dependency check failed: {dependency_check.stdout!r} {dependency_check.stderr!r}")
    wrapper_check = subprocess.run(
        [env.get("COMSPEC", "cmd.exe"), "/d", "/v:off", "/c", "call", str(install / "启动.bat"), "--check-only"],
        cwd=root, env=env, capture_output=True, input=b"\n", timeout=30,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if wrapper_check.returncode:
        raise RuntimeError(f"Portable launcher wrapper failed: {wrapper_check.stdout!r} {wrapper_check.stderr!r}")
    native_check = subprocess.run(
        [str(executable), "--portable-check"], cwd=root, env=env,
        capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if native_check.returncode:
        raise RuntimeError(f"Portable native self-check failed: {native_check.stdout!r} {native_check.stderr!r}")
    disabled_ffmpeg = ffmpeg.with_suffix(".disabled")
    ffmpeg.rename(disabled_ffmpeg)
    try:
        incomplete = subprocess.run(
            [str(executable), "--check-only"], cwd=root, env=env, capture_output=True,
            timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        error_log = install / "logs" / "launcher_error.log"
        if incomplete.returncode == 0 or not error_log.is_file():
            raise RuntimeError("An incomplete portable package did not leave a startup diagnostic")
        if "ffmpeg.exe" not in error_log.read_text(encoding="utf-8"):
            raise RuntimeError("Startup diagnostic did not identify the missing FFmpeg executable")
    finally:
        disabled_ffmpeg.rename(ffmpeg)
