# Observability & Cost Metrics (F38)

Swarm Code Factory's observability substrate is **opt-in and free when off**: the lean
default (`OBS_ENABLED=false`) boots every service with no-op telemetry
providers, structured JSON logs on stdout (captured by Docker's capped
json-file logs), and a fully working cost ledger + in-product Cost API — the
ledger is Postgres, not the metrics stack.

## What ships today

- **`scf_obs`** (`packages/observability`): one `setup_telemetry()` init per
  service (`scf-api`, `scf-worker`, `scf-mcp-gateway`), the typed
  `ScfMetrics` Key-Metric facade with a frozen instrument catalog and bounded
  label cardinality, secret-redacted JSON logging with `trace_id`/`span_id`
  correlation, and the single `UsageMeter` cost-emission path.
- **Durable cost ledger**: `cost_event` + `model_price` (Alembic
  `0021_f38_cost_ledger`, seeded with global default prices). Idempotent on
  `(workspace_id, request_id)` — retries never double-bill.
- **Cost API**: `GET /tasks/{id}/cost`, `GET /cost/summary`,
  `GET /cost/timeseries`, `GET/POST /cost/prices`, `POST /cost/reprice`
  (admin, audited as `cost.price_set` / `cost.repriced`), all
  workspace-isolated (cross-workspace ids → 404).
- **Metrics exposition**: `GET /observability/metrics` renders the in-process
  registry in the Prometheus text format (authenticated; empty when disabled).
  With `SCF_METRICS_PORT` set, the API and the MCP gateway also serve it at
  `/metrics` on that port, without credentials: the Compose stack sets `9100`,
  which Prometheus scrapes over the `backend` network. Do not publish or proxy
  that port. The worker's metrics are not scraped: they live in its pool's child
  processes. Every 30 seconds the API samples the rest of the platform instead: the
  run queue, the workers, the database, Redis and Temporal, and the workflow runs
  and approvals that ended since. A workflow of your own is counted as `custom`,
  so its name is not in the metrics.
- **Worker**: `cost.reprice` task + the `obs.refresh_freshness_gauges` beat
  entry (samples `scf_mcp_freshness_lag_seconds` per MCP connection, 60s).
- **CLI**: `scf cost compute | price-set | reprice | summary`.

## GenAI spans for agent runs

A task's agent run (single-agent or supervised, from the Celery task, a workflow
run or a run process) is a trace shaped the way the OpenTelemetry GenAI semantic
conventions describe, so an operator's own backend can attribute time and money to
a run. The reviewer run (`scf_worker/review.py`) and the held-out verifier run
(`scf_worker/held_out_drafting.py`) are not traced yet. The conventions are pinned to commit
`622b2b6073b15e5ed886c3c12a65a892b9cd5c70` of
`open-telemetry/semantic-conventions-genai`, read on 2026-11-20 (the repository had
no tag; ADR-0016). The pin and every `gen_ai.*` name SCF emits live in
`packages/observability/scf_obs/genai.py`.

```text
invoke_agent                          INTERNAL  one per run (single-agent path)
├── chat {gen_ai.request.model}       CLIENT    one per model call
└── execute_tool {gen_ai.tool.name}   INTERNAL  one per executed tool call

invoke_workflow                       INTERNAL  one per supervised run
└── invoke_agent {role}               INTERNAL  one per role run, each with the tree above
```

