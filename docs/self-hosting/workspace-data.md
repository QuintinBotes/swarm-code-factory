# A workspace's data

A workspace admin exports or deletes the workspace, and sets
[how long run details are kept](retention.md), under **Settings → Workspace data** or
through the API as below.

## Export

A workspace admin downloads everything the workspace holds:

```bash
curl -fsS https://<host>/api/workspace/export \
  -H "Authorization: Bearer <admin key>" -o workspace-export.ndjson
```

The file has one JSON object per line: a header, one `{"table": ..., "row": {...}}`
line for each database row, one `{"file": ..., "text": ...}` line for each spec
file, and a last line `{"end": true, "rows": ..., "files": ...}`. A file without
that last line is incomplete, so download it again. The rows are one snapshot of
the database, and the export is in the audit log.

Not in it:

- **Secrets.** Stored credentials, API keys, token hashes and private keys are left
  out; the header's `left_out` lists the columns. Text that looks like a
  credential, such as a token pasted into a task, is replaced by `[redacted]`.
- **Chats with the world model**, and the questions people asked a connected database.
  They are only for the person who asked. Deleting the workspace deletes them too.
- Search vectors, which indexing builds from the text that is in the export.
- Repository checkouts and mirrors, which are on the code host.

The export is for reading and moving data. It is not a [backup](backup.md): SCF
cannot restore from it.

## Delete a workspace

A workspace admin deletes the workspace, with everything it owns, by typing its
exact name. **This cannot be undone.** Take a [backup](backup.md) or an
[export](#export) first if you may need the data.

```bash
curl -fsS -X POST https://<host>/api/workspace/deletion \
  -H "Authorization: Bearer <admin key>" -H "Content-Type: application/json" \
  -d '{"confirm_name": "Acme"}'
```

It is refused (`409`) while a run, a knowledge sync or a deployment is unfinished,
because that work would go on without its records.
[Pause the factory](factory-pause.md) with `cancel_in_flight` first. Otherwise the
worker deletes (`202`):

- every database row of the workspace, its users and stored secrets included, and
  with them the search index;
- its spec files, knowledge sync checkouts, repository mirrors and dependency caches.

The rows go in one transaction that ends only after the files are gone. If the
deletion fails, the workspace is still there and the audit log has a
`workspace.deletion_failed` entry that says why: ask for it again. If the worker stops
meanwhile, the deletion starts over by itself, after up to 70 minutes.

Until it ends, requests that write to this workspace are answered `503` after 3 seconds.
It has 4 minutes for the database, which was enough for 40,000 runs in seconds. For a
workspace that needs longer, raise `SCF_TASK_SOFT_TIME_LIMIT` and `SCF_TASK_TIME_LIMIT`
([reliability](reliability.md)) on the worker, ask again, and set them back.

A worker with a disk of its own, as each worker pod has in Kubernetes, holds its own
mirrors and dependency caches. Every worker removes those of deleted workspaces when it
starts and then **every hour**, so copies can remain for up to an hour after the
deletion. A failed removal is logged and tried again an hour later.

What stays:

- **The audit log.** Who asked for the deletion, when, and how many rows of each
  table went are its last entries. Nobody can sign in to the workspace any more, so
  read them in the `audit_log` table.
- The checkout of a run whose worker crashed, on the worktrees volume (`scf-wt-*`). In
  Kubernetes it goes with the pod; elsewhere remove it by hand while no run is active.
- Workflow histories in Temporal, until its retention ends (30 days by default), and
  responses cached for repeated requests, which hold no workspace id and are deleted
  each night once they expired.
- Whatever is outside SCF: backups, branches and pull requests, the GitHub App's
  installation, webhooks and API tokens at trackers. Remove or revoke those there.
