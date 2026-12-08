"""Flag likely duplicate and already-fixed issues when an issue is opened (#398).

Issue triage part 1. :func:`scf_worker.tasks.pm_dispatch.maybe_queue_triage`
queues one task per newly opened issue on a connection with ``triage.enabled``.
The task re-fetches the issue through the adapter (ADR-0014: the webhook is only a
hint) and uses its title and body only as a search query over the workspace's
knowledge, restricted to the same repository: open or closed issues are possible
duplicates, merged pull requests possible fixes. Candidates are ranked by the
cosine similarity of the vector leg, so when that leg is missing (ADR-0018) the
task posts nothing and records why.

With at least one candidate at or above the threshold it posts one comment and
adds the configured label. Machines propose, people decide (ADR-0005): it never
closes the issue, changes its status or removes a label.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from scf_api.observability.audit import AuditCategory, AuditLog
from scf_api.observability.redaction import redact_text
from scf_contracts.dtos import KnowledgeScope
from scf_db.models.pm import PMConnection
from scf_integrations.github import GitHubClient
from scf_knowledge.sync import tracker_repo
from scf_worker.celery_app import celery_app
from scf_worker.reliability import ScfTask as ScfReliableTask
from scf_worker.tasks.pm_dispatch import TRIAGE_TASK, _parse_dispatch_config

if TYPE_CHECKING:
    from scf_api.services.pm_service import PMConnectionService
    from scf_knowledge.service import KnowledgeService

logger = logging.getLogger(__name__)

MAX_CANDIDATES = 5
#: Vector-leg passages read before grouping by issue (an item spans several chunks).
_SEARCH_K = 50
_MAX_QUERY_CHARS = 4_000
_PASSAGE_CHARS = 280
_PATH_RE = re.compile(r"(issues|pulls)/([1-9][0-9]*)")
_HEADER_RE = re.compile(r"(?:Issue|PR) #\d+ \[(open|closed|merged)")


@dataclass(frozen=True)
class Candidate:
    """One issue or merged pull request that may already cover the new issue."""

    kind: str  # duplicate | fix
    number: int
    state: str  # open | closed | merged
    score: float
    passage: str
    url: str


@dataclass(frozen=True)
class TriageOutcome:
    action: str  # posted | skipped
    reason: str | None = None
    candidates: tuple[Candidate, ...] = ()


def _passage(content: str) -> str:
    """The matched text without its header or quoting, trimmed, redacted, one line."""
    body = content.split("\n", 1)[1] if "\n" in content else content
    lines = [line.removeprefix(">").strip() for line in body.splitlines()]
    text = redact_text(" ".join(" ".join(lines).split()))
    if len(text) > _PASSAGE_CHARS:
        text = text[:_PASSAGE_CHARS].rsplit(" ", 1)[0] + " ..."
    # An inline code span: no mention, link or markup from another issue's text renders.
    return text.replace("`", "'")


def find_candidates(
    knowledge: KnowledgeService,
    *,
    workspace_id: uuid.UUID,
    repo: str,
    number: int,
    query: str,
    threshold: float,
) -> list[Candidate]:
    """Up to five issues or merged pull requests of ``repo`` whose passages match ``query``."""
    scope = KnowledgeScope(workspace_id=workspace_id, repos=[repo])
    best: dict[tuple[str, int], Candidate] = {}
    for ranked in knowledge.retriever.semantic(query[:_MAX_QUERY_CHARS], scope, _SEARCH_K):
        chunk = ranked.chunk
        if chunk is None or ranked.score < threshold or not chunk.source_uri:
            continue
        try:
            if tracker_repo(chunk.source_uri).lower() != repo.lower():
                continue  # the scope matches uris by substring; keep this repository only
        except ValueError:
            continue
        path = _PATH_RE.fullmatch(chunk.path or "")
        state = _HEADER_RE.match(chunk.content)
        if path is None or state is None:
            continue
        kind, item = path.group(1), int(path.group(2))
        if kind == "issues" and item == number:
            continue
        if kind == "pulls" and state.group(1) != "merged":
            continue
        key = (kind, item)
        if key in best and best[key].score >= ranked.score:
            continue
        best[key] = Candidate(
            kind="duplicate" if kind == "issues" else "fix",
            number=item,
            state=state.group(1),
            score=ranked.score,
            passage=_passage(chunk.content),
            url=f"https://github.com/{repo}/{'issues' if kind == 'issues' else 'pull'}/{item}",
        )
    return sorted(best.values(), key=lambda c: (-c.score, c.number))[:MAX_CANDIDATES]


def render_comment(candidates: list[Candidate]) -> str:
    lines = [
        "SCF searched this repository's issues and pull requests for ones that may "
        "already cover this issue. A person decides what to do with them; SCF does not "
        "close or change this issue.",
        "",
    ]
    for c in candidates:
        what = "Possible duplicate" if c.kind == "duplicate" else "Possible fix"
        state = "merged pull request" if c.kind == "fix" else c.state
        lines.append(
            f"- {what}: [#{c.number}]({c.url}) ({state}, similarity {c.score:.2f}): `{c.passage}`"
        )
    return "\n".join(lines)


def triage_issue(
    *,
    connection: PMConnection,
    external_id: str,
    connections: PMConnectionService,
    knowledge: KnowledgeService,
    audit: AuditLog | None = None,
) -> TriageOutcome:
    """Search for duplicates and fixes of one opened issue; comment and label when found."""

    def skipped(reason: str) -> TriageOutcome:
        if audit is not None:
            audit.record(
                category=AuditCategory.SYSTEM,
                action="pm_triage_skipped",
                workspace_id=connection.workspace_id,
                connection_id=str(connection.id),
                target=external_id,
                status=reason,
            )
        return TriageOutcome("skipped", reason=reason)

    config = _parse_dispatch_config(connection)
    if config is None or not config.triage.enabled:
        return skipped("triage_disabled")
    if not knowledge.vector_configured:
        return skipped("retrieval_degraded:vector_leg_unconfigured")
    repo = GitHubClient.owner_repo(connection.external_project_key)
    adapter: Any = connections.adapter_for(connection)

    # One event loop for fetch, comment and label: the adapter's HTTP client is
    # bound to the loop that first used it.
    async def _triage() -> TriageOutcome:
        issue = await adapter.fetch_external(external_id)
        candidates = find_candidates(
            knowledge,
            workspace_id=connection.workspace_id,
            repo=repo,
            number=int(external_id),
            query=f"{issue.title}\n\n{issue.description_md or ''}",
            threshold=config.triage.threshold,
        )
        if not candidates:
            return skipped("no_candidates")
        await adapter.comment_external(external_id, render_comment(candidates))
        await adapter.add_label_external(external_id, config.triage.label)
        if audit is not None:
            audit.record(
                category=AuditCategory.SYSTEM,
                action="pm_triage",
                workspace_id=connection.workspace_id,
                connection_id=str(connection.id),
                target=external_id,
                status="posted",
                metadata={"candidates": [c.url for c in candidates]},
            )
        return TriageOutcome("posted", candidates=tuple(candidates))

    return asyncio.run(_triage())


def triage_issue_task(
    self: ScfReliableTask, connection_id: str, external_id: str
) -> dict[str, str | None]:  # pragma: no cover - prod seam
    if self.is_duplicate(f"{connection_id}:{external_id}"):
        return {"action": "skipped", "reason": "already_triaged"}
    from scf_worker.indexer import build_knowledge_service
    from scf_worker.tasks.pm_dispatch import _connection_service, _session_factory

    connections = _connection_service(_session_factory())
    connection = connections.get_connection_any_workspace(uuid.UUID(connection_id))
    if connection is None:
        return {"action": "skipped", "reason": "missing_connection"}
    outcome = triage_issue(
        connection=connection,
        external_id=external_id,
        connections=connections,
        knowledge=build_knowledge_service(),
        audit=AuditLog(),
    )
    return {"action": outcome.action, "reason": outcome.reason}


celery_app.task(name=TRIAGE_TASK, base=ScfReliableTask, bind=True)(triage_issue_task)


__all__ = ["Candidate", "TriageOutcome", "find_candidates", "render_comment", "triage_issue"]
