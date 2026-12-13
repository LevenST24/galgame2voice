"""A proxy's TUN adapter (Clash/Mihomo, sing-box: 198.18.0.0/15) is not an address a phone can open."""

from tests.test_launcher_lan_address import _mock_network
from scripts.launcher_address import lan_urls


def test_proxy_tun_address_is_not_offered_to_the_phone(monkeypatch):
    # With TUN mode on, the default route (and so the route probe) goes through the proxy adapter.
    _mock_network(monkeypatch, route_ip="198.18.0.1", host_ips=["198.18.0.1", "192.168.1.23"])
    urls = lan_urls("0.0.0.0", 8080)
    assert "http://192.168.1.23:8080/" in urls
    assert urls == ["http://192.168.1.23:8080/"]
