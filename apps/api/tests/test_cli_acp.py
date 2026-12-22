"""``scf-cli acp``: a scripted ACP client against a stubbed SCF server (#203)."""

from __future__ import annotations

import io
import json
import queue
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from scf_api import cli, cli_acp, cli_remote

SERVER = "https://scf.test/api"
TOKEN = "scf_user_" + "r" * 32
DECIDE = "scf_user_" + "d" * 32
ENV = {"SCF_URL": SERVER, "SCF_TOKEN": TOKEN, "DECIDER": DECIDE}
RUN = "11111111-1111-1111-1111-111111111111"
GATE = "22222222-2222-2222-2222-222222222222"


@pytest.fixture(autouse=True)
def fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_acp, "APPROVAL_POLL_SECONDS", 0.01)
    monkeypatch.setattr(cli_acp, "RECONNECT_SECONDS", 0.01)


def event(seq: int, kind: str, enforcement: str = "observed", **payload: Any) -> dict[str, Any]:
    return {
        "run_id": RUN,
        "seq": seq,
        "type": kind,
        "summary": f"{kind} {seq}",
        "enforcement": enforcement,
        "observed_by": "forge",
        "enforceable": enforcement == "gated",
        "payload": payload,
    }


def sse(*events: dict[str, Any]) -> bytes:
    text = ""
    for e in events:
        body = json.dumps(e, ensure_ascii=False)
        text += f"id: {e['seq']}\nevent: {e['type']}\ndata: {body}\n\n"
    return text.encode()


DONE = event(99, "thread.completed")


class Server:
    """A stub SCF: one run, scripted event streams, and at most one approval."""

    def __init__(self, *streams: bytes | Callable[[], bytes]) -> None:
        self.streams = list(streams)
        self.requests: list[httpx.Request] = []
        self.pending: list[dict[str, Any]] = []
        self.mine = True
        self.decision_status = 200
        self.run_status = "running"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/api")
        if (request.method, path) == ("POST", "/agent/runs"):
            return httpx.Response(202, json={"run_id": RUN})
        if path == f"/agent/runs/{RUN}/events":
            stream = self.streams.pop(0) if self.streams else b": keepalive\n\n"
            return httpx.Response(200, content=stream() if callable(stream) else stream)
        if path == f"/agent/runs/{RUN}":
            return httpx.Response(200, json={"status": self.run_status})
        if path == "/approvals":
            wanted = request.url.params["mine"] == "false" or self.mine
            return httpx.Response(200, json=self.pending if wanted else [])
        if path == f"/approvals/{GATE}/decision":
            self.pending = []
            return httpx.Response(self.decision_status, json={"detail": "x"})
        return httpx.Response(404, json={"detail": path})

    def calls(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if (r.method, r.url.path) == (method, "/api" + path)]


class Client(io.StringIO):
    """The ACP client: its ``write`` reads the shim's output, its ``readline`` feeds it."""

    def __init__(self, react: Callable[[Client, dict[str, Any]], None] | None = None) -> None:
        super().__init__()
        self.lines: queue.Queue[str] = queue.Queue()
        self.got: list[dict[str, Any]] = []
        self.react = react

    def write(self, text: str) -> int:
        for line in text.splitlines():
            message = json.loads(line)  # anything but a protocol message fails here
            assert message["jsonrpc"] == "2.0"
            self.got.append(message)
            if message.get("id") == 1 and "result" in message:
                self.session = message["result"]["sessionId"]
                self.prompt(2)
            if self.react is not None:
                self.react(self, message)
            if message.get("id") == 2:
                self.lines.put("")
        return len(text)

    def readline(self, *_: Any) -> str:
        return self.lines.get(timeout=10)

    def send(self, **message: Any) -> None:
        self.lines.put(json.dumps({"jsonrpc": "2.0", **message}) + "\n")

    def prompt(self, request_id: int, text: str = "fix it") -> None:
        params = {"sessionId": self.session, "prompt": [{"type": "text", "text": text}]}
        self.send(id=request_id, method="session/prompt", params=params)

    def answer(self, message: dict[str, Any], option: str) -> None:
        outcome = {"outcome": "selected", "optionId": option}
        self.send(id=message["id"], result={"outcome": outcome})

    def updates(self) -> list[dict[str, Any]]:
        return [m["params"]["update"] for m in self.got if m.get("method") == "session/update"]

    def asked(self) -> list[dict[str, Any]]:
        return [m for m in self.got if m.get("method") == "session/request_permission"]

    def reply(self, request_id: int) -> dict[str, Any]:
        (found,) = [m for m in self.got if m.get("id") == request_id and "method" not in m]
        return found


