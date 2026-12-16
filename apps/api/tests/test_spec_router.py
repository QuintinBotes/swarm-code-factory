"""Integration tests for the spec router (Phase 2 Task 2.1 wires ``/spec/*``).

Exercises the real handlers wired to a tmp-rooted :class:`~scf_spec.FileSpecEngine`:
the SDD lifecycle (constitution -> create -> clarify -> plan -> approve -> tasks),
manifest read, and gate enforcement (tasks before approval -> 409).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import StaticPool, create_engine
from sqlalchemy.orm import Session, sessionmaker

from scf_api.db import get_db
from scf_api.deps import Principal, get_current_principal
from scf_api.main import create_app
from scf_api.routers.spec import SpecEngineRegistry, get_spec_engine, get_spec_registry
from scf_contracts import Requirement
from scf_contracts.enums import UserRole
from scf_db.base import Base
from scf_db.models import Project, RepositoryConnection, Workspace
from scf_spec import FileSpecEngine, spec_id_for_key

#: Mirrors ``conftest.py``'s deterministic test workspace (tests mirror rather
#: than cross-import conftest constants, per repo convention).
_TEST_WORKSPACE_ID = uuid.UUID("00000000-0000-0000-0000-0000000000a1")
#: A project of the test workspace: a constitution must name one of its own (#337).
_PROJECT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000c3")


@pytest.fixture
def client(tmp_path: Path, authenticate_app: Callable[..., FastAPI]) -> Iterator[TestClient]:
    app = create_app()
    authenticate_app(app)
    engine = FileSpecEngine(root=tmp_path / "specs")

    # ss-versioning: every save also records a ``spec_version`` row, so the
    # write endpoints now need a DB session (SQLite in-memory here, mirroring
    # ``test_project_spec_overview.py``'s hermetic fixture).
    db_engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(db_engine)
    db_factory = sessionmaker(bind=db_engine, expire_on_commit=False, class_=Session)
    with db_factory() as session:
        session.add(Workspace(id=_TEST_WORKSPACE_ID, name="Acme", slug="acme"))
        session.flush()
        session.add(Project(id=_PROJECT_ID, workspace_id=_TEST_WORKSPACE_ID, name="P", key="P"))
        session.add(
            RepositoryConnection(
                workspace_id=_TEST_WORKSPACE_ID, repo_id="acme/api", name="acme/api"
            )
        )  # the spec's repository (#682)
        session.add(
            RepositoryConnection(
                workspace_id=_TEST_WORKSPACE_ID,
                repo_id="acme/old",
                name="acme/old",
                is_active=False,
            )
        )  # disconnected: it does not count
        session.commit()

    def _override_db() -> Iterator[Session]:
        session = db_factory()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_spec_engine] = lambda: engine
    app.dependency_overrides[get_db] = _override_db
    with TestClient(app) as c:
        yield c


def _act_as(client: TestClient, role: UserRole, *, api_key: bool = False, decides: bool = False):
    """Make every later request resolve as this principal of the test workspace."""
    principal = Principal(
        user_id=uuid.uuid4(),
        workspace_id=_TEST_WORKSPACE_ID,
        role=role,
        auth_method="api_key" if api_key else "test",
        decides=decides,
    )
    client.app.dependency_overrides[get_current_principal] = lambda: principal  # type: ignore[attr-defined]


def _epic(client: TestClient) -> str:
    """An epic on the caller's board: a spec must name one of its own (PT-13, #337)."""
    resp = client.post("/board/epics", json={"title": "Search"})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


