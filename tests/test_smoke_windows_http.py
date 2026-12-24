"""The release build runs this file without pytest: the portable smoke test reads the server's replies right."""

import http.client
import io
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts.smoke_windows_turn_reply import read_sse_bounded  # noqa: E402

SSE = """HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r
event: turn_started\r\ndata: {"user_message_id": 42}\r\n\r
event: line\r\ndata: {"line_index": 0, "ja": "遅れてすみません", "emotion": "gentle"}\r\n\r\n"""


class SmokeTransport(unittest.TestCase):
    def test_the_first_spoken_line_is_read_from_the_stream(self) -> None:
        server = mock.Mock(makefile=lambda *_: io.BytesIO(SSE.encode("utf-8")))
        with mock.patch.object(http.client.HTTPConnection, "connect", lambda conn: setattr(conn, "sock", server)):
            message, line, ja, emotion, done, *_ = read_sse_bounded(
                "127.0.0.1", 9, "/x", payload={"prompt": "hi"}, app_base="http://127.0.0.1:9", sse_timeout=5.0)
        self.assertEqual((message, line, ja, emotion, done), (42, 0, "遅れてすみません", "gentle", False))


if __name__ == "__main__":
    unittest.main()
