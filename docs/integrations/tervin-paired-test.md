# Paired test: an SCF run watched and approved in tervin

A person runs this on one Mac with the two real programs (#209). It shows that a run started from tervin
through [`scf-cli acp`](acp.md) is visible there as it progresses, and that an approval decided in tervin
is recorded in SCF as decided there.

**Status:** this test has not been run. The record is pending, and needs a person with a Mac and a tervin
v3 build.

## Rules for the tester

- Write down what you see, not what this page expects. A difference is a finding: mark the step failed,
  file an issue with the `roadmap` label and link it in the record.
- Describe tervin only by what you do and see in it.
- Keep tokens, account identifiers, home directory paths and personal names out of the record and its
  screenshots. Write your role, not your name.

## Prerequisites

- macOS; note the exact version.
- A build of tervin's v3 line; note the exact build.
- A container runtime with Docker Compose.
- A checkout of SCF; note the commit. Install the CLI from it with `uv sync --all-packages`, and use a
  terminal where `scf-cli` and `scf-verify` are on the `PATH` (`source .venv/bin/activate`).
- `curl` and `jq`.
- A model credential. The offline scripted model cannot stand in for it: the single-user profile runs as
  production and does not allow that model, and its answers are too short for steps 7 and 11.

Run every command in one terminal, from the checkout. Stay in it: later steps use the variables that
earlier ones set.

## Steps

### 1. Start the profile

Create the secrets file, with the model settings, as
[the single-user page](../self-hosting/single-user.md#before-the-first-start-the-secrets-file) says. Then:

```bash
docker compose -f deploy/docker-compose.single-user.yml --env-file deploy/.env.single-user up -d --build --wait api worker
curl -fsS http://127.0.0.1:8100/health
```

**Expected:** both commands succeed.

### 2. Create the first admin

```bash
docker compose -p scf-single-user exec -e SCF_SEED_ADMIN_KEY=1 api python -m scf_api.scripts.seed
read -rs ADMIN_KEY   # paste the key it printed; nothing is shown
export SCF_URL=http://127.0.0.1:8100
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/auth/me" | jq .role
```

**Expected:** the key is printed once, and the last command shows `"admin"`.

You are the only person here, so let yourself decide what you requested:

```bash
curl -fsS -X PUT "$SCF_URL/approvals/settings" -H "Authorization: Bearer $ADMIN_KEY" \
  -H 'Content-Type: application/json' -d '{"requester_may_decide": true}'
```

**Expected:** the answer shows `"requester_may_decide":true`.

### 3. Create the two tokens

One starts runs and the other decides approvals, because no SCF token may do both.

```bash
mint() {
  curl -fsS -X POST "$SCF_URL/auth/personal-tokens" -H "Authorization: Bearer $ADMIN_KEY" \
    -H 'Content-Type: application/json' -d "$1" | jq -r .token
}
export SCF_TOKEN="$(mint '{"name": "paired test run", "surface": "tervin", "start_runs": true, "expires_in_days": 1}')"
export SCF_DECIDE_TOKEN="$(mint '{"name": "paired test decide", "surface": "tervin", "decide": true, "expires_in_days": 1}')"
[ -n "$SCF_TOKEN" ] && [ -n "$SCF_DECIDE_TOKEN" ] && echo set
```

**Expected:** `set`, and no token on the screen.

### 4. Add SCF to tervin

Start tervin so that it has this terminal's environment. In tervin, add an ACP agent with this command:

```bash
scf-cli acp --decide-token-env SCF_DECIDE_TOKEN
```

**Expected:** tervin lists the agent and reports no error.

### 5. Send a prompt

In tervin, open a session with the agent and send:

> In five sentences, say what a changelog is for.

**Expected:** tervin accepts the prompt and shows that the agent is working.

### 6. Watch the run

Watch the session until the turn ends. Then read what SCF recorded:

```bash
events() {
  curl -fsS -H "Authorization: Bearer $SCF_TOKEN" --max-time 20 "$SCF_URL/agent/runs/$1/events" \
    | sed -n 's/^data: //p' | jq -c '[.seq, .type, .enforcement, .observed_by]'
}
latest() { curl -fsS -H "Authorization: Bearer $SCF_TOKEN" "$SCF_URL/agent/runs?limit=1" | jq -r '.[0].id'; }
events "$(latest)"
```

**Expected:** the events appeared in tervin one by one, in the order of this list. At least one is `gated`
(the start of the run) and at least one is `observed` (the agent's message), and tervin shows which is which.

### 7. Open an approval for a run

An SCF run does not stop for an approval by itself, so open one for it. Have this command ready:

```bash
RUN_ID="$(latest)"; APPROVAL_ID="$(curl -fsS -X POST "$SCF_URL/approvals" \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' \
  -d "{\"gate_type\": \"plan\", \"subject_type\": \"agent_run\", \"subject_id\": \"$RUN_ID\", \"agent_run_id\": \"$RUN_ID\", \"title\": \"Paired test\"}" | jq -r .id)"
```

Send a prompt that takes a while, and run the command as soon as the agent is working:

> Write a long, detailed guide to keeping a changelog, in twenty sections.

**Expected:** within a few seconds tervin asks you to decide an approval titled "Paired test".

### 8. Decide it in tervin

Approve it in tervin before the turn ends; the question goes away with the turn. If the run was faster, repeat
step 7. Then:

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/approvals/$APPROVAL_ID" | jq .status
```

**Expected:** the session says that SCF recorded the decision, and the command shows `"approved"`.

### 9. Check the audit entry and the chain

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/observability/audit?category=approval&run_id=$RUN_ID" \
  | jq -c '.[] | [.action, .status, .actor, .metadata.surface, .entry_hash]'
```

**Expected:** the entry `plan` with status `approved` names a person (`user:...`) and the surface `tervin`.

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" "$SCF_URL/audit/export" > audit.ndjson
scf-verify --audit-export audit.ndjson
```

**Expected:** `CHAIN INTACT`. This checks the workspace's audit export, which does not hold the approval entry:
approval decisions are kept in a second chain, and no command verifies that one yet. Say so in the record.

### 10. A denied tool call

**This step cannot be run yet.** `scf-cli acp` starts a run without a repository, and SCF gives such a run no
tools, so the model has no call for the policy to deny. Record the step as not run. When a session can name a
repository, send a prompt that asks for an action the repository's policy denies.

**Expected, then:** tervin shows the call as denied by SCF, with the reason, and never asks you to permit it.

### 11. Close tervin during a run

Send step 7's prompt again and quit tervin while the agent is working. Then:

```bash
RUN_ID="$(latest)"
scf-cli runs "$RUN_ID"    # repeat until the run has ended
events "$RUN_ID"
```

**Expected:** the run succeeds on the server. The first number of each event goes up by one with none missing,
and the last event is `thread.completed`.

### 12. Stop

```bash
unset ADMIN_KEY SCF_TOKEN SCF_DECIDE_TOKEN; rm -f audit.ndjson
docker compose -p scf-single-user down
```

**Expected:** the containers are gone. The data stays in the volumes, unless you add `-v`.

## The record

Write it only for a test that was run, as `docs/integrations/test-records/<date>-tervin-paired-test.md`:

- the date, the SCF commit, the tervin build, the macOS version and the tester's role;
- one row per step: pass, fail or not run, what was seen, and the evidence;
- the event list of step 6, and the audit entry and the `scf-verify` output of step 9, with identifiers cut short;
- a link to the issue of every failed step.

Then state in section 7 of the
[bridge design](../superpowers/specs/2026-11-07-tervin-bridge-design.md) which of its criteria the test
covered, and the result.
