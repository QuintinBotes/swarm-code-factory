"""The compose Caddy edge sends every route to a path the API serves (#425).

Each webhook address the reverse-proxy docs give is pushed through the Caddyfile's
routing (Caddy picks the most specific path matcher, ``handle_path`` strips its
prefix) and the path the API would receive is matched against the API's own
routes. The matching block must only ``reverse_proxy``, so the body reaches the
handler byte-for-byte and the HMAC signature still verifies.
"""

from __future__ import annotations

import re
from fnmatch import fnmatchcase
from pathlib import Path

import pytest
from starlette.routing import Match

from scf_api.main import create_app
from scf_api.settings import Settings

DEPLOY = Path(__file__).resolve().parent.parent
CADDYFILE = DEPLOY / "caddy" / "Caddyfile"
DOCS = DEPLOY.parent / "docs" / "self-hosting" / "reverse-proxy.md"

CONNECTION = "00000000-0000-0000-0000-000000000001"
#: The addresses the docs tell operators to give each provider.
WEBHOOKS = {
    "alerts": "/api/integrations/alerts/{provider}/webhook",
    "trackers": "/api/integrations/pm/webhooks/{provider}/{connection_id}",
    "github": "/api/integration/github/webhooks",
}
#: One concrete request per documented address: alerts and each tracker.
PROBES = [
    WEBHOOKS["alerts"].format(provider="pagerduty"),
    *(
        WEBHOOKS["trackers"].format(provider=p, connection_id=CONNECTION)
        for p in ("jira", "linear", "github_issues")
    ),
    WEBHOOKS["github"],
]

_BLOCK = re.compile(r"^\s*(handle_path|handle)\s+(\S+)\s*\{", re.M)
_NAMED = re.compile(r"^\s*(@\S+)\s+path\s+(.+)$", re.M)


def _body(text: str, brace: int) -> str:
    depth = 0
    for i in range(brace, len(text)):
        depth += {"{": 1, "}": -1}.get(text[i], 0)
        if depth == 0:
            return text[brace + 1 : i]
    raise AssertionError("unterminated Caddy block")


def _api_routes() -> list[tuple[str, bool, str]]:
    """(path pattern, strips prefix, block body) for each Caddy block sending to the API."""
    text = CADDYFILE.read_text(encoding="utf-8")
    named = {m[1]: m[2].split() for m in _NAMED.finditer(text)}
    routes = []
    for m in _BLOCK.finditer(text):
        body = _body(text, m.end() - 1)
        if "reverse_proxy api:" in body:
            routes += [(p, m[1] == "handle_path", body) for p in named.get(m[2], [m[2]])]
    return routes


def _through_caddy(path: str) -> tuple[str, str]:
    """(path the API receives, block body) for the most specific matching route."""
    pattern, strips, body = max(
        (r for r in _api_routes() if fnmatchcase(path, r[0])), key=lambda r: len(r[0])
    )
    return (path.removeprefix(pattern.removesuffix("/*")) if strips else path), body


@pytest.fixture(scope="module")
def api_routes() -> list:
    # The leaderboard is the one router mounted only when enabled; Caddy routes it.
    return create_app(Settings(public_leaderboard_enabled=True)).routes


def _paths(routes: list, prefix: str = "") -> list[str]:
    """Every path the API serves (FastAPI nests included routers since 0.16x)."""
    paths = []
    for r in routes:
        if hasattr(r, "original_router"):
            paths += _paths(r.original_router.routes, prefix + r.include_context.prefix)
        else:
            paths.append(prefix + getattr(r, "path", ""))
    return paths


def _api_serves(routes: list, path: str, method: str = "POST") -> bool:
    scope = {"type": "http", "path": path, "method": method, "root_path": ""}
    return any(r.matches(scope)[0] is Match.FULL for r in routes)


def test_the_docs_give_each_webhook_address() -> None:
    docs = DOCS.read_text(encoding="utf-8")
    for name, address in WEBHOOKS.items():
        assert f"`{address}`" in docs, f"docs do not give the {name} webhook address"
    assert "/api/v1/" not in docs


@pytest.mark.parametrize("probe", PROBES)
def test_a_webhook_reaches_its_handler_with_the_body_untouched(api_routes, probe: str) -> None:
    upstream, body = _through_caddy(probe)
    assert _api_serves(api_routes, upstream), f"{probe} reaches the API as {upstream}, a 404"
    directives = {line.split()[0] for line in body.splitlines() if line.strip()}
    assert directives == {"reverse_proxy"}, f"{probe} passes through {directives}"


def test_every_caddy_api_route_targets_a_path_the_api_serves(api_routes) -> None:
    for pattern, strips, _ in _api_routes():
        if strips:  # the API receives whatever follows the prefix
            continue
        prefix = pattern.removesuffix("*")
        served = [p for p in _paths(api_routes) if p.startswith(prefix)]
        assert served if pattern.endswith("*") else pattern in served, (
            f"Caddy sends {pattern} to the API unstripped, and the API serves nothing there"
        )
