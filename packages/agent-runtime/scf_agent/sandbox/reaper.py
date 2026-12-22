"""Orphan sandbox reaping (F19 AC12).

A worker crash can leave a ``scf.sandbox=true`` container behind (or, from
before the rename, a ``forge.sandbox=true`` one; both are found). The reaper
removes any such container whose run ended after it was started, whose container has exited, or
which is older than ``SCF_SANDBOX_MAX_TTL_SECONDS``. It runs on a Celery beat and
once on worker boot (``worker_ready``).

DB access (resolving which runs have ended) belongs to the worker, which owns the
``scf_db`` session; this module stays ``scf_db``-free and takes the resolved
``ended_runs`` so the agent-runtime package keeps its narrow dependency set.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from scf_contracts import CONTAINER_BACKED_KINDS, SandboxProvider


async def reap_orphans(
    provider: SandboxProvider,
    *,
    ended_runs: Mapping[str, datetime] | None = None,
) -> int:
    """Remove orphaned sandbox containers; return the count removed.

    For the worktree (local) provider this is always 0 (host subprocesses cannot
    orphan a container). For the container-backed providers (``container``,
    ``gvisor``, ``microvm`` — F34 kernel sandboxes are ordinary
    ``scf.sandbox=true`` containers), leftovers of ``ended_runs``
    (run id to the time it ended) are also reaped; the
    microvm provider additionally sweeps orphaned VM artifacts (jailer chroots).
    """
    if getattr(provider, "kind", None) in CONTAINER_BACKED_KINDS:
        return await provider.reap_orphans(ended_runs=ended_runs)  # type: ignore[call-arg]
    return await provider.reap_orphans()


__all__ = ["reap_orphans"]
