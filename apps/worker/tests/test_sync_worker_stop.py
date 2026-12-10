"""A worker told to stop ends the sync it runs (#833): a real prefork worker, in-memory broker."""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

from sqlalchemy import create_engine

from scf_db.base import Base
from scf_db.models import KnowledgeSource, KnowledgeSyncRun, Workspace
from scf_db.models.enums import RunStatus
from scf_db.session import create_session_factory
from scf_worker.syncer import STOPPED

#: A worker that runs one sync, which never ends by itself.
WORKER = """
import sys, time
import billiard
from celery.signals import worker_ready
from sqlalchemy import create_engine
from scf_db.session import create_session_factory
from scf_knowledge import FixtureRerankerClient, KnowledgeService
from scf_worker import syncer
from scf_worker.celery_app import celery_app

billiard.set_start_method('fork', force=True)  # macOS spawns, which would lose the stand-ins
url, source_id, run_id = sys.argv[1:]
syncer.build_knowledge_service = lambda: KnowledgeService.from_session_factory(
    create_session_factory(create_engine(url)), None, FixtureRerankerClient()
)
syncer._sync = lambda *args: time.sleep(300)
celery_app.conf.update(broker_url="memory://", result_backend="cache+memory://")

@worker_ready.connect
def start(**kwargs):
    syncer.sync_source_task.delay(source_id, root="app", sync_run_id=run_id)

celery_app.worker_main(
    ["worker", "--concurrency=1", "-Q", "forge", "--without-gossip", "--without-mingle"]
)
"""


def test_a_worker_told_to_stop_ends_its_running_sync(tmp_path: Path) -> None:
    url = f"sqlite:///{tmp_path / 'scf.db'}"
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    factory = create_session_factory(engine)
    with factory() as session:
        workspace = Workspace(name="Acme", slug="acme")
        session.add(workspace)
        session.flush()
        source = KnowledgeSource(workspace_id=workspace.id, kind="repo", name="api", uri="api")
        session.add(source)
        session.flush()
        run = KnowledgeSyncRun(
            workspace_id=workspace.id, knowledge_source_id=source.id, status=RunStatus.PENDING
        )
        session.add(run)
        session.commit()
        source_id, run_id = str(source.id), run.id

    def state() -> tuple[RunStatus, str | None]:
        with factory() as session:
            found = session.get(KnowledgeSyncRun, uuid.UUID(str(run_id)))
            assert found is not None
            return found.status, found.error

    worker = subprocess.Popen(
        [sys.executable, "-c", WORKER, url, source_id, str(run_id)],
        cwd=tmp_path,
        stderr=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        for _ in range(600):
            if state()[0] is RunStatus.RUNNING:
                break
            assert worker.poll() is None, "the worker did not start"
            time.sleep(0.1)
        assert state()[0] is RunStatus.RUNNING
        worker.send_signal(signal.SIGTERM)  # what a restart or a deploy sends
        worker.wait(timeout=30)
        assert state() == (RunStatus.FAILED, STOPPED)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(worker.pid, signal.SIGKILL)
        engine.dispose()
