"""The local server answers its own page, not other sites, strangers on the network or forged addresses."""

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
import hashlib
import hmac
import re
import socket
import sqlite3
import time

from httpx import ASGITransport, AsyncClient
import pytest

from galgame2voice.adapters.registry import PROVIDER_PRESETS
from galgame2voice.config import get_settings
from galgame2voice.database import crud
from galgame2voice.database.session import get_db, init_db
from galgame2voice.main import create_app
from galgame2voice.security import crypto, rate_limit, url_guard

TOKEN = "console-token-9f3a"
PAGE = "http://127.0.0.1:8080"


def browse(monkeypatch=None, base_url=PAGE, client=("127.0.0.1", 1), **env):
    for name, value in env.items():
        monkeypatch.setenv(f"GALGAME2VOICE_{name}", value)
    get_settings.cache_clear()
    transport = ASGITransport(app=create_app(), raise_app_exceptions=False, client=client)
    return AsyncClient(transport=transport, base_url=base_url)


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


async def test_every_api_route_needs_the_token(monkeypatch):
    async with get_db() as conn:
        await conn.execute("UPDATE settings SET console_token = ?", (crypto.encrypt_secret(TOKEN),))
        await conn.commit()
    async with browse(monkeypatch, AUTH_DISABLED="0") as client:
        paths = client._transport.app.openapi()["paths"]
        calls = [(method, re.sub(r"\{[^}]*\}", "1", path)) for path in paths for method in paths[path]
                 if path.startswith("/api/") and path != "/api/health" and not path.startswith("/api/media/")]
        assert len(calls) > 60
        for method, path in calls:
            for headers in ({}, bearer("wrong"), {"X-Console-Token": "错误".encode()}):
                assert (await client.request(method, path, headers=headers)).status_code == 401, (method, path)
        assert (await client.get("/audio/x.wav")).status_code == 401
        for headers in (bearer(TOKEN), {"X-Console-Token": TOKEN}):
            assert (await client.get("/api/config", headers=headers)).status_code == 200
        assert (await client.get("/api/health")).json()["status"] == "ok"
        monkeypatch.setenv("GALGAME2VOICE_CONSOLE_TOKEN", "from-env")
        answers = [(await client.get("/api/config", headers=bearer(t))).status_code for t in ("from-env", TOKEN)]
        assert answers == [200, 401]


async def test_errors_never_show_keys_or_tokens(monkeypatch):
    secret = "sk-secret-api-key-987654"
    async with browse(monkeypatch, AUTH_DISABLED="0", CONSOLE_TOKEN="console-secret-1") as client:
        for error, status in ((RuntimeError, 500), (sqlite3.OperationalError, 503), (OSError, 500)):
            async def broken(*_args, **_kwargs):
                raise error(f"database is locked: key={secret} token=console-secret-1")

            monkeypatch.setattr(crud, "get_settings", broken)
            answer = await client.get("/api/config", headers=bearer("console-secret-1"))
            assert answer.status_code == status and "secret" not in answer.text, answer.text


async def test_access_token_file_survives_a_move_to_another_computer():
    token_file = get_settings().data_dir / ".console_token"

    async def token(stored):
        async with get_db() as conn:
            await conn.execute("UPDATE settings SET console_token = ?", (stored,))
            await conn.commit()
        await init_db()
        async with get_db() as conn:
            return (await crud.get_settings_raw(conn)).console_token

    unreadable = "dpapi:Z2FsZ2FtZTJ2b2ljZQ=="  # saved by another Windows account
    token_file.write_text("moved-token-1234\n", encoding="utf-8")
    assert await token(unreadable) == "moved-token-1234"
    assert await token(crypto.encrypt_secret("still-readable")) == "still-readable"
    token_file.unlink()
    for stored in (unreadable, ""):
        assert await token(stored) == token_file.read_text(encoding="utf-8").strip() != ""


async def test_other_pages_cannot_change_anything(monkeypatch):
    sound = get_settings().audio_dir / "cache" / "line.wav"
    sound.parent.mkdir(parents=True, exist_ok=True)
    async with browse(monkeypatch, CORS_ORIGINS="https://trusted.example") as client:
        for headers, allowed in (
            ({"Sec-Fetch-Site": "cross-site"}, False), ({"Sec-Fetch-Site": "same-site"}, False),
            ({"Origin": "http://evil.example"}, False), ({"Origin": "null"}, False), ({"Origin": PAGE}, True),
            ({"Origin": "https://trusted.example"}, True), ({"Sec-Fetch-Site": "none"}, True), ({}, True),
            ({"Sec-Fetch-Site": "same-origin", "Origin": "https://proxy.example"}, True),
        ):
            sound.write_bytes(b"RIFF")
            answer = await client.post("/api/cache/clear", headers=headers)
            assert (answer.status_code, sound.exists()) == ((200, False) if allowed else (403, True)), headers
        assert (await client.get("/api/health", headers={"Sec-Fetch-Site": "cross-site"})).status_code == 200


