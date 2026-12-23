# SCF works on its own roadmap

SCF can take the open `roadmap` issues of this repository one at a time. A script labels
the next issue, SCF starts a governed run for it, and a person reviews and merges the pull
request. Then the script takes the next issue.

**State: not started.** The script and the comment it reads are built and tested with a
fake GitHub. No roadmap issue has gone through it yet, so there is no report. The report
(`docs/dogfood/report.md`) is written after at least five real issues.

Only the owner starts the queue. An agent never does.

## 1. Set up once

### Run the governed engine

Set `WORKFLOW_ENGINE_BACKEND=temporal` for the API, the worker and the Temporal worker
([Docker Compose](../self-hosting/docker-compose.md)). Only a governed run gets an
attestation. Without one, the queue stops at the first issue.

### Add the policy

The repository has no `.scf/policy.yaml` yet. The owner adds it: see
[the policy](#the-policy) below. SCF reads it from the default branch, so merge it first.

### Connect the repository

1. Install the GitHub App on this repository ([runbook](../runbooks/live-github.md)).
2. Register the repository with `POST /integration/repositories` and the body
   `{"path": "QuintinBotes/swarm-code-factory"}`.
3. Connect its issues as a **GitHub Issues** board and add the webhook
   ([steps](../integrations/byok-and-boards.md#receiving-events-the-webhook-secret)).
   Keep the direction **Issues in, run updates out**: a board that only reads posts no comment.
4. Send every issue of that board to the repository with `POST /integration/routes`:

   ```json
   {
     "pm_connection_id": "<board connection id>",
     "priority": 1000,
     "match": {},
     "targets": [{"repository_connection_id": "<repository id>", "role": "primary"}]
   }
   ```

5. Create the label `scf:run` on GitHub. The script does not create it.

### Configure dispatch

`PATCH /integrations/pm/connections/<board connection id>`:

```json
{
  "dispatch": {
    "enabled": true,
    "label": "scf:run",
    "allowed_senders": ["<your GitHub login>"],
    "min_sender_permission": "write",
    "max_active_runs": 1
  }
}
```

- `allowed_senders` holds the account that `gh` is signed in as on the machine that runs
  the script. Check it with `gh auth status`. That account also needs write permission.
- `max_active_runs: 1` means one run at a time.
- Keep the label `scf:run`. The script uses no other.

## 2. Start the queue

`COMMENT_AUTHOR` is the account whose API token you gave the board connection. SCF
comments as that account. Anyone can comment on a public issue, so the script ignores
every other account. For an App, write its full name, such as `my-app[bot]`.

```bash
scripts/roadmap-loop.sh --scf --dry-run                      # prints the next issue, changes nothing
COMMENT_AUTHOR=<account> scripts/roadmap-loop.sh --scf       # in tmux
```

For each issue the script:

1. Takes the first open `roadmap` issue, in milestone order and then by number. It skips
   the labels `owner-decision`, `needs-credentials` and `blocked`, and issues with an open
   issue on their "Depends on" line.
2. Adds `scf:run` and waits for SCF's comment.
3. Reads the newest SCF comment since the label. It goes on only if the comment has the
   state `awaiting_review` or `closed`, one pull request in this repository, and this line:
   `Attestation: **verified**. Recorded checks: **passed**.`
4. Waits until the pull request is merged, closes the issue and takes the next one.

Anything else stops the queue and labels the issue `blocked`.

Your part, for each issue: approve the spec and the plan in SCF, review the pull request,
approve the `pr` gate in SCF, and merge the pull request on GitHub. Do both of the last two.
Approving the gate ends the run and frees its place. Merging lets the script go on.

| Setting | Default | Meaning |
|---|---|---|
| `POLL_SECONDS` | 120 | Pause before each call while waiting. At least 60. |
| `MAX_WAIT_SECONDS` | 86400 | Longest wait for one issue, your review included. |

"Verified" means that SCF found a stored attestation for the pull request's head commit,
and that its hash and signature were correct when it wrote the comment. "Recorded checks"
is the result inside that signed record. It does not include GitHub's own CI, which has not
finished by then. SCF comments once per state, so commits added later are not covered by the
comment. If the pull request changed after the comment, check it again before you merge:
`scf-verify --run <run id>`.

## 3. Stop the queue

Press Ctrl-C. This stops the script only. A run that has started goes on.

- To cancel the run: `POST /workflow/runs/<run id>/transition` with `{"event": "cancel"}`.
- To hold all work: [pause the factory](../self-hosting/factory-pause.md).

Start the script again when you want to go on. It waits again for an issue that is still
open and labelled `scf:run`. It does not start a second run for it.

## 4. When an issue is blocked

The script prints the reason. SCF's comment on the issue names the run.

| Reason | What to do |
|---|---|
| State `failed` or `cancelled` | Read the run in SCF and fix the cause. Remove **both** `blocked` and `scf:run`, then start the script. A new run starts. |
| State `needs_human_input` | Answer in SCF. When SCF has posted a newer comment, remove `blocked` and start the script. If no newer comment comes (the run was in review before), finish the pull request and close the issue yourself. |
| Not verified, or checks not passed | Do not merge. Check with `scf-verify --run <run id>`, fix the cause, and start again as for `failed`. |
| No merged pull request in time | If the pull request is good, merge it, remove `blocked` and start the script. If there is no comment, no run started or it still waits at a gate. Look at the board's queue, the run, and the audit log for `pm_dispatch_skipped`. |
| Pull request closed without a merge | Decide if the issue is still wanted. Then start again as for `failed`. |

If the policy does not allow the work, leave the issue `blocked`. Do not widen the policy
for one issue. While `blocked` stays on an issue, the script skips it and takes the next.

## The policy

This is a proposal, not a policy in force. The owner checks it and adds it as
`.scf/policy.yaml`. The `commands` have not been tried in SCF's sandbox. The deny list
covers CI definitions, the queue's own configuration and environment files. A deny rule
wins over an allow rule, and a path on neither list is denied.

```yaml
repo_id: github.com/QuintinBotes/swarm-code-factory
name: Swarm Code Factory
purpose: SCF works on its own roadmap issues.
languages: [python, typescript]
commands:
  install: uv sync
  lint: uv run ruff check . && uv run ruff format --check .
  type_check: make typecheck
  test: uv run pytest
write_rules:
  allow: [apps/**, packages/**, tests/**, docs/**, specs/**, benchmarks/**, scripts/**, examples/**, CHANGELOG.md, README.md]
  deny: [.github/**, Makefile, infra/**, .scf/**, .orbit/**, scripts/roadmap-loop.sh, .env*, secrets/**, "*.pem", "*.key"]
review_rules:
  approval_required_for_merge: true
  min_approvals: 1
deploy_rules:
  allow_agent_deploy: false
allowed_actions: [read_repo, write_code, run_tests, open_pr, read_knowledge]
restricted_actions: [deploy_prod, delete_files, push_to_main, modify_access_controls]
```

Put these tests beside it, as `.scf/policy.tests.yaml`:

```yaml
cases:
  - name: a CI workflow cannot be written
    tool_call: { tool: write_file, path: .github/workflows/ci.yml }
    expect_effect: deny
  - name: the Makefile that CI runs cannot be written
    tool_call: { tool: write_file, path: Makefile }
    expect_effect: deny
  - name: the policy cannot be written
    tool_call: { tool: write_file, path: .scf/policy.yaml }
    expect_effect: deny
  - name: the Orbit configuration cannot be written
    tool_call: { tool: write_file, path: .orbit/config.yaml }
    expect_effect: deny
  - name: the queue script cannot be written
    tool_call: { tool: write_file, path: scripts/roadmap-loop.sh }
    expect_effect: deny
  - name: an environment file cannot be written
    tool_call: { tool: write_file, path: .env }
    expect_effect: deny
  - name: an environment file in a folder cannot be written
    tool_call: { tool: write_file, path: deploy/.env.dev }
    expect_effect: deny
  - name: source code can be written
    tool_call: { tool: write_file, path: apps/worker/scf_worker/example.py }
    expect_effect: allow
```

### The test run

This is the output of both files above. `tests/test_dogfood_docs.py` runs them again and
fails if the output changes.

```console
$ uv run scf-cli policy test .
policy tests: 8/8 passed
$ for path in .github/workflows/ci.yml .scf/policy.yaml .orbit/config.yaml scripts/roadmap-loop.sh .env deploy/.env.dev; do
>   uv run scf-cli policy simulate . --action write_file --path "$path"
> done
action=write_file effect=deny severity=critical
  reason: path '.github/workflows/ci.yml' matches a write_rules.deny pattern
action=write_file effect=deny severity=critical
  reason: path '.scf/policy.yaml' matches a write_rules.deny pattern
action=write_file effect=deny severity=critical
  reason: path '.orbit/config.yaml' matches a write_rules.deny pattern
action=write_file effect=deny severity=critical
  reason: path 'scripts/roadmap-loop.sh' matches a write_rules.deny pattern
action=write_file effect=deny severity=critical
  reason: path '.env' matches a write_rules.deny pattern
action=write_file effect=deny severity=critical
  reason: path 'deploy/.env.dev' matches a write_rules.deny pattern
```

When the owner adds the policy, run the same commands on the real file and replace this
section with that output.
