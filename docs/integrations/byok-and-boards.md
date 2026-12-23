# BYOK & bring-your-own board

Swarm Code Factory is designed to plug into the tools and model providers you already use.
This page covers two connection points:

1. **BYOK** — bring your own model-provider (and reranker) keys.
2. **Bring-your-own board** — sync SCF's work to your existing project-management
   tool instead of (or alongside) the native board.

> Live third-party integrations are **code-complete with tests and runbooks but
> need your keys to verify end to end** — see
> [`RELEASE_READINESS.md`](../../RELEASE_READINESS.md) for the honest status. Store
> every credential through the encrypted vault or your secret manager; never
> commit keys.

## Bring your own key (models & reranker)

The agent runtime calls an LLM provider that **you** supply. Keys are
**envelope-encrypted** in the per-workspace vault (see
[Concepts → Secrets, vault & BYOK](../concepts.md)), never stored in plain
text.

### Model provider

Set the provider and key in `.env` for a quick local run:

```bash
SCF_MODEL_PROVIDER=anthropic     # anthropic or openai (unset -> offline scripted model)
SCF_MODEL_API_KEY=<your-api-key> # e.g. sk-ant-... or sk-...; or set ANTHROPIC_API_KEY / OPENAI_API_KEY
# For OpenAI also set the model name:
# SCF_MODEL_NAME=gpt-4.1
```

For a deployed instance, add the key through the vault instead of the
environment so it is encrypted at rest — the API exposes a secrets endpoint, and
the **Models & Effort** settings screen manages provider configuration per
workspace. The runtime resolves credentials in this order: an explicit vault
secret under `MODEL_PROVIDER`, then the `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` /
`SCF_MODEL_API_KEY` environment fallbacks.

### Embeddings & reranker

Hybrid retrieval can use a hosted embedding model and an optional reranker:

```bash
EMBEDDING_MODEL=<model>
# Optional reranker (Jina / Cohere / a self-hosted endpoint):
SCF_RERANK_ENABLED=true
SCF_RERANK_PROVIDER=jina        # jina | cohere | selfhosted
SCF_RERANK_MODEL=<model>
SCF_RERANK_BASE_URL=<url>       # for a self-hosted reranker
JINA_API_KEY=<key>                # or COHERE_API_KEY
```

See the [reranker runbook](../runbooks/live-reranker.md) for the live setup and
the fallbacks when no reranker is configured (retrieval degrades gracefully to
RRF-only ordering).

## Bring your own board

SCF ships a native board, but if your team lives in Jira, Linear, or another
tool, SCF can **sync work to it** through a pluggable **project-management
adapter** seam (`scf_integrations.pm`). Every adapter implements the same
`PMAdapter` contract, so the sync engine, change-hashing, and conflict handling
are identical across providers.

### Supported providers

| Provider | Identifier |
|----------|-----------|
| Jira | `jira` |
| Linear | `linear` |
| Asana | `asana` |
| Monday.com | `monday` |
| GitHub Issues | `github_issues` |
| GitHub Projects | `github_projects` |
| ClickUp | `clickup` |
| Trello | `trello` |
| GitLab | `gitlab` |
| **Generic** (config-driven, for any other board) | `generic` |

The **generic** connector maps a board's fields declaratively, so you can wire
up a tool that doesn't have a dedicated adapter without writing code.

### Connecting a board

1. Open **Settings → Integrations** in the web UI.
2. Choose your provider and supply its API credentials (stored encrypted in the
   vault). The address of a self-hosted board begins with `https://`. If it is on a
   private network, the operator first adds its host to `SCF_OUTBOUND_ALLOWLIST`
   ([security.md](../self-hosting/security.md)).
3. Map your workspace/project and status columns to SCF's states.
4. The **sync engine** reconciles work items in both directions, using content
   hashing to detect changes and a deterministic conflict policy so a two-sided
   edit never silently clobbers one side.

### Receiving events: the webhook secret

Each connection has its own webhook secret, and SCF refuses an event that is not signed
with it. SCF shows the secret **once**, right after you connect the board, with the address
to send events to. For GitHub Issues:

1. In **Settings → Integrations**, connect the repository (`owner/name` as the external
   project key). Its API token is what SCF comments, labels and closes issues with, so it
   needs **Issues: Read and write** on that repository. The GitHub App only reads issues.
2. Copy the **webhook address** and the **webhook secret** from the dialog.
3. On GitHub, open the repository's **Settings → Webhooks → Add webhook**. Paste the
   address as **Payload URL** and the secret as **Secret**, and choose
   **application/json** as the content type.
4. Under **Let me select individual events**, choose **Issues** and **Issue comments**.

Lost the secret, or did it leak? **New webhook secret** on the connection makes another
one (administrators only). The old one stops working at once: SCF refuses every event until
you enter the new one at GitHub, and GitHub lists those deliveries as failed under
**Recent deliveries**, where you can redeliver them. With the API:

```bash
curl -X POST "$SCF_API/integrations/pm/connections/<connection id>/webhook-secret" \
  -H "Authorization: Bearer $ADMIN_KEY"
```

The answer's `webhook_secret` is the new secret. No other answer has it, and it is in no
log, audit record or export. The audit log records who made it (`pm_webhook.secret_set`).

