"""forge reaches a TLS-only Postgres with only the Helm chart's environment (#405).

The chart gives every Postgres client a URL without the password, ``PGPASSWORD``
by secretKeyRef, ``PGSSLMODE`` and ``PGSSLROOTCERT``; libpq, under psycopg, reads
the last three. This starts a Postgres that accepts TLS connections only, for a
user whose password holds URL-reserved characters, runs ``alembic upgrade head``
and opens a session with nothing else.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

pytestmark = pytest.mark.postgres

IMAGE = "pgvector/pgvector:pg16"
PASSWORD = "s3cr@t/with:reserved#chars"
ALEMBIC_INI = Path(__file__).resolve().parents[1] / "alembic.ini"
#: Unix socket (the image's init scripts) is trusted; TCP is TLS-only.
PG_HBA = "local all all trust\nhostssl all all all scram-sha-256\n"


def _docker(*args: str) -> str:
    return subprocess.run(
        ["docker", *args], check=True, capture_output=True, text=True, timeout=120
    ).stdout.strip()


def _docker_or_skip() -> None:
    if shutil.which("docker") is None:
        pytest.skip("docker is not installed")
    try:
        _docker("info")
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
        pytest.skip("no Docker daemon answers")


def _pem(obj: object) -> bytes:
    if isinstance(obj, ec.EllipticCurvePrivateKey):
        return obj.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.TraditionalOpenSSL,
            serialization.NoEncryption(),
        )
    assert isinstance(obj, x509.Certificate)
    return obj.public_bytes(serialization.Encoding.PEM)


def _write_tls(directory: Path) -> None:
    """A throwaway CA and a server certificate for localhost signed by it."""
    now = dt.datetime.now(dt.UTC)

    def cert(subject: str, key: ec.EllipticCurvePrivateKey, issuer: x509.Name, signer, ca: bool):
        builder = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - dt.timedelta(minutes=5))
            .not_valid_after(now + dt.timedelta(days=1))
            .add_extension(x509.BasicConstraints(ca=ca, path_length=None), critical=True)
        )
        if not ca:
            builder = builder.add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
                ),
                critical=False,
            )
        return builder.sign(signer, hashes.SHA256())

    ca_key = ec.generate_private_key(ec.SECP256R1())
    server_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "forge-test-ca")])
    ca = cert("forge-test-ca", ca_key, ca_name, ca_key, ca=True)
    server = cert("localhost", server_key, ca_name, ca_key, ca=False)
    (directory / "ca.crt").write_bytes(_pem(ca))
    (directory / "server.crt").write_bytes(_pem(server))
    (directory / "server.key").write_bytes(_pem(server_key))
    (directory / "pg_hba.conf").write_text(PG_HBA)


@pytest.fixture(scope="module")
def tls_postgres(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[int, Path]]:
    """(host port, CA file) of a Postgres that only accepts TLS on TCP."""
    _docker_or_skip()
    tls = tmp_path_factory.mktemp("pg-tls")
    _write_tls(tls)
    pg = "/var/lib/postgresql"
    setup = (
        f"cp /tls/server.crt /tls/server.key /tls/pg_hba.conf {pg}/ && "
        f"chown postgres {pg}/server.crt {pg}/server.key {pg}/pg_hba.conf && "
        f"chmod 600 {pg}/server.key && "
        f"exec docker-entrypoint.sh postgres -c ssl=on -c ssl_cert_file={pg}/server.crt "
        f"-c ssl_key_file={pg}/server.key -c hba_file={pg}/pg_hba.conf"
    )
    container = _docker(
        "create",
        "-e", "POSTGRES_USER=forge",
        "-e", f"POSTGRES_PASSWORD={PASSWORD}",
        "-e", "POSTGRES_DB=forge",
        "-p", "127.0.0.1::5432",
        IMAGE, "sh", "-c", setup,
    )  # fmt: skip
    try:
        # docker cp, not a bind mount: works against a remote daemon too.
        _docker("cp", f"{tls}/.", f"{container}:/tls")
        _docker("start", container)
        port = int(_docker("port", container, "5432/tcp").splitlines()[0].rsplit(":", 1)[1])
        deadline = time.monotonic() + 90
        while True:
            try:
                psycopg.connect(
                    host="localhost",
                    port=port,
                    user="forge",
                    dbname="forge",
                    password=PASSWORD,
                    sslmode="require",
                    connect_timeout=2,
                ).close()
                break
            except psycopg.OperationalError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)
        yield port, tls / "ca.crt"
    finally:
        subprocess.run(["docker", "rm", "-f", container], capture_output=True, check=False)


def _chart_env(port: int, ca: Path) -> dict[str, str]:
    """This process's environment without any database settings, plus the chart's."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PG", "FORGE_DATABASE", "FORGE_TEST_DATABASE"))
    }
    env.update(
        FORGE_DATABASE_URL=f"postgresql+psycopg://forge@localhost:{port}/forge",
        PGPASSWORD=PASSWORD,
        PGSSLMODE="verify-full",
        PGSSLROOTCERT=str(ca),
    )
    return env


def test_the_server_refuses_a_connection_without_tls(tls_postgres: tuple[int, Path]) -> None:
    port, _ = tls_postgres
    with pytest.raises(psycopg.OperationalError):
        psycopg.connect(
            host="localhost", port=port, user="forge", dbname="forge", password=PASSWORD,
            sslmode="disable", connect_timeout=5,
        )  # fmt: skip


def test_migrations_and_a_session_run_on_the_chart_environment_alone(
    tls_postgres: tuple[int, Path],
) -> None:
    port, ca = tls_postgres
    env = _chart_env(port, ca)
    subprocess.run(
        [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI), "upgrade", "head"],
        env=env,
        check=True,
        capture_output=True,
        timeout=300,
    )
    session = (
        "from sqlalchemy import text\n"
        "from scf_db.session import create_session_factory\n"
        "with create_session_factory()() as s:\n"
        "    print(s.execute(text('SELECT ssl FROM pg_stat_ssl WHERE pid = pg_backend_pid()'))"
        ".scalar_one(), s.execute(text('SELECT count(*) FROM alembic_version')).scalar_one())\n"
    )
    out = subprocess.run(
        [sys.executable, "-c", session],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    ).stdout.split()
    assert out == ["True", "1"]
