"""Whether the factory may act now: pauses, the global stop and the autonomy override (#610).

Everything that starts or continues work without a person asks here, so a pause is in
force the moment its row commits. Only SCF's own services write the rows
(``scf_api.services.factory_pause``).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from scf_contracts.env import getenv
from scf_db.models.connections import RepositoryConnection
from scf_db.models.factory_pause import FactoryPause, FactoryStop

_OFF = ("", "0", "false", "no", "off")


def autonomy_disabled() -> bool:
    """``SCF_AUTONOMY_DISABLED`` forces supervised mode, whatever the database says.

    Any value but an explicit "off" counts as set: a typo must not turn autonomy on.
    """
    return getenv("SCF_AUTONOMY_DISABLED", "").strip().lower() not in _OFF


def pauses_in_force(
    session: Session, workspace_id: uuid.UUID, repos: Iterable[str] = ()
) -> list[FactoryStop | FactoryPause]:
    """What holds work in ``workspace_id`` on ``repos``; empty when the factory runs.

    The global stop and a pause of the workspace always count, a pause of one
    repository only when ``repos`` names it.
    """
    stops = session.scalars(select(FactoryStop).where(FactoryStop.resumed_at.is_(None)))
    covered = [FactoryPause.repository_connection_id.is_(None)]
    if names := {repo.lower() for repo in repos}:
        # Pipelines can store a GitHub URL while the connection names owner/repo.
        names |= {
            name.strip()
            .rstrip("/")
            .removeprefix("https://github.com/")
            .removeprefix("github.com/")
            .removesuffix(".git")
            for name in names
        }
        connection = RepositoryConnection
        covered.append(
            FactoryPause.repository_connection_id.in_(
                select(connection.id).where(
                    connection.workspace_id == workspace_id,
                    or_(
                        func.lower(connection.name).in_(names),
                        func.lower(connection.repo_id).in_(names),
                    ),
                )
            )
        )
    pauses = session.scalars(
        select(FactoryPause).where(
            FactoryPause.workspace_id == workspace_id,
            FactoryPause.resumed_at.is_(None),
            or_(*covered),
        )
    )
    return [*stops, *pauses]


def autonomy_stopped(session: Session, workspace_id: uuid.UUID, repos: Iterable[str] = ()) -> bool:
    """True while nothing may act on policy alone: paused, stopped or forced supervised."""
    return autonomy_disabled() or bool(pauses_in_force(session, workspace_id, repos))


def target_repos(repo_targets: Iterable[Any] | None) -> list[str]:
    """The repositories a task's stored ``repo_targets`` name."""
    return [
        str(target["repo"])
        for target in repo_targets or []
        if isinstance(target, dict) and target.get("repo")
    ]


__all__ = ["autonomy_disabled", "autonomy_stopped", "pauses_in_force", "target_repos"]
