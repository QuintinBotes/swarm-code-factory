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
   vault).
3. Map your workspace/project and status columns to SCF's states.
4. The **sync engine** reconciles work items in both directions, using content
   hashing to detect changes and a deterministic conflict policy so a two-sided
   edit never silently clobbers one side.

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
- **Jira, Linear, GitLab.** `allowed_senders` alone decides, by the tracker's
  stable user id; an empty list allows nobody.

Each decision is written to the audit log with its reason (for example
`sender_permission_insufficient` or `sender_permission_unknown`) and, on GitHub
Issues, the permission GitHub reported.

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
