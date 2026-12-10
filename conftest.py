"""Root pytest configuration and shared test fixtures (plan Task 0.6).

This is the SHARED TEST SUBSTRATE every package's DB/integration tests build on.
Unit tests stay hermetic (no live services). Tests that genuinely need Postgres
request the :func:`postgres_url` / :func:`pg_engine` fixtures, which resolve a
database in this order:

1. ``SCF_TEST_DATABASE_URL`` if set (CI uses a Postgres service container);
2. a ``testcontainers`` pgvector container if the extra is installed; otherwise
3. the test is **skipped** with a clear PARKED reason — never faked.

This keeps the unit suite green in a no-network sandbox while letting Phase 2
run the same tests against real Postgres (docker compose / CI service).

Tests that hold on both databases request :func:`db_engine` and run once on each.

Tests that need Redis request :func:`redis_url`, which yields ``SCF_REDIS_URL``
(or the worker's default) when it answers a ping and skips otherwise.
``make test-services-up`` starts both services locally (``scripts/test-services.sh``).
"""

from __future__ import annotations

import os
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from scf_contracts.env import NEW_PREFIX, OLD_PREFIX, getenv

# Tests create throwaway git repositories and commit in them. A developer's
# global ``core.hooksPath`` (secret scanners, commit-message checks) would run
# on those commits, slowing or failing tests that never asked for hooks; git's
# environment config outranks global config, so this pins hooks off for every
# git subprocess the suite starts. GIT_CONFIG_PARAMETERS is how ``git -c`` reaches
# child gits; the GIT_CONFIG_COUNT slots stay free for code under test (#438).
_hooks_off = f"'core.hooksPath={os.devnull}'"
os.environ["GIT_CONFIG_PARAMETERS"] = " ".join(
    filter(None, [os.environ.get("GIT_CONFIG_PARAMETERS"), _hooks_off])
)

# Compose-text tests import scripts/rename_env_prefix.py's without_fallbacks (#595).
sys.path.append(str(Path(__file__).resolve().parent / "scripts"))

# A runner that still exports the deprecated names (the CI workflows, an old
# shell profile) would otherwise clash with tests that set the new name: move
# each one to its new name before any test reads it (#595).
for _old in [name for name in os.environ if name.startswith(OLD_PREFIX)]:
    os.environ.setdefault(NEW_PREFIX + _old.removeprefix(OLD_PREFIX), os.environ.pop(_old))

# HARD-13: the auth service fails closed without a master key (no silent
# ephemeral fallback in any environment). Provide a stable, obviously-fake test
# key process-wide so the default ``AuthService()`` constructs deterministically
# across the whole suite; tests that exercise the missing-key / dev-insecure /
# rotation paths override this per-test via ``monkeypatch``.
os.environ.setdefault("SCF_SECRET_KEY", "test-forge-master-secret-0123456789")

if TYPE_CHECKING:
    from sqlalchemy import Connection, Engine

PG_SKIP_REASON = (
    "PARKED: no Postgres available — set SCF_TEST_DATABASE_URL to a "
    "pgvector-enabled Postgres, or install the 'testcontainers' extra. "
    "DB/integration tests run in Phase 2 against docker compose / CI services."
)


def resolve_test_database_url() -> str | None:
    """Return an explicitly configured test database URL, or ``None``."""
    return getenv("SCF_TEST_DATABASE_URL") or None


def _maybe_start_testcontainer() -> Any | None:
    """Start a pgvector Postgres testcontainer if the extra is installed."""
    try:
        from testcontainers.postgres import PostgresContainer  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        return None
    container = PostgresContainer("pgvector/pgvector:pg16", driver="psycopg")
    container.start()
    return container


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    """Yield a usable Postgres URL, or skip (parked) when none is available."""
    configured = resolve_test_database_url()
    if configured:
        yield configured
        return

    container = _maybe_start_testcontainer()
    if container is None:
        pytest.skip(PG_SKIP_REASON)

    try:
        yield container.get_connection_url()
    finally:
        container.stop()


REDIS_SKIP_REASON = (
    "PARKED: no Redis answered — set SCF_REDIS_URL to a reachable Redis, or start "
    "the local test services with `make test-services-up`."
)


def resolve_test_redis_url() -> str:
    """The Redis URL the worker would use: ``SCF_REDIS_URL`` or its default."""
    return getenv("SCF_REDIS_URL") or "redis://localhost:6379/0"


def redis_url_or_skip() -> str:
    """Return the test Redis URL if it answers a ping, otherwise skip the test."""
    url = resolve_test_redis_url()
    try:
        import redis

        client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=1)
        try:
            client.ping()
        finally:
            client.close()
    except Exception as exc:
        pytest.skip(f"{REDIS_SKIP_REASON} ({url}: {exc})")
    return url


@pytest.fixture(scope="session")
def redis_url() -> str:
    """A Redis URL that answered a ping, or skip (parked) when none answers."""
    return redis_url_or_skip()


