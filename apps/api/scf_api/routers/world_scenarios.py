"""``/world/scenarios``: what if this were so (#783).

Nothing in a scenario is a fact, so nothing else in SCF finds it: these routes are the only
way in, and only for a person signed in on the web. A member can open any scenario of the
workspace; its owner or an admin changes it or throws it away.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from scf_api.auth.rbac import Permission, can
from scf_api.deps import Principal, get_current_principal
from scf_api.routers.world import (
    PersonDep,
    ReaderDep,
    ServiceDep,
    _actor,
    _audit,
    _changes_out,
    _fact_text,
    _neighbour_out,
    _people,
    _world_errors,
)
from scf_api.schemas.world import StatementIn
from scf_api.schemas.world_scenarios import (
    ScenarioChangeOut,
    ScenarioChangesIn,
    ScenarioConflictOut,
    ScenarioDetailOut,
    ScenarioEditIn,
    ScenarioFactOut,
    ScenarioIn,
    ScenarioListOut,
    ScenarioOut,
    ScenarioResultOut,
    ScenarioSpecOut,
    ScenarioSuggestedOut,
)
from scf_api.services.spec_facts import newest_approvals
from scf_db.models import WorldScenario
from scf_world import EntityData, WorldModelService, scenarios
from scf_world.service import StatementInput

router = APIRouter(
    prefix="/world/scenarios", tags=["world"], dependencies=[Depends(get_current_principal)]
)

#: How many real changes a result shows.
MAX_CHANGED = 100


def _require_signed_in_reader(principal: ReaderDep) -> Principal:
    if not principal.web_session:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="only a signed-in person opens a scenario"
        )
    return principal


SignedInDep = Annotated[Principal, Depends(_require_signed_in_reader)]


def _can_edit(principal: Principal, row: WorldScenario) -> bool:
    return can(principal.role, Permission.ADMIN) or (
        row.user_id == principal.user_id and can(principal.role, Permission.WRITE)
    )


def _own(service: WorldModelService, principal: Principal, scenario_id: uuid.UUID) -> WorldScenario:
    """A scenario that the caller may change."""
    with _world_errors():
        row = scenarios.get_scenario(service, principal.workspace_id, scenario_id)
    if not _can_edit(principal, row):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, detail="only who started a scenario, or an admin, changes it"
        )
    return row


def _out(principal: Principal, row: WorldScenario, names: Mapping[str, str]) -> ScenarioOut:
    return ScenarioOut(
        id=row.id,
        name=row.name,
        at=row.at,
        as_of=row.as_of,
        started_at=row.started_at,
        owner_name=names.get(str(row.user_id)),
        can_edit=_can_edit(principal, row),
    )


def _detail_out(
    service: WorldModelService, principal: Principal, row: WorldScenario
) -> ScenarioDetailOut:
    workspace_id = principal.workspace_id
    changes = scenarios.changes_of(service, row)
    facts = service.repository.facts_by_ids(workspace_id, [c.fact_id for c in changes if c.fact_id])
    things = service.things_in(workspace_id, facts.values())
    said = {c.id: StatementInput.from_payload(c.payload) for c in changes if c.payload}
    ids = {end for inp in said.values() for end in (inp.subject_id, inp.object_id) if end}
    named = service.repository.entities_by_ids(workspace_id, ids)

    def in_words(inp: StatementInput) -> str:
        subject = _label(named, inp.subject_id) or inp.subject_name
        target = _label(named, inp.object_id) or inp.object_name or inp.value
        return f"{subject} {inp.phrase} {target}"

    out = _out(principal, row, _people(service, workspace_id, [str(row.user_id)]))
    return ScenarioDetailOut(
        **out.model_dump(),
        changes=[
            ScenarioChangeOut(
                action=change.action,
                fact_id=change.fact_id,
                fact=(
                    _fact_text(facts[change.fact_id], things).text
                    if change.fact_id in facts
                    else None
                ),
                text=in_words(said[change.id]) if change.id in said else None,
                statement=(
                    StatementIn(**{**change.payload, "subject": change.payload["subject_name"]})
                    if change.payload
                    else None
                ),
            )
            for change in changes
        ],
    )


def _label(things: Mapping[uuid.UUID, EntityData], thing_id: uuid.UUID | None) -> str | None:
    thing = things.get(thing_id) if thing_id is not None else None
    return thing.label if thing is not None else None


def _kept(
    service: WorldModelService, principal: Principal, action: str, row: WorldScenario
) -> None:
    """Audit a change, and commit it. Not the name: it can hold a fact's words."""
    _audit(service, principal, action, target_type="world_scenario", target_id=row.id)
    service.session.commit()


@router.get("", response_model=ScenarioListOut)
def list_scenarios(principal: SignedInDep, service: ServiceDep) -> ScenarioListOut:
    """The workspace's scenarios, the last changed first."""
    rows = scenarios.list_scenarios(service, principal.workspace_id)
    names = _people(service, principal.workspace_id, [str(row.user_id) for row in rows])
    return ScenarioListOut(items=[_out(principal, row, names) for row in rows])


