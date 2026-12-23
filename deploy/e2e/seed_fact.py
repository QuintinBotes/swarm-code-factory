"""Add a fact with its quote, and one that is withdrawn, for the restore drill (#758).

    python seed_fact.py STATE_FILE

Runs in the api image, next to the database: reading a document needs a model, and
withdrawing a fact needs a signed-in person, and the drill has neither. The service that
writes them is the real one; only the model's reply is made up. ``seed.py verify`` reads
them back through the API from what this adds to its state file.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

from sqlalchemy import select

from scf_api.scripts.seed import DEMO_WORKSPACE_SLUG
from scf_api.services.world_service import make_world_service
from scf_contracts import ModelResponse
from scf_db.models import Workspace
from scf_db.session import create_session_factory

SENTENCES = {
    "Northwind Traders is headquartered in Lisbon.": "Lisbon",
    "Northwind Traders is headquartered in Porto.": "Porto",
}


def main(state_file: Path) -> None:
    statements = [
        {
            "quote": quote,
            "subject": "Northwind Traders",
            "phrase": "is headquartered in",
            "value": city,
            "object_kind": "value",
        }
        for quote, city in SENTENCES.items()
    ]
    reply = ModelResponse(content=json.dumps({"statements": statements}))
    with create_session_factory()() as session:
        workspace = session.execute(
            select(Workspace.id).where(Workspace.slug == DEMO_WORKSPACE_SLUG)
        ).scalar_one()
        world = make_world_service(session, SimpleNamespace(complete=lambda request: reply))
        read = world.ingest(
            workspace,
            source_ref="drill.md",
            title="Drill",
            text=" ".join(SENTENCES),
            actor="drill",
        )
        facts = {
            fact.value: fact
            for fact in (world.get_fact(workspace, fact_id) for fact_id in read.fact_ids)
        }
        world.retract(workspace, facts["Porto"].id, actor="drill")
        session.commit()
    state = json.loads(state_file.read_text())
    state["facts"] = [
        {
            "id": str(facts[city].id),
            "entity_id": str(facts[city].subject_id),
            "quote": quote,
            "withdrawn": city == "Porto",
        }
        for quote, city in SENTENCES.items()
    ]
    state_file.write_text(json.dumps(state, indent=2))
    print("SEED OK: a fact with its quote, and a withdrawn one")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
