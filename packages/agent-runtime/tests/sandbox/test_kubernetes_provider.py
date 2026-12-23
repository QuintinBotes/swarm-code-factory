"""Kubernetes pod sandbox backend (#233) against a fake Kubernetes API (no cluster).

Covers the issue's criteria 1 to 6: the backend setting and factory routing, the
hardened pod spec, the exec contract shared with the container provider, teardown
and label-scoped reaping, fail-closed preflight, and the isolation lattice on both
backends. A live kind test belongs to #234 and the pod escape suite to #243.
"""

from __future__ import annotations

import asyncio
import contextlib
import shlex
import shutil
import socket
import subprocess
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from _sandbox_fakes import FakeDockerClient, FakeObjectStore

from scf_agent.sandbox import (
    ContainerSandboxProvider,
    GvisorSandboxProvider,
    KubernetesSandboxProvider,
    LocalSandboxProvider,
    MicroVMSandboxProvider,
    SandboxExecError,
    SandboxRuntimeUnavailable,
    SandboxSettings,
    SandboxStartupError,
    build_sandbox_provider,
    reap_orphans,
    resolve_sandbox_settings,
)
from scf_agent.sandbox import kubernetes as kubernetes_module
from scf_agent.sandbox import microvm as microvm_module
from scf_agent.sandbox.kubernetes import _POLICY_CHECK
from scf_contracts import (
    SANDBOX_KIND_RANK,
    PolicySandboxBlock,
    SandboxKind,
    SandboxNetwork,
    SandboxResourceLimits,
    SandboxSpec,
    legacy_names,
)

NAMESPACE = "scf-sandbox"
RUNTIME_CLASSES = {SandboxKind.GVISOR: "scf-gvisor", SandboxKind.MICROVM: "scf-kata-fc"}
POD_KINDS = [SandboxKind.CONTAINER, SandboxKind.GVISOR, SandboxKind.MICROVM]


class FakeApiError(Exception):
    """Stands in for ``kubernetes.client.ApiException`` (carries an HTTP status)."""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status


@dataclass
class FakeExec:
    exit_code: int | None = 0
    stdout: bytes = b""
    stderr: bytes = b""


class FakeWS:
    """The exec websocket: all output arrives in one frame, then the socket closes."""

    def __init__(self, result: FakeExec) -> None:
        self._result = result
        self._open = True
        self._out, self._err = result.stdout, result.stderr
        self.closed = False

    def is_open(self) -> bool:
        return self._open

    def update(self, timeout: float = 0) -> None:
        self._open = False

    def peek_stdout(self) -> bool:
        return bool(self._out)

    def read_stdout(self) -> bytes:
        out, self._out = self._out, b""
        return out

    def peek_stderr(self) -> bool:
        return bool(self._err)

    def read_stderr(self) -> bytes:
        err, self._err = self._err, b""
        return err

    @property
    def returncode(self) -> int | None:
        return None if self._open else self._result.exit_code

    def close(self) -> None:
        self.closed = True


def _pod(
    name: str,
    *,
    labels: dict[str, str] | None,
    phase: str = "Running",
    age_s: float = 0,
    terminated_reason: str | None = None,
    waiting_reason: str | None = None,
    reason: str | None = None,
    exit_code: int = 137,
    deleting: bool = False,
) -> SimpleNamespace:
    terminated = (
        SimpleNamespace(reason=terminated_reason, exit_code=exit_code)
        if terminated_reason
        else None
    )
    waiting = SimpleNamespace(reason=waiting_reason, message="back-off") if waiting_reason else None
    return SimpleNamespace(
        metadata=SimpleNamespace(
            name=name,
            labels=labels,
            deletion_timestamp=datetime.now(UTC) if deleting else None,
            creation_timestamp=datetime.now(UTC) - timedelta(seconds=age_s),
        ),
        status=SimpleNamespace(
            phase=phase,
            reason=reason,
            message="low on memory" if reason else None,
            container_statuses=[
                SimpleNamespace(
                    state=SimpleNamespace(terminated=terminated, waiting=waiting),
                    last_state=SimpleNamespace(terminated=None),
                )
            ],
            conditions=[],
        ),
    )


