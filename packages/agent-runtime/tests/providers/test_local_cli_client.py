import datetime
import errno
import json
import logging
import os
import subprocess
import tempfile

import pytest

from scf_agent import AgentRunner
from scf_agent.providers.local_cli.client import LocalCliModelClient
from scf_agent.providers.local_cli.detect import CliName
from scf_contracts import AgentObjective, ModelMessage, ModelRequest, RunStatus, TokenUsage

ENVELOPE = '{"content": "ok", "tool_calls": [], "stop_reason": "end_turn"}'


def _request() -> ModelRequest:
    return ModelRequest(model="claude", messages=[ModelMessage(role="user", content="hi")])


def _runner(stdout: str, returncode: int = 0, stderr: str = ""):
    calls: list[list[str]] = []

    def run(argv, **kwargs):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, returncode, stdout=stdout, stderr=stderr)

    run.calls = calls  # type: ignore[attr-defined]
    return run


def test_successful_completion():
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(ENVELOPE))
    response = client.complete(_request())
    assert response.content == "ok"
    assert response.stop_reason == "end_turn"


def test_claude_json_wrapper_is_unwrapped():
    wrapper = f'{{"type":"result","result":{ENVELOPE}}}'
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(wrapper))
    assert client.complete(_request()).content == "ok"


def test_nonzero_exit_is_provider_error():
    client = LocalCliModelClient(
        cli_name=CliName.claude, runner=_runner("", returncode=2, stderr="boom")
    )
    assert client.complete(_request()).stop_reason == "provider_error"


def test_missing_binary_is_provider_unavailable():
    def run(argv, **kwargs):
        raise FileNotFoundError("nope")

    client = LocalCliModelClient(cli_name=CliName.claude, runner=run)
    assert client.complete(_request()).stop_reason == "provider_unavailable"


def test_input_too_large_is_distinguished_from_provider_unavailable():
    """Fix round 1, minor: E2BIG means the binary is present but the call was
    too large for execve — must not be reported as provider_unavailable
    (which would wrongly tell the caller the CLI is missing).
    """

    def run(argv, **kwargs):
        raise OSError(errno.E2BIG, "Argument list too long")

    client = LocalCliModelClient(cli_name=CliName.claude, runner=run)
    assert client.complete(_request()).stop_reason == "input_too_large"


def test_timeout_is_reported_as_timeout():
    def run(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1.0)

    client = LocalCliModelClient(cli_name=CliName.claude, runner=run, timeout_s=1.0)
    assert client.complete(_request()).stop_reason == "timeout"


def test_auth_failure_detected_from_stderr():
    client = LocalCliModelClient(
        cli_name=CliName.claude,
        runner=_runner("", returncode=1, stderr="Please run `claude login` to authenticate"),
    )
    assert client.complete(_request()).stop_reason == "auth_error"


def test_garbage_retries_once_then_reports_parse_error():
    run = _runner("not json")
    client = LocalCliModelClient(cli_name=CliName.claude, runner=run)
    response = client.complete(_request())
    assert response.stop_reason == "parse_error"
    assert len(run.calls) == 2, "must attempt exactly one repair retry"


def test_repair_retry_can_succeed():
    outputs = iter(["garbage", ENVELOPE])

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=next(outputs), stderr="")

    client = LocalCliModelClient(cli_name=CliName.claude, runner=run)
    assert client.complete(_request()).content == "ok"


def _claude_result(inner: str, **usage: int) -> str:
    return json.dumps({"type": "result", "result": inner, "total_cost_usd": 0.1, "usage": usage})


def test_claude_reports_the_tokens_it_spent_with_cache_as_input():
    """#653: the CLI's own usage, not the envelope's, and never zero."""
    raw = _claude_result(
        ENVELOPE,
        input_tokens=2,
        cache_creation_input_tokens=38_000,
        cache_read_input_tokens=10_000,
        output_tokens=4,
    )
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(raw))
    assert client.complete(_request()).usage == TokenUsage(input_tokens=48_002, output_tokens=4)


def test_a_repair_retry_reports_both_invocations():
    outputs = iter(
        [
            _claude_result("garbage", input_tokens=100, output_tokens=10),
            _claude_result(ENVELOPE, input_tokens=120, output_tokens=5),
        ]
    )

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=next(outputs), stderr="")

    client = LocalCliModelClient(cli_name=CliName.claude, runner=run)
    assert client.complete(_request()).usage == TokenUsage(input_tokens=220, output_tokens=15)


