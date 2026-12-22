"""Tasks that failed for good are kept, redacted, and alerted on (#950)."""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from celery import Celery
from celery.contrib.testing.worker import start_worker
from celery.signals import worker_init
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from scf_api.enqueue import RETRY_HEADER
from scf_db.models import FailedTask, KnowledgeSource, Page, Workspace
from scf_worker import failed_tasks, reliability
from scf_worker.celery_app import celery_app, legacy_task_names
from scf_worker.failed_tasks import OWNERS, describe_failure, record_failure
from scf_worker.reliability import InMemoryDedupBackend, ScfTask, TransientError

WS = uuid.UUID("00000000-0000-0000-0000-0000000950a1")
TOKEN = "ghp_" + "a1B2" * 9


@pytest.fixture(autouse=True)
def _workspace(factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch) -> None:
    with factory() as session:
        session.add(Workspace(id=WS, name="A", slug="a-950"))
        session.commit()
    monkeypatch.setattr(failed_tasks, "create_session_factory", lambda: factory)


def _rows(factory: sessionmaker[Session]) -> list[FailedTask]:
    with factory() as session:
        return list(session.scalars(select(FailedTask).order_by(FailedTask.created_at)))


def _fail(factory: sessionmaker[Session], name: str, *args: Any, **kwargs: Any) -> None:
    celery_app.loader.import_default_modules()
    failure = describe_failure(
        celery_app.tasks[name], uuid.uuid4().hex, args, kwargs, RuntimeError(f"no {TOKEN}")
    )
    record_failure(factory, failure)


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Any]]:
    """Send a task through a real in-process worker and wait for it to end."""
    # What a starting worker does to the shared app would outlast this test.
    monkeypatch.setattr(worker_init, "receivers", [])
    app = Celery("t950", broker="memory://", backend="cache+memory://", set_as_current=False)
    app.conf.task_default_retry_delay = 0
    monkeypatch.setattr(ScfTask, "retry_backoff", False)
    monkeypatch.setattr(reliability, "_DEDUP_BACKEND", InMemoryDedupBackend())
    calls: list[str] = []

    # Not shared: a shared task is also registered on the apps of the tests after this one.
    @app.task(
        name="t.flaky",
        base=ScfTask,
        bind=True,
        max_retries=2,
        default_retry_delay=0,
        shared=False,
    )
    def flaky(self: ScfTask, workspace_id: str, fails: int = 9, idempotency_key: str = "") -> str:
        if self.is_duplicate(idempotency_key):
            return "skipped"
        calls.append(workspace_id)
        if self.request.retries < fails:
            raise self.retry(exc=TransientError("the database went away"), countdown=0)
        return "ran"

    @app.task(name="t.next", shared=False)
    def following() -> None:
        pass

    def _run(*args: Any, **options: Any) -> Any:
        result = app.send_task("t.flaky", args=args, **options).get(timeout=60, propagate=False)
        # The result is there before the failure is recorded; the one worker thread takes
        # this task only after that.
        app.send_task("t.next").get(timeout=60)
        return result

    _run.calls = calls  # type: ignore[attr-defined]
    with start_worker(app, perform_ping_check=False, pool="solo"):
        yield _run


def test_a_task_is_kept_once_its_retries_are_used_up(
    run: Any, factory: sessionmaker[Session]
) -> None:
    assert run(str(WS), 1) == "ran"  # failed once, then its own retry worked
    assert _rows(factory) == []

    run(str(WS))
    [row] = _rows(factory)
    assert (row.task_name, row.workspace_id, row.state) == ("t.flaky", WS, "open")
    assert row.arguments == {"args": [str(WS)], "kwargs": {}}
    assert "the database went away" in row.error


def test_an_admins_retry_is_not_taken_for_a_redelivery(run: Any) -> None:
    key = {"idempotency_key": "k"}
    run(str(WS), kwargs=key)
    before = len(run.calls)
    assert run(str(WS), kwargs=key) == "skipped"  # the failed task still holds its key

    # Also through the retry's own retries.
    retry = {"kwargs": key, "headers": {RETRY_HEADER: "r1"}}
    assert run(str(WS), 1, **retry) == "ran"
    assert len(run.calls) == before + 2
    assert run(str(WS), 1, **retry) == "skipped"  # the retry delivered twice runs once


