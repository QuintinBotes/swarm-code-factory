"""One governed run over several repositories (#381).

The run keeps one agent, one set of gates and one approval; each repository keeps its own
worktree, policy, checks, review, attestation and pull request. What is per repository goes
through the code a one-repository run uses, given a view of the run for that repository:
an objective naming only it (:func:`repository_objectives`) or an agent run holding only
its commits and criteria (:func:`repository_view`). A task with one repository never
reaches this module's bodies.
"""

from __future__ import annotations

import copy
import logging
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError

from scf_agent.tools import Tool, ToolRegistry, ToolResult
from scf_contracts import (
    AgentObjective,
    AgentRunResult,
    CodeHost,
    CrossPRLink,
    MergePlan,
    RepoMergeStatus,
    RepoTarget,
)
from scf_contracts.run_context import (
    PR_GROUP_KEY,
    PULL_REQUEST_KEY,
    PULL_REQUESTS_KEY,
    REPOSITORIES_KEY,
    REVIEWS_KEY,
)
from scf_db.line_claims import claim_paths
from scf_db.models import AgentRepoWorkspace, AgentRun, PRGroup, Task, WorkflowRun
from scf_db.models.connections import RepositoryConnection
from scf_db.models.enums import RepoRole
from scf_worker.code_hosts import run_code_host
from scf_worker.finalizer import RUN_TOKEN_PERMISSIONS
from scf_worker.review_rules import POLICY_COMMIT_KEY
from scf_worker.run_workspace import (
    REVISION_BRANCH_KEY,
    RunWorkspace,
    instructions_at,
    prepared_workspace,
)
from scf_workflow.exceptions import WorkflowError
from scf_workflow.multi_repo import MergePlanBuilder, MultiRepoMergeGate
from scf_workflow.temporal.payloads import (
    ChecksResult,
    OpenPrInput,
    OpenPrResult,
    RunChecksInput,
)

logger = logging.getLogger(__name__)

#: On an objective's context, ``{repository: {"branch", "head"}}``: the pull request
#: branches a revision (#387) continues from.
REVISION_BRANCHES_KEY = "revision_branches"
#: On the run's context, the failures its open pull requests were told of, once each.
GROUP_FAILURES_KEY = "pr_group_failures"
#: What a run over several repositories claims in each when its task limits no path.
WHOLE_REPOSITORY = "**"


# --------------------------------------------------------------------------- #
# The repositories of a run                                                     #
# --------------------------------------------------------------------------- #


def merge_plan(repo_targets: Iterable[Any]) -> tuple[list[RepoTarget], MergePlan | None]:
    """The task's targets, its primary first, and their merge plan when there are several.

    Raises the plan's ``WorkflowError`` for several targets no run can work on.
    """
    targets = [RepoTarget.model_validate(t) for t in repo_targets or []]
    if len(targets) < 2:
        return targets, None
    plan = MergePlanBuilder.build(targets)
    return sorted(targets, key=lambda t: t.repo != plan.primary_repo_id), plan


def _planned(repo_targets: Iterable[Any]) -> tuple[list[RepoTarget], MergePlan | None]:
    try:
        return merge_plan(repo_targets)
    except WorkflowError as exc:
        raise ApplicationError(str(exc), type="RepoTargetsInvalid", non_retryable=True) from exc


def several_code_hosts(session: Session, workspace_id: uuid.UUID, repos: list[str]) -> bool:
    """Whether the repositories are on more than one code host: no group spans two."""
    hosts = session.execute(
        select(RepositoryConnection.provider, RepositoryConnection.host).where(
            RepositoryConnection.workspace_id == workspace_id,
            RepositoryConnection.is_active.is_(True),
            RepositoryConnection.repo_id.in_(repos) | RepositoryConnection.name.in_(repos),
        )
    )
    return len({tuple(row) for row in hosts}) > 1


