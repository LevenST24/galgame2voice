"""
Proxy, SSL context, and URL classification helpers for ``http_client``.
"""

import functools
import ipaddress
import logging
import ssl
import sys
import time
import urllib.request
from typing import Any
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("galgame2voice.utils.http_client")

PROXY_ENV_HINT = (
    "Check NO_PROXY/HTTP_PROXY/HTTPS_PROXY for malformed entries such as the "
    "bracketed IPv6 literal '[::1]'."
)

_PROXY_BYPASS_NETWORKS = tuple(
    ipaddress.ip_network(cidr)
    for cidr in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "::1/128",
        "fe80::/10",
        "fd00::/8",
    )
)

_ORIG_GETPROXIES = urllib.request.getproxies
_ORIG_GETPROXIES_REGISTRY = getattr(urllib.request, "getproxies_registry", None)
_ORIG_GETPROXIES_MACOSX = getattr(urllib.request, "getproxies_macosx_sysconf", None)
_SYSTEM_PROXY_CACHE_TTL: float = 2.0
_system_proxy_cache: tuple[float, Any, dict[str, str]] | None = None


def _hc_module() -> Any | None:
    return sys.modules.get("galgame2voice.utils.http_client")


def _hc_attr(name: str, default: Any) -> Any:
    mod = _hc_module()
    return getattr(mod, name, default) if mod is not None else default


def _normalize_env_proxy(raw_proxy: str) -> str:
    return f"socks5://{raw_proxy[8:]}" if raw_proxy.lower().startswith("socks://") else raw_proxy


def _safe_env_mounts(kwargs: dict[str, Any]) -> dict[str, httpx.AsyncHTTPTransport | None]:
    verify = kwargs.get("verify", _shared_ssl_context(True))
    transport_kwargs: dict[str, Any] = {"verify": verify}
    if "limits" in kwargs:
        transport_kwargs["limits"] = kwargs["limits"]
    mounts: dict[str, httpx.AsyncHTTPTransport | None] = {}
    for pattern, raw_proxy in httpx._utils.get_environment_proxies().items():
        if raw_proxy is None:
            mounts[pattern] = None
            continue
        url = _normalize_env_proxy(raw_proxy)
        try:
            mounts[pattern] = httpx.AsyncHTTPTransport(proxy=url, **transport_kwargs)
        except (httpx.InvalidURL, ValueError):
            logger.warning("Ignoring unsupported environment proxy %s=%s", pattern, raw_proxy)
    return mounts


def _build_with_fallback(factory: Any, kwargs: dict) -> Any:
    """Builds a client, retrying with environment proxies off if that is the blocker."""
    try:
        return factory(**kwargs)
    except httpx.InvalidURL as exc:
        if kwargs.get("trust_env") is False:
            # The caller already asked to ignore the environment, so there is
            # nothing to fall back to: surface the real failure.
            raise
        logger.warning(
            "Unusable HTTP proxy configuration in the environment (%s); "
            "continuing with proxy environment variables ignored. %s",
            exc,
            PROXY_ENV_HINT,
        )
        retry_kwargs = dict(kwargs)
        retry_kwargs["trust_env"] = False
        return factory(**retry_kwargs)
    except ValueError as exc:
        if (
            kwargs.get("trust_env") is False
            or "proxy" in kwargs
            or "mounts" in kwargs
            or "proxy" not in str(exc).lower()
        ):
            raise
        retry_kwargs = dict(kwargs)
        retry_kwargs["trust_env"] = False
        mounts = _safe_env_mounts(kwargs)
        if mounts:
            retry_kwargs["mounts"] = mounts
        try:
            return factory(**retry_kwargs)
        except httpx.InvalidURL:
            retry_kwargs.pop("mounts", None)
            return factory(**retry_kwargs)