def drive(server: Server, client: Client, *argv: str) -> str:
    client.send(id=1, method="session/new", params={"cwd": "/", "mcpServers": []})
    err = io.StringIO()
    args = cli.build_parser().parse_args(["acp", *argv])
    code = cli_acp.run(
        args, env=ENV, stdin=client, out=client, err=err, transport=httpx.MockTransport(server)
    )
    assert code == 0
    everything = json.dumps(client.got) + err.getvalue()
    assert TOKEN not in everything and DECIDE not in everything
    return err.getvalue()


def talk(*lines: str) -> list[dict[str, Any]]:
    """Send raw lines with no server behind them; the messages that come back."""
    out = io.StringIO()
    code = cli_acp.run(
        cli.build_parser().parse_args(["acp"]),
        env=ENV,
        stdin=io.StringIO("".join(line + "\n" for line in lines)),
        out=out,
        err=io.StringIO(),
        transport=httpx.MockTransport(Server()),
    )
    assert code == 0
    return [json.loads(line) for line in out.getvalue().splitlines()]


@pytest.mark.parametrize("version", [1, 7])
def test_initialize_answers_with_the_pinned_version(version: int) -> None:
    (got,) = talk(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {"protocolVersion": version},
            }
        )
    )
    assert got["result"]["protocolVersion"] == cli_acp.PROTOCOL_VERSION == 1
    assert got["result"]["agentCapabilities"]["loadSession"] is False


def test_bad_input_gets_json_rpc_errors_and_notifications_get_none() -> None:
    got = talk(
        "not json",
        "[]",
        '{"jsonrpc": "2.0", "id": 3, "method": "fs/nope"}',
        '{"jsonrpc": "2.0", "method": "some/notification"}',
        '{"jsonrpc": "2.0", "id": 4, "method": "session/prompt", "params": {"sessionId": "x"}}',
    )
    assert [(m["id"], m["error"]["code"]) for m in got] == [
        (None, -32700),
        (None, -32600),
        (3, -32601),
        (4, -32602),
    ]


def test_a_prompt_is_one_run_and_its_events_arrive_in_order_with_their_provenance() -> None:
    server = Server(
        sse(
            event(1, "thread.started", "gated"),
            event(2, "agent.message", text="line one\u2028and\x85two"),
            event(3, "tool.requested", tool="grep", arguments={"q": "x"}),
            event(4, "permission.granted", "gated", tool="grep"),
            event(5, "tool.completed", "gated", tool="grep", ok=True, output="hit"),
            event(6, "tool.requested", tool="rm"),
            event(7, "permission.denied", "gated", tool="rm"),
            DONE,
        )
    )
    client = Client()
    drive(server, client)

    (start,) = server.calls("POST", "/agent/runs")
    assert json.loads(start.content) == {"objective": "fix it"}
    updates = client.updates()
    meta = [u["_meta"]["scf"] for u in updates]
    assert [m["seq"] for m in meta] == [1, 2, 3, 4, 5, 6, 7, 99]
    assert {m["observed_by"] for m in meta} == {"forge"}
    assert [m["enforcement"] for m in meta][:4] == ["gated", "observed", "observed", "gated"]
    assert updates[1]["sessionUpdate"] == "agent_message_chunk"
    assert updates[1]["content"]["text"] == "line one\u2028and\x85two"
    call = [(u["sessionUpdate"], u["toolCallId"], u["status"]) for u in updates[2:7]]
    assert call == [
        ("tool_call", f"{RUN}:3", "pending"),
        ("tool_call_update", f"{RUN}:3", "in_progress"),
        ("tool_call_update", f"{RUN}:3", "completed"),
        ("tool_call", f"{RUN}:6", "pending"),
        ("tool_call_update", f"{RUN}:6", "failed"),
    ]
    assert client.got[-1] == client.reply(2)  # the answer comes after every update
    assert client.reply(2)["result"]["stopReason"] == "end_turn"


