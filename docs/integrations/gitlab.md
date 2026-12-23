# GitLab as a code host

A governed run can work on a GitLab project on gitlab.com or a self-managed instance. It clones the project, pushes the run branch, opens one merge request, and reads the latest pipeline on the head commit as the CI gate. Merging still waits for a person at the `pr` gate.

## Token

Create a **project access token** for the one project. A group access token also works, but SCF still stores one connection per project. On gitlab.com, group tokens need Premium or Ultimate.

| Setting | Value |
| --- | --- |
| Role | Developer (pushes branches and opens merge requests; it must be able to push to non-protected branches) |
| Scopes | `api` (merge requests, notes, pipelines) and `write_repository` (clone and push over HTTPS) |
| Expiry | Required by GitLab: at most 365 days by default. SCF does not warn before it expires. |

SCF stores the token in the workspace's secret vault, together with the instance URL. It is never written to a database column or an API response. Git receives it as an HTTP header through environment variables of the git process alone, never in a remote URL, on the command line or in the agent's environment.

Unlike a GitHub App token, a GitLab token cannot be narrowed per step: every step of a run (fetch, push, CI read) uses the same token with the scopes it was created with. Give it only the scopes above.

## Connecting a project

No route or screen connects a GitLab project yet: `POST /integration/repositories` refuses `gitlab`. The code for it is `connect_gitlab` in `scf_api.services.gitlab_repositories`. It checks the token first: SCF reads `GET /api/v4/projects/<group>%2F<project>` with it and stores the project's numeric id. A token that cannot read the project (401, 403 or 404) is refused with 422 and nothing is stored.

- **gitlab.com**: the default base URL, `https://gitlab.com`.
- **Self-managed**: give the instance's base URL, for example `https://gitlab.example.com` (SCF adds `/api/v4`). It must be `https` and resolve to a public address.

GitLab.com rate limits are per user. SCF waits for `Retry-After` on a 429 within its usual retry budget, then fails the step with a rate-limit error.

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
- Rotating a connection's token in place.
- Bitbucket and Azure DevOps.
