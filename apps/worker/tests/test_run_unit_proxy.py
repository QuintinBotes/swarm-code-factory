"""The run units' daemon endpoint serves only sandbox containers (#240).

The worker's daemon proxy allows exec into every container, the worker's own
included (#239 review note 1). These tests hold the filter run units get instead
to that: the policy against the create requests the real sandbox providers send,
and the proxy against a fake daemon over real sockets.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import uuid
from typing import Any
from urllib.parse import urlsplit

import docker
import pytest
from docker.models.containers import _create_container_args

from scf_agent.sandbox import SandboxSettings
from scf_agent.sandbox.container import SANDBOX_LABEL, ContainerSandboxProvider
from scf_agent.sandbox.gvisor import GvisorSandboxProvider
from scf_agent.sandbox.microvm import MicroVMSandboxProvider
from scf_contracts import SandboxKind, SandboxResourceLimits, SandboxSpec
from scf_worker.docker_executor import RUN_UNIT_LABEL
from scf_worker.run_unit_proxy import Decision, UnitPolicy, handle

IMAGE = "ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0"
SETTINGS = SandboxSettings(worktree_volume="scf_repos", docker_host="tcp://127.0.0.1:1")
CONTAINERS = {
    "sbx": {"Config": {"Labels": {SANDBOX_LABEL: "true"}, "User": "10001:10001"}},
    "root-sbx": {"Config": {"Labels": {SANDBOX_LABEL: "true"}, "User": ""}},
    "uid0-sbx": {"Config": {"Labels": {SANDBOX_LABEL: "true"}, "User": "0:10001"}},
    "worker": {"Config": {"Labels": {"com.docker.compose.service": "worker"}}},
    "unit": {"Config": {"Labels": {RUN_UNIT_LABEL: "true"}}},
    "both": {"Config": {"Labels": {SANDBOX_LABEL: "true", RUN_UNIT_LABEL: "true"}}},
}
EXECS = {"in-sbx": {"ContainerID": "sbx"}, "in-worker": {"ContainerID": "worker"}}


def _inspect(kind: str, ref: str) -> dict[str, Any] | None:
    return (EXECS if kind == "exec" else CONTAINERS).get(ref)


POLICY = UnitPolicy(SETTINGS, _inspect)


def _spec(kind: SandboxKind = SandboxKind.CONTAINER) -> SandboxSpec:
    return SandboxSpec(
        agent_run_id=uuid.uuid4(),
        workspace_id=uuid.uuid4(),
        kind=kind,
        host_worktree_path="/srv/worktrees/runA/tree",
        worktree_volume="scf_repos",
        worktree_subpath="runA/tree",
        image=IMAGE,
        limits=SandboxResourceLimits(cpus=2.0, memory_mb=4096, pids_limit=512, tmpfs_mb=1024),
    )


def _wire_body(provider: ContainerSandboxProvider, spec: SandboxSpec) -> dict[str, Any]:
    """The JSON body the docker SDK sends for ``provider``'s create of ``spec``."""
    api = docker.APIClient(base_url="tcp://127.0.0.1:1", version="1.45")
    sent: dict[str, Any] = {}

    def capture(config: dict[str, Any], name: str | None, platform: str | None = None) -> Any:
        sent.update(json.loads(json.dumps(config)))
        return {"Id": "new"}

    api.create_container_from_config = capture  # type: ignore[method-assign]
    kwargs = {**provider._create_kwargs(spec), "version": "1.45"}
    api.create_container(**_create_container_args(kwargs))
    return sent


def _create(body: dict[str, Any]) -> Decision | str:
    return POLICY.decide(
        "POST", "/v1.45/containers/create?name=forge-sbx-x", json.dumps(body).encode()
    )


def _sandbox_body() -> dict[str, Any]:
    return _wire_body(ContainerSandboxProvider(), _spec())


# --------------------------------------------------------------------------- #
# The policy                                                                  #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("provider", "kind"),
    [
        (ContainerSandboxProvider(), SandboxKind.CONTAINER),
        (GvisorSandboxProvider(), SandboxKind.GVISOR),
        (MicroVMSandboxProvider(require_kvm=False), SandboxKind.MICROVM),
    ],
    ids=["container", "gvisor", "microvm"],
)
def test_each_sandbox_tiers_create_request_is_allowed(
    provider: ContainerSandboxProvider, kind: SandboxKind
) -> None:
    spec = _spec(kind)

    decided = _create(_wire_body(provider, spec))

    assert isinstance(decided, Decision) and not decided.upgrade
    # What is forwarded is the checked document, its mount moved into the run's area.
    [mount] = json.loads(decided.body)["HostConfig"]["Mounts"]
    assert mount["VolumeOptions"]["Subpath"] == f"runs/{spec.agent_run_id}/runA/tree"


