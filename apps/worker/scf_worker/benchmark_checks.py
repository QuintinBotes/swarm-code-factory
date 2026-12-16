"""Run the factory's benchmarks on a schedule and on every configuration change (#627).

Off by default; an admin turns it on per workspace (``PUT /benchmarks/schedule``).
Each hour :func:`check_benchmarks` asks, for every workspace that has it on, whether
a check is due: none has run, the last one could not be measured, the model
configuration, a repository policy or the prompts changed since the last one, or the
interval has passed. A due check is a ``pending`` row (:mod:`scf_db.benchmark_checks`)
run one case per task, so a case gets the agent run's time limit and a worker that
dies loses one case, never the check.

Two suites run, the self-eval gate pattern: forge-factory-bench (the builder solves
each case in the worker; the held-out tests score it in the sandbox) and the free,
model-free ctxbench proxy (retrieval only, left in no table). The first measured
result of a suite freezes its baseline, except ctxbench's, which starts from the
committed ``proxy-baseline.json``. A result more than the margin below the baseline
is ``flagged``: autonomy promotion is held (:func:`scf_db.benchmark_checks.promotion_hold`)
until a person accepts the result as the new baseline.

A check never starts, and stops before its next case, while the workspace has the
schedule off, a hard spend cap is spent or a budget holds automatic starts.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Any, cast

from celery.exceptions import SoftTimeLimitExceeded
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

import scf_eval
from scf_contracts import (
    AgentObjective,
    RunStatus,
    RunStopReason,
    SandboxNetwork,
    SandboxProvider,
    SandboxSession,
    SandboxSpec,
)
from scf_contracts.audit import AuditEvent, AuditSeverity
from scf_contracts.exception_reasons import ExceptionReason
from scf_db.audit.writer import SqlAuditWriter
from scf_db.benchmark_checks import (
    OPEN,
    SCHEDULED,
    BenchmarkSchedule,
    checks,
    schedule,
)
from scf_db.factory_pause import autonomy_stopped
from scf_db.models import AgentRoleConfig, AoWorkspaceSettings, RepositoryConnection, Workspace
from scf_db.models.benchmark import BenchmarkSubmission, BenchmarkSuite, SelfEvalBaseline
from scf_db.paging import raise_page
from scf_db.session import create_session_factory
from scf_eval.benchmark.manifest import compute_content_hash, load_manifest
from scf_eval.benchmark.swe_case import parse_swe_case_fields
from scf_eval.golden import GoldenCase
from scf_eval.sweval import (
    BenchCaseResult,
    CaseOutcome,
    FnSolver,
    SelfEvalScorecard,
    reference_solver,
    run_case,
)
from scf_eval.sweval.runner import _apply_patch
from scf_worker.celery_app import RELIABILITY, celery_app
from scf_worker.reliability import ScfTask

logger = logging.getLogger(__name__)

CHECK_TASK = "scf.benchmark.check"
CASE_TASK = "scf.benchmark.case"

FACTORY_BENCH = "forge-factory-bench"
CTXBENCH = "ctxbench-scf"
_EVAL_ROOT = Path(scf_eval.__file__ or "").parent
SUITE_DIRS = {
    FACTORY_BENCH: _EVAL_ROOT / "benchmarks" / FACTORY_BENCH / "1.0.0",
    CTXBENCH: _EVAL_ROOT / "benchmarks" / CTXBENCH / "1.0.0",
}
#: The proxy's questions name their repository; the committed corpus is invented.
CTXBENCH_SUBJECT = "scf-example/ctxbench"

#: No new check within this long of the last one, whatever changed: each costs money.
MIN_GAP = timedelta(hours=6)
#: A check that could not be measured is tried again after this long, or on a change.
RETRY_AFTER = timedelta(days=1)
#: An open check with no progress for this long is given up (its worker died).
STALE_AFTER = timedelta(hours=3)

Factory = sessionmaker[Session]


class BenchmarkUnmeasurable(RuntimeError):
    """The check cannot be measured here; it stops and spends nothing more."""


def _aware(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _digest(value: Any) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, default=str)
    data = raw if isinstance(raw, bytes) else raw.encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


# --------------------------------------------------------------------------- #
# When a check may start                                                       #
# --------------------------------------------------------------------------- #


def start_refusal(factory: Factory, workspace_id: uuid.UUID) -> str | None:
    """Why no benchmark may spend in this workspace now, or ``None``."""
    from scf_api.services.observability_analytics_service import build_analytics_service

    with factory() as session:
        if not schedule(session, workspace_id).enabled:
            return "benchmarks_off: the workspace has scheduled benchmarks off"
        if autonomy_stopped(session, workspace_id):
            return "factory_paused: the factory is paused or stopped for this workspace"
    caps = build_analytics_service(factory)
    refusal = caps.hard_cap_refusal(workspace_id=workspace_id, project_id=None)
    if refusal is not None:
        return refusal.reason
    hold = caps.automatic_start_hold(workspace_id=workspace_id)
    return hold.reason if hold is not None else None


@lru_cache(maxsize=1)
def prompts_digest() -> str:
    """A digest of the code that writes the prompts: the agent runtime, and every module
    of the worker, coordinator, API and world model that holds a system prompt."""
    marker = b'"You' + b" are "
    digest = hashlib.sha256()
    for package in ("scf_agent", "scf_worker", "scf_coordinator", "scf_api", "scf_world"):
        spec = importlib.util.find_spec(package)
        if spec is None or spec.origin is None:
            continue
        root = Path(spec.origin).parent
        for path in sorted(root.rglob("*.py")):
            text = path.read_bytes()
            if package == "scf_agent" or marker in text:
                digest.update(f"{package}/{path.relative_to(root)}\0".encode() + text + b"\0")
    return "sha256:" + digest.hexdigest()


def _policy_digests(
    factory: Factory, workspace_id: uuid.UUID, previous: Mapping[str, str]
) -> dict[str, str]:
    """Per connected repository, a digest of the policy its runs read; the last one
    recorded when the repository cannot be read now."""
    from scf_worker.dispatch import run_mirror
    from scf_worker.review_rules import _policy_bytes

    with factory() as session:
        repos = session.execute(
            select(
                RepositoryConnection.id,
                RepositoryConnection.name,
                RepositoryConnection.default_branch,
            ).where(
                RepositoryConnection.workspace_id == workspace_id,
                RepositoryConnection.is_active.is_(True),
            )
        ).all()
    digests: dict[str, str] = {}
    for repo_id, name, branch in repos:
        try:
            raw = _policy_bytes(run_mirror(workspace_id, name, uuid.uuid4()), branch)
            digests[str(repo_id)] = _digest(raw or b"")
        except Exception:  # unreachable now: no fact about its policy
            logger.warning("benchmarks: could not read the policy of %s", name, exc_info=True)
            if str(repo_id) in previous:
                digests[str(repo_id)] = previous[str(repo_id)]
    return digests


def configuration(
    factory: Factory, workspace_id: uuid.UUID, previous: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """What a check runs under: model ids, policy digest and prompts digest."""
    from scf_agent.providers.config import ModelClientConfig

    model = ModelClientConfig.from_env()
    with factory() as session:
        roles = session.scalars(
            select(AgentRoleConfig).where(AgentRoleConfig.workspace_id == workspace_id)
        ).all()
        ao = session.scalars(
            select(AoWorkspaceSettings).where(AoWorkspaceSettings.workspace_id == workspace_id)
        ).one_or_none()
        role_models = {
            f"{r.role.value}{'@' + str(r.project_id) if r.project_id else ''}": (
                f"{r.model_or_tier}/{r.effort.value}"
            )
            for r in roles
        }
        tiers = ao.tier_model_overrides if ao is not None else {}
    models = {
        # The id each commit's Assisted-by names; a local CLI's own model when it pins one.
        "builder": (model.cli_model or model.model) if model is not None else None,
        "provider": model.provider.value if model is not None else None,
        "effort": model.effort if model is not None else None,
        "roles": role_models,
        "tiers": tiers,
    }
    policies = _policy_digests(factory, workspace_id, (previous or {}).get("policies") or {})
    return {
        "models": models,
        # repr hides the key and the bridge token.
        "models_digest": _digest([repr(model), models]),
        "policies": policies,
        "policy_digest": _digest(policies),
        "prompts_digest": prompts_digest(),
    }


def changed(previous: Mapping[str, Any], now: Mapping[str, Any]) -> list[str]:
    """Which of model configuration, policy and prompts differ between two checks."""
    parts = []
    if previous.get("models_digest") != now["models_digest"]:
        parts.append("models")
    old, new = previous.get("policies") or {}, now["policies"]
    # A repository connected or removed changes no policy a run reads.
    if any(old[repo] != new[repo] for repo in old.keys() & new.keys()):
        parts.append("policy")
    if previous.get("prompts_digest") != now["prompts_digest"]:
        parts.append("prompts")
    return parts


def _busy(newest: BenchmarkSubmission | None, now: datetime) -> bool:
    return newest is not None and (
        newest.status in OPEN or now - _aware(newest.submitted_at) < MIN_GAP
    )


def due(
    newest: BenchmarkSubmission | None,
    config: Mapping[str, Any],
    every: BenchmarkSchedule,
    now: datetime,
) -> str | None:
    """Why a suite's next check is due, or ``None`` when it is not."""
    if newest is None:
        return "first"
    if _busy(newest, now):
        return None
    if changed(newest.config or {}, config):
        return "config_change"
    age = now - _aware(newest.submitted_at)
    if newest.status == "rejected":
        return "retry" if age >= RETRY_AFTER else None
    return "schedule" if age >= timedelta(days=every.interval_days) else None


