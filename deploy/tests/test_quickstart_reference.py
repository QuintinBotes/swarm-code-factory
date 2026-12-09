"""The self-hosting quickstart names only things that exist (issue #224, criterion 2).

``docs/self-hosting/quickstart.md`` is parsed, not run. Every compose file,
compose service, compose profile, make target, repository path and environment
variable it names must exist in ``deploy/``, ``Makefile`` or ``.env.example``.
The checker is also run on a page with one wrong name of each kind, so a check
that silently stops matching fails too.
"""

from __future__ import annotations

import re
import shlex
from functools import cache
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml")

REPO = Path(__file__).resolve().parents[2]
DEPLOY = REPO / "deploy"
QUICKSTART = REPO / "docs" / "self-hosting" / "quickstart.md"
#: Files the page tells the reader to create; they do not exist in a clone.
CREATED_BY_READER = {"deploy/.env"}

FENCE = re.compile(r"^```[^\n]*\n(.*?)^```", re.M | re.S)
INLINE = re.compile(r"`([^`\n]+)`")
LINK = re.compile(r"\]\(([^)\s]+)\)")
PATH = re.compile(r"(?<![\w/.-])(?:\./)?((?:deploy|docs|apps|packages|scripts)/[\w./-]*[\w-])")
ENV_REF = re.compile(r"\$\{?([A-Z][A-Z0-9_]+)")
ENV_SET = re.compile(r"(?<![\w-])([A-Z][A-Z0-9_]+)=")
ENV_SPAN = re.compile(r"^([A-Z][A-Z0-9_]{2,})(?:=\S*)?$")
#: Options of docker compose and its subcommands that take a value.
VALUE_OPTS = {
    "-f", "--file", "-p", "--project-name", "--profile", "--env-file", "--project-directory",
    "-e", "--env", "-u", "--user", "--entrypoint", "-w", "--workdir", "-t", "--timeout",
    "--tail", "--format", "--index", "--scale", "--wait-timeout", "--pull",
}  # fmt: skip
ONE_SERVICE = {"exec", "run"}
MANY_SERVICES = {"up", "start", "stop", "restart", "logs", "ps", "build", "pull", "create", "rm"}


def _compose_files() -> list[Path]:
    return sorted(DEPLOY.glob("docker-compose*.yml"))


@cache
def _compose(rel: str) -> dict:
    return yaml.safe_load((REPO / rel).read_text(encoding="utf-8"))


@cache
def _known_env() -> frozenset[str]:
    names: set[str] = set()
    scripts = [p for p in DEPLOY.glob("scripts/*") if p.is_file()]
    sources = [*_compose_files(), *scripts, DEPLOY / "caddy" / "Caddyfile"]
    for path in sources:
        text = path.read_text(encoding="utf-8")
        names |= set(ENV_REF.findall(text))
        names |= set(re.findall(r"^\s*-?\s*([A-Z][A-Z0-9_]+)\s*[:=]", text, re.M))
    names |= set(ENV_REF.findall((REPO / "Makefile").read_text(encoding="utf-8")))
    env_example = (REPO / ".env.example").read_text(encoding="utf-8")
    names |= set(re.findall(r"^\s*#?\s*([A-Z][A-Z0-9_]+)=", env_example, re.M))
    return frozenset(names)


@cache
def _make_targets() -> frozenset[str]:
    text = (REPO / "Makefile").read_text(encoding="utf-8")
    return frozenset(re.findall(r"^([A-Za-z0-9_.-]+):", text, re.M))


def _commands(code: str) -> list[list[str]]:
    """Shell commands in a code block: continuations joined, split on && ; and |."""
    joined = code.replace("\\\n", " ")
    commands = []
    for line in joined.splitlines():
        for part in re.split(r"&&|\|\||;|\|", line):
            try:
                tokens = shlex.split(part, comments=True)
            except ValueError:
                continue
            if tokens:
                commands.append(tokens)
    return commands


def _check_compose(tokens: list[str]) -> list[str]:
    i = tokens.index("compose") + 1
    files: list[str] = []
    profiles: list[str] = []
    while i < len(tokens) and tokens[i].startswith("-"):
        opt = tokens[i]
        if opt in ("-f", "--file"):
            files.append(tokens[i + 1])
        elif opt == "--profile":
            profiles.append(tokens[i + 1])
        i += 2 if opt in VALUE_OPTS else 1
    if i >= len(tokens):
        return []
    sub, rest = tokens[i], tokens[i + 1 :]
    problems = [f"compose file {f} does not exist" for f in files if not (REPO / f).is_file()]
    if problems:
        return problems
    docs = [_compose(f) for f in files] or [
        _compose(str(p.relative_to(REPO))) for p in _compose_files()
    ]
    services = {name for d in docs for name in d.get("services", {})}
    known_profiles = {
        p for d in docs for s in d["services"].values() for p in s.get("profiles", [])
    }
    problems += [f"compose profile {p} does not exist" for p in profiles if p not in known_profiles]
    positional = []
    j = 0
    while j < len(rest):
        if rest[j].startswith("-"):
            j += 2 if rest[j] in VALUE_OPTS else 1
            continue
        positional.append(rest[j])
        j += 1
    if sub == "cp":
        named = [p.split(":", 1)[0] for p in positional if ":" in p]
    elif sub in ONE_SERVICE:
        named = positional[:1]
    elif sub in MANY_SERVICES:
        named = positional
    else:
        named = []
    return problems + [f"compose service {s} does not exist" for s in named if s not in services]