def _set(path: str, value: Any) -> Any:
    def change(body: dict[str, Any]) -> None:
        *parents, leaf = path.split(".")
        target = body
        for key in parents:
            target = target.setdefault(key, {})
        target[leaf] = value

    return change


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (_set("Labels", {}), "only sandbox containers"),
        (lambda body: body["Labels"].update({RUN_UNIT_LABEL: "true"}), "only sandbox"),
        (_set("Image", "scf/worker:latest"), "not an allowed sandbox image"),
        (_set("User", "0:0"), "non-root"),
        (_set("User", "root"), "non-root"),
        (_set("User", ""), "non-root"),
        (_set("NetworkingConfig", {"EndpointsConfig": {"scf_run_units": {}}}), "no network"),
        (_set("HostConfig.Privileged", True), "Privileged"),
        (_set("HostConfig.Binds", ["/:/host"]), "Binds"),
        (_set("HostConfig.PidMode", "host"), "PidMode"),
        (_set("HostConfig.Devices", [{"PathOnHost": "/dev/kvm"}]), "Devices"),
        (_set("HostConfig.CapAdd", ["SYS_ADMIN"]), "CapAdd"),
        (_set("HostConfig.VolumesFrom", ["worker"]), "VolumesFrom"),
        (_set("HostConfig.NetworkMode", "scf_run_units"), "no network"),
        (_set("HostConfig.NetworkMode", "container:worker"), "no network"),
        (_set("HostConfig.ReadonlyRootfs", False), "read-only root"),
        (_set("HostConfig.CapDrop", []), "drops every capability"),
        (_set("HostConfig.SecurityOpt", []), "no-new-privileges"),
        (
            _set("HostConfig.SecurityOpt", ["no-new-privileges:true", "seccomp=unconfined"]),
            "no-new-privileges",
        ),
        (_set("HostConfig.Runtime", "evil"), "not a sandbox runtime"),
        (_set("HostConfig.Memory", 0), "Memory"),
        (_set("HostConfig.PidsLimit", None), "PidsLimit"),
        (_set("HostConfig.Mounts", [{"Type": "bind", "Source": "/", "Target": "/h"}]), "mount"),
        (_set("HostConfig.Mounts", [{"Type": "volume", "Source": "db-data", "Target": "/d"}]), ""),
        (
            _set(
                "HostConfig.Mounts",
                [{"Type": "volume", "Source": "scf_repos", "Target": "/w", "VolumeOptions": {}}],
            ),
            "of the worktree volume",
        ),
        (_set("Labels", {SANDBOX_LABEL: "true", "forge.agent_run_id": "../x"}), "names its run"),
        (_set("Privileged", True), "Privileged"),
    ],
)
def test_a_create_request_that_is_not_a_hardened_sandbox_is_refused(
    change: Any, reason: str
) -> None:
    body = _sandbox_body()
    change(body)

    decided = _create(body)

    assert isinstance(decided, str) and reason in decided


def _with_first(body: dict[str, Any], prefix: str) -> bytes:
    """``body`` serialised with ``prefix`` (raw JSON members) written before its own."""
    return b"{" + prefix.encode() + b", " + json.dumps(body).encode()[1:]


@pytest.mark.parametrize(
    "prefix",
    [
        # The daemon merges a repeated object, so an earlier one would add its fields.
        '"HostConfig": {"Privileged": true, "Binds": ["/:/host:ro"]}',
        # The daemon matches field names regardless of case.
        '"hostconfig": {"Privileged": true}, "user": "0"',
        '"user": "0"',
        '"Labels": {"x": "y"}',
    ],
)
def test_a_create_body_with_a_repeated_or_case_variant_key_is_refused(prefix: str) -> None:
    raw = _with_first(_sandbox_body(), prefix)

    decided = POLICY.decide("POST", "/v1.45/containers/create?name=forge-sbx-x", raw)

    assert isinstance(decided, str) and "more than once" in decided


