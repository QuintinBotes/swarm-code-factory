"""The ``docker`` run executor: one locked-down container per agent run (#240).

The worker launches each run's unit through the container daemon proxy it already
uses for sandboxes (``SCF_SANDBOX_DOCKER_HOST``). A unit runs
``python -m scf_worker.run_main RUN_ID WORKSPACE_ID`` from the worker image
(``SCF_RUN_IMAGE``), with the hardening the sandbox containers get
(``scf_agent.sandbox.container._build_create_kwargs``): a non-root user, a read-only
root with tmpfs scratch, every capability dropped, no new privileges, and memory,
CPU and process limits (``SCF_RUN_*``). It is attached to one network
(``SCF_RUN_NETWORK``) that reaches SCF's API, the model provider and the run units'
own daemon endpoint.

Of the worktree volume (#237) a unit mounts two directories, at the paths the worker
sees them: its run's own area, ``runs/<run>`` (read-write), and the mirror of its
run's repository, ``mirrors/<workspace>/<owner>/<name>`` (read-only; none for a run
without a repository). Before the unit starts the worker clears any area an earlier
launch of the run left and clones that mirror into it (``--shared``: the objects
stay in the mirror; never a hardlinked clone, whose object files the unit would own),
and the unit works there: its ``SCF_REPO_MIRRORS_DIR`` and
``SCF_SANDBOX_WORKTREE_ROOT`` point into the area, and its daemon endpoint mounts
a sandbox only inside it. The unit leaves the commits it added to its branch in one
``git bundle`` file in the area; at close-out the worker copies that file out,
verifies it and fetches the branch from the copy into its mirror, fast-forward only.
It never reads the area's repositories, whose object stores the unit could point
elsewhere. Removing the unit removes the area, also when the unit is already gone,
and the reconciler sweeps areas no open run owns. No unit can write a mirror, read
another repository's, or reach another run's checkout or another workspace's files.

That endpoint is never the worker's: the worker's proxy allows exec into any
container, the worker included. A unit's ``SCF_SANDBOX_DOCKER_HOST`` is
``SCF_RUN_UNIT_DOCKER_HOST`` (``scf_worker.run_unit_proxy``, which serves only
sandbox containers), or absent when that is unset. Spec 011 FR-010, FR-020.
"""

from __future__ import annotations

import contextlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docker
from docker.errors import ImageNotFound, NotFound

from scf_agent.sandbox import SandboxSettings
from scf_agent.sandbox.container import RUN_ID_LABEL as RUN_LABEL
from scf_agent.sandbox.container import SANDBOX_LABEL
from scf_contracts import env as scf_env
from scf_worker.run_areas import (
    RUN_UNIT_LABEL,
    RUNS_DIR,
    RunAreas,
    positive_number,
    repository_mirror,
    run_area,
    unit_env,
)
from scf_worker.run_executor import ExecutorUnavailable, UnitState

__all__ = [
    "RUN_UNIT_LABEL",
    "DockerExecutorSettings",
    "DockerRunExecutor",
    "unit_create_kwargs",
]

SANDBOX_DOCKER_HOST_ENV = "SCF_SANDBOX_DOCKER_HOST"
#: The worker image's non-root ``scf`` user (``deploy/docker/worker.Dockerfile``).
UNIT_USER = "1000:1000"


@dataclass(frozen=True)
class DockerExecutorSettings:
    """``SCF_RUN_*``: the unit's image, network, daemon endpoint and limits."""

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
        e = scf_env.environ(env)
        return cls(
            image=e.get("SCF_RUN_IMAGE", "").strip(),
            network=e.get("SCF_RUN_NETWORK", "").strip() or "scf_run_units",
            unit_docker_host=e.get("SCF_RUN_UNIT_DOCKER_HOST", "").strip(),
            cpus=positive_number(e, "SCF_RUN_CPUS", 2.0),
            memory_mb=int(positive_number(e, "SCF_RUN_MEMORY_MB", 2048)),
            pids_limit=int(positive_number(e, "SCF_RUN_PIDS_LIMIT", 512)),
            tmpfs_mb=int(positive_number(e, "SCF_RUN_TMPFS_MB", 512)),
            sandbox=SandboxSettings.from_env(e),
        )


