"""End the runs whose external runner went away (#208): Celery beat."""

from __future__ import annotations

from scf_api.services.external_runs import expire_leases
from scf_db.session import create_session_factory
from scf_worker.beat import EXTERNAL_RUN_SWEEP_TASK
from scf_worker.celery_app import celery_app


@celery_app.task(name=EXTERNAL_RUN_SWEEP_TASK)
def expire_external_run_leases() -> int:
    """Beat entrypoint: fail every run whose lease ran out; how many."""
    with create_session_factory()() as session:
        return expire_leases(session)
