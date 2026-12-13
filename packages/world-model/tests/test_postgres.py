"""Postgres lane (spec §8): append-only triggers, live indexes, the time rules, migration.

These request the root ``pg_engine`` fixture and skip with its PARKED reason
when no Postgres is available — the SQLite suite cannot prove trigger or
concurrent-index behaviour (criteria 1 and 8 live here).
"""

from __future__ import annotations

import importlib.util
import threading
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from types import ModuleType

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from conftest import T0, FakeClock
from sqlalchemy import Engine, inspect, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

import scf_db.models  # noqa: F401
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    KnowledgeSource,
    Workspace,
    WorldAllowance,
    WorldDocument,
    WorldFact,
)
from scf_world import (
    ConflictError,
    FeedbackOutcome,
    InvalidatedReason,
    Layer,
    RelationKind,
    SourceKind,
    Statement,
    StatementInput,
    WorldModelService,
    WorldRepository,
    held_at,
    holds_at,
)
from scf_world.documents import claim_document, reserve

WORLD_TABLES = [
    "world_class",
    "world_relation",
    "world_entity",
    "world_fact",
    "world_evidence",
    "world_extraction_drop",
    "world_proposal",
    "world_entity_merge",
    "world_derivation",
    "world_decision",
]


@pytest.fixture
def pg_factory(pg_engine: Engine) -> Iterator[sessionmaker[Session]]:
    Base.metadata.create_all(pg_engine)
    yield sessionmaker(bind=pg_engine, expire_on_commit=False, class_=Session)


def _workspace(factory: sessionmaker[Session]) -> uuid.UUID:
    workspace_id = uuid.uuid4()
    with factory() as session:
        session.add(Workspace(id=workspace_id, name="PG WS", slug=f"pg-{workspace_id.hex[:8]}"))
        session.commit()
    return workspace_id


def _insert_fact(
    repo: WorldRepository, workspace_id: uuid.UUID, *, now: datetime = T0
) -> tuple[uuid.UUID, bool]:
    session = repo.session
    entity = repo.insert_entity(workspace_id, label="Acme", now=now)
    statement = Statement(
        subject_id=entity.id,
        phrase="based in",
        predicate_key=None,
        object_id=None,
        value="Berlin",
        layer=Layer.OPEN,
    )
    fact, created = repo.insert_fact(
        workspace_id, statement, source_kind=SourceKind.PERSON, actor="u1", now=now
    )
    session.commit()
    return fact.id, created


def test_tombstone_trigger_refuses_other_updates_and_deletes(
    pg_factory: sessionmaker[Session],
) -> None:
    workspace_id = _workspace(pg_factory)
    session = pg_factory()
    repo = WorldRepository(session)
    fact_id, _ = _insert_fact(repo, workspace_id)

    with pytest.raises(DBAPIError):
        session.execute(
            text("UPDATE world_fact SET phrase = 'elsewhere' WHERE id = :id"),
            {"id": fact_id},
        )
        session.commit()
    session.rollback()

    with pytest.raises(DBAPIError):
        session.execute(
            text("UPDATE world_fact SET value = 'Munich' WHERE id = :id"), {"id": fact_id}
        )
        session.commit()
    session.rollback()

    with pytest.raises(DBAPIError):
        session.execute(text("DELETE FROM world_fact WHERE id = :id"), {"id": fact_id})
        session.commit()
    session.rollback()

    # A tombstone stamp smuggling another column change: only the
    # to_jsonb diff clause can refuse this one (minor 18).
    with pytest.raises(DBAPIError):
        session.execute(
            text(
                "UPDATE world_fact SET invalidated_at = now(), "
                "invalidated_reason = 'retracted', value = 'Munich' WHERE id = :id"
            ),
            {"id": fact_id},
        )
        session.commit()
    session.rollback()

    # The one permitted update: the tombstone stamp.
    repo.invalidate_fact(workspace_id, fact_id, reason=InvalidatedReason.RETRACTED, now=T0)
    session.commit()

    # A second stamp is refused by the trigger as well.
    with pytest.raises(DBAPIError):
        session.execute(
            text(
                "UPDATE world_fact SET invalidated_at = now(), "
                "invalidated_reason = 'retracted' WHERE id = :id"
            ),
            {"id": fact_id},
        )
        session.commit()
    session.rollback()
    session.close()


