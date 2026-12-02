"""LAN addresses the launcher prints so a phone on the same Wi-Fi can open the app."""

import socket

import pytest

from scripts import launcher_address
from scripts.launcher_address import lan_urls


class FakeProbe:
    def __init__(self, address=None, error=None):
        self.address = address
        self.error = error
        self.target = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def connect(self, target):
        self.target = target
        if self.error:
            raise self.error

    def getsockname(self):
        return (self.address, 50000)


def _mock_network(monkeypatch, route_ip=None, route_error=None, host_ips=(), host_error=None):
    probes = []

    def fake_socket(family, kind):
        assert (family, kind) == (socket.AF_INET, socket.SOCK_DGRAM)
        probe = FakeProbe(route_ip, route_error)
        probes.append(probe)
        return probe

    def fake_getaddrinfo(host, port, family=0, *args, **kwargs):
        if host_error:
            raise host_error
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0)) for ip in host_ips]

    monkeypatch.setattr(launcher_address.socket, "socket", fake_socket)
    monkeypatch.setattr(launcher_address.socket, "gethostname", lambda: "player-pc")
    monkeypatch.setattr(launcher_address.socket, "getaddrinfo", fake_getaddrinfo)
    return probes


def test_all_interfaces_bind_lists_the_pc_lan_address(monkeypatch):
    probes = _mock_network(monkeypatch, route_ip="192.168.1.23")
    assert lan_urls("0.0.0.0", 18932) == ["http://192.168.1.23:18932/"]
    # connect() on a UDP socket only picks a route; it sends nothing.
    assert probes[0].target[0] == "10.255.255.255"


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "::1", " 127.0.0.1 "])
def test_loopback_bind_prints_no_lan_address(monkeypatch, host):
    _mock_network(monkeypatch, route_ip="192.168.1.23", host_ips=["192.168.1.23"])
    assert lan_urls(host, 18932) == []


def test_loopback_and_link_local_addresses_are_skipped(monkeypatch):
    _mock_network(
        monkeypatch,
        route_ip="127.0.1.1",
        host_ips=["127.0.0.1", "169.254.10.20", "10.0.0.5", "10.0.0.5", "192.168.0.8"],
    )
    assert lan_urls("0.0.0.0", 8080) == ["http://10.0.0.5:8080/", "http://192.168.0.8:8080/"]


def test_route_address_comes_first_and_list_is_capped(monkeypatch):
    _mock_network(
        monkeypatch,
        route_ip="192.168.1.23",
        host_ips=["172.16.0.2", "172.16.0.3", "172.16.0.4", "172.16.0.5"],
    )
    urls = lan_urls("0.0.0.0", 8080)
    assert urls[0] == "http://192.168.1.23:8080/"
    assert len(urls) == 3


@pytest.mark.parametrize(
    "route_error,host_error",
    [(OSError("network unreachable"), OSError("no such host")), (TimeoutError(), UnicodeError())],
)
def test_detection_failure_prints_nothing_instead_of_crashing(monkeypatch, route_error, host_error):
    _mock_network(monkeypatch, route_error=route_error, host_error=host_error)
    assert lan_urls("0.0.0.0", 8080) == []


def test_hostname_lookup_still_finds_address_when_route_probe_fails(monkeypatch):
    _mock_network(monkeypatch, route_error=OSError("network unreachable"), host_ips=["192.168.3.4"])
    assert lan_urls("0.0.0.0", 8080) == ["http://192.168.3.4:8080/"]


def test_specific_lan_bind_prints_that_address_without_probing(monkeypatch):
    probes = _mock_network(monkeypatch, route_ip="10.0.0.9")
    assert lan_urls("192.168.1.50", 18932) == ["http://192.168.1.50:18932/"]
    assert probes == []


def test_ipv6_any_bind_does_not_claim_ipv4_reachability(monkeypatch):
    # "::" is IPv6-only on Windows, so an IPv4 address would not open from the phone.
    _mock_network(monkeypatch, route_ip="192.168.1.23")
    assert lan_urls("::", 18932) == []
