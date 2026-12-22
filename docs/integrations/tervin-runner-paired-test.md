# Paired test: tervin as SCF's local runner

A person runs this on one Mac with the two real programs (#264). It shows that a run parked in SCF is leased
and executed by tervin through the [runner protocol](../architecture/runner-protocol.md), that its events
arrive in SCF marked as the runner's, and that SCF delivers the change as a pull request.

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
  steps 1 and 2 of [the GitHub runbook](../runbooks/live-github.md) say.
- Model access for tervin, which executes the run. SCF also refuses to start a run without a model provider of
  its own, though it never calls it here. The offline scripted model (`SCF_ALLOW_SCRIPTED_AGENT=1`) is enough
  for SCF's side; it says nothing about the change, which tervin's model makes.

This test uses the development stack. The single-user profile runs as production, where a run that changes a
repository must be governed by a workflow, and such a run cannot reach a runner yet.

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
export SCF_GITHUB_APP_ID=... SCF_GITHUB_INSTALLATION_ID=... SCF_ALLOW_SCRIPTED_AGENT=1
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

A development stack allows runners as soon as the switch is on. Elsewhere, an administrator who is signed in
as a person must first turn on the workspace's
[opt-in](../architecture/runner-protocol.md#the-switch-and-the-opt-in).

### 3. Create a token that registers a runner

```bash
export SCF_TOKEN="$(curl -fsS -X POST "$SCF_URL/auth/personal-tokens" -H "Authorization: Bearer $ADMIN_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"name": "paired test runner", "surface": "tervin", "start_runs": true, "register_runners": true, "expires_in_days": 1}' \
  | jq -r .token)"
[ -n "$SCF_TOKEN" ] && echo set
```

**Expected:** `set`, and no token on the screen.

### 4. Register tervin as a runner

In tervin, connect to `http://localhost:8000` as a runner, with this token.

**Expected:** tervin shows that it is registered. SCF recorded it:

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/audit/export" > audit.ndjson
grep external_runner.registered audit.ndjson | jq -c '[.action, .actor_type, .details]'
```

### 5. Start a run for the runner

```bash
REPO=...   # owner/name of the test repository
start() {
  curl -fsS -X POST "$SCF_URL/agent/runs" -H "Authorization: Bearer $SCF_TOKEN" \
    -H 'Content-Type: application/json' \
    -d "{\"objective\": \"$1\", \"execution_target\": \"external_runner\", \"repo_targets\": [{\"repo\": \"$REPO\", \"base_branch\": \"main\"}]}" \
    | jq -r .run_id
}
run() { curl -fsS -H "Authorization: Bearer $SCF_TOKEN" "$SCF_URL/agent/runs/$1" | jq "$2"; }
RUN_ID="$(start 'Add a file NOTES.md with one sentence about this repository.')"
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
run "$RUN_ID" '{status, error, executed_by: .artifacts.executed_by, pull_request: .artifacts.pull_request, gates: [.artifacts.diff_gates.checks[]? | {id, passed}]}'
```

**Expected:** the status is `succeeded`, `executed_by` names the runner, every gate passed and the pull request
is `opened`. On GitHub, the pull request holds tervin's change, and its text says that an external runner made
it. SCF holds a pending `pr` approval for a person:

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/approvals?status=pending&agent_run_id=$RUN_ID" | jq -c '.[] | [.gate_type, .title]'
```

### 9. Read the attestation

**This step cannot be run yet.** SCF signs an attestation only for a run that a workflow governs, and such a
run cannot reach a runner. Record the step as not run. Check only that SCF does not claim one:

```bash
run "$RUN_ID" .artifacts.governance
```

**Expected:** `"none"`. When governed runs reach a runner, `scf-verify --run <id>` must pass and say that the
execution was external.

### 10. Close tervin after the lease

Start another run, wait until tervin has leased it, and quit tervin:

```bash
RUN_ID="$(start 'Add a file SECOND.md with ten sections about this repository.')"
run "$RUN_ID" .status      # until it says "running"; then quit tervin
```

Wait six minutes: a lease lasts five without a renewal.

```bash
run "$RUN_ID" '{status, error, stop_reason, stop_detail}'
```

**Expected:** the status is `failed`, `stop_detail` is "runner lease expired", and no pull request was opened.
Starting tervin again does not resume the run.

### 11. Stop

```bash
unset ADMIN_KEY SCF_TOKEN; rm -f audit.ndjson
make dev-down
```

Remove the switch from `deploy/docker-compose.dev.local.yml`, and close the pull request and delete its branch
on GitHub.

**Expected:** the containers are gone. The data stays in the volumes.

## The record

Write it only for a test that was run, as `docs/integrations/test-records/<date>-tervin-runner-paired-test.md`:

- the date, the SCF commit, the tervin build, the macOS version and the tester's role;
- one row per step: pass, fail or not run, what was seen, and the evidence;
- the event list of step 6, the answers of steps 7, 8 and 10, with identifiers cut short;
- a link to the issue of every failed step.

Then state in [the runner protocol](../architecture/runner-protocol.md) which of its open points the test
covered, and the result.