def test_a_task_whose_caller_waits_for_it_is_not_kept(
    run: Any, factory: sessionmaker[Session]
) -> None:
    run(str(WS), expires=60)
    assert _rows(factory) == []


def test_secrets_are_not_kept(factory: sessionmaker[Session]) -> None:
    _fail(factory, "scf.pm.triage_issue", str(WS), TOKEN)
    _fail(factory, "scf.pm.triage_issue", str(WS), "ISSUE-1")
    hidden, plain = _rows(factory)
    assert hidden.redacted and not plain.redacted
    assert TOKEN not in str(hidden.arguments) + hidden.error + plain.error


def test_arguments_too_large_to_keep_are_left_out(factory: sessionmaker[Session]) -> None:
    _fail(factory, "scf.knowledge.index_source", str(uuid.uuid4()), {"a.py": "x" * 70_000})
    assert _rows(factory)[0].arguments is None


def test_the_same_failure_again_is_counted_and_pages_once(factory: sessionmaker[Session]) -> None:
    for _ in range(3):
        _fail(factory, "scf.pm.resume_dispatch", str(WS))
    _fail(factory, "scf.pm.triage_issue", str(uuid.uuid4()), "ISSUE-1")
    assert [row.failures for row in _rows(factory)] == [3, 1]
    with factory() as session:
        pages = session.scalars(select(Page)).all()
    assert [(p.workspace_id, p.reason) for p in pages] == [(WS, "task_failed")] * 2

    with factory() as session:  # closed: the next failure is a new row
        for row in session.scalars(select(FailedTask)):
            row.state = "discarded"
        session.commit()
    _fail(factory, "scf.pm.resume_dispatch", str(WS))
    assert [row.state for row in _rows(factory)].count("open") == 1


def test_a_task_belongs_to_the_workspace_of_the_row_it_names(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        source = KnowledgeSource(workspace_id=WS, name="s", kind="repo", uri="x")
        session.add(source)
        session.commit()
    _fail(factory, "scf.knowledge.mcp_full_sync", str(source.id))
    context = {"workspace_id": str(WS)}
    _fail(factory, "scf.agent.run", {"objective": "x", "context": context})
    assert [row.workspace_id for row in _rows(factory)] == [WS, WS]

    _fail(factory, "scf.pm.resume_dispatch", str(uuid.uuid4()))  # a workspace since deleted
    assert len(_rows(factory)) == 2


def test_a_task_of_no_known_workspace_pages_no_one_among_several(
    factory: sessionmaker[Session],
) -> None:
    with factory() as session:
        session.add(Workspace(name="B", slug="b-950"))
        session.commit()
    _fail(factory, "sandbox.reap_orphans")
    assert [row.workspace_id for row in _rows(factory)] == [None]
    with factory() as session:
        assert session.scalars(select(Page)).all() == []


def test_a_failure_waits_in_the_queue_while_the_database_is_away(
    run: Any, factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    def away() -> Any:
        raise ConnectionError("no database")

    queued: list[dict[str, Any]] = []
    monkeypatch.setattr(failed_tasks, "create_session_factory", away)
    monkeypatch.setattr(
        failed_tasks.record_failed_task,
        "apply_async",
        lambda args, **_: queued.append(args[0]),
    )
    run(str(WS))
    assert [f["task_name"] for f in queued] == ["t.flaky"]
    record_failure(factory, queued[0])
    assert len(_rows(factory)) == 1


#: Tasks with arguments that lead to no workspace: a benchmark suite is minted for the
#: deployment, the retention sweep goes over every workspace, and a failure's own record is
#: not itself recorded.
UNOWNED = {"scf.self_eval.mint", "scf.retention.sweep", failed_tasks.RECORD_TASK}
#: Their dict argument carries the workspace.
IN_A_DICT = {"scf.agent.run", "scf.automations.evaluate_trigger", "audit.record"}


def test_every_task_says_which_workspace_it_works_for() -> None:
    import inspect

    celery_app.loader.import_default_modules()
    missing = []
    legacy = legacy_task_names()
    for registered, task in celery_app.tasks.items():
        name = legacy.get(registered, registered)
        parameters = inspect.signature(task.run).parameters
        if name.startswith("celery.") or not parameters or name in UNOWNED | IN_A_DICT:
            continue
        if not parameters.keys() & {"workspace_id", *OWNERS}:
            missing.append(name)
    assert missing == []
