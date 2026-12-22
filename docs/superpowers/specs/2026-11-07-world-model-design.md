# H — World model (utopia++)

**Date:** 2026-11-07
**Status:** H1 approved. H2 approved (§11, 2026-12-10). H3–H4 draft: scope only.
**Depends on:** nothing (uses `forge_contracts.ModelClient`, `forge_db`, existing RBAC and audit)
**Blocks:** I (MCP server), J (context and memory)
**Decisions:** ADR-0003 (rebuild, not embed), ADR-0004 (bitemporal ledger on Postgres), ADR-0005
(agents propose, people decide), ADR-0009 (migration numbering), ADR-0010 (clean room), ADR-0011
(extraction through forge providers)

---

## 1. Problem

Forge's knowledge module retrieves **passages**. It cannot answer *what is true*, *since when*,
*according to whom*, or *what did we believe when we decided X*. Agents therefore re-derive facts
from text on every run, and nothing records which facts a decision rested on.

deeplethe/utopia solves the first three as a self-hosted Rust service: a two-clock, evidence-backed
fact ledger where agents propose and people decide. lore already routes its default context
reads to utopia because utopia scored **0.86** against lore's **0.57** on lore's own 60-question
agent benchmark. Running utopia beside forge would duplicate auth, users, UI, API contracts, the LLM
layer and a second search index (ADR-0003). This sub-project rebuilds utopia's essential behaviour
natively, and adds what utopia never built.

## 2. Approach

A new package `packages/world-model` (`forge_world`) holds **pure domain logic**: time, ledger
rules, temporal closing, extraction verification, identity recall, the governance gate, reasoning,
conflict detection and decision drift. `forge_db` gains the tables. `forge_api` gains a `/world`
router. Postgres is the only store (ADR-0004).

Rejected alternatives:

- **Run utopia as a sidecar.** Rejected in ADR-0003: two identity systems, a Vite SPA beside
  Next.js, a REST surface with "no stability promise", an on-disk Tantivy index outside Postgres
  backups, and an OpenAI-dialect-only model layer.
- **Extend `knowledge-core`.** Rejected: knowledge-core models *passages* (chunk, embed, retrieve).
  The world model models *claims about the world* with two clocks, identity and governance.
  Different invariants, different consumers; coupling them makes every retrieval change a ledger
  change. The world model *reads* knowledge-core's chunker; it does not live in it.
- **A graph database (Dgraph, AGE).** Rejected: lore's three-store split (Postgres, Dgraph, utopia)
  is one of its documented failure sources. Recursive CTEs and in-process fixed points cover H1–H3.

## 3. Model

### 3.1 Two clocks

Every fact carries a **world interval** (when it was true) and a **record interval** (when forge
believed it).

```
holds_at(f, at)    = (f.valid_from is None or f.valid_from <= at)
                     and (f.valid_to is None or at < f.valid_to)
held_at(f, as_of)  = f.recorded_at <= as_of
                     and (f.invalidated_at is None or as_of < f.invalidated_at)
```

Every read takes `at` and `as_of`, both defaulting to *now*. There is exactly one implementation of
each predicate, in `forge_world.time`, and one SQL rendering of each, in the repository. Nothing
else filters by time.

**Precision.** Each world bound has a precision from the ladder
`year | month | day | hour | minute | second | unknown`. A bound is stored as an instant plus its
precision: a `valid_from` is the **start** of its bucket, a `valid_to` the **exclusive end** of its
bucket. "Left in 2024" becomes `valid_to = 2025-01-01T00:00Z, precision = year,
end_after_period = true`. `unknown` stores `NULL`.

