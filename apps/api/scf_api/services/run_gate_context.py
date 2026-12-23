"""What a run's ``spec``, ``plan`` and ``pr`` gates show the person deciding them (#723).

Read from what the run already keeps: the objective it started with, its task and the
task's spec as last saved, and for ``pr`` the builder's change and the latest check
attempt. Everything is read in the request's own workspace, so a run or task of another
one is as good as none. A gate with nothing to read says so in ``details_missing``
instead of passing a title off as the whole story.

Task, issue and spec text is untrusted: it is returned as plain text, never as markup.
"""

from __future__ import annotations

from typing import Any, ClassVar

from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from scf_api.services.projection_service import criteria_without_task
from scf_api.services.run_hold import held_because
from scf_api.services.run_plan import NO_PLAN_KEY, no_plan_reason
from scf_api.services.spec_facts import facts_to_show, spec_of_run
from scf_api.services.spec_version_service import list_versions
from scf_approval.models import (
    ApprovalAction,
    ApprovalContext,
    ApprovalRequest,
    GateType,
    RiskFlag,
)
from scf_approval.registry import bare_context, default_actions
from scf_contracts import RiskClass, SpecManifest
from scf_contracts.run_context import (
    CHECKS_KEY,
    CRITERIA_KEY,
    HELD_OUT_DRAFTING_KEY,
    KNOWLEDGE_FAILED_KEY,
    PLAN_KEY,
    PULL_REQUEST_KEY,
    PULL_REQUESTS_KEY,
)
from scf_db.base import in_workspace
from scf_db.models import AgentRun, RiskClassification, Task, WorkflowRun

__all__ = ["PlanGateProvider", "PrGateProvider", "SpecGateProvider"]

#: Agent runs of a workflow run that change nothing: the reviewer's and the verifier's.
_NOT_BUILDERS = ("reviewer", "verifier")

_ASKED = "What was asked for"
_REQUIREMENTS = "Requirements"
_CRITERIA = "Acceptance criteria"
#: The sections that say what the work is; the rest say where and within what limits.
_SUBSTANCE = {_ASKED, _REQUIREMENTS, _CRITERIA}


def _row(section: str, text: str, ident: Any = None) -> dict[str, Any]:
    return {"section": section, "text": text, **({"id": str(ident)} if ident else {})}


def _kept_objective(run: WorkflowRun | None) -> dict[str, Any]:
    """The objective the run was started with, as issue dispatch and the API keep it."""
    trigger = run.context.get("trigger") if run is not None else None
    return (trigger or {}).get("objective") or {}


def _criterion(raw: Any) -> tuple[str, str]:
    """A criterion's id and text; older tasks keep a bare string."""
    if isinstance(raw, dict):
        ident = str(raw.get("id") or "")
        return ident, str(raw.get("text") or ident)
    return "", str(raw)


def _spec(session: Session, task: Task) -> SpecManifest | None:
    """The task's spec as last saved in its own workspace."""
    if task.spec_id is None:
        return None
    versions = list_versions(session, workspace_id=task.workspace_id, spec_id=task.spec_id)
    return SpecManifest.model_validate(versions[0].manifest) if versions else None


def _criteria(kept: dict[str, Any], task: Task, spec: SpecManifest | None) -> list[tuple[str, str]]:
    own = kept.get("acceptance_criteria") or task.acceptance_criteria
    if own or spec is None:
        return [_criterion(c) for c in own or []]
    return [(c.id, c.text) for c in spec.acceptance_criteria]


def _requirements(
    kept: dict[str, Any], task: Task, spec: SpecManifest | None
) -> list[dict[str, Any]]:
    """What the run will do, where and within what limits, a section at a time."""
    rows: list[dict[str, Any]] = []
    description = (kept.get("description") or task.description or "").strip()
    # An objective started with no description of its own leads with the task's title.
    if description and description != f"Task {task.key}: {task.title}":
        rows.append(_row(_ASKED, description))
    if spec is not None:
        rows += [_row(_REQUIREMENTS, r.text, r.id) for r in spec.requirements]
    rows += [_row(_CRITERIA, text, ident) for ident, text in _criteria(kept, task, spec)]
    if spec is not None:
        rows += [_row("Out of scope", n.text, n.id) for n in spec.non_goals]
        rows += [_row("Constraints", c.text, c.id) for c in spec.constraints]
        rows += [
            _row("Open questions", q.text, q.id) for q in spec.open_questions if not q.resolution
        ]
    # The task's repository is the one every step of the run works in.
    for target in task.repo_targets or kept.get("repo_targets") or []:
        base = target.get("base_branch")
        branch = f"from branch {base}" if base else "from its default branch"
        rows.append(_row("Repository", f"{target.get('repo')}, {branch}"))
    paths = [_row("Paths it may change", path) for path in task.allowed_paths]
    rows += paths or [
        _row("Paths it may change", "The task sets no limit; the repository's policy applies.")
    ]
    rows += [_row("Actions it may take", a) for a in task.allowed_actions]
    rows += [_row("Actions it may not take", a) for a in task.restricted_actions]
    return rows