def test_codex_reports_the_tokens_of_its_completed_turns():
    events = [
        {"type": "thread.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": ENVELOPE}},
        {"type": "turn.completed", "usage": {"input_tokens": 19_533, "output_tokens": 5}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 7}},
    ]
    stdout = "\n".join(json.dumps(event) for event in events)
    backend = LocalCliModelClient(cli_name=CliName.codex)._backend
    assert backend.usage(stdout) == TokenUsage(input_tokens=19_633, output_tokens=12)
    assert backend.usage('{"type":"thread.started"}') is None


def test_a_cli_reporting_no_usage_leaves_usage_unknown_not_zero():
    """Without a report the response carries none, so the budget charges an estimate."""
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(ENVELOPE))
    assert client.complete(_request()).usage is None
    assert LocalCliModelClient(cli_name=CliName.muse)._backend.usage("{}") is None


def test_malformed_cli_usage_counts_read_as_zero():
    raw = _claude_result(ENVELOPE)
    raw = raw.replace('"usage": {}', '"usage": {"input_tokens": "x", "output_tokens": true}')
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(raw))
    response = client.complete(_request())
    assert response.content == "ok" and response.usage == TokenUsage()


def test_stderr_passes_through_redactor(caplog):
    """The redactor sees the raw stderr, and only the redacted value it returns
    reaches the log and the failed turn's detail (#529) — never the raw secret.
    """
    seen: list[str] = []

    def redactor(value: str) -> str:
        seen.append(value)
        return "[scrubbed]"

    client = LocalCliModelClient(
        cli_name=CliName.claude,
        runner=_runner("", returncode=2, stderr="key sk-abc123"),
        redactor=redactor,
    )
    with caplog.at_level(logging.WARNING, logger="scf_agent.providers.local_cli"):
        response = client.complete(_request())

    assert seen == ["key sk-abc123"], "redactor must be consulted with the raw stderr"
    assert "sk-abc123" not in caplog.text, "the raw secret must never reach the log"
    assert "[scrubbed]" in caplog.text, "only the redacted value must reach the log"
    assert response.content == "[scrubbed]", "the failed turn carries the redacted detail"


def test_a_failed_cli_reports_the_bounded_tail_of_its_stderr():
    stderr = "x" * 2000 + "\nError: model overloaded\n"
    client = LocalCliModelClient(
        cli_name=CliName.claude, runner=_runner("", returncode=1, stderr=stderr)
    )
    response = client.complete(_request())
    assert response.stop_reason == "provider_error"
    assert response.content.endswith("Error: model overloaded")
    assert len(response.content) == 500


def test_stream_yields_one_chunk():
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(ENVELOPE))
    events = list(client.stream(_request()))
    assert [event.type for event in events] == ["text", "end"]
    assert events[0].text == "ok"


# -- Controller amendment regression tests ---------------------------------- #


def test_returncode_127_without_binary_missing_is_provider_error():
    """Amendment A: 124/127 are shell conventions a real CLI can legitimately
    return; only a synthesized ``CliResult.binary_missing`` means the binary
    itself could not be found. A runner that returns a genuine
    ``CompletedProcess(returncode=127)`` (as opposed to raising
    ``FileNotFoundError``) must not be misclassified as unavailable.
    """
    client = LocalCliModelClient(
        cli_name=CliName.claude, runner=_runner("", returncode=127, stderr="boom")
    )
    assert client.complete(_request()).stop_reason == "provider_error"


def test_mcp_auth_warning_noise_is_not_an_auth_error():
    """codex prints MCP auth-required warnings on startup even when healthy.

    Misreading that as auth_error sends an operator to re-authenticate
    something that was never broken.
    """
    noise = (
        "WARN mcp server 'gitlab': auth required, skipping\n"
        "WARN mcp server 'github-copilot': auth required, skipping\n"
        "error: something unrelated failed\n"
    )
    client = LocalCliModelClient(
        cli_name=CliName.codex, runner=_runner("", returncode=1, stderr=noise)
    )
    assert client.complete(_request()).stop_reason == "provider_error"


def test_genuine_auth_failure_is_still_detected():
    client = LocalCliModelClient(
        cli_name=CliName.claude,
        runner=_runner("", returncode=1, stderr="Please run `claude login` to authenticate"),
    )
    assert client.complete(_request()).stop_reason == "auth_error"


