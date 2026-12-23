"""deploy/backup/scf-backup.sh makes whole backups, puts them back and fails loudly (#939).

It runs in the image Compose and the Helm chart run it in, against a Postgres in the same
container. deploy/scripts/restore-drill.sh does the same with the whole stack.
"""

from __future__ import annotations

import shutil
import subprocess
import time
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

DEPLOY = Path(__file__).resolve().parent.parent
SERVICE = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())["services"]["backup"]
KEY = "the-master-key-of-the-test-0123456789"

SETUP = r"""
set -e
until pg_isready -qh 127.0.0.1; do sleep 0.3; done
mkdir -p /keys /specs /repos /backups
openssl req -x509 -newkey rsa:2048 -nodes -subj /CN=t -keyout /keys/private.pem -out /keys/cert.pem
psql -c "CREATE TABLE kept (word text)" -c "INSERT INTO kept VALUES ('ordinary')"
createdb temporal && psql -d temporal -c "CREATE TABLE history (n int)"
echo '# a spec' >/specs/SPEC-1.md && chown -R 10001:10001 /specs && chmod 640 /specs/SPEC-1.md
git=/repos/mirrors/a.git && mkdir -p $git && echo ref >$git/HEAD && ln -s HEAD $git/link
"""


class Box:
    def __init__(self, name: str) -> None:
        self.name = name

    def sh(self, script: str, **env: str) -> subprocess.CompletedProcess[str]:
        args = [arg for key, value in env.items() for arg in ("-e", f"{key}={value}")]
        command = ["docker", "exec", *args, self.name, "bash", "-c", script]
        return subprocess.run(command, capture_output=True, text=True, check=False)

    def ok(self, script: str, **env: str) -> str:
        done = self.sh(script, **env)
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout.strip()

    def backup(self, command: str, **env: str) -> subprocess.CompletedProcess[str]:
        return self.sh(f"bash /backup/scf-backup.sh {command}", **env)

    def names(self) -> list[str]:
        return self.ok("ls /backups").split()

    def last_ok(self) -> str:
        return self.ok("psql -tAc \"SELECT current_setting('scf.backup_ok', true)\"")


@pytest.fixture
def box() -> Iterator[Box]:
    if shutil.which("docker") is None:
        pytest.skip("no docker")
    name = f"scf-test-backup-{uuid.uuid4().hex[:8]}"
    env = {
        "POSTGRES_PASSWORD": "test", "PGUSER": "postgres", "PGHOST": "127.0.0.1",
        "PGPASSWORD": "test", "BACKUP_DATABASES": "postgres temporal gone",
        "BACKUP_VOLUMES": "specs=/specs repositories=/repos",
        "BACKUP_CERTIFICATE": "/keys/cert.pem", "SCF_SECRET_KEY": KEY,
    }  # fmt: skip
    # The main database is the image's own `postgres`: its dump has that name anyway.
    subprocess.run(
        ["docker", "run", "-d", "--rm", "--name", name, "--tmpfs", "/tmp",
         "-v", f"{DEPLOY / 'backup'}:/backup:ro",
         *(arg for key, value in env.items() for arg in ("-e", f"{key}={value}")),
         SERVICE["image"]],
        capture_output=True, check=True,
    )  # fmt: skip
    try:
        box = Box(name)
        box.ok(SETUP)
        yield box
    finally:
        subprocess.run(["docker", "rm", "-fv", name], capture_output=True, check=False)


@pytest.mark.docker
def test_a_backup_holds_everything_and_restores_it(box: Box) -> None:
    done = box.backup("once", BACKUP_KEEP_DAYS="14", BACKUP_DUE_HOURS="26")
    assert done.returncode == 0, done.stdout + done.stderr
    [name] = box.names()
    assert box.last_ok() == "1"
    due = int(box.ok("psql -tAc \"SELECT current_setting('scf.backup_due')\""))
    assert 25 * 3600 < due - time.time() < 27 * 3600

    # The keys are in it, for whoever holds the private key, and nowhere in plain text.
    assert box.sh(f"grep -rl '{KEY}' /backups /tmp").stdout == ""
    decrypt = f"openssl cms -decrypt -inform DER -in /backups/{name}/keys.cms -inkey"
    assert box.ok(f"{decrypt} /keys/private.pem | tar -xO env/SCF_SECRET_KEY") == KEY

    box.ok(
        "psql -c 'DROP TABLE kept' && dropdb temporal && find /specs /repos -mindepth 1 -delete"
        " && chown root:root /specs"
    )
    done = box.backup(f"restore {name}")
    assert done.returncode == 0, done.stdout + done.stderr
    assert box.ok("psql -tAc 'SELECT word FROM kept'") == "ordinary"
    assert box.ok("psql -d temporal -tAc 'SELECT count(*) FROM history'") == "0"
    assert box.ok("cat /specs/SPEC-1.md && stat -c %u:%g:%a /specs/SPEC-1.md") == (
        "# a spec\n10001:10001:640"
    )
    assert box.ok("cat /repos/mirrors/a.git/link && stat -c %u /specs") == "ref\n10001"


