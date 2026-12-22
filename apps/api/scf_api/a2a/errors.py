"""The A2A errors SCF returns over JSON-RPC (A2A v1.0.1 §5.4 and §9.5)."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError

from scf_api.mcp_server.protocol import INVALID_PARAMS, JsonRpcError

_DOMAIN = "a2a-protocol.org"
#: Codes the specification assigns, with the reason each carries in ``error.data``.
_A2A_CODES = {
    "TASK_NOT_FOUND": -32001,
    "TASK_NOT_CANCELABLE": -32002,
    "PUSH_NOTIFICATION_NOT_SUPPORTED": -32003,
    "UNSUPPORTED_OPERATION": -32004,
    "CONTENT_TYPE_NOT_SUPPORTED": -32005,
    "VERSION_NOT_SUPPORTED": -32009,
}
#: Outside the range A2A reserves (-32001 to -32099): SCF's own refusals.
REFUSED = -32000


def _info(reason: str, domain: str) -> list[dict[str, Any]]:
    return [
        {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": reason, "domain": domain}
    ]


def a2a_error(reason: str, message: str) -> JsonRpcError:
    """An error the A2A specification defines."""
    return JsonRpcError(_A2A_CODES[reason], message, data=_info(reason, _DOMAIN))


def refused(reason: str, message: str, *, http_status: int = 200) -> JsonRpcError:
    """SCF will not do what was asked: a missing permission, a pause, a spent cap."""
    return JsonRpcError(REFUSED, message, data=_info(reason, "scf"), http_status=http_status)


def invalid(field: str, description: str) -> JsonRpcError:
    return _invalid([{"field": field, "description": description}])


def invalid_params(exc: ValidationError) -> JsonRpcError:
    """Where the parameters are wrong and why, never the refused value."""
    return _invalid(
        [
            {"field": ".".join(str(part) for part in error["loc"]), "description": error["msg"]}
            for error in exc.errors(include_url=False, include_input=False, include_context=False)
        ]
    )


def _invalid(violations: list[dict[str, str]]) -> JsonRpcError:
    return JsonRpcError(
        INVALID_PARAMS,
        "invalid parameters",
        data=[
            {
                "@type": "type.googleapis.com/google.rpc.BadRequest",
                "fieldViolations": violations,
            }
        ],
    )


__all__ = ["REFUSED", "a2a_error", "invalid", "invalid_params", "refused"]
