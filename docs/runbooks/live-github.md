# Runbook — Live GitHub App integration (HARD-01)

This runbook wires the **real** Swarm Code Factory GitHub App against a disposable test
repository and runs the creds-gated integration lane (`pytest -m live_github`).
It closes the GitHub half of release blocker #1 (BETA gate **G-GH**).

> The hermetic default suite (`uv run pytest -q`) needs **none** of this — it is
> network-free and every `live_github` test skips cleanly when the
> `SCF_GITHUB_*` credentials are absent. This runbook is only for the operator
> who wants to prove the surface against api.github.com.

---

## 0. What gets proved

| AC | Assertion | Lane |
|----|-----------|------|
| AC8 | Installation token mints; `health()` is `healthy:true` with real `latency_ms` | `test_live_token_mint_and_health` |
| AC9 | `create_branch` + `push_files` + `open_pr` succeed; PR `number`/`url` non-null | `test_live_push_open_pr_and_read_reviews` |
| AC10 | `list_reviews` / `list_review_comments` read back (empty is a pass) | same |
| AC12 | Idempotent cleanup — PR closed + branch deleted in teardown | same (`try/finally`) |
| AC13 | Rate-limit surface exercised without erroring | `test_live_rate_limit_handling` |
| AC11 | Webhook HMAC verifies on real delivery bytes; tampered body rejected | `test_real_delivery_signature_verifies` |

## 1. Create + install the GitHub App

