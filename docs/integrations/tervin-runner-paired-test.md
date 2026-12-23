# Paired test: tervin as SCF's local runner

A person runs this on one Mac with the two real programs (#264). It shows that a run parked in SCF is leased
and executed by tervin through the [runner protocol](../architecture/runner-protocol.md), that its events
arrive in SCF marked as the runner's, and that SCF checks, reviews and attests the change and delivers it as a
pull request.

**Status:** this test has not been run. The record is pending, and needs a person with a Mac and a tervin v3
build that has its side of the runner protocol. A scripted client does not count as tervin.

## Rules for the tester

- Write down what you see, not what this page expects. A difference is a finding: mark the step failed,
  file an issue with the `roadmap` label and link it in the record.
- Describe tervin only by what you do and see in it.
- Keep tokens, account identifiers, home directory paths and personal names out of the record and its
  screenshots. Write your role, not your name.

## Prerequisites

- macOS; note the exact version.
- A build of tervin's v3 line that has its side of the runner protocol; note the exact build.
- A container runtime with Docker Compose.
- A checkout of SCF; note the commit.
- `curl` and `jq`.
- A disposable test repository on GitHub that you may push to, with a GitHub App installed on it, set up as
  steps 1 and 2 of [the GitHub runbook](../runbooks/live-github.md) say. Its `main` branch holds
  `.scf/policy.yaml` with a check that passes:

  ```yaml
  repo_id: paired-test
  tests_command: "sh"
  commands:
    tests: "test -s README.md"
  ```
- Model access for tervin, which executes the run.
- An API key of each of two model providers for SCF. One is of the family whose model tervin uses, and is set as
  SCF's own provider although SCF never calls it for this change. The other reviews and attacks the change.

This test uses the development stack with its Temporal profile. The single-user profile that #264 names has no
workflow engine, so it refuses every run that changes a repository. Say in the record which stack you used.

Run every command in one terminal, from the checkout. Stay in it: later steps use the variables that
earlier ones set.

## Steps

### 1. Start the stack with the runner switch on

Create `deploy/docker-compose.dev.local.yml`, which is not committed. If you already have one, add to it:

```yaml
services:
  api:
    environment:
      SCF_RUNNER_PROTOCOL_ENABLED: "true"
  worker:
    environment:
      SCF_RUNNER_PROTOCOL_ENABLED: "true"
```

```bash
export COMPOSE_PROFILES=temporal WORKFLOW_ENGINE_BACKEND=temporal
export SCF_GITHUB_APP_ID=... SCF_GITHUB_INSTALLATION_ID=...
export SCF_MODEL_PROVIDER=... SCF_MODEL_NAME=...   # the family tervin uses
read -rs ANTHROPIC_API_KEY; export ANTHROPIC_API_KEY   # paste each key; nothing is shown
read -rs OPENAI_API_KEY; export OPENAI_API_KEY
make dev
export SCF_URL=http://localhost:8000
curl -fsS "$SCF_URL/health"
```

**Expected:** the stack is healthy, and `make dev` prints an admin key.

### 2. Sign in and allow runners

```bash
read -rs ADMIN_KEY   # paste the admin key; nothing is shown
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/auth/me" | jq .role
```

**Expected:** `"admin"`.

Let yourself decide what you requested, choose the model that reviews and the one that attacks the change, and
connect the repository:

```bash
REPO=...             # owner/name of the test repository
REVIEW_MODEL=...     # a model of the other provider
admin() { curl -fsS -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' "$@"; }
admin -X PUT "$SCF_URL/approvals/settings" -d '{"requester_may_decide": true}'
for role in reviewer adversary; do
  admin -X PUT "$SCF_URL/ao/role-config/$role" -d "{\"model_or_tier\": \"$REVIEW_MODEL\", \"effort\": \"medium\"}"
done
admin -X POST "$SCF_URL/integration/repositories" -d "{\"path\": \"$REPO\"}" | jq .
```

**Expected:** each command succeeds.

A development stack allows runners as soon as the switch is on. Elsewhere, an administrator who is signed in
as a person must first turn on the workspace's
[opt-in](../architecture/runner-protocol.md#the-switch-and-the-opt-in).

### 3. Create the two tokens

One registers a runner and starts runs. The other decides approvals, which no token that starts runs may do.

```bash
mint() { admin -X POST "$SCF_URL/auth/personal-tokens" -d "$1" | jq -r .token; }
export SCF_TOKEN="$(mint '{"name": "paired test runner", "surface": "tervin", "start_runs": true, "register_runners": true, "expires_in_days": 1}')"
SCF_DECIDE_TOKEN="$(mint '{"name": "paired test decide", "surface": "cli", "decide": true, "expires_in_days": 1}')"
[ -n "$SCF_TOKEN" ] && [ -n "$SCF_DECIDE_TOKEN" ] && echo set
```

**Expected:** `set`, and no token on the screen.

### 4. Register tervin as a runner

In tervin, connect to `http://localhost:8000` as a runner, with the token in `SCF_TOKEN`.

**Expected:** tervin shows that it is registered. SCF recorded it:

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/audit/export" > audit.ndjson
grep external_runner.registered audit.ndjson | jq -c '[.action, .actor_type, .details]'
```

### 5. Start a governed run for the runner

A run that changes a repository belongs to a board task and starts with a person's approval of its spec and plan:

```bash
start() {
  TASK_ID="$(admin -X POST "$SCF_URL/board/tasks" -d "{\"title\": \"$1\"}" | jq -r .id)"
  STARTED="$(curl -fsS -X POST "$SCF_URL/agent/runs" -H "Authorization: Bearer $SCF_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"objective\": \"$1\", \"task_id\": \"$TASK_ID\", \"execution_target\": \"external_runner\", \"repo_targets\": [{\"repo\": \"$REPO\", \"base_branch\": \"main\"}]}")"
  RUN_ID="$(jq -r .run_id <<<"$STARTED")"; WORKFLOW_ID="$(jq -r .workflow_run_id <<<"$STARTED")"
}
pending() { admin "$SCF_URL/approvals?status=pending" | jq -c '.[] | [.id, .gate_type, .title]'; }
approve() {   # approve <gate type>
  ID="$(admin "$SCF_URL/approvals?status=pending&gate_type=$1" | jq -r '.[0].id')"
  curl -fsS -X POST "$SCF_URL/approvals/$ID/decision" -H "Authorization: Bearer $SCF_DECIDE_TOKEN" \
    -H 'Content-Type: application/json' -d '{"decision": "approve"}' | jq -c .
}
run() { curl -fsS -H "Authorization: Bearer $SCF_TOKEN" "$SCF_URL/agent/runs/$1" | jq "$2"; }
start 'Add a file NOTES.md with one sentence about this repository.'
pending
```

**Expected:** after a few seconds `pending` shows a `spec` approval, and tervin has nothing to lease yet. Then:

```bash
approve spec
pending          # repeat until it shows the plan
approve plan
run "$RUN_ID" .status
```

**Expected:** `"pending"`, or `"running"` if tervin has already leased the run.

### 6. Watch tervin lease and execute it

In tervin, accept the run if it asks. While it executes, follow the run's events in SCF:

```bash
events() {
  curl -fsS -N -H "Authorization: Bearer $SCF_TOKEN" "$SCF_URL/agent/runs/$1/events" \
    | sed -n 's/^data: //p' | jq -c '[.seq, .type, .enforcement, .enforceable, .observed_by, .payload.gated_by]'
}
events "$RUN_ID"
```

**Expected:** tervin shows the run as its own, and events arrive while it executes. Every event tervin reported
names `runner:<id>` as its observer, is `observed` and is never enforceable. Only SCF's own events, such as the
end of the run, name another observer.

### 7. A second runner cannot lease it

While tervin still holds the run, register a second runner and ask for the same run:

```bash
SECOND="$(curl -fsS -X POST "$SCF_URL/runner/registrations" -H "Authorization: Bearer $SCF_TOKEN" \
  -H 'Content-Type: application/json' -d '{"name": "second"}' | jq -r .id)"
curl -sS -o /dev/null -w '%{http_code}\n' -X POST "$SCF_URL/runner/leases" \
  -H "Authorization: Bearer $SCF_TOKEN" -H 'Content-Type: application/json' \
  -d "{\"runner_id\": \"$SECOND\", \"run_id\": \"$RUN_ID\"}"
```

**Expected:** `409`, and tervin goes on with the run.

### 8. See the result and the pull request

When tervin reports that it is done:

```bash
run "$RUN_ID" '{status, error, executed_by: .artifacts.executed_by, model: .artifacts.runner_reported.model}'
pending          # repeat until it shows a pr approval
```

**Expected:** the status is `succeeded`, `executed_by` names the runner and `model` is the one tervin says it used.
SCF's checks, reviewer and adversary then take some minutes. After them one `pr` approval waits for a person other
than you, as your runner made the change: `approve pr` answers `403` and says so, and a second person who may
approve decides it from their own account, or it stays waiting. Meanwhile
GitHub shows one pull request with tervin's change, whose text says that an external runner made it. If tervin
names no model, or one of the reviewer's family, the run stops for a person instead: record that as a finding.

### 9. Read the attestation

```bash
docker compose -f deploy/docker-compose.dev.yml exec api scf-verify --run "$WORKFLOW_ID"
```

**Expected:** the command passes, and prints `execution: external, by runner:<id>` and tervin's reported values as
not verified.

### 10. Close tervin after the lease

Start another run, approve its spec and plan, wait until tervin has leased it, and quit tervin:

```bash
start 'Add a file SECOND.md with ten sections about this repository.'
pending          # then: approve spec, and when the plan shows, approve plan
run "$RUN_ID" .status      # until it says "running"; then quit tervin
```

Wait six minutes: a lease lasts five without a renewal.

```bash
run "$RUN_ID" '{status, error, stop_reason, stop_detail}'
```

**Expected:** the status is `failed`, `stop_detail` is "runner lease expired", and no pull request was opened.
The workflow stops and asks for a person. Starting tervin again does not resume the run.

### 11. Stop

```bash
unset ADMIN_KEY SCF_TOKEN SCF_DECIDE_TOKEN ANTHROPIC_API_KEY OPENAI_API_KEY; rm -f audit.ndjson
make dev-down
```

Remove the switch from `deploy/docker-compose.dev.local.yml`, and close the pull request and delete its branch
on GitHub.

**Expected:** the containers are gone. The data stays in the volumes.

## The record

Write it only for a test that was run, as `docs/integrations/test-records/<date>-tervin-runner-paired-test.md`:

- the date, the SCF commit, the tervin build, the macOS version and the tester's role;
- one row per step: pass, fail or not run, what was seen, and the evidence;
- the event list of step 6, the answers of steps 7 to 10, with identifiers cut short;
- a link to the issue of every failed step.

Then state in [the runner protocol](../architecture/runner-protocol.md) which of its open points the test
covered, and the result.
