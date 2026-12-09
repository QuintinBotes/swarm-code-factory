"""The run units' daemon endpoint: a filter that serves only sandbox containers (#240).

``python -m scf_worker.run_unit_proxy`` listens on ``FORGE_RUN_UNIT_PROXY_PORT``
(2375) and forwards to the worker's proxy (``FORGE_SANDBOX_DOCKER_HOST``). The
worker's proxy allows create, exec and inspect on every container, the worker's
own included; a run unit reaches the daemon only through this one, which allows:

- ``/_ping``, ``/version`` and ``/info``;
- creating a container that carries the sandbox label, from an allowed sandbox
  image, as a non-root user, with no network, a read-only root, every capability
  dropped, no new privileges, resource limits and only subpaths of the worktree
  volume mounted, and nothing else in its host settings;
- inspecting, starting, stopping, killing, waiting on, removing and exec'ing into a
  container that carries the sandbox label (and not the run-unit label), without a
  privileged or root exec, and starting or inspecting such an exec.

Everything else is refused with ``403``. Each connection carries one request: the
request is forwarded with ``Connection: close``, and only an exec start the daemon
upgrades carries further bytes (the exec's input). shortcut: any unit may act on
any run's sandbox containers, which see only checkouts on the worktree volume every
unit mounts anyway; matching the caller to its run would need its network address.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

from scf_agent.sandbox import SandboxSettings
from scf_agent.sandbox.container import SANDBOX_LABEL

__all__ = ["PORT_ENV", "Inspect", "UnitPolicy", "main", "serve"]

logger = logging.getLogger("scf_worker.run_unit_proxy")

PORT_ENV = "FORGE_RUN_UNIT_PROXY_PORT"
#: The run-unit label (``scf_worker.docker_executor.RUN_UNIT_LABEL``), kept import-light.
RUN_UNIT_LABEL = "forge.run_unit"
#: The sandbox providers' container names (``forge-sbx-<run>``): a unit names no other.
SANDBOX_NAME_PREFIX = "forge-sbx-"
MAX_HEAD_BYTES = 64 * 1024
MAX_BODY_BYTES = 1024 * 1024
HEAD_TIMEOUT_SECONDS = 30.0

#: ``(kind, ref)`` to the daemon's inspect document, ``None`` when there is none.
Inspect = Callable[[str, str], dict[str, Any] | None]

_REF = r"([A-Za-z0-9][A-Za-z0-9_.-]{0,127})"
_VERSION = re.compile(r"^/v\d+(?:\.\d+)?(?=/)")
#: An origin-form target: a plain path, then any query without spaces or a fragment.
_TARGET = re.compile(r"/[A-Za-z0-9_./-]*(?:\?[^\s#]*)?")
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
#: (method, path) -> (route kind, whether the request body is forwarded)
_ROUTES: tuple[tuple[str, re.Pattern[str], str, bool], ...] = tuple(
    (method, re.compile(path), kind, body)
    for method, path, kind, body in (
        ("GET", "/_ping", "open", False),
        ("HEAD", "/_ping", "open", False),
        ("GET", "/version", "open", False),
        ("GET", "/info", "open", False),
        ("POST", "/containers/create", "create", True),
        ("GET", f"/containers/{_REF}/json", "container", False),
        ("POST", f"/containers/{_REF}/(?:start|stop|kill|wait)", "container", False),
        ("DELETE", f"/containers/{_REF}", "container", False),
        ("POST", f"/containers/{_REF}/exec", "exec_create", True),
        ("POST", f"/exec/{_REF}/start", "exec_start", True),  # its body is JSON too
        ("GET", f"/exec/{_REF}/json", "exec", False),
        ("POST", f"/exec/{_REF}/resize", "exec", False),
    )
)
#: Host settings a sandbox create may carry; the sandbox providers set no others.
_HOST_KEYS = frozenset(
    {
        "NetworkMode",
        "Mounts",
        "ReadonlyRootfs",
        "Tmpfs",
        "Memory",
        "NanoCpus",
        "PidsLimit",
        "CapDrop",
        "SecurityOpt",
        "Runtime",
    }
)
_MOUNT_KEYS = frozenset({"Target", "Source", "Type", "ReadOnly", "VolumeOptions"})
_HOP_BY_HOP = frozenset(
    {"connection", "keep-alive", "upgrade", "proxy-connection", "te", "trailer", "content-length"}
)


def _is_root(user: object) -> bool:
    return str(user or "").split(":")[0] in ("0", "root")


@dataclass(frozen=True)
class Decision:
    """A request the policy allows: whether its body is forwarded, whether it may upgrade."""

    forward_body: bool
    upgrade: bool


class UnitPolicy:
    """Which daemon requests a run unit may make."""

    def __init__(self, settings: SandboxSettings, inspect: Inspect) -> None:
        self._settings = settings
        self._inspect = inspect

    def decide(self, method: str, target: str, body: bytes) -> Decision | str:
        """The decision for one request, or the reason it is refused."""
        if _TARGET.fullmatch(target) is None:
            return "unusable request target"
        target_path, _, query = target.partition("?")
        path = _VERSION.sub("", target_path, count=1)
        for route_method, pattern, kind, forward_body in _ROUTES:
            match = pattern.fullmatch(path)
            if match is None or route_method != method:
                continue
            try:
                ref = match.groups()[0] if match.groups() else ""
                refused = self._refusal(kind, ref, body, query)
            except (AttributeError, TypeError):  # a field of the wrong JSON type
                refused = "malformed request body"
            if refused is not None:
                return refused
            return Decision(forward_body, upgrade=kind == "exec_start")
        return f"{method} {path} is not a sandbox operation"

    def _refusal(self, kind: str, ref: str, body: bytes, query: str = "") -> str | None:
        if kind == "open":
            return None
        if kind in ("create", "exec_create", "exec_start"):
            try:
                document = json.loads(body or b"{}")
            except ValueError:
                return "the request body is not JSON"
            if not isinstance(document, dict):
                return "the request body is not a JSON object"
            if kind == "create":
                names = parse_qs(query).get("name", [])
                if any(not name.startswith(SANDBOX_NAME_PREFIX) for name in names):
                    return f"a sandbox container's name starts with {SANDBOX_NAME_PREFIX}"
                return self._create_refusal(document)
            if kind == "exec_create" and (
                document.get("Privileged") or _is_root(document.get("User"))
            ):
                return "an exec runs unprivileged and as a non-root user"
        if kind in ("exec", "exec_start"):
            found = self._inspect("exec", ref)
            ref = str((found or {}).get("ContainerID") or "")
            if not ref:
                return "no such exec"
        container = self._inspect("container", ref)
        labels = ((container or {}).get("Config") or {}).get("Labels") or {}
        if labels.get(SANDBOX_LABEL) != "true" or RUN_UNIT_LABEL in labels:
            return f"container {ref} is not a sandbox container"
        return None

    def _create_refusal(self, config: dict[str, Any]) -> str | None:
        settings = self._settings
        labels = config.get("Labels") or {}
        if labels.get(SANDBOX_LABEL) != "true" or RUN_UNIT_LABEL in labels:
            return "only sandbox containers may be created"
        image = config.get("Image")
        if image not in settings.resolved_allowed_images():
            return f"image {image!r} is not an allowed sandbox image"
        if not config.get("User") or _is_root(config.get("User")):
            return "a sandbox runs as a non-root user"
        if config.get("NetworkingConfig") or config.get("Volumes"):
            return "a sandbox joins no network and has no other volumes"
        host = config.get("HostConfig") or {}
        extra = sorted(key for key, value in host.items() if value and key not in _HOST_KEYS)
        if extra:
            return f"host settings {', '.join(extra)} are not allowed"
        if host.get("NetworkMode") != "none":
            return "a sandbox has no network"
        if host.get("ReadonlyRootfs") is not True:
            return "a sandbox has a read-only root"
        if "ALL" not in (host.get("CapDrop") or []):
            return "a sandbox drops every capability"
        if (host.get("SecurityOpt") or []) != ["no-new-privileges:true"]:
            return "a sandbox sets no-new-privileges and no other security option"
        runtime = host.get("Runtime") or config.get("Runtime")
        if runtime and runtime not in ("runc", settings.gvisor_runtime, settings.microvm_runtime):
            return f"runtime {runtime!r} is not a sandbox runtime"
        for key in ("Memory", "NanoCpus", "PidsLimit"):
            value = host.get(key)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                return f"a sandbox sets {key}"
        for mount in host.get("Mounts") or []:
            refused = self._mount_refusal(mount)
            if refused is not None:
                return refused
        return None

    def _mount_refusal(self, mount: Any) -> str | None:
        if not isinstance(mount, dict) or set(mount) - _MOUNT_KEYS:
            return "a sandbox mount names only its volume, subpath and target"
        options = mount.get("VolumeOptions") or {}
        subpath = str(options.get("Subpath") or "")
        if (
            mount.get("Type") != "volume"
            or mount.get("Source") != self._settings.worktree_volume
            or set(options) != {"Subpath"}
            or {"", ".", ".."} & set(subpath.split("/"))
        ):
            return "a sandbox mounts only one directory of the worktree volume"
        return None


def _parse_head(head: bytes) -> tuple[str, str, str, list[tuple[str, str]]]:
    """``ValueError`` for anything but a plain HTTP/1.1 head: no bare CR or LF, token names."""
    text = head.decode("ascii")
    lines = text.split("\r\n")
    if any("\r" in line or "\n" in line for line in lines):
        raise ValueError("bare CR or LF")
    method, target, version = lines[0].split(" ")
    if version not in ("HTTP/1.0", "HTTP/1.1") or _TOKEN.fullmatch(method) is None:
        raise ValueError("not an HTTP/1 request line")
    headers = []
    for line in lines[1:]:
        name, colon, value = line.partition(":")
        if not colon or _TOKEN.fullmatch(name) is None:
            raise ValueError("malformed header")
        headers.append((name, value.strip()))
    return method, target, version, headers


async def _refuse(writer: asyncio.StreamWriter, status: str, message: str) -> None:
    body = json.dumps({"message": f"refused by the run units' daemon proxy: {message}"}).encode()
    writer.write(
        f"HTTP/1.1 {status}\r\nContent-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode()
        + body
    )
    await writer.drain()


async def _pump(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(ConnectionError, OSError):
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    with contextlib.suppress(ConnectionError, OSError, RuntimeError):
        if writer.can_write_eof():
            writer.write_eof()


async def _open_upstream(upstream: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    parts = urlsplit(upstream)
    if parts.scheme == "unix":
        return await asyncio.open_unix_connection(parts.path)
    return await asyncio.open_connection(parts.hostname, parts.port or 2375)


async def handle(
    policy: UnitPolicy,
    upstream: str,
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
) -> None:
    """Serve one connection: one request, filtered, then the daemon's answer."""
    try:
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), HEAD_TIMEOUT_SECONDS)
            if len(head) > MAX_HEAD_BYTES:
                raise ValueError("request head too large")
            method, target, version, headers = _parse_head(head[:-4])
        except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError, ValueError):
            # ValueError includes UnicodeDecodeError: a head is plain ASCII
            await _refuse(writer, "400 Bad Request", "unreadable request")
            return
        fields = {name.lower(): value for name, value in headers}
        if "transfer-encoding" in fields:
            await _refuse(writer, "411 Length Required", "send a Content-Length")
            return
        try:
            length = int(fields.get("content-length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= MAX_BODY_BYTES:
            await _refuse(writer, "400 Bad Request", "unusable Content-Length")
            return
        body = await reader.readexactly(length)
        try:
            decision = await asyncio.to_thread(policy.decide, method, target, body)
        except Exception:  # the daemon could not answer an inspect: decide nothing
            logger.exception("could not decide %s %s", method, target)
            await _refuse(writer, "502 Bad Gateway", "the daemon could not be asked")
            return
        if isinstance(decision, str):
            logger.warning("refused %s %s: %s", method, target, decision)
            await _refuse(writer, "403 Forbidden", decision)
            return
        upgrade = decision.upgrade and fields.get("upgrade", "").lower() == "tcp"
        forwarded = body if decision.forward_body else b""
        kept = [(n, v) for n, v in headers if n.lower() not in _HOP_BY_HOP]
        kept += [("Content-Length", str(len(forwarded)))]
        kept += [("Connection", "Upgrade"), ("Upgrade", "tcp")] if upgrade else []
        kept += [] if upgrade else [("Connection", "close")]
        out_head = f"{method} {target} {version}\r\n" + "".join(f"{n}: {v}\r\n" for n, v in kept)
        up_reader, up_writer = await _open_upstream(upstream)
        try:
            up_writer.write(out_head.encode("latin-1") + b"\r\n" + forwarded)
            await up_writer.drain()
            answer = await up_reader.readuntil(b"\r\n\r\n")
            writer.write(answer)
            await writer.drain()
            if upgrade and answer.split(b" ", 2)[1:2] == [b"101"]:
                await asyncio.gather(_pump(reader, up_writer), _pump(up_reader, writer))
            else:  # nothing more from the client reaches the daemon
                await _pump(up_reader, writer)
        finally:
            up_writer.close()
    except (ConnectionError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, OSError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


def daemon_inspect(upstream: str) -> Inspect:
    """Inspect through the worker's proxy with the docker SDK."""
    import docker
    from docker.errors import NotFound

    client = docker.APIClient(base_url=upstream)

    def inspect(kind: str, ref: str) -> dict[str, Any] | None:
        try:
            if kind == "exec":
                return dict(client.exec_inspect(ref))
            return dict(client.inspect_container(ref))
        except NotFound:
            return None

    return inspect


async def serve(settings: SandboxSettings, port: int, *, inspect: Inspect | None = None) -> None:
    policy = UnitPolicy(settings, inspect or daemon_inspect(settings.docker_host))
    server = await asyncio.start_server(
        lambda r, w: handle(policy, settings.docker_host, r, w),
        host="0.0.0.0",  # the run units' network is the only one it listens on
        port=port,
        limit=MAX_HEAD_BYTES,
    )
    async with server:
        await server.serve_forever()


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve(SandboxSettings.from_env(), int(os.environ.get(PORT_ENV, "2375"))))


if __name__ == "__main__":
    main()
