"""Unit tests for defensive secret redaction before persistence (AC11)."""

from __future__ import annotations

import pytest

from scf_knowledge.mcp_chunking import McpResourceChunker, McpResourceSnapshot
from scf_knowledge.redaction import REDACTED, redact_secrets

AWS_KEY = "AKIAIOSFODNN7EXAMPLE"
PEM = (
    "-----BEGIN RSA PRIVATE KEY-----\n"
    "MIIBOgIBAAJBAKj34GkxFh\nfakekeymaterialfakekeymaterial\n"
    "-----END RSA PRIVATE KEY-----"
)


def test_redacts_aws_key_and_pem_block() -> None:
    body = f"Runbook.\nUse key {AWS_KEY} and this cert:\n{PEM}\nend."
    out = redact_secrets(body)
    assert AWS_KEY not in out
    assert "BEGIN RSA PRIVATE KEY" not in out
    assert "fakekeymaterial" not in out
    assert REDACTED in out


def test_redacts_bearer_kv_and_jwt() -> None:
    body = (
        "Authorization: Bearer sk-fixture-secret-123\n"
        "api_key = supersecretvalue\n"
        "jwt eyJabc.def.ghi rest"
    )
    out = redact_secrets(body)
    assert "sk-fixture-secret-123" not in out
    assert "supersecretvalue" not in out
    assert "eyJabc.def.ghi" not in out


def test_redaction_is_idempotent() -> None:
    body = f"key {AWS_KEY}"
    once = redact_secrets(body)
    assert redact_secrets(once) == once


def test_no_secret_substring_survives_into_chunks() -> None:
    body = f"# Runbook\n\nUse {AWS_KEY} then:\n{PEM}"
    redacted = redact_secrets(body)
    snap = McpResourceSnapshot(
        uri="confluence://engineering/p",
        content=redacted,
        connection_slug="confluence-engineering",
        mime_type="text/markdown",
    )
    chunks = McpResourceChunker().chunk(snap)
    joined = "\n".join(c.content for c in chunks)
    assert AWS_KEY not in joined
    assert "fakekeymaterial" not in joined


GH_BODY = "A1b2C3d4E5" * 4  # synthetic token body


@pytest.mark.parametrize("prefix", ["ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_"])
def test_redacts_github_tokens(prefix: str) -> None:
    token = prefix + GH_BODY
    out = redact_secrets(f"clone with {token} please")
    assert out == f"clone with {REDACTED} please"


@pytest.mark.parametrize(
    "line",
    [
        "API_TOKEN=abc123",
        "export DEPLOY_TOKEN=abc123",
        "SIGNING_SECRET: abc123",
        "STRIPE_KEY = abc123",
        "DB_PASSWORD='abc123'",
        '"SERVICE_KEY": "abc123",',
    ],
)
def test_redacts_named_secret_assignments(line: str) -> None:
    out = redact_secrets(line)
    assert "abc123" not in out
    assert REDACTED in out
    assert redact_secrets(out) == out


def test_named_assignment_keeps_its_name_and_masks_a_whole_quoted_value() -> None:
    assert redact_secrets("API_TOKEN=abc123") == f"API_TOKEN={REDACTED}"
    assert redact_secrets('DB_PASSWORD = "two words"\n') == f"DB_PASSWORD = {REDACTED}\n"


@pytest.mark.parametrize(
    "text",
    [
        "MAX_TOKEN_COUNT = 5",  # the name does not end in a secret word
        "headers[API_KEY] = value",  # no assignment right after the name
        "if SECRET_KEY == other:",  # a comparison, not an assignment
        "if not SECRET_KEY:\n    raise ValueError",  # a bare name, nothing after it
        "def load(cache_key=None): ...",  # a lower-case code identifier
        "ghp_short and gh_token and github_pat_x",  # too short to be a GitHub token
        "os.environ['API_TOKEN']",
        '{"BRIDGE_TOKEN": "   "}',  # a blank value holds no secret
    ],
)
def test_ordinary_code_is_left_alone(text: str) -> None:
    assert redact_secrets(text) == text
