"""The public Agent Card (A2A v1.0.1 §4.4 and §8).

Everything in it is the same for every caller and workspace: it is served without
credentials. ``url`` comes from the configured public address, never from the request.
"""

from __future__ import annotations

from typing import Any

from scf_api import __version__

#: The A2A protocol version SCF speaks (ADR-0016). Cards and requests carry only
#: ``Major.Minor``; the specification release read is v1.0.1 (2026-05-28).
A2A_VERSION = "1.0"
#: The interface's path under ``Settings.public_url``.
INTERFACE_PATH = "/a2a"
#: Where the card is served, at the API's root (§8.2).
CARD_PATH = "/.well-known/agent-card.json"


def build_agent_card(public_url: str) -> dict[str, Any]:
    """The Agent Card of the SCF installation at ``public_url``."""
    return {
        "name": "Swarm Code Factory",
        "description": (
            "A governed software factory. A message becomes a board task and a governed "
            "workflow run on a connected repository; people approve its gates in SCF."
        ),
        "supportedInterfaces": [
            {
                "url": f"{public_url.rstrip('/')}{INTERFACE_PATH}",
                "protocolBinding": "JSONRPC",
                "protocolVersion": A2A_VERSION,
            }
        ],
        "version": __version__,
        "capabilities": {
            "streaming": False,
            "pushNotifications": False,
            "extendedAgentCard": False,
        },
        "securitySchemes": {
            "scfApiKey": {
                "httpAuthSecurityScheme": {
                    "scheme": "Bearer",
                    "description": "An SCF API key of the workspace the runs belong to.",
                }
            }
        },
        # An empty scope list is left out: the card then holds no default value, which a
        # client must remove before it verifies the signature (§8.4.3).
        "securityRequirements": [{"schemes": {"scfApiKey": {}}}],
        "defaultInputModes": ["text/plain", "application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": [
            {
                "id": "governed-change",
                "name": "Governed code change",
                "description": (
                    "Runs a code change on a connected repository through SCF's specification, "
                    "plan, check and review gates. Describe the change in a text part. Name the "
                    'repository in a data part, {"repository": "owner/name"}, unless the '
                    "workspace has exactly one. Send returnImmediately: true and poll the task."
                ),
                "tags": ["software-engineering", "code-change", "governance"],
            }
        ],
    }


__all__ = ["A2A_VERSION", "CARD_PATH", "INTERFACE_PATH", "build_agent_card"]
