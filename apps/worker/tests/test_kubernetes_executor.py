"""The kubernetes run executor against a fake cluster API (#241, criteria 1 to 7).

No cluster: the fake is the sandbox backend's (#233) with Jobs, Secrets and access
reviews added, so each test asserts on exactly what the API would be asked for.
"""

from __future__ import annotations

import importlib
import shutil
import socket
import subprocess
import sys
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from scf_agent.sandbox.container import SANDBOX_LABEL
from scf_worker import kubernetes_executor
from scf_worker.kubernetes_executor import (
    SECRET_ENV,
    KubernetesExecutorSettings,
    KubernetesRunExecutor,
)
from scf_worker.launched_runs import unit_environment
from scf_worker.run_areas import RUN_UNIT_LABEL, run_area
from scf_worker.run_executor import DEADLINE_EXCEEDED, ExecutorUnavailable, build_executor
from scf_worker.run_main import RUN_PROCESS_ALLOWED_ENV, RUN_PROCESS_DENIED_ENV, RUN_TOKEN_ENV

#: The sandbox backend's fake API: one fake for both.
sys.path.append(str(Path(__file__).parents[3] / "packages/agent-runtime/tests/sandbox"))
_FAKE: Any = importlib.import_module("test_kubernetes_provider")
FakeApiError = _FAKE.FakeApiError

RUN = uuid.UUID("00000000-0000-0000-0000-0000000002a1")
WS = uuid.UUID("00000000-0000-0000-0000-000000000241")
UNIT = f"scf-run-{RUN}"
RUNS = "scf"
SANDBOXES = "scf-sandbox"
#: Built in parts so the secret scanner does not take these fakes for real credentials.
SECRETS = {
    "SCF_MODEL_API_KEY": "model-" + "value-must-not-appear",
    "OPENAI_API_KEY": "openai-" + "value-must-not-appear",
    "SCF_DATABASE_URL": "postgresql://scf:" + "db-value-must-not-appear" + "@db/scf",
    "SCF_SECRET_KEY": "master-" + "value-must-not-appear",
}
TOKEN = "token-" + "value-must-not-appear"


class FakeCluster(_FAKE.FakeKubernetes):
    """The sandbox fake, with the batch and authorization calls of the run executor."""

    def __init__(self) -> None:
        super().__init__(namespaces={RUNS, SANDBOXES})
        self.calls: list[str] = []
        self.jobs: dict[str, SimpleNamespace] = {}
        self.job_bodies: list[dict[str, Any]] = []
        self.secrets: list[dict[str, Any]] = []
        self.denied: set[str] = set()
        self.refuse_secret = False
        self.propagation: list[str] = []

    def create_namespaced_job(self, namespace: str, body: dict[str, Any]) -> Any:
        self._api()
        assert namespace == body["metadata"]["namespace"] == RUNS
        self.calls.append("job")
        self.job_bodies.append(body)
        return self.job(body["metadata"]["name"], body["metadata"]["labels"])

    def job(self, name: str, labels: dict[str, str], age_s: float = 0) -> SimpleNamespace:
        job = SimpleNamespace(
            metadata=SimpleNamespace(
                name=name,
                uid=f"uid-of-{name}",
                labels=labels,
                creation_timestamp=datetime.now(UTC) - timedelta(seconds=age_s),
            ),
            status=SimpleNamespace(succeeded=None, failed=None, conditions=None),
        )
        self.jobs[name] = job
        return job

    def read_namespaced_job(self, name: str, namespace: str) -> Any:
        self._api()
        assert namespace == RUNS
        if name not in self.jobs:
            raise FakeApiError(404)
        return self.jobs[name]

    def delete_namespaced_job(self, name: str, namespace: str, *, propagation_policy: str) -> None:
        assert namespace == RUNS
        self.propagation.append(propagation_policy)
        del self.jobs[name]

    def list_namespaced_job(self, namespace: str, *, label_selector: str) -> Any:
        assert (namespace, label_selector) == (RUNS, f"{RUN_UNIT_LABEL}=true")
        # Ignores the selector on purpose, as the sandbox fake does.
        return SimpleNamespace(items=list(self.jobs.values()))

    def create_namespaced_secret(self, namespace: str, body: dict[str, Any]) -> None:
        assert namespace == RUNS
        self.calls.append("secret")
        if self.refuse_secret:
            raise FakeApiError(403)
        self.secrets.append(body)

    def create_self_subject_access_review(self, body: dict[str, Any]) -> Any:
        self._api()
        asked = body["spec"]["resourceAttributes"]
        assert (asked["namespace"], asked["verb"]) == (RUNS, "create")
        return SimpleNamespace(status=SimpleNamespace(allowed=asked["resource"] not in self.denied))

    def pod(self, name: str, namespace: str, **kwargs: Any) -> SimpleNamespace:
        subpath, init = kwargs.pop("subpath", None), kwargs.pop("init", None)
        pod = _FAKE._pod(name, **kwargs)
        states = {"running": None, "waiting": None, "terminated": None, **(init or {})}
        status = SimpleNamespace(state=SimpleNamespace(**states))
        pod.status.init_container_statuses = [status] if init else None
        mounts = [SimpleNamespace(sub_path=subpath)]
        pod.spec = SimpleNamespace(containers=[SimpleNamespace(volume_mounts=mounts)])
        self.pods[name] = pod
        self.pod_namespaces[name] = namespace
        return pod


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    monkeypatch.setenv("SCF_REPO_MIRRORS_DIR", str(tmp_path / "mirrors"))
    return {
        "SCF_RUN_IMAGE": "registry.example/scf/worker:1.2.3",
        "SCF_RUN_K8S_NAMESPACE": RUNS,
        "SCF_RUN_K8S_SERVICE_ACCOUNT": "scf-run",
        "SCF_RUN_K8S_SECRET": "scf-secrets",
        "SCF_RUN_TIME_LIMIT": "1800",
        "SCF_RUN_CPUS": "1.5",
        "SCF_RUN_MEMORY_MB": "1024",
        "SCF_SANDBOX_BACKEND": "kubernetes",
        "SCF_SANDBOX_K8S_NAMESPACE": SANDBOXES,
        "SCF_SANDBOX_WORKTREE_VOLUME": "scf-worktrees",
        "SCF_SANDBOX_WORKTREE_ROOT": str(tmp_path),
        "SCF_REPO_MIRRORS_DIR": str(tmp_path / "mirrors"),
        **SECRETS,
    }


