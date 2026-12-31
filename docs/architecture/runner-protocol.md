# The runner protocol

An external runner is a program outside SCF, on a machine SCF does not control, that executes an SCF
run. SCF parks the run, a registered runner leases it, reports what happens and submits one result
(spec L seam 5, #208). [ADR-0022](./adr/0022-how-scf-and-tervin-fit-together.md) decides who may be
named as the observer of what it reports.

A change the runner hands in with its result is delivered by SCF as a pull request
([Delivery](#delivery), #261), and an attestation says that a runner made it
([Attestation](#attestation), #262). [What is still needed](#what-is-still-needed) lists the rest.

## The switch and the opt-in

`SCF_RUNNER_PROTOCOL_ENABLED` is off by default. While it is off, none of the routes below exist and a
run that asks for an external runner is refused with `409 external_runner_disabled`.

With the switch on, each workspace must opt in too, except in development (`SCF_ENVIRONMENT`), where
the switch alone is enough until an administrator sets the opt-in. An administrator, as a person, sets
it with `PUT /runner/opt-in` `{enabled, any_runner?}` and reads it with `GET /runner/opt-in`. Until then
(#263):

- a run that asks for an external runner is refused with `409 external_runner_not_allowed` and is not
  parked;
- registering and leasing answer `403`, and a lease token opens nothing.

Turning the opt-in off ends every parked and leased run of the workspace as `failed` with the stop
reason `runner opt-in revoked`. A change whose bundle SCF had already accepted is still closed out.

`SCF_RUNNER_LEASE_SECONDS` (300; 30 to 3,600) is how long a lease lasts without a renewal.
`SCF_RUNNER_BUNDLE_MAX_BYTES` (16 MiB) bounds the git bundle a result carries.

## States

| State | `agent_run.status` | What moves it on |
|---|---|---|
| Parked | `pending` | A runner leases it. It waits without a limit, unless a [workflow](#governed-runs) waits for it |
| Leased | `running` | A result, or the end of the lease |
| Closing out | `running` | SCF's worker, for a result with a bundle |
| Ended | `succeeded`, `failed`, `escalated` or `cancelled` | Nothing |

A run is leased at most once. A lease that ends without a result ends the run as `failed` with the
stop reason `runner lease expired`; it is not retried and cannot be leased again.

## Routes

A person starts the run with `POST /agent/runs` and `"execution_target": "external_runner"`. SCF's
worker never executes it. A setting only the worker would apply (supervised execution, a report run, a
skill profile, allowed or restricted actions, a model, more than one repository) is refused with `409`,
as are the allowed or restricted actions of a governed run's task, and a `tracker_ref` with `422`, because its write-back runs in the worker. The route still needs a
model provider configured on the server, as every run does.

| Route | Credential | Answer |
|---|---|---|
| `POST /runner/registrations` `{name}` | A personal token with `runners:register` | `201` with the runner's `id` and the observer its events will carry |
| `GET /runner/registrations` | A session or token with `run_agent` | `200` with the caller's own runners |
| `DELETE /runner/registrations/{runner_id}` | A session or token with `run_agent` of the same person | `204`; the runner leases nothing more, and a lease it holds is void |
| `POST /runner/leases` `{runner_id, run_id?}` | A session or token with `run_agent` of the same person | `200` with the run's text, its repository target and the server it is on (`host`), the lease token and its expiry; `204` when no run is parked; `409` when `run_id` cannot be leased |
| `POST /runner/runs/{run_id}/renew` | The lease token | `200` with the new expiry |
| `POST /runner/runs/{run_id}/events` `{events}` | The lease token | `204`; up to 100 events |
| `POST /runner/runs/{run_id}/result` `{status, summary?, bundle?, attestation?, criterion_proof?}` | The lease token | `204`; ends the run, or hands its bundle to the close-out |

Lease rules:

- A runner belongs to the person who registered it, and only that person leases with it. Only a
  personal token minted with `"start_runs": true, "register_runners": true` registers one: no session,
  API key or agent's token does.
- A runner leases only the runs its owner started, unless the workspace's opt-in sets `any_runner`. One
  conditional update decides, so of two requests one wins. `409` is one answer for a run that is leased,
  ended, held by a factory pause, unknown, started by another person or of another workspace.
- The same result sent again is answered `204` as the first was, so a runner that lost the answer may
  repeat it. Another result for that lease is refused with `409`. A lease that expired takes neither.
- A run whose runner was removed ends as failed when its lease expires, as one that went away does.
- The audit chain records each registration, each removal, each lease, each refused lease and each change
  of the opt-in, with the person, the runner and the run, and never a token.
- The lease token is returned once, and SCF keeps only its SHA-256. It opens the three routes of its own
  run and nothing else, until the lease ends or its owner may no longer run agents. Every refusal is the
  same `401`.
- `context` in the lease holds only what the caller of `POST /agent/runs` sent, never SCF's own keys.
  `guidance` holds what SCF tells its own agent about a governed run, where there is any:
  `approved_plan`, and of an earlier attempt `failing_checks`, `held_out_failed`, `clarifications` and
  `requested_changes`.

## Governed runs

With the Temporal backend a run that names a repository runs inside a workflow, whoever executes it, and
outside development it must (#277). `POST /agent/runs` then starts the workflow, with a `task_id`, and
its gates come first. Its agent step parks the run and waits while a runner leases it and hands in its
change (#264). Everything after the step is as for SCF's own agent: the declared checks, the diff gates,
the proof of each criterion, the independent reviewer, the adversary, the attestation, one pull request
and one `pr` gate. A person decides that gate, and never one whose runner made a commit in the change
([security](../self-hosting/security.md#external-runners)). A failed check or a requested change parks a new run,
which a runner leases like the first.

A lease names one repository, so a run whose task names several is refused with `409`.

The step never waits for ever. It ends as `failed`, and the workflow asks for a person, when:

- the lease expires, or the opt-in is turned off;
- the runner reports anything but `succeeded`, or hands in no change;
- SCF refuses the bundle, or cannot provide the repository;
- no runner finished the run in 110 minutes, renewals or not: `no external runner finished the run in
  time`;
- the Temporal worker stops while it waits, as for SCF's own agent.

When the workflow stops waiting first, because a person cancelled it, SCF ends the run and its lease
within about a minute, as `the workflow no longer waits for this run`.

The reviewer and the adversary must be of another model family than the builder, and only the runner
knows which model it used. SCF compares with the `model` in the result's `attestation`: a claim it
cannot check, which the pull request names as one. Without it the workflow stops for a person.

## Delivery

For a run with a repository target, SCF's worker first brings its own mirror of the repository up to
date and resolves the base commit. Only then can the run be leased; until then a lease request answers
as if it were not parked. A repository SCF cannot provide ends the run as `failed`. The lease then
names `repo`, `base_branch`, `base_commit` and `branch`, and no source-control credential: the runner
fetches the code with its owner's own access.

The runner commits on `branch`, starting at `base_commit`, and sends the commits in base64 as `bundle`:

```sh
git bundle create run.bundle <base_commit>..<branch>
```

A result without a bundle ends the run and delivers nothing. A bundle over the limit is refused with
`413`, and one that is empty, not base64 or for a run with no repository target with `422`; the run
stays leased. SCF stores an accepted bundle in the run's `external_run` row, which both the API and the
worker reach, and deletes it after the close-out.

The close-out imports the bundle into a fresh bare repository that reads the mirror's objects. The run
ends as `failed` with `runner bundle refused: ...`, and nothing is delivered, unless:

- it carries `refs/heads/<branch>` and no other ref;
- git verifies it, and finds every new object well formed;
- its commit descends from the leased `base_commit`, and every new commit has a parent;
- its new objects unpack to at most 128 MiB together and 32 MiB each;
- it holds at most 200 commits, and none of them adds more than 20,000 paths or 128 MiB to what the
  files at `base_commit` hold.

SCF checks nothing out, runs no hook and fetches no submodule, so nothing the bundle carries runs.

A runner's commits never passed SCF's own tool rules, so before anything is pushed the close-out judges
them with the diff gates of a governed run (which the workflow of a governed run applies itself): `secret_scan` over every commit, `dependency_check`, `sast`,
`test_integrity` and `scope`. The policy is the one at `base_commit`, so the change cannot loosen it.
When a gate does not pass or cannot verify the change, nothing is pushed: the run ends `failed`, or
`escalated` where a governed run would pause for a person. `artifacts.diff_gates` holds the results.

The run then ends through the same steps as one SCF's worker executed. SCF pushes the branch and opens
the pull request with its own credentials, or records `no_changes`, `not_configured` or
`ungoverned_refused`. The pull request names the runner as the executor. A close-out happens once; one
whose worker stopped is taken up again, at most three times, and reuses the branch and the pull request
the earlier attempt made.

Every change SCF delivers for a runner opens a `pr` gate for a person, whatever the repository's policy
says, and is never eligible for automatic integration. For a run outside a workflow SCF does not merge
or close the pull request on that decision: it records it.

What SCF does not verify: that the change does what the run asked, that the runner ran any test, or who
or what wrote the commits. The commits' author names and dates are the runner's claim.

`criterion_proof` in the result names the tests that prove each acceptance criterion, as
`{"AC-1": {"tests": ["tests/test_a.py::test_b"]}}`: up to 10 tests for each of up to 100 criteria. SCF
runs them itself, on the base and on the change. A criterion without one is not proven, and a run
outside a workflow then ends `escalated` and is not delivered.

## Attestation

A result may say how the change was made, as `attestation`:

| Field | Value |
|---|---|
| `model` | The model id, up to 200 characters |
| `tool_calls` | The names of the tools the runner invoked, in order: up to 1,000, of up to 200 characters, never their arguments |
| `isolation` | The isolation the runner declares, in its own words, up to 200 characters |

An unknown field or one over its limit is refused with `422` and the run stays leased. SCF redacts the
values and stores them as `artifacts.runner_reported`.

[The attestation of the change](../trust-layer.md#a-change-an-external-runner-made) names the runner
and repeats those values only as reported by it. It proves which commit SCF delivered, under which
policy, what SCF's own checks found and who approved it. It does not prove which model or tools made
the change or how the runner contained them. SCF signs an attestation only for a workflow run, so a run
started without one has none, as when SCF's worker executes it.

## What a runner may claim

Everything a runner sends is untrusted input (ADR-0014). SCF numbers, times, redacts and truncates its
events as it does its own, and stores them with `observed_by: runner:<id>`, `enforcement: observed` and
`enforceable: false`, whatever their type.

- A runner reports `agent.message`, `tool.requested`, `tool.completed`, `permission.requested`,
  `permission.granted`, `permission.denied`, `git.changed` and `cost.updated`. A run's start, state,
  artifacts and end are SCF's own record.
- `"gated": true` says that the runner's own rules decided or did the action. SCF stores that as
  `payload.gated_by: runner:<id>`, and otherwise as `none`. Only event types SCF itself would gate take
  it.
- An unknown field is refused with `422`. So `observed_by`, `enforcement` and `enforceable` cannot be
  claimed at all.
- `event_id` makes a repeat harmless: the same id is stored once. After a `503`, send the batch again
  with the same ids.
- A payload holds at most 64 KiB and a run at most 10,000 events.
- The result's terminal event carries the runner as its observer. The end of a lease, and of a run SCF
  closed out from a bundle, carries SCF.

The run's `artifacts.executed_by` names the runner. For a run outside a workflow
`artifacts.governance` reads `none`: no gate of a workflow applied to it.

## What is still needed

- **When the runner goes away.** The run fails and its work is lost with the machine. There is no
  partial result and no second attempt; a person starts a new run.
- **Unattended execution.** Whether a desktop leases runs while nobody is there is the runner's concern.
  SCF does not see it, and has no rule for it.
