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
from scf_agent.sandbox.settings import DEFAULT_IMAGE_PYTHON
from scf_contracts import SandboxKind, SandboxNetwork, SandboxResourceLimits, SandboxSpec
from scf_worker.docker_executor import RUN_UNIT_LABEL
from scf_worker.run_unit_proxy import Decision, UnitPolicy, handle

IMAGE = DEFAULT_IMAGE_PYTHON
SETTINGS = SandboxSettings(worktree_volume="scf_repos", docker_host="tcp://127.0.0.1:1")
#: The calling unit's run and workspace, and its address on the run units' network.
RUN = uuid.UUID("00000000-0000-0000-0000-0000000002f0")
WS = uuid.UUID("00000000-0000-0000-0000-0000000002f1")
OTHER_RUN = uuid.UUID("00000000-0000-0000-0000-0000000002f2")
UNIT_IP = "172.30.0.5"
OTHER_UNIT_IP = "172.30.0.6"
OTHER_RUN_UNIT_IP = "172.30.0.7"


def _id(name: str) -> str:
    """A full 64-hex container or exec ID, distinct per ``name``."""
    return uuid.uuid5(uuid.NAMESPACE_DNS, name).hex * 2


def _sandbox(run: uuid.UUID | None, *, ws: uuid.UUID = WS, user: str = "10001:10001") -> Any:
    labels = {SANDBOX_LABEL: "true", "scf.workspace_id": str(ws)}
    labels |= {"scf.agent_run_id": str(run)} if run else {}
    return {"Config": {"Labels": labels, "User": user}}


SBX, ROOT_SBX, UID0_SBX = _id("sbx"), _id("root-sbx"), _id("uid0-sbx")
WORKER, UNIT, BOTH = _id("worker"), _id("unit"), _id("both")
OTHER_RUN_SBX, OTHER_WS_SBX = _id("other-run-sbx"), _id("other-ws-sbx")
WORKER_SBX, UNLABELLED_SBX = _id("worker-sbx"), _id("unlabelled-sbx")
IN_SBX, IN_WORKER, IN_OTHER = _id("in-sbx"), _id("in-worker"), _id("in-other")
OWN_NAME = f"scf-sbx-{RUN}"
CONTAINERS = {
    SBX: _sandbox(RUN),
    OWN_NAME: _sandbox(RUN),
    ROOT_SBX: _sandbox(RUN, user=""),
    UID0_SBX: _sandbox(RUN, user="0:10001"),
    WORKER: {"Config": {"Labels": {"com.docker.compose.service": "worker"}}},
    UNIT: {"Config": {"Labels": {RUN_UNIT_LABEL: "true", "scf.agent_run_id": str(RUN)}}},
    BOTH: {"Config": {"Labels": {**_sandbox(RUN)["Config"]["Labels"], RUN_UNIT_LABEL: "true"}}},
    # Another run's sandbox, in this workspace and in another one.
    OTHER_RUN_SBX: _sandbox(OTHER_RUN),
    f"scf-sbx-{OTHER_RUN}": _sandbox(OTHER_RUN),
    OTHER_WS_SBX: _sandbox(uuid.uuid4(), ws=uuid.uuid4()),
    # The worker's own sandboxes (inline runs): another run, or none named.
    WORKER_SBX: _sandbox(uuid.uuid4()),
    UNLABELLED_SBX: _sandbox(None),
}
EXECS = {
    IN_SBX: {"ContainerID": SBX},
    IN_WORKER: {"ContainerID": WORKER},
    IN_OTHER: {"ContainerID": OTHER_RUN_SBX},
}
UNITS = {
    UNIT_IP: CONTAINERS[UNIT],
    OTHER_RUN_UNIT_IP: {
        "Config": {"Labels": {RUN_UNIT_LABEL: "true", "scf.agent_run_id": str(OTHER_RUN)}}
    },
    # A unit with no usable run label is bound to no run.
    OTHER_UNIT_IP: {"Config": {"Labels": {RUN_UNIT_LABEL: "true", "scf.agent_run_id": "x"}}},
}


