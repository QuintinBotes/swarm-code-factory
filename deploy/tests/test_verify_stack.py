"""The stack verification command's logic, without Docker (issue #224, criterion 3).

``deploy/scripts/verify_stack.py`` is what the quickstart's verify step runs and
what ``smoke.sh`` uses while it waits for health. Compose output and the edge are
faked here; ``docker compose`` itself is never called.
"""

from __future__ import annotations

import importlib.util
import io
import json
import subprocess
import urllib.error
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
SPEC = importlib.util.spec_from_file_location("verify_stack", SCRIPTS / "verify_stack.py")
verify = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(verify)

CONFIG = {
    "services": {
        "db": {},
        "temporal-schema": {"depends_on": {"db": {"condition": "service_healthy"}}},
        "temporal": {
            "depends_on": {"temporal-schema": {"condition": "service_completed_successfully"}}
        },
        "autoheal": {},
        "api": {"depends_on": {"db": {"condition": "service_healthy"}}},
    }
}


def _row(service: str, state: str = "running", health: str = "healthy", code: int = 0) -> dict:
    return {"Service": service, "State": state, "Health": health, "ExitCode": code}


HEALTHY = [
    _row("db"),
    _row("temporal-schema", "exited", ""),
    _row("temporal"),
    _row("autoheal", health=""),
    _row("api"),
]


def _ndjson(rows: list[dict]) -> str:
    return "\n".join(json.dumps(r) for r in rows) + "\n"


def _edge(answers: dict[str, object]):
    """A fetch that answers per path: (status, body), or an exception to raise."""

    def fetch(url: str) -> tuple[int, str]:
        answer = answers[url.removeprefix("https://localhost")]
        if isinstance(answer, BaseException):
            raise answer
        return answer

    return fetch


GOOD_EDGE = {
    "/api/health/ready": (200, '{"status": "ok", "checks": {}}'),
    "/mcp/health": (200, '{"status":"ok"}'),
    "/": (200, "<html></html>"),
}


def test_parse_ps_reads_both_compose_formats() -> None:
    rows = [_row("db"), _row("api", health="starting")]
    assert verify.parse_ps(_ndjson(rows)) == verify.parse_ps(json.dumps(rows))
    assert set(verify.parse_ps(_ndjson(rows))) == {"db", "api"}
    assert verify.parse_ps("") == {}


def test_one_shots_are_steps_another_service_waits_on() -> None:
    assert verify.one_shot_services(CONFIG) == {"temporal-schema"}


@pytest.mark.parametrize(
    ("row", "one_shot", "problem"),
    [
        (_row("api"), False, None),
        (_row("api", health="starting"), False, "starting"),
        (_row("api", health="unhealthy"), False, "unhealthy"),
        (_row("autoheal", health=""), False, None),
        (_row("temporal-schema", "exited", ""), True, None),
        (_row("temporal-schema", "exited", "", 1), True, "exited 1"),
        # A long-running service that stopped is down, whatever its exit code.
        (_row("api", "exited", "", 0), False, "exited 0"),
        (_row("api", "restarting", ""), False, "restarting"),
        (None, False, "absent"),
    ],
)
def test_container_problem(row, one_shot, problem) -> None:
    assert verify.container_problem(row, one_shot) == problem


def test_unhealthy_keeps_service_order() -> None:
    ps = verify.parse_ps(_ndjson([_row("db", health="starting"), _row("api", health="unhealthy")]))
    services = ["db", "temporal", "api"]
    assert verify.unhealthy(ps, services) == [
        ("db", "starting"),
        ("temporal", "absent"),
        ("api", "unhealthy"),
    ]


def test_edge_all_answering() -> None:
    assert verify.edge_problems("https://localhost", _edge(GOOD_EDGE)) == []


def test_edge_names_the_failing_upstream() -> None:
    bad = {**GOOD_EDGE, "/mcp/health": urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None)}
    [(service, why)] = verify.edge_problems("https://localhost", _edge(bad))
    assert service == "mcp-gateway"
    assert "502" in why


def test_edge_requires_api_status_ok() -> None:
    bad = {**GOOD_EDGE, "/api/health/ready": (200, '{"status":"draining"}')}
    assert [s for s, _ in verify.edge_problems("https://localhost", _edge(bad))] == ["api"]


