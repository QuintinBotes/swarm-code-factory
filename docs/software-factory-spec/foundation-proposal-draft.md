# Draft: a foundation sandbox proposal for the Software Factory Specification

**Status: draft, not submitted.** The owner read it on 2026-12-24 and decided not to submit it now.
Whether, when and to whom to submit it stays the owner's decision.
Points marked **Awaiting the owner** are open.

- **Foundation:** the Agentic AI Foundation (AAIF), a directed fund of the Linux Foundation.
- **Stage:** Sandbox, its entry stage.
- **Name:** **Awaiting the owner.** The project is Swarm Code Factory (SCF) since #248. Whether the
  specification keeps that name is not decided.
- **What is contributed:** **Awaiting the owner.** Either the specification and its conformance suite
  alone, or those with SCF as the reference implementation. The answers below differ where it matters.

## Sources

Read on 2026-12-22, at commit `ac08e71` of `github.com/aaif/technical-committee`:

- [Project Lifecycle Policy](https://github.com/aaif/technical-committee/blob/ac08e71a9073be6cf7f8c77bb0ad913893fe6d87/governance/project-lifecycle-policy.md),
  updated 2026-10-15: the stages and their entry criteria.
- [Project Proposal Process](https://github.com/aaif/technical-committee/blob/ac08e71a9073be6cf7f8c77bb0ad913893fe6d87/project_proposal_process.md),
  v0.3, effective 2026-08-28: how a proposal is reviewed and approved.
- [The application form](https://github.com/aaif/project-proposals/blob/d37165b38cc839031d7022a9f7d1684b4392bfa8/.github/ISSUE_TEMPLATE/project-proposal.yml)
  in `github.com/aaif/project-proposals`, at commit `d37165b`.

Read them again before submitting: the policy changed three times between July and October 2026.

## The Sandbox entry criteria

| Criterion | State | Why |
|---|---|---|
| Released under an OSI-approved permissive licence | **Needs an owner action** | SCF and the suite are Apache-2.0. The specification's text is CC BY 4.0, which is not an OSI-approved licence, and its schemas and examples have no stated licence ([ADR-0023](../architecture/adr/0023-specification-licence-and-governance.md)). The policy asks for an OSI-approved licence; the process document also accepts an "open specification" one. Ask the foundation whether CC BY 4.0 text qualifies, and settle the schemas |
| A working implementation | **Met** with SCF as the reference implementation | SCF runs governed changes and records evidence. The conformance suite (#217) checks a bundle. For the specification alone, the suite is the only code |
| At least one actively committing maintainer, with a documented intent to grow the contributor base | **Not yet met** | There is one active maintainer. [GOVERNANCE.md](../../GOVERNANCE.md) says how a second implementer becomes an editor, but no intent to grow the contributor base is recorded |
| A written thesis of one to two pages | **Drafted** below | It needs the owner's agreement |
| Transfer of trademarks and other assets to the Linux Foundation, and adoption of its technical charter | **Needs an owner action** | See "What acceptance would require" |
| More than half of the Technical Committee in favour, then the Governing Board's approval | **Not yet met** | Follows a submission |

## What acceptance would require the owner to give up

- **Trademarks.** Any trademark in the contributed project's name is transferred to the Linux
  Foundation. No registration or search is recorded in this repository. The search is put off until
  the owner decides to submit.
- **Project assets.** Repository ownership moves to the Linux Foundation, or its IT team gets
  administrative control. It also gets administrative access to the project's website and official
  social accounts, if there are any.
- **Sole control.** The project adopts a technical charter in the form the Linux Foundation provides
  or approves. The charter sets the intellectual property policy and how decisions are made, so the
  owner would no longer decide alone.
- **Time.** The agreed contribution agreement and charter are due before the Governing Board votes,
  and must be signed within one week of its approval or the offer is rescinded. Onboarding follows
  within four weeks.
- **Silence until it is final.** No public announcement before every condition is met.

If only the specification and suite are contributed, they need a repository of their own first, so
that SCF's stays with the owner.

After entry, a committee sponsor holds a checkpoint at six months, and the project is expected to
apply for the Growth stage within twelve; otherwise its archival is discussed. Growth needs
documented production use by at least two unaffiliated organisations, and commits from at least two
organisations in the last six months. The README must say that Sandbox status is not an endorsement.
A declined proposal can be made again after three months.

The owner confirmed reading this on 2026-12-24
([ADR-0023](../architecture/adr/0023-specification-licence-and-governance.md)).

## Thesis

### The problem

Teams now accept code changes that software agents wrote. Whoever approves such a change is usually
shown a result, "the checks passed" or "it was reviewed", by the system that made it. They cannot
tell from the change what was asked for, which checks ran and where, whether the reviewer was
independent of the builder, or what the agent could reach while it worked. Each factory records some
of this in its own form, so the evidence cannot be compared or checked by a tool its maker did not
write.

### What the specification does

It states one contract, "work item in, attested change out", and the evidence that must accompany
the change. Four cumulative levels say how much a verifier who was not present can establish:

1. **Traceable:** what was asked, what ran and what changed are recorded and linked.
2. **Attested:** a signed statement binds the work item, the builders and their models, the policy and the change.
3. **Verified:** the checks, the proof of each criterion and the review came from someone other than the builder.
4. **Contained:** the run's isolation, its credentials and the human decisions on it are declared.

It says nothing about how agents, models or plans work. It defines no signature format or wire
protocol: it uses in-toto statements, DSSE envelopes, Ed25519 and JSON Schema. A conformance suite
checks a bundle and reports each requirement separately. Requirements that need a person are
reported as that, and are never passed by a machine.

### Who would use it

- **A team that adopts a software factory**, to ask for a level instead of a vendor's description.
- **A maker of a factory or coding agent**, to show with a public tool what its evidence supports.
- **A reviewer or auditor**, to check a change after the fact, without access to the factory.

### Why it matters before adoption

No external interest is documented. The argument is about timing. Provenance formats for builds
exist and this specification reuses them, but the questions above are about the work that comes
before a build. Agreement is cheapest while each factory's evidence is still young, and a
contract about trusting factories is weak while one factory's owner controls it. Neutral governance
is worth more here than features. The policy names this case among its Sandbox examples: protocols
whose adoption signal is whether others implement against them.

### What is honest to say against it

- One person maintains the specification, the suite and the only implementation.
- That implementation claims only the second of the four levels, Attested, on the evidence it
  exports today (#218, #1068).
- Version 0.1 is a draft for comment, with no compatibility promise.

### What would justify Growth

- Two implementations that share no code, each with a published passing report.
- Two unaffiliated organisations that use a level in production to decide whether to accept a change.
- Editors from at least two organisations, under a governance document they have agreed to.
- Version 1.0, with its compatibility promise.

## Still to write before submitting

The form also asks for the mission alignment, the relation to the foundation's existing projects, the
external dependencies with their licences, the communication channels and the infrastructure needs.
They depend on what is contributed, so they are left until the owner decides that.
