"""The run's time limit, which code that turns failures into results must let through."""

from __future__ import annotations

try:  # Celery's soft time limit is an Exception, so a broad ``except`` catches it (#635, #900)
    from celery import current_task
    from celery.exceptions import SoftTimeLimitExceeded
except ImportError:  # pragma: no cover - the runtime without Celery
    current_task = None

    class SoftTimeLimitExceeded(Exception):  # type: ignore[no-redef]
        """Never raised: stands in when Celery is not installed."""


__all__ = ["SoftTimeLimitExceeded", "raise_if_out_of_time", "soft_time_limit"]


def soft_time_limit() -> float | None:
    """The soft time limit of the Celery task running now; ``None`` outside one."""
    if not current_task or current_task.request.called_directly:  # as a function: no limit
        return None
    limit: float | None = current_task.soft_time_limit
    return limit


def raise_if_out_of_time(exc: BaseException) -> None:
    """Raise the run's time limit if it is ``exc`` or what caused it (a client may wrap it)."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, SoftTimeLimitExceeded):
            raise seen
        seen = seen.__cause__ or seen.__context__
