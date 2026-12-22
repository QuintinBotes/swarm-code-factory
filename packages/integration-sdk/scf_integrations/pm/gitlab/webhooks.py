"""GitLab issue-hook verification + parsing.

GitLab does not HMAC-sign webhook deliveries; instead a per-hook secret token
is echoed back verbatim on every event POST in the ``X-Gitlab-Token`` header,
verified here with a constant-time compare (same model as Jira's/monday.com's
per-connection secret header). Newer GitLab versions additionally send a
stable ``X-Gitlab-Event-UUID`` delivery id, used when present.
"""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime
from typing import Any

from scf_contracts.pm import PMProvider, TriggerHint, WebhookEvent
from scf_integrations.pm.sync_engine import extract_run_marker

SECRET_HEADER = "x-gitlab-token"
DELIVERY_ID_HEADER = "x-gitlab-event-uuid"
#: GitLab 17.4+: the same on every retry of one delivery (the event UUID is not).
IDEMPOTENCY_KEY_HEADER = "idempotency-key"

# GitLab issue-hook "object_attributes.action" -> normalized F18/F40 event_type.
_ACTION_MAP: dict[str, str] = {
    "open": "issue.created",
    "reopen": "issue.updated",
    "update": "issue.updated",
    "close": "issue.updated",
    "delete": "issue.deleted",
}


def verify_gitlab(secret: str, provided: str | None) -> bool:
    """Constant-time compare the per-hook secret token header."""
    if not secret or not provided:
        return False
    return hmac.compare_digest(secret, provided)


def synthesize_delivery_id(body: bytes) -> str:
    """Fallback delivery id when ``X-Gitlab-Event-UUID`` is absent."""
    return hashlib.sha256(body).hexdigest()


def label_added_hint(body: dict[str, Any]) -> TriggerHint | None:
    """The labels an issue update added, and who made it (#378).

    GitLab sends ``changes.labels.previous`` and ``current`` (label objects with
    a ``title``) only when labels changed. No label added: ``None``.
    """
    attrs = body.get("object_attributes") or {}
    changes = (body.get("changes") or {}).get("labels") or {}
    if body.get("object_kind") != "issue" or not isinstance(changes, dict):
        return None

    def titles(key: str) -> list[str]:
        return [
            str(label["title"])
            for label in changes.get(key) or []
            if isinstance(label, dict) and label.get("title")
        ]

    before = set(titles("previous"))
    added = [title for title in titles("current") if title not in before]
    if not added or not isinstance(attrs, dict) or attrs.get("iid") is None:
        return None
    user = body.get("user") or {}
    user_id = user.get("id") if isinstance(user, dict) else None
    return TriggerHint(
        labels_added=added,
        sender_id=str(user_id)
        if isinstance(user_id, int) and not isinstance(user_id, bool)
        else None,
        external_id=str(attrs["iid"]),
    )


def _push(body: dict[str, Any]) -> dict[str, Any] | None:
    """The pushed repository, ref and commit of a push hook (#948)."""
    if body.get("object_kind") != "push":
        return None
    project = body.get("project") or {}
    url = project.get("web_url") if isinstance(project, dict) else None
    return {"repository_url": url, "ref": body.get("ref"), "after": body.get("after")}


def parse_gitlab(body: dict[str, Any], *, delivery_id: str, signature_valid: bool) -> WebhookEvent:
    """Map a GitLab ``issue`` hook body onto the normalized :class:`WebhookEvent`."""
    attrs = body.get("object_attributes") or {}
    action = str(attrs.get("action") or "")
    event_type = _ACTION_MAP.get(action, "issue.updated")
    external_id = attrs.get("iid")
    return WebhookEvent(
        provider=PMProvider.gitlab,
        delivery_id=delivery_id,
        event_type=event_type,  # type: ignore[arg-type]
        external_id=str(external_id) if external_id is not None else None,
        external_key=str(external_id) if external_id is not None else None,
        signature_valid=signature_valid,
        received_at=datetime.now(UTC),
        payload={
            "action": action,
            "object_kind": body.get("object_kind"),
            "push": _push(body),
            "trigger": hint.model_dump() if (hint := label_added_hint(body)) else None,
            # #379: SCF's own note coming back (only the run id surfaces).
            "forge_run_marker": extract_run_marker(attrs.get("note"))
            if body.get("object_kind") == "note"
            else None,
        },
    )


__all__ = [
    "DELIVERY_ID_HEADER",
    "IDEMPOTENCY_KEY_HEADER",
    "SECRET_HEADER",
    "label_added_hint",
    "parse_gitlab",
    "synthesize_delivery_id",
    "verify_gitlab",
]