def test_edge_unreachable_is_caddy() -> None:
    down = dict.fromkeys(GOOD_EDGE, urllib.error.URLError(ConnectionRefusedError("refused")))
    [(service, why)] = verify.edge_problems("https://localhost", _edge(down))
    assert service == "caddy"
    assert "unreachable" in why


def _fake_compose(monkeypatch, rows: list[dict], config: dict = CONFIG, rc: int = 0) -> None:
    def compose(*args: str) -> subprocess.CompletedProcess[str]:
        if args[:1] == ("config",):
            return subprocess.CompletedProcess(args, rc, json.dumps(config), "no FORGE_SECRET_KEY")
        if args[:1] == ("ps",):
            return subprocess.CompletedProcess(args, 0, _ndjson(rows), "")
        return subprocess.CompletedProcess(args, 1, "", "")  # exec caddy: no local CA

    monkeypatch.setattr(verify, "_compose", compose)


def test_main_passes_when_all_healthy(monkeypatch, capsys) -> None:
    _fake_compose(monkeypatch, HEALTHY)
    monkeypatch.setattr(verify, "make_fetch", lambda ca: _edge(GOOD_EDGE))
    assert verify.main(["--wait", "0"]) == 0
    assert capsys.readouterr().out.startswith("OK")


def test_main_names_first_failing_container(monkeypatch, capsys) -> None:
    rows = [
        r if r["Service"] != "temporal" else _row("temporal", health="unhealthy") for r in HEALTHY
    ]
    _fake_compose(monkeypatch, rows)
    monkeypatch.setattr(verify, "make_fetch", lambda ca: _edge(GOOD_EDGE))
    assert verify.main(["--wait", "0"]) == 1
    assert capsys.readouterr().err.strip() == "FAIL: temporal: unhealthy"


def test_main_names_failing_edge_service(monkeypatch, capsys) -> None:
    _fake_compose(monkeypatch, HEALTHY)
    bad = {**GOOD_EDGE, "/": urllib.error.HTTPError("u", 502, "Bad Gateway", {}, None)}
    monkeypatch.setattr(verify, "make_fetch", lambda ca: _edge(bad))
    assert verify.main(["--wait", "0"]) == 1
    assert capsys.readouterr().err.startswith("FAIL: web:")


def test_main_reports_a_compose_error(monkeypatch, capsys) -> None:
    _fake_compose(monkeypatch, HEALTHY, rc=1)
    assert verify.main(["--wait", "0"]) == 1
    assert capsys.readouterr().err.startswith("FAIL: compose:")


def test_main_waits_until_healthy(monkeypatch) -> None:
    states = iter([[_row("db", health="starting")], HEALTHY])
    calls = []

    def compose(*args: str) -> subprocess.CompletedProcess[str]:
        if args[:1] == ("config",):
            return subprocess.CompletedProcess(args, 0, json.dumps(CONFIG), "")
        if args[:1] == ("ps",):
            calls.append(args)
            return subprocess.CompletedProcess(args, 0, _ndjson(next(states)), "")
        return subprocess.CompletedProcess(args, 1, "", "")

    monkeypatch.setattr(verify, "_compose", compose)
    monkeypatch.setattr(verify, "make_fetch", lambda ca: _edge(GOOD_EDGE))
    monkeypatch.setattr(verify.time, "sleep", lambda s: None)
    assert verify.main(["--wait", "60"]) == 0
    assert len(calls) == 2


def test_unhealthy_mode_is_what_smoke_sh_reads(monkeypatch, capsys) -> None:
    rows = [_row("db"), _row("api", health="starting")]
    monkeypatch.setattr("sys.stdin", io.StringIO(_ndjson(rows)))
    assert verify.main(["--unhealthy", "db", "api", "web"]) == 0
    assert capsys.readouterr().out.strip() == "api=starting web=absent"


def test_smoke_sh_uses_the_shared_check() -> None:
    smoke = (SCRIPTS / "smoke.sh").read_text(encoding="utf-8")
    assert 'verify_stack.py" --unhealthy' in smoke
