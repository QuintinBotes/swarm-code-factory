"""Tests for the worker agent-runner task (plan Task 1.9 — single-agent loop).

Hermetic: an offline scripted model client drives the runtime; no network, no
live model provider, no Celery broker. The supervised multi-agent dispatch tests
(Task 17) use an in-memory SQLite engine for the ``sub_agent_run`` persistence
assertions (mirrors ``test_run_recording.py``).
"""

from __future__ import annotations

import importlib.util
import logging
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from scf_agent import AgentRunner
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_contracts import AgentObjective, AgentRunResult
from scf_contracts.enums import RunStatus
from scf_db.base import Base
from scf_db.models import AgentRun, RunRecording, SubAgentRun, Workspace
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_worker import agent_runner as agent_runner_module
from scf_worker import multi_agent
from scf_worker.agent_runner import (
    PreparedRun,
    build_agent_runner,
    close_out_run,
    run_agent_task,
    run_objective,
)


def test_run_objective_completes_offline() -> None:
    runner = AgentRunner(
        ScriptedModelClient(
            responses=[finish_response("done", confidence=0.95)],
            default=finish_response("done", confidence=0.95),
        )
    )
    result = run_objective(runner, AgentObjective(objective="Investigate the bug"))
    assert result.status == RunStatus.SUCCEEDED
    assert result.steps


def test_build_agent_runner_is_offline_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    runner = build_agent_runner()
    result = run_objective(runner, AgentObjective(objective="Do the thing"))
    # Default scripted model finishes cleanly without any live provider call.
    assert result.status in {RunStatus.SUCCEEDED, RunStatus.ESCALATED}


def test_build_agent_runner_no_creds_uses_scripted(monkeypatch: pytest.MonkeyPatch) -> None:
    """HARD-02 AC8: no provider creds -> the offline scripted client."""
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    runner = build_agent_runner()
    assert isinstance(runner._model, ScriptedModelClient)


