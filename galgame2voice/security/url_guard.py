"""
SSRF guard for user-supplied LLM provider base URLs.

Only applies to LLM provider endpoints — NOT to the local GPT-SoVITS
inference server, whose default address (http://127.0.0.1:9880) is a
legitimate private endpoint.

Policy:
- Scheme must be http/https; known official provider hosts must use https.
- When `allow_private` is disabled (default), the resolved IPs may not be
  loopback/private/link-local/reserved/multicast or otherwise non-global
  (blocks 127.0.0.0/8, 10/8, 172.16/12, 192.168/16, 169.254/16 including
  cloud metadata, 100.64/10 CGNAT such as Tailscale, ::1, fd00::/8 ULA, the
  NAT64 prefix 64:ff9b::/96 inside the reserved ::/8, etc.). Proxy TUN Fake-IP
  ranges (198.18.0.0/15 and fc00::/18) are exempted so Clash/Mihomo/sing-box
  TUN users can reach public endpoints without disabling SSRF checks.
- When `allow_private` is enabled the address is trusted as-is (operator
  explicitly runs a local Ollama/vLLM or a LAN relay).
"""
from __future__ import annotations

import collections
import ipaddress
import re
import socket
import threading
import time
from typing import Optional, Tuple
from urllib.parse import urlparse

# Hosts operated by the seeded official provider presets. These are forced
# to https so a typo'd http URL can't silently downgrade transport security.
OFFICIAL_LLM_HOSTS = {
    "api.openai.com",
    "api.deepseek.com",
    "api.anthropic.com",
    "api.x.ai",
    "open.bigmodel.cn",
    "dashscope.aliyuncs.com",
    "generativelanguage.googleapis.com",
    "api.siliconflow.cn",
    "api.moonshot.cn",
}

_PRIVATE_REASONS = (
    "目标地址解析到环回/私网/链路本地/保留网段（含云元数据地址 169.254.169.254）。"
    "如确需连接本地或局域网模型服务，或正在使用代理软件的 TUN 模式，"
    "请在「设置中心 → 对话模型」勾选「允许连接本机或局域网的模型服务」。"
)

# Proxy TUN Fake-IP pools (Clash/Mihomo/sing-box default IPv4 & sing-box default IPv6).
_PROXY_FAKE_IP_NETWORKS = (
    ipaddress.ip_network("198.18.0.0/15"),
    ipaddress.ip_network("fc00::/18"),
)


def _is_blocked_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(addr, ipaddress.IPv6Address):
        for embedded in (addr.ipv4_mapped, addr.sixtofour):
            if embedded is not None and _is_blocked_ip(embedded):
                return True
        if addr.teredo is not None:
            for teredo_ip in addr.teredo:
                if _is_blocked_ip(teredo_ip):
                    return True
    if any(addr.version == net.version and addr in net for net in _PROXY_FAKE_IP_NETWORKS):
        return False
    return (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_multicast
        or addr.is_unspecified
        or not addr.is_global
    )


_DNS_CACHE_LOCK = threading.Lock()
_DNS_CACHE: collections.OrderedDict[tuple[str, int], tuple[float, bool, str]] = collections.OrderedDict()
_DNS_CACHE_TTL_SECONDS = 60.0
_DNS_CACHE_MAXSIZE = 256


def clear_dns_cache() -> None:
    """Flushes the internal DNS resolution cache (useful for testing and network reconfiguration)."""
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.clear()


def _resolve_host(host: str, port: int) -> Tuple[bool, str]:
    norm_host = host.lower().strip()
    key = (norm_host, port)
    now = time.monotonic()

    with _DNS_CACHE_LOCK:
        cached = _DNS_CACHE.get(key)
        if cached is not None:
            expire_at, ok, reason = cached
            if now < expire_at:
                _DNS_CACHE.move_to_end(key)
                return ok, reason
            else:
                _DNS_CACHE.pop(key, None)

    try:
        infos = socket.getaddrinfo(norm_host, port, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, OSError):
        # A host that doesn't resolve cannot be connected to at all, so it
        # poses no SSRF risk; let normal connection-time error handling deal
        # with it instead of blocking configuration.
        # Do not cache transient resolution failures.
        return True, ""
    if not infos:
        return True, ""

    for info in infos:
        raw_ip = str(info[4][0]).split("%")[0]
        try:
            addr = ipaddress.ip_address(raw_ip)
        except ValueError:
            continue
        if _is_blocked_ip(addr):
            res = (False, _PRIVATE_REASONS)
            with _DNS_CACHE_LOCK:
                if len(_DNS_CACHE) >= _DNS_CACHE_MAXSIZE:
                    _DNS_CACHE.popitem(last=False)
                _DNS_CACHE[key] = (now + _DNS_CACHE_TTL_SECONDS, res[0], res[1])
            return res

    res = (True, "")
    with _DNS_CACHE_LOCK:
        if len(_DNS_CACHE) >= _DNS_CACHE_MAXSIZE:
            _DNS_CACHE.popitem(last=False)
        _DNS_CACHE[key] = (now + _DNS_CACHE_TTL_SECONDS, res[0], res[1])
    return res