def test_append_only_evidence_trigger(pg_factory: sessionmaker[Session]) -> None:
    workspace_id = _workspace(pg_factory)
    session = pg_factory()
    repo = WorldRepository(session)
    fact_id, _ = _insert_fact(repo, workspace_id)
    evidence = repo.insert_evidence(
        workspace_id,
        fact_id=fact_id,
        source_ref="doc.md",
        chunk_index=0,
        quote="Acme is in Berlin",
        start_offset=0,
        end_offset=17,
        doc_time=None,
        now=T0,
    )
    session.commit()

    with pytest.raises(DBAPIError):
        session.execute(
            text("UPDATE world_evidence SET quote = 'x' WHERE id = :id"),
            {"id": evidence.id},
        )
        session.commit()
    session.rollback()
    with pytest.raises(DBAPIError):
        session.execute(text("DELETE FROM world_evidence WHERE id = :id"), {"id": evidence.id})
        session.commit()
    session.rollback()
    session.close()


def test_partial_unique_index_under_concurrent_sessions(
    pg_factory: sessionmaker[Session],
) -> None:
    workspace_id = _workspace(pg_factory)
    with pg_factory() as session:
        entity = WorldRepository(session).insert_entity(workspace_id, label="Acme", now=T0)
        entity_id = entity.id
        session.commit()

    statement = Statement(
        subject_id=entity_id,
        phrase="based in",
        predicate_key=None,
        object_id=None,
        value="Berlin",
        layer=Layer.OPEN,
    )
    results: dict[str, tuple[uuid.UUID, bool]] = {}
    errors: dict[str, Exception] = {}
    both_ready = threading.Barrier(2, timeout=30)

    def worker(name: str) -> None:
        try:
            with pg_factory() as session:
                session.connection()  # so that only the insert is left to do
                both_ready.wait()
                fact, created = WorldRepository(session).insert_fact(
                    workspace_id,
                    statement,
                    source_kind=SourceKind.PERSON,
                    actor="u1",
                    now=datetime.now(UTC),
                )
                session.commit()
                results[name] = (fact.id, created)
        except Exception as exc:  # surfaced by the assertions below
            errors[name] = exc

    threads = [threading.Thread(target=worker, args=(name,)) for name in ("a", "b")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)

    assert errors == {}
    created_flags = sorted(created for _id, created in results.values())
    assert created_flags == [False, True]  # exactly one insert won
    assert len({fact_id for fact_id, _created in results.values()}) == 1

    with pg_factory() as session:
        count = session.execute(
            text(
                "SELECT count(*) FROM world_fact "
                "WHERE workspace_id = :ws AND invalidated_at IS NULL"
            ),
            {"ws": workspace_id},
        ).scalar_one()
    assert count == 1


@pytest.mark.parametrize(
    "table",
    ["world_decision", "world_derivation", "world_extraction_drop", "world_fact_feedback"],
)
def test_append_only_tables_refuse_changes_and_deletes(
    pg_factory: sessionmaker[Session], table: str
) -> None:
    workspace_id = _workspace(pg_factory)
    with pg_factory() as session:
        repo = WorldRepository(session)
        fact_id, _ = _insert_fact(repo, workspace_id)
        run = AgentRun(workspace_id=workspace_id)
        session.add(run)
        session.flush()
        repo.insert_decision(
            workspace_id,
            title="Move",
            outcome="",
            actor="u1",
            as_of=T0,
            at=T0,
            fact_ids=[fact_id],
            links={},
            now=T0,
        )
        repo.insert_derivation(
            workspace_id, fact_id=fact_id, rule="symmetric", premise_ids=[], now=T0
        )
        repo.insert_drop(
            workspace_id, source_ref="doc.md", chunk_index=0, reason="bad", item=None, now=T0
        )
        repo.insert_feedback(
            workspace_id,
            fact_id=fact_id,
            run_id=run.id,
            outcome=FeedbackOutcome.REINFORCED,
            now=T0,
        )
        session.commit()

        for change in (f"UPDATE {table} SET updated_at = now()", f"DELETE FROM {table}"):
            with pytest.raises(DBAPIError, match="append-only"):
                session.execute(text(f"{change} WHERE workspace_id = :ws"), {"ws": workspace_id})
            session.rollback()


