# Retention

SCF keeps everything until a workspace admin sets how long to keep it. Two kinds of
data can be deleted by age:

| Setting | Deletes | Counted from |
|---|---|---|
| `run_log_days` | a finished run's events, recordings and steps | when the run finished |
| `index_days` | the search content of a knowledge source | its last sync |

```bash
curl -fsS -X PUT https://<host>/api/workspace/retention \
  -H "Authorization: Bearer <admin key>" -H "Content-Type: application/json" \
  -d '{"run_log_days": 90, "index_days": null}'
```

The same admin can set `run_log_days` under **Settings → Workspace data**. `index_days` is
set through the API only. `GET` on the same route also answers the workspace's name; leave
that out of a `PUT`.

`null` keeps that kind of data. The worker deletes once a day, at 03:30 UTC, and records
what it deleted in the audit log. Runs are deleted in batches, each with an audit entry
of its own. Before a source is emptied, an entry says so, and another one says how much
went. A sweep with much to delete goes on in further tasks. **What is deleted cannot be brought back**, except
from a [backup](backup.md).

What to expect:

- **A run stays, only its logs go.** Its status, result, approvals, attestations, risk
  and costs stay, and so do the reports made from them. Its steps are no longer shown,
  and it can no longer be replayed.
- A run whose workflow is not finished, or that waits for an approval, keeps its logs.
- **A source emptied by `index_days` gives runs no context until it syncs again.** A
  repository that rarely changes may sync rarely too, so set this higher than the
  longest quiet period of a repository you still work on. The next sync reads everything
  again, except an incremental one you ask for with your own `base_ref`, which adds only
  what changed since then.
- Documents that people add by hand are kept, because no sync would bring them back.
- The audit log has no retention.
