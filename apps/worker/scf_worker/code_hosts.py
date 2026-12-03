"""Which code host a governed run reaches its repository through (#375).

The workspace's active connection of the repository names the provider, and
:data:`CODE_HOSTS` maps it onto an implementation with that workspace's
credentials. A provider with no implementation raises
:class:`~scf_integrations.code_hosts.CodeHostUnsupported`: the run fails closed.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable

import httpx
from sqlalchemy import select

from scf_contracts import CodeHost
from scf_db.models import RepositoryConnection
from scf_db.models.enums import RepoProvider
from scf_integrations.code_hosts import CodeHostUnsupported
from scf_worker import finalizer
from scf_worker.finalizer import SessionFactory

#: ``(workspace_id, repo, *, run_id, session_factory, transport)`` -> the host acting
#: with that workspace's credentials, or ``None`` when it stored none.
HostFactory = Callable[..., CodeHost | None]


def _github(
    workspace_id: uuid.UUID,
    repo: str,
    *,
    run_id: uuid.UUID | None,
    session_factory: SessionFactory | None,
    transport: httpx.BaseTransport | None,
) -> CodeHost | None:
    creds = finalizer.workspace_credentials(workspace_id, repo, session_factory=session_factory)
    if creds is None:
        return None
    return finalizer.github_code_host(
        creds,
        workspace_id=workspace_id,
        run_id=run_id,
        session_factory=session_factory,
        transport=transport,
    )


CODE_HOSTS: dict[str, HostFactory] = {RepoProvider.GITHUB.value: _github}


def code_host_for(provider: str) -> HostFactory:
    """The implementation for ``provider``; a provider with none is refused."""
    try:
        return CODE_HOSTS[provider]
    except KeyError:
        raise CodeHostUnsupported(provider) from None


def connection_provider(
    workspace_id: uuid.UUID, repo: str, session_factory: SessionFactory | None = None
) -> str:
    """The provider of ``workspace_id``'s active connection of ``repo``; GitHub without one."""
    if not finalizer._workspace_vault().list_secrets(workspace_id):
        # Every host's credentials live in the vault: with none stored, no connection
        # changes the outcome, and only GitHub's development fallback can apply.
        return RepoProvider.GITHUB.value
    with (session_factory or finalizer.create_session_factory())() as session:
        provider = session.scalar(
            select(RepositoryConnection.provider)
            .where(
                RepositoryConnection.workspace_id == workspace_id,
                RepositoryConnection.is_active.is_(True),
                (RepositoryConnection.repo_id == repo) | (RepositoryConnection.name == repo),
            )
            .limit(1)
        )
    return RepoProvider(provider or RepoProvider.GITHUB).value


def run_code_host(
    workspace_id: uuid.UUID,
    repo: str,
    *,
    run_id: uuid.UUID | None = None,
    session_factory: SessionFactory | None = None,
    transport: httpx.BaseTransport | None = None,
) -> CodeHost | None:
    """The code host for ``repo`` with ``workspace_id``'s credentials, or ``None``.

    Raises :class:`CodeHostUnsupported` when the connection's provider has none.
    """
    factory = code_host_for(connection_provider(workspace_id, repo, session_factory))
    return factory(
        workspace_id, repo, run_id=run_id, session_factory=session_factory, transport=transport
    )


__all__ = [
    "CODE_HOSTS",
    "HostFactory",
    "code_host_for",
    "connection_provider",
    "run_code_host",
]
