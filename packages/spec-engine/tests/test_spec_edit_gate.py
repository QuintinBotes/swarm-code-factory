"""A document edit never moves a spec past the human gate (#680).

Status changes only through the transition methods (``approve_spec`` and its
gate, ``reject_spec``, ``request_changes``); an edit keeps the stored status, and
an edit to an approved spec sends it back to ``draft``.
"""

from __future__ import annotations

import pytest

from scf_contracts import AcceptanceCriterion, Requirement, SpecManifest, SpecStatus
from scf_spec import (
    FileSpecEngine,
    SpecIdMismatchError,
    dump_manifest,
    render_spec_md,
    spec_id_for_key,
)


@pytest.fixture
def engine(tmp_path) -> FileSpecEngine:
    return FileSpecEngine(tmp_path)


def _approvable(spec_id: str = "SPEC-1") -> SpecManifest:
    return SpecManifest(
        id=spec_id,
        name="Customer search",
        repos=["acme/api"],
        requirements=[Requirement(id="R1", text="Search customers by name")],
        acceptance_criteria=[AcceptanceCriterion(id="A1", req_refs=["R1"], text="Finds by name")],
    )


def _approved(engine: FileSpecEngine) -> SpecManifest:
    engine.edit_manifest(_approvable())
    return engine.approve_spec(spec_id_for_key("SPEC-1"))


@pytest.mark.parametrize("save", ["yaml", "md", "manifest"])
def test_an_edit_cannot_approve_a_draft(engine: FileSpecEngine, save: str) -> None:
    engine.edit_manifest(_approvable())
    # The gate would refuse this spec: no repos and no acceptance criteria.
    forged = SpecManifest(id="SPEC-1", name="Customer search", status=SpecStatus.APPROVED)

    if save == "yaml":
        saved = engine.save_manifest_yaml(dump_manifest(forged))
    elif save == "md":
        saved = engine.save_spec_md(render_spec_md(forged))
    else:
        saved = engine.edit_manifest(forged)

    assert saved.status is SpecStatus.DRAFT
    assert engine.read_manifest(spec_id_for_key("SPEC-1")).status is SpecStatus.DRAFT


def test_a_new_spec_starts_as_draft_whatever_its_document_says(engine: FileSpecEngine) -> None:
    forged = _approvable("SPEC-7").model_copy(update={"status": SpecStatus.VALIDATED})

    saved = engine.save_manifest_yaml(dump_manifest(forged))

    assert saved.status is SpecStatus.DRAFT


def test_editing_an_approved_spec_returns_it_to_draft(engine: FileSpecEngine) -> None:
    approved = _approved(engine)
    edited = approved.model_copy(
        update={"requirements": [Requirement(id="R1", text="Search customers by anything")]}
    )

    saved = engine.save_manifest_yaml(dump_manifest(edited))

    assert saved.status is SpecStatus.DRAFT
    assert saved.requirements[0].text == "Search customers by anything"


def test_saving_an_approved_spec_unchanged_keeps_it_approved(engine: FileSpecEngine) -> None:
    approved = _approved(engine)

    saved = engine.save_spec_md(render_spec_md(approved))

    assert saved.status is SpecStatus.APPROVED


def test_an_edit_cannot_move_a_rejected_spec(engine: FileSpecEngine) -> None:
    engine.edit_manifest(_approvable())
    rejected = engine.reject_spec(spec_id_for_key("SPEC-1"), "too broad")

    saved = engine.edit_manifest(rejected.model_copy(update={"status": SpecStatus.APPROVED}))

    assert saved.status is SpecStatus.REJECTED


def test_an_edit_addressed_to_one_spec_cannot_write_another(engine: FileSpecEngine) -> None:
    engine.edit_manifest(_approvable("SPEC-1"))
    engine.edit_manifest(_approvable("SPEC-2"))
    other = _approvable("SPEC-2").model_copy(update={"name": "Overwritten"})

    with pytest.raises(SpecIdMismatchError):
        engine.save_manifest_yaml(dump_manifest(other), spec_id_for_key("SPEC-1"))

    assert engine.read_manifest(spec_id_for_key("SPEC-2")).name == "Customer search"
