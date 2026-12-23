"""The support tables in ``docs/integrations/byok-and-boards.md`` say what the code does (#385)."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from scf_api.routers.pm import _PM_SECRET, _SIGNATURE_HEADERS
from scf_api.schemas.pm import LABEL_TRIGGER_PROVIDERS
from scf_api.services.pm_service import ENTERED_SECRET_PROVIDERS, HANDSHAKE_PROVIDERS
from scf_api.services.repositories import SUPPORTED
from scf_contracts.pm import AdapterContext, PMProvider
from scf_db.models.enums import RepoProvider
from scf_integrations.pm.generic.adapter import GenericAdapter
from scf_integrations.pm.registry import build_adapter
from scf_integrations.pm.transport import FixturePMTransport
from scf_worker.code_hosts import CODE_HOSTS

DOC = Path(__file__).parents[3] / "docs/integrations/byok-and-boards.md"


def _table(heading: str) -> dict[str, dict[str, str]]:
    """The rows of the table under ``heading``, by identifier."""
    section = DOC.read_text().split(f"### {heading}\n", 1)[1].split("\n### ", 1)[0]
    lines = [line for line in section.splitlines() if line.startswith("|")]
    head, _, *rows = [[cell.strip() for cell in line.strip("|").split("|")] for line in lines]
    return {row[1].strip("`"): dict(zip(head, row, strict=True)) for row in rows}


def _adapter(provider: PMProvider) -> Any:
    """The adapter for a connection as the API stores it, or its class if that isn't enough."""
    ctx = AdapterContext(
        connection_id=uuid4(),
        workspace_id=uuid4(),
        provider=provider,
        external_project_key="acme/widgets",
        external_project_id="1",
        external_base_url="https://board.example.com",
    )
    try:
        return build_adapter(provider, FixturePMTransport([]), ctx)
    except ValidationError:
        return GenericAdapter


def _webhook(name: str) -> str:
    provider = PMProvider(name)
    if provider not in _SIGNATURE_HEADERS:
        return "no"
    parts = ["handshake"] if name in HANDSHAKE_PROVIDERS else []
    if name in ENTERED_SECRET_PROVIDERS:
        parts.append("its own secret")
    elif _SIGNATURE_HEADERS[provider] == _PM_SECRET:
        parts.append("SCF's secret in a header")
    return ", ".join(parts) or "SCF's secret"


def test_the_tracker_table_is_what_the_adapters_do() -> None:
    rows = _table("What each tracker supports")
    assert set(rows) == {provider.value for provider in PMProvider}
    labelled = {provider.value for provider in LABEL_TRIGGER_PROVIDERS}
    for name, row in rows.items():
        adapter = _adapter(PMProvider(name))
        parts = {
            "comment": "comment_external",
            "status": "transition_external",
            "link": "link_pull_request",
        }
        written = [part for part, method in parts.items() if hasattr(adapter, method)]
        assert row["Connect"] == ("API only" if adapter is GenericAdapter else "yes"), name
        assert row["Webhook events"] == _webhook(name), name
        assert row["Label starts a run"] == ("yes" if name in labelled else "no"), name
        assert row["Run write-back"] == (", ".join(written) or "no"), name
        assert row["Polling"] == ("yes" if adapter.supports_changed_since else "no"), name


def test_the_code_host_table_is_what_the_code_hosts_do() -> None:
    rows = _table("What each code host supports")
    assert set(rows) == {provider.value for provider in RepoProvider}
    connected = {provider.value for provider in SUPPORTED}
    for name, row in rows.items():
        works = "yes" if name in CODE_HOSTS else "no"
        assert row["Clone, push, pull request"] == row["CI verdict"] == works, name
        assert (row["Connect"] == "yes") == (name in connected), name