def test_a_failed_run_ends_the_turn_as_not_done() -> None:
    client = Client()
    drive(Server(sse(event(1, "thread.failed", error="boom"))), client)
    result = client.reply(2)["result"]
    assert result["stopReason"] == "refusal"
    assert result["_meta"]["scf"]["status"] == "failed"


def _until_decided(server: Server) -> Callable[[], bytes]:
    return lambda: sse(DONE) if server.calls("POST", f"/approvals/{GATE}/decision") else b""


GATE_ROW = {"id": GATE, "gate_type": "pr", "title": "ship it", "risk_level": "low"}


@pytest.mark.parametrize("option", ["approve", "reject"])
@pytest.mark.parametrize(("status", "said"), [(200, "recorded"), (409, "already decided")])
def test_a_pending_approval_is_asked_once_and_decided_once(
    option: str, status: int, said: str
) -> None:
    server = Server()
    server.streams = [_until_decided(server)] * 500
    server.pending = [GATE_ROW]
    server.decision_status = status

    def react(client: Client, message: dict[str, Any]) -> None:
        if message.get("method") == "session/request_permission":
            client.answer(message, option)

    client = Client(react)
    drive(server, client, "--decide-token-env", "DECIDER")

    (asked,) = client.asked()
    assert asked["params"]["toolCall"]["title"] == "ship it"
    assert [o["optionId"] for o in asked["params"]["options"]] == ["approve", "reject"]
    (posted,) = server.calls("POST", f"/approvals/{GATE}/decision")
    assert json.loads(posted.content) == {"decision": option}
    assert posted.headers["authorization"] == f"Bearer {DECIDE}"
    (start,) = server.calls("POST", "/agent/runs")
    assert start.headers["authorization"] == f"Bearer {TOKEN}"
    lists = server.calls("GET", "/approvals")
    assert {r.url.params["agent_run_id"] for r in lists} == {RUN}
    assert any(said in u["content"]["text"] for u in client.updates() if "content" in u)


def _after(server: Server, polls: int) -> Callable[[], bytes]:
    return lambda: sse(DONE) if len(server.calls("GET", "/approvals")) > polls else b""


def test_an_approval_for_someone_else_is_told_and_never_asked() -> None:
    server = Server()
    server.streams = [_after(server, 6)] * 500
    server.pending, server.mine = [GATE_ROW], False
    client = Client()
    drive(server, client)
    assert client.asked() == []
    told = [u for u in client.updates() if "someone else" in u["content"]["text"]]
    assert len(told) == 1


def test_a_dismissed_question_and_one_decided_elsewhere_post_no_decision() -> None:
    server = Server()
    server.streams = [_after(server, 6)] * 500
    server.pending = [GATE_ROW]

    def dismiss(client: Client, message: dict[str, Any]) -> None:
        if message.get("method") == "session/request_permission":
            client.send(id=message["id"], result={"outcome": {"outcome": "cancelled"}})

    client = Client(dismiss)
    drive(server, client)
    assert len(client.asked()) == 1
    assert server.calls("POST", f"/approvals/{GATE}/decision") == []

    other = Server()
    other.streams = [_after(other, 6)] * 500
    other.pending = [GATE_ROW]

    def elsewhere(client: Client, message: dict[str, Any]) -> None:
        if message.get("method") == "session/request_permission":
            client.question = message
            other.pending = []
        elif "decided elsewhere" in json.dumps(message):
            client.answer(client.question, "approve")  # too late

    client = Client(elsewhere)
    drive(other, client)
    assert any("decided elsewhere" in json.dumps(u) for u in client.updates())
    assert other.calls("POST", f"/approvals/{GATE}/decision") == []