def test_a_thing_has_one_live_merge(pg_factory: sessionmaker[Session]) -> None:
    workspace_id = _workspace(pg_factory)
    with pg_factory() as session:
        repo = WorldRepository(session)
        merged, one, other = (
            repo.insert_entity(workspace_id, label=label, now=T0).id for label in "abc"
        )

        def merge_into(survivor: uuid.UUID) -> uuid.UUID:
            merge = repo.insert_merge(
                workspace_id,
                survivor_id=survivor,
                merged_id=merged,
                actor="u1",
                reason="",
                now=T0,
            )
            session.commit()
            return merge.id

        first = merge_into(one)
        # Nothing looks first, so it's the database that refuses.
        with pytest.raises(ConflictError) as refused:
            merge_into(other)
        assert "uq_world_merge_live_merged" in str(refused.value.__cause__)
        repo.revert_merge(workspace_id, first, reverted_by="u1", reason=None, now=T0)
        merge_into(other)


def test_sql_and_python_agree_on_what_is_true_and_known(
    pg_factory: sessionmaker[Session],
) -> None:
    """ADR 0004: each time rule is written once in SQL and once in Python."""
    workspace_id = _workspace(pg_factory)
    d1, d2, d3 = (T0 + timedelta(days=day) for day in (1, 2, 3))
    with pg_factory() as session:
        repo = WorldRepository(session)
        thing = repo.insert_entity(workspace_id, label="Acme", now=T0).id
        rows = [
            WorldFact(
                workspace_id=workspace_id,
                subject_id=thing,
                phrase="based in",
                value="Berlin",
                layer=Layer.OPEN.value,
                valid_from=start,
                valid_to=end,
                end_derived=end_derived,
                source_kind=SourceKind.PERSON.value,
                actor="u1",
                dedup_key=uuid.uuid4().hex,
                created_at=recorded,
                updated_at=recorded,
                invalidated_at=withdrawn,
                invalidated_reason="retracted" if withdrawn else None,
            )
            for start, end, end_derived, recorded, withdrawn in product(
                (None, d1, d2), (None, d2, d3), (False, True), (d1, d2), (None, d2, d3)
            )
        ]
        session.add_all(rows)
        session.commit()
        ids = [row.id for row in rows]
        facts = [fact for fact_id in ids if (fact := repo.get_fact(workspace_id, fact_id))]
        assert len(facts) == len(rows)

        tick = timedelta(microseconds=1)
        # In another time zone than the facts, which changes nothing.
        moments = [
            (day + step).astimezone(timezone(timedelta(hours=5)))
            for day, step in product((d1, d2, d3), (-tick, timedelta(), tick))
        ]
        seen = set()
        for at, as_of in product(moments, moments):
            believed = {fact.id for fact in facts if held_at(fact, as_of)}
            true = {fact.id for fact in facts if holds_at(fact, at)}
            held = repo.group_facts(workspace_id, as_of=as_of)
            assert {fact.id for fact in held} == believed, as_of
            found = repo.query_facts(workspace_id, at=at, as_of=as_of)
            assert {fact.id for fact in found} == believed & true, (at, as_of)
            seen |= believed & true
        assert 0 < len(seen) < len(facts)  # some were found, and not all of them


@pytest.mark.parametrize(
    "table",
    [
        "world_fact",
        "world_evidence",
        "world_extraction_drop",
        "world_derivation",
        "world_decision",
        "world_fact_feedback",
    ],
)
def test_an_append_only_table_cannot_be_emptied(
    pg_factory: sessionmaker[Session], table: str
) -> None:
    with pg_factory() as session, pytest.raises(DBAPIError, match="append-only"):
        session.execute(text(f"TRUNCATE {table} CASCADE"))


def _at_once[T](work: Callable[[int], T], times: int) -> list[T]:
    """``work`` on ``times`` threads that start together."""
    barrier = threading.Barrier(times)

    def start(number: int) -> T:
        barrier.wait(timeout=60)
        return work(number)

    with ThreadPoolExecutor(times) as pool:
        return list(pool.map(start, range(times)))


def test_workers_racing_for_the_last_pages_never_pass_the_daily_limit(
    pg_factory: sessionmaker[Session],
) -> None:
    workspace_id = _workspace(pg_factory)

    def worker(_number: int) -> bool:
        with pg_factory() as session:
            took = reserve(session, workspace_id, "source:x", 3, limit=10, now=T0)
            session.commit()
            return took

    assert sorted(_at_once(worker, 8)) == [False] * 5 + [True] * 3
    with pg_factory() as session:
        used = session.scalars(
            select(WorldAllowance.used).where(WorldAllowance.workspace_id == workspace_id)
        ).all()
    assert used == [9]