def claim_repositories(session: Session, run: WorkflowRun, task: Task) -> None:
    """Hold the task's paths in every repository before its agent starts, or refuse (#183).

    shortcut: a task with no ``allowed_paths`` claims each whole repository, which keeps
    out another such run but not a line run's claim of single paths; compare globs with
    paths in ``claim_paths`` once that happens. The caller commits.
    """
    targets, plan = _planned(task.repo_targets)
    if plan is None:
        return
    for repo in sorted(t.repo for t in targets):  # one order, so two runs cannot deadlock
        holder = claim_paths(
            session,
            workspace_id=run.workspace_id,
            repo=repo,
            run_id=run.id,
            paths=task.allowed_paths or [WHOLE_REPOSITORY],
            now=datetime.now(UTC),
        )
        if holder is not None:
            session.rollback()
            raise ApplicationError(
                f"claim_conflict: workflow run {holder} is changing {repo}",
                type="ClaimConflict",
                non_retryable=True,
            )


def repository_target(repo_targets: Iterable[Any], repo: str | None) -> RepoTarget | None:
    """``repo``'s target, or the task's primary one when no repository is named."""
    objective = AgentObjective(objective="target", repo_targets=list(repo_targets or []))
    if repo is None:
        return objective.primary_repo_target
    return next(t for t in objective.repo_targets if t.repo == repo)


# --------------------------------------------------------------------------- #
# The agent step                                                                #
# --------------------------------------------------------------------------- #


def spans_repositories(objective: AgentObjective) -> bool:
    """Whether this is a workflow run's agent over several repositories."""
    return len(objective.repo_targets) > 1 and bool(objective.context.get("workflow_run_id"))


def repository_objectives(objective: AgentObjective) -> list[AgentObjective]:
    """``objective`` once per repository, the primary first, each naming only that one.

    Once :func:`with_repositories` recorded them, each also names its mirror and the
    commit its policy is read at.
    """
    targets, _ = _planned(t.model_dump(mode="json") for t in objective.repo_targets)
    known = {e["repo"]: e for e in objective.context.get(REPOSITORIES_KEY) or []}
    own = {"repo_path", POLICY_COMMIT_KEY, "tests_command", REPOSITORIES_KEY, REVISION_BRANCH_KEY}
    shared = {k: v for k, v in objective.context.items() if k not in own}
    revisions = shared.pop(REVISION_BRANCHES_KEY, None) or {}
    each = []
    for target in targets:
        entry = known.get(target.repo, {})
        context = {
            **shared,
            "repo_full_name": target.repo,
            **{k: entry[k] for k in ("repo_path", POLICY_COMMIT_KEY) if entry.get(k)},
            **({REVISION_BRANCH_KEY: revisions[target.repo]} if target.repo in revisions else {}),
        }
        update = {"repo_targets": [target], "context": context}
        each.append(objective.model_copy(update=update))
    return each


def with_repositories(objective: AgentObjective, each: list[AgentObjective]) -> AgentObjective:
    """``objective`` with what the worker resolved for each of its repositories.

    The primary's mirror and policy commit are also the objective's own, where every
    reader of a one-repository run finds them.
    """
    entries = []
    for sub in each:
        [target] = sub.repo_targets
        mirror, commit = Path(str(sub.context["repo_path"])), sub.context[POLICY_COMMIT_KEY]
        entries.append(
            {
                "repo": target.repo,
                "role": target.role,
                "base_branch": target.base_branch,
                "repo_path": str(mirror),
                POLICY_COMMIT_KEY: commit,
                "tests_command": sub.context.get("tests_command"),
                "instructions": instructions_at(mirror, str(commit)),
            }
        )
    primary = each[0].context
    kept = ("repo_path", POLICY_COMMIT_KEY, "tests_command")
    context = {**objective.context, **{k: primary[k] for k in kept if k in primary}}
    return objective.model_copy(update={"context": {**context, REPOSITORIES_KEY: entries}})


def repository_tools(belts: dict[str, ToolRegistry]) -> ToolRegistry:
    """One tool belt over several: each tool takes the repository it acts on, by name.

    There is no default repository. The call goes to that repository's own tool, which is
    confined to its worktree and runs its commands in its sandbox.
    """
    merged = ToolRegistry()
    names = dict.fromkeys(name for belt in belts.values() for name in belt.names())
    for name in names:
        tools = {repo: tool for repo, belt in belts.items() if (tool := belt.get(name))}
        merged.register(_repository_tool(name, tools))
    return merged


