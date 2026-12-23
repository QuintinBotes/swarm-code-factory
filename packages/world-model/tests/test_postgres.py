"""Postgres lane (spec §8): append-only triggers, live indexes, the time rules, migration.

These request the root ``pg_engine`` fixture and skip with its PARKED reason
when no Postgres is available — the SQLite suite cannot prove trigger or
concurrent-index behaviour (criteria 1 and 8 live here).
"""

from __future__ import annotations

import base64
import importlib.util
import json
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from random import Random
from types import ModuleType
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from conftest import T0, FakeClock, FakeModelClient, people_decided
from sqlalchemy import (
    JSON,
    Engine,
    String,
    Text,
    cast,
    delete,
    event,
    func,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker

import scf_db.models  # noqa: F401
from scf_contracts import ModelRequest, ModelResponse
from scf_contracts.dtos import Chunk, KnowledgeScope
from scf_db.base import Base
from scf_db.models import (
    AgentRun,
    AuditLog,
    IdempotencyKey,
    KnowledgeSource,
    RetrievalChunk,
    RetrievalChunkPast,
    RetrievalTermStat,
    User,
    Workspace,
    WorldAllowance,
    WorldClass,
    WorldConversation,
    WorldDatabaseQuestion,
    WorldDocument,
    WorldEntity,
    WorldEntityVector,
    WorldFact,
    WorldMessage,
    WorldRelation,
    WorldRemoval,
    WorldScenario,
    WorldScenarioChange,
    WorldSpeaker,
)
from scf_knowledge import KnowledgeService
from scf_knowledge.chunking import chunk_markdown
from scf_knowledge.removed import Removals
from scf_knowledge.stores import PgVectorStore, in_document, rebuild_bm25_stats
from scf_knowledge.sync import full_sync
from scf_world import (
    ConflictError,
    FactData,
    FeedbackOutcome,
    ForbiddenError,
    InvalidatedReason,
    Layer,
    NotFoundError,
    Precision,
    ProposalStatus,
    RelationKind,
    RemovedError,
    SourceKind,
    Statement,
    StatementInput,
    ValueType,
    WorldModelService,
    WorldRepository,
    WorldValidationError,
    auto_accept,
    held_at,
    holds_at,
    rules,
    scenarios,
)
from scf_world import removal as removal_module
from scf_world.added import add_document, index_added
from scf_world.conflicts import functional_conflicts, structural_conflicts
from scf_world.decisions import says
from scf_world.documents import claim_document, document_ref, needle, prune_versions, reserve
from scf_world.duplicates import (
    Answer,
    changed_things,
    nearest,
    pairs_to_ask,
    record_answers,
    save_vectors,
)
from scf_world.opinions import Opinion, Question, next_question, opinions_on, record_opinion
from scf_world.reading import Reading
from scf_world.removal import (
    RemovalChangedError,
    _masked,
    _masked_then,
    _Match,
    _rewrite_passages,
    plan_removal,
    remove_fact,
)
from scf_world.rules import RuleDefinition, RuleThen
from scf_world.scenarios import Change
from scf_world.service import contradictions
from scf_world.temporal import compute_ends
from scf_world.time import WorldBound
from scf_world.versions import (
    delete_document,
    forget_deleted,
    index_document,
    restore_document,
)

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


@pytest.mark.parametrize(
    ("wrong", "rule"),
    [
        ({"value": None}, "object_xor_value"),
        ({"object_id": "the thing"}, "object_xor_value"),
        ({"confidence": -0.01}, "confidence_range"),
        ({"confidence": 1.01}, "confidence_range"),
        ({"invalidated_reason": "retracted"}, "tombstone_pair"),
        ({"invalidated_at": T0}, "tombstone_pair"),
        ({"invalidated_at": T0, "invalidated_reason": "exploded"}, "tombstone_pair"),
    ],
)
def test_the_database_refuses_a_fact_that_breaks_a_rule(
    pg_factory: sessionmaker[Session], wrong: dict[str, Any], rule: str
) -> None:
    workspace_id = _workspace(pg_factory)
    with pg_factory() as session:
        thing = WorldRepository(session).insert_entity(workspace_id, label="Acme", now=T0).id
        session.commit()

        def fact(**changes: Any) -> WorldFact:
            row = {
                "workspace_id": workspace_id,
                "subject_id": thing,
                "phrase": "based in",
                "value": "Berlin",
                "layer": Layer.OPEN.value,
                "source_kind": SourceKind.PERSON.value,
                "actor": "u1",
                "dedup_key": uuid.uuid4().hex,
            }
            return WorldFact(**row | changes)

        # The edges of each rule are allowed, with every reason the code can give.
        session.add_all([fact(confidence=0), fact(value=None, object_id=thing, confidence=1)])
        session.add_all(
            fact(invalidated_at=T0, invalidated_reason=reason.value) for reason in InvalidatedReason
        )
        session.commit()

        if "object_id" in wrong:
            wrong = {"object_id": thing}
        session.add(fact(**wrong))
        with pytest.raises(DBAPIError, match=f"world_fact_{rule}"):
            session.commit()


@pytest.mark.parametrize("table", [WorldClass, WorldRelation])
def test_a_vocabulary_key_is_there_once_in_a_workspace(
    pg_factory: sessionmaker[Session], table: type[WorldClass] | type[WorldRelation]
) -> None:
    mine, theirs = _workspace(pg_factory), _workspace(pg_factory)
    more = {"kind": "state"} if table is WorldRelation else {}
    with pg_factory() as session:
        session.add_all(table(workspace_id=w, key="k", label="K", **more) for w in (mine, theirs))
        session.commit()
        # Nothing looks first, so it's the database that refuses.
        session.add(table(workspace_id=mine, key="k", label="Again", **more))
        with pytest.raises(DBAPIError, match=f"uq_{table.__tablename__}_workspace_key"):
            session.commit()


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
                known_on=known,
                end_derived=end_derived,
                source_kind=SourceKind.PERSON.value,
                actor="u1",
                dedup_key=uuid.uuid4().hex,
                created_at=recorded,
                updated_at=recorded,
                invalidated_at=withdrawn,
                invalidated_reason="retracted" if withdrawn else None,
            )
            for start, end, known, end_derived, recorded, withdrawn in product(
                *((None, d1, d2), (None, d2, d3), (None, d1, d2)),
                *((False, True), (d1, d2), (None, d2, d3)),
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
        "world_removal",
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


def _load_migration(name: str = "0041_world_model") -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "db" / "migrations" / "versions" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"migration_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_upgrades_and_downgrades_cleanly(pg_engine: Engine) -> None:
    Base.metadata.create_all(pg_engine)
    # Later tables with FKs to 0041's must go before those can drop.
    later = [
        "world_fact_feedback",
        "world_entity_past",
        "world_fact_link",
        "world_phrase_link",
        "world_check",
        "world_table_link",
        "world_entity_vector",
        "world_opinion",
    ]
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


# --- removing a fact's content for good (#759) ----------------------------- #

WS = uuid.UUID(int=759)
SOURCE = uuid.UUID(int=760)
KEY = b"k" * 32
MARKER = "zanzibarite"
QUOTE = "Acme has been a partner of Zanzibarite Ltd since 2019"
DOCUMENT = f"# Partners\n\n{QUOTE}.\n\nAcme sells nails."
_SAID = {
    "quote": QUOTE,
    "subject": "Acme",
    "phrase": "partner of",
    "object": "Zanzibarite Ltd",
    "object_kind": "entity",
    "time": {"from": "2019", "words": "since 2019"},
    "qualifiers": {"note": "Zanzibarite only"},
}
REPLY = json.dumps({"statements": [_SAID, {**_SAID, "subject": "Ghost"}]})


def _world(session: Session, clock: FakeClock, replies: int = 0) -> WorldModelService:
    return WorldModelService(
        WorldRepository(session, removal_key=lambda: KEY),
        model_client=FakeModelClient([REPLY] * replies),
        clock=clock,
    )


def _words_kept(session: Session) -> list[str]:
    """Every text and JSON value the world tables, the search index and the cache hold."""
    session.expire_all()
    kept = []
    for table in Base.metadata.sorted_tables:
        if table.name.startswith(("world_", "retrieval_")):
            for row in session.execute(select(table)).mappings():
                for column in table.columns:
                    if isinstance(column.type, (String, Text, JSON, JSONB)):
                        kept.append(f"{table.name}.{column.name}: {row[column]}".lower())
            if "tsv" in table.columns:
                tsv = session.scalars(select(cast(table.c.tsv, Text)))
                kept += [f"{table.name}.tsv: {value}" for value in tsv]
    for answer in session.scalars(select(IdempotencyKey.response)):
        kept.append(base64.b64decode(answer["body_b64"]).decode().lower())
    return kept


def _marked(session: Session) -> list[str]:
    return [value for value in _words_kept(session) if MARKER in value]


@pytest.fixture
def removal(pg_database: Engine) -> Iterator[tuple[Session, WorldModelService, FakeClock]]:
    """A workspace where one fact's words have got everywhere they can."""
    clock = FakeClock()
    with sessionmaker(bind=pg_database, expire_on_commit=False)() as session:
        workspace = Workspace(id=WS, name="W", slug="w")
        source = KnowledgeSource(
            id=SOURCE, workspace_id=WS, name="docs", kind="repo", uri="docs", config={}
        )
        session.add_all([workspace, source])
        session.commit()
        sync = PgVectorStore(
            lambda: Session(pg_database, expire_on_commit=False), None, removal_key=lambda: KEY
        )
        full_sync(sync, str(SOURCE), {"a.md": DOCUMENT, "copy.md": f"Seen: {QUOTE}."})
        # And in what was searched before: a document that went (#781).
        sync.index(
            str(SOURCE), [Chunk(content=f"Once: {QUOTE}.", path="went.md", chunk_type="markdown")]
        )
        sync.delete_source_paths(str(SOURCE), ["went.md"])
        yield session, _world(session, clock, replies=3), clock


def _spread(session: Session, world: WorldModelService, clock: FakeClock) -> uuid.UUID:
    """Put the words in every place; the fact to remove, the newest of its versions."""
    world.create_relation(
        WS, key="partner_of", label="partner of", kind=RelationKind.ETERNAL, symmetric=True
    )
    ref = document_ref(SOURCE, "a.md")
    for text_ in (DOCUMENT, f"{DOCUMENT}\n\nAcme was founded in 1990."):
        world.ingest(WS, source_ref=ref, title="Partners", text=text_, actor="reader")
    session.execute(update(WorldDocument).values(title=f"About {QUOTE}"))
    document = session.scalars(select(WorldDocument.id)).first()
    for label, name in (("Speaker 1", f"Ada, {QUOTE}"), ("Speaker 2", "Bo")):
        session.add(
            WorldSpeaker(
                workspace_id=WS, document_id=document, label=label, name=name, named_by="user:a"
            )
        )
    world.derive(WS, actor="rules")
    stated = world.query_facts(WS, predicate="partner_of", layer=Layer.TYPED)[0]
    same = StatementInput(
        phrase="Partner of",
        subject_name="Acme",
        object_name="Zanzibarite Ltd",
        qualifiers={"as told": "to Zanzibarite"},
    )
    world.assert_input(
        WS, replace(same, layer=Layer.MEMORY), source_kind=SourceKind.AGENT, actor="agent"
    )
    clock.tick(days=1)
    newest = world.supersede(
        WS,
        stated.id,
        replace(same, predicate_key="partner_of"),
        source_kind=SourceKind.PERSON,
        actor="user:a",
    ).fact
    for proposed in (same, StatementInput(phrase="told", subject_name="Acme", value="yes")):
        world.create_proposal(
            WS,
            proposed,
            proposer_kind=SourceKind.AGENT,
            proposer="agent",
            rationale=f"It says: {QUOTE}",
        )
    question = next_question(world, WS)
    assert question is not None
    record_opinion(world, WS, question, Opinion("accept", 0.9, QUOTE), model="m")
    world.record_decision(
        WS,
        title="Stay with Zanzibarite Ltd",
        outcome="Zanzibarite Ltd stays",
        actor="user:a",
        fact_ids=[newest.id],
        links={"why": ["Zanzibarite Ltd"]},
    )
    acme = world.search_entities(WS, q="Acme")[0]
    other = world.repository.insert_entity(WS, label="Acme Inc", now=clock.now)
    world.merge_entities(
        WS, survivor_id=acme.id, merged_id=other.id, actor="user:a", reason=f"both: {QUOTE}"
    )
    # A person renamed the partner: its old name is kept as what it was called (#755).
    [partner] = world.search_entities(WS, q="Zanzibarite Ltd")
    world.change_entity(WS, partner.id, label="Zanzibarite Partners", actor="user:a")
    answer = base64.b64encode(json.dumps({"id": str(newest.id), "note": QUOTE}).encode())
    for number, body in enumerate((answer.decode(), base64.b64encode(b"unrelated").decode())):
        session.add(
            IdempotencyKey(
                key=str(number), response={"body_b64": body}, expires_at=clock.now + timedelta(1)
            )
        )
    session.commit()
    # An answer that says it in its own words, in a chat that says it too (#774).
    user = User(workspace_id=WS, email="a@test.local")
    session.add(user)
    session.flush()
    chat = WorldConversation(
        workspace_id=WS, user_id=user.id, title="Acme and Zanzibarite Ltd?", last_asked_at=clock.now
    )
    session.add(chat)
    session.flush()
    said: list[tuple[str, str, list[dict[str, str]]]] = [
        ("user", "Who is Zanzibarite Ltd to Acme?", []),
        ("assistant", "A Zanzibarite partnership [1].", [{"id": str(newest.id)}]),
        ("assistant", "It sells nails [1].", [{"id": "another"}]),
    ]
    for role, words_, sources in said:
        session.add(
            WorldMessage(
                workspace_id=WS, conversation_id=chat.id, role=role, text=words_, sources=sources
            )
        )
    # Another chat, that says it of Acme and rests on no fact: in its title, its text or a source.
    other_chat = WorldConversation(
        workspace_id=WS,
        user_id=user.id,
        title="Call Zanzibarite Ltd for Acme",
        last_asked_at=clock.now,
    )
    session.add(other_chat)
    session.flush()
    passage = {"id": "a passage", "text": "Seen at Zanzibarite Ltd with Acme"}
    for text_, sources in (
        ("I met zanzibarite ltd. at ACME.", []),
        ("Someone did [1].", [passage]),
    ):
        session.add(
            WorldMessage(
                workspace_id=WS,
                conversation_id=other_chat.id,
                role="assistant",
                text=text_,
                sources=sources,
            )
        )
    session.add(
        WorldDatabaseQuestion(
            workspace_id=WS,
            database_id=uuid.uuid4(),
            question="When did Zanzibarite Ltd order?",
            parameters=["Zanzibarite Ltd"],
            error="'zanzibarite ltd' is not a table",
        )
    )
    # A scenario that says it again in other words, and one that changes it (#783).
    plan = scenarios.create_scenario(
        world, WS, user_id=user.id, name="Acme without Zanzibarite Ltd"
    )
    also = StatementInput(phrase="pays", subject_id=acme.id, value="Zanzibarite Ltd monthly")
    instead = replace(same, phrase="rival of")
    stays = StatementInput(phrase="sells", subject_id=acme.id, value="nails")
    scenarios.set_changes(
        world,
        plan,
        [
            Change("add", statement=also),
            Change("change", newest.id, instead),
            Change("add", statement=stays),
        ],
    )
    session.commit()
    return newest.id


@pytest.mark.parametrize("thing", [False, True])
def test_a_persons_notes_that_only_share_a_word_with_a_fact_stay(
    removal: tuple[Session, WorldModelService, FakeClock], thing: bool
) -> None:
    session, world, clock = removal
    target = {"object_name": "Germany"} if thing else {"value": "Germany"}
    said = StatementInput(phrase="has office in", subject_name="Acme", **target)
    fact = world.assert_input(WS, said, source_kind=SourceKind.PERSON, actor="user:a").fact
    user = User(workspace_id=WS, email="b@test.local")
    session.add(user)
    session.flush()
    goes = ["Does Acme have an office in Germany?", "It does [1]."]
    stays = ["My own notes: I visit Germany in May", "Acme pays well"]
    titles = ["Trip to Germany", "Acme, Germany"]
    chats = [
        WorldConversation(workspace_id=WS, user_id=user.id, title=title, last_asked_at=clock.now)
        for title in titles
    ]
    session.add_all(chats)
    session.flush()
    for text_ in (*goes, *stays):
        cited = [{"id": str(fact.id)}] if "[1]" in text_ else []
        session.add(
            WorldMessage(
                workspace_id=WS,
                conversation_id=chats[0].id,
                role="user",
                text=text_,
                sources=cited,
            )
        )
    session.commit()

    plan = plan_removal(world, WS, fact.id)
    remove_fact(world, WS, fact.id, digest=plan.digest, reason_kind="other", actor="user:admin")
    session.commit()

    kept = session.scalars(select(WorldMessage.text)).all()
    assert sorted(kept) == sorted([*stays, "[removed]", "[removed]"])
    assert set(session.scalars(select(WorldConversation.title))) == {titles[0], "[removed]"}


def test_removing_a_fact_leaves_its_words_nowhere(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    things = changed_things(world, WS, embedded=True)
    save_vectors(world, WS, things, [[1.0] * 1536 for _ in things])
    before = clock.now
    places = {value.split(":")[0] for value in _marked(session)}
    assert places >= {
        "world_fact.qualifiers",
        "world_fact.value",
        "world_entity.label",
        "world_evidence.quote",
        "world_extraction_drop.item",
        "world_document.text",
        "world_document.title",
        "world_speaker.name",
        "world_proposal.payload",
        "world_proposal.rationale",
        "world_opinion.reason",
        "world_entity_merge.reason",
        "world_entity_past.label",
        "world_decision.title",
        "world_decision.outcome",
        "world_decision.links",
        "world_message.text",
        "world_message.sources",
        "world_conversation.title",
        "world_database_question.question",
        "world_database_question.parameters",
        "world_database_question.error",
        "world_scenario.name",
        "world_scenario_change.payload",
        "retrieval_chunk.content",
        "retrieval_chunk.tsv",
        "retrieval_chunk_past.content",
        "retrieval_chunk_past.tsv",
        "retrieval_term_stats.term",
    }
    passages = len(session.scalars(select(RetrievalChunk.id)).all())
    facts = session.scalar(select(func.count()).select_from(WorldFact))

    clock.tick(days=1)
    plan = plan_removal(world, WS, fact_id)
    assert {fact.layer for fact in plan.facts} == set(Layer)
    request_id, _ = remove_fact(
        world, WS, fact_id, digest=plan.digest, reason_kind="personal_data", actor="user:admin"
    )
    session.commit()

    assert _marked(session) == []
    assert session.scalars(select(WorldSpeaker.name)).all() == ["Bo"]
    chat = session.scalars(select(WorldMessage.text)).all()
    assert sorted(chat) == ["It sells nails [1].", *["[removed]"] * 4]
    assert session.scalars(select(WorldEntityVector.id)).all() == [], "made from its words"
    scenario = session.scalars(select(WorldScenario)).one()
    left = scenarios.changes_of(world, scenario)
    assert [bool(change.payload) for change in left] == [False, False, True]
    problems = scenarios.work_out(world, scenario).problems
    assert [text for text in problems if "removed for good" in text] == list(problems)
    assert len(problems) == 2
    # Nothing else was deleted but the stored answer, and the index still counts its terms right.
    assert session.scalar(select(func.count()).select_from(WorldFact)) == facts
    assert len(session.scalars(select(RetrievalChunk.id)).all()) == passages
    assert session.scalar(select(func.count()).select_from(IdempotencyKey)) == 1
    terms = {t.term: t.df for t in session.scalars(select(RetrievalTermStat))}
    rebuild_bm25_stats(sessionmaker(session.get_bind()), WS)
    session.expire_all()
    assert {t.term: t.df for t in session.scalars(select(RetrievalTermStat))} == terms

    record = session.scalars(select(WorldRemoval).where(WorldRemoval.target_id == fact_id)).one()
    assert (record.request_id, record.actor, record.reason_kind, record.created_at) == (
        request_id,
        "user:admin",
        "personal_data",
        clock.now,
    )
    # As it was then, it can only be told that something was removed.
    past = next(f for f in world.query_facts(WS, as_of=before) if f.id == fact_id)
    assert (past.value, past.removed_at) == ("[removed]", clock.now)
    assert fact_id not in {fact.id for fact in world.query_facts(WS)}
    with pytest.raises(ConflictError, match="already removed"):
        plan_removal(world, WS, fact_id)


def test_a_removed_quote_that_ran_over_two_past_passages_is_found_at_no_date(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    store = PgVectorStore(lambda: Session(session.get_bind()), None, removal_key=lambda: KEY)
    words = QUOTE.split()
    half = len(words) // 2
    for number, piece in enumerate((words[:half], words[half:], ["Another", "paragraph."])):
        chunk = Chunk(
            content=" ".join(piece), path="cut.md", start_line=number * 9, chunk_type="markdown"
        )
        store.index(str(SOURCE), [chunk])
    store.delete_source_paths(str(SOURCE), ["cut.md"])
    # They came in one sync, as the pieces of one version do.
    now = session.scalar(select(func.now()))
    session.execute(
        update(RetrievalChunkPast).where(RetrievalChunkPast.path == "cut.md").values(created_at=now)
    )
    session.execute(update(RetrievalChunkPast).values(gone_at=now + timedelta(days=1)))
    session.commit()

    plan = plan_removal(world, WS, fact_id)
    assert plan.counts["retrieval_chunk_past"] == 3
    remove_fact(world, WS, fact_id, digest=plan.digest, reason_kind="other", actor="user:admin")
    session.commit()
    left = session.scalars(select(RetrievalChunkPast.content)).all()
    assert left == ["Another paragraph."]


@pytest.mark.parametrize("kind", ["page", "feed", "board", "added"])
def test_every_kind_of_document_is_found_at_a_past_date_until_its_words_are_removed(
    removal: tuple[Session, WorldModelService, FakeClock], kind: str
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    settings = {
        "page": {"format": "page"},
        "feed": {"format": "feed"},
        "board": {"tracker": "jira", "pm_connection_id": str(uuid.uuid4())},
        "added": {},
    }[kind]
    source = KnowledgeSource(
        workspace_id=WS,
        name=kind,
        uri=kind,
        kind="document" if kind == "added" else "url",
        config=settings,
    )
    session.add(source)
    session.flush()
    path = "added:1" if kind == "added" else "https://example.com/1"
    document = WorldDocument(
        workspace_id=WS,
        knowledge_source_id=source.id,
        source_ref=f"{kind}:1",
        path=path,
        title=f"On {QUOTE}" if kind == "added" else None,
        version=1,
        content_hash="x",
    )
    session.add(document)
    first, last = QUOTE.split(" partner ")
    index_document(world, document, f"# One\n\nHere {first}\n\n## Two\n\npartner {last}.")
    of = RetrievalChunk.knowledge_source_id == source.id
    kinds = set(session.scalars(select(RetrievalChunk.chunk_type).where(of)))
    assert kinds == {"markdown" if kind == "added" else "mcp_resource"}
    if kind != "added":  # what a sync keeps with every passage
        for row in session.scalars(select(RetrievalChunk).where(of)):
            row.chunk_metadata = {**row.chunk_metadata, "title": f"On {QUOTE}"}
    session.commit()
    then = session.scalar(select(func.clock_timestamp()))
    session.commit()  # a passage goes at the start of its transaction
    index_document(world, document, "Nothing of it is left.")
    session.commit()

    store = PgVectorStore(lambda: Session(session.get_bind()), None, removal_key=lambda: KEY)
    bm25 = KnowledgeService.from_session_factory(
        lambda: Session(session.get_bind(), expire_on_commit=False), None, None
    )
    scope = KnowledgeScope(workspace_id=WS, source_ids=[source.id], at=then)
    assert {hit.path for hit in bm25.search("zanzibarite", scope, 5)} == {path}

    plan = plan_removal(world, WS, fact_id)
    remove_fact(world, WS, fact_id, digest=plan.digest, reason_kind="other", actor="user:admin")
    session.commit()
    assert bm25.search("zanzibarite", scope, 5) == []
    assert _marked(session) == []
    assert store.source_paths(str(source.id)) == {path}


def test_a_passage_that_a_sync_moved_during_a_removal_goes_too(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    plan = plan_removal(world, WS, _spread(session, world, clock))
    session.commit()
    store = PgVectorStore(lambda: Session(session.get_bind()), None, removal_key=lambda: KEY)
    store.delete_source_paths(str(SOURCE), ["copy.md"])
    past = select(RetrievalChunkPast.content).where(RetrievalChunkPast.path == "copy.md")
    assert MARKER in session.scalars(past).one().lower()

    _rewrite_passages(world, plan)
    session.commit()
    assert session.scalars(past).all() == []


def test_a_passage_written_during_a_removal_is_not_kept_as_past(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    plan = plan_removal(world, WS, fact_id)
    remove_fact(world, WS, fact_id, digest=plan.digest, reason_kind="other", actor="user:admin")
    words = QUOTE.split()
    pieces = {
        "whole.md": [f"Late: {QUOTE}."],
        "mcp://wiki/cut": [" ".join(words[:5]), " ".join(words[5:]), "Another paragraph."],
    }
    for path, texts in pieces.items():
        for number, content in enumerate(texts):
            session.add(
                RetrievalChunk(
                    id=uuid.UUID(int=900 - 10 * number + len(texts)),  # not in their order
                    workspace_id=WS,
                    knowledge_source_id=SOURCE,
                    chunk_type="mcp_resource",
                    path=path,
                    content=content,
                    content_hash=content,
                    chunk_metadata={"chunk_index": number},
                )
            )
    session.commit()
    store = PgVectorStore(lambda: Session(session.get_bind()), None, removal_key=lambda: KEY)
    store.delete_source_paths(str(SOURCE), list(pieces))
    assert session.scalars(select(RetrievalChunkPast.content)).all() == ["Another paragraph."]


def test_a_later_quote_is_no_evidence_at_an_earlier_moment(library: Library) -> None:
    library.read("a", "Orion uses Postgres.")
    then = library.clock.now
    library.read("b", "Orion uses Postgres.")
    [fact] = [f for f in library.world.query_facts(WS) if f.phrase == "uses"]
    evidence = library.world.evidence_for
    assert [q.source_ref for q in evidence(WS, [fact.id])[fact.id]] == ["a", "b"]
    assert [q.source_ref for q in evidence(WS, [fact.id], as_of=then)[fact.id]] == ["a"]


def test_a_quote_over_two_pieces_without_lines_is_found(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    words = QUOTE.split()
    for number, content in enumerate((" ".join(words[:5]), " ".join(words[5:]), "More.")):
        session.add(
            RetrievalChunk(
                id=uuid.UUID(int=900 - number),
                workspace_id=WS,
                knowledge_source_id=SOURCE,
                chunk_type="mcp_resource",
                path="mcp://wiki/cut",
                content=content,
                content_hash=content,
                chunk_metadata={"chunk_index": number},
            )
        )
    session.commit()
    plan = plan_removal(world, WS, fact_id)
    assert {uuid.UUID(int=900), uuid.UUID(int=899)} <= set(plan.rows["retrieval_chunk"])
    assert uuid.UUID(int=898) not in plan.rows["retrieval_chunk"]


def _match_of(*quotes: str) -> _Match:
    hashes = [digest for quote in quotes for digest in Removals(KEY).quote(quote)]
    return _Match(
        Removals(KEY, [{"quotes": hashes}]), frozenset(), frozenset(), [needle(q) for q in quotes]
    )


def _versions(random: Random, count: int) -> list[RetrievalChunkPast | RetrievalChunk]:
    """The passages of one document of which every version changes a piece or two."""
    words = ["one", "two", "three", "four", "five", "six"]
    current: list[dict[str, Any]] = []
    rows: list[RetrievalChunkPast | RetrievalChunk] = []
    for version in range(count):
        now = T0 + timedelta(days=version)
        for _ in range(random.randint(1, 2)):
            line = random.randint(1, 5)
            for old in [one for one in current if one["start_line"] == line]:
                current.remove(old)
                rows.append(RetrievalChunkPast(**old, gone_at=now))
            if random.random() < 0.8:
                said = " ".join(random.choices(words, k=random.randint(1, 4)))
                head = random.choice(["", "a.md > Top\n"])
                current.append(
                    {
                        "id": uuid.uuid4(),
                        "content": head + said,
                        "start_line": line,
                        "created_at": now,
                        "chunk_metadata": {},
                    }
                )
    return rows + [RetrievalChunk(**one) for one in current]


def test_the_short_way_through_the_versions_finds_what_the_long_one_does() -> None:
    match = _match_of("one two three", "four five six one")
    found = 0
    for seed in range(60):
        rows = _versions(Random(seed), 25)
        past = {row.id for row in rows if isinstance(row, RetrievalChunkPast)}
        everywhere: set[uuid.UUID] = set()
        for moment in {row.created_at for row in rows} | {
            row.gone_at for row in rows if isinstance(row, RetrievalChunkPast)
        }:
            then = [
                row
                for row in rows
                if row.created_at <= moment
                and (not isinstance(row, RetrievalChunkPast) or moment < row.gone_at)
            ]
            everywhere |= set(_masked(match, "a.md", sorted(then, key=in_document)))
        assert set(_masked_then(match, "a.md", rows)) == everywhere & past, seed
        found += len(everywhere & past)
    assert found > 20


def test_a_past_row_cut_in_many_pieces_repeats_no_cell_of_a_removed_quote() -> None:
    said = " ".join(f"w{number:03}" for number in range(300))
    table = f"| Name | Login | Notes |\n|---|---|---|\n| Jane Smith | jane.smith | {said} |"
    rows = [
        RetrievalChunkPast(
            id=uuid.uuid4(),
            content=chunk.content,
            start_line=chunk.start_line,
            end_line=chunk.end_line,
            chunk_metadata={"chunk_index": number},
            created_at=T0,
            gone_at=T0 + timedelta(days=1),
        )
        for number, chunk in enumerate(chunk_markdown("a.md", table, max_chars=300))
    ]
    quote = "Smith | jane.smith | " + said[:300]
    left = _masked_then(_match_of(quote), "a.md", rows)
    assert len(left) == len(rows) > 5
    assert not any("mith" in text for text in left.values())


def test_thousands_of_versions_are_not_each_read_in_full(monkeypatch: pytest.MonkeyPatch) -> None:
    def row(line: int, text: str, day: int) -> dict[str, Any]:
        return {
            "id": uuid.uuid4(),
            "content": text,
            "start_line": line,
            "created_at": T0 + timedelta(days=day),
            "chunk_metadata": {},
        }

    filler = "other words " * 20
    rows: list[Any] = [
        RetrievalChunkPast(**row(0, f"Once: {QUOTE}. {filler}", 0), gone_at=T0 + timedelta(days=9)),
        *(RetrievalChunk(**row(line, filler, 0)) for line in range(1, 20)),
        *(
            RetrievalChunkPast(
                **row(20, f"{filler} {day}", day), gone_at=T0 + timedelta(days=day + 1)
            )
            for day in range(3000)
        ),
    ]
    read = 0
    real = removal_module._masked

    def counted(match: _Match, path: str | None, near: Any) -> dict[uuid.UUID, str]:
        nonlocal read
        read += len(near)
        return real(match, path, near)

    monkeypatch.setattr(removal_module, "_masked", counted)
    assert set(_masked_then(_match_of(QUOTE), "a.md", rows)) == {rows[0].id}
    assert read <= 4


def test_removing_a_fact_blanks_what_a_model_said_of_it_to_suggest_a_merge(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    """The reason is in the model's words, and names no fact."""
    session, world, _ = removal

    def said(subject: str, value: str) -> uuid.UUID:
        given = StatementInput(phrase="is in", subject_name=subject, value=value)
        return world.assert_input(WS, given, source_kind=SourceKind.PERSON, actor="user:a").fact.id

    gone = said("Northwind Health", "Zanzibar")
    for subject in ("NH", "Globex Lab", "GL"):
        said(subject, "Oslo")
    pairs = pairs_to_ask(world, WS, changed_things(world, WS, embedded=False))
    assert len(pairs) == 2
    why = "Both have their office in Zanzibar."
    record_answers(world, WS, [Answer(pair, "same", why) for pair in pairs], embedded=False)

    digest = plan_removal(world, WS, gone).digest
    remove_fact(world, WS, gone, digest=digest, reason_kind="other", actor="user:admin")
    session.commit()
    about = {
        (proposal.rationale, proposal.status.value, bool(proposal.payload))
        for proposal in world.list_proposals(WS, kinds=["merge"])
    }
    # The other pair is of other things, so what is said there is not of this fact.
    assert about == {("[removed]", "rejected", False), (why, "proposed", True)}


def test_what_was_removed_does_not_come_back(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    digest = plan_removal(world, WS, fact_id).digest
    remove_fact(world, WS, fact_id, digest=digest, reason_kind="other", actor="user:admin")
    session.commit()
    engine = session.get_bind()
    assert isinstance(engine, Engine)

    store = PgVectorStore(lambda: Session(engine), None, removal_key=lambda: KEY)
    full_sync(store, str(SOURCE), {"a.md": f"{DOCUMENT}\n\nMore.", "new.md": QUOTE.upper()})
    ref = document_ref(SOURCE, "a.md")
    again = world.ingest(WS, source_ref=ref, title="Partners", text=DOCUMENT, actor="reader")
    world.derive(WS, actor="rules")
    session.commit()
    assert again.drops_by_reason == {"removed": 2}
    assert _marked(session) == []

    same = StatementInput(phrase="partner of", subject_name="Acme", object_name="Zanzibarite Ltd")
    with pytest.raises(RemovedError):
        world.assert_input(WS, same, source_kind=SourceKind.PERSON, actor="user:b")
    session.rollback()
    with pytest.raises(RemovedError):
        world.create_proposal(WS, same, proposer_kind=SourceKind.AGENT, proposer="agent")
    session.rollback()
    # Others may still speak of both.
    fine = StatementInput(phrase="rents to", subject_name="Acme", object_name="Zanzibarite Ltd")
    assert world.assert_input(WS, fine, source_kind=SourceKind.PERSON, actor="user:b").created


def test_a_removal_is_of_what_was_shown(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    shown = plan_removal(world, WS, fact_id)
    world.assert_input(
        WS,
        StatementInput(phrase="visits", subject_name="Ben", object_name="Zanzibarite Ltd"),
        source_kind=SourceKind.PERSON,
        actor="user:b",
    )
    with pytest.raises(RemovalChangedError) as caught:
        remove_fact(world, WS, fact_id, digest=shown.digest, reason_kind="other", actor="user:a")
    visits = next(f for f in caught.value.plan.optional if f.phrase == "visits")
    assert visits.id not in {fact.id for fact in caught.value.plan.facts}
    # The thing is still spoken of, so it keeps its name unless that is ticked as well.
    assert caught.value.plan.rows["world_entity"] == ()
    ticked = plan_removal(world, WS, fact_id, also=[visits.id])
    assert visits.id in {fact.id for fact in ticked.facts}
    assert len(ticked.rows["world_entity"]) == 1


_BLANKING = {
    "world_fact": "phrase = '[removed]', value = '[removed]', predicate_key = NULL, "
    "object_id = NULL, qualifiers = '{}', valid_from = NULL, valid_from_precision = 'unknown', "
    "valid_to = NULL, valid_to_precision = 'unknown', dedup_key = 'removed:' || id, "
    "removed_at = now(), invalidated_at = now(), invalidated_reason = 'removed'",
    "world_evidence": "quote = '[removed]', source_ref = '[removed]', doc_time = NULL, "
    "document_id = NULL",
    "world_extraction_drop": "item = NULL, source_ref = '[removed]'",
    "world_decision": "title = '[removed]', outcome = '[removed]', links = '{}'",
    "world_opinion": "reason = '[removed]'",
}


@pytest.mark.parametrize("table", _BLANKING)
def test_the_database_blanks_a_row_once_and_only_on_record(
    removal: tuple[Session, WorldModelService, FakeClock], table: str
) -> None:
    session, world, clock = removal
    fact_id = _spread(session, world, clock)
    row_id = (
        fact_id
        if table == "world_fact"
        else session.execute(text(f"SELECT id FROM {table} ORDER BY (CAST(id AS text))"))
        .scalars()
        .first()
    )
    blank = _BLANKING[table]

    def change(sql: str, *, refused: str | None = None) -> None:
        statement = text(f"UPDATE {table} SET {sql} WHERE id = :id")
        if refused is None:
            session.execute(statement, {"id": row_id})
            session.commit()
            return
        with pytest.raises(DBAPIError, match=refused):
            session.execute(statement, {"id": row_id})
        session.rollback()

    change(blank, refused="on record")
    record = WorldRemoval(
        workspace_id=WS,
        request_id=uuid.uuid4(),
        target_table=table,
        target_id=row_id,
        actor="user:a",
        reason_kind="other",
        fingerprints={},
    )
    session.add(record)
    session.commit()
    change(f"{blank}, created_at = now()", refused="may only be blanked")
    change(blank.replace("'[removed]'", "'gone'", 1), refused="may only be blanked")
    change(blank)
    change(blank.replace("now()", "now() + interval '1 day'"), refused="already removed")
    for sql in ("UPDATE world_removal SET actor = 'x'", "DELETE FROM world_removal"):
        with pytest.raises(DBAPIError, match="append-only"):
            session.execute(text(sql))
        session.rollback()


# --- versions of a document (#761) ------------------------------------------- #


def _states(text_: str) -> str:
    """The reply of a model that finds every "Subject verb Value." line of a page."""
    said = (line.rstrip(".").split() for line in text_.splitlines() if line.endswith("."))
    return json.dumps(
        {
            "statements": [
                {"quote": " ".join(w), "subject": w[0], "phrase": w[1], "value": w[2]}
                for w in said
                if len(w) == 3
            ]
        }
    )


class Library:
    """Documents being read, changed and deleted."""

    def __init__(self, session: Session, clock: FakeClock) -> None:
        self.session, self.clock = session, clock
        self.world = WorldModelService(
            WorldRepository(session, removal_key=lambda: KEY),
            model_client=self.Reader(),
            clock=clock,
        )

    class Reader(FakeModelClient):
        def complete(self, request: ModelRequest) -> ModelResponse:
            page = request.messages[-1].content
            page = page if isinstance(page, str) else repr(page)
            return ModelResponse(content=_states(page))

    def read(self, ref: str, *lines: str) -> WorldDocument:
        self.clock.tick(days=1)
        text_ = "\n\n".join(lines)
        result = self.world.ingest(WS, source_ref=ref, title=ref, text=text_, actor="reader")
        self.session.commit()
        return self.session.get_one(WorldDocument, result.document_id)

    def facts(self) -> dict[str, str | None]:
        """Each statement but a name, and why it was withdrawn."""
        self.session.expire_all()
        rows = self.session.scalars(select(WorldFact).order_by(WorldFact.created_at))
        return {
            f"{row.phrase} {row.value}": row.invalidated_reason
            for row in rows
            if row.predicate_key != "known_as"
        }


@pytest.fixture
def library(pg_database: Engine) -> Iterator[Library]:
    with sessionmaker(bind=pg_database, expire_on_commit=False)() as session:
        session.add(Workspace(id=WS, name="W", slug="w"))
        session.add(
            KnowledgeSource(
                id=SOURCE, workspace_id=WS, name="docs", kind="repo", uri="docs", config={}
            )
        )
        session.commit()
        yield Library(session, FakeClock())


def test_a_fact_goes_when_the_last_document_that_states_it_drops_it(library: Library) -> None:
    library.read("a", "Orion uses Postgres.", "Orion costs 40.")
    library.read("b", "Orion uses Postgres.", "Orion employs Ada.")

    library.read("a", "Orion costs 40.")
    assert library.facts() == {"uses Postgres": None, "costs 40": None, "employs Ada": None}

    # Spaced anew, the same words are still there.
    library.read("b", "Orion\nuses   Postgres.")
    assert library.facts() == {"uses Postgres": None, "costs 40": None, "employs Ada": "unstated"}

    library.read("b", "Nothing of it.")
    assert library.facts()["uses Postgres"] == "unstated"


def test_two_documents_that_drop_a_fact_at_once_leave_none_of_it(
    library: Library, pg_database: Engine
) -> None:
    for ref in "ab":
        library.read(ref, "Orion uses Postgres.")

    def drop(number: int) -> int:
        with Session(pg_database, expire_on_commit=False) as session:
            document = WorldDocument(
                workspace_id=WS,
                source_ref="ab"[number],
                version=2,
                content_hash="x",
                text="Gone.",
                status="done",
            )
            session.add(document)
            session.flush()
            result = WorldModelService(WorldRepository(session)).store_reading(
                WS,
                Reading(0, (), ()),
                source_ref=document.source_ref,
                actor="reader",
                document_id=document.id,
            )
            session.commit()
            return result.facts_withdrawn

    assert sum(_at_once(drop, 2)) >= 1
    assert library.facts() == {"uses Postgres": "unstated"}


def test_a_fact_with_a_person_behind_it_or_an_end_is_never_withdrawn(library: Library) -> None:
    library.read(
        "a", "Orion uses Postgres.", "Orion costs 40.", "Orion employs Ada.", "Orion runs Linux."
    )
    world = library.world

    def said(phrase: str, value: str, **more: str) -> StatementInput:
        return StatementInput(phrase=phrase, subject_name="Orion", value=value, **more)  # type: ignore[arg-type]

    # One a person entered too, one they accepted, one they corrected, and one that ended.
    by_person = {"source_kind": SourceKind.PERSON, "actor": "user:a"}
    assert not world.assert_input(WS, said("uses", "Postgres"), **by_person).created  # type: ignore[arg-type]
    proposal = world.create_proposal(
        WS, said("costs", "40"), proposer_kind=SourceKind.AGENT, proposer="agent", rationale="r"
    )
    world.decide_proposal(WS, proposal.id, decider="user:a", accept=True)
    facts = {fact.phrase: fact for fact in world.query_facts(WS)}
    world.supersede(WS, facts["employs"].id, said("employs", "Ben"), **by_person)  # type: ignore[arg-type]
    world.repository.invalidate_fact(
        WS, facts["runs"].id, reason=InvalidatedReason.SUPERSEDED, now=library.clock.now
    )
    library.clock.tick(days=1)
    ended, _ = world.repository.insert_fact(
        WS,
        replace(facts["runs"].to_statement(), valid_to=WorldBound(T0, Precision.DAY)),
        source_kind=SourceKind.DOCUMENT,
        actor="reader",
        now=library.clock.now,
    )
    document = library.session.scalars(select(WorldDocument)).one()
    world.repository.insert_evidence(
        WS,
        fact_id=ended.id,
        source_ref="a",
        chunk_index=9,
        quote="Orion runs Linux",
        start_offset=0,
        end_offset=1,
        doc_time=None,
        document_id=document.id,
        now=library.clock.now,
    )
    library.session.commit()

    library.read("a", "Nothing of it.")
    delete_document(world, document, actor="user:a")
    library.session.commit()

    library.session.expire_all()
    live = {
        (fact.phrase, fact.value)
        for fact in library.session.scalars(select(WorldFact))
        if fact.invalidated_at is None and fact.predicate_key != "known_as"
    }
    # Deleting the document takes the ended one: it was history of that document alone.
    assert live == {("uses", "Postgres"), ("costs", "40"), ("employs", "Ben")}
    assert library.facts()["runs Linux"] == "source_deleted"


def test_a_failed_page_withdraws_nothing(library: Library) -> None:
    library.read("a", "Orion uses Postgres.")
    library.world._model_client = FakeModelClient([RuntimeError("down")])
    library.read("a", "Orion uses SQLite.")
    assert library.facts() == {"uses Postgres": None}


def test_the_text_of_old_versions_goes_unless_a_fact_quotes_it(library: Library) -> None:
    library.read("a", "Orion uses Postgres.", "First draft.")
    for number in range(2, 9):
        library.read("a", f"Orion costs {number}.", "Orion uses Postgres.")

    def kept() -> list[int]:
        library.session.expire_all()
        rows = library.session.scalars(select(WorldDocument).order_by(WorldDocument.version))
        return [row.version for row in rows if row.text is not None]

    assert kept() == [1, 2, 3, 4, 5, 6, 7, 8]  # every one is quoted: "Orion uses Postgres"
    fact = next(f for f in library.world.query_facts(WS) if f.phrase == "uses")
    library.world.retract(WS, fact.id, actor="user:a")
    library.read("a", "Orion costs 9.")
    assert kept() == [5, 6, 7, 8, 9]
    prune_versions(library.session, WorldDocument.workspace_id == WS, keep=2)
    library.session.commit()
    assert kept() == [8, 9]
    # The one read last keeps its text, whatever came after it.
    library.session.add(
        WorldDocument(
            workspace_id=WS, source_ref="a", version=10, content_hash="x", status="failed", text="!"
        )
    )
    library.session.flush()
    prune_versions(library.session, WorldDocument.workspace_id == WS, keep=1)
    library.session.commit()
    assert kept() == [9, 10]


def test_a_deleted_document_comes_back_with_its_facts(
    library: Library, pg_database: Engine
) -> None:
    store = PgVectorStore(
        lambda: Session(pg_database, expire_on_commit=False), None, removal_key=lambda: KEY
    )
    files = {"a.md": "Orion uses Postgres.\n\nOrion costs 40.", "b.md": "Orion costs 40."}
    full_sync(store, str(SOURCE), files)
    for path, text_ in files.items():
        row = library.read(document_ref(SOURCE, path), *text_.split("\n\n"))
        row.knowledge_source_id, row.path = SOURCE, path
    library.session.commit()
    world, session = library.world, library.session
    document = session.scalars(select(WorldDocument).where(WorldDocument.path == "a.md")).one()

    withdrawn = delete_document(world, document, actor="user:a")
    session.commit()
    assert [fact.phrase for fact in withdrawn if fact.predicate_key is None] == ["uses"]
    assert library.facts() == {"uses Postgres": "source_deleted", "costs 40": None}
    assert store.source_paths(str(SOURCE)) == {"b.md"}
    with pytest.raises(ConflictError, match="deleted already"):
        delete_document(world, document, actor="user:a")
    session.rollback()
    full_sync(store, str(SOURCE), files)
    assert store.source_paths(str(SOURCE)) == {"b.md"}  # a later sync leaves it out

    library.clock.tick(days=30)
    again = restore_document(world, document)
    session.commit()
    assert [fact.supersedes_id for fact in again] == [fact.id for fact in withdrawn]
    live = [f for f in world.query_facts(WS) if f.phrase == "uses"]
    assert [f.value for f in live] == ["Postgres"]
    quotes = world.evidence_for(WS, [live[0].id])[live[0].id]
    assert [(q.quote, q.document_id) for q in quotes] == [("Orion uses Postgres", document.id)]
    assert store.source_paths(str(SOURCE)) == {"a.md", "b.md"}
    with pytest.raises(ConflictError, match="not deleted"):
        restore_document(world, document)
    session.rollback()

    delete_document(world, document, actor="user:a")
    session.commit()
    library.clock.tick(days=31)
    with pytest.raises(ConflictError, match="30 days"):
        restore_document(world, document)
    session.rollback()
    store.delete_source_paths(str(SOURCE), ["b.md"])  # as a sync does
    forget_deleted(session, now=library.clock.now)
    session.commit()
    session.expire_all()
    assert session.get_one(WorldDocument, document.id).text is None
    # No past date finds it any more, but one still finds what a sync took out (#781).
    assert set(session.scalars(select(RetrievalChunkPast.path))) == {"b.md"}


@pytest.mark.parametrize("path", ["2026/entry-1", "mcp://entry", "https://example.com/1"])
def test_a_feeds_entry_comes_back_as_what_it_was_whatever_its_id_looks_like(
    library: Library, path: str
) -> None:
    session = library.session
    source = session.get_one(KnowledgeSource, SOURCE)
    source.kind, source.config = "url", {"format": "json_feed"}
    document = library.read(document_ref(SOURCE, path), "Orion costs 40.")
    document.knowledge_source_id, document.path = SOURCE, path
    session.commit()
    delete_document(library.world, document, actor="user:a")
    restore_document(library.world, document)
    session.commit()
    [row] = session.scalars(select(RetrievalChunk).where(RetrievalChunk.path == path))
    assert (row.chunk_type, row.language) == ("mcp_resource", "text/markdown")


def test_what_was_removed_for_good_stays_away_when_a_document_comes_back(
    library: Library,
) -> None:
    document = library.read("a", "Orion uses Postgres.", "Orion costs 40.")
    world, session = library.world, library.session
    delete_document(world, document, actor="user:a")
    session.commit()
    library.clock.tick(days=1)
    gone = session.scalars(select(WorldFact).where(WorldFact.phrase == "uses")).one()
    plan = plan_removal(world, WS, gone.id)
    remove_fact(world, WS, gone.id, digest=plan.digest, reason_kind="other", actor="user:a")
    session.commit()

    restore_document(world, document)
    session.commit()
    live = [f for f in world.query_facts(WS) if f.predicate_key != "known_as"]
    assert [(f.phrase, f.value) for f in live] == [("costs", "40")]


def test_a_document_goes_into_search_after_a_removal_that_is_under_way(
    pg_factory: sessionmaker[Session],
) -> None:
    """Or the removal would look before the passages are there, and leave its words in them."""
    workspace_id = _workspace(pg_factory)
    with pg_factory() as session:
        world = WorldModelService(WorldRepository(session))
        row, _ = add_document(world, workspace_id, text="Acme runs billing.", added_by="someone")
        document_id = row.id
        session.commit()
    with pg_factory() as removing, pg_factory() as sweep:
        WorldRepository(removing).lock_names(workspace_id)
        sweep.execute(text("SET LOCAL lock_timeout = '300ms'"))
        with pytest.raises(OperationalError, match="lock timeout"):
            index_added(WorldModelService(WorldRepository(sweep)), document_id)


def test_two_who_add_the_same_document_at_once_get_one(pg_factory: sessionmaker[Session]) -> None:
    workspace_id = _workspace(pg_factory)

    def add(_number: int) -> tuple[uuid.UUID, bool]:
        with pg_factory() as session:
            world = WorldModelService(WorldRepository(session))
            row, created = add_document(
                world, workspace_id, text="Acme runs billing.", added_by="someone"
            )
            session.commit()
            return row.id, created

    answers = _at_once(add, 4)

    assert len({document_id for document_id, _ in answers}) == 1
    assert sorted(created for _, created in answers) == [False, False, False, True]
    with pg_factory() as session:
        of = KnowledgeSource.workspace_id == workspace_id
        assert session.scalar(select(func.count()).select_from(KnowledgeSource).where(of)) == 1


def test_a_new_things_likest_are_found_by_the_index_and_only_in_its_workspace(
    pg_factory: sessionmaker[Session],
) -> None:
    """Of 10,000 things, with 1,000 in another workspace that are all more like it."""
    mine, theirs = _workspace(pg_factory), _workspace(pg_factory)
    table = Base.metadata.tables["world_entity_vector"]
    [index] = [i for i in table.indexes if i.name == "ix_world_entity_vector_embedding"]
    rows = text(
        "WITH thing AS (INSERT INTO world_entity (id, workspace_id, label, described) "
        "SELECT gen_random_uuid(), :ws, :label || n, false FROM generate_series(1, :count) n "
        "RETURNING id) INSERT INTO world_entity_vector (id, workspace_id, entity_id, text_hash, "
        "embedding) SELECT gen_random_uuid(), :ws, id, 'x', ("
        # Of no thing in particular, but named, so that every row gets its own numbers.
        "SELECT array_agg(:middle + (random() - 0.5) * :spread) FROM generate_series(1, 1536) "
        "WHERE thing.id IS NOT NULL)::vector FROM thing"
    )
    with pg_factory() as session:
        index.drop(session.connection())  # it is quicker to build at once
        for ws, label, count, middle, spread in (
            (mine, "Other ", 9_996, 0, 1),
            (mine, "Like ", 3, 1, 1),
            (mine, "New ", 1, 1, 0),
            (theirs, "Theirs ", 1_000, 1, 0.1),
        ):
            values = {"ws": ws, "label": label, "count": count, "middle": middle}
            session.execute(rows, values | {"spread": spread})
        session.execute(text("SET LOCAL maintenance_work_mem = '512MB'"))
        index.create(session.connection())
        session.commit()
        session.execute(text("ANALYZE world_entity_vector"))

        labels = {entity.id: entity.label for entity in session.scalars(select(WorldEntity))}
        new = next(entity_id for entity_id, label in labels.items() if label == "New 1")
        asked: list[tuple[str, object]] = []

        def keep(_c: object, _cur: object, statement: str, values: object, *_: object) -> None:
            asked.append((statement, values))

        event.listen(session.connection(), "before_cursor_execute", keep)
        found = nearest(WorldModelService(WorldRepository(session)), mine, new)
        # The index is approximate, and built from random numbers: now and then it misses one.
        assert {labels[i] for i in found} & {"Like 1", "Like 2", "Like 3"}
        assert not any(labels[i].startswith("Theirs") for i in found)

        statement, bound = next(item for item in reversed(asked) if "<=>" in item[0])
        explain = session.connection().exec_driver_sql(f"EXPLAIN {statement}", bound)
        plan = "\n".join(explain.scalars())
        assert "Index Scan using ix_world_entity_vector_embedding" in plan
        assert "Seq Scan" not in plan


# --- what values mean (#769) -------------------------------------------------- #


def test_facts_from_before_values_had_types_read_the_same(
    library: Library, pg_database: Engine
) -> None:
    world, session = library.world, library.session
    world.create_relation(
        WS, key="weighs", label="weighs", kind=RelationKind.STATE, range_class="value"
    )

    def weigh(value: str) -> FactData:
        library.clock.tick(minutes=1)
        said = StatementInput(
            phrase="weighs", predicate_key="weighs", subject_name="Orion", value=value
        )
        fact = world.assert_input(WS, said, source_kind=SourceKind.PERSON, actor="user:a").fact
        session.commit()
        return fact

    old = weigh("5 kg")
    decided = world.record_decision(WS, title="Ship it", actor="user:a", fact_ids=[old.id])
    library.read("notes", "Orion costs 40.")
    before = world.query_facts(WS)
    relations = world.list_relations(WS)
    session.rollback()

    migration = _load_migration("0108_world_values")
    for step in (migration.downgrade, migration.upgrade):
        with (
            pg_database.begin() as connection,
            Operations.context(MigrationContext.configure(connection)),
        ):
            step()
    session.expire_all()
    assert world.query_facts(WS) == before
    assert world.list_relations(WS) == relations

    # Giving the relation a type changes no fact, until one is stated again.
    weighs = world.get_relation(WS, "weighs")
    assert weighs is not None
    world.update_relation(WS, replace(weighs, value_type=ValueType.AMOUNT, value_unit="kg"))
    session.commit()
    assert world.query_facts(WS) == before
    again = weigh("5 kg")
    assert (again.supersedes_id, again.value) == (old.id, "5 kg")
    assert again.value_norm == {"type": "amount", "n": "5000", "unit": "g"}
    assert weigh("5000 g").id == again.id  # the index holds what it means, not its words
    assert not world.decision_drift(WS, decided.id).drifted, "it says what it said"
    assert world.changes_behind(WS, [decided]) == {}
    # One that says something else has changed.
    six = StatementInput(phrase="weighs", predicate_key="weighs", subject_name="Orion", value="6 t")
    last = world.supersede(WS, again.id, six, source_kind=SourceKind.PERSON, actor="user:a").fact
    session.commit()
    [item] = world.decision_drift(WS, decided.id).items
    assert (item.status, item.superseded_by) == ("superseded", last.id)
    [change] = world.changes_behind(WS, [decided])[decided.id]
    assert change.now is not None and change.now.value == "6 t"

    # A removal blanks what it meant too.
    plan = plan_removal(world, WS, again.id)
    remove_fact(world, WS, again.id, digest=plan.digest, reason_kind="other", actor="user:a")
    session.commit()
    row = session.get_one(WorldFact, again.id, populate_existing=True)
    assert (row.value, row.value_norm) == ("[removed]", None)


# --- people's own rules (#770) ------------------------------------------------ #

RISK = RuleDefinition.model_validate(
    {
        "class": "firm",
        "when": {
            "match": "all",
            "conditions": [
                {"field": "contract", "op": "is_null"},
                {"field": "owes.sum", "op": "gt", "value": 10_000},
            ],
        },
        "then": {"label": "at risk"},
    }
)


@pytest.fixture
def firms(library: Library) -> Library:
    """Acme owes 9,000 and 3,000 and has no contract; Globex owes nothing."""
    world = library.world
    world.create_class(WS, key="firm", label="Firm")
    world.create_class(WS, key="supplier", label="Supplier", parent_keys=["firm"])
    for key in ("contract", "owes"):
        world.create_relation(
            WS,
            key=key,
            label=key,
            kind=RelationKind.STATE,
            **({"value_type": ValueType.AMOUNT, "value_unit": "EUR"} if key == "owes" else {}),
        )
    for label, kind in (("Acme", "supplier"), ("Globex", "firm"), ("Ada", None)):
        world.repository.insert_entity(WS, label=label, type_key=kind, now=library.clock())
    _say(library, "owes", "€9000")
    _say(library, "owes", "€3000")
    library.session.commit()
    return library


def _say(library: Library, key: str, value: str, thing: str = "Acme", **more: Any) -> FactData:
    library.clock.tick(minutes=1)
    ids = {entity.label: entity.id for entity in library.world.search_entities(WS)}
    given = StatementInput(
        subject_id=ids[thing], phrase=key, predicate_key=key, value=value, **more
    )
    return library.world.assert_input(WS, given, source_kind=SourceKind.PERSON, actor="user:a").fact


def _labels(library: Library) -> list[FactData]:
    library.session.commit()
    library.clock.tick(minutes=1)
    return [f for f in library.world.query_facts(WS, at=FUTURE) if f.predicate_key == "label"]


def test_what_a_rule_gives_comes_with_its_facts_and_goes_with_them(firms: Library) -> None:
    world = firms.world
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK)
    assert world.derive(WS, actor="rules").created == 0  # it is off until it is switched on
    rules.update_rule(world, WS, "risk", name="Risk", definition=RISK, enabled=True)
    assert world.derive(WS, actor="rules").created == 1

    [risk] = _labels(firms)
    owed = {f.value: f for f in world.query_facts(WS, at=FUTURE) if f.predicate_key == "owes"}
    why = world.why(WS, [risk])[risk.id]
    assert (risk.value, why.rule) == ("at risk", "rule:risk")
    assert {fact.value for fact in why.premises} == {"€9000", "€3000"}
    again = world.derive(WS, actor="rules")
    assert (again.created, again.invalidated) == (0, 0)

    # It still holds, of other facts: the proof is of those.
    _say(firms, "owes", "€8000")
    world.derive(WS, actor="rules")
    [risk] = _labels(firms)
    assert len(world.why(WS, [risk])[risk.id].premises) == 3

    # One goes: what is left still makes it so, until that goes too.
    world.retract(WS, owed["€9000"].id, actor="user:a")
    world.derive(WS, actor="rules")
    assert len(_labels(firms)) == 1  # 8,000 and 3,000
    world.retract(WS, owed["€3000"].id, actor="user:a")
    world.derive(WS, actor="rules")
    assert _labels(firms) == []
    _say(firms, "owes", "€4000")
    world.derive(WS, actor="rules")
    assert len(_labels(firms)) == 1
    _say(firms, "contract", "C-1")
    world.derive(WS, actor="rules")
    assert _labels(firms) == []


def test_switching_a_rule_off_or_removing_it_withdraws_what_it_gave(firms: Library) -> None:
    world = firms.world
    owes = RISK.model_copy(update={"then": RuleThen(label="owes")})
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    rules.create_rule(world, WS, key="owes", name="Owes", definition=owes, enabled=True)
    world.derive(WS, actor="rules")
    assert {fact.value for fact in _labels(firms)} == {"at risk", "owes"}
    rules.update_rule(world, WS, "risk", name="Risk", definition=RISK, enabled=False)
    world.derive(WS, actor="rules")
    assert {fact.value for fact in _labels(firms)} == {"owes"}
    rules.delete_rule(world, WS, "owes")
    world.derive(WS, actor="rules")
    assert _labels(firms) == []


def test_a_rule_answers_for_a_past_moment_and_for_what_was_known_then(firms: Library) -> None:
    world, day = firms.world, datetime(2025, 3, 1, tzinfo=UTC)
    before = firms.clock()
    _say(firms, "contract", "C-1", valid_from_text="2025-03-01")
    firms.session.commit()
    firms.clock.tick(minutes=1)
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK)

    def matched(**when: datetime) -> int:
        return len(rules.rule_matches(world, WS, key="risk", **when).matches)

    assert (matched(), matched(at=day - timedelta(days=1)), matched(as_of=before)) == (0, 1, 1)


def test_a_rule_that_hits_a_limit_keeps_what_it_gave_and_says_so(
    firms: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = firms.world
    owes = RISK.model_copy(update={"then": RuleThen(label="owes"), "kind": "supplier"})
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    rules.create_rule(world, WS, key="owes", name="Owes", definition=owes, enabled=True)
    world.derive(WS, actor="rules")
    monkeypatch.setattr(rules, "MAX_THINGS", 1)  # two firms, of which one supplier
    result = world.derive(WS, actor="rules")
    assert (result.capped, result.invalidated) == (("rule:risk",), 0)
    assert {fact.value for fact in _labels(firms)} == {"at risk", "owes"}
    problems = {row.key: row.problem for row in rules.list_rules(world, WS)}
    assert problems == {"risk": "it looks at more than 1 things", "owes": None}


def test_others_can_write_while_the_rules_are_worked_out(
    firms: Library, pg_database: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, run = firms.world, rules.run_rules
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    firms.session.commit()
    [owed, _] = [f for f in world.query_facts(WS, at=FUTURE) if f.predicate_key == "owes"]

    def meanwhile(*args: Any, **more: Any) -> rules.RuleRun:
        found = run(*args, **more)
        with Session(pg_database) as session:
            session.execute(text("SET LOCAL lock_timeout = '2s'"))
            other = WorldModelService(WorldRepository(session), clock=firms.clock)
            other.repository.lock_names(WS)
            other.retract(WS, owed.id, actor="user:b")
            session.commit()
        return found

    world.settle(WS)
    firms.session.commit()
    monkeypatch.setattr(rules, "run_rules", meanwhile)
    assert world.derive(WS, actor="rules").created == 0, "it rests on a fact that went"
    assert _labels(firms) == []


def test_a_rule_waits_for_the_one_it_needs_and_keeps_what_it_gave(
    firms: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = firms.world
    safe = RuleDefinition.model_validate(
        {
            "class": "supplier",
            "when": {"conditions": [{"field": "label", "op": "ne", "value": "at risk"}]},
            "then": {"label": "safe"},
        }
    )
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    rules.create_rule(world, WS, key="safe", name="Safe", definition=safe, enabled=True)
    world.derive(WS, actor="rules")
    assert {fact.value for fact in _labels(firms)} == {"at risk"}
    monkeypatch.setattr(rules, "MAX_THINGS", 1)  # two firms, of which one supplier
    assert world.derive(WS, actor="rules").capped == ("rule:risk", "rule:safe")
    assert {fact.value for fact in _labels(firms)} == {"at risk"}
    asked = rules.rule_matches(world, WS, key="safe")
    assert (asked.matches, "'risk'" in (asked.problem or "")) == ((), True)


def test_a_workspace_has_only_so_many_rules(
    firms: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rules, "MAX_RULES", 1)
    rules.create_rule(firms.world, WS, key="risk", name="Risk", definition=RISK)
    with pytest.raises(WorldValidationError, match="at most 1 rules"):
        rules.create_rule(firms.world, WS, key="more", name="More", definition=RISK)


def test_a_label_can_come_back_after_one_of_its_facts_was_removed_for_good(
    firms: Library,
) -> None:
    session = firms.session
    world = _world(session, firms.clock)
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    said = _say(firms, "label", "at risk", thing="Globex")
    _say(firms, "owes", "€20000")
    world.derive(WS, actor="rules")
    session.commit()
    [gone] = [f for f in world.query_facts(WS, at=FUTURE) if f.value == "€9000"]
    [label] = [f for f in _labels(firms) if f.id != said.id]

    plan = plan_removal(world, WS, gone.id)
    assert label.id in {fact.id for fact in plan.facts}
    assert said.id not in {fact.id for fact in (*plan.facts, *plan.optional)}
    assert plan.rows["world_rule"] == (), "that it gives a label says nothing of the fact"
    remove_fact(world, WS, gone.id, digest=plan.digest, reason_kind="other", actor="user:a")
    session.commit()
    assert [fact.id for fact in _labels(firms)] == [said.id]
    world.derive(WS, actor="rules")
    assert len(_labels(firms)) == 2, "20,000 and 3,000 still make it so"

    # One a person chose stays away, whatever a rule says.
    [again] = [f for f in _labels(firms) if f.id != said.id]
    plan = plan_removal(world, WS, again.id)
    remove_fact(world, WS, again.id, digest=plan.digest, reason_kind="other", actor="user:a")
    world.derive(WS, actor="rules")
    assert [fact.id for fact in _labels(firms)] == [said.id]


def test_a_rule_that_repeats_what_is_removed_is_blanked_and_switched_off(
    firms: Library,
) -> None:
    session = firms.session
    world = _world(session, firms.clock)
    world.create_relation(WS, key="city", label="city", kind=RelationKind.STATE)
    gone = _say(firms, "city", "Zanzibarite")
    near = RuleDefinition.model_validate(
        {
            "class": "firm",
            "when": {
                "conditions": [{"field": "city", "op": "in", "value": ["Zanzibarite", "Oslo"]}],
                "groups": [{"conditions": [{"field": "city", "op": "is_not_null"}]}],
            },
            "then": {"label": "near"},
        }
    )
    rules.create_rule(world, WS, key="near", name="Near", definition=near, enabled=True)
    rules.create_rule(world, WS, key="named", name="As Zanzibarite", definition=RISK, enabled=True)
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    world.derive(WS, actor="rules")
    session.commit()
    plan = plan_removal(world, WS, gone.id)
    assert plan.counts["world_rule"] == 2
    remove_fact(world, WS, gone.id, digest=plan.digest, reason_kind="other", actor="user:a")
    session.commit()
    assert _marked(session) == []
    left = {row.key: row for row in rules.list_rules(world, WS)}
    assert {key: (row.name, row.enabled) for key, row in left.items()} == {
        "near": ("Near", False),
        "named": ("[removed]", True),
        "risk": ("Risk", True),
    }
    kept = RuleDefinition.model_validate(left["near"].definition)
    assert kept.when.conditions[0].value == ["[removed]", "Oslo"]


def _reads(relation: str, op: str, value: str, label: str) -> RuleDefinition:
    return RuleDefinition.model_validate(
        {
            "class": "firm",
            "when": {"conditions": [{"field": relation, "op": op, "value": value}]},
            "then": {"label": label},
        }
    )


def _remove(library: Library, fact_id: uuid.UUID, session: Session | None = None) -> None:
    session = session or library.session
    world = _world(session, library.clock)
    plan = plan_removal(world, WS, fact_id)
    remove_fact(world, WS, fact_id, digest=plan.digest, reason_kind="other", actor="user:a")
    session.commit()


@pytest.fixture
def cities(firms: Library) -> tuple[FactData, FactData]:
    """Acme and Globex are both in Zanzibarite."""
    firms.world.create_relation(WS, key="city", label="city", kind=RelationKind.STATE)
    acme, globex = (_say(firms, "city", "Zanzibarite", thing=thing) for thing in ("Acme", "Globex"))
    firms.session.commit()
    return acme, globex


def test_a_removal_while_the_rules_are_worked_out_is_not_undone(
    firms: Library,
    cities: tuple[FactData, FactData],
    pg_database: Engine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The label rests on another firm's fact, so only the rule tells that its words went."""
    world, run = firms.world, rules.run_rules
    is_so = _reads("city", "eq", "Zanzibarite", "Zanzibarite")
    waits = _reads("label", "ne", "Zanzibarite", "elsewhere")
    rules.create_rule(world, WS, key="near", name="Near", definition=is_so, enabled=True)
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    rules.create_rule(world, WS, key="waits", name="Waits", definition=waits, enabled=True)
    firms.session.commit()

    def meanwhile(*args: Any, **more: Any) -> rules.RuleRun:
        found = run(*args, **more)
        with Session(pg_database, expire_on_commit=False) as session:
            _remove(firms, cities[0].id, session)
        return found

    monkeypatch.setattr(rules, "run_rules", meanwhile)
    world.derive(WS, actor="rules")
    firms.session.commit()
    assert [v for v in _marked(firms.session) if not v.startswith("world_fact.value: z")] == []
    assert _labels(firms) == [], "nothing is written of rules that changed"
    # The other firm still says where it is: that is its own, and not asked to go.
    assert {f.value for f in world.query_facts(WS, at=FUTURE) if f.predicate_key == "city"} == {
        "Zanzibarite"
    }
    monkeypatch.setattr(rules, "run_rules", run)
    world.derive(WS, actor="rules")
    assert {f.value for f in _labels(firms)} == {"at risk"}


def test_a_rule_that_a_removal_switched_off_still_holds_up_those_it_feeds(
    firms: Library, cities: tuple[FactData, FactData]
) -> None:
    world = firms.world
    risk = _reads("city", "eq", "Zanzibarite", "at risk")
    safe = _reads("label", "ne", "at risk", "safe")
    rules.create_rule(world, WS, key="a", name="A", definition=risk, enabled=True)
    rules.create_rule(world, WS, key="b", name="B", definition=safe, enabled=True)
    world.derive(WS, actor="rules")
    assert {f.value for f in _labels(firms)} == {"at risk"}
    _remove(firms, cities[0].id)
    world.derive(WS, actor="rules")
    assert _labels(firms) == [], "Globex is still there, so nobody may call it safe"
    off, waits = rules.list_rules(world, WS)
    assert (off.enabled, off.problem) == (False, rules.REPEATED)
    assert waits.problem is not None and "'a'" in waits.problem
    assert rules.rule_matches(world, WS, key="b").matches == ()

    # A person who keeps it off says that it no longer counts.
    rules.update_rule(world, WS, "a", name="A", definition=risk, enabled=False)
    world.derive(WS, actor="rules")
    assert {f.value for f in _labels(firms)} == {"safe"}


def test_what_a_blanked_rule_gave_loses_the_words_too(
    firms: Library, cities: tuple[FactData, FactData]
) -> None:
    world = firms.world
    not_in = _reads("owes", "is_null", "", "not in Zanzibarite")
    rules.create_rule(world, WS, key="far", name="Far", definition=not_in, enabled=True)
    world.derive(WS, actor="rules")
    [label] = _labels(firms)
    world.retract(WS, cities[1].id, actor="user:a")
    firms.session.commit()
    plan = plan_removal(_world(firms.session, firms.clock), WS, cities[0].id)
    assert label.id in {fact.id for fact in plan.facts}
    _remove(firms, cities[0].id)
    assert "not in zanzibarite" not in " ".join(_words_kept(firms.session))
    assert _labels(firms) == []


def test_a_removed_fact_leaves_no_dates_in_what_it_ended_or_held_off(firms: Library) -> None:
    """Without a permit before and after it: both labels held one of its dates."""
    world = firms.world
    world.create_relation(WS, key="permit", label="permit", kind=RelationKind.STATE)
    free = _reads("permit", "is_null", "", "free")
    rules.create_rule(world, WS, key="free", name="Free", definition=free, enabled=True)
    permit = _say(
        firms, "permit", "yearly", valid_from_text="2025-02-03", valid_to_text="2025-03-04"
    )
    world.derive(WS, actor="rules")
    ends = select(WorldFact.valid_from, WorldFact.valid_to).where(WorldFact.value == "free")

    def dates() -> set[datetime]:
        return {day for row in firms.session.execute(ends) for day in row if day is not None}

    assert dates() == {permit.valid_from, permit.valid_to}
    _remove(firms, permit.id)
    assert dates() == set()
    world.derive(WS, actor="rules")
    assert dates() == set()
    assert len(_labels(firms)) == 2, "both firms are free, whenever one asks"


def test_a_rule_follows_a_merge(firms: Library) -> None:
    world = firms.world
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    _say(firms, "owes", "€6000", thing="Globex")
    things = {e.label: e.id for e in world.search_entities(WS)}
    world.merge_entities(WS, survivor_id=things["Globex"], merged_id=things["Acme"], actor="user:a")
    world.derive(WS, actor="rules")
    [match] = rules.rule_matches(world, WS, thing_id=things["Acme"]).matches
    assert (match.thing_id, len(match.facts)) == (things["Globex"], 3)
    assert {world.things_in(WS, [f])[f.subject_id].id for f in _labels(firms)} == {things["Globex"]}


def test_two_rules_made_at_once_cannot_come_to_feed_each_other(
    firms: Library, pg_database: Engine
) -> None:
    def made(turn: tuple[str, str]) -> str:
        reads, gives = turn
        definition = {
            "class": "firm",
            "when": {"conditions": [{"field": "label", "op": "eq", "value": reads}]},
            "then": {"label": gives},
        }
        with Session(pg_database, expire_on_commit=False) as session:
            try:
                rules.create_rule(
                    WorldModelService(WorldRepository(session)),
                    WS,
                    key=f"to_{gives}",
                    name=gives,
                    definition=RuleDefinition.model_validate(definition),
                )
                session.commit()
            except WorldValidationError:
                return "refused"
        return "made"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(made, [("a", "b"), ("b", "a")])) == ["made", "refused"]


# --- dates (#764) ------------------------------------------------------------ #


def test_an_undated_fact_is_known_true_on_the_day_its_document_was_written(
    library: Library,
) -> None:
    document = library.read("notes", "# Notes, 3 May 2026", "Orion uses Postgres.")
    assert (document.doc_date, document.doc_date_precision, document.doc_date_words) == (
        datetime(2026, 5, 3, tzinfo=UTC),
        "day",
        "3 May 2026",
    )
    [orion] = library.world.search_entities(WS, q="Orion")

    def at(day: datetime) -> tuple[list[str | None], list[str | None]]:
        profile = library.world.get_entity_profile(WS, orion.id, at=day)
        return (
            [fact.value for fact in profile.facts if fact.predicate_key != "known_as"],
            [fact.value for fact in profile.unknown],
        )

    assert at(datetime(2026, 5, 3, tzinfo=UTC)) == (["Postgres"], [])
    assert at(datetime(2026, 5, 2, tzinfo=UTC)) == ([], ["Postgres"])

    # One that says no date gives none, whenever it was read.
    undated = library.read("undated", "Orion employs Ada.")
    assert undated.doc_date is None
    assert "Ada" in at(datetime(2020, 1, 1, tzinfo=UTC))[0]


def test_an_older_document_moves_the_day_a_fact_was_known_back(library: Library) -> None:
    known = select(WorldFact.known_on, WorldFact.id).where(
        WorldFact.phrase == "uses", WorldFact.invalidated_at.is_(None)
    )
    library.read("may", "# May, 3 May 2026", "Orion uses Postgres.")
    library.read("june", "# June, 1 June 2026", "Orion uses Postgres.")
    assert library.session.execute(known).one()[0] == datetime(2026, 5, 3, tzinfo=UTC)
    library.read("april", "# April, 1 April 2026", "Orion uses Postgres.")
    day, fact_id = library.session.execute(known).one()
    assert day == datetime(2026, 4, 1, tzinfo=UTC)
    quotes = library.world.evidence_for(WS, [fact_id])[fact_id]
    assert {quote.source_ref for quote in quotes} == {"may", "june", "april"}


def test_a_persons_word_on_a_fact_goes_to_its_copy(
    library: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An older document, or a rule that ends the fact, gives the same statement a new id."""
    monkeypatch.setattr("scf_world.repository.DOUBTFUL", 1.1)  # so every stated fact is
    world, session = library.world, library.session
    world.create_relation(
        WS, key="based_in", label="is based in", kind=RelationKind.STATE, functional=True
    )
    library.read("may", "# May, 3 May 2026", "Orion uses Postgres.")
    _say(library, "based_in", "Berlin", "Orion", valid_from_text="2026-01-01")

    def held() -> dict[str | None, uuid.UUID]:
        rows = select(WorldFact.value, WorldFact.id).where(WorldFact.invalidated_at.is_(None))
        return dict(session.execute(rows).tuples().all())

    def doubtful() -> set[str | None]:
        at, now = datetime(2026, 5, 15, tzinfo=UTC), library.clock.now
        return {f.value for f in world.repository.query_facts(WS, at=at, as_of=now, doubtful=True)}

    before = held()
    assert {"Postgres", "Berlin"} <= doubtful()
    for fact_id in before.values():
        world.confirm(WS, fact_id, actor="user:a")
    assert doubtful() == set()

    library.read("april", "# April, 1 April 2026", "Orion uses Postgres.")
    _say(library, "based_in", "Oslo", "Orion", valid_from_text="2026-06-01")
    after = held()
    for value in ("Postgres", "Berlin"):
        assert before[value] != after[value]
    assert doubtful() == set()


def test_what_follows_moves_back_with_the_day_its_premise_was_known(library: Library) -> None:
    world = library.world
    world.create_relation(WS, key="uses", label="uses", kind=RelationKind.EVENT)
    world.create_relation(WS, key="has", label="has", kind=RelationKind.EVENT)
    relation = world.get_relation(WS, "uses")
    assert relation is not None
    world.update_relation(WS, replace(relation, sub_property_of="has"))
    for ref, day in (("may", "3 May 2026"), ("april", "1 April 2026")):
        library.read(ref, f"# {ref}, {day}", "Orion uses Postgres.")
        world.derive(WS, actor="rules")
    [derived] = world.query_facts(WS, layer=Layer.DERIVED, at=datetime(2026, 6, 1, tzinfo=UTC))
    assert derived.known_on == datetime(2026, 4, 1, tzinfo=UTC)
    assert world.derive(WS, actor="rules").created == 0


def test_removing_a_fact_blanks_the_day_it_was_known(library: Library) -> None:
    library.read("may", "# May, 3 May 2026", "Orion uses Postgres.")
    [fact] = [f for f in library.world.query_facts(WS, at=FUTURE) if f.phrase == "uses"]
    assert fact.known_on is not None
    plan = plan_removal(library.world, WS, fact.id)
    remove_fact(library.world, WS, fact.id, digest=plan.digest, reason_kind="other", actor="user:a")
    library.session.commit()
    row = library.session.get_one(WorldFact, fact.id, populate_existing=True)
    assert (row.known_on, row.known_on_precision) == (None, "unknown")


FUTURE = datetime(2030, 1, 1, tzinfo=UTC)


# --- a second opinion (#766) --------------------------------------------------- #


def _suggestion(world: WorldModelService, value: str = "Berlin") -> uuid.UUID:
    said = StatementInput(phrase="is in", subject_name="Acme", value=value)
    return world.create_proposal(
        WS, said, proposer_kind=SourceKind.AGENT, proposer="agent-7", rationale="It says so."
    ).id


def test_an_opinion_comes_before_the_decision_and_never_changes(library: Library) -> None:
    world, session = library.world, library.session
    known = StatementInput(phrase="is in", subject_name="Acme", value="Oslo")
    world.assert_input(WS, known, source_kind=SourceKind.PERSON, actor="user:a")
    first = _suggestion(world, "Rome")
    world.decide_proposal(WS, first, decider="user:a", accept=False, reason="They left.")
    proposal_id = _suggestion(world)
    session.commit()

    question = next_question(world, WS)
    assert question is not None and question.proposal_id == proposal_id
    assert (question.suggestion, question.given_reason) == ("Acme is in Berlin", "It says so.")
    assert question.known == ("Acme is in Oslo",)
    [past] = question.past
    assert (past.suggestion, past.accepted, past.reason) == ("Acme is in Rome", False, "They left.")
    assert "agent-7" not in repr(question), "who suggested it is not for the model to weigh"

    record_opinion(world, WS, question, Opinion("accept", 0.9, "It says so."), model="m")
    session.commit()
    record_opinion(world, WS, question, Opinion("reject", 0.9), model="m")  # again: kept as is
    session.commit()
    assert next_question(world, WS) is None
    for change in ("UPDATE world_opinion SET verdict = 'reject'", "DELETE FROM world_opinion"):
        with pytest.raises(DBAPIError, match=r"append-only|may only be blanked"):
            session.execute(text(change))
        session.rollback()
    [waits] = world.list_proposals(WS, status=ProposalStatus.PROPOSED)
    assert (waits.id, waits.gate["decision"]) == (proposal_id, "auto"), "and nothing is accepted"
    assert "is in Berlin" not in library.facts()

    world.decide_proposal(WS, proposal_id, decider="user:a", accept=False, reason="No.")
    session.commit()
    assert opinions_on(world, WS, [proposal_id])[proposal_id].verdict == "accept"


def test_an_opinion_on_one_thing_is_none_when_another_was_removed_meanwhile(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    """The model was shown what is known, and its reason may repeat it."""
    session, world, _ = removal
    known = StatementInput(phrase="is in", subject_name="Acme", value="Zanzibar")
    gone = world.assert_input(WS, known, source_kind=SourceKind.PERSON, actor="user:a").fact.id
    proposal_id = _suggestion(world)
    session.commit()
    question = next_question(world, WS)
    assert question is not None and question.known == ("Acme is in Zanzibar",)
    session.commit()

    digest = plan_removal(world, WS, gone).digest
    remove_fact(world, WS, gone, digest=digest, reason_kind="other", actor="user:admin")
    session.commit()
    said = Opinion("reject", 0.9, "It is in Zanzibar.")
    record_opinion(world, WS, question, said, model="m")
    session.commit()
    row = opinions_on(world, WS, [proposal_id])[proposal_id]
    assert (row.verdict, row.confidence, row.reason) == ("none", None, "")
    # The next one is asked after the removal, so it counts.
    other = _suggestion(world, "Rome")
    question = next_question(world, WS)
    assert question is not None and "Zanzibar" not in repr(question)
    record_opinion(world, WS, question, Opinion("reject", 0.9, "No."), model="m")
    assert opinions_on(world, WS, [other])[other].verdict == "reject"


def test_a_stored_answer_goes_with_the_opinion_it_repeats(
    removal: tuple[Session, WorldModelService, FakeClock],
) -> None:
    session, world, clock = removal
    known = StatementInput(phrase="is in", subject_name="Acme", value="Zanzibar")
    gone = world.assert_input(WS, known, source_kind=SourceKind.PERSON, actor="user:a").fact.id
    proposal_id = _suggestion(world)
    question = next_question(world, WS)
    assert question is not None
    why = "It is in Zanzibar."
    record_opinion(world, WS, question, Opinion("reject", 0.9, why), model="m")
    for key, said in (("a", {"id": str(proposal_id), "reason": why}), ("b", {"id": "another"})):
        body = base64.b64encode(json.dumps(said).encode()).decode()
        until = clock.now + timedelta(1)
        session.add(IdempotencyKey(key=key, response={"body_b64": body}, expires_at=until))
    session.commit()

    digest = plan_removal(world, WS, gone).digest
    remove_fact(world, WS, gone, digest=digest, reason_kind="other", actor="user:admin")
    session.commit()
    assert opinions_on(world, WS, [proposal_id])[proposal_id].reason == "[removed]"
    assert [*session.scalars(select(IdempotencyKey.key))] == ["b"]


def test_an_opinion_that_comes_while_a_person_decides_is_none(
    library: Library, pg_database: Engine
) -> None:
    proposal_id = _suggestion(library.world)
    library.session.commit()
    question = next_question(library.world, WS)
    assert question is not None
    library.world.decide_proposal(WS, proposal_id, decider="user:a", accept=True)

    def late() -> None:
        with Session(pg_database, expire_on_commit=False) as session:
            world = WorldModelService(WorldRepository(session), clock=library.clock)
            record_opinion(world, WS, question, Opinion("reject", 0.9, "No."), model="m")
            session.commit()

    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(late)
        with pytest.raises(FutureTimeoutError):  # it waits for the decision
            waiting.result(timeout=0.5)
        library.session.commit()
        waiting.result(timeout=30)
    row = opinions_on(library.world, WS, [proposal_id])[proposal_id]
    assert (row.verdict, row.confidence, row.reason) == ("none", None, "")
    [decided] = library.world.list_proposals(WS)
    assert (decided.status, decided.gate) == (ProposalStatus.ACCEPTED, {})


def test_two_workers_reverse_at_once_and_a_third_accepts_nothing_after(
    pg_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    """#767: the fuse goes once, whoever is second, and no acceptance slips past it."""
    monkeypatch.setattr(auto_accept, "is_sampled", lambda _: False)
    workspace = _workspace(pg_factory)

    def world(session: Session, at: datetime = T0) -> WorldModelService:
        return WorldModelService(WorldRepository(session), clock=lambda: at)

    def suggest(session: Session, value: str) -> Question:
        said = StatementInput(phrase="is in", subject_name="Acme", value=value)
        proposal = world(session).create_proposal(
            workspace, said, proposer_kind=SourceKind.AGENT, proposer="agent-7"
        )
        question = Question(proposal.id, "", "")
        said_of_it = Opinion("accept", 0.9)
        assert record_opinion(world(session), workspace, question, said_of_it, model="m")
        return question

    with pg_factory() as session:
        people_decided(session, workspace, *[True] * 80, at=T0)
        auto_accept.set_auto_accept(world(session), workspace, "fact", True, actor="user:admin")
        for value in ("Berlin", "Oslo"):
            question = suggest(session, value)
            assert auto_accept.accept_if_easy(world(session), workspace, question)
        waits = suggest(session, "Rome")
        session.commit()
        taken_back = [
            fact.id
            for fact in world(session).query_facts(workspace)
            if fact.value in ("Berlin", "Oslo") and fact.phrase == "is in"
        ]
    assert len(taken_back) == 2

    ready, later = threading.Barrier(2, timeout=30), T0 + timedelta(minutes=1)

    def reverse(fact_id: uuid.UUID) -> None:
        with pg_factory() as session:
            ready.wait()
            world(session).retract(workspace, fact_id, actor="user:a")
            time.sleep(0.2)  # the other one gets here before this commits
            session.commit()

    def accept() -> bool:
        with pg_factory() as session:
            accepted = auto_accept.accept_if_easy(world(session, later), workspace, waits)
            session.commit()
            return accepted

    with ThreadPoolExecutor(2) as pool:
        for done in [pool.submit(reverse, fact_id) for fact_id in taken_back]:
            done.result(timeout=30)
    with pg_factory() as session:
        [fact_state, _] = auto_accept.auto_accept(world(session), workspace)
        assert (fact_state.enabled, fact_state.reversed) == (False, 2)
        stopped = select(AuditLog).where(
            AuditLog.workspace_id == workspace, AuditLog.action == "world.auto_accept_stopped"
        )
        assert len(session.scalars(stopped).all()) == 1
    assert not accept()

    # Nor does one that came while it is being switched off: it waits to see that.
    with pg_factory() as session:
        again = world(session, later)
        auto_accept.set_auto_accept(again, workspace, "fact", True, actor="user:admin")
        session.commit()
    with pg_factory() as stopping, ThreadPoolExecutor(1) as pool:
        off = world(stopping, later)
        auto_accept.set_auto_accept(off, workspace, "fact", False, actor="user:admin")
        accepting = pool.submit(accept)
        with pytest.raises(FutureTimeoutError):
            accepting.result(timeout=0.5)
        stopping.commit()
        assert accepting.result(timeout=30) is False
    with pg_factory() as session:
        again = world(session, later)
        auto_accept.set_auto_accept(again, workspace, "fact", True, actor="user:admin")
        session.commit()
    assert accept(), "nothing else kept it back"


def test_two_approvals_at_once_record_one_decision(pg_factory: sessionmaker[Session]) -> None:
    """#775: the unique key decides, not a look before the write."""
    workspace = _workspace(pg_factory)
    ready = threading.Barrier(2)

    def approve(actor: str) -> uuid.UUID:
        with pg_factory() as session:
            world = WorldModelService(WorldRepository(session))
            assert world.repository.decisions_about(workspace, "spec:") == []
            ready.wait(timeout=30)
            decision = world.record_decision(
                workspace, title="approved", actor=actor, fact_ids=[], key="spec:1:v1"
            )
            session.commit()
            return decision.id

    with ThreadPoolExecutor(2) as pool:
        ids = set(pool.map(approve, ("ana", "ben")))
    assert len(ids) == 1
    with pg_factory() as session:
        [kept] = WorldRepository(session).decisions_about(workspace, "spec:")
        assert kept.id in ids


# --- what if (#783) ----------------------------------------------------------- #


def _person(library: Library) -> uuid.UUID:
    person = User(workspace_id=WS, email=f"{uuid.uuid4()}@test.local")
    library.session.add(person)
    library.session.flush()
    return person.id


def _scenario(library: Library, *changes: Change, **more: Any) -> WorldScenario:
    library.clock.tick(minutes=1)
    scenario = scenarios.create_scenario(
        library.world, WS, user_id=_person(library), name="Plan B", **more
    )
    scenarios.set_changes(library.world, scenario, changes)
    library.session.commit()
    return scenario


def _claim(library: Library, thing: str, key: str, **target: Any) -> StatementInput:
    ids = {entity.label: entity.id for entity in library.world.search_entities(WS)}
    said = {"subject_id": ids[thing]} if thing in ids else {"subject_name": thing}
    return StatementInput(phrase=key, predicate_key=key, **{**said, **target})


def _world_rows(session: Session) -> dict[str, str | None]:
    """A hash of every row of every world table."""
    session.expire_all()
    return {
        table.name: session.scalar(
            text(f"SELECT md5(string_agg(md5(t::text), '' ORDER BY id)) FROM \"{table.name}\" t")
        )
        for table in Base.metadata.sorted_tables
        if table.name.startswith("world_") and "id" in table.columns
    }


def _says(outcome: scenarios.Outcome, side: str) -> set[tuple[str, str]]:
    return {
        (
            outcome.things[c.fact.subject_id].label,
            outcome.things[c.fact.object_id].label if c.fact.object_id else c.fact.value or "",
        )
        for c in getattr(outcome, side)
    }


@pytest.fixture
def team(firms: Library) -> Library:
    """Ada works at Acme, which is part of Globex; a rule says when a firm is at risk."""
    world = firms.world
    state = RelationKind.STATE
    world.create_relation(WS, key="employs", label="employs", kind=state)
    world.create_relation(
        WS, key="works_at", label="works at", kind=state, functional=True, inverse_of="employs"
    )
    world.create_relation(WS, key="part_of", label="part of", kind=state, transitive=True)
    rules.create_rule(world, WS, key="risk", name="Risk", definition=RISK, enabled=True)
    ids = {entity.label: entity.id for entity in world.search_entities(WS)}
    for subject, key, target in (("Ada", "works_at", "Acme"), ("Acme", "part_of", "Globex")):
        said = _claim(firms, subject, key, object_id=ids[target], valid_from_text="2024")
        world.assert_input(WS, said, source_kind=SourceKind.PERSON, actor="user:a")
    firms.clock.tick(minutes=1)
    world.refresh(WS)
    firms.session.commit()
    return firms


def _changes(library: Library) -> list[Change]:
    """Acme pays a debt, Ada moves to a new firm that joins Globex, and Globex gets debts."""
    held = {(f.predicate_key, f.value): f for f in library.world.query_facts(WS)}
    globex = _claim(library, "Globex", "owes", value="x").subject_id
    return [
        Change("withdraw", held["owes", "€9000"].id),
        Change(
            "add",
            statement=_claim(
                library,
                "Ada",
                "works_at",
                object_name="Initech",
                object_type="firm",
                valid_from_text="2025",
            ),
        ),
        Change("add", statement=_claim(library, "Initech", "part_of", object_id=globex)),
        Change(
            "change",
            held["owes", "€3000"].id,
            _claim(library, "Globex", "owes", value="€20000"),
        ),
    ]


def test_a_scenario_shows_what_the_ledger_would_hold_if_it_were_so(team: Library) -> None:
    world, changes = team.world, _changes(team)
    scenario = _scenario(team, *changes, at=datetime(2024, 6, 1, tzinfo=UTC))
    before = {says(f): f for f in world.repository.group_facts(WS, as_of=team.clock())}

    outcome = scenarios.work_out(world, scenario)
    assert (outcome.problems, outcome.refused) == ((), None)
    assert _says(outcome, "added") == {
        ("Ada", "Acme"),  # until 2025
        ("Acme", "Ada"),
        ("Initech", "Ada"),
        ("Globex", "at risk"),
    }
    [risk] = [c for c in outcome.added if c.fact.value == "at risk"]
    assert (risk.rule, [fact.value for fact in risk.because]) == ("rule:risk", ["€20000"])

    # From now on, what ended in 2025 is only gone.
    now = _scenario(team, *changes)
    from_now = scenarios.work_out(world, now)
    assert _says(from_now, "added") == {("Initech", "Ada"), ("Globex", "at risk")}
    assert _says(from_now, "gone") == _says(outcome, "gone")
    assert _says(outcome, "gone") == {("Acme", "at risk"), ("Ada", "Acme"), ("Acme", "Ada")}

    # The same changes made for real give the same facts.
    for change in changes:
        if change.action == "withdraw":
            assert change.fact_id is not None
            world.retract(WS, change.fact_id, actor="user:a")
        elif change.statement is not None:
            said = {"source_kind": SourceKind.PERSON, "actor": "user:a"}
            if change.fact_id is not None:
                world.supersede(WS, change.fact_id, change.statement, **said)
            else:
                world.assert_input(WS, change.statement, **said)
        team.clock.tick(minutes=1)
    world.refresh(WS)
    team.session.commit()
    after = {
        f.id: f
        for f in world.repository.group_facts(WS, as_of=team.clock())
        if f.predicate_key != "known_as"
    }
    names = {entity.id: entity.label for entity in world.search_entities(WS)}

    def told(facts: Any, labels: Any) -> set[tuple[Any, ...]]:
        return {
            (
                labels(f.subject_id),
                f.predicate_key,
                labels(f.object_id) or f.value,
                f.valid_from,
                f.valid_to,
            )
            for f in facts
        }

    really = [f for f in after.values() if says(f) not in before]
    label = outcome.things
    worked_out = [c.fact for c in outcome.added]
    stated = {("Ada", "Initech"), ("Initech", "Globex"), ("Globex", "€20000")}
    assert told(worked_out, lambda i: label[i].label if i else None) == {
        row for row in told(really, names.get) if (row[0], row[2]) not in stated
    }
    left = {says(f) for f in after.values()}
    went = {f.id for key, f in before.items() if key not in left}
    assert {c.fact.id for c in outcome.gone if c.fact.layer is not Layer.DERIVED} <= went


def test_a_scenario_shows_new_contradictions_and_the_approvals_it_touches(team: Library) -> None:
    world = team.world
    world.create_relation(
        WS, key="led_by", label="led by", kind=RelationKind.STATE, functional=True
    )
    was = _say(team, "led_by", "Bo", valid_from_text="2024", valid_to_text="2030")
    [risk] = [f for f in world.query_facts(WS) if f.value == "at risk"]
    [works] = [f for f in world.query_facts(WS) if f.predicate_key == "works_at"]
    decided = [
        world.record_decision(
            WS, title=key, actor="user:a", fact_ids=[fact.id], key=f"spec:{key}:v1"
        )
        for key, fact in (("led", was), ("risk", risk), ("works", works))
    ]
    # Another version of the same fact is still that fact.
    team.clock.tick(minutes=1)
    said = _claim(
        team, "Acme", "led_by", value="Bo", valid_from_text="2024-02", valid_to_text="2030"
    )
    newer = world.supersede(WS, was.id, said, source_kind=SourceKind.PERSON, actor="user:a").fact
    [owes] = [f for f in world.query_facts(WS) if f.value == "€9000"]
    also = _claim(team, "Acme", "led_by", value="Cy", valid_from_text="2026", valid_to_text="2027")
    outcome = scenarios.work_out(
        world,
        _scenario(team, Change("add", statement=also), Change("withdraw", owes.id)),
        decisions=decided,
    )
    [(conflict, facts)] = outcome.conflicts
    assert (conflict.kind, {fact.value for fact in facts}) == ("functional_overlap", {"Bo", "Cy"})
    assert [decision.title for decision in outcome.decisions] == ["risk"]
    # What is over before the moment it looks from doesn't count.
    scenario = _scenario(team, Change("add", statement=also), at=datetime(2028, 1, 1, tzinfo=UTC))
    assert scenarios.work_out(world, scenario).conflicts == ()
    gone = _scenario(team, Change("withdraw", newer.id))
    [touched] = scenarios.work_out(world, gone, decisions=decided).decisions
    assert touched.title == "led"


def test_a_scenario_leaves_the_ledger_exactly_as_it_was(team: Library) -> None:
    world, person = team.world, _person(team)
    changes = _changes(team)
    team.session.commit()
    before = _world_rows(team.session)
    assert before["world_fact"], "there is something to compare"

    scenario = scenarios.create_scenario(world, WS, user_id=person, name="Plan B")
    scenarios.set_changes(world, scenario, changes)
    team.session.commit()
    ours = {"world_scenario", "world_scenario_change"}

    def moved() -> set[str]:
        return {name for name, rows in _world_rows(team.session).items() if rows != before[name]}

    assert moved() == ours
    assert scenarios.work_out(world, scenario).added
    scenarios.edit_scenario(world, scenario, name="Plan C")
    team.session.commit()
    assert moved() == ours
    scenarios.delete_scenario(world, scenario)
    team.session.commit()
    assert _world_rows(team.session) == before


def test_a_scenario_starts_from_what_was_known_then(team: Library) -> None:
    world = team.world
    then = team.clock()
    [debt] = [f for f in world.query_facts(WS) if f.value == "€9000"]
    team.clock.tick(minutes=1)
    world.retract(WS, debt.id, actor="user:a")
    later = _say(team, "owes", "€7000")
    world.refresh(WS)
    team.session.commit()

    past = _scenario(team, Change("withdraw", debt.id), Change("withdraw", later.id), as_of=then)
    outcome = scenarios.work_out(world, past)
    assert _says(outcome, "gone") == {("Acme", "at risk")}
    [problem] = outcome.problems
    assert problem.startswith("Change 2 is left out: SCF didn't know this fact")
    with pytest.raises(WorldValidationError, match="later"):
        _scenario(team, as_of=team.clock() + timedelta(days=1))


def test_the_words_a_link_gave_a_fact_from_come_and_go_with_it(team: Library) -> None:
    world = team.world
    # The label of a relation, in somebody's own words: the next refresh links it.
    said = StatementInput(phrase="part of", subject_name="Initrode", object_name="Acme")
    outcome = scenarios.work_out(world, _scenario(team, Change("add", statement=said)))
    assert _says(outcome, "added") == {("Initrode", "Acme"), ("Initrode", "Globex")}

    world.assert_input(WS, said, source_kind=SourceKind.PERSON, actor="user:a")
    team.clock.tick(minutes=1)
    world.refresh(WS)
    team.session.commit()
    facts = world.repository.group_facts(WS, as_of=team.clock(), predicate_key=None)
    words = [f for f in facts if f.layer is Layer.OPEN and f.phrase == "part of"]
    outcome = scenarios.work_out(world, _scenario(team, Change("withdraw", words[0].id)))
    assert _says(outcome, "gone") == {("Initrode", "Acme"), ("Initrode", "Globex")}


def test_a_scenario_becomes_suggestions_that_someone_else_decides(team: Library) -> None:
    world, before = team.world, _world_rows(team.session)
    scenario = _scenario(team, *_changes(team))
    made = scenarios.suggest(world, scenario, proposer="user:a")
    team.session.commit()
    assert [p.kind for p in made] == ["withdraw", "fact", "fact", "fact", "withdraw"]
    assert _world_rows(team.session)["world_fact"] == before["world_fact"], "nothing applies"
    with pytest.raises(ConflictError, match="nothing is left"):
        scenarios.suggest(world, scenario, proposer="user:b")
    with pytest.raises(ForbiddenError):
        world.decide_proposal(WS, made[0].id, decider="user:a", accept=True)
    world.decide_proposal(WS, made[0].id, decider="user:b", accept=True)
    assert made[0].fact_id is not None
    assert not world.get_fact(WS, made[0].fact_id).is_live


def test_a_scenario_tells_what_really_changed_since_it_started(team: Library) -> None:
    world = team.world
    [debt] = [f for f in world.query_facts(WS) if f.value == "€9000"]
    scenario = _scenario(team, Change("withdraw", debt.id))
    about = scenarios.work_out(world, scenario).about
    _say(team, "owes", "€1", thing="Globex")
    assert world.changes(WS, entity_ids=about, since=scenario.started_at) == []
    new = _say(team, "contract", "C-1")
    [event] = world.changes(WS, entity_ids=about, since=scenario.started_at)
    assert (event.kind, event.fact.id) == ("asserted", new.id)
    # What it starts from stays as it was: the contract is no part of it.
    assert _says(scenarios.work_out(world, scenario), "gone") == {("Acme", "at risk")}


def test_a_scenario_over_a_limit_says_which_and_shows_nothing(
    team: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    world, scenario = team.world, _scenario(team, *_changes(team))
    ticks = iter(range(10_000))
    slow = scenarios.work_out(world, scenario, clock=lambda: next(ticks) * 1.0)
    assert slow == scenarios.Outcome(refused="This took longer than 30 seconds to work out.")
    with monkeypatch.context() as patch:
        patch.setattr(scenarios, "MAX_FACTS", 3)
        many = scenarios.work_out(world, scenario)
        assert many == scenarios.Outcome(
            refused="The world model has more than 3 facts at that moment."
        )
        patch.setattr(scenarios, "MAX_CHANGES", 3)
        with pytest.raises(WorldValidationError, match="at most 3 changes"):
            scenarios.set_changes(world, scenario, _changes(team))
    # A rule that can't run is named, and nothing is said of what it gives.
    monkeypatch.setattr(rules, "MAX_THINGS", 1)
    outcome = scenarios.work_out(world, scenario)
    assert outcome.problems == ("The rule 'risk' is left out: it looks at more than 1 things.",)
    assert "at risk" not in {value for _, value in _says(outcome, "gone")}
    assert ("Initech", "Ada") in _says(outcome, "added")


def test_a_scenario_is_read_again_once_a_removal_lets_go(team: Library) -> None:
    """It was read before the lock: what a removal blanked meanwhile must not come back."""
    world = team.world
    said = _claim(team, "Acme", "owes", value="€77")
    scenario = _scenario(team, Change("add", statement=said))
    assert scenario.name == "Plan B" and scenarios.changes_of(world, scenario)[0].payload
    with sessionmaker(team.session.get_bind())() as other:
        other.execute(update(WorldScenario).values(name="[removed]"))
        other.execute(update(WorldScenarioChange).values(payload={}))
        other.commit()
    with pytest.raises(ConflictError, match="nothing is left"):
        scenarios.suggest(world, scenario, proposer="user:a")
    team.session.rollback()

    scenario = _scenario(team, Change("add", statement=said))
    assert scenario.name == "Plan B"
    with sessionmaker(team.session.get_bind())() as other:
        other.execute(update(WorldScenario).values(name="[removed]"))
        other.commit()
    [made] = scenarios.suggest(world, scenario, proposer="user:a")
    assert made.rationale == 'From the scenario "[removed]".'
    team.session.commit()


def test_a_removal_forgets_the_stored_answer_with_a_scenarios_changes(team: Library) -> None:
    """It names the scenario and not its changes, so an added fact is there by its words only."""
    world, session = team.world, team.session
    [debt] = [f for f in world.query_facts(WS) if f.value == "€9000"]
    said = StatementInput(phrase="must pay", subject_id=debt.subject_id, value="€9000")
    other = replace(said, phrase="sells", value="nails")
    ids = [_scenario(team, Change("add", statement=one)).id for one in (said, other)]
    for scenario_id, text_ in zip(ids, ("must pay €9000", "sells nails"), strict=True):
        body = json.dumps({"id": str(scenario_id), "changes": [{"text": f"Acme {text_}"}]})
        session.add(
            IdempotencyKey(
                key=str(scenario_id),
                response={"body_b64": base64.b64encode(body.encode()).decode()},
                expires_at=team.clock() + timedelta(1),
            )
        )
    plan = plan_removal(world, WS, debt.id)
    remove_fact(world, WS, debt.id, digest=plan.digest, reason_kind="other", actor="user:a")
    session.commit()
    assert session.scalars(select(IdempotencyKey.key)).all() == [str(ids[1])]


@pytest.mark.parametrize("write", ["suggest", "edit", "set", "delete"])
def test_a_scenario_that_was_thrown_away_meanwhile_is_not_found(team: Library, write: str) -> None:
    world, scenario = team.world, _scenario(team, *_changes(team))
    assert scenario.name == "Plan B"
    with sessionmaker(team.session.get_bind())() as other:
        other.execute(delete(WorldScenarioChange))
        other.execute(delete(WorldScenario))
        other.commit()
    with pytest.raises(NotFoundError, match="no such scenario"):
        if write == "suggest":
            scenarios.suggest(world, scenario, proposer="user:a")
        elif write == "edit":
            scenarios.edit_scenario(world, scenario, name="Plan C")
        elif write == "set":
            scenarios.set_changes(world, scenario, [])
        else:
            scenarios.delete_scenario(world, scenario)


def test_suggesting_does_not_read_every_thing(
    team: Library, monkeypatch: pytest.MonkeyPatch
) -> None:
    world = team.world
    world.create_relation(
        WS, key="backs", label="backs", kind=RelationKind.STATE, domain_class="firm"
    )
    said = _claim(team, "Newco", "backs", object_name="Otherco")
    scenario = _scenario(team, Change("add", statement=said))
    monkeypatch.setattr(
        WorldRepository, "list_entities", lambda *_a, **_k: pytest.fail("reads all")
    )
    [made] = scenarios.suggest(world, scenario, proposer="user:a")
    assert made.kind == "fact"
    with pytest.raises(WorldValidationError, match="unknown relation"):
        world.create_proposal(
            WS,
            replace(said, predicate_key="nope"),
            proposer_kind=SourceKind.PERSON,
            proposer="user:a",
        )


def test_a_contradiction_is_not_new_when_only_a_date_moves(team: Library) -> None:
    world = team.world
    world.create_relation(
        WS, key="led_by", label="led by", kind=RelationKind.STATE, functional=True
    )
    _say(team, "led_by", "Bo", valid_from_text="2024", valid_to_text="2030")
    cy = _say(team, "led_by", "Cy", valid_from_text="2026", valid_to_text="2027")
    dates = {"valid_from_text": "2026-02", "valid_to_text": "2027"}
    for value, new in (("Cy", []), ("Di", [{"Bo", "Di"}])):
        said = _claim(team, "Acme", "led_by", value=value, **dates)
        outcome = scenarios.work_out(world, _scenario(team, Change("change", cy.id, said)))
        assert [{fact.value for fact in facts} for _, facts in outcome.conflicts] == new


def test_looking_for_contradictions_can_be_cut_short(team: Library) -> None:
    world = team.world
    world.create_relation(
        WS, key="led_by", label="led by", kind=RelationKind.STATE, functional=True
    )
    facts = [_say(team, "led_by", name) for name in ("Bo", "Cy")]
    relations = world._relations_map(WS)

    def over() -> None:
        raise TimeoutError

    for look in (
        lambda: compute_ends(facts, tick=over),
        lambda: functional_conflicts(facts, relations, tick=over),
        lambda: structural_conflicts(facts, relations, {}, kinds={}, said={}, tick=over),
        lambda: contradictions(facts, relations, ruled_out=[], violations=[], tick=over),
    ):
        with pytest.raises(TimeoutError):
            look()


def test_what_can_never_be_a_fact_is_no_change(team: Library) -> None:
    world = team.world
    [risk] = [f for f in world.query_facts(WS) if f.value == "at risk"]
    [debt] = [f for f in world.query_facts(WS) if f.value == "€9000"]
    for changes, why in (
        ([Change("withdraw", risk.id)], "worked out"),
        ([Change("withdraw", uuid.uuid4())], "no fact"),
        ([Change("withdraw", debt.id)] * 2, "once"),
        ([Change("add", debt.id)], "adding takes"),
        ([Change("add", statement=_claim(team, "Acme", "nope", value="x"))], "unknown relation"),
        ([Change("add", statement=_claim(team, "Acme", "part_of"))], "exactly one"),
    ):
        with pytest.raises((WorldValidationError, NotFoundError), match=why):
            _scenario(team, *changes)
        team.session.rollback()
    plan = plan_removal(world, WS, debt.id)
    remove_fact(world, WS, debt.id, digest=plan.digest, reason_kind="other", actor="user:a")
    with pytest.raises(RemovedError):
        _scenario(team, Change("add", statement=_claim(team, "Acme", "owes", value="€9000")))