def _inspect(kind: str, ref: str) -> dict[str, Any] | None:
    return {"exec": EXECS, "unit": UNITS}.get(kind, CONTAINERS).get(ref)


POLICY = UnitPolicy(SETTINGS, _inspect)


def _decide(method: str, target: str, body: bytes, caller: str = UNIT_IP) -> Decision | str:
    return POLICY.decide(method, target, body, caller)


def _spec(kind: SandboxKind = SandboxKind.CONTAINER, run: uuid.UUID = RUN) -> SandboxSpec:
    return SandboxSpec(
        agent_run_id=run,
        workspace_id=WS,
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
    return _decide("POST", f"/v1.45/containers/create?name={OWN_NAME}", json.dumps(body).encode())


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


def test_a_policys_setup_joins_the_egress_network_under_its_registries_name_alone() -> None:
    """sandbox-proxy admits a setup by its container's name, so the name is the grant (#693)."""
    provider = ContainerSandboxProvider(client=object())
    spec = _spec().model_copy(
        update={
            "network": SandboxNetwork.EGRESS,
            "registries": ["npm", "pypi"],
            "deps_subpath": "runA/deps",
        }
    )
    body = json.dumps(_wire_body(provider, spec)).encode()

    def create(name: str) -> Decision | str:
        return _decide("POST", f"/v1.45/containers/create?name={name}", body)

    allowed = create(provider._create_kwargs(spec)["name"])
    assert isinstance(allowed, Decision), allowed
    mounts = json.loads(allowed.body)["HostConfig"]["Mounts"]
    assert [m["VolumeOptions"]["Subpath"] for m in mounts] == [
        f"runs/{RUN}/runA/tree",
        f"runs/{RUN}/runA/deps",
    ]
    # The run's ordinary sandbox has no network, whatever it asks for.
    assert create(OWN_NAME) == "a sandbox has no network"
    for name in (
        f"scf-setup-{RUN.hex}",
        f"scf-setup-{RUN.hex}.evil",
        f"scf-setup-{OTHER_RUN.hex}.npm",
        f"scf-setup-{RUN.hex}.npm&name={OWN_NAME}",
    ):
        assert isinstance(create(name), str), name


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
        (_set("Labels", {SANDBOX_LABEL: "true", "scf.agent_run_id": "../x"}), "the unit's run"),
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

    decided = _decide("POST", f"/v1.45/containers/create?name={OWN_NAME}", raw)

    assert isinstance(decided, str) and "more than once" in decided


def test_a_repeated_key_inside_a_nested_object_is_refused() -> None:
    body = json.dumps(_sandbox_body()).encode()
    raw = body.replace(
        b'"HostConfig": {', b'"HostConfig": {"Privileged": true, "privileged": 1, ', 1
    )

    assert "more than once" in str(_create_raw(raw))


def _create_raw(raw: bytes) -> Decision | str:
    return _decide("POST", f"/containers/create?name={OWN_NAME}", raw)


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
    assert isinstance(_decide("POST", f"/containers/{SBX}/exec", raw), str)


@pytest.mark.parametrize("container", [ROOT_SBX, UID0_SBX])
def test_an_exec_without_a_user_runs_as_its_containers_which_must_not_be_root(
    container: str,
) -> None:
    for body in (b'{"Cmd": ["sh"]}', b'{"Cmd": ["sh"], "User": ""}'):
        decided = _decide("POST", f"/containers/{container}/exec", body)

        assert isinstance(decided, str) and "non-root" in decided


def test_an_exec_without_a_user_in_a_non_root_sandbox_is_allowed() -> None:
    assert isinstance(_decide("POST", f"/containers/{SBX}/exec", b'{"Cmd": ["ls"]}'), Decision)


def test_what_is_forwarded_is_the_checked_document_not_the_bytes_received() -> None:
    raw = b'{ "Cmd" : ["ls"],\n "User":"10001:10001", "Unused": null }'

    decided = _decide("POST", f"/containers/{SBX}/exec", raw)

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
        lambda: api.exec_create(SBX, ["ls"], user="10001:10001", workdir="/workspace"),
        lambda: api.exec_start(IN_SBX),
    ):
        with contextlib.suppress(ConnectionError):
            call()

    assert [path for path, _ in sent] == [
        f"/v1.45/containers/{SBX}/exec",
        f"/v1.45/exec/{IN_SBX}/start",
    ]
    for path, body in sent:
        assert isinstance(_decide("POST", path, body), Decision), body


