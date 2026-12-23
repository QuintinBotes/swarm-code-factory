"""One Job per agent run in the chart (#242): the default, its identities, network and storage."""

from __future__ import annotations

import re
import subprocess
from functools import cache
from pathlib import Path

import pytest
import yaml
from helm_chart_lib import CHART_DIR, PROFILES, RUN_STORAGE, require_helm

from scf_worker.kubernetes_executor import KubernetesExecutorSettings
from scf_worker.run_areas import RUN_UNIT_LABEL
from scf_worker.run_executor import check_run_executor

API_PORT = 8000


def _helm_template(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = [require_helm(), "template", "scf", str(CHART_DIR), "-n", "scf", *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


PRODUCTION = ("-f", str(CHART_DIR / "values-production.yaml"))


@pytest.mark.parametrize("missing", ["runs=null", "sandbox.kubernetes=null", "both"])
def test_an_older_charts_reused_values_are_refused_with_a_message(missing: str) -> None:
    nulls = "runs=null,sandbox.kubernetes=null" if missing == "both" else missing
    refused = _helm_template("--set", nulls)
    assert refused.returncode != 0
    assert "--reset-then-reuse-values" in refused.stderr and "nil pointer" not in refused.stderr


def test_the_production_values_do_not_name_a_claim_nobody_made() -> None:
    refused = _helm_template(*PRODUCTION)
    assert refused.returncode != 0 and "sandbox.kubernetes.worktreeClaim" in refused.stderr


@pytest.mark.parametrize(
    "account",
    [
        ("serviceAccount.create=false", "serviceAccount.name=mine", "runs.serviceAccountName=mine"),
        ("runs.serviceAccountName=scf-worker",),
    ],
)
def test_run_pods_may_not_use_the_workers_account(account: tuple[str, ...]) -> None:
    refused = _helm_template(*RUN_STORAGE, "--set", ",".join(account))
    assert refused.returncode != 0 and "the workers' account" in refused.stderr


@cache
def _render(*sets: str) -> list[dict]:
    args = [arg for pair in sets for arg in ("--set", pair)]
    result = _helm_template(*RUN_STORAGE, *PROFILES["engine"], *args)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _one(docs: list[dict], kind: str, name: str, namespace: str | None = None) -> dict:
    [found] = [
        d
        for d in docs
        if d["kind"] == kind
        and d["metadata"]["name"] == name
        and d["metadata"].get("namespace") == namespace
    ]
    return found


def _granted(role: dict) -> dict[str, set[str]]:
    return {r: set(rule["verbs"]) for rule in role["rules"] for r in rule["resources"]}


def test_the_worker_may_manage_jobs_and_only_create_secrets_in_the_release_namespace() -> None:
    docs = _render()
    assert not [d for d in docs if d["kind"].startswith("ClusterRole")]
    role, binding = _one(docs, "Role", "scf-run"), _one(docs, "RoleBinding", "scf-run")
    assert _granted(role) == {
        "jobs": {"create", "get", "list", "delete"},
        "pods": {"get", "list"},
        # Each run's token (owner decision of 2026-12-22); it can read none back.
        "secrets": {"create"},
    }
    assert binding["roleRef"]["name"] == "scf-run"
    assert [s["name"] for s in binding["subjects"]] == ["scf-worker"]


def test_run_pods_have_an_account_of_their_own_for_the_sandbox_namespace_only() -> None:
    docs = _render()
    account = _one(docs, "ServiceAccount", "scf-run")
    assert account["automountServiceAccountToken"] is False  # the Job's pod asks for it
    held = [
        d
        for d in docs
        if d["kind"] == "RoleBinding" and any(s["name"] == "scf-run" for s in d["subjects"])
    ]
    assert [(b["metadata"]["namespace"], b["roleRef"]["name"]) for b in held] == [
        ("scf-sandbox", "scf-sandbox")
    ]
    assert _granted(_one(docs, "Role", "scf-sandbox", "scf-sandbox")) == {
        "pods": {"create", "get", "list", "delete"},
        "pods/exec": {"create", "get"},
        "namespaces": {"get"},
    }
    worker = _one(docs, "RoleBinding", "scf-sandbox", "scf-sandbox")
    assert [s["name"] for s in worker["subjects"]] == ["scf-worker"]


def test_a_private_registry_reaches_run_pods_through_their_account() -> None:
    docs = _render("global.imagePullSecrets[0].name=regcred")
    assert _one(docs, "ServiceAccount", "scf-run")["imagePullSecrets"] == [{"name": "regcred"}]


def test_an_operators_accounts_must_include_one_for_run_pods() -> None:
    refused = _helm_template(*RUN_STORAGE, "--set", "serviceAccount.create=false")
    assert refused.returncode != 0 and "runs.serviceAccountName" in refused.stderr

    docs = _render("serviceAccount.create=false", "runs.serviceAccountName=mine")
    binding = _one(docs, "RoleBinding", "scf-run", "scf-sandbox")
    assert [s["name"] for s in binding["subjects"]] == ["mine"]
    assert not [d for d in docs if d["kind"] == "ServiceAccount"]


def test_run_pods_reach_only_the_api_dns_the_cluster_api_and_the_model() -> None:
    docs = _render()
    policy = _one(docs, "NetworkPolicy", "scf-run")["spec"]
    assert policy["podSelector"] == {"matchLabels": {RUN_UNIT_LABEL: "true"}}
    assert policy["policyTypes"] == ["Ingress", "Egress"] and "ingress" not in policy
    api, dns, cluster, model = policy["egress"]
    selected = api["to"][0]["podSelector"]["matchLabels"]
    assert selected["app.kubernetes.io/component"] == "api"
    assert [p["port"] for p in api["ports"]] == [API_PORT]
    assert {p["port"] for p in dns["ports"]} == {53}
    assert cluster["to"] == [{"ipBlock": {"cidr": "10.0.0.1/32"}}]
    assert [p["port"] for p in cluster["ports"]] == [6443]
    # The metadata address and every private range stay closed.
    block = model["to"][0]["ipBlock"]
    assert {"169.254.0.0/16", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"} <= set(
        block["except"]
    )
    assert [p["port"] for p in model["ports"]] == [443]

    # The API lets them in; the datastores do not.
    ingress = _one(docs, "NetworkPolicy", "scf-api")["spec"]["ingress"]
    assert {"podSelector": {"matchLabels": {RUN_UNIT_LABEL: "true"}}} in ingress[1]["from"]
    datastores = _one(docs, "NetworkPolicy", "scf-datastores")["spec"]["ingress"]
    assert RUN_UNIT_LABEL not in str(datastores)
    # And a sandbox pod still reaches nothing.
    assert "egress" not in _one(docs, "NetworkPolicy", "scf-sandbox", "scf-sandbox")["spec"]


def test_only_its_own_policy_keeps_a_run_pod_from_the_web_app() -> None:
    """What a run pod waits for before it starts: allowing port 3000 out would end every run."""
    docs = _render()
    env = _one(docs, "ConfigMap", "scf-env")["data"]
    assert env["SCF_RUN_K8S_POLICY_CHECK_ADDRESS"] == "scf-web:3000"
    _, own = _one(docs, "NetworkPolicy", "scf-web")["spec"]["ingress"]
    workers, runs = own["from"]
    [release, component] = workers["podSelector"]["matchExpressions"]
    assert release["values"] == ["scf"] and component["values"] == ["worker", "temporal-worker"]
    assert runs == {"podSelector": {"matchLabels": {RUN_UNIT_LABEL: "true"}}}
    assert own["ports"] == [{"protocol": "TCP", "port": 3000}]
    for rule in _one(docs, "NetworkPolicy", "scf-run")["spec"]["egress"]:
        ports = rule.get("ports")
        assert ports, f"every port is open to {rule['to']}, the web app's among them"
        for port in ports:
            first = port["port"]
            assert isinstance(first, int), f"name the port as a number: {port}"
            assert not first <= 3000 <= port.get("endPort", first), f"the web app's port: {rule}"


@pytest.mark.parametrize(
    ("setting", "address"),
    [
        ("web.enabled=false", None),
        ("networkPolicy.enabled=false", None),
        ("runs.policyCheckAddress=probe.example:80", "probe.example:80"),
    ],
)
def test_without_the_web_app_as_the_address_it_stays_closed_to_run_pods(
    setting: str, address: str | None
) -> None:
    docs = _render(setting)
    env = _one(docs, "ConfigMap", "scf-env")["data"]
    assert env.get("SCF_RUN_K8S_POLICY_CHECK_ADDRESS") == address
    web = [d for d in docs if d["kind"] == "NetworkPolicy" and d["metadata"]["name"] == "scf-web"]
    assert RUN_UNIT_LABEL not in str(web)


def test_the_model_destinations_are_the_operators() -> None:
    docs = _render(
        "runs.egress.model[0].to[0].ipBlock.cidr=203.0.113.0/24",
        "runs.egress.model[0].ports[0].port=443",
    )
    policy = _one(docs, "NetworkPolicy", "scf-run")["spec"]
    assert policy["egress"][3]["to"] == [{"ipBlock": {"cidr": "203.0.113.0/24"}}]
    assert "0.0.0.0/0" not in str(policy)


@pytest.mark.parametrize(
    ("args", "named"),
    [
        ([], "sandbox.kubernetes.worktreeClaim"),
        (["--set", "sandbox.kubernetes.worktreeClaim=w"], "runs.egress.clusterApi"),
    ],
)
def test_a_render_that_lacks_what_run_jobs_need_names_the_value(
    args: list[str], named: str
) -> None:
    result = _helm_template(*args)
    assert result.returncode != 0 and named in result.stderr


def test_the_production_values_show_what_a_render_without_a_cluster_needs(tmp_path: Path) -> None:
    text = (CHART_DIR / "values-production.yaml").read_text()
    block = re.search(r"^# runs:\n(?:#  .*\n)+", text, re.MULTILINE)
    assert block is not None
    shown = tmp_path / "shown.yaml"
    shown.write_text(re.sub(r"^# ", "", block[0], flags=re.MULTILINE))
    result = _helm_template(
        *PRODUCTION, "-f", str(shown), "--set", "sandbox.kubernetes.worktreeClaim=w"
    )
    assert result.returncode == 0, result.stderr


def test_without_network_policies_the_cluster_address_is_not_needed() -> None:
    result = _helm_template(
        "--set", "sandbox.kubernetes.worktreeClaim=w,networkPolicy.enabled=false"
    )
    assert result.returncode == 0, result.stderr


def test_the_default_worker_starts_with_the_settings_the_chart_gives_it() -> None:
    """Criteria 4 and 5, read by the code that uses them."""
    docs = _render("image.registry=registry.example")
    env = _one(docs, "ConfigMap", "scf-env")["data"]

    assert check_run_executor(env) == "kubernetes"
    settings = KubernetesExecutorSettings.from_env(env)
    assert settings.missing() == []
    assert (settings.namespace, settings.service_account) == ("scf", "scf-run")
    assert (settings.secret, settings.claim) == ("scf-secret", "scf-worktrees")
    assert settings.image == "registry.example/worker:0.1.0"
    assert env["SCF_RUN_API_URL"] == f"http://scf-api:{API_PORT}"
    for name in ("scf-worker", "scf-temporal-worker"):
        pod = _one(docs, "Deployment", name)["spec"]["template"]["spec"]
        claim = {"name": "worktrees", "persistentVolumeClaim": {"claimName": "scf-worktrees"}}
        assert claim in pod["volumes"] and pod["serviceAccountName"] == "scf-worker"


@pytest.mark.parametrize("args", [[], PROFILES["production"], PROFILES["engine"]])
def test_inline_runs_need_none_of_it(args: list[str]) -> None:
    result = _helm_template(*args, "--set", "runs.executor=inline")
    assert result.returncode == 0, result.stderr
    docs = [d for d in yaml.safe_load_all(result.stdout) if d]
    assert not {"Role", "RoleBinding", "Namespace"} & {d["kind"] for d in docs}
    assert "SCF_RUN_" not in result.stdout and RUN_UNIT_LABEL not in result.stdout


def test_an_unknown_executor_is_refused() -> None:
    result = _helm_template(*RUN_STORAGE, "--set", "runs.executor=docker")
    assert result.returncode != 0 and "executor" in result.stderr
