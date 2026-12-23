"""The release build runs this file without pytest: the portable smoke test reads the server's replies right."""

import http.client
from pathlib import Path
import socket
import sys
import threading
import unittest
from unittest import mock
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.smoke_windows_turn_reply import read_sse_bounded, request_http  # noqa: E402

SSE = """HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r
event: turn_started\r\ndata: {"user_message_id": 42}\r\n\r
event: line\r\ndata: {"line_index": 0, "ja": "遅れてすみません", "emotion": "gentle"}\r\n\r\n"""


class SmokeTransport(unittest.TestCase):
    def _served(self, reply: bytes, ask):
        """What ``ask`` makes of a server that gives this one reply."""
        client, server = socket.socketpair()
        client.settimeout(5.0)

        def serve() -> None:
            server.recv(4096)
            server.sendall(reply)
            server.shutdown(socket.SHUT_WR)

        thread = threading.Thread(target=serve)
        thread.start()
        with mock.patch.object(http.client.HTTPConnection, "connect", lambda conn: setattr(conn, "sock", client)):
            answer = ask()
        thread.join(timeout=5.0)
        client.close()
        server.close()
        return answer

    def test_a_reply_is_read_however_the_server_frames_it(self) -> None:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for framing in (b"content-TYPE: text/css\r\nContent-Length: 4\r\n\r\nbody",
                        b"Content-Type: text/css\r\nTransfer-Encoding: chunked\r\n\r\n4\r\nbody\r\n0\r\n\r\n"):
            status, headers, body = self._served(
                b"HTTP/1.1 200 OK\r\n" + framing,
                lambda: request_http(opener, "GET", "http://127.0.0.1/x", timeout=3.0))
            self.assertEqual((status, body, headers["CONTENT-TYPE"]), (200, b"body", "text/css"))

    def test_the_first_spoken_line_is_read_from_the_stream(self) -> None:
        message, line, ja, emotion, done, *_ = self._served(SSE.encode("utf-8"), lambda: read_sse_bounded(
            "127.0.0.1", 9, "/x", payload={"prompt": "hi"}, app_base="http://127.0.0.1:9", sse_timeout=5.0))
        self.assertEqual((message, line, ja, emotion, done), (42, 0, "遅れてすみません", "gentle", False))


if __name__ == "__main__":
    unittest.main()
