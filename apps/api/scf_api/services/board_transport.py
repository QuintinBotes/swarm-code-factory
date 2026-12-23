"""How SCF reaches a connected board or GitLab server: only at an address the deployment allows."""

from __future__ import annotations

import httpx

from scf_api.security.ssrf import (
    AsyncSsrfPinnedTransport,
    HostNotFoundError,
    SsrfBlockedError,
    SsrfPinnedTransport,
    approved_address,
    assert_safe_url,
)
from scf_api.services.drives import NOT_PUBLIC, check_address
from scf_api.settings import Settings, get_settings
from scf_integrations.code_hosts.gitlab import GitLabError
from scf_integrations.errors import GitHubError, IntegrationError
from scf_integrations.pm.errors import ProviderError

__all__ = [
    "board_transport",
    "check_board_address",
    "gitlab_git_address",
    "gitlab_transport",
    "tracker_transport",
]


def check_board_address(url: str, settings: Settings) -> None:
    """Raise ``ValueError`` for an address that a board can't be connected at."""
    check_address(url, settings)
    host = httpx.URL(url).host
    try:
        assert_safe_url(
            url, allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
        )
    except HostNotFoundError as exc:
        raise ValueError(f"{host} could not be found") from exc
    except SsrfBlockedError as exc:
        raise ValueError(f"{host} {NOT_PUBLIC}") from exc


def _explained(
    exc: SsrfBlockedError, request: httpx.Request, error: type[IntegrationError]
) -> Exception:
    """``exc`` as the board's clients raise it: a name that isn't found is worth another try."""
    host = request.url.host
    if isinstance(exc, HostNotFoundError):
        return httpx.ConnectError(f"{host} could not be found", request=request)
    return error(f"{host} {NOT_PUBLIC}")


class _BoardTransport(AsyncSsrfPinnedTransport):
    def pin(self, request: httpx.Request) -> None:
        try:
            super().pin(request)
        except SsrfBlockedError as exc:
            raise _explained(exc, request, ProviderError) from exc


class _TrackerTransport(SsrfPinnedTransport):
    error: type[IntegrationError] = GitHubError

    def pin(self, request: httpx.Request) -> None:
        try:
            super().pin(request)
        except SsrfBlockedError as exc:
            raise _explained(exc, request, self.error) from exc


class _GitLabTransport(_TrackerTransport):
    error = GitLabError


def board_transport() -> httpx.AsyncBaseTransport:
    """For the clients of :mod:`scf_integrations.pm`."""
    settings = get_settings()
    return _BoardTransport(
        allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
    )


def tracker_transport() -> httpx.BaseTransport:
    """For a ``GitHubClient`` at the address of a GitHub Issues connection."""
    settings = get_settings()
    return _TrackerTransport(
        allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
    )


def gitlab_transport() -> httpx.BaseTransport:
    """For the API of a connected GitLab project's server."""
    settings = get_settings()
    return _GitLabTransport(
        allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
    )


def gitlab_git_address(url: str) -> str | None:
    """The checked address git connects to for ``url``; ``None`` for a host allowed by name."""
    settings = get_settings()
    try:
        ip = approved_address(
            url, allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
        )
    except SsrfBlockedError as exc:
        raise _explained(exc, httpx.Request("GET", url), GitLabError) from exc
    return None if ip is None else str(ip)