@pytest.mark.parametrize("host,allowed", [
    ("127.0.0.1:8080", True), ("LOCALHOST:8080", True), ("[::1]:8080", True), ("localhost", True),
    ("attacker.example", False), ("127.0.0.1.evil.com", False), ("evil.local:8080", False), ("", False),
])
async def test_forged_host_is_refused(monkeypatch, host, allowed):
    async with browse(monkeypatch, HOST_HEADER_VALIDATION_DISABLED="0") as client:
        (get_settings().audio_dir / "a.wav").write_bytes(b"RIFF")
        for path in ("/api/health", "/audio/a.wav"):
            assert (await client.get(path, headers={"Host": host})).status_code == (200 if allowed else 403), path
        assert (await client.get("/", headers={"Host": host})).status_code == 200
    if not allowed:
        async with browse(monkeypatch, HOST_HEADER_VALIDATION_DISABLED="1") as client:
            assert (await client.get("/api/health", headers={"Host": host})).status_code == 200


async def test_only_the_own_port_and_configured_addresses_may_read_answers(monkeypatch):
    monkeypatch.delenv("PORT", raising=False)
    for env, allowed, refused in (
        ({}, [PAGE, "http://[::1]:8080"], ["http://127.0.0.1:5555", "null", "https://evil.example"]),
        ({"PORT": "8081"}, ["http://localhost:8081"], [PAGE]),
        ({"CORS_ORIGINS": "http://192.168.1.5:8080/, "}, ["http://192.168.1.5:8080", "http://localhost:8081"], [PAGE]),
    ):
        async with browse(monkeypatch, **env) as client:
            for origin in allowed + refused:
                ask = {"Origin": origin, "Access-Control-Request-Method": "GET"}
                for answer in (await client.get("/api/health", headers=ask), await client.options("/", headers=ask)):
                    expected = origin if origin in allowed else None
                    assert answer.headers.get("access-control-allow-origin") == expected, origin


@pytest.mark.parametrize("enabled,status", [("false", 404), ("true", 200)])
async def test_endpoint_list_is_hidden_unless_turned_on(monkeypatch, enabled, status):
    async with browse(monkeypatch, ENABLE_DOCS=enabled) as client:
        assert [(await client.get(path)).status_code for path in ("/openapi.json", "/docs")] == [status, status]


@pytest.fixture
def limited(monkeypatch):
    monkeypatch.delenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", raising=False)
    clock = [1000.0]
    monkeypatch.setattr(rate_limit.time, "monotonic", lambda: clock[0])

    async def app(scope, _receive, send):
        verified = (b"x-token", b"ok") in scope["headers"]
        scope.setdefault("state", {})["auth_verified"] = verified
        await send({"type": "http.response.start", "status": 200 if verified else 401, "headers": []})

    middleware = rate_limit.RateLimitMiddleware(app)

    def passed(count, path="/api/characters", ip="127.0.0.1", method="GET", token=b""):
        sent = []

        async def send(message):
            sent.append(message)

        async def run():
            for _ in range(count):
                await middleware({"type": "http", "path": path, "method": method, "client": ip and (ip, 1),
                                  "headers": [(b"x-token", token)]}, None, send)

        asyncio.run(run())
        return sum(message.get("status") in (200, 401) for message in sent)

    passed.clock = clock
    return passed


def test_runaway_requests_are_limited_without_locking_out_the_player(limited, monkeypatch):
    assert limited(35, "/api/chat/stream", method="POST") == 30
    assert limited(40, "/api/chat/history") == 40
    assert limited(150, "/api/media/portrait/1/layers/main/a.png") == limited(150, "/static/js/app.js") == 150
    limited.clock[0] += 60
    # Another device without the token uses up only its own budget.
    monkeypatch.setenv("GALGAME2VOICE_AUTH_DISABLED", "0")
    assert limited(400, ip="192.168.1.50") == 120
    assert limited(35, "/api/config", ip="192.168.1.50", method="POST") == 30
    assert limited(121) == 120
    # With the token its requests count towards everyone's.
    assert limited(121, ip="192.168.1.51", token=b"ok") == 120
    assert limited(1, ip=None) == limited(1, ip="192.168.1.60") == 0
    limited.clock[0] += 59
    assert limited(1) == 0
    limited.clock[0] += 1
    assert limited(1) == 1
    monkeypatch.setenv("GALGAME2VOICE_RATE_LIMIT_DISABLED", "1")
    assert limited(500) == 500


