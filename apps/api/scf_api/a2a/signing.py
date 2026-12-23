"""Signing the Agent Card (A2A v1.0.1 §8.4): RFC 8785 canonical JSON, then a JWS.

The key is the deployment's attestation key (``scf_api.services.attestation_keys``).
"""

from __future__ import annotations

import base64
import json
from typing import Any

from scf_obs.attest.signing import SigningKey

#: Where the verification key is served, under ``Settings.public_url``.
JWKS_PATH = "/a2a/jwks.json"
#: The largest integer RFC 8785's number format carries exactly.
_MAX_INTEGER = 2**53 - 1

#: Per A2A message, the fields kept even at their default value: those marked REQUIRED
#: or ``optional`` in ``specification/a2a.proto``.
_KEPT: dict[str, frozenset[str]] = {
    "AgentCard": frozenset(
        {
            "name",
            "description",
            "supportedInterfaces",
            "version",
            "capabilities",
            "defaultInputModes",
            "defaultOutputModes",
            "skills",
            "documentationUrl",
            "iconUrl",
        }
    ),
    "AgentInterface": frozenset({"url", "protocolBinding", "protocolVersion"}),
    "AgentCapabilities": frozenset({"streaming", "pushNotifications", "extendedAgentCard"}),
    "AgentSkill": frozenset({"id", "name", "description", "tags"}),
    "HTTPAuthSecurityScheme": frozenset({"scheme"}),
}
#: The message a field holds (one, a list or a map of them), for the fields SCF's card
#: uses. A message is kept when it is empty: only its own fields have defaults.
_HOLDS: dict[tuple[str, str], str] = {
    ("AgentCard", "supportedInterfaces"): "AgentInterface",
    ("AgentCard", "capabilities"): "AgentCapabilities",
    ("AgentCard", "skills"): "AgentSkill",
    ("AgentCard", "securitySchemes"): "map:SecurityScheme",
    ("AgentCard", "securityRequirements"): "SecurityRequirement",
    ("SecurityScheme", "httpAuthSecurityScheme"): "HTTPAuthSecurityScheme",
    ("SecurityRequirement", "schemes"): "map:StringList",
}


def signed_content(card: dict[str, Any]) -> dict[str, Any]:
    """What a signature covers: ``card`` without ``signatures`` and default values (§8.4.1)."""
    return _without_defaults({k: v for k, v in card.items() if k != "signatures"}, "AgentCard")


def _without_defaults(message: dict[str, Any], kind: str) -> dict[str, Any]:
    kept = _KEPT.get(kind, frozenset())
    content: dict[str, Any] = {}
    for field, value in message.items():
        held = _HOLDS.get((kind, field))
        if held is None:
            if field in kept or value not in ("", 0, False, [], {}, None):
                content[field] = value
        elif held.startswith("map:"):
            held = held.removeprefix("map:")
            if value:
                content[field] = {k: _without_defaults(v, held) for k, v in value.items()}
        elif isinstance(value, list):
            if value or field in kept:
                content[field] = [_without_defaults(item, held) for item in value]
        else:
            content[field] = _without_defaults(value, held)
    return content


def canonicalize(value: Any) -> bytes:
    """``value`` as RFC 8785 canonical JSON.

    Takes what a card holds: strings, booleans, null, integers, arrays and objects. A
    float raises ``TypeError``, rather than be written in another form than RFC 8785's.
    """
    return _jcs(value).encode()  # a lone surrogate raises, as RFC 8785 §3.2.2.2 requires


def _jcs(value: Any) -> str:
    if value is None or isinstance(value, bool | str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, int):
        if abs(value) > _MAX_INTEGER:
            raise ValueError("RFC 8785 cannot represent this integer exactly")
        return str(value)
    if isinstance(value, list):
        return f"[{','.join(map(_jcs, value))}]"
    if isinstance(value, dict):
        # Property names sort by their UTF-16 code units (§3.2.3).
        names = sorted(value, key=lambda name: name.encode("utf-16-be"))
        return f"{{{','.join(f'{_jcs(name)}:{_jcs(value[name])}' for name in names)}}}"
    raise TypeError(f"cannot canonicalize {type(value).__name__}")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_card(card: dict[str, Any], key: SigningKey, *, public_url: str) -> dict[str, Any]:
    """``card`` with one signature by ``key`` (§8.4.2)."""
    header = {
        "alg": "EdDSA",
        "typ": "JOSE",
        "kid": key.keyid,
        "jku": f"{public_url.rstrip('/')}{JWKS_PATH}",
    }
    protected = _b64url(canonicalize(header))
    signing_input = f"{protected}.{_b64url(canonicalize(signed_content(card)))}"
    signature = _b64url(key.private_key.sign(signing_input.encode("ascii")))
    return {**card, "signatures": [{"protected": protected, "signature": signature}]}


def jwk_set(key: SigningKey | None) -> dict[str, Any]:
    """The public half of ``key`` as a JWK Set (RFC 7517, RFC 8037); empty without one."""
    if key is None:
        return {"keys": []}
    return {
        "keys": [
            {
                "kty": "OKP",
                "crv": "Ed25519",
                "x": _b64url(base64.b64decode(key.public_key_b64)),
                "kid": key.keyid,
                "use": "sig",
                "alg": "EdDSA",
            }
        ]
    }


__all__ = ["JWKS_PATH", "canonicalize", "jwk_set", "sign_card", "signed_content"]