@pytest.fixture
def cluster() -> FakeCluster:
    return FakeCluster()


@pytest.fixture
def executor(cluster: FakeCluster, env: dict[str, str]) -> KubernetesRunExecutor:
    return _executor(cluster, env)


def _executor(cluster: FakeCluster, env: dict[str, str]) -> KubernetesRunExecutor:
    settings = KubernetesExecutorSettings.from_env(env)
    return KubernetesRunExecutor(settings, core_api=cluster, batch_api=cluster, auth_api=cluster)


def _launch(executor: KubernetesRunExecutor, env: dict[str, str], **kwargs: Any) -> str:
    return executor.launch(RUN, WS, env=unit_environment(TOKEN, env), **kwargs)


def _walk(value: Any) -> Iterator[Any]:
    yield value
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)


# --------------------------------------------------------------------------- #
# Criteria 1, 2 and 4: one hardened Job per run                               #
# --------------------------------------------------------------------------- #


def test_launch_creates_one_job_that_never_retries_and_cleans_itself_up(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str]
) -> None:
    assert _launch(executor, env) == UNIT

    [job] = cluster.job_bodies
    labels = {RUN_UNIT_LABEL: "true", "scf.agent_run_id": str(RUN), "scf.workspace_id": str(WS)}
    assert job["metadata"] == {"name": UNIT, "namespace": RUNS, "labels": labels}
    assert job["spec"]["template"]["metadata"]["labels"] == labels
    assert SANDBOX_LABEL not in labels  # the sandbox network policy must not select it
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["activeDeadlineSeconds"] == 1800
    assert job["spec"]["ttlSecondsAfterFinished"] > 0


def test_the_pod_runs_the_one_run_entry_point_locked_down(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str]
) -> None:
    _launch(executor, env)

    pod = cluster.job_bodies[0]["spec"]["template"]["spec"]
    [container] = pod["containers"]
    assert container["image"] == "registry.example/scf/worker:1.2.3"
    assert container["command"] == ["python", "-m", "scf_worker.run_main", str(RUN), str(WS)]
    assert pod["serviceAccountName"] == "scf-run"
    assert pod["restartPolicy"] == "Never"
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    security = container["securityContext"]
    assert security["runAsNonRoot"] is True and security["privileged"] is False
    assert security["allowPrivilegeEscalation"] is False
    assert security["readOnlyRootFilesystem"] is True
    assert security["capabilities"] == {"drop": ["ALL"]}
    resources = {"cpu": "1.5", "memory": "1024Mi"}
    assert container["resources"] == {"limits": resources, "requests": resources}


