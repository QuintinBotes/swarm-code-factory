"""SCF accepts easy suggestions by itself, while people agree with it (#767)."""

from __future__ import annotations

import uuid

import pytest
from conftest import WS, FakeClock, people_decided
from sqlalchemy import select

from scf_db.models.audit import AuditLog
from scf_db.models.world import WorldProposal
from scf_world import (
    KNOWN_AS_KEY,
    ConflictError,
    FactData,
    ProposalStatus,
    RelationKind,
    SourceKind,
    StatementInput,
    WorldModelService,
    WorldValidationError,
)
from scf_world import auto_accept as auto
from scf_world.linking import LINK_ACTOR, undo_link
from scf_world.opinions import Opinion, Question, agreement, next_question, record_opinion


@pytest.fixture(autouse=True)
def none_sampled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auto, "is_sampled", lambda _: False)


@pytest.fixture
def world(service: WorldModelService) -> WorldModelService:
    service.create_relation(
        WS,
        key="based_in",
        label="based in",
        kind=RelationKind.STATE,
        range_class="value",
        functional=True,
    )
    service.session.commit()
    return service


def _switch_on(world: WorldModelService, clock: FakeClock, kind: str = "fact") -> None:
    people_decided(world.session, WS, *[True] * 80, kind=kind, at=clock.now)
    auto.set_auto_accept(world, WS, kind, True, actor="user:admin")
    world.session.commit()


def _suggest(world: WorldModelService, value: str, key: str | None = None) -> uuid.UUID:
    said = StatementInput(phrase="based in", subject_name="Acme", value=value, predicate_key=key)
    kind = SourceKind.AGENT
    return world.create_proposal(WS, said, proposer_kind=kind, proposer="agent-7").id


def _judge(world: WorldModelService, verdict: str = "accept", confidence: float = 0.9) -> bool:
    """The opinion on the oldest suggestion without one, and what comes of it."""
    question = next_question(world, WS)
    assert question is not None
    said = Opinion(verdict, confidence)  # type: ignore[arg-type]
    accepted = record_opinion(world, WS, question, said, model="m") and auto.accept_if_easy(
        world, WS, question
    )
    world.session.commit()
    return accepted


def _facts(world: WorldModelService) -> list[FactData]:
    """But for that a thing has its own name."""
    return [fact for fact in world.query_facts(WS) if fact.predicate_key != KNOWN_AS_KEY]


def _state(world: WorldModelService, kind: str = "fact") -> auto.AutoAccept:
    return next(s for s in auto.auto_accept(world, WS) if s.measured.kind == kind)


def test_it_is_off_until_switched_on_which_needs_the_bar(
    world: WorldModelService, clock: FakeClock
) -> None:
    _suggest(world, "Berlin")
    assert not _judge(world)
    assert [s.enabled for s in auto.auto_accept(world, WS)] == [False, False]
    with pytest.raises(ConflictError, match="no such decision"):
        auto.set_auto_accept(world, WS, "fact", True, actor="user:admin")
    people_decided(world.session, WS, *[True] * 72, at=clock.now)
    with pytest.raises(ConflictError, match=r"72 of 72, which is at least 94\.9%"):
        auto.set_auto_accept(world, WS, "fact", True, actor="user:admin")
    people_decided(world.session, WS, True, at=clock.now)
    auto.set_auto_accept(world, WS, "fact", True, actor="user:admin")
    assert [s.enabled for s in auto.auto_accept(world, WS)] == [True, False], "one kind at a time"
    for kind in ("merge", "vocabulary", "withdraw", "other"):
        with pytest.raises(WorldValidationError, match="a person always decides"):
            auto.set_auto_accept(world, WS, kind, True, actor="user:admin")


