"""When two names, or two things, are one (spec §3.5, #765)."""

from __future__ import annotations

import json
import uuid

import pytest
from conftest import WS, FakeClock, FakeModelClient
from sqlalchemy import select

from scf_db.models.world import WorldCheck
from scf_knowledge.embeddings import DeterministicEmbeddingClient
from scf_world import (
    ClassDef,
    ConflictError,
    ProposalData,
    ProposalStatus,
    SourceKind,
    StatementInput,
    WorldModelService,
    WorldValidationError,
    names_match,
    strip_suffixes,
    types_compatible,
)
from scf_world.duplicates import (
    DUPLICATES_ACTOR,
    Answer,
    Pair,
    PairReplyError,
    Thing,
    build_pair_request,
    changed_things,
    mark_compared,
    pairs_to_ask,
    parse_pair_reply,
    past_decisions,
    record_answers,
    save_vectors,
)
from scf_world.identity import initials, normalise_name, other_names

PERSON = "user:a"

CLASSES = {
    "thing": ClassDef(key="thing", label="Thing"),
    "org": ClassDef(key="org", label="Organisation", parent_keys=("thing",)),
    "company": ClassDef(key="company", label="Company", parent_keys=("org",)),
    "person": ClassDef(key="person", label="Person", parent_keys=("thing",)),
    "project": ClassDef(key="project", label="Project", disjoint_with=("person",)),
    "software_project": ClassDef(
        key="software_project", label="Software project", parent_keys=("project",)
    ),
}


def test_normalise_name() -> None:
    assert normalise_name("  Acme   Corp. ") == "acme corp"
    assert normalise_name("ACME") == "acme"


@pytest.mark.parametrize(
    "suffix",
    ["Inc", "Ltd", "LLC", "GmbH", "Corp", "Corporation", "Company", "Co", "plc", "AG", "SA", "BV"],
)
def test_strip_suffixes(suffix: str) -> None:
    assert strip_suffixes(f"Acme {suffix}") == "acme"
    assert strip_suffixes(f"Acme, {suffix}.") == "acme"


def test_strip_suffixes_repeated_and_sole_token() -> None:
    assert strip_suffixes("Acme Corp Inc") == "acme"
    assert strip_suffixes("INC") == "inc"  # a lone suffix token is kept


def test_names_match() -> None:
    assert names_match("Acme", "acme")
    assert names_match("Acme Inc", "ACME")
    assert names_match("Acme", "Acme GmbH")
    assert not names_match("Acme", "Acme Widgets")
    assert not names_match("", "Acme")
    assert not names_match("Acme", "")


def test_types_compatible() -> None:
    assert types_compatible(None, "org", CLASSES)
    assert types_compatible("org", None, CLASSES)
    assert types_compatible("org", "org", CLASSES)
    assert types_compatible("company", "org", CLASSES)  # descendant
    assert types_compatible("org", "company", CLASSES)  # ancestor
    assert types_compatible("company", "thing", CLASSES)  # grand-ancestor
    assert not types_compatible("org", "person", CLASSES)  # unrelated
    assert not types_compatible("person", "project", CLASSES)  # disjoint
    assert not types_compatible("person", "software_project", CLASSES)  # via ancestor


def test_initials() -> None:
    assert initials("International Business Machines") == {"ibm"}
    assert initials("Bank of England") == {"boe", "be"}
    assert "nh" in initials("Northwind Health Ltd")
    assert initials("Acme") == set()