def test_zero_exit_with_noisy_stderr_parses_normally():
    """Amendment C: a successful run can still print noise to stderr; a zero
    exit must never be treated as a failure regardless of stderr content.
    """
    noise = "WARN mcp server 'gitlab': auth required, skipping\n"
    client = LocalCliModelClient(
        cli_name=CliName.claude, runner=_runner(ENVELOPE, returncode=0, stderr=noise)
    )
    response = client.complete(_request())
    assert response.content == "ok"
    assert response.stop_reason == "end_turn"


# -- Fix round 1: schema-file write must never escape complete() ------------ #
#
# Only the muse backend needs a schema file (``needs_schema_file`` is True);
# the schema write happens before ``run_cli`` is ever reached, so none of
# ``run_cli``'s own "never raises" handling covers it.


def test_schema_write_mkstemp_failure_is_provider_error(monkeypatch):
    """A disk-full/unwritable-temp-dir failure inside ``tempfile.mkstemp``
    must fold into a diagnostic ``ModelResponse``, not escape ``complete()``.
    """

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(tempfile, "mkstemp", boom)
    client = LocalCliModelClient(cli_name=CliName.muse, runner=_runner(ENVELOPE))
    response = client.complete(_request())
    assert response.stop_reason == "provider_error"


def test_schema_write_mid_write_failure_is_provider_error_and_leaves_no_temp_file(
    monkeypatch,
):
    """A failure while writing the schema (e.g. ``json.dump`` mid-write) must
    also fold into ``provider_error`` rather than escape ``complete()`` — and
    the half-written temp file it created must not be left behind.
    """
    created: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def recording_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    def boom_dump(*args, **kwargs):
        raise OSError("io error mid-write")

    monkeypatch.setattr(tempfile, "mkstemp", recording_mkstemp)
    monkeypatch.setattr(json, "dump", boom_dump)

    client = LocalCliModelClient(cli_name=CliName.muse, runner=_runner(ENVELOPE))
    response = client.complete(_request())

    assert response.stop_reason == "provider_error"
    assert created, "mkstemp should have been called for the schema file"
    assert not os.path.exists(created[0]), "the half-written temp file must not be left behind"


def test_schema_file_removed_after_run_cli_failure(monkeypatch):
    """The schema temp file must be cleaned up even when the CLI invocation
    itself fails (not just on the happy path)."""
    created: list[str] = []
    real_mkstemp = tempfile.mkstemp

    def recording_mkstemp(*args, **kwargs):
        fd, path = real_mkstemp(*args, **kwargs)
        created.append(path)
        return fd, path

    monkeypatch.setattr(tempfile, "mkstemp", recording_mkstemp)

    client = LocalCliModelClient(
        cli_name=CliName.muse, runner=_runner("", returncode=2, stderr="boom")
    )
    response = client.complete(_request())

    assert response.stop_reason == "provider_error"
    assert created, "mkstemp should have been called for the schema file"
    assert not os.path.exists(created[0]), (
        "the schema temp file must be removed after a CLI failure"
    )


# -- Fix round 2: whole-contract re-trace found holes in translate.py's ----- #
# CLI-controlled parsing and in an unguarded injected redactor.


def test_malformed_usage_in_envelope_does_not_crash_complete():
    """CRITICAL: parse_local_cli_response did ``int(usage["input_tokens"])``
    unguarded on a field that comes straight from the CLI's own output. A
    non-integer value must fold into parse_error like any other schema
    violation, not escape complete() as a raw ValueError.
    """
    raw = '{"content":"hi","tool_calls":[],"stop_reason":"end_turn","usage":{"input_tokens":"abc"}}'
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(raw))
    response = client.complete(_request())
    assert response.stop_reason == "parse_error"


def test_non_serialisable_tool_schema_does_not_crash_prompt_building():
    """IMPORTANT: build_local_cli_prompt did ``json.dumps(request.tools)``
    unguarded. A tool schema containing a non-JSON-serialisable value (e.g. a
    stray datetime) must degrade rather than crash before the CLI is ever
    invoked.
    """
    request = ModelRequest(
        model="claude",
        messages=[ModelMessage(role="user", content="hi")],
        tools=[{"name": "t", "when": datetime.datetime.now()}],
    )
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(ENVELOPE))
    response = client.complete(request)
    assert response.content == "ok"


