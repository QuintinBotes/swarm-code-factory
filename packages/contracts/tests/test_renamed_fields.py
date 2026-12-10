"""Renamed fields are emitted under their scf_* name and still read under the name they
had before, until 0.2.0 (#595)."""

from __future__ import annotations

import uuid

import pytest

from scf_contracts import legacy_names
from scf_contracts.enums import Direction
from scf_contracts.legacy_names import adopt_renamed_keys
from scf_contracts.pm import SyncOutcome


@pytest.fixture(autouse=True)
def _fresh_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(legacy_names, "_warned", set())


def test_an_old_key_is_read_as_the_new_one_and_logged(caplog: pytest.LogCaptureFixture) -> None:
    assert adopt_renamed_keys(
        {"forge_version": "1.0", "x": 1}, {"forge_version": "scf_version"}
    ) == {
        "scf_version": "1.0",
        "x": 1,
    }
    assert "the forge_version field is deprecated, use scf_version" in caplog.text


def test_the_new_key_wins() -> None:
    data = {"forge_version": "old", "scf_version": "new"}
    assert adopt_renamed_keys(data, {"forge_version": "scf_version"}) == {"scf_version": "new"}


def test_data_without_an_old_key_is_passed_through() -> None:
    data = {"scf_version": "new"}
    assert adopt_renamed_keys(data, {"forge_version": "scf_version"}) is data
    assert adopt_renamed_keys("not a dict", {"forge_version": "scf_version"}) == "not a dict"


def test_a_sync_outcome_from_before_the_rename_reads_and_dumps_the_new_name() -> None:
    task = uuid.uuid4()
    outcome = SyncOutcome.model_validate(
        {"direction": Direction.OUT, "forge_task_id": str(task), "action": "created"}
    )
    assert outcome.scf_task_id == task
    dumped = outcome.model_dump()
    assert dumped["scf_task_id"] == task and "forge_task_id" not in dumped