@pytest.mark.parametrize(
    ("text", "name", "found"),
    [
        ("Acme, also known as Zeta Works, is in Berlin.", "Acme", ["Zeta Works"]),
        (
            "Globex was formerly known as \u201cInitech Systems\u201d.",
            "Globex",
            ["Initech Systems"],
        ),
        ("Globex (formerly Initech) moved.", "Globex", ["Initech"]),
        ("Globex a.k.a. Gx Labs makes it.", "Globex", ["Gx Labs"]),
        ("Northwind Health Ltd (NWH) hired.", "Northwind Health", ["NWH"]),
        ("Bank of England (BoE)", "Bank of England", ["BoE"]),
        # Not a name of it.
        ("Acme (UK) sells it.", "Acme", []),
        ("Jane Doe, formerly CEO, left.", "Jane Doe", []),
        ("Jane Doe, formerly Head of Sales, left.", "Jane Doe", []),
        ("Acme, formerly of Berlin, moved.", "Acme", []),
        ("Acme formerly sold Zeta.", "Acme", []),
        ("Acme Widgets, also known as Zeta, moved.", "Acme", []),
        ("Acme, also known as ACME, moved.", "Acme", []),
    ],
)
def test_a_text_says_what_else_a_thing_is_called(text: str, name: str, found: list[str]) -> None:
    assert other_names(text, name) == found


# --- what a document says (#765) ----------------------------------------- #


def _read(service: WorldModelService, text: str, *subjects: str, ref: str = "a.md") -> None:
    """Read a document that says ``text``, one statement about each of ``subjects``."""
    reply = {
        "statements": [
            {
                "quote": text,
                "subject": subject,
                "phrase": "is in",
                "value": "Berlin",
                "object_kind": "value",
            }
            for subject in subjects
        ]
    }
    WorldModelService(
        service.repository, clock=service._clock, model_client=FakeModelClient([json.dumps(reply)])
    ).ingest(WS, source_ref=ref, title=ref, text=text, actor="u")


def _waiting(service: WorldModelService) -> list[ProposalData]:
    return service.list_proposals(WS, status=ProposalStatus.PROPOSED, kinds=["merge"])


def test_a_name_that_nothing_else_has_is_added_with_its_quote(service: WorldModelService) -> None:
    text = "Acme, formerly known as Zeta Works, is in Berlin."
    _read(service, text, "Acme")
    [acme] = service.repository.list_entities(WS)
    [name] = [f for f in service.query_facts(WS, subject=acme.id) if f.value == "Zeta Works"]
    assert name.predicate_key == "known_as"
    assert [quote.quote for quote in service.evidence_for(WS, [name.id])[name.id]] == [text]
    assert _waiting(service) == []
    # So the next text that uses it is about the same thing.
    _read(service, "Zeta Works is in Berlin.", "Zeta Works", ref="b.md")
    assert len(service.repository.list_entities(WS)) == 1


def test_a_name_that_another_thing_has_suggests_a_merge(service: WorldModelService) -> None:
    _read(service, "Zeta Works is in Berlin.", "Zeta Works")
    text = "Acme, also known as Zeta Works, is in Berlin."
    _read(service, text, "Acme", ref="b.md")
    acme, zeta = sorted(service.repository.list_entities(WS), key=lambda thing: thing.label)
    [proposal] = _waiting(service)
    assert {proposal.payload["survivor_id"], proposal.payload["merged_id"]} == {
        str(zeta.id),
        str(acme.id),
    }
    assert proposal.proposer == DUPLICATES_ACTOR
    assert proposal.fact_id is not None
    quotes = service.evidence_for(WS, [proposal.fact_id])[proposal.fact_id]
    assert [quote.quote for quote in quotes] == [text]
    names = service._names_by_entity(WS, now=service._now())
    assert "Zeta Works" not in names[acme.id]
    _read(service, text, "Acme", ref="c.md")
    assert len(_waiting(service)) == 1, "said once is enough"


# --- comparing things (#765) --------------------------------------------- #


def _state(
    service: WorldModelService, subject: str, phrase: str, value: str, kind: str | None = None
) -> uuid.UUID:
    return service.assert_input(
        WS,
        StatementInput(phrase=phrase, subject_name=subject, subject_type=kind, value=value),
        source_kind=SourceKind.PERSON,
        actor=PERSON,
    ).fact.subject_id


def _compare(service: WorldModelService, *, embedded: bool = True) -> list[Pair]:
    """What the job finds before it asks a model; the things then count as compared."""
    embedder = DeterministicEmbeddingClient(1536)
    things = changed_things(service, WS, embedded=embedded)
    vectors = embedder.embed([thing.text for thing in things]) if embedded else None
    save_vectors(service, WS, things, vectors)
    pairs = pairs_to_ask(service, WS, things)
    mark_compared(service, WS, things)
    return pairs


