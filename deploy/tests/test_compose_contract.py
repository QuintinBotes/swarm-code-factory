"""F19 compose/network hardening contract tests (AC15, AC17).

These assert the structural guarantees of the sandbox additions to
``deploy/docker-compose.yml`` (no parsing of a live daemon): the worker never
mounts the raw Docker socket, the socket-proxy is the sole socket holder and
exposes only the minimal verbs, the sandbox networks are ``internal: true``, the
egress proxy is hardened, and ``preflight.sh`` gates Docker Engine < 26.1.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import textwrap
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

DEPLOY = Path(__file__).resolve().parent.parent
COMPOSE = DEPLOY / "docker-compose.yml"
PREFLIGHT = DEPLOY / "scripts" / "preflight.sh"


def _compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _service(name: str) -> dict:
    return _compose()["services"][name]


def _volume_mounts(service: dict) -> list[str]:
    return [v if isinstance(v, str) else v.get("source", "") for v in service.get("volumes", [])]


def test_worker_has_no_docker_socket() -> None:
    """AC15 — the worker never mounts the raw Docker socket."""
    worker = _service("worker")
    for mount in _volume_mounts(worker):
        assert "docker.sock" not in mount


def test_worker_uses_socket_proxy() -> None:
    """AC15 — worker reaches the daemon via the proxy on the control network."""
    for name in ("worker", "temporal-worker"):
        worker = _service(name)
        assert worker["environment"]["DOCKER_HOST"] == "tcp://docker-proxy:2375", name
        assert worker["environment"]["FORGE_SANDBOX_DOCKER_HOST"] == "tcp://docker-proxy:2375"
        assert "sandbox_ctl" in worker["networks"], name
        assert "docker-proxy" in worker["depends_on"], name


def test_workers_default_to_the_container_tier() -> None:
    """#184 — with shipped defaults every agent command runs in the container tier."""
    for name in ("worker", "temporal-worker"):
        env = _service(name)["environment"]
        assert env["FORGE_ENVIRONMENT"] == "production", name
        assert env["FORGE_SANDBOX_KIND"] == "${FORGE_SANDBOX_KIND:-container}", name


def test_docker_proxy_is_sole_socket_holder_and_readonly() -> None:
    """AC15 — only docker-proxy mounts the socket, read-only (besides autoheal)."""
    compose = _compose()
    socket_holders = {}
    for name, svc in compose["services"].items():
        for v in svc.get("volumes", []) or []:
            target = v if isinstance(v, str) else f"{v.get('source')}:{v.get('target')}"
            if "docker.sock" in target:
                socket_holders[name] = target
    # docker-proxy mounts it read-only; autoheal is F14's pre-existing exception.
    assert "docker-proxy" in socket_holders
    assert socket_holders["docker-proxy"].endswith(":ro")
    assert set(socket_holders) <= {"docker-proxy", "autoheal"}


def test_docker_proxy_minimal_verbs() -> None:
    """AC15 — proxy enables only CONTAINERS/IMAGES/POST/EXEC/INFO; rest denied."""
    env = _service("docker-proxy")["environment"]
    for verb in ("CONTAINERS", "IMAGES", "POST", "EXEC", "INFO"):
        assert env[verb] == "1", f"{verb} must be enabled"
    for denied in ("NETWORKS", "VOLUMES", "SWARM", "SERVICES", "SECRETS", "BUILD"):
        assert env[denied] == "0", f"{denied} must be denied"


def test_sandbox_networks_internal() -> None:
    """AC17 — both sandbox networks are internal (no internet route)."""
    networks = _compose()["networks"]
    assert networks["sandbox_ctl"]["internal"] is True
    assert networks["sandbox_egress"]["internal"] is True


def test_sandbox_proxy_hardened() -> None:
    """AC17 — egress proxy: no published ports, autoheal label, capped logs, limits."""
    proxy = _service("sandbox-proxy")
    assert "ports" not in proxy, "sandbox-proxy must not publish ports"
    assert "autoheal=true" in proxy["labels"]
    assert proxy["logging"]["options"]["max-size"] == "100m"
    assert "limits" in proxy["deploy"]["resources"]
    assert "sandbox_egress" in proxy["networks"]