@pytest.fixture
def master_key(monkeypatch):
    """The key file used where Windows' own protection is missing."""
    monkeypatch.setattr(crypto, "_HAS_DPAPI", False)
    for name in ("SECRET_KEY", "MASTER_KEY"):
        monkeypatch.delenv(f"GALGAME2VOICE_{name}", raising=False)
    path = get_settings().data_dir / ".master_key"
    path.unlink(missing_ok=True)
    return path


def test_saved_key_is_encrypted_and_unreadable_when_damaged(master_key, monkeypatch):
    with ThreadPoolExecutor(max_workers=8) as pool:  # the first writes share one key file
        saved = list(pool.map(lambda _: crypto.encrypt_secret(" 密钥-1234 "), range(8)))
    assert len(set(saved)) == 8 and all(value.startswith("enc:") for value in saved)
    assert {crypto.decrypt_secret(value) for value in saved} == {"密钥-1234"}
    assert len(master_key.read_bytes()) == 32 and not list(master_key.parent.glob(".master_key.*"))
    payload = bytearray(base64.b64decode(saved[0][4:]))
    payload[-1] ^= 1
    for damaged in ("enc:" + base64.b64encode(payload).decode(), "enc:not base64!", "enc:AQ==", "enc:"):
        assert crypto.decrypt_secret(damaged) == "", damaged
    assert crypto.encrypt_secret(saved[0]) == saved[0]  # already encrypted
    assert [crypto.encrypt_secret(value) for value in (None, "", " ")] == [None, "", " "]
    assert [crypto.decrypt_secret(value) for value in (None, "", " plain ")] == [None, "", "plain"]
    monkeypatch.setenv("GALGAME2VOICE_MASTER_KEY", "my own key")
    assert crypto.decrypt_secret(saved[0]) == "" and crypto.decrypt_secret(crypto.encrypt_secret("x")) == "x"


def test_missing_or_damaged_key_file_is_reported_and_never_replaced(master_key, monkeypatch):
    saved = crypto.encrypt_secret("x")
    key = master_key.read_bytes()
    master_key.unlink()
    with pytest.raises(crypto.MasterKeyError, match="missing"):
        crypto.decrypt_secret(saved)
    assert not master_key.exists()
    for damaged in (b"", b"X" * 31):
        master_key.write_bytes(damaged)
        with pytest.raises(crypto.MasterKeyError, match="expected 32 bytes"):
            crypto.encrypt_secret("x")
        assert master_key.read_bytes() == damaged
    master_key.write_bytes(key)
    assert crypto.decrypt_secret(saved) == "x"
    master_key.unlink()

    def denied(*_args, **_kwargs):
        raise PermissionError("read-only")

    monkeypatch.setattr(crypto.tempfile, "mkstemp", denied)
    with pytest.raises(crypto.MasterKeyError, match="Cannot persist"):
        crypto.encrypt_secret("x")


def test_windows_protection_is_used_first_and_falls_back(master_key, monkeypatch):
    monkeypatch.setattr(crypto, "_HAS_DPAPI", True)
    monkeypatch.setattr(crypto, "_dpapi_protect", lambda data: data[::-1], raising=False)
    monkeypatch.setattr(crypto, "_dpapi_unprotect", lambda data: data[::-1], raising=False)
    saved = crypto.encrypt_secret("secret")
    assert saved.startswith("dpapi:") and crypto.decrypt_secret(saved) == "secret"

    def failing(_data):
        raise RuntimeError("other account")

    monkeypatch.setattr(crypto, "_dpapi_protect", failing)
    monkeypatch.setattr(crypto, "_dpapi_unprotect", failing)
    assert crypto.encrypt_secret("secret").startswith("enc:") and crypto.decrypt_secret(saved) == ""


async def test_keys_saved_by_old_versions_are_encrypted_again_or_left_alone(master_key, tmp_path):
    path = tmp_path / "old.db"
    await init_db(path)
    nonce, key = b"N" * 16, master_key.read_bytes()
    stream = hmac.new(key, nonce + (1).to_bytes(4, "big"), hashlib.sha256).digest()
    body = bytes(a ^ b for a, b in zip(b"test-api-key", stream))
    payload = b"\x02" + nonce + hmac.new(key, b"auth" + nonce + body, hashlib.sha256).digest() + body

    async def upgraded(stored):
        async with get_db(path) as conn:
            await conn.execute("UPDATE providers SET api_key = ? WHERE id = 'deepseek'", (stored,))
            await conn.commit()
        try:
            await init_db(path)
        except ValueError as error:
            assert "Integrity" in str(error)
        async with get_db(path) as conn, conn.execute("SELECT api_key FROM providers WHERE id = 'deepseek'") as row:
            return (await row.fetchone())[0]

    old = "enc:" + base64.b64encode(payload).decode()
    for stored in (old, "test-api-key"):
        value = await upgraded(stored)
        assert value not in (old, "test-api-key") and crypto.decrypt_secret(value) == "test-api-key"
    damaged = "enc:" + base64.b64encode(payload[:-1] + b"?").decode()
    assert await upgraded(damaged) == damaged


