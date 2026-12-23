"""Which code host a governed run reaches its repository through (#375).

The workspace's active connection of the repository names the provider, and
:data:`CODE_HOSTS` maps it onto an implementation with that workspace's
credentials. A provider with no implementation raises
:class:`~scf_integrations.code_hosts.CodeHostUnsupported`: the run fails closed.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable

import httpx
from sqlalchemy import select

from scf_api.services.agent_dispatch import refuse_other_github_server
from scf_api.services.board_transport import gitlab_git_address, gitlab_transport
from scf_contracts import CodeHost
from scf_db.models import RepositoryConnection
from scf_db.models.enums import RepoProvider
from scf_integrations.code_hosts import CodeHostUnsupported
from scf_integrations.code_hosts.gitlab import GitLabCodeHost, GitLabCredentials, secret_name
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
    with (session_factory or finalizer.create_session_factory())() as session:
        refuse_other_github_server(session, workspace_id, repo)
    return finalizer.github_code_host(
        creds,
        workspace_id=workspace_id,
        run_id=run_id,
        session_factory=session_factory,
        transport=transport,
    )


def _connection(
    session_factory: SessionFactory | None, workspace_id: uuid.UUID, repo: str
) -> RepositoryConnection | None:
    with (session_factory or finalizer.create_session_factory())() as session:
        return session.scalar(
            select(RepositoryConnection)
            .where(
                RepositoryConnection.workspace_id == workspace_id,
                RepositoryConnection.is_active.is_(True),
                (RepositoryConnection.repo_id == repo) | (RepositoryConnection.name == repo),
            )
            .limit(1)
        )


def _gitlab(
    workspace_id: uuid.UUID,
    repo: str,
    *,
    run_id: uuid.UUID | None,
    session_factory: SessionFactory | None,
    transport: httpx.BaseTransport | None,
) -> CodeHost | None:
    """GitLab with the connection's own token and instance, both from the vault (#376).

    Each request, git's too, goes only to an address the deployment allows (#1082).
    """
    row = _connection(session_factory, workspace_id, repo)
    if row is None:
        return None
    vault = finalizer._workspace_vault()
    stored = next(
        (s for s in vault.list_secrets(workspace_id) if s.name == secret_name(row.id)), None
    )
    if stored is None:
        return None
    with (session_factory or finalizer.create_session_factory())() as session:
        refuse_other_github_server(session, workspace_id, repo)
    try:
        data = json.loads(vault.get_secret(workspace_id, stored.id))
        creds = GitLabCredentials(
            token=str(data["token"]), project_id=row.repo_id, base_url=str(data["base_url"])
        )
    except (KeyError, TypeError, ValueError):  # expired or malformed: unusable, never echoed
        return None
    return GitLabCodeHost(
        creds, transport=transport or gitlab_transport(), git_address=gitlab_git_address
    )


CODE_HOSTS: dict[str, HostFactory] = {
    RepoProvider.GITHUB.value: _github,
    RepoProvider.GITLAB.value: _gitlab,
}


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
    row = _connection(session_factory, workspace_id, repo)
    return RepoProvider(row.provider if row else RepoProvider.GITHUB).value


def run_code_host(
    workspace_id: uuid.UUID,
    repo: str,
    *,
    run_id: uuid.UUID | None = None,
    session_factory: SessionFactory | None = None,
    transport: httpx.BaseTransport | None = None,
) -> CodeHost | None:
    """The code host for ``repo`` with ``workspace_id``'s credentials, or ``None``.

    Raises :class:`CodeHostUnsupported` when the connection's provider has none,
    or its repository is on another GitHub server than the deployment's.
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