def _newest(session: Session, workspace_id: uuid.UUID) -> dict[str, BenchmarkSubmission]:
    newest: dict[str, BenchmarkSubmission] = {}
    for check, suite in session.execute(checks(workspace_id)).all():
        newest.setdefault(suite.slug, check)
    return newest


def _suite_facts(slug: str) -> tuple[str, str, int, str]:
    """The (version, title, cases, content hash) of a suite as this worker ships it."""
    if slug == CTXBENCH:
        from scf_eval.ctxbench.bank import load_bank

        bank = load_bank(SUITE_DIRS[slug], subject=CTXBENCH_SUBJECT)
        return bank.version, "ctxbench proxy", len(bank.questions), bank.content_hash
    manifest, cases = load_manifest(SUITE_DIRS[slug])
    content_hash = compute_content_hash(cases, manifest.scoring)
    return manifest.version, manifest.title, len(cases), content_hash


def _suite(session: Session, slug: str) -> BenchmarkSuite:
    """The shared suite row, registered (unpublished) on first use."""
    version, title, count, content_hash = _suite_facts(slug)
    suite = session.scalars(
        select(BenchmarkSuite).where(BenchmarkSuite.slug == slug, BenchmarkSuite.version == version)
    ).one_or_none()
    if suite is None:
        suite = BenchmarkSuite(
            slug=slug,
            version=version,
            title=title,
            task_count=count,
            content_hash=content_hash,
            frozen=True,
            published=False,
        )
        session.add(suite)
        session.flush()
    elif suite.content_hash != content_hash:
        raise BenchmarkUnmeasurable(
            f"{slug} {version} on this worker differs from the registered suite"
        )
    return suite


