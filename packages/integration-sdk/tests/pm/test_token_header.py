"""Every tracker gets its token the way its documentation asks for it (#1083)."""

from __future__ import annotations

import base64

import pytest

from scf_contracts.pm import PMProvider
from scf_integrations.pm.auth import token_header

API_TOKEN = {
    PMProvider.jira: "Basic " + base64.b64encode(b"me@example.com:tok").decode(),
    PMProvider.linear: "tok",
    PMProvider.asana: "Bearer tok",
    PMProvider.monday: "tok",
    PMProvider.github_projects: "Bearer tok",
    PMProvider.github_issues: "Bearer tok",
    PMProvider.clickup: "tok",
    PMProvider.trello: 'OAuth oauth_consumer_key="k3y", oauth_token="tok"',
    PMProvider.gitlab: "Bearer tok",
    PMProvider.generic: "tok",
}


@pytest.mark.parametrize("provider", list(PMProvider))
def test_each_provider_gets_its_own_header(provider: PMProvider) -> None:
    extra = {"email": "me@example.com", "api_key": "k3y"}
    assert token_header(provider, "api_token", "tok", **extra) == API_TOKEN[provider]
    assert token_header(provider, "oauth", "tok", **extra) == "Bearer tok"
