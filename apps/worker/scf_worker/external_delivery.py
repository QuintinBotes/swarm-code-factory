"""Deliver what an external runner made, from SCF's side (#261).

A runner hands in its commits as one git bundle with its result; it never holds a
credential for the repository. The bundle is untrusted (ADR-0014): :func:`import_bundle`
reads it into a fresh repository, checks it there, and moves only the run branch into
SCF's mirror. Nothing is checked out, so nothing the bundle carries can run. The change
never passed SCF's tool layer, so the diff gates of a governed run judge it before the run
closes out as a worker-executed one does, once.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from sqlalchemy import CursorResult, or_, select, update
from sqlalchemy.orm import undefer

from scf_api.realtime.approval_events import create_published, relay_url
from scf_api.services.external_runs import end_external_run
from scf_approval.models import GateType
from scf_contracts import AgentObjective, AgentRunResult, Policy, RepoChangeSet, RunStatus
from scf_contracts.legacy_names import BRANCH_PREFIX
from scf_contracts.run_context import POLICY_SHA256_KEY
from scf_contracts.run_events import OBSERVED_BY_SCF
from scf_db.models import AgentRun, ApprovalGate, ApprovalRequest, ExternalRun, Task
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_db.session import create_session_factory
from scf_worker.advisories import advisory_source
from scf_worker.agent_runner import (
    PreparedRun,
    _default_redactor,
    _escalate,
    _event_sink,
    close_out_run,
)
from scf_worker.approval_activity import build_approval_service
from scf_worker.diff_gates import PublicRegistry, diff_gate_checks
from scf_worker.dispatch import resolve_run_repository
from scf_worker.launched_runs import _close_out_lease
from scf_worker.review_rules import (
    POLICY_COMMIT_KEY,
    _commit,
    base_branch,
    policy_at,
    policy_sha256,
)
from scf_worker.run_workspace import REVISION_BRANCH_KEY, run_branch

__all__ = [
    "MAX_ADDED_PATHS",
    "MAX_CLOSE_ATTEMPTS",
    "MAX_NEW_COMMITS",
    "MAX_OBJECT_BYTES",
    "MAX_UNPACKED_BYTES",
    "BundleRefused",
    "close_out_external_run",
    "import_bundle",
    "prepare_external_run",
]

logger = logging.getLogger("scf_worker.external_delivery")

#: A bundle that takes its worker down with it is not tried for ever.
MAX_CLOSE_ATTEMPTS = 3
#: What a bundle's new objects may hold unpacked, together and each: later steps read
#: them into memory, and a small bundle can unpack to gigabytes.
MAX_UNPACKED_BYTES = 128 * 1024 * 1024
MAX_OBJECT_BYTES = 32 * 1024 * 1024
#: What each new commit's files may add to the leased commit's: one object counts once
#: above, however many paths name it. The bytes are held to ``MAX_UNPACKED_BYTES``.
MAX_ADDED_PATHS = 20_000
#: Every new commit is read on its own, by the size check and by the secret scan.
MAX_NEW_COMMITS = 200
_BASE_REF = "refs/heads/scf-base"
_GIT_TIMEOUT = 300


class BundleRefused(ValueError):
    """The runner's bundle is not what its lease allows; nothing of it is delivered."""


def _command(repo: Path, *args: str) -> tuple[list[str], dict[str, str]]:
    """Git with no hook, no configuration but the repository's, and no way to ask."""
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": str(repo),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    options = [
        "core.hooksPath=/dev/null",
        "transfer.fsckObjects=true",
        "transfer.unpackLimit=1",  # objects stay in a pack: a small one cannot fill the disk
        "fetch.recurseSubmodules=false",
        "maintenance.auto=false",
        "gc.auto=0",
    ]
    flags = [part for option in options for part in ("-c", option)]
    return ["git", *flags, "-C", str(repo), *args], env


def _git(repo: Path, *args: str, stdin: str | None = None) -> str:
    argv, env = _command(repo, *args)
    return subprocess.run(  # nosec B603  # git with an argv list; no shell
        argv,
        env=env,
        input=stdin,
        check=True,
        capture_output=True,
        encoding="utf-8",
        errors="replace",  # a path need not be UTF-8
        timeout=_GIT_TIMEOUT,
    ).stdout