def _sweep_stale(factory: Factory, workspace_id: uuid.UUID, now: datetime) -> None:
    with factory() as session:
        for check, _suite_row in session.execute(
            checks(workspace_id).where(BenchmarkSubmission.status.in_(OPEN))
        ).all():
            if now - _aware(check.updated_at) >= STALE_AFTER:
                _reject(check, "no progress for 3 hours: its worker stopped")
        session.commit()


def start_due(
    factory: Factory, workspace_id: uuid.UUID, *, now: datetime | None = None
) -> list[uuid.UUID]:
    """Queue every check now due in the workspace; return their ids."""
    now = now or datetime.now(UTC)
    _sweep_stale(factory, workspace_id, now)
    with factory() as session:
        every = schedule(session, workspace_id)
        newest = _newest(session, workspace_id)
        previous = max(newest.values(), key=lambda c: _aware(c.submitted_at), default=None)
        previous_config = dict(previous.config or {}) if previous is not None else {}
    if not every.enabled or all(_busy(newest.get(slug), now) for slug in SUITE_DIRS):
        return []
    refusal = start_refusal(factory, workspace_id)
    if refusal is not None:
        logger.info("benchmarks: no check in workspace %s: %s", workspace_id, refusal)
        return []
    config = configuration(factory, workspace_id, previous_config)
    started: list[uuid.UUID] = []
    with factory() as session:
        # One tick at a time per workspace decides, so a check is never queued twice.
        session.execute(
            select(Workspace.id).where(Workspace.id == workspace_id).with_for_update(key_share=True)
        )
        newest = _newest(session, workspace_id)
        for slug in SUITE_DIRS:
            if slug == FACTORY_BENCH and not config["models"]["builder"]:
                continue  # no model: nothing to measure (canned output is no result)
            last = newest.get(slug)
            reason = due(last, config, every, now)
            if reason is None:
                continue
            suite = _suite(session, slug)
            check = BenchmarkSubmission(
                benchmark_suite_id=suite.id,
                suite_content_hash=suite.content_hash,
                workspace_id=workspace_id,
                submitter_name="SCF",
                model_label=str(config["models"]["builder"] or "none")[:255],
                agent_mode=SCHEDULED,
                config={
                    **config,
                    "trigger": reason,
                    "changed": changed(last.config or {}, config) if last is not None else [],
                },
                scores={"cases": []},
                status="pending",
                visibility="private",
                submitted_at=now,
            )
            session.add(check)
            session.flush()
            started.append(check.id)
        session.commit()
    return started