**Relation kinds.** `state` facts span an interval. `event` facts collapse to one bucket
(`valid_to` = end of `valid_from`'s bucket). `eternal` facts carry no dates. A `state` span whose
two ends are equal is refused.

### 3.2 The ledger is append-only with a one-way tombstone

`world_fact` rows are never updated, except for one transition: `invalidated_at` and
`invalidated_reason` move from `NULL` to a value, once. A Postgres trigger enforces exactly that
(§5.3); DELETE always raises. A correction is *invalidate old + insert new with
`supersedes_id = old`*, in one transaction, in that order.

`invalidated_reason ∈ {superseded, retracted, underived, source_deleted, merged_away}`.

**Dedup is a constraint, not a check (++).** `dedup_key = sha256(subject_id | normalised predicate
or phrase | object_id or normalised value | mood | layer | valid_from | valid_to)`. A **partial
unique index** on `(workspace_id, dedup_key) WHERE invalidated_at IS NULL` makes a duplicate live
fact impossible even under parallel ingest — utopia's read-then-write dedup has a documented race.
Inserting a duplicate returns the existing live fact; re-asserting a previously invalidated fact is
allowed.

### 3.3 Layers, mood, provenance

- `layer ∈ {open, typed, derived, memory}`. `open` = predicate is the source phrase only; `typed` =
  bound to a declared relation; `derived` = produced by reasoning; `memory` = agent/person memory
  (J builds its lifecycle on this layer).
- `mood ∈ {NULL, plan, requirement, condition}`. Mood facts never close other facts, never
  participate in reasoning, and are always shown with their mood.
- Every fact records `source_kind ∈ {document, person, agent, rule, mcp}`, `actor`, optional
  `proposal_id`, and — for `document` facts — at least one `world_evidence` row with a verbatim
  quote and **server-computed** offsets. The model never supplies offsets.

### 3.4 Ontology (minimal in H1)

- `world_class(key, label, parent_key, disjoint_with[], iri)`.
- `world_relation(key, label, kind, domain_class, range_class, functional, inverse_functional,
  transitive, symmetric, inverse_of, sub_property_of, iri)`. `range_class = 'value'` means a
  literal.
- `key` matches `^[a-z0-9_]{1,40}$` and is the API token; `iri` is optional identity for import
  (H2).
- One system relation exists in every workspace without declaration: `known_as` (state, range
  `value`) — every name is a fact.
- Typing is optional: `world_entity.type_key` is nullable; `type_source = 'person'` is final and
  never overwritten by a model.

### 3.5 Identity (H1 subset)

- An entity is created on first sight of a **named** thing. Its names are `known_as` facts with
  evidence.
- **Recall channel 1:** exact match, then suffix-stripped match (`inc, ltd, llc, gmbh, corp,
  corporation, company, co, plc, ag, sa, bv`, trailing punctuation, case, whitespace), restricted to
  a compatible type (same class, ancestor/descendant, or either untyped). Classes declared disjoint
  never match.
- A **described** thing ("the vendor") gets an entity with `described = true` and
  `described_in = source_ref`. It gets no `known_as` fact and is never recalled from another
  document.
- **Merge** records `world_entity_merge(survivor_id, merged_id)`; **revert** stamps `reverted_at`.
  Reads resolve an id to its survivor when a merge is live at `as_of`, following chains up to 8
  hops. A merge is refused when the classes are disjoint, the ids are equal, or `merged_id` already
  has a live merge. At most one live merge per `merged_id` (partial unique index).
- Channel 2 (name vectors), context vectors and the model adjudicator are H2.

### 3.6 Temporal closing

Applies only to relations with `kind = state` and `functional = true` (or `inverse_functional`,
mirrored on the object side). For one `(subject, predicate)`:

1. Take the live, non-mood facts.
2. Order by `valid_from`; facts with unknown start are **not** ordered (see 4).
3. For each consecutive pair (a, b) with different values where `a.valid_to is None or
   a.end_derived`: a's derived end is `b.valid_from`, marked `end_derived = true`.
4. A pair where one start is unknown closes nothing and is reported as a conflict for a person.
5. The diff between current and computed ends is applied as supersessions.

The computation is a pure function of the fact set, so the result does not depend on arrival
order. A successor whose start is unknown closes nothing. Two values holding at the same moment
are a **conflict** (§3.9); a succession is not.

### 3.7 Extraction

`ingest(source_ref, title, text, doc_time)`:

1. Chunk the text with `scf_knowledge.chunking` (no overlap, heading breadcrumbs) and
   join its paragraphs into batches of up to 6,000 characters, each one call in step 2.
2. For each chunk, one `ModelClient.complete` call at `temperature = 0` (ADR-0011) with: the
   title, the document's first 1,500 characters, the names already recorded from this document, and
   the chunk. No ontology and no document date go in the prompt.
3. The reply contract is JSON: `{"statements": [{"quote", "subject", "subject_kind", "phrase",
   "object", "value", "object_kind", "time": {"from", "to", "words"}, "mood", "qualifiers"}]}`, with
   the quote first.
4. **Server verification** — each failure is a coded drop, stored as a `world_extraction_drop` row:
   `quote_not_in_chunk`, `name_not_in_text`, `time_not_in_quote`, `malformed_item`,
   `truncated_reply`, `chunk_unextracted` (the model call failed).
5. Time: `from`/`to` accept `YYYY`, `YYYY-MM`, `YYYY-MM-DD`, or a full ISO-8601 instant; precision
   comes from the form. Relative words ("last year") are kept as `unknown` in H1 (resolved against
   `doc_time` in H2). `doc_time` is never upload time.
6. Accepted statements are written as `open` facts (or `typed`, when the phrase equals exactly one
   declared non-state relation's key or label) with `source_kind = document` and evidence.

Truncated replies are salvaged item by item; a reply that is not JSON at all drops the chunk with
`truncated_reply` or `malformed_item`.

### 3.8 Proposals and the governance gate

- Agents, MCP clients and passive capture **never write facts**. They create a
  `world_proposal(kind = fact)` with the statement and a rationale. Rationale: a document can say
  "remember that X" (prompt-injection defence).
- Creating a proposal needs `WRITE` or `RUN_AGENT`. Deciding needs `WRITE`, and the decider must
  not be the proposer. `agent-runner` therefore can propose and can never decide.
- Accepting asserts the fact with `source_kind = proposer_kind`, `actor = proposer`,
  `proposal_id` set. Rejecting needs a reason. Both are audited.
- **The gate runs in shadow (principle 1).** On creation the pure gate records what it *would* do:
  ```
  gate(verdict, confidence, type_conflict, precedents):
      type_conflict                       -> hold
      any human precedent contradicts     -> hold
      threshold = 0.75 if any human precedent agrees else 0.85
      verdict decisive and confidence >= threshold -> auto
      otherwise                           -> hold
  ```
  Only decisions with a human actor count as precedent. The verdict is stored on the proposal as
  `gate = {decision, threshold, reasons}`. H1 never auto-applies; the agreement between `gate` and
  the human decision is the measurement that H2 needs before enforcing (with utopia's fuse: 2
  reverts of auto-applied decisions within 7 days switches enforcement off and raises an alert).

### 3.9 Reasoning and conflicts

`derive()` forward-chains over live `typed` facts held now:

| Flag on relation `p` | Rule |
|---|---|
| `symmetric` | `a p b → b p a` |
| `inverse_of = q` | `a p b → b q a` |
| `sub_property_of = q` | `a p b → a q b` |
| `transitive` | `a p b ∧ b p c → a p c` |

- Fixed point with a sorted frontier, max depth 12, at most 20,000 derived facts per predicate
  (exceeding it stops that predicate and reports it).
- Validity is the intersection of premise intervals (empty → no derivation). Confidence is the
  minimum.
- **An asserted fact beats a derived one:** a derived fact identical to an asserted one is not
  written; a derived value that contradicts an asserted value of a functional relation becomes a
  violation, never a fact.
- Each run rebuilds the wanted set: new derived facts are inserted with `layer = derived`,
  `source_kind = rule`, and a `world_derivation(rule, premise_ids)` proof; live derived facts not in
  the wanted set are invalidated with reason `underived`. Running twice changes nothing.

`conflicts()` is computed on read: two live values of a functional (or inverse-functional) relation
for the same subject (object) whose world intervals overlap, plus §3.6 rule 4 and reasoning
violations.

### 3.10 Decision ledger and drift (++)

Utopia lists decision replay as "in development" and has no code for it. Forge ships it in H1.

- `world_decision(title, outcome, actor, as_of, at, fact_ids[], links{})` is append-only. `links`
  carries forge identities: `spec_key`, `approval_id`, `workflow_run_id`, and A's changeset id
  once it lands.
- `drift(decision)` returns, for each fact it rested on: `unchanged`, `invalidated(reason)` or
  `superseded(by)`, plus `drifted = any(status != unchanged)`. Because facts are immutable, *what was
  believed* is exactly the referenced rows; drift is *what has changed since*.
- This is the hook K uses for continuous spec drift: a spec approval records a decision; a push
  that changes a rested-on fact shows the spec as drifted.

## 4. Phases

| Phase | Scope | Status |
|---|---|---|
| **H1** | Everything in §3 and §5–§10 | Implementation-ready |
| **H2** | Reading in the background, linking to the vocabulary, dates, duplicates, typed values, business rules, removal and measured opinions: **§11 is the design** (#759–#771). Importing standard vocabularies moved to #787 | Approved |
| **H3** | Actions with typed params, grants, preview and an execution gate wired to forge policy + approvals (utopia ADR 0034 proposed, unbuilt); scenarios (what-if on a forked `as_of`); chat with `[n]` citations and the two-axis system prompt; RDF + PROV-O export; ask-the-data (one SELECT, read-only session, 10 s timeout) | Draft |
| **H4** | Incremental reasoning and versioned proofs; parallel extraction with per-task model routing through forge's cost router; bitemporal full text and `at`-aware retrieval; connectors via existing PM adapters | Draft |

## 5. Components (H1)

### 5.1 `packages/world-model/forge_world/`

| Module | Contents | Pure? |
|---|---|---|
| `time.py` | `Precision`, `WorldBound`, `parse_bound(text)`, `bucket_end`, `holds_at`, `held_at` | yes |
| `ledger.py` | `Layer`, `Mood`, `SourceKind`, `RelationKind`, `Statement`, `normalise_phrase`, `dedup_key` | yes |
| `temporal.py` | `compute_ends(facts) -> (closures, conflicts)` | yes |
| `identity.py` | `normalise_name`, `strip_suffixes`, `names_match`, `types_compatible` | yes |
| `extraction.py` | `build_request`, `parse_reply`, `verify(chunk, doc_head, items) -> (accepted, drops)` | yes |
| `governance.py` | `Precedent`, `GateDecision`, `gate(...)` | yes |
| `reasoning.py` | `Axioms`, `derive(facts, relations) -> (derived, violations, capped)` | yes |
| `conflicts.py` | `functional_conflicts(facts, relations)` | yes |
| `decisions.py` | `drift(fact_rows) -> DriftReport` | yes |
| `repository.py` | `WorldRepository(session)`: the only SQL, including the two time predicates | no |
| `service.py` | `WorldModelService(repo, model_client, clock)`: orchestration, transactions | no |

`pyproject.toml` depends on `forge-contracts`, `forge-db`, `forge-knowledge` (chunker only),
`sqlalchemy`, `pydantic`. The package is added to the root `pyproject.toml`, `ruff.toml`,
`MYPY_PACKAGES`, `uv.lock` and `tests/test_versioning.py` (CONTRIBUTING rule).

### 5.2 `forge_contracts`

No changes. The service consumes `ModelClient`, `ModelRequest`, `ModelResponse` as they are.

### 5.3 Database — `packages/db/forge_db/models/world.py`, migration `0041_world_model.py`

All tables are `WorkspaceScopedModel` (UUID id, `workspace_id` CASCADE, `created_at`,
`updated_at`). `recorded_at` is `created_at`.

| Table | Key columns | Mutability |
|---|---|---|
| `world_class` | `key`, `label`, `parent_key`, `disjoint_with` (JSON), `iri`; unique `(workspace_id, key)` | editable, audited |
| `world_relation` | `key`, `label`, `kind`, `domain_class`, `range_class`, six boolean flags, `inverse_of`, `sub_property_of`, `iri`; unique `(workspace_id, key)` | editable, audited |
| `world_entity` | `label`, `type_key`, `type_source`, `described`, `described_in` | label/type editable, audited |
| `world_entity_past` | `entity_id`, `label`, `type_key`, `type_source`: what a thing was until `created_at`, when a person changed it | append-only |
| `world_fact` | `subject_id`, `phrase`, `predicate_key`, `object_id` XOR `value` (CHECK), `layer`, `mood`, `qualifiers` (JSON), `confidence` (CHECK 0–1), `valid_from`, `valid_from_precision`, `valid_to`, `valid_to_precision`, `end_derived`, `end_after_period`, `source_kind`, `actor`, `proposal_id`, `supersedes_id`, `dedup_key`, `invalidated_at`, `invalidated_reason`; partial unique `(workspace_id, dedup_key) WHERE invalidated_at IS NULL`; indexes on subject, object, predicate | **tombstone-only trigger** |
| `world_evidence` | `fact_id`, `source_ref`, `chunk_index`, `quote`, `start_offset`, `end_offset`, `doc_time` | append-only trigger |
| `world_extraction_drop` | `source_ref`, `chunk_index`, `reason`, `item` (JSON) | append-only trigger |
| `world_proposal` | `kind`, `payload` (JSON), `status ∈ {proposed, accepted, rejected}`, `proposer_kind`, `proposer`, `rationale`, `gate` (JSON), `decided_by`, `decided_at`, `decision_reason`, `fact_id` | status transitions once |
| `world_entity_merge` | `survivor_id`, `merged_id`, `actor`, `reason`, `reverted_at`, `reverted_by`, `revert_reason`; partial unique `(workspace_id, merged_id) WHERE reverted_at IS NULL` | revert stamp once |
| `world_derivation` | `fact_id`, `rule`, `premise_ids` (JSON) | append-only trigger |
| `world_decision` | `title`, `outcome`, `actor`, `as_of`, `at`, `fact_ids` (JSON), `links` (JSON) | append-only trigger |

**Tombstone-only trigger** on `world_fact` (Postgres; the repository is the guard on SQLite):

```sql
IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'world_fact is append-only'; END IF;
IF OLD.invalidated_at IS NOT NULL THEN RAISE EXCEPTION 'world_fact % is already invalidated', OLD.id; END IF;
IF (to_jsonb(NEW) - 'invalidated_at' - 'invalidated_reason' - 'updated_at')
   IS DISTINCT FROM (to_jsonb(OLD) - 'invalidated_at' - 'invalidated_reason' - 'updated_at')
THEN RAISE EXCEPTION 'world_fact % may only be invalidated', OLD.id; END IF;
```

The append-only tables reuse `attach_immutability_trigger`. The migration follows 0038's
idempotent pattern (create only what is missing; drop only what it owns) and chains
`down_revision = "0040_self_eval_baseline"` (ADR-0009).

### 5.4 API — `apps/api/forge_api/routers/world.py`

All routes require an authenticated principal and scope by `principal.workspace_id`;
cross-workspace ids are `404`. Reads need `READ`. Times are ISO-8601 query parameters.

| Method | Path | Permission | Purpose |
|---|---|---|---|
| GET | `/world/entities?q=&type=&at=&as_of=&limit=&offset=` | READ | Search by name (`known_as` + label) |
| GET | `/world/entities/{id}?at=&as_of=` | READ | Profile: resolved id, names, facts holding at `at` as known at `as_of` |
| PATCH | `/world/entities/{id}` | WRITE, web session | Rename a thing or change its kind |
| GET | `/world/entities/{id}/changes?since=&until=` | READ | Record-axis events: `asserted`, `invalidated(reason)` |
| GET | `/world/facts?subject=&predicate=&object=&layer=&at=&as_of=` | READ | Fact query with evidence |
| GET | `/world/facts/{id}/why` | READ | The rule that worked a fact out, and the facts it used |
| POST | `/world/facts` | WRITE | Assert a fact as a person |
| POST | `/world/facts/{id}/supersede` | WRITE, web session | Correct a fact |
| POST | `/world/facts/{id}/retract` | WRITE, web session | Invalidate with reason `retracted`; why is kept in the audit record |
| POST | `/world/ingest` | WRITE | Extract facts from a document (503 when no model client is configured — never a fake) |
| GET | `/world/proposals?status=` | READ | Review queue |
| POST | `/world/proposals` | WRITE or RUN_AGENT | Propose a fact |
| POST | `/world/proposals/{id}/decision` | WRITE, not the proposer | Accept or reject |
| GET | `/world/merges?limit=&offset=` | READ | Who merged what, when and why, the undone ones too |
| POST | `/world/merges` / `/world/merges/{id}/revert` | WRITE, web session | Merge / revert entities |
| POST | `/world/derive` | WRITE | Run reasoning; returns counts, capped predicates, violations |
| GET | `/world/drops?limit=&offset=` | READ | What was read and thrown out, newest first |
| GET | `/world/conflicts?at=` | READ | Functional conflicts + unordered successions + violations |
| GET/POST | `/world/ontology/classes`, `/world/ontology/relations` | READ / WRITE | Minimal ontology |
| POST | `/world/decisions` | WRITE or RUN_AGENT | Record a decision and the facts it rested on |
| GET | `/world/decisions/{id}` and `/world/decisions/{id}/drift` | READ | Decision and drift report |

Every mutation emits one audit event through the existing audit store (category `world`, action
`world.<verb>`), with the actor, workspace and ids — never fact text beyond 200 characters.

## 6. Data flow

```
document ──► chunker ──► ModelClient (temp 0) ──► verify ──► facts + evidence ──► temporal close
                                                     └──► drops (rows)
agent / MCP ──► proposal ──► shadow gate ──► person decides ──► fact (proposal_id)
person ──► assert / supersede / retract / merge / revert ──► ledger (+ audit)
derive ──► wanted set ──► insert derived (+ proof) / invalidate underived
read(at, as_of) ──► resolve merges ──► holds_at ∧ held_at ──► facts + evidence
decision(fact_ids, as_of) ──► drift = their status now
```

## 7. Error handling

| Case | Behaviour |
|---|---|
| No model client configured | `/world/ingest` returns 503 with the reason. Never a scripted fallback ("never fake a capability"). |
| Model call fails for a chunk | Drop row `chunk_unextracted`; other chunks continue; the response counts it. |
| Duplicate live fact | Return the existing fact (`created = false`). |
| Update on an invalidated fact | 409. |
| Merge of disjoint classes / self / already merged | 409 with the reason. |
| Proposal decided twice | 409. Decider is proposer → 403. |
| Reasoning cap hit | Predicate listed in `capped`; other predicates complete. |
| State span with equal ends; unknown relation key; key regex fails | 422. |

## 8. Testing

- **Pure modules** (SQLite-free, fast): table-driven tests for every rule in §3 — precision
  buckets, `holds_at`/`held_at` edges, dedup key stability, temporal closing order-independence
  (property: any permutation gives the same ends), every drop reason, suffix stripping and type
  compatibility, every gate branch, each axiom, interval intersection, the asserted-beats-derived
  rule, the depth and cap limits, drift statuses.
- **Repository and service on SQLite** (existing unit lane): append-only behaviour through the
  repository, dedup returning the existing row, supersede order, merge resolution and revert on both
  clocks, proposal lifecycle and the proposer≠decider rule, derive idempotence (second run is a
  no-op), ingest with a scripted `ModelClient` from `forge_agent.testing`.
- **Postgres lane** (`pg_engine` fixture; skipped with a PARKED reason when no Postgres): the
  tombstone trigger refuses updates other than the stamp and refuses a second stamp; the partial
  unique index rejects a concurrent duplicate; the migration upgrades and downgrades cleanly.
- **API**: each route's happy path, 404 across workspaces, 403 for viewer writes and for the
  proposer deciding, 503 for ingest without a model.

## 9. Acceptance criteria (H1)

1. Asserting the same fact twice yields one live row; the Postgres unique index holds under two
   concurrent sessions.
2. `GET /world/facts` with `as_of` before a correction returns the old value; after, the new one;
   `at` selects by world time independently.
3. Ingesting a document with a scripted model writes only statements whose quote is verbatim in the
   chunk; every rejected item is a drop row with its reason; offsets are computed by the server.
4. A functional state relation receiving a later value closes the earlier one with
   `end_derived = true`, independent of insertion order; an unknown-start pair is reported, not
   closed.
5. `agent-runner` can create a proposal and cannot decide one; a member cannot decide their own;
   accepting writes a fact carrying `proposal_id`; every proposal carries the shadow gate verdict.
6. `derive` writes symmetric, inverse, sub-property and transitive consequences with proofs, never
   overrides an asserted fact, and a second run changes nothing.
7. A decision recorded on three facts reports `drifted = true` after one of them is superseded,
   naming the successor.
8. Updating any `world_fact` column other than the stamp raises on Postgres.
9. `make lint`, `make typecheck` and `make test` pass with the new package registered.

## 10. What H1 deliberately does not do

- Call a model for anything except extraction.
- Auto-apply any proposal (shadow gate only).
- Import OWL or ship ontology packs (H2; schema.org is CC BY-SA, see ADR-0010).
- Provide a UI. The web surface is J's (`/knowledge` world tab) once the API is stable.
- Copy utopia prompt text, code, or documentation (ADR-0010). The extraction prompt in
  `forge_world/extraction.py` is written from the contract in §3.7.

## 11. H2 design

**Status:** H2 approved, 2026-12-10.

Covers #759 to #771. Each part says what is stored, which API and screens change, what happens on
failure and how it is tested. Where §3 and this section disagree about H2 behaviour, this section
wins. New code uses the `scf_` package names.

### 11.1 Decisions this design follows

Made by the owner:

1. Reading synced documents is **off by default, switched on per source, with a daily limit**.
2. **Only an admin** can remove a fact for good, and a removal leaves a record.
3. **Nothing is accepted without a person** until SCF's opinions meet ADR-0021's bar.
4. A person decides what an agent suggests. That rule is not loosened.
5. This design comes before any H2 code.

Rules for every part:

- **R1. One review queue.** Everything H2 suggests is a `world_proposal` row. `kind` is one of
  `fact`, `link`, `merge`, `vocabulary`, `withdraw`. Each kind has one function that applies an
  accepted suggestion. SCF's own suggestions use the proposer `scf:<job>`.
- **R2. The opinion comes from SCF.** The gate's verdict and confidence are produced by SCF (#766).
  `POST /world/proposals` and `world_propose` take neither; a value sent is ignored.
- **R3. Only a signed-in person decides.** Deciding a suggestion, undoing a link, merging, changing
  a rule and removing a fact need a web session (`Principal.auth_method == "session_jwt"`), through
  the dependency #750 adds. Any other credential gets `403`. The decider still differs from the
  proposer.
- **R4. Text is checked before it is stored.** `redact_secrets` runs on a document before it is cut
  into pieces, and again in the repository on every quote, statement, value, rationale and thrown-out
  item. Quotes are therefore verbatim in the checked text, and their positions refer to it.
- **R5. The ledger refuses bulk removal as well as row removal.** Every append-only world table has a
  `BEFORE TRUNCATE` statement trigger beside its row trigger.
- **R6. A document is data.** A model call made by H2 is given no tools. Its reply can only become
  facts, thrown-out items, opinions or suggestions (ADR-0014).
- **R7. A model call never happens inside a database transaction.**
- **R8. One writer at a time.** Background work is claimed by a conditional `UPDATE` that sets a
  lease and commits. A job never holds a row lock while it works. A claim whose lease has passed can
  be taken again.

### 11.2 Build order

H1 work that comes first: #746 (Postgres tests), #747 (missing tests), #748 (one copy of a new
thing), #749 (rules follow merges), #737 (quotes kept when a fact is closed), #750 (person or agent),
#752 (rules tool) and #754 (edit the vocabulary).

| Step | Issue | Why here |
|---|---|---|
| 1 | #760 read in the background | Everything else needs documents and facts. Includes R4, R5 and R8. |
| 2 | #759 remove for good | Before real documents are read widely. Needs #750. |
| 3 | #761 versions | Uses step 1's document table. |
| 4 | #764 dates | Better facts before they are linked. |
| 5 | #762 link phrases | Needs #737, #749. Adds R1's kinds. |
| 6 | #763 review links | Needs #754 and step 5. |
| 7 | #768 rules after changes | Needs step 5's links. |
| 8 | #765 duplicates | Needs step 1's job table. |
| 9 | #769 typed values | Needs #754. |
| 10 | #770 business rules | Needs steps 5 and 9, and #752. |
| 11 | #766 second opinion | Includes R2. Can move earlier: the sooner it runs, the sooner it has 50 decisions. |
| 12 | #771 queues and jobs | Shows what steps 1 to 11 made. |
| 13 | #767 accept the easy ones | Last. Built switched off; the owner decides. |

One pull request per issue. Migration numbers are taken at merge (ADR-0009). New tables and routes
are declared in `tests/security/tenant_matrix.py` and `tests/security/route_matrix.py`.

### 11.3 Tables and columns

All new tables are `WorkspaceScopedModel`.

| New table | Columns | Changes to a row | Step |
|---|---|---|---|
| `world_document` | `knowledge_source_id` null, `source_ref`, `path`, `version`, `content_hash`, `text` null, `doc_date`, `doc_date_precision`, `doc_date_words`, `status`, `attempts`, `next_attempt_at`, `lease_until`, `error`, `pages`, `facts`, `drops`, `model`, `input_tokens`, `output_tokens`, `cost_usd`, `deleted_at`, `deleted_by`; unique `(workspace_id, source_ref, version)` | editable | 1 |
| `world_allowance` | `bucket`, `day`, `used`; unique `(workspace_id, bucket, day)` | editable | 1 |
| `world_job` | `kind`, `dirty_at`, `ran_at`, `lease_until`, `attempts`, `next_attempt_at`, `error`, `input_tokens`, `output_tokens`, `cost_usd`; unique `(workspace_id, kind)` | editable | 1 |
| `world_removal` | `request_id`, `target_table`, `target_id`, `actor`, `reason_kind`, `fingerprints` (JSON); unique `(target_table, target_id)` | append-only | 2 |
| `world_phrase_link` | `kind` (`relation`/`class`), `phrase_norm`, `target_key`, `inverse`, `target_fingerprint`, `state` (`active`/`stale`), `decided_by`, `proposal_id`; unique `(workspace_id, kind, phrase_norm)` | editable, audited | 5 |
| `world_fact_link` | `open_fact_id`, `typed_fact_id`, `phrase_link_id`; unique `(open_fact_id, typed_fact_id)` | append-only | 5 |
| `world_check` | `kind` (`phrase`/`vocabulary`/`pair`/`fact`/`conflict`), `key`, `verdict`, `reason`, `proposal_id`, `decided_by`; unique `(workspace_id, kind, key)` | editable | 5 |
| `world_entity_vector` | `entity_id` unique, `text_hash`, `embedding` `Vector(1536)`; HNSW cosine index | editable | 8 |
| `world_rule` | `key`, `name`, `definition` (JSON), `enabled`, `version`; unique `(workspace_id, key)` | editable, audited | 10 |
| `world_opinion` | `proposal_id` unique, `verdict`, `confidence`, `reason`, `model` | append-only | 11 |

`world_check` remembers questions already answered, so nothing is judged or offered twice. Its `key`
is a hash of ids and of what was judged, so a change to the facts makes a new key.

| Existing table | New | Step |
|---|---|---|
| `world_evidence` | `document_id` null | 1 |
| `world_fact` | `removed_at`; reason `removed` | 2 |
| `world_fact` | reason `unstated` | 3 |
| `world_fact` | `known_on`, `known_on_precision`; precisions `quarter`, `week` | 4 |
| `world_proposal` | CHECK on `kind` | 5 |
| `world_relation` | `asymmetric`, `irreflexive` | 7 |
| `world_relation` | `value_type`, `value_unit`, `value_choices` (JSON) | 9 |
| `world_fact` | `value_norm` (JSON) null | 9 |

Every new column is null or has a default that keeps today's behaviour, so no migration rewrites a
fact.

### 11.4 Background work

The worker's beat runs one sweep every 60 seconds. It claims due `world_document` and `world_job`
rows (R8) and starts one Celery task for each.

- **Job kinds.** `refresh` (no model: rules, closing, links, contradictions), `link`, `duplicates`,
  `opinion`, `fact_check`.
- **Marking work.** The last statement of every transaction that changes the ledger sets `dirty_at`
  on the workspace's job rows. A job is due when `dirty_at > ran_at`. It sets `ran_at` to the time it
  was **claimed**, so a change made while it ran makes it due again. A burst of changes becomes one
  run, at most once a minute.
- **Model.** The cheap tier, resolved as `run_lessons` does, with effort `low`, temperature 0 and
  `max_tokens` 4,096.
- **Cost.** `UsageMeter` records every call under phase `world_<job>`, with request id
  `world_<job>:<row id>:<attempt>:<call>`. Totals are added to the row. A model with no price costs 0
  there, so #760 also adds price rows for the default cheap models.
- **Retries.** Three, after 1, 5 and 25 minutes. Then the row is `failed`, with a reason a person can
  read. Writes are safe to repeat: the live-fact index already refuses a duplicate, and #760 makes
  evidence unique on `(fact_id, document_id, chunk_index, start_offset)`.

Rejected: a queue table for each job (five near-copies), and a debounce timer (the once-a-minute
sweep already collapses a burst).

**Daily limit.** The unit is a **page**: one model call over at most 6,000 characters, about 1,000
words. `world_allowance` is raised by one statement,
`UPDATE … SET used = used + n WHERE used + n <= limit`; no row changed means the limit is reached. Two
workers therefore cannot pass it together. The day is UTC. Buckets are `source:<id>` for reading and
`upkeep` for the jobs that call a model. Both limits start at 0, which is off. The screens suggest 100
pages a day for a source and 50 calls a day for upkeep. Only an admin can change a limit.

#### What reading costs

One page is one call: about 3,000 tokens in (instructions 700, start of the document 375, names 300,
page 1,500) and 1,500 out (10 to 20 statements; never more than 4,096).

| Reading | Calls | Tokens in | Tokens out | Cost |
|---|---|---|---|---|
| A 3-page document | 3 | 9,000 | 4,500 | $0.003 |
| One changed paragraph | 1 | 2,000 | 500 | less than $0.001 |
| An unchanged document | 0 | 0 | 0 | 0 |
| 100 pages, the suggested daily limit | 100 | 300,000 | 150,000 | $0.11 |
| SCF's own documentation, once (177 files) | 368 | 1.1 million | 0.55 million | $0.39 |

Upkeep adds about 10 to 20%. These are estimates at four characters a token, with no thinking tokens,
priced at $0.10 in and $0.50 out per million (the Claude cheap tier in SCF's price table). A model
costing $1 and $5 is ten times as much. Nothing was measured; #760 reports the real figures from its
first source, beside this table.

### 11.5 Read new and changed documents in the background (#760)

**Stored.** `world_document` (status `pending`, `running`, `done`, `failed`, `cancelled`, `waiting`
for the limit, `deleted`), `world_allowance`, `world_job`, `world_evidence.document_id`.
`KnowledgeSource.config.world = {"pages_per_day": 0, "versions_kept": 5}`; `pages_per_day` above 0
means on.

**How it works.**
1. `_reconcile` reports the paths it wrote. For a source that is on, the worker queues a row for each
   path whose text hash is new. Only documents are queued: Markdown, plain text, readme, spec and
   policy files, and tracker issues. Never code, and never commits. Search does not wait for this.
2. Switching a source on queues its current documents, newest first.
3. The task reserves all the document's pages at once. If they do not fit, the row is `waiting` until
   the next day. A document with more pages than the whole limit fails and says so. The cap is 200,000
   characters.
4. It loads the workspace's names once, calls the model page by page without a transaction, and keeps
   the checked replies in memory. One last transaction writes all facts and sets `done`. A half-read
   document therefore never exists. The task's limit is 30 minutes and its lease 35. A retry starts the
   document again and uses its pages again.
5. A statement repeated three times in a reply is cut off there; the rest is dropped as
   `repeated_reply`.

**API.** `GET` and `PUT /knowledge/sources/{id}/reading` (`PUT` is admin);
`GET` and `PUT /world/settings/upkeep` (`PUT` is admin); `GET /world/documents?source=&status=`.
`POST /world/ingest` stays as it is and also records a `world_document` row with no source.

**Screens.** The source card gets a switch, the daily limit, today's use, and the cost so far.

**On failure.** A failed page fails the document's attempt; §11.4 retries it. A restarted worker lets
the lease pass and the row is claimed again. No model configured: the source shows that, and no row
is spent.

**Tests.** The seven criteria in #760. Postgres: two sessions racing for the last pages, and two runs
of one document giving one set of facts. A scripted reply asking for a tool changes nothing.

### 11.6 Remove a fact for good (#759)

**The rule, and ADR-0004.** Nothing is deleted. A removal **blanks the words in place, once, and the
database will not do it without a record**. ADR-0004 is amended to allow this second one-way stamp.

Rejected:
- *Deleting the rows.* Decisions, proofs and past reads point at them, and the trail would have holes.
- *Encrypting each fact and deleting its key.* It would also cover backups, but search, duplicate
  checks and every read would have to decrypt, for all facts, for ever.
- *Moving the words to another table.* Every query changes, and that table still needs this rule.

**Stored.** For each row blanked, one `world_removal` row: which row, who, when, and a kind of reason
(`personal_data`, `agreement_ended`, `added_by_mistake`, `other`). There is no free-text reason,
because people would type the removed words into it.

**What the database enforces.** World tables get their own guard function in place of the shared
immutability function, which the audit record also uses and which stays as it is. `DELETE` and
`TRUNCATE` always raise. An `UPDATE` is allowed only when:
- it changes only the columns named in that table's trigger arguments, and sets each to its blank;
- a `world_removal` row naming that table and row already exists; and
- on `world_fact`, it also sets `removed_at`, once.

| Table | Blanked |
|---|---|
| `world_fact` | `phrase` and `value` to `[removed]` (`value` even when the fact pointed at a thing, so the either-or check still holds), `predicate_key`, `object_id`, `value_norm` to null, `qualifiers` to `{}`, all dates to unknown, `dedup_key` to `removed:<id>`. A live fact is also invalidated with reason `removed`. |
| `world_evidence` | `quote`, `source_ref` to `[removed]`, `doc_time`, `document_id` to null |
| `world_extraction_drop` | `item` to null, `source_ref` to `[removed]` |
| `world_proposal` | `payload` to `{}`, `rationale` and `decision_reason` to `[removed]` |
| `world_opinion`, `world_decision`, `world_entity_merge` | their free text, when it repeats the words |

Not append-only, so plainly edited or deleted: `world_document.text` (the quote is masked in every
version), `world_entity.label` (when a name is removed), `world_entity_vector`, `world_check.reason`,
and a `world_phrase_link` whose phrase no live fact uses.

**What one removal covers.**
- The fact, every earlier and later version of it, and identical copies in other layers.
- Every worked-out fact whose proof uses one of those, at any depth.
- Every quote of those facts, and each thrown-out item, suggestion, stored document and search passage
  that contains one of the quotes.
- The workspace's cached API responses (`idempotency_key`).
- Other facts sharing only the same **value** are listed unticked, for the admin to add.

A search passage is rewritten through the knowledge store: index the masked passage, then delete the
old one, so the BM25 statistics stay right.

**How it stays away.** Each `world_removal` row keeps fingerprints, not words: an HMAC, under a subkey
of the instance secret, of the statement's identity and of each quote (lower case, single spaces),
with the quote's length in words. A quote under five words is fingerprinted with its neighbours up to
five. Sync and reading slide a window of each length over new text and mask a match before cutting it
up. `insert_fact` refuses a statement that matches; a person gets `409`.

**API.** `GET /world/facts/{id}/removal` previews: counts per table, the facts covered, the optional
ones, and a hash of the set. `POST` takes the reason kind, the ticked facts and that hash. Admin, web
session only (R3). One audit entry, with ids and counts. From this step on, all `world.*` audit
entries carry ids and no words.

**Screens.** "Remove for good" in the fact's menu, for admins. The dialog lists what goes, says it
cannot be undone and what it cannot reach, and asks for the word "remove". A read at a past moment
shows "Removed", with the date and the kind of reason.

**What it cannot do** (the dialog says the first three):
- Backups taken before the removal still hold the words. Restoring one brings them back, and the
  removal has to be repeated.
- The original file is not changed. Whoever owns it must edit it.
- Run transcripts, pull requests and logs where an agent already used the fact keep it, and so does
  the model provider under its own terms.
- Audit entries written before this step keep up to 200 characters. They are chained, so they cannot
  change.
- The same information in other words is not recognised.
- The fingerprints belong to the instance secret. After that secret changes, a document that still
  holds the words and is read again needs its facts removed again.

**On failure.** Everything in Postgres is one transaction: all or nothing. If the set changed since
the preview, `409` with a new preview.

**Tests.** Postgres: put a marker in every place above, remove, and search every text and JSON column
of every world table, the search passages and the cache for it. Blanking without a record raises;
blanking twice raises; changing any other column raises; `TRUNCATE` raises. Reading the document
again brings back neither the fact nor the passage. A member, an admin's API key and an agent each get
`403`. The audit chain still verifies.

### 11.7 Keep versions of a document (#761)

**Stored.** One `world_document` row per version. `versions_kept` per source (default 5, admin, 1 to
50): the text of older ones is blanked, except one that a live fact quotes.

**How it works.** Reading a new version sends only the paragraphs that changed. After it is `done`,
and in the same transaction, a fact is withdrawn (reason `unstated`) when **all** of these hold:
1. none of its quotes appears, ignoring spacing, in the current version of any document not deleted;
2. every row of its evidence comes from a document, and no person entered, corrected or accepted it;
3. it has no end. A fact that a later value ended is history, not a mistake.

Asking whether the quote is still there, not whether the model said it again, means a model's mood
never withdraws a fact.

**Deleting.** The document's passages leave search at once, and facts that only it supported are
invalidated as `source_deleted`. Its path stays out of later syncs. Undo, for 30 days, indexes the
stored text again and asserts those facts again as new rows. After 30 days the text is blanked. A
document gone from its source counts as deleted only where `_reconcile` really removes its path; a
failed, partial or empty sync never gets there. It is kept for 30 days the same way, and returns by
itself if the source has it again.

**API.** `GET /world/documents/{id}`; `GET /world/documents/{id}/versions`;
`DELETE /world/documents/{id}` and `POST /world/documents/{id}/restore` (write access, web session).
Evidence gains `document_id`.

**Screens.** A quote opens its version, scrolled to it. A document's page lists versions and the facts
read from it. Deleting offers Undo.

**On failure.** Reading the new version failed: nothing is withdrawn, and the last good version stays
current.

**Tests.** The seven criteria in #761; two documents stating one fact, where one drops it (Postgres);
a scripted model that repeats nothing from an unchanged paragraph withdraws nothing.

### 11.8 Link phrases and kinds to the vocabulary (#762)

**Stored.** `world_phrase_link`, `world_fact_link`, and `link` suggestions.

**How sure it must be.** A phrase equal to a relation's key or label, or to one already linked, is
linked without asking. **Everything else waits for a person, once per phrase.** This follows decision
3. `world_check` (`phrase`) remembers the model's answer, so a phrase costs one call ever.

**How it works.**
1. The `link` job collects phrases with no link, 30 to a call, each with three quotes and the
   vocabulary. It answers: which relation or none, same or opposite direction, and why. A match
   becomes a suggestion `{kind, phrase, target_key, inverse}`.
2. Words for kinds arrive the same way. The reading prompt is extended to return "X is a Y" as a
   statement with the phrase `is a` and the value Y.
3. The `refresh` job rebuilds, as `derive` does: every live open fact whose phrase has an active link
   wants one typed fact, with the same words, mood, dates and evidence, and the two ends swapped when
   `inverse`. Missing ones are inserted and recorded in `world_fact_link`; ones no longer wanted are
   invalidated as `underived`.
4. Reads leave out an open fact that has a live typed copy. Evidence for a typed fact includes that of
   its open facts.
5. A kind link sets `type_key`, unless a person set it.

Temporal closing then works on typed facts as it does today, so a linked lasting state ends the older
value and a plan never does. Undoing a link deletes it; the next refresh withdraws the typed facts and
the open ones show again. Nothing is lost, because the open fact was never changed.

Rejected: superseding the open fact with the typed one. When two documents agree, undo could not tell
which words came from which.

**API.** Suggestions use `GET /world/proposals?kind=link` and the decision route, which takes an
optional `target_key` and `inverse` for "accept, but as this". `GET /world/links`;
`DELETE /world/links/{id}` undoes one.

**Screens.** A fact shows its relation, and its own words beneath. The queue is §11.9's.

**On failure.** A failed call leaves the phrases unlinked and is retried. A `target_key` not in the
vocabulary is dropped.

**Tests.** The seven criteria in #762. `packages/evaluation` gets 100 or more labelled phrases with
recorded replies, about a third of which match nothing. Floors: precision 0.95, recall 0.70. Raising
them is the builder's choice; lowering them is the owner's.

### 11.9 Review links, and suggest what is missing (#763)

**Stored.** `world_check` (`vocabulary`). `target_fingerprint` is a hash of the relation's or kind's
label, kind, ends and flags.

**How it works.**
- **Editing the vocabulary** recomputes the fingerprint. Links made from a model's suggestion whose
  fingerprint differs become `stale` and return to the queue; they keep working meanwhile. A link a
  person chose or changed stays active. If the target is gone, the link is undone and its phrase
  queued again, whoever chose it.
- **Implies** is the existing `sub_property_of`. `derive` already makes and withdraws the implied
  facts; this adds its screen and its tests.
- **Missing vocabulary.** A phrase that matched nothing, with at least five live facts from at least
  two documents, becomes a `vocabulary` suggestion: a key, a label, a kind and three quotes. Accepting
  creates the relation or kind and links the phrase. A rejected one returns only when its facts have
  doubled.

**API.** `GET /world/proposals?kind=&sort=uses`, where link and vocabulary suggestions carry `uses`
and `quotes`.

**Screens.** A "Links" tab: most used first, with quotes and "affects N facts"; Accept, Change, Reject.

**On failure.** Accepting a target deleted since gives `409`, and the suggestion is closed.

**Tests.** The five criteria in #763, including: editing one relation marks only its own links.

### 11.10 Dates (#764)

**Stored.** `world_document.doc_date*`; `world_fact.known_on` and `known_on_precision`.

**How it works.**
- **Document date.** In order: the caller's; a front-matter `date`, `published` or `updated`; a date in
  the heading or the first five lines. If two of the last two disagree, there is none. Never the
  upload, sync or commit date. `doc_date_words` keeps what it came from.
- **Relative words.** The model copies the words into `from` or `to` and never works them out. A pure
  function in `time.py`, in English, resolves them against the document date: last, this and next
  year, quarter, month and week; N years, quarters, months, weeks or days ago or from now; yesterday,
  today, tomorrow; "currently" and "now" give no start. The precision is that of the words: "last
  year" is a year. "Recently" and "soon" stay unknown.
- **Known true on.** A document fact with no start, from a dated document, gets `known_on`. It holds
  from that day until its end. Before that day SCF does not know, and the read says so. `compute_ends`
  ignores `known_on`, so such a fact never ends another. A document dated earlier that states the same
  fact supersedes it with the earlier `known_on`. Facts recorded before this step have no `known_on`
  and read as today.

```
holds_at(f, at) = (f.valid_from is None or f.valid_from <= at)
                  and (f.valid_from is not None or f.known_on is None or f.known_on <= at)
                  and (f.valid_to is None or at < f.valid_to)
```

**API.** Facts carry `known_on` and `known_on_precision`. The thing's profile adds `unknown`: facts
whose `known_on` is after `at`. The MCP tools match.

**Screens.** "Known true on 3 May 2026", apart from "Since 3 May 2026".

**On failure.** Words it does not know stay unknown, as today.

**Tests.** A table of 30 or more cases; every criterion in #764; #747's check that SQL and Python
agree, with the new case added.

### 11.11 Suggest duplicates (#765)

**Stored.** `world_entity_vector`, `world_check` (`pair`), and `merge` suggestions.

**How it works.** For each thing that changed, the `duplicates` job:
1. finds the ten nearest by vector (name, kind and first facts, embedded with the knowledge embedder),
   plus names that match by the existing rules or as initials. The index does the search, so a new
   thing is never compared with all the others. With no embedder it uses names only, and says so;
2. drops pairs that `merge` would refuse, and pairs already in `world_check`;
3. asks the model about each remaining pair, with both sets of facts and the workspace's five most
   similar past decisions: `same`, `different` or `unsure`, and why;
4. suggests a merge for `same` and `unsure`, with the reasons and quotes. `different` is remembered.

"Also known as", "formerly" and "Name (ABC)" are read by pattern from the quote. If the other name
belongs to nothing else it becomes a `known_as` fact with that quote; otherwise it is a merge
suggestion. A rejected pair's key covers both things' facts, so it returns only when they change by
three or more facts.

**API.** `GET /world/proposals?kind=merge`. Accepting calls the existing merge, with its refusals.

**Screens.** The two things side by side, with the reasons; Same, Different.

**On failure.** No embedder or a failed call: name matches only, and they say the model did not check.

**Tests.** The seven criteria in #765. 50 or more labelled pairs with recorded replies, with
lookalikes; floors: precision 0.90, recall 0.70. Postgres, 10,000 things: the query plan uses the
index.

### 11.12 A second opinion, measured (#766)

**Stored.** `world_opinion`: verdict `accept`, `reject`, `unsure` or `none`; confidence; reason;
model.

**How it works.** The `opinion` job gives the model the suggestion, its quote (marked as data), what
it would change, and similar past decisions; not who suggested it. The result feeds the existing
`gate()`, whose decision is stored in `world_proposal.gate` (R2). Deciding first closes the question:
an opinion that arrives later is stored as `none`. **Nothing is accepted or rejected because of it.**

Until the suggestion is decided, the API says only whether an opinion is recorded; `gate` is hidden
too. Afterwards both are shown.

**The measure**, per kind of suggestion, over the latest 200 counted:
- `n`: suggestions a person decided where the gate said it would have accepted;
- `agreed`: those the person accepted;
- `bound`: the lower end of the two-sided 95% Wilson interval;
- `meets_bar`: `n >= 50 and bound >= 0.95`.

Only people's decisions count. Fifty is the minimum, not enough by itself: the bound first reaches
95% after **73 agreements in a row**, or 109 of 110. The function goes beside #615's, and is shared
with it, whichever is built first. Agreement on rejections is reported, but does not count, because
#767 only accepts.

**API.** `GET /world/agreement`. Proposals gain `opinion`.

**Screens.** The opinion and reason appear after the person decides. Settings shows the table.

**On failure.** `none`; deciding works as ever.

**Tests.** The six criteria in #766. A fixed set of quotes with and without instructions in them,
scripted, checks that the quote reaches the model as data and the reply is read the same. A test of
the bound against known values (73 of 73 passes; 72 of 72 does not).

### 11.13 Accept the easy ones (#767)

**Stored.** `Workspace.settings.world_auto_accept = {"fact": false, "link": false}`.

**Always a person:** `merge`, `vocabulary`, `withdraw`; anything that would end or contradict a fact a
person entered; a kind conflict; a suggestion whose quote was masked. Only `fact` and `link` can be
switched on, only by an admin, and only while `meets_bar` is true for that kind.

**How it works.** When the opinion is recorded and the gate says accept, the job accepts through the
normal function, with `decided_by = "policy:world-auto@<digest>"` (ADR-0021) and the numbers at that
moment in `gate`. One in ten, chosen by a hash of the suggestion's id, is left for a person with its
opinion hidden; those are what keep the measure fed. SCF only ever accepts; it never rejects.

**The fuse.** A person reversing an automatic decision (retracting or correcting the fact, or undoing
the link), or rejecting a sampled one, within seven days is a reversal. The second in seven days
switches that kind off. So does `meets_bar` becoming false. The check and the switch take the
workspace row's lock, so two workers agree. The inbox says so, and switching on again is an admin's
choice.

**API.** `GET` and `PUT /world/settings/auto-accept`; `409` with the numbers when the bar is not met.

**Screens.** A switch per kind, with the numbers. Automatic decisions are marked, and can be listed.

**On failure.** Anything unexpected leaves the suggestion for a person.

**Tests.** The six criteria in #767; a hash-chosen sample; the fuse on Postgres with two workers.
The issue stays open until the owner has seen the report.

### 11.14 Run the rules after changes, and find wrong facts (#768)

**Stored.** `world_relation.asymmetric` and `irreflexive`; `world_check` (`conflict`, `fact`);
`withdraw` suggestions.

**How it works.**
- **Refresh**, in order: links (§11.8), closing, `derive`, contradictions. Each already gives the same
  result when repeated. `POST /world/derive` still runs it at once.
- **New contradictions**, worked out on read like today's, and never from a plan: `both_ways`
  (`asymmetric`, and both directions hold), `self` (`irreflexive`), `wrong_kind` (an end is not its
  relation's kind or below), `exclusive_kinds` (two kinds that exclude each other), and the existing
  stated-against-worked-out.
- **Dismissing** stores the hash of the contradiction's kind and fact ids.
- **Wrong facts.** The `fact_check` job takes doubtful facts, ten to a call: confidence under 0.6, or
  in a contradiction, or with a quote that names neither end. The model says whether the quotes
  support each. A "no" is a `withdraw` suggestion with the reason. Each fact is checked once.

**API.** `GET /world/conflicts` gains the kinds and a `key`; `POST /world/conflicts/{key}/dismiss`.

**Screens.** The contradictions panel gains the kinds and Dismiss.

**On failure.** A failed refresh changes nothing and is retried; the jobs screen shows why.

**Tests.** The five criteria in #768; one case per contradiction, plus one for a plan; a burst of 100
changes ends in the state one run gives.

### 11.15 Numbers, amounts, dates and yes or no (#769)

**Stored.** `world_relation.value_type` (`text`, `number`, `amount`, `date`, `boolean`, `choice`),
`value_unit`, `value_choices`. `world_fact.value_norm`, such as `{"type": "amount", "n": "120",
"unit": "g"}`; numbers are decimal strings. `value` keeps the original words.

**How it works.** A pure `values.py` parses at write time, when the fact's relation has a type.
`value_norm` takes the place of `value` in the duplicate key and in comparisons when present.
- Units convert only by exact factors, from a fixed table (length, mass, time, data size). Currencies
  never convert: two currencies are two values.
- A value that cannot be read, or reads two ways ("1,200", "03/04/2026"), stays as text with
  `value_norm = {"type": "unread"}`, and is shown as such.
- Changing a relation's type changes nothing already recorded. Those facts read as before until they
  are stated again.

**API.** Relations and facts gain the fields. `world_facts` and `world_entity` (MCP) return them.

**Screens.** Values line up with their unit; hovering shows the words. The editor offers a control for
the type.

**On failure.** Kept as text. Never lost, never refused.

**Tests.** A table of 40 or more cases with refusals; the migration on Postgres, reading the same
facts before and after.

### 11.16 Business rules (#770)

**Stored.** `world_rule.definition`:

```json
{"class": "supplier",
 "when": {"match": "all", "conditions": [{"field": "owes.sum", "op": "gt", "value": 10000}]},
 "then": {"label": "at risk"},
 "include_plans": false}
```

**How it works.**
- `when` is the existing `ConditionGroup` in `scf_contracts.conditions`, which nests. It gains
  `"none"` beside `"all"` and `"any"`, so that "not" can be said. It is data: field names come from a
  list and nothing is executed.
- A field is a relation's key (its values), or the key with `.count`, `.sum`, `.min`, `.max`,
  `.first` (earliest start) or `.last`. A relation to a thing compares ids. Dates compare as dates.
- `then` is a label, or a fact: a relation and a value. The refresh job writes each as a `derived`
  fact with proof `rule:<key>` and its premises, so matches go when their facts do. A label is a value
  of the system relation `label`.
- Saving refuses, with the reason: an unknown class, relation or field; an operator that does not fit
  the type; text where a number belongs; and a rule whose result feeds itself, directly or through
  others.
- At most 10,000 things and 30 seconds a rule. Beyond either the rule writes nothing new, and says so.

**API.** `GET` and `POST /world/rules`; `PUT` and `DELETE /world/rules/{key}`;
`POST /world/rules/preview`; `GET /world/rules/{key}/matches?at=&as_of=`, worked out on read. Changes
are for people (R3) and audited. MCP: `world_rules` lists them; `world_rule_matches` takes a rule or a
thing, by page.

**Screens.** A list, and a form of rows joined by all, any and none. "Preview" shows the matches and
must be opened before a rule can be switched on.

**On failure.** One rule failing does not stop the others. Switching a rule off withdraws its facts at
the next refresh.

**Tests.** The eight criteria in #770. A condition value holding SQL is compared as text.

Rejected: an expression language. Conditions plus six totals meet every criterion, and they can be
checked and shown as a form.

### 11.17 Queues, inbox and jobs (#771)

**Stored.** Nothing new.

**API.**
- `GET /world/queue`: a count for each of suggestions, duplicates, links, contradictions,
  low-confidence facts (under 0.6) and failed readings. Their lists are the existing routes, oldest
  first, by page.
- `POST /world/proposals/decisions`: up to 100, each in its own savepoint with its own audit entry,
  and one result each.
- `GET /world/jobs`: documents, jobs and syncs, with state, reason and cost;
  `POST /world/jobs/{kind}/{id}/retry` and `/cancel` (admin). A cancelled reading stops at the next
  page and, since facts are written at the end, leaves nothing behind.
- `GET /world/activity`: the `world.*` audit entries, by page.
- Inbox kinds `world_review` (one item per workspace, "14 suggestions and 3 duplicates", for people
  who may decide) and `world_alert` (the limit stopped a source, a source failed three times in a row,
  the fuse went). An alert's id holds the source and the day, or the event, so it appears once.

**Screens.** Queue tabs with counts on the World page, with multi-select; a Jobs page under Knowledge;
Recent changes on the World page.

**On failure.** In a bulk decision, one that fails is reported and the rest stand.

**Tests.** The six criteria in #771.

Rejected: the `knowledge` approval gate that ADR-0005 planned. The inbox now reads what is waiting
from where it is recorded, so a second record would have to be kept in step. ADR-0005 is amended.

### 11.18 What H2 does not do

- Reach backups, transcripts or the original files when a fact is removed (§11.6).
- Read code, commits, scans, recordings, or dates in any language but English.
- Accept a merge, a vocabulary change or a withdrawal without a person, ever.
- Convert currencies.
- Actions, scenarios, chat and export: H3 and H4, designed in #772.
