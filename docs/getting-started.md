# Getting started

> **Status:** Swarm Code Factory is **pre-1.0 and under active development**. This guide runs
> the self-hosted stack for **evaluation and testing** — not production. See
> [Status](../README.md#status) and
> [`RELEASE_READINESS.md`](../RELEASE_READINESS.md) for the honest per-area
> state before you rely on it.

This walkthrough takes you from a clone to your first orchestrated run: stand up
the stack, open the board, write a spec, and watch an agent execute it. It
should take about 15 minutes on a machine with Docker.

![The SCF in-app walkthrough — the loop every change travels through: create a
spec, run an agent, review the PR, merge & ship.](./assets/screenshots/walkthrough.png)

For the deeper self-hosting reference (production hardening, day-2 operations,
Kubernetes) start at the
[self-hosting quickstart](./self-hosting/quickstart.md). For the mental model
behind specs, workflows, agents, and runs, read [Concepts](./concepts.md).

## Prerequisites

- **Docker Engine 24+** and the **Docker Compose v2** plugin
  (`docker compose version`).
- **`make`**.
- Roughly **4 CPU cores and 8 GB RAM** available to Docker.
- A **model-provider key** for the agent runtime to call an LLM (Anthropic by
  default; OpenAI is also supported). You can explore the board and spec engine
  without one — you only need it to execute agent runs. See
  [BYOK & bring-your-own board](./integrations/byok-and-boards.md).

## 1. Clone and configure

```bash
git clone https://github.com/QuintinBotes/swarm-code-factory.git
cd swarm-code-factory
cp .env.example .env
```

Edit `.env` and set, at minimum:

- `SCF_SECRET_KEY` and `AUTH_SECRET` — long random strings
  (`openssl rand -hex 32`).
- `POSTGRES_PASSWORD` — a strong unique secret.
- `DOMAIN` — `localhost` for a local run.

To run agent work, also set your model provider:

- `SCF_MODEL_PROVIDER=anthropic` and a BYOK key (`ANTHROPIC_API_KEY` /
  `OPENAI_API_KEY`, or `SCF_MODEL_API_KEY`) — or configure it later through the
  encrypted vault (see [BYOK](./integrations/byok-and-boards.md)). Left unset, the
  worker runs an offline scripted model and logs a warning.

Never commit `.env`; it is git-ignored.

> **Which env file the dev stack reads.** `make dev` runs Compose with
> `--env-file deploy/.env.dev`, so the **root `.env` above is not read by the
> local dev stack** — it configures a production/manual `docker compose -f
> deploy/docker-compose.yml` run. Override a dev value in `deploy/.env.dev` or
> your shell instead. Setting `POSTGRES_PASSWORD` only in the root `.env` is a
> common way to end up with a database volume whose password no longer matches
> what the stack passes, which fails as
> `password authentication failed for user "forge"` during `migrate`.

## 2. Bring up the stack

```bash
make dev
```

`make dev` builds and starts the full local stack — Postgres (pgvector), Redis,
the API, worker, MCP gateway, web UI, and the Caddy edge proxy — then runs
migrations and seeds a demo workspace. When it reports healthy:

- **SCF:** <http://localhost:8080>
- **API health check:** <http://localhost:8080/api/health>

Use **port 8080**. That is the Caddy edge, which serves the UI and `/api/*` from
one origin — the browser makes no cross-origin request and everything resolves.
The web container's own port (3000) and the API's (8000) are published for
debugging only; a browser pointed at 3000 has no `/api` to talk to and the UI
sits there looking broken with nothing on screen explaining why.

`make dev` also prints an **admin API key**. Copy it — you need it in the next
step, and it is shown only once. Lost it? `scripts/dev.sh seed` retires the old
one and prints a fresh one.

If a service fails to come up, see
[troubleshooting](./self-hosting/troubleshooting.md).

## 3. Connect and open the board

Open <http://localhost:8080>. SCF asks you to **sign in** before it shows any
data: every API route is authenticated. With no identity provider set up yet,
print a single-use sign-in link on the server and open it:

```bash
docker compose -f deploy/docker-compose.dev.yml exec \
  api scf-cli admin sign-in-link --workspace demo --email admin@scf.local
```

That address is the account the seed creates: use it, not your own. The sign-in page
cannot sign it in, so open the printed link instead.

The link sets a session cookie; the browser stores no key. See
[signing in](./self-hosting/security.md#signing-in-to-the-web-app) and
[the sign-in link](./self-hosting/security.md#first-administrator-a-sign-in-link-from-the-cli).

The **board** is the home surface — it tracks work
items and runs across your workspace. Individual screens honestly flag any area
whose backend projection or live credential is still landing, and the
[Status](../README.md#status) section tracks the honest per-area state.

The left navigation is grouped by area — the board and specs, runs and
approvals, integrations and settings, and the admin surfaces (RBAC, SSO, audit).
Each view leads with a single primary action, so the next step is always
obvious.

If this is your first visit, the **[Walkthrough](http://localhost:8080/walkthrough)**
gives a guided tour of the platform.

## 4. Write a spec

SCF is **spec-driven**: work begins from a written specification, not a bare
prompt. A spec is a `manifest.yaml` describing what to build — requirements,
acceptance criteria, open questions, and constraints — that the **spec engine**
validates before any agent is allowed to run.

`acceptance_criteria` is yours to write, and starts empty. SCF deliberately
does not generate one per requirement: a criterion that reads "Implementation
satisfies R1: *<R1 verbatim>*" restates the obligation rather than defining
evidence for it, so it can never fail — and a dashboard counting 7 of 7 present
would report the spec as well specified on the strength of it. Write criteria
someone can evaluate and get a yes or no from.

Create one from the UI at
**[Specs → New](http://localhost:8080/specs/new)**, or start from a tested
example in the repo:

```yaml
# examples/specs/SPEC-42-rate-limiting/manifest.yaml (excerpt)
id: SPEC-42
name: API rate limiting
status: clarifying          # authored here; set by /clarify, not inferred
requirements:
  - id: R1
    text: Apply per-API-key request rate limiting on all public endpoints
acceptance_criteria:
  - id: A1
    req_refs: [R1]
    text: A key exceeding its quota is throttled within one limit window
open_questions:
  - id: Q1
    text: Is the limiter fixed-window or token-bucket?
execution_mode: single_agent
skill_profile: backend-tdd
```

A spec starts at `draft`, and the spec engine's **implementation gate blocks any
run** until it reaches `approved` — SCF will not let an agent execute a spec
nobody has signed off. The gate names the status it refused, so a blocked run
tells you exactly why:

```
409  spec "SPEC-1" is "draft"; an approved spec is required before task
     generation or implementation (allowed: ["approved", "implementing", "validated"])
```

The statuses are set by **explicit transitions**, not inferred from the
document's contents: `POST /spec/specs/{id}/clarify` moves a spec to
`clarifying`, and `POST /spec/specs/{id}/approve` to `approved`. `clarify` and
`plan` write **templates** (a question, and an ADR of `TODO:` fields) and analyse
nothing: you answer the question and write the decision in the spec. `approve`
refuses (409) while an open question has no resolution or a decision still holds
`TODO:` text. Unresolved `open_questions` do **not** move a spec to `clarifying` on their own — a spec
with open questions sits at `draft`, which the gate blocks just the same. A
save never sets the status: the `status` in a saved document is ignored, and
saving a changed `approved` spec sends it back to `draft` for re-approval. Only
a person (a session, or an API key bound to a person) can approve, reject or
request changes. The
**[Specs dashboard](http://localhost:8080/specs)** shows each spec's validation
state.

Over the API, a manifest round-trips: `GET` returns the YAML as `text/plain`,
and `PUT` takes it straight back.

```bash
# Which projects exist (an epic, sprint or milestone needs one)
curl -fsS -H "Authorization: Bearer $KEY" http://localhost:8080/api/projects

# Edit a spec as YAML and put it back verbatim
curl -fsS -H "Authorization: Bearer $KEY" \
  http://localhost:8080/api/spec/specs/SPEC-1/manifest > manifest.yaml
$EDITOR manifest.yaml
curl -fsS -X PUT -H "Authorization: Bearer $KEY" -H "Content-Type: text/plain" \
  --data-binary @manifest.yaml http://localhost:8080/api/spec/specs/SPEC-1/manifest
```

A manifest that fails validation comes back as a 422 naming the field, not a
500, and so does one whose `id` names a spec other than the one in the URL.
`{"content": "<yaml>"}` still works if your client prefers JSON, and
`{spec_id}` accepts either the key (`SPEC-1`) or its uuid.

See [`examples/specs/`](../examples/specs) for complete, schema-validated
manifests you can copy.

## 5. Run it and watch the trace

Once a spec is `approved`, start a run against it. The **agent runtime** — a
LangGraph plan → execute → verify loop — picks up the work inside a sandbox
(a per-task Docker container by default; git-worktree host processes in development only), grounds itself in your codebase through
the hybrid knowledge pipeline, and commits the change to a run branch,
`<prefix>/run-<id>` (the prefix is `scf` unless the repository target sets
`branch_prefix`). The run's result names the branch (`artifacts.branch`) and its
commit (`artifacts.head_commit`).

Whether that branch leaves the stack as a pull request depends on the stack:

| Stack | Repository runs | Delivery |
|---|---|---|
| Production compose (`deploy/docker-compose.yml`), and Helm with `temporal.enabled` | Governed: a workflow run with its spec, plan, diff and scope gates | A pull request, then the `pr` approval gate |
| Dev stack (`make dev`), default | Ungoverned (`governance: "none"`): no workflow engine runs | A pull request, labelled ungoverned and unchecked, if the run succeeded and the stack or the workspace holds GitHub App credentials |
| Dev stack with `COMPOSE_PROFILES=temporal` and `WORKFLOW_ENGINE_BACKEND=temporal` in `deploy/.env.dev` | Governed, as in production | A pull request, then the `pr` approval gate |
| [Single-user profile](./self-hosting/single-user.md) | Refused: it runs no workflow engine and is not a development stack | None |

A governed run stops for a person at its spec gate and, when its task has a spec
document, at its plan gate. A task written as plain text, or made from an issue, has no
plan to approve: its spec gate says so, and approving it starts the build.

On the dev stack's default backend (`WORKFLOW_ENGINE_BACKEND=postgres_fsm`) a run
that ends `succeeded` was not verified by the repository's checks. The `commands`
in `.scf/policy.yaml` and its `tests_command` run there only to judge the acceptance
criteria a run was given; `artifacts.checks_not_run` and the summary say when no
declared check ran. The Temporal path (the third row) runs them on every change.

A pull request needs a GitHub App, installed on the repository. [The live GitHub
runbook](./runbooks/live-github.md) creates one. To give it to the dev stack:

```bash
cp ~/Downloads/your-app.*.private-key.pem deploy/secrets/github-app.pem
chmod 600 deploy/secrets/github-app.pem
export SCF_GITHUB_APP_ID=123456 SCF_GITHUB_INSTALLATION_ID=7890123
make dev
```

On Linux the containers read the key as uid 1000. In place of the exports, set the
ids on the `api` and `worker` services in `deploy/docker-compose.dev.local.yml`:
`make dev` adds that file to the stack when it exists, and Git ignores it. Any
other stack stores the App in the workspace
([GitHub App credentials per workspace](./self-hosting/security.md#github-app-credentials-per-workspace)).
`GET /api/integration/github/health` says which App a stack uses and whether GitHub
accepts it.

A run that cannot open a pull request says why in
`artifacts.pull_request.status`: `not_configured` (no credentials), `no_changes`, or `ungoverned_refused` (a run outside a workflow run on a stack
that runs the engine). A run that ended `escalated` is not delivered.

To push the branch without opening a pull request, set `"delivery": "branch"` on
the run's repository target (`repo_targets`). The run then pushes
`<prefix>/run-<id>` with the workspace's GitHub App and records
`artifacts.delivery` with the branch, the commit and `pushed`. With no GitHub App
the branch stays in the worker's mirror and the status reads `not_configured`. A
governed run does the same after its gates and checks, records it under
`context.delivery` of the workflow run, and ends `closed`: with no pull request
there is no `pr` gate, and merging the branch is up to you.

Follow it live in the **[run-trace viewer](http://localhost:8080/runs)**: every
step, tool call, and decision is recorded, so you can see exactly what the agent
did and why. Sensitive actions pause at the
**[approvals](http://localhost:8080/approvals)** queue for a human decision
before they proceed. A task whose run waits there says so on the board and in the
task list, with a link to its approval. After you decide, the approvals screen
shows the run's next approval when it opens.

### Getting a run's branch out without push credentials

A run's commits stay on its branch in the worker's mirror until something pushes
them. When nothing does (a stack with no GitHub App, or a run that ended
`escalated` and so was not delivered), download the branch as a git bundle.
Anyone who may read the run may download it:

```bash
curl -fsS -D headers.txt -o run.bundle \
  -H "Authorization: Bearer $KEY" \
  http://localhost:8080/api/agent/runs/<run-id>/branch-bundle
grep -i '^x-scf-' headers.txt        # X-SCF-Branch and X-SCF-Commit name what you got

# In your clone of the repository, with the run's base commit fetched:
git fetch run.bundle "scf/run-<id>:scf/run-<id>"
```

The bundle holds the run's commits only, so `git fetch` needs the commit the run
started from; `git fetch origin` first if your clone is behind. The answer is
404 for a run that committed nothing, 409 when the worker's mirror no longer has
the branch at the run's commit (a later run moved it), and 503 when no worker
answered within a minute.

### Asking for a report instead of a change

To have a repository read and measured, start a report run on a connected repository:

```bash
curl -fsS -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"objective": "Report the slowest tests and why they are slow",
       "run_kind": "report",
       "repo_targets": [{"repo": "<owner>/<name>"}]}' \
  http://localhost:8080/api/agent/runs
```

When it succeeds, `GET /api/agent/runs/<run-id>` holds the report in
`artifacts.report`: its `markdown`, and the `commit` it describes. A report run makes
no branch, commit or pull request, so none of the gates on a change apply to it.

The agent can read and search the repository, and run the commands in `commands` in
`.scf/policy.yaml`; it picks one by name and cannot write its own. They run in the
sandbox image for the repository's `languages`, always in a container or stronger,
with the checkout mounted read-only. A command that writes to the checkout fails:
point it at `/tmp` instead. With no `commands` declared the agent only reads.

A report run takes one repository target, and refuses (422) a `task_id`,
`acceptance_criteria`, a `tracker_ref` or the `supervised_multi_agent` mode.

#### On a local checkout

A report run can read a checkout on the server instead of a connected repository: name
it with `local_root`, relative to the workspace's sync directory
(`SCF_KNOWLEDGE_SYNC_ROOT/<workspace-id>`, the one a knowledge sync reads; see
[Knowledge sync](./self-hosting/knowledge-sync.md)). It needs no GitHub App.

```bash
curl -fsS -X POST -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"objective": "Time a cold and a warm build", "run_kind": "report",
       "local_root": "example-app"}' \
  http://localhost:8080/api/agent/runs
```

The run reads the checkout's files as they are on disk, committed or not, leaving out
what its `.gitignore` names. The worker only reads the checkout: it records the files
as a commit in a repository of its own, under the workspace's mirrors, and the run goes
on from that commit as above. The report's `commit` names that snapshot. A nested
repository (a submodule) comes without its files.

The API refuses a `local_root` with `403` when no sync directory is configured or the
path is outside it (links and `..` are resolved first), and with `422` when it is
missing or not a directory, or given with `repo_targets` or on a run that is not a
report run. The worker checks the path again before it reads it.

## Where to go next

- **[Concepts](./concepts.md)** — the mental model: specs, workflows, agents,
  runs, knowledge, approvals, policies, and integrations.
- **[Architecture](./architecture.md)** — how the pieces fit together and how
  data flows through the platform.
- **[BYOK & bring-your-own board](./integrations/byok-and-boards.md)** — connect
  your model provider keys and your existing Jira / Linear / Asana / Monday /
  GitHub Projects / ClickUp / Trello / GitLab board.
- **[Self-hosting](./self-hosting/quickstart.md)** — production hardening,
  backups, upgrades, Kubernetes/Helm, and Infrastructure as Code.
- **[Examples](../examples/README.md)** — copy-paste, schema-validated policies,
  skills, workflows, MCP connectors, and specs.
