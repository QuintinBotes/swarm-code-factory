# Factory metrics

Swarm Code Factory reports eight numbers for a workspace and a time window: autonomous merge rate, cost per merged change, revert rate, human intervention rate, cycle time, human touch rate, person wait time and exceptions per 100 runs. This document is their definition (the first five from spec `specs/005-proof/spec.md`, FR-001 to FR-011). The formulas below are normative: the code in `packages/observability/scf_obs/analytics/factory.py` implements them, and anyone can recompute a reported value from the evidence rows listed at the end.

Read the metrics with:

- the API: `GET /observability/analytics/factory?since=…&until=…&repository=…&source=…` (any role with read permission; the caller's workspace only);
- the CLI: `scf-cli metrics --since … --until … [--repository owner/name] [--source api|tracker] --json`, which prints the same report in the `forge.cli/v1` envelope with `observed_by`, `recorded_at` and `enforceable: false`.

These numbers are measurements. Nothing here changes how or whether a change lands.

## Terms

**Attempt.** One top-level agent run: an `agent_run` row with role `primary`. A sub-agent run of a supervised run (an `agent_run` named by `sub_agent_run.agent_run_id`) is never an attempt: its cost and interventions belong to the attempt at the top of its parent chain. The verifier and reviewer runs of a governed workflow (roles `verifier` and `reviewer`) check an attempt's work and are not attempts; their cost is not attributed to one.

**Change.** The pull request an attempt opened: `output.artifacts.pull_request.number` on the run, or, for a governed run, `context.pull_request.number` on its workflow run, which delivers its newest builder run (the newest role `primary` run in it). An attempt has at most one change.

**Terminal.** A run whose status is `succeeded`, `failed`, `cancelled` or `escalated`. Its end time is `completed_at`, or the row's last update when `completed_at` was never written (a run that failed before it started). A run inside a workflow run is terminal only once its workflow run is `succeeded`, `failed` or `cancelled`, and ends when the workflow run does, because the workflow run, not the run, opens the pull request.

**Final outcome.** A change has a final outcome when its pull request was merged (*landed*) or closed without being merged (*closed*). A reopened pull request is open again until it next closes; one that is closed, reopened and then merged ends *landed*, and the attempt is counted once.

**Settled.** An attempt is settled when it is terminal and its change, if it opened one, has a final outcome. Its **settle time** is its end time when it opened no pull request, else the later of its end time and its change's outcome time. An attempt whose pull request is still open is not settled and is in no window.

**Window.** A half-open interval `[since, until)`. A window selects attempts by settle time. Without `since` and `until` the window is the 30 days that end now.

- `S` is the set of attempts settled in the window.
- `L` is the subset of `S` whose change landed.

**Intervention.** One act by a person that altered or rejected an attempt's work. There are four kinds:

| Kind | What counts | Recorded from |
| --- | --- | --- |
| `gate_decision` | an approval gate tied to the attempt ends `rejected` or `changes_requested` | `approval_request` whose `agent_run_id` is the attempt (or one of its sub-agent runs), or whose `workflow_run_id` is the attempt's workflow run |
| `review_changes_requested` | a review on the change with state `changes_requested` | GitHub `pull_request_review` `submitted` delivery, one per review id |
| `foreign_commit` | a commit pushed to the change's branch by an identity other than SCF | GitHub `pull_request` `synchronize` delivery whose sender is not the account that opened the pull request, one per pushed head |
| `escalated` | the run ended escalated to a person | `agent_run.status = 'escalated'` |

Approving a gate is governance, not an intervention. A gate that is escalated to an administrator is not an intervention either; only its rejection or a request for changes is. SCF's own identity is the account that opened the run's pull request (the GitHub App's bot account or the configured token's user), so a push by that account is SCF's own work.

`interventions(a)` is the number of interventions of attempt `a`, of any kind.

**Touch.** One act by a person on an attempt's landed change or on the run that made it, whether or not it altered the work. Every approval counts, so this is not the same as an intervention:

| Kind | What counts | Recorded from |
| --- | --- | --- |
| `gate_decision` | each vote on an approval gate of the run: an approval, a rejection, a request for changes or an escalation | `approval_decision`, or one for an `approval_request` that has a decider and no vote recorded |
| `resume` | a person resumes the run after it paused or parked | the workflow run's `context.transitions`: event `resume` by a `user:` actor |
| `review_changes_requested` | a review on the change that requests changes | as for interventions |
| `review_comment` | any other review on the change by a person, a comment or an approval | GitHub `pull_request_review` `submitted` delivery, one per review id, whose reviewer is neither a bot nor the account that opened the pull request |
| `foreign_commit` | a commit pushed by an identity other than SCF | as for interventions |
| `deploy_decision` | an approval or a rejection of a deployment of the change | `deployment_approval`, and `deployment_transition` event `reject` by a `user:` actor |

The run is the attempt, its sub-agent runs and, for a governed run, its workflow run with every agent run in it, so an act on an earlier attempt at the same change counts. A deployment is the change's when it names one of those runs or the commit its merge made. Decisions on standing authorisations will count once SCF has them.

`touches(a)` is the number of touches of attempt `a`, of any kind.

**Cost.** `cost(a)` is the sum of `cost_event.cost_usd` over the events whose `agent_run_id` is the attempt or one of its sub-agent runs, at any time. An event whose `price_id` is empty had no price when it was recorded: it is counted and reported as unpriced, and its cost (zero) is in the sum. The report never drops it and never estimates it.

**Revert.** `reverted(a)` holds when a later landed pull request reverted the attempt's change within 30 days of the change landing. A pull request reverts change `N` when it lands and its body carries GitHub's revert reference, the line `Reverts owner/repo#N`, for the same repository. A revert is recorded against the original change and is never cleared: when the revert is itself reverted, the original stays reverted. The revert counts in the window in which the original change landed, because that is the window in which the attempt settled.

## The metrics

Every metric is returned with `value`, `numerator`, `denominator`, `sample_size`, `available` and, when it is not available, `reason`. A metric whose denominator is zero is reported as not available with its reason, never as zero.

### 1. Autonomous merge rate

```
autonomous merge rate = |{a in L : interventions(a) = 0}| / |S|
```

- **It ignores approvals.** A change that three people approved at three gates still counts as an autonomous merge. Read human touch rate for how often a person had to act.
- Population: `S`. Numerator: landed attempts with no intervention. Denominator and sample size: `|S|`.
- Exclusions: sub-agent runs; attempts not settled in the window.
- Not available when `|S| = 0`: "no settled attempt in the window".

### 2. Cost per merged change

```
cost per merged change = sum(cost(a) for a in S) / |L|
```

- Population: `S` for the numerator, `L` for the denominator. The cost of attempts that did not land is in the numerator.
- Numerator: the total cost in USD. Denominator: `|L|`. Sample size: `|S|`, the attempts whose cost was summed.
- Also reported: `cost_events` (events summed) and `unpriced_cost_events` (events with no price).
- Exclusions: infrastructure cost and human time; cost events tied to no agent run.
- Not available when `|L| = 0`: "no landed change in the window". The numerator is still reported.

Beside it, `cost_per_worked_change` divides the same cost by the changes in `L` whose current verdict is `worked` (#228): they reached production, stayed healthy for the observation window and nothing failed. It is not available while there are none: "no landed change in the window has worked". A change too new for a verdict is not counted yet, so the newest window reads high until its changes are old enough.

### 3. Revert rate

```
revert rate = |{a in L : reverted(a)}| / |L|
```

- Population: `L`. Numerator: landed attempts reverted within 30 days of landing. Denominator and sample size: `|L|`.
- **Provisional**: when the newest landed change in the window landed less than 30 days ago, a revert may still arrive, so the report sets `provisional: true`. `observation_days` states the period.
- Exclusions: reverts that land more than 30 days after the original; reverts made other than through a pull request with GitHub's revert reference.
- Not available when `|L| = 0`: "no landed change in the window".

### 4. Human intervention rate

```
human intervention rate = |{a in S : interventions(a) >= 1}| / |S|
```

- Population: `S`, landed or not. Numerator: attempts with at least one intervention. Denominator and sample size: `|S|`.
- Not available when `|S| = 0`: "no settled attempt in the window".

### 5. Cycle time

```
cycle time(a) = landed_at(a) - created_at(a), for a in L
reported: median and 90th percentile
```

- Population: `L`. `created_at` is the agent run's creation; `landed_at` is the time the pull request was merged. Cycle time ends when the change lands, not when it reaches production.
- `value` and `median_seconds` are the median; `p90_seconds` is the 90th percentile, interpolated linearly between the closest ranks: with the `n` cycle times sorted ascending as `x[0] … x[n-1]`, take position `p = 0.9 × (n − 1)` and return `x[floor(p)] + (p − floor(p)) × (x[floor(p) + 1] − x[floor(p)])`. The median is the same rule at `0.5`.
- A percentile is not a ratio: `numerator` is empty; `denominator` and `sample_size` are `|L|`.
- Not available when `|L| = 0`: "no landed change in the window".

### 6. Human touch rate

```
human touch rate = sum(touches(a) for a in L) / |L|
```

- Population: `L`. Numerator: touches of landed attempts. Denominator and sample size: the landed attempts whose touches were read, which is all of them.
- Also reported: `zero_touch_changes`, the landed attempts with no touch, `zero_touch_share`, that number over the denominator, and `by_kind`, the touches of each kind.
- Exclusions: merging the pull request on GitHub, and comments outside a review. SCF does not record them. Reviews other than a request for changes are recorded only from the release that added this metric.
- Not available when `|L| = 0`: "no landed change in the window".

### 7. Person wait time

```
person wait time(a) = time in [started_at(a), landed_at(a)] covered by the run's waits
wait share(a) = person wait time(a) / (landed_at(a) - started_at(a)), for a in L
reported: median and 90th percentile of both
```

- Population: `L`. `started_at` is the workflow run's creation for a governed run, so that its spec and plan gates are inside the interval, and the agent run's creation for any other. `landed_at` is the time the pull request was merged.
- A wait is an approval gate of the run, from its request to its decision, or a pause, from the transition before a person's resume to that resume. Time that two waits cover counts once.
- `value` and `median_share` are the median share, `p90_share` its 90th percentile, and `median_seconds` and `p90_seconds` the same of the time itself, with the percentile rule of cycle time. `numerator` is empty.
- Not known, so left out and counted in `unknown`: a landed attempt whose run paused before SCF recorded when. `denominator` and `sample_size` are the rest.
- Exclusions: a pull request's time open on GitHub outside an SCF gate, which nothing marks as waiting; deployment approvals, which follow landing.
- Not available when no landed attempt's wait is known, with the reason.

Human touch rate and person wait time are also reported per repository: `by_repository` lists each repository with a landed change in the window. A breakdown by autonomy level follows when repositories have one.

### 8. Exceptions per 100 runs

```
exceptions per 100 runs = 100 * sum(stops(r) for r in R) / |R|, for each repository and reason
```

- Population: `R`, the runs *started* in the window, finished or not: the workflow runs, and the top-level agent runs outside any workflow run.
- `stops(r)` is how often the run stopped for a person: each step of a workflow run that paused, parked or failed it, or one for an agent run that failed or escalated. The gates every run passes through, such as the approval of its spec, are not exceptions, and neither is a review that requests changes.
- Each stop has one reason, of `ExceptionReason` in `packages/contracts/scf_contracts/exception_reasons.py`: the reasons the inbox groups by.
- `exceptions` lists, for each repository with a run, `runs`, the number of `exceptions`, `per_100_runs` and `by_reason`, the same rate for each reason that occurred. A run that names no repository is under an empty `repository`.
- Known limit: a run of the engine before Temporal keeps only its last step, so at most one of its stops is counted, and an agent step that failed before this metric existed counts as `run_failed` whatever stopped it.

## Worked example

Ten attempts settle in a window that ended more than 30 days ago:

| Attempt | Outcome | Landed after creation | Interventions | Cost (USD) | Reverted |
| --- | --- | --- | --- | --- | --- |
| A1 | landed | 1 h | none | 1.10 | no |
| A2 | landed | 2 h | none | 2.20 | yes, 3 days after landing |
| A3 | landed | 3 h | none | 0.30 | no |
| A4 | landed | 4 h | none | 0.40 | no |
| A5 | landed | 5 h | `review_changes_requested` | 0.50 | no |
| A6 | landed | 10 h | `foreign_commit` | 1.00 | no |
| A7 | closed | | `gate_decision` | 0.70 | |
| A8 | closed | | none | 0.80 | |
| A9 | no pull request | | `escalated` | 0.90 | |
| A10 | no pull request | | none | 0.10 | |

`|S| = 10`, `|L| = 6` (A1 to A6).

1. **Autonomous merge rate.** Landed with no intervention: A1, A2, A3, A4. `4 / 10 = 0.40`.
2. **Cost per merged change.** All ten costs sum to `8.00`. `8.00 / 6 = 1.33` USD. A7 to A10 landed nothing but their cost is in the numerator.
3. **Revert rate.** A2 was reverted within 30 days. `1 / 6 = 0.17`. Not provisional: the newest landing is more than 30 days old. Had A6 landed 10 days ago, the same value would be reported with `provisional: true`.
4. **Human intervention rate.** A5, A6, A7 and A9 had an intervention. `4 / 10 = 0.40`.
5. **Cycle time.** Sorted: 1, 2, 3, 4, 5, 10 hours. Median at `p = 0.5 × 5 = 2.5`: `3 + 0.5 × (4 − 3) = 3.5` hours. 90th percentile at `p = 0.9 × 5 = 4.5`: `5 + 0.5 × (10 − 5) = 7.5` hours.

6. **Human touch rate.** Two gate approvals on A2; a gate approval, a resume and a deployment approval on A4; a request for changes and a gate approval on A5; a foreign commit on A6. `8 / 6 = 1.33` touches per change. A1 and A3 had none: `zero_touch_share = 2 / 6 = 0.33`. A2 and A4 are autonomous merges all the same.
7. **Person wait time.** A2 waited 1 h of its 2 h on a person, A4 1 h of 4 h, A5 2 h of 5 h, A6 1 h of 10 h, A1 and A3 none. Shares sorted: 0, 0, 0.1, 0.25, 0.4, 0.5. Median at `p = 2.5`: `0.175`. 90th percentile at `p = 4.5`: `0.45`. Times sorted: 0, 0, 1, 1, 1, 2 hours, so median 1 h and 90th percentile 1.5 h.

With no landed change (only A7 to A10), cost per merged change, revert rate, cycle time, human touch rate and person wait time are not available, with the reason "no landed change in the window". Cost per merged change still reports its numerator, `2.50`. Autonomous merge rate is `0 / 4 = 0` and human intervention rate is `2 / 4 = 0.5`.

This example is the fixture of `packages/observability/tests/test_analytics_factory.py`, with the touches and waits in `test_analytics_human.py` beside it.

## Filters

- `repository` (`owner/name`, case-insensitive): attempts whose change is in that repository, or, for an attempt with no change, whose run context names it.
- `source`: `tracker` for attempts started by a tracker dispatch (the run context carries the tracker reference as its server-set `source`), `api` for every other attempt.

Both narrow `S` and therefore `L`. A report never includes another workspace's runs, changes, interventions or cost.

## Evidence rows

Every value can be recomputed from these rows of one workspace:

| Table | What it holds |
| --- | --- |
| `agent_run` | attempts: `id`, `role`, `status`, `created_at`, `completed_at`, `workflow_run_id`, `inputs.context.repo_full_name`, `inputs.context.source`, `output.artifacts.pull_request.number` |
| `workflow_run` | a governed attempt's `status`, `created_at`, `completed_at`, `context.pull_request.number` and `context.transitions` (each with `event`, `actor` and the time `at`) |
| `sub_agent_run` | `agent_run_id` (the sub-agent run) and `parent_agent_run_id` |
| `change_outcome` | one row per attempt whose pull request closed: `outcome` (`landed` or `closed`), `outcome_at`, `repo_full_name`, `pr_number`, `reverted_at`, `reverted_by_pr_number` |
| `run_intervention` | interventions, and `review_comment` touches, from GitHub deliveries: `agent_run_id`, `kind`, `source_key` (the review id or pushed head), `occurred_at` |
| `approval_request` | gate outcomes: `agent_run_id`, `workflow_run_id`, `status`, `created_at`, `decided_at`, `decided_by_id` |
| `approval_decision` | votes on a gate: `approval_request_id` |
| `deployment_approval`, `deployment_transition` | deployment decisions; their `deployment` names the change by `agent_run_id`, `workflow_run_id` or `commit_sha` |
| `cost_event` | `agent_run_id`, `cost_usd`, `price_id` (empty when unpriced) |

`change_outcome` and `run_intervention` are written by the GitHub webhook (`POST /integration/github/webhooks`) after its signature check. A redelivery writes nothing new. Neither a pull request from a fork nor one from the `revert-…` branch GitHub's Revert button makes resolves to a run through its branch name.

## Not measured here

- The cost of a governed workflow's verifier and reviewer runs.
- Lead time to production and production outcomes per change (roadmap R46).
- Infrastructure cost, and the time people spend (person wait time is how long a run waited, not how long anyone worked).
- Trackers and code hosts other than GitHub.
