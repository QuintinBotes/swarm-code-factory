# Backups

Swarm Code Factory keeps durable state in five places. A backup must hold all of them,
taken together:

| State | Where it lives | What you lose without it |
|---|---|---|
| Relational data | Postgres (`db` service): `scf`, and Temporal's `temporal` and `temporal_visibility` | Boards, runs, audit log, users, spec version history, workflows in progress |
| Spec documents | The `scf-specs` volume | Every live spec |
| Repositories | The `scf_repos` volume | The branches of runs that have no pull request yet, and checkouts in use |
| Object store | The `minio-data` volume | What you keep in MinIO |
| Encryption keys | `SCF_SECRET_KEY` and `TEMPORAL_CODEC_KEY` in `.env`, and `deploy/secrets/` | Every stored credential, and the workflow history: both are encrypted with them |

**Spec documents are a separate store, not a copy of the database.** Postgres holds each
spec's version history, but the live document, which `GET /spec/specs/{id}` returns and
the implementation gate reads, is a file. A backup of the database alone restores a stack
whose specs all answer 404, and whose key allocator starts again at `SPEC-1`.

Redis is left out on purpose: it is a queue and a cache. So are the certificates Caddy
gets anew and the telemetry of the observability stack.

## Encryption keys

A database backup is worthless without the keys, and the keys must not lie next to it in
a form anyone can read. So SCF encrypts them to a certificate, and only you hold its
private key. Make the pair on **your own machine**, not on the server:

```bash
openssl req -x509 -newkey rsa:4096 -days 3650 -subj /CN=scf-backup \
  -keyout backup-private-key.pem -out backup-certificate.pem
```

Choose a passphrase when it asks. Keep `backup-private-key.pem` where you keep other
recovery secrets, such as a password manager, and never on the server or next to a
backup. Copy only the certificate to the server, as
`deploy/secrets/backup-certificate.pem`.

**If you lose the private key, the keys in every backup are lost too.** A backup without
a certificate still holds the data, but it exits non-zero and the alert fires, because it
is not complete. To keep the keys yourself instead, store `.env` and `deploy/secrets/`
somewhere safe and set `SCF_BACKUP_WITHOUT_KEYS=true`.

## Scheduled backups: Docker Compose

```bash
mkdir -p backups
docker compose -f deploy/docker-compose.yml --profile backup up -d
```

The `backup` service makes one backup when it starts and then one a day, in
`backups/<UTC time>/`. It is off unless you name the profile. Settings, in `.env`:

| Variable | Default | |
|---|---|---|
| `SCF_BACKUP_DIR` | `../backups` | Where backups go. A relative path starts at `deploy/`. |
| `SCF_BACKUP_INTERVAL_HOURS` | `24` | Hours between two backups. |
| `SCF_BACKUP_DUE_HOURS` | `26` | Alert when none has succeeded for this long. Raise it with the interval. |
| `SCF_BACKUP_KEEP_DAYS` | `14` | Scheduled backups older than this are removed, once a new one has succeeded. |
| `SCF_BACKUP_WITHOUT_KEYS` | `false` | Leave the encryption keys out. |

**One backup now**, before an upgrade for example. It needs no profile and is never
removed by itself:

```bash
deploy/scripts/backup.sh ./backups
```

If you scheduled that script with `cron`, use the profile instead, or give the script a
certificate: without one it now ends with an error, after it has written the data.

## Scheduled backups: Kubernetes

Make a claim for the backups, large enough for two weeks of them. It is yours, so no
release can delete it:

```bash
kubectl -n scf apply -f - <<'YAML'
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: scf-backups}
spec:
  accessModes: [ReadWriteOnce]
  resources: {requests: {storage: 20Gi}}
YAML
helm upgrade scf <chart> --reuse-values --set backup.enabled=true \
  --set backup.existingClaim=scf-backups \
  --set-file backup.certificate=backup-certificate.pem
```

A CronJob (`backup.schedule`, 02:00 by default) backs up the database, the spec store and
the keys in the chart's Secret to that claim. `backup.keepDays` and `backup.dueHours` are
the settings above. To make one now:

```bash
kubectl -n scf create job backup-now --from=cronjob/scf-backup
```

It does not hold:

- **Repositories.** In the chart they are on the pods' own temporary disks, so they do not
  outlive a pod either.
- **Temporal's databases.** The chart uses your Temporal server: back that up where it
  runs.
- **MinIO.** Its claim belongs to the MinIO pod, and SCF does not write to it yet.

## What is in a backup

| File | |
|---|---|
| `postgres.dump`, `temporal.dump`, `temporal_visibility.dump` | `pg_dump` in the custom format |
| `specs.tar.gz`, `repositories.tar.gz`, `minio.tar.gz` | The volumes, with owners and modes |
| `keys.cms` | The keys and `deploy/secrets/`, encrypted to your certificate |
| `SHA256SUMS` | Checked before a restore |

A backup is written to a hidden `.partial-` directory and gets its name when it is whole,
so a directory with a date for a name is never half a backup. Each part is a consistent
snapshot, but the parts are taken seconds apart. For a set that matches exactly, stop
`worker` and `temporal-worker` while it runs. The dump holds everything SCF knows,
including your specs and source excerpts: treat it like the database itself.

## When a backup fails

A backup that is not complete exits non-zero, for `backup.sh`, the service and the
CronJob alike. A single failed part fails the whole backup, and older ones are kept.

- `ScfBackupFailed` fires when the last backup failed, and `ScfBackupOverdue` when no
  scheduled one has succeeded in time, which also covers a service that is not running.
  They need the [alert rules](observability.md#alert-runbooks), which read the result
  from the database.
- In Compose the service turns `unhealthy` and tries again every hour. In Kubernetes the
  Job is `Failed`.

## Copy them off the server

A backup that lives only on the server it protects is not a backup. Copy `backups/` to
object storage or another machine after each run, for example with `rclone copy` from
`cron`, and leave out `.partial-*`. Encrypt it there: only the keys in it are encrypted.

## Prove that they restore

`deploy/scripts/restore-drill.sh` starts a stack of its own, puts data in it, backs it up
on schedule, destroys the stack with its volumes and keys, restores it from the backup and
the private key, and reads the data back. CI runs it every night. It proves the procedure,
not your backups: restore one of those into a throwaway stack every quarter, with
[restore.md](restore.md).

## Related

- [restore.md](restore.md): restoring and verifying a backup.
- [recovery.md](recovery.md): what to expect from a recovery, and going back to a chosen minute.
- [upgrade.md](upgrade.md): always back up before upgrading.
- [security.md](security.md): protecting backup credentials.
