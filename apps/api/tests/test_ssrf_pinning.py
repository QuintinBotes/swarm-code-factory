"""#345: the outbound guard pins the address it approved, and ``allow_private`` never
admits unspecified or cloud metadata addresses.

A rebinding host answers a public address to the guard's lookup and loopback to the
lookup ``socket.create_connection`` makes when it is handed the name. The fake
``create_connection`` records the address it would connect to and refuses, so the
tests see where a request would really go, without touching the network.
"""

from __future__ import annotations

import socket
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from scf_api.security.ssrf import SsrfBlockedError, SsrfPinnedTransport, assert_safe_url
from scf_api.settings import Settings

PUBLIC = "93.184.216.34"
HOST = "rebind.example"


@pytest.fixture
def connected(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Rebinding DNS for ``HOST``; returns the addresses connections were opened to."""
    real_getaddrinfo = socket.getaddrinfo
    opened: list[str] = []

    def getaddrinfo(host: Any, port: Any, *args: Any, **kwargs: Any) -> Any:
        if host != HOST:
            return real_getaddrinfo(host, port, *args, **kwargs)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC, port or 0))]

    def create_connection(address: tuple[str, int], *args: Any, **kwargs: Any) -> Any:
        # A name reaching connect is looked up again, and the rebinding answer is loopback.
        opened.append("127.0.0.1" if address[0] == HOST else address[0])
        raise ConnectionRefusedError("test: no network")

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket, "create_connection", create_connection)
    return opened


def test_a_request_connects_only_to_the_address_the_guard_approved(
    connected: list[str],
) -> None:
    with (
        httpx.Client(transport=SsrfPinnedTransport()) as client,
        pytest.raises(httpx.ConnectError),
    ):
        client.post(f"http://{HOST}/hook", json={})
    assert connected == [PUBLIC]


def test_the_pinned_request_keeps_the_host_name_for_host_and_tls() -> None:
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    transport = SsrfPinnedTransport(inner=httpx.MockTransport(record))
    with httpx.Client(transport=transport) as client:
        client.get(f"https://{PUBLIC}/x")  # an IP literal needs no DNS here
        client.get("https://example.com/x", headers={"host": "example.com"})
    literal, named = seen
    assert literal.url.host == PUBLIC
    assert named.headers["host"] == "example.com"
    # TLS sends this as SNI and verifies the certificate against it.
    assert named.extensions["sni_hostname"] == "example.com"
    assert named.url.host != "example.com"


@pytest.mark.parametrize(
    "url",
    [
        "http://0.0.0.0:8000/",
        "http://[::]:8000/",
        "http://[fd00:ec2::254]/latest/meta-data/",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://[::ffff:127.0.0.1]/",
    ],
)
def test_allow_private_still_refuses_unspecified_loopback_and_metadata(url: str) -> None:
    with pytest.raises(SsrfBlockedError):
        assert_safe_url(url, allow_private=True)


def test_allow_private_refuses_a_name_that_resolves_to_ipv6_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *a, **k: [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00:ec2::254", 0))],
    )
    with pytest.raises(SsrfBlockedError, match="metadata"):
        assert_safe_url("http://imds.example/", allow_private=True)


@pytest.mark.parametrize("url", ["http://10.0.0.5/v1", "http://[fd12:3456::1]/v1"])
def test_allow_private_still_admits_a_private_network_address(url: str) -> None:
    assert assert_safe_url(url, allow_private=True) == url


# --------------------------------------------------------------------------- #
# Every caller that sends after the guard goes through the pinned transport    #
# --------------------------------------------------------------------------- #


def _embedder_settings() -> Settings:
    from scf_knowledge.embeddings import _expected_dimension

    return Settings(
        embedding_provider="openai-compatible",
        embedding_model="m",
        embedding_base_url=f"http://{HOST}/v1",
        embedding_dimension=_expected_dimension(),
    )


def _release_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    from scf_api.services import automation_actions

    monkeypatch.setattr(automation_actions, "get_settings", Settings)
    executor = automation_actions.release_executor(uuid.uuid4(), "alice")
    executor._webhook.send(f"http://{HOST}/hook", {})  # type: ignore[union-attr]


def _api_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    from scf_api.routers import knowledge

    monkeypatch.setattr(knowledge, "get_settings", _embedder_settings)
    embedder = knowledge.get_configured_embedder.__wrapped__()
    assert embedder is not None
    embedder.embed(["text"])


def _worker_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    import scf_api.settings
    from scf_worker import indexer

    monkeypatch.setattr(scf_api.settings, "get_settings", _embedder_settings)
    embedder = indexer.get_configured_embedder.__wrapped__()
    assert embedder is not None
    embedder.embed(["text"])


@pytest.mark.parametrize(
    "send",
    [_release_webhook, _api_embed, _worker_embed],
    ids=["held-webhook-release", "api-embedder", "worker-embedder"],
)
def test_every_guarded_caller_connects_to_the_approved_address(
    send: Callable[[pytest.MonkeyPatch], None],
    connected: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(httpx.ConnectError):
        send(monkeypatch)
    assert connected == [PUBLIC]
