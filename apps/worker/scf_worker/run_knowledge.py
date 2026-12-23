"""What a governed run's builder is told about its repository (#936).

Before the agent starts, SCF searches the workspace's knowledge index and world model
for the run's repository, and the workspace's own documents when every repository of the
run opted in, and puts what fits the budget in the objective's ``knowledge``
context, which the prompt renders as labelled data (ADR-0014). An issue's text chooses the
search words, so the search never reaches another repository.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy.orm import Session, sessionmaker

from scf_api.services.context_service import assemble_context
from scf_api.services.repositories import workspace_documents_allowed
from scf_api.services.world_service import make_world_service
from scf_contracts import AgentObjective
from scf_worker.indexer import build_knowledge_service

logger = logging.getLogger("scf_worker.run_knowledge")

#: Tokens of retrieved text one prompt may carry (``context_service.count_tokens``).
KNOWLEDGE_BUDGET_TOKENS = 8_000


@dataclass(frozen=True)
class SuppliedKnowledge:
    """The items for the prompt, their ``context_refs`` and what the run record says."""

    status: dict[str, Any]
    items: list[dict[str, str]] = field(default_factory=list)
    refs: list[dict[str, str]] = field(default_factory=list)


def supply_knowledge(
    factory: sessionmaker[Session],
    workspace_id: uuid.UUID,
    repo: str | None,
    objective: AgentObjective,
) -> SuppliedKnowledge:
    """Passages, facts and accepted lessons of ``repo`` for ``objective``.

    Documents of the whole workspace come in too when every repository the objective
    targets opted in.

    A run without them is still a valid run, so a failed search does not fail it: the
    status says what went wrong.
    """
    if repo is None:
        return SuppliedKnowledge({"status": "none", "reason": "the run names no repository"})
    task = "\n".join(
        [
            objective.objective,
            objective.description or "",
            *(criterion.text for criterion in objective.acceptance_criteria),
        ]
    )
    try:
        with factory() as session:
            documents = workspace_documents_allowed(
                session, workspace_id, [repo, *(t.repo for t in objective.repo_targets)]
            )
            bundle = assemble_context(
                session=session,
                world=make_world_service(session),
                knowledge=build_knowledge_service(factory),
                spec_engine=None,  # the run's approved plan is already in the prompt
                workspace_id=workspace_id,
                task=task,
                budget_tokens=KNOWLEDGE_BUDGET_TOKENS,
                template="implementation",
                only_repo=repo,
                workspace_documents=documents,
            )
    except Exception as exc:
        logger.exception("no knowledge for a run on %s", repo)
        return SuppliedKnowledge({"status": "failed", "reason": type(exc).__name__})
    return SuppliedKnowledge(
        {
            "status": "supplied" if bundle.items else "none",
            "items": len(bundle.items),
            "left_out": bundle.dropped_total,
            "tokens": bundle.total_tokens,
            "budget_tokens": bundle.budget_tokens,
            "legs": bundle.legs,
            "workspace_documents": documents,
        },
        [{"source": item.source, "text": item.text} for item in bundle.items],
        [{"kind": ref.kind, "id": ref.id} for ref in bundle.context_refs],
    )