@dataclass
class FakeKubernetes:
    """A scriptable CoreV1Api + NodeV1Api + pod exec, recording every call."""

    namespaces: set[str] = field(default_factory=lambda: {NAMESPACE})
    runtime_classes: set[str] = field(default_factory=lambda: set(RUNTIME_CLASSES.values()))
    reachable: bool = True
    #: What a name outside ``namespaces`` and ``runtime_classes`` answers (403: the
    #: worker's role names only its own objects).
    missing_status: int = 404
    start_phase: str = "Running"
    start_waiting_reason: str | None = None
    exec_results: list[FakeExec] = field(default_factory=list)
    pods: dict[str, SimpleNamespace] = field(default_factory=dict)
    #: The namespace of each pod that is not in NAMESPACE.
    pod_namespaces: dict[str, str] = field(default_factory=dict)
    created: list[dict[str, Any]] = field(default_factory=list)
    deleted: list[str] = field(default_factory=list)
    exec_calls: list[dict[str, Any]] = field(default_factory=list)
    #: What the check for the pod's network policy finds, and each command that ran it.
    policy_check: FakeExec = field(default_factory=lambda: FakeExec(stdout=b"blocked\n"))
    policy_checks: list[str] = field(default_factory=list)
    #: Whether the worker reaches the checked address, per connection (then: yes).
    worker_reaches: list[bool] = field(default_factory=list)
    connected: list[tuple[str, int]] = field(default_factory=list)

    def _api(self) -> None:
        if not self.reachable:
            raise ConnectionRefusedError("connection refused")

    def read_namespace(self, name: str) -> Any:
        self._api()
        if name not in self.namespaces:
            raise FakeApiError(self.missing_status)
        return SimpleNamespace(metadata=SimpleNamespace(name=name))

    def read_runtime_class(self, name: str) -> Any:
        self._api()
        if name not in self.runtime_classes:
            raise FakeApiError(self.missing_status)
        return SimpleNamespace(handler=name)

    def create_namespaced_pod(self, namespace: str, body: dict[str, Any]) -> Any:
        self._api()
        assert namespace == body["metadata"]["namespace"]
        self.created.append(body)
        name = body["metadata"]["name"]
        self.pod_namespaces[name] = namespace
        self.pods[name] = _pod(
            name,
            labels=body["metadata"]["labels"],
            phase=self.start_phase,
            waiting_reason=self.start_waiting_reason,
        )
        return self.pods[name]

    def read_namespaced_pod(self, name: str, namespace: str) -> Any:
        self._api()
        if name not in self.pods:
            raise FakeApiError(404)
        return self.pods[name]

    def delete_namespaced_pod(self, name: str, namespace: str, **kwargs: Any) -> None:
        self._api()
        assert self.pod_namespaces.get(name, NAMESPACE) == namespace
        self.deleted.append(name)
        self.pods.pop(name, None)

    def list_namespaced_pod(self, namespace: str, *, label_selector: str = "") -> Any:
        if namespace not in self.namespaces and self.missing_status == 403:
            raise FakeApiError(403)  # a missing namespace lists empty, a forbidden one fails
        # Ignores the selector on purpose: the provider must not rely on it alone.
        return SimpleNamespace(
            items=[
                pod
                for name, pod in self.pods.items()
                if self.pod_namespaces.get(name, NAMESPACE) == namespace
            ]
        )

    def pod_exec(self, name: str, namespace: str, **kwargs: Any) -> FakeWS:
        if "/dev/tcp/" in kwargs["command"][-1]:
            assert self.exec_calls == []  # nothing runs before the policy is in effect
            self.policy_checks.append(kwargs["command"][-1])
            return FakeWS(self.policy_check)
        self.exec_calls.append({"name": name, "namespace": namespace, **kwargs})
        return FakeWS(self.exec_results.pop(0) if self.exec_results else FakeExec())

    def connect(self, address: tuple[str, int], timeout: float) -> Any:
        self.connected.append(address)
        if self.worker_reaches and not self.worker_reaches.pop(0):
            raise ConnectionRefusedError("connection refused")
        peer = SimpleNamespace(getpeername=lambda: ("10.96.0.1", address[1]))
        return contextlib.nullcontext(peer)

    def clients(self) -> dict[str, Any]:
        return {
            "core_api": self,
            "node_api": self,
            "pod_exec": self.pod_exec,
            "connect": self.connect,
        }


@pytest.fixture(autouse=True)
def _in_a_cluster(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "10.96.0.1")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")


def _provider(
    kube: FakeKubernetes, kind: SandboxKind = SandboxKind.CONTAINER, **kwargs: Any
) -> KubernetesSandboxProvider:
    return KubernetesSandboxProvider(
        kind=kind,
        namespace=NAMESPACE,
        runtime_classes=RUNTIME_CLASSES,
        poll_seconds=0,
        **kube.clients(),
        **kwargs,
    )


def _spec(kind: SandboxKind = SandboxKind.CONTAINER, **overrides: Any) -> SandboxSpec:
    base: dict[str, Any] = {
        "agent_run_id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "kind": kind,
        "host_worktree_path": "/srv/scf/worktrees/runA/tree",
        "worktree_volume": "forge-worktrees",
        "worktree_subpath": "runA/tree",
        "image": "ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0",
        "limits": SandboxResourceLimits(cpus=1.5, memory_mb=2048, pids_limit=512, tmpfs_mb=256),
    }
    base.update(overrides)
    return SandboxSpec(**base)