def _repository_tool(name: str, tools: dict[str, Tool]) -> Tool:
    def run(arguments: dict[str, Any]) -> ToolResult:
        given = dict(arguments)
        tool = tools.get(str(given.pop("repo", None)))
        if tool is None:
            return ToolResult(ok=False, error=f"repo is required: one of {', '.join(tools)}")
        return tool.run(given)

    first = next(iter(tools.values()))
    schema = copy.deepcopy(first.input_schema) or {"type": "object"}
    repo = {"type": "string", "enum": list(tools), "description": "The repository to act on"}
    schema["properties"] = {"repo": repo, **(schema.get("properties") or {})}
    schema["required"] = ["repo", *(schema.get("required") or [])]
    return replace(first, name=name, handler=run, input_schema=schema)


@contextmanager
def prepared_repositories(
    objective: AgentObjective,
    *,
    run_id: uuid.UUID,
    workspace_id: uuid.UUID,
    model: str | Callable[[], str | None] | None,
) -> Iterator[RunWorkspace]:
    """The primary's workspace, with one tool belt over every repository's own worktree."""
    with ExitStack() as stack:
        group: list[tuple[RepoTarget, RunWorkspace]] = []
        for sub in repository_objectives(objective):
            [target] = sub.repo_targets
            workspace = stack.enter_context(
                prepared_workspace(
                    sub,
                    run_id=run_id,
                    workspace_id=workspace_id,
                    model=model,
                    # A sandbox is named for its run, and these are up at the same time.
                    sandbox_id=uuid.uuid5(run_id, target.repo) if group else run_id,
                )
            )
            assert workspace is not None  # every repository was resolved
            group.append((target, workspace))
        tools = repository_tools({target.repo: ws.tools for target, ws in group})
        yield replace(group[0][1], tools=tools, repositories=tuple(group))


def record_workspaces(
    session: Session, workspace_id: uuid.UUID, agent_run_id: uuid.UUID, result: AgentRunResult
) -> None:
    """One ``agent_repo_workspace`` row per repository the agent worked in; the caller commits.

    A retried step replaces what an earlier try of the same agent run stored.
    """
    mine = AgentRepoWorkspace.agent_run_id == agent_run_id
    session.execute(delete(AgentRepoWorkspace).where(mine))
    for entry in result.artifacts.get(REPOSITORIES_KEY) or []:
        session.add(
            AgentRepoWorkspace(
                workspace_id=workspace_id,
                agent_run_id=agent_run_id,
                repo_id=entry["repo"],
                role=RepoRole(entry["role"]),
                worktree_path=entry["worktree_path"],
                branch_name=entry["branch"],
                base_branch=entry["base_branch"],
                base_commit_sha=entry["base_commit"],
                head_commit_sha=entry["head_commit"],
            )
        )


def revision_branches(context: dict[str, Any]) -> dict[str, dict[str, str]]:
    """The branch and head of each pull request of the run's group, by repository."""
    return {
        p["repository"]: {"branch": p["branch"], "head": p["head"]}
        for p in context.get(PULL_REQUESTS_KEY) or []
        if p.get("repository")
    }


def repository_results(
    objective: AgentObjective, result: AgentRunResult
) -> list[tuple[AgentObjective, AgentRunResult]]:
    """The run as each of its repositories sees it; itself for a run on one."""
    if not result.artifacts.get(REPOSITORIES_KEY):
        return [(objective, result)]
    return [
        (
            sub,
            result.model_copy(
                update={
                    "artifacts": repository_artifacts(result.artifacts, sub.repo_targets[0].repo)
                }
            ),
        )
        for sub in repository_objectives(objective)
    ]


# --------------------------------------------------------------------------- #
# The checks step                                                               #
# --------------------------------------------------------------------------- #


def repository_artifacts(artifacts: dict[str, Any], repo: str | None) -> dict[str, Any]:
    """An agent run's artifacts with ``repo``'s branch and commits as the run's own."""
    if repo is None:
        return artifacts
    entries = artifacts.get(REPOSITORIES_KEY) or []
    entry: dict[str, Any] = next((e for e in entries if e["repo"] == repo), {})
    # A repository the run did not record has no commit: never the primary's.
    rest = {k: v for k, v in artifacts.items() if k not in ("branch", "head_commit", "base_commit")}
    return {**rest, **entry}


