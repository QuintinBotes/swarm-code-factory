"""The chart's pod sandbox backend (#234): RBAC, network rules and worker settings."""

from __future__ import annotations

import json
import subprocess
from functools import cache

import pytest
import yaml
from helm_chart_lib import CHART_DIR, PROFILES, require_helm

#: Inline runs, so that only sandbox.kubernetes.enabled decides (#242 implies it otherwise).
INLINE = "runs.executor=inline"
ON = (
    "sandbox.kubernetes.enabled=true",
    "sandbox.kubernetes.worktreeClaim=worktrees",
)


def _helm_template(*args: str) -> subprocess.CompletedProcess[str]:
    cmd = [require_helm(), "template", "scf", str(CHART_DIR), "-n", "scf", "--set", INLINE, *args]
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


@cache
def _render(*sets: str) -> list[dict]:
    args = [arg for pair in sets for arg in ("--set", pair)]
    result = _helm_template(*PROFILES["engine"], *args)
    assert result.returncode == 0, result.stderr
    return [d for d in yaml.safe_load_all(result.stdout) if d]


def _of(docs: list[dict], kind: str) -> dict[str, dict]:
    return {d["metadata"]["name"]: d for d in docs if d["kind"] == kind}


def _config(docs: list[dict]) -> dict[str, str]:
    return _of(docs, "ConfigMap")["scf-env"]["data"]


def test_off_with_inline_runs_and_nothing_of_it_renders() -> None:
    docs = _render()
    assert not {"Namespace", "Role", "RoleBinding", "ClusterRole"} & {d["kind"] for d in docs}
    assert not any(k.startswith("SCF_SANDBOX_K8S") for k in _config(docs))
    assert "SCF_SANDBOX_BACKEND" not in _config(docs)
    pod = _of(docs, "Deployment")["scf-worker"]["spec"]["template"]["spec"]
    assert pod["serviceAccountName"] == "scf" and "automountServiceAccountToken" not in pod
    assert {"name": "worktrees", "emptyDir": {}} in pod["volumes"]


def test_the_worker_may_manage_pods_in_the_sandbox_namespace_and_nothing_else() -> None:
    docs = _render(*ON)
    assert not [d for d in docs if d["kind"].startswith("ClusterRole")]
    [role] = _of(docs, "Role").values()
    [binding] = _of(docs, "RoleBinding").values()
    assert role["metadata"]["namespace"] == binding["metadata"]["namespace"] == "scf-sandbox"
    granted = {r: set(rule["verbs"]) for rule in role["rules"] for r in rule["resources"]}
    assert granted == {
        "pods": {"create", "get", "list", "delete"},
        "pods/exec": {"create", "get"},
        "namespaces": {"get"},
    }
    assert [r.get("resourceNames") for r in role["rules"]] == [None, None, ["scf-sandbox"]]
    assert binding["subjects"] == [
        {"kind": "ServiceAccount", "name": "scf-worker", "namespace": "scf"}
    ]


def test_only_the_workers_hold_the_account_and_mount_the_claim() -> None:
    docs = _render(*ON)
    for name, deployment in _of(docs, "Deployment").items():
        pod = deployment["spec"]["template"]["spec"]
        worker = name in ("scf-worker", "scf-temporal-worker")
        assert (pod.get("serviceAccountName") == "scf-worker") is worker, name
        assert (pod.get("automountServiceAccountToken") is True) is worker, name
        claim = {"name": "worktrees", "persistentVolumeClaim": {"claimName": "worktrees"}}
        assert (claim in pod.get("volumes", [])) is worker, name


def test_no_other_pod_mounts_the_token_of_a_shared_account() -> None:
    """With an account of the operator's own, the workers' rights are on it (#242 review)."""
    docs = _render(
        *ON,
        "serviceAccount.create=false",
        "serviceAccount.name=mine",
        "createAdmin.enabled=true",
        "createAdmin.email=a@example.com",
    )
    pods = {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for d in docs
        if d["kind"] in {"Deployment", "Job", "StatefulSet"}
    }
    assert {"scf-api", "scf-web", "scf-mcp-gateway", "scf-beat"} <= set(pods)
    assert {pod["serviceAccountName"] for pod in pods.values()} == {"mine"}
    mounting = {n for n, p in pods.items() if p.get("automountServiceAccountToken") is not False}
    assert mounting == {"scf-worker", "scf-temporal-worker"}