def test_raising_redactor_degrades_to_placeholder_without_leaking_stderr(caplog):
    """MINOR: the injected redactor is caller-supplied; if it misbehaves,
    complete() must still never raise, and the fallback must never be the
    raw stderr it was supposed to scrub (that would turn a redactor bug into
    a secret leak).
    """

    def bad_redactor(value: str) -> str:
        raise RuntimeError("redactor exploded")

    client = LocalCliModelClient(
        cli_name=CliName.claude,
        runner=_runner("", returncode=2, stderr="key sk-abc123"),
        redactor=bad_redactor,
    )
    with caplog.at_level(logging.WARNING, logger="scf_agent.providers.local_cli"):
        response = client.complete(_request())

    assert response.stop_reason == "provider_error"
    assert "sk-abc123" not in caplog.text, "a raising redactor must never leak the raw stderr"


# -- namespaced model id (final review, I2) --------------------------------- #
#
# Neither local client used to set ``ModelResponse.model``, so ``AgentRunner``
# fell back to ``AgentObjective.model`` and priced a subscription run at that
# (real) model's API rates -- spec F §5's exact failure mode. The id must be
# present on EVERY return path, success and failure alike. The end-to-end
# assertion that it reaches the cost meter lives in
# ``tests/test_local_cli_cost_attribution.py``.


def test_model_id_is_namespaced_on_success():
    client = LocalCliModelClient(cli_name=CliName.claude, runner=_runner(ENVELOPE))
    assert client.complete(_request()).model == "local-cli:claude"


def test_model_id_names_the_cli_that_ran():
    client = LocalCliModelClient(cli_name=CliName.codex, runner=_runner(ENVELOPE))
    assert client.complete(_request()).model == "local-cli:codex"


def test_model_id_survives_a_repair_retry():
    outputs = iter(["garbage", ENVELOPE])

    def run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout=next(outputs), stderr="")

    client = LocalCliModelClient(cli_name=CliName.claude, runner=run)
    assert client.complete(_request()).model == "local-cli:claude"


def _failing_runners():
    """One runner per failure path in §7, keyed by the stop_reason it produces."""

    def timed_out(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1.0)

    def missing(argv, **kwargs):
        raise FileNotFoundError("nope")

    def too_large(argv, **kwargs):
        raise OSError(errno.E2BIG, "Argument list too long")

    return {
        "timeout": timed_out,
        "provider_unavailable": missing,
        "input_too_large": too_large,
        "provider_error": _runner("", returncode=2, stderr="boom"),
        "auth_error": _runner("", returncode=1, stderr="Please run `claude login`"),
        "parse_error": _runner("not json"),
    }


def test_model_id_is_namespaced_on_every_failure_path():
    for expected_reason, runner in _failing_runners().items():
        client = LocalCliModelClient(cli_name=CliName.claude, runner=runner, timeout_s=1.0)
        response = client.complete(_request())
        assert response.stop_reason == expected_reason
        assert response.model == "local-cli:claude", (
            f"{expected_reason} must still be metered as a local-CLI run"
        )


@pytest.mark.parametrize("name", list(CliName))
def test_every_cli_runs_in_a_fresh_directory_that_is_removed_afterwards(name):
    """No project file is there for the CLI to load: only its prompt file or its home."""
    seen = []

    def run(argv, **kwargs):
        seen.append((kwargs["cwd"], os.listdir(kwargs["cwd"])))
        return subprocess.CompletedProcess(argv, 0, stdout=ENVELOPE, stderr="")

    client = LocalCliModelClient(cli_name=name, runner=run)
    client.complete(_request())
    client.complete(_request())
    dirs = {path for path, _ in seen}
    assert len(dirs) == len(seen) >= 2
    assert all(set(files) <= {"prompt.txt", "codex-home"} for _, files in seen)
    assert not any(os.path.exists(path) for path in dirs)


def test_a_cli_too_old_for_a_flag_says_so_in_the_run_error():
    refusal = "error: unknown option '--safe-mode'"
    client = LocalCliModelClient(
        cli_name=CliName.claude, runner=_runner("", returncode=1, stderr=refusal)
    )
    result = AgentRunner(client).run(AgentObjective(objective="say ok"))
    assert result.status is RunStatus.FAILED
    assert refusal in (result.error or "")


