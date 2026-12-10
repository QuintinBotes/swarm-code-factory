"""The iteration cap: a wrap-up before it, and a hand-off when it is still hit (#637)."""

from __future__ import annotations

from scf_agent.budget import BudgetedModelClient
from scf_agent.runtime import DEFAULT_MAX_ITERATIONS, AgentRunner
from scf_agent.testing import ScriptedModelClient, finish_response, tool_response
from scf_agent.tools import ToolRegistry, ToolResult
from scf_contracts import (
    AcceptanceCriterion,
    AgentObjective,
    ModelResponse,
    RunStatus,
    TokenUsage,
)

WRAP_UP = "Wrap up now"


def _tools() -> ToolRegistry:
    tools = ToolRegistry()
    tools.add("read_file", lambda _a: ToolResult(ok=True, output="text"), action="read_repo")
    tools.add("write_file", lambda _a: ToolResult(ok=True, output="written"), action="write_code")
    tools.add(
        "git_commit", lambda _a: ToolResult(ok=True, output="committed abc123"), action="write_code"
    )
    return tools


def _objective() -> AgentObjective:
    return AgentObjective(
        objective="change the page",
        allowed_actions=["read_repo", "write_code"],
        acceptance_criteria=[AcceptanceCriterion(id="AC-1", text="the page changes")],
    )


def test_the_default_cap_is_40() -> None:
    assert AgentRunner(ScriptedModelClient([]))._max_iterations == DEFAULT_MAX_ITERATIONS == 40


def test_the_model_is_asked_to_wrap_up_with_two_turns_left() -> None:
    model = ScriptedModelClient([], default=tool_response("read_file", {"path": "a"}))
    AgentRunner(model, tools=_tools(), max_iterations=5).run(_objective())
    nudged = [WRAP_UP in (r.system or "") for r in model.requests]
    # One call per turn 0..5; turns 3, 4 and 5 have 2, 1 and 0 left.
    assert nudged == [False, False, False, True, True, True]
    assert "2 of its 5 tool turns left" in (model.requests[3].system or "")


def test_a_run_stopped_at_the_cap_hands_off_what_it_did() -> None:
    model = ScriptedModelClient(
        [
            tool_response("write_file", {"path": "src/page.ts", "content": "x"}),
            tool_response("git_commit", {"message": "feat: page"}),
            ModelResponse(
                content="Page done; tests next.",
                stop_reason="tool_use",
                tool_calls=tool_response("read_file", {"path": "t"}).tool_calls,
            ),
        ],
        default=tool_response("read_file", {"path": "b"}),
    )
    result = AgentRunner(model, tools=_tools(), max_iterations=4).run(_objective())

    assert result.status is RunStatus.ESCALATED
    assert result.error == "max_iterations_exceeded"
    handoff = result.summary or ""
    assert handoff.startswith("Stopped at the iteration cap of 4; raise SCF_AGENT_MAX_ITERATIONS")
    assert "Files changed: src/page.ts." in handoff
    assert "Commits made: abc123." in handoff
    assert "AC-1 unchecked" in handoff
    assert "over 4 tool turns" in handoff
    assert handoff.endswith("Last assistant message: Page done; tests next.")


def test_a_run_stopped_by_its_token_budget_hands_off_too() -> None:
    inner = ScriptedModelClient(
        [], default=tool_response("write_file", {"path": "a.py", "content": "x"})
    )
    inner._default = inner._default.model_copy(  # type: ignore[union-attr]
        update={"usage": TokenUsage(input_tokens=0, output_tokens=60)}
    )
    client = BudgetedModelClient(inner, max_tokens=100)
    result = AgentRunner(client, tools=_tools()).run(_objective())

    assert result.status is RunStatus.FAILED
    handoff = result.summary or ""
    assert "raise SCF_AGENT_RUN_TOKEN_BUDGET to allow more" in handoff.splitlines()[0]
    assert "Files changed: a.py." in handoff


def test_a_run_that_finishes_in_time_keeps_its_own_summary() -> None:
    model = ScriptedModelClient(
        [
            tool_response("write_file", {"path": "a.py", "content": "x"}),
            finish_response("done", summary="changed a.py", acceptance_criteria_satisfied=["AC-1"]),
        ]
    )
    result = AgentRunner(model, tools=_tools(), max_iterations=5).run(_objective())

    assert result.status is RunStatus.SUCCEEDED
    assert result.error is None
    assert result.summary == "changed a.py"
    assert result.acceptance_criteria_satisfied == ["AC-1"]
    assert not any(WRAP_UP in (r.system or "") for r in model.requests)