@pytest.fixture(scope="session")
def pg_engine(postgres_url: str) -> Iterator[Engine]:
    """A SQLAlchemy engine bound to a pgvector-enabled Postgres.

    Each test session is isolated in its **own private schema** (``forge_test_*``)
    rather than sharing ``public``. Every connection this engine opens routes its
    ``search_path`` to that schema (libpq ``options``), so the per-module
    ``Base.metadata.create_all``/``drop_all`` every DB test performs lands in the
    session-private schema and is torn down with it.

    Why a private schema instead of resetting ``public``: the supported test
    Postgres is a long-lived container (``docker start forge-test-pg``) or a CI
    service reused across runs, and **multiple pytest sessions can run against it
    concurrently or overlap** (parallel gate invocations, lingering connections
    from a prior run). The old strategy reset ``public`` once at session start;
    a concurrent session's reset then wiped another session's tables mid-run, and
    their per-module ``create_all`` raced on ``public`` — surfacing as
    ``pg_type_typname_nsp_index`` ``UniqueViolation`` on ``(workspace, ...)`` plus
    cascading ``relation ... does not exist`` errors (the flaky-RED whole-suite
    gate). Giving every session its own schema removes all cross-session sharing,
    so the suite is deterministic regardless of what else touches the database.

    ``public`` is kept on the ``search_path`` only so the shared, database-global
    ``vector`` extension type resolves; it is created once and never dropped. This
    is safe because every Postgres test owns its schema via ``create_all``/
    ``drop_all`` (or transactional ``pg_connection``); none relies on a
    pre-existing schema, and the configured URL is a disposable test database,
    never production.
    """
    import uuid

    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import IntegrityError, OperationalError, ProgrammingError

    schema = f"forge_test_{uuid.uuid4().hex}"

    # Bootstrap on the default search_path to provision the private schema and the
    # shared pgvector extension, then dispose — the test engine below routes every
    # connection into the private schema instead.
    bootstrap = create_engine(postgres_url, future=True)
    try:
        # pgvector lives in `public` and is shared by every session (created once,
        # left in place). Tolerate the rare race where concurrent sessions both
        # try to create it for the first time.
        try:
            with bootstrap.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public"))
        except (IntegrityError, OperationalError, ProgrammingError):
            pass
        with bootstrap.begin() as conn:
            # Self-heal: a reused DB may carry leftover SCF tables in `public`
            # from a pre-isolation or crashed run. No session keeps tables in
            # public anymore, so drop any stragglers — otherwise they would shadow
            # a session schema's create_all (has_table sees the whole search_path).
            conn.execute(
                text(
                    "DO $$ DECLARE r record; BEGIN "
                    "FOR r IN SELECT tablename FROM pg_tables "
                    "WHERE schemaname = 'public' LOOP "
                    "EXECUTE format('DROP TABLE IF EXISTS public.%I CASCADE', "
                    "r.tablename); END LOOP; END $$;"
                )
            )
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
    finally:
        bootstrap.dispose()

    url = make_url(postgres_url)
    query = dict(url.query)
    query["options"] = f"-c search_path={schema},public"
    engine = create_engine(url.set(query=query), future=True)
    try:
        yield engine
    finally:
        engine.dispose()
        teardown = create_engine(postgres_url, future=True)
        try:
            with teardown.begin() as conn:
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE'))
        finally:
            teardown.dispose()


@pytest.fixture(scope="session")
def _pg_tables(pg_engine: Engine) -> Iterator[Engine]:
    """Every table, in a schema where no other test leaves rows or drops a table."""
    import uuid

    from sqlalchemy import create_engine, text

    import scf_db.models  # noqa: F401  (registers all models)
    from scf_db.base import Base

    schema = f"scf_test_{uuid.uuid4().hex}"
    with pg_engine.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    engine = create_engine(
        pg_engine.url.update_query_dict({"options": f"-c search_path={schema},public"})
    )
    try:
        Base.metadata.create_all(engine)
        yield engine
    finally:
        engine.dispose()
        with pg_engine.begin() as conn:
            conn.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))


@pytest.fixture
def pg_database(_pg_tables: Engine) -> Iterator[Engine]:
    """A Postgres with every table there and empty."""
    from sqlalchemy import text

    from scf_db.base import Base

    yield _pg_tables
    deletes = ";".join(f'DELETE FROM "{table.name}"' for table in Base.metadata.sorted_tables)
    with _pg_tables.begin() as conn:
        # Past the append-only triggers and the foreign keys. A TRUNCATE takes 300 times as long.
        conn.execute(text("SET LOCAL session_replication_role = replica"))
        # A test that left a transaction open fails here, rather than hangs.
        conn.execute(text("SET LOCAL lock_timeout = '10s'"))
        conn.execute(text(deletes))


@pytest.fixture
def sqlite_database() -> Iterator[Engine]:
    """An in-memory SQLite with every table there and empty."""
    from sqlalchemy import StaticPool, create_engine

    import scf_db.models  # noqa: F401  (registers all models)
    from scf_db.base import Base

    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    yield engine
    engine.dispose()


@pytest.fixture(params=["sqlite", "postgres"])
def db_engine(request: pytest.FixtureRequest) -> Engine:
    """An empty database: the test runs once on SQLite and once on Postgres."""
    engine: Engine = request.getfixturevalue(
        "pg_database" if request.param == "postgres" else "sqlite_database"
    )
    return engine


@pytest.fixture
def pg_connection(pg_engine: Engine) -> Iterator[Connection]:
    """A transaction-wrapped connection; rolled back after each test."""
    with pg_engine.connect() as conn:
        transaction = conn.begin()
        try:
            yield conn
        finally:
            transaction.rollback()
