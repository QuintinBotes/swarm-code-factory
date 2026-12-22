# The runner protocol

An external runner is a program outside SCF, on a machine SCF does not control, that executes an SCF
run. SCF parks the run, a registered runner leases it, reports what happens and submits one result
(spec L seam 5, #208). [ADR-0022](./adr/0022-how-scf-and-tervin-fit-together.md) decides who may be
named as the observer of what it reports.

This is the first part. A runner's change cannot be delivered or attested yet: see
[What is still needed](#what-is-still-needed).

## The switch

`SCF_RUNNER_PROTOCOL_ENABLED` is off by default. While it is off, none of the routes below exist and a
run that asks for an external runner is refused with `409 external_runner_disabled`. The API refuses
to start with the switch on and `SCF_ENVIRONMENT=production`.

`SCF_RUNNER_LEASE_SECONDS` (300; 30 to 3,600) is how long a lease lasts without a renewal.

## States

| State | `agent_run.status` | What moves it on |
|---|---|---|
| Parked | `pending` | A runner leases it. It waits without a limit |
| Leased | `running` | A result, or the end of the lease |
| Ended | `succeeded`, `failed`, `escalated` or `cancelled` | Nothing |

A run is leased at most once. A lease that ends without a result ends the run as `failed` with the
stop reason `runner lease expired`; it is not retried and cannot be leased again.

## Routes

A person starts the run with `POST /agent/runs` and `"execution_target": "external_runner"`. SCF's
worker never sees it. A setting only the worker would apply (supervised execution, a report run, a
skill profile, allowed or restricted actions, a model, more than one repository) is refused with `409`,
and a `tracker_ref` with `422`, because its write-back runs in the worker. The route still needs a
model provider configured on the server, as every run does.

| Route | Credential | Answer |
|---|---|---|
| `POST /runner/registrations` `{name}` | A person's session or token with `run_agent` | `201` with the runner's `id` and the observer its events will carry |
| `POST /runner/leases` `{runner_id, run_id?}` | The same person's | `200` with the run's text, the lease token and its expiry; `204` when no run is parked; `409` when `run_id` cannot be leased |
| `POST /runner/runs/{run_id}/renew` | The lease token | `200` with the new expiry |
| `POST /runner/runs/{run_id}/events` `{events}` | The lease token | `204`; up to 100 events |
| `POST /runner/runs/{run_id}/result` `{status, summary?}` | The lease token | `204`; ends the run |

Lease rules:

- A runner belongs to the person who registered it, and only that person leases with it. A key bound to
  no person, and an agent's token, cannot register one.
- Any runner of the workspace may lease any parked run of the workspace. One conditional update decides,
  so of two requests one wins. `409` is one answer for a run that is leased, ended, held by a factory
  pause, unknown or of another workspace.
- The lease token is returned once, and SCF keeps only its SHA-256. It opens the three routes of its own
  run and nothing else, until the lease ends or its owner may no longer run agents. Every refusal is the
  same `401`.
- `context` in the lease holds only what the caller of `POST /agent/runs` sent, never SCF's own keys.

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
- The result's terminal event carries the runner as its observer. The end of a lease carries SCF.

The run's `artifacts.executed_by` names the runner, and `artifacts.governance` reads `none`: no gate of
a workflow applied to it.

## What is still needed

- **Attestation.** A result carries nothing to attest: the model, the tools used in order, and the
  isolation the runner declares. They must be marked as reported by the runner (#262).
- **Delivery.** A result carries no commits, and SCF opens no pull request for it (#261).
- **When the runner goes away.** The run fails and its work is lost with the machine. There is no
  partial result and no second attempt; a person starts a new run.
- **Registrations.** No route lists or removes a registered runner.
- **Unattended execution.** Whether a desktop leases runs while nobody is there is the runner's concern.
  SCF does not see it, and has no rule for it.
- **Production.** The conditions under which a workspace may use the protocol there are in #263.
- **Governed runs.** With the Temporal backend a run that names a repository runs inside a workflow, and
  its agent step cannot be parked for a runner. Such a run is refused with
  `external_runner_unsupported`. Outside development a run that changes a repository must be governed
  (#277), so it cannot reach a runner there.
