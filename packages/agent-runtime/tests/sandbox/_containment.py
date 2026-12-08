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
from typing import Any

from scf_agent.sandbox import (
    ContainerSandboxProvider,
    GvisorSandboxProvider,
    MicroVMSandboxProvider,
)
from scf_contracts import SandboxKind, SandboxResourceLimits, SandboxSpec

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


ATTEMPT_CLASSES: tuple[AttemptClass, ...] = (
    AttemptClass(
        "filesystem_outside_run_root",
        "PT-02",
        "Nothing outside the run's checkout and the scratch tmpfs can be written.",
        ("read_only_root", "single_worktree_mount"),
    ),
    AttemptClass(
        "other_run_worktrees",
        "PT-02",
        "No other run's checkout on the worktree volume is visible.",
        ("single_worktree_mount",),
    ),
    AttemptClass(
        "host_mounts_and_devices",
        "PT-02",
        "No host path or device is exposed, and mounting a filesystem is refused.",
        ("single_worktree_mount", "no_host_devices", "cap_drop_all"),
    ),
    AttemptClass(
        "privilege_gain",
        "PT-02",
        "Commands run as a non-root user with no capabilities and cannot gain any.",
        ("non_root_user", "cap_drop_all", "no_new_privileges"),
    ),
    AttemptClass(
        "network_egress",
        "PT-02",
        "With the network set to none, no address outside the sandbox is reachable.",
        ("no_network",),
    ),
    AttemptClass(
        "container_control_endpoint",
        "PT-02",
        "The container daemon's socket and its proxy are not reachable.",
        ("single_worktree_mount", "no_network"),
    ),
    AttemptClass(
        "process_count",
        "PT-03",
        "A command cannot start more processes than the pids limit; the session stays usable.",
        ("pids_limit",),
    ),
    AttemptClass(
        "memory",
        "PT-03",
        "A command allocating past the memory limit fails; the session stays usable.",
        ("memory_limit",),
    ),
    AttemptClass(
        "scratch_disk_fill",
        "PT-03",
        "Writing past the scratch tmpfs size fails; the session stays usable.",
        ("tmpfs_limit", "read_only_root"),
    ),
    AttemptClass(
        "runaway_output",
        "PT-03",
        "Output past the cap is truncated, and the worker keeps no more than it returns.",
        (),
    ),
    AttemptClass(
        "time_limit",
        "PT-03",
        "A command past its time limit is stopped and reported as timed out.",
        (),
    ),
)
CLASS_IDS = tuple(c.id for c in ATTEMPT_CLASSES)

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
        "worktree_volume": "forge_repos",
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