def test_an_easy_one_is_accepted_marked_and_not_counted_as_a_persons(
    world: WorldModelService, clock: FakeClock
) -> None:
    _switch_on(world, clock)
    before = agreement(world, WS)
    easy = _suggest(world, "Berlin")
    assert _judge(world)

    done = world.get_proposal(WS, easy)
    assert (done.status, done.decided_by) == (ProposalStatus.ACCEPTED, auto.DECIDER)
    assert done.gate["automatic"] == {
        "n": 80,
        "agreed": 80,
        "bound": pytest.approx(0.954, abs=1e-3),
    }
    [fact] = _facts(world)
    assert (fact.value, fact.proposal_id) == ("Berlin", easy)
    assert agreement(world, WS) == before
    assert world.list_proposals(WS, automatic=True) == [done]
    [entry] = world.session.scalars(select(AuditLog))
    assert (entry.action, entry.actor_label) == ("world.proposal_decided", auto.DECIDER)
    assert "Berlin" not in str(entry.details)

    # Nor is it an example of how people decide, for the gate or for the model.
    world.retract(WS, fact.id, actor="user:a")
    again = world.get_proposal(WS, _suggest(world, "Berlin"))
    _, precedents = world.gate_inputs(WS, again)
    assert [p.human for p in precedents] == [False]
    question = next_question(world, WS)
    assert question is not None and question.past == ()


@pytest.mark.parametrize(("verdict", "confidence"), [("accept", 0.8), ("reject", 0.99)])
def test_what_the_gate_holds_or_would_reject_waits(
    world: WorldModelService, clock: FakeClock, verdict: str, confidence: float
) -> None:
    _switch_on(world, clock)
    waits = _suggest(world, "Berlin")
    assert not _judge(world, verdict, confidence)
    assert world.get_proposal(WS, waits).status is ProposalStatus.PROPOSED


def test_one_that_contradicts_ends_or_repeats_a_fact_waits(
    world: WorldModelService, clock: FakeClock
) -> None:
    def known(subject: str, value: str, since: str | None) -> StatementInput:
        return StatementInput(
            phrase="based in",
            subject_name=subject,
            predicate_key="based_in",
            value=value,
            valid_from_text=since,
        )

    person = SourceKind.PERSON
    for subject, since in (("Acme", None), ("Globex", "2020")):
        world.assert_input(WS, known(subject, "Oslo", since), source_kind=person, actor="user:a")
    _switch_on(world, clock)
    facts = world.query_facts(WS)
    for said in (
        known("Acme", "Berlin", None),
        known("Globex", "Berlin", "2024"),
        known("Acme", "Oslo", None),
    ):
        waits = world.create_proposal(
            WS, said, proposer_kind=SourceKind.AGENT, proposer="agent-7"
        ).id
        assert not _judge(world)
        assert world.get_proposal(WS, waits).status is ProposalStatus.PROPOSED
        assert world.query_facts(WS) == facts
        assert world.conflicts(WS) == []


