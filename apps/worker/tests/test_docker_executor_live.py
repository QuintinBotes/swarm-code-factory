"""A run launched in its own container on a real daemon (#240, criterion 7).

Opt in with ``FORGE_SANDBOX_DOCKER_TESTS=1``, a worker image with the one-run entry
point in ``FORGE_RUN_IMAGE`` (``deploy/docker/worker.Dockerfile``) and a sandbox
image in ``FORGE_SANDBOX_IMAGE_PYTHON`` (``deploy/sandbox/base.Dockerfile``).

The test plays the worker: SQLite holds the run and SCF's API serves the run-record
routes from this process. The unit reaches the API at ``FORGE_RUN_TEST_HOST``
(default ``host.docker.internal``; on Linux use the test network's gateway address).
The run units' daemon proxy runs from ``FORGE_RUN_IMAGE`` on the units' network, as
in Compose, since it tells its callers apart by their address there; it reaches the
daemon through the socket at ``/var/run/docker.sock`` on the daemon's host. The
model is the offline scripted client.
"""

from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from docker.errors import ContainerError
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

import scf_worker.agent_runner as agent_runner_module
import scf_worker.launched_runs as launched_runs
from scf_agent.sandbox.container import SANDBOX_LABEL
from scf_contracts import AgentObjective
from scf_db.base import Base
from scf_db.models import AgentRun, AgentRunEvent, Workspace
from scf_db.models.enums import RunStatus as DbRunStatus
from scf_worker.agent_runner import run_agent_task
from scf_worker.run_executor import build_executor

pytestmark = pytest.mark.docker

WS = uuid.UUID("00000000-0000-0000-0000-0000000002a1")
RUN_IMAGE = os.environ.get("FORGE_RUN_IMAGE", "")
SANDBOX_IMAGE = os.environ.get("FORGE_SANDBOX_IMAGE_PYTHON", "")
HOST = os.environ.get("FORGE_RUN_TEST_HOST", "host.docker.internal")
POLICY = """\
repo_id: app
languages: [python]
commands:
  lint: sh -c true
"""


@pytest.fixture
def daemon() -> Any:
    if not (os.environ.get("FORGE_SANDBOX_DOCKER_TESTS") == "1" and RUN_IMAGE and SANDBOX_IMAGE):
        pytest.skip(
            "needs FORGE_SANDBOX_DOCKER_TESTS=1, FORGE_RUN_IMAGE and FORGE_SANDBOX_IMAGE_PYTHON"
        )
    docker = pytest.importorskip("docker")
    try:
        client = docker.from_env()
        client.ping()
    except Exception as exc:
        pytest.skip(f"docker daemon unreachable: {exc}")
    return client


def _port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _git(cwd: Path, *args: str) -> None:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    subprocess.run([*git, *args], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def worktrees(tmp_path: Path, daemon: Any) -> Iterator[tuple[str, Path]]:
    """The worktree volume, bound to a directory here, with the workspace's mirror on it."""
    root = tmp_path / "worktrees"
    work = tmp_path / "work"
    (work / ".forge").mkdir(parents=True)
    (work / ".forge" / "policy.yaml").write_text(POLICY)
    (work / "README.md").write_text("app\n")
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        _git(work, *args)
    mirror = root / "mirrors" / str(WS) / "acme" / "app"
    mirror.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(mirror))
    root.chmod(0o777)  # the unit (uid 1000) and the sandbox (uid 10001) write here
    for path in root.rglob("*"):
        path.chmod(0o777)
    volume = daemon.volumes.create(
        name=f"scf-test-run-{uuid.uuid4().hex[:8]}",
        driver="local",
        driver_opts={"type": "none", "o": "bind", "device": str(root)},
    )
    umask = os.umask(0)  # the run's area is made here, not by the unit's own user
    yield volume.name, root
    os.umask(umask)
    volume.remove(force=True)


