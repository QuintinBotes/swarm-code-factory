"""Text is stored as the knowledge index stores it: with credentials masked."""

from __future__ import annotations

import json

from conftest import WS, FakeClock, FakeModelClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from scf_db.base import Base
from scf_world import SourceKind, StatementInput, WorldModelService, WorldRepository

TOKEN = "ghp_" + "a1" * 15


def _stored(session: Session) -> str:
    tables = [t for t in Base.metadata.sorted_tables if t.name.startswith("world_")]
    return repr([list(session.execute(select(table)).all()) for table in tables])


def test_a_document_is_read_and_quoted_with_credentials_masked(
    session: Session, clock: FakeClock
) -> None:
    said = {"subject": "The deploy job", "phrase": "signs in with", "object_kind": "value"}
    good = {**said, "quote": "The deploy job signs in with [redacted]", "value": TOKEN}
    unmasked = {**said, "quote": f"The deploy job signs in with {TOKEN}", "value": "a token"}
    client = FakeModelClient([json.dumps({"statements": [good, unmasked]})])
    service = WorldModelService(WorldRepository(session), model_client=client, clock=clock)

    text = f"The deploy job signs in with {TOKEN} every night."
    result = service.ingest(WS, source_ref="ops.md", title=TOKEN, text=text, actor="u1")
    session.commit()

    assert TOKEN not in repr(client.requests)
    assert result.drops_by_reason == {"quote_not_in_chunk": 1}
    [evidence] = service.evidence_for(WS, result.fact_ids)[result.fact_ids[0]]
    masked = "The deploy job signs in with [redacted] every night."
    assert masked[evidence.start_offset : evidence.end_offset] == evidence.quote == good["quote"]
    assert TOKEN not in _stored(session)


def test_what_people_and_agents_say_is_masked_too(
    service: WorldModelService, session: Session
) -> None:
    statement = StatementInput(
        phrase=f"uses {TOKEN}",
        subject_name=f"job {TOKEN}",
        value=f"token {TOKEN}",
        qualifiers={"api_key": "plain-word", "seen": [{"in": TOKEN}], "count": 2},
    )
    first = service.assert_input(WS, statement, source_kind=SourceKind.PERSON, actor="u1")
    service.create_proposal(
        WS, statement, proposer_kind=SourceKind.AGENT, proposer="a1", rationale=f"saw {TOKEN}"
    )
    session.commit()

    assert first.fact.value == "token [redacted]"
    assert first.fact.qualifiers == {
        "api_key": "[redacted]",
        "seen": [{"in": "[redacted]"}],
        "count": 2,
    }
    stored = _stored(session)
    assert TOKEN not in stored
    assert "plain-word" not in stored
    again = service.assert_statement(
        WS, first.fact.to_statement(), source_kind=SourceKind.PERSON, actor="u1"
    )
    assert again.fact.id == first.fact.id  # masked text is the same statement again