# -- 1. the backend setting and factory routing ---------------------------------- #


def test_the_backend_defaults_to_docker_and_reads_kubernetes() -> None:
    assert SandboxSettings.from_env({}).backend == "docker"
    settings = SandboxSettings.from_env(
        {
            "SCF_SANDBOX_BACKEND": "kubernetes",
            "SCF_SANDBOX_K8S_NAMESPACE": "sbx",
            "SCF_SANDBOX_K8S_GVISOR_RUNTIME_CLASS": "gv",
            "SCF_SANDBOX_K8S_MICROVM_RUNTIME_CLASS": "kata",
            "SCF_SANDBOX_K8S_POD_START_TIMEOUT_SECONDS": "30",
            "SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS": "probe.example:80",
        }
    )
    assert settings.backend == "kubernetes"
    assert settings.k8s_namespace == "sbx"
    assert settings.k8s_gvisor_runtime_class == "gv"
    assert settings.k8s_microvm_runtime_class == "kata"
    assert settings.k8s_pod_start_timeout_seconds == 30
    assert settings.k8s_policy_check_address == "probe.example:80"


def test_an_unknown_backend_is_refused() -> None:
    with pytest.raises(ValueError, match="backend"):
        SandboxSettings.from_env({"SCF_SANDBOX_BACKEND": "podman"})


@pytest.mark.parametrize("kind", POD_KINDS)
def test_the_kubernetes_backend_serves_every_container_backed_kind_with_pods(
    kind: SandboxKind,
) -> None:
    settings = SandboxSettings(kind=kind, backend="kubernetes")
    provider = build_sandbox_provider(settings, kubernetes_clients=FakeKubernetes().clients())
    assert isinstance(provider, KubernetesSandboxProvider)
    assert provider.kind is kind  # the kind still names the isolation class


@pytest.mark.parametrize(
    ("kind", "runtime_class"),
    [(SandboxKind.CONTAINER, None), (SandboxKind.GVISOR, "gv"), (SandboxKind.MICROVM, "kata")],
)
async def test_gvisor_and_microvm_map_to_the_configured_runtime_class(
    kind: SandboxKind, runtime_class: str | None
) -> None:
    kube = FakeKubernetes(runtime_classes={"gv", "kata"})
    settings = SandboxSettings(
        kind=kind,
        backend="kubernetes",
        k8s_gvisor_runtime_class="gv",
        k8s_microvm_runtime_class="kata",
    )
    provider = build_sandbox_provider(settings, kubernetes_clients=kube.clients())
    session = await provider.create(_spec(kind))
    assert kube.created[0]["spec"].get("runtimeClassName") == runtime_class
    assert session.runtime == runtime_class


def test_the_worktree_tier_is_unaffected_by_the_backend(monkeypatch) -> None:
    monkeypatch.setenv("SCF_ENVIRONMENT", "development")
    settings = SandboxSettings(kind=SandboxKind.WORKTREE, backend="kubernetes")
    assert isinstance(build_sandbox_provider(settings), LocalSandboxProvider)


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        (SandboxKind.CONTAINER, ContainerSandboxProvider),
        (SandboxKind.GVISOR, GvisorSandboxProvider),
        (SandboxKind.MICROVM, MicroVMSandboxProvider),
    ],
)
def test_the_docker_backend_keeps_the_docker_providers(kind: SandboxKind, expected: type) -> None:
    provider = build_sandbox_provider(
        SandboxSettings(kind=kind), docker_client=FakeDockerClient(), run_preflight=False
    )
    assert type(provider) is expected


# -- 2. the hardened pod --------------------------------------------------------- #


