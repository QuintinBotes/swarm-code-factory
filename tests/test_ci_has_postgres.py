"""CI never skips what can only be proven on Postgres (#746)."""

from __future__ import annotations

import os

import pytest
from sqlalchemy import text


def test_ci_reaches_postgres(request: pytest.FixtureRequest) -> None:
    """Without Postgres the tests that need it are skipped, which a green CI run would hide."""
    if not os.environ.get("CI"):
        pytest.skip("only CI must have a Postgres")
    try:
        engine = request.getfixturevalue("pg_engine")
    except pytest.skip.Exception as skipped:
        pytest.fail(f"CI has no Postgres: {skipped}")
    with engine.connect() as connection:
        assert connection.execute(text("SELECT 1")).scalar_one() == 1
