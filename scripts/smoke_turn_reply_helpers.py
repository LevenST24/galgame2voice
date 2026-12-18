"""Pure assertion, payload, HTTP, process, and fixture helpers for smoke_windows_turn_reply."""

from __future__ import annotations

import builtins
import codecs
import errno
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.request
import wave
import zipfile


def reserve_port() -> int:
    for _ in range(50):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                port = 20000 + secrets.randbelow(10000)
                s.bind(("127.0.0.1", port))
                return port
        except OSError as exc:
            if exc.errno not in (errno.EADDRINUSE, 10048):
                raise
    raise RuntimeError("Could not reserve an unused high loopback port.")


def verify_port_released(port: int, deadline: float) -> dict[str, Any]:
    history: list[dict[str, Any]] = []
    t_start = time.monotonic()
    while True:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                s.bind(("127.0.0.1", port))
            # Successfully bound and closed
            duration = time.monotonic() - t_start
            return {
                "success": True,
                "attempts": len(history) + 1,
                "duration_seconds": round(duration, 4),
                "history": history,
            }
        except OSError as exc:
            err_num = getattr(exc, "errno", None) or getattr(exc, "winerror", None)
            history.append({
                "elapsed": round(time.monotonic() - t_start, 4),
                "error": str(exc),
                "errno": err_num,
            })
            if err_num not in (errno.EADDRINUSE, 10048):
                raise
            rem = deadline - time.monotonic()
            if rem <= 0.05:
                raise TimeoutError(
                    f"Port {port} not released within cleanup budget (history: {history})"
                ) from exc
            time.sleep(min(0.2, rem))


def verify_sha256(archive: Path, expected: str) -> str:
    digest = hashlib.sha256()
    with archive.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    actual, exp = digest.hexdigest().lower(), expected.strip().lower()
    if actual != exp:
        raise ValueError(f"Archive SHA256 mismatch: expected {exp}, got {actual}")
    return actual


def safe_extract_zip(archive: Path, target_dir: Path) -> Path:
    target_dir.mkdir(parents=True, exist_ok=True)
    resolved_target = target_dir.resolve()
    with zipfile.ZipFile(archive, "r") as z:
        for member in z.infolist():
            name = member.filename
            if name.startswith("/") or name.startswith("\\") or ".." in name.replace("\\", "/").split("/"):
                raise ValueError(f"Illegal zip member name: {name}")
            dest = (resolved_target / name).resolve()
            if not dest.is_relative_to(resolved_target):
                raise ValueError(f"Zip member {name!r} escapes extraction target: {dest}")
        z.extractall(resolved_target)
    install_dir = resolved_target / "Galgame2Voice"
    if not (install_dir / "Galgame2Voice.exe").is_file():
        raise FileNotFoundError(f"Missing Galgame2Voice.exe in extracted archive: {install_dir}")
    return install_dir