@celery_app.task(name=CHECK_TASK, base=ScfTask)
def check_benchmarks() -> dict[str, int]:
    """Beat (hourly): queue the checks now due in every workspace that has them on."""
    factory = create_session_factory()
    with factory() as session:
        workspaces = session.execute(select(Workspace.id, Workspace.settings)).all()
    started = 0
    for workspace_id, settings in workspaces:
        if not (settings or {}).get("benchmarks"):
            continue
        try:
            ids = start_due(factory, workspace_id)
        except Exception:  # one workspace's failure never stops the others
            logger.exception("benchmarks: could not start checks in %s", workspace_id)
            continue
        for check_id in ids:
            run_benchmark_case.delay(str(check_id), 0)
        started += len(ids)
    return {"started": started}


# --------------------------------------------------------------------------- #
# Running a check                                                              #
# --------------------------------------------------------------------------- #


def _reject(check: BenchmarkSubmission, reason: str) -> None:
    check.status = "rejected"
    check.config = {**(check.config or {}), "reason": reason[:500]}


class _ScoringSandbox:
    """Scores in the sandbox the workspace's runs get, with no network."""

    def __init__(self, workspace_id: uuid.UUID) -> None:
        self._workspace_id = workspace_id

    async def preflight(self) -> None:
        return None

    async def create(self, spec: SandboxSpec) -> SandboxSession:
        from scf_worker.run_workspace import resolve_sandbox

        real, provider = resolve_sandbox(
            Path(spec.host_worktree_path),
            None,
            run_id=spec.agent_run_id,
            workspace_id=self._workspace_id,
            network=SandboxNetwork.NONE,
        )
        real = real.model_copy(update={"exec_timeout_seconds": spec.exec_timeout_seconds})
        await provider.preflight()
        return await provider.create(real)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(  # nosec B603 B607  # fixed argv, no shell
        ["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
        check=True,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=60,
    ).stdout


def solve(
    factory: Factory, workspace_id: uuid.UUID, case: GoldenCase
) -> tuple[dict[str, str] | None, float | None, str | None]:
    """The builder's change for one case: (files written, cost, why it has none).

    The builder sees the issue and the repository, never the held-out tests. A run
    that did not succeed has no change; a provider failure or a spent cap raises, so
    the check stops spending.
    """
    from scf_api.services.observability_analytics_service import build_analytics_service
    from scf_worker.agent_runner import PreparedRun, execute_run, spend_cap_guard
    from scf_worker.observability import process_usage_meter
    from scf_worker.observability.cost import RunCostScope

    repo_files = {f.path: f.content for f in parse_swe_case_fields(case).repo}
    with tempfile.TemporaryDirectory(prefix="scf-bench-repo-") as tmp:
        repo = Path(tmp)
        _apply_patch(repo, repo_files)
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=SCF", "-c", "user.email=scf@localhost", "commit", "-qm", "case")
        objective = AgentObjective(objective=case.query, context={"repo_path": str(repo)})
        run = PreparedRun(objective, uuid.uuid4(), workspace_id, persisted_row=False, events=None)
        cap = spend_cap_guard(
            build_analytics_service(factory), workspace_id=workspace_id, project_id=None
        )
        try:
            result = execute_run(
                run,
                persist_recording=False,
                spend_cap=cap,
                # No agent_run row: the ledger keys the spend to the workspace alone.
                cost_scope=RunCostScope(process_usage_meter(), workspace_id, agent_run_id=None),
            )
        except SoftTimeLimitExceeded:
            return None, None, "the run reached its time limit"
        cost = (result.artifacts.get("model_usage") or {}).get("cost_usd")
        spent = cap()
        if spent is not None or result.stop_reason is RunStopReason.PROVIDER_FAILURE:
            raise BenchmarkUnmeasurable(spent or result.error or "the model provider failed")
        if result.status is not RunStatus.SUCCEEDED:
            stop = result.stop_reason.value if result.stop_reason else "none"
            return None, cost, f"the run ended {result.status.value} ({stop})"
        branch = str(result.artifacts["branch"])
        # shortcut: deletions are dropped (a solver writes files); add them when a case needs one.
        names = _git(repo, "diff", "--name-only", "--diff-filter=AM", "-z", f"main...{branch}")
        files = {n: _git(repo, "show", f"{branch}:{n}") for n in names.split("\0") if n}
        return files, cost, None


def _measure_factory_bench(
    factory: Factory, workspace_id: uuid.UUID, index: int
) -> tuple[list[dict[str, Any]], int]:
    from scf_agent.sandbox.settings import SandboxSettings

    suite_dir = SUITE_DIRS[FACTORY_BENCH]
    _manifest, cases = load_manifest(suite_dir)
    case = cases[index]
    sandbox = cast(SandboxProvider, _ScoringSandbox(workspace_id))
    # Under the worktree root, which a container sandbox mounts its checkout from.
    root = SandboxSettings.from_env().worktree_root or None
    with tempfile.TemporaryDirectory(
        prefix="scf-bench-", dir=root, ignore_cleanup_errors=True
    ) as holder:
        if index == 0:  # before any model call: can this worker's sandbox score the suite?
            known = asyncio.run(
                run_case(case, reference_solver(suite_dir), sandbox, root=Path(holder))
            )
            if known.outcome != CaseOutcome.RESOLVED:
                raise BenchmarkUnmeasurable(
                    f"the sandbox cannot score the suite: the known-good change of {case.id} "
                    f"was {known.outcome.value}: {(known.reason or '')[:300]}"
                )
        files, cost, why = solve(factory, workspace_id, case)
        if files is None:
            result = BenchCaseResult(case_id=case.id, outcome=CaseOutcome.NOT_RESOLVED, reason=why)
        else:
            solver = FnSolver(name="scf-worker", fn=lambda _case: files)
            result = asyncio.run(run_case(case, solver, sandbox, root=Path(holder)))
    result = result.model_copy(
        update={"cost_usd": cost, "reason": (result.reason or "")[:300] or None}
    )
    return [result.model_dump(mode="json")], len(cases)


def _measure_ctxbench(factory: Factory) -> tuple[list[dict[str, Any]], int]:
    """The ctxbench proxy over the committed corpus, in a transaction rolled back after."""
    from scf_api.cli_ctxbench import assemble, ingest
    from scf_eval.ctxbench.bank import load_bank
    from scf_eval.ctxbench.proxy import run_proxy

    bank = load_bank(SUITE_DIRS[CTXBENCH], subject=CTXBENCH_SUBJECT)
    with factory.kw["bind"].connect() as conn:
        outer = conn.begin()
        try:
            sessions = sessionmaker(
                bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
            )
            workspace_id, problems = ingest(
                sessions, SUITE_DIRS[CTXBENCH], bank, subject=CTXBENCH_SUBJECT, embedder=None
            )
            if problems:
                raise BenchmarkUnmeasurable("; ".join(problems)[:300])
            hits = run_proxy(bank, assemble(sessions, workspace_id)).hits
        finally:
            outer.rollback()
    cases = [
        {
            "case_id": qid,
            "outcome": (CaseOutcome.RESOLVED if hit else CaseOutcome.NOT_RESOLVED).value,
        }
        for qid, hit in hits.items()
        if hit is not None  # an unanswerable question has no evidence to find
    ]
    return cases, len(cases)


def _frozen_rate(slug: str) -> float | None:
    """A suite's committed baseline, where it ships one."""
    if slug != CTXBENCH:
        return None
    raw = json.loads((SUITE_DIRS[CTXBENCH] / "proxy-baseline.json").read_text(encoding="utf-8"))
    return float(raw["recall"])


def finish(session: Session, check: BenchmarkSubmission, suite: BenchmarkSuite) -> None:
    """Score a check whose every case ran against the suite's frozen baseline."""
    cases = check.scores["cases"]
    resolved = sum(c["outcome"] == CaseOutcome.RESOLVED for c in cases)
    rate = resolved / len(cases) if cases else 0.0
    margin = schedule(session, cast(uuid.UUID, check.workspace_id)).margin
    baseline = session.scalars(
        select(SelfEvalBaseline).where(
            SelfEvalBaseline.workspace_id == check.workspace_id,
            SelfEvalBaseline.benchmark_suite_id == suite.id,
        )
    ).one_or_none()
    if baseline is None:  # the first measured result freezes the baseline
        frozen = _frozen_rate(suite.slug)
        baseline_rate = rate if frozen is None else frozen
        baseline = SelfEvalBaseline(
            workspace_id=check.workspace_id,
            benchmark_suite_id=suite.id,
            baseline_rate=baseline_rate,
            resolved=round(baseline_rate * len(cases)),
            total=len(cases),
            config={k: check.config.get(k) for k in ("models", "policy_digest", "prompts_digest")},
        )
        session.add(baseline)
    card = SelfEvalScorecard(total=len(cases), resolved=resolved, resolution_rate=rate)
    regressed = not card.meets(baseline.baseline_rate, margin=margin)
    check.composite_score = rate
    check.status = "flagged" if regressed else "scored"
    check.config = {**check.config, "baseline_rate": baseline.baseline_rate, "margin": margin}
    if regressed:
        raise_page(
            session,
            cast(uuid.UUID, check.workspace_id),
            ExceptionReason.BENCHMARK_REGRESSION,
            key=f"benchmark:{check.id}",
            link="/inbox",
        )
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=cast(uuid.UUID, check.workspace_id),
                action="benchmark.regression",
                actor_type="system",
                target_type="benchmark_submission",
                target_id=check.id,
                severity=AuditSeverity.CRITICAL.value,
                reason=f"{suite.slug} resolved {rate:.0%}, baseline {baseline.baseline_rate:.0%}",
                details={
                    "suite": f"{suite.slug}@{suite.version}",
                    "rate": rate,
                    "baseline_rate": baseline.baseline_rate,
                    "margin": margin,
                    "models": check.config.get("models"),
                    "policy_digest": check.config.get("policy_digest"),
                    "prompts_digest": check.config.get("prompts_digest"),
                    "changed": check.config.get("changed"),
                },
            )
        )


