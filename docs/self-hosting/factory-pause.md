# Pause or stop the factory

A pause holds work without losing it. It covers one repository, one workspace or every
workspace (the kill switch), and stays until a person resumes it.

| While paused | What happens |
|---|---|
| New runs | Refused with `factory_paused`. Labelled issues are queued and start on resume. |
| Runs in flight | Finish their current station, then wait before the next one. |
| Integration queues | Integrate nothing. Entries in the host's own queue are taken out. |
| Merged changes to deploy | Not deployed until resume. |
| Other deployments no person asked for | Wait for a person. Rollbacks and people's own deployments do not. |

With `cancel_in_flight`, runs are cancelled at their next checkpoint and the integration
queues are emptied.

## From the API (a workspace admin)

```bash
curl -X POST "$SCF_URL/factory/pause" -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -d '{"reason": "bad release"}'
curl "$SCF_URL/factory/status" -H "Authorization: Bearer $KEY"
```

Add `"repository_id"` for one repository. `"everywhere": true` works only when the
deployment has one workspace. Only a signed-in person may call `POST /factory/resume`.

## From the host

The CLI writes to the database, so it works when the API does not answer:

```bash
scf-cli factory pause --everywhere --reason "incident"
scf-cli factory pause --workspace acme --repository acme/app --reason "bad release"
scf-cli factory status --workspace acme
scf-cli factory resume --everywhere --reason "fixed"
```

## `SCF_AUTONOMY_DISABLED`

Set it to `true` (Helm: `config.autonomyDisabled`) and restart the API and the workers.
People then approve everything, whatever the database says: standing authorisations count
for nothing and nothing is integrated or deployed on policy alone. Any value but empty,
`0`, `false`, `no` or `off` counts as set. Runs still start.

Every pause and resume is in the audit log, the inbox and the daily digest.
