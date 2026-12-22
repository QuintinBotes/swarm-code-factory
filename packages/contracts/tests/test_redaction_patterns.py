"""The shapes :mod:`scf_contracts.redaction` masks, the ones it leaves, and its cost.

Every value is made up, and token-shaped ones are built from parts, so a secret scanner
finds none in this file.
"""

from __future__ import annotations

import base64
import re
import time
from collections.abc import Callable

import pytest

from scf_contracts import redaction
from scf_contracts.redaction import REDACTED, redact_secrets

#: Three double quotes, which a raw string literal cannot hold.
RAW = '"' * 3

MASKED = [
    # XML elements and key/value configuration
    "<Password>hunter2</Password>",
    '<ns:ClientSecret id="1">hunter2</ns:ClientSecret>',
    "<Password>\n  hunter2\n</Password>",
    "<Password><![CDATA[hunter2]]></Password>",
    '<add key="ApiKey" value="hunter2"/>',
    '<add key="Smtp:Password"\n     value="hunter2" />',
    '<add key="ApiKey" xdt:Transform="Replace" value="hunter2"/>',
    "<property name='spring.datasource.password' value='hunter2'/>",
    '<env name="API_TOKEN" value="hunter2"/>',
    '<entry key="password">hunter2</entry>',
    '<property name="hibernate.connection.password">hunter2</property>',
    '<setting name="ApiKey" serializeAs="String">\n  <value>hunter2</value>\n</setting>',
    '<machineKey decryptionKey="hunter2"/>',
    # strings with a prefix, and raw strings
    'password = @"hunter2";',
    'password = $@"a""hunter2";',
    'apiKey = $"hunter2";',
    f"password = {RAW}hunter2{RAW};",
    f"password = {RAW}\n    hunter2\n    {RAW};",
    f'password = {RAW}"hunter2"{RAW};',
    "password = '''hunter2'''",
    'password = b"hunter2"',
    "password = r'hunter2'",
    'password = f"hunter2"',
    "password := `hunter2`",
    'password = "a\\"hunter2"',
    # the value on the line after its key
    "password: |\n  hunter2\nport: 1",
    "password: |-  # note\n    hunter2\n",
    "signing_key: >\n  abc\n\n  hunter2\nport: 1",
    "password: |\r\n  hunter2\r\nport: 1\r\n",
    "password:\n  hunter2\n",
    'password:\n  "hunter2"\n',
    "- name: API_TOKEN\n  value: hunter2\n",
    "  - name: db-password\n    value: 'hunter2'\n",
    '{"name": "API_TOKEN", "value": "hunter2"}',
    '{\n  "Key": "ApiKey",\n  "Type": "String",\n  "Value": "hunter2"\n}',
    '{ name = "API_TOKEN", value = "hunter2" }',
    'api_key = (\n    "hunter2"\n)',
    'const string ApiKey =\n    "hunter2";',
    "const clientSecret =\n  'hunter2';",
    # fallback values
    'const apiKey = process.env.API_KEY || "hunter2";',
    "process.env['API_KEY'] || 'hunter2'",
    'var key = config["ApiKey"] ?? "hunter2";',
    'Environment.GetEnvironmentVariable("API_KEY")\n    ?? "hunter2";',
    "process.env.API_KEY?.trim() || 'hunter2'",
    "options.password ??= 'hunter2'",
    "options.token ?? `hunter2`",
    'os.getenv("API_KEY", "hunter2")',
    'env("SECRET_KEY", default="hunter2")',
    # command-line flags
    "mysql --password hunter2 -h db",
    '--password "hunter2 and more"',
    "cmd \\\n  --api-key hunter2 \\\n  --verbose",
    "New-Login -Password 'hunter2'",
    '["--password", "hunter2"]',
    "- --password\n- hunter2\n",
    '  - "--client-secret"\n  - "hunter2"\n',
    "curl -s " + "-u admin:hunter2 https://example.net",
    # signing, encryption and other key names
    'signingKey: "hunter2"',
    '"EncryptionKey": "hunter2"',
    'IssuerSigningKey = "hunter2"',
    "jwt_key = 'hunter2'",
    "hmac-key: hunter2",
    'masterKey = "hunter2"',
    'decryption_key="hunter2"',
    'sharedKey: "hunter2"',
    "secret_key_base: hunter2",
    "Ocp-Apim-Subscription-Key: hunter2",
    'passphrase: "hunter2"',
    "GPG_PASSPHRASE=hunter2",
    "SMTP_PASS=hunter2",
    # a literal wrapped in a constructor or call
    'Create(password: new Secret("hunter2"))',
    'Create(apiKey: new Secret("hunter2"))',
    'var password = new Secret("hunter2");',
    '    Password = new Secret("hunter2"),',
    "token = SecretStr('hunter2')",
    'client_secret = Secrets.Of(@"hunter2")',
    'new NetworkCredential("user", "hunter2")',
    'new NetworkCredential(user.Name, @"hunter2", "domain")',
    "_auth=hunter2",
    "//registry.example.net/:_auth=hunter2",
]


