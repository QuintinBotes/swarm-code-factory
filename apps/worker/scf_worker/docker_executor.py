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
import os
import re
import shutil
import stat
import subprocess
import tempfile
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
from scf_worker.dispatch import mirrors_dir, split_repo_name
from scf_worker.run_executor import ExecutorUnavailable, UnitState
from scf_worker.run_main import RUN_BUNDLE_ENV, RUN_PROCESS_ALLOWED_ENV

__all__ = [
    "RUNS_DIR",
    "RUN_UNIT_LABEL",
    "DockerExecutorSettings",
    "DockerRunExecutor",
    "run_area",
    "unit_create_kwargs",
]

#: Distinct from the sandbox label (``scf.sandbox``): neither reaper touches the other's.
RUN_UNIT_LABEL = "scf.run_unit"
SANDBOX_DOCKER_HOST_ENV = "SCF_SANDBOX_DOCKER_HOST"
#: The process settings the image sets for its own user; the worker's would override them.
IMAGE_ENV = frozenset({"PATH", "HOME", "LANG", "TMPDIR"})
#: The worker image's non-root ``scf`` user (``deploy/docker/worker.Dockerfile``).
UNIT_USER = "1000:1000"
#: Each run's area of the worktree volume (``scf_worker.run_unit_proxy.RUNS_DIR``).
RUNS_DIR = "runs"
#: A branch the worker fetches back: a plain name git would also accept as a ref.
_BRANCH = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]{0,199}")
_COMMIT = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_GIT = ("git", "-c", "core.hooksPath=/dev/null")
_GIT_TIMEOUT = 300.0
#: The file in a run's area where its unit leaves its branch's new commits.
BUNDLE_NAME = "branch.bundle"
MAX_BUNDLE_BYTES = 1024 * 1024 * 1024


def _git(*args: str, cwd: Path | None = None) -> str:
    return subprocess.run(  # nosec B603 B607  # fixed argv, no shell
        [*_GIT, *args], cwd=cwd, check=True, capture_output=True, text=True, timeout=_GIT_TIMEOUT
    ).stdout.strip()


def _copy_bundle(source: Path, target: Path) -> bool:
    """Copy the unit's bundle to ``target``; ``False`` when it left none.

    Only a plain file, never through a link, and at most ``MAX_BUNDLE_BYTES``.
    """
    try:
        fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as reading:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("the run's bundle is not a plain file")
        with target.open("wb") as writing:
            while chunk := reading.read(1024 * 1024):
                if writing.tell() + len(chunk) > MAX_BUNDLE_BYTES:
                    raise ValueError("the run's bundle is too large")
                writing.write(chunk)
    return True


def run_area(root: str, run_id: uuid.UUID) -> Path:
    """``run_id``'s area of the worktree volume, as the worker and its unit see it."""
    return Path(root) / RUNS_DIR / str(run_id)