def test_a_sandbox_is_named_as_the_providers_name_it_never_like_a_run_unit() -> None:
    body = json.dumps(_sandbox_body()).encode()

    decided = _decide("POST", "/containers/create?name=scf-run-x", body)

    assert isinstance(decided, str) and "scf-sbx-" in decided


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
        ("GET", f"/v1.45/containers/{SBX}/json", b""),
        ("POST", f"/v1.45/containers/{SBX}/start", b""),
        ("POST", f"/containers/{SBX}/kill", b""),
        ("DELETE", f"/v1.45/containers/{SBX}?force=True&v=False", b""),
        ("POST", f"/containers/{SBX}/exec", b'{"Cmd": ["ls"], "User": "10001:10001"}'),
        ("POST", f"/v1.45/exec/{IN_SBX}/start", b'{"Tty": false, "Detach": false}'),
        ("GET", f"/v1.45/exec/{IN_SBX}/json", b""),
    ],
)
def test_a_unit_may_drive_its_sandbox_containers(method: str, target: str, body: bytes) -> None:
    assert isinstance(_decide(method, target, body), Decision)


@pytest.mark.parametrize(
    ("method", "target", "body"),
    [
        # The worker, a run unit and anything not labelled a sandbox are out of reach.
        ("POST", f"/v1.45/containers/{WORKER}/exec", b'{"Cmd": ["env"]}'),
        ("GET", f"/containers/{WORKER}/json", b""),
        ("POST", f"/containers/{WORKER}/kill", b""),
        ("DELETE", f"/containers/{UNIT}", b""),
        ("POST", f"/containers/{BOTH}/exec", b'{"Cmd": ["env"]}'),
        ("GET", f"/containers/{_id('nonexistent')}/json", b""),
        ("POST", f"/v1.45/exec/{IN_WORKER}/start", b'{"Detach": false}'),
        ("GET", f"/exec/{IN_WORKER}/json", b""),
        ("POST", f"/exec/{_id('nonexistent')}/start", b"{}"),
        # No privileged or root exec, even in a sandbox.
        ("POST", f"/containers/{SBX}/exec", b'{"Cmd": ["sh"], "Privileged": true}'),
        ("POST", f"/containers/{SBX}/exec", b'{"Cmd": ["sh"], "User": "0"}'),
        ("POST", f"/containers/{SBX}/exec", b'{"Cmd": ["sh"], "User": "root:root"}'),
        (
            "POST",
            f"/containers/{SBX}/exec",
            b'{"Cmd": ["sh"], "User": "10001"}',
        ),  # group 0 by default
        ("POST", f"/containers/{SBX}/exec", b'{"Cmd": ["sh"], "User": "10001:0"}'),
        ("POST", f"/containers/{SBX}/exec", b"not json"),
        ("POST", f"/containers/{SBX}/exec", b'{"User": 0, "Privileged": ["x"]}'),
        ("POST", f"/exec/{IN_SBX}/start", b"POST /containers/worker/exec HTTP/1.1\r\n"),
        # Routes a unit never needs.
        ("GET", "/containers/json?all=1", b""),
        ("PUT", f"/containers/{SBX}/archive?path=/", b""),
        ("GET", f"/containers/{SBX}/archive?path=/", b""),
        ("POST", f"/containers/{SBX}/update", b'{"Memory": 0}'),
        ("POST", f"/containers/{SBX}/rename?name=worker", b""),
        ("POST", "/images/create?fromImage=evil", b""),
        ("POST", "/networks/scf_run_units/connect", b"{}"),
        ("POST", "/build", b""),
        ("POST", "/volumes/create", b"{}"),
        # Path tricks.
        ("GET", f"/v1.45/containers/../containers/{WORKER}/json", b""),
        ("GET", f"/containers/{SBX}/json/../../worker/json", b""),
        ("GET", "/containers/sbx%2F..%2Fworker/json", b""),
        ("GET", f"//containers/{SBX}/json", b""),
        ("GET", f"http://docker/containers/{WORKER}/json", b""),
        ("GET", f"/containers/{SBX}/json#frag", b""),
    ],
)
def test_everything_else_is_refused(method: str, target: str, body: bytes) -> None:
    assert isinstance(_decide(method, target, body), str)