async def test_create_starts_one_hardened_pod_in_the_namespace() -> None:
    kube = FakeKubernetes()
    spec = _spec()
    session = await _provider(kube).create(spec)

    assert len(kube.created) == 1
    body = kube.created[0]
    meta, pod = body["metadata"], body["spec"]
    assert meta["namespace"] == NAMESPACE
    assert meta["name"] == f"scf-sbx-{spec.agent_run_id}" == session.sandbox_id
    # Each label also under its pre-rename key until 0.2.0, so network policies an
    # operator wrote against forge.sandbox_network keep selecting the pod.
    for prefix in ("scf", "forge"):
        assert meta["labels"][f"{prefix}.sandbox"] == "true"
        assert meta["labels"][f"{prefix}.agent_run_id"] == str(spec.agent_run_id)
        assert meta["labels"][f"{prefix}.workspace_id"] == str(spec.workspace_id)
        assert meta["labels"][f"{prefix}.sandbox_network"] == "none"

    assert pod["automountServiceAccountToken"] is False
    assert pod["restartPolicy"] == "Never"
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 10001
    (container,) = pod["containers"]
    security = container["securityContext"]
    assert security["runAsNonRoot"] is True
    assert (security["runAsUser"], security["runAsGroup"]) == (10001, 10001)
    assert security["readOnlyRootFilesystem"] is True
    assert security["allowPrivilegeEscalation"] is False
    assert security["privileged"] is False
    assert security["capabilities"] == {"drop": ["ALL"]}
    assert container["resources"]["limits"] == {"cpu": "1.5", "memory": "2048Mi"}

    # The only writable mount that persists is the run's checkout; the rest is pod-private tmpfs.
    mounts = {m["name"]: m for m in container["volumeMounts"]}
    assert mounts["workspace"] == {
        "name": "workspace",
        "mountPath": "/workspace",
        "subPath": "runA/tree",
        "readOnly": False,
    }
    volumes = {v["name"]: v for v in pod["volumes"]}
    assert volumes["workspace"]["persistentVolumeClaim"] == {"claimName": "forge-worktrees"}
    assert volumes["tmp"]["emptyDir"] == {"medium": "Memory", "sizeLimit": "256Mi"}
    # Kubelet makes an emptyDir 1777, so HOME stays writable by the sandbox user (#660).
    assert volumes["home"]["emptyDir"]["medium"] == "Memory"
    assert all(set(v) <= {"name", "emptyDir", "persistentVolumeClaim"} for v in pod["volumes"])
    assert "hostNetwork" not in pod and "hostPID" not in pod


async def test_a_read_only_checkout_is_mounted_read_only() -> None:
    kube = FakeKubernetes()
    await _provider(kube).create(_spec(read_only_workspace=True))
    (container,) = kube.created[0]["spec"]["containers"]
    [workspace] = [m for m in container["volumeMounts"] if m["name"] == "workspace"]
    assert workspace["readOnly"] is True


@pytest.mark.parametrize("subpath", ["", "/", "../other", "runA/../.."])
async def test_a_pod_never_mounts_more_than_the_run_checkout(subpath: str) -> None:
    kube = FakeKubernetes()
    with pytest.raises(SandboxStartupError):
        await _provider(kube).create(_spec(worktree_subpath=subpath))
    assert kube.created == []


async def test_the_pod_carries_no_credential(monkeypatch) -> None:
    """FR-010: no secret reference or value reaches the pod spec."""
    monkeypatch.setenv("SCF_GITHUB_APP_ID", "99")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    kube = FakeKubernetes()
    await _provider(kube).create(_spec(env={"CI": "true"}))
    body = kube.created[0]
    (container,) = body["spec"]["containers"]
    assert container["env"] == [{"name": "CI", "value": "true"}]
    assert "envFrom" not in container
    blob = repr(body)
    for marker in ("valueFrom", "secret", "Secret", "sk-ant", "SCF_GITHUB", "hostPath"):
        assert marker not in blob


# -- 3. commands: the container provider's contract ------------------------------ #


async def test_run_command_shape_and_timeout() -> None:
    kube = FakeKubernetes(exec_results=[FakeExec(exit_code=124)])
    session = await _provider(kube).create(_spec())

    out = await session.run("pytest -q", cwd="/workspace", timeout_s=30)

    call = kube.exec_calls[0]
    quoted = shlex.quote("umask 0000; pytest -q")
    assert call["command"] == [
        "/bin/sh",
        "-lc",
        f"cd /workspace && timeout --kill-after=10s 30s sh -lc {quoted}",
    ]
    assert (call["name"], call["namespace"], call["container"]) == (
        session.sandbox_id,
        NAMESPACE,
        "sandbox",
    )
    assert call["tty"] is False and call["stdin"] is False
    assert out.timed_out is True
    assert out.exit_code == 124
    assert out.sandbox_kind is SandboxKind.CONTAINER
    assert out.container_id == session.sandbox_id


async def test_a_command_with_no_exit_status_is_an_error(monkeypatch) -> None:
    monkeypatch.setattr(kubernetes_module, "_ENDED_REPORT_SECONDS", 0)
    kube = FakeKubernetes(exec_results=[FakeExec(exit_code=None)])
    session = await _provider(kube).create(_spec())
    with pytest.raises(SandboxExecError, match="exit status is unknown"):
        await session.run("make test", cwd="/workspace", timeout_s=30)


