"""What every code host shares: the refusal for a provider with none, and git auth."""

from __future__ import annotations

import base64

from scf_integrations.errors import IntegrationError


class CodeHostUnsupported(IntegrationError):
    """The repository connection's provider has no code host: the run cannot reach it."""

    def __init__(self, provider: str) -> None:
        self.provider = provider
        super().__init__(f"no code host for provider {provider!r}: the run cannot reach it")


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
