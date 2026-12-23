"""Run finalizer: push the run branch and open its PR (spec G §4).

Runs after the agent loop, outside the sandbox, never as an agent tool
(ADR-0014). The GitHub App mints an installation token for this one call,
narrowed to the run's repository with ``contents:write`` and
``pull_requests:write`` only (ADR-0008), from the credentials of the run's own
workspace (#186), and each token issued is audited. The token reaches git through
environment configuration, never through command-line arguments, and repository
hooks are disabled. Opening a PR never merges it: the ``pr`` approval gate and a
human decide that.
"""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_contracts import CodeHost, PullRequest, PullRequestRequest
from scf_contracts.audit import AuditEvent
from scf_db.audit.writer import SqlAuditWriter
from scf_db.models import RepositoryConnection
from scf_db.session import create_session_factory
from scf_integrations.code_hosts.github import (
    GitHubAppCredentials,
    GitHubCodeHost,
    unreachable_repository,
)
from scf_integrations.code_hosts.github import git_env as github_git_env
from scf_integrations.errors import GitHubError
from scf_integrations.github_auth import WORKSPACE_SECRET_NAME, InstallationTokenProvider

#: The only permissions a run token carries.
RUN_TOKEN_PERMISSIONS: dict[str, str] = {"contents": "write", "pull_requests": "write"}

Pusher = Callable[[Path, str, str, str], None]
SessionFactory = Callable[[], Session]

#: An installation id becomes a URL path segment, so it is digits and nothing else.
_INSTALLATION_ID = re.compile(r"[0-9]{1,20}")


def _workspace_vault() -> Any:
    """The workspace secret vault the API writes (``SCF_SECRET_BACKEND``)."""
    from scf_api.auth.service import get_auth_service

    return get_auth_service().vault


def _development() -> bool:
    from scf_api.settings import get_settings

    return get_settings().environment == "development"


def _at_deployment_github(credentials: GitHubAppCredentials) -> GitHubAppCredentials:
    """``credentials`` for the GitHub server the deployment names (``SCF_GITHUB_API_URL``).

    Only the operator's setting picks the server, never anything a workspace stored.
    """
    from scf_api.security.ssrf import SsrfBlockedError, assert_safe_url
    from scf_api.settings import get_settings

    settings = get_settings()
    api = settings.github_api_url.rstrip("/")
    if api == credentials.api_base_url:
        return credentials
    try:
        assert_safe_url(
            api, allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
        )
    except SsrfBlockedError as exc:
        raise GitHubError(f"SCF_GITHUB_API_URL cannot be used: {exc}") from None
    return credentials.at_server(api)


def workspace_credentials(
    workspace_id: uuid.UUID,
    repo_full_name: str | None = None,
    *,
    session_factory: SessionFactory | None = None,
) -> GitHubAppCredentials | None:
    """``workspace_id``'s GitHub App credentials from its vault, or ``None`` (#186).

    The installation is the one the workspace's active connection of
    ``repo_full_name`` names, else the stored one. Only development falls back to
    the process-wide ``SCF_GITHUB_*`` variables; anywhere else a workspace that
    stored no credentials has none. Either way the GitHub server is the deployment's.
    ``None`` too for a repository on GitLab: one of its name on GitHub is another one.
    """
    from scf_api.services.repositories import on_gitlab

    def _on_gitlab(repo: str) -> bool:
        with (session_factory or create_session_factory())() as session:
            return on_gitlab(session, workspace_id, repo)

    vault = _workspace_vault()
    stored = next(
        (s for s in vault.list_secrets(workspace_id) if s.name == WORKSPACE_SECRET_NAME), None
    )
    if stored is None:
        fallback = GitHubAppCredentials.from_env() if _development() else None
        if fallback is None or (repo_full_name and _on_gitlab(repo_full_name)):
            return None
        return _at_deployment_github(fallback)
    try:
        data = json.loads(vault.get_secret(workspace_id, stored.id))
        app_id, key = str(data["app_id"]), str(data["private_key_pem"])
    except (KeyError, TypeError, ValueError):  # expired or malformed: unusable, never echoed
        return None
    installation = None
    if repo_full_name:
        if _on_gitlab(repo_full_name):
            return None
        with (session_factory or create_session_factory())() as session:
            installation = session.scalar(
                select(RepositoryConnection.installation_id)
                .where(
                    RepositoryConnection.workspace_id == workspace_id,
                    RepositoryConnection.is_active.is_(True),
                    RepositoryConnection.installation_id.is_not(None),
                    (RepositoryConnection.repo_id == repo_full_name)
                    | (RepositoryConnection.name == repo_full_name),
                )
                .limit(1)
            )
    installation = str(installation or data.get("installation_id") or "")
    if not _INSTALLATION_ID.fullmatch(installation):
        return None
    return _at_deployment_github(
        GitHubAppCredentials(app_id=app_id, installation_id=installation, private_key_pem=key)
    )


