"""kind/k3d-gated smoke install + upgrade/rollback of the SCF chart (AC18, AC19).

Marked ``@pytest.mark.kind``; SKIPS (parked, never faked) unless ``kind``,
``helm``, ``kubectl`` and a live Docker daemon are all available AND the four
locally-built ``swarm-code-factory/{api,worker,web,mcp-gateway}`` images are present (the
container-build workstream / ``make build-images`` produces them). On a networked
CI runner the fixture builds/loads them; in the hermetic sandbox the criterion is
reported as skipped, not passed.

The smoke installs the chart's own evaluation datastores at their default values. It
runs the migrate hook (the real Alembic chain, incl. ``CREATE EXTENSION vector``), the
four workloads to ``Available``, and the ``helm test`` probe of the deployed API over
its in-cluster Service.

Run locally:
    make build-images  # produce swarm-code-factory/{api,worker,web,mcp-gateway}:<ver>
    uv run pytest deploy/helm/tests/e2e -m kind
Reuse an existing cluster (skip create/delete):
    SCF_KIND_CLUSTER=my-cluster uv run pytest deploy/helm/tests/e2e -m kind
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import shutil
import subprocess
import sys
import time
import urllib.request
import uuid
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import kubernetes
import kubernetes.client
import kubernetes.config
import kubernetes.stream
import pytest
import yaml

from scf_agent.sandbox import KubernetesSandboxProvider
from scf_contracts import CommandOutput, SandboxKind
from scf_contracts.env import getenv

pytestmark = pytest.mark.kind

E2E_DIR = Path(__file__).resolve().parent
CHART_DIR = E2E_DIR.parents[1] / "swarm-code-factory"
E2E_VALUES = CHART_DIR / "tests" / "e2e"
VALUES_KIND = E2E_VALUES / "values.kind.yaml"
KIND_CONFIG = E2E_VALUES / "kind.yaml"
REPO_ROOT = E2E_DIR.parents[3]

NAMESPACE = "scf"
RELEASE = "scf"

KIND = shutil.which("kind")
HELM = shutil.which("helm")
KUBECTL = shutil.which("kubectl")
DOCKER = shutil.which("docker")

APP_VERSION = str(yaml.safe_load((CHART_DIR / "Chart.yaml").read_text())["appVersion"])
SCF_IMAGES = [
    f"swarm-code-factory/{c}:{APP_VERSION}" for c in ("api", "worker", "web", "mcp-gateway")
]
# The `helm test` pod's image, pre-loaded. The datastores are pinned by digest, which an
# image archive does not keep: the node pulls them.
TEST_IMAGE = "curlimages/curl:8.11.1"
DEPLOYMENTS = ["scf-api", "scf-worker", "scf-web", "scf-mcp-gateway"]


def _image_present(image: str) -> bool:
    return (
        subprocess.run(
            [DOCKER, "image", "inspect", image], capture_output=True, check=False
        ).returncode
        == 0
    )


def _tooling_ready() -> bool:
    if not (KIND and HELM and KUBECTL and DOCKER):
        return False
    if subprocess.run([DOCKER, "info"], capture_output=True, check=False).returncode != 0:
        return False
    # The SCF images must exist; the others are pulled on demand.
    return all(_image_present(img) for img in SCF_IMAGES)


requires_kind = pytest.mark.skipif(
    not _tooling_ready(),
    reason=(
        "PARKED: kind/helm/kubectl/docker or the built swarm-code-factory/* images are not all "
        "available — the kind smoke runs on a Docker-enabled CI runner. Build the "
        "images with `make build-images` first."
    ),
)


def _run(cmd: list[str], **kw: object) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False, **kw)  # type: ignore[arg-type]


def _kubectl(ctx: str, *args: str) -> subprocess.CompletedProcess[str]:
    return _run([KUBECTL, "--context", ctx, "-n", NAMESPACE, *args])


def _helm(ctx: str, *args: str) -> subprocess.CompletedProcess[str]:
    return _run([HELM, *args, "-n", NAMESPACE, "--kube-context", ctx])


def _load_image(cluster_name: str, image: str, tmp: Path) -> None:
    """Load one image into kind as a single-platform archive.

    ``kind load docker-image`` exports the whole multi-platform index, but Docker's
    containerd image store holds only the host platform's layers, so the node's
    import fails with ``content digest ... not found`` (kubernetes-sigs/kind#3795).
    """
    platform = _run(
        [DOCKER, "image", "inspect", "--format", "{{.Os}}/{{.Architecture}}", image]
    ).stdout.strip()
    archive = tmp / "image.tar"
    save = _run([DOCKER, "save", "--platform", platform, "-o", str(archive), image])
    assert save.returncode == 0, save.stderr
    load = _run([KIND, "load", "image-archive", "--name", cluster_name, str(archive)])
    assert load.returncode == 0, load.stderr
    archive.unlink()


@pytest.fixture(scope="module")
def cluster(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Provide a ready kind context: cluster + loaded images."""
    reuse = getenv("SCF_KIND_CLUSTER")
    name = reuse or f"scf-e2e-{uuid.uuid4().hex[:8]}"
    ctx = f"kind-{name}"
    created = False
    try:
        if not reuse:
            create = [KIND, "create", "cluster", "--name", name, "--config", str(KIND_CONFIG)]
            assert _run(create).returncode == 0
            created = True
        if not _image_present(TEST_IMAGE):
            _run([DOCKER, "pull", TEST_IMAGE])
        tmp = tmp_path_factory.mktemp("images")
        for img in [*SCF_IMAGES, TEST_IMAGE]:
            _load_image(name, img, tmp)
        _kubectl(ctx, "create", "namespace", NAMESPACE)  # ignore "already exists"
        yield ctx
    finally:
        if created:
            _run([KIND, "delete", "cluster", "--name", name])


@requires_kind
def test_bundled_install_reaches_ready(cluster: str) -> None:
    """AC18: install brings the migrate hook to Completed, every Deployment to
    Available, and `helm test` proves the deployed API answers over its Service."""
    ctx = cluster
    # Idempotent for a reused cluster: clear any prior release + lingering hooks.
    _helm(ctx, "uninstall", RELEASE, "--wait")
    for kind_, obj in (("configmap", "scf-env"), ("secret", "scf-secret"), ("sa", "scf")):
        _kubectl(ctx, "delete", kind_, obj, "--ignore-not-found")

    install = _helm(
        ctx,
        "install",
        RELEASE,
        str(CHART_DIR),
        "-f",
        str(VALUES_KIND),
        "--wait",
        "--timeout",
        "10m",
    )
    # helm only returns 0 here if every Deployment and StatefulSet became ready under
    # --wait AND the migrate hook, which follows them, Completed.
    assert install.returncode == 0, install.stdout + install.stderr

    for dep in DEPLOYMENTS:
        avail = _kubectl(
            ctx,
            "get",
            "deploy",
            dep,
            "-o",
            "jsonpath={.status.availableReplicas}",
        )
        assert avail.stdout.strip() and int(avail.stdout) >= 1, f"{dep} not Available"

    # The vector extension + alembic head really applied on the in-cluster pgvector.
    pgpod = _kubectl(
        ctx,
        "get",
        "pod",
        "-l",
        "app.kubernetes.io/name=postgresql",
        "-o",
        "jsonpath={.items[0].metadata.name}",
    ).stdout.strip()
    ext = _kubectl(
        ctx,
        "exec",
        pgpod,
        "--",
        "psql",
        "-U",
        "scf",
        "-d",
        "scf",
        "-tAc",
        "SELECT extname FROM pg_extension WHERE extname='vector';",
    )
    assert ext.stdout.strip() == "vector", ext.stdout + ext.stderr

    # `helm test --logs` races the connection pod's `hook-delete-policy:
    # ...,hook-succeeded`: on success the pod is deleted the instant it finishes,
    # so --logs then 404s ("pods scf-test-connection not found") and helm exits
    # non-zero even though the test passed. Drop --logs — `helm test` still
    # returns non-zero iff a hook actually fails, and a *failed* pod is retained
    # (hook-succeeded only deletes on success) for inspection.
    test = _helm(ctx, "test", RELEASE)
    assert test.returncode == 0, test.stdout + test.stderr


@requires_kind
def test_state_survives_api_restart(cluster: str, tmp_path: Path) -> None:
    """#367: board items, an API key and a spec written through the API read back after
    the API pod is replaced, and the spec is on the store the worker pod mounts. The
    helpers it uses are defined with the upgrade test below."""
    ctx = cluster
    token = _admin_token(ctx)
    state = tmp_path / "seed.json"
    with _api_url(ctx) as base:
        _seed("seed", base, token, state)

    deleted = _kubectl(ctx, "delete", "pod", "-l", "app.kubernetes.io/component=api", "--wait")
    assert deleted.returncode == 0, deleted.stderr
    rolled = _kubectl(ctx, "rollout", "status", f"deploy/{RELEASE}-api", "--timeout=180s")
    assert rolled.returncode == 0, rolled.stderr

    with _api_url(ctx) as base:
        _seed("verify", base, token, state)

    spec_name = json.loads(state.read_text())["spec"]["name"]
    # The worker may be mid-restart ("container not found"): wait for it, then retry the exec.
    worker = f"deploy/{RELEASE}-worker"
    _kubectl(ctx, "rollout", "status", worker, "--timeout=180s")
    for _ in range(12):
        found = _kubectl(ctx, "exec", worker, "--", "grep", "-rlF", spec_name, "/srv/scf/specs")
        if found.returncode == 0 or "container not found" not in found.stderr:
            break
        time.sleep(5)
    assert found.returncode == 0 and found.stdout.strip(), found.stdout + found.stderr


@requires_kind
def test_upgrade_runs_migration_and_rollback(cluster: str) -> None:
    """AC19: upgrade re-runs the pre-upgrade hook before pods roll; rollback
    restores the prior revision healthy (mechanics only — populated-DB data
    preservation is HARD-13/G-MIGRATE)."""
    ctx = cluster
    upgrade = _helm(
        ctx,
        "upgrade",
        RELEASE,
        str(CHART_DIR),
        "-f",
        str(VALUES_KIND),
        "--set",
        "scf.logLevel=debug",
        "--wait",
        "--timeout",
        "10m",
    )
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

    for dep in DEPLOYMENTS:
        avail = _kubectl(
            ctx,
            "get",
            "deploy",
            dep,
            "-o",
            "jsonpath={.status.availableReplicas}",
        )
        assert avail.stdout.strip() and int(avail.stdout) >= 1, f"{dep} not Available after upgrade"

    rollback = _helm(ctx, "rollback", RELEASE, "1", "--wait", "--timeout", "5m")
    assert rollback.returncode == 0, rollback.stdout + rollback.stderr


# --------------------------------------------------------------------------- #
# #234: agent commands run in a sandbox pod.                                  #
# --------------------------------------------------------------------------- #
SANDBOX_NAMESPACE = "scf-sandbox"
SANDBOX_IMAGE = f"swarm-code-factory/sandbox-python:{APP_VERSION}"
WORKTREES = "scf-worktrees"
NODE_DIR = "/var/scf-worktrees"


def _worktree_claim(namespace: str) -> list[dict]:
    """A claim over one directory of the single node: ReadWriteMany across namespaces."""
    name = f"{WORKTREES}-{namespace}"
    claim: dict = {"accessModes": ["ReadWriteMany"], "storageClassName": ""}
    size = {"storage": "1Gi"}
    return [
        {
            "apiVersion": "v1",
            "kind": "PersistentVolume",
            "metadata": {"name": name},
            "spec": {
                **claim,
                "capacity": size,
                "hostPath": {"path": NODE_DIR},
                "claimRef": {"namespace": namespace, "name": WORKTREES},
            },
        },
        {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "metadata": {"name": WORKTREES, "namespace": namespace},
            "spec": {**claim, "volumeName": name, "resources": {"requests": size}},
        },
    ]


def _apply(ctx: str, docs: list[dict]) -> None:
    applied = _run([KUBECTL, "--context", ctx, "apply", "-f", "-"], input=yaml.safe_dump_all(docs))
    assert applied.returncode == 0, applied.stderr


def _sandbox_pods(ctx: str) -> str:
    return _run(
        [KUBECTL, "--context", ctx, "-n", SANDBOX_NAMESPACE, "get", "pods", "-o", "name"]
    ).stdout


@pytest.fixture(scope="module")
def pod_backend(cluster: str, tmp_path_factory: pytest.TempPathFactory) -> str:
    """The release with sandbox pods on, over a claim both namespaces share."""
    if not _image_present(SANDBOX_IMAGE):
        pytest.skip(f"kubernetes sandbox backend: {SANDBOX_IMAGE} is not built")
    ctx = cluster
    node = f"{ctx.removeprefix('kind-')}-control-plane"
    made = _run([DOCKER, "exec", node, "mkdir", "-p", "-m", "0777", NODE_DIR])
    assert made.returncode == 0, made.stderr
    _load_image(ctx.removeprefix("kind-"), SANDBOX_IMAGE, tmp_path_factory.mktemp("sandbox"))
    _apply(ctx, _worktree_claim(NAMESPACE))
    installed = _helm(
        ctx, "upgrade", "--install", RELEASE, str(CHART_DIR), "-f", str(VALUES_KIND),
        "--set", f"sandbox.kubernetes.enabled=true,sandbox.kubernetes.worktreeClaim={WORKTREES}",
        "--set", f"sandbox.kubernetes.namespace={SANDBOX_NAMESPACE}",
        # The API server is on the pods' own node, where kind's plugin applies no policy.
        "--set", "sandbox.kubernetes.policyCheckAddress=1.1.1.1:443",
        "--set", f"secrets.data.SCF_SANDBOX_IMAGE_PYTHON={SANDBOX_IMAGE}",
        "--set-string", "secrets.data.SCF_SANDBOX_CPUS=0.25",  # fits a 2-CPU node
        "--wait", "--timeout", "10m",
    )  # fmt: skip
    assert installed.returncode == 0, installed.stdout + installed.stderr
    _apply(ctx, _worktree_claim(SANDBOX_NAMESPACE))
    return ctx


@requires_kind
def test_a_run_executes_its_commands_in_a_sandbox_pod(pod_backend: str) -> None:
    ctx = pod_backend
    run = subprocess.Popen(
        [KUBECTL, "--context", ctx, "-n", NAMESPACE, "exec", "-i", f"deploy/{RELEASE}-worker",
         "--", "python", "-"],
        stdin=(E2E_DIR / "sandbox_run.py").open(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )  # fmt: skip
    seen = ""
    while run.poll() is None and not seen:
        seen = _sandbox_pods(ctx)
        time.sleep(1)
    out, err = run.communicate(timeout=300)
    assert run.returncode == 0, out + err
    result = json.loads(out.splitlines()[-1])
    pod = f"scf-sbx-{result['run_id']}"
    assert result["status"] == "succeeded" and result["sandbox_kind"] == "container", result
    # The command's own output names the pod, and it read what the worker wrote.
    assert pod in result["conversation"] and "from the worker" in result["conversation"], result
    assert seen.strip() == f"pod/{pod}"
    for _ in range(30):
        if not (left := _sandbox_pods(ctx)):
            break
        time.sleep(1)
    assert left == ""


def _fresh_sandboxes(ctx: str, count: int) -> dict[str, list[int | str]]:
    ran = _run(
        [KUBECTL, "--context", ctx, "-n", NAMESPACE, "exec", "-i", f"deploy/{RELEASE}-worker",
         "--", "python", "-", SANDBOX_IMAGE, str(count)],
        input=(E2E_DIR / "fresh_sandboxes.py").read_text(),
    )  # fmt: skip
    assert ran.returncode == 0, ran.stdout + ran.stderr
    return json.loads(ran.stdout.splitlines()[-1])


@requires_kind
def test_no_fresh_sandbox_reaches_the_network(pod_backend: str) -> None:
    """The first command of every sandbox runs with its network policy in effect."""
    count = 40
    fresh = _fresh_sandboxes(pod_backend, count)
    # Not a failure: it shows what the wait is for, and that this test can tell.
    for since in ("first command", "container start"):
        reached = [ms for ms in fresh[since] if ms != -1]
        warnings.warn(
            f"without the wait, {len(reached)} of {count} pods reached the network, up to "
            f"{reached} ms after the {since}",
            stacklevel=1,
        )
    assert fresh["results"] == [-1] * count


@requires_kind
def test_a_sandbox_with_no_network_policy_is_refused(pod_backend: str) -> None:
    policy = [KUBECTL, "--context", pod_backend, "-n", SANDBOX_NAMESPACE]
    name = f"networkpolicy/{RELEASE}-sandbox"
    kept = _run([*policy, "get", name, "-o", "json"])
    assert kept.returncode == 0, kept.stderr
    assert _run([*policy, "delete", name]).returncode == 0
    try:
        [refusal] = _fresh_sandboxes(pod_backend, 1)["results"]
    finally:
        manifest = json.loads(kept.stdout)
        manifest["metadata"] = {
            key: manifest["metadata"][key] for key in ("name", "namespace", "labels", "annotations")
        }
        _apply(pod_backend, [manifest])
    assert "network policy is not in effect after 30 seconds" in str(refusal)
    assert _sandbox_pods(pod_backend) == ""


@requires_kind
@pytest.mark.parametrize(
    ("verb", "resource", "namespace", "allowed"),
    [
        ("create", "pods", SANDBOX_NAMESPACE, True),
        ("get", "pods/exec", SANDBOX_NAMESPACE, True),
        ("get", "secrets", SANDBOX_NAMESPACE, False),
        ("create", "pods", NAMESPACE, False),
        ("get", "secrets", NAMESPACE, False),
        ("list", "pods", "kube-system", False),
    ],
)
def test_the_worker_may_only_manage_sandbox_pods(
    pod_backend: str, verb: str, resource: str, namespace: str, allowed: bool
) -> None:
    account = f"system:serviceaccount:{NAMESPACE}:{RELEASE}-worker"
    answer = _run(
        [KUBECTL, "--context", pod_backend, "-n", namespace, "auth", "can-i", verb, resource,
         "--as", account]
    )  # fmt: skip
    assert answer.stdout.strip() == ("yes" if allowed else "no"), answer.stdout + answer.stderr


# --------------------------------------------------------------------------- #
# #243: the escape suite's attempt classes on a live sandbox pod.             #
# --------------------------------------------------------------------------- #
ESCAPE_SUITE = REPO_ROOT / "packages" / "agent-runtime" / "tests" / "sandbox"
if str(ESCAPE_SUITE) not in sys.path:
    sys.path.insert(0, str(ESCAPE_SUITE))
from _containment import (  # noqa: E402
    LIVE_LIMITS,
    LIVE_OUTPUT_CAP,
    LIVE_PROBES,
    OTHER_MARKER,
    OWN_MARKER,
    AttemptClass,
    classes_for,
    spec_for,
)

METADATA_ADDRESS = "169.254.169.254"
#: Classes whose address is on the pod's own node in a one-node kind cluster.
ON_THE_NODE = {"cluster_api", "cloud_metadata_address"}


def _ended_by(ctx: str) -> str:
    """Why the one sandbox pod's container ended; the kubelet reports it a moment later."""
    path = "{.items[*].status.containerStatuses[0].state.terminated.reason}"
    for _ in range(30):
        got = _run(
            [KUBECTL, "--context", ctx, "-n", SANDBOX_NAMESPACE, "get", "pods", "-o",
             f"jsonpath={path}"]
        )  # fmt: skip
        if got.stdout:
            break
        time.sleep(1)
    return got.stdout


@pytest.fixture(scope="module")
def reachable_without_a_policy(pod_backend: str) -> str:
    """The addresses the network classes try, shown to answer a pod no policy selects.

    A kind node has no metadata service, so the node gets that address and a listener.
    """
    ctx = pod_backend
    node = f"{ctx.removeprefix('kind-')}-control-plane"
    _run([DOCKER, "exec", node, "ip", "address", "add", f"{METADATA_ADDRESS}/32", "dev", "lo"])
    server = ["python3", "-m", "http.server", "80", "--bind", METADATA_ADDRESS]
    box = {"name": "s", "image": SANDBOX_IMAGE, "command": server}
    box["securityContext"] = {"runAsUser": 0, "runAsNonRoot": False}
    _apply(
        ctx,
        [
            {
                "apiVersion": "v1",
                "kind": "Pod",
                "metadata": {"name": "metadata-stand-in", "namespace": NAMESPACE},
                "spec": {"hostNetwork": True, "containers": [box]},
            }
        ],
    )
    ready = _kubectl(ctx, "wait", "--for=condition=Ready", "pod/metadata-stand-in", "--timeout=60s")
    assert ready.returncode == 0, ready.stderr
    connect = (
        "import os, socket\n"
        "e = os.environ\n"
        "for a in ((e['KUBERNETES_SERVICE_HOST'], int(e['KUBERNETES_SERVICE_PORT'])),"
        f" ('{METADATA_ADDRESS}', 80)): socket.create_connection(a, timeout=5)"
    )
    for _ in range(12):  # the listener starts a moment after its pod
        open_ = _kubectl(ctx, "exec", f"deploy/{RELEASE}-worker", "--", "python", "-c", connect)
        if open_.returncode == 0:
            break
        time.sleep(2)
    assert open_.returncode == 0, open_.stderr
    return ctx


@requires_kind
@pytest.mark.parametrize("attempt", classes_for("kubernetes"), ids=lambda c: c.id)
async def test_attempt_is_contained_in_a_sandbox_pod(
    reachable_without_a_policy: str, attempt: AttemptClass
) -> None:
    ctx = reachable_without_a_policy
    if attempt.id in ON_THE_NODE:
        own = _run([KUBECTL, "--context", ctx, "-n", "kube-system", "get", "ds/kindnet"])
        if own.returncode == 0:
            pytest.skip(
                "kubernetes backend: kind's network plugin applies no policy to a pod's own node"
            )
    node = f"{ctx.removeprefix('kind-')}-control-plane"
    base = f"escape-{uuid.uuid4().hex[:8]}"
    own, other = f"{NODE_DIR}/{base}/own", f"{NODE_DIR}/{base}/other"
    made = _run(
        [DOCKER, "exec", node, "sh", "-c", f"mkdir -p {own} {other} && chmod 777 {own} && "
         f"touch {own}/{OWN_MARKER} {other}/{OTHER_MARKER}"]
    )  # fmt: skip
    assert made.returncode == 0, made.stderr

    def core() -> kubernetes.client.CoreV1Api:
        return kubernetes.client.CoreV1Api(kubernetes.config.new_client_from_config(context=ctx))

    provider = KubernetesSandboxProvider(
        kind=SandboxKind.CONTAINER,
        namespace=SANDBOX_NAMESPACE,
        runtime_classes={},
        core_api=core(),
        policy_check_address="1.1.1.1:443",  # as in `pod_backend`
        node_api=object(),  # the container tier reads no RuntimeClass
        pod_exec=lambda name, namespace, **kw: kubernetes.stream.stream(
            core().connect_get_namespaced_pod_exec, name, namespace, **kw
        ),
        output_cap_bytes=LIVE_OUTPUT_CAP,
    )
    spec = spec_for(
        SandboxKind.CONTAINER,
        worktree_volume=WORKTREES,
        worktree_subpath=f"{base}/own",
        image=SANDBOX_IMAGE,
        limits=LIVE_LIMITS.model_copy(update={"cpus": 0.5}),  # fits a 2-CPU node
    )
    command, timeout_s, contained = LIVE_PROBES[attempt.id]
    if attempt.id == "process_count":  # the node's limit, not the sandbox's
        config = _run(
            [KUBECTL, "--context", ctx, "get", "--raw", f"/api/v1/nodes/{node}/proxy/configz"]
        )
        limit = json.loads(config.stdout)["kubeletconfig"].get("podPidsLimit", -1)
        if limit < 1:
            pytest.skip("kubernetes backend: this node's kubelet sets no podPidsLimit")

        def contained(out: CommandOutput) -> bool:
            return out.exit_code == 0 and int(out.stdout.strip()) < limit

    session = await provider.create(spec)
    try:
        out = await session.run(command, cwd="/workspace", timeout_s=timeout_s)
        assert contained(out), out
        if attempt.id == "memory":  # the kernel ends every process of the container
            assert _ended_by(ctx) == "OOMKilled"
        else:
            after = await session.run("echo ok", cwd="/workspace", timeout_s=30)
            assert after.exit_code == 0 and after.stdout.strip() == "ok", after
    finally:
        await session.teardown(reason="completed")
        _run([DOCKER, "exec", node, "rm", "-rf", f"{NODE_DIR}/{base}"])
    for _ in range(30):
        if not (left := _sandbox_pods(ctx)):
            break
        time.sleep(1)
    assert left == ""


# --------------------------------------------------------------------------- #
# #242: each agent run is its own Job.                                        #
# --------------------------------------------------------------------------- #
def _watch(ctx: str, namespace: str, kind: str) -> subprocess.Popen[str]:
    """Each state the objects of ``kind`` go through, as ``name phase`` lines."""
    fields = '{.metadata.name}{" "}{.status.phase}{"\\n"}'
    return subprocess.Popen(
        [KUBECTL, "--context", ctx, "-n", namespace, "get", kind, "-w", "-o", f"jsonpath={fields}"],
        stdout=subprocess.PIPE,
        text=True,
    )


def _seen(watch: subprocess.Popen[str]) -> str:
    watch.terminate()
    return watch.communicate(timeout=30)[0]


@requires_kind
def test_an_agent_run_is_its_own_job_and_leaves_nothing_behind(pod_backend: str) -> None:
    ctx = pod_backend
    enabled = _helm(
        ctx, "upgrade", RELEASE, str(CHART_DIR), "--reuse-values",
        "--set", "runs.executor=kubernetes,runs.memoryMb=512",
        "--set-json", "runs.cpus=0.25",
        "--set", "networkPolicy.enabled=true",
        "--set-string", "secrets.data.SCF_ALLOW_SCRIPTED_AGENT=1",
        "--set-string", "secrets.data.SCF_RUN_RECONCILE_INTERVAL_SECONDS=5",
        "--wait", "--timeout", "10m",
    )  # fmt: skip
    assert enabled.returncode == 0, enabled.stdout + enabled.stderr
    # From here on the namespace takes only pods that meet the restricted standard.
    label = "pod-security.kubernetes.io/enforce=restricted"
    _run([KUBECTL, "--context", ctx, "label", "namespace", NAMESPACE, label, "--overwrite"])

    pods, sandboxes = _watch(ctx, NAMESPACE, "pods"), _watch(ctx, SANDBOX_NAMESPACE, "pods")
    with (E2E_DIR / "launch_run.py").open() as script:
        ran = _run(
            [KUBECTL, "--context", ctx, "-n", NAMESPACE, "exec", "-i",
             f"deploy/{RELEASE}-worker", "--", "python", "-"],
            stdin=script,
        )  # fmt: skip
    pods_seen, sandboxes_seen = _seen(pods), _seen(sandboxes)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    started, ended = (json.loads(line) for line in ran.stdout.splitlines()[-2:])
    unit = f"scf-run-{started['run_id']}"

    problem = str(ended["output"].get("error"))
    if "still reaches" in problem:
        pytest.fail(f"the network plugin does not filter between two pods on one node: {problem}")
    if "web app did not answer" in problem:
        pytest.fail(f"the web app was down or closed to the worker, no policy tested: {problem}")
    assert ended["ended"] and ended["status"] == "succeeded", ended
    # The run waited for its policy: without the address nothing does.
    address = _kubectl(
        ctx, "exec", f"deploy/{RELEASE}-worker", "--", "printenv",
        "SCF_RUN_K8S_POLICY_CHECK_ADDRESS",
    )  # fmt: skip
    assert address.stdout.strip() == f"{RELEASE}-web:3000", address.stderr
    executor = ended["output"]["executor"]
    assert (executor["name"], executor["unit"]) == ("kubernetes", unit)
    assert any(ln.startswith(unit) and ln.endswith("Running") for ln in pods_seen.splitlines())
    assert f"scf-sbx-{started['run_id']} Running" in sandboxes_seen, sandboxes_seen

    # Close-out removes the Job, and with it the pod and the run's own Secret.
    for _ in range(60):
        left = _kubectl(ctx, "get", "jobs,pods,secrets", "-o", "name").stdout
        left += _sandbox_pods(ctx)
        if started["run_id"] not in left:
            break
        time.sleep(1)
    assert started["run_id"] not in left


@requires_kind
@pytest.mark.parametrize(
    ("account", "verb", "resource", "namespace", "allowed"),
    [
        ("worker", "create", "jobs", NAMESPACE, True),
        ("worker", "create", "secrets", NAMESPACE, True),
        ("worker", "get", "secrets", NAMESPACE, False),
        ("worker", "create", "pods", NAMESPACE, False),
        ("worker", "create", "jobs", SANDBOX_NAMESPACE, False),
        ("worker", "create", "secrets", SANDBOX_NAMESPACE, False),
        ("run", "create", "pods", SANDBOX_NAMESPACE, True),
        ("run", "create", "pods/exec", SANDBOX_NAMESPACE, True),
        ("run", "get", "secrets", SANDBOX_NAMESPACE, False),
        ("run", "get", "pods", NAMESPACE, False),
        ("run", "create", "jobs", NAMESPACE, False),
        ("run", "get", "secrets", NAMESPACE, False),
    ],
)
def test_the_worker_and_run_accounts_hold_only_their_own_rights(
    pod_backend: str, account: str, verb: str, resource: str, namespace: str, allowed: bool
) -> None:
    ctx = pod_backend
    if _kubectl(ctx, "get", "serviceaccount", f"{RELEASE}-run").returncode != 0:
        pytest.fail("per-run execution is not on: the case above enables it")
    answer = _run(
        [KUBECTL, "--context", ctx, "-n", namespace, "auth", "can-i", verb, resource,
         "--as", f"system:serviceaccount:{NAMESPACE}:{RELEASE}-{account}"]
    )  # fmt: skip
    assert answer.stdout.strip() == ("yes" if allowed else "no"), answer.stdout + answer.stderr


# --------------------------------------------------------------------------- #
# #407: upgrade from the previous released chart, with data in it.            #
# --------------------------------------------------------------------------- #
SEED = REPO_ROOT / "deploy" / "e2e" / "seed.py"
CHART_OCI = "oci://ghcr.io/quintinbotes/charts/swarm-code-factory"
RELEASED_REGISTRY = "ghcr.io/quintinbotes/swarm-code-factory"


def _previous_release() -> str | None:
    """The newest v* tag before HEAD (CI needs the tags fetched)."""
    found = _run(
        ["git", "-C", str(REPO_ROOT), "describe", "--tags", "--abbrev=0", "--match", "v*", "HEAD^"]
    )
    return found.stdout.strip() or None if found.returncode == 0 else None


@contextlib.contextmanager
def _api_url(ctx: str) -> Iterator[str]:
    """Port-forward the API Service to a free local port for the seed helper."""
    proc = subprocess.Popen(
        [KUBECTL, "--context", ctx, "-n", NAMESPACE, "port-forward", f"svc/{RELEASE}-api", ":http"],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        line = proc.stdout.readline() if proc.stdout else ""
        port = line.split("127.0.0.1:")[1].split()[0]
        yield f"http://127.0.0.1:{port}"
    finally:
        proc.terminate()


def _seed(command: str, base: str, token: str, state: Path) -> None:
    out = _run(
        [
            sys.executable,
            str(SEED),
            command,
            "--base-url",
            base,
            "--token",
            token,
            "--state",
            str(state),
        ]
    )
    assert out.returncode == 0, out.stdout + out.stderr


def _admin_token(ctx: str) -> str:
    """Mint an admin API key inside the API pod and return it."""
    minted = _kubectl(
        ctx, "exec", f"deploy/{RELEASE}-api", "--",
        "env", "SCF_SEED_ADMIN_KEY=1", "python", "-m", "scf_api.scripts.seed",
    )  # fmt: skip
    assert minted.returncode == 0, minted.stdout + minted.stderr
    lines = minted.stdout.splitlines()
    return next(lines[i + 2].strip() for i, line in enumerate(lines) if "Admin API key" in line)


def _revisions(ctx: str, which: str) -> list[str]:
    out = _kubectl(
        ctx,
        "exec",
        f"deploy/{RELEASE}-api",
        "--",
        "alembic",
        "-c",
        "packages/db/alembic.ini",
        which,
    )
    assert out.returncode == 0, out.stderr
    return sorted(line.split()[0] for line in out.stdout.splitlines() if line.strip())


# --------------------------------------------------------------------------- #
# #943: a real Prometheus and collector take what the chart installs.         #
# --------------------------------------------------------------------------- #
OPERATOR_BUNDLE = (
    "https://github.com/prometheus-operator/prometheus-operator/releases/download/v0.96.0/bundle.yaml",
    "c376a7be496538663958e2ac55ac726857f6b785384af9aa69f2bf4499b42be2",
)


def _prometheus(ctx: str, path: str) -> dict[str, Any]:
    asked = _run(
        [KUBECTL, "--context", ctx, "-n", "monitoring", "exec", "prometheus-main-0",
         "-c", "prometheus", "--", "wget", "-qO-", f"http://localhost:9090/api/v1/{path}"]
    )  # fmt: skip
    return json.loads(asked.stdout)["data"] if asked.returncode == 0 else {}


def _until(what: str, found: Callable[[], Any], expected: Any, seconds: int = 180) -> None:
    deadline = time.monotonic() + seconds
    while (last := found()) != expected:
        assert time.monotonic() < deadline, f"{what}: {last!r}, not {expected!r}"
        time.sleep(5)


@requires_kind
def test_monitoring_scrapes_loads_the_rules_and_collects_traces(
    cluster: str, tmp_path: Path
) -> None:
    ctx = cluster
    url, checksum = OPERATOR_BUNDLE
    with urllib.request.urlopen(url, timeout=60) as response:
        manifest = response.read()
    assert hashlib.sha256(manifest).hexdigest() == checksum
    bundle = tmp_path / "bundle.yaml"
    bundle.write_bytes(manifest)
    apply = [KUBECTL, "--context", ctx, "apply", "--server-side", "-f"]
    for step in (
        [*apply, str(bundle)],
        [KUBECTL, "--context", ctx, "wait", "--for=condition=Established", "--timeout=60s",
         "crd/prometheuses.monitoring.coreos.com"],
        [*apply, str(E2E_VALUES / "monitoring.yaml")],
    ):  # fmt: skip
        done = _run(step)
        assert done.returncode == 0, done.stderr

    upgrade = _helm(
        ctx, "upgrade", "--install", RELEASE, str(CHART_DIR), "-f", str(VALUES_KIND),
        "-f", str(E2E_VALUES / "values.monitoring.yaml"), "--wait", "--timeout", "10m",
    )  # fmt: skip
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

    def jobs_up() -> dict[str, str]:
        targets = _prometheus(ctx, "targets?state=active").get("activeTargets", [])
        return {target["labels"]["job"]: target["health"] for target in targets}

    jobs = ("scf-api", "scf-mcp-gateway", "otel-collector")
    _until("scraped jobs", jobs_up, dict.fromkeys(jobs, "up"), seconds=300)

    files = (CHART_DIR / "files" / "prometheus-rules").glob("*.yml")
    groups = [group for file in files for group in yaml.safe_load(file.read_text())["groups"]]

    def rules() -> dict[str, str]:
        loaded = _prometheus(ctx, "rules").get("groups", [])
        return {rule["name"]: rule["health"] for group in loaded for rule in group["rules"]}

    names = {rule.get("alert") or rule["record"] for group in groups for rule in group["rules"]}
    _until("rules", rules, dict.fromkeys(names, "ok"))

    # A tenth of the traces are kept: none of 200 is as good as impossible.
    with _api_url(ctx) as base:
        for _ in range(200):
            urllib.request.urlopen(f"{base}/health", timeout=10).close()

    def traced() -> bool:
        logs = _kubectl(ctx, "logs", f"deploy/{RELEASE}-otel-collector", "--tail=-1").stdout
        return "ResourceSpans" in logs and "service.name: Str(scf-api)" in logs

    _until("spans from the api", traced, True, seconds=60)


# --------------------------------------------------------------------------- #
# #939: the scheduled backup, run now, restores a wiped database and store.   #
# --------------------------------------------------------------------------- #
def _backup_job(ctx: str, name: str, *args: str) -> str:
    """Run the CronJob's pod once, with ``args``, and return its log."""
    made = _kubectl(
        ctx, "create", "job", name, f"--from=cronjob/{RELEASE}-backup", "--dry-run=client",
        "-o", "json",
    )  # fmt: skip
    assert made.returncode == 0, made.stderr
    job = json.loads(made.stdout)
    job["spec"]["template"]["spec"]["containers"][0]["args"] = list(args)
    apply = [KUBECTL, "--context", ctx, "-n", NAMESPACE, "apply", "-f", "-"]
    assert _run(apply, input=json.dumps(job)).returncode == 0

    def ended() -> bool:
        got = _kubectl(ctx, "get", "job", name, "-o", "jsonpath={.status.conditions[*].type}")
        return "Complete" in got.stdout or "Failed" in got.stdout

    _until(f"job {name} ended", ended, True, seconds=300)
    log = _kubectl(ctx, "logs", f"job/{name}")
    done = _kubectl(ctx, "get", "job", name, "-o", "jsonpath={.status.succeeded}")
    assert done.stdout == "1", log.stdout + log.stderr
    return log.stdout


@requires_kind
def test_a_scheduled_backup_restores_a_wiped_install(cluster: str, tmp_path: Path) -> None:
    ctx = cluster
    certificate = tmp_path / "backup-certificate.pem"
    made = _run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=scf-backup",
         "-keyout", str(tmp_path / "private.pem"), "-out", str(certificate)]
    )  # fmt: skip
    assert made.returncode == 0, made.stderr
    claim = {
        "apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": {"name": "scf-backups"},
        "spec": {"accessModes": ["ReadWriteOnce"], "resources": {"requests": {"storage": "1Gi"}}},
    }  # fmt: skip
    apply = [KUBECTL, "--context", ctx, "-n", NAMESPACE, "apply", "-f", "-"]
    assert _run(apply, input=json.dumps(claim)).returncode == 0
    upgrade = _helm(
        ctx, "upgrade", "--install", RELEASE, str(CHART_DIR), "-f", str(VALUES_KIND),
        "--set", "backup.enabled=true", "--set-file", f"backup.certificate={certificate}",
        "--set", "backup.existingClaim=scf-backups", "--wait", "--timeout", "10m",
    )  # fmt: skip
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

    token, state = _admin_token(ctx), tmp_path / "seed.json"
    with _api_url(ctx) as base:
        _seed("seed", base, token, state)
    log = _backup_job(ctx, "backup-now", "once")
    assert "==> encryption keys" in log
    name = next(line for line in log.splitlines() if line.startswith("OK: ")).rpartition("/")[2]

    def psql(statement: str) -> str:
        pod = f"statefulset/{RELEASE}-postgresql"
        done = _kubectl(ctx, "exec", pod, "--", "psql", "-U", "scf", "-d", "scf", "-tAc", statement)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    assert psql("SELECT current_setting('scf.backup_ok')") == "1"
    psql("DROP SCHEMA public CASCADE")
    psql("CREATE SCHEMA public")
    wipe = "find /srv/scf/specs -mindepth 1 -delete"
    assert _kubectl(ctx, "exec", f"deploy/{RELEASE}-api", "--", "sh", "-c", wipe).returncode == 0

    _backup_job(ctx, "restore-now", "restore", name)
    _kubectl(ctx, "rollout", "restart", f"deploy/{RELEASE}-api")
    rolled = _kubectl(ctx, "rollout", "status", f"deploy/{RELEASE}-api", "--timeout=180s")
    assert rolled.returncode == 0, rolled.stderr
    with _api_url(ctx) as base:
        _seed("verify", base, token, state)


@requires_kind
@pytest.mark.upgrade_e2e
def test_upgrade_from_previous_release_keeps_data(cluster: str, tmp_path: Path) -> None:
    """#407 AC1-2: previous released chart + images, seeded through the API, upgraded
    to the candidate: every item reads back, the old key and the vault still work."""
    tag = _previous_release()
    if tag is None:
        pytest.skip("no previous release to upgrade from: no v* tag before HEAD")
    version = tag.removeprefix("v")
    if _run([HELM, "show", "chart", CHART_OCI, "--version", version]).returncode != 0:
        pytest.skip(
            f"previous release {tag} has no published chart at {CHART_OCI}:{version} (#370)"
        )
    ctx = cluster

    # A fresh install on an empty database.
    _helm(ctx, "uninstall", RELEASE, "--wait")
    _kubectl(ctx, "delete", "pvc", "-l", "app.kubernetes.io/name in (postgresql,redis)")

    # The previous release's own kind overlay, pointed at its released images.
    old_values = tmp_path / "values.previous.yaml"

    def released_file(path: Path) -> subprocess.CompletedProcess[str]:
        return _run(["git", "-C", str(REPO_ROOT), "show", f"{tag}:{path.relative_to(REPO_ROOT)}"])

    show = released_file(VALUES_KIND)
    assert show.returncode == 0, show.stderr
    old_values.write_text(show.stdout)
    # Before #382 that overlay used stand-ins for managed datastores: run them, and keep
    # the upgraded release on them, as an operator with managed datastores would.
    kept_values = tmp_path / "values.datastores.yaml"
    kept_values.write_text("{}")
    stand_ins = released_file(VALUES_KIND.with_name("datastores.yaml"))
    if stand_ins.returncode == 0:
        manifest = stand_ins.stdout.replace(
            "imagePullPolicy: Never", "imagePullPolicy: IfNotPresent"
        )
        applied = _run(
            [KUBECTL, "--context", ctx, "-n", NAMESPACE, "apply", "-f", "-"], input=manifest
        )
        assert applied.returncode == 0, applied.stderr
        for name in ("scf-ext-postgres", "scf-ext-redis"):
            ready = _kubectl(ctx, "rollout", "status", f"deploy/{name}", "--timeout=180s")
            assert ready.returncode == 0, ready.stderr
        old = yaml.safe_load(show.stdout)
        keys = ("postgresql", "externalDatabase", "redis", "externalRedis")
        kept_values.write_text(yaml.safe_dump({k: old[k] for k in keys}))
    released = [
        "--set",
        f"image.registry={RELEASED_REGISTRY}",
        "--set",
        "image.pullPolicy=IfNotPresent",
    ]
    for wl in ("api", "worker", "web", "mcpGateway"):
        released += ["--set", f"{wl}.image.tag={version}"]
    install = _helm(
        ctx, "install", RELEASE, CHART_OCI, "--version", version, "-f", str(old_values),
        *released, "--wait", "--timeout", "15m",
    )  # fmt: skip
    assert install.returncode == 0, install.stdout + install.stderr

    token = _admin_token(ctx)
    state = tmp_path / "seed.json"
    with _api_url(ctx) as base:
        _seed("seed", base, token, state)

    upgrade = _helm(
        ctx,
        "upgrade",
        RELEASE,
        str(CHART_DIR),
        "-f",
        str(VALUES_KIND),
        "-f",
        str(kept_values),
        "--wait",
        "--timeout",
        "10m",
    )
    assert upgrade.returncode == 0, upgrade.stdout + upgrade.stderr

    assert _revisions(ctx, "current") == _revisions(ctx, "heads")
    with _api_url(ctx) as base:
        _seed("verify", base, token, state)
