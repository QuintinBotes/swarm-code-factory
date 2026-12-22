"""The independent reviewer of a governed run's change (#173).

After the declared checks pass and before the pull request is opened, a reviewer
agent on a model family other than the builder's reads the diff against the
acceptance criteria, with read-only repository tools, and returns a verdict.
The diff and the criteria are untrusted data in its prompt (ADR-0014).
"""

from __future__ import annotations

import os
import re
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from scf_agent.providers import (
    LocalCliBridgeClient,
    ModelClientConfig,
    ModelClientError,
    ProviderName,
    build_model_client,
)
from scf_agent.providers.bridge_client import bridge_health
from scf_agent.providers.family import UnknownModelFamily, provider_family, same_family
from scf_agent.providers.local_cli.detect import CliName, cli_named
from scf_agent.tools import ToolRegistry, agent_tool_belt
from scf_contracts import AgentObjective, AgentRunResult, ModelClient, RunStatus
from scf_contracts import env as scf_env
from scf_contracts.orchestration_config import AgentRole
from scf_contracts.review import ReviewVerdict
from scf_db.models import Task
from scf_db.role_config import SqlRoleConfigStore
from scf_orchestration_policy.role_config import resolve_effective_config
from scf_worker.agent_runner import (
    _default_redactor,
    _run_token_budget,
    build_agent_runner,
    metered_model_client,
    run_objective,
)
from scf_worker.observability import build_usage_meter
from scf_worker.observability.cost import RunCostScope
from scf_worker.run_workspace import _git_out, detached_worktree, instructions_at

__all__ = [
    "DIFF_CAP_CHARS",
    "READ_ONLY_TOOLS",
    "REVIEWER_ROLE",
    "HomogeneousReviewerError",
    "ReviewerRefused",
    "builder_that_runs",
    "ensure_heterogeneous",
    "metered_check_client",
    "parse_verdict",
    "refuse_silent_cli",
    "review_change",
    "reviewer_client",
    "reviewer_model",
    "reviewer_tools",
]

#: The ``agent_run.role`` of a reviewer run; the builder's runs keep ``primary``.
REVIEWER_ROLE = "reviewer"
#: The most of the diff the reviewer is given; a longer one is cut and says so.
DIFF_CAP_CHARS = 60_000
#: The reviewer's whole tool registry: it reads, and nothing else.
READ_ONLY_TOOLS = ("read_file", "list_dir", "search_code")
_TIERS = frozenset({"junior", "medior", "senior"})

_INSTRUCTIONS = (
    "You are the independent reviewer. Read the change against every acceptance "
    "criterion; your tools read the repository at the change's head commit. Request "
    "changes when a criterion is not met or the change has a defect; otherwise approve. "
    "Finish with output that is only this JSON object: "
    '{"verdict": "approve" | "request_changes", "findings": [{"file": "<path>", '
    '"line": <number>, "severity": "blocking" | "important" | "minor" | "nit", '
    '"statement": "<what is wrong>"}]}'
)


class ReviewerRefused(Exception):
    """No independent review can be made; ``reason`` names why, for the run's pause."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


class HomogeneousReviewerError(ReviewerRefused):
    """The reviewer's model family is the builder's: it would judge its own work."""

    def __init__(self, message: str) -> None:
        super().__init__("reviewer_same_family", message)


#: The worker's model settings, under both prefixes (``scf_contracts.env``).
_MODEL_PREFIXES = tuple(sorted(scf_env.aliases(["SCF_MODEL_"])))


def reviewer_model(
    session: Session, *, workspace_id: uuid.UUID, project_id: uuid.UUID | None
) -> str:
    """The reviewer's model id from the per-role configuration.

    The built-in default is a tier, not a model a person chose, so it counts as not
    configured; so does a configured tier, which names no model family.
    """
    config = resolve_effective_config(
        SqlRoleConfigStore(session), workspace_id, AgentRole.REVIEWER, project_id=project_id
    )
    if config.source == "default":
        raise ReviewerRefused("reviewer_not_configured", "no reviewer model is configured")
    if config.model_or_tier in _TIERS:
        raise ReviewerRefused(
            "reviewer_not_configured",
            f"the reviewer role names the tier {config.model_or_tier!r}, not a model",
        )
    return config.model_or_tier


def ensure_heterogeneous(builder_model: str | None, reviewer: str) -> None:
    """Refuse a reviewer of the builder's family before any model call."""
    if not builder_model:
        raise ReviewerRefused(
            "reviewer_family_unknown", "the builder's model is not recorded on its run"
        )
    try:
        same = same_family(builder_model, reviewer)
    except UnknownModelFamily as exc:
        raise ReviewerRefused("reviewer_family_unknown", str(exc)) from exc
    if same:
        raise HomogeneousReviewerError(
            f"reviewer {reviewer!r} is of the builder's family ({builder_model!r})"
        )