def test_the_pod_mounts_only_its_area_and_its_repositorys_mirror_from_the_claim(
    cluster: FakeCluster,
    executor: KubernetesRunExecutor,
    env: dict[str, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(executor, "_stage", lambda *_: None)  # git: test_docker_executor
    _launch(executor, env, repository="owner/repo")

    pod = cluster.job_bodies[0]["spec"]["template"]["spec"]
    claims = [v["persistentVolumeClaim"] for v in pod["volumes"] if "persistentVolumeClaim" in v]
    assert claims == [{"claimName": "scf-worktrees"}]
    assert all(set(v) <= {"name", "persistentVolumeClaim", "emptyDir"} for v in pod["volumes"])
    mounts = [m for m in pod["containers"][0]["volumeMounts"] if m["name"] == "worktrees"]
    mirror = f"mirrors/{WS}/owner/repo"
    assert mounts == [
        {
            "name": "worktrees",
            "mountPath": str(tmp_path / f"runs/{RUN}"),
            "subPath": f"runs/{RUN}",
            "readOnly": False,
        },
        {
            "name": "worktrees",
            "mountPath": str(tmp_path / mirror),
            "subPath": mirror,
            "readOnly": True,
        },
    ]
    values = {e["name"]: e.get("value") for e in pod["containers"][0]["env"]}
    assert values["SCF_SANDBOX_WORKTREE_ROOT"] == str(run_area(str(tmp_path), RUN))
    assert values["SCF_SANDBOX_WORKTREE_SUBPATH"] == f"runs/{RUN}"
    assert values["SCF_SANDBOX_BACKEND"] == "kubernetes"


# --------------------------------------------------------------------------- #
# Criterion 3: secrets by reference only                                      #
# --------------------------------------------------------------------------- #


def test_no_secret_value_is_anywhere_in_the_job_and_every_name_is_allowed(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str]
) -> None:
    _launch(executor, env)

    [job] = cluster.job_bodies
    strings = [item for item in _walk(job) if isinstance(item, str)]
    for secret in (*SECRETS.values(), TOKEN):
        assert not [text for text in strings if secret in text]
    assert not set(strings) & RUN_PROCESS_DENIED_ENV  # no reference to the database either
    [container] = job["spec"]["template"]["spec"]["containers"]
    assert "envFrom" not in container
    entries = {entry["name"]: entry for entry in container["env"]}
    assert set(entries) <= RUN_PROCESS_ALLOWED_ENV
    references = {
        name: entry["valueFrom"]["secretKeyRef"]
        for name, entry in entries.items()
        if "valueFrom" in entry
    }
    assert references == {
        "SCF_MODEL_API_KEY": {"name": "scf-secrets", "key": "SCF_MODEL_API_KEY"},
        "OPENAI_API_KEY": {"name": "scf-secrets", "key": "OPENAI_API_KEY"},
        RUN_TOKEN_ENV: {"name": UNIT, "key": RUN_TOKEN_ENV},
    }


def test_every_allowed_name_that_looks_secret_is_passed_by_reference() -> None:
    """A credential added to the allow-list must join SECRET_ENV, not the Job's text."""
    looks_secret = {
        name
        for name in RUN_PROCESS_ALLOWED_ENV
        if name.endswith(("_KEY", "_TOKEN", "_SECRET", "_PASSWORD"))
    }
    assert looks_secret <= SECRET_ENV


def test_a_name_outside_the_allow_list_is_refused_naming_it(
    cluster: FakeCluster, executor: KubernetesRunExecutor
) -> None:
    unit_env = {RUN_TOKEN_ENV: TOKEN, "SCF_DATABASE_URL": SECRETS["SCF_DATABASE_URL"]}
    with pytest.raises(ValueError, match="SCF_DATABASE_URL") as refused:
        executor.launch(RUN, WS, env=unit_env)
    assert SECRETS["SCF_DATABASE_URL"] not in str(refused.value)
    assert cluster.calls == []


def test_the_run_token_is_in_a_secret_the_job_owns(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str]
) -> None:
    _launch(executor, env)

    assert cluster.calls == ["job", "secret"]  # the owner first: it has no uid before
    [secret] = cluster.secrets
    assert secret["stringData"] == {RUN_TOKEN_ENV: TOKEN}
    assert secret["immutable"] is True
    assert secret["metadata"]["ownerReferences"] == [
        {"apiVersion": "batch/v1", "kind": "Job", "name": UNIT, "uid": f"uid-of-{UNIT}"}
    ]