### Who may start a run with a label

A connection's `dispatch` settings let a label (`scf:run` by default) on a
tracker issue start a run. While the label is the default, the label used before
the rename, `forge:run`, also starts a run until 0.2.0, so issues already labelled
keep working; rename the label in your tracker before then. Each label event is checked against the person who
added it:

- **GitHub Issues.** SCF asks GitHub what permission that person has on the
  repository the board's routes chose for the issue
  (`GET /repos/{owner}/{repo}/collaborators/{login}/permission`, with an
  installation token for that repository only) and starts the run only when it
  is at least `min_sender_permission`: `write` (the default), `maintain` or
  `admin`. A non-empty `allowed_senders` is an extra restriction: the person must
  be on it *and* hold the permission. An empty `allowed_senders` lets the
  permission alone decide. GitHub's answer is reused for up to five minutes. When
  GitHub cannot answer, no run starts and the delivery is retried. The check
  needs only the App's **Metadata: Read-only** permission, which every App has.
  When the route names several repositories, the person needs the permission on each (see
  [one run over several repositories](../trust-layer.md#one-run-over-several-repositories-381)).
- **Jira, Linear, GitLab.** `allowed_senders` alone decides, by the tracker's
  stable user id; an empty list allows nobody.

Each decision is written to the audit log with its reason (for example
`sender_permission_insufficient` or `sender_permission_unknown`) and, on GitHub
Issues, the permission GitHub reported.

### Starting work without the run label

Intake is off by default. A workspace admin can enable it with
`PUT /autonomy/intake`. Use `GET /autonomy/intake` to read the current settings.
For example, this body allows up to three intake runs per repository each UTC day.

```json
{
  "sources": ["tracker_ready", "dependency_update", "flaky_check"],
  "daily_cap": 3
}
```

The default cap is one. Set it to zero to hold all intake starts, or set
`sources` to an empty list to turn intake off. The allowance is shared across
boards that route to the same repository. Applying a run label still uses the
sender checks above and does not consume this allowance.

SCF checks eligible tasks every five minutes. Each task needs one link to an
open issue on a connected, dispatch-enabled tracker with inbound sync and a
route to a connected repository. SCF re-reads the issue before starting work.

| Source | Evidence |
| --- | --- |
| `tracker_ready` | Triage moved the board task to `ready_for_agent`. Ordinary sync can set `ready` on any open issue, so that status alone is insufficient. |
| `dependency_update` | The synced task and the re-fetched issue both carry the same `dependencies` or `dependency-update` label. |
| `flaky_check` | The latest workflow succeeded or failed and its last check attempt recorded a flaky gate check. SCF requests a fix for the named checks and excludes recursive flaky-check follow-ups. |
| `repair` | A failed verdict or an incident linked to the deployment of a landed change. The original issue can already be closed. |

A saved automation can request the same evaluation for its triggering task
with `{"type": "dispatch_run", "source": "tracker_ready"}`. The workspace must
enable that source. The rule cannot supply the evidence, repository or objective.

Only `exception_only` and `dark` repositories can start this way. A pause,
stop or autonomy override blocks intake. SCF checks the automatic spend budget
and daily allowance before starting a run. At `max_active_runs`, items wait in
the existing dispatch queue in priority order, oldest first within a priority.
SCF rechecks eligibility when a slot opens. A ready dependency update consumes
one start even when both sources are enabled.

Look in `context.trigger.intake` on a workflow run or `inputs.context.intake`
on a direct agent run for the source, trigger and repository. The audit event
`autonomy.intake_refused` records policy refusals, including
`repository_daily_cap_reached`. Eligible work can start on a later sweep once
the hold clears.

### Repairing a shipped change

SCF keeps one repair item on the original change outcome. A linked incident
records the incident ID, deployment and failure. The outcome sweep adds failed
verdicts and their signals. Repeated deliveries reuse that item. A change
without a linked board task still retains its evidence.

Enable `repair` in the workspace intake sources to let SCF propose changes
through the original task. Its tracker route must still lead to the affected
repository. If the deployment provider supports restoration and the change
has not already been reverted, the first run proposes a revert PR. The PR
uses the ordinary review, risk, attestation and integration queue rules.

An open revert waits for a decision. After the revert lands, fails or is
closed, SCF can try one forward fix. Both runs count against the daily cap,
so a cap of one can defer the fix until the next UTC day. The signed
attestation and change outcome identify the original change with
`original_change_id`. If the fix fails, including after shipping, SCF records
`repair_limit` on the run for the inbox. Further evidence stays on the same
item and cannot start another fix.

### Adding a provider SCF doesn't ship

Because adapters are a registered seam, adding a new one is: implement a
`PMAdapter`, register it in
[`scf_integrations/pm/registry.py`](../../packages/integration-sdk/scf_integrations/pm/registry.py),
and the sync engine, hashing, and conflict logic come for free. Contributions
are welcome — see [CONTRIBUTING.md](../../CONTRIBUTING.md).

## Related

- [Concepts](../concepts.md) — how integrations, secrets, and the board fit
  together.
- [Runbooks](../runbooks) — live setup for GitHub, model providers, the
  reranker, MCP, and Slack.
- [Self-hosting security](../self-hosting/security.md) — secret management and
  hardening for a deployed instance.