def test_the_sandbox_namespace_is_restricted_and_survives_an_uninstall() -> None:
    namespace = _of(_render(*ON), "Namespace")["scf-sandbox"]
    assert namespace["metadata"]["labels"]["pod-security.kubernetes.io/enforce"] == "restricted"
    assert namespace["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"


def test_a_namespace_of_the_operators_is_used_and_not_created() -> None:
    docs = _render(
        *ON, "sandbox.kubernetes.createNamespace=false", "sandbox.kubernetes.namespace=mine"
    )
    assert _of(docs, "Namespace") == {}
    assert _of(docs, "Role")["scf-sandbox"]["metadata"]["namespace"] == "mine"
    assert _config(docs)["SCF_SANDBOX_K8S_NAMESPACE"] == "mine"


def test_the_policy_check_address_is_set_only_when_given() -> None:
    key = "SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS"
    assert key not in _config(_render(*ON))
    docs = _render(*ON, "sandbox.kubernetes.policyCheckAddress=1.1.1.1:443")
    assert _config(docs)[key] == "1.1.1.1:443"


def test_sandbox_pods_take_no_traffic_and_reach_only_the_named_peers() -> None:
    peer = {"namespaceSelector": {"matchLabels": {"team": "proxy"}}}
    docs = _render(*ON, "sandbox.kubernetes.egressTo[0].namespaceSelector.matchLabels.team=proxy")
    policies = {
        name: p["spec"]
        for name, p in _of(docs, "NetworkPolicy").items()
        if p["metadata"].get("namespace") == "scf-sandbox"
    }
    deny, egress = policies["scf-sandbox"], policies["scf-sandbox-egress"]
    assert deny == {
        "podSelector": {},  # a pod without the sandbox label too
        "policyTypes": ["Ingress", "Egress"],
    }
    assert egress["podSelector"]["matchLabels"]["scf.sandbox_network"] == "egress"
    dns, named = egress["egress"]
    assert {p["port"] for p in dns["ports"]} == {53}
    assert named == {"to": [peer]}
    # No address range anywhere, so neither the API server nor the metadata address.
    assert "ipBlock" not in json.dumps(policies)


@pytest.mark.parametrize(
    "peer", ["ipBlock.cidr=0.0.0.0/0", "ipBlock.cidr=169.254.169.254/32"], ids=["any", "metadata"]
)
def test_an_address_range_is_refused_as_an_egress_peer(peer: str) -> None:
    sets = [arg for pair in ON for arg in ("--set", pair)]
    result = _helm_template(*sets, "--set", f"sandbox.kubernetes.egressTo[0].{peer}")
    assert result.returncode != 0 and "ipBlock" in result.stderr


def test_the_worker_settings_come_from_the_chart() -> None:
    data = _config(_render(*ON, "sandbox.runtimeClasses.gvisor.name=gv"))
    assert data["SCF_SANDBOX_KIND"] == "container"
    assert data["SCF_SANDBOX_BACKEND"] == "kubernetes"
    assert data["SCF_SANDBOX_K8S_NAMESPACE"] == "scf-sandbox"
    assert data["SCF_SANDBOX_K8S_GVISOR_RUNTIME_CLASS"] == "gv"
    assert data["SCF_SANDBOX_K8S_MICROVM_RUNTIME_CLASS"] == "scf-kata-fc"
    assert data["SCF_SANDBOX_WORKTREE_VOLUME"] == "worktrees"


def test_enabling_it_without_a_claim_is_refused() -> None:
    result = _helm_template("--set", "sandbox.kubernetes.enabled=true")
    assert result.returncode != 0 and "sandbox.kubernetes.worktreeClaim" in result.stderr
