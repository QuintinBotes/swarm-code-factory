"""Allow-lists, deny-lists and env filters name both prefixes (#595).

A secret set under the new ``SCF_`` name must be kept from a run process or a
sandbox command exactly as its old-prefix name is, and a setting a run process
needs must reach it under either name.
"""

from __future__ import annotations

import inspect
import re
import uuid

import pytest

from scf_agent.sandbox import SandboxSettings
from scf_agent.sandbox.local import _command_env
from scf_contracts import env as scf_env
from scf_worker import model_fallback
from scf_worker.run_main import RUN_PROCESS_ALLOWED_ENV, RUN_PROCESS_DENIED_ENV, main

PREFIXES = [scf_env.NEW_PREFIX, scf_env.OLD_PREFIX]


@pytest.mark.parametrize("prefix", PREFIXES)
def test_a_run_process_lists_both_names(prefix: str) -> None:
    assert {
        prefix + "SECRET_KEY",
        prefix + "SECRET_KEY_FILE",
        prefix + "DATABASE_URL",
        prefix + "GITHUB_APP_ID",
        prefix + "VAULT_KEYS",
    } <= RUN_PROCESS_DENIED_ENV
    assert {
        prefix + "RUN_TOKEN",
        prefix + "RUN_API_URL",
        prefix + "MODEL_API_KEY",
        prefix + "SANDBOX_KIND",
    } <= RUN_PROCESS_ALLOWED_ENV


@pytest.mark.parametrize("prefix", PREFIXES)
def test_a_retained_master_key_stops_a_run_process_under_either_name(
    prefix: str, capsys: pytest.CaptureFixture[str]
) -> None:
    name = prefix + "SECRET_KEY_V2"
    code = main(
        [str(uuid.uuid4()), str(uuid.uuid4())],
        env={"PATH": "/usr/bin", name: "value-that-must-not-print"},
        record=lambda *a: pytest.fail("the record must not be built"),
    )
    err = capsys.readouterr().err
    assert code != 0
    assert name in err and "value-that-must-not-print" not in err


@pytest.mark.parametrize("prefix", PREFIXES)
def test_a_worktree_command_never_gets_the_github_app_variables(prefix: str) -> None:
    env = _command_env({prefix + "GITHUB_APP_ID": "99", prefix + "UNRELATED": "kept"})
    assert env == {prefix + "UNRELATED": "kept"}


def test_the_reviewer_drops_the_worker_model_settings_under_both_names() -> None:
    assert set(model_fallback.MODEL_PREFIXES) == {prefix + "MODEL_" for prefix in PREFIXES}


def test_a_run_process_may_hold_every_sandbox_setting() -> None:
    """It starts its own sandboxes, so one it lacks would silently take its default there."""
    source = inspect.getsource(SandboxSettings.from_env)
    names = set(re.findall(r"SCF_SANDBOX_[A-Z0-9_]+", source))
    assert "SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS" in names
    assert names <= RUN_PROCESS_ALLOWED_ENV