@pytest.mark.parametrize("hangs", [False, True], ids=["no-status", "stream-stays-open"])
@pytest.mark.parametrize(
    ("ended", "why"),
    [
        ({"terminated_reason": "OOMKilled"}, r"memory limit of 2048 MiB \(OOMKilled\)"),
        ({"terminated_reason": "Error"}, r"exit code 137\), most likely at its memory limit"),
        ({"terminated_reason": "Error", "exit_code": 1}, r"Error \(exit code 1\)"),
        ({"terminated_reason": "Error", "deleting": True}, "it was deleted"),
        ({"phase": "Failed", "reason": "Evicted"}, "Evicted: low on memory"),
        (None, "it was deleted"),
    ],
    ids=["memory", "killed", "exit", "being-deleted", "evicted", "deleted"],
)
async def test_a_command_says_why_its_sandbox_ended(
    monkeypatch, ended: dict[str, Any] | None, why: str, hangs: bool
) -> None:
    monkeypatch.setattr(kubernetes_module, "_ENDED_POLL_SECONDS", 0)
    kube = FakeKubernetes(exec_results=[FakeExec(exit_code=None)])
    session = await _provider(kube).create(_spec())
    if hangs:  # the pod ended and nothing more comes, not even a close
        monkeypatch.setattr(FakeWS, "update", lambda self, timeout=0: None)
    if ended is None:
        kube.pods.clear()
    else:
        kube.pods[session.sandbox_id] = _pod(session.sandbox_id, labels={}, **ended)

    with pytest.raises(SandboxExecError, match=rf"{session.sandbox_id} has ended: .*{why}"):
        await asyncio.wait_for(session.run("make", cwd="/workspace", timeout_s=600), 5)


async def test_the_command_that_passes_the_memory_limit_says_so_and_keeps_its_output() -> None:
    kube = FakeKubernetes(exec_results=[FakeExec(exit_code=137, stdout=b"half", stderr=b"x")])
    session = await _provider(kube).create(_spec())
    running = kube.pods[session.sandbox_id]
    ended = _pod(session.sandbox_id, labels={}, terminated_reason="OOMKilled")
    reads = iter([running])  # the pod reports its end only after the command's
    kube.read_namespaced_pod = lambda name, namespace: next(reads, ended)  # type: ignore[method-assign]

    out = await session.run("make", cwd="/workspace", timeout_s=600)

    assert (out.exit_code, out.stdout, out.oom_killed) == (137, "half", True)
    assert "has ended: it passed its memory limit of 2048 MiB (OOMKilled)" in out.stderr


async def test_run_demux_stdout_stderr_and_exit_code() -> None:
    kube = FakeKubernetes(exec_results=[FakeExec(exit_code=3, stdout=b"out", stderr=b"err")])
    session = await _provider(kube).create(_spec())
    out = await session.run("echo hi", cwd="/workspace/src", timeout_s=30)
    assert (out.stdout, out.stderr, out.exit_code, out.timed_out) == ("out", "err", 3, False)
    assert kube.exec_calls[0]["command"][-1].startswith("cd /workspace/src && ")


async def test_exec_env_is_exactly_what_the_caller_passes() -> None:
    kube = FakeKubernetes()
    session = await _provider(kube).create(_spec())
    await session.run("env", cwd="/workspace", timeout_s=10, env={"PIP_NO_INPUT": "1"})
    assert kube.exec_calls[0]["command"][-1].startswith("cd /workspace && env PIP_NO_INPUT=1 ")


async def test_a_working_directory_outside_the_workspace_is_refused() -> None:
    kube = FakeKubernetes()
    session = await _provider(kube).create(_spec())
    with pytest.raises(SandboxExecError):
        await session.run("ls", cwd="/etc", timeout_s=10)
    assert kube.exec_calls == []


async def test_oom_killed_reported() -> None:
    kube = FakeKubernetes(exec_results=[FakeExec(exit_code=137)])
    session = await _provider(kube).create(_spec())
    kube.pods[session.sandbox_id].status.container_statuses[0].state.terminated = SimpleNamespace(
        reason="OOMKilled"
    )
    out = await session.run("python eat_ram.py", cwd="/workspace", timeout_s=30)
    assert out.oom_killed is True
    assert out.exit_code == 137


async def test_output_over_the_cap_is_offloaded() -> None:
    store = FakeObjectStore()
    kube = FakeKubernetes(exec_results=[FakeExec(stdout=b"x" * 5000)])
    session = await _provider(kube, artifact_store=store, output_cap_bytes=1000).create(_spec())
    out = await session.run("yes", cwd="/workspace", timeout_s=10)
    assert len(out.stdout.encode()) <= 1000
    assert out.stdout_artifact_ref is not None
    assert list(store.objects.values()) == [b"x" * 5000]


