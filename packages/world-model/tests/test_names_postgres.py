"""Two writers naming the same new thing at once (#748), on Postgres."""

from __future__ import annotations

import contextlib
import json
import threading
import uuid
from typing import Any

import pytest
from conftest import FakeModelClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker

import scf_db.models  # noqa: F401
from scf_db.base import Base
from scf_db.models import Workspace
from scf_world import (
    EntityData,
    SourceKind,
    StatementInput,
    WorldModelService,
    WorldRepository,
)


@pytest.fixture
def pg_factory(pg_engine: Engine) -> sessionmaker[Session]:
    Base.metadata.create_all(pg_engine)
    return sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)


class _BothAddAtOnce(WorldRepository):
    """Holds each writer about to add a thing until the other is too (or 2 s have passed)."""

    barrier: threading.Barrier

    def insert_entity(self, *args: Any, **kwargs: Any) -> EntityData:
        with contextlib.suppress(threading.BrokenBarrierError):
            self.barrier.wait(timeout=2)
        return super().insert_entity(*args, **kwargs)


@pytest.mark.parametrize("second_name", ["Globex Systems", "GLOBEX  systems"])
@pytest.mark.parametrize("how", ["read", "stated"])
def test_two_writers_naming_the_same_new_thing_make_one(
    pg_factory: sessionmaker[Session], how: str, second_name: str
) -> None:
    workspace_id = uuid.uuid4()
    with pg_factory() as session:
        session.add(Workspace(id=workspace_id, name="PG", slug=f"pg-{workspace_id.hex[:8]}"))
        session.commit()
    _BothAddAtOnce.barrier = threading.Barrier(2)
    facts: dict[str, list[uuid.UUID]] = {}
    errors: list[Exception] = []

    def write(name: str, value: str) -> None:
        quote = f"{name} is based in {value}"
        reply = {
            "quote": quote,
            "subject": name,
            "subject_kind": "named",
            "phrase": "is based in",
            "value": value,
            "object_kind": "value",
        }
        try:
            with pg_factory() as session:
                service = WorldModelService(
                    _BothAddAtOnce(session), FakeModelClient([json.dumps({"statements": [reply]})])
                )
                if how == "read":
                    result = service.ingest(
                        workspace_id,
                        source_ref=f"{value}.md",
                        title="Doc",
                        text=f"{quote}.",
                        actor="u1",
                    )
                    facts[value] = list(result.fact_ids)
                else:
                    stated = service.assert_input(
                        workspace_id,
                        StatementInput(phrase="based in", subject_name=name, value=value),
                        source_kind=SourceKind.PERSON,
                        actor="u1",
                    )
                    facts[value] = [stated.fact.id]
                session.commit()
        except Exception as exc:  # surfaced by the assertions below
            errors.append(exc)

    threads = [
        threading.Thread(target=write, args=args)
        for args in (("Globex Systems", "Berlin"), (second_name, "Oslo"))
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == []
    assert {value: len(ids) for value, ids in facts.items()} == {"Berlin": 1, "Oslo": 1}
    with pg_factory() as session:
        repo = WorldRepository(session)
        [thing] = repo.list_entities(workspace_id)
        stored = repo.facts_by_ids(workspace_id, [*facts["Berlin"], *facts["Oslo"]])
    assert {fact.value: fact.subject_id for fact in stored.values()} == {
        "Berlin": thing.id,
        "Oslo": thing.id,
    }
