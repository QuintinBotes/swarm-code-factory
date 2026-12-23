"""The header value that carries a connection's token, for every tracker, in one place (#1083).

Each rule is the provider's own: an OAuth access token is always a ``Bearer`` token, and an
API token that a person made is sent the way that provider asks for.
"""

from __future__ import annotations

from scf_contracts.pm import PMProvider
from scf_integrations.pm.jira.auth import basic_auth_header, bearer_header

#: These want a person's API token bare. ``generic`` sends what the admin entered.
_BARE_API_TOKEN = frozenset(
    {PMProvider.linear, PMProvider.monday, PMProvider.clickup, PMProvider.generic}
)


def token_header(
    provider: PMProvider, auth_type: str, token: str, *, email: str = "", api_key: str = ""
) -> str:
    """The header's value for ``token``; ``email`` is for Jira and ``api_key`` for Trello."""
    if auth_type == "api_token":
        if provider is PMProvider.jira:
            return basic_auth_header(email, token)
        if provider is PMProvider.trello:
            # A connection from before the key had a field holds the whole value as its token.
            return (
                f'OAuth oauth_consumer_key="{api_key}", oauth_token="{token}"' if api_key else token
            )
        if provider in _BARE_API_TOKEN:
            return token
    return bearer_header(token)


__all__ = ["token_header"]
