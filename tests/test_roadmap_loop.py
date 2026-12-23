"""``scripts/roadmap-loop.sh``: the roadmap queue, served by Orbit or by SCF (#201).

The script runs against a fake ``gh`` on ``PATH`` that keeps GitHub's side in one JSON
file, applies ``--jq`` with the real ``jq`` and logs every call. ``sleep`` is faked too.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from scf_contracts.legacy_names import RUN_LABEL
from scf_integrations.pm.sync_engine import run_comment_marker

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "roadmap-loop.sh"
BOT = "scf-factory[bot]"
TOKEN = "ghp_" + "x" * 36
RUN = "0f0e0d0c-0b0a-4908-8706-050403020100"
REPO_URL = "https://github.com/acme/widgets"
VERIFIED = "Attestation: **verified**. Recorded checks: **passed**."

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the fake gh needs jq")

FAKE_GH = f"""#!{sys.executable}
import json, os, pathlib, re, subprocess, sys
args = sys.argv[1:]
home = pathlib.Path(__file__).parent
state = json.loads((home / "state.json").read_text())
with (home / "calls.log").open("a") as log:
    log.write("gh " + " ".join(a for a in args if len(a) < 100) + "\\n")
issues = state["issues"]
if args[:2] == ["issue", "list"]:
    answer = [dict(i, number=int(n)) for n, i in issues.items() if i["state"] == "OPEN"]
elif args[:2] == ["issue", "view"]:
    answer = issues[args[2]]
elif args[:2] == ["pr", "view"]:
    answer = {{"state": state["prs"][args[2]]}}
elif args[:2] == ["issue", "edit"]:
    label = args[args.index("--add-label") + 1]
    issue = issues[args[2]]
    if label not in [l["name"] for l in issue["labels"]]:
        issue["labels"].append({{"name": label}})
        issue["events"].append(
            {{"event": "labeled", "label": {{"name": label}}, "created_at": "2026-12-23T10:00:00Z"}}
        )
elif args[:2] == ["issue", "close"]:
    issues[args[2]]["state"] = "CLOSED"
elif args[0] == "api":
    number, kind = re.search(r"issues/(\\d+)/(comments|events)", args[1]).groups()
    if kind == "comments" and state.get("fail_comments", 0) > 0:
        state["fail_comments"] -= 1
        (home / "state.json").write_text(json.dumps(state))
        sys.exit(1)
    answer = issues[number][kind]
else:
    sys.exit("unexpected call")
(home / "state.json").write_text(json.dumps(state))
if "--jq" in args:
    jq = ["jq", "-r", args[args.index("--jq") + 1]]
    sys.exit(subprocess.run(jq, input=json.dumps(answer), text=True).returncode)