def test_two_workers_share_a_source_and_its_daily_limit(
    pg_factory: sessionmaker[Session],
) -> None:
    workspace_id = _workspace(pg_factory)
    with pg_factory() as session:
        source = KnowledgeSource(
            workspace_id=workspace_id,
            kind="repo",
            name="docs",
            uri="docs",
            config={"world": {"pages_per_day": 1}},
        )
        session.add(source)
        session.flush()
        documents = [
            WorldDocument(
                workspace_id=workspace_id,
                knowledge_source_id=source.id,
                source_ref=f"{name}.md",
                version=1,
                content_hash=name,
                text="One page.",
            )
            for name in "ab"
        ]
        session.add_all(documents)
        session.commit()
        first, second = (document.id for document in documents)

    def claim(document_id: uuid.UUID) -> bool:
        with pg_factory() as session:
            claimed = claim_document(session, document_id, now=T0)
            session.commit()
            return claimed is not None

    # One document is one worker's; and of two documents only one fits in the day.
    assert sorted(_at_once(lambda _n: claim(first), 2)) == [False, True]
    assert sorted(_at_once(lambda n: claim((first, second)[n]), 2)) == [False, False]
    with pg_factory() as session:
        assert [
            session.get_one(WorldDocument, document_id).status for document_id in (first, second)
        ] == ["running", "waiting"]


def test_a_place_in_a_document_is_quoted_once(pg_factory: sessionmaker[Session]) -> None:
    workspace_id = _workspace(pg_factory)
    with pg_factory() as session:
        repo = WorldRepository(session)
        fact_id, _ = _insert_fact(repo, workspace_id)
        document = WorldDocument(
            workspace_id=workspace_id, source_ref="a.md", version=1, content_hash="x"
        )
        session.add(document)
        session.commit()
        document_id = document.id

    def quote(_number: int) -> uuid.UUID:
        with pg_factory() as session:
            evidence = WorldRepository(session).insert_evidence(
                workspace_id,
                fact_id=fact_id,
                source_ref="a.md",
                chunk_index=0,
                quote="Acme",
                start_offset=0,
                end_offset=4,
                doc_time=None,
                document_id=document_id,
                now=T0,
            )
            session.commit()
            return evidence.id

    assert len(set(_at_once(quote, 4))) == 1


def test_a_closed_and_a_reopened_fact_keep_their_quotes(pg_factory: sessionmaker[Session]) -> None:
    workspace_id = _workspace(pg_factory)
    clock = FakeClock()
    with pg_factory() as session:
        repo = WorldRepository(session)
        service = WorldModelService(repo, clock=clock)
        service.create_relation(
            workspace_id, key="led_by", label="led by", kind=RelationKind.STATE, functional=True
        )

        def led_by(value: str, since: str) -> uuid.UUID:
            return service.assert_input(
                workspace_id,
                StatementInput(
                    phrase="led by",
                    predicate_key="led_by",
                    subject_name="Orion",
                    value=value,
                    valid_from_text=since,
                ),
                source_kind=SourceKind.DOCUMENT,
                actor="reader",
            ).fact.id

        def quotes(fact_id: uuid.UUID) -> list[tuple[str, int, str, int, int, datetime | None]]:
            return sorted(
                (e.source_ref, e.chunk_index, e.quote, e.start_offset, e.end_offset, e.doc_time)
                for e in service.evidence_for(workspace_id, [fact_id]).get(fact_id, [])
            )

        def live_ada() -> uuid.UUID:
            held = repo.group_facts(workspace_id, as_of=clock.now, predicate_key="led_by")
            return next(fact.id for fact in held if fact.value == "Ada")

        first = led_by("Ada", "2024")
        for index, quote in enumerate(("Ada leads Orion", "led by Ada")):
            repo.insert_evidence(
                workspace_id,
                fact_id=first,
                source_ref=f"doc-{index}.md",
                chunk_index=index,
                quote=quote,
                start_offset=3,
                end_offset=3 + len(quote),
                doc_time=T0,
                now=clock.now,
            )
        before = quotes(first)
        session.commit()

        clock.tick(days=1)
        second = led_by("Ben", "2025")
        session.commit()
        closed = live_ada()
        assert closed != first
        assert service.get_fact(workspace_id, closed).valid_to == datetime(2025, 1, 1, tzinfo=UTC)
        assert quotes(closed) == before
        assert quotes(first) == before  # the ended row keeps its own copy
        assert quotes(second) == []

        # Retracting the newer fact reopens the older one, quotes included.
        clock.tick(days=1)
        service.retract(workspace_id, second, actor="u1")
        session.commit()
        reopened = live_ada()
        assert reopened not in (first, closed)
        assert quotes(reopened) == before


