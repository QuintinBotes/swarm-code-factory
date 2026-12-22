"""LinearAdapter — implements the async ``PMAdapter`` Protocol over ``LinearClient``."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any, ClassVar

from scf_contracts.enums import Direction
from scf_contracts.legacy_names import RUN_LABEL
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
from scf_integrations.pm.errors import MappingError, PMAuthError, ProviderError
from scf_integrations.pm.linear import mapping
from scf_integrations.pm.linear.client import LinearClient
from scf_integrations.pm.linear.webhooks import DELIVERY_ID_HEADER, parse_linear, verify_linear

SIGNATURE_HEADER = "linear-signature"


def _parse_dt(value: Any) -> datetime:
    if isinstance(value, datetime):
        return value
    if not value:
        return datetime.now(UTC)
    text = str(value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return datetime.now(UTC)


class LinearAdapter(BaseAdapter):
    supports_changed_since = True
    provider = PMProvider.linear
    status_out_table = mapping.STATUS_OUT
    status_in_table = mapping.STATUS_IN
    priority_out_table = mapping.PRIORITY_OUT
    priority_in_table = mapping.PRIORITY_IN
    field_in_table: ClassVar[dict[str, str]] = {
        "title": "title",
        "description": "description",
    }

    def __init__(
        self,
        client: LinearClient,
        ctx: AdapterContext,
        *,
        tolerance_seconds: int = 60,
    ) -> None:
        super().__init__(
            status_map=ctx.status_map,
            priority_map=ctx.priority_map,
            field_map=ctx.field_map,
        )
        self.client = client
        self.ctx = ctx
        self.tolerance_seconds = tolerance_seconds

    # ------------------------------------------------------------------ #
    # parsing                                                            #
    # ------------------------------------------------------------------ #

    def _issue_to_external(self, issue: dict[str, Any]) -> ExternalTask:
        state = issue.get("state") or {}
        state_type = state.get("type") or ""
        try:
            status_category = StatusCategory(self.map_status(state_type, Direction.IN))
        except (MappingError, ValueError):
            status_category = None
        assignee = issue.get("assignee") or {}
        labels = [
            n.get("name") for n in ((issue.get("labels") or {}).get("nodes") or []) if n.get("name")
        ]
        priority = issue.get("priority")
        return ExternalTask(
            provider=PMProvider.linear,
            external_id=str(issue.get("id") or ""),
            external_key=issue.get("identifier") or "",
            url=issue.get("url") or "",
            title=issue.get("title") or "",
            description_md=issue.get("description"),
            status_name=state.get("name") or "",
            status_category=status_category,
            priority_token=str(priority) if priority is not None else None,
            assignee_external_id=assignee.get("id"),
            assignee_email=assignee.get("email"),
            labels=labels,
            external_updated_at=_parse_dt(issue.get("updatedAt")),
            raw={},
            routing=RoutingFacts(
                labels=labels,
                linear_team=(issue.get("team") or {}).get("key") or self.ctx.external_project_key,
                linear_project=(issue.get("project") or {}).get("name"),
            ),
        )

    async def _state_id_for(self, category: StatusCategory) -> str | None:
        target_type = self.map_status(category.value, Direction.OUT)
        states = await self.client.workflow_states(self.ctx.external_project_id)
        for st in states:
            if st.get("type") == target_type:
                return str(st.get("id"))
        raise ProviderError(f"no linear workflow state of type {target_type!r} in team")

    def _scf_to_input(self, scf_task: ScfTask) -> dict[str, Any]:
        priority = int(self.map_priority(scf_task.priority.value, Direction.OUT))
        payload: dict[str, Any] = {
            "title": scf_task.title,
            "description": mapping.markdown_passthrough(scf_task.description_md),
            "priority": priority,
        }
        return payload

    # ------------------------------------------------------------------ #
    # external I/O                                                        #
    # ------------------------------------------------------------------ #

    async def fetch_external(self, external_id: str) -> ExternalTask:
        return self._issue_to_external(await self.client.get_issue(external_id))

    async def create_external(self, scf_task: ScfTask) -> ExternalTask:
        payload = self._scf_to_input(scf_task)
        payload["teamId"] = self.ctx.external_project_id
        state_id = await self._state_id_for(scf_task.status_category)
        if state_id:
            payload["stateId"] = state_id
        issue = await self.client.create_issue(payload)
        return self._issue_to_external(issue)

    async def update_external(self, external_id: str, scf_task: ScfTask) -> ExternalTask:
        payload = self._scf_to_input(scf_task)
        state_id = await self._state_id_for(scf_task.status_category)
        if state_id:
            payload["stateId"] = state_id
        issue = await self.client.update_issue(external_id, payload)
        return self._issue_to_external(issue)

    # ------------------------------------------------------------------ #
    # run write-back (#379)                                              #
    # ------------------------------------------------------------------ #

    def render_run_comment(self, body: str, run_id: object) -> str:
        """Linear drops HTML comments from markdown: the marker is a visible code span."""
        return f"{body}\n\n`{RUN_LABEL}:{run_id}`"

    async def comment_external(self, external_id: str, body: str) -> str:
        created = await self.client.create_comment(external_id, body)
        return str(created.get("id") or "")

    async def transition_external(self, external_id: str, category: StatusCategory) -> ExternalTask:
        """Move the issue to the team's first workflow state of ``category``'s type."""
        state_id = await self._state_id_for(category)
        issue = await self.client.update_issue(external_id, {"stateId": state_id})
        return self._issue_to_external(issue)

    async def link_pull_request(self, external_id: str, url: str, run_id: object) -> None:
        await self.client.create_attachment(external_id, url, f"Pull request {url}")

    async def list_external(
        self,
        *,
        cursor: str | None = None,
        limit: int = 50,
        updated_since: datetime | None = None,
    ) -> tuple[list[ExternalTask], str | None]:
        page = await self.client.list_team_issues(
            self.ctx.external_project_id,
            after=cursor,
            first=limit,
            updated_since=updated_since.isoformat() if updated_since else None,
        )
        nodes = page.get("nodes") or []
        tasks = [self._issue_to_external(n) for n in nodes]
        info = page.get("pageInfo") or {}
        next_cursor = info.get("endCursor") if info.get("hasNextPage") else None
        return tasks, next_cursor

    # ------------------------------------------------------------------ #
    # webhook + health                                                   #
    # ------------------------------------------------------------------ #

    def parse_webhook(self, body: bytes, headers: dict[str, str]) -> WebhookEvent:
        import hashlib
        import json

        try:
            data = json.loads(body or b"{}")
        except ValueError as exc:
            raise ProviderError(f"invalid linear webhook body: {exc}") from exc
        stable = {k.lower(): v for k, v in headers.items()}.get(DELIVERY_ID_HEADER)
        delivery_id = (
            f"linear:{stable}"
            if stable
            else str(data.get("webhookId") or "") + ":" + hashlib.sha256(body).hexdigest()[:16]
        )
        return parse_linear(data, delivery_id=delivery_id, signature_valid=True)

    def verify_webhook(self, body: bytes, headers: dict[str, str], secret: str) -> bool:
        import json

        lowered = {k.lower(): v for k, v in headers.items()}
        signature = lowered.get(SIGNATURE_HEADER)
        timestamp_ms: int | None = None
        try:
            data = json.loads(body or b"{}")
            ts = data.get("webhookTimestamp")
            timestamp_ms = int(ts) if ts is not None else None
        except (ValueError, TypeError):
            timestamp_ms = None
        return verify_linear(
            secret,
            body,
            signature,
            timestamp_ms=timestamp_ms,
            tolerance_seconds=self.tolerance_seconds,
        )

    async def register_webhook(self, callback_url: str, secret: str) -> str:
        payload = {
            "url": callback_url,
            "teamId": self.ctx.external_project_id,
            "secret": secret,
            "resourceTypes": ["Issue"],
        }
        result = await self.client.webhook_create(payload)
        return str(result.get("id") or "")

    async def unregister_webhook(self, external_webhook_id: str) -> None:
        await self.client.webhook_delete(external_webhook_id)

    async def get_connection_health(self) -> HealthResult:
        start = time.perf_counter()
        try:
            viewer = await self.client.viewer()
        except (PMAuthError, ProviderError) as exc:
            return HealthResult(status="error", provider=PMProvider.linear, error=str(exc))
        latency = (time.perf_counter() - start) * 1000
        return HealthResult(
            status="connected",
            provider=PMProvider.linear,
            latency_ms=latency,
            account=viewer.get("email") or viewer.get("name"),
            granted_scopes=list(self.ctx.config.get("granted_scopes", [])),
        )


__all__ = ["LinearAdapter"]
