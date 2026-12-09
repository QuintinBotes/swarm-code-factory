#!/usr/bin/env python3
"""Check a running production stack (deploy/docker-compose.yml), issue #224.

    python3 deploy/scripts/verify_stack.py [--url https://localhost] [--wait 600]

Passes when every service Compose starts is healthy (a one-shot step has exited 0
and a service without a healthcheck is running), and the web app, the API and the
MCP gateway answer through the edge address. Until ``--wait`` seconds have passed
it keeps checking. Exits 0 when everything passes, otherwise 1 with the first
failing service named. Standard library only, so it runs on a host without uv.

``smoke.sh`` uses the same container check while it waits for health:

    docker compose ... ps --format json | python3 verify_stack.py --unhealthy SERVICE...
"""

from __future__ import annotations

import argparse
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
COMPOSE_FILE = os.path.join(REPO_ROOT, "deploy", "docker-compose.yml")

# (service, path through the edge, text the body must contain). Caddy strips /api and /mcp.
EDGE_PROBES = (
    ("api", "/api/health/ready", '"status":"ok"'),
    ("mcp-gateway", "/mcp/health", '"status":"ok"'),
    ("web", "/", ""),
)
# Caddy's root certificate for DOMAIN=localhost (its internal CA), read from the container.
CADDY_LOCAL_ROOT = "/data/caddy/pki/authorities/local/root.crt"

Fetch = Callable[[str], tuple[int, str]]


def parse_ps(text: str) -> dict[str, dict]:
    """Map service name to its ``docker compose ps --format json`` entry.

    Compose 2.21+ prints one JSON object per line; older releases print one array.
    """
    text = text.strip()
    if not text:
        return {}
    rows = (
        json.loads(text)
        if text.startswith("[")
        else [json.loads(x) for x in text.splitlines() if x.strip()]
    )
    return {row.get("Service"): row for row in rows}


def container_problem(row: dict | None, one_shot: bool = False) -> str | None:
    """Why one service is not ready, or None when it is."""
    if row is None:
        return "absent"
    health = row.get("Health") or ""
    state = row.get("State") or ""
    if health:
        return None if health == "healthy" else health
    if state == "exited":
        code = row.get("ExitCode")
        return None if one_shot and code == 0 else f"exited {code}"
    return None if state == "running" else state or "unknown"


def unhealthy(
    ps: dict[str, dict], services: list[str], one_shots: frozenset[str] = frozenset()
) -> list[tuple[str, str]]:
    """(service, problem) for every listed service that is not ready, in list order."""
    return [(svc, p) for svc in services if (p := container_problem(ps.get(svc), svc in one_shots))]


def one_shot_services(config: dict) -> frozenset[str]:
    """Steps another service waits on to finish (temporal-schema, temporal-namespace)."""
    return frozenset(
        dep
        for svc in config.get("services", {}).values()
        for dep, spec in (svc.get("depends_on") or {}).items()
        if spec.get("condition") == "service_completed_successfully"
    )


def edge_problems(base_url: str, fetch: Fetch) -> list[tuple[str, str]]:
    """(service, problem) for every edge probe that fails, in probe order."""
    problems = []
    for service, path, expect in EDGE_PROBES:
        url = base_url.rstrip("/") + path
        try:
            status, body = fetch(url)
        except urllib.error.HTTPError as exc:
            status, body = exc.code, ""
        except (urllib.error.URLError, OSError) as exc:
            # Nothing answered at the edge address itself: that is Caddy's failure.
            reason = getattr(exc, "reason", exc)
            return [("caddy", f"edge {base_url} unreachable: {reason}")]
        if status != 200:
            problems.append((service, f"{url} returned HTTP {status}"))
        elif expect and expect not in body.replace(" ", ""):
            problems.append((service, f"{url} answered without {expect}"))
    return problems


def make_fetch(cafile_pem: str | None) -> Fetch:
    context = (
        ssl.create_default_context(cadata=cafile_pem)
        if cafile_pem
        else ssl.create_default_context()
    )

    def fetch(url: str) -> tuple[int, str]:
        with urllib.request.urlopen(url, timeout=10, context=context) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")

    return fetch


def _compose(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "compose", "-f", COMPOSE_FILE, *args],
        capture_output=True,
        text=True,
        check=False,
    )


def check_once(base_url: str, fetch: Fetch) -> list[tuple[str, str]]:
    # The rendered file lists exactly the services a plain `up` starts (no opt-in profiles).
    rendered = _compose("config", "--format", "json")
    if rendered.returncode != 0:
        return [("compose", rendered.stderr.strip() or "docker compose config failed")]
    config = json.loads(rendered.stdout)
    ps = parse_ps(_compose("ps", "--all", "--format", "json").stdout)
    problems = unhealthy(ps, list(config["services"]), one_shot_services(config))
    return problems or edge_problems(base_url, fetch)


def local_ca(base_url: str) -> str | None:
    """Caddy's internal root for a localhost edge, so the probe still verifies TLS."""
    host = urllib.parse.urlsplit(base_url).hostname
    if host not in ("localhost", "127.0.0.1"):
        return None
    out = _compose("exec", "-T", "caddy", "cat", CADDY_LOCAL_ROOT)
    return out.stdout if out.returncode == 0 and "BEGIN CERTIFICATE" in out.stdout else None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--url", default="https://localhost", help="the edge address (https://<DOMAIN>)"
    )
    parser.add_argument(
        "--wait", type=int, default=0, help="seconds to keep checking before failing"
    )
    parser.add_argument(
        "--unhealthy", nargs="+", metavar="SERVICE", help="read ps JSON on stdin (smoke.sh)"
    )
    args = parser.parse_args(argv)

    if args.unhealthy:
        print(
            " ".join(
                f"{svc}={p}" for svc, p in unhealthy(parse_ps(sys.stdin.read()), args.unhealthy)
            )
        )
        return 0

    deadline = time.monotonic() + args.wait
    ca = None
    while True:
        ca = ca or local_ca(args.url)
        problems = check_once(args.url, make_fetch(ca))
        if not problems:
            print(f"OK: every service is healthy and answers through {args.url}")
            return 0
        if time.monotonic() >= deadline:
            service, why = problems[0]
            print(f"FAIL: {service}: {why}", file=sys.stderr)
            return 1
        print("waiting for: " + " ".join(f"{svc}={p}" for svc, p in problems), flush=True)
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