# --------------------------------------------------------------------------- #
# Each unit is bound to its own run                                           #
# --------------------------------------------------------------------------- #


def test_a_unit_may_name_its_own_sandbox_by_its_exact_name() -> None:
    assert isinstance(_decide("GET", f"/containers/{OWN_NAME}/json", b""), Decision)
    assert isinstance(_decide("POST", f"/containers/{OWN_NAME}/exec", b'{"Cmd": ["ls"]}'), Decision)


def test_a_unit_cannot_create_a_sandbox_for_another_run() -> None:
    other = _wire_body(ContainerSandboxProvider(), _spec(run=OTHER_RUN))
    own = _sandbox_body()

    for target, body in [
        (f"/containers/create?name=scf-sbx-{OTHER_RUN}", other),  # another run, its own name
        (f"/containers/create?name={OWN_NAME}", other),  # the unit's name, another run's label
        (f"/containers/create?name=scf-sbx-{OTHER_RUN}", own),  # its label, another's name
        ("/containers/create", own),  # no name: the daemon would pick one
        (f"/containers/create?name={OWN_NAME}&name=scf-sbx-{OTHER_RUN}", own),
    ]:
        decided = _decide("POST", target, json.dumps(body).encode())

        assert isinstance(decided, str), target
    # The other run's unit may not create this one's sandbox, nor reach it.
    assert isinstance(_create(own), Decision)
    raw = json.dumps(own).encode()
    target = f"/containers/create?name={OWN_NAME}"
    assert isinstance(_decide("POST", target, raw, OTHER_RUN_UNIT_IP), str)
    assert isinstance(_decide("GET", f"/containers/{SBX}/json", b"", OTHER_RUN_UNIT_IP), str)
    assert isinstance(
        _decide("GET", f"/containers/{OTHER_RUN_SBX}/json", b"", OTHER_RUN_UNIT_IP), Decision
    )


@pytest.mark.parametrize(
    "container",
    [OTHER_RUN_SBX, f"scf-sbx-{OTHER_RUN}", OTHER_WS_SBX, WORKER_SBX, UNLABELLED_SBX],
    ids=["other-run", "other-run-by-name", "other-workspace", "worker-created", "no-run-label"],
)
@pytest.mark.parametrize(
    ("method", "route", "body"),
    [
        ("GET", "/containers/{}/json", b""),
        ("POST", "/containers/{}/exec", b'{"Cmd": ["ls"], "User": "10001:10001"}'),
        ("POST", "/containers/{}/stop", b""),
        ("POST", "/containers/{}/kill", b""),
        ("DELETE", "/containers/{}?force=True", b""),
    ],
    ids=["inspect", "exec", "stop", "kill", "remove"],
)
def test_a_unit_cannot_reach_a_sandbox_that_is_not_its_runs(
    container: str, method: str, route: str, body: bytes
) -> None:
    assert isinstance(_decide(method, route.format(container), body), str)


def test_a_unit_cannot_start_or_inspect_an_exec_in_another_runs_sandbox() -> None:
    assert isinstance(_decide("POST", f"/exec/{IN_OTHER}/start", b"{}"), str)
    assert isinstance(_decide("GET", f"/exec/{IN_OTHER}/json", b""), str)


