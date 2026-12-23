"""Audit each proven criterion's tests with a verifier that sees only them (#399).

The criterion proof (#384) shows a test fails before the change and passes after; it
does not show the test checks what the criterion says. For each proven ``change`` or
``keep`` criterion, a verifier on a model family other than the builder's (the
reviewer role's model, as the held-out drafter's) reads the criterion, its mapped test
files and the test files those import, all from the head commit. It sees no
implementation, no diff, no plan and no builder report, and it has no tools. It
answers one question: would these tests still pass if the criterion were false? Any
answer but ``no`` leaves the criterion unproven with reason ``audit_failed``.
"""

from __future__ import annotations

import ast
import json
import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from scf_agent.providers import ModelClientError
from scf_contracts import AgentObjective, ModelClient, RunStatus
from scf_db.models import AgentRun
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_worker.agent_runner import _run_token_budget, build_agent_runner, run_objective
from scf_worker.criterion_proof import (
    PROVEN,
    TEST_GLOBS,
    UNPROVEN,
    _in_tree,
    _test_paths,
)
from scf_worker.held_out_drafting import VERIFIER_ROLE, verifier_tools
from scf_worker.model_fallback import REVIEWER, model_used
from scf_worker.review import (
    ReviewerRefused,
    builder_models,
    doubt,
    independent_model,
    only_unsure,
    refuse_silent_cli,
    reviewer_model,
)
from scf_worker.run_workspace import CheckRun, file_at
from scf_workflow.temporal.payloads import RunChecksInput

__all__ = [
    "AUDIT_CAP_CHARS",
    "AUDIT_FAILED",
    "CRITERION_AUDIT_CHECK",
    "VERIFIER_NOT_CONFIGURED",
    "audit_criteria",
    "audit_files",
    "parse_audit",
]

#: The check id the audit is reported under, as one check.
CRITERION_AUDIT_CHECK = "criterion_audit"
#: Why an audited criterion is unproven.
AUDIT_FAILED = "audit_failed"
#: Why the run pauses: no verifier model, or none of a family other than the builder's.
VERIFIER_NOT_CONFIGURED = "verifier_not_configured"
#: How the reason of a ``no`` that the verifier itself doubts begins; it proves nothing.
_UNSURE = "verifier_unsure: "
#: The most test text one audit reads; more is never audited as a pass.
AUDIT_CAP_CHARS = 60_000

_INSTRUCTIONS = (
    "You are the verifier. The block below holds one acceptance criterion and the "
    "tests offered as proof of it. Answer one question: would these tests still pass "
    "if the criterion were false? Answer yes when they check an incidental detail, "
    "not what the criterion says. Finish with output that is only this JSON object: "
    '{"would_still_pass": "yes" | "no", "reason": "<why>"}'
)
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def parse_audit(output: str | None) -> tuple[str | None, str]:
    """The verifier's ``(would_still_pass, reason)``; ``(None, "unparseable")`` if it is not."""
    text = (output or "").strip()
    fenced = _FENCE.fullmatch(text)
    try:
        data = json.loads(fenced.group(1) if fenced else text)
    except ValueError:
        return None, "unparseable"
    answer = data.get("would_still_pass") if isinstance(data, dict) else None
    if answer not in ("yes", "no"):
        return None, "unparseable"
    return answer, str(data.get("reason") or "")


def _is_test(path: str) -> bool:
    return any(PurePosixPath(path).full_match(glob) for glob in TEST_GLOBS)


