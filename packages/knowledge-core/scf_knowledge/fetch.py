"""Fetching a web address that someone else controls (#778).

:class:`WebClient` follows a few redirects, stops at a size and a time, and asks for one
thing at a time. Which addresses may be reached is the ``guard``'s business: a transport,
given by the caller, that checks every request, redirects included. :class:`Robots` says
what a site's ``robots.txt`` allows.
"""

from __future__ import annotations

import time
import zlib
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpcore
import httpx

__all__ = ["USER_AGENT", "FetchError", "Fetched", "Robots", "TooLargeError", "WebClient"]

#: What ``robots.txt`` rules for SCF are written for.
USER_AGENT = "scf-knowledge"
MAX_REDIRECTS = 5
CONNECT_SECONDS = 10.0
TOTAL_SECONDS = 30.0
#: How long what a ``robots.txt`` said is kept.
ROBOTS_SECONDS = 24 * 3600.0
MAX_ROBOTS_BYTES = 500_000
_PORTS = {"http": 80, "https": 443}

#: Checks every request before it is sent: ``SsrfPinnedTransport`` in the API and worker.
Guard = Callable[[httpx.BaseTransport], httpx.BaseTransport]


class FetchError(ValueError):
    """An address that could not be read; the message is for a person."""

    def __init__(
        self, message: str, *, status: int | None = None, retry_after: float | None = None
    ) -> None:
        super().__init__(message)
        #: The seconds a server that is too busy asked to wait.
        self.retry_after = retry_after
        #: The server's own answer, when it gave one.
        self.status = status


class TooLargeError(FetchError):
    """An answer with more bytes than the caller takes."""


@dataclass(frozen=True)
class Fetched:
    """An answer. ``body`` is empty when ``not_modified``."""

    url: str
    body: bytes
    headers: Mapping[str, str]
    not_modified: bool = False

    @property
    def mime_type(self) -> str:
        return self.headers.get("content-type", "").partition(";")[0].strip().lower()

    @property
    def charset(self) -> str | None:
        for part in self.headers.get("content-type", "").split(";")[1:]:
            name, _, value = part.partition("=")
            if name.strip().lower() == "charset":
                return value.strip().strip("\"'") or None
        return None


class _Clock:
    """What is left of one fetch's time. Every read and write waits no longer than that."""

    def __init__(self) -> None:
        self.until = 0.0

    def left(self, timeout: float | None) -> float:
        left = self.until - time.monotonic()
        if left <= 0:
            raise httpcore.ReadTimeout("the time is up")
        return left if timeout is None else min(left, timeout)


class _Stream(httpcore.NetworkStream):
    def __init__(self, inner: httpcore.NetworkStream, clock: _Clock) -> None:
        self._inner, self._clock = inner, clock

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        return self._inner.read(max_bytes, self._clock.left(timeout))

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self._inner.write(buffer, self._clock.left(timeout))

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self, ssl_context: Any, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore.NetworkStream:
        inner = self._inner.start_tls(ssl_context, server_hostname, self._clock.left(timeout))
        return _Stream(inner, self._clock)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _Backend(httpcore.NetworkBackend):
    def __init__(self, clock: _Clock) -> None:
        self._inner, self._clock = httpcore.SyncBackend(), clock

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.NetworkStream:
        stream = self._inner.connect_tcp(
            host, port, self._clock.left(timeout), local_address, socket_options
        )
        return _Stream(stream, self._clock)


class _Body(httpx.SyncByteStream):
    def __init__(self, response: httpcore.Response) -> None:
        self._response = response

    def __iter__(self) -> Any:
        yield from self._response.iter_stream()

    def close(self) -> None:
        self._response.close()


class _TimedTransport(httpx.BaseTransport):
    """``httpx.HTTPTransport`` with a limit on the whole exchange, not on each read of it.

    Without it, a server that sends one header byte every few seconds is never too slow.
    """

    def __init__(self, clock: _Clock) -> None:
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(),
            max_connections=1,
            network_backend=_Backend(clock),
        )

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self._pool.handle_request(
            httpcore.Request(
                method=request.method,
                url=httpcore.URL(
                    scheme=request.url.raw_scheme,
                    host=request.url.raw_host,
                    port=request.url.port,
                    target=request.url.raw_path,
                ),
                headers=request.headers.raw,
                content=request.read(),
                extensions=request.extensions,
            )
        )
        return httpx.Response(
            response.status, headers=response.headers, stream=_Body(response), request=request
        )

    def close(self) -> None:
        self._pool.close()


