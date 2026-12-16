"""End-to-end FastAPI middleware and security-header integration tests."""

from fastapi.testclient import TestClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app


def _make_client() -> TestClient:
    app = create_app()
    return TestClient(app, base_url="http://127.0.0.1:8080")


def test_host_validation_middleware_blocks_untrusted_host():
    """Loopback Host headers succeed; untrusted Host headers are rejected with 403."""
    with _make_client() as client:
        ok_resp = client.get("/api/health", headers={"Host": "127.0.0.1:8080"})
        assert ok_resp.status_code == 200

        blocked_resp = client.get("/api/health", headers={"Host": "evil.example.com"})
        assert blocked_resp.status_code == 403


def test_cross_site_guard_blocks_cross_origin_mutations():
    """Cross-site Origin or Sec-Fetch-Site on mutating requests is rejected with 403."""
    with _make_client() as client:
        # Cross-site Origin on POST
        resp_origin = client.post(
            "/api/chat/sessions",
            json={"id": "cs-blocked-1", "title": "Blocked"},
            headers={"Origin": "http://evil.example.com"},
        )
        assert resp_origin.status_code == 403

        # Cross-site Sec-Fetch-Site on POST
        resp_fetch = client.post(
            "/api/chat/sessions",
            json={"id": "cs-blocked-2", "title": "Blocked"},
            headers={"Sec-Fetch-Site": "cross-site"},
        )
        assert resp_fetch.status_code == 403

        # Same-origin loopback Origin is allowed
        resp_ok = client.post(
            "/api/chat/sessions",
            json={"id": "cs-allowed-1", "title": "Allowed"},
            headers={"Origin": "http://127.0.0.1:8080", "Sec-Fetch-Site": "same-origin"},
        )
        assert resp_ok.status_code == 200


def test_cors_headers_allow_loopback_and_reject_untrusted_origin():
    """CORS reflects trusted loopback Origin and omits untrusted Origin."""
    port = get_settings().port
    trusted_origin = f"http://127.0.0.1:{port}"
    with _make_client() as client:
        trusted = client.get(
            "/api/health",
            headers={"Origin": trusted_origin},
        )
        assert trusted.status_code == 200
        assert trusted.headers.get("access-control-allow-origin") == trusted_origin

        untrusted = client.get(
            "/api/health",
            headers={"Origin": "http://evil.example.com"},
        )
        assert untrusted.status_code == 200
        assert "access-control-allow-origin" not in untrusted.headers


def test_selective_gzip_compresses_large_json_but_skips_small_health():
    """SelectiveGZipMiddleware compresses payloads >= 1024 bytes and skips small ones."""
    with _make_client() as client:
        small = client.get("/api/health", headers={"Accept-Encoding": "gzip"})
        assert small.status_code == 200
        assert small.headers.get("content-encoding") != "gzip"

        # Seed enough sessions to exceed 1024 bytes of JSON
        for i in range(25):
            r = client.post(
                "/api/chat/sessions",
                json={"id": f"gzip-sess-{i}", "title": f"Session title padding {i:03d}"},
            )
            assert r.status_code == 200

        large = client.get("/api/chat/sessions", headers={"Accept-Encoding": "gzip"})
        assert large.status_code == 200
        assert large.headers.get("content-encoding") == "gzip"
