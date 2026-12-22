"""Finding how two things connect among 10,000 facts (#752), on Postgres."""

from __future__ import annotations

import random
import time
import uuid

from conftest import T0
from sqlalchemy import Engine, insert
from sqlalchemy.orm import Session

import scf_db.models  # noqa: F401
from scf_db.base import Base
from scf_db.models import Workspace
from scf_db.models.world import WorldEntity, WorldFact
from scf_world import WorldModelService, WorldRepository
from scf_world.service import MAX_PATH_SECONDS


def test_a_path_among_ten_thousand_facts_is_found_in_time(pg_engine: Engine) -> None:
    Base.metadata.create_all(pg_engine)
    ws = uuid.uuid4()
    pick = random.Random(752)
    things = [uuid.UUID(int=pick.getrandbits(128), version=4) for _ in range(3_000)]
    start, end, *rest = things
    pairs = [tuple(pick.sample(rest, 2)) for _ in range(9_995)]
    # Both ends hang off the crowd by one fact, so the search has to go through it.
    pairs += [(start, rest[0]), (rest[0], rest[1]), (rest[1], rest[2]), (rest[2], end)]
    with Session(pg_engine) as session:
        session.add(Workspace(id=ws, name="PG", slug=f"pg-{ws.hex[:8]}"))
        session.flush()
        session.execute(
            insert(WorldEntity),
            [
                {"id": thing, "workspace_id": ws, "label": f"Thing {n}", "created_at": T0}
                for n, thing in enumerate(things)
            ],
        )
        session.execute(
            insert(WorldFact),
            [
                {
                    "workspace_id": ws,
                    "subject_id": one,
                    "phrase": "knows",
                    "object_id": other,
                    "layer": "open",
                    "source_kind": "document",
                    "actor": "u1",
                    "dedup_key": uuid.uuid4().hex,
                    "created_at": T0,
                }
                for one, other in [*pairs, (end, rest[3])]
            ],
        )
        session.commit()

        began = time.monotonic()
        result = WorldModelService(WorldRepository(session)).find_paths(ws, start, end)

        assert time.monotonic() - began < MAX_PATH_SECONDS
        assert result.limit_hit in (None, "paths")
        assert result.paths
        for path in result.paths:
            assert (path[0].from_id, path[-1].to_id) == (start, end)
            assert len(path) <= 4