@pytest.mark.parametrize(
    ("method", "target", "body"),
    [
        ("GET", f"/containers/{SBX[:12]}/json", b""),
        ("GET", f"/containers/{SBX[:63]}/json", b""),
        ("POST", f"/containers/{SBX[:12]}/exec", b'{"Cmd": ["ls"]}'),
        ("DELETE", f"/containers/{SBX[:1]}", b""),
        ("POST", f"/exec/{IN_SBX[:12]}/start", b"{}"),
        ("GET", f"/exec/{IN_SBX[:12]}/json", b""),
        ("GET", f"/containers/{SBX.upper()}/json", b""),
        ("GET", f"/exec/{OWN_NAME}/json", b""),  # a name is a container's, never an exec's
    ],
)
def test_an_id_prefix_is_refused(method: str, target: str, body: bytes) -> None:
    def inspect(kind: str, ref: str) -> dict[str, Any] | None:
        # As the daemon: a prefix resolves to the one container or exec it starts.
        found = _inspect(kind, ref)
        if found is None and kind != "unit":
            table = EXECS if kind == "exec" else CONTAINERS
            matches = [key for key in table if key.startswith(ref.lower())]
            found = table[matches[0]] if len(matches) == 1 else None
        return found

    decided = UnitPolicy(SETTINGS, inspect).decide(method, target, body, UNIT_IP)

    assert isinstance(decided, str) and "full ID" in decided


@pytest.mark.parametrize("caller", ["10.0.0.9", "", OTHER_UNIT_IP, "127.0.0.1"])
@pytest.mark.parametrize(
    ("method", "target"),
    [("GET", "/_ping"), ("GET", "/version"), ("GET", f"/containers/{SBX}/json")],
)
def test_a_caller_that_is_no_run_unit_is_refused(caller: str, method: str, target: str) -> None:
    decided = _decide(method, target, b"", caller)

    assert isinstance(decided, str) and "not a running run unit" in decided


def test_a_container_at_the_callers_address_that_is_no_unit_is_refused() -> None:
    sandbox_at = {"10.0.0.7": CONTAINERS[SBX], "10.0.0.8": CONTAINERS[WORKER]}

    def inspect(kind: str, ref: str) -> dict[str, Any] | None:
        return sandbox_at.get(ref) if kind == "unit" else _inspect(kind, ref)

    policy = UnitPolicy(SETTINGS, inspect)
    for caller in sandbox_at:
        assert isinstance(policy.decide("GET", "/_ping", b"", caller), str)


def test_the_daemon_lookup_finds_the_one_running_unit_at_the_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scf_worker import run_unit_proxy

    def unit(run: uuid.UUID, ip: str, network: str = "scf_run_units") -> dict[str, Any]:
        return {"Id": _id(str(run)), "NetworkSettings": {"Networks": {network: {"IPAddress": ip}}}}

    listed = [
        unit(RUN, UNIT_IP),
        unit(OTHER_RUN, "10.0.0.9", network="elsewhere"),
        unit(uuid.UUID(int=1), "10.0.0.10"),
        unit(uuid.UUID(int=2), "10.0.0.10"),  # two at one address: neither is trusted
    ]

    class FakeAPI:
        def __init__(self, base_url: str) -> None:
            self.base_url = base_url

        def containers(self, filters: dict[str, str]) -> list[dict[str, Any]]:
            assert filters == {"label": f"{RUN_UNIT_LABEL}=true"}
            return listed

        def inspect_container(self, ref: str) -> dict[str, Any]:
            return {"Id": ref}

    monkeypatch.setattr(docker, "APIClient", FakeAPI)
    inspect = run_unit_proxy.daemon_inspect("tcp://docker-proxy:2375", "scf_run_units")

    assert inspect("unit", UNIT_IP) == {"Id": _id(str(RUN))}
    assert inspect("unit", "10.0.0.9") is None  # its address on another network
    assert inspect("unit", "10.0.0.10") is None
    assert inspect("unit", "") is None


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


