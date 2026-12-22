"""The credential patterns persisted text is masked with, in one place (#604).

Two consumers store text that may carry a secret, and both use these rules, so a fix
here reaches both: knowledge sync (:mod:`scf_knowledge.redaction`, before a chunk is
persisted) and the Temporal payload codec (:mod:`scf_workflow.temporal.converter`,
before a payload reaches the event history).

Masked: PEM private-key blocks, AWS access-key ids, JWTs, ``Bearer`` tokens and the
credential after an ``Authorization`` scheme (``Basic``, ``token``, ...), provider tokens
(GitHub, Slack, Stripe, Google, ``sk-`` and the others in ``_TOKEN_RE``), the path of a
chat webhook URL, the ``user:password@`` part of a URL, a ``sig=`` query parameter, and
the value of an assignment whose key names a secret (``password``, ``db_password``,
``clientSecret``, ``signingKey``, upper-case ``*_TOKEN`` / ``*_SECRET`` / ``*_KEY`` /
``*_PASSWORD``), also inside JSON, escaped JSON (``\\"token\\": \\"x\\"``), ``;``-separated
connection strings and query strings.

The value of such a key is also found as XML text (``<Password>x</Password>``), as the
``value`` next to a ``name`` or ``key`` (XML attributes, JSON, a YAML list), on the line
after the key, as the fallback of ``||`` or ``??``, after a command-line flag, and as the
one string literal of a call or constructor (``password = new Secret("x")``). Also the
password of ``new NetworkCredential("user", "x")``, ``.npmrc``'s ``_auth`` and a Docker
``config.json`` registry ``auth``.

An assignment keeps its key and its quotes and loses only a literal value (a quoted
string or a token-like word), so JSON stays JSON and code that names a secret
(``password: string``, ``token = get_token()``) stays searchable.
"""

from __future__ import annotations

import base64
import re

__all__ = ["PEM_RE", "PLATFORM_KEY_PATTERN", "REDACTED", "redact_secrets"]

#: Placeholder substituted for any redacted secret (matches scf_mcp.security).
REDACTED = "[redacted]"