def _expanded(
    repo: Path, tree: str, deadline: float, limit: tuple[int, int] | None = None
) -> tuple[int, int]:
    """The paths of ``tree``, directories too, and their bytes with their names'.

    Read as git writes them, so passing ``limit`` stops git too: the tree of a small
    bundle can name more paths than could ever be listed.
    """
    argv, env = _command(repo, "ls-tree", "-r", "-t", "-l", tree)
    paths = size = 0
    with subprocess.Popen(  # nosec B603  # git with an argv list; no shell
        argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
    ) as git:
        assert git.stdout is not None
        try:
            for line in git.stdout:  # "<mode> <type> <sha> <size or ->\t<path>", path quoted
                held = line.split(None, 4)[3]
                paths, size = paths + 1, size + len(line) + (int(held) if held.isdigit() else 0)
                if limit and (paths > limit[0] or size > limit[1]):
                    raise BundleRefused(
                        f"a commit adds more than {MAX_ADDED_PATHS} paths"
                        f" or {MAX_UNPACKED_BYTES} bytes to the leased commit"
                    )
                if time.monotonic() > deadline:
                    raise BundleRefused("its size could not be read in time")
        except BundleRefused:
            git.kill()
            raise
    if git.returncode:
        raise subprocess.CalledProcessError(git.returncode, "git ls-tree")
    return paths, size


def _refuse_oversized(repo: Path, base: str, head: str) -> None:
    """Refuse ``base..head`` when it is too large to judge; reads sizes, no content."""
    commits = f"--max-count={MAX_NEW_COMMITS + 1}"
    trees = _git(repo, "log", "--format=%T", commits, f"{base}..{head}").split()
    if len(trees) > MAX_NEW_COMMITS:
        raise BundleRefused(f"it holds more than {MAX_NEW_COMMITS} commits")
    new = _git(repo, "rev-list", "--objects", "--no-object-names", f"{base}..{head}")
    sizes = _git(repo, "cat-file", "--batch-check=%(objectsize)", stdin=new)
    total = 0
    for size in map(int, sizes.split()):
        total += size
        if size > MAX_OBJECT_BYTES:
            raise BundleRefused(f"it holds an object over {MAX_OBJECT_BYTES} bytes")
    if total > MAX_UNPACKED_BYTES:
        raise BundleRefused(f"it unpacks to more than {MAX_UNPACKED_BYTES} bytes")
    deadline = time.monotonic() + _GIT_TIMEOUT
    paths, size = _expanded(repo, base, deadline)
    for tree in dict.fromkeys(trees):
        _expanded(repo, tree, deadline, (paths + MAX_ADDED_PATHS, size + MAX_UNPACKED_BYTES))


