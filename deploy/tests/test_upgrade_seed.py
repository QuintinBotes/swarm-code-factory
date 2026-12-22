"""#407 — the upgrade seed helper reports every seeded item that did not survive.

Hermetic: a dict stands in for the API, so the check runs without Docker. The
compose and kind upgrade tests run the same helper against real stacks.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from typing import Any

SPEC = importlib.util.spec_from_file_location(
    "upgrade_seed", Path(__file__).resolve().parents[1] / "e2e" / "seed.py"
)
assert SPEC and SPEC.loader
seed_mod = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(seed_mod)


class FakeApi:
    """Stores what is POSTed and serves it back on GET, like the real routes."""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, Any]] = {}
        self.keys: dict[str, str] = {}  # token -> key id

    def __call__(self, method: str, path: str, body: Any = None, token_: str | None = None) -> Any:
        if token_ is not None:  # /auth/me with the seeded key
            if token_ not in self.keys:
                raise RuntimeError("GET /auth/me -> 401")
            return {"credential_id": self.keys[token_]}
        if method == "GET":
            if path not in self.objects:
                raise RuntimeError(f"GET {path} -> 404")
            return self.objects[path]
        if path.endswith("/check"):
            return {"ok": path.removesuffix("/check") in self.objects}
        if path.endswith("/status"):
            self.objects[path.removesuffix("/status")]["status"] = body["status"]
            return None
        if path.endswith("/decision"):
            self.objects[path.removesuffix("/decision")]["status"] = "approved"
            return None
        item = {**body, "id": str(uuid.uuid4()), "key": "K-1", "status": "pending"}
        if path == "/auth/api-keys":
            item["token"] = uuid.uuid4().hex
            self.keys[item["token"]] = item["id"]
        self.objects[f"{path}/{item['id']}"] = item
        return item


def test_verify_passes_when_everything_survived() -> None:
    api = FakeApi()
    assert seed_mod.verify(api, seed_mod.seed(api)) == []


def test_verify_checks_a_fact_its_quote_and_that_it_is_withdrawn() -> None:
    api = FakeApi()
    state = seed_mod.seed(api)
    state["facts"] = [
        {"id": "kept", "entity_id": "e", "quote": "It is so.", "withdrawn": False},
        {"id": "gone", "entity_id": "e", "quote": "It was so.", "withdrawn": True},
    ]

    def stored(fact_id: str, quote: str, reason: str | None) -> dict[str, Any]:
        fact = {"evidence": [{"quote": quote}], "invalidated_reason": reason}
        return {"fact_id": fact_id, "fact": fact}

    changes = {
        "items": [stored("kept", "It is so.", None), stored("gone", "It was so.", "retracted")]
    }
    api.objects["/world/entities/e/changes"] = changes
    assert seed_mod.verify(api, state) == []

    changes["items"] = [stored("kept", "", None), stored("gone", "It was so.", None)]
    assert seed_mod.verify(api, state) == ["fact kept: wrong value", "fact gone: wrong value"]


def test_verify_names_each_lost_item() -> None:
    api = FakeApi()
    state = seed_mod.seed(api)
    del api.objects[f"/board/tasks/{state['tasks'][0]['id']}"]
    pending = next(i for i, s in state["approvals"].items() if s == "pending")
    api.objects[f"/approvals/{pending}"]["status"] = "approved"
    api.keys.clear()
    del api.objects[f"/auth/secrets/{state['secret_id']}"]

    failures = seed_mod.verify(api, state)

    assert [f.split(":")[0] for f in failures] == [
        f"task {state['tasks'][0]['id']}",
        f"approval {pending}",
        "old api key authenticates",
        "vault secret decrypts",
    ]