def create_synthetic_fixtures(app_root: Path) -> None:
    synth = app_root / "synthetic"
    synth.mkdir(parents=True, exist_ok=True)
    (synth / "gpt.ckpt").write_bytes(b"SYNTHETIC_GPT_PLACEHOLDER")
    (synth / "sovits.pth").write_bytes(b"SYNTHETIC_SOVITS_PLACEHOLDER")
    with wave.open(str(synth / "ref.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * (16000 * 4))


def stop_process(proc: subprocess.Popen | None, deadline: float) -> int | None:
    if proc is None:
        return None
    if proc.poll() is not None:
        return proc.returncode

    rem = deadline - time.monotonic()
    if rem <= 0:
        try:
            proc.kill()
        except OSError:
            pass
        return proc.poll()

    try:
        proc.terminate()
        term_wait = min(5.0, rem * 0.7)
        return proc.wait(timeout=term_wait)
    except (subprocess.TimeoutExpired, OSError):
        try:
            proc.kill()
        except OSError:
            pass
        rem_kill = deadline - time.monotonic()
        if rem_kill <= 0:
            return proc.poll()
        try:
            return proc.wait(timeout=min(3.0, rem_kill))
        except (subprocess.TimeoutExpired, OSError):
            return proc.poll()


class CaseInsensitiveDict(dict):
    """Case-insensitive dictionary for HTTP response headers."""

    def __init__(self, data: Any = None, **kwargs: Any) -> None:
        super().__init__()
        if data:
            items = data.items() if hasattr(data, "items") else data
            for k, v in items:
                self[k] = v
        for k, v in kwargs.items():
            self[k] = v

    def __setitem__(self, key: Any, value: Any) -> None:
        super().__setitem__(key.lower() if isinstance(key, str) else key, value)

    def __getitem__(self, key: Any) -> Any:
        return super().__getitem__(key.lower() if isinstance(key, str) else key)

    def __contains__(self, key: Any) -> bool:
        return super().__contains__(key.lower() if isinstance(key, str) else key)

    def get(self, key: Any, default: Any = None) -> Any:
        return super().get(key.lower() if isinstance(key, str) else key, default)


def request_http(
    opener: urllib.request.OpenerDirector,
    method: str,
    url: str,
    data: dict | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 10.0,
) -> tuple[int, dict[str, str], bytes]:
    body = json.dumps(data).encode("utf-8") if data is not None else None
    req_headers = {"Accept-Encoding": "identity", **(headers or {})}
    if body is not None and "Content-Type" not in req_headers:
        req_headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=req_headers, method=method)

    deadline = time.monotonic() + timeout
    with opener.open(req, timeout=timeout) as resp:
        fp = getattr(resp, "fp", None)
        raw = getattr(fp, "raw", None)
        sock_obj = getattr(raw, "_sock", None)

        chunks: list[bytes] = []
        while time.monotonic() < deadline:
            if getattr(resp, "isclosed", lambda: False)() or getattr(resp, "length", None) == 0:
                break
            if sock_obj is not None and getattr(sock_obj, "fileno", lambda: 0)() == -1:
                break

            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"HTTP read to {url} exceeded wall-clock budget of {timeout}s")
            if sock_obj is not None:
                sock_obj.settimeout(max(0.1, rem))
            try:
                chunk = resp.read1(8192) if hasattr(resp, "read1") else resp.read(8192)
            except (socket.timeout, TimeoutError):
                raise TimeoutError(f"HTTP read to {url} exceeded wall-clock budget of {timeout}s") from None
            if not chunk:
                break
            chunks.append(chunk)

            if getattr(resp, "isclosed", lambda: False)() or getattr(resp, "length", None) == 0:
                break
            if sock_obj is not None and getattr(sock_obj, "fileno", lambda: 0)() == -1:
                break
        else:
            raise TimeoutError(f"HTTP read to {url} exceeded wall-clock budget of {timeout}s")

        return resp.status, CaseInsensitiveDict(resp.headers), b"".join(chunks)


def wait_for_health(
    opener: urllib.request.OpenerDirector, url: str, proc: subprocess.Popen, timeout: float = 15.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"Process {proc.pid} exited prematurely with code {proc.returncode}")
        try:
            status, _, _ = request_http(opener, "GET", url, timeout=1.5)
            if status == 200:
                return
        except (OSError, urllib.error.URLError):
            pass
        time.sleep(0.2)
    raise TimeoutError(f"Health check at {url} timed out after {timeout}s")


