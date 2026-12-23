"""Code hosts: every repository host a governed run reaches, behind one interface (#375).

Each implementation satisfies :class:`scf_contracts.CodeHost`. The worker's
registry picks one by the repository connection's provider and refuses a provider
with none (:class:`CodeHostUnsupported`).
"""

from __future__ import annotations

from scf_integrations.code_hosts.base import (
    CodeHostUnsupported,
    RepositoryOnOtherServer,
    RepositoryOnTwoHosts,
    token_git_env,
)
from scf_integrations.code_hosts.github import GitHubAppCredentials, GitHubCodeHost

__all__ = [
    "CodeHostUnsupported",
    "GitHubAppCredentials",
    "GitHubCodeHost",
    "RepositoryOnOtherServer",
    "RepositoryOnTwoHosts",
    "token_git_env",
]