@pytest.mark.docker
def test_a_backup_that_is_not_whole_fails(box: Box) -> None:
    done = box.backup("once", BACKUP_CERTIFICATE="/keys/none.pem")
    assert done.returncode != 0 and "no encryption keys" in done.stderr
    assert box.last_ok() == "0"
    [without_keys] = box.names()  # the data is kept all the same
    assert "keys.cms" not in box.ok(f"ls /backups/{without_keys}")

    done = box.backup("once", BACKUP_CERTIFICATE="", BACKUP_WITHOUT_KEYS="true")
    assert done.returncode == 0, done.stderr
    assert box.last_ok() == "1"
    before = box.names()

    for broken in (
        {"SCF_SECRET_KEY": ""},
        {"BACKUP_VOLUMES": "specs=/no-such-volume"},
        {"BACKUP_CERTIFICATE": "/etc/passwd"},
        {"PGPORT": "1"},
        {"BACKUP_DIR": "/proc"},
    ):
        done = box.backup("once", **broken)
        assert done.returncode != 0 and "THE BACKUP FAILED" in done.stderr, broken
        assert box.names() == before, broken
    assert box.ok("ls -A /tmp") == ""


@pytest.mark.docker
def test_only_old_scheduled_backups_are_removed(box: Box) -> None:
    box.ok(
        "cd /backups && mkdir 20200101T000000Z 20200102T000000Z notes"
        " && touch 20200102T000000Z/expires"
    )
    assert box.backup("once").returncode == 0
    assert "20200102T000000Z" in box.names()
    assert box.backup("once", BACKUP_KEEP_DAYS="14").returncode == 0
    names = box.names()
    assert "20200102T000000Z" not in names
    assert {"20200101T000000Z", "notes"} < set(names)


@pytest.mark.docker
def test_restore_refuses_a_damaged_backup_and_takes_an_old_one(box: Box) -> None:
    assert box.backup("once").returncode == 0
    [name] = box.names()
    box.ok(f"echo x >>/backups/{name}/specs.tar.gz")
    done = box.backup(f"restore {name}")
    assert done.returncode != 0 and "is damaged" in done.stderr
    assert box.backup("restore nothing").returncode != 0

    # As the script before #939 left it: the dump, and the documents as they are.
    box.ok(
        f"cd /backups && mkdir -p old/specs && cp {name}/postgres.dump old/"
        " && echo older >old/specs/SPEC-1.md && psql -c 'DROP TABLE kept'"
    )
    done = box.backup("restore old")
    assert done.returncode == 0, done.stderr
    assert box.ok("psql -tAc 'SELECT word FROM kept'") == "ordinary"
    assert box.ok("cat /specs/SPEC-1.md && stat -c %u /specs/SPEC-1.md") == "older\n10001"


def test_the_service_covers_every_volume_with_state_and_every_database() -> None:
    compose = yaml.safe_load((DEPLOY / "docker-compose.yml").read_text())
    # Redis is a queue and a cache; Caddy gets new certificates; the rest is telemetry.
    left_out = {"redis-data", "caddy-data", "caddy-config", "prometheus-data", "grafana-data",
                "loki-data", "tempo-data", "alertmanager-data"}  # fmt: skip
    paths = {
        path: source
        for source, path in (mount.split(":")[:2] for mount in SERVICE["volumes"][2:-1])
    }
    covered = {paths[v.split("=")[1]] for v in SERVICE["environment"]["BACKUP_VOLUMES"].split()}
    assert covered == set(compose["volumes"]) - left_out - {"db-data"}
    temporal = compose["services"]["temporal"]["environment"]
    databases = SERVICE["environment"]["BACKUP_DATABASES"].split(" ", 1)[1].split()
    assert databases == [temporal["DBNAME"], temporal["VISIBILITY_DBNAME"]]
