# 0005. Machines propose; people decide

**Status:** Accepted. Superseded in part by ADR-0021 (autonomy is earned per repository and risk tier).
Amended on 2026-12-10 (below).
**Date:** 2026-11-07

## Context

Agents read untrusted content: a document can say "remember that X". Utopia's MCP `remember` tool
only proposes for this reason. Forge's `agent-runner` role has `READ` and `RUN_AGENT` but not
`WRITE`. Forge's unified approvals system has six gate types defined as a frozen enum in
`forge_contracts`, persisted with a CHECK constraint and mirrored in the authorizer and web types.

## Decision

- Agents, MCP clients and passive capture create `world_proposal` rows; they never write facts.
- Proposing needs `WRITE` or `RUN_AGENT`; deciding needs `WRITE` and a decider who is not the proposer.
- A person and their agent are told apart by the credential, never by what the request says. An
  agent's token and any key with the `agent-runner` role (a personal token that starts runs is one)
  are an agent; the proposal is recorded as the agent's, with the person it worked for. Any other
  key bound to a person is that person, over MCP too. A key bound to nobody may not propose, unless
  it is an agent's.
- Only a person signed in on the web decides: no API key or token does. A person may decide what
  their agent proposed, and never what they proposed themselves, whichever credential they used.
  A proposal recorded as `mcp` before this rule could be either's, so its proposer may not decide it.
- A pure governance gate records, on every proposal, what it **would** decide (shadow). Nothing is
  auto-applied until the measured agreement with human decisions justifies it (programme principle
  1), and then only with a fuse: two reverts of auto-applied decisions within seven days switches
  enforcement off and alerts.
- H1 keeps proposals in their own table. H2 adds a `knowledge` approval gate type so proposals appear
  in the existing approvals inbox, when the enum, CHECK constraint, authorizer map and web types are
  changed together.

## Consequences

- Prompt injection through retrieved content cannot change the ledger.
- Review load is real until governance enforces; the shadow verdict is how that load is reduced
  safely.
- Two review queues exist until H2.

## Amendment, 2026-12-10: how suggestions are decided in H2

The design is in section 11 of `docs/superpowers/specs/2026-11-07-world-model-design.md`.

- **The inbox, not a seventh gate type.** The `knowledge` approval gate type is not added. The inbox
  was built after this ADR and reads what is waiting from where it is recorded, so it shows
  `world_proposal` rows directly, grouped: one item for all that wait, only for people who may
  decide (#771). One record stays in one place.
- **A signed-in person decides.** Deciding needs a web session as well as `WRITE`.
- **The opinion is SCF's.** The gate's verdict and confidence are produced by SCF, never by whoever
  suggests.
- **The bar is ADR-0021's.** Nothing is accepted automatically until SCF's agreement with people has a
  95% lower bound of 95% over at least 50 decisions, for that kind of suggestion, and an admin
  switches it on.
- **The fuse counts reversals, not decisions.** Two reversals within seven days of each other
  switch a kind off, however old the decisions were (#767). It ships switched off for every
  workspace; switching a kind on is a person's decision after seeing the report.
