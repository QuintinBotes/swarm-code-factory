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

Only an admin sees how an environment deploys: everyone else is shown the provider's name.
Outside development, the repository must be one that is connected to the workspace.

## Providers

| `provider` | Starts a deploy by | Options |
|---|---|---|
| `github_actions` | running a workflow of the repository | `workflow_file` (`deploy.yml`), `ref` (a branch or tag; the default branch), `inputs` |
| `github_deployments` | creating a GitHub deployment | `environment`, `payload` |
| `webhook` | calling your URL | `url`, `status_url`, `method`, `headers`, `secret_name`, `secret_header`, `can_restore` |

The GitHub providers use the workspace's own GitHub App. It needs **Actions: write** for
`github_actions` and **Deployments: write** for `github_deployments`. An App that
`scf-cli github create-app` made before it asked for these lacks them: add them in the App's
settings on GitHub and accept them for the installation. A workflow must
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
`X-Scf-Signature` header (and, until 0.2.0, under its earlier name `X-Forge-Signature`), or
in `secret_header` alone. `headers` are for everything else: a name that suggests a
credential (`Authorization`, `Cookie`, or one with `token`, `secret`, `key` or `password`
in it) is refused, and its value is masked when a pipeline is read.

Set `can_restore` when the webhook deploys whichever commit it is sent. SCF can then put
the previous version back when a canary is aborted; otherwise a person has to.

A webhook or health check on a private network also needs its host name in
[`SCF_OUTBOUND_ALLOWLIST`](../self-hosting/security.md), on the API and on the worker.

## What the gate reads

Every deployment but a rollback passes the same gate, whether the API or the worker starts
it, and passes it again when a person has approved it. Whatever the gate needs and cannot
read refuses the deployment, and a policy that cannot be read refuses a change to the
pipeline too.

| Check | Refuses unless |
|---|---|
| `policy_allows` (always) | the pipeline is enabled, the repository's `.scf/policy.yaml` (or, until 0.2.0, `.forge/policy.yaml`) can be read, its `deploy_rules` declare the environment or declare none, and the commit is on the repository's default branch |
| `ci_green` (the default) | the commit, given by its full hash, has check runs, and every one completed and passed |
| `spec_validated` | the merge gate recorded that the change met its spec, on this commit or on the pull request merged as it; a change with no spec has no such record |
| `security_clean` | never yet: SCF does not count a commit's security findings, so leave it out of `required_checks` |

The policy is the one on the repository's default branch, and it adds to what the pipeline
asks for:

- An environment in `restricted_environments` needs a person's approval.
- A deployment an agent starts needs one too, unless `allow_agent_deploy` is true. Who
  starts a deployment is read from the credential: an agent's token is an agent, an API
  key bound to no person is an automation, and everyone else is a person. A request may
  still ask for the agent's rules with `"trigger": "agent"`.
- Only a merged commit deploys. After a squash merge that is the new commit on the default
  branch, not the pull request's own. An older merged commit still deploys.
- `risk_rules` in `enforcing` mode refuse a commit whose full hash cannot be found.

A repository without a policy file has no rules: any environment may be deployed to with the
approvals its pipeline asks for, and what an agent starts needs one. A session, or an API
key bound to a person who may decide approvals, gives an approval. When the environment's
`gate_config` lists `approver_user_ids` or `approver_team_ids`, only those people and the
members of those teams do.

A rollback starts at once, also of a disabled pipeline, and returns to what was deployed
before, whichever branch that was on. With `rollback_requires_approval` in
the environment's `gate_config` it waits for an approval first, and so does one that SCF
starts itself.

SCF reads both as the workspace's own GitHub App, which needs **Contents: read** for the
policy and the branch, and **Checks: read** for CI. Older commit statuses are not check runs and do not
count. A workflow that deploys is a check run of the commit it runs on, so a failed one
also holds that commit back until it is run again and passes.

In development, a workspace with no GitHub App deploys without a policy; `ci_green` still
refuses.

## Deploy merged changes

With `"auto_promote_on_merge": true` in an environment's `gate_config` (off by default), SCF
deploys each change of its own that merges to the repository's default branch. It starts with
the first environment, once the commit's CI is done, and goes on to the next as long as each
opts in and the last deployment succeeded. Only the newest merge is promoted, and not one
from before the pipeline was last saved. Once a person deploys or rolls back on the
pipeline, or the change is reverted, the rest is left to people.

Each deployment passes the gate, so by default it waits for an approval. To deploy `minimal`
or `low` risk changes without one, a person gives a standing authorisation per environment
and risk class:

```bash
curl -X POST "$SCF_URL/approvals" -H "Authorization: Bearer $KEY" \
  -H "Content-Type: application/json" -d '{
    "gate_type": "deploy", "subject_type": "auto_deploy",
    "title": "Deploy low-risk changes of your-org/your-app to staging",
    "gate_payload": {"repository": "your-org/your-app", "environment": "staging", "risk_class": "low"}
  }'
```

It stands once a person approves it in the inbox, until a newer one for the same is
rejected. Such a deployment is a canary, and the audit log keeps its authorisation, its risk
classification and the canary's verdict. A merged change still waits for a person when:

- its class is `high` or `critical`, its diff could not be read, or someone else added
  commits to its pull request;
- the environment is restricted, has no health check, or sets `min_approvals` above 1;
- the environment names its approvers, and whoever gave the authorisation is not in
  `approver_user_ids`;
- the factory is [paused](../self-hosting/factory-pause.md) or stopped.

## Health checks

| `kind` | Passes when |
|---|---|
| `http` | `url` answers `expect_status` (200) |
| `command` | `command` exits 0, in the worker's sandbox with the sandbox's own network rules |

A check is tried `retries` times (3), `interval_s` seconds apart (10), for at most
`timeout_s` seconds each time (60).

The worker looks every 30 seconds at each deployment that waits for its deploy, its health
check or its rollback.