def _create_spec(client: TestClient) -> dict:
    resp = client.post(
        "/spec/specs",
        json={
            "epic_id": _epic(client),
            "name": "Customer search",
            "requirements": [{"id": "R1", "text": "Search customers by name"}],
        },
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


def _approvable_spec(client: TestClient) -> dict:
    """A spec naming the repository and acceptance criteria approval requires (#531)."""
    manifest = _create_spec(client)
    manifest["repos"] = ["acme/api"]
    manifest["acceptance_criteria"] = [{"id": "A1", "req_refs": ["R1"], "text": "Finds by name."}]
    resp = client.put(f"/spec/specs/{manifest['id']}", json=manifest)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_constitution_init(client: TestClient) -> None:
    resp = client.post("/spec/constitution", json={"project_id": str(_PROJECT_ID)})
    assert resp.status_code == 201, resp.text
    assert resp.json()["principles"]


def test_create_and_read_manifest(client: TestClient) -> None:
    manifest = _create_spec(client)
    assert manifest["status"] == "draft"
    spec_uuid = spec_id_for_key(manifest["id"])
    fetched = client.get(f"/spec/specs/{spec_uuid}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "Customer search"


def test_list_specs_pages_the_workspace_specs(client: TestClient) -> None:
    """GET /spec/specs lists the caller's specs, a page at a time (#532)."""
    assert client.get("/spec/specs").json() == []
    keys = [_create_spec(client)["id"] for _ in range(3)]

    everything = client.get("/spec/specs")
    assert everything.status_code == 200, everything.text
    assert sorted(m["id"] for m in everything.json()) == sorted(keys)
    first = client.get("/spec/specs", params={"limit": 2}).json()
    rest = client.get("/spec/specs", params={"limit": 2, "offset": 2}).json()
    assert len(first) == 2
    assert [m["id"] for m in first + rest] == [m["id"] for m in everything.json()]
    assert client.get("/spec/specs", params={"limit": 0}).status_code == 422


def test_a_malformed_spec_is_named_and_leaves_the_others_readable(
    client: TestClient, tmp_path: Path
) -> None:
    """#829."""
    bad, good = (_create_spec(client)["id"] for _ in range(2))
    [manifest] = (tmp_path / "specs").rglob(f"{bad}-*/manifest.yaml")
    manifest.write_text("{", encoding="utf-8")

    assert [m["id"] for m in client.get("/spec/specs").json()] == [good]
    assert client.get(f"/spec/specs/{good}").status_code == 200
    refused = client.get(f"/spec/specs/{bad}")
    assert refused.status_code == 422
    assert manifest.parent.name in refused.json()["detail"]


def test_list_specs_never_shows_another_workspaces_specs(
    tmp_path: Path, authenticate_app: Callable[..., FastAPI]
) -> None:
    registry = SpecEngineRegistry(tmp_path / "specs")
    registry.for_workspace(uuid.uuid4()).spec_create(
        uuid.uuid4(), "Theirs", [Requirement(id="R1", text="x")]
    )
    app = authenticate_app(create_app())
    app.dependency_overrides[get_spec_registry] = lambda: registry
    with TestClient(app) as mine:
        resp = mine.get("/spec/specs")
    assert resp.status_code == 200, resp.text
    assert resp.json() == []


def test_read_missing_manifest_is_404(client: TestClient) -> None:
    resp = client.get(f"/spec/specs/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_tasks_before_approval_is_gated_409(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])
    resp = client.post(f"/spec/specs/{spec_uuid}/tasks")
    assert resp.status_code == 409


def test_read_missing_constitution_is_404(client: TestClient) -> None:
    resp = client.get(f"/spec/constitution/{uuid.uuid4()}")
    assert resp.status_code == 404


def test_read_constitution_after_init(client: TestClient) -> None:
    project_id = _PROJECT_ID
    init = client.post("/spec/constitution", json={"project_id": str(project_id)})
    assert init.status_code == 201, init.text

    resp = client.get(f"/spec/constitution/{project_id}")

    assert resp.status_code == 200, resp.text
    assert resp.json()["project_id"] == str(project_id)
    assert resp.json()["principles"] == init.json()["principles"]


def test_read_spec_markdown_round_trips_the_manifest(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])

    resp = client.get(f"/spec/specs/{spec_uuid}/markdown")

    assert resp.status_code == 200, resp.text
    assert "text/plain" in resp.headers["content-type"]
    text = resp.text
    assert manifest["id"] in text
    assert "Customer search" in text
    assert "R1" in text


def test_edit_spec_via_markdown_updates_the_manifest(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])
    text = client.get(f"/spec/specs/{spec_uuid}/markdown").text

    edited = text.replace(
        "- **R1**: Search customers by name",
        "- **R1**: Search customers by name or email",
    )
    resp = client.put(f"/spec/specs/{spec_uuid}/markdown", json={"content": edited})

    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["requirements"][0]["text"] == "Search customers by name or email"

    # manifest.yaml was re-rendered to match.
    yaml_text = client.get(f"/spec/specs/{spec_uuid}/manifest").text
    assert "Search customers by name or email" in yaml_text


def test_read_missing_spec_markdown_is_404(client: TestClient) -> None:
    resp = client.get(f"/spec/specs/{uuid.uuid4()}/markdown")
    assert resp.status_code == 404


def test_read_spec_manifest_yaml_round_trips_the_manifest(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])

    resp = client.get(f"/spec/specs/{spec_uuid}/manifest")

    assert resp.status_code == 200, resp.text
    assert "text/plain" in resp.headers["content-type"]
    assert f"id: {manifest['id']}" in resp.text
    assert "Search customers by name" in resp.text