"""


def _comment(
    state: str = "awaiting_review",
    *proof: str,
    author: str = BOT,
    at: str = "2026-12-23T11:00:00Z",
    marker: str = run_comment_marker(RUN),
) -> dict[str, Any]:
    body = [f"SCF workflow run `{RUN}` reached state **{state}**.", *proof, marker]
    return {
        "user": {"login": author},
        "created_at": at,
        "html_url": f"{REPO_URL}/issues/1#issuecomment-9",
        "body": "\n\n".join(body),
    }


def _pr(number: int, repo: str = REPO_URL) -> str:
    return f"Pull request: {repo}/pull/{number}"


def _issue(*comments: dict[str, Any], body: str = "", labels: tuple[str, ...] = ()) -> dict:
    return {
        "state": "OPEN",
        "body": body,
        "labels": [{"name": name} for name in labels],
        "milestone": {"title": "M5 Proof"},
        "comments": list(comments),
        "events": [],
    }


class Queue:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.state: dict[str, Any] = {"issues": {}, "prs": {}}
        for name, text in {
            "gh": FAKE_GH,
            "sleep": '#!/bin/sh\necho "sleep $1" >> "$LOG"\n',
        }.items():
            (home / name).write_text(text)
            (home / name).chmod(0o755)

    def run(self, *args: str, **env: str) -> subprocess.CompletedProcess[str]:
        (self.home / "state.json").write_text(json.dumps(self.state))
        result = subprocess.run(
            ["/bin/bash", str(SCRIPT), *args],
            env={
                "PATH": f"{self.home}{os.pathsep}{os.environ['PATH']}",
                "LOG": str(self.home / "calls.log"),
                "GH_TOKEN": TOKEN,
                "COMMENT_AUTHOR": BOT,
                "MAX_WAIT_SECONDS": "1200",
                **env,
            },
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.state = json.loads((self.home / "state.json").read_text())
        assert TOKEN not in result.stdout + result.stderr
        return result

    @property
    def calls(self) -> list[str]:
        log = self.home / "calls.log"
        return log.read_text().splitlines() if log.exists() else []

    def labels(self, number: int) -> list[str]:
        return [label["name"] for label in self.state["issues"][str(number)]["labels"]]


@pytest.fixture
def queue(tmp_path: Path) -> Queue:
    return Queue(tmp_path)


@pytest.mark.parametrize("mode", [(), ("--scf",)])
def test_dry_run_prints_the_same_next_issue_in_either_mode_and_changes_nothing(
    queue: Queue, mode: tuple[str, ...]
) -> None:
    queue.state["issues"] = {
        "1": _issue(labels=("owner-decision",)),
        "2": _issue(labels=("needs-credentials",)),
        "3": _issue(labels=("blocked",)),
        "4": _issue(body="- Depends on: #1, #9"),
        "5": _issue(body="- Depends on: #9"),
        "6": _issue(),
        "9": {**_issue(), "state": "CLOSED"},
    }
    result = queue.run(*mode, "--dry-run")
    assert (result.returncode, result.stdout) == (0, "5\n")
    assert not [c for c in queue.calls if "edit" in c or "close" in c]


def test_a_verified_merged_pull_request_moves_the_queue_to_the_next_issue(queue: Queue) -> None:
    queue.state["issues"] = {
        "1": _issue(_comment("awaiting_review", _pr(7), VERIFIED)),
        "2": _issue(
            _comment("awaiting_review", _pr(8), VERIFIED),
            _comment("closed", _pr(8), VERIFIED),
            body="- Depends on: #1",
        ),
    }
    queue.state["prs"] = {"7": "MERGED", "8": "MERGED"}

    result = queue.run("--scf")

    assert result.returncode == 0, result.stderr
    assert "PR #7 delivered #1" in result.stdout and "PR #8 delivered #2" in result.stdout
    assert queue.labels(1) == queue.labels(2) == [RUN_LABEL]
    edits = [c for c in queue.calls if c.startswith(("gh issue edit", "gh issue close"))]
    assert [" ".join(c.split()[2:4]) for c in edits] == ["edit 1", "close 1", "edit 2", "close 2"]


GOOD = (_pr(7), VERIFIED)
NOT_VERIFIED = "Attestation: **not verified**."
CHECKS_FAILED = "Attestation: **verified**. Recorded checks: **not passed**."


@pytest.mark.parametrize(
    ("comments", "says"),
    [
        ([_comment("failed", NOT_VERIFIED)], "state failed"),
        ([_comment("needs_human_input", *GOOD)], "state needs_human_input"),
        ([_comment("awaiting_review", _pr(7), NOT_VERIFIED)], "unverified"),
        ([_comment("awaiting_review", _pr(7), CHECKS_FAILED)], "unverified"),
        ([_comment("awaiting_review", _pr(7))], "unverified"),
        ([_comment("awaiting_review", VERIFIED)], "without one pull request"),
        ([_comment("awaiting_review", _pr(7, f"{REPO_URL}-x"), VERIFIED)], "without one pull"),
        ([_comment("awaiting_review", *GOOD), _comment("cancelled", *GOOD)], "state cancelled"),
        # Nothing here is SCF's word on this run, so the wait runs out.
        ([], "after 1200 seconds"),
        ([_comment("awaiting_review", *GOOD, author="mallory")], "after 1200 seconds"),
        ([_comment("awaiting_review", *GOOD, author="scf-factory")], "after 1200 seconds"),
        ([_comment("awaiting_review", *GOOD, marker="no marker")], "after 1200 seconds"),
        ([_comment("awaiting_review", *GOOD, at="2026-12-22T11:00:00Z")], "after 1200 seconds"),
    ],
)
def test_anything_else_blocks_the_issue_and_starts_no_other(
    queue: Queue, comments: list[dict[str, Any]], says: str
) -> None:
    queue.state["issues"] = {"1": _issue(*comments), "2": _issue()}
    queue.state["prs"] = {"7": "MERGED"}

    result = queue.run("--scf")

    assert result.returncode == 1
    assert says in result.stderr
    assert queue.labels(1) == [RUN_LABEL, "blocked"]
    assert queue.labels(2) == [] and queue.state["issues"]["1"]["state"] == "OPEN"


@pytest.mark.parametrize(
    ("pull_request", "says"), [("OPEN", "after 1200 seconds"), ("CLOSED", "closed unmerged")]
)
def test_a_pull_request_that_is_not_merged_stops_the_queue(
    queue: Queue, pull_request: str, says: str
) -> None:
    queue.state["issues"] = {"1": _issue(_comment("awaiting_review", *GOOD)), "2": _issue()}
    queue.state["prs"] = {"7": pull_request}
    result = queue.run("--scf")
    assert result.returncode == 1 and says in result.stderr
    assert "blocked" in queue.labels(1) and queue.labels(2) == []


def test_waiting_pauses_between_calls_and_survives_a_failed_one(queue: Queue) -> None:
    queue.state["issues"] = {"1": _issue(_comment("awaiting_review", *GOOD))}
    queue.state |= {"prs": {"7": "MERGED"}, "fail_comments": 2}

    assert queue.run("--scf", POLL_SECONDS="60").returncode == 0

    labelled = next(i for i, c in enumerate(queue.calls) if c.startswith("gh issue edit"))
    merged = next(i for i, c in enumerate(queue.calls) if c.startswith("gh pr view"))
    waiting = queue.calls[labelled + 1 : merged + 1]
    assert waiting[::2] == ["sleep 60"] * 5
    assert all(c.startswith("gh ") for c in waiting[1::2])


@pytest.mark.parametrize(
    "env", [{"COMMENT_AUTHOR": ""}, {"COMMENT_AUTHOR": 'x" or true'}, {"POLL_SECONDS": "5"}]
)
def test_a_bad_setting_starts_nothing(queue: Queue, env: dict[str, str]) -> None:
    queue.state["issues"] = {"1": _issue()}
    assert queue.run("--scf", **env).returncode == 2
    assert queue.calls == []


def test_an_unreadable_issue_is_not_taken_for_one_without_dependencies(queue: Queue) -> None:
    queue.state["issues"] = {"1": _issue()}
    del queue.state["issues"]["1"]["body"]
    (queue.home / "gh").write_text(
        FAKE_GH.replace("answer = issues[args[2]]", 'sys.exit("HTTP 502")')
    )
    assert "no runnable roadmap issue" in queue.run("--scf").stdout
    assert queue.labels(1) == []


def test_the_orbit_mode_still_hands_the_issue_to_orbit_and_blocks_on_failure(
    queue: Queue, tmp_path: Path
) -> None:
    for name, text in {"git": "exit 0", "orbit": 'echo "orbit $*" >> "$LOG"; exit 1'}.items():
        (queue.home / name).write_text(f"#!/bin/sh\n{text}\n")
        (queue.home / name).chmod(0o755)
    (queue.home / "gh").write_text(
        FAKE_GH.replace('sys.exit("unexpected call")', 'answer = [{"number": 3}]')
    )
    queue.state["issues"] = {"1": {**_issue(body="b"), "title": "t"}}
    result = queue.run()
    assert result.returncode == 1 and "labelled blocked" in result.stdout
    assert "orbit run --foreground --goal -" in queue.calls
    assert queue.labels(1) == ["blocked"]
