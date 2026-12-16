"""Validation and DNS-pinned HTTP client for workspace-supplied provider base URLs."""

from __future__ import annotations

import ipaddress
import socket
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx


def _is_disallowed_ip(raw_addr: str) -> bool:
    """Return True if the IP is loopback, private, link-local, metadata, unspecified, or non-global."""
    # Strip IPv6 zone ID if present (e.g., fe80::1%eth0)
    cleaned = raw_addr.split("%", 1)[0]
    ip = ipaddress.ip_address(cleaned)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    if str(ip) == "169.254.169.254":
        return True
    return bool(
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def validate_provider_base_url(url: str, *, allow_private: bool) -> list[str]:
    """Raise ValueError for unsafe base URLs and return resolved public IPs when enforced.

    When allow_private is False, resolves the hostname once, validates every returned
    address, and returns the validated IP strings so callers can pin the connection.
    """
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("base_url must be an absolute http(s) URL")
    if parts.username or parts.password:
        raise ValueError("base_url must not contain credentials")
    if allow_private:
        return []
    if parts.scheme != "https":
        raise ValueError("base_url must use https")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        raise ValueError("base_url host could not be resolved") from exc
    resolved: list[str] = []
    for info in infos:
        addr = info[4][0]
        if _is_disallowed_ip(addr):
            raise ValueError("base_url must not point to a private or local address")
        if addr not in resolved:
            resolved.append(addr)
    if not resolved:
        raise ValueError("base_url host could not be resolved")
    return resolved


class _PinnedNetworkBackend(httpcore.AsyncNetworkBackend):
    """Connects TCP to a pre-validated IP while preserving the original hostname for TLS SNI."""

    def __init__(self, inner: httpcore.AsyncNetworkBackend, hostname: str, pinned_ip: str) -> None:
        self._inner = inner
        self._hostname = hostname
        self._pinned_ip = pinned_ip

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        target = self._pinned_ip if host == self._hostname else host
        return await self._inner.connect_tcp(
            target,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        return await self._inner.connect_unix_socket(path, timeout=timeout, socket_options=socket_options)

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def build_safe_async_client(url: str, *, allow_private: bool, timeout: float = 25.0) -> httpx.AsyncClient:
    """Validate URL at connect time, pin resolved IP, and disable automatic redirects."""
    pinned_ips = validate_provider_base_url(url, allow_private=allow_private)
    transport = httpx.AsyncHTTPTransport()
    if pinned_ips:
        hostname = urlsplit(url).hostname or ""
        pool = getattr(transport, "_pool", None)
        if pool is None or not hasattr(pool, "_network_backend"):
            raise ValueError("DNS pinning backend unavailable on HTTPX transport; refusing unpinned provider connection")
        pool._network_backend = _PinnedNetworkBackend(pool._network_backend, hostname, pinned_ips[0])
    return httpx.AsyncClient(timeout=timeout, follow_redirects=False, transport=transport)
