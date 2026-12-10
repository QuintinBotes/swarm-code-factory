"""Worker test defaults.

Tests are the one place canned model output is allowed (ADR-0007): opt the
hermetic lane into the scripted client. Tests of the refusal path unset it.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from temporalio.testing import ActivityEnvironment


@pytest.fixture(autouse=True)
def _allow_scripted_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCF_ALLOW_SCRIPTED_AGENT", "1")


class _WriterGitHub:
    """GitHub answering that every label sender may write (#391)."""

    def collaborator_permission(self, repo: str, user: str) -> str:
        return "write"

    def close(self) -> None:
        pass


@pytest.fixture(autouse=True)
def _github_says_senders_can_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """Dispatch asks GitHub for the label sender's permission; tests that check
    that read replace this answer."""
    from scf_worker.tasks import pm_dispatch

    monkeypatch.setattr(pm_dispatch, "_github_client_for", lambda *_: _WriterGitHub())
    monkeypatch.setattr(pm_dispatch, "_permission_cache", {})


@pytest.fixture(autouse=True)
def _activities_have_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """Temporal's test activity ends one second after 1970; a run's commands stop with
    their activity (#693)."""
    info = ActivityEnvironment.default_info

    def running() -> object:
        return replace(
            info(), started_time=datetime.now(UTC), start_to_close_timeout=timedelta(hours=2)
        )

    monkeypatch.setattr(ActivityEnvironment, "default_info", staticmethod(running))