def test_a_repeated_key_inside_a_nested_object_is_refused() -> None:
    body = json.dumps(_sandbox_body()).encode()
    raw = body.replace(
        b'"HostConfig": {', b'"HostConfig": {"Privileged": true, "privileged": 1, ', 1
    )

    assert "more than once" in str(_create_raw(raw))


def _create_raw(raw: bytes) -> Decision | str:
    return POLICY.decide("POST", "/containers/create?name=forge-sbx-x", raw)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"Privileged": true, "Cmd": ["sh"], "Privileged": false}',
        b'{"privileged": true, "Cmd": ["sh"], "Privileged": false}',
        b'{"User": "0", "Cmd": ["sh"], "User": "10001:10001"}',
        b'{"user": "0", "Cmd": ["sh"], "User": "10001:10001"}',
        b'{"Cmd": ["sh"], "user": "0"}',
        b'{"Cmd": ["sh"], "privileged": true}',
    ],
)
def test_an_exec_body_with_a_repeated_or_case_variant_key_is_refused(raw: bytes) -> None:
    assert isinstance(POLICY.decide("POST", "/containers/sbx/exec", raw), str)


@pytest.mark.parametrize("container", ["root-sbx", "uid0-sbx"])
def test_an_exec_without_a_user_runs_as_its_containers_which_must_not_be_root(
    container: str,
) -> None:
    for body in (b'{"Cmd": ["sh"]}', b'{"Cmd": ["sh"], "User": ""}'):
        decided = POLICY.decide("POST", f"/containers/{container}/exec", body)

        assert isinstance(decided, str) and "non-root" in decided


def test_an_exec_without_a_user_in_a_non_root_sandbox_is_allowed() -> None:
    assert isinstance(POLICY.decide("POST", "/containers/sbx/exec", b'{"Cmd": ["ls"]}'), Decision)


def test_what_is_forwarded_is_the_checked_document_not_the_bytes_received() -> None:
    raw = b'{ "Cmd" : ["ls"],\n "User":"10001:10001", "Unused": null }'

    decided = POLICY.decide("POST", "/containers/sbx/exec", raw)

    assert isinstance(decided, Decision)
    assert decided.body == b'{"Cmd": ["ls"], "User": "10001:10001"}'


def test_the_sdks_own_exec_requests_are_allowed() -> None:
    """The bodies the sandbox providers' docker SDK sends for an exec, as sent."""
    api = docker.APIClient(base_url="tcp://127.0.0.1:1", version="1.45")
    sent: list[tuple[str, bytes]] = []

    def post_json(url: str, data: Any = None, **_kw: Any) -> Any:
        sent.append((urlsplit(url).path, json.dumps(data).encode()))
        raise ConnectionError("captured")

    api._post_json = post_json  # type: ignore[method-assign]
    for call in (
        lambda: api.exec_create("sbx", ["ls"], user="10001:10001", workdir="/workspace"),
        lambda: api.exec_start("in-sbx"),
    ):
        with contextlib.suppress(ConnectionError):
            call()

    assert [path for path, _ in sent] == ["/v1.45/containers/sbx/exec", "/v1.45/exec/in-sbx/start"]
    for path, body in sent:
        assert isinstance(POLICY.decide("POST", path, body), Decision), body


def test_a_sandbox_is_named_as_the_providers_name_it_never_like_a_run_unit() -> None:
    body = json.dumps(_sandbox_body()).encode()

    decided = POLICY.decide("POST", "/containers/create?name=scf-run-x", body)

    assert isinstance(decided, str) and "forge-sbx-" in decided


@pytest.mark.parametrize("subpath", ["", "/", "..", "runA/../../x", "./runA", "/abs"])
def test_a_sandbox_mounts_only_one_directory_inside_the_worktree_volume(subpath: str) -> None:
    body = copy.deepcopy(_sandbox_body())
    body["HostConfig"]["Mounts"][0]["VolumeOptions"]["Subpath"] = subpath

    assert isinstance(_create(body), str)


@pytest.mark.parametrize(
    ("method", "target", "body"),
    [
        ("GET", "/_ping", b""),
        ("HEAD", "/_ping", b""),
        ("GET", "/v1.45/version", b""),
        ("GET", "/info", b""),
        ("GET", "/v1.45/containers/sbx/json", b""),
        ("POST", "/v1.45/containers/sbx/start", b""),
        ("POST", "/containers/sbx/kill", b""),
        ("DELETE", "/v1.45/containers/sbx?force=True&v=False", b""),
        ("POST", "/containers/sbx/exec", b'{"Cmd": ["ls"], "User": "10001:10001"}'),
        ("POST", "/v1.45/exec/in-sbx/start", b'{"Tty": false, "Detach": false}'),
        ("GET", "/v1.45/exec/in-sbx/json", b""),
    ],
)
def test_a_unit_may_drive_its_sandbox_containers(method: str, target: str, body: bytes) -> None:
    assert isinstance(POLICY.decide(method, target, body), Decision)


