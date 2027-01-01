"""SSRF guard for admin-configured outbound URLs (HARD-09, OWASP A10:2021).

Workspace admins can point SCF at BYOK embedder/reranker/MCP/OAuth endpoints.
Without validation such a URL can target the cloud metadata service
(``169.254.169.254``), loopback services, or internal RFC1918 hosts — turning a
config field into an internal port scanner or credential exfiltrator.

:func:`assert_safe_url` is the single guard. It is applied at the API/service
layer and *injected* into the leaf HTTP clients (``scf_knowledge`` embeddings
take an optional ``url_validator`` callable) so the pure packages never import
``scf_api``. The reranker has its own check, in ``scf_knowledge.reranker``.

This guard is defense-in-depth: the compose/helm network segmentation remains
the primary control (see ``docs/self-hosting/security.md``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from collections.abc import Iterable
from urllib.parse import urlsplit

import httpx

__all__ = [
    "AsyncSsrfPinnedTransport",
    "HostNotFoundError",
    "SsrfBlockedError",
    "SsrfPinnedTransport",
    "approved_address",
    "assert_safe_url",
    "is_public_host",
]

#: Cloud metadata endpoints are always rejected, even with ``allow_private``.
_METADATA_HOSTS: frozenset[str] = frozenset({"169.254.169.254", "metadata.google.internal"})
#: Metadata addresses, refused even when a name resolves to them; the AWS IPv6
#: endpoint sits in ``fd00::/8``, which ``allow_private`` would otherwise admit.
_METADATA_IPS: frozenset[ipaddress.IPv4Address | ipaddress.IPv6Address] = frozenset(
    {ipaddress.ip_address("169.254.169.254"), ipaddress.ip_address("fd00:ec2::254")}
)

_DEFAULT_SCHEMES: frozenset[str] = frozenset({"https", "http"})


class SsrfBlockedError(ValueError):
    """Raised when an outbound URL targets a non-public / disallowed host."""


class HostNotFoundError(SsrfBlockedError):
    """Raised when the host has no address, now."""


def _classify_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> str | None:
    """Return a human-readable rejection reason for ``ip``, or ``None`` if global.

    ``is_global`` alone would accept some special ranges on old stdlibs, so the
    specific checks are spelled out (loopback, private, link-local, ULA,
    unspecified, multicast, reserved).
    """
    if ip in _METADATA_IPS:
        return "cloud metadata address"
    if ip.is_loopback:
        return "loopback address"
    if ip.is_link_local:
        return "link-local address (cloud metadata range)"
    # Before ``is_private``: 0.0.0.0 and :: also report private, and reach local listeners.
    if ip.is_unspecified:
        return "unspecified address (0.0.0.0/::)"
    if ip.is_private:
        # Covers RFC1918 (IPv4) and ULA fc00::/7 (IPv6).
        return "private-range address"
    if ip.is_multicast:
        return "multicast address"
    if ip.is_reserved:
        return "reserved address"
    if not ip.is_global:
        return "non-global address"
    return None


def _resolve(host: str) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve ``host`` to every A/AAAA answer; fail closed on resolver errors."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return [literal]
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise HostNotFoundError(f"outbound host {host!r} did not resolve: {exc}") from exc
    ips: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            ips.append(ipaddress.ip_address(info[4][0]))
        except ValueError:  # pragma: no cover - non-IP sockaddr families
            continue
    if not ips:
        raise HostNotFoundError(f"outbound host {host!r} resolved to no usable address")
    return ips


def is_public_host(host: str) -> bool:
    """True iff ``host`` resolves *only* to global-scope IPs.

    No loopback, RFC1918/ULA, link-local (incl. ``169.254.169.254``),
    unspecified (``0.0.0.0``/``::``), multicast, or reserved answers. A host
    that fails to resolve is treated as non-public (fail closed).
    """
    if host.strip().lower() in _METADATA_HOSTS:
        return False
    try:
        ips = _resolve(host)
    except SsrfBlockedError:
        return False
    return all(_classify_ip(ip) is None for ip in ips)


def approved_address(
    url: str,
    *,
    allow_private: bool = False,
    allowlist: Iterable[str] = (),
    schemes: frozenset[str] = _DEFAULT_SCHEMES,
) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Validate ``url`` like :func:`assert_safe_url`; return the address to connect to.

    Connect to the returned address, never the name again: a second lookup can
    answer differently (DNS rebinding). ``None`` means the host is allowlisted by
    name and is not checked or pinned.
    """
    split = urlsplit(url)
    scheme = split.scheme.lower()
    if scheme not in schemes:
        raise SsrfBlockedError(
            f"outbound URL {url!r} uses disallowed scheme {scheme!r} (allowed: {sorted(schemes)})"
        )
    host = (split.hostname or "").strip().lower()
    if not host:
        raise SsrfBlockedError(f"outbound URL {url!r} has no host")
    if host in _METADATA_HOSTS:
        raise SsrfBlockedError(f"outbound URL {url!r} targets the cloud metadata service")
    if host in {h.strip().lower() for h in allowlist}:
        return None
    ips = _resolve(host)
    for ip in ips:
        reason = _classify_ip(ip)
        if reason is None:
            continue
        if allow_private and reason == "private-range address":
            continue
        raise SsrfBlockedError(f"outbound URL {url!r} resolves to {ip} ({reason})")
    return ips[0]