def read_sse_bounded(
    host: str,
    port: int,
    path: str,
    payload: dict,
    app_base: str,
    sse_timeout: float = 45.0,
) -> tuple[int, int, str, str, bool, list[dict], float, float]:
    body = json.dumps(payload).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Origin": app_base,
        "Accept": "text/event-stream",
        "Accept-Encoding": "identity",
        "Content-Length": str(len(body)),
    }
    deadline = time.monotonic() + sse_timeout
    conn = http.client.HTTPConnection(host, port, timeout=min(10.0, sse_timeout))
    conn.connect()
    sock = conn.sock
    assert sock is not None, "Failed to establish transport socket"

    resp: http.client.HTTPResponse | None = None
    try:
        conn.request("POST", path, body=body, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            raise RuntimeError(f"SSE stream initiation failed with HTTP {resp.status}")

        user_msg_id: int | None = None
        line_idx: int | None = None
        ja_text: str | None = None
        emotion: str = "gentle"
        done_seen = False
        events: list[dict] = []
        cur_event: str | None = None
        first_line_time: float | None = None
        close_time: float | None = None

        decoder = codecs.getincrementaldecoder("utf-8")(errors="strict")
        buffer = ""

        while time.monotonic() < deadline:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(f"SSE stream reading timed out after {sse_timeout}s")
            sock.settimeout(max(0.1, rem))
            try:
                chunk = resp.read1(4096)
            except (socket.timeout, TimeoutError):
                raise TimeoutError(f"SSE stream reading timed out after {sse_timeout}s") from None
            if not chunk:
                break

            buffer += decoder.decode(chunk)
            while "\n" in buffer:
                line, buffer = buffer.split("\n", 1)
                line = line.rstrip("\r")
                if not line:
                    cur_event = None
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    cur_event = line[6:].strip()
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    try:
                        pdata = json.loads(data_str)
                    except json.JSONDecodeError:
                        pdata = {"raw": data_str}
                    t_now = time.time()
                    events.append({"event": cur_event, "data": pdata, "t": t_now})
                    if cur_event == "turn_started":
                        user_msg_id = int(pdata.get("user_message_id", 0))
                    elif cur_event == "line":
                        if line_idx is None:
                            line_idx = int(pdata.get("line_index", pdata.get("index", 0)))
                            ja_text = pdata.get("ja")
                            emotion = pdata.get("emotion") or emotion
                            first_line_time = t_now
                    elif cur_event == "done":
                        done_seen = True

            if user_msg_id and user_msg_id > 0 and line_idx is not None and ja_text:
                if done_seen:
                    raise RuntimeError(f"done event was received before or with first line: {events}")
                close_time = time.time()
                return user_msg_id, line_idx, ja_text, emotion, done_seen, events, first_line_time, close_time

        if not user_msg_id or line_idx is None or not ja_text:
            raise RuntimeError(f"Did not receive turn_started and first line in SSE stream (events: {events})")
        close_time = time.time()
        return user_msg_id, line_idx, ja_text, emotion, done_seen, events, first_line_time or close_time, close_time
    finally:
        close_errs: list[Exception] = []
        if resp is not None:
            try:
                resp.close()
            except Exception as e:
                close_errs.append(e)
        try:
            sock.close()
        except Exception as e:
            close_errs.append(e)
        try:
            conn.close()
        except Exception as e:
            close_errs.append(e)

        if close_errs:
            active_exc = sys.exception()
            eg_type = getattr(builtins, "ExceptionGroup", None)
            if active_exc is not None:
                if eg_type is not None:
                    raise eg_type("SSE stream failure and cleanup errors", [active_exc, *close_errs]) from active_exc
                err_summary = "; ".join(str(e) for e in close_errs)
                raise RuntimeError(f"SSE stream failure with cleanup errors: {err_summary}") from active_exc
            if len(close_errs) == 1:
                raise close_errs[0]
            if eg_type is not None:
                raise eg_type("SSE cleanup errors", close_errs)
            err_summary = "; ".join(str(e) for e in close_errs)
            raise RuntimeError(f"Multiple SSE cleanup errors: {err_summary}")


def verify_sqlite_turn_cardinality(
    db_path: Path,
    session_id: str,
    u_id: int,
    assistant_id: int,
    l_idx: int,
    repair_audio_url: str,
) -> dict[str, Any]:
    assert db_path.is_file(), f"Database file missing: {db_path}"
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        cur = conn.cursor()
        cur.execute("PRAGMA user_version;")
        ver = cur.fetchone()[0]
        assert ver == 7, f"Expected user_version 7, got {ver}"

        cur.execute("PRAGMA table_info(messages);")
        cols = {r[1] for r in cur.fetchall()}
        assert "reply_to_message_id" in cols and "lines_json" in cols

        # Strict global check: total message rows across entire DB must remain exactly 2
        cur.execute("SELECT count(*) FROM messages;")
        total_in_db = cur.fetchone()[0]
        assert total_in_db == 2, f"Expected exactly 2 total messages in database, got {total_in_db}"

        cur.execute(
            "SELECT id, role, lines_json, reply_to_message_id FROM messages WHERE session_id = ? ORDER BY id ASC;",
            (session_id,),
        )
        rows = cur.fetchall()
        assert len(rows) == 2, f"Expected exactly 2 messages in session {session_id}, got {len(rows)}"
        u_row, a_row = rows[0], rows[1]
        assert u_row[0] == u_id and u_row[1] == "user"
        assert a_row[0] == assistant_id and a_row[1] == "assistant" and a_row[3] == u_id
        a_lines = json.loads(a_row[2]) if a_row[2] else []
        a_line = next((it for it in a_lines if it.get("index") == l_idx), None)
        assert a_line is not None and a_line["audio"]["chunks"][0]["audio_url"] == repair_audio_url
        return {
            "user_version": ver,
            "columns": sorted(list(cols)),
            "total_messages": total_in_db,
            "rows_count": len(rows),
            "assistant_reply_to": a_row[3],
            "verified_audio_url": repair_audio_url,
        }
    finally:
        conn.close()