def _found(pairs: list[Pair]) -> set[tuple[frozenset[str], str]]:
    return {(frozenset({pair.one.label, pair.other.label}), pair.found_by) for pair in pairs}


def test_likely_duplicates_are_found_by_names_and_by_meaning(service: WorldModelService) -> None:
    _state(service, "International Business Machines", "makes", "mainframes")
    _state(service, "IBM", "sells", "consulting")
    _state(service, "Rocket Launch Programme", "is led by", "the propulsion team in Kiruna")
    _state(service, "Launch Programme", "is led by", "the propulsion team in Kiruna")
    _state(service, "Canteen", "opens at", "noon")
    names = (frozenset({"IBM", "International Business Machines"}), "names")
    facts = (frozenset({"Rocket Launch Programme", "Launch Programme"}), "facts")
    assert _found(_compare(service, embedded=False)) == {names}
    # Once there is an embedder, those compared by name only are compared again.
    assert _found(_compare(service)) == {names, facts}
    assert _compare(service) == [], "nothing has changed since"
    _state(service, "Canteen", "is in", "building 4")
    assert [thing.label for thing in changed_things(service, WS, embedded=True)] == ["Canteen"]


def test_things_that_cannot_merge_are_never_a_pair(service: WorldModelService) -> None:
    service.create_class(WS, key="person", label="Person")
    service.create_class(WS, key="project", label="Project", disjoint_with=("person",))
    _state(service, "Grace Hopper", "is in", "Oslo", "person")
    _state(service, "GH", "is in", "Oslo", "project")
    assert _compare(service) == []


def _named_after_all(service: WorldModelService) -> uuid.UUID:
    """A thing a document only described, into which a person merged the one that is NH."""
    vendor = service.repository.insert_entity(
        WS, label="the vendor", described=True, described_in="a.md", now=service._now()
    )
    named = _state(service, "NH", "is in", "Oslo")
    service.merge_entities(WS, survivor_id=vendor.id, merged_id=named, actor=PERSON)
    return vendor.id


def test_a_described_thing_that_got_a_name_is_compared_by_it(service: WorldModelService) -> None:
    vendor = _named_after_all(service)
    other = _state(service, "Northwind Health", "is in", "Oslo")
    [pair] = _compare(service)
    assert ({pair.one.id, pair.other.id}, pair.found_by) == ({vendor, other}, "names")
    assert record_answers(service, WS, [Answer(pair, "same", "x")], embedded=True) == 1


def test_a_text_may_name_a_thing_that_was_only_described(service: WorldModelService) -> None:
    vendor = _named_after_all(service)
    _read(service, "Northwind Health is in Berlin.", "Northwind Health")
    _read(service, "NH, formerly Northwind Health, is in Berlin.", "NH", ref="b.md")
    [proposal] = _waiting(service)
    assert str(vendor) in (proposal.payload["survivor_id"], proposal.payload["merged_id"])


def _pair(service: WorldModelService) -> Pair:
    """Two things that share initials, compared."""
    _state(service, "Northwind Health", "is in", "Oslo")
    _state(service, "NH", "is in", "Oslo")
    [pair] = _compare(service)
    return pair


def test_only_a_person_merges_and_they_can_undo_it(service: WorldModelService) -> None:
    pair = _pair(service)
    record_answers(service, WS, [Answer(pair, "same", "Same initials and place.")], embedded=True)
    assert service.repository.list_merges(WS, as_of=service._now()) == []
    [proposal] = _waiting(service)
    assert (proposal.rationale, proposal.payload["found_by"]) == (
        "Same initials and place.",
        "names",
    )
    service.decide_proposal(WS, proposal.id, decider=PERSON, accept=True)
    [merge] = service.repository.list_merges(WS, as_of=service._now())
    assert {merge.survivor_id, merge.merged_id} == {pair.one.id, pair.other.id}
    assert merge.actor == PERSON
    service.revert_merge(WS, merge.id, actor=PERSON)
    assert _compare(service) == [], "undoing it says they differ"