class _RunGateProvider:
    """The work behind a gate, from the run or the task its request names."""

    gate_type: ClassVar[GateType]

    async def build_context(
        self, request: ApprovalRequest, *, session: Session | None = None
    ) -> ApprovalContext:
        context = bare_context(request)
        run = task = None
        if session is not None:
            workspace_id = request.workspace_id
            if request.workflow_run_id is not None:
                run = in_workspace(session, WorkflowRun, request.workflow_run_id, workspace_id)
            task_id = run.task_id if run is not None else request.task_id
            if task_id is not None:
                task = in_workspace(session, Task, task_id, workspace_id)
        if session is None or task is None:
            context.details_missing = (
                "SCF found no run or task behind this gate: all it has is a title."
            )
            return context
        if run is not None and request.gate_type is not GateType.PR:
            context.run_held = held_because(run.context)
        for name in (run.context.get(KNOWLEDGE_FAILED_KEY) or []) if run is not None else []:
            context.risk_flags.append(
                RiskFlag(
                    severity="warning",
                    category="knowledge",
                    message=f"The knowledge source {name} has never synced: its last sync failed. "
                    "Agents find nothing from it.",
                    source="knowledge_sync",
                )
            )
        kept = _kept_objective(run)
        spec = _spec(session, task)
        context.goal = kept.get("objective") or task.title
        context.requirements = _requirements(kept, task, spec)
        if not any(row["section"] in _SUBSTANCE for row in context.requirements):
            context.details_missing = (
                "This task has no description, no acceptance criteria and no spec: "
                "all SCF knows of the work is its title."
            )
        if spec is not None and (
            unowned := criteria_without_task(
                session, task, [c.id for c in spec.acceptance_criteria]
            )
        ):
            context.risk_flags.append(
                RiskFlag(
                    severity="warning",
                    category="spec",
                    message=f"No task of {spec.id} carries {', '.join(unowned)}: "
                    "no run will prove it.",
                    source="spec_criteria",
                )
            )
        # The facts behind a spec take up to five seconds, which no other request waits for.
        await run_in_threadpool(self._add, context, session, run, dict(_criteria(kept, task, spec)))
        return context

    def _add(
        self,
        context: ApprovalContext,
        session: Session,
        run: WorkflowRun | None,
        criteria: dict[str, str],
    ) -> None:
        """What this gate shows beyond the work itself."""

    def available_actions(self, request: ApprovalRequest) -> list[ApprovalAction]:
        return default_actions(request.gate_type)


class SpecGateProvider(_RunGateProvider):
    gate_type: ClassVar[GateType] = GateType.SPEC

    def _add(
        self,
        context: ApprovalContext,
        session: Session,
        run: WorkflowRun | None,
        criteria: dict[str, str],
    ) -> None:
        """That no plan gate follows, whether the verifier doubted the held-out scenarios this
        gate names, and the world-model facts the spec rests on, which the person's
        decision names (#775)."""
        task = session.get(Task, run.task_id) if run is not None else None
        if (
            context.gate_payload.get(NO_PLAN_KEY)
            and run is not None
            and task is not None
            and (reason := no_plan_reason(task, run)) is not None
        ):
            row = _row(
                "What approving starts",
                f"There is no separate plan to approve. {reason} Approving this spec starts "
                "the build.",
            )
            context.requirements = [row, *context.requirements]
        named = {s["id"] for s in context.gate_payload.get("held_out_scenarios") or []}
        steps = (run.context.get(HELD_OUT_DRAFTING_KEY) or {}) if run is not None else {}
        for step in steps.values():
            unsure = step.get("unsure")
            if not unsure or not named & set(step["scenario_ids"]):
                continue
            confidence = unsure.get("confidence")
            stated = "" if confidence is None else f" (confidence {confidence})"
            context.risk_flags.append(
                RiskFlag(
                    severity="warning",
                    category="held-out scenarios",
                    message=f"The verifier was unsure of the scenarios it drafted{stated}: "
                    "read each one closely.",
                    source="held_out_drafting",
                )
            )
        spec_id = spec_of_run(session, run.workspace_id, run.id) if run is not None else None
        if run is None or spec_id is None:
            return
        facts = facts_to_show(session, workspace_id=run.workspace_id, spec_id=spec_id)
        if facts is None:
            context.risk_flags.append(
                RiskFlag(
                    category="knowledge",
                    message="The facts behind this spec could not be looked up.",
                    source="world_model",
                )
            )
            return
        context.knowledge_refs = [
            {"fact_id": str(fact.id), "title": fact.text, "path": fact.source} for fact in facts
        ]


