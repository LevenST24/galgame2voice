"""Translate local bind addresses into usable browser targets."""

import ipaddress
import socket

# connect() on a UDP socket only chooses the outgoing interface; no packet is sent.
_ROUTE_PROBE_TARGET = ("10.255.255.255", 1)
_MAX_LAN_URLS = 3
# Clash/Mihomo and sing-box put their TUN adapter in this benchmarking range; no Wi-Fi uses it.
_PROXY_TUN_NET = ipaddress.IPv4Network("198.18.0.0/15")


def browser_hosts(bind_host: str) -> tuple[str, str]:
    """Return the socket host and its URL-safe representation."""
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(bind_host, bind_host)
    return host, f"[{host}]" if ":" in host else host


def _usable_ipv4(address: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(address)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip in _PROXY_TUN_NET)


def _detect_lan_ipv4() -> list[str]:
    found: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(_ROUTE_PROBE_TARGET)
            found.append(probe.getsockname()[0])
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET, socket.SOCK_STREAM):
            found.append(str(info[4][0]))
    except Exception:
        pass
    return [address for address in dict.fromkeys(found) if _usable_ipv4(address)][:_MAX_LAN_URLS]


def lan_urls(bind_host: str, port: int) -> list[str]:
    """Addresses another device on the same network can open, or [] when there are none."""
    host = str(bind_host or "").strip()
    if host.lower() == "localhost":
        return []
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return [f"http://{host}:{port}/"] if host else []
    if ip.is_loopback:
        return []
    if not ip.is_unspecified:
        _, display_host = browser_hosts(host)
        return [f"http://{display_host}:{port}/"]
    if ip.version == 6:
        # "::" is IPv6-only on Windows, so an IPv4 address may not reach it.
        return []
    return [f"http://{address}:{port}/" for address in _detect_lan_ipv4()]