@pytest.mark.parametrize(
    ("method", "target", "body"),
    [
        # The worker, a run unit and anything not labelled a sandbox are out of reach.
        ("POST", "/v1.45/containers/worker/exec", b'{"Cmd": ["env"]}'),
        ("GET", "/containers/worker/json", b""),
        ("POST", "/containers/worker/kill", b""),
        ("DELETE", "/containers/unit", b""),
        ("POST", "/containers/both/exec", b'{"Cmd": ["env"]}'),
        ("GET", "/containers/nonexistent/json", b""),
        ("POST", "/v1.45/exec/in-worker/start", b'{"Detach": false}'),
        ("GET", "/exec/in-worker/json", b""),
        ("POST", "/exec/nonexistent/start", b"{}"),
        # No privileged or root exec, even in a sandbox.
        ("POST", "/containers/sbx/exec", b'{"Cmd": ["sh"], "Privileged": true}'),
        ("POST", "/containers/sbx/exec", b'{"Cmd": ["sh"], "User": "0"}'),
        ("POST", "/containers/sbx/exec", b'{"Cmd": ["sh"], "User": "root:root"}'),
        ("POST", "/containers/sbx/exec", b'{"Cmd": ["sh"], "User": "10001"}'),  # group 0 by default
        ("POST", "/containers/sbx/exec", b'{"Cmd": ["sh"], "User": "10001:0"}'),
        ("POST", "/containers/sbx/exec", b"not json"),
        ("POST", "/containers/sbx/exec", b'{"User": 0, "Privileged": ["x"]}'),
        ("POST", "/exec/in-sbx/start", b"POST /containers/worker/exec HTTP/1.1\r\n"),
        # Routes a unit never needs.
        ("GET", "/containers/json?all=1", b""),
        ("PUT", "/containers/sbx/archive?path=/", b""),
        ("GET", "/containers/sbx/archive?path=/", b""),
        ("POST", "/containers/sbx/update", b'{"Memory": 0}'),
        ("POST", "/containers/sbx/rename?name=worker", b""),
        ("POST", "/images/create?fromImage=evil", b""),
        ("POST", "/networks/scf_run_units/connect", b"{}"),
        ("POST", "/build", b""),
        ("POST", "/volumes/create", b"{}"),
        # Path tricks.
        ("GET", "/v1.45/containers/../containers/worker/json", b""),
        ("GET", "/containers/sbx/json/../../worker/json", b""),
        ("GET", "/containers/sbx%2F..%2Fworker/json", b""),
        ("GET", "//containers/sbx/json", b""),
        ("GET", "http://docker/containers/worker/json", b""),
        ("GET", "/containers/sbx/json#frag", b""),
    ],
)
def test_everything_else_is_refused(method: str, target: str, body: bytes) -> None:
    assert isinstance(POLICY.decide(method, target, body), str)


# --------------------------------------------------------------------------- #
# The proxy over sockets, against a fake daemon                               #
# --------------------------------------------------------------------------- #


class FakeDaemon:
    """Records what reaches it; upgrades an exec start and echoes its input."""

    def __init__(self) -> None:
        self.received: list[bytes] = []
        self.url = ""

    async def __aenter__(self) -> FakeDaemon:
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        port = self.server.sockets[0].getsockname()[1]
        self.url = f"tcp://127.0.0.1:{port}"
        return self

    async def __aexit__(self, *_exc: object) -> None:
        self.server.close()

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        sizes = [
            line.split(b":")[1] for line in lines if line.lower().startswith(b"content-length")
        ]
        length = int(sizes[0]) if sizes else 0
        body = await reader.readexactly(length)
        self.received.append(head + body)
        if b"/start " in head.split(b"\r\n")[0] and b"Upgrade: tcp" in head:
            writer.write(b"HTTP/1.1 101 UPGRADED\r\nConnection: Upgrade\r\nUpgrade: tcp\r\n\r\n")
            await writer.drain()
            data = await reader.read(100)
            writer.write(b"echo:" + data)
        else:
            payload = b'{"ok": true}'
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 12\r\n\r\n" + payload)
            # Like a keep-alive daemon: read whatever else arrives before closing.
            with contextlib.suppress(TimeoutError):
                extra = await asyncio.wait_for(reader.read(1000), 0.2)
                if extra:
                    self.received.append(extra)
        await writer.drain()
        writer.close()


