# GitLab as a code host

A governed run can work on a GitLab project on gitlab.com or a self-managed instance. It clones the project, pushes the run branch, opens one merge request, and reads the latest pipeline on the head commit as the CI gate. Merging still waits for a person at the `pr` gate.

## Token

Create a **project access token** for the one project, under its **Settings > Access tokens** in GitLab; that takes the Maintainer or Owner role. A group access token also works, but SCF still stores one connection per project. On gitlab.com both need Premium or Ultimate; a self-managed GitLab has them on every licence. On a free gitlab.com plan a personal access token with the same scopes works too, but it reaches every project its owner can reach: make it on an account that is only a member of the projects SCF works on.

| Setting | Value |
| --- | --- |
| Role | Developer (pushes branches and opens merge requests; it must be able to push to non-protected branches) |
| Scopes | `api` (merge requests, notes, pipelines) and `write_repository` (clone and push over HTTPS) |
| Expiry | Required by GitLab: at most 365 days by default. SCF does not warn before it expires; [replace it](#replacing-the-token) in time. |

SCF stores the token in the workspace's secret vault, together with the instance URL. It is never written to the repository connection, an API response, a log or the audit record. Git receives it as an HTTP header through environment variables of the git process alone, never in a remote URL, on the command line or in the agent's environment.

Unlike a GitHub App token, a GitLab token cannot be narrowed per step: every step of a run (fetch, push, CI read) uses the same token with the scopes it was created with. Give it only the scopes above.

## Connecting a project

An admin connects a project under **Settings > Repositories**: choose GitLab, then give the path, the token and, for a self-managed GitLab, the server's address. Or through the API:

```bash
curl -fsS -X POST "$SCF_URL/integration/repositories" -H "Authorization: Bearer $ADMIN_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"provider": "gitlab", "path": "group/project", "token": "<token>", "base_url": "https://gitlab.example.com"}'
```

SCF checks the token first: it reads `GET /api/v4/projects/<group>%2F<project>` with it and stores the project's numeric id. If GitLab does not answer with the project, the request is refused with a 422 that says why, and nothing is stored, the token included. The check does not show that the token may push or open a merge request: a token without that role or scope is accepted here and fails the run.

- **gitlab.com**: leave `base_url` out.
- **Self-managed**: `base_url` is the server's address, for example `https://gitlab.example.com` (SCF adds `/api/v4`). It must begin with `https://` and resolve to a public address. For a server on a private network the operator adds its host name to `SCF_OUTBOUND_ALLOWLIST`, on the API and every worker.

SCF checks the address again at every request, git's included, and connects to the address it checked. It follows no redirect. HTTP proxies named by `HTTP_PROXY` or `HTTPS_PROXY` are not used for the API.

A run names its repository by its path alone. So while the same path is also registered on another server, GitHub or GitLab, runs on it are refused until only one of the connections is active.

GitLab.com rate limits are per user. SCF waits for `Retry-After` on a 429 within its usual retry budget, then fails the step with a rate-limit error.

### Replacing the token

Use **Replace token** beside the repository, or `PATCH /integration/repositories/{id}` with `{"token": "<new token>"}`. The new token must read the same project; if it doesn't, the old one stays. In GitLab, make a second token and revoke the old one after this: GitLab's own **Rotate** stops the old token at once.

### Deactivating

A deactivated connection takes no more runs. Its token stays in the vault, as a disconnected board's does, so activating it again (`PATCH` with `{"is_active": true}`) needs no new one. To remove it too, revoke it in GitLab and delete the secret `gitlab-code-host:<connection id>` (`GET /auth/secrets`, then `DELETE /auth/secrets/{id}`).

## CI

The CI gate reads the latest pipeline for the head commit:

| Pipeline | Gate |
| --- | --- |
| `success` | passes |
| `failed`, `canceled`, `skipped` | fails, naming the status |
| none | fails with `ci_no_pipeline` |
| any other (`running`, `pending`, `manual`, ...) | pending: read again when the approval is re-applied |

## Not done yet

- Projects in nested subgroups (`group/subgroup/project`): the path must be `group/project`.
- Merge trains, merge request dependencies and auto-merge.
- GitLab webhooks for merge requests or pipelines: SCF reads CI when the `pr` approval is applied.
- OAuth applications: only access tokens.
- A run started by a label on a **GitHub** issue whose route names a GitLab repository: SCF reads the sender's permission from GitHub, so it does not start. Use a GitLab, Jira or other board, or start the run in SCF.
- The pull request card of a run shows a link and no state, checks or reviews.
- A deployment of a GitLab repository through GitHub Actions or GitHub Deployments; use a webhook provider.
- Runs without the durable engine: they keep their branch and open no merge request.
- The issues of a GitLab project as a knowledge source of its repository: add its [board](../self-hosting/knowledge-sync.md#issues-of-a-gitlab-or-jira-board) instead.
- Bitbucket and Azure DevOps.