def test_create_spec_via_manifest_yaml(client: TestClient) -> None:
    """Creating a spec straight from ``manifest.yaml`` (both formats writable)."""
    yaml_body = (
        "id: SPEC-99\n"
        "name: Billing v2\n"
        "status: draft\n"
        "requirements:\n"
        "  - id: R1\n"
        "    text: Charge a card\n"
    )
    spec_uuid = spec_id_for_key("SPEC-99")

    resp = client.put(f"/spec/specs/{spec_uuid}/manifest", json={"content": yaml_body})

    assert resp.status_code == 200, resp.text
    created = resp.json()
    assert created["id"] == "SPEC-99"
    assert created["name"] == "Billing v2"

    fetched = client.get(f"/spec/specs/{spec_uuid}")
    assert fetched.status_code == 200
    assert fetched.json()["name"] == "Billing v2"

    # spec.md was rendered to match the YAML-authored manifest.
    md_text = client.get(f"/spec/specs/{spec_uuid}/markdown").text
    assert "Billing v2" in md_text
    assert "Charge a card" in md_text


def test_edit_spec_via_manifest_yaml_updates_the_manifest(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])
    yaml_text = client.get(f"/spec/specs/{spec_uuid}/manifest").text

    edited = yaml_text.replace(
        "text: Search customers by name", "text: Search customers by name, email, or phone"
    )
    resp = client.put(f"/spec/specs/{spec_uuid}/manifest", json={"content": edited})

    assert resp.status_code == 200, resp.text
    updated = resp.json()
    assert updated["requirements"][0]["text"] == "Search customers by name, email, or phone"

    # spec.md was re-rendered to match.
    md_text = client.get(f"/spec/specs/{spec_uuid}/markdown").text
    assert "Search customers by name, email, or phone" in md_text


def test_read_missing_spec_manifest_yaml_is_404(client: TestClient) -> None:
    resp = client.get(f"/spec/specs/{uuid.uuid4()}/manifest")
    assert resp.status_code == 404