def _criterion_repository(artifacts: dict[str, Any], criterion: Any) -> str | None:
    """The repository the builder's proof map puts ``criterion`` in; ``None``: the primary."""
    proof = artifacts.get("criterion_proof")
    entry = proof.get(str(criterion)) if isinstance(proof, dict) else None
    named = str(entry.get("repo") or "").lower() if isinstance(entry, dict) else ""
    entries = artifacts.get(REPOSITORIES_KEY) or []
    others = [e["repo"] for e in entries if e["role"] != "primary"]
    return next((repo for repo in others if repo.lower() == named), None)


def repository_view(agent_run: AgentRun, repo: str | None) -> AgentRun:
    """The builder's run as ``repo``'s gates read it: its commits, and the criteria the
    proof map puts there. The primary's are all the others, so none goes unjudged.

    A copy that is never stored; the run itself when no repository is named.
    """
    if repo is None:
        return agent_run
    artifacts = (agent_run.output or {}).get("artifacts") or {}
    mine = repository_artifacts(artifacts, repo)
    where = None if mine.get("role") == "primary" else repo
    inputs = dict(agent_run.inputs or {})
    criteria = [
        c
        for c in inputs.get("acceptance_criteria") or []
        if _criterion_repository(artifacts, c.get("id")) == where
    ]
    proof = artifacts.get("criterion_proof")
    if isinstance(proof, dict):
        ids = {str(c.get("id")) for c in criteria}
        mine["criterion_proof"] = {
            cid: entry
            for cid, entry in proof.items()
            if (_criterion_repository(artifacts, cid) == where and (where is None or cid in ids))
        }
    return AgentRun(
        id=agent_run.id,
        workspace_id=agent_run.workspace_id,
        workflow_run_id=agent_run.workflow_run_id,
        task_id=agent_run.task_id,
        role=agent_run.role,
        model=agent_run.model,
        skill_profile=agent_run.skill_profile,
        status=agent_run.status,
        inputs={**inputs, "acceptance_criteria": criteria},
        output={**(agent_run.output or {}), "artifacts": mine},
    )


def repositories_to_check(agent_run: AgentRun | None) -> list[str]:
    """The primary, then each repository the run changed or proves a criterion in."""
    artifacts = ((agent_run.output or {}).get("artifacts") or {}) if agent_run else {}
    proof = artifacts.get("criterion_proof")
    proven_in = {
        _criterion_repository(artifacts, cid) for cid in (proof if isinstance(proof, dict) else ())
    }
    return [
        e["repo"]
        for e in artifacts.get(REPOSITORIES_KEY) or []
        if e["role"] == "primary" or e["changed"] or e["repo"] in proven_in
    ]


def check_each(
    factory: sessionmaker[Session],
    inp: RunChecksInput,
    repositories: Sequence[str],
    check: Callable[[RunChecksInput], ChecksResult],
) -> ChecksResult:
    """Check each repository in turn as a run on it alone; a pause for a person stops there.

    A failure does not stop the others, so the builder reads every repository's failures
    at once. Pull requests the run opened before (a revision's) are told of it.
    """
    results: dict[str, bool] = {}
    pause: str | None = None
    for i, repo in enumerate(repositories):
        key = inp.idempotency_key if i == 0 else f"{inp.idempotency_key}:{repo}"
        checks = check(replace(inp, repository=repo, idempotency_key=key))
        results |= {f"{repo}: {name}": passed for name, passed in checks.results.items()}
        if checks.pause_reason is not None:
            pause = checks.pause_reason
            break
    failed = [name for name, passed in results.items() if not passed]
    if failed:
        tell_group(
            factory,
            workspace_id=inp.workspace_id,
            run_id=inp.workflow_run_id,
            key=f"checks:{inp.attempt}",
            text=f"Checks failed on attempt {inp.attempt + 1}: {', '.join(failed)}.",
        )
    return ChecksResult(results=results, pause_reason=pause)


