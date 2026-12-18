"""End dates and logic rules follow merges (#749), on Postgres."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from conftest import FakeClock
from sqlalchemy import Engine
from sqlalchemy.orm import Session

import scf_db.models  # noqa: F401
from scf_db.base import Base
from scf_db.models import Workspace
from scf_world import (
    AssertResult,
    InvalidatedReason,
    Layer,
    RelationKind,
    SourceKind,
    StatementInput,
    WorldModelService,
    WorldRepository,
)


def test_end_dates_and_rules_follow_a_merge_and_its_undoing(pg_engine: Engine) -> None:
    Base.metadata.create_all(pg_engine)
    ws = uuid.uuid4()
    clock = FakeClock()
    with Session(pg_engine, expire_on_commit=False) as session:
        session.add(Workspace(id=ws, name="PG", slug=f"pg-{ws.hex[:8]}"))
        session.commit()
        service = WorldModelService(WorldRepository(session), clock=clock)
        service.create_relation(
            ws,
            key="led_by",
            label="led by",
            kind=RelationKind.STATE,
            range_class="value",
            functional=True,
        )
        service.create_relation(
            ws, key="part_of", label="part of", kind=RelationKind.STATE, transitive=True
        )

        def say(subject: str, relation: str, **rest: Any) -> AssertResult:
            return service.assert_input(
                ws,
                StatementInput(
                    phrase=relation, subject_name=subject, predicate_key=relation, **rest
                ),
                source_kind=SourceKind.PERSON,
                actor="u1",
            )

        def read(as_of: datetime) -> list[tuple[uuid.UUID, datetime | None]]:
            facts = service.query_facts(ws, at=datetime(2021, 1, 1, tzinfo=UTC), as_of=as_of)
            return sorted((fact.id, fact.valid_to) for fact in facts)

        def ends() -> dict[str | None, datetime | None]:
            return {
                fact.value: fact.valid_to
                for fact in service.repository.group_facts(
                    ws, as_of=clock.now, predicate_key="led_by"
                )
            }

        def worked_out() -> list[tuple[uuid.UUID, uuid.UUID | None]]:
            facts = service.query_facts(ws, layer=Layer.DERIVED)
            return [(fact.subject_id, fact.object_id) for fact in facts]

        # Alder and Birch are one thing under two names.
        ada = say("Alder", "led_by", value="Ada", valid_from_text="2020").fact
        say("Birch", "led_by", value="Ben", valid_from_text="2023")
        say("Cedar", "part_of", object_name="Alder")
        say("Birch", "part_of", object_name="Dogwood")
        assert service.derive(ws, actor="u1").created == 0
        session.commit()
        before_merge = clock.now
        seen_before = read(before_merge)
        ids = {entity.label: entity.id for entity in service.repository.list_entities(ws)}
        assert ends() == {"Ada": None, "Ben": None}

        clock.tick(days=1)
        merge = service.merge_entities(
            ws, survivor_id=ids["Birch"], merged_id=ids["Alder"], actor="u1"
        )
        first, second = service.derive(ws, actor="u1"), service.derive(ws, actor="u1")
        session.commit()

        assert ends() == {"Ada": datetime(2023, 1, 1, tzinfo=UTC), "Ben": None}
        assert worked_out() == [(ids["Cedar"], ids["Dogwood"])]
        assert (first.created, first.invalidated) == (1, 0)
        assert (second.created, second.invalidated) == (0, 0)
        assert say("Alder", "led_by", value="Ada", valid_from_text="2020").created is False
        # The end is a correction: the earlier record is kept.
        assert service.get_fact(ws, ada.id).invalidated_reason is InvalidatedReason.SUPERSEDED
        assert service.repository.successors(ws, [ada.id]).keys() == {ada.id}
        assert read(before_merge) == seen_before

        clock.tick(days=1)
        service.revert_merge(ws, merge.id, actor="u1")
        session.commit()

        assert ends() == {"Ada": None, "Ben": None}
        assert worked_out() == []
        again = service.derive(ws, actor="u1")
        assert (again.created, again.invalidated) == (0, 0)
        assert read(before_merge) == seen_before