class PlanGateProvider(_RunGateProvider):
    gate_type: ClassVar[GateType] = GateType.PLAN

    def _add(
        self,
        context: ApprovalContext,
        session: Session,
        run: WorkflowRun | None,
        criteria: dict[str, str],
    ) -> None:
        """The plan the gate's request names, and no other: that is what is approved."""
        plan = (run.context.get(PLAN_KEY) or {}) if run is not None else {}
        named = (context.gate_payload.get("plan") or {}).get("sha256")
        if not named or plan.get("sha256") != named:
            why = (
                "The run's plan is not the one this gate opened with."
                if named
                else f"No plan was written for this run. {plan.get('missing', '')}".rstrip()
            )
            context.details_missing = f"{why} Below is what was asked for, not how it will be done."
            return
        rows = [_row("Plan", _step(step), step["key"]) for step in plan["steps"]]
        rows += [
            _row("Design decisions", f"{d['title']} ({d['status']}): {d['decision']}", d["id"])
            for d in plan["decisions"]
        ] or [_row("Design decisions", "The spec records none: the agent chooses how to build it.")]
        source = f"{plan['spec']}, version {plan['spec_version']}"
        rows.append(_row("Worked out from the spec", source, f"sha256 {named[:12]}"))
        context.requirements = rows + context.requirements


def _step(step: dict[str, Any]) -> str:
    notes = ["this run" if step["this_run"] else "another task"]
    if step["after"]:
        notes.append("after " + ", ".join(step["after"]))
    if step["criteria"]:
        notes.append("proven by " + ", ".join(step["criteria"]))
    return f"{step['text']} ({'; '.join(notes)})"


class PrGateProvider(_RunGateProvider):
    gate_type: ClassVar[GateType] = GateType.PR

    def _add(
        self,
        context: ApprovalContext,
        session: Session,
        run: WorkflowRun | None,
        criteria: dict[str, str],
    ) -> None:
        context.diff = _change(session, run) if run is not None else None
        if run is None or context.diff is None:
            context.details_missing = "SCF kept no change for this gate: there is none to review."
            return
        attempts = run.context.get(CHECKS_KEY) or []
        if attempts:
            number = max(a.get("attempt", 0) for a in attempts)
            last = [a for a in attempts if a.get("attempt", 0) == number]  # one per repository
            context.verification = {
                (f"{a['repository']}: " if a.get("repository") else "") + c["id"]: {
                    "status": c.get("outcome"),
                    "passed": bool(c.get("passed")),
                }
                for a in last
                for c in a.get("checks") or []
            }
            context.traceability = [
                {
                    "requirement": criteria.get(str(c.get("id")), str(c.get("id"))),
                    "ref": str(c.get("id")),
                    **_proof(str(c.get("verdict"))),
                }
                for a in last
                for c in a.get(CRITERIA_KEY) or []
            ]
        risk = session.scalars(
            select(RiskClassification)
            .where(
                RiskClassification.workspace_id == run.workspace_id,
                RiskClassification.workflow_run_id == run.id,
            )
            .order_by(RiskClassification.created_at.desc())
            .limit(1)
        ).first()
        if risk is not None and risk.final_class in (RiskClass.HIGH, RiskClass.CRITICAL):
            context.risk_flags.append(
                RiskFlag(
                    severity="critical" if risk.final_class == RiskClass.CRITICAL else "warning",
                    category="risk class",
                    message=f"SCF classed this change {risk.final_class.value} risk.",
                    source="risk_rules",
                )
            )


def _proof(verdict: str) -> dict[str, Any]:
    """A criterion's proof as the review reads it; a person's own check is neither yet."""
    return (
        {"status": verdict} if verdict == "waiting_for_person" else {"covered": verdict == "proven"}
    )


def _change(session: Session, run: WorkflowRun) -> dict[str, Any] | None:
    """The files the run's latest builder changed, and the pull request that holds them."""
    builder = session.scalars(
        select(AgentRun)
        .where(
            AgentRun.workflow_run_id == run.id,
            AgentRun.workspace_id == run.workspace_id,
            AgentRun.role.notin_(_NOT_BUILDERS),
        )
        .order_by(AgentRun.created_at.desc())
        .limit(1)
    ).first()
    sets = ((builder.output or {}).get("repo_change_sets") or []) if builder is not None else []
    pull = run.context.get(PULL_REQUEST_KEY)
    pulls = run.context.get(PULL_REQUESTS_KEY) or ([pull] if pull else [])
    if not sets and not pulls:
        return None
    files = [path for change in sets for path in change.get("changed_files") or []]
    diff: dict[str, Any] = {
        "files": [{"path": path} for path in files],
        "files_changed": len(files),
        "additions": sum((c.get("diff_stat") or {}).get("insertions", 0) for c in sets),
        "deletions": sum((c.get("diff_stat") or {}).get("deletions", 0) for c in sets),
    }
    if pulls:
        diff["summary"] = "\n".join(
            f"Pull request #{p.get('number')}: {p.get('url')}" for p in pulls
        )
    return diff
