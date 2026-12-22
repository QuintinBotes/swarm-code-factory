# Governance of the Software Factory Specification

**Status: draft.** Every line marked **Awaiting the owner** is a proposal, not a rule. The rest
describes how things work today.

This document covers the [Software Factory Specification](./docs/software-factory-spec/v0.1/spec.md)
and its conformance suite. Changes to SCF's code follow [CONTRIBUTING.md](./CONTRIBUTING.md).
The licences are recorded in
[ADR-0023](./docs/architecture/adr/0023-specification-licence-and-governance.md).

## Who decides

The owner of this repository decides every change to the specification, alone. The specification is
therefore not neutral today: its only decision maker also maintains the implementation it was drawn
from, and no other implementation is known.

A named second implementer would change that (see below).

**Awaiting the owner:** whether anyone else holds a vote before then, and who decides when the owner
is unavailable.

## How a change is proposed and reviewed

1. Open an issue that names the requirement identifier, the problem, and what an implementer would
   have to do differently.
2. Open a pull request that changes the text, the requirement index, the schemas and examples it
   touches, and the suite together. The repository's tests fail when they disagree.
3. The change is reviewed in public on the pull request. The owner accepts or declines it there and
   gives the reason.

**Awaiting the owner:** a minimum comment period. Proposed: 14 days for a change that adds, removes
or tightens a requirement, and none for a correction.

## How a version is published

The rules are in [section 8 of the specification](./docs/software-factory-spec/v0.1/spec.md#8-versioning-and-change):
each version has its own directory, and is not edited after the next one is published except to
correct a typographical error. While the major version is 0, any version may change any requirement.

The owner publishes a version by merging its directory, with its schemas and a suite that passes the
version's own examples.

**Awaiting the owner:** what version 1.0 requires. Proposed: two independent implementations with a
published passing report.

## How a second implementer gains a say

Anyone may propose and review changes today, and no contribution is weighed by employer.

**Awaiting the owner:** everything below is proposed.

- An implementer qualifies by publishing an evidence bundle from a system that shares no code with
  SCF, and a report in which the suite passes it at some level.
- The implementer names one person, who becomes an editor of the specification beside the owner.
- From then on, a change to a requirement needs the agreement of every editor. When editors do not
  agree, the text stays as it is.

## How this document changes

By a pull request that the owner merges, open for review like a change to the specification.

**Awaiting the owner:** once there is a second editor, whether a change to this document needs that
editor's agreement too. Proposed: yes.