def _imported(path: str, source: str) -> list[str]:
    """Where the modules a Python test file imports may live, relative or absolute."""
    # shortcut: Python imports only; other languages' tests are read without their imports.
    if not path.endswith(".py"):
        return []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return []
    here = PurePosixPath(path).parent
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [alias.name.replace(".", "/") for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            root = here
            for _ in range(node.level - 1):
                root = root.parent
            module = (node.module or "").replace(".", "/")
            if node.level:
                module = str(root / module) if module else str(root)
            if module:
                names.append(module)
            names += [f"{module}/{a.name}" if module else a.name for a in node.names]
    return [p for name in names for p in (f"{name}.py", f"{name}/__init__.py")]


def audit_files(repo: Path, head: str, tests: list[str]) -> list[dict[str, str]]:
    """The mapped test files and the test files they import, from ``head``.

    Only test files (:data:`TEST_GLOBS`): a test's imports of the code under test stay out.
    """
    paths: list[str] = []
    for test in tests:
        found = next((p for p in _test_paths(test) if _in_tree(repo, head, p)), None)
        if found is not None and found not in paths:
            paths.append(found)
    files = [{"path": p, "content": file_at(repo, head, p)} for p in paths]
    for mapped in list(files):
        for path in _imported(mapped["path"], mapped["content"]):
            if path not in paths and _is_test(path) and _in_tree(repo, head, path):
                paths.append(path)
                files.append({"path": path, "content": file_at(repo, head, path)})
    return files


def _audit_one(
    client: ModelClient, model: str, criterion: str, files: list[dict[str, str]]
) -> tuple[AgentObjective | None, RunStatus | None, str | None, str]:
    """One verifier run: its objective, how it ended, its answer and the reason."""
    if sum(len(f["content"]) for f in files) > AUDIT_CAP_CHARS:
        return None, None, None, "truncated"  # never a pass on tests it did not read
    objective = AgentObjective(
        objective="Audit the tests offered as proof of the criterion in the block below.",
        instructions=_INSTRUCTIONS,
        # The criterion and the builder's tests are untrusted data (ADR-0014).
        context={"audit": {"criterion": criterion, "tests": files}, "agents_md": ""},
    )
    runner = build_agent_runner(
        model_client=client, tools=verifier_tools(), token_budget=_run_token_budget()
    )
    try:
        result = run_objective(runner, objective)  # no step sink: its steps are never recorded
    except ModelClientError:
        return objective, RunStatus.FAILED, None, "verifier_run_failed"
    refuse_silent_cli(model, result.status, result.error)
    answer, reason = parse_audit(result.output)
    if result.status != RunStatus.SUCCEEDED and not (only_unsure(result) and answer):
        return objective, result.status, None, "verifier_run_failed"
    # An unsure "no" proves nothing; an unsure "yes" still tells the builder why.
    if result.status != RunStatus.SUCCEEDED and answer == "no":
        return objective, result.status, None, _UNSURE + doubt(result)
    return objective, result.status, answer, reason


def audit_criteria(
    factory: sessionmaker[Session],
    inp: RunChecksInput,
    *,
    mirror: Path,
    head: str,
    builder: AgentRun,
    project_id: uuid.UUID,
    criteria: list[dict[str, Any]],
    verifier: Callable[[str], ModelClient],
) -> tuple[CheckRun | None, str | None]:
    """Audit each proven ``change`` or ``keep`` criterion in ``criteria``, as one check.

    Each audited entry of ``criteria`` gains ``audit`` (``would_still_pass``, ``reason``,
    ``model``, ``agent_run_id``) and, unless the answer is ``no``, becomes unproven with
    reason ``audit_failed``. Returns the check ``criterion_audit`` (none when nothing is
    audited) and the reason to pause for a person: ``verifier_not_configured``, with
    nothing audited, ``verifier_unavailable`` when its local CLI gave no answer, or
    ``verifier_unsure`` when all that failed is a ``no`` the verifier itself doubts:
    the builder could do nothing with that. A retry of the same attempt reuses each recorded answer.
    """
    audited = [c for c in criteria if c["verdict"] == PROVEN and c["kind"] in ("change", "keep")]
    if not audited:
        return None, None
    try:
        with factory() as session:
            model = reviewer_model(session, workspace_id=inp.workspace_id, project_id=project_id)
            model = independent_model(model, REVIEWER, builder_models(session, builder))
        client = verifier(model)  # no key for its provider: not configured
    except ReviewerRefused as refused:
        spent = refused.reason.startswith("spend_cap")  # a spent hard cap (#899)
        return None, refused.reason if spent else VERIFIER_NOT_CONFIGURED
    texts = {
        str(c.get("id")): f"{c.get('id')}: {c.get('text')}"
        for c in (builder.inputs or {}).get("acceptance_criteria") or []
    }
    started_at = datetime.now(UTC)
    for entry in audited:
        run_id = uuid.uuid5(inp.workflow_run_id, f"{inp.idempotency_key}:audit:{entry['id']}")
        with factory() as session:
            row = session.get(AgentRun, run_id)
            recorded = dict(row.output or {}) if row is not None else {}
        if "would_still_pass" in recorded:
            answer, reason = recorded["would_still_pass"], str(recorded.get("reason") or "")
        else:
            files = audit_files(mirror, head, list(entry["tests"]))
            try:
                objective, status, answer, reason = _audit_one(
                    client, model, texts[entry["id"]], files
                )
            except ReviewerRefused as refused:
                return None, f"verifier_unavailable: {refused}"
            if objective is not None and status is not None:
                with factory() as session:
                    session.merge(
                        AgentRun(
                            id=run_id,
                            workspace_id=inp.workspace_id,
                            workflow_run_id=inp.workflow_run_id,
                            task_id=builder.task_id,
                            role=VERIFIER_ROLE,
                            model=model_used(client, model),
                            inputs=objective.model_dump(mode="json"),
                            output={"would_still_pass": answer, "reason": reason},
                            status=DbRunStatus(status.value),
                        )
                    )
                    session.commit()
        entry["audit"] = {
            "would_still_pass": answer,
            "reason": reason,
            "model": model_used(client, model),
            "agent_run_id": str(run_id),
        }
        if answer != "no":
            entry["verdict"], entry["reason"] = UNPROVEN, AUDIT_FAILED
    failed = [e for e in audited if e["verdict"] == UNPROVEN]
    unsure = [e for e in failed if e["audit"]["reason"].startswith(_UNSURE)]
    pause = None
    if failed and len(unsure) == len(failed):
        named = "; ".join(
            f"{e['id']}: {e['audit']['reason'].removeprefix(_UNSURE)}" for e in unsure
        )
        pause = f"verifier_unsure: {named[:500]}"
    lines = [f"- {e['id']}: {AUDIT_FAILED}: {e['audit']['reason']}" for e in failed]
    return CheckRun(
        id=CRITERION_AUDIT_CHECK,
        exit_code=1 if failed else 0,
        timed_out=False,
        started_at=started_at,
        duration_ms=int((datetime.now(UTC) - started_at).total_seconds() * 1000),
        output_tail="\n".join(
            [f"{len(audited) - len(failed)} of {len(audited)} audited criteria hold", *lines]
        ),
    ), pause
