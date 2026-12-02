"""Production refuses in-memory stores at load (#366, ADR-0007).

Every store seam defaults to ``memory`` and ``spec_root`` to the relative path
``specs`` so the unit suite stays Postgres-free. In production that default loses
boards, approvals, audit, API keys and vault secrets on restart, so a production
process that leaves one unset fails at boot, naming each offending setting.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from scf_api.settings import DURABLE_STORE_BACKENDS, Settings

DURABLE = {name: "redis" if name == "realtime_backend" else "db" for name in DURABLE_STORE_BACKENDS}


def test_production_with_every_store_durable_loads() -> None:
    settings = Settings(environment="production", spec_root="/srv/forge/specs", **DURABLE)

    assert settings.board_backend == "db"


@pytest.mark.parametrize("name", DURABLE_STORE_BACKENDS)
def test_production_refuses_an_in_memory_store(name: str) -> None:
    values = {**DURABLE, name: "memory"}

    with pytest.raises(ValidationError, match=f"FORGE_{name.upper()}=memory"):
        Settings(environment="production", spec_root="/srv/forge/specs", **values)


def test_production_refuses_a_relative_spec_root() -> None:
    with pytest.raises(ValidationError, match="FORGE_SPEC_ROOT=specs"):
        Settings(environment="production", **DURABLE)


def test_the_refusal_names_every_offending_setting() -> None:
    with pytest.raises(ValidationError) as caught:
        Settings(environment="production")

    message = str(caught.value)
    for name in DURABLE_STORE_BACKENDS:
        assert f"FORGE_{name.upper()}=memory" in message
    assert "FORGE_SPEC_ROOT=specs" in message


def test_production_from_the_environment_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORGE_ENVIRONMENT", "production")

    with pytest.raises(ValidationError, match="FORGE_BOARD_BACKEND=memory"):
        Settings()


@pytest.mark.parametrize("environment", ["development", "test"])
def test_other_environments_keep_the_in_memory_defaults(environment: str) -> None:
    settings = Settings(environment=environment)

    assert all(getattr(settings, name) == "memory" for name in DURABLE_STORE_BACKENDS)
    assert settings.spec_root == "specs"
