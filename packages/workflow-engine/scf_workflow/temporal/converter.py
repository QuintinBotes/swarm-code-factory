"""Keep secrets out of Temporal's durable event history (F25).

Temporal persists every Workflow/Activity input and output in its event history
*at rest*. :class:`RedactingEncryptionCodec` is the defence-in-depth
:class:`~temporalio.converter.PayloadCodec` registered on both the client and the
worker:

* ``encode`` runs a canonical secret redactor over each payload's data **then**
  AES-GCM encrypts it with a key derived from ``TEMPORAL_CODEC_KEY`` — so the raw
  history (and the Temporal Web UI, absent a trusted codec server) only ever sees
  ciphertext, and even a decrypted payload is redacted.
* ``decode`` decrypts and returns the redacted-but-functional payload. A wrong
  key fails closed (the AES-GCM tag check raises).

The redaction rules are :mod:`scf_contracts.redaction`, the same ones knowledge sync
persists with (#604), so a fix there reaches both. A quoted value keeps its quotes,
so a redacted JSON payload still decodes.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Sequence
from typing import Any

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from temporalio.api.common.v1 import Payload
from temporalio.converter import PayloadCodec

from scf_contracts.redaction import REDACTED, redact_secrets

#: Metadata encoding marker for our codec-wrapped payloads.
_ENCODING = b"binary/encrypted"
_NONCE_LEN = 12


def derive_key(key_material: str | bytes) -> bytes:
    """Derive a 32-byte AES-256 key from arbitrary key material (SHA-256)."""
    if isinstance(key_material, str):
        key_material = key_material.encode("utf-8")
    if not key_material:
        raise ValueError("TEMPORAL_CODEC_KEY must be set when the temporal backend is selected")
    return hashlib.sha256(key_material).digest()


class RedactingEncryptionCodec(PayloadCodec):
    """Redact-then-AES-GCM-encrypt PayloadCodec for Temporal (F25)."""

    def __init__(self, key_material: str | bytes) -> None:
        self._aesgcm = AESGCM(derive_key(key_material))

    async def encode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [self._encode_one(p) for p in payloads]

    async def decode(self, payloads: Sequence[Payload]) -> list[Payload]:
        return [self._decode_one(p) for p in payloads]

    # -- internals --------------------------------------------------------- #

    def _encode_one(self, payload: Payload) -> Payload:
        redacted = Payload(
            metadata=dict(payload.metadata),
            data=_redacted(payload.data.decode("utf-8", errors="replace")).encode("utf-8")
            if _is_text(payload)
            else payload.data,
        )
        ciphertext = self._encrypt(redacted.SerializeToString())
        return Payload(metadata={"encoding": _ENCODING}, data=ciphertext)

    def _decode_one(self, payload: Payload) -> Payload:
        if payload.metadata.get("encoding") != _ENCODING:
            return payload
        plaintext = self._decrypt(payload.data)
        return Payload.FromString(plaintext)

    def _encrypt(self, data: bytes) -> bytes:
        nonce = os.urandom(_NONCE_LEN)
        return nonce + self._aesgcm.encrypt(nonce, data, None)

    def _decrypt(self, data: bytes) -> bytes:
        try:
            return self._aesgcm.decrypt(data[:_NONCE_LEN], data[_NONCE_LEN:], None)
        except InvalidTag as exc:  # fail closed on a wrong/rotated key
            raise ValueError("temporal codec: payload decryption failed (bad key)") from exc


_JSON_STRING_RE = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*+"')


def _redacted(text: str) -> str:
    """JSON ``text`` masked: first each string in it as the text it stands for, where a
    line break is no ``\\n``, then the whole, which pairs a key with its value. Where
    that would leave it unreadable, value by value (#852)."""
    masked = redact_secrets(_JSON_STRING_RE.sub(_redacted_string, text))
    if masked == text:
        return text
    try:
        document = json.loads(text)
    except ValueError:  # not JSON
        return masked
    try:
        json.loads(masked)
    except ValueError:
        return json.dumps(_masked_json(document))
    return masked


def _masked_json(value: Any, key: str | None = None) -> Any:
    """``value`` with each string in it masked, alone and as the value of its ``key``."""
    if isinstance(value, dict):
        return {redact_secrets(k): _masked_json(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [_masked_json(item, key) for item in value]
    if not isinstance(value, str):
        return value
    masked = redact_secrets(value)
    pair = json.dumps({key or "": masked})
    masked_pair = redact_secrets(pair)
    if masked_pair == pair:
        return masked
    try:
        [found] = json.loads(masked_pair).values()
    except ValueError:
        return REDACTED
    return found if isinstance(found, str) else REDACTED


def _redacted_string(match: re.Match[str]) -> str:
    if "\\" not in match[0]:
        return match[0]
    try:
        value = json.loads(match[0])
    except ValueError:  # not JSON: the whole text is masked as it is
        return match[0]
    masked = redact_secrets(value)
    return match[0] if masked == value else json.dumps(masked)


def _is_text(payload: Payload) -> bool:
    encoding = payload.metadata.get("encoding", b"")
    return encoding.startswith(b"json") or encoding.startswith(b"text")


__all__ = ["REDACTED", "RedactingEncryptionCodec", "derive_key", "redact_secrets"]