def test_permission_events_are_shown_as_gated_and_never_asked() -> None:
    kinds = ("permission.granted", "permission.denied", "permission.requested")
    events = [event(i, kind, "gated", tool="t") for i, kind in enumerate(kinds, 1)]
    client = Client()
    drive(Server(sse(*events, DONE)), client)
    assert client.asked() == []
    shown = client.updates()[:3]
    assert [u["_meta"]["scf"]["enforcement"] for u in shown] == ["gated"] * 3
    assert [u["status"] for u in shown] == ["in_progress", "failed", "failed"]


def test_a_dropped_stream_resumes_with_no_gap_and_no_duplicate() -> None:
    first = sse(event(1, "agent.message", text="a"), event(2, "agent.message", text="b"))
    cut = sse(event(3, "agent.message", text="c"))[:-10]  # the connection died mid-event

    def drop() -> bytes:
        raise httpx.ReadError("gone")

    server = Server(
        first + cut,
        drop,
        b": keepalive\n\n",
        sse(event(2, "agent.message", text="b"), event(3, "agent.message", text="c"), DONE),
    )
    client = Client()
    drive(server, client)
    assert [u["_meta"]["scf"]["seq"] for u in client.updates()] == [1, 2, 3, 99]
    resumed = [
        r.headers.get("last-event-id") for r in server.calls("GET", f"/agent/runs/{RUN}/events")
    ]
    assert resumed == [None, "2", "2", "2"]
    assert len(server.calls("POST", "/agent/runs")) == 1


def test_a_run_that_ended_without_a_terminal_event_still_ends_the_turn() -> None:
    server = Server(sse(event(1, "agent.message", text="a")))
    server.run_status = "cancelled"
    client = Client()
    drive(server, client)
    assert client.reply(2)["result"]["stopReason"] == "refusal"


def test_a_second_prompt_is_refused_while_the_run_is_active_and_cancel_ends_the_turn() -> None:
    server = Server(sse(event(1, "agent.message", text="working")))

    def react(client: Client, message: dict[str, Any]) -> None:
        if "working" in json.dumps(message):
            client.prompt(3)
        if message.get("id") == 3:
            client.send(method="session/cancel", params={"sessionId": client.session})

    client = Client(react)
    drive(server, client)
    assert client.reply(3)["error"]["code"] == -32600
    assert client.reply(2)["result"] == {"stopReason": "cancelled"}
    assert "continues on the SCF server" in client.updates()[-1]["content"]["text"]
    assert len(server.calls("POST", "/agent/runs")) == 1


def test_a_cancel_sent_with_the_prompt_is_answered() -> None:
    def react(client: Client, message: dict[str, Any]) -> None:
        if message.get("id") == 1:
            client.send(method="session/cancel", params={"sessionId": client.session})

    client = Client(react)
    drive(Server(), client)
    assert client.reply(2)["result"] == {"stopReason": "cancelled"}


def test_a_run_works_on_the_repository_and_task_the_command_names() -> None:
    server, client = Server(sse(DONE)), Client()
    drive(server, client, "--repo", "acme/widgets", "--task-id", GATE)
    (start,) = server.calls("POST", "/agent/runs")
    assert json.loads(start.content) == {
        "objective": "fix it",
        "repo_targets": [{"repo": "acme/widgets"}],
        "task_id": GATE,
    }