@functools.cache
def _shared_ssl_context(trust_env: bool) -> ssl.SSLContext:
    """
    The CA-loaded SSL context that every client built here shares.

    httpx loads the CA bundle again for every client, once per transport: the
    default one plus one for each proxy in the environment (HTTP_PROXY,
    HTTPS_PROXY, ALL_PROXY). With OpenSSL 3.0, which python.org's Windows builds
    and so the portable package ship, one load measured about 0.2 s of work that
    blocks the event loop, and a client is built for every chat request.
    httpcore sets ALPN on the context per connection; that is the same value
    for every client here, because none of them enables HTTP/2.
    """
    return httpx.create_ssl_context(trust_env=trust_env)


def _async_client_with_shared_ssl(**kwargs: Any) -> httpx.AsyncClient:
    kwargs.setdefault("verify", _shared_ssl_context(kwargs.get("trust_env", True)))
    return httpx.AsyncClient(**kwargs)


def is_local_or_lan_url(url: str) -> bool:
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host == "localhost" or host.endswith((".localhost", ".local")):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr.version == net.version and addr in net for net in _PROXY_BYPASS_NETWORKS)


def environment_proxy_for(url: str | httpx.URL) -> str | None:
    """Returns the ambient/system proxy a ``trust_env=True`` client built here routes ``url`` through, if any."""
    try:
        target = httpx.URL(url)
        patterns: list[tuple[httpx._utils.URLPattern, str | None]] = []
        for key, raw_proxy in httpx._utils.get_environment_proxies().items():
            pattern = httpx._utils.URLPattern(key)
            if raw_proxy is None:
                patterns.append((pattern, None))
                continue
            normalized = _normalize_env_proxy(raw_proxy)
            try:
                httpx.Proxy(url=normalized)
            except ValueError:
                continue
            patterns.append((pattern, normalized))
        patterns.sort(key=lambda item: item[0])
    except Exception:
        return None
    return next((proxy for pattern, proxy in patterns if pattern.matches(target)), None)


def _get_os_system_proxies() -> dict[str, str]:
    """Reads OS system proxies (Windows Registry / macOS sysconf), caching only the unpatched OS call."""
    global _system_proxy_cache
    urllib_mod = _hc_attr("urllib", urllib)
    getter = getattr(urllib_mod.request, "getproxies_registry", None)
    orig = _hc_attr("_ORIG_GETPROXIES_REGISTRY", _ORIG_GETPROXIES_REGISTRY)
    if getter is None:
        getter = getattr(urllib_mod.request, "getproxies_macosx_sysconf", None)
        orig = _hc_attr("_ORIG_GETPROXIES_MACOSX", _ORIG_GETPROXIES_MACOSX)
    if getter is None:
        return {}
    if getter is not orig:
        return getter()
    time_mod = _hc_attr("time", time)
    now = time_mod.monotonic()
    cached = _hc_attr("_system_proxy_cache", _system_proxy_cache)
    if cached is not None and cached[1] is getter and now < cached[0]:
        return cached[2]
    proxies = getter()
    new_cache = (now + _SYSTEM_PROXY_CACHE_TTL, getter, proxies)
    _system_proxy_cache = new_cache
    mod = _hc_module()
    if mod is not None:
        mod._system_proxy_cache = new_cache
    return proxies


def _current_proxy_key() -> tuple[tuple[str, str], ...]:
    """Snapshots the active ambient/system proxy settings so proxy toggles get a fresh pool."""
    try:
        urllib_mod = _hc_attr("urllib", urllib)
        orig_getproxies = _hc_attr("_ORIG_GETPROXIES", _ORIG_GETPROXIES)
        if urllib_mod.request.getproxies is not orig_getproxies:
            proxies = urllib_mod.request.getproxies()
        else:
            get_os = _hc_attr("_get_os_system_proxies", _get_os_system_proxies)
            proxies = urllib_mod.request.getproxies_environment() or get_os()
    except Exception:
        return ()
    return tuple(sorted((str(k).lower(), str(v)) for k, v in proxies.items()))


def proxy_environment_is_usable() -> bool:
    """
    Returns True when a client can be built from the ambient proxy environment.

    Used by diagnostics/doctor output; it never raises.
    """
    try:
        probe = httpx.Client()
    except Exception:
        return False
    try:
        probe.close()
    except Exception:
        pass
    return True