def test_muse_reads_a_private_prompt_file_that_is_removed_afterwards():
    seen = {}

    def run(argv, **kwargs):
        path = argv[argv.index("--prompt-file") + 1]
        seen["path"] = path
        seen["mode"] = os.stat(path).st_mode & 0o777
        with open(path, encoding="utf-8") as fh:
            seen["prompt"] = fh.read()
        seen["model"] = argv[argv.index("--model") + 1]
        seen["stdin"] = kwargs.get("input")
        event = {"payload_type": "run.terminal.completed", "payload": {"text": ENVELOPE}}
        return subprocess.CompletedProcess(argv, 0, stdout=json.dumps(event) + "\n", stderr="")

    client = LocalCliModelClient(cli_name=CliName.muse, model="muse-spark-1.3", runner=run)
    response = client.complete(_request())
    assert response.stop_reason != "parse_error"
    assert response.model == "local-cli:muse"
    assert seen["mode"] == 0o600
    assert seen["model"] == "muse-spark-1.3"
    assert seen["stdin"] is None
    assert "hi" in seen["prompt"]
    assert not os.path.exists(seen["path"])
    assert not os.path.exists(os.path.dirname(seen["path"]))


def test_claude_reads_its_system_prompt_from_a_private_file():
    """#516: the system prompt reaches claude through a file, never argv."""
    seen = {}

    def run(argv, **kwargs):
        path = argv[argv.index("--append-system-prompt-file") + 1]
        seen["path"] = path
        with open(path, encoding="utf-8") as fh:
            seen["system"] = fh.read()
        seen["stdin"] = kwargs.get("input")
        return subprocess.CompletedProcess(argv, 0, stdout=ENVELOPE, stderr="")

    request = ModelRequest(
        model="claude", system="S" * 200_000, messages=[ModelMessage(role="user", content="hi")]
    )
    response = LocalCliModelClient(cli_name=CliName.claude, runner=run).complete(request)
    assert response.stop_reason != "parse_error"
    assert "S" * 200_000 in seen["system"]
    assert "hi" in seen["stdin"] and "S" * 1000 not in seen["stdin"]
    assert not os.path.exists(seen["path"])


def _events(*events: dict) -> str:
    return "\n".join(json.dumps(event) for event in events)


def test_codex_answers_from_its_events():
    stdout = _events(
        {"type": "thread.started"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": ENVELOPE}},
        {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 7}},
    )
    runner = _runner(stdout)
    response = LocalCliModelClient(cli_name=CliName.codex, runner=runner).complete(_request())
    assert (response.content, response.stop_reason) == ("ok", "end_turn")
    assert response.model == "local-cli:codex"
    assert response.usage == TokenUsage(input_tokens=100, output_tokens=7)
    assert len(runner.calls) == 1


@pytest.mark.parametrize(
    ("message", "reason", "said"),
    [
        (
            "unexpected status 401 Unauthorized: Missing bearer or basic authentication in header",
            "auth_error",
            "codex login",
        ),
        (
            "Your access token could not be refreshed. Please log out and sign in again.",
            "auth_error",
            "codex login",
        ),
        ("You've hit your usage limit. Try again at 11:53 AM.", "provider_error", "usage limit"),
    ],
    ids=["not signed in", "sign-in ended", "quota used up"],
)
def test_codex_says_what_went_wrong_in_its_events(message: str, reason: str, said: str):
    """Codex 0.172.0 prints its errors as events; its stderr holds only start-up lines."""
    stdout = _events(
        {"type": "error", "message": f"Reconnecting... 5/5 ({message})"},
        {"type": "error", "message": message},
        {"type": "turn.failed", "error": {"message": message}},
    )
    client = LocalCliModelClient(
        cli_name=CliName.codex,
        runner=_runner(stdout, returncode=1, stderr="Reading prompt from stdin...\n"),
    )
    response = client.complete(_request())
    assert response.stop_reason == reason
    assert said in response.content and message in response.content


def test_a_cli_that_is_not_installed_is_named():
    def run(argv, **kwargs):
        raise FileNotFoundError("nope")

    response = LocalCliModelClient(cli_name=CliName.codex, runner=run).complete(_request())
    assert response.stop_reason == "provider_unavailable"
    assert response.content == "the codex CLI is not installed"