@pytest.mark.parametrize("shape", MASKED)
def test_masks_the_value_and_keeps_the_rest(shape: str) -> None:
    out = redact_secrets(shape)
    assert "hunter2" not in out
    assert REDACTED in out
    assert redact_secrets(out) == out
    assert out.count("\n") == shape.count("\n")  # line numbers hold


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("<Password>word</Password>", f"<Password>{REDACTED}</Password>"),
        ('<add key="ApiKey" value="word"/>', f'<add key="ApiKey" value="{REDACTED}"/>'),
        ('password = @"a""b";', f'password = @"{REDACTED}";'),
        ('password = "a\\"b";', f'password = "{REDACTED}";'),
        (
            f"password = {RAW}\n  a\n  {RAW};\nnext",
            f"password = {RAW}{REDACTED}\n\n{RAW};\nnext",
        ),
        ("token: |\n  a1\n  b1\nport: 1", f"token: |\n  {REDACTED}\n\nport: 1"),
        ("- name: API_TOKEN\n  value: word", f"- name: API_TOKEN\n  value: {REDACTED}"),
        ("x.password || 'word'", f"x.password || '{REDACTED}'"),
        ("tool --token abc123 --x", f"tool --token {REDACTED} --x"),
        ('["--password", "word", "--x"]', f'["--password", "{REDACTED}", "--x"]'),
        ('x(password: new Secret("word"))', f'x(password: new Secret("{REDACTED}"))'),
        ('new NetworkCredential("u", "word")', f'new NetworkCredential("u", "{REDACTED}")'),
    ],
)
def test_loses_only_the_value(text: str, expected: str) -> None:
    assert redact_secrets(text) == expected
    assert redact_secrets(expected) == expected


def test_masks_a_long_wrapped_literal() -> None:
    value = base64.b64encode(bytes(range(66))).decode()  # 88 characters
    out = redact_secrets(f'Create(password: new Secret("{value}"));')
    assert out == f'Create(password: new Secret("{REDACTED}"));'


def test_masks_a_docker_registry_auth() -> None:
    auth = base64.b64encode(b"user:hunter2").decode()
    config = '{"auths": {"registry.example.net": {"auth": "%s"}}}'
    assert redact_secrets(config % auth) == config % REDACTED
    escaped = '{\\"auths\\": {\\"h\\": {\\"auth\\": \\"%s\\"}}}'
    assert redact_secrets(escaped % auth) == escaped % REDACTED
    # Not a base64 ``user:password``.
    for value in ("required", base64.b64encode(b"abcdef").decode(), "not base64!"):
        assert redact_secrets(config % value) == config % value


