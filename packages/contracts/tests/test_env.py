"""``scf_contracts.env``: ``SCF_*`` names with the old ``FORGE_*`` names as fallbacks (#595)."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from scf_contracts import env as scf_env

LOGGER = "scf_contracts.env"


@pytest.fixture(autouse=True)
def _fresh_warnings() -> Iterator[None]:
    scf_env._warned.clear()
    yield
    scf_env._warned.clear()


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == LOGGER]


def test_names_maps_either_prefix_to_both() -> None:
    assert scf_env.names("SCF_RUN_TOKEN") == ("SCF_RUN_TOKEN", "FORGE_RUN_TOKEN")
    assert scf_env.names("FORGE_RUN_TOKEN") == ("SCF_RUN_TOKEN", "FORGE_RUN_TOKEN")
    # Not ours: a name another tool reads keeps its own spelling.
    assert scf_env.names("TERVIN_FORGE_TOKEN") == ("TERVIN_FORGE_TOKEN", None)
    assert scf_env.names("PATH") == ("PATH", None)


def test_aliases_lists_each_name_under_both_prefixes() -> None:
    assert scf_env.aliases(["FORGE_SECRET_KEY", "PATH"]) == {
        "SCF_SECRET_KEY",
        "FORGE_SECRET_KEY",
        "PATH",
    }


def test_the_new_name_is_read_first_and_silently(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert scf_env.getenv("SCF_X", environ={"SCF_X": "new"}) == "new"
    assert scf_env.getenv("FORGE_X", environ={"SCF_X": "new"}) == "new"
    assert _warnings(caplog) == []


def test_the_old_name_is_a_fallback_that_warns_once_without_the_value(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    environ = {"FORGE_X": "s3cret-value"}
    assert scf_env.getenv("SCF_X", environ=environ) == "s3cret-value"
    assert scf_env.getenv("SCF_X", environ=environ) == "s3cret-value"
    assert _warnings(caplog) == [
        f"FORGE_X is deprecated, set SCF_X (removed in {scf_env.REMOVED_IN})"
    ]
    assert "s3cret-value" not in caplog.text


def test_different_values_under_both_names_refuse_and_name_the_variable() -> None:
    with pytest.raises(scf_env.EnvConflictError, match="SCF_X and FORGE_X") as err:
        scf_env.getenv("SCF_X", environ={"SCF_X": "value-new", "FORGE_X": "value-old"})
    assert "value-" not in str(err.value)


def test_the_same_value_under_both_names_is_fine(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING)
    assert scf_env.getenv("SCF_X", environ={"SCF_X": "a", "FORGE_X": "a"}) == "a"
    assert _warnings(caplog) == []


def test_unset_under_both_names_is_the_default() -> None:
    assert scf_env.getenv("SCF_X", environ={}) is None
    assert scf_env.getenv("SCF_X", "d", environ={}) == "d"
    # An empty value is a value, not "unset".
    assert scf_env.getenv("SCF_X", "d", environ={"FORGE_X": ""}) == ""


def test_os_environ_is_the_default_source(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SCF_ENV_HELPER_PROBE", raising=False)
    monkeypatch.setenv("FORGE_ENV_HELPER_PROBE", "1")
    assert scf_env.getenv("SCF_ENV_HELPER_PROBE") == "1"


def test_environ_resolves_every_pair_and_checks_the_whole_environment(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    resolved = scf_env.environ({"FORGE_A": "1", "SCF_B": "2", "PATH": "/bin"})
    assert resolved == {
        "FORGE_A": "1",
        "SCF_A": "1",
        "SCF_B": "2",
        "FORGE_B": "2",
        "PATH": "/bin",
    }
    assert _warnings(caplog) == [
        f"FORGE_A is deprecated, set SCF_A (removed in {scf_env.REMOVED_IN})"
    ]
    with pytest.raises(scf_env.EnvConflictError, match="SCF_C and FORGE_C"):
        scf_env.environ({"FORGE_A": "1", "SCF_C": "x", "FORGE_C": "y"})


def test_lookup_takes_any_by_name_source() -> None:
    files = {"FORGE_SECRET_KEY": "mounted"}
    assert scf_env.lookup(files.get, "SCF_SECRET_KEY") == "mounted"
