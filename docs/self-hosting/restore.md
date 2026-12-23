# Restore

This guide puts back a backup made as [backup.md](backup.md) describes and checks that it
worked. Read it to the end before you start: a restore is **destructive** and overwrites
the databases and the volumes.

You need the backup directory, the private key of your backup certificate (or your own
copy of `.env` and `deploy/secrets/`), and the version of SCF the backup was made with, or
a newer one.

## Docker Compose

1. **Get the keys back.** On the machine that has the private key (OpenSSL 3):

   ```bash
   openssl cms -decrypt -inform DER -in <backup>/keys.cms \
     -inkey backup-private-key.pem | tar -x
   ```

   This writes `env/`, with one file per variable, and `secrets/`. Put the values of
   `env/SCF_SECRET_KEY` and `env/TEMPORAL_CODEC_KEY` in the server's `.env`, and the
   files of `secrets/` in `deploy/secrets/`. Then delete both directories. **Without the
   `SCF_SECRET_KEY` the backup was made with, no stored credential can be read**, even
   though every row comes back.

2. **Start only the database.** On a stack that is running, stop the rest first, with
   `docker compose -f deploy/docker-compose.yml down` (without `-v`):

   ```bash
   docker compose -f deploy/docker-compose.yml up -d --wait db
   ```

3. **Restore.** It checks the backup against its `SHA256SUMS`, asks you to type `yes`,
   and restores the databases and the volumes:

   ```bash
   deploy/scripts/restore.sh ./backups/<UTC time>
   ```

   It also takes a backup from before scheduled backups existed. For that one you need your
   own copy of the keys, and a `minio/` in it is ignored.

4. **Start the stack.** The `migrate` service first brings an older backup up to the
   schema of this version:

   ```bash
   docker compose -f deploy/docker-compose.yml up -d
   ```

Files that were made after the backup stay in the volumes. For exactly the state of the
backup, restore into empty volumes.

## Kubernetes

Restore the Secret first when it is lost: decrypt `keys.cms` as above, and create the
Secret from the files in `env/`. Then stop what writes, and run the CronJob's pod once
with another command (`jq` edits the Job):

```bash
WRITERS='app.kubernetes.io/component in (api, worker, beat, temporal-worker)'
kubectl -n scf scale deploy -l "$WRITERS" --replicas=0
kubectl -n scf create job restore --from=cronjob/scf-backup --dry-run=client -o json |
  jq '.spec.template.spec.containers[0].args = ["restore", "<UTC time>"]
      | del(.spec.template.spec.affinity)' |
  kubectl -n scf apply -f -
kubectl -n scf wait --for=condition=complete job/restore --timeout=30m
helm upgrade scf <chart> --reset-then-reuse-values     # brings the schema up to this version
kubectl -n scf scale deploy -l "$WRITERS" --replicas=1     # autoscaling takes over
```

`kubectl -n scf logs job/restore` lists what it restored. The names of the backups are the
directories in the backup claim, and the end of each backup Job's log.

## Verify the restore

Do not declare success until every check passes.

```bash
# 1. The API is healthy, through the edge: the production stack publishes no API port.
curl -fsS "https://$DOMAIN/api/health"

# 2. The tables hold what you expect.
docker compose -f deploy/docker-compose.yml exec -T db psql -U scf -d scf -c \
  "select 'workspace', count(*) from workspace
   union all select 'project', count(*) from project
   union all select 'task', count(*) from task;"

# 3. A spec you know reads through the API, not only on disk.
curl -fsS -H "Authorization: Bearer $KEY" \
  "https://$DOMAIN/api/spec/specs/SPEC-1" | head -c 200
```

Then, in the app:

- Sign in and look at a board you know.
- Open a run trace, and check its steps and audit entries.
- Use something that needs a stored credential, such as a model connection. That proves
  the keys are the right ones.

## Practise it

`deploy/scripts/restore-drill.sh` does all of this on a stack of its own, and CI runs it
every night. Practise with one of your own backups every quarter, and write down how long
it took: that is your real recovery time. [recovery.md](recovery.md) has the times to plan with,
and how to go back to a chosen minute instead of the last backup.

## Troubleshooting

- **`<name> is damaged`:** a file is not the one that was backed up. Copy the backup from
  its off-host copy again, or take the one before it.
- **`pg_restore` errors about objects in use:** something else is connected. Stop
  everything but `db`.
- **Integrations fail after a clean restore:** `SCF_SECRET_KEY` is not the one the backup
  was made with. Set the right one and restart `api` and the workers. Stored credentials
  cannot be read without it.
- **Vector search returns nothing:** check that the `vector` extension is there (`\dx` in
  `psql`) and that indexing has run.

See [troubleshooting.md](troubleshooting.md) for the wider list.
