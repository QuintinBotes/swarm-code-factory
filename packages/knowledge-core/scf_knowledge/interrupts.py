"""What stops a sync, which code that keeps a sync going past a failure must let through (#902)."""

from __future__ import annotations

try:  # Celery's soft time limit is an Exception, so a broad ``except`` catches it
    from celery.exceptions import SoftTimeLimitExceeded
except ImportError:  # pragma: no cover - the package without Celery

    class SoftTimeLimitExceeded(Exception):  # type: ignore[no-redef]
        """Never raised: stands in when Celery is not installed."""


class SyncStopped(Exception):
    """The worker running the sync was told to stop."""


#: Raised through a sync, never recorded as one of its errors.
INTERRUPTS: tuple[type[Exception], ...] = (SoftTimeLimitExceeded, SyncStopped)

__all__ = ["INTERRUPTS", "SoftTimeLimitExceeded", "SyncStopped"]
