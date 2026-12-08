"""Choose the repositories a board item goes to from its board's routes (#373).

A pure function with no I/O, shared by dispatch, the API and the dry-run route.

It reads only :class:`~scf_contracts.pm.RoutingFacts` (labels, a Jira component, a
Linear team or project, GitHub Projects single-select values, a GitHub issue's own
repository), never the item's title or description, so issue text cannot pick a
repository (ADR 0014). Labels can
be edited by anyone with tracker access; that is acceptable because an item can only
reach a target of its own board's routes, which an admin set, and dispatch still
applies its sender allow-list.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from scf_contracts.pm import BoardRoute, RouteDecision, RouteMatch, RoutingFacts


def _fold(values: Iterable[str]) -> set[str]:
    return {v.casefold() for v in values}


def _same(wanted: str | None, actual: str | None) -> bool:
    return wanted is None or wanted.casefold() == (actual or "").casefold()


def matches(match: RouteMatch, facts: RoutingFacts) -> bool:
    """Every key the match sets holds for ``facts``; an empty match always holds."""
    if match.labels and not _fold(match.labels) & _fold(facts.labels):
        return False
    if match.jira_component and match.jira_component.casefold() not in _fold(facts.jira_components):
        return False
    if not _same(match.linear_team, facts.linear_team):
        return False
    if not _same(match.linear_project, facts.linear_project):
        return False
    if not _same(match.repository, facts.repository):
        return False
    if match.project_field is not None:
        fields = {k.casefold(): v for k, v in facts.project_fields.items()}
        return _same(match.project_field.value, fields.get(match.project_field.field.casefold()))
    return True


def resolve(routes: Sequence[BoardRoute], facts: RoutingFacts) -> RouteDecision:
    """The first matching route by ascending priority.

    Two or more matches at the deciding priority are ``ambiguous``; no match is
    ``unroutable``. Both carry a reason.
    """
    if not routes:
        return RouteDecision(outcome="unroutable", reason="the board has no routes")
    for priority in sorted({r.priority for r in routes}):
        hits = [r for r in routes if r.priority == priority and matches(r.match, facts)]
        if len(hits) > 1:
            return RouteDecision(
                outcome="ambiguous",
                route_ids=[r.id for r in hits],
                reason=f"{len(hits)} routes of priority {priority} match the item",
            )
        if hits:
            return RouteDecision(
                outcome="routed",
                route_id=hits[0].id,
                route_ids=[hits[0].id],
                targets=hits[0].targets,
            )
    return RouteDecision(outcome="unroutable", reason="no route of the board matches the item")


__all__ = ["matches", "resolve"]