# --------------------------------------------------------------------------- #
# The pull request step                                                         #
# --------------------------------------------------------------------------- #

#: Opens one repository's pull request: the result, the description and its code host.
OpenOne = Callable[[OpenPrInput], tuple[OpenPrResult, str, CodeHost | None]]


def pull_request_records(
    context: dict[str, Any], repo: str, opened: dict[str, Any], *, primary: bool
) -> dict[str, Any]:
    """The run's records of ``repo``'s pull request, beside those of its group."""
    others = [p for p in context.get(PULL_REQUESTS_KEY) or [] if p.get("repository") != repo]
    records = {PULL_REQUESTS_KEY: [*others, {"repository": repo, **opened}]}
    # The one record a one-repository run has is the primary's, which readers match with
    # the task's primary repository.
    return {**records, PULL_REQUEST_KEY: opened} if primary else records


def group_section(links: list[CrossPRLink], unchanged: list[str], repo: str) -> str:
    """What each pull request says of its group: every pull request, in merge order."""
    lines = [
        f"{link.merge_order}. `{link.repo_id}` #{link.pr_number}: {link.url}"
        + (" (this pull request)" if link.repo_id == repo else "")
        for link in links
    ]
    section = "This is one change over several repositories. Merge its pull requests in this order:"
    if unchanged:
        lines += ["", "Left unchanged: " + ", ".join(f"`{name}`" for name in unchanged) + "."]
    return "\n".join([section, "", *lines])


def open_group(
    factory: sessionmaker[Session],
    inp: OpenPrInput,
    repo_targets: list[Any],
    agent_run: AgentRun,
    open_one: OpenOne,
) -> OpenPrResult:
    """Open one pull request per changed repository, in merge order, and link them (#381).

    Each is opened as a one-repository run opens its own, so a retry finds those already
    open. Their descriptions then name one another, and one ``pr_group`` row holds the run.
    """
    targets, plan = _planned(repo_targets)
    assert plan is not None
    entries = ((agent_run.output or {}).get("artifacts") or {}).get(REPOSITORIES_KEY) or []
    changed = {e["repo"] for e in entries if e["changed"]}
    unchanged = [t.repo for t in targets if t.repo not in changed]
    reviewed = str((inp.review or {}).get("repository") or plan.primary_repo_id)
    opened: list[tuple[str, OpenPrResult, str, CodeHost]] = []
    # With nothing changed anywhere, the primary refuses as a one-repository run does.
    for repo in [r for r in plan.merge_order if r in changed] or [plan.primary_repo_id]:
        one = replace(
            inp,
            repository=repo,
            branch_name=None,
            review=inp.review if repo.lower() == reviewed.lower() else None,
        )
        try:
            pr, body, host = open_one(one)
            assert host is not None  # it opened a pull request: the plan refuses branch delivery
            opened.append((repo, pr, body, host))
        except Exception as exc:
            tell_group(
                factory,
                workspace_id=inp.workspace_id,
                run_id=inp.workflow_run_id,
                key=f"open:{inp.attempt}:{repo}",
                text=f"The pull request for `{repo}` could not be opened ({type(exc).__name__}).",
                hosts={name: host for name, _, _, host in opened},
            )
            raise
    links = [
        CrossPRLink(repo_id=repo, pr_number=pr.pr_number, url=pr.pr_url, merge_order=i)
        for i, (repo, pr, _, _) in enumerate(opened, start=1)
    ]
    group = {
        "merge_order": plan.merge_order,
        "unchanged": unchanged,
        "links": [link.model_dump(mode="json") for link in links],
    }
    with factory() as session:
        run = session.get(WorkflowRun, inp.workflow_run_id)
        described = run is not None and run.context.get(PR_GROUP_KEY) == group
    if not described:  # a retry or a revision keeps what a person wrote in them since
        for repo, pr, body, host in opened:
            assert pr.pr_number is not None
            token = host.token(repo, RUN_TOKEN_PERMISSIONS)
            section = group_section(links, unchanged, repo)
            host.update_pr(repo, pr.pr_number, f"{body}\n\n{section}", token=token)
    with factory() as session:
        # Locked, so an activity that outlived its timeout and its retry store one row.
        run = session.get(WorkflowRun, inp.workflow_run_id, with_for_update=True)
        assert run is not None  # the caller read it
        row = session.scalar(select(PRGroup).where(PRGroup.workflow_run_id == run.id))
        if row is None:
            row = PRGroup(
                workspace_id=run.workspace_id, workflow_run_id=run.id, task_id=run.task_id
            )
            session.add(row)
        row.repo_count, row.merge_order = len(links), [link.repo_id for link in links]
        run.context = {**run.context, PR_GROUP_KEY: group}
        session.commit()
    first = next((pr for repo, pr, _, _ in opened if repo == plan.primary_repo_id), opened[0][1])
    return first


