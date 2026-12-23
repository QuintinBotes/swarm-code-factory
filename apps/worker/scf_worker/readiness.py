"""What a repository needs before an unattended run, and which of it is missing (#609).

Admission asks before a governed run spends anything, and ``GET
/repositories/{id}/readiness`` gives a person the same list. Each gap here would
otherwise pause every run of the repository halfway, after model spend.
"""

from __future__ import annotations

import logging
import shutil
import subprocess  # nosec B404  # only for CalledProcessError; nothing is run here
import uuid
from collections.abc import Callable
from pathlib import Path

import yaml
from sqlalchemy.orm import Session, sessionmaker

from scf_agent.sandbox import SandboxError
from scf_api.observability.redaction import redact_text
from scf_contracts import Policy, SandboxNetwork
from scf_contracts.dtos import DiffGateRules
from scf_db.session import create_session_factory
from scf_policy.loader import POLICY_RELATIVE_PATH
from scf_policy.sast_gate import PYTHON_SUFFIXES, SAST_SUFFIXES
from scf_worker.agent_runner import configured_model
from scf_worker.celery_app import celery_app
from scf_worker.criterion_proof import NO_TESTS_COMMAND
from scf_worker.diff_gates import _git
from scf_worker.dispatch import RepositoryUnavailable, run_mirror
from scf_worker.red_team import ADVERSARY_OFF, adversary_model
from scf_worker.review import (
    ReviewerRefused,
    builder_that_runs,
    ensure_heterogeneous,
    reviewer_client,
    reviewer_model,
)
from scf_worker.review_rules import policy_at
from scf_worker.run_workspace import (
    ToolchainMissing,
    _sandbox_commands,
    check_toolchains,
    detached_worktree,
)

__all__ = ["READINESS_TASK", "readiness_gaps", "readiness_task"]

logger = logging.getLogger(__name__)

READINESS_TASK = "scf.repository.readiness"
#: A gap's detail is a sentence for a person, not a log.
DETAIL_CHARS = 500

Gap = dict[str, str]
#: The gaps of one repository; the others are the worker's or the project's (#381).
REPOSITORY_GAPS = frozenset(
    {
        "repository_unavailable",
        "policy_missing",
        "policy_invalid",
        "policy_unreadable",
        NO_TESTS_COMMAND,
        "no_checks_declared",
        "toolchain_missing",
        "sandbox_unavailable",
    }
)


def _gap(code: str, detail: object) -> Gap:
    return {"code": code, "detail": redact_text(str(detail))[:DETAIL_CHARS]}


def readiness_gaps(
    factory: sessionmaker[Session],
    *,
    workspace_id: uuid.UUID,
    repo: str,
    base: str,
    project_id: uuid.UUID | None = None,
    run_id: uuid.UUID | None = None,
) -> list[Gap]:
    """Every gap that would pause or fail an unattended run on ``repo``; empty when ready.

    The policy is the one committed on ``base``, the branch every run's gates read.
    ``project_id`` picks a project's own reviewer and adversary where it has them.
    Raises when the code host cannot be reached: that is no fact about the repository.
    """
    run_id = run_id or uuid.uuid4()
    gaps: list[Gap] = []
    policy: Policy | None = None
    other_languages = False
    try:
        mirror = run_mirror(workspace_id, repo, run_id)
    except RepositoryUnavailable as exc:
        gaps.append(_gap("repository_unavailable", exc))
    else:
        try:
            policy = policy_at(mirror, base)
            if policy is None:
                gaps.append(
                    _gap("policy_missing", f"{base} has no {POLICY_RELATIVE_PATH.as_posix()}")
                )
        except (ValueError, yaml.YAMLError) as exc:
            gaps.append(_gap("policy_invalid", exc))
        except subprocess.CalledProcessError:  # the mirror holds no such branch
            gaps.append(_gap("policy_unreadable", f"the branch {base} could not be read"))
        if policy is not None:
            if not policy.tests_command:
                gaps.append(_gap(NO_TESTS_COMMAND, "the policy declares no tests_command"))
            if not policy.commands:
                gaps.append(_gap("no_checks_declared", "the policy declares no check command"))
            gaps += _toolchain_gaps(mirror, base, policy, workspace_id, run_id)
            files = _git(mirror, "ls-tree", "-r", "--name-only", base).splitlines()
            other_languages = any(
                f.endswith(SAST_SUFFIXES) and not f.endswith(PYTHON_SUFFIXES) for f in files
            )
    gaps += _role_gaps(factory, workspace_id, project_id)
    analyzer = (policy.diff_gates if policy else DiffGateRules()).sast_analyzer
    for name in [analyzer, *(["semgrep"] if other_languages else [])]:
        if shutil.which(name) is None:
            gaps.append(_gap("sast_missing", f"{name} is not installed on this worker"))
    return gaps


def _toolchain_gaps(
    mirror: Path, base: str, policy: Policy, workspace_id: uuid.UUID, run_id: uuid.UUID
) -> list[Gap]:
    """The first program of the policy's commands that the run's sandbox lacks."""
    try:
        with (
            detached_worktree(mirror, base) as worktree,
            _sandbox_commands(
                worktree,
                policy.model_copy(update={"setup": None}),  # the images alone hold the programs
                repo=mirror,
                base=base,
                run_id=run_id,
                workspace_id=workspace_id,
                settings=None,
                network=SandboxNetwork.NONE,
            ) as (_, run_command, _),
        ):
            check_toolchains(policy, run_command)
    except ToolchainMissing as exc:
        return [_gap("toolchain_missing", exc.reason)]
    except SandboxError as exc:
        return [_gap("sandbox_unavailable", exc)]
    return []


def _role_gaps(
    factory: sessionmaker[Session], workspace_id: uuid.UUID, project_id: uuid.UUID | None
) -> list[Gap]:
    """What is missing for the independent reviewer and the red-team adversary."""
    builder = builder_that_runs(configured_model())
    gaps: list[Gap] = []

    def check(model: str) -> None:
        ensure_heterogeneous(builder, model)
        reviewer_client(model)

    def attempt(step: Callable[[], None], role: str) -> None:
        try:
            step()
        except ReviewerRefused as exc:
            gaps.append(_gap(exc.reason.replace("reviewer", role, 1), exc))

    with factory() as session:
        attempt(
            lambda: check(
                reviewer_model(session, workspace_id=workspace_id, project_id=project_id)
            ),
            "reviewer",
        )
        adversary = adversary_model(session, workspace_id=workspace_id, project_id=project_id)
    if adversary is None:
        gaps.append(_gap("red_team_not_configured", "no adversary model is configured"))
    elif adversary.strip().lower() != ADVERSARY_OFF:  # off is a person's choice, not a gap
        attempt(lambda: check(adversary), "red_team")
    return gaps


@celery_app.task(name=READINESS_TASK)
def readiness_task(workspace_id: str, repo: str, base: str) -> list[Gap]:
    """The gaps of one connected repository, for the API's readiness route."""
    return readiness_gaps(
        create_session_factory(), workspace_id=uuid.UUID(workspace_id), repo=repo, base=base
    )
