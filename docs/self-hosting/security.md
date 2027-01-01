# Security hardening

Swarm Code Factory is built to run inside your own perimeter with bring-your-own-keys. This
guide covers the operator's responsibilities: secrets, credential rotation,
network policy, and the platform's built-in guardrails. It complements the
deployment hardening described in [docker-compose.md](docker-compose.md).

## Secrets

All secrets are supplied through `.env` (see
[../../.env.example](../../.env.example)) and, for per-workspace provider keys,
the encrypted BYOK vault in Postgres.

- **Generate strong values.** `SECRET_KEY`, `AUTH_SECRET`, and
  `POSTGRES_PASSWORD` must be long and random:

  ```bash
  openssl rand -hex 32
  ```

- **`SECRET_KEY` is the master key.** The BYOK vault is encrypted at rest with
  it. If it leaks, rotate it and re-encrypt the vault. If it is lost, the vault
  is unrecoverable. Scheduled backups hold it encrypted to a key only you have
  ([backup.md](backup.md#encryption-keys)); it must never lie next to one in plain text.
- **Never commit `.env`.** It is git-ignored by default. Restrict it on disk:
  `chmod 600 .env`.
- **Secrets are redacted everywhere.** SCF redacts secret values from logs,
  traces, and retrieval results by design. Do not defeat this by echoing secrets
  into application logs or by lowering `LOG_LEVEL` to debug in production.

### Envelope-vault key material (F37)

The F37 envelope vault (`scf_auth`) uses AES-256-GCM with a **versioned**
32-byte master key (KEK) and an HKDF-derived per-workspace data key; the
workspace id is bound into the GCM AAD, so a ciphertext copied across tenants
fails authentication. Generate KEKs and peppers with:

```bash
python -c "import os,base64;print(base64.b64encode(os.urandom(32)).decode())"
```

- `SCF_VAULT_KEYS` — versioned KEK map, e.g. `1:<base64-32B>`. To rotate,
  append a new version (`1:<old>,2:<new>`), set
  `SCF_VAULT_ACTIVE_KEY_VERSION=2`, and re-encrypt existing blobs
  (`SecretVault.rotate`); old versions keep decrypting until removed
  (crypto-shred by deleting a retired version).
- `API_KEY_PEPPER` — HMAC pepper for platform API-key hashing. Platform keys
  (`scf_pat_*` / `scf_svc_*` / `scf_agt_*`; keys minted before the rename as `forge_pat_*`
  and so on keep working) are one-way hashed and shown
  once at mint; a database dump cannot recover a usable token.
- Startup is **fail-closed**: missing/malformed key material raises
  immediately rather than falling back to an insecure default.

### Envelope encryption + KEK rotation (HARD-13)

The BYOK vault (the `api_key` table) is protected by **two-tier envelope
encryption**: every secret is encrypted under a fresh per-secret **data key
(DEK)**, and the DEK is wrapped under a versioned **key-encryption key (KEK)**.
The KEK is `SCF_SECRET_KEY`; the wrapped DEK and its KEK version travel inside
the stored blob. This bounds blast radius (one leaked DEK ≠ all secrets) and
makes KEK rotation an O(rows) re-wrap of small DEKs — **no BYOK plaintext is ever
decrypted during rotation**.

Canonical config (12-factor; any key may instead be supplied as `<KEY>_FILE`):

| Env var | Meaning |
|---|---|
| `SCF_ENVIRONMENT` | canonical env; `production` requires a real key (replaces `SCF_ENV`). |
| `SCF_SECRET_KEY` | current master KEK, ≥ 16 bytes (replaces `SECRET_KEY`). |
| `SCF_SECRET_KEY_FILE` | path to a mounted Docker/K8s secret holding the KEK. |
| `SCF_SECRET_KEY_VERSION` | current KEK version (int). |
| `SCF_SECRET_KEY_V<n>` | previous KEK version, kept only during a rotation window. |
| `SCF_ENVELOPE_ENCRYPTION` | `true` in prod — envelope vs single-tier cipher. |
| `SCF_DEV_INSECURE` | dev-only explicit opt-in to an ephemeral key. **Never in prod.** |

Preflight your config before every deploy (blocking CI `secrets-config` gate):

```bash
python -m scf_api.cli_secrets check-config   # exits non-zero on any violation
```

**KEK rotation drill (zero-downtime).** Back up the database first.

1. Generate a new key: `python -c 'import secrets; print(secrets.token_urlsafe(32))'`.
2. Set `SCF_SECRET_KEY` = the **new** key, `SCF_SECRET_KEY_V1` = the **old**
   key, and `SCF_SECRET_KEY_VERSION=2`.
3. Re-wrap every stored DEK under the new KEK:
   ```bash
   python -m scf_api.cli_secrets rotate-kek   # prints {"rewrapped": N, "skipped": M}
   ```
   Reads during the window transparently unwrap under whichever KEK version each
   row carries, so there is no downtime.
4. Verify a known BYOK secret still decrypts (`POST /auth/secrets/{id}/check`
   returns `{"ok": true}`), then **remove `SCF_SECRET_KEY_V1`** from the env and
   recreate `api` + `worker`.

> **Downgrade note:** the additive migration `0023_envelope_key_version` is
> reversible, but rows written by the envelope cipher only remain decryptable
> while the code understands the envelope blob format — pair any schema downgrade
> with a matching code rollback.

**Value rotation vs KEK rotation.** Rotating a *credential value* (an operator
supplies a new secret) is `POST /auth/secrets/{id}/rotate`; rotating the *KEK*
(re-wrapping DEKs, no plaintext) is `secrets rotate-kek`. They are distinct and
separately audited (`secret.rotated` vs the `rotated_at`/`key_version` trail).

**Automatic expiry.** Stored BYOK secrets honour `expires_at` at read time (an
expired credential yields HTTP 409 "rotate this credential", not stale
plaintext), and minted agent-runner tokens auto-expire after
`SCF_AGENT_TOKEN_TTL` (default 24h). A 15-minute sweep flags/purges expired
rows (`secrets sweep-expired`).

## GitHub App credentials per workspace

Agent runs reach GitHub with the GitHub App credentials of **their own
workspace**, stored encrypted in that workspace's vault. A run never borrows
another workspace's App, installation or token, so one host can serve several
workspaces without one workspace's run acting with another's access.

**Create an App for your own repository** (one developer on github.com). From the
checkout on your machine, with an administrator's API key in `SCF_TOKEN`:

```bash
export SCF_URL=http://localhost:8080/api
uv run scf-cli github create-app --repo <owner>/<name>   # --org if the owner is an organization
```

The command opens GitHub in your browser with the App's permissions filled in (contents,
pull requests, actions and deployments read and write, checks and issues read; its webhook is
off). That is all SCF asks for; actions and deployments are only for
[deploys through GitHub](../integrations/deploy-providers.md#providers). Confirm it there, then
install it on the repository. The command stores the App in the workspace, as below, and
prints its ids. It also writes the private key and the webhook secret to
`deploy/secrets/github-app.pem` and `deploy/secrets/github-webhook-secret`, mode 600,
and prints neither. It refuses to start when either file exists or the workspace already
has an App. Run it on the host, not in a container: GitHub sends the browser back to a
port on `127.0.0.1`.

**Set them** by hand for an App you already have (a workspace administrator; the route
needs the `manage_keys` permission):

```bash
curl -X PUT "$SCF_API/integration/github/app-credentials" \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' \
  --data "$(jq -n --arg key "$(cat github-app.pem)" \
    '{app_id: "123456", installation_id: "7890123", private_key: $key}')"
```

The answer repeats `app_id` and `installation_id` and never the key. Setting again
replaces the stored credentials; `DELETE` on the same path clears them, after
which the workspace's runs can neither fetch nor deliver. `GET /auth/secrets`
lists the entry as `github-app`, without its value.

- **Installation.** When the run's repository connection records an
  installation id, the run uses it; otherwise the stored `installation_id`.
  Either must be a number.
- **One App, many workspaces.** A deployment with one shared GitHub App stores the
  same App id and key in each workspace, each with that workspace's installation
  id.
- **Tokens.** Every step mints its own installation token: one repository, only
  the step's permissions (`contents: read` to fetch the mirror,
  `contents: write` and `pull_requests: write` to deliver, `checks: read` for the
  merge guard), GitHub's one-hour lifetime at most. No run or workspace reuses
  another's token.
- **Audit.** Each token issued writes a `github.token_issued` audit record with
  the workspace, run, repository, installation, permissions and expiry. The
  token, the App JWT and the private key appear in no audit record, log, run
  event or error.
- **More than one workspace needs a container tier.** On the container tiers
  (`container`, `gvisor`, `microvm`) an agent run's commands start from an
  environment of their own: no token and no `SCF_GITHUB_*` variable reaches
  them. The `worktree` tier is not a boundary. Its commands are host processes
  with the worker's privileges: they inherit the worker's environment, including
  `SCF_SECRET_KEY` and `SCF_DATABASE_URL`, which together open every
  workspace's stored `github-app` entry, and they can read the worker's own
  process environment. A production install runs a container tier: it is the
  default, and a worker outside development refuses `worktree` (#184). The `worktree` tier
  drops the `SCF_GITHUB_*` variables from a command's environment; that is
  defence in depth, not isolation.

**The environment variables are a development fallback only.**
`SCF_GITHUB_APP_ID`, `SCF_GITHUB_INSTALLATION_ID` and
`SCF_GITHUB_APP_PRIVATE_KEY_PATH` on the worker are used only when the worker
runs as development and the workspace stored no credentials. A worker runs as
development when `SCF_ENVIRONMENT=development`, when `SCF_ENVIRONMENT` is not
set at all (development is the default), and with the deprecated
`SCF_ENV=development`. **Set `SCF_ENVIRONMENT=production` on every worker**
(`deploy/docker-compose.yml` does). In any other environment a workspace without
stored credentials has none: delivery refuses (`GitHubAppNotConfigured`, or
`not_configured` on a development run), and a repository with no mirror yet is
unavailable, even when the variables are set. The API's own GitHub client for
webhooks and repository sync still reads the API container's variables.

Registering a repository (`POST /integration/repositories`) uses the same App as
the runs: the workspace's own, else, only in development, the `SCF_GITHUB_*` one.
`GET /integration/github/health` checks that App (an App JWT on `GET /app`), and
its `message` names which one it checked. With no App it answers
`not_configured`, and says so when `SCF_GITHUB_APP_ID` is set outside
development, where runs do not use it.

**One GitHub server per deployment.** `SCF_GITHUB_API_URL` on the API and every
worker names it: `https://api.github.com` (the default) or, for a GitHub Enterprise
Server, `https://<host>/api/v3`; in the Helm chart it is `config.githubApiUrl`. Runs mint tokens and open pull requests there, and
clone and push at `https://<host>`, with a workspace's own App too. Only the operator
sets it; nothing a workspace stores changes it. The outbound guard checks the address,
so a server on a private network also needs `SCF_OUTBOUND_ALLOWLIST` (below) on the
API and the workers.

A repository on another GitHub server can still be registered, and its files indexed
from a checkout. A run on it is refused at its start, with both servers and this
setting named; so is a run on a repository registered on both servers. Issues of a
github.com repository are always read from github.com.

**Upgrade in this order**, so delivery never fails in between:

1. Upgrade the API, which adds the route.
2. Store each workspace's credentials with `PUT /integration/github/app-credentials`.
3. Upgrade the workers. From now on they use only the stored credentials.
4. Remove the `SCF_GITHUB_*` variables and the mounted key from the workers.

A worker upgraded before a workspace has stored its credentials refuses the
environment's App, and that workspace's deliveries fail without a retry.

## Alert webhook secrets per workspace

An alert delivered to `POST /integrations/alerts/{provider}/webhook` (PagerDuty,
Datadog, Sentry, Grafana) names its workspace in the `workspace_id` query. The
provider's signature covers only the body, so the API verifies each delivery
with the **named workspace's own secret** for that provider, stored encrypted in
its vault. A delivery signed with another workspace's secret, or replayed with
another `workspace_id`, is refused with 401 and creates nothing. A workspace
with no secret refuses every delivery the same way.

**Set it** (a workspace administrator; the route needs the `manage_keys`
permission). Use a random value of at least 16 characters, and give the
provider the same value as that webhook's signing secret:

```bash
curl -X PUT "$SCF_API/integrations/alerts/datadog/webhook-secret" \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' \
  --data "{\"secret\": \"$(openssl rand -hex 32)\"}"
```

The answer is `204` with no body: the secret is never returned. Setting it again
replaces it; `DELETE` on the same path clears it. `GET /auth/secrets` lists the
entry as `alert-webhook-<provider>`, without its value.

**The environment variables are a development fallback only.**
`SCF_PAGERDUTY_WEBHOOK_SECRET`, `SCF_DATADOG_WEBHOOK_SECRET`,
`SCF_SENTRY_WEBHOOK_SECRET` and `SCF_GRAFANA_WEBHOOK_SECRET` on the API are
used only when the API runs as development (`SCF_ENVIRONMENT=development`, or
unset) and the named workspace stored no secret of its own. In any other
environment they are ignored.

Alertmanager cannot sign a body, so its deliveries carry the workspace's secret as a
bearer token ([setup](observability.md#also-in-scf)).

**Upgrade in this order:**

1. Upgrade the API. From now on, outside development, a workspace without a
   stored secret refuses its deliveries until step 2.
2. For each workspace that receives alerts, `PUT` the deployment-wide secret
   it uses today. Its deliveries are accepted again.
3. Give each workspace a secret of its own: set a new signing secret at the
   provider for that workspace's webhook, and `PUT` the same value straight
   after. Until each workspace has a different secret, one workspace's
   deliveries can still be replayed to another that shares the secret.
4. Remove the `SCF_*_WEBHOOK_SECRET` variables from the API.

## Credential rotation

Rotate on a schedule and immediately after any suspected exposure or staff
departure.

| Credential | How to rotate |
|---|---|
| `POSTGRES_PASSWORD` | `ALTER ROLE forge WITH PASSWORD '...'`, update `.env`, recreate `api`/`worker`/`mcp-gateway`. |
| `AUTH_SECRET` | Update `.env`, recreate `api`/`web`; existing sessions are invalidated. |
| `SECRET_KEY` | Rotate, then re-encrypt the BYOK vault with the new key; recreate `api`/`worker`. |
| Provider / BYOK keys | Replace in the per-workspace vault through the UI/API; old key stops being used immediately. |
| GitHub App key (agent runs) | Generate a new key at GitHub, `PUT /integration/github/app-credentials` for each workspace that uses the App, then revoke the old key at GitHub. |
| Alert webhook secret (PagerDuty, Datadog, Sentry, Grafana) | Set a new signing secret at the provider and `PUT /integrations/alerts/{provider}/webhook-secret` with the same value for that workspace. |
| Webhook secret of an issue connection | **New webhook secret** on the connection in Settings → Integrations, then enter it at the provider ([steps](../integrations/byok-and-boards.md#receiving-events-the-webhook-secret)). The old one stops working at once. |
| GitHub App (API webhooks and sync) / Slack secrets | Rotate at the provider, update `.env`, recreate dependent services. |

After any rotation, recreate the affected services so they pick up the new
values:

```bash
docker compose -f deploy/docker-compose.yml up -d --force-recreate api worker
```

### Rotation runbook — step by step

The order matters for `SECRET_KEY` (it keys the BYOK vault): rotate the key
*and* re-encrypt the vault in one maintenance window, or existing secrets become
undecryptable.

1. **`SECRET_KEY` (`SCF_SECRET_KEY`)** — the vault master key.
   1. Generate: `python -c 'import secrets; print(secrets.token_urlsafe(32))'`.
   2. Prefer the **envelope** path (F37): add the new key as a new version in
      `SCF_VAULT_KEYS` (e.g. `2:<new-b64>,1:<old-b64>`), set the new version as
      active, run `SecretVault.rotate` to re-wrap DEKs, then drop the old version
      once `rotate` completes. Old versions keep decrypting until removed, so
      there is no downtime.
   3. Recreate `api` + `worker`. Verify a known BYOK secret still decrypts
      through the API before removing the old key version.
   4. **Never** run production without `SCF_SECRET_KEY` — the API refuses to
      boot outside `development` rather than fall back to an ephemeral key.
2. **`AUTH_SECRET`** — recreate `api` + `web`; all sessions are invalidated
   (users re-log-in). API keys are unaffected.
3. **API keys / BYOK provider keys** — rotate in the per-workspace vault via the
   UI/API; the old value stops being used immediately and the change is audited.
4. **`POSTGRES_PASSWORD`** — change at the service, then
   `.env`, then recreate the dependent app containers.
5. **Webhook signing secrets** (GitHub/Slack/PM/alert providers) — rotate at the
   provider, update `.env`, recreate dependents. Until the new secret is set the
   webhook route fails **closed** (rejects deliveries) rather than trusting an
   unsigned payload.

After any rotation, confirm the health of the enforcement controls with
`uv run pytest -m security` (offline) against the deployed revision.

## HARD-09 edge controls (SSRF / rate limit / body limit / docs / headers)

These operator knobs default to the safe value; tune only with intent.

| Env var | Default | Meaning |
|---|---|---|
| `SCF_RATELIMIT_ENABLED` | `true` | per-caller request rate limiting (429 + `Retry-After`) |
| `SCF_RATELIMIT_RPM` | `120` | requests/minute per principal (or client IP) |
| `SCF_RATELIMIT_BURST` | `60` | token-bucket burst allowance |
| `SCF_MAX_BODY_BYTES` | `1048576` | max request body (1 MiB) before 413 |
| `SCF_SSRF_ALLOW_PRIVATE` | `false` | allow private/RFC1918 outbound targets (a self-hosted code host, board, embedder or MCP server on an internal network) — loopback, unspecified (`0.0.0.0`, `::`) and cloud metadata addresses (`169.254.169.254`, `fd00:ec2::254`) stay blocked even when `true` |
| `SCF_OUTBOUND_ALLOWLIST` | `[]` | JSON list of exact hostnames always permitted outbound |
| `SCF_DOCS_ENABLED` | `true` | OpenAPI docs; forced **off** when `SCF_ENVIRONMENT=production` unless explicitly set |

Notes:

- The **rate limiter is per-process** (in-memory token bucket). In a
  multi-replica deployment the effective limit is `RPM × replicas`; treat it as a
  coarse per-instance guard and put a shared limiter / WAF at the edge for hard
  global limits. `/health` is always exempt so liveness probes are unaffected.
- The **SSRF guard** is defense-in-depth, **not** a replacement for the `data`/
  `mcp` network segmentation below. If your code host, board or embedder/MCP endpoints live
  on a private network, add their hostnames to `SCF_OUTBOUND_ALLOWLIST` (narrow)
  or set `SCF_SSRF_ALLOW_PRIVATE=true` (broad) — do not disable the guard. In the
  Helm chart these are `config.outboundAllowlist` and `config.ssrfAllowPrivate`.
- The **reranker** has its own check and reads neither setting: a self-hosted one may be on a
  private network or loopback, a public one needs `SCF_RERANK_ALLOW_INSECURE_URL=true`, and
  link-local and cloud metadata hosts are always refused. It does not resolve names
  ([live reranker](../runbooks/live-reranker.md)).
- The guard **pins the address it approved**: the embedder, live MCP calls and the
  release of a held automation webhook connect to the address the guard checked, not to a
  second DNS answer (DNS rebinding). The `Host` header and TLS (SNI and
  certificate verification) still use the host name. Allowlisted hostnames are
  trusted by name and are not pinned. These guarded clients do not use the
  `HTTP(S)_PROXY` environment variables.
- **Security headers** (HSTS, `X-Content-Type-Options`, `X-Frame-Options: DENY`,
  `Referrer-Policy`, a deny-all CSP on JSON) are added at the API edge and
  mirrored for the web app in `apps/web/next.config`.

## Enforcement matrix (what is verified, continuously)

Every security control SCF claims is asserted on the **wired request path** by
a regression suite (`uv run pytest -m security`) and re-run on every CI push by
a blocking `security` job (SAST via bandit + custom semgrep rules, dependency
CVE audit via pip-audit/osv, secret scan via gitleaks, and a CycloneDX SBOM).
The full control list and the test that proves each is in
[`../security/evidence/enforcement-matrix.md`](../security/evidence/enforcement-matrix.md);
the threat model is in [`../security/threat-model.md`](../security/threat-model.md).
Run the whole local audit with `make security`.

Accepted-risk waivers are dated, owned, and **expire** (an expired waiver fails
the gate closed) in [`../../security/waivers.yaml`](../../security/waivers.yaml);
the triage of every automated finding is in
[`../../SECURITY_FINDINGS.md`](../../SECURITY_FINDINGS.md).

## Signing in to the web app

The web app keeps no credential in the browser and has no API-key field. A
visitor enters a work email; the app asks the API which identity provider owns
that address (`POST /auth/saml/discover`) and sends the browser to its login
address. When sign-in completes, the API sets the HTTP-only `scf_session`
cookie, which page scripts cannot read, and every request and WebSocket carries
it by itself. A sign-in through OIDC that fails sends the browser
back to the sign-in screen with one of a fixed set of codes (`expired`,
`idp_error`, `invalid_response`, `not_allowed`, `unavailable`), never the
identity provider's own text; a client that sends `Accept: application/json`
gets the `400` JSON error instead. Any `401` returns the visitor to the sign-in screen, and after
signing in they land on the page they asked for. Until an identity provider is
set up, the first administrator signs in with
[a sign-in link from the CLI](#first-administrator-a-sign-in-link-from-the-cli).

**Run one API process while people sign in through OIDC.** The API keeps each
OIDC sign-in in progress (state, nonce, PKCE verifier) in the memory of the
process that started it (`InMemoryOidcStateStore`). A callback that reaches a
different API process or replica fails, so sign-in needs a single API process
until that store is shared.

## Browser storage on `localhost`

SCF keeps no credential in browser storage, but it does keep view state there.
Browser storage is scoped to an **origin** — scheme, host *and* port — and
`http://localhost:8080` is not a private origin. It is the same origin as every
other local application that has ever been served from that port on this
machine, and those applications share one storage bucket.

We saw this concretely during a self-host evaluation: SCF's `localStorage`
already held `app-a-state`, `app-b-lock` and `app-c-store` keys
from unrelated local development. Nothing had gone wrong — that is simply what a
shared origin means. Anything SCF persists client-side is readable by those
apps, and theirs by SCF.

What SCF does about it:

- **No credential in storage.** The session is an HTTP-only cookie. Earlier
  versions kept a pasted key under `forge.api.token`; it is no longer read or
  written, and you can clear it from the browser's site data.
- **Every key SCF writes is namespaced** under `forge.`
  (`forge.board.savedViews`, …), so SCF cannot silently collide with another
  app's state on a shared origin. Namespacing prevents collisions; it does not
  and cannot prevent reads.

What you should do about it:

- **Prefer a real hostname over `localhost`, even locally.** Point a hostname at
  your machine (`forge.localhost`, an `/etc/hosts` entry, or a LAN name), set
  `DOMAIN`, and browse that. A distinct origin is a distinct storage bucket.
- **Mint per-person, least-privilege keys** for scripts and the CLI, and revoke
  the development bootstrap key (`DELETE /auth/api-keys/{id}`).

This is a property of browsers, not of SCF's deployment posture: the same
reasoning applies to any app you run on `localhost`.

## Network policy

The production compose file segments traffic into `edge`, `backend`, `data`, and
`mcp` networks, with `data` marked `internal` so Postgres and Redis are
unreachable from the edge. Preserve this posture:

- Only `caddy` should publish ports to the host (`80`/`443`). Do not add host
  port mappings to `db` or `redis`.
- Terminate TLS at Caddy (automatic HTTPS via [../../deploy/caddy/Caddyfile](../../deploy/caddy/Caddyfile)).
  Set a real `DOMAIN` so certificates are issued.
- Put the host behind a firewall; expose only 80/443 (and your SSH port) to the
  internet.
- Keep app containers non-root (`user: "1000:1000"`, already set).

## Built-in guardrails

SCF ships safe-by-default controls. Operators should understand them rather
than weaken them:

- **MCP is read-only by default.** Connections set `allow_write: false`; enabling
  writes is an explicit, audited per-connection decision. The example connectors
  in [../../examples/mcp-connectors](../../examples/mcp-connectors) all keep
  writes disabled.
- **MCP token binding (RFC 8707).** Tokens are bound to the specific MCP resource
  they were issued for, so a token cannot be replayed against another server.
- **Repo policy is deny-by-default.** `.scf/policy.yaml` governs what an agent
  may touch; a `deny` glob beats an `allow` glob and unknown actions are denied.
  A run reads it from its base branch (the task's `base_branch`, which defaults
  to the repository's registered default branch), at the commit that branch
  pointed to when the run started. The preflight, the declared checks,
  `tests_command`, the diff gates and the risk rules all read that one commit,
  never the run's own branch, so a change cannot loosen its own gates.
  See the examples in [../../examples/policies](../../examples/policies).
- **RBAC.** Roles are `admin`, `member`, `viewer`, and `agent-runner`; viewers
  cannot perform writes and agent-runners are scoped to automated execution.
- **Per-workspace isolation.** Tenant data is workspace-scoped; one workspace
  cannot read another's data, secrets, or retrieval index.
- **Immutable audit log.** Every agent action, tool call, MCP call, and approval
  is appended to an append-only audit log for after-the-fact review.

## Container sandboxing (F19)

By default SCF runs a task's verification/build commands inside a per-task,
locked-down Docker container (`SCF_SANDBOX_KIND=container`, the default when
the variable is unset).

The `worktree` tier (`SCF_SANDBOX_KIND=worktree`) runs those commands as host
subprocesses of the worker inside a git worktree. A worktree is an isolation
convenience, **not** a security boundary: untrusted repo code (tests, build
scripts, transitive deps) runs with the worker's privileges. It is for local
development only. It must be set explicitly, and a worker whose
`SCF_ENVIRONMENT` is not a development name (unset, `development`, `dev`,
`local`, `test`, `testing`) refuses to start with it. Building its settings or
provider raises `SandboxTierNotAllowed`. Each run records the tier its commands
ran in as `agent_run.sandbox_kind`.

- **No raw Docker socket in the worker.** The worker reaches the daemon **only**
  through a `tecnativa/docker-socket-proxy` (`DOCKER_HOST=tcp://docker-proxy:2375`)
  restricted to the minimal verbs (`CONTAINERS/IMAGES/POST/EXEC/INFO`) — no
  network create, no volume delete, no swarm, no privileged. The socket-mounting
  proxy is the single privileged surface (read-only, on the `internal`
  `sandbox_ctl` network), a documented exception alongside `autoheal`.
- **Least privilege by default.** Each sandbox runs with `cap_drop: ALL`,
  `no-new-privileges`, a non-root uid/gid (10001), a read-only root fs + tmpfs
  scratch, and CPU/memory/PID limits.
- **No cross-task filesystem access.** A container mounts **only** its run's
  worktree subpath at `/workspace` (`volume-subpath`, Docker Engine >= 26.1 —
  `preflight.sh` and the worker's sandbox preflight refuse an older engine). No
  other task's worktree or host path is mounted.
- **Where checkouts and mirrors live.** Each run's checkout is a directory of its
  own under `SCF_SANDBOX_WORKTREE_ROOT`, the path where the worker mounts the
  worktree volume (`/srv/scf/worktrees` in Compose and Helm). Repository mirrors
  live on the same volume, under `SCF_REPO_MIRRORS_DIR`
  (`/srv/scf/worktrees/mirrors`), and are never mounted into a sandbox. With a
  container tier, a run whose checkout root is unset, or whose checkout is not
  under it, fails before any container is created; SCF never mounts the whole
  volume. The worker opens only that run's checkout to the sandbox user (uid
  10001); the run's directory around it stays private to the worker.
- **A repository of its own inside the sandbox.** A checkout's `.git` is a small,
  shallow repository made for it: the commit under test (`HEAD`, detached), the
  run's base branch (as `<base>` and `origin/<base>`) and the history between them.
  So `git status`, `git diff origin/main` and `git log` work, but older commits,
  tags and other branches are not there, and neither is the mirror, its settings or a
  remote. What a command writes in it stays in it: the worker reads and commits from
  a repository no sandbox sees. The agent's sandbox has one too, made
  when its session starts, so a commit the agent makes later shows there as
  uncommitted changes. Submodule directories are empty and Git LFS files are their
  pointer files, as in the checkout.
- **What a custom image needs for it.** `git`, and `safe.directory = *` in its
  system git configuration, because the checkout belongs to another uid. An image
  built from `sandbox-base` has both, and `ps`; rebuild one made from an older base.
- **No network by default.** `SCF_SANDBOX_NETWORK=none`. `egress` mode routes
  the container's only path out through an allow-listing forward proxy
  (`sandbox-proxy`) on the `internal` `sandbox_egress` network, with a domain
  allowlist (`SCF_SANDBOX_EGRESS_ALLOWLIST`). The container joins that network
  alone, never Docker's default `bridge`, and gets `HTTP_PROXY` and `HTTPS_PROXY`
  (and their lowercase forms) set to `SCF_SANDBOX_EGRESS_PROXY`
  (`http://sandbox-proxy:3128`), with `NO_PROXY=localhost,127.0.0.1`. A sandbox
  spec's own environment cannot override them. A policy's `setup` reaches only the
  package registries it names ([dependencies](#dependencies)).
- **Curated image allowlist.** The sandbox image must be on
  `SCF_SANDBOX_ALLOWED_IMAGES`; a repo policy cannot point the sandbox at an
  arbitrary image.
- **Toolchain images.** See [toolchain images](#toolchain-images) below.
- **Secrets never enter a container sandbox.** The BYOK model key and GitHub App
  credentials are never placed in a container sandbox's environment. The `worktree` tier is no sandbox: its
  commands inherit the worker's environment and can reach the worker's secrets.
  It drops only the `SCF_GITHUB_*` variables, as defence in depth.
- **No silent downgrade.** If `container` is requested but the daemon/proxy is
  unreachable, the run fails loudly — SCF never quietly executes untrusted code
  on the host when the operator asked for containment.
- **Orphan reaping.** A `sandbox.reap_orphans` beat task and a worker-boot pass
  remove any `scf.sandbox=true` container (or `forge.sandbox=true`, its label
  before the rename, until 0.2.0) that has exited, whose run ended at least a
  minute after it was started, or that is older than
  `SCF_SANDBOX_MAX_TTL_SECONDS`. A sandbox started after its run ended is that
  run's checks, and stays.

> Future hardening (V3): Sysbox/gVisor runtimes and Firecracker microVMs plug in
> behind the same `SandboxProvider` seam — shipped as F34, below.

### Toolchain images

A container sandbox runs one curated image (`deploy/sandbox/`), chosen by the
`languages` in the repository's `.scf/policy.yaml`. When the policy names none,
the image is chosen by the repository's root files (`package.json`, `go.mod`,
`Cargo.toml`, `*.sln`/`*.csproj`):

| Languages | Image | Setting | Holds |
|---|---|---|---|
| python, or none | `sandbox-python` | `SCF_SANDBOX_IMAGE_PYTHON` | python3, uv |
| typescript, javascript, node | `sandbox-node` | `SCF_SANDBOX_IMAGE_NODE` | Node.js 22, npm, pnpm (corepack) |
| rust | `sandbox-rust` | `SCF_SANDBOX_IMAGE_RUST` | stable cargo/rustc, rustfmt, clippy |
| go | `sandbox-go` | `SCF_SANDBOX_IMAGE_GO` | Go |
| csharp, fsharp, dotnet | `sandbox-dotnet` | `SCF_SANDBOX_IMAGE_DOTNET` | .NET 10 SDK |
| more than one of these | `sandbox-polyglot` | `SCF_SANDBOX_IMAGE_POLYGLOT` | python, node, rust and go (no .NET) |

For example, `languages: [rust, typescript]` runs in `sandbox-polyglot`. Before
any model call, the worker checks that every program a declared command starts
(`cargo` and `pnpm` in `cargo test && pnpm test`) is in the image. A missing one
fails the run as `toolchain_missing: <program>`, so a run never looks verified
when its tests could not run.

#### Dependencies

The declared checks and the criterion proof run with no network, whatever the
policy asks for. A repository whose tests need packages declares a `setup` in its
policy (#693):

```yaml
languages: [rust, typescript]
sandbox:
  isolation: container
  exec_timeout_seconds: 2700   # each command after the setup; default 1800
setup:
  command: pnpm install --frozen-lockfile && cargo fetch --locked
  registries: [npm, crates]
  timeout_seconds: 1800        # the default
commands:
  test: pnpm exec vitest run && cargo test --workspace --locked
tests_command: pnpm exec vitest run
proof_timeout_seconds: 3600    # the criterion proof, setups included; default 900
```

The names under `commands` are yours: each one is a check. Three of them also give the
agent a tool, so that it can run the command while it works. A command under any other
name runs only as a check.

| The agent's tool | The name in `commands` |
|---|---|
| `run_tests` | `test`, or `tests`. With neither, it runs `tests_command` as it is written, without a test's name |
| `run_lint` | `lint` |
| `run_typecheck` | `typecheck`, or `type_check` |

- **Where it runs.** On the Docker backend only
  ([on Kubernetes](kubernetes.md#a-policys-setup-does-not-run-in-a-pod)). In a sandbox of its own, over the same checkout, before the
  sandbox the agent, the checks or the criterion tests get. That sandbox is
  removed before the next one starts. What the setup leaves is the checkout itself
  (`node_modules`, for example) and `/deps`, where the toolchains keep their package
  caches, and cargo its `target/` (`CARGO_TARGET_DIR=/deps/target`). Both are removed with the checkout, so a run repeats the install for its
  agent, its checks, each side of the criterion proof and each held-out scenario, from
  the cached packages below.
- **What it can reach.** The registries it names, and nothing else, through
  `sandbox-proxy`. With none it has no network. A policy cannot add a host:
  `deploy/sandbox/squid.conf` holds them.

  | Registry | Hosts |
  |---|---|
  | `npm` | `registry.npmjs.org` |
  | `crates` | `index.crates.io`, `static.crates.io` |
  | `pypi` | `pypi.org`, `files.pythonhosted.org` |
  | `nuget` | `api.nuget.org` |
  | `go` | `proxy.golang.org`, `sum.golang.org` |

  So a dependency from a git repository, or a package whose install script downloads
  from anywhere else (a prebuilt binary, a browser), fails the setup.
- **What it need not download again.** When a new run's setup succeeds, on its base
  commit and before the agent acts, the worker keeps a copy of `/deps` under
  `deps-cache/` on the worktree volume. An entry is for one workspace, repository,
  `setup`, sandbox image and set of lockfiles. Every later setup that matches it starts
  from a copy, and only if the entry's commit is in its own commit's history: packages a
  branch brought in stay with that branch until it merges. No sandbox can change an
  entry, the checks keep none, and the setup's recorded output names the commit its
  packages came from. The last three entries used stay for each repository and `setup`;
  delete `deps-cache/` at any time. To keep a build too, let the setup make it, for
  example `cargo fetch --locked && cargo test --no-run --locked`: what the checks build
  is not kept.
- **Where it comes from.** The policy at the commit the run pinned on its base
  branch, like the checks, never the agent's branch. It installs what the checkout it
  runs on locks: the agent's own lockfile, once the agent has changed it.
- **Whose code it runs.** A package manager runs install scripts: those of the
  packages, and those of the branch being checked, so also the agent's. They have the
  checkout and the public registries the policy names, so a script could send a file of
  the checkout there. For a private repository, consider a command that runs none, such
  as `pnpm install --frozen-lockfile --ignore-scripts` or `npm ci --ignore-scripts`.
  Held-out scenarios and the proof's tests join the checkout after the setup.
- **What is recorded.** On the agent's run, `artifacts.setup`: exit status, duration
  and the redacted end of its output. Among a run's checks, `dependency_setup`. A setup
  that exits non-zero fails the run with `setup_failed`, and one that runs out of time
  with `setup_timed_out`; no command runs after it.
- **Where it works.** In the container tiers on Docker (`container`, `gvisor`,
  `microvm`). The `worktree` tier and the Kubernetes backend refuse a policy with a
  `setup`, because they cannot hold it to its registries. The single-user stack has
  no `sandbox-proxy`, so there only a setup with no `registries` runs.
- **What to ignore.** The agent's commits take everything git does not ignore, so
  `.gitignore` must cover what the setup installs.
- **pnpm's version.** The setup fetches the pnpm that `package.json` pins in
  `packageManager` from the npm registry, so `registries` must hold `npm`.

[Time limits](reliability.md#setup-and-check-time-limits) says what bounds each step.

Without a `setup`, a repository's tests must build from what is in the checkout: for
Rust, run `cargo vendor` and commit `vendor/` with the `.cargo/config.toml` it prints.

`sandbox.setup_commands` still run at the start of every sandbox, with that sandbox's
network: none for the checks.

**Development stack.** Its worker runs commands as its own processes (the
`worktree` tier), and the worker image has only Python. The stack also starts
`docker-proxy`, so a repository can use the container tier and these images
instead: run `make dev-sandbox-images`, then set `SCF_SANDBOX_KIND=container`,
or set `sandbox: {isolation: container}` in the repository's policy. Its
`sandbox-proxy` serves a policy's `setup` as the production stack's does.

## Kernel-boundary sandboxing (F34)

A Docker container (`runc`) still **shares the host kernel**: its isolation
rests on namespaces, cgroups and seccomp, so one kernel-level exploit escapes
every sandbox on the node. For genuinely untrusted, multi-tenant workloads F34
adds two **kernel-boundary** tiers behind the same `SandboxProvider` seam:

| `SCF_SANDBOX_KIND` | Runtime | Isolation class | Boundary |
|---|---|---|---|
| `worktree` | — | `host_process` | none (development only, set explicitly) |
| `container` | `runc` | `namespace` | shared host kernel (default) |
| `gvisor` | `runsc` | `userspace_kernel` | gVisor application kernel services the guest's syscalls in userspace |
| `microvm` | `kata-fc` | `microvm` | Firecracker microVM with its **own guest kernel** (Kata Containers) |

What each tier contains, per PT-02 and PT-03 attempt class and as proven by the
escape suite, is published in [Sandbox isolation levels](../security/isolation-levels.md).

- **Monotonic isolation lattice.** `worktree < container < gvisor < microvm`.
  `SCF_SANDBOX_KIND` is the workspace **minimum**; a repo's
  `.scf/policy.yaml` `sandbox.isolation` may *strengthen* it but never weaken
  it. An operator mandate of `microvm` cannot be undercut by a repo policy.
- **No silent downgrade — ever.** If the resolved kind's runtime is not
  registered (or `/dev/kvm` is missing for `microvm`), worker boot and the run
  fail loudly with `SandboxRuntimeUnavailable`; `deploy/scripts/preflight.sh`
  gates the same conditions before `up`. SCF never quietly executes untrusted
  code under a weaker runtime than the operator asked for.
- **Enabling gVisor (no special hardware).** Run
  `deploy/scripts/install-runtimes.sh --gvisor` on the daemon host (installs
  `runsc`, merges `runtimes.runsc` into `/etc/docker/daemon.json`, restarts the
  daemon), then set `SCF_SANDBOX_KIND=gvisor`. The gVisor platform is
  selectable via `SCF_SANDBOX_GVISOR_PLATFORM` (`systrap` default; `kvm`
  fastest but needs `/dev/kvm`; `ptrace` most compatible).
- **Enabling Firecracker microVMs (KVM required).** On a bare-metal or
  nested-virt-enabled host, run `install-runtimes.sh --firecracker` (Kata
  Containers + Firecracker, registers `kata-fc`), verify `/dev/kvm`, then set
  `SCF_SANDBOX_KIND=microvm`. Guest sizing defaults derive from the sandbox
  CPU/memory limits and can be overridden per repo (`vm_vcpus`, `vm_memory`) or
  workspace-wide (`SCF_SANDBOX_MICROVM_VCPUS` / `_MEMORY_MB`).
- **All F19 controls still apply inside the stronger boundary** — single
  worktree mount, `cap_drop: ALL`, non-root uid, read-only rootfs, limits,
  no-network default, egress allowlist proxy, curated images, output capping,
  orphan reaping. The kernel boundary is defense-in-depth on top, not a
  replacement. Runtime selection is part of `POST /containers/create`, so the
  socket-proxy verb set is **unchanged** and the worker still never touches the
  raw socket.
- **Auditable trust tier.** Every agent run records the tier its commands ran in
  (`agent_run.sandbox_kind`). The `sandbox_instance` table is not written.
- **Residual trust.** `microvm` shifts trust to KVM + the Firecracker VMM; on
  cloud VMs nested virtualization must be enabled. Prefer dedicated bare-metal
  sandbox nodes for the highest-untrust tenants, and gVisor as the no-KVM tier.
  On Kubernetes, isolate runtime-capable node pools via the chart's
  `RuntimeClass` scheduling (see [kubernetes.md](kubernetes.md)).
- **VM artifact hygiene.** The reaper sweeps any orphaned jailer chroot under
  `SCF_SANDBOX_JAILER_ROOT` once a run's sandbox container is gone.

## Kubernetes pod backend (#233)

`SCF_SANDBOX_BACKEND` says where the container-backed tiers run: `docker` (the
default, through the Docker daemon as above) or `kubernetes`, where each sandbox
session is one pod in a dedicated namespace and the worker needs no container
daemon. The tier still names the isolation class, the lattice and the
no-downgrade rule are the same on both backends, and `worktree` ignores the
backend.

| Env var | Default | Purpose |
|---|---|---|
| `SCF_SANDBOX_BACKEND` | `docker` | `docker` or `kubernetes`; any other value stops the worker |
| `SCF_SANDBOX_K8S_NAMESPACE` | `scf-sandbox` | the namespace sandbox pods are created in |
| `SCF_SANDBOX_K8S_GVISOR_RUNTIME_CLASS` | `scf-gvisor` | the `runtimeClassName` of the `gvisor` tier |
| `SCF_SANDBOX_K8S_MICROVM_RUNTIME_CLASS` | `scf-kata-fc` | the `runtimeClassName` of the `microvm` tier |
| `SCF_SANDBOX_K8S_POD_START_TIMEOUT_SECONDS` | `120` | how long a sandbox pod may take to start |
| `SCF_SANDBOX_K8S_POLICY_CHECK_ADDRESS` | the API server's address | a `host:port` that any pod without a network policy can reach, used to see that a sandbox's policy is in effect |
| `SCF_SANDBOX_WORKTREE_VOLUME` | `scf_repos` | on Kubernetes, the PersistentVolumeClaim that holds run checkouts |

The worker needs the `kubernetes` Python client (`scf-agent[kubernetes]`). It
reads in-cluster credentials, or a kubeconfig outside a cluster.

- **The network policy comes first.** A network plugin can apply a pod's policy some time
  after its containers start. Before a sandbox gets its first command, setup commands
  included, SCF waits until the sandbox's network policy is in effect: the pod tries the
  check address until three connections in a row fail, and the worker confirms that it
  still reaches that address itself. After 30 seconds without that, the pod is deleted and
  the run fails with the reason. So the sandbox namespace needs a policy that denies
  egress and a network plugin that applies it, for `none` and `egress` alike; no policy may
  allow the check address. The default address is the API server's. A few plugins apply no
  policy to addresses on the pod's own node (kind's does not), so a one-node cluster with
  such a plugin needs another address. Choose one that any pod without a policy can reach:
  a service whose own policy admits the worker alone would look blocked from every sandbox,
  policy or not. The
  check adds about three seconds where the plugin drops packets, and a sandbox image needs
  `bash` and `timeout`, which SCF's images have. It tries one address, so it does not show
  that a second IP family is blocked.
- **Pod hardening.** No service account token (`automountServiceAccountToken:
  false`), no service links, a non-root uid/gid (10001) with `runAsNonRoot`, a
  read-only root filesystem with in-memory scratch at `/tmp` and `/home/scf`
  (and `/home/forge`, the home of images built before the rename),
  all capabilities dropped, no privilege escalation, the `RuntimeDefault`
  seccomp profile, and CPU and memory limits (requests equal limits) from the
  sandbox limits. Kubernetes has no per-pod process limit in the pod spec, so
  `SCF_SANDBOX_PIDS_LIMIT` applies only on Docker; set the kubelet's
  `podPidsLimit` on sandbox nodes instead.
- **The checkout reaches the pod by mount, not by clone.** The pod mounts its
  run's subpath of the worktree claim at `/workspace`, as the Docker backend
  mounts a volume subpath. Nothing is cloned inside the pod, so no
  source-control credential, secret reference or host path appears in the pod
  specification or its environment. The claim must be the volume the worker
  mounts at `SCF_SANDBOX_WORKTREE_ROOT`, readable and writable from the
  sandbox nodes.
- **Kernel tiers map to RuntimeClasses.** `gvisor` and `microvm` set the
  configured `runtimeClassName`; `container` uses the cluster's default runtime.
- **Fails closed.** Preflight fails with an error that names what is missing
  when the API is unreachable, the namespace does not exist, or the tier's
  RuntimeClass does not exist. A pod that cannot start (an image pull error,
  or still unscheduled at the deadline) fails the run with the reason and is
  deleted. A run never falls back to a weaker tier or to host processes.
- **A pod that ends during a run.** When a command passes the memory limit, the
  whole pod ends, not only the command. The run's command fails within seconds with
  the reason: the memory limit, an eviction, or that the pod was deleted.
- **A policy's `setup` is refused.** See [the limit](kubernetes.md#a-policys-setup-does-not-run-in-a-pod).
- **Removal and reaping.** Closing a session deletes its pod. The reaper lists
  only pods labelled `scf.sandbox=true` (or `forge.sandbox=true`) in the sandbox
  namespace and deletes
  those that have ended, whose run ended after they were started, that name no run, or that are
  older than `SCF_SANDBOX_MAX_TTL_SECONDS`. It deletes nothing else.
- **Labels.** Each pod carries `scf.agent_run_id`, `scf.workspace_id` and
  `scf.sandbox_network` (`none` or `egress`), so a network policy can select
  sandbox pods by their network posture. Until 0.2.0 each also carries its old
  `forge.*` key, so a policy written against `forge.sandbox_network` keeps
  applying; move policies to the `scf.*` keys before then.
- **What the worker may do.** In the sandbox namespace: create, get, list and
  delete pods, exec into them, and get its own namespace object. A right to get
  RuntimeClasses is optional: without it a missing class is reported when the API server
  refuses the pod. The Helm chart renders the role and the network policies
  ([sandbox pods](kubernetes.md#sandbox-pods)). What a sandbox pod contains is in
  [Sandbox isolation levels](../security/isolation-levels.md).

## First administrator: a sign-in link from the CLI

A fresh installation has no identity provider yet, so nobody can sign in. On the
API server, print a sign-in link for the first administrator:

```bash
scf-cli admin sign-in-link --workspace <slug> --email <address>
```

The command prints one link and the time it expires. Open the link in a browser:
it sets the same session cookie an SSO sign-in sets (12 hours) and redirects to
the app.

`--workspace` may be left out when the installation has exactly one workspace.
With several, the command refuses and names some of them. The sign-in page shows
this command, without `--workspace`, for an address that no identity provider
owns: it fills in only the address the visitor typed, and says nothing about
which workspaces or accounts exist.

The link is built from `SCF_PUBLIC_URL`: the address at which the browser
reaches the API. The Docker Compose stacks set it for the API. The full stack
requires it, and behind the edge proxy it ends in the `/api` prefix the proxy
serves (`https://<DOMAIN>/api`, see
[docker-compose.md](docker-compose.md#configuration)). The single-user profile
defaults it to `http://127.0.0.1:<SCF_API_PORT>` (port `8100` unless you changed
it), with no `/api`, because it has no edge proxy. Run the command in the `api`
container:

```bash
# Full stack
docker compose -f deploy/docker-compose.yml exec \
  api scf-cli admin sign-in-link --workspace <slug> --email <address>

# Single-user profile
docker compose -p scf-single-user exec \
  api scf-cli admin sign-in-link --workspace <slug> --email <address>
```

- **Who becomes an administrator.** When the workspace has no administrator, the
  command creates one with the given email. Otherwise the email must name an
  existing, active administrator of that workspace. Anything else is refused and
  nothing is created.
- **Lifetime.** `SCF_SIGN_IN_LINK_TTL_SECONDS`, default `900` (15 minutes). A
  value above `3600` (one hour) is refused when the settings load.
- **Single use.** A link works once. A second use, an expired link and an unknown
  one get the same `401` and no cookie. Printing a new link for the same person
  makes their earlier unused link stop working.
- **Only without an identity provider.** The command refuses a workspace with an
  enabled OIDC or SAML configuration, and a link printed before one was enabled
  is refused when opened. Sign in through the identity provider instead.
- **What is stored.** Only a SHA-256 hash of the link's 32 random bytes. The link
  is not an API key: sent as `Authorization: Bearer` or `X-API-Key`, it gets
  `401`.
- **Audit.** Printing a link records `auth.sign_in_link_issued` (with
  `user_created` when it created the administrator) and opening it records
  `auth.sign_in_link_redeemed`, each with the workspace and the person. A link
  that is opened in time but refused (the person was deactivated or demoted, or
  an identity provider was enabled since) records `auth.sign_in_link_refused`
  with the reason, and stays used.
  The link's token is in no audit entry and in no log line SCF writes; the API
  server's access log keeps the address with the token removed. The redirect
  carries `Referrer-Policy: no-referrer` and `Cache-Control: no-store`.

> **Warning.** Anyone who can run this command on the server can become an
> administrator of any workspace that has no identity provider. Give shell
> access to the API server only to people you trust with that. Treat the
> printed link as a password until it is used or expires: do not paste it into
> chat or tickets. A reverse proxy in front of SCF may log the full link in its
> own access log; the link is useless once used or expired.

## Personal access tokens for desktop clients and the CLI

Give a desktop client (tervin), the ACP shim and your scripts a personal access
token, never an administrator's key. A person mints a token for themselves with
`POST /auth/personal-tokens`, from a browser session or their own unscoped key; a
token cannot mint a token. A token is bound to the person, names its surface
(`tervin` or `cli`), expires (`expires_in_days`, default 90, at most 365) and
carries one of four fixed scope sets:

| Scope set | Request body | What the token can do |
|---|---|---|
| `read` | `"decide": false` (the default) | Read what a workspace viewer reads. |
| `read`, `approvals:decide` | `"decide": true` | Also decide approvals, as its owner with the owner's current role. |
| `read`, `runs:execute` | `"start_runs": true` | Also what the agent-runner role may do, such as starting and forking agent runs (`POST /agent/runs`), simulating policy, calling the read tools of a connected MCP server, and proposing world-model facts (recorded as an agent's, which its owner may then accept or reject in the browser). It cannot record a world-model decision, which would be stored as the person's own. |
| `read`, `runs:execute`, `runners:register` | `"start_runs": true, "register_runners": true` | Also register [external runners](#external-runners) of its owner. |

```bash
curl -fsS -X POST https://<host>/api/auth/personal-tokens \
  -H "Authorization: Bearer $YOUR_KEY" -H 'Content-Type: application/json' \
  -d '{"name": "laptop runner", "surface": "cli", "start_runs": true}'
```

- **No token both starts runs and decides approvals.** A request with both
  `decide` and `start_runs` is refused (`422`), and the key store refuses that
  scope set. A token that starts runs is refused on
  `POST /approvals/{id}/decision`, so one leaked token cannot approve its own
  work.
- **No token administers the workspace.** No token holds `write` or an
  administrator's permissions: none changes the board, opens an approval, or
  manages keys, secrets, members, teams or grants. One exception: when a token that
  starts runs starts one that changes a repository and names no board task, SCF adds
  that task for it. The run's spec still waits for a person's approval. Team and project access
  (F30) see every token as a workspace viewer.
- **A token is never more than its owner.** A deciding token decides with its
  owner's current role. A token that starts runs is minted only when both the
  credential that mints it and its owner's current role may run agents (an
  administrator or a member; a viewer may not). It is checked again on every
  call: once its owner is demoted to viewer, deactivated or removed, the token
  gets `401` at its next call.
- **Listing.** `GET /auth/api-keys` (administrators) shows each key's `scopes`
  (`null` for an unscoped key) and never the token. Revoke a token with
  `DELETE /auth/api-keys/{id}`.

**What a desktop client should hold.** A read token, with `approvals:decide` only
if the person answers approvals from that client. Give a process that runs agents
on the machine (the ACP shim) its own token with `runs:execute`, in its own
environment variable, apart from the deciding token: an agent that can read its
token can start runs with it but cannot approve them.

**Read the token from a named environment variable.** A client stores no secret:
it reads the token from an environment variable whose name it is given, never
from a command-line argument or a file it writes. `scf-cli board`, `specs`,
`approvals` and `runs` read `SCF_TOKEN`, or the variable `--token-env <NAME>`
names (for example `TERVIN_FORGE_TOKEN`), and never print it.

### External runners

An external runner executes an SCF run on a machine SCF does not control, such as a developer's own
([the protocol](../architecture/runner-protocol.md)). It is off by default. Outside development it takes
two decisions: the operator sets `SCF_RUNNER_PROTOCOL_ENABLED=true`, and an administrator opts the
workspace in with `PUT /runner/opt-in`.

What SCF then holds to:

- Only a personal token with `runners:register` registers a runner. A runner leases only the runs its
  owner started, unless the opt-in sets `any_runner`.
- A runner never gets a source-control credential. SCF checks its commits and opens the pull request.
- Its change always opens a `pr` gate for a person, and is never integrated automatically.
- The person whose runner made any commit in the change, in any attempt or revision, never decides that
  gate, by any route, and no setting allows it: another person who may approve must. In a workspace with
  one approver the run waits until a second person can decide.
- A run governed by a workflow keeps every check, the independent reviewer and the adversary. That the
  reviewer is of another model family rests on the model the runner reports; without one, a person decides.
- Registrations, leases, refused leases and changes of the opt-in are in the audit chain.
- Turning the opt-in off ends every parked and leased run of the workspace.

What SCF does not control is everything on the runner's machine: its sandbox, network, tools, model,
other files and credentials, and whether a person is present. Unattended execution on a desktop is the
runner's concern, not SCF's. SCF records what the runner reports as its report, never as verified, and
the run's text leaves SCF for that machine. Opt in only where that is acceptable for the code involved.

### Device sign-in: a token for the CLI without pasting a key

A client with no browser and no stored secret gets a token by showing you a short
code to approve (the device authorization flow of RFC 8628):

```bash
export SCF_URL=https://<host>/api
eval "$(scf-cli login --token-env SCF_TOKEN)"
```

`scf-cli login` prints the code and where to approve it to standard error, waits,
and prints only `export SCF_TOKEN=<token>` to standard output. The token lives in
that shell's environment; the command writes it nowhere. The approve address it
prints is on the server it reached (`SCF_URL` or `--url`). It keeps polling
through a dropped connection, a `429` (after its `Retry-After`) or a `5xx`, until
the server gives a final answer or the code expires.

While signed in, first see who asked: `POST /auth/device/preview` with the same body
answers the client name, the address and user agent the request came from, and
when. Then approve the code with your browser session or your own unscoped key
(there is no web page for it yet), or deny it with `"decision": "deny"`:

```bash
curl -fsS -X POST https://<host>/api/auth/device/approve \
  -H "Authorization: Bearer $YOUR_KEY" -H 'Content-Type: application/json' \
  -d '{"user_code": "WDJB-MJHT"}'
```

- **What the client gets.** One personal access token with the run-start scope
  set (`read`, `runs:execute`), bound to the person who approved, named after the
  client (`--client-name`, default `scf-cli`), on surface `cli`. It is a
  personal token like any other: it cannot decide approvals, it is checked
  against its owner's current role on every call, and you revoke it with
  `DELETE /auth/api-keys/{id}`.
- **Who can approve.** Only a person: a session or their own unscoped key; no
  token approves. Approving needs `run_agent` in both that credential's role
  and the person's current role (an administrator or a member); any person with
  a current role may deny. A denial is final. The token is minted when the client collects
  it, and refused (`access_denied`) if the person may no longer run agents by
  then.
- **Lifetimes.** A request can be approved and its token collected for 10
  minutes. The client polls no more than once every 5 seconds; a faster poll is
  answered `slow_down`. The token expires after 24 hours: run `scf-cli login`
  again. There are no refresh tokens.
- **Once.** The token is returned to the first poll after approval; every later
  poll gets `invalid_grant`. A retry with an `Idempotency-Key` is not replayed.
- **Guessing.** The user code is 8 letters from 20 consonants (20^8, about
  2.6 × 10^10 codes), unique among pending requests. Its first half names the
  request; 5 wrong codes that name a request end it, whether sent to approve or to
  preview. An unknown code and a wrong one get the same answer, and only a
  signed-in person can try codes, at the per-caller rate limit (default 120 a
  minute per API process): in a request's 10 minutes one credential tries at most
  1,200 codes per process, which hit any of 100 pending requests with a chance of
  about 5 in a million. The device code is 32 random bytes.
- **Flooding.** The two routes that take no credential, `POST /auth/device/code`
  and `POST /auth/device/token`, are rate-limited by the client address the API
  sees, whatever headers a caller sends. One address may hold at most 20 pending
  requests; a further one gets `429` and is not stored. Behind a proxy that the
  API server does not trust to name the client (uvicorn trusts forwarded headers
  only from `127.0.0.1` by default), every client has the proxy's address and
  shares that budget and that cap.
- **What is stored.** Only SHA-256 hashes of the device code and the user code,
  the user code's first half, the client name, and the address and user agent
  the request came from; never the token. Neither code
  nor the token is in any audit entry or log line SCF writes; both travel only in
  request and response bodies, which are marked `Cache-Control: no-store`.
- **Audit.** When a person decides, the workspace records
  `auth.device_code_requested` and `auth.device_code_approved` or
  `auth.device_code_denied`; when the client collects its token,
  `auth.device_token_issued` (with the token's key id, or `result: denied`).
  Each names the client and the address and user agent it asked from, and has
  the deciding person as the actor. A request nobody decides belongs to no
  workspace yet, so it is only in the API log, by id and client name. Requests
  that ended more than a day ago are deleted. The token is marked taken before
  it is minted, so a failure part-way costs the client an `invalid_grant`, never
  a second token; a token minted just before such a failure exists without its
  `auth.device_token_issued` entry and shows in `GET /auth/api-keys`.
- **Approve only a code your own client printed.** Whoever started the request
  gets the token. Someone who sends you a code and gets you to approve it can
  start runs as you until you revoke the token. The preview's address and time
  help you check, but the client name is whatever the requester chose.
- **Other clients.** The routes follow RFC 8628 with JSON bodies:
  `POST /auth/device/code` with `{"client_name": ...}` returns `device_code`,
  `user_code`, `verification_uri` (built from `SCF_PUBLIC_URL`, as for a
  [sign-in link](#first-administrator-a-sign-in-link-from-the-cli), so wrong
  where that is unset; `scf-cli login` does not use it),
  `expires_in`, `interval` and `scope`; `POST /auth/device/token` with
  `{"device_code": ...}` returns `access_token`, or `400` with `error`
  `authorization_pending`, `slow_down`, `access_denied`, `expired_token` or
  `invalid_grant`.

## Run tokens: a run process reaches only its own run record

A run process that executes one agent run in its own container or Job never
holds the database credential (spec 011, FR-011). It reaches its run record
through the API with a **run token**: a token that belongs to exactly one run of
one workspace and expires. The worker issues one with
`scf_api.auth.run_token.issue_run_token` when it launches the run's unit, hands it
to that unit alone as `SCF_RUN_TOKEN`, and revokes it with `revoke_run_token` at
close-out (see [reliability.md](reliability.md#run-executor)). How a token reaches a
Kubernetes pod is still open (FR-013).

| Route (run token only) | What it does |
|---|---|
| `GET /agent/runs/{run_id}/record/inputs` | The run's stored objective. |
| `POST /agent/runs/{run_id}/record/events` | Appends one event (`type`, `summary`, `payload`). SCF numbers it, redacts and truncates its text as the worker does, and sets its provenance (`enforcement`, `observed_by`, `enforceable`); the caller's claims are ignored. A type outside the event vocabulary gets `422`. A retry with the same `Idempotency-Key` stores one event. |
| `POST /agent/runs/{run_id}/record/steps` | Saves one step of the run, so a client following the run sees it, and appends the step's events as the route above does. SCF redacts and truncates its text. |
| `POST /agent/runs/{run_id}/record/handoff` | Records the run's result for close-out, once: a second attempt gets `409` and the first is kept. |
| `POST /agent/runs/{run_id}/record/usage` | Records one model call (`request_id`, `provider`, `model`, `kind`, `prompt_tokens`, `completion_tokens`) in the cost ledger, priced. SCF sets the workspace, run, task, project and time; the caller's claims are ignored. A retry with the same `request_id` stores one row; a ledger failure gets `503`. |
| `GET /agent/runs/{run_id}/record/spend-cap` | Why a hard spend cap over the run's workspace or project stops it (`reason`), or `null`. The run asks before its model calls and stops as an in-process run does; a cap whose ledger cannot be read stops it, and caps that cannot be read at all stop nothing, since admission checked them. |

- **Its own run, nothing else.** These routes accept only the live run token of
  the run in the path, read from `Authorization: Bearer`. Every other
  credential gets `401`: API keys of every role, agents' tokens, personal tokens
  of every scope set, sessions, a token in `X-API-Key` or the session cookie, and
  another run's token, whether or not that run exists. A run token is not an API
  key: every other route that reads a credential refuses it with `401`, a
  socket closes `1008`, and a public route answers it as it answers no
  credential.
- **Short-lived.** It lives as long as its run may: the wall-clock limit
  (`SCF_RUN_TIME_LIMIT`) plus the reconciler's grace
  (`SCF_RUN_RECONCILE_GRACE_SECONDS`), or `SCF_RUN_TOKEN_TTL_SECONDS` when
  that is shorter. It is refused once it expires, is revoked, is replaced by a
  newer token of the same run, or once its run is closed out.
- **Never written down.** The plaintext is returned once. The run keeps only its
  SHA-256 and expiry (`agent_run.output["run_token"]`), which close-out removes.
  Text in events and logs is scrubbed of anything shaped like a run token
  (`scf_run_…`), such as one an agent read from its environment.
- **Audited.** Issuing a token (`run_token.issued`) and recording a handoff
  (`agent_run.handoff_recorded`) each write one audit entry naming the
  workspace, the run and the token's expiry.
- **What it is not.** The run process is SCF's own code, trusted like the
  worker. The token limits what a leaked credential can do (one run's record,
  for at most one run's lifetime); it is not a sandbox boundary, and it does not
  protect a run's record from the code running in that run.

## Enterprise SSO — SAML + SCIM (F33)

- **SAML 2.0 (SCF as SP).** Per-workspace federation with a corporate IdP
  (Okta / Entra ID / Google Workspace / generic). Responses are validated with
  mandatory XML-DSig signature checks (toolkit-delegated to `signxml` — pure
  Python, no native `xmlsec1` needed), audience restriction, bounded clock
  skew (`SCF_SAML_CLOCK_SKEW_SECONDS`), one-time `InResponseTo` consumption,
  and assertion-id replay caching. XML parsing is XXE-hardened (entities, DTD
  loading, and network access disabled; any DOCTYPE is rejected).
- **SCIM 2.0 provisioning.** `/scim/v2/*` authenticates with a per-workspace
  bearer token: CSPRNG-generated, stored only as a SHA-256 hash, constant-time
  compared, revocable, expirable, and revealed exactly once at mint time.
  `active=false`/`DELETE` deprovisions the user and revokes their sessions and
  agent tokens immediately.
- **HTTPS is mandatory in production.** `SCF_PUBLIC_URL` must be the
  externally reachable HTTPS URL — the SP entity id, ACS URL, and SCIM base
  URL derive from it, and SAML requires TLS on the ACS. Caddy must proxy
  `POST /auth/saml/*/acs` and `/scim/v2/*` with bodies untouched.
- **Break-glass.** Disabling SSO (or deprovisioning the last active local
  admin) is refused while no non-SSO admin remains; keep at least one local
  admin so a misconfigured IdP can never lock the workspace out.
- **No privilege escalation via IdP.** Roles are honored only through the
  admin-configured group→role map; arbitrary asserted `role=admin` attributes
  are ignored. Every SSO/SCIM action lands in the immutable audit log with
  secrets redacted.

## Public benchmark leaderboard (F35)

The public evaluation leaderboard (`/public/leaderboard/...`) is **disabled by
default**: every `/public/*` route returns `404` until you explicitly set
`SCF_PUBLIC_LEADERBOARD_ENABLED=true`, so a fresh self-hosted instance never
accidentally publishes internal benchmark scores. Before opting in:

- Only submissions an **admin explicitly published** appear (moderation gate);
  flagged entries are removed from the board immediately.
- Responses are structurally payload-free: score breakdowns, model *labels*,
  and submitter display names only. `submitter_contact`, raw run
  configuration, and BYOK keys are not representable in the public response
  models, and submission configs are secret-redacted at ingest before they
  are ever stored.
- The router is read-only (GET only), per-IP rate-limited
  (`SCF_LEADERBOARD_PUBLIC_RATE_LIMIT`, default 60/min), and cache-fronted
  (`SCF_LEADERBOARD_CACHE_TTL_SECONDS`).
- Only **verified** entries carry the badge: verification deterministically
  replays each submission's content-hashed bundles offline and rejects any
  claimed score that does not reproduce within
  `SCF_BENCHMARK_VERIFY_EPSILON`.

## Operational checklist

- [ ] All four core secrets are unique 32-byte random values.
- [ ] `.env` is `chmod 600` and excluded from version control and backups.
- [ ] Backups hold `SCF_SECRET_KEY` encrypted, and the private key that opens it is off the host and tried out.
- [ ] Only `caddy` publishes host ports; `data` network is `internal`.
- [ ] `DOMAIN` is set and Caddy has issued a valid certificate.
- [ ] A credential rotation schedule is documented and owned.
- [ ] MCP connections that need writes are explicitly reviewed and audited.
- [ ] Backups are encrypted in transit and at rest off-host.
- [ ] The seed's bootstrap admin key is revoked once per-person keys exist.
- [ ] Desktop clients hold [personal access tokens](#personal-access-tokens-for-desktop-clients-and-the-cli), never an admin key, and a token that starts runs is kept apart from one that decides.
- [ ] Shell access to the API server is limited to people trusted to become an administrator (see [the sign-in link](#first-administrator-a-sign-in-link-from-the-cli)).
- [ ] Operators browse a real hostname, not `localhost` (see [browser storage](#browser-storage-on-localhost)).

## Related

- [docker-compose.md](docker-compose.md) — deployment-level hardening.
- [backup.md](backup.md) — protecting backup credentials.
- [troubleshooting.md](troubleshooting.md) — auth and certificate failures.