def import_bundle(mirror: Path, bundle: bytes, *, branch: str, base_commit: str) -> str:
    """Put the bundle's ``branch`` in ``mirror``; the commit it ends at.

    :class:`BundleRefused` unless the bundle holds that branch alone, is sound, descends
    from ``base_commit`` and stays within the size limits. A repeat with the same
    bundle changes nothing.
    """
    ref = f"refs/heads/{branch}"
    with tempfile.TemporaryDirectory(prefix="scf-bundle-") as tmp:
        fresh, file = Path(tmp) / "fresh.git", Path(tmp) / "run.bundle"
        file.write_bytes(bundle)
        fresh.mkdir()
        _git(fresh, "init", "--quiet", "--bare", "--template=")
        # The mirror's objects are read through; what the bundle adds stays here.
        alternates = fresh / "objects" / "info" / "alternates"
        alternates.parent.mkdir(exist_ok=True)
        alternates.write_text(f"{mirror.resolve() / 'objects'}\n")
        _git(fresh, "update-ref", _BASE_REF, base_commit)
        try:
            heads = [
                line.partition(" ")[2]
                for line in _git(fresh, "bundle", "list-heads", str(file)).splitlines()
            ]
            if heads != [ref]:
                raise BundleRefused(f"it must carry {ref} and no other ref")
            _git(fresh, "bundle", "verify", "--quiet", str(file))
            _git(fresh, "fetch", "--quiet", "--no-tags", str(file), f"{ref}:{ref}")
            head = _git(fresh, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()
            if _git(fresh, "merge-base", base_commit, head).strip() != base_commit:
                raise BundleRefused(f"it does not descend from the leased commit {base_commit}")
            if _git(fresh, "rev-list", "--max-parents=0", f"{base_commit}..{head}").strip():
                raise BundleRefused("it holds a commit with no parent")  # no gate can diff one
            _refuse_oversized(fresh, base_commit, head)
            # This fetch checks every new object on any git version.
            _git(mirror, "fetch", "--quiet", "--no-tags", str(fresh), f"{ref}:{ref}")
        except subprocess.TimeoutExpired as exc:
            raise BundleRefused("git could not read it in time") from exc
        except subprocess.CalledProcessError as exc:
            raise BundleRefused("git could not verify it") from exc
    return head


def prepare_external_run(run_id: uuid.UUID) -> bool:
    """Resolve the commit a parked repository run starts from, which makes it leasable.

    A repository SCF cannot provide ends the run, as it does a worker-executed one.
    """
    with create_session_factory()() as session:
        row = session.scalar(select(ExternalRun).where(ExternalRun.agent_run_id == run_id))
        run = session.get(AgentRun, run_id)
        if row is None or run is None or run.status is not DbRunStatus.PENDING:
            return False
        if row.repo is None or row.base_commit is not None or row.ended_at is not None:
            return False
        objective = AgentObjective.model_validate(run.inputs)
        session.commit()  # no transaction stays open over a fetch
        try:
            objective = resolve_run_repository(objective)
            target = objective.primary_repo_target
            base = base_branch(target)
            commit = _commit(Path(str(objective.context["repo_path"])), base)
        except Exception as exc:
            logger.warning("could not prepare external run %s", run_id, exc_info=True)
            row.ended_at = datetime.now(UTC)
            session.commit()
            failed = AgentRunResult(
                run_id=run_id,
                status=RunStatus.FAILED,
                error=_default_redactor()(f"could not prepare the repository: {exc}"),
            )
            end_external_run(session, run_id, failed, observed_by=OBSERVED_BY_SCF)
            return False
        prefix = (target.branch_prefix if target else None) or BRANCH_PREFIX
        row.base_branch, row.base_commit = base, commit
        row.branch = run_branch(prefix, run_id)
        if run.workflow_run_id is not None:
            # The policy is the base branch's, also when a revision (#387) starts elsewhere.
            context = {**run.inputs["context"], POLICY_COMMIT_KEY: commit}
            run.inputs = {**run.inputs, "context": context}
            if revision := context.get(REVISION_BRANCH_KEY):
                row.base_commit, row.branch = revision["head"], revision["branch"]
        session.commit()
    return True


def _claim(run_id: uuid.UUID) -> bool:
    """Take the close-out; a claim whose worker died expires, as a launched run's does."""
    now = datetime.now(UTC)
    with create_session_factory()() as session:
        claimed = session.execute(
            update(ExternalRun)
            .where(
                ExternalRun.agent_run_id == run_id,
                ExternalRun.bundle.is_not(None),
                or_(
                    ExternalRun.closing_since.is_(None),
                    ExternalRun.closing_since < now - _close_out_lease(),
                ),
            )
            .values(closing_since=now, close_attempts=ExternalRun.close_attempts + 1)
            .execution_options(synchronize_session=False)
        )
        session.commit()
        return bool(cast("CursorResult[Any]", claimed).rowcount)


def _passes_gates(
    mirror: Path, objective: AgentObjective, result: AgentRunResult, *, base: str, head: str
) -> bool:
    """Judge ``base..head`` with a governed run's diff gates; whether it may be delivered.

    The policy is the one at ``base``. As there, any gate that did not pass holds the
    change, and one that asks for a person escalates the run instead of failing it. The
    results are recorded with the run, and never what a gate matched as a credential.
    """
    allowed_paths: list[str] = []
    if objective.task_id is not None:
        with create_session_factory()() as session:
            task = session.get(Task, objective.task_id)
            allowed_paths = list(task.allowed_paths or []) if task else []
    try:
        policy = policy_at(mirror, base) or Policy(repo_id=str(objective.context["repo_full_name"]))
        checks, pause, facts = diff_gate_checks(
            mirror,
            base=base,
            head=head,
            policy=policy,
            registry=PublicRegistry(),
            advisories=advisory_source(),
            allowed_paths=allowed_paths,
        )
    except Exception as exc:  # its text can quote a path from the change
        result.status = RunStatus.FAILED
        result.error = f"not delivered: could not verify the change ({type(exc).__name__})"
        return False
    redact = _default_redactor()
    result.artifacts["diff_gates"] = {
        **facts,
        "head_commit": head,
        "checks": [
            {"id": c.id, "passed": c.passed, "output_tail": redact(c.output_tail)} for c in checks
        ],
    }
    failed = [c.id for c in checks if not c.passed]
    if pause:
        _escalate(result, redact(pause))  # as it is: it starts with the reason's code
    elif failed:
        result.status = RunStatus.FAILED
        result.error = f"not delivered: diff gates did not pass: {', '.join(failed)}"
    return not (failed or pause)


def _imported(row: ExternalRun, objective: AgentObjective, result: AgentRunResult) -> None:
    """Import the row's bundle, judge it, and record what it holds."""
    mirror = Path(str(objective.context["repo_path"]))
    assert row.bundle and row.branch and row.base_commit and row.repo
    base = row.base_commit
    head = import_bundle(mirror, row.bundle, branch=row.branch, base_commit=base)
    # The policy the run was leased under, never the one its own commits carry.
    policy_commit = objective.context[POLICY_COMMIT_KEY]
    # A revision is leased from its pull request's head; the change starts before it.
    start = _git(mirror, "merge-base", policy_commit, head).strip()
    result.artifacts |= {
        "branch": row.branch,
        "base_commit": start,
        "head_commit": head,
        POLICY_COMMIT_KEY: policy_commit,
    }
    if digest := policy_sha256(mirror, policy_commit):
        result.artifacts[POLICY_SHA256_KEY] = digest
    if head == start:
        return
    governed = objective.context.get("workflow_run_id") is not None  # its own checks judge it
    if (
        result.status == RunStatus.SUCCEEDED
        and not governed
        and not _passes_gates(mirror, objective, result, base=base, head=head)
    ):
        return  # its paths may hold what a gate refused
    changed = _git(mirror, "diff", "--name-only", "-z", "--no-renames", f"{start}..{head}")
    redact = _default_redactor()
    result.repo_change_sets = [
        RepoChangeSet(
            repo=row.repo,
            branch_name=row.branch,
            base_commit_sha=start,
            head_commit_sha=head,
            changed_files=[redact(p) for p in changed.split("\0") if p],
            has_changes=True,
        )
    ]


def _delivered(artifacts: dict[str, Any]) -> str | None:
    """What the close-out handed to the code host: the pull request, or the branch."""
    pull_request = artifacts.get("pull_request") or {}
    if pull_request.get("status") == "opened":
        return str(pull_request.get("url"))
    if (artifacts.get("delivery") or {}).get("status") == "pushed":
        return str(artifacts.get("branch"))
    return None


async def _open_pr_gate(
    run_id: uuid.UUID, workspace_id: uuid.UUID, row: ExternalRun, delivered: str
) -> None:
    """A person always decides on a runner's change (#263); no policy is asked."""
    await create_published(
        build_approval_service(create_session_factory()),
        redis_url=relay_url(),
        workspace_id=workspace_id,
        gate_type=GateType.PR,
        subject_type="agent_run",
        subject_id=run_id,
        agent_run_id=run_id,
        title=f"A change an external runner made: {delivered}",
        gate_payload={"executed_by": (row.result or {})["artifacts"]["executed_by"]},
    )


def close_out_external_run(run_id: uuid.UUID) -> bool:
    """Import, deliver and end a run whose runner handed in a bundle; ``False`` if not ours.

    A repeat finds the claim held or the bundle gone. One after a worker died delivers
    to the branch and pull request the first attempt may have made.
    """
    if not _claim(run_id):
        return False
    with create_session_factory()() as session:
        row = session.scalar(
            select(ExternalRun)
            .where(ExternalRun.agent_run_id == run_id)
            .options(undefer(ExternalRun.bundle))
        )
        run = session.get(AgentRun, run_id)
        assert row is not None and run is not None
        ended = run.completed_at is not None
        inputs, workspace_id = run.inputs, run.workspace_id
        governed = run.workflow_run_id is not None  # the workflow checks and delivers it (#264)
        session.expunge_all()
    if not ended:
        objective = AgentObjective.model_validate(inputs)
        result = AgentRunResult.model_validate(row.result)
        if row.close_attempts > MAX_CLOSE_ATTEMPTS:
            result.status = RunStatus.FAILED
            result.error = f"close-out did not finish in {MAX_CLOSE_ATTEMPTS} attempts"
        else:
            # A failure here, such as an unreachable host, leaves the claim to expire.
            objective = resolve_run_repository(objective)
            if not governed:
                objective.context[POLICY_COMMIT_KEY] = row.base_commit
            try:
                _imported(row, objective, result)
            except BundleRefused as exc:
                result.status = RunStatus.FAILED
                result.error = f"runner bundle refused: {exc}"
        events = _event_sink(run_id, workspace_id)
        try:
            prepared = PreparedRun(objective, run_id, workspace_id, True, events)
            close_out_run(prepared, result, deliver=not governed, reuse_existing=True)
        except Exception:  # recorded as failed before raising, unless that write failed too
            logger.exception("close-out of external run %s failed", run_id)
    with create_session_factory()() as session:
        run = session.get(AgentRun, run_id)
        if run is None or run.completed_at is None:
            logger.error("external run %s recorded no outcome; its close-out is retried", run_id)
            return False
        delivered = _delivered((run.output or {}).get("artifacts") or {})
        gated = session.scalar(
            select(ApprovalRequest.id).where(
                ApprovalRequest.agent_run_id == run_id, ApprovalRequest.gate == ApprovalGate.PR
            )
        )
    if delivered and gated is None:  # before the bundle goes: a failure here is retried
        asyncio.run(_open_pr_gate(run_id, workspace_id, row, delivered))
    with create_session_factory()() as session:
        session.execute(
            update(ExternalRun)
            .where(ExternalRun.agent_run_id == run_id)
            .values(bundle=None)
            .execution_options(synchronize_session=False)
        )
        session.commit()
    return True
