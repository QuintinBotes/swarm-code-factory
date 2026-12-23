"""Repository connections a workspace works on, stored in ``repository_connection`` (#372).

Registering a GitHub repository asks the workspace's own GitHub App (#186, stored in
its vault) which installation can see the repository, and the repository's id and
default branch through a token narrowed to it. Neither id ever comes from the caller.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Iterable

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from scf_api.auth.vault import SecretNotFoundError, SecretVault
from scf_api.schemas.repositories import RepositoryCreate, RepositoryPatch
from scf_api.security.ssrf import SsrfBlockedError, assert_safe_url
from scf_api.settings import get_settings
from scf_contracts.enums import RepoProvider
from scf_db.models.connections import RepositoryConnection
from scf_db.models.enums import RepoProvider as DbRepoProvider
from scf_db.models.profiles import PolicyProfile
from scf_integrations.errors import GitHubError
from scf_integrations.github_auth import (
    API_VERSION,
    WORKSPACE_SECRET_NAME,
    InstallationTokenProvider,
    build_app_jwt,
    load_private_key,
)

#: Providers with a code host SCF can reach today (GitLab follows with its code host).
SUPPORTED = frozenset({RepoProvider.GITHUB})
#: A GitHub ``owner/name``: the only path ever put into a GitHub API URL. Bounded and
#: checked with ``re.fullmatch`` in place, which CodeQL accepts as an SSRF guard.
_GITHUB_PATH = r"[A-Za-z0-9-]{1,39}/(?!\.{1,2}\Z)[A-Za-z0-9_.-]{1,100}"


#: Why a workspace has no GitHub App to act with, and how to give it one.
NO_APP = "the workspace has no GitHub App; set one with PUT /integration/github/app-credentials"


class RepositoryRefused(ValueError):
    """The repository cannot be registered as asked (422)."""


class RepositoryExists(ValueError):
    """The workspace already registered this provider, host and path (409)."""


class RepositoryNotFound(LookupError):
    """No such connection in the caller's workspace (404)."""


def _github_api(host: str) -> str:
    if host == "github.com":
        return "https://api.github.com"
    base = f"https://{host}/api/v3"
    settings = get_settings()
    try:
        assert_safe_url(
            base, allow_private=settings.ssrf_allow_private, allowlist=settings.outbound_allowlist
        )
    except SsrfBlockedError:
        raise RepositoryRefused(f"host {host} is not a public address") from None
    return base


def _unseen(client: httpx.Client, jwt: str, host: str, path: str) -> str:
    """Why the App cannot see ``path``, naming where a person fixes it (#682)."""
    owner, name = path.split("/")
    listed = client.get(
        "/app/installations", params={"per_page": 100}, headers={"Authorization": f"Bearer {jwt}"}
    )
    # shortcut: reads the first 100 installations; page through them if an App has more.
    found = next(
        (
            i
            for i in (listed.json() if listed.status_code < 400 else [])
            if str((i.get("account") or {}).get("login", "")).lower() == owner.lower()
        ),
        None,
    )
    if found is None:
        return (
            f"the workspace's GitHub App cannot see {path} on {host}: it is not installed on "
            f"{owner}. Install the App on {owner} with access to {name}, then register again"
        )
    settings = (
        f"organizations/{owner}/settings/installations/{found['id']}"
        if (found.get("account") or {}).get("type") == "Organization"
        else f"settings/installations/{found['id']}"
    )
    return (
        f"the workspace's GitHub App cannot see {path} on {host}: its installation on {owner} "
        f"does not include {name}. Add {name} under Repository access at "
        f"https://{host}/{settings}, then register again"
    )


def workspace_app(vault: SecretVault, workspace_id: uuid.UUID) -> tuple[str, str, str] | None:
    """``(source, app id, private key)`` of the GitHub App the workspace's runs use (#599).

    The workspace's own (source ``workspace``); failing that, only in development, the
    process-wide ``SCF_GITHUB_*`` App (source ``environment``), as the worker's
    ``workspace_credentials`` does. ``None`` when there is neither; raises
    (``KeyError``, ``ValueError``, ``GitHubError`` ...) when the one found is unusable.
    """
    stored = next(
        (s for s in vault.list_secrets(workspace_id) if s.name == WORKSPACE_SECRET_NAME), None
    )
    if stored is not None:
        data = json.loads(vault.get_secret(workspace_id, stored.id))
        return "workspace", str(data["app_id"]), str(data["private_key_pem"])
    settings = get_settings()
    if settings.environment == "development" and settings.github_app_id:
        key = load_private_key(settings.github_app_private_key_path)
        return "environment", settings.github_app_id, key
    return None


