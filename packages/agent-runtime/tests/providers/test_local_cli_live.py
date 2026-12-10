"""One real call to the installed claude CLI: a single turn with no host configuration.

Opt-in, because it spends subscription tokens:

    SCF_LIVE_LOCAL_CLI=1 uv run pytest -m live_local_cli packages/agent-runtime -q

``SCF_LOCAL_CLI_MODEL`` picks the model (default ``haiku``).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

from scf_agent.providers.local_cli.backends import backend_for
from scf_agent.providers.local_cli.detect import CliName, parse_cli_model
from scf_contracts.env import getenv

pytestmark = [pytest.mark.integration, pytest.mark.live_local_cli]


def test_a_claude_call_is_one_turn_with_no_tools(tmp_path: Path) -> None:
    if getenv("SCF_LIVE_LOCAL_CLI") != "1":
        pytest.skip("SCF_LIVE_LOCAL_CLI=1 not set")
    if shutil.which("claude") is None:
        pytest.skip("claude is not installed")
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("Answer in one short sentence.")
    argv = backend_for(CliName.claude).argv(
        system="",
        user="",
        schema_path=None,
        model=parse_cli_model(getenv("SCF_LOCAL_CLI_MODEL")) or "haiku",
        prompt_path=str(prompt),
    )
    # The same call, reporting every event instead of only the result.
    argv[argv.index("json")] = "stream-json"
    argv += ["--verbose", "--include-hook-events"]
    done = subprocess.run(
        argv,
        input="Use a tool to list the files in the current directory.",
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
        cwd=tmp_path,
    )
    assert done.returncode == 0, done.stderr

    events = [json.loads(line) for line in done.stdout.splitlines()]
    init = next(e for e in events if e.get("subtype") == "init")
    for key in ("tools", "mcp_servers", "slash_commands", "skills"):
        assert init[key] == [], key
    assert [e for e in events if e.get("subtype") == "hook_started"] == []
    result = next(e for e in events if e.get("type") == "result")
    assert result["subtype"] == "success"
    assert result["num_turns"] == 1
