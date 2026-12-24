"""``scripts/rename_env_prefix.py``: FORGE_* to SCF_*, idempotent, with Compose fallbacks (#595)."""

from __future__ import annotations

import pytest
import rename_env_prefix  # scripts/, on the path from the root conftest

OLD = "FORGE_"  # the retired prefix (the script skips this file)


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (f"{OLD}SECRET_KEY=x", "SCF_SECRET_KEY=x"),
        (f'getenv("{OLD}RUN_TOKEN")', 'getenv("SCF_RUN_TOKEN")'),
        (f"${{{OLD}SPEC_ROOT:-/srv}}", "${SCF_SPEC_ROOT:-/srv}"),
        # Patterns that build or describe a name.
        (f'setenv(f"{OLD}{{name.upper()}}", "db")', 'setenv(f"SCF_{name.upper()}", "db")'),
        (f"every {OLD}* variable", "every SCF_* variable"),
        # Another project's name, and a quoted bare prefix, are not ours to rename.
        (f"TERVIN_{OLD}TOKEN", f"TERVIN_{OLD}TOKEN"),
        (f'startswith("{OLD}")', f'startswith("{OLD}")'),
        ("forge_task_id", "forge_task_id"),
    ],
)
def test_plain_text(before: str, after: str) -> None:
    assert rename_env_prefix.rewrite("docs/x.md", before) == after


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (
            f"  {OLD}SPEC_ROOT: ${{{OLD}SPEC_ROOT:-/srv/specs}}",
            f"  SCF_SPEC_ROOT: ${{SCF_SPEC_ROOT:-${{{OLD}SPEC_ROOT:-/srv/specs}}}}",
        ),
        (
            f"  {OLD}SECRET_KEY: ${{{OLD}SECRET_KEY:?set {OLD}SECRET_KEY}}",
            # Required: no fallback, which Compose before 5.1 would stop on.
            "  SCF_SECRET_KEY: ${SCF_SECRET_KEY:?set SCF_SECRET_KEY}",
        ),
        (
            f"image: ${{{OLD}IMAGE_REGISTRY:-ghcr.io/x}}/api:${{{OLD}VERSION:-0.1.0}}",
            f"image: ${{SCF_IMAGE_REGISTRY:-${{{OLD}IMAGE_REGISTRY:-ghcr.io/x}}}}"
            f"/api:${{SCF_VERSION:-${{{OLD}VERSION:-0.1.0}}}}",
        ),
        (
            f"A: ${{{OLD}A:-${{{OLD}B:-b}}/x}}",
            f"A: ${{SCF_A:-${{{OLD}A:-${{SCF_B:-${{{OLD}B:-b}}}}/x}}}}",
        ),
        ("P: ${CADDY_PORT:-8080}", "P: ${CADDY_PORT:-8080}"),
        (f'command: ["sh", "-c", "echo $${{{OLD}X}}"]', 'command: ["sh", "-c", "echo $${SCF_X}"]'),
    ],
)
def test_compose_reads_the_old_name_during_the_overlap(before: str, after: str) -> None:
    assert rename_env_prefix.rewrite("deploy/docker-compose.yml", before) == after
    # And the inverse, which compose-text tests read through, takes it back out.
    assert rename_env_prefix.without_fallbacks(after) == rename_env_prefix.rename(before)


def test_dockerfile_build_args_keep_the_old_name_during_the_overlap() -> None:
    before = f"ARG {OLD}SANDBOX_BASE=base:latest\nFROM ${{{OLD}SANDBOX_BASE}}\n"
    after = (
        f"ARG {OLD}SANDBOX_BASE=base:latest\nARG SCF_SANDBOX_BASE=${{{OLD}SANDBOX_BASE}}\n"
        "FROM ${SCF_SANDBOX_BASE}\n"
    )
    assert rename_env_prefix.rewrite("deploy/sandbox/go.Dockerfile", before) == after


@pytest.mark.parametrize(
    ("path", "text"),
    [
        (
            "deploy/docker-compose.yml",
            f"A: ${{{OLD}A:-${{{OLD}B:-b}}/x}}\nB: ${{{OLD}C:?set {OLD}C}}",
        ),
        ("deploy/sandbox/go.Dockerfile", f"ARG {OLD}SANDBOX_BASE=b\nFROM ${{{OLD}SANDBOX_BASE}}"),
        ("docs/x.md", f"{OLD}X and TERVIN_{OLD}TOKEN"),
    ],
)
def test_a_second_run_changes_nothing(path: str, text: str) -> None:
    once = rename_env_prefix.rewrite(path, text)
    assert rename_env_prefix.rewrite(path, once) == once


def test_the_tree_has_nothing_left_to_rename() -> None:
    """The acceptance check: every old name left is in a file the script exempts."""
    assert rename_env_prefix.pending() == []
