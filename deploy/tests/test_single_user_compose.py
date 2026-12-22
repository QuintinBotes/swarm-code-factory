"""Single-user compose profile contract (issue #205; spec 006 FR-019, FR-023).

``deploy/docker-compose.single-user.yml`` runs the API, the worker, Postgres, the
Redis broker the Celery worker needs, a one-shot migration and the Docker socket
proxy the worker's container sandbox tier needs (#184), the file reader (#784), and
nothing else. The web
app and its edge start only with ``--profile web`` (#655).
These tests parse the file; the last one also renders it with ``docker compose
config`` when the docker CLI is available.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from rename_env_prefix import without_fallbacks

from scf_contracts.env import aliases

yaml = pytest.importorskip("yaml")

DEPLOY = Path(__file__).resolve().parent.parent
COMPOSE = DEPLOY / "docker-compose.single-user.yml"

PROFILE_SERVICES = {"db", "redis", "migrate", "api", "worker", "docker-proxy", "file-reader"}
#: Started only with ``--profile web`` (#655).
WEB_SERVICES = {"web", "caddy"}
ONE_SHOT = {"migrate"}
PYTHON_SERVICES = ("migrate", "api", "worker")
#: Images and Dockerfiles of what the profile leaves out: object store, reverse
#: proxy, web app, workflow server, observability.
EXCLUDED = re.compile(
    r"minio|caddy|nginx|web\.|temporal|otel|prometheus|grafana|loki|tempo|alertmanager"
)
#: Flags the code or the docs name as development-only (ADR-0007), plus the
#: deprecated SCF_ENV alias that mis-classified production as development.
DEV_ONLY = {
    "SCF_DEV_INSECURE",
    "SCF_ALLOW_SCRIPTED_AGENT",
    "SCF_ALLOW_FAKE_ACTIVITIES",
    "SCF_SEED_ADMIN_KEY",
    "SCF_DEBUG",
    "SCF_LOCAL_CLI_ENABLED",
    "SCF_ENV",
}
SECRET_NAME = re.compile(r"(^|_)(SECRET|PASSWORD|TOKEN|KEY)$")
PORTS = {
    "api": re.compile(r"^127\.0\.0\.1:\$\{SCF_API_PORT:-\d+\}:8000$"),
    "caddy": re.compile(r"^127\.0\.0\.1:\$\{SCF_WEB_PORT:-\d+\}:80$"),
}


def _compose() -> dict:
    return yaml.safe_load(without_fallbacks(COMPOSE.read_text(encoding="utf-8")))


def _services() -> dict:
    return _compose()["services"]


def _env(service: str) -> dict:
    env = _services()[service].get("environment") or {}
    assert isinstance(env, dict), f"{service} uses list-form environment"
    return env


# --- criterion 1: the service set ------------------------------------------- #


def test_the_profile_runs_exactly_api_worker_database_migration_and_broker() -> None:
    compose = _compose()
    # Nothing that would make the resolved set differ from the parsed one.
    assert "include" not in compose
    for name, svc in compose["services"].items():
        # Compose starts a service with a profile only when that profile is asked for.
        assert svc.get("profiles") == (["web"] if name in WEB_SERVICES else None), name
        assert "extends" not in svc, f"{name} extends another file"
    assert set(compose["services"]) == PROFILE_SERVICES | WEB_SERVICES


def test_the_profile_has_no_object_store_proxy_web_workflow_or_observability() -> None:
    for name, svc in _services().items():
        if name in WEB_SERVICES:
            continue
        image = svc.get("image", "")
        dockerfile = (svc.get("build") or {}).get("dockerfile", "")
        assert not EXCLUDED.search(f"{image} {dockerfile}"), f"{name}: {image} {dockerfile}"
    for name in PYTHON_SERVICES:
        env = _env(name)
        assert not [k for k in env if k.startswith("MINIO")], f"{name} points at an object store"
        assert "MCP_GATEWAY_URL" not in env
        assert "TEMPORAL_HOST" not in env


def test_the_worker_runs_the_container_tier_through_the_socket_proxy() -> None:
    """#184: the container tier by default, the daemon only through docker-proxy (F19)."""
    services = _services()
    holders = {
        name: str(mount)
        for name, svc in services.items()
        for mount in svc.get("volumes") or []
        if "docker.sock" in str(mount)
    }
    assert holders == {"docker-proxy": "/var/run/docker.sock:/var/run/docker.sock:ro"}
    worker = _env("worker")
    assert worker["SCF_SANDBOX_KIND"] == "${SCF_SANDBOX_KIND:-container}"
    assert worker["DOCKER_HOST"] == worker["SCF_SANDBOX_DOCKER_HOST"] == "tcp://docker-proxy:2375"
    assert services["worker"]["depends_on"]["docker-proxy"]["condition"] == "service_healthy"
    # Only the worker reaches the proxy, on a network with no route out.
    assert services["docker-proxy"]["networks"] == ["sandbox_ctl"]
    assert _compose()["networks"]["sandbox_ctl"]["internal"] is True
    on_ctl = {n for n, svc in services.items() if "sandbox_ctl" in (svc.get("networks") or [])}
    assert on_ctl == {"worker", "docker-proxy"}
    # The proxy grants the production file's verbs, no more.
    production = yaml.safe_load(
        without_fallbacks((DEPLOY / "docker-compose.yml").read_text(encoding="utf-8"))
    )
    assert (
        services["docker-proxy"]["environment"]
        == (production["services"]["docker-proxy"]["environment"])
    )
    # Sandbox containers mount the worktree volume by the name the worker passes.
    volume = _compose()["volumes"]["repos"]["name"]
    assert worker["SCF_SANDBOX_WORKTREE_VOLUME"] == volume
    assert "repos:/srv/scf/worktrees" in services["worker"]["volumes"]
    # Run checkouts and mirrors are made on it, so a sandbox can mount one (#237).
    assert worker["SCF_SANDBOX_WORKTREE_ROOT"] == "/srv/scf/worktrees"
    assert worker["SCF_REPO_MIRRORS_DIR"] == "/srv/scf/worktrees/mirrors"


