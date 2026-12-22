"""The bodies of a line's service stations (spec K §4.1, issue #181).

:func:`line_services` returns one body per phase-1 catalog name; the worker's
composition root binds them to ``scf.run_service_station``. Each body finds the
run's repository through its task in the database, never through an agent's output
(ADR-0014), and checks every ``trust: task`` input against that task. They work on
the run's own branch, ``scf/run-<hex>``, in the workspace mirror. None integrates a
change into the base branch: they push only the run branch, open it as a draft pull
request, wait for its CI and mark the pull request ready for a person.
"""

from __future__ import annotations

import shutil
import subprocess  # nosec B404  # runs git with an argv list, never a shell string
import tempfile
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import yaml
from sqlalchemy import or_, select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError

from scf_agent.sandbox import checkout_git, worktree_git_dir
from scf_api.services.agent_dispatch import repo_connected
from scf_api.services.pm_service import PMConnectionService
from scf_api.services.spec_facts import changed_since_approval
from scf_contracts import AgentObjective
from scf_contracts.lines import SERVICE_CATALOG, OpenPrParams
from scf_db.default_branch import resolve_task_bases
from scf_db.line_claims import claim_paths, release_slot, take_slot
from scf_db.models import Task
from scf_db.models.pm import PMTaskLink
from scf_integrations.code_hosts.github import _CI_PASSING
from scf_integrations.github import GitHubClient
from scf_worker.dispatch import (
    MIRROR_TOKEN_PERMISSIONS,
    ensure_mirror,
    split_repo_name,
    workspace_mirrors,
)
from scf_worker.finalizer import (
    RUN_TOKEN_PERMISSIONS,
    GitHubAppCredentials,
    Pusher,
    git_push,
    mint_token,
    push_and_open_pr,
    workspace_credentials,
)
from scf_worker.review_rules import policy_at
from scf_worker.run_workspace import (
    CheckRun,
    _git_out,
    existing_run_branch,
    run_declared_checks,
)
from scf_worker.tasks.pm_dispatch import (
    _connection_service,
    _post_writeback,
    _set_state_writeback,
)
from scf_worker.temporal_services import _owned_run
from scf_workflow.temporal.activities import ServiceFn, heartbeat_from_service, service_cancelled
from scf_workflow.temporal.payloads import ServiceStationInput, ServiceStationResult

#: Confirm-red runs the policy's test command, declared under one of these names.
TEST_COMMANDS = ("test", "tests")
#: A ``failure_summary`` keeps its last bytes; a visit's outputs are capped at 16 KiB.
SUMMARY_MAX_BYTES = 8 * 1024
#: How long ``scf.update_branch`` waits for its slot: its catalog timeout.
UPDATE_WAIT_SECONDS = SERVICE_CATALOG["scf.update_branch"].max_timeout_seconds
MERGE_TIMEOUT_SECONDS = 300
#: Who a merge of the base branch into a run branch is committed as.
MERGE_IDENTITY = ("-c", "user.name=SCF line", "-c", "user.email=line@scf.invalid")
#: The CI wait reads the pull request and its head commit's check runs, nothing else.
CI_PERMISSIONS = {"checks": "read", "pull_requests": "read"}

Credentials = Callable[[uuid.UUID, str], GitHubAppCredentials | None]


@dataclass(frozen=True)
class CiPolling:
    """How ``scf.await_ci`` polls the head commit's check runs."""

    poll_seconds: float = 30.0
    #: Zero check runs this long after the first poll is ``no_checks``, never green.
    no_checks_after: float = 300.0
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    heartbeat: Callable[..., None] = heartbeat_from_service
    cancelled: Callable[[], bool] = service_cancelled


@dataclass(frozen=True)
class _Run:
    task_id: uuid.UUID
    title: str
    repo: str
    base: str
    mirror: Path
    branch: str

    def head(self) -> str:
        return _git_out(self.mirror, "rev-parse", f"refs/heads/{self.branch}").strip()


def _failed(code: str, message: str = "") -> ServiceStationResult:
    return ServiceStationResult("failed", error_code=code, error_message=message[:500] or None)


def _summary(text: str) -> dict[str, Any]:
    return {"failure_summary": text.encode()[-SUMMARY_MAX_BYTES:].decode(errors="ignore")}


def _ci_failure(run: dict[str, Any]) -> str:
    summary = (run.get("output") or {}).get("summary")
    return f"{run.get('name')}: {run.get('conclusion')}" + (f"\n{summary}" if summary else "")