def unit_create_kwargs(
    settings: DockerExecutorSettings,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    env: Mapping[str, str],
    repository: str | None = None,
) -> dict[str, Any]:
    """The exact ``containers.create`` kwargs of one run's unit, for its ``repository``.

    ``ValueError`` naming any environment name not on the run process allow-list.
    """
    area = run_area(settings.sandbox.worktree_root, run_id)
    environment = unit_env(
        settings.sandbox.worktree_root,
        run_id,
        env,
        {SANDBOX_DOCKER_HOST_ENV: settings.unit_docker_host},
    )
    mounts = [_volume_mount(settings, area, read_only=False)]
    if repository:
        mirror = repository_mirror(workspace_id, repository)
        mounts.append(_volume_mount(settings, mirror, read_only=True))
    return {
        "image": settings.image,
        "command": ["python", "-m", "scf_worker.run_main", str(run_id), str(workspace_id)],
        "name": f"scf-run-{run_id}",
        "labels": {
            RUN_UNIT_LABEL: "true",
            RUN_LABEL: str(run_id),
            "scf.workspace_id": str(workspace_id),
        },
        "user": UNIT_USER,
        "environment": environment,
        "mounts": mounts,
        "network_mode": settings.network,
        "read_only": True,
        "tmpfs": {"/tmp": f"size={settings.tmpfs_mb}m", "/home/scf": "size=64m"},
        "mem_limit": f"{settings.memory_mb}m",
        "nano_cpus": int(settings.cpus * 1_000_000_000),
        "pids_limit": settings.pids_limit,
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "auto_remove": False,
        "detach": True,
    }


def _volume_mount(settings: DockerExecutorSettings, path: Path, *, read_only: bool) -> Any:
    """``path`` (under the worktree root) mounted from the volume at the same path."""
    mount = docker.types.Mount(
        target=str(path),
        source=settings.sandbox.worktree_volume,
        type="volume",
        read_only=read_only,
    )
    # The SDK's Mount has no ``subpath`` (Engine >= 26.1), as in the sandbox providers.
    subpath = path.relative_to(settings.sandbox.worktree_root).as_posix()
    mount["VolumeOptions"] = {"Subpath": subpath}
    return mount


class DockerRunExecutor(RunAreas):
    """A :class:`~scf_worker.run_executor.RunExecutor` over the container daemon."""

    name = "docker"

    def __init__(self, settings: DockerExecutorSettings, *, client: Any = None) -> None:
        self._settings = settings
        self._root = settings.sandbox.worktree_root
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
            raise ExecutorUnavailable("SCF_RUN_IMAGE is not set: no image to run units from")
        self._check_volume()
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

    def launch(
        self,
        run_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        env: Mapping[str, str],
        repository: str | None = None,
    ) -> str:
        kwargs = unit_create_kwargs(self._settings, run_id, workspace_id, env, repository)
        try:
            self._stage(run_id, workspace_id, repository)
            container = self._docker().containers.create(**kwargs)
        except Exception:
            self.remove_area(run_id)
            raise
        try:
            container.start()
        except Exception:
            container.remove(force=True)
            self.remove_area(run_id)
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

    def remove(self, unit: str, run_id: uuid.UUID) -> None:
        """Remove the unit, if it is still there, and always its sandboxes and ``run_id``'s area."""
        container = self._unit(unit)
        if container is not None:
            with contextlib.suppress(NotFound):  # removed meanwhile
                container.remove(force=True)
        self._remove_sandboxes(run_id)
        self.remove_area(run_id)

    def _remove_sandboxes(self, run_id: uuid.UUID) -> None:
        """Remove the sandboxes a unit that was killed could not remove itself.

        Only those over the run's own area: the worker runs the same run's checks in
        sandboxes of its own, over checkouts elsewhere on the volume.
        """
        area = f"{RUNS_DIR}/{run_id}/"
        for container in self._docker().containers.list(
            all=True, filters={"label": f"{RUN_LABEL}={run_id}"}
        ):
            labels = container.attrs.get("Config", {}).get("Labels") or {}
            mounts = container.attrs.get("HostConfig", {}).get("Mounts") or []
            subpaths = [(m.get("VolumeOptions") or {}).get("Subpath", "") for m in mounts]
            if labels.get(SANDBOX_LABEL) == "true" and any(s.startswith(area) for s in subpaths):
                with contextlib.suppress(NotFound):  # removed meanwhile
                    container.remove(force=True)

    def list_units(self) -> dict[str, uuid.UUID]:
        """Every unit on this stack's run network: the daemon may hold another stack's too."""
        listed = self._docker().containers.list(
            all=True, filters={"label": f"{RUN_UNIT_LABEL}=true"}
        )
        units: dict[str, uuid.UUID] = {}
        for container in listed:
            labels = container.attrs.get("Config", {}).get("Labels") or {}
            if labels.get(RUN_UNIT_LABEL) != "true":
                continue  # the daemon filtered already; a fake or proxy might not
            if container.attrs.get("HostConfig", {}).get("NetworkMode") != self._settings.network:
                continue
            try:
                units[str(container.id)] = uuid.UUID(labels.get(RUN_LABEL, ""))
            except ValueError:
                units[str(container.id)] = uuid.UUID(int=0)  # no run: an orphan
        return units