def lookup_github(
    vault: SecretVault,
    workspace_id: uuid.UUID,
    host: str,
    path: str,
    *,
    transport: httpx.BaseTransport | None = None,
) -> tuple[str, str, str]:
    """``(installation id, repository id, default branch)`` as the workspace's App sees them."""
    if not re.fullmatch(_GITHUB_PATH, path):
        raise RepositoryRefused("a GitHub repository path is owner/name")
    try:
        app = workspace_app(vault, workspace_id)
    except (SecretNotFoundError, KeyError, TypeError, ValueError, GitHubError):
        raise RepositoryRefused("the workspace's GitHub App credentials are unusable") from None
    if app is None:
        raise RepositoryRefused(NO_APP)
    _source, app_id, key = app
    api = _github_api(host)
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": API_VERSION}
    with httpx.Client(base_url=api, transport=transport, headers=headers, timeout=10.0) as client:
        jwt = build_app_jwt(app_id, key)
        found = client.get(
            f"/repos/{path}/installation", headers={"Authorization": f"Bearer {jwt}"}
        )
        if found.status_code == 404:
            raise RepositoryRefused(_unseen(client, jwt, host, path))
        if found.status_code >= 400:
            raise GitHubError("installation lookup rejected", status_code=found.status_code)
        installation_id = str(found.json()["id"])
        tokens = InstallationTokenProvider(
            app_id=app_id,
            private_key_pem=key,
            installation_id=installation_id,
            base_url=api,
            transport=transport,
            repositories=[path.split("/")[1]],
            permissions={"metadata": "read"},
        )
        try:
            token = tokens.token()
        finally:
            tokens.close()
        repo = client.get(f"/repos/{path}", headers={"Authorization": f"Bearer {token}"})
        if repo.status_code >= 400:
            raise GitHubError("repository lookup rejected", status_code=repo.status_code)
        body = repo.json()
    return installation_id, str(body["id"]), str(body.get("default_branch") or "main")


def create_repository(
    session: Session,
    vault: SecretVault,
    workspace_id: uuid.UUID,
    body: RepositoryCreate,
    *,
    transport: httpx.BaseTransport | None = None,
) -> RepositoryConnection:
    if body.provider not in SUPPORTED:
        raise RepositoryRefused(f"provider {body.provider.value!r} has no code host yet")
    provider = DbRepoProvider(body.provider.value)
    taken = select(RepositoryConnection.id).where(
        RepositoryConnection.workspace_id == workspace_id,
        RepositoryConnection.provider == provider,
        RepositoryConnection.host == body.host,
        RepositoryConnection.name == body.path,
    )
    if session.scalar(taken) is not None:
        raise RepositoryExists(f"{body.host}/{body.path} is already registered")
    installation_id, repo_id, default_branch = lookup_github(
        vault, workspace_id, body.host, body.path, transport=transport
    )
    row = RepositoryConnection(
        workspace_id=workspace_id,
        provider=provider,
        host=body.host,
        name=body.path,
        repo_id=repo_id,
        installation_id=installation_id,
        default_branch=body.default_branch or default_branch,
    )
    session.add(row)
    try:
        session.commit()
    except IntegrityError:  # registered concurrently
        session.rollback()
        raise RepositoryExists(f"{body.host}/{body.path} is already registered") from None
    return row


def list_repositories(session: Session, workspace_id: uuid.UUID) -> list[RepositoryConnection]:
    return list(
        session.scalars(
            select(RepositoryConnection)
            .where(RepositoryConnection.workspace_id == workspace_id)
            .order_by(RepositoryConnection.created_at)
        )
    )


def find_repository(
    session: Session, workspace_id: uuid.UUID, connection_id: uuid.UUID, *, active: bool = False
) -> RepositoryConnection:
    """The workspace's connection, or ``RepositoryNotFound`` (also for an inactive one
    when ``active``); another workspace's is indistinguishable from none."""
    row = session.get(RepositoryConnection, connection_id)
    if row is None or row.workspace_id != workspace_id or (active and not row.is_active):
        raise RepositoryNotFound("repository connection")
    return row


def workspace_documents_allowed(
    session: Session, workspace_id: uuid.UUID, repos: Iterable[str]
) -> bool:
    """Whether a run on ``repos`` may read documents that belong to the whole workspace.

    Every repository must have opted in. One that is not connected has not, and neither has
    a run without a repository.
    """

    def opted_in(repo: str) -> bool:
        connections = session.scalars(
            select(RepositoryConnection).where(
                RepositoryConnection.workspace_id == workspace_id,
                RepositoryConnection.is_active.is_(True),
                (RepositoryConnection.repo_id == repo) | (RepositoryConnection.name == repo),
            )
        ).all()  # the same name can be connected on two hosts
        return bool(connections) and all(c.workspace_documents for c in connections)

    wanted = set(repos)
    return bool(wanted) and all(opted_in(repo) for repo in wanted)


def update_repository(
    session: Session, workspace_id: uuid.UUID, connection_id: uuid.UUID, patch: RepositoryPatch
) -> RepositoryConnection:
    row = find_repository(session, workspace_id, connection_id)
    if patch.default_branch is not None:
        row.default_branch = patch.default_branch
    if patch.is_active is not None:
        row.is_active = patch.is_active
    if patch.workspace_documents is not None:
        row.config = {**(row.config or {}), "workspace_documents": patch.workspace_documents}
    if "policy_profile_id" in patch.model_fields_set:
        profile = patch.policy_profile_id
        if profile is not None:
            owner = session.scalar(
                select(PolicyProfile.workspace_id).where(PolicyProfile.id == profile)
            )
            if owner != workspace_id:
                raise RepositoryNotFound("policy profile")
        row.policy_profile_id = profile
    session.commit()
    return row
