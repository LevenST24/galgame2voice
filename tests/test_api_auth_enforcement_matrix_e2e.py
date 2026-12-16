"""
E2E tests: API authentication enforcement matrix.

Introspects ``app.routes`` to verify every non-exempt ``/api/*`` endpoint
rejects unauthenticated requests with HTTP 401 when
``GALGAME2VOICE_AUTH_DISABLED=0`` and a console token is configured.
"""

from contextlib import closing
import re
import sqlite3

import httpx
import pytest

from galgame2voice.main import create_app


TEST_TOKEN = "e2e-matrix-console-token-9f3a"

# Routes under /api/* that are intentionally unauthenticated (e.g. health probe
# or HMAC-signed media endpoints that validate a signature query parameter).
EXEMPT_API_PATHS = frozenset({
    "/api/health",
    "/api/media/portrait/{character_id}/{costume}/{file_name}",
    "/api/media/backgrounds/{file_name}",
})

EXEMPT_API_PREFIXES = ("/api/media/",)

_PATH_PARAM_RE = re.compile(r"\{([^}:]+)(?::[^}]+)?\}")


def _iter_api_routes(routes):
    """Yield (path, methods) for all /api/* routes, including wrapped _IncludedRouter."""
    for route in routes:
        nested = getattr(route, "routes", None)
        if nested is None:
            router_obj = getattr(route, "router", None)
            nested = getattr(router_obj, "routes", None) if router_obj is not None else None
        if nested is not None:
            yield from _iter_api_routes(nested)
            continue

        path = getattr(route, "path", "")
        methods_set = getattr(route, "methods", None)
        if path.startswith("/api/") and methods_set:
            yield path, methods_set


def _materialize_path(path: str) -> str:
    """Replace FastAPI path parameters with safe dummy values."""
    def _replace(match: re.Match[str]) -> str:
        name = match.group(1)
        if name.endswith("_id") or name == "id":
            return "1"
        return "test-value"

    return _PATH_PARAM_RE.sub(_replace, path)


@pytest.fixture
async def auth_matrix_client(monkeypatch, isolate_test_database):
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    monkeypatch.delenv("GALGAME2VOICE_CONSOLE_TOKEN", raising=False)
    with closing(sqlite3.connect(isolate_test_database)) as conn, conn:
        conn.execute(
            "INSERT INTO settings (id, console_token) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET console_token = excluded.console_token;",
            (TEST_TOKEN,),
        )
    app = create_app()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield app, client


class TestApiAuthEnforcementMatrix:
    async def test_all_non_exempt_api_routes_reject_unauthenticated_requests(self, auth_matrix_client):
        app, client = auth_matrix_client
        checked = 0

        for path, methods_set in _iter_api_routes(app.routes):
            if path in EXEMPT_API_PATHS or path.startswith(EXEMPT_API_PREFIXES):
                continue

            url_path = _materialize_path(path)
            methods = sorted(m for m in methods_set if m not in {"HEAD", "OPTIONS"})
            if not methods:
                continue

            for method in methods:
                resp = await client.request(method, url_path)
                assert resp.status_code == 401, (
                    f"{method} {path} ({url_path}) returned {resp.status_code} "
                    f"instead of 401 without auth: {resp.text[:200]}"
                )
                checked += 1

        assert checked >= 20, (
            f"Expected to check at least 20 /api/* route-methods, got {checked}; "
            f"routes={[(type(r).__name__, getattr(r, 'path', None)) for r in app.routes[:15]]}"
        )

    async def test_all_non_exempt_api_routes_reject_invalid_bearer_token(self, auth_matrix_client):
        app, client = auth_matrix_client
        headers = {"Authorization": "Bearer invalid-wrong-token"}

        for path, methods_set in _iter_api_routes(app.routes):
            if path in EXEMPT_API_PATHS or path.startswith(EXEMPT_API_PREFIXES):
                continue

            url_path = _materialize_path(path)
            for method in sorted(m for m in methods_set if m not in {"HEAD", "OPTIONS"}):
                resp = await client.request(method, url_path, headers=headers)
                assert resp.status_code == 401, (
                    f"{method} {path} returned {resp.status_code} with wrong token"
                )

    async def test_exempt_health_endpoint_allows_unauthenticated(self, auth_matrix_client):
        _, client = auth_matrix_client
        resp = await client.get("/api/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "ok"

    async def test_env_console_token_override_enforced(self, monkeypatch, isolate_test_database):
        monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
        monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "env-override-secret-token")
        app = create_app()
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            unauth = await client.get("/api/config")
            assert unauth.status_code == 401

            authed = await client.get(
                "/api/config",
                headers={"Authorization": "Bearer env-override-secret-token"},
            )
            assert authed.status_code == 200