def test_docker_proxy_hardened() -> None:
    """AC17 — socket-proxy: no published ports, healthcheck, capped logs, limits."""
    proxy = _service("docker-proxy")
    assert "ports" not in proxy
    assert "healthcheck" in proxy
    assert proxy["logging"]["options"]["max-file"] == "5"
    assert "limits" in proxy["deploy"]["resources"]


def test_worktree_volume_declared_and_mounted() -> None:
    """The worktree named volume exists and the worker mounts it."""
    compose = _compose()
    assert "forge_repos" in compose["volumes"]
    assert any("forge_repos" in m for m in _volume_mounts(_service("worker")))


def test_worktree_volume_has_the_name_the_workers_pass_to_the_daemon() -> None:
    """A sandbox mounts the volume by name; Compose would otherwise prefix the project."""
    name = _compose()["volumes"]["forge_repos"]["name"]
    for service in ("worker", "temporal-worker"):
        assert _service(service)["environment"]["FORGE_SANDBOX_WORKTREE_VOLUME"] == name, service


def test_run_checkouts_and_mirrors_live_on_the_worktree_volume() -> None:
    """#237: a container sandbox can mount a run's checkout only from that volume."""
    for name in ("worker", "temporal-worker"):
        service = _service(name)
        [mount] = [v for v in service["volumes"] if v.startswith("forge_repos:")]
        target = mount.split(":")[1]
        env = service["environment"]
        assert env["FORGE_SANDBOX_WORKTREE_ROOT"] == target
        assert env["FORGE_REPO_MIRRORS_DIR"].startswith(f"{target}/")


def test_preflight_engine_version_gate() -> None:
    """AC17 — preflight.sh enforces Docker Engine >= 26.1."""
    text = PREFLIGHT.read_text(encoding="utf-8")
    assert "MIN_ENGINE_MAJOR=26" in text
    assert "MIN_ENGINE_MINOR=1" in text
    assert "Server.Version" in text


def _run_preflight_with_stub_docker(tmp_path: Path, reported_version: str) -> int:
    """Run preflight.sh with a stub ``docker`` on PATH reporting ``reported_version``."""
    bindir = tmp_path / "bin"
    bindir.mkdir()
    stub = bindir / "docker"
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            # stub docker: only `docker version --format ...` is exercised.
            echo "{reported_version}"
            """
        )
    )
    stub.chmod(0o755)
    env = dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")
    proc = subprocess.run(["bash", str(PREFLIGHT)], env=env, capture_output=True, text=True)
    return proc.returncode


# --------------------------------------------------------------------------- #
# F25 — Temporal services (AC18); on by default since #377                     #
# --------------------------------------------------------------------------- #

_TEMPORAL_SERVICES = ("temporal", "temporal-ui", "temporal-worker")
#: One-shot admin-tools steps around the server (#377).
_TEMPORAL_STEPS = ("temporal-schema", "temporal-namespace")
TEMPORAL_DIR = DEPLOY / "temporal"


def test_the_engine_starts_without_a_profile_and_only_the_ui_is_opt_in() -> None:
    """#377 — `docker compose up` runs the durable engine; the Web UI stays opt-in."""
    for name in ("temporal", "temporal-worker", *_TEMPORAL_STEPS):
        assert "profiles" not in _service(name), f"{name} still needs a profile flag"
    assert _service("temporal-ui")["profiles"] == ["temporal"]


def test_the_engine_runs_on_supported_digest_pinned_images() -> None:
    """#377 — temporalio/server plus admin-tools steps; no deprecated auto-setup."""
    assert _service("temporal")["image"].startswith("temporalio/server:")
    for name in _TEMPORAL_STEPS:
        assert _service(name)["image"].startswith("temporalio/admin-tools:")
    for name in ("temporal", *_TEMPORAL_STEPS):
        assert re.search(r"@sha256:[0-9a-f]{64}$", _service(name)["image"]), name
    for path in DEPLOY.rglob("*"):
        if path.is_file() and path.suffix in {".yml", ".yaml", ".json", ".sh", ""}:
            assert "auto-setup" not in path.read_text(encoding="utf-8", errors="ignore"), path


