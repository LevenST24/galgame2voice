"""Exercise the actual release ZIP with no Python/FFmpeg in the child's PATH."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

try:
    from scripts.smoke_portable_helpers import (
        _PortableUiProbe,
        _preserve_diagnostics_on_error,
        build_isolated_env,
        check_browser,
        create_fake_engine,
        extract_archive_safely,
        reserve_high_loopback_port,
        running_portable_server,
        verify_archive_checksum,
        verify_ffmpeg_conversion,
        verify_launcher_prechecks,
    )
except ImportError:
    from smoke_portable_helpers import (
        _PortableUiProbe,
        _preserve_diagnostics_on_error,
        build_isolated_env,
        check_browser,
        create_fake_engine,
        extract_archive_safely,
        reserve_high_loopback_port,
        running_portable_server,
        verify_archive_checksum,
        verify_ffmpeg_conversion,
        verify_launcher_prechecks,
    )

__all__ = [
    "_PortableUiProbe",
    "_preserve_diagnostics_on_error",
    "build_isolated_env",
    "check_browser",
    "create_fake_engine",
    "extract_archive_safely",
    "reserve_high_loopback_port",
    "running_portable_server",
    "smoke_test",
    "verify_archive_checksum",
    "verify_ffmpeg_conversion",
    "verify_launcher_prechecks",
]


def smoke_test(
    archive: Path,
    scratch: Path,
    *,
    skip_browser: bool = False,
    startup_only: bool = False,
) -> None:
    scratch.mkdir(parents=True, exist_ok=True)
    verify_archive_checksum(archive)
    with (
        tempfile.TemporaryDirectory(prefix="portable 中文 ! ", dir=scratch) as temporary,
        _preserve_diagnostics_on_error(Path(temporary).resolve(), scratch) as root,
    ):
        extract_archive_safely(archive, root)
        install = root / "Galgame2Voice"
        executable = install / "Galgame2Voice.exe"
        ffmpeg = install / "tools" / "ffmpeg.exe"
        env = build_isolated_env(root)
        verify_launcher_prechecks(executable, install, ffmpeg, root, env)
        verify_ffmpeg_conversion(ffmpeg, root, env)
        port = reserve_high_loopback_port()
        base_url = f"http://127.0.0.1:{port}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with running_portable_server(
            executable, root, env, opener, base_url, port, root / "launch.log"
        ) as process:
            instance_file = install / "data" / "desktop_instance.json"
            before_duplicate = instance_file.read_bytes()
            duplicate = subprocess.run(
                [str(executable), "--no-engine", "--no-browser", "--port", "1"],
                cwd=root, env=env, capture_output=True, timeout=15,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if duplicate.returncode or process.poll() is not None:
                raise RuntimeError("A duplicate launch failed or stopped the original server")
            if instance_file.read_bytes() != before_duplicate:
                raise RuntimeError("A duplicate launch replaced the original server's address")
            if str(port).encode() not in duplicate.stdout:
                raise RuntimeError("A duplicate launch did not report the original server's port")
            recovery_while_running = subprocess.run(
                [str(executable), "--restore-database"], cwd=root, env=env,
                capture_output=True, input=b"\n", timeout=15, creationflags=subprocess.CREATE_NO_WINDOW,
            )
            if recovery_while_running.returncode == 0 or "程序仍在运行" not in recovery_while_running.stdout.decode("utf-8"):
                raise RuntimeError("Database recovery did not reject a running desktop instance")
            with opener.open(base_url + "/", timeout=5) as response:
                html = response.read().decode("utf-8")
            asset = re.search(r'src="(/static/assets/[^\"]+\.js)"', html)
            if not asset:
                raise RuntimeError("Portable frontend HTML does not reference a built script")
            with opener.open(base_url + asset[1], timeout=5) as response:
                if "javascript" not in response.headers.get("Content-Type", "") or len(response.read()) < 100:
                    raise RuntimeError("Portable frontend script is missing or has the wrong MIME type")
            if startup_only:
                print(
                    "Portable startup check passed: restricted PATH, Unicode/spaces/!, "
                    "Tcl, startup diagnostics, application FFmpeg conversion, "
                    "first-install database, duplicate launch protection, "
                    "live-instance recovery guard, and HTML/JS static assets."
                )
                return
            browser_candidates = [
                Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
                Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Microsoft/Edge/Application/msedge.exe",
            ]
            browser = next((candidate for candidate in browser_candidates if candidate.is_file()), None)
            if browser and not skip_browser:
                check_browser(browser, base_url, env, root, scratch)
            else:
                print("Separate browser smoke skipped; HTML and JavaScript HTTP checks still run.")
            with opener.open(base_url + "/api/system/engine-status", timeout=10) as response:
                initial_engine = json.load(response)
                if initial_engine["ready"] or initial_engine["state"] != "unavailable":
                    raise RuntimeError("A missing engine was incorrectly reported ready")
            with opener.open(base_url + "/api/voice/profiles", timeout=5) as response:
                if json.load(response)["profiles"] != []:
                    raise RuntimeError("Portable release unexpectedly includes a user's voice profiles")
            if 'id="gSovitsDirectory"' not in html:
                raise RuntimeError("Portable frontend does not include the engine directory settings")
            with opener.open(base_url + "/api/system/sovits-directory", timeout=5) as response:
                if json.load(response)["directory"] != "":
                    raise RuntimeError("Portable release unexpectedly includes a remembered engine directory")
            engine = root / "selected engine 中文 !"
            weight = create_fake_engine(engine)
            directory_request = urllib.request.Request(
                base_url + "/api/system/sovits-directory", method="PUT",
                data=json.dumps({"directory": str(engine)}).encode(),
                headers={"Content-Type": "application/json", "Origin": base_url},
            )
            with opener.open(directory_request, timeout=5) as response:
                if json.load(response)["directory"] != str(engine):
                    raise RuntimeError("Portable engine directory was not persisted")
            with opener.open(base_url + "/api/voice/scan-models", timeout=10) as response:
                if str(weight) not in {item["path"] for item in json.load(response)["gpt_weights"]}:
                    raise RuntimeError("Portable model discovery did not use the selected engine")
            stored = (install / "data" / "sovits_dir.txt").read_text(encoding="utf-8")
            if not stored.startswith(".."):
                raise RuntimeError("Sibling engine directory was not stored portably")
            # A saved directory can become incomplete; reject it before spawning.
            runtime_marker = engine / "runtime" / "python.exe"
            runtime_marker.unlink()
            restart_request = urllib.request.Request(
                base_url + "/api/system/restart_sovits", method="POST", data=b"{}",
                headers={"Content-Type": "application/json", "Origin": base_url},
            )
            try:
                opener.open(restart_request, timeout=10)
                raise RuntimeError("An incomplete engine unexpectedly started")
            except urllib.error.HTTPError as failure:
                if failure.code != 400 or "完整集成包" not in json.load(failure)["detail"]:
                    raise RuntimeError("Incomplete engine guidance was missing") from failure
            finally:
                runtime_marker.write_bytes(b"smoke marker, never executed")
            with opener.open(base_url + "/api/system/version", timeout=5) as response:
                if json.load(response)["current_branch"] != "portable":
                    raise RuntimeError("Portable version detection used a source Git checkout")
            update_request = urllib.request.Request(
                base_url + "/api/system/update/apply", method="POST", data=b"{}",
                headers={"Content-Type": "application/json", "Origin": base_url},
            )
            try:
                opener.open(update_request, timeout=5)
                raise RuntimeError("The removed in-app update endpoint still answers")
            except urllib.error.HTTPError as failure:
                if failure.code not in (404, 405):
                    raise RuntimeError(f"Removed update endpoint answered {failure.code}") from failure
            request = urllib.request.Request(
                base_url + "/api/providers/deepseek", method="PUT",
                data=json.dumps({"api_key": "portable-test-credential"}).encode(),
                headers={"Content-Type": "application/json", "Origin": base_url},
            )
            with opener.open(request, timeout=5) as response:
                response.read()
            with closing(sqlite3.connect(install / "data" / "galgame2voice.db")) as connection:
                if connection.execute("PRAGMA user_version").fetchone()[0] != 7:
                    raise RuntimeError("Portable schema version must support existing version 7 installs")
                value = connection.execute("SELECT api_key FROM providers WHERE id = 'deepseek'").fetchone()[0]
                if not value.startswith(("dpapi:", "enc:")):
                    raise RuntimeError("Portable credentials were not encrypted")
            if (install / "_internal" / "data").exists():
                raise RuntimeError("User data was written inside the bundled runtime")
            with opener.open(base_url + "/api/providers/deepseek", timeout=5) as response:
                if json.load(response)["provider"]["api_key"] != "por****tial":
                    raise RuntimeError("Portable credentials could not be decrypted for display")
            import_request = urllib.request.Request(
                base_url + "/api/chat/import", method="POST",
                data=json.dumps({"sessions": [{"id": "s_import_portable_smoke", "title": "Imported chat",
                    "settings": {"voiceProfileId": 999}, "messages": [
                        {"role": "user", "content": "Retained history after import", "ts": 1709341323456}]}]}).encode(),
                headers={"Content-Type": "application/json", "Origin": base_url},
            )
            with opener.open(import_request, timeout=10) as response:
                if json.load(response)["count"] != 1:
                    raise RuntimeError("Portable chat import failed")
            with opener.open(base_url + "/api/chat/history?session_id=s_import_portable_smoke", timeout=5) as response:
                if json.load(response)["messages"][0]["content_chinese"] != "Retained history after import":
                    raise RuntimeError("Portable chat import did not restore model context")
            with opener.open(base_url + "/api/chat/export", timeout=10) as response:
                backup = json.load(response)
                restored = next(s for s in backup["sessions"] if s["id"] == "s_import_portable_smoke")
                if restored["messages"][0]["ts"] != 1709341323456:
                    raise RuntimeError("Portable chat backup did not preserve the imported timestamp")
                if "portable-test-credential" in json.dumps(backup):
                    raise RuntimeError("Portable chat backup included a provider credential")
        # Exercise the documented update: new extraction plus user folders and .env.
        # Both release and engine move together, so their relative hint stays valid.
        (install / ".env").write_text("# personal settings smoke marker\n", encoding="utf-8")
        for name in ("audio", "characters", "backgrounds"):
            (install / name / "user-note.txt").write_text("retained user file", encoding="utf-8")
        updated_root = root / "updated release 中文 !"
        updated_root.mkdir()
        extract_archive_safely(archive, updated_root)
        updated = updated_root / "Galgame2Voice"
        for name in ("data", "audio", "characters", "backgrounds"):
            shutil.copytree(install / name, updated / name, dirs_exist_ok=True)
        shutil.copy2(install / ".env", updated / ".env")
        moved_engine = updated_root / engine.name
        shutil.copytree(engine, moved_engine)
        with running_portable_server(
            updated / "Galgame2Voice.exe", root, env, opener, base_url, port,
            root / "updated-launch.log", label="Updated portable application",
        ):
            with opener.open(base_url + "/api/providers/deepseek", timeout=5) as response:
                if json.load(response)["provider"]["api_key"] != "por****tial":
                    raise RuntimeError("Updated release could not read the preserved encrypted credential")
            with opener.open(base_url + "/api/system/sovits-directory", timeout=5) as response:
                if json.load(response)["directory"] != str(moved_engine):
                    raise RuntimeError("Updated release lost the sibling engine directory")
            with opener.open(base_url + "/api/voice/scan-models", timeout=10) as response:
                moved_weight = moved_engine / "GPT_weights" / "smoke.ckpt"
                if str(moved_weight) not in {item["path"] for item in json.load(response)["gpt_weights"]}:
                    raise RuntimeError("Updated release could not find the relocated model")
            for name in ("audio", "characters", "backgrounds"):
                if (updated / name / "user-note.txt").read_text(encoding="utf-8") != "retained user file":
                    raise RuntimeError(f"Updated release lost the user's {name} files")
            if (updated / ".env").read_bytes() != (install / ".env").read_bytes():
                raise RuntimeError("Updated release replaced the personal .env")
        # All data here belongs to the smoke fixture. A corrupt database must
        # fail visibly, without being silently erased or reported as normal exit.
        broken_database = updated / "data" / "galgame2voice.db"
        broken_database.resolve().relative_to(root)
        for suffix in ("-wal", "-shm"):
            broken_database.with_name(broken_database.name + suffix).unlink(missing_ok=True)
        broken_database.write_bytes(b"smoke fixture: intentionally invalid SQLite database")
        failed_start = subprocess.run(
            [str(updated / "Galgame2Voice.exe"), "--no-engine", "--no-browser", "--port", str(port)],
            cwd=root, env=env, capture_output=True, timeout=30, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if failed_start.returncode == 0:
            raise RuntimeError("An application startup failure was incorrectly reported successful")
        recovery = subprocess.run(
            [str(updated / "Galgame2Voice.exe"), "--restore-database"], cwd=root, env=env,
            capture_output=True, input="1\n恢复\n".encode("utf-8"), timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if recovery.returncode or "恢复完成" not in recovery.stdout.decode("utf-8", errors="replace"):
            raise RuntimeError(f"Portable database recovery failed: {recovery.stdout!r} {recovery.stderr!r}")
        preserved = list((updated / "data" / "backups").glob("before_restore_*/galgame2voice.db"))
        if len(preserved) != 1 or preserved[0].read_bytes() != b"smoke fixture: intentionally invalid SQLite database":
            raise RuntimeError("Portable recovery did not preserve the damaged original")
        with closing(sqlite3.connect(broken_database)) as connection:
            if connection.execute("PRAGMA quick_check").fetchone() != ("ok",):
                raise RuntimeError("Portable recovery produced an invalid database")
            if connection.execute("SELECT content_chinese FROM messages WHERE session_id='s_import_portable_smoke'").fetchone() != ("Retained history after import",):
                raise RuntimeError("Portable recovery lost the imported chat history")
        with running_portable_server(
            updated / "Galgame2Voice.exe", root, env, opener, base_url, port,
            root / "recovered-launch.log", label="Recovered portable application",
        ):
            with opener.open(base_url + "/api/providers/deepseek", timeout=5) as response:
                if json.load(response)["provider"]["api_key"] != "por****tial":
                    raise RuntimeError("Restored application could not read its preserved credential")
        print("Portable smoke test passed: restricted PATH, Unicode/spaces/!, Tcl, HTML/JS, first-install database, encrypted credentials, application FFmpeg conversion, engine directory/model discovery, startup diagnostics, duplicate launch protection, update data preservation and relocation, missing-engine recovery guidance, nonzero startup failure, atomic chat import, offline database recovery with original preservation and live-instance protection.")


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--scratch", type=Path, default=Path(".local/portable-smoke"))
    parser.add_argument("--skip-browser", action="store_true", help="Use when browser interaction is verified separately")
    parser.add_argument("--startup-only", action="store_true", help="Run bounded startup and launcher health checks only")
    arguments = parser.parse_args()
    smoke_test(
        arguments.archive.resolve(),
        arguments.scratch.resolve(),
        skip_browser=arguments.skip_browser,
        startup_only=arguments.startup_only,
    )