def test_build_agent_runner_warns_on_scripted_fallback(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """No provider configured -> a single loud WARNING that output is canned.

    A self-hoster who never set ``SCF_MODEL_PROVIDER`` gets ``ScriptedModelClient``
    (offline, deterministic) instead of a real agent run; the fallback must not be
    silent. The warning fires once per resolve (once per run), not per-call spam.
    """
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    with caplog.at_level(logging.WARNING, logger="forge.agent_runner"):
        build_agent_runner()
    fallback_warnings = [
        r for r in caplog.records if r.name == "forge.agent_runner" and r.levelno == logging.WARNING
    ]
    assert len(fallback_warnings) == 1, "expected exactly one scripted-fallback WARNING"
    message = fallback_warnings[0].getMessage()
    assert "ScriptedModelClient" in message
    assert "SCF_MODEL_PROVIDER" in message


def test_build_agent_runner_uses_injected_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """HARD-02 AC8: an injected real ``ModelClient`` is used verbatim."""
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    injected = ScriptedModelClient(responses=[finish_response("injected", confidence=0.9)])
    runner = build_agent_runner(model_client=injected)
    assert runner._model is injected


@pytest.mark.skipif(
    importlib.util.find_spec("anthropic") is not None,
    reason="providers extra installed — SDK-missing fallback not exercised on this lane",
)
def test_build_agent_runner_falls_back_when_sdk_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """HARD-02: creds present but the provider SDK absent -> scripted, never crash."""
    monkeypatch.setenv("SCF_MODEL_PROVIDER", "anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    runner = build_agent_runner()
    assert isinstance(runner._model, ScriptedModelClient)


def test_build_agent_runner_degrades_on_a_blank_bridge_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Final review, I1: a blank ``SCF_CLI_BRIDGE_TOKEN`` must degrade, not crash.

    This is the self-hosting guide's three-variable setup with one line
    forgotten. ``LocalCliBridgeClient.__init__`` rejects it with
    ``ModelClientError`` — the *parent* of ``ModelClientUnavailable``, which
    was the only class the worker caught, so the resolve raised out of
    ``build_agent_runner`` and took the task with it instead of falling back
    to the offline client (and, in the API, the documented 503).
    """
    for var in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "SCF_MODEL_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("SCF_MODEL_PROVIDER", "local_cli")
    monkeypatch.setenv("SCF_CLI_BRIDGE_URL", "http://host.docker.internal:8099")
    monkeypatch.setenv("SCF_CLI_BRIDGE_TOKEN", "   ")

    runner = build_agent_runner()

    assert isinstance(runner._model, ScriptedModelClient)
    # And the degraded runner is still usable end to end.
    result = run_objective(runner, AgentObjective(objective="Do the thing"))
    assert result.status in {RunStatus.SUCCEEDED, RunStatus.ESCALATED}


def test_build_agent_runner_blank_bridge_token_really_raises_from_the_factory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pins the premise of the test above: the factory raises ``ModelClientError``
    (not ``ModelClientUnavailable``) for this config, so catching only the
    subclass would leave it unhandled.
    """
    from scf_agent.providers import (
        ModelClientConfig,
        ModelClientError,
        ModelClientUnavailable,
        build_model_client,
    )

    config = ModelClientConfig.from_env(
        {
            "SCF_MODEL_PROVIDER": "local_cli",
            "SCF_CLI_BRIDGE_URL": "http://host.docker.internal:8099",
            "SCF_CLI_BRIDGE_TOKEN": "   ",
        }
    )
    assert config is not None
    with pytest.raises(ModelClientError) as excinfo:
        build_model_client(config)
    assert not isinstance(excinfo.value, ModelClientUnavailable)


def test_celery_task_is_registered() -> None:
    from scf_worker.celery_app import celery_app

    assert "scf.agent.run" in celery_app.tasks
    assert run_agent_task.name == "scf.agent.run"


def test_run_agent_task_executes_and_serializes() -> None:
    # Calling the Celery task object runs the task body synchronously (no broker).
    result = run_agent_task({"objective": "do the thing"})
    assert isinstance(result, dict)
    assert result["status"] in {RunStatus.SUCCEEDED.value, RunStatus.ESCALATED.value}
    assert "steps" in result
    # The result is JSON-serialisable (mode="json"): no raw UUID/enum objects.
    import json

    json.dumps(result)


# --------------------------------------------------------------------------- #
# Supervised multi-agent dispatch (Task 17 — F27 wiring)                       #
# --------------------------------------------------------------------------- #
# These payloads carry a task_id, so run_agent_task's dedup guard writes to the
# real Redis (SCF_REDIS_URL); ``redis_url`` skips them when none answers.


@pytest.fixture
def sqlite_engine() -> Iterator[Engine]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        yield engine
    finally:
        Base.metadata.drop_all(engine)
        engine.dispose()


def _seed_workspace(engine: Engine) -> uuid.UUID:
    with Session(engine) as session:
        ws = Workspace(name="Acme", slug=f"acme-{uuid.uuid4().hex[:8]}")
        session.add(ws)
        session.commit()
        return ws.id


def _supervised_payload(workspace_id: uuid.UUID, parent_id: uuid.UUID) -> dict[str, Any]:
    """A supervised-mode objective payload as the Celery task receives it (JSON)."""
    return {
        "task_id": str(uuid.uuid4()),
        "key": "TASK-17",
        "objective": "Implement the feature under supervision",
        "execution_mode": "supervised_multi_agent",
        "subagent_policy": {"allowed": True, "max_parallel": 2},
        "context": {
            "workspace_id": str(workspace_id),
            "parent_agent_run_id": str(parent_id),
            "review_required": True,
            "subagent_rules": {
                "allow_subagents": True,
                "allowed_roles": ["implementer", "reviewer"],
                "max_parallel": 2,
            },
        },
    }


def _use_sqlite(monkeypatch: pytest.MonkeyPatch, engine: Engine) -> None:
    """Point the adapter's DB seam at the hermetic SQLite engine."""
    monkeypatch.setattr(multi_agent, "create_session_factory", lambda: lambda: Session(engine))


def test_supervised_mode_dispatches_coordinator_and_persists_rows(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine: Engine,
    caplog: pytest.LogCaptureFixture,
    redis_url: str,
) -> None:
    """The supervised branch drives scf_coordinator end-to-end, offline.

    Asserts the full Task-17 contract: the run completes through the Celery task
    with the single-path observable contract (a JSON-serialisable AgentRunResult
    dict), coordinator persistence rows exist (``sub_agent_run`` per specialist +
    the supervisor's own ``agent_run`` row), and model-client construction reused
    ``_resolve_model_client`` (the Task-1 scripted-fallback WARNING fires).
    """
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    monkeypatch.delenv("SCF_RECORD_RUNS", raising=False)
    monkeypatch.setenv("MULTI_AGENT_ENABLED", "1")
    _use_sqlite(monkeypatch, sqlite_engine)

    ws_id = _seed_workspace(sqlite_engine)
    parent_id = uuid.uuid4()

    with caplog.at_level(logging.WARNING, logger="forge.agent_runner"):
        result = run_agent_task(_supervised_payload(ws_id, parent_id))

    # Same observable contract as the single path: a JSON-safe result dict.
    import json

    json.dumps(result)
    assert result["status"] == RunStatus.SUCCEEDED.value
    assert result["needs_human"] is False
    assert result["artifacts"]["pattern"] == "maker_checker"
    assert result["artifacts"]["is_supervisor"] is True
    assert result["run_id"] == str(parent_id)

    # Coordinator persistence rows: one sub_agent_run per spawned specialist.
    with Session(sqlite_engine) as session:
        rows = session.execute(select(SubAgentRun).order_by(SubAgentRun.ordinal)).scalars().all()
        assert [r.role for r in rows] == ["implementer", "reviewer"]
        assert all(r.parent_agent_run_id == parent_id for r in rows)
        assert all(r.workspace_id == ws_id for r in rows)
        assert all(r.status is DbRunStatus.SUCCEEDED for r in rows)
        # The supervisor's own agent_run row exists and was finalized.
        parent = session.get(AgentRun, parent_id)
        assert parent is not None
        assert parent.is_supervisor is True
        assert parent.status is DbRunStatus.SUCCEEDED
        assert parent.pattern == "maker_checker"
        assert parent.completed_at is not None

    # Model clients came through _resolve_model_client: the Task-1 loud fallback.
    fallback = [
        r
        for r in caplog.records
        if r.name == "forge.agent_runner"
        and r.levelno == logging.WARNING
        and "ScriptedModelClient" in r.getMessage()
    ]
    assert len(fallback) == 1, "expected exactly one scripted-fallback WARNING per run"


@pytest.mark.parametrize(
    "payload",
    [
        {"objective": "do the thing"},
        {"objective": "do the thing", "execution_mode": "single_agent"},
    ],
)
def test_default_mode_builds_exactly_one_agent_runner(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
) -> None:
    """Regression: non-supervised modes still build exactly one AgentRunner."""
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    calls: list[int] = []
    real_build = agent_runner_module.build_agent_runner

    def _counting_build(**kwargs: Any) -> AgentRunner:
        calls.append(1)
        return real_build(**kwargs)

    monkeypatch.setattr(agent_runner_module, "build_agent_runner", _counting_build)

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("the supervised path must not run for non-supervised modes")

    monkeypatch.setattr(multi_agent, "run_supervised_objective", _boom)

    result = run_agent_task(payload)
    assert len(calls) == 1
    assert result["status"] in {RunStatus.SUCCEEDED.value, RunStatus.ESCALATED.value}


def test_supervised_mode_single_runner_never_built(
    monkeypatch: pytest.MonkeyPatch, sqlite_engine: Engine, redis_url: str
) -> None:
    """The supervised branch never builds the single-agent runner."""
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    monkeypatch.setenv("MULTI_AGENT_ENABLED", "1")
    _use_sqlite(monkeypatch, sqlite_engine)

    def _boom(**kwargs: Any) -> Any:
        raise AssertionError("build_agent_runner must not be called in supervised mode")

    monkeypatch.setattr(agent_runner_module, "build_agent_runner", _boom)
    ws_id = _seed_workspace(sqlite_engine)
    result = run_agent_task(_supervised_payload(ws_id, uuid.uuid4()))
    assert result["status"] == RunStatus.SUCCEEDED.value


def test_a_supervised_run_out_of_time_is_recorded_escalated(
    monkeypatch: pytest.MonkeyPatch, sqlite_engine: Engine
) -> None:
    """#869: its row ends with the run, not at the stale sweep."""
    from celery.exceptions import SoftTimeLimitExceeded

    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    monkeypatch.setenv("MULTI_AGENT_ENABLED", "1")
    _use_sqlite(monkeypatch, sqlite_engine)
    monkeypatch.setattr(
        agent_runner_module, "create_session_factory", multi_agent.create_session_factory
    )

    def out_of_time(*_args: Any) -> AgentRunResult:
        raise SoftTimeLimitExceeded

    monkeypatch.setattr(multi_agent.Supervisor, "run", out_of_time)
    parent_id = uuid.uuid4()

    payload = _supervised_payload(_seed_workspace(sqlite_engine), parent_id)
    out = run_agent_task({**payload, "task_id": None})  # no dedup, so no Redis

    assert out["reason"] == "soft_time_limit_exceeded"
    with Session(sqlite_engine) as session:
        parent = session.get(AgentRun, parent_id)
        assert parent is not None and parent.status is DbRunStatus.ESCALATED
        assert parent.completed_at is not None
        assert parent.output["error"].startswith("soft_time_limit_exceeded")


def test_supervised_mode_disabled_gate_escalates_without_db(
    monkeypatch: pytest.MonkeyPatch, redis_url: str
) -> None:
    """MULTI_AGENT_ENABLED unset -> the coordinator's own disabled gate escalates.

    Also covers the DB-unavailable degrade: with no reachable database the
    adapter falls back to the in-memory sink instead of failing the run.
    """
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    monkeypatch.delenv("MULTI_AGENT_ENABLED", raising=False)

    def _no_db() -> Any:
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(multi_agent, "create_session_factory", _no_db)

    result = run_agent_task(_supervised_payload(uuid.uuid4(), uuid.uuid4()))
    assert result["status"] == RunStatus.ESCALATED.value
    assert result["needs_human"] is True
    assert result["artifacts"]["needs_human_reason"] == "multi_agent_disabled"


def test_supervised_mode_recording_is_honest_noop(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine: Engine,
    caplog: pytest.LogCaptureFixture,
    redis_url: str,
) -> None:
    """SCF_RECORD_RUNS=1 on the supervised path: loud no-op, no RunRecording rows."""
    monkeypatch.delenv("SCF_MODEL_PROVIDER", raising=False)
    monkeypatch.setenv("SCF_RECORD_RUNS", "1")
    monkeypatch.setenv("MULTI_AGENT_ENABLED", "1")
    _use_sqlite(monkeypatch, sqlite_engine)

    ws_id = _seed_workspace(sqlite_engine)
    with caplog.at_level(logging.WARNING, logger="forge.multi_agent"):
        result = run_agent_task(_supervised_payload(ws_id, uuid.uuid4()))

    assert result["status"] == RunStatus.SUCCEEDED.value
    with Session(sqlite_engine) as session:
        assert session.execute(select(RunRecording)).scalars().all() == []
    assert any(
        "SCF_RECORD_RUNS" in r.getMessage() and r.levelno == logging.WARNING
        for r in caplog.records
        if r.name == "forge.multi_agent"
    )


_CRITERIA = [{"id": "AC-1", "text": "slugify lowercases its input"}]


def _closed_out(
    *, repo: bool, criteria: list[dict[str, str]], head: str, satisfied: list[str]
) -> AgentRunResult:
    """Close a succeeded, non-persisted run out on the ungoverned path (deliver=True)."""
    objective = AgentObjective.model_validate(
        {
            "objective": "add slugify",
            "task_id": str(uuid.uuid4()),
            "repo_targets": [{"repo": "acme/app"}] if repo else [],
            "acceptance_criteria": criteria,
        }
    )
    result = AgentRunResult(
        run_id=uuid.uuid4(),
        status=RunStatus.SUCCEEDED,
        acceptance_criteria_satisfied=satisfied,
        # No "branch": nothing is delivered, so only the check runs.
        artifacts={"base_commit": "base", "head_commit": head} if repo else {},
    )
    run = PreparedRun(objective, uuid.uuid4(), uuid.uuid4(), persisted_row=False, events=None)
    close_out_run(run, result)
    return result


def test_a_task_run_that_changed_nothing_needs_a_human() -> None:
    """#434 criterion 1: head == base, with criteria to meet, is not success."""
    result = _closed_out(repo=True, criteria=_CRITERIA, head="base", satisfied=["AC-1"])

    assert result.status is RunStatus.ESCALATED
    assert result.needs_human is True
    assert result.error is not None and "no changes" in result.error


def test_a_task_run_that_proved_no_criterion_is_not_succeeded() -> None:
    """#434 criterion 2: a commit alone is not the work; a criterion must be met."""
    result = _closed_out(repo=True, criteria=_CRITERIA, head="new", satisfied=[])

    assert result.status is RunStatus.ESCALATED
    assert result.error == "no acceptance criterion proven"


def test_a_task_run_that_changed_code_and_proved_a_criterion_succeeds() -> None:
    result = _closed_out(repo=True, criteria=_CRITERIA, head="new", satisfied=["AC-1"])

    assert result.status is RunStatus.SUCCEEDED
    assert result.needs_human is False


def test_a_read_only_run_succeeds_with_no_diff() -> None:
    """#434 criterion 3: no repository target and no criteria: a question may succeed."""
    result = _closed_out(repo=False, criteria=[], head="base", satisfied=[])

    assert result.status is RunStatus.SUCCEEDED


def test_criteria_with_no_check_to_prove_them_are_recorded_as_claimed() -> None:
    """#527: on the ungoverned path the agent's criteria are its own claim."""
    result = _closed_out(repo=True, criteria=_CRITERIA, head="new", satisfied=["AC-1"])

    assert result.status is RunStatus.SUCCEEDED
    assert result.artifacts["criteria"] == {"proven": [], "claimed": ["AC-1"]}
    assert result.summary is not None
    assert "only claimed by the agent, not proven" in result.summary
    assert "no declared check ran" in result.summary


def _closed_out_in_repo(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    check_exit: int,
    criteria: list[dict[str, str]] = _CRITERIA,
) -> AgentRunResult:
    """Close out a run whose repository declares one check exiting ``check_exit``."""
    import subprocess

    monkeypatch.setenv("SCF_SANDBOX_KIND", "worktree")
    repo = tmp_path / "repo"
    (repo / ".scf").mkdir(parents=True)
    (repo / ".scf" / "policy.yaml").write_text(
        "repo_id: r\nlanguages: [python]\ncommands:\n"
        f'  test: python -c "raise SystemExit({check_exit})"\n'
    )
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(repo)]
    subprocess.run([*git, "init", "-q", "-b", "main"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    subprocess.run([*git, "commit", "-q", "-m", "init"], check=True)
    head = subprocess.run(
        [*git, "rev-parse", "HEAD"], check=True, capture_output=True, text=True
    ).stdout.strip()
    objective = AgentObjective.model_validate(
        {
            "objective": "add slugify",
            "task_id": str(uuid.uuid4()),
            "repo_targets": [{"repo": "acme/app"}],
            "acceptance_criteria": criteria,
            "context": {"repo_path": str(repo)},
        }
    )
    result = AgentRunResult(
        run_id=uuid.uuid4(),
        status=RunStatus.SUCCEEDED,
        summary="Added slugify.",
        acceptance_criteria_satisfied=[c["id"] for c in criteria],
        artifacts={"base_commit": "base", "head_commit": head},
    )
    run = PreparedRun(objective, uuid.uuid4(), uuid.uuid4(), persisted_row=False, events=None)
    close_out_run(run, result)
    return result


def test_criteria_are_proven_when_every_declared_check_passes(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _closed_out_in_repo(tmp_path, monkeypatch, check_exit=0)

    assert result.status is RunStatus.SUCCEEDED
    assert result.artifacts["criteria"] == {"proven": ["AC-1"], "claimed": []}
    assert result.artifacts["declared_checks"] == {"test": "passed"}
    assert result.summary is not None and result.summary.startswith("Added slugify.")
    assert "proven by the declared checks (test passed" in result.summary


def test_a_failing_declared_check_escalates_and_leaves_criteria_claimed(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    result = _closed_out_in_repo(tmp_path, monkeypatch, check_exit=1)

    assert result.status is RunStatus.ESCALATED
    assert result.needs_human is True
    assert result.error == "declared checks failed: test"
    assert result.artifacts["criteria"] == {"proven": [], "claimed": ["AC-1"]}
    assert result.summary is not None and "declared checks failed: test" in result.summary


def test_a_change_no_declared_check_judged_says_so(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#928: a run with no criteria runs no declared check, and never looks verified."""
    result = _closed_out_in_repo(tmp_path, monkeypatch, check_exit=1, criteria=[])

    assert result.status is RunStatus.SUCCEEDED
    assert "were not run on this change" in result.artifacts["checks_not_run"]
    assert "WORKFLOW_ENGINE_BACKEND=temporal" in result.artifacts["checks_not_run"]
    assert result.summary == f"Added slugify.\n\n{result.artifacts['checks_not_run']}"


def test_a_checked_change_and_a_run_that_changed_nothing_say_no_such_thing(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = _closed_out_in_repo(tmp_path, monkeypatch, check_exit=0)
    unchanged = _closed_out(repo=True, criteria=[], head="base", satisfied=[])

    assert "checks_not_run" not in {**checked.artifacts, **unchanged.artifacts}


def test_a_supervised_run_the_api_created_reads_running(sqlite_engine: Engine) -> None:
    """#636: the worker that picks the run up marks it, as it marks a single-agent run."""
    ws_id, run_id = _seed_workspace(sqlite_engine), uuid.uuid4()
    with Session(sqlite_engine) as session:
        session.add(AgentRun(id=run_id, workspace_id=ws_id, is_supervisor=True))
        session.commit()
    multi_agent._ensure_parent_agent_run(
        lambda: Session(sqlite_engine),
        parent_id=run_id,
        workspace_id=ws_id,
        objective=AgentObjective(objective="o"),
    )
    with Session(sqlite_engine) as session:
        row = session.get(AgentRun, run_id)
        assert row is not None
        assert row.status is DbRunStatus.RUNNING and row.started_at is not None
