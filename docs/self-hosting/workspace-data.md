# A workspace's data

## Delete a workspace

A workspace admin deletes the workspace, with everything it owns, by typing its
exact name. **This cannot be undone.** Take a [backup](backup.md) first if you may
need the data.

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
deletion fails, the workspace is still there: ask for it again. If the worker stops
meanwhile, the deletion starts over by itself, after up to 70 minutes. It has an hour, and
until it ends, whatever adds data to this workspace waits for it. The largest one we
timed, 1.2 million rows, took seconds.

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
  responses cached for repeated requests, which hold no workspace id.
- Whatever is outside SCF: backups, branches and pull requests, the GitHub App's
  installation, webhooks and API tokens at trackers. Remove or revoke those there.