def test_reject_spec_persists_status_and_note(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])

    resp = client.post(f"/spec/specs/{spec_uuid}/reject", json={"note": "Missing offline handling"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "rejected"
    assert body["review_note"] == "Missing offline handling"

    # The decision survives a re-read (persisted, not echoed).
    fetched = client.get(f"/spec/specs/{spec_uuid}")
    assert fetched.status_code == 200
    assert fetched.json()["status"] == "rejected"
    assert fetched.json()["review_note"] == "Missing offline handling"


def test_request_changes_persists_status_and_note(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])

    resp = client.post(
        f"/spec/specs/{spec_uuid}/request-changes", json={"note": "Please add a rate limit"}
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "changes_requested"
    assert body["review_note"] == "Please add a rate limit"

    fetched = client.get(f"/spec/specs/{spec_uuid}")
    assert fetched.json()["status"] == "changes_requested"
    assert fetched.json()["review_note"] == "Please add a rate limit"


def test_latest_saver_cannot_approve_and_status_is_unchanged(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    url = f"/spec/specs/{manifest['id']}"
    _act_as(client, UserRole.MEMBER)
    saved = client.put(url, json={**manifest, "name": "Updated search"})
    assert saved.status_code == 200, saved.text

    refused = client.post(f"{url}/approve")

    assert refused.status_code == 403
    assert refused.json()["detail"] == (
        "you saved this spec's latest version, so another member must approve it "
        "(a workspace admin can let requesters decide their own requests in the approval settings)"
    )
    assert client.get(url).json()["status"] == saved.json()["status"] == "draft"


def test_another_member_with_decide_rights_can_approve(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    _act_as(client, UserRole.MEMBER, api_key=True, decides=True)

    approved = client.post(f"/spec/specs/{manifest['id']}/approve")

    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"


def test_latest_saver_can_approve_when_requesters_may_decide(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    settings = client.put("/approvals/settings", json={"requester_may_decide": True})
    assert settings.status_code == 200, settings.text

    approved = client.post(f"/spec/specs/{manifest['id']}/approve")

    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"


def test_original_author_can_approve_after_another_member_saves(
    client: TestClient, authenticate_app: Callable[..., FastAPI]
) -> None:
    manifest = _approvable_spec(client)
    url = f"/spec/specs/{manifest['id']}"
    _act_as(client, UserRole.MEMBER)
    saved = client.put(url, json={**manifest, "name": "Updated search"})
    assert saved.status_code == 200, saved.text

    authenticate_app(client.app)  # Restore the original author.
    approved = client.post(f"{url}/approve")

    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"


def test_reject_after_approval_is_409(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])
    _act_as(client, UserRole.MEMBER)
    assert client.post(f"/spec/specs/{spec_uuid}/approve").status_code == 200

    resp = client.post(f"/spec/specs/{spec_uuid}/reject", json={"note": "too late"})

    assert resp.status_code == 409
    # The illegal transition did not mutate the spec.
    assert client.get(f"/spec/specs/{spec_uuid}").json()["status"] == "approved"


def test_request_changes_after_approval_is_409(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])
    _act_as(client, UserRole.MEMBER)
    assert client.post(f"/spec/specs/{spec_uuid}/approve").status_code == 200

    resp = client.post(f"/spec/specs/{spec_uuid}/request-changes", json={"note": "too late"})

    assert resp.status_code == 409


def test_reject_missing_spec_is_404(client: TestClient) -> None:
    resp = client.post(f"/spec/specs/{uuid.uuid4()}/reject", json={"note": "no such spec"})
    assert resp.status_code == 404


def test_rejected_spec_cannot_generate_tasks(client: TestClient) -> None:
    manifest = _create_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])
    client.post(f"/spec/specs/{spec_uuid}/reject", json={"note": "nope"})

    resp = client.post(f"/spec/specs/{spec_uuid}/tasks")

    assert resp.status_code == 409


def test_lifecycle_clarify_plan_approve_tasks(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    spec_uuid = spec_id_for_key(manifest["id"])

    assert client.post(f"/spec/specs/{spec_uuid}/clarify").status_code == 200
    planned = client.post(f"/spec/specs/{spec_uuid}/plan")
    assert planned.status_code == 200

    # The templates clarify and plan wrote are not answers (#645).
    _act_as(client, UserRole.MEMBER)
    refused = client.post(f"/spec/specs/{spec_uuid}/approve")
    assert refused.status_code == 409
    assert "ADR-1" in refused.json()["detail"]
    assert "Q1" in refused.json()["detail"]
    answered = planned.json()
    answered["open_questions"][0]["resolution"] = "p95 under 200 ms"
    answered["decisions"] = [{"id": "ADR-1", "title": "Search", "decision": "Use the index."}]
    assert client.put(f"/spec/specs/{spec_uuid}", json=answered).status_code == 200

    _act_as(client, UserRole.MEMBER)
    approved = client.post(f"/spec/specs/{spec_uuid}/approve")
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    tasks = client.post(f"/spec/specs/{spec_uuid}/tasks")
    assert tasks.status_code == 200, tasks.text
    assert isinstance(tasks.json(), list)
    assert len(tasks.json()) >= 1


@pytest.mark.parametrize(
    ("field", "named"),
    [("repos", "repositories"), ("acceptance_criteria", "acceptance criteria")],
)
def test_approve_refuses_a_spec_missing_repos_or_criteria(
    client: TestClient, field: str, named: str
) -> None:
    manifest = _approvable_spec(client)
    manifest[field] = []
    assert client.put(f"/spec/specs/{manifest['id']}", json=manifest).status_code == 200

    _act_as(client, UserRole.MEMBER)
    resp = client.post(f"/spec/specs/{manifest['id']}/approve")

    assert resp.status_code == 409
    assert named in resp.json()["detail"]
    assert client.get(f"/spec/specs/{manifest['id']}").json()["status"] == "draft"
    assert client.post(f"/spec/specs/{manifest['id']}/tasks").status_code == 409


@pytest.mark.parametrize(
    ("repos", "named"),
    [
        (["acme/api", "acme/unknown"], "acme/unknown is not"),
        (["acme/old"], "acme/old is not"),
        (["acme/x", "acme/y"], "acme/x, acme/y are not"),
    ],
    ids=["unregistered", "inactive", "several"],
)
def test_approve_refuses_a_spec_naming_an_unregistered_repository(
    client: TestClient, repos: list[str], named: str
) -> None:
    """#682: a spec for a repository the workspace has not registered cannot be approved."""
    manifest = _approvable_spec(client)
    manifest["repos"] = repos
    assert client.put(f"/spec/specs/{manifest['id']}", json=manifest).status_code == 200

    _act_as(client, UserRole.MEMBER)
    resp = client.post(f"/spec/specs/{manifest['id']}/approve")

    assert resp.status_code == 409
    assert named in resp.json()["detail"]
    assert "POST /integration/repositories" in resp.json()["detail"]
    assert client.get(f"/spec/specs/{manifest['id']}").json()["status"] == "draft"


# --------------------------------------------------------------------------- #
# #680: a document edit never moves a spec past the human gate                #
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("role", [UserRole.ADMIN, UserRole.MEMBER])
def test_manifest_put_cannot_approve_a_spec(client: TestClient, role: UserRole) -> None:
    manifest = _create_spec(client)  # no repos, no acceptance criteria: the gate refuses it
    _act_as(client, role)
    url = f"/spec/specs/{manifest['id']}"
    forged = client.get(f"{url}/manifest").text.replace("status: draft", "status: approved")
    assert "status: approved" in forged

    resp = client.put(f"{url}/manifest", content=forged, headers={"Content-Type": "text/plain"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "draft"
    assert client.get(url).json()["status"] == "draft"
    assert client.post(f"{url}/tasks").status_code == 409
    # Approval still goes through its gate, which names what is missing.
    _act_as(client, UserRole.MEMBER)
    assert client.post(f"{url}/approve").status_code == 409


def test_json_put_and_markdown_put_cannot_approve_a_spec(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    url = f"/spec/specs/{manifest['id']}"

    assert client.put(url, json={**manifest, "status": "approved"}).json()["status"] == "draft"
    md = client.get(f"{url}/markdown").text.replace("status: draft", "status: validated")
    assert client.put(f"{url}/markdown", json={"content": md}).json()["status"] == "draft"
    assert client.get(url).json()["status"] == "draft"


def test_creating_a_spec_by_manifest_put_starts_it_as_draft(client: TestClient) -> None:
    body = "id: SPEC-98\nname: Forged\nstatus: approved\nrepos: []\n"

    resp = client.put("/spec/specs/SPEC-98/manifest", json={"content": body})

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "draft"


@pytest.mark.parametrize("route", ["manifest", "markdown", "json"])
def test_editing_an_approved_spec_returns_it_to_draft(client: TestClient, route: str) -> None:
    manifest = _approvable_spec(client)
    url = f"/spec/specs/{manifest['id']}"
    _act_as(client, UserRole.MEMBER)
    assert client.post(f"{url}/approve").status_code == 200

    if route == "json":
        manifest["requirements"][0]["text"] = "Search customers by anything"
        resp = client.put(url, json={**manifest, "status": "approved"})
    else:
        text = client.get(f"{url}/{route}").text.replace("by name", "by anything")
        resp = client.put(f"{url}/{route}", json={"content": text})

    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "draft"
    assert client.post(f"{url}/tasks").status_code == 409
    _act_as(client, UserRole.MEMBER)
    assert client.post(f"{url}/approve").json()["status"] == "approved"


def test_saving_an_approved_spec_unchanged_keeps_it_approved(client: TestClient) -> None:
    manifest = _approvable_spec(client)
    url = f"/spec/specs/{manifest['id']}"
    _act_as(client, UserRole.MEMBER)
    assert client.post(f"{url}/approve").status_code == 200

    resp = client.put(f"{url}/manifest", json={"content": client.get(f"{url}/manifest").text})

    assert resp.json()["status"] == "approved"


@pytest.mark.parametrize("route", ["manifest", "markdown", "json"])
def test_a_body_naming_another_spec_is_422(client: TestClient, route: str) -> None:
    first = _create_spec(client)
    second = _create_spec(client)
    other = f"/spec/specs/{second['id']}"

    if route == "json":
        resp = client.put(f"/spec/specs/{first['id']}", json={**second, "name": "Overwritten"})
    else:
        text = client.get(f"{other}/{route}").text.replace("Customer search", "Overwritten")
        resp = client.put(f"/spec/specs/{first['id']}/{route}", json={"content": text})

    assert resp.status_code == 422, resp.text
    assert second["id"] in resp.json()["detail"]
    assert client.get(other).json()["name"] == "Customer search"


def test_a_key_that_edits_but_does_not_decide_cannot_review_a_spec(client: TestClient) -> None:
    """An automation key with write access (unbound, so not a person) edits specs only."""
    manifest = _approvable_spec(client)
    url = f"/spec/specs/{manifest['id']}"
    _act_as(client, UserRole.MEMBER, api_key=True)

    edit = client.put(url, json={**manifest, "name": "Renamed", "status": "approved"})
    assert edit.status_code == 200, edit.text
    assert edit.json()["status"] == "draft"
    for decision in ("approve", "reject", "request-changes"):
        resp = client.post(f"{url}/{decision}", json={"note": "self-review"})
        assert resp.status_code == 403, decision
    assert client.get(url).json()["status"] == "draft"

    # A person's key decides.
    _act_as(client, UserRole.MEMBER, api_key=True, decides=True)
    assert client.post(f"{url}/approve").json()["status"] == "approved"