def assert_safe_url(
    url: str,
    *,
    allow_private: bool = False,
    allowlist: Iterable[str] = (),
    schemes: frozenset[str] = _DEFAULT_SCHEMES,
) -> str:
    """Validate an outbound ``url``; return it unchanged or raise.

    * Only ``schemes`` (default http/https) are permitted — never ``file://``.
    * The host must resolve exclusively to public IPs, unless it is named in
      ``allowlist`` (exact hostname match, case-insensitive) or
      ``allow_private`` is set.
    * ``allow_private`` (dev / intentionally-internal deployments) still rejects
      loopback, link-local, unspecified and cloud metadata addresses — an
      operator opts in to *their* private network, never to ``169.254.169.254``.

    This only checks: a client that then sends to ``url`` resolves the name again.
    Send through :class:`SsrfPinnedTransport` so the request uses the checked address.

    Raises :class:`SsrfBlockedError` with the reason on any rejection.
    """
    approved_address(url, allow_private=allow_private, allowlist=allowlist, schemes=schemes)
    return url


class _Pinned:
    """Checks a request and points it at the approved address."""

    _allow_private: bool
    _allowlist: tuple[str, ...]

    def pin(self, request: httpx.Request) -> None:
        ip = approved_address(
            str(request.url), allow_private=self._allow_private, allowlist=self._allowlist
        )
        if ip is not None:
            request.extensions = {**request.extensions, "sni_hostname": request.url.host}
            request.url = request.url.copy_with(host=str(ip))


class SsrfPinnedTransport(_Pinned, httpx.BaseTransport):
    """An httpx transport that checks every request and connects to the approved address.

    The URL's host is replaced by the address :func:`approved_address` returned;
    the ``Host`` header keeps the name and TLS sends it as SNI and verifies the
    certificate against it. Redirects are checked too, since each is a request.
    """

    def __init__(
        self,
        *,
        allow_private: bool = False,
        allowlist: Iterable[str] = (),
        inner: httpx.BaseTransport | None = None,
    ) -> None:
        self._allow_private = allow_private
        self._allowlist = tuple(allowlist)
        self._inner = inner or httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.pin(request)
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


class AsyncSsrfPinnedTransport(_Pinned, httpx.AsyncBaseTransport):
    """:class:`SsrfPinnedTransport` for an ``httpx.AsyncClient``."""

    def __init__(
        self,
        *,
        allow_private: bool = False,
        allowlist: Iterable[str] = (),
        inner: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._allow_private = allow_private
        self._allowlist = tuple(allowlist)
        self._inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await asyncio.to_thread(self.pin, request)  # looking a name up blocks
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()