def _load_migration() -> ModuleType:
    path = (
        Path(__file__).resolve().parents[2]
        / "db"
        / "migrations"
        / "versions"
        / "0041_world_model.py"
    )
    spec = importlib.util.spec_from_file_location("world_migration_0041", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_upgrades_and_downgrades_cleanly(pg_engine: Engine) -> None:
    Base.metadata.create_all(pg_engine)
    # Later tables with FKs to 0041's must go before those can drop.
    later = ["world_fact_feedback", "world_entity_past"]
    world_tables = [Base.metadata.tables[name] for name in [*WORLD_TABLES, *later]]
    Base.metadata.drop_all(bind=pg_engine, tables=world_tables)
    assert not (set(WORLD_TABLES) & set(inspect(pg_engine).get_table_names()))

    module = _load_migration()
    assert module.down_revision == "0040_self_eval_baseline"
    try:
        with pg_engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                module.upgrade()
        assert set(WORLD_TABLES) <= set(inspect(pg_engine).get_table_names())

        with pg_engine.begin() as connection:
            context = MigrationContext.configure(connection)
            with Operations.context(context):
                module.downgrade()
        assert not (set(WORLD_TABLES) & set(inspect(pg_engine).get_table_names()))
    finally:
        Base.metadata.create_all(pg_engine)  # leave the schema whole


def test_a_renamed_thing_keeps_its_old_name_and_was_what_it_was(
    pg_factory: sessionmaker[Session],
) -> None:
    workspace_id = _workspace(pg_factory)
    clock = FakeClock()
    with pg_factory() as session:
        service = WorldModelService(WorldRepository(session), clock=clock)
        for key in ("firm", "person"):
            service.create_class(workspace_id, key=key, label=key.title())
        fact = service.assert_input(
            workspace_id,
            StatementInput(
                phrase="employs", subject_name="Acme", subject_type="firm", object_name="Ada"
            ),
            source_kind=SourceKind.DOCUMENT,
            actor="reader",
        ).fact
        acme, ada = fact.subject_id, fact.object_id
        assert ada is not None
        session.commit()
        moments = [clock()]
        for label, type_key in (("Globex", "person"), (None, "firm"), ("Initech", None)):
            clock.tick(days=1)
            service.change_entity(workspace_id, acme, label=label, type_key=type_key, actor="u1")
            session.commit()
            moments.append(clock())

        # What it was at each moment, read every way.
        was = [("Acme", "firm"), ("Globex", "person"), ("Globex", "firm"), ("Initech", "firm")]
        for as_of, (label, type_key) in zip(moments, was, strict=True):
            profile = service.get_entity_profile(workspace_id, acme, as_of=as_of)
            [found] = service.search_entities(workspace_id, q=label, as_of=as_of)
            [hit], total = service.find_entities(workspace_id, type_key=type_key, as_of=as_of)
            beside = service.get_entity_profile(workspace_id, ada, as_of=as_of).neighbours[acme]
            assert total == 1
            for thing in (profile.entity, found, hit.entity, beside):
                assert (thing.id, thing.label, thing.type_key) == (acme, label, type_key)
            for later in {"Globex", "Initech"} - {
                name for name, _ in was[: was.index((label, type_key)) + 1]
            }:
                assert service.search_entities(workspace_id, q=later, as_of=as_of) == []
        assert service.search_entities(workspace_id, type_key="person", as_of=moments[0]) == []

        # Each old name finds it now, for a person and for a document.
        for name in ("acme", "globex", "initech"):
            [found] = service.search_entities(workspace_id, q=name)
            assert (found.id, found.label, found.type_source) == (acme, "Initech", "person")
        again = service.assert_input(
            workspace_id,
            StatementInput(phrase="sells", subject_name="Acme", value="bolts"),
            source_kind=SourceKind.DOCUMENT,
            actor="reader",
        )
        assert again.fact.subject_id == acme
        session.commit()

        for change in ("UPDATE world_entity_past SET label = 'x'", "DELETE FROM world_entity_past"):
            with pytest.raises(DBAPIError):
                session.execute(text(change))
            session.rollback()