def changed_paths(name_status: str) -> set[str]:
    """The paths in ``git diff --name-status -z`` output; a rename counts both of its paths."""
    fields, paths, i = name_status.split("\0"), set(), 0
    while i < len(fields) and fields[i]:
        status, n = fields[i], 2 if fields[i][0] in "RC" else 1
        named = fields[i + 1 : i + 1 + n]
        paths.update(named if status[0] == "R" else named[-1:])  # a copy's source is unchanged
        i += 1 + n
    return paths


def run_worktree(mirror: Path, branch: str) -> Path | None:
    """The worktree of ``mirror`` checked out on ``branch``, if there is one."""
    for entry in _git_out(mirror, "worktree", "list", "--porcelain").split("\n\n"):
        fields = dict(line.partition(" ")[::2] for line in entry.splitlines())
        if fields.get("branch") == f"refs/heads/{branch}":
            return Path(fields["worktree"])
    return None


def line_services(
    factory: sessionmaker[Session],
    *,
    credentials: Credentials | None = None,
    transport: httpx.BaseTransport | None = None,
    push: Pusher = git_push,
    connections: PMConnectionService | None = None,
    ci: CiPolling | None = None,
    slot: CiPolling | None = None,
) -> dict[str, ServiceFn]:
    """One body per phase-1 catalog service (spec K §4.1), by catalog name.

    ``credentials``, ``transport`` and ``connections`` stand in for the workspace's
    GitHub App credentials, GitHub's HTTP layer and its tracker connections; ``slot``
    is how ``scf.update_branch`` polls for its repository's integration slot.
    """
    polling, slots = ci or CiPolling(), slot or CiPolling(poll_seconds=10.0)

    def run_of(inp: ServiceStationInput) -> _Run:
        with factory() as session:
            run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            task = session.get(Task, run.task_id)
            assert task is not None  # workflow_run.task_id is a non-null foreign key
            if resolve_task_bases(session, inp.workspace_id, task):
                session.commit()  # the base every later station uses (#681)
            target = AgentObjective(
                objective=task.title, repo_targets=task.repo_targets
            ).primary_repo_target
            task_id, title = task.id, f"{task.key + ': ' if task.key else ''}{task.title}"
            if target is None:
                raise ApplicationError(
                    f"task {task_id} names no repository",
                    type="RepoTargetMissing",
                    non_retryable=True,
                )
            # As on every other run path: never a repository the workspace has not connected.
            if not repo_connected(session, inp.workspace_id, target.repo):
                raise ApplicationError(
                    f"repository {target.repo!r} is not connected to this workspace",
                    type="RepoNotConnected",
                    non_retryable=True,
                )
        owner, name = split_repo_name(target.repo)
        mirror = workspace_mirrors(inp.workspace_id) / owner / name
        return _Run(
            task_id=task_id,
            title=title[:120],
            repo=target.repo,
            base=target.base_branch,
            mirror=mirror,
            # A line run's branch is ``scf/run-<hex>`` (spec K §4.1); merge bookkeeping
            # keys on it. A run started before the rename keeps its ``forge/`` branch.
            branch=existing_run_branch(mirror, inp.workflow_run_id),
        )

    def creds_of(inp: ServiceStationInput, repo: str) -> GitHubAppCredentials | None:
        if credentials is not None:
            return credentials(inp.workspace_id, repo)
        return workspace_credentials(inp.workspace_id, repo, session_factory=factory)

    def required_creds(inp: ServiceStationInput, repo: str) -> GitHubAppCredentials:
        creds = creds_of(inp, repo)
        if creds is None:
            raise ApplicationError(
                "this workspace has no GitHub App credentials",
                type="GitHubAppNotConfigured",
                non_retryable=True,
            )
        return creds

    def token(inp: ServiceStationInput, creds: GitHubAppCredentials, run: _Run, perms: dict) -> str:
        """A token for ``run.repo`` alone with ``perms``, audited (ADR-0008)."""
        return mint_token(
            creds,
            run.repo,
            perms,
            workspace_id=inp.workspace_id,
            run_id=inp.workflow_run_id,
            transport=transport,
            session_factory=factory,
        )

    def client_of(creds: GitHubAppCredentials, secret: str) -> GitHubClient:
        return GitHubClient(token=secret, base_url=creds.api_base_url, transport=transport)

    def run_pr(
        inp: ServiceStationInput, run: _Run, perms: dict
    ) -> tuple[int, GitHubAppCredentials, str] | ServiceStationResult:
        """The number of the pull request ``pr`` names, the credentials and a token.

        Refused (``ref_refused``) unless it is in the task's repository and on the run's
        own branch: a body never acts on any other ref.
        """
        repo, _, number = str(inp.inputs.get("pr", "")).rpartition("#")
        if repo != run.repo or not number.isdigit():
            return _failed("ref_refused", "the pr input names no pull request of the task")
        creds = required_creds(inp, run.repo)
        secret = token(inp, creds, run, perms)
        with client_of(creds, secret) as client:
            if client.get_pr(run.repo, int(number)).head != run.branch:
                return _failed("ref_refused", f"pull request {number} is not on {run.branch}")
        return int(number), creds, secret

    def prepare_worktree(inp: ServiceStationInput) -> ServiceStationResult:
        """The run's one worktree on its branch, from a freshly fetched base (idempotent)."""
        run = run_of(inp)
        if inp.inputs.get("repo") != run.repo:
            return _failed("repo_mismatch", "the repo input is not the task's repository")
        creds = creds_of(inp, run.repo)
        if creds is not None:
            ensure_mirror(
                run.repo,
                root=workspace_mirrors(inp.workspace_id),
                remote_url=f"{creds.git_base_url}/{run.repo}.git",
                token=token(inp, creds, run, MIRROR_TOKEN_PERMISSIONS),
            )
        elif not (run.mirror / "HEAD").is_file():
            return _failed("repository_unavailable", f"no mirror of {run.repo} to work in")
        if run_worktree(run.mirror, run.branch) is None:
            # Removed when the run finishes or is cancelled; the holder's prefix is what
            # that cleanup removes.
            holder = Path(tempfile.mkdtemp(prefix="scf-wt-"))
            tree = str(holder / "tree")
            exists = not subprocess.run(  # nosec B603 B607  # git with an argv list; no shell
                ["git", "-C", str(run.mirror), "rev-parse", "-q", "--verify", run.branch],
                capture_output=True,
            ).returncode
            args = [tree, run.branch] if exists else ["-b", run.branch, tree, run.base]
            try:
                _git_out(run.mirror, "worktree", "add", *args)
            except subprocess.CalledProcessError:
                shutil.rmtree(holder, ignore_errors=True)  # no empty holder left behind (#533)
                raise
        return ServiceStationResult()

    def checks(inp: ServiceStationInput, run: _Run, commit: str, policy: Any) -> list[CheckRun]:
        return run_declared_checks(
            run.mirror, commit, policy, run_id=inp.workflow_run_id, workspace_id=inp.workspace_id
        )

    def confirm_red(inp: ServiceStationInput) -> ServiceStationResult:
        """``succeeded`` only when the tests fail on the run branch and pass on its base.

        The declared test command runs on both commits; test names are never parsed.
        """
        run = run_of(inp)
        head = run.head()
        base = _git_out(run.mirror, "merge-base", run.base, head).strip()
        try:  # the base's policy, where the run started: an agent cannot change its own checks
            policy = policy_at(run.mirror, base)
        except (ValueError, yaml.YAMLError) as exc:
            return _failed("policy_invalid", str(exc))
        commands = policy.commands if policy else {}
        name = next((n for n in TEST_COMMANDS if commands.get(n)), None)
        if policy is None or name is None:
            return _failed("no_test_command", f"the policy declares none of {TEST_COMMANDS}")
        tests = policy.model_copy(update={"commands": {name: commands[name]}})
        on_base = checks(inp, run, base, tests)[-1]  # after the policy's setup, if any
        if not on_base.passed:
            return _failed("base_not_green", on_base.output_tail[-500:])
        on_head = checks(inp, run, head, tests)[-1]
        if on_head.id != name:  # the setup failed, so the tests did not run
            return _failed(on_head.id, on_head.output_tail[-500:])
        return ServiceStationResult("not_red" if on_head.passed else "succeeded")

    def policy_checks(inp: ServiceStationInput, run: _Run) -> ServiceStationResult:
        """The base's declared commands on a clean checkout of the run head.

        The policy is the one at the commit the run started from on its base branch.
        """
        head = run.head()
        try:
            base = _git_out(run.mirror, "merge-base", run.base, head).strip()
            policy = policy_at(run.mirror, base)
        except (ValueError, yaml.YAMLError) as exc:
            return _failed("policy_invalid", str(exc))
        runs = checks(inp, run, head, policy)
        if not runs:
            return _failed("no_checks_declared", "the policy declares no command")
        failing = [r for r in runs if not r.passed]
        if not failing:
            return ServiceStationResult()
        text = "\n\n".join(
            f"{r.id} (exit {r.exit_code}{', timed out' if r.timed_out else ''}):\n{r.output_tail}"
            for r in failing
        )
        return ServiceStationResult("checks_failed", outputs=_summary(text))

    def local_checks(inp: ServiceStationInput) -> ServiceStationResult:
        """The policy's declared commands on a clean checkout of the run branch (#172)."""
        return policy_checks(inp, run_of(inp))

    def open_pr(inp: ServiceStationInput) -> ServiceStationResult:
        """The run branch's pull request, a draft by default, opened once (#170)."""
        run = run_of(inp)
        if inp.inputs.get("task") != str(run.task_id):
            return _failed("task_mismatch", "the task input is not the run's task")
        with factory() as session:
            task = session.get(Task, run.task_id)
            changed = changed_since_approval(
                session, workspace_id=inp.workspace_id, spec_id=task.spec_id if task else None
            )
        pr = push_and_open_pr(
            repo_path=run.mirror,
            branch=run.branch,
            repo_full_name=run.repo,
            base_branch=run.base,
            title=run.title,
            body=(
                f"Opened by SCF line run `{inp.workflow_run_id}` for task {run.task_id}. "
                "It stays a draft until its checks and CI pass; a person decides the merge."
                + (f"\n\n{changed[0]}" if changed is not None else "")
            ),
            credentials=required_creds(inp, run.repo),
            workspace_id=inp.workspace_id,
            run_id=inp.workflow_run_id,
            session_factory=factory,
            transport=transport,
            push=push,
            reuse_existing=True,
            draft=OpenPrParams.model_validate(inp.params).draft,
        )
        return ServiceStationResult(outputs={"pr_ref": f"{run.repo}#{pr.number}"})

    def push_branch(inp: ServiceStationInput) -> ServiceStationResult:
        """Push the run branch, and only it, with a one-repository token."""
        run = run_of(inp)
        found = run_pr(inp, run, RUN_TOKEN_PERMISSIONS)
        if isinstance(found, ServiceStationResult):
            return found
        _, creds, secret = found
        push(run.mirror, run.branch, f"{creds.git_base_url}/{run.repo}.git", secret)
        return ServiceStationResult()

    def await_ci(inp: ServiceStationInput) -> ServiceStationResult:
        """Poll the run branch head's check runs, heartbeating each poll, until CI decides."""
        run = run_of(inp)
        found = run_pr(inp, run, CI_PERMISSIONS)
        if isinstance(found, ServiceStationResult):
            return found
        _, creds, secret = found
        head, started = run.head(), polling.clock()
        # shortcut: one token for the whole wait (an hour at most, as the station's timeout)
        with client_of(creds, secret) as client:
            while True:
                polling.heartbeat({"phase": "await_ci", "head": head})
                runs = client.check_runs_for_ref(run.repo, head)
                failed = [
                    r
                    for r in runs
                    if r.get("status") == "completed" and r.get("conclusion") not in _CI_PASSING
                ]
                if failed:
                    text = "\n".join(map(_ci_failure, failed))
                    return ServiceStationResult("checks_failed", outputs=_summary(text))
                if runs and all(r.get("status") == "completed" for r in runs):
                    # All skipped or neutral (CI gated off for drafts, say): nothing ran.
                    ran = any(r.get("conclusion") == "success" for r in runs)
                    return ServiceStationResult() if ran else ServiceStationResult("no_checks")
                if not runs and polling.clock() - started >= polling.no_checks_after:
                    return ServiceStationResult("no_checks")  # never green (lore #2361)
                polling.sleep(polling.poll_seconds)
                if polling.cancelled():
                    return _failed("cancelled", "the CI wait was cancelled")

    def mark_pr_ready(inp: ServiceStationInput) -> ServiceStationResult:
        run = run_of(inp)
        found = run_pr(inp, run, {"pull_requests": "write"})
        if isinstance(found, ServiceStationResult):
            return found
        number, creds, secret = found
        with client_of(creds, secret) as client:
            client.mark_pr_ready(run.repo, number)
        return ServiceStationResult()

    def claim(inp: ServiceStationInput) -> ServiceStationResult:
        """Claim the paths the run branch changed since its base (#183), or name who holds one.

        The paths come from git in the mirror, never from an agent's output (ADR-0014).
        """
        run = run_of(inp)
        diff = _git_out(
            run.mirror, "diff", "--name-status", "-z", "-M", f"{run.base}...{run.branch}"
        )
        with factory() as session:
            other = claim_paths(
                session,
                workspace_id=inp.workspace_id,
                repo=run.repo,
                run_id=inp.workflow_run_id,
                paths=changed_paths(diff),
                now=datetime.now(UTC),
            )
            session.commit()
        if other is not None:
            return ServiceStationResult("claim_conflict", outputs={"claimed_by": str(other)})
        return ServiceStationResult()

    def update_branch(inp: ServiceStationInput) -> ServiceStationResult:
        """In the repository's integration slot: merge the base head into the run branch.

        Waits its turn, heartbeating, and gives up with ``timed_out``. A conflict is
        aborted, leaving the branch as it was. The result is checked as local checks
        are. Only the run's local branch changes; delivery stays with push_branch.
        """
        run = run_of(inp)
        worktree = run_worktree(run.mirror, run.branch)
        if worktree is None:
            return _failed("no_worktree", f"no worktree on {run.branch}")
        ws, run_id, started = inp.workspace_id, inp.workflow_run_id, slots.clock()
        while True:
            with factory() as session:
                held = take_slot(
                    session, workspace_id=ws, repo=run.repo, run_id=run_id, now=datetime.now(UTC)
                )
                session.commit()
            if held:
                break
            slots.heartbeat({"phase": "integration_slot"})
            if slots.cancelled() or slots.clock() - started >= UPDATE_WAIT_SECONDS:
                return ServiceStationResult("timed_out", error_code="integration_slot_busy")
            slots.sleep(slots.poll_seconds)
        try:
            creds = creds_of(inp, run.repo)
            if creds is not None:  # the base head as it is now
                ensure_mirror(
                    run.repo,
                    root=workspace_mirrors(ws),
                    remote_url=f"{creds.git_base_url}/{run.repo}.git",
                    token=token(inp, creds, run, MIRROR_TOKEN_PERMISSIONS),
                )
            tree = checkout_git(worktree, worktree_git_dir(run.mirror, worktree))
            merge = subprocess.run(  # nosec B603 B607  # git with an argv list; no shell
                [*tree, *MERGE_IDENTITY, "merge", "--no-edit", f"refs/heads/{run.base}"],
                capture_output=True,
                text=True,
                timeout=MERGE_TIMEOUT_SECONDS,
            )
            if merge.returncode:
                subprocess.run(  # nosec B603 B607  # git with an argv list; no shell
                    [*tree, "merge", "--abort"], capture_output=True, check=False
                )
                return ServiceStationResult(
                    "conflict", outputs=_summary(merge.stdout + merge.stderr)
                )
            return policy_checks(inp, run)
        finally:
            with factory() as session:
                release_slot(session, workspace_id=ws, repo=run.repo, run_id=run_id)
                session.commit()

    def tracker_comment(inp: ServiceStationInput) -> ServiceStationResult:
        """One comment on the run's task's tracker item; its status is never changed."""
        ticket = str(inp.inputs.get("ticket", ""))
        with factory() as session:
            run = _owned_run(session, inp.workflow_run_id, inp.workspace_id)
            link = session.scalars(
                select(PMTaskLink).where(
                    PMTaskLink.workspace_id == inp.workspace_id,
                    PMTaskLink.scf_task_id == run.task_id,
                    or_(PMTaskLink.external_id == ticket, PMTaskLink.external_key == ticket),
                )
            ).first()
            if link is None:
                return _failed("ticket_not_linked", "the ticket is not the run's task's item")
            tracker = {"connection_id": str(link.connection_id), "external_id": link.external_id}
        key = inp.idempotency_key  # one claim per visit: a retried visit posts nothing more
        posted = _post_writeback(
            claim=lambda: _set_state_writeback(
                factory, inp.workflow_run_id, key, {"status": "posting"}, claim=True
            ),
            record=lambda record: _set_state_writeback(factory, inp.workflow_run_id, key, record),
            run_id=inp.workflow_run_id,
            headline=str(inp.inputs.get("body", "")),
            pr_urls=[],
            pr_opened=False,  # no status mapping applies: only the comment is posted
            workspace_id=inp.workspace_id,
            tracker=tracker,
            connections=connections or _connection_service(factory),
        )
        if posted in ("posted", "already_recorded"):
            return ServiceStationResult()
        return _failed(f"comment_{posted}", "the tracker comment was not posted")

    return {
        "scf.prepare_worktree": prepare_worktree,
        "scf.confirm_red": confirm_red,
        "scf.run_checks": local_checks,
        "scf.open_pr": open_pr,
        "scf.push_branch": push_branch,
        "scf.await_ci": await_ci,
        "scf.mark_pr_ready": mark_pr_ready,
        "scf.tracker_comment": tracker_comment,
        "scf.claim_paths": claim,
        "scf.update_branch": update_branch,
    }


__all__ = ["CiPolling", "changed_paths", "line_services", "run_worktree"]