@pytest.fixture
def database(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> sessionmaker[Session]:
    engine = create_engine(
        f"sqlite:///{tmp_path / 'scf.db'}", connect_args={"check_same_thread": False}
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, class_=Session)
    for module in (agent_runner_module, launched_runs):
        monkeypatch.setattr(module, "create_session_factory", lambda: factory)
    with factory() as s:
        s.add(Workspace(id=WS, name="Acme", slug="acme"))
        s.commit()
    return factory


@pytest.fixture
def api(database: sessionmaker[Session]) -> Iterator[str]:
    """SCF's API on this host, for the unit's run record."""
    uvicorn = pytest.importorskip("uvicorn")
    from scf_api.deps import get_db
    from scf_api.main import create_app
    from scf_api.settings import Settings

    app = create_app(Settings(ratelimit_enabled=False, idempotency_enabled=False))

    def session() -> Iterator[Session]:
        with database() as s:
            yield s

    app.dependency_overrides[get_db] = session
    port = _port()
    server = uvicorn.Server(uvicorn.Config(app, host="0.0.0.0", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    yield f"http://{HOST}:{port}"
    server.should_exit = True
    thread.join(10)


def _daemon_url() -> str:
    """The daemon the docker SDK's ``from_env`` reaches."""
    return os.environ.get("DOCKER_HOST", "unix:///var/run/docker.sock")


@pytest.fixture
def network(daemon: Any) -> Iterator[Any]:
    """The run units' network."""
    created = daemon.networks.create(f"scf-test-run-{uuid.uuid4().hex[:8]}", driver="bridge")
    yield created
    created.remove()


@pytest.fixture
def unit_proxy(daemon: Any, worktrees: tuple[str, Path], network: Any) -> Iterator[str]:
    """The run units' daemon endpoint, on their network as in Compose."""
    name = f"scf-test-run-proxy-{uuid.uuid4().hex[:8]}"
    proxy = daemon.containers.run(
        RUN_IMAGE,
        ["python", "-m", "scf_worker.run_unit_proxy"],
        name=name,
        user="0",  # to open the daemon's socket, which Compose reaches through docker-proxy
        environment={
            "FORGE_SANDBOX_DOCKER_HOST": "unix:///var/run/docker.sock",
            "FORGE_SANDBOX_WORKTREE_VOLUME": worktrees[0],
            "FORGE_SANDBOX_IMAGE_PYTHON": SANDBOX_IMAGE,
            "FORGE_RUN_NETWORK": network.name,
        },
        volumes={"/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "rw"}},
        network=network.name,
        detach=True,
    )
    try:
        probe = ["python", "-c", "import socket; socket.create_connection(('localhost', 2375), 1)"]
        deadline = time.monotonic() + 30
        while proxy.exec_run(probe).exit_code != 0:
            assert time.monotonic() < deadline, proxy.logs().decode(errors="replace")
            time.sleep(0.2)
        yield f"tcp://{name}:2375"
    finally:
        proxy.remove(force=True)


def test_a_run_in_its_own_container_is_recorded_closed_out_and_leaves_nothing_behind(
    daemon: Any,
    worktrees: tuple[str, Path],
    database: sessionmaker[Session],
    api: str,
    network: Any,
    unit_proxy: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    volume, root = worktrees
    for name in ("FORGE_MODEL_PROVIDER", "FORGE_RECORD_RUNS", "FORGE_DATABASE_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in {
        "FORGE_RUN_EXECUTOR": "docker",
        "FORGE_RUN_IMAGE": RUN_IMAGE,
        "FORGE_RUN_NETWORK": network.name,
        "FORGE_RUN_UNIT_DOCKER_HOST": unit_proxy,
        "FORGE_RUN_API_URL": api,
        "FORGE_RUN_TIME_LIMIT": "600",
        "FORGE_SANDBOX_KIND": "container",
        "FORGE_SANDBOX_DOCKER_HOST": _daemon_url(),
        "FORGE_SANDBOX_WORKTREE_VOLUME": volume,
        "FORGE_SANDBOX_WORKTREE_ROOT": str(root),
        "FORGE_REPO_MIRRORS_DIR": str(root / "mirrors"),
        "FORGE_SANDBOX_IMAGE_PYTHON": SANDBOX_IMAGE,
    }.items():
        monkeypatch.setenv(name, value)
    run_id = uuid.uuid4()
    context = {"agent_run_id": str(run_id), "workspace_id": str(WS), "repo_full_name": "acme/app"}
    targets = [{"repo": "acme/app", "base_branch": "main", "branch_prefix": "scf"}]
    inputs = AgentObjective(
        objective="Acknowledge the objective", repo_targets=targets, context=context
    ).model_dump(mode="json")
    with database() as s:
        s.add(AgentRun(id=run_id, workspace_id=WS, status=DbRunStatus.PENDING, inputs=inputs))
        s.commit()
    executor = build_executor("docker")
    started = int(time.time()) - 1
    try:
        launched = run_agent_task(inputs)
        assert launched.get("launched") is True, launched
        unit = launched["unit"]
        deadline = time.monotonic() + 600
        while (state := executor.state(unit)).phase == "running":
            assert time.monotonic() < deadline, "the unit did not finish"
            time.sleep(0.5)
        # From the daemon's event log: a sandbox may come and go between two polls.
        created = daemon.events(
            since=started,
            until=int(time.time()) + 1,
            filters={"type": "container", "event": "create", "label": SANDBOX_LABEL + "=true"},
            decode=True,
        )
        attributes = [event["Actor"]["Attributes"] for event in created]
        sandboxes = [a for a in attributes if a.get("forge.agent_run_id") == str(run_id)]
        logs = daemon.containers.get(unit).logs().decode(errors="replace")
        assert state.exit_code == 0, logs
        # The unit saw its run's area and its repository's mirror, no other.
        mounted = {m["Destination"] for m in daemon.containers.get(unit).attrs["Mounts"]}
        mirror = root / "mirrors" / str(WS) / "acme" / "app"
        assert mounted == {str(root / "runs" / str(run_id)), str(mirror)}
        # A container on the units' network that is no run unit is refused everything.
        ping = f"import urllib.request as u; u.urlopen('http://{unit_proxy[6:]}/_ping')"
        with pytest.raises(ContainerError, match="403"):
            daemon.containers.run(
                RUN_IMAGE, ["python", "-c", ping], network=network.name, remove=True
            )

        assert launched_runs.reconcile_launched_runs() == {"handoff": 1}

        with database() as s:
            row = s.get(AgentRun, run_id)
            assert row is not None and row.status is DbRunStatus.SUCCEEDED, row.output
            types = [e.type for e in s.query(AgentRunEvent).filter_by(run_id=run_id)]
        assert "thread.completed" in types and len(types) > 1
        # The declared command's toolchain was probed in a sandbox of the run's own.
        assert sandboxes, "no sandbox container ran for the run"
        left = daemon.containers.list(all=True, filters={"label": f"forge.agent_run_id={run_id}"})
        assert left == [], [c.labels for c in left]
        # The unit worked on its own clone: its branch came back, its area is gone.
        branches = subprocess.run(
            ["git", "-C", str(mirror), "branch", "--list", f"scf/run-{run_id.hex[:12]}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        assert branches.strip(), "the run's branch was not fetched into the mirror"
        assert not (root / "runs" / str(run_id)).exists()
    finally:
        for container in daemon.containers.list(
            all=True, filters={"label": f"forge.agent_run_id={run_id}"}
        ):
            container.remove(force=True)
