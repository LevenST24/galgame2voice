"""CDP client, readiness, and navigation helper utilities for Windows UI smoke tests."""

from __future__ import annotations

import base64
import json
import os
import socket
import subprocess
import time
from typing import Any
import urllib.parse
import urllib.request


class SimpleCdpClient:
    """Pure standard-library WebSocket client implementing RFC 6455 for CDP."""

    def __init__(self, ws_url: str, timeout: float = 15.0) -> None:
        self.timeout = max(0.05, float(timeout))
        u = urllib.parse.urlparse(ws_url)
        host = u.hostname or "127.0.0.1"
        port = u.port or 80
        self.sock = socket.create_connection((host, port), timeout=self.timeout)
        self.sock.settimeout(self.timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET {u.path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"Origin: http://127.0.0.1\r\n\r\n"
        )
        self.sock.sendall(req.encode("ascii"))
        res = b""
        while b"\r\n\r\n" not in res:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("WebSocket handshake failed (unexpected EOF)")
            res += chunk
        status_line = res.split(b"\r\n")[0]
        if b" 101 " not in status_line:
            raise ConnectionError(f"WebSocket handshake failed: {status_line.decode('latin1', 'replace')}")
        self._seq = 0

    def _read_exact(self, n: int, deadline: float) -> bytes:
        buf = bytearray()
        while len(buf) < n:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("timed out")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("Unexpected EOF while reading WebSocket frame")
            buf.extend(chunk)
        return bytes(buf)

    def _recv_frame(self, deadline: float) -> bytes:
        head = self._read_exact(2, deadline)
        opcode = head[0] & 0x0F
        masked = bool(head[1] & 0x80)
        pay_len = head[1] & 0x7F
        if pay_len == 126:
            pay_len = int.from_bytes(self._read_exact(2, deadline), "big")
        elif pay_len == 127:
            pay_len = int.from_bytes(self._read_exact(8, deadline), "big")
        mask = self._read_exact(4, deadline) if masked else b""
        raw = self._read_exact(pay_len, deadline)
        if masked:
            raw = bytes(b ^ mask[i % 4] for i, b in enumerate(raw))
        if opcode == 0x8:
            raise ConnectionError("WebSocket closed by server")
        return raw

    def send_command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        effective = self.timeout if timeout is None else max(0.05, float(timeout))
        deadline = time.monotonic() + effective
        self._seq += 1
        msg = json.dumps({"id": self._seq, "method": method, "params": params or {}}).encode("utf-8")
        frame = bytearray([0x81])
        length = len(msg)
        if length < 126:
            frame.append(0x80 | length)
        elif length < 65536:
            frame.append(0x80 | 126)
            frame.extend(length.to_bytes(2, "big"))
        else:
            frame.append(0x80 | 127)
            frame.extend(length.to_bytes(8, "big"))
        mask = os.urandom(4)
        frame.extend(mask)
        frame.extend(b ^ mask[i % 4] for i, b in enumerate(msg))
        self.sock.settimeout(effective)
        try:
            self.sock.sendall(frame)
            while True:
                data = json.loads(self._recv_frame(deadline).decode("utf-8"))
                if data.get("id") == self._seq:
                    if "error" in data:
                        raise RuntimeError(f"CDP command {method} failed: {data['error']}")
                    return data.get("result", {})
        except TimeoutError as exc:
            raise TimeoutError(f"Timed out waiting {effective:.1f}s for CDP response to {method}") from exc

    def close(self) -> None:
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def make_cdp_client(ws_url: str, timeout: float = 15.0) -> Any:
    """Connects to CDP endpoint via websockets if present, or SimpleCdpClient."""
    effective = max(0.05, float(timeout))
    try:
        from websockets.sync.client import connect as ws_connect

        class _WsAdapter:
            def __init__(self, ws: Any, default_timeout: float) -> None:
                self.ws = ws
                self.timeout = default_timeout
                self._seq = 0

            def send_command(
                self,
                method: str,
                params: dict[str, Any] | None = None,
                *,
                timeout: float | None = None,
            ) -> dict[str, Any]:
                cmd_timeout = self.timeout if timeout is None else max(0.05, float(timeout))
                deadline = time.monotonic() + cmd_timeout
                self._seq += 1
                self.ws.send(json.dumps({"id": self._seq, "method": method, "params": params or {}}))
                try:
                    while True:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise TimeoutError("timed out")
                        data = json.loads(self.ws.recv(timeout=remaining))
                        if data.get("id") == self._seq:
                            if "error" in data:
                                raise RuntimeError(f"CDP command {method} failed: {data['error']}")
                            return data.get("result", {})
                except TimeoutError as exc:
                    raise TimeoutError(f"Timed out waiting {cmd_timeout:.1f}s for CDP response to {method}") from exc

            def close(self) -> None:
                try:
                    self.ws.close()
                except Exception:
                    pass

        return _WsAdapter(
            ws_connect(
                ws_url,
                origin="http://127.0.0.1",
                open_timeout=min(10.0, effective),
                close_timeout=3,
                max_size=32 * 1024 * 1024,
            ),
            effective,
        )
    except (ImportError, Exception):
        return SimpleCdpClient(ws_url, timeout=effective)


def wait_for_page_target(
    cdp_port: int,
    *,
    timeout: float = 15.0,
    poll_interval: float = 0.05,
    proc: subprocess.Popen[Any] | None = None,
) -> dict[str, Any]:
    """Polls CDP /json/list with a bounded deadline until an active page target appears."""
    start = time.monotonic()
    deadline = start + timeout
    url = f"http://127.0.0.1:{cdp_port}/json/list"
    last_targets: Any = None
    last_error: str | None = None

    while time.monotonic() < deadline:
        if proc is not None and (exit_code := proc.poll()) is not None:
            raise RuntimeError(
                f"Browser exited while waiting {time.monotonic() - start:.2f}s for CDP page target "
                f"at {url} (exit code: {exit_code})"
            )
        remaining = deadline - time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=min(5.0, max(0.05, remaining))) as res:
                targets = json.load(res)
            last_targets, last_error = targets, None
            if isinstance(targets, list):
                target = next(
                    (
                        t
                        for t in targets
                        if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")
                    ),
                    None,
                )
                if target is not None:
                    return target
        except (OSError, ValueError, TimeoutError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    raise TimeoutError(
        f"Timed out waiting {time.monotonic() - start:.2f}s (limit {timeout:.1f}s) for CDP page target "
        f"at {url} (last targets: {last_targets}, last error: {last_error})"
    )


def wait_for_initial_navigation(
    client: Any,
    base_url: str,
    timeout: float = 15.0,
    poll_interval: float = 0.05,
) -> dict[str, Any]:
    """Navigates to base_url and polls read-only document URL and readyState until ready."""
    start = time.monotonic()
    deadline = start + timeout
    target_norm = base_url.rstrip("/")
    last_state: dict[str, Any] = {}

    def _send(method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(
                f"Timed out waiting for initial navigation to {base_url} after "
                f"{time.monotonic() - start:.2f}s (limit {timeout:.1f}s, stage: {method}, last state: {last_state})"
            )
        return client.send_command(method, params, timeout=remaining)

    _send("Page.enable")
    _send("Runtime.enable")
    _send("Page.navigate", {"url": base_url})

    read_expr = "(() => ({ url: String(document.URL || location.href), readyState: String(document.readyState) }))()"

    while time.monotonic() < deadline:
        try:
            resp = _send("Runtime.evaluate", {"expression": read_expr, "returnByValue": True})
            val = resp.get("result", {}).get("value")
            if isinstance(val, dict):
                last_state = val
                if str(val.get("url", "")).rstrip("/") == target_norm and str(val.get("readyState", "")) in (
                    "interactive",
                    "complete",
                ):
                    return val
        except RuntimeError as exc:
            err_msg = str(exc)
            # Tolerate only concrete initial-context messages during navigation
            if not any(
                msg in err_msg for msg in ("Execution context was destroyed", "Cannot find context with specified id")
            ):
                raise
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(poll_interval, remaining))

    raise TimeoutError(
        f"Timed out waiting for initial navigation to {base_url} after {time.monotonic() - start:.2f}s "
        f"(limit {timeout:.1f}s, last state: {last_state})"
    )


def stop_browser_process(proc: subprocess.Popen, timeout: float = 5.0) -> None:
    """Terminates a browser process strictly by its owned PID."""
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=min(3.0, timeout))
    except (OSError, subprocess.TimeoutExpired):
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.TimeoutExpired):
            pass
