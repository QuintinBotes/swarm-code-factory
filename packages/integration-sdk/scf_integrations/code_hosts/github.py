"""GitHub as a code host (#375): the workspace's App and the REST client.

Tokens come from ``mint``, which the worker binds to its audited, one-repository
minting (#186), so token scoping and the audit record stay with this host.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import httpx

from scf_contracts import PullRequest, PullRequestRequest
from scf_contracts import env as scf_env
from scf_integrations.code_hosts.base import token_git_env
from scf_integrations.errors import GitHubError
from scf_integrations.github import DEFAULT_BASE_URL, GitHubClient


def git_base_url(api_url: str) -> str:
    """Where the server at ``api_url`` hosts its git repositories.

    GitHub Enterprise Server serves its API at ``<host>/api/v3``, github.com at
    ``api.<host>``.
    """
    git = api_url.removesuffix("/api/v3")
    return git if git != api_url else api_url.replace("://api.", "://", 1)


@dataclass(frozen=True, repr=False)
class GitHubAppCredentials:
    app_id: str
    installation_id: str
    private_key_pem: str
    api_base_url: str = DEFAULT_BASE_URL
    git_base_url: str = "https://github.com"

    def __repr__(self) -> str:  # never print the key
        return f"GitHubAppCredentials(app={self.app_id!r}, installation={self.installation_id!r})"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> GitHubAppCredentials | None:
        """Credentials from the ``SCF_GITHUB_*`` variables, or ``None`` when unset."""
        e = scf_env.environ(env)
        app_id = e.get("SCF_GITHUB_APP_ID")
        installation_id = e.get("SCF_GITHUB_INSTALLATION_ID")
        key_path = e.get("SCF_GITHUB_APP_PRIVATE_KEY_PATH")
        if not (app_id and installation_id and key_path and Path(key_path).is_file()):
            return None
        return cls(
            app_id=app_id,
            installation_id=installation_id,
            private_key_pem=Path(key_path).read_text(),
        )

    def at_server(self, api_url: str) -> GitHubAppCredentials:
        """The same App on the server at ``api_url``, which also hosts its git repositories."""
        return replace(self, api_base_url=api_url, git_base_url=git_base_url(api_url))


#: Completed conclusions that do not fail CI; any other (failure, cancelled,
#: timed_out, action_required, stale, startup_failure) does.
_CI_PASSING = frozenset({"success", "neutral", "skipped"})


def _ci_outcome(run: dict[str, Any]) -> str:
    if run.get("status") != "completed":
        return "pending"
    return "passed" if run.get("conclusion") in _CI_PASSING else "failed"


def check_runs_verdict(runs: list[dict[str, Any]]) -> tuple[bool, str, list[dict[str, Any]]]:
    """Green only when there are check runs and every one completed and passed.

    Each check run is also returned as read, for the merge-phase attestation (#394).
    """
    checks = [
        {"name": r.get("name"), "conclusion": r.get("conclusion"), "outcome": _ci_outcome(r)}
        for r in runs
    ]
    if not runs:
        return False, "ci_no_check_runs", checks
    pending = sorted(str(r.get("name")) for r in runs if r.get("status") != "completed")
    if pending:  # read once per approval: gates/pr/sync re-reads it later
        return False, f"ci_pending: {', '.join(pending)}", checks
    failed = sorted(str(r.get("name")) for r in runs if r.get("conclusion") not in _CI_PASSING)
    if failed:
        return False, f"ci_failed: {', '.join(failed)}", checks
    return True, "ci_green", checks


def unreachable_repository(
    exc: GitHubError, installation_id: str, repo_full_name: str, web_url: str
) -> GitHubError | None:
    """``exc`` with the fix named when GitHub refused an installation token (#638).

    GitHub answers 404 for an installation that is gone and 422 for a repository the
    installation cannot see. Any other failure gives ``None``: raise it as it is.
    """
    if exc.status_code not in (404, 422):
        return None
    owner = repo_full_name.partition("/")[0]
    said = str(exc).removeprefix(f"GitHub API error {exc.status_code}: ").rstrip(".")
    return GitHubError(
        f"{said}. The workspace's GitHub App installation {installation_id} cannot reach "
        f"{repo_full_name}. Add the repository to the installation at "
        f"{web_url}/settings/installations/{installation_id} (for an "
        f"organisation: {web_url}/organizations/{owner}/settings/installations/"
        f"{installation_id}), or store the credentials of an installation that can see it.",
        status_code=exc.status_code,
    )


def git_env(token: str) -> dict[str, str]:
    """An installation token as git credentials (GitHub's documented user name)."""
    return token_git_env("x-access-token", token)


#: ``(repo, permissions) -> token``: one repository, those permissions, audited.
Minter = Callable[[str, dict[str, str]], str]


@dataclass(frozen=True)
class GitHubCodeHost:
    credentials: GitHubAppCredentials
    mint: Minter
    transport: httpx.BaseTransport | None = None

    def token(self, repo: str, permissions: Mapping[str, str]) -> str:
        return self.mint(repo, dict(permissions))

    def git_remote(self, repo: str) -> str:
        return f"{self.credentials.git_base_url}/{repo}.git"

    def git_env(self, token: str) -> dict[str, str]:
        return git_env(token)

    @contextmanager
    def _client(self, token: str) -> Iterator[GitHubClient]:
        with GitHubClient(
            token=token, base_url=self.credentials.api_base_url, transport=self.transport
        ) as client:
            yield client

    def find_pr(self, repo: str, head: str, *, token: str) -> PullRequest | None:
        with self._client(token) as client:
            return client.find_pr_for_head(repo, head)

    def open_pr(self, request: PullRequestRequest, *, token: str) -> PullRequest:
        with self._client(token) as client:
            return client.open_pr(request)

    def comment_pr(self, repo: str, number: int, body: str, *, token: str) -> None:
        with self._client(token) as client:
            client.create_issue_comment(repo, number, body)

    def update_pr(self, repo: str, number: int, body: str, *, token: str) -> None:
        with self._client(token) as client:
            client.update_pr_body(repo, number, body)

    def ci_verdict(
        self, repo: str, ref: str, *, token: str
    ) -> tuple[bool, str, list[dict[str, Any]]]:
        with self._client(token) as client:
            return check_runs_verdict(client.check_runs_for_ref(repo, ref))

    def close_pr(self, repo: str, number: int, *, token: str) -> None:
        with self._client(token) as client:
            client.close_pr(PullRequest(repo=repo, number=number))

    def delete_branch(self, repo: str, branch: str, *, token: str) -> None:
        with self._client(token) as client:
            client.delete_branch(repo, branch)


__all__ = [
    "GitHubAppCredentials",
    "GitHubCodeHost",
    "Minter",
    "check_runs_verdict",
    "git_base_url",
    "git_env",
    "unreachable_repository",
]