HEX = "0123456789abcdef"
TOKENS = {
    "gitlab": "glpat" + "-" + "a1" * 12,
    "atlassian": "ATATT" + "3x" + "a" * 40,
    "linear": "lin" + "_api_" + "a" * 40,
    "slack-app": "xapp" + "-1-" + "a" * 20,
    "slack-cookie": "xoxd" + "-" + "a" * 20,
    "discord-bot": "M" + "a1" * 12 + "." + "a" * 6 + "." + "a1" * 14,
    "telegram": "123456789" + ":AA" + "a" * 33,
    "stripe-test": "sk" + "_test_" + "a" * 24,
    "stripe-webhook": "whsec" + "_" + "a" * 32,
    "shopify": "shpat" + "_" + HEX * 2,
    "square": "sq0atp" + "-" + "a" * 22,
    "google-oauth": "ya29" + "." + "a" * 40,
    "google-client": "GOCSPX" + "-" + "a" * 28,
    "azure-ad": "abc" + "8Q~" + "a" * 34,
    "digitalocean": "dop" + "_v1_" + HEX * 4,
    "databricks": "dapi" + HEX * 2,
    "vault": "hvs" + "." + "a" * 30,
    "terraform": "a" * 14 + "." + "atlasv1" + "." + "a" * 60,
    "huggingface": "hf" + "_" + "a" * 34,
    "groq": "gsk" + "_" + "a" * 52,
    "xai": "xai" + "-" + "a" * 80,
    "replicate": "r8" + "_" + "a" * 37,
    "perplexity": "pplx" + "-" + "a" * 48,
    "sendgrid": "SG" + "." + "a" * 22 + "." + "a" * 43,
    "mailgun": "key" + "-" + HEX * 2,
    "mailchimp": HEX * 2 + "-us12",
    "twilio": "SK" + HEX * 2,
    "npm": "npm" + "_" + "a" * 36,
    "pypi": "pypi" + "-" + "a" * 60,
    "nuget": "oy2" + "a" * 43,
    "rubygems": "rubygems" + "_" + HEX * 3,
    "docker": "dckr" + "_pat_" + "a" * 27,
    "notion": "ntn" + "_" + "a" * 46,
    "figma": "figd" + "_" + "a" * 40,
    "airtable": "pat" + "a" * 14 + "." + HEX * 4,
    "postman": "PMAK" + "-" + "a" * 24 + "-" + "b" * 34,
    "newrelic": "NRAK" + "-" + "A" * 27,
    "sentry": "sntrys" + "_" + "a" * 60,
    "grafana": "glsa" + "_" + "a" * 32 + "_" + "a" * 8,
    "doppler": "dp" + ".pt." + "a" * 43,
    "supabase": "sbp" + "_" + "a" * 40,
    "planetscale": "pscale" + "_tkn_" + "a" * 43,
    "pulumi": "pul" + "-" + "a" * 40,
    "age": "AGE-SECRET" + "-KEY-1" + "Q" * 58,
}


@pytest.mark.parametrize("token", TOKENS.values(), ids=TOKENS)
def test_masks_a_provider_token(token: str) -> None:
    assert redact_secrets(f"use {token} here") == f"use {REDACTED} here"
    # Too short to be one.
    assert redact_secrets(f"use {token[:10]} here") == f"use {token[:10]} here"


@pytest.mark.parametrize(
    "prefix",
    [
        "https://hooks.slack.com" + "/services/",
        "https://discord.com" + "/api/webhooks/",
        "https://acme.webhook.office.com" + "/webhookb2/",
        "https://hooks.zapier.com" + "/hooks/catch/",
    ],
)
def test_masks_the_path_of_a_webhook_url(prefix: str) -> None:
    assert redact_secrets(f'"{prefix}T1/B2/abcdefgh"') == f'"{prefix}{REDACTED}"'
    assert redact_secrets(f"{prefix}<your path>") == f"{prefix}<your path>"