# --- criterion 2: healthchecks and start order ------------------------------ #


def test_every_long_running_service_has_a_healthcheck() -> None:
    for name, svc in _services().items():
        if name in ONE_SHOT:
            assert svc.get("restart") == "no", f"{name} is a one-shot"
            continue
        assert svc.get("healthcheck", {}).get("test"), f"{name} has no healthcheck"


def test_the_api_and_worker_start_only_after_the_migration_completes() -> None:
    services = _services()
    assert "upgrade" in services["migrate"]["command"]
    assert services["migrate"]["depends_on"]["db"]["condition"] == "service_healthy"
    for name in ("api", "worker"):
        deps = services[name]["depends_on"]
        assert deps["migrate"]["condition"] == "service_completed_successfully", name
        assert deps["db"]["condition"] == "service_healthy", name
        assert deps["redis"]["condition"] == "service_healthy", name


# --- criterion 3: project name and ports ------------------------------------ #


def test_the_profile_has_its_own_project_name() -> None:
    others = {
        yaml.safe_load(path.read_text(encoding="utf-8")).get("name", DEPLOY.name)
        for path in (DEPLOY / "docker-compose.yml", DEPLOY / "docker-compose.dev.yml")
    }
    name = _compose().get("name")
    assert name, "the profile must set its own project name"
    assert name not in others


def test_only_the_api_and_the_web_edge_are_published_on_loopback() -> None:
    published = {name: svc["ports"] for name, svc in _services().items() if svc.get("ports")}
    assert set(published) == set(PORTS), published
    for name, ports in published.items():
        assert len(ports) == 1
        assert PORTS[name].match(ports[0]), ports
    for name, svc in _services().items():
        assert svc.get("network_mode") != "host", f"{name} uses the host network"