async def _exchange(
    request: bytes | str, *, then: bytes = b"", unit_at_loopback: bool = True
) -> tuple[bytes, list[bytes]]:
    """``request`` sent to the proxy from loopback, where the run unit is unless told not."""
    units = {"127.0.0.1": CONTAINERS[UNIT]} if unit_at_loopback else {}

    def inspect(kind: str, ref: str) -> dict[str, Any] | None:
        return units.get(ref) if kind == "unit" else _inspect(kind, ref)

    async with FakeDaemon() as daemon:
        policy = UnitPolicy(SETTINGS, inspect)
        proxy = await asyncio.start_server(
            lambda r, w: handle(policy, daemon.url, r, w), "127.0.0.1", 0
        )
        port = proxy.sockets[0].getsockname()[1]
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(request.encode() if isinstance(request, str) else request)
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
        f"GET /v1.45/containers/{SBX}/json HTTP/1.1\r\nHost: d\r\nConnection: keep-alive\r\n\r\n"
    )
    smuggled = (
        f"POST /containers/{WORKER}/exec HTTP/1.1\r\nHost: d\r\nContent-Length: 2\r\n\r\n{{}}"
    )

    answer, received = asyncio.run(_exchange(first + smuggled))

    assert answer.startswith(b"HTTP/1.1 200 OK") and answer.endswith(b'{"ok": true}')
    [forwarded] = received  # the pipelined request never reaches the daemon
    assert b"Connection: close" in forwarded and b"keep-alive" not in forwarded
    assert WORKER.encode() not in forwarded


def test_a_refused_request_never_reaches_the_daemon() -> None:
    request = f"POST /containers/{WORKER}/exec HTTP/1.1\r\nHost: d\r\nContent-Length: 2\r\n\r\n{{}}"

    answer, received = asyncio.run(_exchange(request))

    assert answer.startswith(b"HTTP/1.1 403 Forbidden") and b"not a sandbox container" in answer
    assert received == []


def test_a_request_from_an_address_where_no_unit_runs_never_reaches_the_daemon() -> None:
    request = f"GET /containers/{SBX}/json HTTP/1.1\r\nHost: d\r\n\r\n"

    answer, received = asyncio.run(_exchange(request, unit_at_loopback=False))

    assert answer.startswith(b"HTTP/1.1 403 Forbidden") and b"not a running run unit" in answer
    assert received == []


@pytest.mark.parametrize(
    "request_text",
    [
        f"GET /containers/{SBX}/json HTTP/1.1\r\nX: a\nContent-Length: 5\r\n\r\n",
        f"GET /containers/{SBX}/json HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n",
        f"GET /containers/{SBX}/json HTTP/1.1\r\nBad Header: x\r\n\r\n",
        f"GET /containers/{SBX}/json HTTP/2\r\n\r\n",
    ],
)
def test_an_ambiguous_request_is_refused_before_the_daemon(request_text: str) -> None:
    answer, received = asyncio.run(_exchange(request_text))

    assert answer.startswith((b"HTTP/1.1 400", b"HTTP/1.1 411")) and received == []


def test_an_exec_start_the_daemon_upgrades_carries_the_execs_streams() -> None:
    body = b'{"Tty": false, "Detach": false}'
    head = (
        f"POST /v1.45/exec/{IN_SBX}/start HTTP/1.1\r\nHost: d\r\nConnection: Upgrade\r\n"
        f"Upgrade: tcp\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
    )
    request = head.encode() + body

    answer, received = asyncio.run(_exchange(request, then=b"stdin-bytes"))

    assert answer == b"echo:stdin-bytes"
    [forwarded] = received
    assert b"Upgrade: tcp" in forwarded and forwarded.endswith(body)


def test_the_daemon_receives_the_checked_document_not_the_bytes_sent() -> None:
    body = b'{"Cmd":["ls"],  "User":"10001:10001","Unused":false}'
    head = f"POST /containers/{SBX}/exec HTTP/1.1\r\nHost: d\r\nContent-Length: {len(body)}\r\n\r\n"

    answer, received = asyncio.run(_exchange(head.encode() + body))

    assert answer.startswith(b"HTTP/1.1 200 OK")
    [forwarded] = received
    sent = b'{"Cmd": ["ls"], "User": "10001:10001"}'
    assert forwarded.endswith(b"\r\n\r\n" + sent)
    assert f"Content-Length: {len(sent)}".encode() in forwarded