@router.post("", response_model=ScenarioDetailOut, status_code=status.HTTP_201_CREATED)
def create_scenario(
    principal: PersonDep, service: ServiceDep, body: ScenarioIn
) -> ScenarioDetailOut:
    """Start a scenario from now, or from a past moment (WRITE, signed in on the web)."""
    with _world_errors():
        row = scenarios.create_scenario(
            service,
            principal.workspace_id,
            user_id=principal.user_id,
            name=body.name,
            at=body.at,
            as_of=body.as_of,
        )
    _kept(service, principal, "scenario_created", row)
    return _detail_out(service, principal, row)


@router.get("/{scenario_id}", response_model=ScenarioDetailOut)
def get_scenario(
    principal: SignedInDep, service: ServiceDep, scenario_id: uuid.UUID
) -> ScenarioDetailOut:
    """A scenario and its changes; what follows from them is ``GET …/result``."""
    with _world_errors():
        row = scenarios.get_scenario(service, principal.workspace_id, scenario_id)
    return _detail_out(service, principal, row)


@router.patch("/{scenario_id}", response_model=ScenarioDetailOut)
def edit_scenario(
    principal: PersonDep, service: ServiceDep, scenario_id: uuid.UUID, body: ScenarioEditIn
) -> ScenarioDetailOut:
    """Change its name or its moments (its owner, or an admin)."""
    row = _own(service, principal, scenario_id)
    with _world_errors():
        scenarios.edit_scenario(service, row, name=body.name, at=body.at, as_of=body.as_of)
    _kept(service, principal, "scenario_updated", row)
    return _detail_out(service, principal, row)


@router.delete("/{scenario_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_scenario(principal: PersonDep, service: ServiceDep, scenario_id: uuid.UUID) -> None:
    """Throw it away for good (its owner, or an admin). The facts are as they were."""
    row = _own(service, principal, scenario_id)
    with _world_errors():
        scenarios.delete_scenario(service, row)
    _kept(service, principal, "scenario_deleted", row)


@router.put("/{scenario_id}/changes", response_model=ScenarioDetailOut)
def put_changes(
    principal: PersonDep, service: ServiceDep, scenario_id: uuid.UUID, body: ScenarioChangesIn
) -> ScenarioDetailOut:
    """Set all the changes, in place of those before (its owner, or an admin)."""
    row = _own(service, principal, scenario_id)
    with _world_errors():
        scenarios.set_changes(service, row, [change.to_change() for change in body.changes])
    _kept(service, principal, "scenario_updated", row)
    return _detail_out(service, principal, row)


@router.get("/{scenario_id}/result", response_model=ScenarioResultOut)
def get_result(
    principal: SignedInDep, service: ServiceDep, scenario_id: uuid.UUID
) -> ScenarioResultOut:
    """What would follow, worked out now. Nothing of it is kept."""
    workspace_id = principal.workspace_id
    with _world_errors():
        row = scenarios.get_scenario(service, workspace_id, scenario_id)
    approvals = newest_approvals(service.session, workspace_id)
    outcome = scenarios.work_out(service, row, decisions=[decision for decision, _ in approvals])
    touched = {decision.id for decision in outcome.decisions}
    events = (
        service.changes(
            workspace_id, entity_ids=outcome.about, since=row.started_at, limit=MAX_CHANGED + 1
        )
        if outcome.about
        else []
    )

    def shown(items: tuple[scenarios.Consequence, ...]) -> list[ScenarioFactOut]:
        return [
            ScenarioFactOut(
                text=_fact_text(item.fact, outcome.things).text,
                subject=_neighbour_out(outcome.things[item.fact.subject_id]),
                valid_from=item.fact.valid_from,
                valid_from_precision=item.fact.valid_from_precision.value,
                valid_to=item.fact.valid_to,
                valid_to_precision=item.fact.valid_to_precision.value,
                rule=item.rule,
                because=[_fact_text(fact, outcome.things).text for fact in item.because],
            )
            for item in items
        ]

    return ScenarioResultOut(
        refused=outcome.refused,
        problems=list(outcome.problems),
        added=shown(outcome.added),
        gone=shown(outcome.gone),
        conflicts=[
            ScenarioConflictOut(
                kind=conflict.kind,
                detail=conflict.detail,
                facts=[_fact_text(fact, outcome.things).text for fact in facts],
            )
            for conflict, facts in outcome.conflicts
        ],
        specs=[
            ScenarioSpecOut(
                spec_key=version.spec_key, name=version.name, version=version.version_number
            )
            for decision, version in approvals
            if decision.id in touched
        ],
        changed=_changes_out(
            service,
            workspace_id,
            events[:MAX_CHANGED],
            next_cursor=MAX_CHANGED if len(events) > MAX_CHANGED else None,
        ),
    )


@router.post(
    "/{scenario_id}/suggest",
    response_model=ScenarioSuggestedOut,
    status_code=status.HTTP_201_CREATED,
)
def suggest(
    principal: PersonDep, service: ServiceDep, scenario_id: uuid.UUID
) -> ScenarioSuggestedOut:
    """Suggest its changes for real, as the caller. Somebody else decides on each."""
    with _world_errors():
        row = scenarios.get_scenario(service, principal.workspace_id, scenario_id)
        made = scenarios.suggest(service, row, proposer=_actor(principal))
    ids = [proposal.id for proposal in made]
    _audit(
        service,
        principal,
        "scenario_suggested",
        target_type="world_scenario",
        target_id=row.id,
        details={"proposal_ids": [str(proposal_id) for proposal_id in ids]},
    )
    service.session.commit()
    return ScenarioSuggestedOut(proposal_ids=ids)


__all__ = ["router"]
