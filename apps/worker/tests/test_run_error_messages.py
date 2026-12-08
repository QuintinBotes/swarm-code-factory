"""#529: a failed run's error names the cause, redacted and bounded, not only a class."""

from __future__ import annotations

import uuid

import pytest
from pydantic import BaseModel, ValidationError

from scf_agent import AgentRunner
from scf_agent.sandbox.base import SandboxError
from scf_contracts import AgentObjective, ModelRequest, ModelResponse, RunStatus
from scf_worker.agent_runner import failure_result

TOKEN = "ghp_" + "a" * 36


def _error(exc: BaseException) -> str:
    result = failure_result(uuid.uuid4(), None, exc)
    assert result.status is RunStatus.FAILED
    assert result.error is not None
    return result.error


def test_a_sandbox_error_keeps_its_message_without_the_token() -> None:
    error = _error(SandboxError(f"git clone https://x-access-token:{TOKEN}@github.com/o/r failed"))
    assert error.startswith("SandboxError: git clone https://")
    assert "failed" in error
    assert TOKEN not in error


def test_a_policy_validation_error_names_the_missing_field() -> None:
    class _Policy(BaseModel):
        repo_id: str

    with pytest.raises(ValidationError) as caught:
        _Policy.model_validate({})
    error = _error(caught.value)
    assert error.startswith("ValidationError: ")
    assert "repo_id" in error and "Field required" in error


def test_a_long_message_is_bounded_and_an_empty_one_keeps_the_class_name() -> None:
    assert len(_error(RuntimeError("x" * 5000))) == 500
    assert _error(RuntimeError()) == "RuntimeError"


class _BrokenProvider:
    """A local-CLI-shaped client whose turn failed with a (redacted) detail."""

    def complete(self, request: ModelRequest) -> ModelResponse:
        return ModelResponse(content="Error: model overloaded", stop_reason="provider_error")

    def stream(self, request: ModelRequest):  # pragma: no cover - unused
        raise NotImplementedError


def test_a_provider_error_reports_the_provider_detail() -> None:
    result = AgentRunner(_BrokenProvider()).run(AgentObjective(objective="x"))
    assert result.status is RunStatus.FAILED
    assert result.error == "model provider failure: provider_error: Error: model overloaded"
