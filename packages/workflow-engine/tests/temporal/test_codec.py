"""Pure-unit tests for the RedactingEncryptionCodec (F25 AC14)."""

from __future__ import annotations

import json

import pytest
from temporalio.api.common.v1 import Payload

from scf_workflow.temporal.converter import REDACTED, RedactingEncryptionCodec, redact_secrets

KEY = "unit-test-codec-key"
FAKE_AWS = "AKIAIOSFODNN7EXAMPLE"
FAKE_PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----"


def _payload(text: str) -> Payload:
    return Payload(metadata={"encoding": b"json/plain"}, data=text.encode("utf-8"))


@pytest.mark.asyncio
async def test_encode_redacts_then_encrypts_no_plaintext_secret() -> None:
    codec = RedactingEncryptionCodec(KEY)
    secret_doc = f'{{"aws": "{FAKE_AWS}", "pem": "{FAKE_PEM}", "note": "ok"}}'
    [encoded] = await codec.encode([_payload(secret_doc)])

    # Ciphertext: the secret must not appear in plaintext, nor the field value.
    assert FAKE_AWS.encode() not in encoded.data
    assert b"PRIVATE KEY" not in encoded.data
    assert encoded.metadata.get("encoding") == b"binary/encrypted"


@pytest.mark.asyncio
async def test_decode_round_trips_redacted_but_functional() -> None:
    codec = RedactingEncryptionCodec(KEY)
    secret_doc = f'{{"aws": "{FAKE_AWS}", "note": "keep-me"}}'
    encoded = await codec.encode([_payload(secret_doc)])
    [decoded] = await codec.decode(encoded)

    text = decoded.data.decode("utf-8")
    assert FAKE_AWS not in text  # secret stays redacted after decryption
    assert REDACTED in text
    assert "keep-me" in text  # non-secret content preserved
    assert decoded.metadata.get("encoding") == b"json/plain"


@pytest.mark.asyncio
async def test_wrong_key_fails_closed() -> None:
    encoded = await RedactingEncryptionCodec(KEY).encode([_payload('{"x": "y"}')])
    with pytest.raises(ValueError, match="decryption failed"):
        await RedactingEncryptionCodec("a-different-key").decode(encoded)


@pytest.mark.asyncio
async def test_non_codec_payload_passes_through_decode() -> None:
    plain = _payload('{"x": "y"}')
    [decoded] = await RedactingEncryptionCodec(KEY).decode([plain])
    assert decoded.data == plain.data


#: A low-entropy stand-in shaped like a GitHub installation token.
FAKE_GH = "ghs_" + "x" * 24


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        ("GITHUB_TOKEN=gh-example-value", "gh-example-value"),
        ("export OPENAI_API_KEY=example-key-value", "example-key-value"),
        ("db_password: hunter2", "hunter2"),
        ('{"access_token": "example-access"}', "example-access"),
        ('{"github_token": "example-github"}', "example-github"),
        ("Authorization: Basic eC1hY2Nlc3M6c2VjcmV0", "eC1hY2Nlc3M6c2VjcmV0"),
        ("Authorization: token example-installation", "example-installation"),
        (f"push refused: --token {FAKE_GH}", FAKE_GH),
    ],
)
def test_redact_secrets_masks_prefixed_names_schemes_and_token_shapes(
    text: str, secret: str
) -> None:
    assert secret not in redact_secrets(text)


def test_redact_secrets_keeps_ordinary_names() -> None:
    text = '{"max_tokens": 4096, "tokens_used": 12, "token_count": 3, "note": "rotate the api key"}'
    assert redact_secrets(text) == text