Measure = Callable[[Factory, uuid.UUID, str, int], tuple[list[dict[str, Any]], int]]


def measure(
    factory: Factory, workspace_id: uuid.UUID, slug: str, index: int
) -> tuple[list[dict[str, Any]], int]:
    """The results of case ``index`` of the suite (ctxbench: all of them) and its case count."""
    if slug == CTXBENCH:
        return _measure_ctxbench(factory)
    return _measure_factory_bench(factory, workspace_id, index)


def _locked(
    session: Session, check_id: uuid.UUID
) -> tuple[BenchmarkSubmission, BenchmarkSuite] | None:
    check = session.get(BenchmarkSubmission, check_id, with_for_update=True)
    if check is None or check.agent_mode != SCHEDULED:
        return None
    suite = session.get(BenchmarkSuite, check.benchmark_suite_id)
    assert suite is not None  # FK
    return check, suite


def run_step(
    factory: Factory, check_id: uuid.UUID, index: int, *, measure: Measure = measure
) -> int | None:
    """Run case ``index`` of a check; return the next case's index, or ``None`` when done."""
    with factory() as session:
        found = _locked(session, check_id)
        if found is None:
            return None
        check, suite = found
        if check.status not in OPEN or len(check.scores["cases"]) != index:
            return None  # a duplicate delivery, or a check already ended
        workspace_id = cast(uuid.UUID, check.workspace_id)
        refusal = None
        if check.scores.get("started") == index:
            refusal = f"the worker stopped during case {index}; not run twice"
        refusal = refusal or start_refusal(factory, workspace_id)
        if refusal is not None:
            _reject(check, refusal)
            session.commit()
            return None
        check.scores = {**check.scores, "started": index}
        check.status = "scoring"
        session.commit()
    error = None
    try:
        results, total = measure(factory, workspace_id, suite.slug, index)
    except (Exception, SoftTimeLimitExceeded) as exc:  # nothing to score: stop spending
        logger.warning("benchmarks: check %s case %s failed", check_id, index, exc_info=True)
        results, total, error = [], 0, f"{type(exc).__name__}: {exc}"
    with factory() as session:
        found = _locked(session, check_id)
        if found is None:
            return None
        check, suite = found
        if check.status not in OPEN or len(check.scores["cases"]) != index:
            return None
        cases = [*check.scores["cases"], *results]
        check.scores = {**check.scores, "cases": cases}
        broken = next(
            (c for c in results if c["outcome"] == CaseOutcome.INFRASTRUCTURE_ERROR), None
        )
        if error is None and broken is not None:
            error = f"{broken['case_id']} could not be scored: {broken.get('reason') or ''}"
        if error is not None:
            _reject(check, error)
        elif len(cases) >= total:
            finish(session, check, suite)
        session.commit()
        return None if check.status not in OPEN else len(cases)


@celery_app.task(
    name=CASE_TASK,
    base=ScfTask,
    # One case is one agent run, then its scoring.
    soft_time_limit=RELIABILITY.agent_run_soft_time_limit + 120,
    time_limit=RELIABILITY.agent_run_soft_time_limit + 300,
)
def run_benchmark_case(check_id: str, index: int) -> int | None:
    """Run one case of a scheduled check, then queue the next."""
    following = run_step(create_session_factory(), uuid.UUID(check_id), index)
    if following is not None:
        run_benchmark_case.delay(check_id, following)
    return following


__all__ = [
    "CASE_TASK",
    "CHECK_TASK",
    "BenchmarkUnmeasurable",
    "changed",
    "check_benchmarks",
    "configuration",
    "due",
    "finish",
    "measure",
    "run_benchmark_case",
    "run_step",
    "solve",
    "start_due",
    "start_refusal",
]
