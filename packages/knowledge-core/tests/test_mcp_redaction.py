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
    assert redact_secrets('DB_PASSWORD = "two words"\n') == f'DB_PASSWORD = "{REDACTED}"\n'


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


@pytest.mark.parametrize(
    "text",
    [
        "interface Login { password: string; token: string }",  # type annotations
        "password = GetPassword();",  # a call
        "token = request.args.get('t')",
        "API_KEY = os.environ['API_KEY']",  # member access
        "self.password = password",  # the key's own name
        "password: hashedPassword,",  # an identifier
        "token: CancellationToken",
        "DEPLOY_KEY: ${{ secrets.DEPLOY_KEY }}",  # secret-store placeholders
        'API_TOKEN: "${{ secrets.API_TOKEN }}"',
        "password: $DB_PASSWORD",
        "Send a bearer token in the header.",  # prose
        "Authorization: Bearer {token}",
        "if password == other:",
    ],
)
def test_code_and_placeholders_naming_a_secret_are_left_alone(text: str) -> None:
    assert redact_secrets(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('password = "hunter2";', f'password = "{REDACTED}";'),
        ('"password": "s3cret",', f'"password": "{REDACTED}",'),
        ("api_key = changeme  # default", f"api_key = {REDACTED}  # default"),
        ("curl --password=abc123 -X POST", f"curl --password={REDACTED} -X POST"),
        ("Authorization: Bearer abcdef0123456789", f"Authorization: Bearer {REDACTED}"),
    ],
)
def test_assignment_masks_only_the_literal_value(text: str, expected: str) -> None:
    assert redact_secrets(text) == expected


def test_pem_block_with_no_end_masks_the_key_lines_after_it() -> None:
    text = (
        "tls.key: |\n  -----BEGIN PRIVATE KEY-----\n  MIIBOgIBAAJBAKj34GkxFh\n"
        "  fakekeymaterialfakekeymaterial\nport: 443\n"
    )
    out = redact_secrets(text)
    assert "fakekeymaterial" not in out and "MIIBOg" not in out
    assert out.endswith("port: 443\n")
    assert out.count("\n") == text.count("\n")  # line numbers after the block hold


# Built from parts so secret scanners do not read the fixtures as real connection strings.
HOST = "Ser" + "ver=db"
UID = "U" + "id=app"
USER_ID = "User " + "ID=app"
PG = "post" + "gres"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # camelCase, PascalCase and snake_case key names
        ('clientSecret: "s3cret"', f'clientSecret: "{REDACTED}"'),
        ('authToken = "s3cret"', f'authToken = "{REDACTED}"'),
        ('secretKey: "s3cret"', f'secretKey: "{REDACTED}"'),
        ('"AccessKey": "s3cret",', f'"AccessKey": "{REDACTED}",'),
        ("db_password: hunter2", f"db_password: {REDACTED}"),
        # ``;``-separated connection-string fields, mid-line
        (
            "Protocol=https;AccountName=acct;AccountKey=bWFkZXVwa2V5==;Suffix=example.net",
            f"Protocol=https;AccountName=acct;AccountKey={REDACTED};Suffix=example.net",
        ),
        (f"{HOST};{UID};Pwd=hunter;Database=x", f"{HOST};{UID};Pwd={REDACTED};Database=x"),
        (
            f'"{HOST};{USER_ID};Password=word;Encrypt=true"',
            f'"{HOST};{USER_ID};Password={REDACTED};Encrypt=true"',
        ),
        (f'"{HOST};Password=word;"', f'"{HOST};Password={REDACTED};"'),
        # a password in URL userinfo
        (f'url = "{PG}://app:pw@db.example:5432/app"', f'url = "{PG}://db.example:5432/app"'),
        ("redis://:p@ss@cache/0", "redis://cache/0"),
        # the signature of a shared access signature URL
        (
            "https://acct.example.net/c/b?sv=2022-11-02&sp=r&sig=AbC%2Bdef%3D",
            f"https://acct.example.net/c/b?sv=2022-11-02&sp=r&sig={REDACTED}",
        ),
        # provider token prefixes
        ("slack xoxb-1234567890-abcdefghij ok", f"slack {REDACTED} ok"),
        ("xoxp-1234567890-abcdefghij", REDACTED),
        ("key sk_live_" + "a" * 24, f"key {REDACTED}"),
        ("key rk_live_" + "b" * 24, f"key {REDACTED}"),
        ("maps AIza" + "c" * 35, f"maps {REDACTED}"),
    ],
)
def test_masks_more_credential_shapes(text: str, expected: str) -> None:
    out = redact_secrets(text)
    assert out == expected
    assert redact_secrets(out) == out


@pytest.mark.parametrize(
    "text",
    [
        "the password field",  # prose
        "Reset your password: click the link below.",
        "Rotate the client secret and the access key each quarter.",
        "token_count: 3",  # the name does not end in a secret word
        "max_tokens: 4096",
        "tokenizer = Tokenizer()",
        "PasswordField = forms.CharField()",
        "apiKey: string;",
        "self.clientSecret = clientSecret",
        "password = pass;",  # a statement, not a connection-string field
        f"{HOST};Database=app;Encrypt=true",
        "ssh://git@host.example/repo.git",  # a user name, no password
        "git@github.com:org/repo.git",
        "mail a@b.example or see https://example.com/@scope/pkg",
        "https://example.com/a?b=1&signature=x&design=2",
        "cd $(pwd)",
        "sk_test_short and xoxb- and AIzaShort",
    ],
)
def test_prose_and_code_near_credential_shapes_are_left_alone(text: str) -> None:
    assert redact_secrets(text) == text
