"""Tests for the SSRF url_guard module."""

import socket
import time
from urllib.parse import urlparse

import pytest

from galgame2voice.adapters.registry import PROVIDER_PRESETS
from galgame2voice.security.url_guard import clear_dns_cache, validate_llm_base_url, validate_local_service_url


@pytest.mark.parametrize("url", [
    "", None, "   ",
    "ftp://example.com", "file:///etc/passwd", "gopher://example.com",
    "https://user:pass@api.example.com/v1",  # credentials in the URL
    "https:///v1",  # missing host
    "http://127.0.0.1:11434/v1",
    "http://10.0.0.5/v1", "http://192.168.1.10/v1", "http://172.16.0.1/v1",
    "http://169.254.169.254/latest/meta-data",
    "http://[::1]:8080/v1",
    "http://localhost:11434/v1",
])
def test_unusable_or_private_base_url_rejected(url):
    assert validate_llm_base_url(url)[0] is False


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434/v1", "http://169.254.169.254/", "https://api.openai.com/v1"])
def test_allow_private_permits_loopback_metadata_and_official_https(url):
    assert validate_llm_base_url(url, allow_private=True)[0] is True


def test_official_host_http_rejected():
    for preset_id, preset in PROVIDER_PRESETS.items():
        if preset_id == "custom":
            continue
        host = urlparse(preset["default_base_url"]).hostname
        ok, reason = validate_llm_base_url(f"http://{host}/v1")
        assert ok is False and "https" in reason, preset_id


def test_url_guard_malformed_urls_and_cgnat_blocked():
    """Malformed IPv6, invalid ports, CGNAT and mapped IPv6 are rejected without raising ValueError."""
    for malformed in (
        "http://[::1",
        "http://example.com:99999/v1",
        "http://example.com:notaport/v1",
        "http://100.64.0.1:8000/v1",
        "http://100.127.255.254:8000/v1",
        "http://[::ffff:127.0.0.1]:8000/v1",
        "http://[::ffff:100.64.0.1]:8000/v1",
        "http://[64:ff9b::7f00:1]:8000/v1",
        "http://[64:ff9b::a00:1]:8000/v1",
        "http://[fe80::1%25eth0]:8000/v1",
    ):
        ok, reason = validate_llm_base_url(malformed, allow_private=False)
        assert ok is False, f"Expected {malformed} to be rejected, but got ok=True"
        assert reason
    # allow_private=True does not admit invalid syntax.
    for bad_syntax in ("http://[::1", "http://127.0.0.1:99999", "http://localhost:abc"):
        ok, _ = validate_llm_base_url(bad_syntax, allow_private=True)
        assert ok is False


def test_dns_rebind_ssrf_cache_vulnerability(monkeypatch):
    """A domain re-pointed from a public IP to 127.0.0.1 is caught after the 60s TTL or a clear_dns_cache()."""
    clear_dns_cache()
    current_time = [1000.0]
    answer = ["93.184.216.34"]
    monkeypatch.setattr(time, "monotonic", lambda: current_time[0])
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answer[0], 443))]
    )
    assert validate_llm_base_url("https://rebind-test.com/v1")[0] is True
    answer[0] = "127.0.0.1"
    current_time[0] += 65.0
    ok_after_ttl, reason = validate_llm_base_url("https://rebind-test.com/v1")
    assert ok_after_ttl is False
    assert "环回/私网" in reason
    # clear_dns_cache purges the cache regardless of time.
    clear_dns_cache()
    current_time[0] = 1000.0
    answer[0] = "93.184.216.34"
    assert validate_llm_base_url("https://rebind-test.com/v1")[0] is True
    answer[0] = "127.0.0.1"
    clear_dns_cache()
    assert validate_llm_base_url("https://rebind-test.com/v1")[0] is False


def test_proxy_tun_fake_ip_allowed_and_error_names_real_checkbox(monkeypatch):
    """Clash/Mihomo/sing-box TUN Fake-IP ranges pass while private/loopback/metadata stay blocked."""
    # Hosts must not be official or example.* ones: the autouse conftest fixture lets those skip DNS checks.
    clear_dns_cache()
    def make_resolver(ip: str, family: int):
        return lambda *args, **kwargs: [(family, socket.SOCK_STREAM, 6, "", (ip, 443))]
    for ip, family, url in (
        ("198.18.0.7", socket.AF_INET, "https://relay.fakeip-check.net/v1"),
        ("fc00::1", socket.AF_INET6, "https://relay6.fakeip-check.net/v1"),
    ):
        clear_dns_cache()
        monkeypatch.setattr(socket, "getaddrinfo", make_resolver(ip, family))
        ok, reason = validate_llm_base_url(url)
        assert ok is True, reason
    for blocked_ip, family in (
        ("10.0.0.1", socket.AF_INET),
        ("127.0.0.1", socket.AF_INET),
        ("169.254.169.254", socket.AF_INET),
        ("fd00::1", socket.AF_INET6),
    ):
        clear_dns_cache()
        monkeypatch.setattr(socket, "getaddrinfo", make_resolver(blocked_ip, family))
        ok, reason = validate_llm_base_url("https://relay.lan-check.net/v1")
        assert ok is False, f"{blocked_ip} must stay blocked"
        assert "「允许连接本机或局域网的模型服务」" in reason
        assert "允许私网 LLM 端点" not in reason


@pytest.mark.parametrize(("typed", "hint"), [
    ("http://127.0.0.1:９８８０", "全角字符「９」"),
    ("https://ａpi.example.com", "全角字符「ａ」"),
    ("http://127.0.0.1:9880\u3000", None),  # trailing ideographic space is stripped
    ("http://127.0.0.1\u3000:9880", "全角空格"),
])
def test_fullwidth_digits_letters_and_spaces_are_not_called_punctuation(typed, hint):
    ok, reason = validate_llm_base_url(typed, allow_private=True)
    if hint is None:
        assert ok is True, reason
        return
    assert ok is False
    assert hint in reason and "中文标点" not in reason
    assert "半角" in reason


@pytest.mark.parametrize("typed", [
    "http://127.0.0.1 :9880",  # stray space before the port
    "http://127.0.0.1,9880",   # comma instead of colon
    "http://127.0.0.1:0",      # port 0 can never host the engine
    "http://local host:9880",
])
def test_local_service_url_rejects_typos_urlparse_tolerates(typed):
    ok, reason = validate_local_service_url(typed)
    assert ok is False, typed
    assert reason


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9880",
    "http://localhost:9880/",
    "http://gpt_sovits:9880",
    "http://my-pc.local:9880",
    "http://[::1]:9880",
    "https://tts.example.com",
    "http://192.168.1.20",
])
def test_local_service_url_keeps_accepting_real_addresses(url):
    assert validate_local_service_url(url) == (True, "")
