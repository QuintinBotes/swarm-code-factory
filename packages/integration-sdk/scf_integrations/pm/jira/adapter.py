"""JiraAdapter — implements the async ``PMAdapter`` Protocol over ``JiraClient``."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any, ClassVar

from scf_contracts.enums import Direction
from scf_contracts.legacy_names import PM_SECRET_HEADER, RUN_LABEL, pm_secret
from scf_contracts.pm import (
    AdapterContext,
    ExternalTask,
    HealthResult,
    PMProvider,
    RoutingFacts,
    ScfTask,
    StatusCategory,
    WebhookEvent,
)
from scf_integrations.pm.base import BaseAdapter
from scf_integrations.pm.errors import MappingError, NoTransition, PMAuthError, ProviderError
from scf_integrations.pm.jira import mapping
from scf_integrations.pm.jira.client import JiraClient
from scf_integrations.pm.jira.webhooks import (
    DELIVERY_ID_HEADER,
    parse_jira,
    synthesize_delivery_id,
    verify_jira,
)

WEBHOOK_SECRET_HEADER = PM_SECRET_HEADER

#: What ``_issue_to_external`` reads: Jira's search returns only ids unless asked.
_FIELDS = "summary,description,status,priority,assignee,labels,components,updated"


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if not value:
        return datetime.now(UTC)
    text = str(value)
    # Jira uses e.g. 2024-01-02T10:00:00.000+0000 (no colon in offset).
    if len(text) >= 5 and (text[-5] in "+-") and text[-3] != ":":
        text = f"{text[:-2]}:{text[-2:]}"
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return datetime.now(UTC)


class JiraAdapter(BaseAdapter):
    supports_changed_since = True
    provider = PMProvider.jira
    status_out_table = mapping.STATUS_OUT
    status_in_table = mapping.STATUS_IN
    priority_out_table = mapping.PRIORITY_OUT
    priority_in_table = mapping.PRIORITY_IN
    field_in_table: ClassVar[dict[str, str]] = {
        "summary": "title",
        "description": "description",
    }

    def __init__(self, client: JiraClient, ctx: AdapterContext) -> None:
        super().__init__(
            status_map=ctx.status_map,
            priority_map=ctx.priority_map,
            field_map=ctx.field_map,
        )
        self.client = client
        self.ctx = ctx
        self.issue_type = str(ctx.config.get("issue_type", "Task"))

    # ------------------------------------------------------------------ #
    # parsing                                                            #
    # ------------------------------------------------------------------ #

    def _issue_to_external(self, issue: dict[str, Any]) -> ExternalTask:
        fields = issue.get("fields") or {}
        status = fields.get("status") or {}
        category_key = ((status.get("statusCategory") or {}).get("key")) or "new"
        try:
            scf_cat = self.map_status(category_key, Direction.IN)
            status_category = StatusCategory(scf_cat)
        except (MappingError, ValueError):
            status_category = None
        priority = fields.get("priority") or {}
        assignee = fields.get("assignee") or {}
        key = issue.get("key") or ""
        base = (self.ctx.external_base_url or "").rstrip("/")
        return ExternalTask(
            provider=PMProvider.jira,
            external_id=str(issue.get("id") or ""),
            external_key=key,
            url=f"{base}/browse/{key}" if base else key,
            title=fields.get("summary") or "",
            description_md=mapping.adf_to_markdown(fields.get("description")),
            status_name=status.get("name") or "",
            status_category=status_category,
            priority_token=priority.get("name"),
            assignee_external_id=assignee.get("accountId"),
            assignee_email=assignee.get("emailAddress"),
            labels=list(fields.get("labels") or []),
            external_updated_at=_parse_dt(fields.get("updated")),
            raw={},
            routing=RoutingFacts(
                labels=list(fields.get("labels") or []),
                jira_components=[
                    c["name"] for c in fields.get("components") or [] if c.get("name")
                ],
            ),
        )

    def _scf_to_fields(self, scf_task: ScfTask) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "summary": scf_task.title,
            "description": mapping.markdown_to_adf(scf_task.description_md),
            "priority": {"name": self.map_priority(scf_task.priority.value, Direction.OUT)},
        }
        if scf_task.label_names:
            fields["labels"] = list(scf_task.label_names)
        return fields

    # ------------------------------------------------------------------ #
    # external I/O                                                        #
    # ------------------------------------------------------------------ #

    async def fetch_external(self, external_id: str) -> ExternalTask:
        return self._issue_to_external(await self.client.get_issue(external_id))

    async def create_external(self, scf_task: ScfTask) -> ExternalTask:
        fields = self._scf_to_fields(scf_task)
        fields["project"] = {"key": self.ctx.external_project_key}
        fields["issuetype"] = {"name": self.issue_type}
        created = await self.client.create_issue(fields)
        external_id = str(created.get("id") or created.get("key") or "")
        return await self.fetch_external(external_id)

    async def update_external(self, external_id: str, scf_task: ScfTask) -> ExternalTask:
        await self.client.update_issue(external_id, self._scf_to_fields(scf_task))
        await self._apply_transition(external_id, scf_task.status_category)
        return await self.fetch_external(external_id)

    async def _apply_transition(self, external_id: str, category: StatusCategory) -> None:
        target_category = self.map_status(category.value, Direction.OUT)
        transitions = await self.client.get_transitions(external_id)
        for tr in transitions:
            to = tr.get("to") or {}
            cat = (to.get("statusCategory") or {}).get("key")
            if cat == target_category:
                await self.client.do_transition(external_id, str(tr.get("id")))
                return
        # No matching transition: surfaced as an error by the engine (no silent drop).
        raise NoTransition(f"no jira transition to category {target_category!r} for {external_id}")

    # ------------------------------------------------------------------ #
    # run write-back (#379)                                              #
    # ------------------------------------------------------------------ #

    def render_run_comment(self, body: str, run_id: object) -> str:
        """Jira keeps comments as document text: the marker is a visible last line."""
        return "\n\n".join((body, f"{RUN_LABEL}:{run_id}"))

    async def comment_external(self, external_id: str, body: str) -> str:
        created = await self.client.add_comment(external_id, mapping.markdown_to_adf(body))
        return str(created.get("id") or "")

    async def transition_external(self, external_id: str, category: StatusCategory) -> ExternalTask:
        """Take the issue's own transition into ``category``; :class:`NoTransition` if none."""
        await self._apply_transition(external_id, category)
        return await self.fetch_external(external_id)

    async def link_pull_request(self, external_id: str, url: str, run_id: object) -> None:
        """A remote link keyed on the pull request URL: a repeat updates, never duplicates."""
        await self.client.add_remote_link(
            external_id,
            {"globalId": url, "object": {"url": url, "title": f"Pull request {url}"}},
        )

    async def list_external(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        updated_since: datetime | None = None,
    ) -> tuple[list[ExternalTask], str | None]:
        jql = f"project = {self.ctx.external_project_key} ORDER BY created ASC"
        if updated_since is not None:
            # Relative JQL is measured on Jira's clock, so the user's profile
            # timezone (absolute JQL dates are read in it) cannot shift it.
            minutes = int((datetime.now(UTC) - updated_since).total_seconds() // 60) + 1
            jql = (
                f"project = {self.ctx.external_project_key} "
                f'AND updated >= "-{max(minutes, 1)}m" ORDER BY updated ASC'
            )
        page_token = None
        if cursor:
            # A page token goes with its own query, and the minutes above move on.
            jql, page_token = cursor.split("\n", 1)
        issues, following = await self.client.search_page(
            jql, _FIELDS, page_token, max_results=limit
        )
        return [self._issue_to_external(i) for i in issues], (
            f"{jql}\n{following}" if following else None
        )

    # ------------------------------------------------------------------ #
    # webhook + health                                                   #
    # ------------------------------------------------------------------ #

    def parse_webhook(self, body: bytes, headers: dict[str, str]) -> WebhookEvent:
        import json

        try:
            data = json.loads(body or b"{}")
        except ValueError as exc:
            raise ProviderError(f"invalid jira webhook body: {exc}") from exc
        # Atlassian's stable delivery id survives retries; it is namespaced by
        # connection because delivery ids are unique across every provider.
        stable = {k.lower(): v for k, v in headers.items()}.get(DELIVERY_ID_HEADER)
        delivery_id = (
            f"jira:{self.ctx.connection_id}:{stable}" if stable else synthesize_delivery_id(body)
        )
        return parse_jira(data, delivery_id=delivery_id, signature_valid=True)

    def verify_webhook(self, body: bytes, headers: dict[str, str], secret: str) -> bool:
        lowered = {k.lower(): v for k, v in headers.items()}
        return verify_jira(secret, pm_secret(lowered))

    async def register_webhook(self, callback_url: str, secret: str) -> str:
        jql = f"project = {self.ctx.external_project_key}"
        payload = {
            "name": f"scf-pm-{self.ctx.connection_id}",
            "url": callback_url,
            "events": ["jira:issue_created", "jira:issue_updated", "jira:issue_deleted"],
            "filters": {"issue-related-events-section": jql},
        }
        result = await self.client.register_webhook(payload)
        webhook_id = result.get("id") or (result.get("self") or "").rsplit("/", 1)[-1]
        return str(webhook_id)

    async def unregister_webhook(self, external_webhook_id: str) -> None:
        await self.client.unregister_webhook(external_webhook_id)

    async def get_connection_health(self) -> HealthResult:
        start = time.perf_counter()
        try:
            me = await self.client.myself()
        except PMAuthError as exc:
            return HealthResult(status="error", provider=PMProvider.jira, error=str(exc))
        except ProviderError as exc:
            return HealthResult(status="error", provider=PMProvider.jira, error=str(exc))
        latency = (time.perf_counter() - start) * 1000
        return HealthResult(
            status="connected",
            provider=PMProvider.jira,
            latency_ms=latency,
            account=me.get("emailAddress") or me.get("displayName"),
            granted_scopes=list(self.ctx.config.get("granted_scopes", [])),
        )


__all__ = ["JiraAdapter"]
