# 0022. How SCF and tervin fit together

**Status:** Accepted
**Date:** 2026-11-15; the approval surface was decided on 2026-12-22

## Context

ADR-0002, ADR-0013 and ADR-0015 give SCF's position on tervin, a private desktop terminal for macOS.
The roadmap (`docs/superpowers/plans/2026-11-14-industry-standard-roadmap.md`, section 2) records
that tervin's own spec 023 contradicts all three. Spec L also claimed that tervin could read SCF's
MCP server with one configuration entry, while tervin's MCP configuration is stdio-only and SCF's
server speaks only HTTP. The source of this ADR is the owner's decisions of 2026-11-15 (roadmap
section 3a, decisions 1, 2 and 15) and of 2026-12-22 (#202, #204).

| Option | SCF needs | Tervin needs | Main risk |
|---|---|---|---|
| (a) SCF as an ACP agent that tervin gates (seam 6) | `scf-cli acp`, a stdio shim | Nothing: it accepts ACP agents over stdio | The gate looks wider than it is (see Consequences) |
| (b) Tervin reads SCF's record (seams 1 to 4) | MCP tools, `scf-cli --json`, the run event stream and approval push, all built | HTTP MCP support for seam 1; a client for seams 3 and 4 | Tervin must choose to consume it |
| (c) Tervin as SCF's local gated runner (seam 5) | A runner protocol: lease, events, result, delivery, attestation | A runner that speaks it | SCF cannot see or control the machine that ran the work |
| (d) Each keeps its own core, no bridge | Nothing | Nothing | Two boards, two approval records and two policy engines drift apart |

## Decision

1. **Both shapes, in order.** Option (a) first: SCF runs appear in tervin as ACP sessions that can
   be watched and approved there. Then option (c), built as real roadmap work and not as a
   prototype. Option (b) is used where it needs no change in tervin. Option (d) is rejected.
2. **Which tervin.** The bridge targets tervin's v3 line. It is unreleased, so the paired test
   (#209) records the exact build it used.
3. **The MCP seam.** Tervin gains HTTP MCP support on its v3 line, tracked in tervin's repository.
   SCF ships no stdio-to-HTTP proxy.
4. **The approval surface comes from the credential only.** SCF records the surface the
   authenticated session or token names. No request field or header declares one, because any holder
   of a valid token could make one up. A credential that names no surface is recorded as `api`, never
   as a desktop client.
5. **Who may observe a run event.** `RunEvent.observed_by` takes exactly one of these forms; any
   other value is refused.

   | Form | Meaning |
   |---|---|
   | `forge` | SCF itself. The stored value kept its name when the project was renamed |
   | `runner:<uuid>` | An external runner. The id is that of its registration in the run's workspace, as a lower-case hyphenated UUID |

   SCF writes the observer from the authenticated runner and never copies it from what a runner
   sent. An event with an observer other than `forge` always has `enforcement: observed` and
   `enforceable: false`: `gated` keeps the one meaning ADR-0013 gives it, that SCF's control plane
   acted, so a reader that knows only that flag is never misled. The event's payload names the
   gating authority in `gated_by`: the same `runner:<uuid>` when the runner reports that its own
   rules decided or performed the action, or `none`. A runner may name itself only on the types that
   ADR-0013 marks gated. It can never name SCF or another runner. A new form needs a change to this
   ADR.

| Earlier ADR | Now |
|---|---|
| ADR-0002 | Stands |
| ADR-0013 | Amended: its table covers the events SCF observes. Point 5 above covers the rest and replaces its point 4: who gated a runner's action is in `gated_by`, not in `enforcement` |
| ADR-0015 | Amended: the ACP shim is built before the runner protocol, and seam 1 needs HTTP MCP support in tervin |

ADR-0012 stays Proposed. This ADR does not decide it.

## Consequences

- In option (a), SCF's worker has already decided most tool calls under its own policy. A policy
  result of "requires approval" is recorded as a denial and the run does not pause. Only an approval
  that SCF holds for a person becomes a question in the ACP client. Everything else is shown as gated
  by SCF or as observed.
- What a runner reports is a report. Nothing SCF enforces may depend on it.
- A surface is as honest as the credential: it says which token decided, not which program held it.
- Changes that tervin needs are tracked in tervin's repository.