LEFT_ALONE = [
    # XML: empty, placeholder, label, markup, generics
    "<Password></Password>",
    "<Password>  </Password>",
    "<Password>{value}</Password>",
    "<Password>${DB_PASSWORD}</Password>",
    "<Password>$(DbPassword)</Password>",
    "<Password>%DB_PASSWORD%</Password>",
    "<Password><Input/></Password>",
    "<password>Password</password>",
    "<password>Enter your password</password>",
    "<Token>string</Token>",
    "<TokenList>a1</TokenList>",
    "Task<Token> Read(List<Secret> all1);",
    '<string name="password">Passwort</string>',
    '<data name="Password"><value>Enter 1 word</value></data>',
    '<span class="token">abc1</span>',
    '<input type="password" name="password" value="" />',
    '<input type="password" name="password" value={value1} />',
    '<add key="ApiKey" value=""/>',
    '<add key="ApiKey" value="${API_KEY}"/>',
    '<add key="ApiKey" value="<your key>"/>',
    '<add key="PasswordMinLength" value="12"/>',
    '<add key="Theme" value="dark1"/>',
    # strings: empty, interpolated code, types, docstrings
    'password = @"";',
    'password = $"{value}";',
    'token = $"Bearer {accessToken}";',
    'token = f"{user}-{day1}"',
    "token = `${user}-1`",
    "token: `string`",
    "`token`: `abc1` is the first one",
    f"password = {RAW}{RAW};",
    f"token = {RAW}${{value}}{RAW}",
    f"FORMAT_KEY = {RAW}\nUnknown format 1 in a string.\n{RAW}",
    f"class Token:\n    {RAW}A token.{RAW}",
    # the next line: empty, placeholder, prose, a mapping, a list, code
    "password: |\nport: 1",
    "password: |\n  {{ .Values.password }}\n",
    "password: >-\n  ${DB_PASSWORD}\n",
    "token: |\n  Use this token to sign in.\n",
    "token:\n  required: true",
    "secret:\n  - name1",
    "token:\n  string\n",
    "if token:\n    return x1",
    "rotate-token:\n\t./rotate1.sh",
    "password:\n    'Your password is 1 word'",
    "token =\n    get_token1()",
    "- name: API_TOKEN\n  valueFrom:\n    secretKeyRef: x1",
    "- name: API_TOKEN\n  value: $(API_TOKEN)",
    "- name: API_TOKEN\n  value: ''",
    "- name: API_TOKEN\n- name: LEVEL\n  value: debug1",
    "- name: LEVEL\n  value: debug1",
    '{"name": "API_TOKEN", "value": 5}',
    '{"type": "Token", "value": "("}',
    "def find(token, value=1): ...",
    # fallbacks: empty, code, prose, types
    'process.env.API_KEY || ""',
    "token || other1",
    "token ?? null",
    'config["ApiKey"] ?? throw new Missing("key1")',
    'password || "Password is required"',
    "token?: 'a1' | 'b1'",
    'os.getenv("API_KEY")',
    'os.getenv("API_KEY", "")',
    'os.getenv("LOG_LEVEL", "info1")',
    'form.get("token", default1)',
    # flags: prose, placeholders, other flags, option declarations
    "use --password to set it",
    "--password and --user x1",
    "--token <token>",
    "--token $TOKEN",
    '--token "$TOKEN"',
    "--password-stdin x1",
    "--max-tokens 4096",
    "--token-file x1",
    "| --token | x1 |",
    '.option("--token <t>", "The token 1")',
    '@click.option("--api-key", "api_key", default=1)',
    'add_argument("--token", "-t1")',
    'add_argument("--token", help="The 1 token")',
    '["--password", password1]',
    "- --password\n- --verbose1",
    'command = "--token " + value1 + " --verbose"',
    '{"command": "login --password", "cwd": "/tmp1"}',
    "['(-token', ')-token', '[-token']",
    "docker run -u 1000:1000 image1",
    "curl -u $USER:$PASS https://example.net",
    "curl -u user:password https://example.net",
    "<PublicKeyToken>0123456789abcdef</PublicKeyToken>",
    "Example, Version=1.0.0.0, PublicKeyToken=0123456789abcdef",
    # names
    "signingKey: CryptoKey;",
    "encryptionKey = loadKey()",
    "signingKey = signingKey",
    "const encryptionKey = await derive(x1)",
    "the signing key and the encryption key",
    "signing_key_id: abc1",
    "cache_key = 'x1'",
    "primaryKey: 'id1'",
    "storageKey: 'theme1'",
    "session_key = 'cart1'",
    "publicKey = 'abc1'",
    "STENCIL_PASS_DEPTH_PASS: 0x0B96;",
    # a call or constructor that is code, not a wrapped literal
    "new Secret(name1)",
    "password = GetPassword()",
    "password = new Secret(name1)",
    'password = Secret(value1, "x1")',
    'password = Secret("a1" + b1)',
    'password = os.getenv("DB_PASSWORD1")',
    'token = config.get("auth:token1")',
    'password = input("Your password: ")',
    'api_key = Secret("API_KEY")',
    "new NetworkCredential(user, password1)",
    'new NetworkCredential("user", "")',
    "basic_auth = true",
    '"auth": "required1"',
    # near a provider token
    "npm_config_registry_and_more_words_here",
    "hf_hub_download_and_more_words_here_1",
    "key-value-store-with-a-long-name1",
    "Example.Module1.AnotherVeryLongNamespaceName1",
]