def test_a_job_whose_token_cannot_be_stored_is_removed_again(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str], tmp_path: Path
) -> None:
    cluster.refuse_secret = True

    with pytest.raises(FakeApiError):
        _launch(executor, env)

    assert cluster.jobs == {} and cluster.propagation == ["Background"]
    assert not run_area(str(tmp_path), RUN).exists()


# --------------------------------------------------------------------------- #
# Criterion 5: state                                                          #
# --------------------------------------------------------------------------- #


def test_state_follows_the_job(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str]
) -> None:
    assert executor.state(UNIT).phase == "missing"
    _launch(executor, env)
    assert executor.state(UNIT).phase == "running"

    status = cluster.jobs[UNIT].status
    status.succeeded = 1
    assert (executor.state(UNIT).phase, executor.state(UNIT).exit_code) == ("exited", 0)
    status.succeeded, status.failed = None, 1
    assert (executor.state(UNIT).phase, executor.state(UNIT).exit_code) == ("exited", 1)


@pytest.mark.parametrize(
    ("reason", "reported"),
    [
        (DEADLINE_EXCEEDED, DEADLINE_EXCEEDED),
        ("BackoffLimitExceeded", "BackoffLimitExceeded: the message"),
    ],
)
def test_a_failed_job_reports_the_clusters_reason(
    reason: str,
    reported: str,
    cluster: FakeCluster,
    executor: KubernetesRunExecutor,
    env: dict[str, str],
) -> None:
    _launch(executor, env)
    cluster.jobs[UNIT].status.conditions = [
        SimpleNamespace(type="Failed", status="True", reason=reason, message="the message")
    ]

    state = executor.state(UNIT)

    assert (state.phase, state.exit_code, state.reason) == ("exited", 1, reported)


@pytest.mark.parametrize(
    ("phase", "waiting", "age_s", "expected", "reason"),
    [
        ("Pending", "ImagePullBackOff", 10, "running", None),
        ("Pending", "ImagePullBackOff", 10_000, "exited", "ImagePullBackOff"),
        ("Pending", None, 10_000, "exited", "still pending"),
        ("Running", None, 10_000, "running", None),
    ],
)
def test_a_pod_that_cannot_start_ends_the_unit_within_a_bounded_time(
    phase: str,
    waiting: str | None,
    age_s: float,
    expected: str,
    reason: str | None,
    cluster: FakeCluster,
    executor: KubernetesRunExecutor,
) -> None:
    labels = {RUN_UNIT_LABEL: "true", "scf.agent_run_id": str(RUN)}
    cluster.job(UNIT, labels, age_s)
    cluster.pod(f"{UNIT}-abcde", RUNS, labels=labels, phase=phase, waiting_reason=waiting)

    state = executor.state(UNIT)

    assert state.phase == expected
    assert reason is None if state.reason is None else str(reason) in state.reason


def test_a_job_no_pod_was_created_for_says_so(
    cluster: FakeCluster, executor: KubernetesRunExecutor
) -> None:
    cluster.job(UNIT, {RUN_UNIT_LABEL: "true", "scf.agent_run_id": str(RUN)}, 10_000)

    assert "no pod was created" in (executor.state(UNIT).reason or "")


# --------------------------------------------------------------------------- #
# Start-up ordering: the run starts once its network policy is in effect      #
# --------------------------------------------------------------------------- #

UNIT_LABELS = {RUN_UNIT_LABEL: "true", "scf.agent_run_id": str(RUN)}


def _at(env: dict[str, str], address: str) -> dict[str, str]:
    return {**env, "SCF_RUN_K8S_POLICY_CHECK_ADDRESS": address}


