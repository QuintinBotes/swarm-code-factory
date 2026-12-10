"""The credential patterns persisted text is masked with, in one place (#604).

Two consumers store text that may carry a secret, and both use these rules, so a fix
here reaches both: knowledge sync (:mod:`scf_knowledge.redaction`, before a chunk is
persisted) and the Temporal payload codec (:mod:`scf_workflow.temporal.converter`,
before a payload reaches the event history).

Masked: PEM private-key blocks, AWS access-key ids, JWTs, ``Bearer`` tokens and the
credential after an ``Authorization`` scheme (``Basic``, ``token``, ...), GitHub, Slack,
Stripe, Google and ``sk-`` provider tokens, the ``user:password@`` part of a URL, a
``sig=`` query parameter, and the value of an assignment whose key names a secret
(``password``, ``db_password``, ``clientSecret``, upper-case ``*_TOKEN`` / ``*_SECRET``
/ ``*_KEY`` / ``*_PASSWORD``), also inside JSON, escaped JSON (``\\"token\\": \\"x\\"``),
``;``-separated connection strings and query strings.

An assignment keeps its key and its quotes and loses only a literal value (a quoted
string or a token-like word), so JSON stays JSON and code that names a secret
(``password: string``, ``token = get_token()``) stays searchable.
"""

from __future__ import annotations

import re

__all__ = ["REDACTED", "redact_secrets"]

#: Placeholder substituted for any redacted secret (matches scf_mcp.security).
REDACTED = "[redacted]"

# PEM private-key blocks (RSA/EC/OPENSSH/PGP/etc.), up to their END line. A BEGIN
# with no END before the next BEGIN runs over the key-body lines after it, behind any
# indent, quote or comment marker, and over ``\n``-escaped lines in a one-line string.
# Whole files are scanned, so the search for an END never passes another BEGIN.
_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"(?:(?:(?!-----BEGIN ).)*?-----END [A-Z0-9 ]*PRIVATE KEY-----"  # stops at a next BEGIN
    r"|(?:(?:\r?\n|(?:\\r)?\\n)[ \t>|\"'#*/]*[A-Za-z0-9+/=]*(?=[ \t]*(?:[\r\n\\\"',]|\Z)))*)",
    re.DOTALL,
)
# AWS access key ids (AKIA/ASIA/... + 16 base32 chars).
_AWS_KEY_RE = re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|AIPA|ANPA|ANVA)[0-9A-Z]{16}\b")
# ``Bearer <token>`` when the token holds a digit or is 20+ characters long, so prose
# ("a bearer token") and placeholders (``Bearer {token}``) are left alone.
_BEARER_RE = re.compile(r"(?i)\bbearer[ \t]+(?=[\w.~+/=-]*\d|[\w.~+/=-]{20})[\w.~+/=-]+")
# The credential after an ``Authorization`` header's scheme word, whatever its shape;
# the scheme word stays, and a ``{...}`` / ``$VAR`` / ``<...>`` placeholder is left alone.
_AUTH_SCHEME_RE = re.compile(
    r"(?i)(\bauthorization\\?[\"']?[ \t]*[:=][ \t]*\\?[\"']?(?:basic|bearer|digest|token)[ \t]+)"
    r"(?![{$<\[])[^\s\"',}\\]+"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")
# Provider tokens: GitHub (classic/OAuth/user/server/refresh, fine-grained PATs), Slack,
# Stripe live secret and restricted keys, Google API keys and ``sk-`` model-provider keys.
_TOKEN_RE = re.compile(
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abpr]-[A-Za-z0-9-]{10,}"
    r"|[sr]k_live_[A-Za-z0-9]{16,}|AIza[0-9A-Za-z_-]{35}|sk-[A-Za-z0-9_\-]{20,})"
)
# ``scheme://user:password@`` in a URL, greedy to the last ``@`` of the authority; the
# scheme is kept and the userinfo dropped. The scheme starts a run of scheme characters
# and both parts are bounded, so long runs of them (``a-a-a-...``) cost linear time.
_URL_USERINFO_RE = re.compile(
    r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,31}://)[^\s/?#@:]{0,256}:[^\s/?#]{0,512}@"
)
# The signature of a shared access signature URL (``...&sig=...``).
_SIG_PARAM_RE = re.compile(r"(?i)([?&;]sig=)[^&\s\"'#<>;]+")