@pytest.mark.parametrize("text", LEFT_ALONE)
def test_leaves_code_prose_and_placeholders_alone(text: str) -> None:
    assert redact_secrets(text) == text


#: Runs that a pattern with nested or unanchored repeats takes quadratic time on.
ADVERSARIAL = [
    "a", "-", "a-", "A_", "aB", ".", " ", "\n ", '"', "\\", "<", "_KEY",
    "password", "password ", "password=", 'password="', f"password={RAW}", 'password=@"a',
    'password="a\\"', "password=`a", "password:\n ", "password: |\n", "password: |\n  x\n",
    "password: |\n\n", "--password ", '"--password",', "- --password\n", "--a-", "MA.-",
    "<password>", "<a ", "<password a", '<a name="', "<password>\n ", "<password><![CDATA[",
    'name="password" ', 'name="password" x="y" ', 'name="a.', "token\n value",
    "token || ", "token ?? \n", "token      ", "token.a()", 'getenv("token",',
    "eyJ", "eyJ-", "eyJa.", ".eyJa", ".eyJa.b", "eyJa.b.", "glpat-a ", "SG.", "123456789:",
    "8Q~", "curl -u ",
    "hooks.slack.com/services/", "M-", "Ma-", "name:a.", 'token || "',
    "password=new a(", "password=a.", 'password=a("', "NetworkCredential(",
    'NetworkCredential("a",', '"auth":"', '"auth":"a', "_auth=",
]  # fmt: skip