@pytest.fixture
def resolve(monkeypatch):
    """Answers every name lookup with the given addresses and counts the lookups."""
    url_guard.clear_dns_cache()
    clock, lookups = [1000.0], []
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def answer(*addresses):
        def lookup(host, *_args, **_kwargs):
            lookups.append(host)
            if not addresses:
                raise socket.gaierror("temporary failure")
            return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))
                    for ip in addresses]
        monkeypatch.setattr(socket, "getaddrinfo", lookup)

    answer.clock, answer.lookups = clock, lookups
    yield answer
    url_guard.clear_dns_cache()


@pytest.mark.parametrize("url", [
    None, "  ", "ftp://example.com", "file:///etc/passwd", "https://user:pass@example.com/v1", "https:///v1",
    "http://example.com:99999/v1", "http://example.com:port/v1", "http://[::1",
])
def test_unusable_address_is_refused_even_when_local_ones_are_allowed(url):
    ok, reason = url_guard.validate_llm_base_url(url, allow_private=True)
    assert ok is False and reason
    assert url_guard.validate_local_service_url(url)[0] is False


@pytest.mark.parametrize("host", [
    "127.0.0.1:8000", "localhost:11434", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
    "0.0.0.0", "224.0.0.1", "[::1]:8000", "[::]", "[fd12:3456::1]", "[fe80::1%25eth0]", "[::ffff:127.0.0.1]",
    "[::ffff:100.64.0.1]", "[64:ff9b::7f00:1]", "[2002:7f00:1::1]", "[2001:0:4136:e378:8000:63bf:3fff:fdd2]",
])
def test_private_address_needs_the_players_permission(host):
    assert url_guard.validate_llm_base_url(f"http://{host}/v1")[0] is False
    assert url_guard.validate_llm_base_url(f"http://{host}/v1", allow_private=True) == (True, "")


def test_name_that_leads_to_a_private_address_is_refused(resolve):
    url = "https://relay.lan-check.net/v1"
    for addresses, allowed in ((["93.184.216.34"], True), (["198.18.0.7"], True), (["fc00::1"], True),  # proxy tunnels
                               (["93.184.216.34", "10.0.0.5"], False), (["127.0.0.1"], False), (["fd00::1"], False)):
        url_guard.clear_dns_cache()
        resolve(*addresses)
        ok, reason = url_guard.validate_llm_base_url(url)
        assert ok is allowed and (ok or "「允许连接本机或局域网的模型服务」" in reason), addresses
        with nullcontext() if ok else pytest.raises(PermissionError, match="SSRF"):
            asyncio.run(url_guard.assert_llm_url_safe(url))


def test_name_lookup_is_remembered_for_a_minute_and_a_failed_one_is_not(resolve):
    def allowed():
        return url_guard.validate_llm_base_url("https://rebind.lan-check.net/v1")[0]

    resolve()
    assert allowed() and allowed() and len(resolve.lookups) == 2
    resolve("93.184.216.34")
    assert allowed() and allowed() and len(resolve.lookups) == 3
    resolve("127.0.0.1")
    assert allowed()
    resolve.clock[0] += 65
    assert not allowed()


def test_official_services_need_https_and_public_addresses_pass():
    for preset in PROVIDER_PRESETS.values():
        if preset["id"] != "custom":
            url = preset["default_base_url"]
            assert url_guard.validate_llm_base_url(url)[0] is True
            assert "https" in url_guard.validate_llm_base_url(url.replace("https://", "http://"))[1], url
    for url in ("https://8.8.8.8/v1", "https://[2606:4700:4700::1111]/v1"):
        assert url_guard.validate_llm_base_url(url) == (True, "")


@pytest.mark.parametrize("url,hint", [
    ("http://127.0.0.1:９８８０", "全角字符「９」"), ("http://127.0.0.1\u3000:9880", "全角空格"), ("http://127.0.0.1 :9880", ""),
    ("http://127.0.0.1,9880", ""), ("http://127.0.0.1:0", ""), ("http://127.0.0.1:9880\u3000", None),
    ("http://localhost:9880/", None), ("http://gpt_sovits:9880", None), ("http://[::1]:9880", None),
    ("http://192.168.1.20", None), ("https://tts.example.com", None),
])
def test_voice_engine_address_typos_are_explained(url, hint):
    ok, reason = url_guard.validate_local_service_url(url)
    assert ok is (hint is None) and (hint or "") in reason and (ok or reason)