def problems_in(markdown: str, base: Path = QUICKSTART.parent) -> list[str]:
    """Every name in ``markdown`` that does not exist in the repository."""
    blocks = FENCE.findall(markdown)
    prose = FENCE.sub("", markdown)
    spans = INLINE.findall(prose)
    problems: list[str] = []

    for block in blocks:
        for tokens in _commands(block):
            if "docker" in tokens and "compose" in tokens:
                problems += _check_compose(tokens)
            if tokens[0] == "make":
                targets = [t for t in tokens[1:] if not t.startswith("-") and "=" not in t]
                problems += [
                    f"make target {t} does not exist" for t in targets if t not in _make_targets()
                ]
    for span in spans:
        if span.startswith("make "):
            problems += [
                f"make target {t} does not exist"
                for t in span.split()[1:]
                if t not in _make_targets()
            ]
        if span.startswith("docker compose"):
            problems += _check_compose(shlex.split(span))

    code = "\n".join(blocks + spans)
    for path in sorted(set(PATH.findall(code))):
        if path not in CREATED_BY_READER and not (REPO / path).exists():
            problems.append(f"path {path} does not exist")
    for target in LINK.findall(prose):
        target = target.split("#", 1)[0]
        if target and not re.match(r"^[a-z]+:", target) and not (base / target).exists():
            problems.append(f"link {target} does not exist")

    env = set(ENV_REF.findall(code)) | set(ENV_SET.findall(code))
    env |= {m.group(1) for s in spans if (m := ENV_SPAN.match(s))}
    problems += [f"environment variable {v} does not exist" for v in sorted(env - _known_env())]
    return problems


def test_quickstart_names_only_things_that_exist() -> None:
    assert problems_in(QUICKSTART.read_text(encoding="utf-8")) == []


def test_quickstart_pastes_no_admin_key() -> None:
    """Criterion 1: sign-in is the single-use link, never a minted admin key."""
    page = QUICKSTART.read_text(encoding="utf-8")
    assert "FORGE_SEED_ADMIN_KEY" not in page
    assert "sign-in-link" in page


def test_quickstart_has_no_manual_migration_step() -> None:
    """#657: the compose file's `migrate` one-shot applies the migrations on `up`."""
    page = QUICKSTART.read_text(encoding="utf-8")
    assert "alembic" not in page
    assert "`migrate`" in page


def test_checker_reports_each_kind_of_missing_name() -> None:
    page = """
Set `FORGE_NO_SUCH_VARIABLE` and read [the guide](no-such-page.md).

```bash
docker compose -f deploy/docker-compose.nope.yml up -d
docker compose -f deploy/docker-compose.yml --profile nope up -d no-such-service
docker compose -f deploy/docker-compose.yml exec -T ghost scf-cli version
make no-such-target
python3 deploy/scripts/no_such_script.py
NOT_A_REAL_VAR=1 docker compose -f deploy/docker-compose.yml ps
```
"""
    found = problems_in(page)
    expected = [
        "compose file deploy/docker-compose.nope.yml does not exist",
        "compose profile nope does not exist",
        "compose service no-such-service does not exist",
        "compose service ghost does not exist",
        "make target no-such-target does not exist",
        "path deploy/scripts/no_such_script.py does not exist",
        "link no-such-page.md does not exist",
        "environment variable FORGE_NO_SUCH_VARIABLE does not exist",
        "environment variable NOT_A_REAL_VAR does not exist",
    ]
    for item in expected:
        assert item in found, (item, found)


def test_checker_accepts_names_that_exist() -> None:
    page = """
```bash
docker compose -f deploy/docker-compose.yml --profile observability up -d api worker
docker compose -f deploy/docker-compose.yml exec -T -e FORGE_SANDBOX_KIND=container api true
docker compose -f deploy/docker-compose.yml cp caddy:/data/root.crt .
make smoke
deploy/scripts/preflight.sh
```
See [the single-user profile](single-user.md) and `FORGE_PUBLIC_URL`.
"""
    assert problems_in(page) == []