@pytest.mark.parametrize("run", ADVERSARIAL)
def test_a_long_run_costs_linear_time(run: str) -> None:
    text = (run * (200_000 // len(run) + 1))[:200_000]
    started = time.process_time()
    redact_secrets(text)
    # About 0.1 s; a quadratic pattern takes several seconds to minutes.
    assert time.process_time() - started < 2.0


def test_one_key_before_a_long_run_costs_linear_time() -> None:
    heads = ("password", "password=", "password: |\n", 'password="', "<password>", "--token")
    for head in (*heads, "password = new Secret(", 'NetworkCredential("a", ', '"auth": "'):
        for run in (" ", " \n", 'a"', "\\a", '""', "  x\n"):
            text = head + run * (200_000 // len(run))
            started = time.process_time()
            redact_secrets(text)
            assert time.process_time() - started < 2.0, (head, run)


def test_a_cut_off_key_block_costs_linear_time() -> None:
    for line in ("\n", "\\n"):
        for run in ("/", "#", "a", "/a", "//\n", "//\\n"):
            body = run * (200_000 // len(run))
            text = "-----BEGIN PRIVATE KEY-----" + line + body + "-----END X"
            started = time.process_time()
            redact_secrets(text)
            assert time.process_time() - started < 2.0, (line, run)


def _source_corpus() -> list[str]:
    """About 1 MB of made-up code and configuration in 40-line files, few secrets in it."""
    words = [
        "user",
        "order",
        "item",
        "cache_key",
        "token_count",
        "auth_mode",
        "sort_key",
        "value",
        "client",
    ]
    lines = [
        "def {0}(self, {1}: int = 1) -> str:",
        "    {0} = self.{1}.get('{2}', 12)",
        "    var {0} = await _{1}.FetchAsync({2}, ct);",
        "export const {0} = ({1}: string): number => {2}.length;",
        '  "{0}": "{1}-{2}",',
        '<add key="{0}" value="{1}" />',
        "{0}:\n  - name: {1}\n    value: {2}",
        "# the {0} and the {1} of a {2}",
        'password = "{0}1"',
    ]
    files = []
    for n in range(600):
        rows = []
        for i in range(40):
            k = n * 40 + i
            picks = (words[k % 9], words[k * 7 % 9], words[k * 3 % 9])
            rows.append(lines[k * 5 % len(lines)].format(*picks))
        files.append("\n".join(rows))
    return files


def test_redaction_throughput_stays_within_a_budget() -> None:
    # Measured against a plain word scan of the same text, so a slower machine moves both.
    # Redaction takes about 14 scans' time here and 16 on CI runners; before the name patterns
    # were prefiltered it took about 20 here (#926).
    files = _source_corpus()
    words = re.compile(r"[\w-]+")

    def cost(work: Callable[[str], object]) -> float:
        best = float("inf")
        for _ in range(3):
            started = time.process_time()
            for text in files:
                work(text)
            best = min(best, time.process_time() - started)
        return best

    ratio = cost(redact_secrets) / cost(words.findall)
    assert ratio < 18, ratio


@pytest.mark.parametrize(
    "text",
    [
        *MASKED,
        *LEFT_ALONE,
        "a password=x1 b_token: y1 cKey=z1 apiKey='w1'",
        "x.password=a1;db_token=b1",
        "\u017fecret=a1",  # a long s, which folds to ``secret``
        "straße_password=a1",  # folding changes the length
        "KEY_KEY_KEY=a1 token_token_token=b1",
    ],
)
def test_matching_at_word_starts_finds_what_the_pattern_finds(text: str) -> None:
    expected = redaction._KV_SECRET_RE.sub(redaction._masked_value, text)
    assert redaction._sub_kv_secrets(text) == expected


def test_platform_keys_are_masked_and_words_sharing_their_prefix_are_not() -> None:
    import secrets

    random = secrets.token_urlsafe(32)  # what generate_api_token puts after the kind
    keys = [
        "forge_system_" + random,
        "forge_svc_a1b2c3d4_" + random,
        "scf_mcp_token_" + random,
        "scf_pat_a1b2c3d4_" + random,
    ]
    words = "scf_api forge_test scf_system_prompt forge_svc_short"
    out = redact_secrets(" ".join([*keys, words]))
    assert out == " ".join([REDACTED] * len(keys) + [words])


@pytest.mark.parametrize(
    "text",
    [
        "eyJa.b.c",
        "x eyJhbGci.eyJzdWIi.sig-_1 y",
        "aeyJa.b.c eyJ.b.c eyJa.b eyJa..c",
        "eyJeyJa.b.c.d.e",
        "-eyJa.b.c é eyJa.b.c",
        "eyJa.b.c" * 3,
        "eyJ" * 50 + ".a.b",
    ],
)
def test_jwts_masked_at_each_start_match_the_pattern(text: str) -> None:
    assert redaction._sub_jwts(text) == redaction._JWT_RE.sub(redaction.REDACTED, text)