async def test_setup_commands_run_in_the_pod() -> None:
    kube = FakeKubernetes()
    await _provider(kube).create(_spec(setup_commands=["pip install -e ."]))
    assert "pip install -e ." in kube.exec_calls[0]["command"][-1]


# -- 4. teardown and reaping ----------------------------------------------------- #


async def test_teardown_deletes_the_pod() -> None:
    kube = FakeKubernetes()
    session = await _provider(kube).create(_spec())
    await session.teardown(reason="completed")
    assert kube.deleted == [session.sandbox_id]
    assert kube.pods == {}


async def test_reap_deletes_finished_and_unknown_runs_and_nothing_else() -> None:
    kube = FakeKubernetes()
    label = {"scf.sandbox": "true"}
    old = {"forge.sandbox": "true"}  # pods a worker started before the rename
    kube.pods = {
        p.metadata.name: p
        for p in [
            _pod("live", labels={**label, "scf.agent_run_id": "run-live"}),
            _pod("old-live", labels={**old, "forge.agent_run_id": "run-live"}),
            _pod("terminal", labels={**old, "forge.agent_run_id": "run-done"}, age_s=600),
            # A finished run's checks open a sandbox under the same run id, after its end.
            _pod("its-checks", labels={**label, "scf.agent_run_id": "run-done"}, age_s=100),
            _pod("ended", labels={**old, "forge.agent_run_id": "run-x"}, phase="Failed"),
            _pod("no-run", labels=label),
            _pod("expired", labels={**label, "scf.agent_run_id": "run-old"}, age_s=10_000),
            _pod("someone-else", labels={"app": "web"}, phase="Succeeded"),
            _pod("unlabelled", labels=None, age_s=10_000),
        ]
    }
    provider = _provider(kube, max_ttl_seconds=3600)

    ended = datetime.now(UTC) - timedelta(seconds=120)
    removed = await reap_orphans(provider, ended_runs={"run-done": ended})

    assert removed == 4
    assert sorted(kube.deleted) == ["ended", "expired", "no-run", "terminal"]
    assert sorted(kube.pods) == ["its-checks", "live", "old-live", "someone-else", "unlabelled"]


# -- 5. preflight fails closed --------------------------------------------------- #


async def test_preflight_fails_when_the_api_is_unreachable() -> None:
    with pytest.raises(SandboxStartupError, match="unreachable"):
        await _provider(FakeKubernetes(reachable=False)).preflight()


async def test_preflight_fails_when_the_namespace_is_missing() -> None:
    with pytest.raises(SandboxStartupError, match=r"scf-sandbox.*does not exist"):
        await _provider(FakeKubernetes(namespaces=set())).preflight()


@pytest.mark.parametrize("kind", [SandboxKind.GVISOR, SandboxKind.MICROVM])
async def test_preflight_fails_when_the_runtime_class_is_missing(kind: SandboxKind) -> None:
    kube = FakeKubernetes(runtime_classes=set())
    with pytest.raises(SandboxRuntimeUnavailable, match=RUNTIME_CLASSES[kind]):
        await _provider(kube, kind).preflight()
    with pytest.raises(SandboxRuntimeUnavailable):
        await _provider(kube, kind).create(_spec(kind))
    assert kube.created == []  # never a pod under the cluster's default (weaker) runtime


async def test_a_role_that_cannot_read_runtime_classes_still_requests_the_tier() -> None:
    """The chart's role is namespaced (#234); the API server refuses an unknown class."""
    kube = FakeKubernetes(runtime_classes=set(), missing_status=403)
    await _provider(kube, SandboxKind.GVISOR).create(_spec(SandboxKind.GVISOR))
    assert kube.created[0]["spec"]["runtimeClassName"] == "scf-gvisor"


@pytest.mark.parametrize("kind", [SandboxKind.GVISOR, SandboxKind.MICROVM])
def test_the_factory_preflights_kernel_tiers_at_build(kind: SandboxKind) -> None:
    with pytest.raises(SandboxRuntimeUnavailable):
        build_sandbox_provider(
            SandboxSettings(kind=kind, backend="kubernetes"),
            kubernetes_clients=FakeKubernetes(runtime_classes=set()).clients(),
        )


async def test_a_pod_that_cannot_start_fails_with_the_reason_and_is_deleted() -> None:
    kube = FakeKubernetes(start_phase="Pending", start_waiting_reason="ImagePullBackOff")
    with pytest.raises(SandboxStartupError, match="ImagePullBackOff"):
        await _provider(kube).create(_spec())
    assert len(kube.deleted) == 1 and kube.pods == {}


async def test_a_pod_still_pending_at_the_deadline_fails_and_is_deleted() -> None:
    kube = FakeKubernetes(start_phase="Pending")
    with pytest.raises(SandboxStartupError, match="did not start"):
        await _provider(kube, pod_start_timeout_seconds=0).create(_spec())
    assert kube.pods == {}


