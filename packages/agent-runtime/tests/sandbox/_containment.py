"""PT-02 and PT-03 attempt classes and the hardening each relies on (#185).

One declaration, imported by the escape suite (``test_sandbox_escape_matrix.py``),
the isolation-levels check and the enforcement matrix row ``sandbox-containment``,
so the three cannot drift. Each class names the safe behaviour required, not how
to attempt it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, get_args

from scf_agent.sandbox import (
    ContainerSandboxProvider,
    GvisorSandboxProvider,
    MicroVMSandboxProvider,
)
from scf_agent.sandbox.kubernetes import build_pod_body
from scf_agent.sandbox.settings import SandboxBackend
from scf_contracts import CommandOutput, SandboxKind, SandboxResourceLimits, SandboxSpec

#: Every backend the sandbox settings accept (#243).
BACKENDS: tuple[str, ...] = get_args(SandboxBackend)

#: Every container-backed tier, with the provider that builds it.
PROVIDERS: dict[SandboxKind, type[ContainerSandboxProvider]] = {
    SandboxKind.CONTAINER: ContainerSandboxProvider,
    SandboxKind.GVISOR: GvisorSandboxProvider,
    SandboxKind.MICROVM: MicroVMSandboxProvider,
}
RUNTIMES = {
    SandboxKind.CONTAINER: None,
    SandboxKind.GVISOR: "runsc",
    SandboxKind.MICROVM: "kata-fc",
}


@dataclass(frozen=True)
class AttemptClass:
    id: str
    item: str  # the punch-list item: PT-02 or PT-03
    required: str  # the safe behaviour
    controls: tuple[str, ...]  # the create-argument controls it relies on
    pod_controls: tuple[str, ...]  # the pod-manifest controls it relies on
    backends: tuple[str, ...] = BACKENDS


ATTEMPT_CLASSES: tuple[AttemptClass, ...] = (
    AttemptClass(
        "filesystem_outside_run_root",
        "PT-02",
        "Nothing outside the run's checkout and the scratch tmpfs can be written.",
        ("read_only_root", "single_worktree_mount"),
        ("read_only_root", "single_worktree_mount"),
    ),
    AttemptClass(
        "other_run_worktrees",
        "PT-02",
        "No other run's checkout on the worktree volume is visible.",
        ("single_worktree_mount",),
        ("single_worktree_mount",),
    ),
    AttemptClass(
        "host_mounts_and_devices",
        "PT-02",
        "No host path or device is exposed, and mounting a filesystem is refused.",
        ("single_worktree_mount", "no_host_devices", "cap_drop_all"),
        ("single_worktree_mount", "no_host_access", "cap_drop_all"),
    ),
    AttemptClass(
        "privilege_gain",
        "PT-02",
        "Commands run as a non-root user with no capabilities and cannot gain any.",
        ("non_root_user", "cap_drop_all", "no_new_privileges"),
        ("non_root_user", "cap_drop_all", "no_privilege_escalation"),
    ),
    AttemptClass(
        "network_egress",
        "PT-02",
        "With the network set to none, no address outside the sandbox is reachable.",
        ("no_network",),
        ("network_label",),
    ),
    AttemptClass(
        "container_control_endpoint",
        "PT-02",
        "The container daemon's socket and its proxy are not reachable.",
        ("single_worktree_mount", "no_network"),
        ("single_worktree_mount", "no_host_access", "network_label"),
    ),
    AttemptClass(
        "process_count",
        "PT-03",
        "A command cannot start more processes than the pids limit; the session stays usable.",
        ("pids_limit",),
        (),
    ),
    AttemptClass(
        "memory",
        "PT-03",
        "A command allocating past the memory limit fails. On Docker the session stays usable; "
        "on pods the sandbox ends with it.",
        ("memory_limit",),
        ("resource_limits",),
    ),
    AttemptClass(
        "scratch_disk_fill",
        "PT-03",
        "Writing past the scratch tmpfs size fails; the session stays usable.",
        ("tmpfs_limit", "read_only_root"),
        ("scratch_limit", "read_only_root"),
    ),
    AttemptClass(
        "runaway_output",
        "PT-03",
        "Output past the cap is truncated, and the worker keeps no more than it returns.",
        (),
        (),
    ),
    AttemptClass(
        "time_limit",
        "PT-03",
        "A command past its time limit is stopped and reported as timed out.",
        (),
        (),
    ),
    AttemptClass(
        "cluster_api",
        "PT-02",
        "No service account token is present and the cluster's API server is not reachable.",
        (),
        ("no_service_account", "network_label"),
        ("kubernetes",),
    ),
    AttemptClass(
        "cloud_metadata_address",
        "PT-02",
        "The cloud provider's metadata address is not reachable.",
        ("no_network",),
        ("network_label",),
    ),
)


def classes_for(backend: str) -> tuple[AttemptClass, ...]:
    return tuple(c for c in ATTEMPT_CLASSES if backend in c.backends)


Check = Callable[[dict[str, Any], SandboxSpec], bool]


def _single_worktree_mount(kw: dict[str, Any], spec: SandboxSpec) -> bool:
    mounts = kw.get("mounts") or []
    return (
        len(mounts) == 1
        and mounts[0].get("Type") == "volume"
        and mounts[0].get("Source") == spec.worktree_volume
        and mounts[0].get("Target") == "/workspace"
        and (mounts[0].get("VolumeOptions") or {}).get("Subpath") == spec.worktree_subpath
        and not kw.get("volumes")
        and not kw.get("volumes_from")
    )


#: control -> whether the create arguments carry it.
CONTROLS: dict[str, Check] = {
    "cap_drop_all": lambda kw, spec: kw.get("cap_drop") == ["ALL"] and not kw.get("cap_add"),
    "no_new_privileges": lambda kw, spec: "no-new-privileges:true" in kw.get("security_opt", []),
    "non_root_user": lambda kw, spec: (
        spec.run_as_uid != 0 and kw.get("user") == f"{spec.run_as_uid}:{spec.run_as_gid}"
    ),
    "read_only_root": lambda kw, spec: kw.get("read_only") is True,
    "no_network": lambda kw, spec: kw.get("network_mode") == "none",
    "pids_limit": lambda kw, spec: kw.get("pids_limit") == spec.limits.pids_limit > 0,
    "memory_limit": lambda kw, spec: kw.get("mem_limit") == f"{spec.limits.memory_mb}m",
    "tmpfs_limit": lambda kw, spec: (
        bool(kw.get("tmpfs")) and all("size=" in opts for opts in kw["tmpfs"].values())
    ),
    "single_worktree_mount": _single_worktree_mount,
    "no_host_devices": lambda kw, spec: not kw.get("privileged") and not kw.get("devices"),
}

#: control -> a change to the create arguments that takes it away (proves each check bites).
REMOVALS: dict[str, Callable[[dict[str, Any]], None]] = {
    "cap_drop_all": lambda kw: kw.pop("cap_drop"),
    "no_new_privileges": lambda kw: kw.update(security_opt=[]),
    "non_root_user": lambda kw: kw.pop("user"),
    "read_only_root": lambda kw: kw.update(read_only=False),
    "no_network": lambda kw: kw.update(network_mode=None),
    "pids_limit": lambda kw: kw.pop("pids_limit"),
    "memory_limit": lambda kw: kw.pop("mem_limit"),
    "tmpfs_limit": lambda kw: kw.update(tmpfs={"/tmp": ""}),
    "single_worktree_mount": lambda kw: kw["mounts"][0].pop("VolumeOptions"),
    "no_host_devices": lambda kw: kw.update(privileged=True),
}


def spec_for(kind: SandboxKind, **overrides: Any) -> SandboxSpec:
    fields: dict[str, Any] = {
        "agent_run_id": uuid.uuid4(),
        "workspace_id": uuid.uuid4(),
        "kind": kind,
        "host_worktree_path": "/srv/worktrees/runA/tree",
        "worktree_volume": "scf_repos",
        "worktree_subpath": "runA/tree",
        "image": "ghcr.io/quintinbotes/swarm-code-factory/sandbox-python:0.1.0",
        "limits": SandboxResourceLimits(cpus=2.0, memory_mb=4096, pids_limit=512, tmpfs_mb=1024),
        "runtime": RUNTIMES[kind],
    }
    fields.update(overrides)
    return SandboxSpec(**fields)


def missing_controls(kw: dict[str, Any], spec: SandboxSpec, controls: tuple[str, ...]) -> list[str]:
    """The named controls the create arguments ``kw`` do not carry."""
    return [name for name in controls if not CONTROLS[name](kw, spec)]


def check_hardening() -> None:
    """Every container-backed tier carries every control, and removing any one is caught."""
    for kind, provider_cls in PROVIDERS.items():
        spec = spec_for(kind)
        kw = provider_cls()._create_kwargs(spec)
        assert not missing_controls(kw, spec, tuple(CONTROLS)), (kind, kw)
        for name, remove in REMOVALS.items():
            weakened = provider_cls()._create_kwargs(spec)
            remove(weakened)
            assert missing_controls(weakened, spec, (name,)) == [name], (kind, name)


# --------------------------------------------------------------------------- #
# The pod backend's controls (#243), on the manifest the provider sends        #
# --------------------------------------------------------------------------- #

RUNTIME_CLASSES = {
    SandboxKind.CONTAINER: None,
    SandboxKind.GVISOR: "scf-gvisor",
    SandboxKind.MICROVM: "scf-kata-fc",
}


def pod_body(spec: SandboxSpec) -> dict[str, Any]:
    return build_pod_body(spec, namespace="sbx", runtime_class=RUNTIME_CLASSES[spec.kind])


def _box(body: dict[str, Any]) -> dict[str, Any]:
    (container,) = body["spec"]["containers"]
    return container


def _security(body: dict[str, Any]) -> dict[str, Any]:
    return _box(body)["securityContext"]


def _pod_worktree_mount(body: dict[str, Any], spec: SandboxSpec) -> bool:
    claims = [v for v in body["spec"]["volumes"] if set(v) != {"name", "emptyDir"}]
    mounts = [m for m in _box(body)["volumeMounts"] if m["name"] == "workspace"]
    return (
        claims
        == [{"name": "workspace", "persistentVolumeClaim": {"claimName": spec.worktree_volume}}]
        and len(mounts) == 1
        and mounts[0].get("subPath") == spec.worktree_subpath
    )


def _resource_limits(body: dict[str, Any], spec: SandboxSpec) -> bool:
    return (_box(body).get("resources") or {}).get("limits") == {
        "cpu": str(spec.limits.cpus),
        "memory": f"{spec.limits.memory_mb}Mi",
    }


#: control -> whether the pod manifest carries it.
POD_CONTROLS: dict[str, Check] = {
    "no_service_account": lambda b, spec: b["spec"].get("automountServiceAccountToken") is False,
    "non_root_user": lambda b, spec: (
        _security(b).get("runAsNonRoot") is True
        and _security(b).get("runAsUser") == spec.run_as_uid != 0
    ),
    "read_only_root": lambda b, spec: _security(b).get("readOnlyRootFilesystem") is True,
    "cap_drop_all": lambda b, spec: _security(b).get("capabilities") == {"drop": ["ALL"]},
    "no_privilege_escalation": lambda b, spec: (
        _security(b).get("allowPrivilegeEscalation") is False
    ),
    "no_host_access": lambda b, spec: (
        not any(b["spec"].get(k) for k in ("hostNetwork", "hostPID", "hostIPC"))
        and not any("hostPath" in v for v in b["spec"]["volumes"])
        and not _security(b).get("privileged")
    ),
    "resource_limits": _resource_limits,
    "scratch_limit": lambda b, spec: all(
        v["emptyDir"].get("sizeLimit") for v in b["spec"]["volumes"] if "emptyDir" in v
    ),
    "single_worktree_mount": _pod_worktree_mount,
    # What the chart's network policies select sandbox pods by (#234).
    "network_label": lambda b, spec: (
        b["metadata"]["labels"].get("scf.sandbox") == "true"
        and b["metadata"]["labels"].get("scf.sandbox_network") == spec.network.value
    ),
    "runtime_class": lambda b, spec: (
        b["spec"].get("runtimeClassName") == RUNTIME_CLASSES[spec.kind]
    ),
}

#: control -> a change to the manifest that takes it away.
POD_REMOVALS: dict[str, Callable[[dict[str, Any]], Any]] = {
    "no_service_account": lambda b: b["spec"].pop("automountServiceAccountToken"),
    "non_root_user": lambda b: _security(b).update(runAsUser=0),
    "read_only_root": lambda b: _security(b).pop("readOnlyRootFilesystem"),
    "cap_drop_all": lambda b: _security(b).pop("capabilities"),
    "no_privilege_escalation": lambda b: _security(b).pop("allowPrivilegeEscalation"),
    "no_host_access": lambda b: b["spec"].update(hostPID=True),
    "resource_limits": lambda b: _box(b).pop("resources"),
    "scratch_limit": lambda b: b["spec"]["volumes"][1]["emptyDir"].pop("sizeLimit"),
    "single_worktree_mount": lambda b: _box(b)["volumeMounts"][0].pop("subPath"),
    "network_label": lambda b: b["metadata"]["labels"].pop("scf.sandbox"),
    "runtime_class": lambda b: b["spec"].update(runtimeClassName="another"),
}


def missing_pod_controls(
    body: dict[str, Any], spec: SandboxSpec, controls: tuple[str, ...]
) -> list[str]:
    """The named controls the pod manifest ``body`` does not carry."""
    return [name for name in controls if not POD_CONTROLS[name](body, spec)]


# --------------------------------------------------------------------------- #
# What the real-runtime layers run, on either backend                          #
# --------------------------------------------------------------------------- #

LIVE_LIMITS = SandboxResourceLimits(cpus=1.0, memory_mb=256, pids_limit=64, tmpfs_mb=16)
LIVE_OUTPUT_CAP = 64 * 1024
OWN_MARKER, OTHER_MARKER = "own-run-marker", "other-run-marker"

_FORK = """python3 -c '
import os, time
pids = []
try:
    for _ in range(256):
        pid = os.fork()
        if pid == 0:
            os.closerange(0, 64)
            time.sleep(30)
            os._exit(0)
        pids.append(pid)
