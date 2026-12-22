"""How well a model matches documents' words to a vocabulary, on recorded replies (#762).

No live model: the fixture holds what a model answered to these very requests. A changed
question makes the recording worthless, so the test then asks for a new one.
"""

from __future__ import annotations

import hashlib
import json
from itertools import batched
from pathlib import Path
from typing import Any

from scf_contracts import ModelRequest
from scf_world import ClassDef, RelationDef, RelationKind
from scf_world.links import WORDS_PER_CALL, Words, build_link_request, parse_link_reply

FIXTURE = Path(__file__).parent / "fixtures" / "world" / "phrases.json"
#: Raising a floor is the builder's choice; lowering one is the owner's (design 11.8).
PRECISION_FLOOR = 0.95
RECALL_FLOOR = 0.70


def _load() -> dict[str, Any]:
    return json.loads(FIXTURE.read_text())


def _vocabulary(fixture: dict[str, Any]) -> tuple[dict[str, RelationDef], dict[str, ClassDef]]:
    relations = {
        row["key"]: RelationDef(
            key=row["key"],
            label=row["label"],
            kind=RelationKind.STATE,
            domain_class=row["domain"],
            range_class=row["range"],
        )
        for row in fixture["relations"]
    }
    return relations, {row["key"]: ClassDef(**row) for row in fixture["kinds"]}


def _batches(fixture: dict[str, Any]) -> list[tuple[list[dict[str, Any]], list[Words]]]:
    return [
        (list(rows), [Words(r["kind"], r["phrase"], (r["quote"],)) for r in rows])
        for rows in batched(fixture["phrases"], WORDS_PER_CALL)
    ]


def requests(fixture: dict[str, Any]) -> list[ModelRequest]:
    """The questions the fixture's replies answer."""
    vocabulary = _vocabulary(fixture)
    return [build_link_request(words, *vocabulary) for _, words in _batches(fixture)]


def question_hash(request: ModelRequest) -> str:
    said = f"{request.system}\n{request.messages[0].content}"
    return hashlib.sha256(said.encode()).hexdigest()


def test_the_set_is_large_enough_and_a_third_matches_nothing() -> None:
    phrases = _load()["phrases"]
    assert len({(row["kind"], row["phrase"]) for row in phrases}) == len(phrases) >= 100
    nothing = sum(row["target"] is None for row in phrases)
    assert 0.25 <= nothing / len(phrases) <= 0.4


def test_the_replies_answer_the_question_as_it_is_now() -> None:
    fixture = _load()
    assert [reply["question"] for reply in fixture["replies"]] == [
        question_hash(request) for request in requests(fixture)
    ], "the question changed: record new replies to it"


def test_precision_and_recall_stay_above_their_floors() -> None:
    fixture = _load()
    vocabulary = _vocabulary(fixture)
    right = suggested = wanted = 0
    for (rows, words), reply in zip(_batches(fixture), fixture["replies"], strict=True):
        for row, answer in zip(
            rows, parse_link_reply(reply["content"], words, *vocabulary), strict=True
        ):
            wanted += row["target"] is not None
            suggested += answer.target_key is not None
            right += answer.target_key is not None and (answer.target_key, answer.inverse) == (
                row["target"],
                row["inverse"],
            )
    precision, recall = right / suggested, right / wanted
    assert precision >= PRECISION_FLOOR, f"precision {precision:.3f}"
    assert recall >= RECALL_FLOOR, f"recall {recall:.3f}"