_resolve_host.cache_clear = clear_dns_cache  # type: ignore[attr-defined]


def validate_llm_base_url(url: Optional[str], allow_private: bool = False) -> Tuple[bool, str]:
    """
    Validates an LLM provider base URL. Returns (ok, reason).
    Blocking network calls (DNS) must run via asyncio.to_thread by the caller.
    """
    if not url or not str(url).strip():
        return False, "接口地址不能为空"
    candidate = str(url).strip()

    for ch in candidate:
        if ch == "\u3000" or ch.isalnum() and "\uff00" <= ch <= "\uffef":
            # A full-width digit, letter or space is not punctuation; name it for what it is.
            shown = "全角空格" if ch == "\u3000" else f"全角字符「{ch}」"
            return False, f"接口地址里有{shown}，请切换到半角（英文）输入后重新输入"
        if "\u3000" <= ch <= "\u303f" or "\uff00" <= ch <= "\uffef":
            return False, f"接口地址里有中文标点「{ch}」，请切换到英文输入法后重新输入"

    try:
        parsed = urlparse(candidate)
        scheme = parsed.scheme
        username = parsed.username
        password = parsed.password
        host = parsed.hostname
        raw_port = parsed.port
    except ValueError:
        return False, "接口地址格式或端口无效"

    if scheme not in ("http", "https"):
        return False, "接口地址仅支持 http/https 协议"
    if username or password:
        return False, "接口地址不应包含用户名/密码"
    if not host:
        return False, "接口地址缺少主机名"

    port = raw_port or (443 if scheme == "https" else 80)

    if host.lower() in OFFICIAL_LLM_HOSTS and scheme != "https":
        return False, "官方提供商接口必须使用 https"

    if allow_private:
        return True, ""

    # IP literal short-circuit avoids DNS for the common SSRF payloads
    clean_host = host.split("%")[0]
    try:
        addr = ipaddress.ip_address(clean_host)
    except ValueError:
        if "%" in host:
            return False, "接口地址主机名格式无效"
        return _resolve_host(host, port)
    if _is_blocked_ip(addr):
        return False, _PRIVATE_REASONS
    return True, ""


# Docker service names may use underscores, so allow them alongside DNS letters, digits and hyphens.
_SERVICE_HOST_LABEL = re.compile(r"[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,61}[A-Za-z0-9_])?")


def validate_local_service_url(url: Optional[str]) -> Tuple[bool, str]:
    """Validates a local/LAN service URL (e.g. the GPT-SoVITS inference server).

    Allows private/loopback hosts (the service legitimately lives on the LAN),
    but rejects non-http(s) schemes (file://, gopher://, ...), embedded
    credentials, and URLs without a hostname. No DNS resolution is performed.
    Also rejects typos that urlparse tolerates, such as a comma instead of the
    port colon, a stray space, or port 0, which would otherwise be saved as a
    "remote" engine the app can neither reach nor start.
    Returns (ok, reason).
    """
    ok, reason = validate_llm_base_url(url, allow_private=True)
    if not ok:
        return ok, reason
    candidate = str(url).strip()
    if any(ch.isspace() for ch in candidate):
        return False, "接口地址中间不能有空格"
    parsed = urlparse(candidate)
    if parsed.port == 0:
        return False, "端口需在 1 到 65535 之间"
    if not _is_valid_service_host(parsed.hostname or ""):
        return False, "接口地址主机名格式无效（主机名和端口之间要用英文冒号）"
    return True, ""


def _is_valid_service_host(host: str) -> bool:
    try:
        ipaddress.ip_address(host.split("%")[0])
        return True
    except ValueError:
        pass
    name = host[:-1] if host.endswith(".") else host
    return 0 < len(name) <= 253 and all(_SERVICE_HOST_LABEL.fullmatch(label) for label in name.split("."))


def _invalidate_host_cache(url: Optional[str]) -> None:
    """Evicts cached DNS entry for the URL's (host, port) so pre-request checks re-resolve DNS."""
    if not url:
        return
    try:
        parsed = urlparse(str(url).strip())
        host = parsed.hostname
        if not host:
            return
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        return
    key = (host.lower().strip(), port)
    with _DNS_CACHE_LOCK:
        _DNS_CACHE.pop(key, None)


async def assert_llm_url_safe(url: str, allow_private: bool = False) -> None:
    """
    Re-resolve and validate the target before an outbound LLM or STT request.

    This detects a change visible at validation time; it does not pin the
    address used by the transport or a proxy, so DNS rebinding remains possible.
    """
    import asyncio
    _invalidate_host_cache(url)
    ok, reason = await asyncio.to_thread(validate_llm_base_url, url, allow_private)
    if not ok:
        raise PermissionError(f"SSRF/DNS-Rebinding 阻止: {reason}")


__all__ = [
    "validate_llm_base_url",
    "validate_local_service_url",
    "assert_llm_url_safe",
    "OFFICIAL_LLM_HOSTS",
    "clear_dns_cache",
]
