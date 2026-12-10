"""Connect a GitLab project as a code host (#376).

The access token is checked against the project before anything is stored, and it
lands only in the workspace vault (with the instance's base URL), never in a column
or a response. The connection row keeps the project's numeric id as ``repo_id``.
"""

from __future__ import annotations

import json
import re
import uuid

import httpx
from sqlalchemy.orm import Session

from scf_api.auth.vault import SecretVault
from scf_api.security.ssrf import SsrfBlockedError, assert_safe_url
from scf_api.settings import get_settings
from scf_contracts.enums import APIKeyKind
from scf_db.models.connections import RepositoryConnection
from scf_db.models.enums import RepoProvider
from scf_integrations.code_hosts.gitlab import (
    DEFAULT_BASE_URL,
    GitLabError,
    lookup_project,
    secret_name,
)

#: ``group/project``: the run's mirror path is two segments (no nested groups yet).
_PATH = re.compile(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}")


class GitLabRefused(ValueError):
    """The project cannot be connected as asked (422)."""


def connect_gitlab(
    session: Session,
    vault: SecretVault,
    workspace_id: uuid.UUID,
    *,
    path: str,
    token: str,
    base_url: str = DEFAULT_BASE_URL,
    default_branch: str | None = None,
    transport: httpx.BaseTransport | None = None,
) -> RepositoryConnection:
    """Store ``path`` as the workspace's GitLab connection once ``token`` can read it."""
    if not _PATH.fullmatch(path) or ".." in path.split("/"):
        raise GitLabRefused("a GitLab project path is group/project")
    base_url = base_url.rstrip("/")
    if not base_url.startswith("https://"):
        raise GitLabRefused("the GitLab base URL must be https")
    settings = get_settings()
    try:
        assert_safe_url(
            base_url,
            allow_private=settings.ssrf_allow_private,
            allowlist=settings.outbound_allowlist,
        )
    except SsrfBlockedError:
        raise GitLabRefused(f"{base_url} is not a public address") from None
    try:
        project_id, branch = lookup_project(base_url, token, path, transport=transport)
    except GitLabError as exc:
        if exc.status_code in (401, 403, 404):
            raise GitLabRefused(f"the token cannot read {path} on {base_url}") from None
        raise
    row = RepositoryConnection(
        workspace_id=workspace_id,
        provider=RepoProvider.GITLAB,
        name=path,
        repo_id=project_id,
        default_branch=default_branch or branch,
    )
    session.add(row)
    session.flush()
    vault.put_secret(
        workspace_id=workspace_id,
        name=secret_name(row.id),
        secret=json.dumps({"base_url": base_url, "token": token}),
        kind=APIKeyKind.INTEGRATION_TOKEN,
        provider="gitlab",
    )
    session.commit()
    return row


__all__ = ["GitLabRefused", "connect_gitlab"]