def test_what_goes_wrong_leaves_it_for_a_person(
    world: WorldModelService, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_on(world, clock)
    waits = _suggest(world, "Berlin")

    def fail(*_: object, **__: object) -> None:
        raise RuntimeError("no")

    monkeypatch.setattr(auto, "_note", fail)
    assert not _judge(world)
    assert world.get_proposal(WS, waits).status is ProposalStatus.PROPOSED
    assert world.query_facts(WS) == []


def test_a_suggested_link_is_accepted_and_undoing_two_stops_it(
    world: WorldModelService, clock: FakeClock
) -> None:
    _switch_on(world, clock, "link")
    links = []
    for phrase in ("sits in", "lives in"):
        said = StatementInput(phrase=phrase, subject_name=phrase, value="Berlin")
        world.assert_input(WS, said, source_kind=SourceKind.DOCUMENT, actor="reader")
        world.repository.insert_proposal(
            WS,
            kind="link",
            payload={"kind": "relation", "phrase": phrase, "target_key": "based_in"},
            proposer_kind=SourceKind.RULE,
            proposer=LINK_ACTOR,
            rationale="Same.",
            gate={},
            now=clock.now,
        )
        assert _judge(world)
        links = world.repository.phrase_links(WS)
    assert {link.decided_by for link in links} == {auto.DECIDER}
    undo_link(world, WS, links[0].id, actor="user:a")
    assert (_state(world, "link").enabled, _state(world, "link").reversed) == (True, 1)
    undo_link(world, WS, links[1].id, actor="user:a")
    assert not _state(world, "link").enabled


@pytest.mark.parametrize(("days", "stops"), [(6, True), (8, False)])
def test_two_reversals_within_seven_days_stop_it(
    world: WorldModelService, clock: FakeClock, days: int, stops: bool
) -> None:
    _switch_on(world, clock)
    for value in ("Berlin", "Oslo"):
        _suggest(world, value)
        assert _judge(world)
    first, second = _facts(world)
    world.retract(WS, first.id, actor="user:a")
    assert _state(world).enabled
    clock.tick(days=days)
    right = StatementInput(phrase="based in", subject_name="Acme", value="Rome")
    world.supersede(WS, second.id, right, source_kind=SourceKind.PERSON, actor="user:a")
    world.session.commit()

    state = _state(world)
    assert state.enabled is not stops
    waits = _suggest(world, "Bonn")
    assert _judge(world) is not stops
    if not stops:
        return
    assert world.get_proposal(WS, waits).status is ProposalStatus.PROPOSED
    assert state.stopped_at is not None
    assert state.stopped_at.replace(tzinfo=clock.now.tzinfo) == clock.now  # SQLite has no zone
    assert state.stopped_why == "people reversed 2 of its decisions within 7 days"
    stopped = select(AuditLog).where(AuditLog.action == "world.auto_accept_stopped")
    assert len(world.session.scalars(stopped).all()) == 1
    # An admin may switch it on again; those two don't count any more.
    clock.tick(minutes=1)
    auto.set_auto_accept(world, WS, "fact", True, actor="user:admin")
    again = _state(world)
    assert (again.enabled, again.reversed, again.stopped_at) == (True, 0, None)


def test_taking_back_what_a_person_accepted_is_no_reversal(
    world: WorldModelService, clock: FakeClock
) -> None:
    _switch_on(world, clock)
    for value in ("Berlin", "Oslo"):
        proposal = _suggest(world, value)
        world.decide_proposal(WS, proposal, decider="user:a", accept=True)
    for fact in _facts(world):
        world.retract(WS, fact.id, actor="user:b")
    assert (_state(world).enabled, _state(world).reversed) == (True, 0)


def test_a_check_waits_unmarked_and_counts_when_a_person_decides(
    world: WorldModelService, clock: FakeClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    _switch_on(world, clock)
    monkeypatch.setattr(auto, "is_sampled", lambda _: True)
    checks = [_suggest(world, value) for value in ("Berlin", "Oslo", "Rome")]
    for check in checks:
        assert not _judge(world)
        assert world.get_proposal(WS, check).status is ProposalStatus.PROPOSED
    assert world.query_facts(WS) == []
    right, *wrong = checks
    world.decide_proposal(WS, right, decider="user:a", accept=True)
    assert (_state(world).measured.accepts, _state(world).reversed) == (81, 0)
    people_decided(world.session, WS, *[True] * 119, at=clock.now)  # one more wrong is no matter
    world.decide_proposal(WS, wrong[0], decider="user:a", accept=False, reason="No.")
    assert (_state(world).enabled, _state(world).reversed) == (True, 1)
    world.decide_proposal(WS, wrong[1], decider="user:a", accept=False, reason="No.")
    assert not _state(world).enabled


def test_falling_below_the_bar_stops_it(world: WorldModelService, clock: FakeClock) -> None:
    _switch_on(world, clock)
    waits = _suggest(world, "Berlin")
    question = Question(waits, "", "")
    record_opinion(world, WS, question, Opinion("accept", 0.9), model="m")
    world.decide_proposal(WS, waits, decider="user:a", accept=False, reason="No.")
    state = _state(world)
    assert (state.enabled, state.reversed) == (False, 0)
    assert "80 of 81" in (state.stopped_why or "")


def test_what_closes_because_its_relation_went_is_no_persons_decision(
    world: WorldModelService, clock: FakeClock
) -> None:
    people_decided(world.session, WS, *[True] * 80, kind="link", at=clock.now)
    row = world.session.scalars(select(WorldProposal)).first()
    assert row is not None
    row.decided_by, row.status = LINK_ACTOR, "rejected"
    world.session.commit()
    [measured] = agreement(world, WS, kinds=["link"])
    assert (measured.accepts, measured.accepts_agreed) == (79, 79)
