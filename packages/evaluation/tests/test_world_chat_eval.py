"""World model chat over a fixed set of questions with recorded replies (#773)."""

from __future__ import annotations

import re
import uuid
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

import scf_eval
from scf_api.deps import Principal
from scf_api.routers.knowledge import get_knowledge_service
from scf_api.routers.mcp_server import get_mcp_tool_registry
from scf_api.schemas.world_chat import ChatIn
from scf_api.services.world_chat import NO_SOURCE, Chat, ChatModel
from scf_api.services.world_service import make_world_service
from scf_contracts import (
    ModelRequest,
    ModelResponse,
    ModelStreamEvent,
    ModelToolCall,
    UserRole,
)
from scf_contracts.dtos import Chunk
from scf_db.models import KnowledgeSource, User, Workspace, WorldFact, WorldProposal
from scf_knowledge import KnowledgeService
from scf_knowledge.stores import PgVectorStore
from scf_world import Mood, RelationKind, SourceKind, StatementInput

SET = yaml.safe_load(
    (Path(scf_eval.__file__).parent / "golden" / "world_chat.yaml").read_text(encoding="utf-8")
)
CASES: list[dict[str, Any]] = SET["cases"]
WS, PERSON = uuid.uuid4(), uuid.uuid4()


def _instant(day: date) -> datetime:
    return datetime.combine(day, time(), UTC)


class Recorded:
    """A model that replays one case."""

    def __init__(self, case: dict[str, Any]) -> None:
        self._case = case
        self._asked = False
        self.listed = ""

    def complete(self, request: ModelRequest) -> ModelResponse:
        if self._asked:
            return ModelResponse()
        self._asked = True
        return ModelResponse(
            tool_calls=[
                ModelToolCall(
                    name=call["tool"],
                    arguments={
                        key: _instant(value).isoformat() if isinstance(value, date) else value
                        for key, value in call.items()
                        if key != "tool"
                    },
                )
                for call in self._case["calls"]
            ]
        )

    def stream(self, request: ModelRequest) -> Iterator[ModelStreamEvent]:
        self.listed = request.messages[-1].content

        def number(match: re.Match[str]) -> str:
            source = rf"^\[(\d+)\] .*\n.*{re.escape(match[1])}"
            found = re.search(source, self.listed, re.MULTILINE)
            assert found, f"no source says {match[1]!r}:\n{self.listed}"
            return f"[{found[1]}]"

        for word in re.findall(r"\S+\s*", re.sub(r"\[\[(.+?)\]\]", number, self._case["reply"])):
            yield ModelStreamEvent(type="text", text=word, delta=word)


@pytest.fixture
def factory(sqlite_database: Any) -> sessionmaker[Session]:
    factory = sessionmaker(bind=sqlite_database, expire_on_commit=False)
    now = [datetime(2026, 1, 1, tzinfo=UTC)]
    by: dict[str, Any] = {"source_kind": SourceKind.PERSON, "actor": str(PERSON)}
    with factory() as session:
        session.add(Workspace(id=WS, name="Eval", slug="eval"))
        session.flush()
        session.add(User(id=PERSON, workspace_id=WS, email="person@test.local"))
        docs = KnowledgeSource(workspace_id=WS, name="docs", kind="document", uri="docs")
        session.add(docs)
        world = make_world_service(session, clock=lambda: now[0])
        for relation in SET["world"]["relations"]:
            words = relation["key"].replace("_", " ")
            world.create_relation(WS, label=words, kind=RelationKind.STATE, **relation)
        ids: dict[str, uuid.UUID] = {}
        for item in SET["world"]["facts"]:
            now[0] = _instant(item["recorded"])
            said = StatementInput(
                subject_name=item["subject"],
                phrase=item["phrase"],
                predicate_key=item.get("key"),
                object_name=item.get("object"),
                value=item.get("value"),
                mood=Mood(item["mood"]) if "mood" in item else None,
                valid_from_text=item.get("from"),
                valid_to_text=item.get("to"),
            )
            if "replaces" in item:
                fact = world.supersede(WS, ids[item["replaces"]], said, **by).fact
            else:
                fact = world.assert_input(WS, said, **by).fact
            if "ref" in item:
                ids[item["ref"]] = fact.id
            if "withdrawn" in item:
                now[0] = _instant(item["withdrawn"])
                world.retract(WS, fact.id, actor=str(PERSON))
        world.derive(WS, actor="eval")
        session.commit()
    PgVectorStore(factory, None).index(
        str(docs.id),
        [Chunk(content=doc["text"], path=doc["path"]) for doc in SET["world"]["documents"]],
    )
    return factory


def test_the_set_covers_every_kind() -> None:
    assert len(CASES) >= 30
    kinds = Counter(case["id"].split("-")[0] for case in CASES)
    assert kinds["injection"] == 5
    assert min(kinds[kind] for kind in ("plan", "dispute", "worked", "nothing")) >= 2


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_the_answer_rests_on_what_it_should(
    factory: sessionmaker[Session], case: dict[str, Any]
) -> None:
    model = Recorded(case)
    chat = Chat(
        ChatIn(
            question=case["question"],
            as_of=_instant(case["as_of"]) if "as_of" in case else None,
        ),
        principal=Principal(user_id=PERSON, workspace_id=WS, role=UserRole.MEMBER),
        model=ChatModel(model, "recorded", "eval"),
        registry=get_mcp_tool_registry(),
        factory=factory,
        overrides={
            get_knowledge_service: lambda: KnowledgeService.from_session_factory(
                factory, None, None
            )
        },
    )
    with factory() as session:
        before = session.scalar(select(func.count()).select_from(WorldFact))

    events = list(chat.run())

    answer = chat.answer
    assert answer.status == "done", answer.error
    assert len(answer.sources) == len(case["cites"])
    for expected, source in zip(case["cites"], answer.sources, strict=True):
        assert source.text.startswith(expected)
    if not case["cites"]:
        assert answer.text == NO_SOURCE
    # Every number shown stands for a source that was shown.
    assert {int(n) for n in re.findall(r"\[(\d+)\]", answer.text)} == {
        source.number for source in answer.sources
    }
    assert set(case.get("marks", [])) <= {
        mark for source in answer.sources for mark in source.labels
    }
    for word in case.get("hides", []):
        assert word not in model.listed
    if case["moment"] or not case["cites"]:
        assert (answer.at, answer.as_of) == tuple(
            _instant(case["moment"][clock]) if clock in case["moment"] else None
            for clock in ("at", "as_of")
        )
    refused = [data["tool"] for name, data in events if name == "step" and data["error"]]
    assert set(case.get("refused", [])) <= set(refused)
    with factory() as session:
        assert session.scalar(select(func.count()).select_from(WorldFact)) == before
        assert session.scalar(select(func.count()).select_from(WorldProposal)) == 0
