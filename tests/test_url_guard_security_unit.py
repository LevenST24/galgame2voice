import importlib
import socket
from unittest.mock import patch

import pytest

from galgame2voice.security import url_guard


@pytest.fixture(autouse=True)
def _flush_dns_cache():
    url_guard.clear_dns_cache()
    yield
    url_guard.clear_dns_cache()


def _addrinfo(ip: str, port: int = 443):
    family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    sockaddr = (ip, port, 0, 0) if family == socket.AF_INET6 else (ip, port)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


@pytest.mark.parametrize(
    "bad_url",
    [
        None,
        "",
        "   ",
        "ftp://example.com/v1",
        "file:///etc/passwd",
        "gopher://127.0.0.1:70",
        "javascript:alert(1)",
        "http://user:pass@example.com/v1",
        "http://user@example.com/v1",
        "http:///no-host",
        "http://example.com:99999/v1",
        "http://[::1",
        "http://foo%bar.com/v1",
    ],
)
def test_validate_llm_base_url_rejects_malformed_and_disallowed_schemes(bad_url):
    ok, reason = url_guard.validate_llm_base_url(bad_url)
    assert ok is False
    assert reason


def test_official_llm_hosts_require_https():
    for host in url_guard.OFFICIAL_LLM_HOSTS:
        ok, reason = url_guard.validate_llm_base_url(f"http://{host}/v1")
        assert ok is False
        assert "https" in reason

    ok_upper, _ = url_guard.validate_llm_base_url("HTTP://API.OPENAI.COM/v1")
    assert ok_upper is False

    with patch("galgame2voice.security.url_guard.socket.getaddrinfo", return_value=[_addrinfo("104.18.7.192")]):
        ok_https, reason = url_guard.validate_llm_base_url("https://api.openai.com/v1")
        assert ok_https is True
        assert reason == ""


@pytest.mark.parametrize(
    "blocked_ip_url",
    [
        "http://127.0.0.1:8000/v1",
        "http://10.0.0.1/v1",
        "http://172.16.0.1/v1",
        "http://192.168.1.1/v1",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/v1",
        "http://0.0.0.0/v1",
        "http://224.0.0.1/v1",
        "http://[::1]:8000/v1",
        "http://[::]/v1",
        "http://[fd12:3456::1]/v1",
        "http://[fe80::1]/v1",
        "http://[fe80::1%eth0]/v1",
        "http://[::ffff:127.0.0.1]/v1",
        "http://[::ffff:169.254.169.254]/v1",
        "http://[2002:7f00:0001::1]/v1",
        "http://[64:ff9b::1]/v1",
        "http://[2001:0000:4136:e378:8000:63bf:3fff:fdd2]/v1",
    ],
)
def test_validate_llm_base_url_blocks_private_and_special_ips(blocked_ip_url):
    ok, reason = url_guard.validate_llm_base_url(blocked_ip_url, allow_private=False)
    assert ok is False
    assert reason

    # allow_private=True permits private/loopback literals
    ok_priv, reason_priv = url_guard.validate_llm_base_url(blocked_ip_url, allow_private=True)
    assert ok_priv is True
    assert reason_priv == ""


@pytest.mark.parametrize(
    "public_ip_url",
    [
        "https://8.8.8.8/v1",
        "https://1.1.1.1/v1",
        "https://[2606:4700:4700::1111]/v1",
    ],
)
def test_validate_llm_base_url_allows_public_ip_literals(public_ip_url):
    ok, reason = url_guard.validate_llm_base_url(public_ip_url, allow_private=False)
    assert ok is True
    assert reason == ""


def test_resolve_host_caching_mixed_ips_and_errors():
    importlib.reload(url_guard)
    with patch(
        "galgame2voice.security.url_guard.socket.getaddrinfo",
        return_value=[_addrinfo("93.184.216.34")],
    ) as mock_dns:
        assert url_guard.validate_llm_base_url("https://my-custom-llm.invalid/v1") == (True, "")
        assert url_guard.validate_llm_base_url("https://my-custom-llm.invalid/v2") == (True, "")
        assert mock_dns.call_count == 1

        url_guard._invalidate_host_cache("https://my-custom-llm.invalid/v1")
        assert url_guard.validate_llm_base_url("https://my-custom-llm.invalid/v1") == (True, "")
        assert mock_dns.call_count == 2

    # Mixed public + private -> blocked
    url_guard.clear_dns_cache()
    with patch(
        "galgame2voice.security.url_guard.socket.getaddrinfo",
        return_value=[_addrinfo("93.184.216.34"), _addrinfo("10.0.0.5")],
    ) as mock_dns:
        ok, reason = url_guard.validate_llm_base_url("https://mixed.my-custom-llm.invalid/v1")
        assert ok is False
        assert reason
        # Cached negative result
        assert url_guard.validate_llm_base_url("https://mixed.my-custom-llm.invalid/v1")[0] is False
        assert mock_dns.call_count == 1

    # Transient gaierror -> allowed and NOT cached
    url_guard.clear_dns_cache()
    with patch(
        "galgame2voice.security.url_guard.socket.getaddrinfo",
        side_effect=socket.gaierror("temporary failure"),
    ) as mock_dns:
        assert url_guard.validate_llm_base_url("https://unresolvable.my-custom-llm.invalid/v1") == (True, "")
        assert url_guard.validate_llm_base_url("https://unresolvable.my-custom-llm.invalid/v1") == (True, "")
        assert mock_dns.call_count == 2


def test_resolve_host_cache_ttl_expiration():
    importlib.reload(url_guard)
    with (
        patch("galgame2voice.security.url_guard.time.monotonic", side_effect=[100.0, 110.0, 200.0]),
        patch(
            "galgame2voice.security.url_guard.socket.getaddrinfo",
            return_value=[_addrinfo("93.184.216.34")],
        ) as mock_dns,
    ):
        assert url_guard.validate_llm_base_url("https://ttl.my-custom-llm.invalid/v1") == (True, "")
        assert url_guard.validate_llm_base_url("https://ttl.my-custom-llm.invalid/v1") == (True, "")
        assert mock_dns.call_count == 1
        assert url_guard.validate_llm_base_url("https://ttl.my-custom-llm.invalid/v1") == (True, "")
        assert mock_dns.call_count == 2


def test_validate_local_service_url():
    assert url_guard.validate_local_service_url("http://127.0.0.1:9880") == (True, "")
    assert url_guard.validate_local_service_url("http://192.168.1.50:9880") == (True, "")
    assert url_guard.validate_local_service_url("file:///etc/passwd")[0] is False
    assert url_guard.validate_local_service_url("http://user:pass@127.0.0.1:9880")[0] is False


@pytest.mark.asyncio
async def test_assert_llm_url_safe():
    importlib.reload(url_guard)
    with patch(
        "galgame2voice.security.url_guard.socket.getaddrinfo",
        return_value=[_addrinfo("169.254.169.254")],
    ):
        with pytest.raises(PermissionError, match="SSRF"):
            await url_guard.assert_llm_url_safe("https://rebind.my-custom-llm.invalid/v1")

    with patch(
        "galgame2voice.security.url_guard.socket.getaddrinfo",
        return_value=[_addrinfo("93.184.216.34")],
    ):
        await url_guard.assert_llm_url_safe("https://safe.my-custom-llm.invalid/v1")