def test_the_run_starts_only_after_the_policy_check(
    cluster: FakeCluster, env: dict[str, str]
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as web:
        port = web.getsockname()[1]
        _launch(_executor(cluster, _at(env, f"localhost:{port}")), env)

    pod = cluster.job_bodies[0]["spec"]["template"]["spec"]
    [check], [run] = pod["initContainers"], pod["containers"]
    assert check["command"][-3:-1] == ["127.0.0.1", str(port)]  # an address: no DNS in the pod
    assert check["image"] == run["image"] and check["securityContext"] == run["securityContext"]
    assert "env" not in check and "volumeMounts" not in check  # it holds nothing of the run


def test_without_an_address_nothing_waits(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str]
) -> None:
    _launch(executor, env)
    assert "initContainers" not in cluster.job_bodies[0]["spec"]["template"]["spec"]


def test_the_check_passes_only_when_the_address_does_not_answer(
    cluster: FakeCluster, env: dict[str, str]
) -> None:
    """The container's own command, in this machine's bash."""
    if shutil.which("bash") is None or shutil.which("timeout") is None:
        pytest.skip("needs bash and timeout, which the worker image has")

    def check() -> tuple[int, str]:
        pod = cluster.job_bodies[0]["spec"]["template"]["spec"]
        command = [*pod["initContainers"][0]["command"][:-1], "2"]
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        return done.returncode, done.stdout.strip()

    with socket.create_server(("127.0.0.1", 0)) as web:
        _launch(_executor(cluster, _at(env, f"127.0.0.1:{web.getsockname()[1]}")), env)
        assert check() == (1, "open")
    assert check() == (0, "blocked")


