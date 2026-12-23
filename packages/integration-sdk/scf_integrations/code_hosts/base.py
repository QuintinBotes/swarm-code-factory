"""What every code host shares: the refusal for a provider with none, and git auth."""

from __future__ import annotations

import base64

from scf_integrations.errors import IntegrationError


class CodeHostUnsupported(IntegrationError):
    """The repository connection's provider has no code host: the run cannot reach it."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(f"no code host for provider {provider!r}: the run cannot reach it")


class RepositoryOnOtherServer(CodeHostUnsupported):
    """The repository is on another GitHub server than the one the deployment's runs use."""

    def __init__(self, repo: str, host: str, server: str) -> None:
        self.provider = "github"
        IntegrationError.__init__(
            self,
            f"repository {repo!r} is registered on {host}, but runs use the GitHub server "
            f"{server}, which SCF_GITHUB_API_URL names. Change SCF_GITHUB_API_URL on the API "
            f"and the workers, or register the repository on {server} instead.",
        )


class RepositoryOnTwoHosts(RepositoryOnOtherServer):
    """GitLab and another server both have a repository of this name: a run can't tell which."""

    def __init__(self, repo: str, hosts: list[str]) -> None:
        self.provider = "gitlab"
        IntegrationError.__init__(
            self,
            f"repository {repo!r} is registered on {' and '.join(hosts)}, and a run names it "
            "by its path alone. Deactivate all but one of them.",
        )


def token_git_env(username: str, token: str) -> dict[str, str]:
    """git configuration sending ``username:token`` as basic auth, through env alone.

    Never argv and never a remote URL, so no process listing or log shows the token.
    """
    basic = base64.b64encode(f"{username}:{token}".encode()).decode()
    return {
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": f"AUTHORIZATION: basic {basic}",
    }


__all__ = ["CodeHostUnsupported", "token_git_env"]