def _config_for(provider: str, model: str) -> ModelClientConfig | None:
    """The worker's settings for ``provider``, whatever the builder's model is."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(_MODEL_PREFIXES)}
    return ModelClientConfig.from_env(
        {**env, "SCF_MODEL_PROVIDER": provider, "SCF_MODEL_NAME": model}
    )


def builder_that_runs(model: str | None) -> str | None:
    """The builder's ``model``, or for a local CLI the one the bridge runs for it.

    The worker's setting only labels a CLI behind the bridge; the bridge picks it.
    """
    if not (model or "").startswith("local-cli"):
        return model
    config = _config_for(ProviderName.local_cli.value, "")
    if config is None or not config.bridge_url:
        return model
    try:
        clis = bridge_health(config.bridge_url).get("clis")
    except ModelClientError:
        return model
    return f"local-cli:{clis[0]}" if isinstance(clis, list) and clis else model


def _cli_client(cli: CliName) -> ModelClient:
    """A client that runs ``cli`` through the CLI bridge, and no other CLI."""
    refused = "reviewer_not_configured"
    config = _config_for(ProviderName.local_cli.value, "")
    if config is None or not config.bridge_url:
        raise ReviewerRefused(refused, f"the {cli} CLI needs the CLI bridge (SCF_CLI_BRIDGE_URL)")
    try:
        health = bridge_health(config.bridge_url)
        client = LocalCliBridgeClient(
            base_url=config.bridge_url,
            token=config.bridge_token,
            cli_name=cli,
            require_cli=True,
            timeout_s=config.timeout_s,
            redactor=_default_redactor(),
        )
    except ModelClientError as exc:
        raise ReviewerRefused(refused, str(exc)) from exc
    if not health.get("cli_by_name"):
        raise ReviewerRefused(
            refused, "the CLI bridge is too old to run a CLI by name: update and restart it"
        )
    if cli not in (health.get("clis") or []):
        raise ReviewerRefused(
            refused,
            f"the {cli} CLI is not installed where the CLI bridge runs, or its "
            "SCF_LOCAL_CLI_PREFERENCE leaves it out",
        )
    return client


def refuse_silent_cli(model: str, status: RunStatus, error: str | None) -> None:
    """Refuse when the local CLI ``model`` names gave no answer.

    Not signed in, over its quota or unreachable is no judgement on the change, so it
    asks a person rather than the builder for another attempt.
    """
    if status is RunStatus.FAILED and cli_named(model):
        raise ReviewerRefused("reviewer_unavailable", f"{model}: {error or 'no answer'}")


def reviewer_client(model: str) -> ModelClient:
    """A client for ``model`` on its own provider, with that provider's key.

    ``local-cli:<cli>`` runs that CLI through the CLI bridge instead, with no key.
    """
    cli = cli_named(model)
    if cli is not None:
        return _cli_client(cli)
    family = provider_family(model)
    config = _config_for(family.value, model)
    if config is None:
        raise ReviewerRefused(
            "reviewer_not_configured", f"no API key for the reviewer's provider {family.value}"
        )
    try:
        return build_model_client(config, redactor=_default_redactor())
    except ModelClientError as exc:
        raise ReviewerRefused("reviewer_not_configured", str(exc)) from exc


def metered_check_client(
    make: Callable[[str], ModelClient],
    factory: sessionmaker[Session],
    *,
    workspace_id: uuid.UUID,
    workflow_run_id: uuid.UUID,
    task: Task,
    repository: str | None,
) -> Callable[[str], ModelClient]:
    """``make``'s clients for a run's checks, each call in the cost ledger (#899).

    The calls are keyed on the workflow run and its task, never on an agent run: a check's
    verifier or reviewer run is recorded after its calls. A spent hard cap over the task
    refuses the client, so the check pauses for a person as with no model configured.
    """
    from scf_api.services.observability_analytics_service import build_analytics_service

    def build(model: str) -> ModelClient:
        refusal = build_analytics_service(factory).hard_cap_refusal(
            workspace_id=workspace_id,
            project_id=task.project_id,
            repository=repository,
            task_id=task.id,
            refuse_unreadable_store=False,  # the run was admitted
        )
        if refusal is not None:
            raise ReviewerRefused(refusal.reason, refusal.reason)
        scope = RunCostScope(
            build_usage_meter(factory),
            workspace_id=workspace_id,
            agent_run_id=None,
            workflow_run_id=workflow_run_id,
            task_id=task.id,
            project_id=task.project_id,
        )
        return metered_model_client(make(model), scope)

    return build


def reviewer_tools(root: Path) -> ToolRegistry:
    """Read-only tools over ``root``: no tool writes files, commits or runs commands."""
    belt = agent_tool_belt(root, run_id="independent-review")
    registry = ToolRegistry()
    for name in READ_ONLY_TOOLS:
        tool = belt.get(name)
        assert tool is not None, name  # the belt always carries the read tools
        registry.register(tool)
    return registry


_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def parse_verdict(output: str | None) -> ReviewVerdict:
    """The reviewer's verdict, or ``request_changes`` when its output does not parse."""
    text = (output or "").strip()
    fenced = _FENCE.fullmatch(text)
    try:
        verdict = ReviewVerdict.model_validate_json(fenced.group(1) if fenced else text)
    except ValueError:
        return ReviewVerdict(verdict="request_changes", reason="unparseable_verdict")
    # Only the reviewer's judgement comes from its output; the rest is the station's.
    return verdict.model_copy(
        update={"reason": None, "truncated": False, "reviewer_model": None, "builder_model": None}
    )


def review_change(
    repo_path: Path,
    *,
    base: str,
    head: str,
    criteria: list[str],
    client: ModelClient,
    reviewer: str,
    builder_model: str,
    read_first: Sequence[tuple[str, list[str]]] = (),
    survivors: Sequence[dict[str, Any]] = (),
) -> tuple[ReviewVerdict, AgentObjective, AgentRunResult]:
    """Run the reviewer on ``base...head``: its verdict, its objective and how it ended.

    ``read_first`` pairs a one-line reason with the paths whose diffs the reviewer is
    given before the rest of the diff, such as the tests the change modifies (#390).
    ``survivors`` are the mutants on added lines that no test caught (#401).
    Only a reviewer run that succeeded can approve; one that failed or escalated
    requests changes (``reviewer_run_failed``).
    """

    def diff_of(*pathspecs: str) -> str:
        return _git_out(repo_path, "diff", "--no-color", f"{base}...{head}", "--", *pathspecs)

    room, truncated = DIFF_CAP_CHARS, False
    first, shown = [], []
    for why, paths in read_first:
        if paths:
            text = diff_of(*(f":(literal){p}" for p in paths))
            first.append({"why": why, "diff": text[:room]})
            truncated, room = truncated or len(text) > room, max(0, room - len(text))
            shown += paths
    diff = diff_of(*(f":(exclude,literal){p}" for p in shown))
    truncated = truncated or len(diff) > room
    objective = AgentObjective(
        objective="Review the change below against its acceptance criteria.",
        instructions=_INSTRUCTIONS,
        allowed_actions=["read_repo"],
        context={
            "review": {
                "criteria": criteria,
                **({"read_first": first} if first else {}),
                **({"survivors": list(survivors)} if survivors else {}),
                "diff": diff[:room],
                "truncated": truncated,
            },
            # The change may add or edit instruction files: only the base branch's are
            # instructions, and the runtime would otherwise read the head's.
            "agents_md": instructions_at(repo_path, base),
        },
    )
    with detached_worktree(repo_path, head) as worktree:
        runner = build_agent_runner(
            model_client=client,
            tools=reviewer_tools(worktree),
            repo_root=worktree,
            token_budget=_run_token_budget(),
        )
        result = run_objective(runner, objective)
    verdict = (
        parse_verdict(result.output)
        if result.status == RunStatus.SUCCEEDED
        else ReviewVerdict(verdict="request_changes", reason="reviewer_run_failed")
    )
    station = {"truncated": truncated, "reviewer_model": reviewer, "builder_model": builder_model}
    return verdict.model_copy(update=station), objective, result