# PEM private-key blocks (RSA/EC/OPENSSH/PGP/etc.), up to their END line. A BEGIN
# with no END before the next BEGIN runs over the key-body lines after it, behind any
# indent, quote or comment marker, and over ``\n``-escaped lines in a one-line string.
# Whole files are scanned, so the search for an END never passes another BEGIN.
PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
    r"(?:(?:(?!-----BEGIN ).)*?-----END [A-Z0-9 ]*PRIVATE KEY-----"  # stops at a next BEGIN
    r"|(?:(?:\r?\n|(?:\\r)?\\n)[ \t>|\"'#*/]*+[A-Za-z0-9+/=]*+(?=[ \t]*(?:[\r\n\\\"',]|\Z)))*)",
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
    r"(?i)(\bauthorization\\?[\"']?[ \t]*[:=][ \t]*\\?[\"']?"
    r"(?:basic|bearer|digest|token|apikey)[ \t]+)(?![{$<\[])[^\s\"',}\\]+"
)
# Not after a ``-``, so a run of ``eyJ-eyJ-...`` is scanned once.
_JWT_RE = re.compile(r"(?<![\w-])eyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+")
_JWT_BEFORE_RE = re.compile(r"[\w-]")
_JWT_SEGMENT_RE = re.compile(r"[A-Za-z0-9_\-]+")
#: SCF's own credentials: ``scf_<kind>_<random>`` as the API (``generate_api_token``, the
#: SCIM and run tokens) and ``scf_auth.keys`` mint them, and ``scf_auth.tokens``' service
#: token; keys minted before the rename carry the old prefix and still match. The kind is
#: required, so identifiers that share the prefix (``scf_api``) are left alone.
#: One pattern, used here, by ``scf_auth.redaction`` and by the API's log filter.
_PLATFORM_KEY_KINDS = "pat|svc|agt|int|scim|run|system|model_provider|integration_token|mcp_token"
PLATFORM_KEY_PATTERN = (
    rf"\b(?:scf_(?:{_PLATFORM_KEY_KINDS})|forge_(?:{_PLATFORM_KEY_KINDS}))_[A-Za-z0-9_\-]{{20,}}"
)
# Provider tokens, by prefix. The first lookahead skips short words before the list is tried.
_TOKEN_RE = re.compile(
    r"\b(?=[\w.:/~-]{15})(?:"
    # GitHub (classic/OAuth/user/server/refresh, fine-grained PATs), GitLab, Atlassian, Linear
    r"gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|gl(?:pat|rt|dt|cbt|ptt|ft|soat|agent|oas)-[\w.-]{20,}"
    r"|AT(?:ATT|CTT)3[\w=-]{20,}|ATBB[A-Za-z0-9]{24,}|lin_(?:api|oauth|wh)_[A-Za-z0-9]{32,}"
    # Slack, Discord and Telegram bots
    r"|xox[abcdeprs](?:\.xox[bp])?-[A-Za-z0-9%-]{10,}|xapp-\d-[A-Za-z0-9-]{10,}"
    r"|[MNO](?=[\w-]{0,26}\d)[\w-]{23,27}\.[\w-]{6}\.(?=[\w-]{0,37}\d)[\w-]{27,38}"
    r"|(?:bot)?\d{8,10}:AA[\w-]{33}"
    # Stripe, Shopify, Square
    r"|[sr]k_(?:live|test)_[A-Za-z0-9]{16,}|whsec_[A-Za-z0-9+/]{24,}"
    r"|shp(?:at|ca|pa|ss)_[0-9a-fA-F]{32}|sq0(?:atp|csp)-[\w-]{22,}"
    # Google, Azure, DigitalOcean, Databricks, HashiCorp
    r"|AIza[0-9A-Za-z_-]{35}|ya29\.[\w-]{20,}|GOCSPX-[\w-]{20,}|1//0[\w-]{30,}"
    r"|[\w.~-]{3}\dQ~[\w.~-]{31,34}|do[opr]_v1_[0-9a-f]{64}|dapi[0-9a-f]{32}"
    r"|hv[sbr]\.[\w-]{24,}|[A-Za-z0-9]{14}\.atlasv1\.[\w-]{60,}"
    # model providers
    r"|sk-[A-Za-z0-9_\-]{20,}|hf_[A-Za-z0-9]{30,}|gsk_[A-Za-z0-9]{40,}|xai-[A-Za-z0-9]{40,}"
    r"|r8_[A-Za-z0-9]{30,}|pplx-[A-Za-z0-9]{40,}"
    # mail: SendGrid, Mailgun, Mailchimp; telephony: Twilio
    r"|SG\.[\w-]{16,32}\.[\w-]{16,64}|key-[0-9a-f]{32}|[0-9a-f]{32}-us\d{1,2}|SK[0-9a-f]{32}"
    # package registries: npm, PyPI, NuGet, RubyGems, Docker Hub
    r"|npm_[A-Za-z0-9]{36}|pypi-[\w-]{50,}|oy2[a-z0-9]{43}|rubygems_[0-9a-f]{48}"
    r"|dckr_[po]at_[\w-]{20,}"
    # Notion, Figma, Airtable, Postman, New Relic, Sentry, Grafana, Doppler, Supabase,
    # PlanetScale, Pulumi, 1Password, age
    r"|ntn_[A-Za-z0-9]{40,}|secret_[A-Za-z0-9]{43}|figd_[\w-]{20,}|pat[A-Za-z0-9]{14}\.[0-9a-f]{64}"
    r"|PMAK-[0-9a-f]{24}-[0-9a-f]{34}|NRAK-[A-Z0-9]{27}|sntry[su]_[\w+/=-]{40,}|gl(?:sa|c)_\w{32,}"
    r"|dp\.(?:pt|st|ct|sa|scim|audit)\.[\w.]{40,}|sbp_[0-9a-f]{40}|sb_secret_[\w-]{20,}"
    r"|pscale_(?:tkn|pw|oauth)_[\w.=-]{32,}|pul-[0-9a-f]{40}|ops_eyJ[\w-]{40,}"
    r"|AGE-SECRET-KEY-1[0-9A-Z]{58})"
)
_PLATFORM_KEY_RE = re.compile(PLATFORM_KEY_PATTERN)
# The path of an incoming-webhook URL, which is its credential; the host is kept.
_WEBHOOK_RE = re.compile(
    r"(\b(?:hooks\.slack(?:-gov)?\.com/(?:services|workflows|triggers)"
    r"|discord(?:app)?\.com/api(?:/v\d+)?/webhooks|\.webhook\.office\.com/webhookb2"
    r"|outlook\.office(?:365)?\.com/webhook|hooks\.zapier\.com/hooks/catch)/)"
    r"(?=[\w/@.-]{0,200}\d)[\w/@.-]{8,}"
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
#  * a quoted string (``"..."``, ``'...'``, ``"""..."""``, or ``\"...\"`` in escaped JSON)
#    that is not blank and not a ``${...}`` / ``{{ ... }}`` placeholder;
#  * a one-word string in backticks with no ``${...}``;
#  * a YAML block scalar, unless its first line is a placeholder or reads as prose;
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
# Not the start of a placeholder: ``$VAR``, ``${...}``, ``$(...)``, ``{...}``, ``#{...}``,
# ``%VAR%``, ``<...>`` or ``***``.
_NO_PLACEHOLDER = r"(?!\$[({A-Za-z_]|#?\{|%\w+%|<|\*\*)"
# Not prose: three words on the first line.
_NO_PROSE = r"(?!\s{0,80}\S{1,80}+[ \t]+\S{1,80}+[ \t]+\S)"
_VALUE = (
    r"(?P<value>(?P<mark>\"{3,}+|'{3})(?!\s*(?:[\"']|\$\{|\{\{))"
    rf"{_NO_PROSE}(?s:.{{1,4096}}?)(?P=mark)"
    r"|\\\"(?![ \t]*\\?\"|\$\{|\{\{)[^\"\n]*\""
    r"|(?<=[@$])\"(?![ \t]*\"|\$\{|\{\{)(?:[^\"\n]|\"\")+\""  # C# doubles a quote inside one
    r"|\"(?![ \t]*\\?\"|\$\{|\{\{)(?:(?:[^\"\\\n]|\\.)*\"|[^\"\n]*\")"
    r"|\\?'(?![ \t]*\\?'|\$\{|\{\{)[^'\n]*'"
    rf"|`(?!{_CODE_WORD}`)[^`\s\"$]+`(?=[ \t\r]*(?:[,;)]|$))"
    r"|[|>][+-]?\d?[ \t]*(?:#[^\n]*)?\r?\n(?P<indent>[ ]++)"
    rf"{_NO_PLACEHOLDER}{_NO_PROSE}(?!-[ \t]|[\w.-]+:(?:[ \t]|$))[^\n]+"
    r"(?:\n(?:(?P=indent)[^\n]*|[ \t\r]*(?=\n)))*"
    rf"|(?!@\\?[\"'])(?={_WORD}*?[\d\-+/=~!@#%^&*])(?>{_WORD}+)(?![(\[<{{]|\.\w)"
    rf"|(?!{_CODE_WORD}(?!{_WORD}))(?!(?P=key)(?!{_WORD}))(?>{_WORD}+)"
    r"(?=[ \t\r]*(?:#.*)?$|;[ \t]*(?:[A-Za-z][\w ]*=|[\"'])))"
)
# A quoted literal of one word.
_QUOTED_WORD = rf"[@$]{{0,2}}\\?[\"'`]{_NO_PLACEHOLDER}[^\s\"'`]+[\"'`]"

# ``: <type> `` before an ``=``, as in ``password: str = "x"`` or ``token: string = '...'``.
_ANNOTATION = r"(?::[ \t]*[A-Za-z_][\w.\[\]|, ]{0,64}?[ \t]*(?==))?"
# The letters before a string: C# ``@"`` and ``$"``, Python ``b"``, ``r"``, ``f"``. An
# interpolated string with a ``{hole}`` is code, so it is left alone.
_STRING_PREFIX = (
    r"(?:(?:@|[bBrRuU]{1,2}|(?:\$+@?|@\$|[rR]?[fF][rR]?)(?=\\?[\"'][^\"'\n{]*[\"']))(?=\\?[\"']))?"
)
# A call or constructor around a single string literal, as in ``new Secret("x")`` or
# ``SecretStr('x')``: the literal is the value. An accessor (``getenv("KEY")``,
# ``config.get("Db:Password")``) and a literal holding a space or an upper-case NAME
# (a prompt or a variable's name) are code, not a secret.
_WRAPPER = (
    r"(?:(?:new[ \t]+)?(?:[A-Za-z_]\w{0,64}\.){0,4}"
    r"(?!(?i:get|env|fetch|read|load|lookup|find|resolve|require|input|prompt|query)\w{0,64}\()"
    r"[A-Za-z_]\w{0,64}\([ \t]*(?=[@$]?\\?[\"']"
    r"(?!(?:[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|[A-Z]{1,32})\\?[\"'])"
    r"[^\s\"'\\]+\\?[\"'][ \t]*\)))?"
)
# What stands between a key and its value. Every gap that may cross lines is bounded.
_SEPARATOR = (
    rf"(?:\\?[\"']?[ \t]*{_ANNOTATION}(?::=|[:=])(?![=>])[ \t]*"
    # the value on the next line: a quoted word, or after ``:`` a bare token-like one
    rf"(?:(?:[(\\][ \t]*)?\r?\n[ \t]+(?={_QUOTED_WORD}))?"
    r"|\\?[\"']?[ \t]*:[ \t]*\r?\n[ ]+(?=\S*[\d+!~@#%^&*])"
    r"(?=[A-Za-z0-9+!~^&*][\w\-+/!~@#%^&*]*={0,2}[ \t\r]*$)"
    # the fallback of ``env["KEY"] ?? "value"`` or ``KEY || "value"``
    r"|\\?[\"']?[\])]{0,2}(?:\??\.\w{1,32}\(\))?\s{0,80}(?:\|\||\?\?)=?\s{0,80}"
    rf"(?={_QUOTED_WORD})){_WRAPPER}{_STRING_PREFIX}"
)


def _assignment(key: str, flags: int = 0) -> re.Pattern[str]:
    """``key`` (group ``key``), what separates it from its value, a value."""
    return re.compile(rf"(?P<head>(?P<key>{key}){_SEPARATOR}){_VALUE}", flags | re.MULTILINE)


# The word a secret's name ends in.
_SECRET_WORD = (
    r"(?i:(?<!publickey)token|secret|password|passwd|pwd|passphrase|authorization|aws_access_key_id"
    r"|(?:api|access|account|private|secret|sign|signing|signature|encrypt|encryption|decrypt"
    r"|decryption|cipher|crypto|aes|hmac|jwt|master|shared|symmetric|security|subscription"
    r"|consumer)[_-]?key"
    r"|client[_-]?secret|secret[_-]?key[_-]?base)"
)
# A name that ends in a secret word, which starts at a snake_case, kebab-case or
# camelCase boundary: ``password``, ``db_password``, ``clientSecret``, ``AccessKey``,
# ``--password``. ``token_count``, ``max_tokens`` and ``PasswordField`` do not end in one.
# Also ``.npmrc``'s ``_auth`` (a base64 ``user:password``).
_KV_SECRET_RE = _assignment(
    rf"(?<![\w-])(?:(?:[\w-]*?(?:[_-]|(?<=[a-z0-9])(?=[A-Z])))?{_SECRET_WORD}|_auth)(?![A-Za-z0-9_])"
)
# An upper-case NAME ending in _TOKEN, _SECRET, _KEY or _PASSWORD (config, ``.env``).
_UPPER_NAME = r"[A-Z][A-Z0-9_]*_(?:TOKEN|SECRET|KEY|PASSWORD|PASSPHRASE|PASS(?==))"
_NAMED_SECRET_RE = _assignment(rf"\b{_UPPER_NAME}")
# Either kind of name.
_NAME = rf"(?:(?:[\w-]*?(?:[_-]|(?<=[a-z0-9])(?=[A-Z])))?{_SECRET_WORD}|{_UPPER_NAME})(?![\w-])"
# The text of an XML element named for a secret, or of one whose ``name`` or ``key`` names
# one (``<entry key="password">x1</entry>``); that text may be a label, so it must be token-like.
_XML_TEXT_RE = re.compile(
    rf"(?P<head><(?:[\w.-]+:)?(?:(?P<key>{_NAME})(?:\s[^<>]{{0,200}})?>\s{{0,80}}(?:<!\[CDATA\[)?"
    rf"|\w{{1,32}}\s[^<>]{{0,200}}?\b(?:name|key)=\\?[\"']"
    rf"(?:[\w.:/-]{{0,100}}[.:/])?{_NAME}\\?[\"'][^<>]{{0,200}}>\s{{0,80}}"
    r"(?:<value>\s{0,80})?(?=[^\s<>]*[\d+/=~!@#%^&*])))"
    rf"(?P<value>{_NO_PLACEHOLDER}(?!(?i:(?P=key)|string|xs:string)<)"
    r"[^\s<>\"]+)(?=\s{0,80}(?:\]\]>\s{0,80})?</)"
)
# The ``value`` that goes with a ``name`` or ``key``: the next XML attribute or JSON member,
# or the next line of a YAML list.
_PAIR_RE = re.compile(
    r"(?P<head>(?i:name|key)\\?[\"']?[ \t]*[:=][ \t]*\\?[\"']?(?:[\w.:/-]{0,100}[.:/])?"
    rf"(?P<key>{_NAME})(?:\\?[\"']|(?=[ \t\r]*\n))[\s,]{{1,80}}"
    r"(?:\\?[\"']?[\w:-]{1,32}\\?[\"']?[ \t]*[:=][ \t]*"  # an attribute in between
    r"\\?[\"'][^\"'<>\n]{0,64}[\"'][\s,]{1,80}){0,2}"
    r"(?:(?i:value)[ \t]*[:=][ \t]*|\\?[\"'](?i:value)\\?[\"'][ \t]*:[ \t]*(?=\\?[\"'])))"
    rf"(?!\\?[\"'](?!{_NO_PLACEHOLDER})){_VALUE}",
    re.MULTILINE,
)
# The value after a ``--password`` flag, also as the next item of an argument list, and the
# default of ``getenv("API_KEY", "x")``. A bare one must be token-like.
_ARGUMENT_RE = re.compile(
    r"(?P<head>(?:(?<![^\s\"'`,\[])--?(?!-)"
    r"|\b(?:getenv|environ\.get|ENV\.fetch|env|define)\([ \t]*\\?[\"'])"
    rf"(?P<key>{_NAME})(?:[ \t]+(?=\\?[\"']\S[^\"'\n]*[\"']|[^\"'])"
    rf"|\\?[\"'](?:[ \t]*,)?\s{{0,80}}(?:default[ \t]*=[ \t]*)?"
    rf"(?!\\?[\"'](?:-|(?:{_CODE_WORD}|(?P=key))[\"']))(?={_QUOTED_WORD}(?!\s{{0,80}}:))"
    r"|[\"']?[ \t]*\r?\n[ \t]*-[ \t]+))"
    rf"(?P<value>\\?\"{_NO_PLACEHOLDER}(?![ \t]*\\?\")[^\"\n]*(?<=\S)\""
    rf"|\\?'{_NO_PLACEHOLDER}(?![ \t]*\\?')[^'\n]*(?<=\S)'"
    r"|(?![-$<{\[(%&|;>#=@/*.~])(?=[^\s\"'`,;|()<>\\]*[\d+=!@#%^&*])[^\s\"'`,;|()<>\\]+)"
)
# The password of ``curl -u user:password``.
_CURL_USER_RE = re.compile(
    r"(\bcurl\b[^\n]{0,100}?[ \t](?:-u|--user)[ \t=]*\\?[\"']?[\w.@-]{1,64}:)"
    r"(?![$<{\[]|(?i:pass|password|pwd|secret)\b)[^\s\"'`\\]+"
)

# The password of ``new NetworkCredential("user", "password")``, given by position.
_NETWORK_CREDENTIAL_RE = re.compile(
    r"(?P<head>\bNetworkCredential\([ \t]*(?:@?\"[^\"\n]{0,256}\"|[\w.]{1,128})[ \t]*,[ \t]*@?)"
    rf"(?P<value>\"{_NO_PLACEHOLDER}[^\"\n]+\")"
)
# The ``auth`` of a Docker ``config.json`` registry: a base64 ``user:password``, checked
# by decoding it, so ``"auth": "required"`` stays.
_DOCKER_AUTH_RE = re.compile(
    r"(\\?\"auth\\?\"[ \t]*:[ \t]*\\?\")([A-Za-z0-9+/]{4,4096}={0,2})(?=\\?\")"
)


def _docker_auth(match: re.Match[str]) -> str:
    try:
        decoded = base64.b64decode(match[2], validate=True)
    except ValueError:
        return match[0]
    return match[1] + REDACTED if b":" in decoded else match[0]


def _pem(match: re.Match[str]) -> str:
    # The block keeps its line count, so the lines after it keep their numbers.
    return REDACTED + "\n" * match.group().count("\n")


# What a masked value keeps: its opening quotes, or a block scalar's header and indent.
_OPENING_RE = re.compile(r"(?:\"{3,}|'{3}|\\?[\"'`]|[|>][^\n]*\n +)?")


def _masked_value(match: re.Match[str]) -> str:
    # A quoted value keeps its quotes (escaped or not), so JSON stays parseable, and a
    # value over several lines keeps its line count.
    value = match["value"]
    opening = _OPENING_RE.match(value)[0]  # type: ignore[index]  # it matches any text
    lines = "\n" * value.count("\n", len(opening))
    closing = "" if opening.endswith(" ") else opening
    return f"{match['head']}{opening}{REDACTED}{lines}{closing}"


# Every secret name (``_NAME``, ``_KV_SECRET_RE``, ``_NAMED_SECRET_RE``) holds one of
# these, case-folded. A text without one skips the patterns that need a name.
_NAME_HINT_RE = re.compile("token|secret|pass|pwd|auth|key")
_WORD_RUN_RE = re.compile(r"[\w-]*")


def _folded(text: str) -> str | None:
    """``text`` case-folded, or None when folding changes its length (``ß``, ``İ``)."""
    folded = text.casefold()
    return folded if len(folded) == len(text) else None


def _sub_kv_secrets(text: str) -> str:
    """``_KV_SECRET_RE.sub(_masked_value, text)``, tried only where a key can start.

    A key starts a run of ``[\\w-]`` that holds a name hint, so the pattern is matched at
    the start of each such run instead of at every position, which is where its time went.
    """
    folded = _folded(text)
    if folded is None:
        return _KV_SECRET_RE.sub(_masked_value, text)
    parts: list[str] = []
    done = 0  # text before this is copied or masked
    word_end = 0  # the run of the last hint, whose start was tried
    for hint in _NAME_HINT_RE.finditer(folded):
        start = hint.start()
        if start < max(done, word_end):
            continue
        # ``\\w`` is ``isalnum()`` or ``_``; each character is stepped over once.
        while start > done and (text[start - 1].isalnum() or text[start - 1] in "_-"):
            start -= 1
        word_end = _WORD_RUN_RE.match(text, hint.end()).end()  # type: ignore[union-attr]  # matches any text
        match = _KV_SECRET_RE.match(text, start)
        if match:
            parts += (text[done:start], _masked_value(match))
            done = match.end()
    if not parts:
        return text
    parts.append(text[done:])
    return "".join(parts)


def _jwt_end(text: str, start: int) -> int | None:
    """Where ``_JWT_RE`` matching at ``start`` would end, or ``None``.

    Three single-class runs joined by ``.``, which the class never holds, so nothing
    backtracks and a try costs the length of the token.
    """
    if start and _JWT_BEFORE_RE.match(text, start - 1):
        return None
    pos = start
    for n in range(3):
        run = _JWT_SEGMENT_RE.match(text, pos)
        if run is None or (n == 0 and run.end() - start < 4):  # ``eyJ`` and one more
            return None
        pos = run.end()
        if n < 2:
            if not text.startswith(".", pos):
                return None
            pos += 1
    return pos


def _sub_jwts(text: str) -> str:
    """``_JWT_RE.sub(REDACTED, text)``, tried only at each ``eyJ``, in linear time."""
    parts: list[str] = []
    done = 0
    start = text.find("eyJ")
    while start != -1:
        end = _jwt_end(text, start)
        if end is not None:
            parts += (text[done:start], REDACTED)
            done = end
        start = text.find("eyJ", max(start + 1, done))
    if not parts:
        return text
    parts.append(text[done:])
    return "".join(parts)


def redact_secrets(text: str) -> str:
    """Return ``text`` with secrets masked. Idempotent and never raises.

    Each pattern only runs when a cheap substring check says it can match.
    """
    if not text:
        return text
    text = PEM_RE.sub(_pem, text)
    text = _URL_USERINFO_RE.sub(r"\1", text)
    text = _SIG_PARAM_RE.sub(r"\g<1>" + REDACTED, text)
    text = _AUTH_SCHEME_RE.sub(r"\g<1>" + REDACTED, text)
    text = _BEARER_RE.sub("Bearer " + REDACTED, text)
    text = _PLATFORM_KEY_RE.sub(REDACTED, text)
    text = _TOKEN_RE.sub(REDACTED, text)
    if "hook" in text:
        text = _WEBHOOK_RE.sub(r"\g<1>" + REDACTED, text)
    if "curl" in text:
        text = _CURL_USER_RE.sub(r"\g<1>" + REDACTED, text)
    folded = _folded(text)
    # Masking only puts ``[redacted]`` in, so a text without a hint never gains one.
    named = folded is None or _NAME_HINT_RE.search(folded) is not None
    if named:
        if "<" in text:
            text = _XML_TEXT_RE.sub(_masked_value, text)
        text = _PAIR_RE.sub(_masked_value, text)
        text = _ARGUMENT_RE.sub(_masked_value, text)
    if "NetworkCredential" in text:
        text = _NETWORK_CREDENTIAL_RE.sub(_masked_value, text)
    if named:
        text = _DOCKER_AUTH_RE.sub(_docker_auth, text)
        text = _NAMED_SECRET_RE.sub(_masked_value, text)
        text = _sub_kv_secrets(text)
    if "eyJ" in text:
        text = _sub_jwts(text)
    text = _AWS_KEY_RE.sub(REDACTED, text)
    return text
