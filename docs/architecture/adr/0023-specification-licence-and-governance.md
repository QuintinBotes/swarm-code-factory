# 0023. Licence and governance of the Software Factory Specification

**Status:** Accepted
**Date:** 2026-12-22; governance and the foundation proposal decided 2026-12-24

## Context

The Software Factory Specification v0.1 (`docs/software-factory-spec/`, #216) and its conformance
suite (`conformance/software_factory/`, #217) are meant for other implementers, who need to know
the terms before they invest. Until now the licence was stated only in the files themselves.

## Decision

The owner decided the licence on 2026-11-15 (roadmap section 3a, decision 17):

| Part | Licence |
|------|---------|
| The specification's text | [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/) |
| The conformance suite | Apache-2.0 |
| SCF's code | unchanged: Apache-2.0 (`LICENSE`, ADR-0010) |

`docs/software-factory-spec/v0.1/spec.md` carries the first notice. The suite carries the second in
`conformance/software_factory/NOTICE`, which lands with #217.

ADR-0010 is unaffected: it covers what SCF takes in from other systems.

On 2026-12-24 the owner also decided:

- **Governance of the specification.** `GOVERNANCE.md` is adopted as it was proposed.
- **The foundation proposal.** The owner has read
  `docs/software-factory-spec/foundation-proposal-draft.md`, including what acceptance would mean
  giving up. It is not submitted now. Whether, when and to which foundation to submit it stays the
  owner's decision.
- **A trademark search** on any name to be transferred is put off until the owner decides to submit.
  The owner would arrange it.

## Open, awaiting the owner

- **The licence of the specification's schemas, requirement index and examples.** The decision names
  none. The specification says so, and nothing in the tree implies one.

## The name

The project's name is decided separately. The rename in one pass is #248, which has since been
done. This ADR records no name decision. Whether the specification keeps the project's name or takes
one of its own is still open.

## Consequences

- Others may reuse and adapt the specification's text with attribution, and may run, change and ship
  the suite under Apache-2.0.
- An implementer who wants to copy a schema or an example has no stated terms for it until the first
  open point is settled.
