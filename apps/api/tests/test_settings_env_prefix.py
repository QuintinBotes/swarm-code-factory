"""Settings read ``SCF_X``, with ``FORGE_X`` as a deprecated fallback for one release (#595).

Every field can be set under both names; a process given only the old names starts
and logs one deprecation line per name; both names with different values refuse to
start, naming the variable; the same value under both starts.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from scf_api.auth.providers import EnvSecretProvider, FileSecretProvider
from scf_api.main import create_app
from scf_api.settings import Settings
from scf_contracts import env as scf_env

FIELDS = sorted(Settings.model_fields)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No project variable from the shell or CI leaks in; warnings count from zero."""
    for name in list(os.environ):
        if name.startswith((scf_env.NEW_PREFIX, scf_env.OLD_PREFIX)):
            monkeypatch.delenv(name)
    scf_env._warned.clear()
    yield
    scf_env._warned.clear()


def _env_value(name: str) -> str:
    """A valid value for the field, as an environment variable spells it."""
    field = Settings.model_fields[name]
    default: Any = field.default
    if default is None:
        annotation = str(field.annotation)
        for kind, sample in (("bool", "true"), ("int", "1"), ("float", "1.5")):
            if kind in annotation:
                return sample
        return "set-by-test"
    if isinstance(default, bool):
        return str(default).lower()
    if isinstance(default, (list, dict)):
        return json.dumps(default)
    return str(default)


def _deprecations(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == scf_env.__name__]


def test_the_field_list_is_not_empty() -> None:
    assert len(FIELDS) > 50


@pytest.mark.parametrize("prefix", [scf_env.NEW_PREFIX, scf_env.OLD_PREFIX])
@pytest.mark.parametrize("field", FIELDS)
def test_every_field_can_be_set_under_both_prefixes(
    monkeypatch: pytest.MonkeyPatch, field: str, prefix: str
) -> None:
    monkeypatch.setenv(prefix + field.upper(), _env_value(field))
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert field in settings.model_fields_set


def test_the_new_name_wins_silently(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("SCF_RATELIMIT_RPM", "7")
    assert Settings(_env_file=None).ratelimit_rpm == 7  # type: ignore[call-arg]
    assert _deprecations(caplog) == []


def test_only_old_names_start_and_log_one_line_per_name(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("FORGE_RATELIMIT_RPM", "7")
    monkeypatch.setenv("FORGE_DOCS_ENABLED", "false")
    monkeypatch.setenv("FORGE_SECRET_KEY", "an-old-name-secret-value-0123456789")
    settings = Settings(_env_file=None)  # type: ignore[call-arg]
    assert (settings.ratelimit_rpm, settings.docs_enabled) == (7, False)
    with TestClient(create_app(settings)) as client:
        assert client.get("/health").status_code == 200
    Settings(_env_file=None)  # type: ignore[call-arg]

    lines = _deprecations(caplog)
    release = scf_env.REMOVED_IN
    assert sorted(lines) == [
        f"FORGE_DOCS_ENABLED is deprecated, set SCF_DOCS_ENABLED (removed in {release})",
        f"FORGE_RATELIMIT_RPM is deprecated, set SCF_RATELIMIT_RPM (removed in {release})",
        f"FORGE_SECRET_KEY is deprecated, set SCF_SECRET_KEY (removed in {release})",
    ]
    assert "an-old-name-secret-value" not in caplog.text


def test_different_values_under_both_names_refuse_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SCF_RATELIMIT_RPM", "7")
    monkeypatch.setenv("FORGE_RATELIMIT_RPM", "8")
    with pytest.raises(scf_env.EnvConflictError, match="SCF_RATELIMIT_RPM and FORGE_RATELIMIT_RPM"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_a_conflict_in_any_project_variable_refuses_to_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not only settings fields: the whole environment is checked when settings load."""
    monkeypatch.setenv("SCF_SANDBOX_KIND", "container")
    monkeypatch.setenv("FORGE_SANDBOX_KIND", "gvisor")
    with pytest.raises(scf_env.EnvConflictError, match="SCF_SANDBOX_KIND"):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_the_same_value_under_both_names_starts(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.WARNING)
    monkeypatch.setenv("SCF_RATELIMIT_RPM", "7")
    monkeypatch.setenv("FORGE_RATELIMIT_RPM", "7")
    assert Settings(_env_file=None).ratelimit_rpm == 7  # type: ignore[call-arg]
    assert _deprecations(caplog) == []


def test_an_env_file_is_read_under_both_prefixes(tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("FORGE_RATELIMIT_RPM=7\nSCF_RATELIMIT_BURST=9\n", encoding="utf-8")
    settings = Settings(_env_file=env_file)  # type: ignore[call-arg]
    assert (settings.ratelimit_rpm, settings.ratelimit_burst) == (7, 9)
    env_file.write_text("FORGE_RATELIMIT_RPM=7\nSCF_RATELIMIT_RPM=8\n", encoding="utf-8")
    with pytest.raises(scf_env.EnvConflictError, match="SCF_RATELIMIT_RPM"):
        Settings(_env_file=env_file)  # type: ignore[call-arg]


def test_secrets_resolve_under_either_name(tmp_path: Path) -> None:
    """Env, ``<NAME>_FILE`` and mounted-file secrets fall back to the old name too."""
    (tmp_path / "FORGE_SECRET_KEY").write_text("mounted\n", encoding="utf-8")
    assert FileSecretProvider(tmp_path).get("SCF_SECRET_KEY") == "mounted"
    old_env = {"FORGE_SECRET_KEY_FILE": str(tmp_path / "FORGE_SECRET_KEY")}
    assert EnvSecretProvider(old_env).get("SCF_SECRET_KEY") == "mounted"
    assert EnvSecretProvider({"SCF_SECRET_KEY": "new"}).get("FORGE_SECRET_KEY") == "new"
    conflict = EnvSecretProvider({"SCF_SECRET_KEY": "a", "FORGE_SECRET_KEY": "b"})
    with pytest.raises(scf_env.EnvConflictError, match="SCF_SECRET_KEY"):
        conflict.get("SCF_SECRET_KEY")
