# Deploy providers and health checks

Each environment of a project's pipeline names what deploys to it (`provider_config`)
and what decides that the deploy worked (`health_check`). Outside development
(`SCF_ENVIRONMENT=development`) an environment needs both: without a provider its
deployments are refused with `deploy_provider_not_configured`, and without a health check
with `health_check_not_configured`.

`PUT /projects/{project_id}/pipeline`:

```json
{
  "repo_id": "your-org/your-app",
  "environments": [
    {
      "name": "production",
      "rank": 0,
      "provider_config": {
        "provider": "webhook",
        "url": "https://deploy.example.com/deploys",
        "status_url": "https://deploy.example.com/deploys/{id}",
        "secret_name": "deploy_webhook",
        "can_restore": true
      },
      "health_check": {"kind": "http", "url": "https://app.example.com/health"}
    }
  ]
}
```

## Providers

| `provider` | Starts a deploy by | Options |
|---|---|---|
| `github_actions` | running a workflow of the repository | `workflow_file` (`deploy.yml`), `ref` (a branch or tag; the default branch), `inputs` |
| `github_deployments` | creating a GitHub deployment | `environment`, `payload` |
| `webhook` | calling your URL | `url`, `status_url`, `method`, `headers`, `secret_name`, `secret_header`, `can_restore` |

The GitHub providers use the workspace's own GitHub App. It needs **Actions: write** for
`github_actions` and **Deployments: write** for `github_deployments`. A workflow must
declare the inputs `environment` and `commit_sha`, which every run is given, and deploy
that commit.

### The webhook

SCF sends `POST url` with the `deployment_id`, `repo_id`, `environment`, `commit_sha` and
`artifact_ref`. Answer with `{"id": "..."}`, or with nothing to be asked about the
`deployment_id`. SCF then reads `GET status_url`, with the id in place of `{id}`, until the
answer's `state` is `success`, `failure` or `error` (`pending` or `in_progress` before
that; a `description` is shown as the reason). A deploy with no result after the
environment's `deploy_timeout_s` (30 minutes) fails.

To send a secret, store it in the workspace vault (`POST /auth/secrets`) under a name that
starts with `deploy_`, and give that name as `secret_name`. Both requests carry it in the
`X-Forge-Signature` header, or in `secret_header`.

Set `can_restore` when the webhook deploys whichever commit it is sent. SCF can then put
the previous version back when a canary is aborted; otherwise a person has to.

A webhook or health check on a private network also needs its host name in
[`SCF_OUTBOUND_ALLOWLIST`](../self-hosting/security.md), on the API and on the worker.

## Health checks

| `kind` | Passes when |
|---|---|
| `http` | `url` answers `expect_status` (200) |
| `command` | `command` exits 0, in the worker's sandbox with the sandbox's own network rules |

A check is tried `retries` times (3), `interval_s` seconds apart (10), for at most
`timeout_s` seconds each time (60).

The worker looks every 30 seconds at each deployment that waits for its deploy, its health
check or its rollback.