# The value of a ``key: value`` / ``key = value`` assignment is masked, the key kept,
# when it is a literal:
#  * a quoted string (``"..."``, ``'...'``, or ``\"...\"`` in escaped JSON) that is
#    not blank and not a ``${...}`` / ``{{ ... }}`` placeholder;
#  * a bare word holding a digit or one of ``-+/=~!@#%^&*`` (token-like), anywhere;
#  * any other bare word that ends its line (``api_key = changeme``) or a ``;``-separated
#    connection-string field (``...;Password=word;Database=...``), unless it reads as
#    code: a type or keyword, a camelCase, PascalCase or snake_case identifier, or the
#    key's own name (``self.password = password``).
# A word followed by ``(``, ``[``, ``<``, ``{`` or ``.name`` is a call, index, generic
# or member access and is left alone, as are ``${{ ... }}``, ``$VAR``, ``==`` and ``=>``.
_WORD = r"[\w\-+/=~!@#%^&*]"
_CODE_WORD = (
    r"(?:(?i:string|str|bytes|int|number|bool|boolean|any|unknown|object|"
    r"none|null|nil|undefined|true|false)"
    r"|(?-i:[a-z]+(?:[A-Z][a-z]+)+|[A-Z][a-z]+(?:[A-Z][a-z]+)+|[a-z]+(?:_[a-z]+)+))"
)
_VALUE = (
    r"(?P<value>\\?\"(?![ \t]*\\?\"|\$\{|\{\{)[^\"\n]*\""
    r"|\\?'(?![ \t]*\\?'|\$\{|\{\{)[^'\n]*'"
    rf"|(?={_WORD}*?[\d\-+/=~!@#%^&*])(?>{_WORD}+)(?![(\[<{{]|\.\w)"
    rf"|(?!{_CODE_WORD}(?!{_WORD}))(?!(?P=key)(?!{_WORD}))(?>{_WORD}+)"
    r"(?=[ \t\r]*(?:#.*)?$|;[ \t]*(?:[A-Za-z][\w ]*=|[\"'])))"
)

# ``: <type> `` before an ``=``, as in ``password: str = "x"`` or ``token: string = '...'``.
_ANNOTATION = r"(?::[ \t]*[A-Za-z_][\w.\[\]|, ]{0,64}?[ \t]*(?==))?"


def _assignment(key: str, flags: int = 0) -> re.Pattern[str]:
    """``key`` (group ``key``), an optional closing quote, an optional type annotation
    (``password: str = ...``), ``:`` / ``=`` / ``:=``, a value."""
    return re.compile(
        rf"(?P<head>(?P<key>{key})\\?[\"']?[ \t]*{_ANNOTATION}(?::=|[:=])(?![=>])[ \t]*){_VALUE}",
        flags | re.MULTILINE,
    )


# A name that ends in a secret word, which starts at a snake_case, kebab-case or
# camelCase boundary: ``password``, ``db_password``, ``clientSecret``, ``AccessKey``,
# ``--password``. ``token_count``, ``max_tokens`` and ``PasswordField`` do not end in one.
_KV_SECRET_RE = _assignment(
    r"(?<![\w-])(?:[\w-]*?(?:[_-]|(?<=[a-z0-9])(?=[A-Z])))?"
    r"(?i:token|secret|password|passwd|pwd|authorization|aws_access_key_id"
    r"|(?:api|access|account|private|secret)[_-]?key|client[_-]?secret)(?![A-Za-z0-9_])"
)
# An upper-case NAME ending in _TOKEN, _SECRET, _KEY or _PASSWORD (config, ``.env``).
_NAMED_SECRET_RE = _assignment(r"\b[A-Z][A-Z0-9_]*_(?:TOKEN|SECRET|KEY|PASSWORD)")


def _pem(match: re.Match[str]) -> str:
    # The block keeps its line count, so the lines after it keep their numbers.
    return REDACTED + "\n" * match.group().count("\n")


def _masked_value(match: re.Match[str]) -> str:
    # A quoted value keeps its quotes (escaped or not), so JSON stays parseable.
    value = match["value"]
    quote = value[: 2 if value.startswith("\\") else 1]
    masked = f"{quote}{REDACTED}{quote}" if quote[-1] in "\"'" else REDACTED
    return match["head"] + masked


def redact_secrets(text: str) -> str:
    """Return ``text`` with secrets masked. Idempotent and never raises."""
    if not text:
        return text
    text = _PEM_RE.sub(_pem, text)
    text = _URL_USERINFO_RE.sub(r"\1", text)
    text = _SIG_PARAM_RE.sub(r"\g<1>" + REDACTED, text)
    text = _AUTH_SCHEME_RE.sub(r"\g<1>" + REDACTED, text)
    text = _BEARER_RE.sub("Bearer " + REDACTED, text)
    text = _TOKEN_RE.sub(REDACTED, text)
    text = _NAMED_SECRET_RE.sub(_masked_value, text)
    text = _KV_SECRET_RE.sub(_masked_value, text)
    text = _JWT_RE.sub(REDACTED, text)
    text = _AWS_KEY_RE.sub(REDACTED, text)
    return text
