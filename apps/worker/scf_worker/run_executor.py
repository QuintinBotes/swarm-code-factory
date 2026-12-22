"""Where an agent run's loop runs: the run executor setting and seam (#239).

``SCF_RUN_EXECUTOR`` is ``inline`` (the loop runs inside the worker's Celery
task), ``docker`` (one container per run) or ``kubernetes`` (one Job per run). A
non-inline executor launches one unit per run through :class:`RunExecutor`; the
lifecycle around it (launch, close-out, reconciliation) is in
:mod:`scf_worker.launched_runs`. Spec 011 FR-014, FR-021, FR-022.
"""

from __future__ import annotations

import math
import os
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal, NoReturn, Protocol

from scf_agent.sandbox import SandboxError, SandboxSettings
from scf_contracts import SandboxKind
from scf_contracts import env as scf_env

__all__ = [
    "DEADLINE_EXCEEDED",
    "DEFAULT_RECONCILE_GRACE",
    "INLINE",
    "RECONCILE_GRACE_ENV",
    "RUN_EXECUTORS",
    "RUN_EXECUTOR_ENV",
    "SANDBOX_BACKEND_ENV",
    "ExecutorUnavailable",
    "RunExecutor",
    "UnavailableExecutor",
    "UnitState",
    "build_executor",
    "check_run_executor",
    "configured_executor",
    "run_deadline_seconds",
]

RUN_EXECUTOR_ENV = "SCF_RUN_EXECUTOR"
#: Where container-backed sandbox tiers run (#233); absent means the container daemon.
SANDBOX_BACKEND_ENV = "SCF_SANDBOX_BACKEND"
INLINE = "inline"
#: Each non-inline executor is named after the platform its sandbox backend must match.
RUN_EXECUTORS = (INLINE, "docker", "kubernetes")
#: How long past the wall-clock limit a unit may run before the reconciler stops it.
RECONCILE_GRACE_ENV = "SCF_RUN_RECONCILE_GRACE_SECONDS"
DEFAULT_RECONCILE_GRACE = 300.0


#: The ``UnitState.reason`` of a unit its platform stopped at the run's wall-clock limit.
DEADLINE_EXCEEDED = "DeadlineExceeded"


class ExecutorUnavailable(Exception):
    """The executor's runtime cannot launch a unit."""


@dataclass(frozen=True)
class UnitState:
    """A unit as its executor sees it: running, exited with a code, or missing."""

    phase: Literal["running", "exited", "missing"]
    exit_code: int | None = None
    #: Why it ended or never started, as the platform says.
    reason: str | None = None


class RunExecutor(Protocol):
    """Launches and tracks one unit per agent run."""

    name: str

    def preflight(self) -> None:
        """Raise :class:`ExecutorUnavailable` when no unit can be launched."""
        ...

    def launch(
        self,
        run_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        env: Mapping[str, str],
        repository: str | None = None,
    ) -> str:
        """Start the unit that runs one run's loop and return its identifier at once.

        ``env`` is the unit's whole environment, and the one place per-unit
        credentials go; the database credential is never in it. ``repository``
        (``owner/name``) is the run's, the only one the unit is given.
        """
        ...

    def state(self, unit: str) -> UnitState: ...

    def remove(self, unit: str, run_id: uuid.UUID) -> None:
        """Stop and remove the unit and whatever it left for ``run_id``.

        A missing unit is already removed; what its run left is removed all the same.
        """
        ...

    def list_units(self) -> dict[str, uuid.UUID]:
        """Every unit this executor launched, with its run, for reaping."""
        ...


@dataclass
class UnavailableExecutor:
    """An executor that is not built yet: every call refuses, so no run falls back inline."""

    name: str

    def preflight(self) -> NoReturn:
        raise ExecutorUnavailable(f"the {self.name} run executor is not available in this release")

    def launch(
        self,
        run_id: uuid.UUID,
        workspace_id: uuid.UUID,
        *,
        env: Mapping[str, str],
        repository: str | None = None,
    ) -> str:
        self.preflight()

    def state(self, unit: str) -> UnitState:
        self.preflight()

    def remove(self, unit: str, run_id: uuid.UUID) -> None:
        self.preflight()

    def list_units(self) -> dict[str, uuid.UUID]:
        self.preflight()


