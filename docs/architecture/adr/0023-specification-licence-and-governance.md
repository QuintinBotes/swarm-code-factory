# 0023. Licence and governance of the Software Factory Specification

**Status:** Accepted for the licence. Governance and the foundation proposal await the owner.
**Date:** 2026-12-22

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

## Open, awaiting the owner

- **The licence of the specification's schemas, requirement index and examples.** The decision names
  none. The specification says so, and nothing in the tree implies one.
- **Governance of the specification.** `GOVERNANCE.md` is a draft. It describes who decides today and
  marks each choice the owner has yet to make.
- **The foundation proposal.** `docs/software-factory-spec/foundation-proposal-draft.md` is a draft.
  Whether and when to submit it, and to which foundation, is the owner's decision.
- **That the owner has read the proposal draft**, including what acceptance would mean giving up:
  not yet confirmed. Record the date here when it is.
- **A trademark search** on any name to be transferred: not done, and nobody is assigned to it.

## The name

The project's name is decided separately. The rename in one pass is #248, which has since been
done. This ADR records no name decision. Whether the specification keeps the project's name or takes
one of its own is still open.

## Consequences

- Others may reuse and adapt the specification's text with attribution, and may run, change and ship
  the suite under Apache-2.0.
- An implementer who wants to copy a schema or an example has no stated terms for it until the first
  open point is settled.
