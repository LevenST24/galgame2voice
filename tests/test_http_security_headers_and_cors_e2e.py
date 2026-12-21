"""E2E tests for FastAPI HTTP security headers, CSP, and CORS origin enforcement."""

from __future__ import annotations

from fastapi.testclient import TestClient

from galgame2voice.config import get_settings
from galgame2voice.main import create_app


def _make_client() -> TestClient:
    return TestClient(create_app())


def test_index_html_includes_csp_meta_tag() -> None:
    with _make_client() as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert "Content-Security-Policy" in resp.text
        assert "default-src 'self'" in resp.text
        assert "script-src 'self'" in resp.text


def test_index_html_csp_allows_blob_images_for_wizard_preview() -> None:
    """New-character wizard uses URL.createObjectURL() for portrait previews."""
    with _make_client() as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert "img-src 'self' data: blob:" in resp.text


def test_cors_allows_configured_loopback_origins() -> None:
    port = get_settings().port
    allowed_origins = [
        f"http://127.0.0.1:{port}",
        f"http://localhost:{port}",
        f"http://[::1]:{port}",
    ]
    with _make_client() as client:
        for origin in allowed_origins:
            resp = client.get("/", headers={"Origin": origin})
            assert resp.status_code == 200
            assert resp.headers.get("access-control-allow-origin") == origin


def test_cors_preflight_allows_loopback_origin() -> None:
    port = get_settings().port
    origin = f"http://127.0.0.1:{port}"
    with _make_client() as client:
        resp = client.options(
            "/health",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "GET",
            },
        )
        assert resp.status_code == 200
        assert resp.headers.get("access-control-allow-origin") == origin


def test_cors_rejects_untrusted_and_wrong_port_origins() -> None:
    port = get_settings().port
    wrong_port = port + 1 if port < 65535 else port - 1
    disallowed_origins = [
        "https://evil.example.com",
        f"http://127.0.0.1:{wrong_port}",
        "null",
    ]
    with _make_client() as client:
        for origin in disallowed_origins:
            resp = client.get("/health", headers={"Origin": origin})
            assert "access-control-allow-origin" not in resp.headers

            preflight = client.options(
                "/health",
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert "access-control-allow-origin" not in preflight.headers
