"""Task generation from an approved spec manifest.

``spec_tasks`` turns an approved spec into phased implementation units: one task
per requirement, carrying the acceptance criteria that reference that requirement
(with a ``spec_ref`` back to the spec). Everything but the ids is deterministic
given the manifest. A task keeps the id it was first generated with, which the
engine passes in; a new task gets a random one (#452).
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from scf_contracts import (
    AcceptanceCriterion,
    RepoTarget,
    Requirement,
    SpecManifest,
    TaskDTO,
    TaskKind,
    TaskStatus,
)
from scf_spec.ids import slugify, spec_id_for_key, task_key


def _acceptance_for(manifest: SpecManifest, requirement_id: str) -> list[AcceptanceCriterion]:
    """Return the spec's acceptance criteria that reference ``requirement_id``."""
    return [a for a in manifest.acceptance_criteria if requirement_id in a.req_refs]


def test_ref_for(manifest: SpecManifest, acceptance_id: str) -> str:
    """Synthesise the canonical test reference for an acceptance criterion.

    Mirrors the requirement-to-test mapping the validate phase records; the agent
    runtime writes the real test at this path during implementation.
    """
    return f"tests/test_{slugify(manifest.id)}.py::test_{acceptance_id.lower()}"


#: Longest title before it stops being a title. A requirement is often a
#: paragraph, and a board whose every row is three lines of prose is unreadable.
_TITLE_MAX = 72


def _task_title(requirement: Requirement) -> str:
    """A one-line title from a requirement that may be a paragraph.

    Takes the first sentence, then truncates on a word boundary. The full text
    is never lost — it is the task's description.
    """
    first = requirement.text.strip().split(". ")[0].strip().rstrip(".")
    collapsed = " ".join(first.split())
    if len(collapsed) <= _TITLE_MAX:
        return collapsed or requirement.id
    clipped = collapsed[:_TITLE_MAX].rsplit(" ", 1)[0].rstrip(",;:")
    return f"{clipped}…"


def generate_tasks(
    manifest: SpecManifest, ids: Mapping[str, uuid.UUID] | None = None
) -> list[TaskDTO]:
    """Return the task list for an (approved) ``manifest``.

    ``ids`` maps a task key to the id it was generated with; any other task gets a
    random id.

    Iterates ``requirements`` only. ``non_goals`` are deliberately excluded: a
    scope exclusion is not work, and when one was written as a requirement it
    became a task marked ``ready_for_agent`` instructing an agent to do the very
    thing the spec ruled out.
    """
    spec_uuid = spec_id_for_key(manifest.id)
    tasks: list[TaskDTO] = []
    for ordinal, requirement in enumerate(manifest.requirements, start=1):
        key = task_key(manifest.id, ordinal)
        criteria = [
            AcceptanceCriterion(
                id=a.id,
                text=a.text,
                req_refs=list(a.req_refs),
                spec_ref=f"{manifest.id}/{a.id}",
            )
            for a in _acceptance_for(manifest, requirement.id)
        ]
        tasks.append(
            TaskDTO(
                id=(ids or {}).get(key) or uuid.uuid4(),
                key=key,
                spec_id=spec_uuid,
                # Link the task back to the board the spec came from. Without
                # this every generated task was orphaned — no epic, no project —
                # even though the spec was created against a real epic.
                epic_id=manifest.epic_id,
                kind=TaskKind.FEATURE,
                title=_task_title(requirement),
                description=f"Implement {requirement.id}: {requirement.text}",
                status=TaskStatus.READY_FOR_AGENT,
                execution_mode=manifest.execution_mode,
                skill_profile=manifest.skill_profile,
                acceptance_criteria=criteria,
                # The spec's repositories: without them a run has nowhere to work (#449).
                repo_targets=[RepoTarget(repo=repo) for repo in manifest.repos],
            )
        )
    return tasks


__all__ = ["generate_tasks", "test_ref_for"]
