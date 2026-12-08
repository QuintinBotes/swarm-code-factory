"""The commit a deploy names, resolved before its gate reads risk (#335 criterion 2)."""

from __future__ import annotations

import pytest
from conftest import FakePolicyReader

from scf_contracts import RiskRules
from scf_deploy.errors import GateBlockedError
from scf_deploy.gate import resolve_commit

FULL = "a" * 40


class Host:
    def __init__(self, answer: str | Exception) -> None:
        self.answer = answer
        self.asked: list[str] = []

    def commit_sha(self, repo: str, ref: str) -> str:
        self.asked.append(ref)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _policy(enforcement: str | None) -> FakePolicyReader:
    if enforcement is None:
        return FakePolicyReader()
    return FakePolicyReader(
        risk=RiskRules.model_validate({"enforcement": enforcement, "default": "low"})
    )


def test_a_full_hash_is_kept_without_asking_the_host() -> None:
    host = Host("b" * 40)
    assert resolve_commit("acme/api", FULL, commits=host, policy=_policy("enforcing")) == FULL
    assert host.asked == []


def test_a_branch_or_abbreviated_hash_becomes_the_hosts_full_hash() -> None:
    host = Host(FULL)
    for ref in ("main", "aaaaaaa"):
        assert resolve_commit("acme/api", ref, commits=host, policy=_policy("shadow")) == FULL


@pytest.mark.parametrize("host", [None, Host(RuntimeError("404")), Host("not-a-hash")])
@pytest.mark.parametrize("enforcement", [None, "shadow"])
def test_an_unresolved_ref_is_kept_unless_the_repository_enforces(
    host: Host | None, enforcement: str | None
) -> None:
    assert resolve_commit("acme/api", "main", commits=host, policy=_policy(enforcement)) == "main"
    with pytest.raises(GateBlockedError, match="could not be resolved"):
        resolve_commit("acme/api", "main", commits=host, policy=_policy("enforcing"))