def tell_group(
    factory: sessionmaker[Session],
    *,
    workspace_id: uuid.UUID,
    run_id: uuid.UUID,
    key: str,
    text: str,
    hosts: dict[str, CodeHost] | None = None,
) -> None:
    """Comment ``text`` once on every pull request the run has open; none is closed.

    Best effort: a comment that cannot be posted is logged, and the failure it tells of
    still stands.
    """
    with factory() as session:
        run = session.get(WorkflowRun, run_id)
        assert run is not None and run.workspace_id == workspace_id  # the caller checked it
        told = run.context.get(GROUP_FAILURES_KEY) or []
        pulls = [p for p in run.context.get(PULL_REQUESTS_KEY) or [] if p.get("repository")]
        if not pulls or key in told:
            return
        # Recorded first: a retry repeats no comment.
        run.context = {**run.context, GROUP_FAILURES_KEY: [*told, key]}
        session.commit()
    body = (
        f"SCF workflow run `{run_id}`: {text}\n\nThis pull request is part of a change over "
        "several repositories. It stays open, and the change is not ready to merge."
    )
    for pull in pulls:
        repo = pull["repository"]
        try:
            host = (hosts or {}).get(repo) or run_code_host(
                workspace_id, repo, run_id=run_id, session_factory=factory
            )
            if host is not None:
                token = host.token(repo, RUN_TOKEN_PERMISSIONS)
                host.comment_pr(repo, int(pull["number"]), body, token=token)
        except Exception:
            logger.exception("could not comment on %s of workflow run %s", repo, run_id)


# --------------------------------------------------------------------------- #
# The pr gate                                                                   #
# --------------------------------------------------------------------------- #


def group_readiness(
    repo_targets: list[Any],
    context: dict[str, Any],
    heads: dict[str, str],
    ci: dict[str, bool],
    *,
    spec_validated: bool,
) -> tuple[bool, list[str]]:
    """Whether every changed repository is ready to merge, and what each one lacks.

    ``heads`` is the head commit of each changed repository. A repository is reviewed when
    the independent reviewer approved it in the run's last check attempt.
    """
    targets, plan = _planned(repo_targets)
    assert plan is not None
    reviews = [r for r in context.get(REVIEWS_KEY) or [] if r.get("verdict")]
    statuses = []
    for target in targets:
        own = [r for r in reviews if r.get("repository") == target.repo]
        last: dict[str, Any] = max(own, key=lambda r: r.get("attempt", 0), default={})
        statuses.append(
            RepoMergeStatus(
                repo_id=target.repo,
                has_changes=target.repo in heads,
                required_for_merge=target.required_for_merge,
                review_approved=last.get("verdict") == "approve",
                ci_green=ci.get(target.repo, False),
                spec_validated=spec_validated,
            )
        )
    gate = MultiRepoMergeGate.evaluate(statuses, plan.merge_order)
    return gate.can_merge and bool(heads), gate.blocking_reasons


__all__ = [
    "REVISION_BRANCHES_KEY",
    "check_each",
    "claim_repositories",
    "group_readiness",
    "merge_plan",
    "open_group",
    "prepared_repositories",
    "pull_request_records",
    "record_workspaces",
    "repositories_to_check",
    "repository_artifacts",
    "repository_objectives",
    "repository_results",
    "repository_target",
    "repository_tools",
    "repository_view",
    "revision_branches",
    "several_code_hosts",
    "spans_repositories",
    "with_repositories",
]
