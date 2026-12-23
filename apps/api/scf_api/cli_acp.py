"""``scf-cli acp``: SCF as an Agent Client Protocol agent over stdio (spec L seam 6).

An ACP client starts this command and sends a prompt. The prompt starts one run on the
SCF server, the run's events reach the client as session updates, and an approval SCF
holds for the user is asked in the client and recorded in SCF. The shim decides nothing
itself: a tool call SCF's policy already decided is shown, never asked about.

Standard output carries protocol messages only. See ``docs/integrations/acp.md``.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import sys
import threading
import uuid
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from typing import Any, TextIO

import httpx

from scf_api.cli_remote import (
    DEFAULT_TOKEN_ENV,
    EXIT_HTTP,
    EXIT_OK,
    RemoteError,
    server_url,
    token_from,
)

GROUP = "acp"
#: The one Agent Client Protocol version this shim speaks (ADR-0016: standards are pinned).
PROTOCOL_VERSION = 1

#: Seconds between looks at the run's pending approvals.
APPROVAL_POLL_SECONDS = 2.0
#: Seconds before a dropped event stream is opened again.
RECONNECT_SECONDS = 1.0
#: The server sends a keep-alive every 15 seconds; longer silence is a dead connection.
STREAM_READ_SECONDS = 60.0

_TERMINAL = {"thread.completed": "succeeded", "thread.failed": "failed"}
_FINISHED = frozenset({"succeeded", "failed", "escalated", "cancelled"})
#: The states a workflow ends in, as the run's status and in words. A rejected plan
#: cancels the run; a rejected spec does not end it, because SCF asks about the spec again.
_WORKFLOW_ENDED = {
    "cancelled": ("cancelled", "was cancelled"),
    "failed": ("failed", "failed"),
    "needs_human_input": ("escalated", "stopped and needs a person"),
}

_PARSE_ERROR, _INVALID_REQUEST, _NO_METHOD, _INVALID_PARAMS = -32700, -32600, -32601, -32602
_INTERNAL = -32603

_OPTIONS = [
    {"optionId": "approve", "name": "Approve", "kind": "allow_once"},
    {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
]


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass
class _Session:
    id: str
    turn: asyncio.Task[None] | None = None
    run_id: str | None = None
    #: The run waits inside a workflow (#276), so SCF may have no event of it yet.
    governed: bool = False
    #: The open tool call per tool name: run events name a tool, not a call id.
    calls: dict[str, str] = field(default_factory=dict)


def _detail(resp: httpx.Response) -> str:
    with contextlib.suppress(ValueError, AttributeError):
        return str(resp.json().get("detail", ""))
    return ""


def _transient(resp: httpx.Response) -> bool:
    return resp.status_code == 429 or resp.status_code >= 500


def _prompt_text(blocks: Any) -> str:
    """The objective: ACP requires an agent to take text and resource links."""
    parts: list[str] = []
    for block in blocks if isinstance(blocks, list) else []:
        kind = block.get("type") if isinstance(block, dict) else None
        if kind == "text":
            parts.append(str(block.get("text", "")))
        elif kind == "resource_link":
            parts.append(f"{block.get('name', '')} ({block.get('uri', '')})")
        else:
            raise _RpcError(_INVALID_PARAMS, f"unsupported prompt content: {kind}")
    text = "\n".join(parts).strip()
    if not text:
        raise _RpcError(_INVALID_PARAMS, "the prompt has no text")
    return text


async def _sse(resp: httpx.Response) -> AsyncIterator[str]:
    """The ``data`` of each complete event. Lines end at LF only: event JSON may hold
    other characters that ``str.splitlines`` (and so httpx's line reader) splits on."""
    buffer, data = b"", []
    async for chunk in resp.aiter_bytes():
        *lines, buffer = (buffer + chunk).split(b"\n")
        for raw in lines:
            line = raw.decode("utf-8", "replace").removesuffix("\r")
            if line.startswith("data:"):
                data.append(line[5:].removeprefix(" "))
            elif not line and data:
                yield "\n".join(data)
                data = []


class _Shim:
    def __init__(
        self,
        client: httpx.AsyncClient,
        decide_token: str,
        out: TextIO,
        err: TextIO,
        target: dict[str, Any],
    ) -> None:
        self._client = client
        #: What every run of this command works on: a repository, a board task, or neither.
        self._target = target
        self._decider = {"Authorization": f"Bearer {decide_token}"}
        self._out = out
        self._err = err
        self._sessions: dict[str, _Session] = {}
        self._asked: dict[str, asyncio.Future[dict[str, Any]]] = {}

    # -- the wire -------------------------------------------------------------- #

    def _send(self, message: dict[str, Any]) -> None:
        self._out.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
        self._out.flush()

    def _log(self, text: str) -> None:
        self._err.write(f"scf-cli acp: {text}\n")
        self._err.flush()

    def _fail(self, request_id: Any, code: int, message: str) -> None:
        self._send({"id": request_id, "error": {"code": code, "message": message}})

    def _update(self, session: _Session, update: dict[str, Any], **meta: Any) -> None:
        update = {**update, "_meta": {"scf": {"run_id": session.run_id, **meta}}}
        params = {"sessionId": session.id, "update": update}
        self._send({"method": "session/update", "params": params})

    def _say(self, session: _Session, text: str, **meta: Any) -> None:
        content = {"type": "text", "text": text}
        self._update(session, {"sessionUpdate": "agent_message_chunk", "content": content}, **meta)

    # -- requests from the client ---------------------------------------------- #

    def receive(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self._fail(None, _PARSE_ERROR, "not JSON")
            return
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            self._fail(None, _INVALID_REQUEST, "not a JSON-RPC 2.0 message")
            return
        request_id, method = message.get("id"), message.get("method")
        if method is None:
            asked = self._asked.pop(str(request_id), None)
            if asked is not None and not asked.done():
                asked.set_result(message)
            return
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        try:
            result = self._handle(str(method), params, request_id)
        except _RpcError as exc:
            if "id" in message:
                self._fail(request_id, exc.code, str(exc))
            return
        if result is not None and "id" in message:
            self._send({"id": request_id, "result": result})

    def _handle(self, method: str, params: dict[str, Any], request_id: Any) -> Any:
        """The result to send now, or ``None`` when there is none (yet)."""
        if method == "initialize":
            return {
                "protocolVersion": PROTOCOL_VERSION,
                "agentCapabilities": {"loadSession": False},
                "agentInfo": {"name": "scf", "title": "Swarm Code Factory", "version": "1"},
                "authMethods": [],
            }
        if method == "session/new":
            session = _Session(id=str(uuid.uuid4()))
            self._sessions[session.id] = session
            return {"sessionId": session.id}
        if method not in ("session/prompt", "session/cancel"):
            raise _RpcError(_NO_METHOD, f"unknown method {method}")
        found = self._sessions.get(str(params.get("sessionId")))
        if found is None:
            raise _RpcError(_INVALID_PARAMS, "unknown session")
        active = found.turn is not None and not found.turn.done()
        if method == "session/cancel":
            if active and found.turn is not None:
                # After the turn's first step: a task cancelled before it answers nothing.
                asyncio.get_running_loop().call_soon(found.turn.cancel)
            return None
        if active:
            raise _RpcError(_INVALID_REQUEST, "this session's run is still active")
        text = _prompt_text(params.get("prompt"))
        found.turn = asyncio.create_task(self._turn(found, text, request_id))
        return None

    # -- one prompt, one run ---------------------------------------------------- #

    async def _turn(self, session: _Session, text: str, request_id: Any) -> None:
        session.run_id, session.governed = None, False
        session.calls.clear()
        try:
            await self._start(session, text)
            assert session.run_id is not None
            if session.governed:
                text = "This run waits for its workflow. Decide its approvals in SCF."
                self._say(session, text)
            approvals = asyncio.create_task(self._approvals(session, session.run_id))
            try:
                status = await self._follow(session, session.run_id)
            finally:
                approvals.cancel()
                await asyncio.gather(approvals, return_exceptions=True)
        except asyncio.CancelledError:
            if session.run_id is None:
                self._say(session, "Cancelled. A run may already have started on the SCF server.")
            else:
                self._say(session, f"Run {session.run_id} continues on the SCF server.")
            self._send({"id": request_id, "result": {"stopReason": "cancelled"}})
        except RemoteError as exc:
            self._log(str(exc))
            self._fail(request_id, _INTERNAL, str(exc))
        except Exception as exc:  # the client always gets an answer to its prompt
            self._log(f"turn failed: {type(exc).__name__}")
            self._fail(request_id, _INTERNAL, "internal error")
        else:
            # ACP has no "failed" stop reason; ``refusal`` is its "did not do the work".
            stop = "end_turn" if status == "succeeded" else "refusal"
            meta = {"scf": {"run_id": session.run_id, "status": status}}
            self._send({"id": request_id, "result": {"stopReason": stop, "_meta": meta}})

    async def _start(self, session: _Session, text: str) -> None:
        try:  # never retried: a lost answer may still have started a run
            body = {"objective": text, **self._target}
            resp = await self._client.post("/agent/runs", json=body)
        except httpx.HTTPError as exc:
            raise RemoteError(f"cannot start a run: {type(exc).__name__}", EXIT_HTTP) from exc
        if resp.status_code >= 400:
            raise RemoteError(
                f"cannot start a run: {resp.status_code} {_detail(resp)}".strip(), EXIT_HTTP
            )
        started = resp.json()
        session.run_id = str(started["run_id"])
        session.governed = started.get("workflow_run_id") is not None

    async def _follow(self, session: _Session, run_id: str) -> str:
        """Forward every event once, in ``seq`` order, until the run ends; its status."""
        last, finished = 0, None
        while True:
            headers = {"Last-Event-ID": str(last)} if last else {}
            timeout = httpx.Timeout(self._client.timeout.connect, read=STREAM_READ_SECONDS)
            with contextlib.suppress(httpx.TransportError):
                async with self._client.stream(
                    "GET", f"/agent/runs/{run_id}/events", headers=headers, timeout=timeout
                ) as resp:
                    parked = session.governed and resp.status_code == 404
                    if resp.status_code >= 400 and not (_transient(resp) or parked):
                        raise RemoteError(
                            f"cannot follow run {run_id}: {resp.status_code}", EXIT_HTTP
                        )
                    if resp.status_code == 200:
                        async for data in _sse(resp):
                            event = json.loads(data)
                            if event["seq"] <= last:
                                continue
                            last = event["seq"]
                            self._forward(session, event)
                            if event["type"] in _TERMINAL:
                                return _TERMINAL[event["type"]]
            # No terminal event. A finished run stores it before its status, so one more
            # look after the run reads as finished sees everything there is.
            if finished is not None:
                return finished
            finished = await self._finished(session, run_id)
            if finished is None:
                await asyncio.sleep(RECONNECT_SECONDS)

    async def _finished(self, session: _Session, run_id: str) -> str | None:
        with contextlib.suppress(httpx.TransportError, ValueError):
            resp = await self._client.get(f"/agent/runs/{run_id}")
            if resp.status_code == 200:
                run = resp.json()
                # Only a run whose agent has not started names its workflow's state (#724).
                state = (run.get("artifacts") or {}).get("workflow_state")
                if state in _WORKFLOW_ENDED:
                    status, how = _WORKFLOW_ENDED[state]
                    text = f"The run's workflow {how} before an agent started. See the run in SCF."
                    self._say(session, text)
                    return status
                status = str(run.get("status"))
                return status if status in _FINISHED else None
        return None

    def _forward(self, session: _Session, event: dict[str, Any]) -> None:
        kind, payload = event["type"], event.get("payload") or {}
        meta = {key: event.get(key) for key in ("seq", "enforcement", "observed_by")}
        meta["type"] = kind
        if "gated_by" in payload:  # an event SCF did not observe names who gated it
            meta["gated_by"] = payload["gated_by"]
        tool = str(payload.get("tool", ""))
        if kind == "tool.requested":
            session.calls[tool] = f"{session.run_id}:{event['seq']}"
            self._update(
                session,
                {
                    "sessionUpdate": "tool_call",
                    "toolCallId": session.calls[tool],
                    "title": event["summary"],
                    "kind": "other",
                    "status": "pending",
                    "rawInput": payload.get("arguments"),
                },
                **meta,
            )
        elif kind == "tool.completed" or kind.startswith("permission."):
            if kind == "permission.granted":
                status = "in_progress"
            else:  # SCF records "requires approval" as a denial: the call does not run
                ran = kind == "tool.completed" and payload.get("ok") is not False
                status = "completed" if ran else "failed"
            text = payload.get("output") if kind == "tool.completed" else event["summary"]
            update: dict[str, Any] = {
                "sessionUpdate": "tool_call_update",
                "toolCallId": session.calls.get(tool, f"{session.run_id}:{event['seq']}"),
                "title": event["summary"],
                "status": status,
            }
            if text:
                block = {"type": "text", "text": str(text)}
                update["content"] = [{"type": "content", "content": block}]
            self._update(session, update, **meta)
        else:
            self._say(session, str(payload.get("text") or event["summary"]), **meta)

    # -- approvals SCF holds for a person --------------------------------------- #

    async def _pending(self, run_id: str, *, mine: bool) -> dict[str, dict[str, Any]]:
        params = {"status": "pending", "agent_run_id": run_id, "mine": str(mine).lower()}
        resp = await self._client.get(
            "/approvals", params=params, headers=self._decider if mine else None
        )
        if resp.status_code >= 400 and not _transient(resp):
            raise RemoteError(f"cannot read approvals: {resp.status_code}", EXIT_HTTP)
        resp.raise_for_status()
        return {str(row["id"]): row for row in resp.json()}

    async def _approvals(self, session: _Session, run_id: str) -> None:
        """Ask the client about each pending approval of the run its user may decide."""
        asking: dict[str, asyncio.Task[None]] = {}
        told: set[str] = set()
        try:
            while True:
                with contextlib.suppress(httpx.HTTPError):
                    pending = await self._pending(run_id, mine=False)
                    mine = await self._pending(run_id, mine=True) if pending else {}
                    for gone in [i for i in asking if i not in pending and self._open(i)]:
                        asking[gone].cancel()
                        self._say(session, "That approval was decided elsewhere.", approval_id=gone)
                    for approval_id, row in pending.items():
                        if approval_id in mine and approval_id not in asking:
                            asking[approval_id] = asyncio.create_task(self._ask(session, row))
                        elif approval_id not in mine and approval_id not in told | set(asking):
                            told.add(approval_id)
                            text = f"An approval is waiting for someone else: {row['title']}"
                            self._say(session, text, approval_id=approval_id)
                await asyncio.sleep(APPROVAL_POLL_SECONDS)
        except RemoteError as exc:
            self._log(str(exc))
            self._say(session, f"SCF approvals are not shown here: {exc}")
        finally:
            for approval_id, task in asking.items():
                if self._open(approval_id):
                    task.cancel()
            # An answer the client already gave still reaches SCF.
            await asyncio.gather(*asking.values(), return_exceptions=True)

    def _open(self, approval_id: str) -> bool:
        """The client was asked about this approval and has not answered."""
        return f"approval-{approval_id}" in self._asked

    async def _ask(self, session: _Session, row: dict[str, Any]) -> None:
        approval_id = str(row["id"])
        request_id = f"approval-{approval_id}"
        answer = self._asked[request_id] = asyncio.get_running_loop().create_future()
        text = f"{row['gate_type']} approval, risk {row['risk_level']}"
        call = {
            "toolCallId": request_id,
            "title": row["title"],
            "kind": "other",
            "status": "pending",
            "content": [{"type": "content", "content": {"type": "text", "text": text}}],
        }
        params = {"sessionId": session.id, "toolCall": call, "options": _OPTIONS}
        self._send({"id": request_id, "method": "session/request_permission", "params": params})
        try:
            outcome = ((await answer).get("result") or {}).get("outcome") or {}
        finally:
            self._asked.pop(request_id, None)
        choice = outcome.get("optionId") if outcome.get("outcome") == "selected" else None
        if choice not in ("approve", "reject"):
            text = "No decision was made. The approval is still pending in SCF."
        else:
            text = await self._decide(approval_id, choice)
        self._say(session, text, approval_id=approval_id)

    async def _decide(self, approval_id: str, choice: str) -> str:
        try:
            resp = await self._client.post(
                f"/approvals/{approval_id}/decision",
                json={"decision": choice},
                headers=self._decider,
            )
        except httpx.HTTPError as exc:
            return f"The decision may not have reached SCF ({type(exc).__name__}). Check it there."
        if resp.status_code == 409:
            return "That approval was already decided."
        if resp.status_code >= 400:
            return f"SCF refused the decision: {resp.status_code} {_detail(resp)}".strip()
        return "SCF recorded the decision."

    async def close(self) -> None:
        """The client is gone: stop following. Runs continue on the server."""
        turns = [s.turn for s in self._sessions.values() if s.turn and not s.turn.done()]
        for turn in turns:
            turn.cancel()
        await asyncio.gather(*turns, return_exceptions=True)


async def _serve(shim: _Shim, stdin: TextIO) -> None:
    loop = asyncio.get_running_loop()
    lines: asyncio.Queue[str] = asyncio.Queue()

    def read() -> None:
        with contextlib.suppress(RuntimeError, ValueError):  # the loop or the stream closed
            for line in iter(stdin.readline, ""):
                loop.call_soon_threadsafe(lines.put_nowait, line)
            loop.call_soon_threadsafe(lines.put_nowait, "")

    threading.Thread(target=read, daemon=True).start()
    while line := await lines.get():
        if line.strip():
            shim.receive(line)
    await shim.close()


def add_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    acp = sub.add_parser(
        GROUP, help="run SCF as an Agent Client Protocol agent on standard input and output"
    )
    acp.add_argument("--url", default=None, help="server base URL (default: $SCF_URL)")
    acp.add_argument(
        "--token-env",
        default=DEFAULT_TOKEN_ENV,
        help="name of the environment variable holding the token that starts runs",
    )
    acp.add_argument(
        "--decide-token-env",
        default=None,
        help="name of the environment variable holding the token that decides approvals "
        "(default: the --token-env token)",
    )
    acp.add_argument(
        "--repo",
        default=None,
        help="owner/name of the connected repository every run works on (default: none)",
    )
    acp.add_argument("--task-id", default=None, help="board task every run belongs to")
    acp.add_argument("--timeout", type=float, default=15.0)


def run(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    out: TextIO | None = None,
    err: TextIO | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    env = os.environ if env is None else env
    out, err = out or sys.stdout, err or sys.stderr
    try:
        base = server_url(args, env)
        token = token_from(args.token_env, env)
        decide_token = token_from(args.decide_token_env or args.token_env, env)
    except RemoteError as exc:
        err.write(f"scf-cli acp: {exc}\n")
        return exc.code

    target: dict[str, Any] = {}
    if args.repo:
        target["repo_targets"] = [{"repo": args.repo}]
    if args.task_id:
        target["task_id"] = args.task_id

    async def main() -> None:
        headers = {"Authorization": f"Bearer {token}"}
        async with httpx.AsyncClient(
            base_url=base, headers=headers, transport=transport, timeout=args.timeout
        ) as client:
            await _serve(_Shim(client, decide_token, out, err, target), stdin or sys.stdin)

    with contextlib.suppress(KeyboardInterrupt, BrokenPipeError):
        asyncio.run(main())
    return EXIT_OK


__all__ = ["GROUP", "PROTOCOL_VERSION", "add_parser", "run"]