def build_executor(name: str) -> RunExecutor:
    """The executor ``name`` selects."""
    if name == "docker":
        from scf_worker.docker_executor import DockerRunExecutor  # needs the docker SDK

        return DockerRunExecutor.from_env()
    if name == "kubernetes":
        from scf_worker.kubernetes_executor import KubernetesRunExecutor

        return KubernetesRunExecutor.from_env()
    return UnavailableExecutor(name)


def configured_executor(env: Mapping[str, str] | None = None) -> str:
    """The executor ``SCF_RUN_EXECUTOR`` names; ``ValueError`` naming the setting otherwise."""
    raw = scf_env.getenv(RUN_EXECUTOR_ENV, "", env).strip()
    # Unset means inline; Compose sets docker (#240), and #242 sets the chart's default.
    name = raw.lower() or INLINE
    if name not in RUN_EXECUTORS:
        raise ValueError(
            f"{RUN_EXECUTOR_ENV} must be one of {', '.join(RUN_EXECUTORS)}, not {raw!r}"
        )
    return name


def run_deadline_seconds(env: Mapping[str, str] | None = None) -> float:
    """How long a unit may run before the reconciler stops it: the wall-clock limit plus grace.

    ``ValueError`` naming a setting that is not a usable number of seconds.
    """
    # Imported here: run_main imports the agent runner, which imports this module.
    from scf_worker.run_main import DEFAULT_RUN_TIME_LIMIT, MAX_RUN_TIME_LIMIT, RUN_TIME_LIMIT_ENV

    source = scf_env.environ(env)
    limit = _seconds(source, RUN_TIME_LIMIT_ENV, DEFAULT_RUN_TIME_LIMIT)
    grace = _seconds(source, RECONCILE_GRACE_ENV, DEFAULT_RECONCILE_GRACE)
    if not 0 < limit <= MAX_RUN_TIME_LIMIT:  # also refuses inf and nan
        raise ValueError(
            f"{RUN_TIME_LIMIT_ENV} must be seconds, > 0 and at most {MAX_RUN_TIME_LIMIT:.0f}"
        )
    if not 0 <= grace <= MAX_RUN_TIME_LIMIT:
        raise ValueError(
            f"{RECONCILE_GRACE_ENV} must be seconds, >= 0 and at most {MAX_RUN_TIME_LIMIT:.0f}"
        )
    return limit + grace


def _seconds(source: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(source.get(name) or default)
    except ValueError:
        return math.nan


def check_run_executor(env: Mapping[str, str] | None = None) -> str:
    """The configured executor, or ``ValueError`` for a setting the worker refuses (FR-022)."""
    source = os.environ if env is None else env
    run_deadline_seconds(source)
    try:  # an unknown tier, or worktree outside development, refuses startup (#184)
        kind = SandboxSettings.from_env(source).kind
    except SandboxError as exc:
        raise ValueError(str(exc)) from exc
    name = configured_executor(source)
    if name == INLINE:
        return name
    if kind is SandboxKind.WORKTREE:
        raise ValueError(
            f"{RUN_EXECUTOR_ENV}={name} needs a container-backed sandbox tier, "
            "and SCF_SANDBOX_KIND is worktree"
        )
    backend = source.get(SANDBOX_BACKEND_ENV) or "docker"
    if backend != name:
        raise ValueError(
            f"{RUN_EXECUTOR_ENV}={name} and {SANDBOX_BACKEND_ENV}={backend} "
            "name different platforms"
        )
    from scf_worker.run_main import RUN_API_URL_ENV  # imported here, as above

    if not source.get(RUN_API_URL_ENV):
        raise ValueError(
            f"{RUN_EXECUTOR_ENV}={name} needs {RUN_API_URL_ENV}: "
            "its units reach their run record only through SCF's API"
        )
    if name == "docker":
        from scf_worker.docker_executor import DockerExecutorSettings

        DockerExecutorSettings.from_env(source)  # a limit that is not a number stops the worker
    else:
        from scf_worker.kubernetes_executor import KubernetesExecutorSettings

        KubernetesExecutorSettings.from_env(source)
    return name