def test_the_schema_step_runs_before_the_server_and_the_namespace_before_the_workers() -> None:
    """#377 — schemas are created or updated in the stack's Postgres before the server
    starts; the namespace is registered once it answers, before SCF uses it."""
    schema = _service("temporal-schema")
    assert schema["depends_on"]["db"]["condition"] == "service_healthy"
    assert schema["environment"]["POSTGRES_SEEDS"] == "db"
    assert _service("temporal")["depends_on"] == {
        "temporal-schema": {"condition": "service_completed_successfully"}
    }
    namespace = _service("temporal-namespace")
    assert namespace["depends_on"]["temporal"]["condition"] == "service_healthy"
    assert (
        namespace["environment"]["TEMPORAL_NAMESPACE"]
        == (_service("temporal-worker")["environment"]["TEMPORAL_NAMESPACE"])
    )
    assert _service("temporal-worker")["depends_on"]["temporal-namespace"] == {
        "condition": "service_completed_successfully"
    }
    script = (TEMPORAL_DIR / "setup-schema.sh").read_text(encoding="utf-8")
    for db, dir_ in (("temporal", "temporal"), ("temporal_visibility", "visibility")):
        assert f"{db}:{dir_}" in script
    assert "update-schema" in script


def test_the_server_keeps_the_existing_cluster_settings() -> None:
    """#377 — the shard count is fixed at cluster creation, so it stays 4, and the
    server reads the dynamic config mounted from deploy/."""
    env = _service("temporal")["environment"]
    assert env["NUM_HISTORY_SHARDS"] == "4"
    assert (env["DBNAME"], env["VISIBILITY_DBNAME"]) == ("temporal", "temporal_visibility")
    assert env["DYNAMIC_CONFIG_FILE_PATH"] == "/etc/forge/temporal/dynamicconfig.yaml"
    assert "./temporal:/etc/forge/temporal:ro" in _service("temporal")["volumes"]
    assert (TEMPORAL_DIR / "dynamicconfig.yaml").is_file()


def test_temporal_services_publish_no_host_ports() -> None:
    """AC18 — none of the Temporal services publish host ports (UI via Caddy)."""
    for name in _TEMPORAL_SERVICES:
        assert "ports" not in _service(name), f"{name} must not publish ports"


def test_temporal_services_inherit_hardening_matrix() -> None:
    """AC18 — digest/tag-pinned image, capped logs, resource limits, autoheal."""
    for name in _TEMPORAL_SERVICES:
        svc = _service(name)
        assert svc["logging"]["options"]["max-size"] == "100m"
        assert svc["logging"]["options"]["max-file"] == "5"
        assert "limits" in svc["deploy"]["resources"]
        assert "autoheal=true" in svc["labels"]


def test_temporal_services_on_internal_networks_only() -> None:
    """AC18 — Temporal reaches Postgres over the internal `data` network; the
    server/worker never sit on `edge`; only the UI is bridged to `edge` (Caddy)."""
    assert "data" in _service("temporal")["networks"]
    assert "edge" not in _service("temporal")["networks"]
    assert "edge" not in _service("temporal-worker")["networks"]
    # The Web UI is fronted by Caddy, so it is the only one on `edge`.
    assert "edge" in _service("temporal-ui")["networks"]


def test_temporal_services_have_healthchecks() -> None:
    for name in _TEMPORAL_SERVICES:
        assert "healthcheck" in _service(name), f"{name} missing healthcheck"


def test_temporal_worker_runs_temporal_entrypoint() -> None:
    """AC18 — temporal-worker runs the F25 entrypoint with the temporal backend."""
    worker = _service("temporal-worker")
    assert worker["command"] == ["python", "-m", "scf_worker.temporal_main"]
    assert worker["environment"]["WORKFLOW_ENGINE_BACKEND"] == "temporal"


def test_temporal_worker_has_the_master_key_the_api_has() -> None:
    """#175: the worker signs pull-request attestations with the stored key, which is
    encrypted under FORGE_SECRET_KEY."""
    worker = _service("temporal-worker")["environment"]
    api = _service("api")["environment"]
    assert worker["FORGE_SECRET_KEY"] == api["FORGE_SECRET_KEY"]


