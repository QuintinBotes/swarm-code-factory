"""The ``finish`` control tool is advertised to the model with its arguments.

A live provider can only call tools named in the request, so without this schema
a real model can never report confidence, claimed criteria or criterion proof.
"""

from __future__ import annotations

from scf_agent.runtime import AgentRunner
from scf_agent.testing import ScriptedModelClient, finish_response
from scf_agent.tools import FINISH_TOOL, ToolRegistry, ToolResult
from scf_contracts import AgentObjective


def test_every_model_request_offers_finish_with_its_arguments() -> None:
    registry = ToolRegistry()
    registry.add("read_file", lambda _args: ToolResult(ok=True), action="read_repo")
    model = ScriptedModelClient([finish_response("done")])

    AgentRunner(model=model, tools=registry).run(AgentObjective(objective="x"))

    tools = {tool["name"]: tool for tool in model.requests[0].tools}
    assert set(tools) == {"read_file", FINISH_TOOL}
    properties = tools[FINISH_TOOL]["input_schema"]["properties"]
    assert {
        "output",
        "confidence",
        "acceptance_criteria_satisfied",
        "criterion_proof",
        "needs_human",
        "risks",
    } <= set(properties)
