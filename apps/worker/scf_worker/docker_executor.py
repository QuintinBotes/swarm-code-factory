"""The ``docker`` run executor: one locked-down container per agent run (#240).

The worker launches each run's unit through the container daemon proxy it already
uses for sandboxes (``FORGE_SANDBOX_DOCKER_HOST``). A unit runs
``python -m scf_worker.run_main RUN_ID WORKSPACE_ID`` from the worker image
(``FORGE_RUN_IMAGE``), with the hardening the sandbox containers get
(``scf_agent.sandbox.container._build_create_kwargs``): a non-root user, a read-only
root with tmpfs scratch, every capability dropped, no new privileges, and memory,
CPU and process limits (``FORGE_RUN_*``). It is attached to one network
(``FORGE_RUN_NETWORK``) that reaches SCF's API, the model provider and the run units'
own daemon endpoint.

Of the worktree volume (#237) a unit mounts two directories, at the paths the worker
sees them: its run's own area, ``runs/<run>`` (read-write), and its workspace's
mirrors (read-only). Before the unit starts the worker clones each of the
workspace's mirrors into the area (``--shared``: the objects stay in the mirror),
and the unit works there: its ``FORGE_REPO_MIRRORS_DIR`` and
``FORGE_SANDBOX_WORKTREE_ROOT`` point into the area, and its daemon endpoint mounts
a sandbox only inside it. At close-out the worker fetches the run's branch from the
area into its mirror, fast-forward only, and removing the unit removes the area. No
unit can write a mirror, another run's checkout or another workspace's files.

That endpoint is never the worker's: the worker's proxy allows exec into any
container, the worker included. A unit's ``FORGE_SANDBOX_DOCKER_HOST`` is
``FORGE_RUN_UNIT_DOCKER_HOST`` (``scf_worker.run_unit_proxy``, which serves only
sandbox containers), or absent when that is unset. Spec 011 FR-010, FR-020.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docker
from docker.errors import ImageNotFound, NotFound

from scf_agent.sandbox import SandboxSettings
from scf_worker.dispatch import mirrors_dir
from scf_worker.run_executor import ExecutorUnavailable, UnitState
from scf_worker.run_main import RUN_PROCESS_ALLOWED_ENV

__all__ = [
    "RUNS_DIR",
    "RUN_UNIT_LABEL",
    "DockerExecutorSettings",
    "DockerRunExecutor",
    "run_area",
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
#: Each run's area of the worktree volume (``scf_worker.run_unit_proxy.RUNS_DIR``).
RUNS_DIR = "runs"
#: A branch the worker fetches back: a plain name git would also accept as a ref.
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
_GIT = ("git", "-c", "core.hooksPath=/dev/null")
_GIT_TIMEOUT = 300.0


def run_area(root: str, run_id: uuid.UUID) -> Path:
    """``run_id``'s area of the worktree volume, as the worker and its unit see it."""
    return Path(root) / RUNS_DIR / str(run_id)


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
    area = run_area(settings.sandbox.worktree_root, run_id)
    environment["FORGE_SANDBOX_WORKTREE_ROOT"] = str(area)
    environment["FORGE_REPO_MIRRORS_DIR"] = str(area / "mirrors")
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
        "mounts": [
            _volume_mount(settings, area, read_only=False),
            _volume_mount(settings, mirrors_dir() / str(workspace_id), read_only=True),
        ],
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
        try:
            self._stage(run_id, workspace_id)
            container = self._docker().containers.create(**kwargs)
        except Exception:
            self._remove_area(run_id)
            raise
        try:
            container.start()
        except Exception:
            container.remove(force=True)
            self._remove_area(run_id)
            raise
        return str(container.id)

    def _stage(self, run_id: uuid.UUID, workspace_id: uuid.UUID) -> None:
        """The run's area, holding a clone of each of the workspace's mirrors.

        shortcut: clones every mirror of the workspace, as ``launch`` is told only the
        run; pass it the run's repository if workspaces come to hold many.
        """
        mirrors = mirrors_dir() / str(workspace_id)
        mirrors.mkdir(parents=True, exist_ok=True)  # a mount's subpath must exist
        clones = run_area(self._settings.sandbox.worktree_root, run_id) / "mirrors"
        clones.mkdir(parents=True)  # a fresh area: a second launch of a run fails here
        for head in sorted(mirrors.glob("*/*/HEAD")):
            repo = head.parent
            target = clones / str(workspace_id) / repo.relative_to(mirrors)
            subprocess.run(  # nosec B603 B607  # fixed argv, no shell
                [*_GIT, "clone", "--bare", "--shared", "--quiet", str(repo), str(target)],
                check=True,
                capture_output=True,
                timeout=_GIT_TIMEOUT,
            )

    def collect(self, run_id: uuid.UUID, repo_path: str | None, branch: str | None) -> None:
        """Fetch the run's ``branch`` from its area into the worker's mirror ``repo_path``.

        Fast-forward only, and only a plain branch name: the area is the unit's to
        write, the mirror is not.
        """
        if not repo_path or not branch:
            return
        if _BRANCH.fullmatch(branch) is None or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"refusing to fetch the run branch {branch!r}")
        mirror = Path(repo_path)
        area = run_area(self._settings.sandbox.worktree_root, run_id)
        clone = area / "mirrors" / mirror.relative_to(mirrors_dir())
        ref = f"refs/heads/{branch}"
        subprocess.run(  # nosec B603 B607  # fixed argv, no shell
            [
                *_GIT,
                "-C",
                str(mirror),
                "fetch",
                "--no-tags",
                "--quiet",
                f"file://{clone}",
                f"{ref}:{ref}",
            ],
            check=True,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
        )

    def _remove_area(self, run_id: uuid.UUID) -> None:
        shutil.rmtree(run_area(self._settings.sandbox.worktree_root, run_id), ignore_errors=True)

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
        """Remove the unit and its run's area.

        shortcut: a unit already gone leaves its area behind; sweep ``runs/`` entries no
        open run names if that happens often.
        """
        container = self._unit(unit)
        if container is None:
            return
        labels = container.attrs.get("Config", {}).get("Labels") or {}
        with contextlib.suppress(NotFound):  # removed meanwhile
            container.remove(force=True)
        with contextlib.suppress(ValueError):  # no run: no area
            self._remove_area(uuid.UUID(labels.get(RUN_LABEL, "")))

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