def test_the_api_and_celery_worker_see_the_engine_the_temporal_worker_runs() -> None:
    """#277: outside development a repository run without the durable engine is
    refused, so the API and the Celery worker must be able to select it from .env,
    with the same Temporal settings as the Temporal worker."""
    temporal = _service("temporal-worker")["environment"]
    for name in ("api", "worker"):
        env = _service(name)["environment"]
        assert env["WORKFLOW_ENGINE_BACKEND"] == "${WORKFLOW_ENGINE_BACKEND:-temporal}"
        for key in ("TEMPORAL_HOST", "TEMPORAL_NAMESPACE", "TEMPORAL_TASK_QUEUE"):
            assert env[key] == temporal[key], f"{name} {key}"
        assert env["TEMPORAL_CODEC_KEY"] == temporal["TEMPORAL_CODEC_KEY"]


def test_caddy_exposes_admin_gated_temporal_route() -> None:
    """AC18 — the Temporal Web UI is reachable only via Caddy's gated /_temporal."""
    caddy = (DEPLOY / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "/_temporal" in caddy
    assert "basic_auth" in caddy
    assert "temporal-ui:8080" in caddy


# --------------------------------------------------------------------------- #
# Task 24 — edge routing parity (mcp-gateway reachability + websocket routes)  #
# --------------------------------------------------------------------------- #


def test_mcp_gateway_on_edge_network_with_proxy() -> None:
    """The edge proxy can reach mcp-gateway for /mcp/*.

    Caddy (and the drop-in nginx alternative) sit only on `edge` and route
    /mcp/* -> mcp-gateway:8001. If mcp-gateway is not also on `edge`, proxy and
    gateway share no network and the route resolves nowhere (502). The mcp +
    backend memberships (in-cluster api/worker paths) must be preserved.
    """
    mcp = _service("mcp-gateway")
    caddy = _service("caddy")
    assert "edge" in caddy["networks"], "caddy edge proxy must be on `edge`"
    assert "edge" in mcp["networks"], "mcp-gateway must share `edge` with the proxy"
    # Existing in-cluster networks preserved (not clobbered by the edge add).
    assert "mcp" in mcp["networks"]
    assert "backend" in mcp["networks"]


def _caddy_block(caddy: str, header: str) -> str:
    """Return the text span of a Caddyfile block, from ``header`` (e.g.
    ``"handle /ws {"``) through its matching closing brace.

    ``api:8000`` (unlike ``temporal-ui:8080`` in the sibling test above) appears
    as the upstream of several unrelated blocks in this file (``/api/*``,
    ``/public/*``, the webhook routes, ...), so a bare file-wide substring check
    would pass even if these specific blocks proxied somewhere else entirely.
    Scoping the assertion to the block's own text span keeps it meaningful.
    """
    start = caddy.index(header)
    depth = 0
    for i in range(start, len(caddy)):
        if caddy[i] == "{":
            depth += 1
        elif caddy[i] == "}":
            depth -= 1
            if depth == 0:
                return caddy[start : i + 1]
    raise AssertionError(f"unterminated block for {header!r}")


def test_caddy_routes_realtime_websockets() -> None:
    """The realtime board (/ws) and spec co-editing (/ws/spec/*) sockets mount at
    the API app root (no /api prefix); the client opens a bare same-origin /ws,
    so Caddy must route both to the API or they fall through to the web catch-all.
    """
    caddy = (DEPLOY / "caddy" / "Caddyfile").read_text(encoding="utf-8")
    assert "handle /ws {" in caddy, "missing bare /ws board-push route"
    assert "handle /ws/spec/* {" in caddy, "missing /ws/spec/* co-editing route"
    assert "api:8000" in _caddy_block(caddy, "handle /ws {"), "/ws must proxy to api:8000"
    assert "api:8000" in _caddy_block(caddy, "handle /ws/spec/* {"), (
        "/ws/spec/* must proxy to api:8000"
    )


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_preflight_rejects_old_engine(tmp_path: Path) -> None:
    """AC17 — preflight.sh fails on Docker Engine < 26.1 (stubbed version)."""
    assert _run_preflight_with_stub_docker(tmp_path, "25.0.4") != 0


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_preflight_accepts_new_engine(tmp_path: Path) -> None:
    assert _run_preflight_with_stub_docker(tmp_path, "26.1.4") == 0


# --------------------------------------------------------------------------- #
# F34 — kernel-boundary sandbox runtimes (gVisor / Kata-Firecracker)           #
# --------------------------------------------------------------------------- #

INSTALL_RUNTIMES = DEPLOY / "scripts" / "install-runtimes.sh"


def _stub_docker_with_runtimes(tmp_path: Path, runtimes_json: str) -> dict[str, str]:
    """A stub ``docker`` handling both `version` and `info` (F34 preflight)."""
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "docker"
    stub.write_text(
        textwrap.dedent(
            f"""\
            #!/usr/bin/env bash
            case "$1" in
              version) echo "26.1.4" ;;
              info) echo '{runtimes_json}' ;;
            esac
            """
        )
    )
    stub.chmod(0o755)
    return dict(os.environ, PATH=f"{bindir}:{os.environ['PATH']}")


def _run_preflight(env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(["bash", str(PREFLIGHT)], env=env, capture_output=True, text=True)


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_preflight_gvisor_runtime_check(tmp_path: Path) -> None:
    """AC12 — FORGE_SANDBOX_KIND=gvisor fails without runsc, with the hint."""
    env = _stub_docker_with_runtimes(tmp_path, '{"runc":{"path":"runc"}}')
    env["FORGE_SANDBOX_KIND"] = "gvisor"
    proc = _run_preflight(env)
    assert proc.returncode != 0
    assert "runsc" in proc.stderr
    assert "install-runtimes.sh" in proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_preflight_gvisor_passes_when_registered(tmp_path: Path) -> None:
    env = _stub_docker_with_runtimes(
        tmp_path, '{"runc":{"path":"runc"},"runsc":{"path":"/usr/local/bin/runsc"}}'
    )
    env["FORGE_SANDBOX_KIND"] = "gvisor"
    assert _run_preflight(env).returncode == 0


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_preflight_microvm_kvm_check(tmp_path: Path) -> None:
    """AC13 — FORGE_SANDBOX_KIND=microvm fails when /dev/kvm is absent."""
    env = _stub_docker_with_runtimes(tmp_path, '{"runc":{"path":"runc"},"kata-fc":{"path":"kata"}}')
    env["FORGE_SANDBOX_KIND"] = "microvm"
    env["FORGE_KVM_DEVICE"] = str(tmp_path / "no-such-kvm")
    proc = _run_preflight(env)
    assert proc.returncode != 0
    assert "kvm" in proc.stderr.lower()


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_preflight_microvm_passes_with_runtime_and_kvm(tmp_path: Path) -> None:
    env = _stub_docker_with_runtimes(tmp_path, '{"runc":{"path":"runc"},"kata-fc":{"path":"kata"}}')
    kvm = tmp_path / "kvm"
    kvm.write_bytes(b"")
    env["FORGE_SANDBOX_KIND"] = "microvm"
    env["FORGE_KVM_DEVICE"] = str(kvm)
    assert _run_preflight(env).returncode == 0


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_preflight_microvm_missing_runtime_names_installer(tmp_path: Path) -> None:
    env = _stub_docker_with_runtimes(tmp_path, '{"runc":{"path":"runc"}}')
    env["FORGE_SANDBOX_KIND"] = "microvm"
    proc = _run_preflight(env)
    assert proc.returncode != 0
    assert "kata-fc" in proc.stderr
    assert "--firecracker" in proc.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_install_runtimes_merges_daemon_json(tmp_path: Path) -> None:
    """F34 — install-runtimes.sh merges the runtimes block idempotently."""
    import json

    daemon_json = tmp_path / "daemon.json"
    daemon_json.write_text('{"log-driver": "json-file"}')
    env = dict(
        os.environ,
        FORGE_DAEMON_JSON=str(daemon_json),
        FORGE_SKIP_INSTALL="1",
        FORGE_SKIP_RESTART="1",
        FORGE_SKIP_VERIFY="1",
    )
    proc = subprocess.run(
        ["bash", str(INSTALL_RUNTIMES), "--gvisor", "--firecracker"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stderr
    config = json.loads(daemon_json.read_text())
    assert config["log-driver"] == "json-file"  # pre-existing keys preserved
    assert config["runtimes"]["runsc"]["path"] == "/usr/local/bin/runsc"
    assert "kata-fc" in config["runtimes"]

    # Idempotent: a second run leaves the file byte-identical.
    before = daemon_json.read_text()
    proc2 = subprocess.run(
        ["bash", str(INSTALL_RUNTIMES), "--gvisor", "--firecracker"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc2.returncode == 0, proc2.stderr
    assert daemon_json.read_text() == before


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash not available")
def test_install_runtimes_requires_a_flag(tmp_path: Path) -> None:
    proc = subprocess.run(
        ["bash", str(INSTALL_RUNTIMES)],
        env=dict(os.environ, FORGE_DAEMON_JSON=str(tmp_path / "d.json")),
        capture_output=True,
        text=True,
    )
    assert proc.returncode != 0


def test_shipped_daemon_json_documents_runtimes() -> None:
    """F34 — deploy/docker/daemon.json ships the runsc + kata-fc registrations."""
    import json

    config = json.loads((DEPLOY / "docker" / "daemon.json").read_text(encoding="utf-8"))
    assert config["runtimes"]["runsc"]["path"]
    assert config["runtimes"]["kata-fc"]["path"]
    # No runtime is the daemon default: HostConfig.Runtime selects it per-container.
    assert "default-runtime" not in config


def test_worker_env_carries_f34_sandbox_settings() -> None:
    """F34 — compose passes the kernel-runtime settings through to the worker."""
    env = _service("worker")["environment"]
    assert "FORGE_SANDBOX_GVISOR_RUNTIME" in env
    assert "FORGE_SANDBOX_MICROVM_RUNTIME" in env
    assert "FORGE_SANDBOX_REQUIRE_KVM" in env
    assert "FORGE_SANDBOX_JAILER_ROOT" in env


# --------------------------------------------------------------------------- #
# HARD-02 — BYOK model provider + F27 multi-agent env contract                 #
# The app services use explicit `environment:` maps with no env_file, so a     #
# quickstart operator's FORGE_MODEL_* / provider keys reach the container ONLY #
# if the var is listed here; otherwise the scripted offline client is forced.  #
# --------------------------------------------------------------------------- #

_MODEL_ENV_KEYS = (
    "FORGE_MODEL_PROVIDER",
    "FORGE_MODEL_NAME",
    "FORGE_MODEL_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
)


def test_worker_env_carries_model_provider_contract() -> None:
    """The worker's agent runtime reads FORGE_MODEL_* / provider keys from env."""
    env = _service("worker")["environment"]
    for key in _MODEL_ENV_KEYS:
        assert key in env, f"worker env missing {key}"
        # Empty-default form so an unset var stays unset-equivalent (offline).
        assert env[key] == f"${{{key}:-}}", f"{key} not passed empty-default"


def test_api_env_carries_model_provider_contract() -> None:
    """The API resolve_model_client env fallback (ModelClientConfig.from_env) reads
    the same keys, so they must reach the api service too — not just the worker."""
    env = _service("api")["environment"]
    for key in _MODEL_ENV_KEYS:
        assert key in env, f"api env missing {key}"


# --------------------------------------------------------------------------- #
# Spec J — production embedder env contract (ADR-0018)                         #
# The api embeds queries and the worker embeds chunks; both read             #
# FORGE_EMBEDDING_* from env, and the services use explicit `environment:`    #
# maps with no env_file, so the keys reach the containers ONLY if listed in   #
# both maps. They must match, or stored vectors and query vectors come from   #
# different models. Empty-default == unset == honest BM25-only search.        #
# --------------------------------------------------------------------------- #

_EMBEDDING_ENV_KEYS = (
    "FORGE_EMBEDDING_PROVIDER",
    "FORGE_EMBEDDING_MODEL",
    "FORGE_EMBEDDING_BASE_URL",
    "FORGE_EMBEDDING_DIMENSION",
    "FORGE_EMBEDDING_API_KEY",
)


def test_api_and_worker_env_carry_embedding_contract() -> None:
    api_env = _service("api")["environment"]
    worker_env = _service("worker")["environment"]
    for key in _EMBEDDING_ENV_KEYS:
        for name, env in (("api", api_env), ("worker", worker_env)):
            assert key in env, f"{name} env missing {key}"
            # Empty-default form so an unset var stays unset-equivalent
            # (BM25-only); an empty DIMENSION parses to None.
            assert env[key] == f"${{{key}:-}}", f"{name} {key} not passed empty-default"
    # The same ${VAR:-} source on both sides: one operator value feeds both.
    for key in _EMBEDDING_ENV_KEYS:
        assert api_env[key] == worker_env[key], key


def test_worker_env_carries_multi_agent_toggle() -> None:
    """F27 MULTI_AGENT_ENABLED must reach the worker (the coordinator reader)."""
    env = _service("worker")["environment"]
    assert env.get("MULTI_AGENT_ENABLED") == "${MULTI_AGENT_ENABLED:-false}"


def test_docker_proxy_verbs_unchanged_by_f34() -> None:
    """AC15 — runtime selection is a create-body field; no new proxy verbs."""
    env = _service("docker-proxy")["environment"]
    expected = {"CONTAINERS", "IMAGES", "POST", "EXEC", "INFO"}
    assert {verb for verb in expected if env.get(verb) == "1"} == expected
    for denied in ("NETWORKS", "VOLUMES", "SWARM", "SERVICES", "SECRETS", "BUILD"):
        assert env[denied] == "0"


# --------------------------------------------------------------------------- #
# #240: one container per agent run                                           #
# --------------------------------------------------------------------------- #


def _on_network(network: str) -> set[str]:
    services = _compose()["services"]
    return {name for name, svc in services.items() if network in svc.get("networks", [])}


def test_the_worker_runs_each_run_in_its_own_container_unless_inline_is_set() -> None:
    """#240 AC6: docker is the default; inline only when FORGE_RUN_EXECUTOR says so."""
    worker = _service("worker")
    env = worker["environment"]
    assert env["FORGE_RUN_EXECUTOR"] == "${FORGE_RUN_EXECUTOR:-docker}"
    # The run image is the worker image: it holds the one-run entry point.
    assert env["FORGE_RUN_IMAGE"] == f"${{FORGE_RUN_IMAGE:-{worker['image']}}}"
    assert env["FORGE_RUN_API_URL"] == "http://api:8000"
    assert env["FORGE_RUN_NETWORK"] == "${FORGE_RUN_NETWORK:-scf_run_units}"
    assert env["FORGE_RUN_UNIT_DOCKER_HOST"] == "tcp://run-docker-proxy:2375"
    for name, default in (
        ("FORGE_RUN_TIME_LIMIT", "3600"),
        ("FORGE_RUN_CPUS", "2.0"),
        ("FORGE_RUN_MEMORY_MB", "2048"),
        ("FORGE_RUN_PIDS_LIMIT", "512"),
        ("FORGE_RUN_TMPFS_MB", "512"),
    ):
        assert env[name] == f"${{{name}:-{default}}}", name
    assert "run-docker-proxy" in worker["depends_on"]


def test_run_containers_reach_only_the_api_and_their_own_daemon_endpoint() -> None:
    """#240 AC3: one named network, shared with the API and the unit proxy alone."""
    network = _compose()["networks"]["run_units"]
    assert network["name"] == "${FORGE_RUN_NETWORK:-scf_run_units}"
    assert not network.get("internal"), "a run reaches its model provider"
    # Not the worker, docker-proxy, the database or the broker.
    assert _on_network("run_units") == {"api", "run-docker-proxy"}


def test_run_containers_get_a_daemon_endpoint_that_serves_only_sandboxes() -> None:
    """#240: docker-proxy allows exec into the worker; units get the filter instead."""
    proxy = _service("run-docker-proxy")
    assert proxy["image"] == _service("worker")["image"]  # no new image
    assert proxy["command"] == ["python", "-m", "scf_worker.run_unit_proxy"]
    assert proxy["environment"]["FORGE_SANDBOX_DOCKER_HOST"] == "tcp://docker-proxy:2375"
    assert set(proxy["networks"]) == {"sandbox_ctl", "run_units"}
    assert proxy["user"] == "1000:1000" and proxy["read_only"] is True
    assert proxy["cap_drop"] == ["ALL"]
    assert proxy["security_opt"] == ["no-new-privileges:true"]
    assert "ports" not in proxy and "volumes" not in proxy
    assert "healthcheck" in proxy and "limits" in proxy["deploy"]["resources"]
    worker = _service("worker")["environment"]
    for name in (
        "FORGE_SANDBOX_WORKTREE_VOLUME",
        "FORGE_SANDBOX_IMAGE_PYTHON",
        "FORGE_RUN_NETWORK",
    ):
        assert proxy["environment"][name] == worker[name], name
