"""A line's agent station: one agent with the station's role, tools and token cap (#327).

``scf.run_agent`` hands a station input here. The agent works in the line run's one
worktree, on the run branch the service stations act on, and holds only the tools
``station_tools`` allows. It delivers nothing: pushing, the pull request and the tracker
comment are service stations of their own. Its output must end with ``DECISION: <name>``.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker
from temporalio.exceptions import ApplicationError

from scf_agent.providers.pricing import MODEL_PRICING
from scf_api.observability.redaction import redact_text
from scf_api.services.agent_dispatch import repo_connected
from scf_contracts import AgentObjective, AgentRunResult, SkillProfile, SubAgentRole
from scf_contracts.enums import RunStatus as ResultStatus
from scf_contracts.lines import SUCCEEDED, station_tools
from scf_db.default_branch import resolve_task_bases
from scf_db.models import AgentRun, Task, WorkflowRun
from scf_db.models import SkillProfile as SkillProfileRow
from scf_db.models.enums import RunStatus
from scf_skill import builtin_profiles, to_directives
from scf_worker.agent_runner import configured_model, run_agent_objective
from scf_worker.run_workspace import STATION_KEY
from scf_workflow.temporal.payloads import AgentRunResultDTO, RunAgentInput

logger = logging.getLogger(__name__)

#: A visit's outputs are capped at 16 KiB, so its summary keeps its first characters.
SUMMARY_MAX_CHARS = 4_000

_DECISION = re.compile(r"DECISION:\s*([a-z][a-z0-9_]*)")

_INSTRUCTIONS = (
    "You are the {role} station of an automation line. Do only this station's objective, "
    "with the tools you are given; other stations push, open the pull request and post to "
    "the tracker. Commit any change you make. The last line of your final output must be "
    "`DECISION: <name>`, where <name> is one of: {decisions}. Without it, a person has to "
    "look at the run. If you cannot meet the objective, finish with needs_human instead."
)


def split_decision(output: str | None) -> tuple[str, str | None]:
    """``output`` without its final ``DECISION: <name>`` line, and the name on it."""
    body, _, last = (output or "").strip().rpartition("\n")
    found = _DECISION.fullmatch(last.strip())
    return (body.strip(), found[1]) if found else ((output or "").strip(), None)


def _skill(session: Session, workspace_id: uuid.UUID, name: str | None) -> SkillProfile | None:
    """The workspace's profile of that name, else the built-in one."""
    row = session.scalars(
        select(SkillProfileRow).where(
            SkillProfileRow.workspace_id == workspace_id, SkillProfileRow.name == name
        )
    ).first()
    if row is not None:
        return SkillProfile.model_validate({**row.behavior, "name": row.name})
    profile = builtin_profiles().get(name or "")
    if profile is None:
        logger.warning("no skill profile %r: the station's role alone sets its tools", name)
    return profile


def _tools(role: SubAgentRole, skill: SkillProfile | None, task: Task) -> list[str]:
    """What the station may do: its role within the profile, never past what the task allows."""
    directives = to_directives(skill) if skill else None
    tools = set(station_tools(role, directives.allowed_actions if directives else ()))
    if task.allowed_actions:
        tools &= set(task.allowed_actions)
    tools -= set(task.restricted_actions or ())
    return sorted(tools - (directives.forbidden_actions if directives else frozenset()))


def station_result(
    agent_run_id: uuid.UUID, result: AgentRunResult, decisions: list[str]
) -> AgentRunResultDTO:
    """What the line routes on. No valid decision is no confidence, which parks the run."""
    summary, decision = split_decision(result.output)
    if result.summary and result.summary != result.output:
        summary = split_decision(result.summary)[0]
    decided = decision in decisions
    usage = result.artifacts.get("model_usage") or {}
    priced = usage.get("model") in MODEL_PRICING and not usage.get("estimated_calls")
    status = {ResultStatus.SUCCEEDED: "succeeded", ResultStatus.ESCALATED: "awaiting_input"}
    return AgentRunResultDTO(
        agent_run_id=agent_run_id,
        status=status.get(result.status, "failed"),
        confidence=(1.0 if result.confidence is None else result.confidence) if decided else 0.0,
        needs_human_reason=result.error or result.stop_detail,
        branch_name=result.artifacts.get("branch"),
        head_commit_sha=result.artifacts.get("head_commit"),
        # The tokens counted against the cap, so the line's budget and its caps agree.
        tokens_used=int(result.artifacts.get("budget_tokens") or 0),
        cost_usd=usage.get("cost_usd") if priced else None,
        priced=priced,
        decision=decision if decided else None,
        summary_ref=redact_text(summary)[:SUMMARY_MAX_CHARS] or None,
        stop_reason=result.stop_reason.value if result.stop_reason else None,
    )


def run_station_agent(
    factory: sessionmaker[Session],
    inp: RunAgentInput,
    owned_run: Callable[[Session, uuid.UUID, uuid.UUID], WorkflowRun],
) -> AgentRunResultDTO:
    """Run one visit's agent; a repeated call returns the first one's recorded result."""
    agent_run_id = uuid.uuid5(inp.workflow_run_id, inp.idempotency_key)
    decisions = inp.decisions or [SUCCEEDED]
    role = SubAgentRole(str(inp.role))
    with factory() as session:
        run = owned_run(session, inp.workflow_run_id, inp.workspace_id)
        row = session.get(AgentRun, agent_run_id)
        if row is not None:
            recorded = AgentRunResult.model_validate(row.output or {})
            if recorded.status == ResultStatus.PENDING:  # an earlier call never finished
                recorded.status, recorded.error = ResultStatus.FAILED, "run did not finish"
            return station_result(agent_run_id, recorded, decisions)
        task = session.get(Task, run.task_id)
        assert task is not None  # workflow_run.task_id is a non-null foreign key
        if resolve_task_bases(session, inp.workspace_id, task):
            session.commit()
        skill = _skill(session, inp.workspace_id, inp.skill_profile)
        tools = _tools(role, skill, task)
        objective = AgentObjective(
            task_id=task.id,
            key=task.key,
            objective=inp.objective or "",
            instructions=_INSTRUCTIONS.format(role=role.value, decisions=", ".join(decisions)),
            repo_targets=task.repo_targets,
            skill_profile=skill,
            allowed_actions=tools,
            restricted_actions=task.restricted_actions,
            model=inp.model,
            context={
                "workspace_id": str(inp.workspace_id),
                "agent_run_id": str(agent_run_id),
                "workflow_run_id": str(inp.workflow_run_id),
                STATION_KEY: {"tools": tools, "max_tokens": inp.max_tokens},
            },
        )
        target = objective.primary_repo_target
        if target is not None:
            if not repo_connected(session, inp.workspace_id, target.repo):
                raise ApplicationError(
                    f"{target.repo} is not connected to workspace {inp.workspace_id}",
                    type="RepoNotConnected",
                    non_retryable=True,
                )
            objective.context["repo_full_name"] = target.repo
        session.add(
            AgentRun(
                id=agent_run_id,
                workspace_id=inp.workspace_id,
                workflow_run_id=inp.workflow_run_id,
                task_id=task.id,
                role=role.value,
                skill_profile=inp.skill_profile,
                inputs=objective.model_dump(mode="json"),
                status=RunStatus.PENDING,
                model=inp.model or configured_model(),
            )
        )
        session.commit()
    result, _ = run_agent_objective(objective, deliver=False)
    return station_result(agent_run_id, result, decisions)


__all__ = ["run_station_agent", "split_decision", "station_result"]
