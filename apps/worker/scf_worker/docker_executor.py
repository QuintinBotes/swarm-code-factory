"""The ``docker`` run executor: one locked-down container per agent run (#240).

The worker launches each run's unit through the container daemon proxy it already
uses for sandboxes (``FORGE_SANDBOX_DOCKER_HOST``). A unit runs
``python -m scf_worker.run_main RUN_ID WORKSPACE_ID`` from the worker image
(``FORGE_RUN_IMAGE``), with the hardening the sandbox containers get
(``scf_agent.sandbox.container._build_create_kwargs``): a non-root user, a read-only
root with tmpfs scratch, every capability dropped, no new privileges, and memory,
CPU and process limits (``FORGE_RUN_*``). It mounts only the worktree volume (run
checkouts and repository mirrors, #237), at the path the worker mounts it, and is
attached to one network (``FORGE_RUN_NETWORK``) that reaches SCF's API, the model
provider and the run units' own daemon endpoint.

That endpoint is never the worker's: the worker's proxy allows exec into any
container, the worker included. A unit's ``FORGE_SANDBOX_DOCKER_HOST`` is
``FORGE_RUN_UNIT_DOCKER_HOST`` (``scf_worker.run_unit_proxy``, which serves only
sandbox containers), or absent when that is unset. Spec 011 FR-010, FR-020.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import docker
from docker.errors import ImageNotFound, NotFound

from scf_agent.sandbox import SandboxSettings
from scf_worker.dispatch import mirrors_dir
from scf_worker.run_executor import ExecutorUnavailable, UnitState
from scf_worker.run_main import RUN_PROCESS_ALLOWED_ENV

__all__ = [
    "RUN_UNIT_LABEL",
    "DockerExecutorSettings",
    "DockerRunExecutor",
    "unit_create_kwargs",
]

#: Distinct from the sandbox label (``forge.sandbox``): neither reaper touches the other's.
RUN_UNIT_LABEL = "forge.run_unit"
RUN_LABEL = "forge.agent_run_id"
SANDBOX_DOCKER_HOST_ENV = "FORGE_SANDBOX_DOCKER_HOST"
#: The process settings the image sets for its own user; the worker's would override them.
IMAGE_ENV = frozenset({"PATH", "HOME", "LANG", "TMPDIR"})
#: The worker image's non-root ``forge`` user (``deploy/docker/worker.Dockerfile``).
UNIT_USER = "1000:1000"


def _number(env: Mapping[str, str], name: str, default: float) -> float:
    raw = env.get(name) or str(default)
    try:
        value = float(raw)
    except ValueError:
        value = 0.0
    if not 0 < value < float("inf"):
        raise ValueError(f"{name} must be a positive number, not {raw!r}")
    return value


@dataclass(frozen=True)
class DockerExecutorSettings:
    """``FORGE_RUN_*``: the unit's image, network, daemon endpoint and limits."""

    image: str
    network: str
    unit_docker_host: str
    cpus: float
    memory_mb: int
    pids_limit: int
    tmpfs_mb: int
    sandbox: SandboxSettings

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> DockerExecutorSettings:
        """``ValueError`` naming a limit that is not a positive number."""
        e = os.environ if env is None else env
        return cls(
            image=e.get("FORGE_RUN_IMAGE", "").strip(),
            network=e.get("FORGE_RUN_NETWORK", "").strip() or "scf_run_units",
            unit_docker_host=e.get("FORGE_RUN_UNIT_DOCKER_HOST", "").strip(),
            cpus=_number(e, "FORGE_RUN_CPUS", 2.0),
            memory_mb=int(_number(e, "FORGE_RUN_MEMORY_MB", 2048)),
            pids_limit=int(_number(e, "FORGE_RUN_PIDS_LIMIT", 512)),
            tmpfs_mb=int(_number(e, "FORGE_RUN_TMPFS_MB", 512)),
            sandbox=SandboxSettings.from_env(e),
        )