| Attribute | On | Value |
|---|---|---|
| `gen_ai.operation.name` | every span | `invoke_agent`, `invoke_workflow`, `chat` or `execute_tool` |
| `gen_ai.agent.name` | role spans | the subagent role, such as `implementer` |
| `gen_ai.provider.name` | `chat` | the configured provider (`anthropic`, `openai`, `openai_compatible`, `local_cli`), or `scf.scripted` for canned output |
| `gen_ai.request.model` | `chat` | the model the call requested, else the model the client runs |
| `gen_ai.response.model` | `chat` | the model the provider reported |
| `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens` | `chat`, and summed on agent and workflow spans | as the provider reported them; absent when it reported none |
| `gen_ai.tool.name` | `execute_tool` | the tool's name; `unknown_tool` for a name the model invented that no registered tool has |
| `error.type` | any failed span | the exception's class name; `tool_error` for a tool that returned a failure; the provider's failure stop reason (such as `budget_exhausted`) for a model call |
| `scf.cost.usd` | `chat`, and summed on agent and workflow spans | the call's cost in US dollars, priced like the run's `model_usage` artifact; absent when the model has no known price, and absent on an agent or workflow span when any call under it was unpriced |
| `scf.run.id`, `scf.workspace.id` | agent and workflow spans | the SCF run and workspace; a role span carries the role run's own id |

A tool call the policy gate denies never reaches the tool registry, so it has no
span. No span carries prompt text, completion text, tool arguments, tool output or
an exception's message, and every name and value passes through the shared secret
redactor. Spans always land in the worker's in-memory span store (the newest
10,000) and also go to the OTLP exporter when one is configured, in which case a
log line written inside a span carries that exported span's `trace_id` and
`span_id`. A telemetry failure is logged and never fails the run.

## Spend budgets

