"""Monday.com webhook verification + parsing.

A webhook made with an integration app's token carries a JWT in ``Authorization``,
signed with that app's signing secret; ``aud`` is the address it was sent to. It does
not cover the body, which is only a hint anyway. A proxy that adds SCF's own secret
header is accepted too, with a constant-time compare.

monday.com first POSTs ``{"challenge": "<token>"}`` to a new webhook's address and
expects the token back. The webhook route answers that (:func:`challenge_of`), and only
while an administrator is setting the webhook up.
"""

from __future__ import annotations

import hmac
import json
from datetime import UTC, datetime
from typing import Any

import jwt

from scf_contracts.legacy_names import PM_SECRET_HEADER as SECRET_HEADER
from scf_contracts.pm import PMProvider, WebhookEvent

# monday.com event "type" -> normalized F18/F40 event_type.
_EVENT_MAP: dict[str, str] = {
    "create_pulse": "issue.created",
    "create_item": "issue.created",
    "delete_pulse": "issue.deleted",
    "delete_item": "issue.deleted",
}


#: More than monday.com's token needs; nothing larger is sent back.
MAX_CHALLENGE_BYTES = 1024


def challenge_of(body: bytes) -> str | None:
    """The token to send back when ``body`` is monday's first request to a new webhook."""
    if len(body) > MAX_CHALLENGE_BYTES:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    challenge = data.get("challenge") if isinstance(data, dict) else None
    return challenge if isinstance(challenge, str) and challenge else None


def verify_monday_jwt(secret: str, address: str, authorization: str | None) -> bool:
    """Whether ``authorization`` is a live JWT for ``address``, signed with ``secret``."""
    if not secret or not address or not authorization:
        return False
    try:
        jwt.decode(
            authorization.removeprefix("Bearer "),
            secret,
            algorithms=["HS256"],
            audience=address,
            options={"require": ["exp", "aud"]},
        )
    except jwt.PyJWTError:
        return False
    return True


def verify_monday(secret: str, provided: str | None) -> bool:
    """Constant-time compare the per-connection webhook secret header."""
    if not secret or not provided:
        return False
    return hmac.compare_digest(secret, provided)


def parse_monday(body: dict[str, Any], *, delivery_id: str, signature_valid: bool) -> WebhookEvent:
    """Map a monday.com webhook body onto the normalized :class:`WebhookEvent`."""
    event = body.get("event") or {}
    event_type = _EVENT_MAP.get(str(event.get("type") or ""), "issue.updated")
    pulse_id = event.get("pulseId")
    external_id = str(pulse_id) if pulse_id is not None else None
    changed_at = event.get("changedAt") or event.get("triggerTime")
    received_at = _parse_ts(changed_at)
    return WebhookEvent(
        provider=PMProvider.monday,
        delivery_id=delivery_id,
        event_type=event_type,  # type: ignore[arg-type]
        external_id=external_id,
        external_key=external_id,
        signature_valid=signature_valid,
        received_at=received_at,
        payload={"type": event.get("type"), "board_id": event.get("boardId")},
    )


def _parse_ts(value: Any) -> datetime:
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            pass
    return datetime.now(UTC)


__all__ = [
    "SECRET_HEADER",
    "challenge_of",
    "parse_monday",
    "verify_monday",
    "verify_monday_jwt",
]