For your own repository, `scf-cli github create-app` does steps 1 to 5 in the browser and
stores the App in the workspace (see
[GitHub App credentials per workspace](../self-hosting/security.md#github-app-credentials-per-workspace)).
By hand:

1. Create a GitHub App (org → Settings → Developer settings → GitHub Apps → New),
   or use SCF's published App.
2. Permissions (least privilege): **Contents: Read & write**, **Pull requests:
   Read & write**, **Checks: Read-only** (the merge guard reads CI, #280),
   **Issues: Read-only** (indexing issues as knowledge), **Metadata: Read-only**, and to
   deploy through GitHub **Actions** and **Deployments: Read & write**. Subscribe to the **Push**,
   **Check run/suite**, **Status**, and **Workflow run** webhook events.
3. Set a **Webhook secret** (a long random string). Record it.
4. **Generate a private key** → downloads a `.pem`. This file is the only
   long-lived secret; treat it like a password.
5. **Install** the App on a *disposable* test repo (e.g. `QuintinBotes/forge-ci-sandbox`)
   and note the **installation id** (the numeric id in the install URL, or via
   `GET /app/installations` with an App JWT).

### Adding a repository to an existing installation

An App installed with **Only select repositories** sees only those. Registering
another one (`POST /api/integration/repositories`) is then refused with a 422
that names the fix. To fix it, add the repository under **Repository access** on
the installation's settings page, then register it again:

- a personal account: `https://github.com/settings/installations/<installation_id>`
- an organisation: `https://github.com/organizations/<org>/settings/installations/<installation_id>`

If the App is not installed on the repository's owner at all, the 422 says so.
Install it on that account first, with the repository selected.

## 2. Place the secret material (never committed)

```bash
mkdir -p deploy/secrets
cp ~/Downloads/your-app.*.private-key.pem deploy/secrets/github-app.pem
chmod 600 deploy/secrets/github-app.pem
```

`deploy/secrets/` and `*.pem` are both gitignored (verified). The key is read at
call time from this path and used only to sign the in-memory App JWT — it is
never an env var, never logged, never persisted to the DB or an audit row.

## 3. Configure env

```bash
cp .env.integration.example .env.integration    # then fill in the SCF_GITHUB_* block
```

Required keys (all `SCF_`-prefixed — the authoritative names; the spec's bare
`GITHUB_*` shorthands map onto these):

| Env var | Meaning |
|---|---|
| `SCF_GITHUB_APP_ID` | GitHub App id (the JWT `iss`). |
| `SCF_GITHUB_INSTALLATION_ID` | Installation to mint tokens for. |
| `SCF_GITHUB_APP_PRIVATE_KEY_PATH` | Path to the `.pem` (default `deploy/secrets/github-app.pem`). |
| `SCF_GITHUB_WEBHOOK_SECRET` | HMAC secret from step 1.3. |
| `SCF_GITHUB_TEST_REPO` | `owner/repo` of the disposable test repo. |
| `SCF_GITHUB_API_URL` | Optional; the API address of a GitHub Enterprise Server (`https://<host>/api/v3`). |

These variables drive this live lane. On a running stack, agent runs and
repository registration use the workspace's own App, set with
`PUT /integration/github/app-credentials`; only a development stack falls back
to the `SCF_GITHUB_*` App when the workspace has none.
`GET /integration/github/health` names the App it checked (see
[GitHub App credentials per workspace](../self-hosting/security.md#github-app-credentials-per-workspace)).

## 4. Run the live lane

```bash
set -a && source .env.integration && set +a
uv run pytest -m live_github -q
```

Expected evidence to capture for G-GH:

- token mint + `health()` OK with a real latency;
- a PR number + URL printed for `scf/hardening-smoke-<runid>`;
- the review reads returning (possibly empty) lists;
- the webhook real-delivery assertion passing (it skips while the App has no
  delivery yet, see step 5, and a skipped test fails the gate);
- teardown leaving **no** orphan branch/PR (rerun twice; both green).

## 5. Webhook deliveries

`test_real_delivery_signature_verifies` reads the App's most recent delivery from
`GET /app/hook/deliveries`. If the App has **no** deliveries yet, push any commit
to the test repo (or open/close the smoke PR) to generate one, then re-run.

It passes only when one of the last 10 deliveries verifies with `SCF_GITHUB_WEBHOOK_SECRET`. After
you change the App's webhook secret, make a new delivery first: the older ones are signed with the
old secret.

**Route-shape note (foundation-conforming deviation):** the as-built
`POST /integration/github/webhooks` route (F03) verifies the `X-Hub-Signature-256`
HMAC and then parses SCF's `WebhookEvent` envelope — it is not a raw-GitHub
payload ingress. The live lane therefore proves the **route** fail-closed
behaviour (200 on a valid signature, 401 on a tamper) with a signed envelope, and
proves the **HMAC primitive** on the actual delivered bytes. Raw-payload
ingestion is an F03 concern, out of scope for HARD-01.

**Webhook delivery URL (configure this in the GitHub App):** the path above is
the API's *internal* route — `api_prefix` defaults to empty, so the router
serves it bare. Behind the edge proxy (Caddy's `handle_path /api/*` /
`swarm-code-factory.conf`'s `location /api/`, see
[docs/self-hosting/reverse-proxy.md](../self-hosting/reverse-proxy.md)), only
the `/api`-prefixed path is externally reachable — the bare path falls through
to the web frontend's catch-all route. Set the GitHub App's **Webhook URL** to:

```
https://<DOMAIN>/api/integration/github/webhooks
```

(internally the API serves this at `POST /integration/github/webhooks`).

## 6. Docker Compose (production wiring)

`deploy/docker-compose.yml` mounts the key **read-only** and passes the
`SCF_GITHUB_*` env into `api` + `worker`:

```yaml
    environment:
      SCF_GITHUB_APP_ID: ${SCF_GITHUB_APP_ID:-}
      SCF_GITHUB_INSTALLATION_ID: ${SCF_GITHUB_INSTALLATION_ID:-}
      SCF_GITHUB_APP_PRIVATE_KEY_PATH: /run/secrets/github-app.pem
      SCF_GITHUB_WEBHOOK_SECRET: ${SCF_GITHUB_WEBHOOK_SECRET:-}
    volumes:
      - ./secrets/github-app.pem:/run/secrets/github-app.pem:ro
```

The key is a **file mount**, never an env value. When the vars are unset the
routes fail closed (`501 Not Configured` for writes; webhook stays `401`).

## 7. CI

The `.github/workflows/ci.yml` `integration-github` job runs this lane **only**
where the `SCF_GITHUB_APP_ID` secret is present (protected context). It writes
the `.pem` at runtime with `add-mask` (no `set -x` around the write) and never
echoes it. Forks / secret-less PRs skip the job entirely; the default `python`
job stays network-free.

## 8. PARKED — live verification

This sandbox has **no** `SCF_GITHUB_*` credentials and no outbound network to
api.github.com, so AC8–AC13 cannot run here (by design). Run, once real creds
exist:

```bash
set -a && source .env.integration && set +a
uv run pytest -m live_github -q          # SDK + API live lanes
```

The hermetic AC1–AC7 and AC14–AC15 run anywhere and are green in the default
suite.
