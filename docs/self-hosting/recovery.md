# Recovery objectives and point-in-time recovery

How much you can lose (the recovery point objective, RPO) and how long it takes to be back
(the recovery time objective, RTO), for each way SCF is set up. Then how to bring the
database back to a chosen minute.

## What to expect

| Setup | RPO | RTO |
|---|---|---|
| Compose, scheduled backups | 24 hours, or your `SCF_BACKUP_INTERVAL_HOURS` | 1 hour |
| Compose, scheduled backups and [WAL archiving](#bundled-postgres-docker-compose) | Database: 5 minutes. Specs and repositories: as above | 2 hours |
| Kubernetes, `backup.enabled` | 24 hours, or your `backup.schedule` | 1 hour |
| Kubernetes, managed Postgres with point-in-time recovery | Database: what the provider states, usually 5 minutes. Specs: as above | 2 hours |
| No backups scheduled | Everything since your last backup by hand | Not defined |

These are targets to plan against, not promises. They hold when:

- the backups are **off the server**. Until a backup is copied elsewhere, losing the
  server loses it too, so add the time between two copies to the RPO;
- the private key of the [backup certificate](backup.md#encryption-keys) is at hand, or
  your own copy of `.env`;
- a replacement server, or a cluster, is ready, with this repository or its images;
- the database is up to about 20 GB. `pg_restore` rebuilds every index, so a larger one
  takes longer: measure yours.

**Measure it.** `deploy/scripts/restore-drill.sh` backs a stack up, destroys it and
restores it, prints how long it took, and runs in CI every night. It uses little data, so it
proves the procedure and not the time. For the time, restore your own latest backup into a
throwaway stack every quarter with [restore.md](restore.md), and write down the minutes.
`ScfBackupOverdue` ([runbook](observability.md#backups)) tells you when the RPO is no
longer met.

### What a recovery never brings back

- Files and rows from after the recovery point: specs, board changes, approvals and audit
  entries. The audit log's hash chain is whole up to that point.
- What SCF did outside itself stays done. A pull request opened after the recovery point
  is still on GitHub, but SCF does not know it. Look through the recent ones by hand.
- Work in progress. A run that was going on continues from its last recorded step, or
  fails. Start it again.

## Point-in-time recovery

A dump brings back the moment it was made. Point-in-time recovery replays Postgres's
write-ahead log (WAL) on top of a base backup, up to any moment you choose: the minute
before a bad migration or a mistaken delete, for example.

It covers the database only. Keep the scheduled backups: they hold the specs, the
repositories and the keys. After a recovery to 14:05, the spec files are those of the last
backup, or the current ones if the volume is unharmed. In a spec that changed in between,
save the version from its history again.

### Bundled Postgres: Docker Compose

**Turn on archiving.** Make a directory for the archive that the database's user (uid 999)
can write, best on another disk, and set `SCF_WAL_DIR` to it in `.env`:

```bash
sudo install -d -o 999 -g 999 -m 700 /var/backups/scf-wal
```

`deploy/docker-compose.pitr.yml` adds the archiving to the database. From now on, name it in
every `docker compose` command that starts or stops the stack: without it the database is
started again without archiving. This guide calls the two files together `dc`:

```bash
dc() { docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.pitr.yml "$@"; }
dc up -d --wait db
```

Postgres now closes a segment of the log at least every five minutes
(`SCF_WAL_TIMEOUT_SECONDS`) and copies it to the directory.

**Make a base backup**, now and every week from `cron`. Recovery replays everything since the
last one, so an old base backup makes it slow:

```bash
dc exec -T -u postgres db sh -c \
  'pg_basebackup -U "$POSTGRES_USER" -D "/wal/base-$(date -u +%Y%m%dT%H%M%SZ)" -Ft -z -X none -c fast'
```

**Copy the directory off the server**, more often than the RPO you want. A segment is 16 MB,
mostly empty, and compresses well.

**Check that it works.** `failed_count` must not grow, and `last_archived_time` must be recent
while SCF is in use. No alert watches this yet:

```bash
dc exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -xc "select * from pg_stat_archiver"'
```

When archiving fails, Postgres keeps the segments until its disk is full, and then stops.

**Remove what is too old** after a new base backup. This keeps two, so that a bad one does not
cost you the archive:

```bash
dc exec -T -u postgres db bash -euc '
  cd /wal
  ls -d base-* | head -n -2 | xargs -r rm -rf
  oldest=$(ls -d base-* | head -n 1)
  start=$(tar -xzOf "$oldest/base.tar.gz" backup_label | sed -n "s/^START WAL.*file \(.*\))/\1/p")
  pg_archivecleanup /wal "$start"'
```

#### Recover

The whole database server goes back, Temporal's databases included, so that workflows and
runs still match.

1. **Stop everything**, without `-v`:

   ```bash
   dc down
   ```

2. **Put a base backup in place of the data.** Take the newest one from before the moment you
   want. This also saves the last, not yet archived part of the log, and keeps a copy of the
   damaged data in `damaged/` in the archive, so there must be room for it:

   ```bash
   BASE=base-20270104T020000Z
   dc run --rm --no-deps -T -u postgres --entrypoint bash -e BASE="$BASE" db -euc '
     cd /var/lib/postgresql/data
     for f in pg_wal/0*; do [ -e "/wal/${f#pg_wal/}" ] || cp "$f" /wal/; done
     mkdir -m 700 /wal/damaged && cp -a . /wal/damaged/
     find . -mindepth 1 -delete
     tar -xzf "/wal/$BASE/base.tar.gz"
     touch recovery.signal'
   ```

   On a new server, copy the archive back first. The data directory is empty there, and
   that is fine.

3. **Replay up to the moment**, with its time zone, and start only the database. Leave
   `SCF_RECOVERY_TARGET` out to replay everything there is:

   ```bash
   export SCF_RECOVERY_TARGET='2027-01-07 14:05:00+00'
   dc up -d --wait db
   dc logs --no-log-prefix db | grep -i recover
   ```

4. **Look at the data.** With a target the database is now read-only and waits. Check what
   you came for, for example the newest rows of the audit log:

   ```bash
   dc exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "select max(created_at) from audit_log"'
   ```

   Too late? Do step 2 again without its lines that save the log and the damaged data, and
   choose an earlier time. Too early? Stop, choose a later time, and do step 3 again.

5. **Accept it.** From here there is no way forward to a later moment:

   ```bash
   dc exec -T db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "select pg_wal_replay_resume()"'
   unset SCF_RECOVERY_TARGET
   ```

6. **Start the rest.** Empty the task queue first: its tasks are from after the moment you
   went back to. Then make a new base backup as above:

   ```bash
   dc run --rm --no-deps -T --entrypoint sh redis -c 'rm -rf /data/*'
   dc up -d
   ```

7. [Verify the restore](restore.md#verify-the-restore), and then delete `damaged/` from the
   archive.

### Bundled Postgres: Kubernetes

The chart's own Postgres is for trying SCF out and archives no log: its recovery point is the
last scheduled backup. For point-in-time recovery, use a Postgres of your own, as below.

### External or managed Postgres

SCF needs nothing special here: it reads and writes the database, and the server's owner
recovers it.

- **Managed** (Amazon RDS, Cloud SQL, Azure Database and the like): turn on automated
  backups with point-in-time recovery and choose how many days to keep. A recovery makes a
  **new** server. It does not change the old one.
- **Your own server:** use the tool you use for other databases, such as pgBackRest,
  Barman or the point-in-time recovery of your Postgres operator.

Keep `backup.enabled` on as well: the specs and the encryption keys are not in the database.
Temporal's databases are not in this one either, unless you put them there.

To recover, stop what writes, recover to a new server with the provider's tool, check it, and
point the chart at it:

```bash
WRITERS='app.kubernetes.io/component in (api, worker, beat, temporal-worker)'
kubectl -n scf scale deploy -l "$WRITERS" --replicas=0
helm upgrade scf <chart> --reuse-values --set externalDatabase.host=<new server>
kubectl -n scf scale deploy -l "$WRITERS" --replicas=1     # autoscaling takes over
```

The new server needs the `vector` extension, and the same user and password. Then
[verify the restore](restore.md#verify-the-restore).

## Related

- [backup.md](backup.md): scheduled backups and the encryption keys.
- [restore.md](restore.md): restoring one, and the recovery drill.
