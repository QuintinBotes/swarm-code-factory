# deploy/secrets/ — operator-provided secret material (never committed)

This directory holds **env-only** secret files an operator provides at deploy
time. Everything under `deploy/secrets/` is gitignored (see the repo `.gitignore`
`deploy/secrets/` line + the global `*.pem` / `*.key` rules) — no file here is
ever staged or committed. This README is the only tracked file.

## Expected files

| File | Used by | Notes |
|---|---|---|
| `bridge-token` | The local CLI bridge (`make cli-bridge`) and `scripts/dev.sh` | The shared token both sides of the local CLI bridge read. Created on first use with mode 600; an exported `SCF_CLI_BRIDGE_TOKEN` overrides it. See `docs/self-hosting/local-cli-provider.md`. |
| `github-app.pem` | HARD-01 GitHub App auth | The GitHub App private key. Read at call time to sign the App JWT; the **value** is never an env var, never logged, never persisted to the DB or an audit row. Mounted read-only into `api` + `worker` at `/run/secrets/github-app.pem`. |
| `github-webhook-secret` | Nothing reads it yet | The App's webhook secret, written by `scf-cli github create-app`. Set it as `SCF_GITHUB_WEBHOOK_SECRET` when you turn the App's webhook on. |
| `alertmanager/external.yml` and the secret files it names | Alertmanager (`observability` profile) | The receiver outside SCF that gets every alert. See `docs/self-hosting/observability.md`. |
| `alertmanager/webhook-url`, `alertmanager/webhook-secret` | Alertmanager (`observability` profile) | Optional: SCF's own alert webhook and its secret, to open incidents too. |

## Placing the GitHub App key

```bash
cp ~/Downloads/your-app.*.private-key.pem deploy/secrets/github-app.pem
chmod 600 deploy/secrets/github-app.pem
```

Then set the matching env (see `.env.integration.example` and
`docs/runbooks/live-github.md`):

```
SCF_GITHUB_APP_ID=...
SCF_GITHUB_INSTALLATION_ID=...
SCF_GITHUB_APP_PRIVATE_KEY_PATH=deploy/secrets/github-app.pem
SCF_GITHUB_WEBHOOK_SECRET=...
```

When these are unset the integration routes fail **closed** (writes → `501 Not
Configured`; the webhook route stays `401`), never a silent no-auth client.