# --- criterion 4: fail closed, no committed secret -------------------------- #


def test_no_development_only_bypass_is_set() -> None:
    for name in PYTHON_SERVICES:
        env = _env(name)
        assert env.get("SCF_ENVIRONMENT") == "production", name
        assert not DEV_ONLY & set(env), f"{name} sets {sorted(DEV_ONLY & set(env))}"


def test_no_secret_value_is_in_the_file() -> None:
    """A secret is required at start (``${VAR:?}``) or optional and empty (``${VAR:-}``)."""
    secrets = 0
    for name, svc in _services().items():
        for key, value in (svc.get("environment") or {}).items():
            if not SECRET_NAME.search(key):
                continue
            secrets += 1
            pattern = rf"\$\{{{key}(:\?[^}}]*|:-)\}}"
            assert re.fullmatch(pattern, str(value)), f"{name} {key}: {value!r}"
    assert secrets, "no secret-named variable found; the name pattern is stale"
    assert _env("api")["SCF_SECRET_KEY"].startswith("${SCF_SECRET_KEY:?")
    # The database password also travels inside the connection URL.
    text = without_fallbacks(COMPOSE.read_text(encoding="utf-8"))
    uses = re.findall(r"\$\{POSTGRES_PASSWORD([^}]*)\}", text)
    assert uses, "the database password is not read from the environment"
    assert all(use.startswith(":?") for use in uses), uses


def test_the_documented_secrets_file_is_never_committed() -> None:
    if shutil.which("git") is None:
        pytest.skip("git unavailable")
    result = subprocess.run(
        ["git", "check-ignore", "-q", "deploy/.env.single-user"],
        cwd=DEPLOY.parent,
        capture_output=True,
    )
    assert result.returncode == 0, "deploy/.env.single-user is not git-ignored"


# --- the rendered file (docker compose config) ------------------------------ #


def _render(*options: str, **env: str) -> subprocess.CompletedProcess[str]:
    clean = {
        k: v
        for k, v in os.environ.items()
        if k not in aliases(["SCF_SECRET_KEY", "POSTGRES_PASSWORD"])
    }
    # An empty env file: a local deploy/.env must not supply the secrets.
    command = ["docker", "compose", "-f", str(COMPOSE), "--env-file", os.devnull, *options]
    return subprocess.run(
        [*command, "config", "--format", "json"],
        capture_output=True,
        text=True,
        cwd=str(DEPLOY.parent),
        env={**clean, **env},
    )


def test_docker_compose_renders_the_single_user_profile() -> None:
    if shutil.which("docker") is None:
        pytest.skip("PARKED: docker CLI unavailable in this sandbox")
    assert _render().returncode != 0, "the profile renders without its secrets"
    env = {
        "SCF_SECRET_KEY": "compose-config-validation-key-000",
        "POSTGRES_PASSWORD": "compose-config-validation-password",
        "SCF_API_PORT": "9123",
        "SCF_WEB_PORT": "9124",
    }
    result = _render(**env)
    assert result.returncode == 0, result.stderr
    rendered = json.loads(result.stdout)
    assert set(rendered["services"]) == PROFILE_SERVICES
    ports = rendered["services"]["api"]["ports"]
    assert [(p["host_ip"], p["published"], p["target"]) for p in ports] == [
        ("127.0.0.1", "9123", 8000)
    ]
    with_web = _render("--profile", "web", **env)
    assert with_web.returncode == 0, with_web.stderr
    services = json.loads(with_web.stdout)["services"]
    assert set(services) == PROFILE_SERVICES | WEB_SERVICES
    edge = services["caddy"]["ports"]
    assert [(p["host_ip"], p["published"], p["target"]) for p in edge] == [
        ("127.0.0.1", "9124", 80)
    ]