@pytest.mark.parametrize("said", ["different", "rejected"])
def test_a_judged_pair_returns_only_with_three_new_facts(
    service: WorldModelService, clock: FakeClock, said: str
) -> None:
    pair = _pair(service)
    if said == "different":
        assert record_answers(service, WS, [Answer(pair, "different", "x")], embedded=True) == 0
        assert _waiting(service) == []
    else:
        record_answers(service, WS, [Answer(pair, "unsure", "x")], embedded=True)
        [proposal] = _waiting(service)
        with pytest.raises(WorldValidationError, match="reason"):
            service.decide_proposal(WS, proposal.id, decider=PERSON, accept=False)
        service.decide_proposal(WS, proposal.id, decider=PERSON, accept=False, reason="A clinic.")
        check = service.session.scalars(select(WorldCheck).where(WorldCheck.kind == "pair")).one()
        assert (check.verdict, check.decided_by) == ("different", PERSON)
    for number, returns in ((1, False), (2, False), (3, True)):
        clock.tick(days=1)
        _state(service, "NH", "has a ward", f"ward {number}")
        assert bool(_compare(service)) is returns, number
    record_answers(service, WS, [Answer(pair, "same", "New wards.")], embedded=True)
    assert [proposal.rationale for proposal in _waiting(service)] == ["New wards."]


def test_a_pair_that_became_one_or_unmergeable_is_not_forced(service: WorldModelService) -> None:
    pair = _pair(service)
    record_answers(service, WS, [Answer(pair, "same", "x")], embedded=True)
    [proposal] = _waiting(service)
    service.create_class(WS, key="person", label="Person")
    service.create_class(WS, key="project", label="Project", disjoint_with=("person",))
    service.change_entity(WS, pair.one.id, type_key="person", actor=PERSON)
    service.change_entity(WS, pair.other.id, type_key="project", actor=PERSON)
    with pytest.raises(ConflictError, match="disjoint"):
        service.decide_proposal(WS, proposal.id, decider=PERSON, accept=True)
    service.change_entity(WS, pair.other.id, type_key="person", actor=PERSON)
    service.merge_entities(
        WS, survivor_id=pair.other.id, merged_id=pair.one.id, actor=PERSON, reason="By hand."
    )
    service.decide_proposal(WS, proposal.id, decider=PERSON, accept=True)
    assert len(service.repository.list_merges(WS, as_of=service._now())) == 1


def test_the_model_gets_both_sets_of_facts_and_the_likest_decisions(
    service: WorldModelService,
) -> None:
    pair = _pair(service)
    record_answers(service, WS, [Answer(pair, "unsure", "x")], embedded=True)
    [proposal] = _waiting(service)
    service.decide_proposal(
        WS, proposal.id, decider=PERSON, accept=False, reason="NH is the canteen."
    )
    things = {name: _state(service, name, "is in", "Rome") for name in ("Globex Lab", "GL")}
    asked = [found for found in _compare(service) if found.one.id in things.values()]
    past = past_decisions(service, WS, asked)
    assert [(item.same, item.reason) for item in past] == [(False, "NH is the canteen.")]
    request = build_pair_request(asked, past, model="m")
    said = request.messages[0].content
    for words in ("Globex Lab is in Rome", "GL is in Rome", "NH is the canteen."):
        assert words in said
    assert request.tools is None or request.tools == []


def test_a_reply_that_leaves_a_pair_out_is_unsure_about_it() -> None:
    one, other = (Thing(uuid.uuid4(), name, None) for name in ("A", "B"))
    pairs = [Pair(one, other, "names"), Pair(other, one, "names")]
    reply = json.dumps({"answers": [{"n": 2, "verdict": "different", "why": "No."}, {"n": 9}]})
    assert [answer.verdict for answer in parse_pair_reply(reply, pairs)] == ["unsure", "different"]
    with pytest.raises(PairReplyError):
        parse_pair_reply("They look alike.", pairs)