async def _exchange(request: bytes, *, then: bytes = b"") -> tuple[bytes, list[bytes]]:
    async with FakeDaemon() as daemon:
        policy = UnitPolicy(SETTINGS, _inspect)
        proxy = await asyncio.start_server(
            lambda r, w: handle(policy, daemon.url, r, w), "127.0.0.1", 0
        )
        port = proxy.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request)
        await writer.drain()
        if then:
            await reader.readuntil(b"\r\n\r\n")
            writer.write(then)
            await writer.drain()
        answer = await asyncio.wait_for(reader.read(), 5)
        writer.close()
        proxy.close()
        await asyncio.sleep(0.3)  # let the fake daemon record a late read
        return answer, daemon.received


def test_an_allowed_request_is_forwarded_alone_with_connection_close() -> None:
    first = (
        b"GET /v1.45/containers/sbx/json HTTP/1.1\r\nHost: docker\r\nConnection: keep-alive\r\n\r\n"
    )
    smuggled = (
        b"POST /containers/worker/exec HTTP/1.1\r\nHost: docker\r\nContent-Length: 2\r\n\r\n{}"
    )

    answer, received = asyncio.run(_exchange(first + smuggled))

    assert answer.startswith(b"HTTP/1.1 200 OK") and answer.endswith(b'{"ok": true}')
    [forwarded] = received  # the pipelined request never reaches the daemon
    assert b"Connection: close" in forwarded and b"keep-alive" not in forwarded
    assert b"/containers/worker" not in forwarded


def test_a_refused_request_never_reaches_the_daemon() -> None:
    request = b"POST /containers/worker/exec HTTP/1.1\r\nHost: d\r\nContent-Length: 2\r\n\r\n{}"

    answer, received = asyncio.run(_exchange(request))

    assert answer.startswith(b"HTTP/1.1 403 Forbidden") and b"not a sandbox container" in answer
    assert received == []


@pytest.mark.parametrize(
    "request_bytes",
    [
        b"GET /containers/sbx/json HTTP/1.1\r\nX: a\nContent-Length: 5\r\n\r\n",
        b"GET /containers/sbx/json HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        b"GET /containers/sbx/json HTTP/1.1\r\nBad Header: x\r\n\r\n",
        b"GET /containers/sbx/json HTTP/2\r\n\r\n",
    ],
)
def test_an_ambiguous_request_is_refused_before_the_daemon(request_bytes: bytes) -> None:
    answer, received = asyncio.run(_exchange(request_bytes))

    assert answer.startswith((b"HTTP/1.1 400", b"HTTP/1.1 411")) and received == []


def test_an_exec_start_the_daemon_upgrades_carries_the_execs_streams() -> None:
    body = b'{"Tty": false, "Detach": false}'
    request = (
        b"POST /v1.45/exec/in-sbx/start HTTP/1.1\r\nHost: d\r\nConnection: Upgrade\r\n"
        b"Upgrade: tcp\r\nContent-Type: application/json\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )

    answer, received = asyncio.run(_exchange(request, then=b"stdin-bytes"))

    assert answer == b"echo:stdin-bytes"
    [forwarded] = received
    assert b"Upgrade: tcp" in forwarded and forwarded.endswith(body)


def test_the_daemon_receives_the_checked_document_not_the_bytes_sent() -> None:
    body = b'{"Cmd":["ls"],  "User":"10001:10001","Unused":false}'
    request = (
        b"POST /containers/sbx/exec HTTP/1.1\r\nHost: d\r\nContent-Length: "
        + str(len(body)).encode()
        + b"\r\n\r\n"
        + body
    )

    answer, received = asyncio.run(_exchange(request))

    assert answer.startswith(b"HTTP/1.1 200 OK")
    [forwarded] = received
    sent = b'{"Cmd": ["ls"], "User": "10001:10001"}'
    assert forwarded.endswith(b"\r\n\r\n" + sent)
    assert f"Content-Length: {len(sent)}".encode() in forwarded