A workspace admin sets budgets (#626), and each change to one is in the audit log:

```bash
curl -X POST https://<host>/api/observability/analytics/budgets \
  -H "Authorization: Bearer <admin key>" -H "Content-Type: application/json" \
  -d '{"name": "Night shift", "amount": "50.00", "period": "weekly",
       "scope": "repository", "repository": "acme/app",
       "automatic_only": true, "on_breach": "pause"}'
```

`PUT /observability/analytics/budgets/{id}` replaces a budget's settings, and
`DELETE` removes it.

| Field | Values |
| --- | --- |
| `scope` | `workspace` (default), `project` (with `project_id`), `repository` (with `repository`, an `owner/name`), or `change`, which caps each board task on its own |
| `period` | `daily`, `weekly` (from Monday) or `monthly` (default): a calendar period in UTC, after which the spend starts from nothing |
| `automatic_only` | `true` counts only what runs no person started have spent, and stops only those |
| `on_breach` | what becomes of a run that would start by itself: with `pause` none starts until the next period, with `ask` it is left for a person to start |
| `hard_cap` | `true` stops every run, a person's too (below); not with `automatic_only` |

Before a run starts by itself, SCF adds what it is expected to cost, and what is left
of the runs still going, to the period's spend. The expected cost is the mean of the
runs that finished in the last 30 days under the same budget. When the sum exceeds a
budget that covers the run, it does not start. Such a budget, or one that is spent,
is in the admins' inbox. A budget that cannot be read or compared holds the run too.
Today the only run that starts by itself is one whose label a GitHub App added; a run
a person labelled or started is never held this way.

## Spend caps

A budget marked `hard_cap` stops spending under its workspace, project,
repository or change. When its spend for the current period reaches its amount, `POST /agent/runs` refuses
new runs with `402 Payment Required` and a detail naming the budget, a tracker
label records a skipped dispatch with the same reason, and the refusal is written
to the audit log with the budget's id, its spend and its limit. A run already
going stops before its next model call and fails with a reason naming the
budget; the worker re-reads the caps at most every five seconds. A cap that
cannot be evaluated (no exchange rate for its currency, or a budget store or
ledger that cannot be read) refuses too. A budget that is not a hard cap never
refuses: its overrun shows on `/observability/analytics/budgets`. A run can carry
its own US-dollar cap in `context.cost_cap_usd`. A call without a price (a
local CLI, or a model missing from the price table) counts toward no currency cap,
and a hard cap does not refuse because of it. It is never shown as free: the cost
page, the budget (`unpriced_calls`, and `alert` on a hard cap) and a refusal's reason
say how many such calls the spend leaves out. The token budget
(`SCF_AGENT_RUN_TOKEN_BUDGET`) still bounds them. Tokens read from or written to a
provider's prompt cache count at the model's cache prices. Where a price has none, a
read costs the prompt price and a write 1.25 times it, so spend reads too high rather
than too low; `scf cost price-set` takes `--cache-read-usd-per-1k` and
`--cache-write-usd-per-1k`. Calls recorded before SCF counted cached tokens keep their
cost: `scf cost reprice` cannot add what was not recorded. The budget charges each model call the input it adds over the
previous call plus its output, not the whole re-sent conversation, so it grows
with what a run reads and writes rather than with the square of its calls; past
80% of it the model is asked to wrap up and finish. A run also stops after
`SCF_AGENT_MAX_ITERATIONS` tool turns (40 by default; `max_iterations` in the
default branch's `.forge/policy.yaml` overrides it for one repository). Turns
are not cost, which the token budget and the run time limit already bound, so
the cap only stops a run that never finishes. With two turns left the model is
asked to commit and finish. A run stopped by either limit before `finish` still
gets a hand-off as its summary, built from its steps with no model call: the
limit and the setting that raises it, the steps taken, the files changed, the
commits made and the last assistant message. `GET /agent/runs/{run_id}` names why
a run stopped short in `stop_reason` (such as `iteration_cap`, `budget`,
`confidence_gate`, `missing_tool` or `model_choice`) and `stop_detail`, and lists
each acceptance criterion it left in `unmet_criteria` with the reason. A provider that reports no
usage is charged an estimate of four characters a token, which `model_usage`
shows with `estimated_calls` and never prices. A run in its own process
(`SCF_RUN_EXECUTOR`) holds no database credential, so it reads the workspace and project caps through its run
token (`GET /agent/runs/{run_id}/record/spend-cap`) and stops the same way; a
supervised multi-agent run checks them before each role's model calls.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `OBS_ENABLED` | `false` | Master switch; off = no-op providers, no export attempted |
| `SCF_METRICS_PORT` | unset (`9100` in Compose) | Port the API and the MCP gateway serve `/metrics` on, for Prometheus |
| `OTEL_SERVICE_NAME` | per app | Service resource attribute |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | unset | OTLP collector endpoint (reserved; see below) |
| `OTEL_TRACES_SAMPLER_ARG` | `0.1` | Trace sampling ratio (reserved) |
| `OBS_METRIC_WORKSPACE_LABEL` | `false` | Cardinality guard: never label series with workspace ids unless opted in |
| `SCF_OBS_FRESHNESS_INTERVAL_SECONDS` | `60` | Beat cadence of the MCP freshness gauge |

## Where alerts go

With the `observability` Compose profile up, every alert goes to a receiver outside SCF
that you configure, and can also open an incident in SCF. Set up the outside one first:
SCF cannot tell you that SCF is down. Without it, Alertmanager starts with a warning in
its log and no alert leaves SCF.

Make the directory before the first start, or on Linux Docker makes it as root:

```bash
mkdir -p deploy/secrets/alertmanager
```

Write `deploy/secrets/alertmanager/external.yml` with one or more of the receivers below;
any other [Alertmanager receiver](https://prometheus.io/docs/alerting/latest/configuration/#receiver-integration-settings)
works too. Keep each secret in its own file beside it, without a trailing newline
(`printf '%s' "$value" > file`).

Slack, with an incoming webhook's address in `slack-url`:

```yaml
slack_configs:
  - api_url_file: /run/secrets/alertmanager/slack-url
    send_resolved: true
    title: "[{{ .Status }}] {{ .CommonLabels.alertname }}"
    text: "{{ range .Alerts }}{{ .Annotations.summary }}: {{ .Annotations.description }}\n{{ end }}"
```

PagerDuty, with an Events API v2 integration key in `pagerduty-key`:

```yaml
pagerduty_configs:
  - routing_key_file: /run/secrets/alertmanager/pagerduty-key
    severity: "{{ .CommonLabels.severity }}"
```

Email, with the mail server's password in `smtp-password`:

```yaml
email_configs:
  - to: ops@example.com
    from: scf@example.com
    smarthost: smtp.example.com:587
    auth_username: scf@example.com
    auth_password_file: /run/secrets/alertmanager/smtp-password
    send_resolved: true
```

Any other service that takes a webhook, with its address in `external-url`:

```yaml
webhook_configs:
  - url_file: /run/secrets/alertmanager/external-url
```

Then let Alertmanager, which runs as `nobody`, read the files, start it again and send
yourself a test alert, which should arrive within half a minute:

```bash
chmod -R a+rX deploy/secrets/alertmanager
docker compose -f deploy/docker-compose.yml --profile observability up -d --force-recreate alertmanager
docker compose -f deploy/docker-compose.yml exec alertmanager amtool alert add \
  --alertmanager.url=http://localhost:9093 alertname=ScfTest severity=critical \
  --annotation='summary="Test alert"' --annotation='description="Sent by hand"'
```

If nothing arrives, read `docker compose -f deploy/docker-compose.yml logs alertmanager`:
a setting it does not accept stops it from starting, and a failed delivery is logged.

### Also in SCF

Alerts can open incidents in one project of one workspace too. Make a secret, give it to
SCF, and write SCF's address and the secret beside `external.yml`; then recreate
Alertmanager as above.

```bash
secret=$(openssl rand -hex 32)
curl -X PUT "$SCF_API/integrations/alerts/alertmanager/webhook-secret" \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' \
  --data "{\"secret\": \"$secret\"}"
printf '%s' "$secret" > deploy/secrets/alertmanager/webhook-secret
printf '%s' "http://api:8000/integrations/alerts/alertmanager/webhook?workspace_id=$WORKSPACE_ID&project_id=$PROJECT_ID" \
  > deploy/secrets/alertmanager/webhook-url
chmod -R a+rX deploy/secrets/alertmanager
```

An alert that repeats while its incident is open adds no second one. SCF is not told
when an alert resolves: a person closes the incident.

## Service levels

Three objectives, each over 30 days. They are rules in
`deploy/observability/prometheus/rules/scf.slo.yml`; change the numbers there to change
them.

| Objective | Target | What counts |
|---|---|---|
| API availability | 99.5% | The share of requests answered without a server error, times the share of the time Prometheus could scrape the API. Health probes are left out, and so are `501` answers, which mean a feature is not set up. |
| Run start | 95% within 2 minutes | From when an agent run is queued to when a worker starts it. |
| Run success | 90% | Agent runs that ended without failing. A run the model refused and one a person cancelled count neither way. An escalated run counts as a success: it stopped to ask, as it should. |

The part an objective allows to go wrong is its error budget. An alert fires when the
budget burns much faster than 30 days would allow, over both a long window, so that one
bad minute does not wake anyone, and a short one, so that it stops soon after the trouble
does. The alerts on runs also wait for at least five runs in the long window.

The run counts start again when the API restarts, and runs that end while it is down are
not counted. `scf:slo_errors:ratio1h` (also `5m`, `30m`, `6h` and `1d`, by `slo`) holds the share that
missed each objective, for a dashboard.

## Alert runbooks

Each alert in `deploy/observability/prometheus/rules/` links to its heading here.

### OTLP exporter down

Prometheus cannot scrape the OpenTelemetry collector. Check
`docker compose ps otel-collector` and its logs, and restart it.

### App scrape down

Prometheus cannot scrape the API's metrics. Check that `api` is up and that
`OBS_ENABLED=true` is set.

### Health not sampled

The API's metrics hold no fresh sample of the platform, so the alerts on the queue, the
workers and the datastores cannot fire. If it never sampled, set `OBS_ENABLED=true`.
If it stopped, a check hangs: read the `api` logs for `health sample failed`, and restart
`api`.

### Dependency down

The API cannot reach the database, Redis or Temporal, named in the alert. Check that
service's health and logs (`docker compose ps db redis temporal`), then its disk: a full
one stops Postgres and Redis from writing. The `api` log names the kind of error.

### Database connections

More than 80% of the connections Postgres allows are open; at 100% SCF and Temporal are
refused. Find who holds them with
`select usename, application_name, state, count(*) from pg_stat_activity group by 1, 2, 3 order by 4 desc`,
restart a service that leaks them, or raise `max_connections`.

### Workers down

No worker of the kind the alert names answers. `celery` is the `worker` service, which
runs agent tasks and every scheduled job; `temporal` is `temporal-worker`, which runs the
workflows. Check that it is up and read its logs. Temporal keeps listing a worker for five
minutes after it is gone.

### Task queue

More than 100 background tasks wait in Redis. Either the workers are down or stuck on long
tasks, or there are too few: raise `SCF_WORKER_CONCURRENCY`.

### Backups

The last backup failed or is not complete, or no scheduled one has succeeded in time. Read
its log: `docker compose -f deploy/docker-compose.yml --profile backup logs backup`, or in
Kubernetes that of the last `backup` Job. The usual causes are a full disk, a missing
certificate for the [encryption keys](backup.md#encryption-keys) and a database that does
not answer. Compose tries again every hour. The alert stops with the next good backup. If
you stopped scheduled backups on purpose, clear what the last one left:
`ALTER DATABASE scf RESET scf.backup_ok; ALTER DATABASE scf RESET scf.backup_due`, and
restart `api`.

### Run queue

An agent run has waited over 15 minutes for a worker. See Workers down and Task queue above.
A run that waits for an [external runner](security.md#external-runners) does not count.

### Stuck run

A `running` run was started over three hours ago, or a `workflow` run is in a state in which SCF
itself works (drafting, executing or verifying) and has not moved for that long. Open the
oldest one in the app and read its last events; cancel it when nothing is going on. An
agent run left open for four hours is failed by itself. A workflow that is held by a
factory pause counts too: resume the factory, or silence the alert while it is paused.

### API availability

Requests to the API fail with server errors, or the API is not up. Look for errors in the
`api` logs; an alert on a dependency at the same time is the likely cause.

### Run start latency

Agent runs wait too long for a worker. See Task queue above.

### Run success rate

Too many agent runs fail. See Agent failure rate below.

### Cost emit failures

Model calls ran whose cost was not written to the ledger, so spend and budgets read too
low. Search the `api` and `worker` logs for the ledger's error, usually the database.

### Unpriced model

A model ran that has no price, so no budget counts its calls and no currency budget
stops them. SCF's default models have a price. Add the missing one with
`scf cost price-set`, then run `scf cost reprice`.

### Agent failure rate

More than a quarter of agent runs fail. Open the failed runs and read their errors: one
cause shared by all is usually the model provider (its key, quota or an outage), the
sandbox, or a repository SCF can no longer read.

### Retrieval latency

A knowledge search takes over two seconds. Check the load on `db` and, when they are
configured, how fast the embedder and the reranker answer.

### MCP freshness

A knowledge source has not synced for a day. Open it in the app for its last sync error,
correct that, and sync it.

## Trace export and the trace backend

The `observability` Compose profile runs `otel-collector`, `prometheus`,
`grafana`, `loki`, `tempo` and `alertmanager` on pinned digests, with the
dashboards provisioned. With `OBS_ENABLED=true`, a service exports its traces
over OTLP to `OTEL_EXPORTER_OTLP_ENDPOINT` (`scf_obs/otel_export.py`). The
Compose file does not pass that endpoint to the services: set it in their
environment, for example `http://otel-collector:4318`.

Tempo remains the intended self-hosted trace backend (Grafana-native companion
to Loki/Prometheus), with LangSmith as an optional additional sink via
`LANGSMITH_*` env — the spec's stack list names no trace store, so this is the
recorded decision.