#: Text #590 changed knowledge sync's answer on: a key and a literal, a key and code.
FIXTURES_590 = [
    'password = "hunter2";',
    '"password": "s3cret",',
    "api_key = changeme  # default",
    "curl --password=abc123 -X POST",
    "Authorization: Bearer abcdef0123456789",
    'clientSecret: "s3cret"',
    "db_password: hunter2",
    # Built from parts so secret scanners do not read it as a real connection string.
    "Protocol=https;AccountName=acct;Account" + "Key=word;Suffix=example.net",
    "interface Login { password: string; token: string }",
    "password = GetPassword();",
    "self.password = password",
    "DEPLOY_KEY: ${{ secrets.DEPLOY_KEY }}",
    "Authorization: Bearer {token}",
    "token_count: 3",
]


@pytest.mark.parametrize("text", FIXTURES_590)
def test_the_codec_and_knowledge_sync_mask_alike(text: str) -> None:
    """One set of patterns: a fix in either path reaches the other (#604)."""
    from scf_knowledge.redaction import redact_secrets as knowledge_redact

    assert redact_secrets(text) == knowledge_redact(text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ('password: str = "x"', f'password: str = "{REDACTED}"'),
        ("token: string = 'x'", f"token: string = '{REDACTED}'"),
        ("password: str = get_password()", "password: str = get_password()"),
    ],
)
def test_a_typed_assignment_loses_only_its_literal_value_in_both_paths(
    text: str, expected: str
) -> None:
    from scf_knowledge.redaction import redact_secrets as knowledge_redact

    assert redact_secrets(text) == knowledge_redact(text) == expected


@pytest.mark.asyncio
async def test_a_redacted_json_payload_still_decodes() -> None:
    """A quoted secret keeps its quotes, also in JSON nested as a string."""
    doc = {"password": "s3cret", "inner": json.dumps({"token": "abc123"}), "note": "ok"}
    codec = RedactingEncryptionCodec(KEY)
    [decoded] = await codec.decode(await codec.encode([_payload(json.dumps(doc))]))

    out = json.loads(decoded.data)
    assert out["password"] == REDACTED
    assert json.loads(out["inner"]) == {"token": REDACTED}
    assert out["note"] == "ok"


@pytest.mark.parametrize(
    "text",
    [
        "host: db\npassword: hunter2\nport: 1",
        "host: db\npassword: |\n  hunter2\nport: 1",
        "- name: API_TOKEN\n  value: hunter2\n- name: LEVEL",
        'key = config["ApiKey"]\n    ?? "hunter2";',
        'password = """\n  hunter2\n  """\nport = 1',
    ],
)
@pytest.mark.asyncio
async def test_a_value_on_its_own_line_of_a_json_string_is_masked(text: str) -> None:
    """A line break in a payload's string is ``\\n`` in its JSON text."""
    codec = RedactingEncryptionCodec(KEY)
    payload = _payload(json.dumps({"diff": text, "note": "a\tb \\ é", "count": 1.5}))
    [decoded] = await codec.decode(await codec.encode([payload]))

    out = json.loads(decoded.data)
    assert "hunter2" not in out["diff"]
    assert REDACTED in out["diff"]
    assert out["diff"].count("\n") == text.count("\n")
    assert (out["note"], out["count"]) == ("a\tb \\ é", 1.5)


@pytest.mark.parametrize(
    "value",
    [
        {"token": 5},
        {"password": [1, None, True]},
        {"token": 5, "password": ["s3cret-value", {"note": "ok"}]},
        {"token": 5, "code": 'password = "s3cret-value"; say = \'a "quoted" word\'\npassword: x'},
        {"token": 5, "inner": json.dumps({"password": 'a "s3cret-value" b'})},
        {"token": 5, "password": 's3cret-value" and \\ more'},
    ],
)
@pytest.mark.asyncio
async def test_what_the_codec_writes_always_decodes(value: dict[str, object]) -> None:
    """Masking never breaks a payload's JSON, or what is not a string in it (#852)."""
    codec = RedactingEncryptionCodec(KEY)
    [decoded] = await codec.decode(await codec.encode([_payload(json.dumps(value))]))

    out = json.loads(decoded.data)
    assert out.keys() == value.keys()
    assert "s3cret-value" not in decoded.data.decode()
    assert out.get("token") == value.get("token")