def mint_token(
    credentials: GitHubAppCredentials,
    repo_full_name: str,
    permissions: dict[str, str],
    *,
    workspace_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
    transport: httpx.BaseTransport | None = None,
    session_factory: SessionFactory | None = None,
) -> str:
    """A token for ``repo_full_name`` alone with ``permissions``, audited before use.

    Every call mints afresh and keeps no cache, so no other run or workspace ever
    reuses the token. The audit record names the workspace, run, repository,
    permissions and expiry; never the token, the App JWT or the key.
    """
    _, _, name = repo_full_name.partition("/")
    provider = InstallationTokenProvider(
        app_id=credentials.app_id,
        private_key_pem=credentials.private_key_pem,
        installation_id=credentials.installation_id,
        base_url=credentials.api_base_url,
        transport=transport,
        repositories=[name],
        permissions=permissions,
    )
    try:
        token = provider.token()
        expires_at = datetime.fromtimestamp(provider.expires_at, UTC).isoformat()
    except GitHubError as exc:
        named = unreachable_repository(
            exc, credentials.installation_id, repo_full_name, credentials.git_base_url
        )
        if named is None:
            raise
        raise named from exc
    finally:
        provider.close()
    with (session_factory or create_session_factory())() as session:
        SqlAuditWriter(session).emit(
            AuditEvent(
                workspace_id=workspace_id,
                action="github.token_issued",
                actor_type="system",
                target_type="repository",
                details={
                    "run_id": str(run_id) if run_id else None,
                    "repository": repo_full_name,
                    "installation_id": credentials.installation_id,
                    "permissions": dict(permissions),
                    "expires_at": expires_at,
                },
            )
        )
        session.commit()
    return token


def github_code_host(
    credentials: GitHubAppCredentials,
    *,
    workspace_id: uuid.UUID,
    run_id: uuid.UUID | None = None,
    session_factory: SessionFactory | None = None,
    transport: httpx.BaseTransport | None = None,
) -> GitHubCodeHost:
    """GitHub as ``workspace_id``'s code host: every token from :func:`mint_token`."""
    mint = functools.partial(
        mint_token,
        credentials,
        workspace_id=workspace_id,
        run_id=run_id,
        transport=transport,
        session_factory=session_factory,
    )
    return GitHubCodeHost(credentials, mint=mint, transport=transport)


def git_push(
    repo_path: Path,
    branch: str,
    remote_url: str,
    token: str,
    *,
    git_env: Callable[[str], dict[str, str]] = github_git_env,
) -> None:
    """Push ``branch`` to ``remote_url``, giving git ``token`` through env config only.

    ``git_env`` is the code host's; a direct caller without a host pushes to GitHub.
    """
    env = {**os.environ, **git_env(token)}
    subprocess.run(
        [
            "git",
            "-c",
            "core.hooksPath=/dev/null",
            "push",
            "--no-verify",
            remote_url,
            f"refs/heads/{branch}:refs/heads/{branch}",
        ],
        cwd=repo_path,
        env=env,
        check=True,
        capture_output=True,
    )


def push_branch(
    *,
    repo_path: Path,
    branch: str,
    repo_full_name: str,
    workspace_id: uuid.UUID,
    credentials: GitHubAppCredentials | None = None,
    host: CodeHost | None = None,
    run_id: uuid.UUID | None = None,
    session_factory: SessionFactory | None = None,
    transport: httpx.BaseTransport | None = None,
    push: Pusher | None = None,
) -> None:
    """Push the run branch and open no pull request (#638): ``contents:write`` only.

    ``host`` is the repository's code host, else GitHub with ``credentials``.
    """
    if host is None:
        if credentials is None:
            raise ValueError("push_branch needs a code host or GitHub App credentials")
        host = github_code_host(
            credentials,
            workspace_id=workspace_id,
            run_id=run_id,
            session_factory=session_factory,
            transport=transport,
        )
    token = host.token(repo_full_name, {"contents": "write"})
    pusher = push or functools.partial(git_push, git_env=host.git_env)
    pusher(repo_path, branch, host.git_remote(repo_full_name), token)


def push_and_open_pr(
    *,
    repo_path: Path,
    branch: str,
    repo_full_name: str,
    base_branch: str,
    title: str,
    body: str,
    workspace_id: uuid.UUID,
    credentials: GitHubAppCredentials | None = None,
    host: CodeHost | None = None,
    run_id: uuid.UUID | None = None,
    session_factory: SessionFactory | None = None,
    transport: httpx.BaseTransport | None = None,
    push: Pusher | None = None,
    reuse_existing: bool = False,
    reply: str | None = None,
    draft: bool = False,
) -> PullRequest:
    """Push the run branch and open a PR with a token scoped to this repository.

    The repository's code host does the work: ``host``, else GitHub with
    ``credentials``. ``reuse_existing`` first looks up a pull request for the branch
    and returns it instead of opening a second one, so a retried caller opens exactly
    one. ``reply`` is then posted on the pull request as a comment (#387). ``draft``
    opens it as a draft, which a line marks ready later (#181).
    """
    owner, _, name = repo_full_name.partition("/")
    if not owner or not name:
        raise ValueError(f"repo must be 'owner/name', got {repo_full_name!r}")
    if host is None:
        if credentials is None:
            raise ValueError("push_and_open_pr needs a code host or GitHub App credentials")
        host = github_code_host(
            credentials,
            workspace_id=workspace_id,
            run_id=run_id,
            session_factory=session_factory,
            transport=transport,
        )
    token = host.token(repo_full_name, RUN_TOKEN_PERMISSIONS)
    pusher = push or functools.partial(git_push, git_env=host.git_env)
    pusher(repo_path, branch, host.git_remote(repo_full_name), token)
    existing = host.find_pr(repo_full_name, branch, token=token) if reuse_existing else None
    pr = existing or host.open_pr(
        PullRequestRequest(
            repo=repo_full_name, title=title, body=body, head=branch, base=base_branch, draft=draft
        ),
        token=token,
    )
    if reply and pr.number is not None:
        host.comment_pr(repo_full_name, pr.number, reply, token=token)
    return pr


__all__ = [
    "RUN_TOKEN_PERMISSIONS",
    "GitHubAppCredentials",
    "git_push",
    "github_code_host",
    "mint_token",
    "push_and_open_pr",
    "push_branch",
    "workspace_credentials",
]
