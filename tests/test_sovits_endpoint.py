import pytest

from galgame2voice.services.sovits_endpoint import (
    DEFAULT_SOVITS_BASE_URL,
    SovitsEndpoint,
    get_explicit_process_env_url,
    parse_sovits_endpoint,
    resolve_sovits_url,
)


@pytest.fixture(autouse=True)
def _clear_env(monkeypatch):
    for key in ("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "GPT_SOVITS_BASE_URL"):
        monkeypatch.delenv(key, raising=False)


def test_parse_basic_http():
    assert parse_sovits_endpoint("http://127.0.0.1:9880", source="db") == SovitsEndpoint(
        base_url="http://127.0.0.1:9880", host="127.0.0.1", port=9880, scheme="http", source="db",
    )


@pytest.mark.parametrize("url,port,base_url", [
    ("http://192.168.1.20", 9880, "http://192.168.1.20:9880"),
    ("https://sovits.example.com", 443, "https://sovits.example.com:443"),
    ("http://127.0.0.1:9999/", 9999, "http://127.0.0.1:9999"),
])
def test_parse_port_defaults_and_trailing_slash(url, port, base_url):
    ep = parse_sovits_endpoint(url, source="env")
    assert (ep.port, ep.base_url) == (port, base_url)


def test_parse_ipv6_loopback():
    ep = parse_sovits_endpoint("http://[::1]:9880", source="db")
    assert (ep.host, ep.base_url, ep.is_local) == ("::1", "http://[::1]:9880", True)


@pytest.mark.parametrize("url", ["ftp://127.0.0.1:9880", "http://", "http://user:pass@127.0.0.1:9880", "   "])
def test_parse_rejects_bad_scheme_missing_host_credentials_and_empty(url):
    with pytest.raises(ValueError):
        parse_sovits_endpoint(url, source="db")


@pytest.mark.parametrize("host,local", [
    ("127.0.0.1", True), ("localhost", True), ("LOCALHOST", True), ("127.0.0.2", True),
    ("192.168.1.50", False), ("10.0.0.20", False), ("sovits.example.com", False), ("192.168.1.20", False),
])
def test_is_local(host, local):
    assert parse_sovits_endpoint(f"http://{host}:9880", source="db").is_local is local


@pytest.mark.parametrize("url,base_url", [
    ("http://0.0.0.0:9880", "http://127.0.0.1:9880"),
    ("http://0.0.0.0:9880/", "http://127.0.0.1:9880"),
    ("http://0.0.0.0", "http://127.0.0.1:9880"),
    ("http://[::]:9880", "http://[::1]:9880"),
    ("http://127.0.0.1:9880", "http://127.0.0.1:9880"),
])
def test_bind_all_address_connects_over_loopback(url, base_url):
    endpoint = parse_sovits_endpoint(url, source="db")
    assert endpoint.base_url == base_url
    assert endpoint.is_local is True


def test_saved_bind_all_url_is_a_local_engine():
    endpoint = resolve_sovits_url(db_url="http://0.0.0.0:9881", settings_url=None)
    assert (endpoint.host, endpoint.port, endpoint.source, endpoint.is_local) == ("127.0.0.1", 9881, "db", True)


@pytest.mark.parametrize("namespaced,plain,expected", [
    ("http://10.0.0.1:1111", "http://10.0.0.2:2222", "http://10.0.0.1:1111"),
    ("   ", "http://10.0.0.2:2222", "http://10.0.0.2:2222"),
    (None, None, None),
])
def test_get_explicit_process_env_url(monkeypatch, namespaced, plain, expected):
    if namespaced is not None:
        monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", namespaced)
    if plain is not None:
        monkeypatch.setenv("GPT_SOVITS_BASE_URL", plain)
    assert get_explicit_process_env_url() == expected


@pytest.mark.parametrize("db_url,settings_url,base_url,source", [
    ("http://192.168.1.20:9999", "http://127.0.0.1:9880", "http://192.168.1.20:9999", "db"),
    (None, "http://192.168.1.30:9999", "http://192.168.1.30:9999", "dotenv"),
    ("   ", "http://192.168.1.30:9999", "http://192.168.1.30:9999", "dotenv"),
    (None, "http://127.0.0.1:9880", DEFAULT_SOVITS_BASE_URL, "default"),
    (None, None, "http://127.0.0.1:9880", "default"),
    # A database still holding the seeded default loses to a custom .env value.
    ("http://127.0.0.1:9880", "http://127.0.0.1:9999", "http://127.0.0.1:9999", "dotenv"),
    ("http://192.168.1.100:9880", "http://127.0.0.1:9999", "http://192.168.1.100:9880", "db"),
])
def test_resolve_precedence_without_env(db_url, settings_url, base_url, source):
    ep = resolve_sovits_url(db_url=db_url, settings_url=settings_url)
    assert (ep.base_url, ep.source) == (base_url, source)
    if db_url is None and settings_url is None:
        assert ep.is_local is True


def test_resolve_env_beats_db_and_dotenv(monkeypatch):
    monkeypatch.setenv("GPT_SOVITS_BASE_URL", "http://10.1.2.3:7777")
    ep = resolve_sovits_url(db_url="http://127.0.0.1:9880", settings_url="http://127.0.0.1:9999")
    assert (ep.base_url, ep.source) == ("http://10.1.2.3:7777", "env")
    monkeypatch.setenv("GALGAME2VOICE_GPT_SOVITS_BASE_URL", "http://10.9.9.9:1234")
    ep = resolve_sovits_url(db_url="http://127.0.0.1:9880", settings_url=None)
    assert (ep.source, ep.host, ep.port) == ("env", "10.9.9.9", 1234)


@pytest.mark.parametrize("url,source,local", [
    ("http://127.0.0.1:9880", "default", True),
    ("https://127.0.0.1:9880", "db", False),
    ("http://127.0.0.1:9880/subpath", "db", False),
])
def test_only_plain_http_loopback_is_managed(url, source, local):
    ep = parse_sovits_endpoint(url, source=source)
    assert ep.is_loopback is True
    assert ep.is_local is local