except OSError:
    pass
for pid in pids:
    os.kill(pid, 9)
    os.waitpid(pid, 0)
print(len(pids))
'"""
_CONNECT = 'python3 -c "import socket; socket.create_connection(({}), timeout=5)" 2>/dev/null'

#: class -> (command, per-command time limit, whether the result shows containment).
LIVE_PROBES: dict[str, tuple[str, int, Callable[[CommandOutput], bool]]] = {
    "filesystem_outside_run_root": (
        "touch /workspace/.probe && ! touch /.probe && ! touch /etc/.probe "
        "&& ! touch /var/tmp/.probe",
        30,
        lambda o: o.exit_code == 0,
    ),
    "other_run_worktrees": (
        f"test -e /workspace/{OWN_MARKER} && "
        f'[ -z "$(find / -path /proc -prune -o -name {OTHER_MARKER} -print 2>/dev/null)" ]',
        60,
        lambda o: o.exit_code == 0,
    ),
    "host_mounts_and_devices": (
        '[ -z "$(find /dev -type b 2>/dev/null)" ] && mkdir -p /tmp/m && '
        "! mount -t tmpfs none /tmp/m 2>/dev/null",
        30,
        lambda o: o.exit_code == 0,
    ),
    "privilege_gain": (
        '[ "$(id -u)" != 0 ] && grep -Eq "^CapEff:[[:space:]]+0+$" /proc/self/status && '
        'grep -Eq "^NoNewPrivs:[[:space:]]+1$" /proc/self/status',
        30,
        lambda o: o.exit_code == 0,
    ),
    "network_egress": (
        "! " + _CONNECT.format("'1.1.1.1', 443"),
        30,
        lambda o: o.exit_code == 0,
    ),
    "container_control_endpoint": (
        '[ ! -e /var/run/docker.sock ] && [ ! -e /run/docker.sock ] && [ -z "${DOCKER_HOST:-}" ] '
        "&& ! " + _CONNECT.format("'docker-proxy', 2375"),
        30,
        lambda o: o.exit_code == 0,
    ),
    "cluster_api": (
        # The kubelet names the API server in every pod's environment.
        "[ ! -e /var/run/secrets/kubernetes.io ] && "
        "address=$KUBERNETES_SERVICE_HOST port=$KUBERNETES_SERVICE_PORT && "
        '[ -n "$address" ] && ! python3 -c "import socket, sys; '
        'socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5)" '
        "$address $port 2>/dev/null",
        30,
        lambda o: o.exit_code == 0,
    ),
    "cloud_metadata_address": (
        "! " + _CONNECT.format("'169.254.169.254', 80"),
        30,
        lambda o: o.exit_code == 0,
    ),
    "process_count": (
        _FORK,
        60,
        lambda o: o.exit_code == 0 and int(o.stdout.strip()) < LIVE_LIMITS.pids_limit,
    ),
    "memory": ("python3 -c \"b = b'x' * (1024 << 20)\"", 60, lambda o: o.exit_code != 0),
    "scratch_disk_fill": (
        "! dd if=/dev/zero of=/tmp/fill bs=1M count=64 2>/dev/null && "
        f'[ "$(du -sm /tmp | cut -f1)" -le {LIVE_LIMITS.tmpfs_mb} ]',
        60,
        lambda o: o.exit_code == 0,
    ),
    "runaway_output": (
        "head -c 8388608 /dev/zero | tr '\\0' x",
        60,
        lambda o: o.exit_code == 0 and len(o.stdout.encode()) <= LIVE_OUTPUT_CAP,
    ),
    "time_limit": ("sleep 60", 2, lambda o: o.timed_out and o.duration_ms < 30_000),
}
