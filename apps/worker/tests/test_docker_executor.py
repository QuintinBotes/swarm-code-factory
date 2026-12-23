"""The docker run executor against a fake docker client (#240, criteria 1 to 5).

No daemon: the fake records each ``containers.create`` request, so each test
asserts on exactly what the daemon would be asked for.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import Any

import pytest
from docker.errors import ImageNotFound, NotFound

import scf_worker.docker_executor as docker_executor
from scf_agent.sandbox.container import SANDBOX_LABEL
from scf_contracts import AgentObjective, AgentRunResult, RunStatus
from scf_worker import run_areas
from scf_worker.docker_executor import (
    RUN_UNIT_LABEL,
    DockerExecutorSettings,
    DockerRunExecutor,
)
from scf_worker.launched_runs import unit_environment
from scf_worker.run_areas import run_area
from scf_worker.run_executor import ExecutorUnavailable, UnitState, build_executor
from scf_worker.run_main import (
    RUN_PROCESS_ALLOWED_ENV,
    RUN_PROCESS_DENIED_ENV,
    RUN_TOKEN_ENV,
    write_branch_bundle,
)

RUN = uuid.UUID("00000000-0000-0000-0000-0000000002a0")
WS = uuid.UUID("00000000-0000-0000-0000-000000000240")
IMAGE = "registry.example/scf/worker:1.2.3"
REPO = "owner/repo"
#: Built in parts so the secret scanner does not take this fake for a real credential.
DATABASE_URL = "postgresql://scf:" + "db-password-must-not-leak" + "@db/scf"
ENV = {
    "SCF_RUN_IMAGE": IMAGE,
    "SCF_RUN_NETWORK": "scf_run_units",
    "SCF_RUN_UNIT_DOCKER_HOST": "tcp://run-docker-proxy:2375",
    "SCF_RUN_CPUS": "1.5",
    "SCF_RUN_MEMORY_MB": "1024",
    "SCF_RUN_PIDS_LIMIT": "256",
    "SCF_RUN_TMPFS_MB": "128",
    "SCF_SANDBOX_DOCKER_HOST": "tcp://docker-proxy:2375",
    "SCF_SANDBOX_WORKTREE_VOLUME": "scf_repos",
    "SCF_SANDBOX_WORKTREE_ROOT": "/srv/scf/worktrees",
    "SCF_REPO_MIRRORS_DIR": "/srv/scf/worktrees/mirrors",
}


@pytest.fixture(autouse=True)
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The worktree root, with the worker's mirrors under it as Compose sets them."""
    monkeypatch.setitem(ENV, "SCF_SANDBOX_WORKTREE_ROOT", str(tmp_path))
    monkeypatch.setitem(ENV, "SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    return tmp_path


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _mirror(root: Path) -> Path:
    """A bare mirror of ``owner/repo`` in the workspace's mirrors, one commit on main."""
    source = root / "source"
    source.mkdir()
    _git(source, "init", "-q", "-b", "main")
    (source / "a.txt").write_text("a\n")
    _git(source, "add", "a.txt")
    _git(source, "commit", "-qm", "init")
    mirror = root / "mirrors" / str(WS) / "owner" / "repo"
    _git(root, "clone", "-q", "--bare", str(source), str(mirror))
    return mirror


def _work_on_clone(root: Path) -> Path:
    """A checkout of the run's clone in its area, as the unit's loop makes one."""
    clone = root / "runs" / str(RUN) / "mirrors" / str(WS) / "owner" / "repo"
    work = root / "work"
    _git(root, "clone", "-q", str(clone), str(work))
    return work


class FakeContainer:
    def __init__(self, client: FakeClient, labels: dict[str, str], status: str = "created") -> None:
        self.client = client
        self.id = uuid.uuid4().hex * 2
        self.attrs: dict[str, Any] = {
            "Config": {"Labels": labels},
            "State": {"Status": status, "ExitCode": 0},
        }

    def start(self) -> None:
        if self.client.refuse_start:
            raise RuntimeError("the network does not exist")
        self.attrs["State"]["Status"] = "running"

    def remove(self, force: bool = False) -> None:
        assert force
        self.client.store.pop(self.id)
        self.client.removed.append(self.id)


class FakeContainers:
    def __init__(self, client: FakeClient) -> None:
        self.client = client

    def create(self, **kwargs: Any) -> FakeContainer:
        self.client.created.append(kwargs)
        container = FakeContainer(self.client, dict(kwargs["labels"]))
        container.attrs["HostConfig"] = {"NetworkMode": kwargs["network_mode"]}
        self.client.store[container.id] = container
        return container

    def get(self, ref: str) -> FakeContainer:
        if ref not in self.client.store:
            raise NotFound(f"no such container: {ref}")
        return self.client.store[ref]

    def list(self, all: bool = False, filters: dict[str, str] | None = None) -> list[FakeContainer]:
        assert all and filters in (
            {"label": f"{RUN_UNIT_LABEL}=true"},
            {"label": f"scf.agent_run_id={RUN}"},
        )
        return list(self.client.store.values())  # unfiltered: the executor checks labels itself


class FakeImages:
    def __init__(self, present: set[str]) -> None:
        self.present = present

    def get(self, name: str) -> object:
        if name not in self.present:
            raise ImageNotFound(f"No such image: {name}")
        return object()


class FakeClient:
    def __init__(self, *, reachable: bool = True, images: set[str] | None = None) -> None:
        self.reachable = reachable
        self.refuse_start = False
        self.store: dict[str, FakeContainer] = {}
        self.created: list[dict[str, Any]] = []
        self.removed: list[str] = []
        self.containers = FakeContainers(self)
        self.images = FakeImages({IMAGE} if images is None else images)

    def ping(self) -> bool:
        if not self.reachable:
            raise ConnectionError("connection refused")
        return True

    def sandbox(self, run_id: uuid.UUID = RUN, subpath: str = "scf-wt-1/tree") -> FakeContainer:
        """A sandbox container over ``subpath``: by default one the worker runs checks in."""
        labels = {SANDBOX_LABEL: "true", "scf.agent_run_id": str(run_id)}
        container = FakeContainer(self, labels, status="running")
        container.attrs["HostConfig"] = {"Mounts": [{"VolumeOptions": {"Subpath": subpath}}]}
        self.store[container.id] = container
        return container


def _executor(client: FakeClient, env: dict[str, str] | None = None) -> DockerRunExecutor:
    return DockerRunExecutor(DockerExecutorSettings.from_env(env or ENV), client=client)


def _unit_env(**extra: str) -> dict[str, str]:
    """What the worker hands a unit: its allow-listed environment and its run token."""
    return unit_environment("run-token", {**ENV, "SCF_MODEL_API_KEY": "sk-model", **extra})


# --------------------------------------------------------------------------- #
# Criterion 1: one hardened container per run                                 #
# --------------------------------------------------------------------------- #


def test_launch_creates_one_hardened_container_running_the_run_entry_point() -> None:
    client = FakeClient()

    unit = _executor(client).launch(RUN, WS, env=_unit_env())

    [request] = client.created
    assert request["image"] == IMAGE
    assert request["command"] == ["python", "-m", "scf_worker.run_main", str(RUN), str(WS)]
    assert str(RUN) in request["name"]
    assert request["labels"] == {
        RUN_UNIT_LABEL: "true",
        "scf.agent_run_id": str(RUN),
        "scf.workspace_id": str(WS),
    }
    assert request["user"] == "1000:1000"
    assert request["read_only"] is True and "/tmp" in request["tmpfs"]
    assert request["cap_drop"] == ["ALL"]
    assert request["security_opt"] == ["no-new-privileges:true"]
    assert request["mem_limit"] == "1024m"
    assert request["nano_cpus"] == 1_500_000_000
    assert request["pids_limit"] == 256
    assert request["tmpfs"]["/tmp"] == "size=128m"
    assert "privileged" not in request and "cap_add" not in request
    assert client.store[unit].attrs["State"]["Status"] == "running"


def test_a_unit_that_does_not_start_is_removed_and_the_launch_fails() -> None:
    client = FakeClient()
    client.refuse_start = True

    with pytest.raises(RuntimeError, match="network"):
        _executor(client).launch(RUN, WS, env=_unit_env())

    assert client.store == {} and len(client.removed) == 1
    assert not run_area(ENV["SCF_SANDBOX_WORKTREE_ROOT"], RUN).exists()


@pytest.mark.parametrize("name", ["SCF_RUN_CPUS", "SCF_RUN_MEMORY_MB", "SCF_RUN_PIDS_LIMIT"])
@pytest.mark.parametrize("value", ["lots", "0", "-1", "inf"])
def test_an_unusable_limit_is_refused_naming_it(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=name):
        DockerExecutorSettings.from_env({**ENV, name: value})


def test_the_docker_setting_selects_this_executor(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)

    assert isinstance(build_executor("docker"), DockerRunExecutor)


# --------------------------------------------------------------------------- #
# Criterion 2: only allow-listed names, never the database credential         #
# --------------------------------------------------------------------------- #


def test_the_unit_environment_holds_allowed_names_only_and_no_database_credential() -> None:
    client = FakeClient()
    # Set in the worker's own environment: the unit must still not get them.
    env = _unit_env(
        SCF_DATABASE_URL=DATABASE_URL,
        SCF_REDIS_URL="redis://:pw@redis/0",
        PATH="/opt/host/bin",
        HOME="/srv/operator",
    )

    _executor(client).launch(RUN, WS, env=env)

    environment = client.created[0]["environment"]
    assert set(environment) <= RUN_PROCESS_ALLOWED_ENV
    assert "SCF_DATABASE_URL" not in environment
    assert DATABASE_URL not in str(client.created[0])
    assert environment[RUN_TOKEN_ENV] == "run-token"
    assert environment["SCF_MODEL_API_KEY"] == "sk-model"
    # The image sets these for its own user and interpreter; the worker's would break them.
    assert not {"PATH", "HOME"} & set(environment)


@pytest.mark.parametrize("name", sorted(RUN_PROCESS_DENIED_ENV | {"SCF_REDIS_URL"}))
def test_a_create_request_carrying_a_name_off_the_allow_list_is_never_sent(name: str) -> None:
    client = FakeClient()

    with pytest.raises(ValueError, match=name) as refused:
        _executor(client).launch(RUN, WS, env={**_unit_env(), name: "secret-value"})

    assert client.created == []
    assert "secret-value" not in str(refused.value)  # names only


def test_the_unit_never_gets_the_workers_daemon_endpoint() -> None:
    """The worker's proxy allows exec into the worker; a unit gets its own filter or none."""
    client = FakeClient()
    _executor(client).launch(RUN, WS, env=_unit_env())
    assert client.created[0]["environment"]["SCF_SANDBOX_DOCKER_HOST"] == (
        "tcp://run-docker-proxy:2375"
    )

    without = {k: v for k, v in ENV.items() if k != "SCF_RUN_UNIT_DOCKER_HOST"}
    _executor(client, without).launch(uuid.uuid4(), WS, env=_unit_env())
    assert "SCF_SANDBOX_DOCKER_HOST" not in client.created[1]["environment"]


# --------------------------------------------------------------------------- #
# Criterion 3: the worktree volume and one network, nothing else              #
# --------------------------------------------------------------------------- #


def test_the_unit_mounts_its_runs_area_and_only_its_repositorys_mirror_read_only(
    root: Path,
) -> None:
    mirror = _mirror(root)
    other = mirror.parent / "other"  # another repository of the same workspace
    _git(root, "clone", "-q", "--bare", str(mirror), str(other))
    client = FakeClient()

    _executor(client).launch(RUN, WS, env=_unit_env(), repository=REPO)

    request = client.created[0]
    area, mirrors = request["mounts"]
    assert {m["Type"] for m in (area, mirrors)} == {"volume"}
    assert {m["Source"] for m in (area, mirrors)} == {"scf_repos"}
    # At the worker's paths, so the clones' links to the mirrors' objects resolve.
    assert area["Target"] == str(root / "runs" / str(RUN)) and not area["ReadOnly"]
    assert area["VolumeOptions"] == {"Subpath": f"runs/{RUN}"}
    assert mirrors["Target"] == str(mirror) and mirrors["ReadOnly"]
    assert mirrors["VolumeOptions"] == {"Subpath": f"mirrors/{WS}/owner/repo"}
    # Only the run's repository is cloned into its area, sharing the mirror's objects.
    clones = root / "runs" / str(RUN) / "mirrors" / str(WS)
    assert sorted(p.relative_to(clones).as_posix() for p in clones.glob("*/*")) == [REPO]
    alternates = (clones / REPO / "objects" / "info" / "alternates").read_text()
    assert alternates.strip() == str(mirror / "objects")
    environment = request["environment"]
    assert environment["SCF_SANDBOX_WORKTREE_ROOT"] == area["Target"]
    assert environment["SCF_REPO_MIRRORS_DIR"] == f"{area['Target']}/mirrors"
    assert not {"volumes", "volumes_from", "devices", "network", "networking_config"} & set(request)
    assert request["network_mode"] == "scf_run_units"


def test_a_run_without_a_repository_mounts_no_mirror(root: Path) -> None:
    _mirror(root)
    client = FakeClient()

    _executor(client).launch(RUN, WS, env=_unit_env())

    [area] = client.created[0]["mounts"]
    assert area["VolumeOptions"] == {"Subpath": f"runs/{RUN}"}
    assert list((root / "runs" / str(RUN) / "mirrors").iterdir()) == []


@pytest.mark.parametrize("repository", ["../x", "owner/../../etc", "owner", "a/b/c", "/abs"])
def test_a_repository_name_that_is_not_owner_and_name_launches_nothing(
    root: Path, repository: str
) -> None:
    client = FakeClient()

    with pytest.raises(ValueError, match="owner/name"):
        _executor(client).launch(RUN, WS, env=_unit_env(), repository=repository)

    assert client.created == [] and not (root / "runs" / str(RUN)).exists()


CLONE = ("mirrors", str(WS), "owner", "repo")


def _unit_commits(root: Path, branch: str = "scf/run-1") -> tuple[Path, str, str]:
    """What the unit does: commit on ``branch`` in its clone, then bundle the new commits.

    The clone, the base and the head, as the run's result reports them.
    """
    clone = root / "runs" / str(RUN) / Path(*CLONE)
    work = _work_on_clone(root)
    base = _git(work, "rev-parse", "HEAD")
    (work / "b.txt").write_text("b\n")
    _git(work, "add", "b.txt")
    _git(work, "commit", "-qm", "run")
    _git(work, "push", "-q", "origin", f"HEAD:refs/heads/{branch}")
    head = _git(work, "rev-parse", "HEAD")
    objective = AgentObjective(objective="x", context={"repo_path": str(clone)})
    result = AgentRunResult(
        status=RunStatus.SUCCEEDED,
        artifacts={"branch": branch, "base_commit": base, "head_commit": head},
    )
    write_branch_bundle(objective, result, str(root / "runs" / str(RUN) / "branch.bundle"))
    return clone, base, head


def test_the_unit_works_on_its_own_clone_and_the_worker_fetches_its_bundle(root: Path) -> None:
    mirror = _mirror(root)
    executor = _executor(FakeClient())
    unit = executor.launch(RUN, WS, env=_unit_env(), repository=REPO)
    _clone, _base, head = _unit_commits(root)
    assert _git(mirror, "branch", "--list", "scf/run-1") == ""

    executor.collect(RUN, str(mirror), "scf/run-1", head)

    assert _git(mirror, "rev-parse", "scf/run-1") == head
    executor.remove(unit, RUN)
    assert not (root / "runs" / str(RUN)).exists() and mirror.is_dir()


def test_the_worker_never_reads_the_areas_object_store(root: Path) -> None:
    """The unit can point its clone's objects anywhere; close-out reads only the bundle."""
    mirror = _mirror(root)
    executor = _executor(FakeClient())
    executor.launch(RUN, WS, env=_unit_env(), repository=REPO)
    clone, _base, head = _unit_commits(root)
    # Another workspace's mirror, with a commit this one must never receive.
    other = root / "other-source"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(other, "commit", "-q", "--allow-empty", "-m", "another workspace's secret")
    foreign = _git(other, "rev-parse", "HEAD")
    (clone / "objects" / "info" / "alternates").write_text(f"{other / '.git' / 'objects'}\n")
    _git(clone, "update-ref", "refs/heads/scf/run-2", foreign)
    shutil.rmtree(clone / "objects")
    (clone / "objects").symlink_to(other / ".git" / "objects")

    executor.collect(RUN, str(mirror), "scf/run-1", head)  # from the bundle alone

    assert _git(mirror, "rev-parse", "scf/run-1") == head
    (root / "runs" / str(RUN) / "branch.bundle").unlink()
    with pytest.raises(subprocess.CalledProcessError):  # no bundle: only what the mirror has
        executor.collect(RUN, str(mirror), "scf/run-2", foreign)
    assert subprocess.run(
        ["git", f"--git-dir={mirror}", "cat-file", "-e", foreign], capture_output=True
    ).returncode


@pytest.mark.parametrize("kind", ["symlink", "fifo", "too large"])
def test_a_bundle_that_is_not_a_plain_small_file_is_refused(
    root: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    mirror = _mirror(root)
    executor = _executor(FakeClient())
    executor.launch(RUN, WS, env=_unit_env(), repository=REPO)
    _clone, _base, head = _unit_commits(root)
    bundle = root / "runs" / str(RUN) / "branch.bundle"
    if kind == "symlink":
        bundle.rename(root / "elsewhere.bundle")
        bundle.symlink_to(root / "elsewhere.bundle")
    elif kind == "fifo":
        bundle.unlink()
        os.mkfifo(bundle)
    else:
        monkeypatch.setattr(run_areas, "MAX_BUNDLE_BYTES", 10)

    with pytest.raises((OSError, ValueError)):
        executor.collect(RUN, str(mirror), "scf/run-1", head)

    assert _git(mirror, "branch", "--list", "scf/run-1") == ""


def test_a_run_with_no_new_commit_gets_its_branch_at_a_commit_the_mirror_has(root: Path) -> None:
    mirror = _mirror(root)
    executor = _executor(FakeClient())
    executor.launch(RUN, WS, env=_unit_env(), repository=REPO)
    base = _git(mirror, "rev-parse", "main")

    executor.collect(RUN, str(mirror), "scf/run-1", base)
    executor.collect(RUN, str(mirror), "scf/run-1", base)  # a retried close-out

    assert _git(mirror, "rev-parse", "scf/run-1") == base
    _git(root, "--git-dir", str(mirror), "update-ref", "refs/heads/scf/run-3", base)
    other = _git(root, "--git-dir", str(mirror), "commit-tree", "-m", "x", f"{base}^{{tree}}")
    with pytest.raises(ValueError, match="not the run's head"):
        executor.collect(RUN, str(mirror), "scf/run-3", other)
    assert _git(mirror, "rev-parse", "scf/run-3") == base


@pytest.mark.parametrize("branch", ["-x", "a:b", "+main", "a..b", "x.lock", "a b", "/x", "x/"])
def test_the_worker_fetches_only_a_plain_branch_name(root: Path, branch: str) -> None:
    mirror = _mirror(root)

    with pytest.raises(ValueError, match="refusing"):
        _executor(FakeClient()).collect(RUN, str(mirror), branch)


def test_a_unit_that_added_no_commit_writes_no_bundle(root: Path) -> None:
    mirror = _mirror(root)
    base = _git(mirror, "rev-parse", "main")
    result = AgentRunResult(
        status=RunStatus.SUCCEEDED,
        artifacts={"branch": "scf/run-1", "base_commit": base, "head_commit": base},
    )
    objective = AgentObjective(objective="x", context={"repo_path": str(mirror)})

    write_branch_bundle(objective, result, str(root / "branch.bundle"))

    assert not (root / "branch.bundle").exists()


def test_the_worker_never_forces_a_branch_the_mirror_has(root: Path) -> None:
    mirror = _mirror(root)
    executor = _executor(FakeClient())
    executor.launch(RUN, WS, env=_unit_env(), repository=REPO)
    before = _git(mirror, "rev-parse", "main")
    _clone, _base, head = _unit_commits(root, branch="main")
    moved = _git(root, "--git-dir", str(mirror), "commit-tree", "-m", "m", f"{before}^{{tree}}")
    _git(root, "--git-dir", str(mirror), "update-ref", "refs/heads/main", moved)

    with pytest.raises(subprocess.CalledProcessError):  # not a fast-forward of the mirror's
        executor.collect(RUN, str(mirror), "main", head)

    assert _git(mirror, "rev-parse", "main") == moved


def test_no_worker_git_call_looks_for_a_repository_where_it_runs(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each names the mirror (``--git-dir``) or runs inside it, never a unit-written path."""
    mirror = _mirror(root)
    planted = root / "planted"
    _git(root, "init", "-q", str(planted))
    _git(planted, "config", "core.repositoryformatversion", "99")  # git refuses to use it
    monkeypatch.chdir(planted)
    calls: list[tuple[list[str], Any]] = []
    real = subprocess.run

    def recording(args: list[str], **kwargs: Any) -> Any:
        calls.append((list(args), kwargs.get("cwd")))
        return real(args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording)
    executor = _executor(FakeClient())
    executor.launch(RUN, WS, env=_unit_env(), repository=REPO)
    monkeypatch.setattr(subprocess, "run", real)
    _clone, _base, head = _unit_commits(root)
    monkeypatch.setattr(subprocess, "run", recording)

    executor.collect(RUN, str(mirror), "scf/run-1", head)
    (root / "runs" / str(RUN) / "branch.bundle").unlink()
    executor.collect(RUN, str(mirror), "scf/run-9", _git(mirror, "rev-parse", "main"))

    assert _git(mirror, "rev-parse", "scf/run-1") == head
    assert calls
    for args, cwd in calls:
        assert f"--git-dir={mirror}" in args or Path(cwd) == mirror, args


# --------------------------------------------------------------------------- #
# Criterion 4: states, removal and listing                                    #
# --------------------------------------------------------------------------- #


def test_unit_state_maps_running_exited_with_its_code_and_missing() -> None:
    client = FakeClient()
    executor = _executor(client)
    unit = executor.launch(RUN, WS, env=_unit_env())

    assert executor.state(unit) == UnitState("running")
    client.store[unit].attrs["State"] = {"Status": "exited", "ExitCode": 3}
    assert executor.state(unit) == UnitState("exited", 3)
    client.store[unit].attrs["State"] = {"Status": "dead", "ExitCode": 137}
    assert executor.state(unit) == UnitState("exited", 137)
    executor.remove(unit, RUN)
    assert executor.state(unit) == UnitState("missing")
    assert client.removed == [unit]
    executor.remove(unit, RUN)  # a missing unit is already removed


def test_removing_a_unit_already_gone_still_removes_its_runs_area(root: Path) -> None:
    _mirror(root)
    client = FakeClient()
    executor = _executor(client)
    unit = executor.launch(RUN, WS, env=_unit_env(), repository=REPO)
    client.store.pop(unit)  # the unit vanished; the area it worked in did not

    executor.remove(unit, RUN)

    assert not (root / "runs" / str(RUN)).exists() and client.removed == []


def test_a_relaunch_of_a_run_replaces_the_area_an_earlier_launch_left(root: Path) -> None:
    _mirror(root)
    area = root / "runs" / str(RUN)
    (area / "mirrors" / str(WS) / "owner" / "repo").mkdir(parents=True)
    (area / "branch.bundle").write_text("left by an earlier launch")
    client = FakeClient()

    _executor(client).launch(RUN, WS, env=_unit_env(), repository=REPO)

    assert not (area / "branch.bundle").exists()
    assert (area / "mirrors" / str(WS) / "owner" / "repo" / "HEAD").is_file()
    assert len(client.created) == 1


def test_run_areas_lists_each_runs_area_and_nothing_else(root: Path) -> None:
    other = uuid.uuid4()
    for run in (RUN, other):
        (root / "runs" / str(run)).mkdir(parents=True)
    (root / "runs" / "not-a-run").mkdir()
    (root / "runs" / str(uuid.uuid4())).write_text("a file")
    (root / "runs" / str(uuid.uuid4())).symlink_to(root)
    (root / "runs" / str(uuid.uuid4()).upper()).mkdir()
    executor = _executor(FakeClient())

    assert set(executor.run_areas()) == {RUN, other}

    executor.remove_area(other)
    assert set(executor.run_areas()) == {RUN}


def test_run_areas_is_empty_before_any_run(root: Path) -> None:
    assert _executor(FakeClient()).run_areas() == {}


def test_a_sandbox_of_the_same_run_is_never_listed_stated_or_removed_as_a_unit() -> None:
    client = FakeClient()
    executor = _executor(client)
    unit = executor.launch(RUN, WS, env=_unit_env())
    sandbox = client.sandbox()

    assert executor.list_units() == {unit: RUN}
    assert executor.state(sandbox.id) == UnitState("missing")
    executor.remove(sandbox.id, RUN)
    assert sandbox.id in client.store and client.removed == []


def test_a_unit_of_another_stack_on_the_same_daemon_is_not_listed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = FakeClient()
    unit = _executor(client).launch(RUN, WS, env=_unit_env())
    monkeypatch.setitem(ENV, "SCF_RUN_NETWORK", "other_run_units")
    other = _executor(client)

    assert other.list_units() == {}
    assert _executor(client).state(unit) == UnitState("running")


def test_removing_a_killed_unit_removes_the_sandbox_it_left_and_no_other() -> None:
    client = FakeClient()
    executor = _executor(client)
    unit = executor.launch(RUN, WS, env=_unit_env())
    other = uuid.uuid4()
    left = client.sandbox(subpath=f"runs/{RUN}/scf-wt-1/tree")
    kept = {
        client.sandbox().id,  # the worker's own, for the same run's checks
        client.sandbox(other, subpath=f"runs/{other}/scf-wt-1/tree").id,
    }

    executor.remove(unit, RUN)

    assert set(client.removed) == {unit, left.id} and set(client.store) == kept


# --------------------------------------------------------------------------- #
# Criterion 5: preflight                                                      #
# --------------------------------------------------------------------------- #


def test_preflight_passes_with_a_reachable_daemon_and_the_image_present() -> None:
    _executor(FakeClient()).preflight()


@pytest.mark.parametrize(
    ("client", "env", "message"),
    [
        (FakeClient(reachable=False), ENV, "docker daemon unreachable at tcp://docker-proxy:2375"),
        (FakeClient(images=set()), ENV, f"run image {IMAGE} is not on the docker host"),
        (FakeClient(), {**ENV, "SCF_RUN_IMAGE": ""}, "SCF_RUN_IMAGE is not set"),
        (FakeClient(), {"SCF_RUN_IMAGE": IMAGE}, "SCF_SANDBOX_WORKTREE_ROOT"),
    ],
)
def test_preflight_fails_with_a_clear_error(
    client: FakeClient, env: dict[str, str], message: str
) -> None:
    with pytest.raises(ExecutorUnavailable, match=message):
        _executor(client, env).preflight()


def test_preflight_refuses_mirrors_a_unit_could_not_see(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", "/var/lib/scf/mirrors")

    with pytest.raises(ExecutorUnavailable, match="SCF_REPO_MIRRORS_DIR"):
        _executor(FakeClient()).preflight()


def test_the_client_is_built_from_the_workers_daemon_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[str] = []

    def client(base_url: str) -> FakeClient:
        built.append(base_url)
        return FakeClient()

    monkeypatch.setattr(docker_executor.docker, "DockerClient", client)

    DockerRunExecutor(DockerExecutorSettings.from_env(ENV)).preflight()

    assert built == ["tcp://docker-proxy:2375"]