def repository_mirror(workspace_id: uuid.UUID, repository: str) -> Path:
    """The worker's mirror of ``repository`` (``owner/name``); ``ValueError`` if path-like."""
    owner, name = split_repo_name(repository)
    return mirrors_dir() / str(workspace_id) / owner / name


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
            cpus=_number(e, "SCF_RUN_CPUS", 2.0),
            memory_mb=int(_number(e, "SCF_RUN_MEMORY_MB", 2048)),
            pids_limit=int(_number(e, "SCF_RUN_PIDS_LIMIT", 512)),
            tmpfs_mb=int(_number(e, "SCF_RUN_TMPFS_MB", 512)),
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
    refused = sorted(set(env) - RUN_PROCESS_ALLOWED_ENV)
    if refused:  # names only: the values may be secrets
        raise ValueError(f"a run unit may not hold {', '.join(refused)}")
    area = run_area(settings.sandbox.worktree_root, run_id)
    own = {
        "SCF_SANDBOX_WORKTREE_ROOT": str(area),
        "SCF_REPO_MIRRORS_DIR": str(area / "mirrors"),
        RUN_BUNDLE_ENV: str(area / BUNDLE_NAME),
        SANDBOX_DOCKER_HOST_ENV: settings.unit_docker_host,
    }
    # Under both prefixes: the worker's value under an old name would conflict with the unit's.
    dropped = IMAGE_ENV | scf_env.aliases(own)
    environment = {k: v for k, v in env.items() if k not in dropped}
    environment |= {k: v for k, v in own.items() if v}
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
            raise ExecutorUnavailable("SCF_RUN_IMAGE is not set: no image to run units from")
        root = settings.sandbox.worktree_root
        if not root:
            raise ExecutorUnavailable(
                "SCF_SANDBOX_WORKTREE_ROOT is unset: a run unit mounts the worktree volume there"
            )
        if not mirrors_dir().is_relative_to(root):
            raise ExecutorUnavailable(
                f"SCF_REPO_MIRRORS_DIR is not under {root}: a run unit would not see the mirrors"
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

    def _stage(self, run_id: uuid.UUID, workspace_id: uuid.UUID, repository: str | None) -> None:
        """A fresh area for the run, holding a clone of its repository's mirror alone."""
        self.remove_area(run_id)  # one an earlier launch of the run left behind
        clones = run_area(self._settings.sandbox.worktree_root, run_id) / "mirrors"
        clones.mkdir(parents=True)
        if not repository:
            return
        mirror = repository_mirror(workspace_id, repository)
        target = clones / mirror.relative_to(mirrors_dir())
        # From inside the worker's own mirror: no repository is looked up elsewhere.
        _git("clone", "--bare", "--shared", "--quiet", str(mirror), str(target), cwd=mirror)

    def collect(
        self,
        run_id: uuid.UUID,
        repo_path: str | None,
        branch: str | None,
        head: str | None = None,
    ) -> None:
        """Bring the run's ``branch`` into the worker's mirror ``repo_path``.

        From a private copy of the bundle the unit left, verified against the mirror,
        and fast-forward only. Without a bundle the run added no commit, and the
        branch is created at ``head`` only when the mirror already has that commit.
        Only a plain branch name; every git call names the mirror as its repository.
        """
        if not repo_path or not branch:
            return
        if _BRANCH.fullmatch(branch) is None or ".." in branch or branch.endswith((".lock", "/")):
            raise ValueError(f"refusing to fetch the run branch {branch!r}")
        mirror = f"--git-dir={repo_path}"
        ref = f"refs/heads/{branch}"
        area = run_area(self._settings.sandbox.worktree_root, run_id)
        with tempfile.TemporaryDirectory(prefix="scf-run-bundle-") as private:
            bundle = Path(private) / BUNDLE_NAME
            if _copy_bundle(area / BUNDLE_NAME, bundle):
                _git(mirror, "bundle", "verify", "--quiet", str(bundle))
                _git(mirror, "fetch", "--no-tags", "--quiet", str(bundle), f"{ref}:{ref}")
                return
        if not head or _COMMIT.fullmatch(head) is None:
            return
        _git(mirror, "rev-parse", "--quiet", "--verify", f"{head}^{{commit}}")
        try:
            current = _git(mirror, "rev-parse", "--quiet", "--verify", ref)
        except subprocess.CalledProcessError:  # no such branch yet
            current = ""
        if current and current != head:
            raise ValueError(f"the mirror's {branch} is not the run's head")
        if not current:
            _git(mirror, "update-ref", ref, head, "")  # only while it still does not exist

    def remove_area(self, run_id: uuid.UUID) -> None:
        """Delete ``run_id``'s area of the worktree volume, if there is one."""
        shutil.rmtree(run_area(self._settings.sandbox.worktree_root, run_id), ignore_errors=True)

    def run_areas(self) -> dict[uuid.UUID, float]:
        """Each run's area on the volume, with when it last changed (a timestamp)."""
        areas: dict[uuid.UUID, float] = {}
        with contextlib.suppress(FileNotFoundError):
            for entry in (Path(self._settings.sandbox.worktree_root) / RUNS_DIR).iterdir():
                with contextlib.suppress(ValueError):
                    run_id = uuid.UUID(entry.name)
                    if str(run_id) == entry.name and entry.is_dir() and not entry.is_symlink():
                        areas[run_id] = entry.stat().st_mtime
        return areas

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