def test_a_short_restart_of_the_web_app_fails_no_run(
    cluster: FakeCluster, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as web:
        address = web.getsockname()
        tried: list[Any] = []
        connect = socket.create_connection

        def down_twice(at: Any, timeout: float) -> socket.socket:
            tried.append(at)
            if len(tried) < 3:
                raise ConnectionRefusedError("restarting")
            return connect(at, timeout=timeout)

        monkeypatch.setattr(kubernetes_executor.socket, "create_connection", down_twice)
        monkeypatch.setattr(kubernetes_executor.time, "sleep", lambda _: None)
        _launch(_executor(cluster, _at(env, f"127.0.0.1:{address[1]}")), env)

    assert len(tried) == 3 and cluster.job_bodies


def test_a_web_app_that_stays_down_is_what_the_run_fails_with(
    cluster: FakeCluster, env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def refused(*_: Any, **__: Any) -> None:
        raise ConnectionRefusedError("refused")

    monkeypatch.setattr(kubernetes_executor.socket, "create_connection", refused)
    down = {**_at(env, "scf-web:3000"), "SCF_SANDBOX_K8S_POD_START_TIMEOUT_SECONDS": "0"}
    with pytest.raises(ExecutorUnavailable, match=r"web app did not answer .* scf-web:3000"):
        _launch(_executor(cluster, down), env)
    assert cluster.job_bodies == []


@pytest.mark.parametrize(
    ("found", "reported"),
    [("open", "still reaches scf-web:3000"), ("unknown", "could not check its network policy")],
)
def test_a_run_stopped_by_the_check_says_why(
    found: str, reported: str, cluster: FakeCluster, env: dict[str, str]
) -> None:
    job = cluster.job(UNIT, UNIT_LABELS)
    ended = SimpleNamespace(exit_code=1, message=f"{found}\n", reason="Error")
    cluster.pod(f"{UNIT}-a", RUNS, labels=UNIT_LABELS, phase="Failed", init={"terminated": ended})
    failed = SimpleNamespace(type="Failed", status="True", reason="BackoffLimit", message="m")
    job.status.conditions = [failed]

    state = _executor(cluster, _at(env, "scf-web:3000")).state(UNIT)

    assert state.phase == "exited" and reported in (state.reason or "")


def test_a_pod_whose_check_is_still_running_has_started(
    cluster: FakeCluster, executor: KubernetesRunExecutor
) -> None:
    cluster.job(UNIT, UNIT_LABELS, 10_000)
    init = {"running": SimpleNamespace(started_at=None)}
    cluster.pod(f"{UNIT}-a", RUNS, labels=UNIT_LABELS, phase="Pending", init=init)
    assert executor.state(UNIT).phase == "running"

    waiting = SimpleNamespace(reason="ImagePullBackOff", message="back-off")
    cluster.pod(f"{UNIT}-a", RUNS, labels=UNIT_LABELS, phase="Pending", init={"waiting": waiting})
    assert "ImagePullBackOff" in (executor.state(UNIT).reason or "")


def test_an_address_without_a_port_is_named(env: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="SCF_RUN_K8S_POLICY_CHECK_ADDRESS"):
        KubernetesExecutorSettings.from_env(_at(env, "scf-web"))


# --------------------------------------------------------------------------- #
# Criterion 6: removal and listing                                            #
# --------------------------------------------------------------------------- #


def test_removal_deletes_the_job_its_sandboxes_and_its_area_and_nothing_else(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str], tmp_path: Path
) -> None:
    _launch(executor, env)
    other = uuid.uuid4()

    def sandbox(name: str, run_id: uuid.UUID, subpath: str) -> None:
        labels = {SANDBOX_LABEL: "true", "scf.agent_run_id": str(run_id)}
        cluster.pod(name, SANDBOXES, labels=labels, subpath=subpath)

    sandbox("left-behind", RUN, f"runs/{RUN}/wt/tree")
    sandbox("the-workers-checks", RUN, "scf-wt-1/tree")
    sandbox("another-run", other, f"runs/{other}/wt/tree")

    executor.remove(UNIT, RUN)
    executor.remove(UNIT, RUN)  # again: the unit is gone already

    assert cluster.jobs == {} and cluster.propagation == ["Background"]  # its pods go too
    assert cluster.deleted == ["left-behind"]
    assert not run_area(str(tmp_path), RUN).exists()


def test_a_job_that_is_not_a_run_unit_is_neither_reported_nor_removed(
    cluster: FakeCluster, executor: KubernetesRunExecutor
) -> None:
    cluster.job("scf-migrate", {})

    assert executor.state("scf-migrate").phase == "missing"
    executor.remove("scf-migrate", RUN)
    assert "scf-migrate" in cluster.jobs


def test_listing_returns_only_run_units(
    cluster: FakeCluster, executor: KubernetesRunExecutor, env: dict[str, str]
) -> None:
    _launch(executor, env)
    cluster.job("scf-migrate", {})
    cluster.job("scf-run-unreadable", {RUN_UNIT_LABEL: "true"})

    assert executor.list_units() == {UNIT: RUN, "scf-run-unreadable": uuid.UUID(int=0)}


# --------------------------------------------------------------------------- #
# Criterion 7: preflight                                                      #
# --------------------------------------------------------------------------- #


def test_preflight_passes_on_a_cluster_that_serves_it(executor: KubernetesRunExecutor) -> None:
    executor.preflight()


@pytest.mark.parametrize(
    "name",
    [
        "SCF_RUN_IMAGE",
        "SCF_RUN_K8S_NAMESPACE",
        "SCF_RUN_K8S_SERVICE_ACCOUNT",
        "SCF_RUN_K8S_SECRET",
        "SCF_SANDBOX_WORKTREE_VOLUME",
        "SCF_SANDBOX_WORKTREE_ROOT",
    ],
)
def test_preflight_names_a_setting_that_is_missing(
    name: str, cluster: FakeCluster, env: dict[str, str]
) -> None:
    del env[name]
    with pytest.raises(ExecutorUnavailable, match=name):
        _executor(cluster, env).preflight()


@pytest.mark.parametrize(
    ("broken", "message"),
    [
        ({"reachable": False}, "Kubernetes API unreachable"),
        ({"namespaces": {SANDBOXES}}, "namespace 'scf' does not exist"),
        ({"denied": {"jobs"}}, "may not create jobs in namespace 'scf'"),
        ({"denied": {"secrets"}}, "may not create secrets in namespace 'scf'"),
    ],
)
def test_preflight_fails_with_a_clear_error(
    broken: dict[str, Any], message: str, cluster: FakeCluster, executor: KubernetesRunExecutor
) -> None:
    for name, value in broken.items():
        setattr(cluster, name, value)
    with pytest.raises(ExecutorUnavailable, match=message):
        executor.preflight()


def test_a_worker_that_may_not_read_namespaces_still_launches(
    cluster: FakeCluster, executor: KubernetesRunExecutor
) -> None:
    cluster.namespaces, cluster.missing_status = {SANDBOXES}, 403

    executor.preflight()


def test_the_worker_builds_it_from_its_environment(
    env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    built = build_executor("kubernetes")

    assert isinstance(built, kubernetes_executor.KubernetesRunExecutor)
    assert built._settings.namespace == RUNS


def test_a_limit_that_is_not_a_number_is_named(env: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="SCF_RUN_MEMORY_MB"):
        KubernetesExecutorSettings.from_env({**env, "SCF_RUN_MEMORY_MB": "lots"})