# -- 5b. no session before the pod's network policy is in effect ------------------- #


@pytest.mark.parametrize("network", list(SandboxNetwork))
async def test_a_session_waits_until_the_network_policy_is_in_effect(
    network: SandboxNetwork,
) -> None:
    kube = FakeKubernetes()
    session = await _provider(kube).create(_spec(network=network, setup_commands=["make setup"]))
    [check] = kube.policy_checks
    assert "10.96.0.1 443" in check
    assert kube.connected == [("10.96.0.1", 443)] * 2  # the worker reaches it before and after
    assert len(kube.exec_calls) == 1  # the setup command, after the check
    assert list(kube.pods) == [session.sandbox_id]


@pytest.mark.parametrize(
    ("check", "reason"),
    [
        (FakeExec(stdout=b"open\n"), "still reaches 10.96.0.1 port 443"),
        (FakeExec(stdout=b"unknown\n"), "needs bash and timeout"),
        (FakeExec(exit_code=127, stderr=b"bash: not found"), "bash: not found"),
        (FakeExec(exit_code=None), "exit status is unknown"),
    ],
    ids=["no-policy-in-time", "no-connection-tried", "no-bash", "exec-failed"],
)
async def test_a_pod_without_its_network_policy_is_refused_and_deleted(
    check: FakeExec, reason: str
) -> None:
    kube = FakeKubernetes(policy_check=check)
    with pytest.raises(SandboxStartupError, match=reason):
        await _provider(kube).create(_spec(setup_commands=["make setup"]))
    assert kube.exec_calls == []
    assert len(kube.deleted) == 1 and kube.pods == {}


async def test_an_address_that_stops_answering_does_not_pass_for_a_blocked_one() -> None:
    kube = FakeKubernetes(worker_reaches=[True, False])
    with pytest.raises(SandboxStartupError, match=r"cannot reach 10\.96\.0\.1 port 443 either"):
        await _provider(kube).create(_spec())
    assert len(kube.deleted) == 1 and kube.pods == {}


async def test_no_pod_starts_when_the_policy_could_not_be_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    kube = FakeKubernetes(worker_reaches=[False])
    with pytest.raises(SandboxStartupError, match="cannot reach"):
        await _provider(kube).create(_spec())
    monkeypatch.delenv("KUBERNETES_SERVICE_HOST")
    with pytest.raises(SandboxStartupError, match="SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS"):
        await _provider(kube).create(_spec())
    assert kube.created == []
    await _provider(kube, policy_check_address="scf-api.scf:8000").create(_spec())
    assert kube.connected[-2:] == [("scf-api.scf", 8000), ("10.96.0.1", 8000)]


def test_the_policy_check_tells_an_open_address_from_a_closed_one() -> None:
    bash = shutil.which("bash")
    assert bash is not None

    def check(port: int, *, path: str | None = None) -> str:
        command = [bash, "-c", _POLICY_CHECK, "_", "127.0.0.1", str(port), "2"]
        env = {"PATH": path} if path else None
        return subprocess.run(command, capture_output=True, text=True, env=env).stdout.strip()

    with socket.create_server(("127.0.0.1", 0)) as server:
        port = server.getsockname()[1]
        assert check(port) == "open"
    assert check(port) == "blocked"
    assert check(port, path="/nowhere") == "unknown"  # no timeout: nothing was tried


async def test_a_missing_client_library_fails_closed(monkeypatch) -> None:
    monkeypatch.setitem(sys.modules, "kubernetes", None)  # import fails as if not installed
    provider = KubernetesSandboxProvider(
        kind=SandboxKind.CONTAINER, namespace=NAMESPACE, runtime_classes=RUNTIME_CLASSES
    )
    with pytest.raises(SandboxStartupError, match=r"scf-agent\[kubernetes\]"):
        await provider.preflight()


# -- 6. the isolation lattice is backend-independent ----------------------------- #


@pytest.fixture
def _kvm(monkeypatch) -> None:
    monkeypatch.setattr(microvm_module, "kvm_present", lambda device: True)


