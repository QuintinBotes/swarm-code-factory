# 0021. Autonomy is earned per repository and risk tier

**Status:** Accepted. Supersedes ADR-0005 and ADR-0008 in part.
**Date:** 2026-12-09

## Context

Every governed run waits for a person three times. The `spec` gate always opens an approval request
(`packages/workflow-engine/scf_workflow/temporal/workflows.py`). The `plan` gate is required on
every production path (`apps/worker/scf_worker/temporal_services.py`). The `pr` gate needs
`review_approved_by_human`. The workflow editor refuses any definition without the human spec and
merge gates (the `spec_gate` and `merge_human_gate` invariants in
`packages/workflow-engine/scf_workflow/editor/validation.py`, copied in
`packages/contracts/scf_contracts/lines.py`).

Four documents state the same rule:
- ADR-0005: nothing is auto-applied until measured agreement justifies it. It was written for world
  proposals and has been read as covering every gate.
- `specs/005-proof/spec.md` FR-018: "No case may require a change to land without a person's
  approval (ADR-0005)."
- Owner decision 4 of 2026-11-15 (roadmap section 3a): the `forge:run` label is not a spec approval,
  and the spec gate waits for a person.
- `docs/SCF_SPEC.md`, non-negotiable constraint 5: "Human approval is required before PR merge —
  always." ADR-0008 repeats it.

SCF now measures most of what would justify less supervision: gate false-accept rates from audit
sampling (#403), revert rate (#196), outcome verdicts (#228) and shadow agreement of risk rules
(#194). Low-risk changes already integrate without a click once a person has opted the repository in
(owner decision 6). The gates before the merge do not.

The owner decided on 2026-12-09 that autonomy is earned per repository and risk tier. This ADR
records that decision. The work is tracked in #606.

## Decision

- **Which gates.** Policy may satisfy the `spec`, `plan` and `pr` gates. No other gate is covered.
- **Which tiers.** Only for changes classified `minimal` or `low`. `high` and `critical` changes
  always need a person, at every autonomy level. Widening this needs a new ADR.
- **Shadow first.** A policy auto-approver first runs in shadow: it records what it would decide at
  each gate, beside the person's decision. It may enforce on a gate only once its agreement with
  people's decisions on that gate has a 95% lower confidence bound of 95% or more, over at least 50
  decisions.
- **Per repository.** Each repository has one of three levels: `supervised`, `exception_only` or
  `dark`. Policy approvals are enforced only at `exception_only` or above. The first repository to
  earn autonomy is SCF itself (#201).
- **Promotion is proposed by the factory and confirmed by a person.** The factory computes whether a
  repository meets the bar for the next level and proposes the promotion. A person with admin
  rights confirms it, one level at a time. Nothing promotes on its own.
- **Demotion is automatic.** A person may also lower a level at any time.
- **The fuse.** A repository drops to `supervised`, and its auto-approver returns to shadow, on any
  of:
  - two reverts or failed outcome verdicts of policy-approved changes within 7 days;
  - any security exception;
  - the kill switch.
- **Entry bar for `exception_only`**, per repository over a rolling 30-day window:
  - at least 50 settled governed changes, with at least 30 of them audited;
  - per enforcing gate, a false-accept rate with a 95% upper bound of 5% or less;
  - revert rate 5% or less, and not provisional;
  - failed verdicts 5% or less, and `unmeasured` verdicts 20% or less;
  - auto-approver agreement with a 95% lower bound of 95% or more, over at least 50 decisions per
    gate;
  - pre-build risk estimate misses 2% or fewer;
  - a canary restore rehearsed at least once in that environment;
  - no open critical or high security work.
- **Entry bar for `dark`**, held for 30 days at `exception_only`:
  - human touch rate 0.1 or less per landed change, and person wait time 10% or less of cycle time;
  - 5 or fewer exceptions per 100 runs, and 1 or fewer pages per week;
  - at least 80% of `failed` verdicts resolved by a repair run without a person, with the median
    time from a `failed` verdict to restore within the owner's target;
  - no benchmark regression beyond the set margin in the last 30 days;
  - budget burn within the autonomy budget for two periods in a row;
  - no fuse trip in the last 14 days.
- **The decider is recorded.** A policy approval names its decider as `policy:<id>@<digest>`, where
  the digest identifies the policy version that decided. It appears in the decision record and the
  attestation like a person's identity does, so the change stays valid at level 4 of the Software
  Factory Specification v0.1 (CON-08, CON-09).

## What this supersedes

- **ADR-0005**, in part: its shadow-then-enforce pattern and its fuse now also apply to the `spec`,
  `plan` and `pr` gates, with the bar and the wider fuse above. Its rules for world proposals are
  unchanged.
- **ADR-0008**, in part: "Human approval before merge stays mandatory" now holds for `high` and
  `critical` changes, and for every change in a repository at `supervised`.
- **`specs/005-proof` FR-018**, in part: its reason, that no change lands without a person's
  approval, no longer holds for `minimal` and `low` changes in promoted repositories. Benchmark cases
  still end at a pull request awaiting review.
- **Owner decision 4 of 2026-11-15**, in part: the `forge:run` label is still not a spec approval.
  The spec gate now waits for a person or for an enforcing policy approval.
- **`docs/SCF_SPEC.md` non-negotiable constraint 5** ("Human approval is required before PR merge —
  always"): replaced by this ADR for `minimal` and `low` changes in repositories at `exception_only`
  or above.

## Consequences

- People still approve every gate until a repository earns `exception_only`. Shadow mode changes
  nothing they decide, so it can start at once and build the sample the bar needs.
- The `spec_gate` and `merge_human_gate` invariants must accept a policy signal for definitions
  that declare an autonomy policy, and only for `minimal` and `low` work (#608).
- Autonomy is lost faster than it is gained: a fuse trip is immediate, while every step up needs
  30 days of evidence and a person's confirmation.
- A repository that cannot measure its outcomes, because verdicts read `unmeasured`, cannot be
  promoted. Real deploy providers and health checks (#612) come before any promotion.
- The thresholds are the owner's settings of 2026-12-09. Changing one needs a new ADR.