def test_a_governed_run_is_followed_from_before_its_agent_starts() -> None:
    server, waits = Server(sse(event(1, "agent.message", text="a"), DONE)), [404, 404]

    def governed(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events") and waits:
            return httpx.Response(waits.pop())
        answer = server(request)
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": RUN, "workflow_run_id": GATE})
        return answer

    client = Client()
    drive(governed, client, "--repo", "acme/widgets", "--task-id", GATE)  # type: ignore[arg-type]
    assert client.reply(2)["result"]["stopReason"] == "end_turn"
    texts = [u["content"]["text"] for u in client.updates()]
    assert texts[:2] == ["This run waits for its workflow. Decide its approvals in SCF.", "a"]


def _governed(states: list[str], then: Server) -> Callable[[httpx.Request], httpx.Response]:
    """A run no agent has started: its workflow goes through ``states``, then ``then`` answers."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(202, json={"run_id": RUN, "workflow_run_id": GATE})
        if states and request.url.path.endswith("/events"):
            return httpx.Response(404)
        if states and request.url.path.endswith(f"/agent/runs/{RUN}"):
            state = states[0] if states[0] in cli_acp._WORKFLOW_ENDED else states.pop(0)
            body = {"status": "pending", "artifacts": {"workflow_state": state}}
            return httpx.Response(200, json=body)
        return then(request)

    return handler


@pytest.mark.parametrize(
    ("state", "status", "how"),
    [
        ("cancelled", "cancelled", "was cancelled"),  # by a person, or by a rejected plan
        ("failed", "failed", "failed"),  # such as at admission
        ("needs_human_input", "escalated", "stopped and needs a person"),
    ],
)
def test_a_workflow_that_ends_before_its_agent_ends_the_turn(
    state: str, status: str, how: str
) -> None:
    client = Client()
    drive(_governed(["plan_review", state], Server()), client)  # type: ignore[arg-type]
    result = client.reply(2)["result"]
    assert (result["stopReason"], result["_meta"]["scf"]["status"]) == ("refusal", status)
    said = [u["content"]["text"] for u in client.updates()][1:]
    assert said == [f"The run's workflow {how} before an agent started. See the run in SCF."]


def test_a_rejected_spec_keeps_the_turn_because_its_workflow_asks_again() -> None:
    client = Client()
    states = ["spec_review", "clarification", "spec_review", "executing"]
    drive(_governed(states, Server(sse(DONE))), client)  # type: ignore[arg-type]
    assert client.reply(2)["result"]["stopReason"] == "end_turn"


def test_a_run_nobody_knows_ends_the_turn() -> None:
    server = Server()

    def gone(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404) if request.url.path.endswith("/events") else server(request)

    client = Client()
    drive(gone, client)  # type: ignore[arg-type]
    assert "cannot follow run" in client.reply(2)["error"]["message"]


def test_a_refused_run_is_a_json_rpc_error() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        return httpx.Response(402, json={"detail": "the cap is spent"})

    client = Client()
    err = drive(refuse, client)  # type: ignore[arg-type]
    assert "the cap is spent" in client.reply(2)["error"]["message"]
    assert "the cap is spent" in err


@pytest.mark.parametrize(
    ("env", "argv", "message"),
    [
        ({"SCF_TOKEN": TOKEN}, [], "set SCF_URL"),
        ({"SCF_URL": SERVER}, [], "set the SCF_TOKEN environment variable"),
        ({"SCF_URL": SERVER, "SCF_TOKEN": TOKEN}, ["--decide-token-env", "NOPE"], "set the NOPE"),
    ],
)
def test_missing_configuration_exits_with_the_configuration_code(
    env: dict[str, str],
    argv: list[str],
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    for name in ("SCF_URL", "SCF_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert cli.main(["acp", *argv]) == cli_remote.EXIT_CONFIG
    out, err = capsys.readouterr()
    assert out == ""
    assert message in err and TOKEN not in err