class WebClient:
    """Reads one address at a time, within the limits above.

    shortcut: one request at a time to a host holds within one client, so two sources of
    one site can be read at once by two workers; a lock per host when a site complains.
    """

    def __init__(
        self,
        guard: Guard,
        *,
        any_port: Iterable[str] = (),
        refused: str = "is not a public web address",
        connect_seconds: float = CONNECT_SECONDS,
        total_seconds: float = TOTAL_SECONDS,
    ) -> None:
        """``any_port`` names the hosts that may be on a port that is not the usual one.
        ``refused`` is what is said of an address that the guard doesn't let through."""
        self._refused = refused
        self._clock = _Clock()
        self._any_port = {host.strip().lower() for host in any_port}
        self._total = total_seconds
        self._client = httpx.Client(
            transport=guard(_TimedTransport(self._clock)),
            timeout=httpx.Timeout(total_seconds, connect=connect_seconds),
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def get(
        self,
        url: str,
        *,
        max_bytes: int,
        headers: Mapping[str, str] | None = None,
        check: Callable[[str], None] | None = None,
    ) -> Fetched:
        """What ``url`` answers, after its redirects; raises :class:`FetchError`.

        ``check`` is asked about every address before it is requested.
        """
        return self.request("GET", url, max_bytes=max_bytes, headers=headers, check=check)

    def request(
        self,
        method: str,
        url: str,
        *,
        max_bytes: int,
        headers: Mapping[str, str] | None = None,
        content: bytes | None = None,
        check: Callable[[str], None] | None = None,
    ) -> Fetched:
        self._refuse(url)
        first = _origin(url)
        for _ in range(MAX_REDIRECTS + 1):
            self._refuse(url)
            if check is not None:
                check(url)
            # Set after ``check``, which may itself have asked for something.
            self._clock.until = time.monotonic() + self._total
            sent = {"user-agent": USER_AGENT, "accept-encoding": "gzip", "accept": "*/*"}
            if _origin(url) == first:  # what is sent to one host is never sent on to another
                sent |= dict(headers or {})
            try:
                with self._client.stream(method, url, headers=sent, content=content) as response:
                    if not response.has_redirect_location:
                        if response.status_code == httpx.codes.NOT_MODIFIED and not (
                            sent.keys() & {"if-none-match", "if-modified-since"}
                        ):
                            raise FetchError("The server said 304, which was not asked for")
                        return _answer(url, response, max_bytes)
                    target = str(httpx.URL(url).join(response.headers["location"]))
                    if content is not None and _origin(target) != first:
                        raise FetchError(f"{_host(url)} redirects to another host")
                    url = target
            except (httpcore.TimeoutException, httpx.TimeoutException) as exc:
                raise FetchError(f"{_host(url)} did not answer in time") from exc
            except (httpcore.NetworkError, httpcore.ProtocolError, httpx.TransportError) as exc:
                raise FetchError(f"{_host(url)} could not be reached") from exc
            except httpx.InvalidURL as exc:
                raise FetchError(f"{_host(url)} redirects to what is no address") from exc
            except FetchError:
                raise
            except ValueError as exc:  # the guard's; what a name resolved to stays here
                raise FetchError(f"{_host(url)} {self._refused}") from exc
        raise FetchError(f"{_host(url)} redirects more than {MAX_REDIRECTS} times")

    def _refuse(self, url: str) -> None:
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError as exc:
            raise FetchError("this is not a web address") from exc
        if parts.scheme not in _PORTS or not parts.hostname:
            raise FetchError("only http:// and https:// addresses are read")
        if parts.username is not None or parts.password is not None:
            raise FetchError("an address with a user name or a password in it is not read")
        if (
            port is not None
            and port != _PORTS[parts.scheme]
            and parts.hostname.lower() not in self._any_port
        ):
            raise FetchError(f"port {port} is not read: only the usual web ports are")


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme, parts.netloc.lower()


def _host(url: str) -> str:
    return urlsplit(url).hostname or "the server"


def _answer(url: str, response: httpx.Response, max_bytes: int) -> Fetched:
    headers = {name.lower(): value for name, value in response.headers.items()}
    if response.status_code == httpx.codes.NOT_MODIFIED:
        return Fetched(url, b"", headers, not_modified=True)
    if not response.is_success:
        after = headers.get("retry-after", "")
        raise FetchError(
            f"The server said {response.status_code}",
            status=response.status_code,
            retry_after=float(after) if after.isascii() and after.isdigit() else None,
        )
    encoding = headers.get("content-encoding", "").strip().lower()
    if encoding not in ("", "identity", "gzip", "x-gzip", "deflate"):
        raise FetchError(f"{_host(url)} sent its answer packed as {encoding[:20]!r}")
    packed = zlib.decompressobj(47) if encoding not in ("", "identity") else None
    body = bytearray()
    for part in response.iter_raw():
        # Unpacked no further than one byte past the limit, whatever a small body holds.
        try:
            body += packed.decompress(part, max_bytes + 1 - len(body)) if packed else part
        except zlib.error as exc:
            raise FetchError(f"{_host(url)} gave an answer that can't be read") from exc
        if len(body) > max_bytes:
            raise TooLargeError(f"it is larger than {max_bytes:,} bytes")
    return Fetched(url, bytes(body), headers)


class Robots:
    """What each site's ``robots.txt`` allows :data:`USER_AGENT`, kept for a day.

    One that isn't there allows everything. One that can't be read allows nothing for now.
    """

    def __init__(self, client: WebClient, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._client = client
        self._clock = clock

    #: By site, for the life of the process: when to ask again, and the rules or none.
    _kept: dict[tuple[str, str], tuple[float, RobotFileParser | None]] = {}  # noqa: RUF012

    def check(self, url: str) -> None:
        """Raise :class:`FetchError` unless ``url`` may be read."""
        site = _origin(url)
        kept = self._kept.get(site)
        if kept is None or kept[0] <= self._clock():
            kept = (self._clock() + ROBOTS_SECONDS, self._read(site))
            self._kept[site] = kept
        if kept[1] is not None and not kept[1].can_fetch(USER_AGENT, url):
            raise FetchError(f"robots.txt of {_host(url)} does not allow it")

    def _read(self, site: tuple[str, str]) -> RobotFileParser | None:
        scheme, netloc = site
        try:
            answer = self._client.get(f"{scheme}://{netloc}/robots.txt", max_bytes=MAX_ROBOTS_BYTES)
        except FetchError as exc:
            if exc.status in range(400, 500) and exc.status != httpx.codes.TOO_MANY_REQUESTS:
                return None
            raise FetchError(f"not now: robots.txt could not be read ({exc})") from exc
        rules = RobotFileParser()
        rules.parse(answer.body.decode("utf-8", "replace").splitlines())
        return rules