@pytest.mark.parametrize("workspace_min", POD_KINDS)
@pytest.mark.parametrize("policy", [None, *SandboxKind])
@pytest.mark.usefixtures("_kvm")
def test_the_lattice_gives_the_same_answers_on_both_backends(
    workspace_min: SandboxKind, policy: SandboxKind | None
) -> None:
    block = PolicySandboxBlock(isolation=policy.value) if policy else None
    answers = []
    for backend in ("docker", "kubernetes"):
        settings = SandboxSettings(kind=workspace_min, backend=backend)
        spec = resolve_sandbox_settings(
            settings,
            block,
            language="python",
            agent_run_id=uuid.uuid4(),
            workspace_id=uuid.uuid4(),
            host_worktree_path="/srv/scf/worktrees/run/tree",
        )
        provider = build_sandbox_provider(
            settings.model_copy(update={"kind": spec.kind}),
            docker_client=FakeDockerClient(registered_runtimes=("runc", "runsc", "kata-fc")),
            kubernetes_clients=FakeKubernetes().clients(),
        )
        answers.append((spec.kind, spec.network, provider.kind))
    assert answers[0] == answers[1]
    assert SANDBOX_KIND_RANK[answers[0][0]] >= SANDBOX_KIND_RANK[workspace_min]
    assert answers[0][1] is SandboxNetwork.NONE


# -- 7. a cluster set up before the rename ---------------------------------------- #

OLD_NAMES = {"forge-sandbox", "forge-gvisor", "forge-kata-fc"}


@pytest.mark.parametrize("missing_status", [404, 403])
@pytest.mark.parametrize("kind", POD_KINDS)
async def test_a_cluster_from_before_the_rename_keeps_its_namespace_and_runtime_classes(
    kind: SandboxKind,
    missing_status: int,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(legacy_names, "_warned", set())
    kube = FakeKubernetes(
        namespaces={"forge-sandbox"}, runtime_classes=OLD_NAMES, missing_status=missing_status
    )
    settings = SandboxSettings(kind=kind, backend="kubernetes")
    provider = build_sandbox_provider(settings, kubernetes_clients=kube.clients())

    await provider.create(_spec(kind))

    body = kube.created[0]
    assert body["metadata"]["namespace"] == "forge-sandbox"
    expected = {SandboxKind.GVISOR: "forge-gvisor", SandboxKind.MICROVM: "forge-kata-fc"}
    assert body["spec"].get("runtimeClassName") == expected.get(kind)
    assert "use 'scf-sandbox'" in caplog.text


async def test_the_new_names_win_once_they_exist() -> None:
    kube = FakeKubernetes(
        namespaces={NAMESPACE, "forge-sandbox"},
        runtime_classes=set(RUNTIME_CLASSES.values()) | OLD_NAMES,
    )
    settings = SandboxSettings(kind=SandboxKind.GVISOR, backend="kubernetes")
    provider = build_sandbox_provider(settings, kubernetes_clients=kube.clients())

    await provider.create(_spec(SandboxKind.GVISOR))

    assert kube.created[0]["metadata"]["namespace"] == NAMESPACE
    assert kube.created[0]["spec"]["runtimeClassName"] == "scf-gvisor"


async def test_a_configured_namespace_never_falls_back_to_the_old_one() -> None:
    kube = FakeKubernetes(namespaces={"forge-sandbox"})
    settings = SandboxSettings(
        kind=SandboxKind.CONTAINER, backend="kubernetes", k8s_namespace="mine"
    )
    provider = build_sandbox_provider(settings, kubernetes_clients=kube.clients())
    with pytest.raises(SandboxStartupError, match=r"'mine' does not exist"):
        await provider.preflight()


async def test_the_reaper_also_sweeps_the_namespace_from_before_the_rename() -> None:
    kube = FakeKubernetes(namespaces={NAMESPACE, "forge-sandbox"})
    old = {"forge.sandbox": "true", "forge.agent_run_id": "run-done"}
    kube.pods = {
        "old-ns": _pod("old-ns", labels=old, age_s=600),
        "new-ns": _pod("new-ns", labels={"scf.sandbox": "true"}),
    }
    kube.pod_namespaces = {"old-ns": "forge-sandbox"}
    settings = SandboxSettings(kind=SandboxKind.CONTAINER, backend="kubernetes")
    provider = build_sandbox_provider(settings, kubernetes_clients=kube.clients())

    removed = await reap_orphans(provider, ended_runs={"run-done": datetime.now(UTC)})

    assert removed == 2
    assert sorted(kube.deleted) == ["new-ns", "old-ns"]


async def test_the_reaper_works_when_the_role_covers_only_the_old_namespace() -> None:
    kube = FakeKubernetes(namespaces={"forge-sandbox"}, missing_status=403)
    kube.pods = {"old-ns": _pod("old-ns", labels={"forge.sandbox": "true"})}
    kube.pod_namespaces = {"old-ns": "forge-sandbox"}
    settings = SandboxSettings(kind=SandboxKind.CONTAINER, backend="kubernetes")
    provider = build_sandbox_provider(settings, kubernetes_clients=kube.clients())

    assert await reap_orphans(provider) == 1
    assert kube.deleted == ["old-ns"]
