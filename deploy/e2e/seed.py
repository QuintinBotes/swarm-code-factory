"""Fill an SCF install with data through its public API, then check it survived (#407).

The upgrade tests run ``seed`` against the previous release, upgrade, and run
``verify`` against the candidate (and against a stack restored from a backup).
Everything goes through the API a user calls, never SQL, so a pass means a user
sees the same data after the upgrade.

    python3 deploy/e2e/seed.py seed   --base-url URL --token ADMIN_KEY --state FILE
    python3 deploy/e2e/seed.py verify --base-url URL --token ADMIN_KEY --state FILE

``--state`` holds the seeded ids, the expected values and the minted API key's
token, so ``verify`` can authenticate with that old key. It is a throwaway test
credential; keep the file in a temporary directory.

Not seeded: a completed run. That needs the issue-to-pull-request scenario
driver of #369, which has not merged.

Standard library only, so it runs from any checkout without ``uv sync``.
"""

from __future__ import annotations

import argparse
import json
import ssl
import sys
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

Call = Callable[..., Any]


def make_call(base_url: str, token: str, *, cafile: str | None = None) -> Call:
    """Return ``call(method, path, body=None, token=None)`` that raises on a non-2xx."""
    # The compose edge serves https://localhost from Caddy's internal CA: trust that root.
    ctx = ssl.create_default_context(cafile=cafile)

    def call(method: str, path: str, body: Any = None, token_: str | None = None) -> Any:
        req = urllib.request.Request(
            base_url.rstrip("/") + path,
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {token_ or token}",
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib.request.urlopen(req, context=ctx, timeout=30) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode(errors="replace")[:300]
            raise RuntimeError(f"{method} {path} -> {exc.code}: {detail}") from exc
        return json.loads(raw) if raw else None

    return call


def seed(call: Call) -> dict[str, Any]:
    """Create one of each thing an upgrade must keep and return what to check."""
    tag = uuid.uuid4().hex[:8]
    epic = call("POST", "/board/epics", {"title": f"upgrade epic {tag}"})
    tasks = [
        call("POST", "/board/tasks", {"title": f"upgrade task {tag} {n}", "epic_id": epic["id"]})
        for n in (1, 2)
    ]
    call("POST", f"/board/tasks/{tasks[1]['id']}/status", {"status": "ready"})

    def gate(task: dict[str, Any]) -> dict[str, Any]:
        return call(
            "POST",
            "/approvals",
            {
                "gate_type": "deploy",
                "subject_type": "task",
                "subject_id": task["id"],
                "task_id": task["id"],
                "title": f"upgrade gate {task['key']}",
            },
        )

    decided, pending = gate(tasks[0]), gate(tasks[1])
    # One admin key raises and decides, as on a one-person install; off by default.
    call("PUT", "/approvals/settings", {"requester_may_decide": True})
    call("POST", f"/approvals/{decided['id']}/decision", {"decision": "approve", "note": tag})

    key = call("POST", "/auth/api-keys", {"name": f"upgrade-key-{tag}", "role": "member"})
    secret = call(
        "POST",
        "/auth/secrets",
        {"name": f"upgrade-secret-{tag}", "secret": f"sk-upgrade-{uuid.uuid4().hex}"},
    )
    spec = call(
        "POST",
        "/spec/specs",
        {
            "epic_id": epic["id"],
            "name": f"upgrade spec {tag}",
            "requirements": [{"id": "R1", "text": "data survives an upgrade"}],
        },
    )
    return {
        "epic": {"id": epic["id"], "title": epic["title"]},
        "tasks": [{"id": t["id"], "title": t["title"]} for t in tasks],
        "task_status": {tasks[1]["id"]: "ready"},
        "approvals": {decided["id"]: "approved", pending["id"]: "pending"},
        "api_key": {"id": key["id"], "token": key["token"]},
        "secret_id": secret["id"],
        "spec": {"id": spec["id"], "name": spec["name"]},
    }


def verify(call: Call, state: dict[str, Any]) -> list[str]:
    """Read every seeded item back; return one line per thing that did not survive."""
    failures: list[str] = []

    def check(label: str, fn: Callable[[], bool]) -> None:
        try:
            ok = fn()
        except Exception as exc:
            failures.append(f"{label}: {exc}")
            return
        if not ok:
            failures.append(f"{label}: wrong value")

    epic = state["epic"]
    check("epic", lambda: call("GET", f"/board/epics/{epic['id']}")["title"] == epic["title"])
    for task in state["tasks"]:
        check(
            f"task {task['id']}",
            lambda t=task: call("GET", f"/board/tasks/{t['id']}")["title"] == t["title"],
        )
    for task_id, status in state["task_status"].items():
        check(
            f"task status {task_id}",
            lambda i=task_id, s=status: call("GET", f"/board/tasks/{i}")["status"] == s,
        )
    for approval_id, status in state["approvals"].items():
        check(
            f"approval {approval_id}",
            lambda i=approval_id, s=status: call("GET", f"/approvals/{i}")["status"] == s,
        )
    key = state["api_key"]
    check(
        "old api key authenticates",
        lambda: call("GET", "/auth/me", token_=key["token"])["credential_id"] == key["id"],
    )
    check(
        "vault secret decrypts",
        lambda: call("POST", f"/auth/secrets/{state['secret_id']}/check") == {"ok": True},
    )
    spec = state["spec"]
    check("spec", lambda: call("GET", f"/spec/specs/{spec['id']}")["name"] == spec["name"])
    for fact in state.get("facts", []):  # only when seed_fact.py ran too
        check(f"fact {fact['id']}", lambda f=fact: _fact_as_seeded(call, f))
    return failures


def _fact_as_seeded(call: Call, fact: dict[str, Any]) -> bool:
    changes = call("GET", f"/world/entities/{fact['entity_id']}/changes")["items"]
    found = next(change["fact"] for change in changes if change["fact_id"] == fact["id"])
    quotes = [evidence["quote"] for evidence in found["evidence"]]
    reason = "retracted" if fact["withdrawn"] else None
    return quotes == [fact["quote"]] and found["invalidated_reason"] == reason


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["seed", "verify"])
    parser.add_argument("--base-url", required=True, help="API root, e.g. https://localhost/api")
    parser.add_argument("--token", required=True, help="an admin API key")
    parser.add_argument("--state", required=True, type=Path)
    parser.add_argument("--cacert", help="CA bundle for the edge (Caddy's local root)")
    args = parser.parse_args(argv)
    call = make_call(args.base_url, args.token, cafile=args.cacert)

    if args.command == "seed":
        args.state.write_text(json.dumps(seed(call), indent=2))
        print(f"SEED OK: wrote {args.state}")
        return 0
    failures = verify(call, json.loads(args.state.read_text()))
    for line in failures:
        print(f"VERIFY FAIL {line}", file=sys.stderr)
    print("VERIFY OK" if not failures else f"VERIFY FAILED ({len(failures)})")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