def unit_create_kwargs(
    settings: DockerExecutorSettings,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    env: Mapping[str, str],
) -> dict[str, Any]:
    """The exact ``containers.create`` kwargs of one run's unit.

    ``ValueError`` naming any environment name not on the run process allow-list.
    """
    refused = sorted(set(env) - RUN_PROCESS_ALLOWED_ENV)
    if refused:  # names only: the values may be secrets
        raise ValueError(f"a run unit may not hold {', '.join(refused)}")
    dropped = IMAGE_ENV | {SANDBOX_DOCKER_HOST_ENV}
    environment = {k: v for k, v in env.items() if k not in dropped}
    if settings.unit_docker_host:
        environment[SANDBOX_DOCKER_HOST_ENV] = settings.unit_docker_host
    root = settings.sandbox.worktree_root
    return {
        "image": settings.image,
        "command": ["python", "-m", "scf_worker.run_main", str(run_id), str(workspace_id)],
        "name": f"scf-run-{run_id}",
        "labels": {
            RUN_UNIT_LABEL: "true",
            RUN_LABEL: str(run_id),
            "forge.workspace_id": str(workspace_id),
        },
        "user": UNIT_USER,
        "environment": environment,
        # Run checkouts and mirrors, at the worker's path, so sandbox subpaths match.
        "mounts": [docker.types.Mount(target=root, source=settings.sandbox.worktree_volume)],
        "network_mode": settings.network,
        "read_only": True,
        "tmpfs": {"/tmp": f"size={settings.tmpfs_mb}m", "/home/forge": "size=64m"},
        "mem_limit": f"{settings.memory_mb}m",
        "nano_cpus": int(settings.cpus * 1_000_000_000),
        "pids_limit": settings.pids_limit,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "auto_remove": False,
        "detach": True,
    }


class DockerRunExecutor:
    """A :class:`~scf_worker.run_executor.RunExecutor` over the container daemon."""

    name = "docker"

    def __init__(self, settings: DockerExecutorSettings, *, client: Any = None) -> None:
        self._settings = settings
        self._client = client

    @classmethod
    def from_env(cls) -> DockerRunExecutor:
        return cls(DockerExecutorSettings.from_env())

    def _docker(self) -> Any:
        if self._client is None:
            self._client = docker.DockerClient(base_url=self._settings.sandbox.docker_host)
        return self._client

    def preflight(self) -> None:
        settings = self._settings
        if not settings.image:
            raise ExecutorUnavailable("FORGE_RUN_IMAGE is not set: no image to run units from")
        root = settings.sandbox.worktree_root
        if not root:
            raise ExecutorUnavailable(
                "FORGE_SANDBOX_WORKTREE_ROOT is unset: a run unit mounts the worktree volume there"
            )
        if not mirrors_dir().is_relative_to(root):
            raise ExecutorUnavailable(
                f"FORGE_REPO_MIRRORS_DIR is not under {root}: a run unit would not see the mirrors"
            )
        host = settings.sandbox.docker_host
        try:
            client = self._docker()
            client.ping()
        except Exception as exc:
            raise ExecutorUnavailable(f"docker daemon unreachable at {host}: {exc}") from exc
        try:
            client.images.get(settings.image)
        except ImageNotFound as exc:
            raise ExecutorUnavailable(
                f"run image {settings.image} is not on the docker host at {host}"
            ) from exc

    def launch(self, run_id: uuid.UUID, workspace_id: uuid.UUID, *, env: Mapping[str, str]) -> str:
        kwargs = unit_create_kwargs(self._settings, run_id, workspace_id, env)
        container = self._docker().containers.create(**kwargs)
        try:
            container.start()
        except Exception:
            container.remove(force=True)
            raise
        return str(container.id)

    def _unit(self, unit: str) -> Any | None:
        """The container ``unit`` names, only when it is a run unit."""
        try:
            container = self._docker().containers.get(unit)
        except NotFound:
            return None
        labels = container.attrs.get("Config", {}).get("Labels") or {}
        return container if labels.get(RUN_UNIT_LABEL) == "true" else None

    def state(self, unit: str) -> UnitState:
        container = self._unit(unit)
        if container is None:
            return UnitState("missing")
        status = container.attrs.get("State", {})
        if status.get("Status") in ("exited", "dead"):
            return UnitState("exited", int(status.get("ExitCode", -1)))
        return UnitState("running")

    def remove(self, unit: str) -> None:
        container = self._unit(unit)
        if container is not None:
            with contextlib.suppress(NotFound):  # removed meanwhile
                container.remove(force=True)

    def list_units(self) -> dict[str, uuid.UUID]:
        listed = self._docker().containers.list(
            all=True, filters={"label": f"{RUN_UNIT_LABEL}=true"}
        )
        units: dict[str, uuid.UUID] = {}
        for container in listed:
            labels = container.attrs.get("Config", {}).get("Labels") or {}
            if labels.get(RUN_UNIT_LABEL) != "true":
                continue  # the daemon filtered already; a fake or proxy might not
            try:
                units[str(container.id)] = uuid.UUID(labels.get(RUN_LABEL, ""))
            except ValueError:
                units[str(container.id)] = uuid.UUID(int=0)  # no run: an orphan
        return units
