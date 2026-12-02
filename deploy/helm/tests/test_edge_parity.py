"""The chart's edge routes like the compose Caddy edge (#409).

``deploy/caddy/Caddyfile`` is the edge that is exercised today. For every path it
sends to the API this test sends a probe request through the rendered Ingress and
HTTPRoute, and fails when the chart sends it elsewhere or the API would receive a
different path (one strips the prefix and the other does not).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from helm_chart_lib import render_docs

CADDYFILE = Path(__file__).resolve().parents[2] / "caddy" / "Caddyfile"

#: Caddy routes that send a path the API does not serve, so the chart does not copy
#: them. The API mounts its routers with no prefix (``api_prefix`` is empty), so it
#: serves ``/integrations/alerts/{provider}/webhook`` and
#: ``/integrations/pm/webhooks/...``; Caddy forwards these ``/api/v1/...`` paths
#: unstripped and the API answers 404. Both webhooks work on either edge at
#: ``/api/integrations/...`` through the stripped ``/api`` route.
CADDY_PATHS_THE_API_DOES_NOT_SERVE = {
    "/api/v1/integrations/alerts/*/webhook",
    "/api/v1/integrations/pm/webhooks/*",
}

_BLOCK = re.compile(r"^\s*(handle_path|handle)\s+(\S+)\s*\{", re.M)
_NAMED = re.compile(r"^\s*(@\S+)\s+path\s+(.+)$", re.M)


def _block_body(text: str, start: int) -> str:
    depth, i = 0, start
    while True:
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[start:i]
        i += 1


def caddy_api_routes() -> list[tuple[str, bool]]:
    """(path pattern, strips prefix) for every Caddy block proxying to the API."""
    text = CADDYFILE.read_text(encoding="utf-8")
    named = {m[1]: m[2].split() for m in _NAMED.finditer(text)}
    routes = []
    for m in _BLOCK.finditer(text):
        if "reverse_proxy api:" not in _block_body(text, m.end() - 1):
            continue
        for pattern in named.get(m[2], [m[2]]):
            routes.append((pattern, m[1] == "handle_path"))
    return routes


def _probe(pattern: str) -> str:
    return pattern.replace("*", "probe")


def _caddy_upstream(pattern: str, strips: bool, probe: str) -> str:
    if not strips:
        return probe
    prefix = pattern.removesuffix("/*")
    return probe.removeprefix(prefix) or "/"


def _prefix_matches(prefix: str, path: str) -> bool:
    prefix = prefix.rstrip("/")
    return prefix == "" or path == prefix or path.startswith(prefix + "/")


def _route(table: list[tuple[str, str, bool]], probe: str) -> tuple[str, str]:
    """Longest-prefix match: (service, path the service receives)."""
    prefix, service, strips = max(
        (r for r in table if _prefix_matches(r[0], probe)), key=lambda r: len(r[0])
    )
    upstream = probe.removeprefix(prefix.rstrip("/")) if strips else probe
    return service, upstream or "/"


def _ingress_table(docs: list[dict]) -> list[tuple[str, str, bool]]:
    table = []
    for ing in (d for d in docs if d.get("kind") == "Ingress"):
        annotations = ing["metadata"].get("annotations") or {}
        strips = annotations.get("nginx.ingress.kubernetes.io/rewrite-target") == "/$2"
        for rule in ing["spec"]["rules"]:
            for p in rule["http"]["paths"]:
                # The nginx strip form is `<prefix>(/|$)(.*)`.
                prefix = p["path"].split("(")[0]
                table.append((prefix, p["backend"]["service"]["name"], strips))
    return table


def _httproute_table(docs: list[dict]) -> list[tuple[str, str, bool]]:
    table = []
    for route in (d for d in docs if d.get("kind") == "HTTPRoute"):
        for rule in route["spec"]["rules"]:
            strips = any(
                f["type"] == "URLRewrite"
                and f["urlRewrite"]["path"]
                == {"type": "ReplacePrefixMatch", "replacePrefixMatch": "/"}
                for f in rule.get("filters", [])
            )
            for match in rule["matches"]:
                table.append((match["path"]["value"], rule["backendRefs"][0]["name"], strips))
    return table


TABLES = {"ingress": ("default", _ingress_table), "gateway": ("gateway", _httproute_table)}


def test_the_caddyfile_is_read() -> None:
    routes = dict(caddy_api_routes())
    assert routes["/api/*"] is True
    assert routes["/ws"] is False and routes["/ws/*"] is False
    assert routes["/public/*"] is False
    assert set(routes) >= CADDY_PATHS_THE_API_DOES_NOT_SERVE


@pytest.mark.parametrize("edge", list(TABLES))
@pytest.mark.parametrize(
    "pattern,strips",
    [r for r in caddy_api_routes() if r[0] not in CADDY_PATHS_THE_API_DOES_NOT_SERVE],
    ids=lambda v: str(v),
)
def test_the_chart_sends_each_caddy_api_path_to_the_api_unchanged(
    edge: str, pattern: str, strips: bool
) -> None:
    profile, parse = TABLES[edge]
    table = parse(render_docs(profile))
    probe = _probe(pattern)

    service, upstream = _route(table, probe)

    assert service == "forge-api", f"{edge}: {probe} goes to {service}, Caddy sends it to the api"
    assert upstream == _caddy_upstream(pattern, strips, probe), (
        f"{edge}: the api receives {upstream} for {probe}; behind Caddy it receives "
        f"{_caddy_upstream(pattern, strips, probe)}"
    )


@pytest.mark.parametrize("edge", list(TABLES))
def test_everything_else_goes_to_the_web_app(edge: str) -> None:
    profile, parse = TABLES[edge]
    assert _route(parse(render_docs(profile)), "/projects/1") == ("forge-web", "/projects/1")
