"""``scf-cli admin migrate-env <file>`` renames an env file's FORGE_* keys to SCF_* (#595)."""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from scf_api.cli import main

ORIGINAL = """\
# Swarm Code Factory settings. FORGE_SECRET_KEY must be set.
FORGE_SECRET_KEY=value=with=equals
export FORGE_PUBLIC_URL="https://scf.example/api"
  FORGE_MODEL_PROVIDER = anthropic
# FORGE_COMMENTED_OUT=1

SCF_API_PORT=8000
ANTHROPIC_API_KEY=${FORGE_MODEL_API_KEY}
TERVIN_FORGE_TOKEN=keep-me
"""

MIGRATED = """\
# Swarm Code Factory settings. FORGE_SECRET_KEY must be set.
SCF_SECRET_KEY=value=with=equals
export SCF_PUBLIC_URL="https://scf.example/api"
  SCF_MODEL_PROVIDER = anthropic
# FORGE_COMMENTED_OUT=1

SCF_API_PORT=8000
ANTHROPIC_API_KEY=${FORGE_MODEL_API_KEY}
TERVIN_FORGE_TOKEN=keep-me
"""


def _env_file(tmp_path: Path, text: str = ORIGINAL) -> Path:
    path = tmp_path / ".env"
    path.write_text(text, encoding="utf-8")
    path.chmod(0o600)
    return path


def test_keys_are_renamed_and_nothing_else_changes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _env_file(tmp_path)
    assert main(["admin", "migrate-env", str(path)]) == 0
    # Values, comments, blank lines, other tools' names: byte for byte.
    assert path.read_text(encoding="utf-8") == MIGRATED
    backup = tmp_path / ".env.bak"
    assert backup.read_text(encoding="utf-8") == ORIGINAL
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    out = capsys.readouterr().out
    assert "FORGE_SECRET_KEY -> SCF_SECRET_KEY" in out
    assert "value=with=equals" not in out  # names only


def test_running_it_again_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _env_file(tmp_path)
    assert main(["admin", "migrate-env", str(path)]) == 0
    (tmp_path / ".env.bak").unlink()
    assert main(["admin", "migrate-env", str(path)]) == 0
    assert path.read_text(encoding="utf-8") == MIGRATED
    assert not (tmp_path / ".env.bak").exists()
    assert "nothing to do" in capsys.readouterr().out


def test_a_key_set_under_both_names_is_refused_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    text = "FORGE_SECRET_KEY=a\nSCF_SECRET_KEY=b\n"
    path = _env_file(tmp_path, text)
    assert main(["admin", "migrate-env", str(path)]) == 1
    assert path.read_text(encoding="utf-8") == text
    assert not (tmp_path / ".env.bak").exists()
    assert "FORGE_SECRET_KEY and SCF_SECRET_KEY" in capsys.readouterr().err


def test_an_existing_backup_is_never_overwritten(tmp_path: Path) -> None:
    path = _env_file(tmp_path)
    (tmp_path / ".env.bak").write_text("an older backup\n", encoding="utf-8")
    assert main(["admin", "migrate-env", str(path)]) == 1
    assert path.read_text(encoding="utf-8") == ORIGINAL
    assert (tmp_path / ".env.bak").read_text(encoding="utf-8") == "an older backup\n"


def test_a_missing_file_is_an_error(tmp_path: Path) -> None:
    assert main(["admin", "migrate-env", str(tmp_path / "absent.env")]) == 1
