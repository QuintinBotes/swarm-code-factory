# H — World model (utopia++)

**Date:** 2026-11-07
**Status:** Built: H1, H2 (§11, approved 2026-12-10), and H3 and H4 as far as §12 designs them
(approved 2026-12-22). Two parts are built but not in use: #767 is off until the owner approves it,
and #788 waits for a Chinese reader. Not built: actions, incremental reasoning and the other parts
§12.18 leaves out.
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
| **H1** | Everything in §3 and §5–§10 | Built |
| **H2** | Reading in the background, linking to the vocabulary, dates, duplicates, typed values, business rules, removal and measured opinions: **§11 is the design** (#759–#771). Importing standard vocabularies moved to #787 | Built; #767 is off until the owner approves it |
| **H3** | Actions with typed params, grants, preview and an execution gate wired to forge policy + approvals (utopia ADR 0034 proposed, unbuilt); scenarios (what-if on a forked `as_of`); chat with `[n]` citations and the two-axis system prompt; RDF + PROV-O export; ask-the-data (one SELECT, read-only session, 10 s timeout). **§12 is the design**, without the actions (§12.18) | Built, without the actions |
| **H4** | Incremental reasoning and versioned proofs; parallel extraction with per-task model routing through forge's cost router; bitemporal full text and `at`-aware retrieval; connectors via existing PM adapters. **§12 is the design**, for past search and connectors (§12.18) | Past search and connectors built |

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
| `world_auto_accept` | `kind` (`fact`/`link`), `enabled`, `set_by`, `set_at`, `stopped_at`, `stopped_why`; unique `(workspace_id, kind)` | editable, audited | 13 |

`world_check` remembers questions already answered, so nothing is judged or offered twice. Its `key`
is a hash of ids and of what was judged, so a change to the facts makes a new key.

| Existing table | New | Step |
|---|---|---|
| `world_evidence` | `document_id` null | 1 |
| `world_fact` | `removed_at`; reason `removed` | 2 |
| `world_fact` | reason `unstated` | 3 |
| `world_fact` | `known_on`, `known_on_precision`; precisions `quarter`, `week` | 4 |
| `world_proposal` | CHECK on `kind` | 5 |
| `world_proposal` | `reversed_at` null | 13 |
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

**Stored.** `world_auto_accept`: `kind` (`fact`/`link`), `enabled`, `set_by`, `set_at`, `stopped_at`,
`stopped_why`; one row per workspace and kind, and no row means off. And `world_proposal.reversed_at`.
Not in `Workspace.settings`: other settings save that whole value at once, and an old copy could
switch a kind on again that had just stopped itself.

**Always a person:** `merge`, `vocabulary`, `withdraw`; how a database's tables and columns are read;
a suggestion that would end or replace any stated fact, or would add a contradiction; one that states
what is known already; a kind conflict; a link of words that were linked before; a suggestion with a
masked, removed or unsure part. Only `fact` and `link` can be switched on, one at a time, only by an
admin who is signed in on the web, and only while `meets_bar` is true for that kind.

**How it works.** When the opinion is recorded and the gate says accept, the job accepts through the
normal function, with `decided_by = "policy:world-auto@<digest>"` (ADR-0021) and the numbers at that
moment in `gate.automatic`. The acceptance is tried first and undone if it turns out to be one of the
above. One in ten of those that pass, chosen by a hash of the suggestion's id, is left for a person
with its opinion hidden; those are what keep the measure fed. SCF only ever accepts; it never
rejects. What was suggested before the switch stays with people. `GET /world/agreement` leaves out
every decision that SCF made.

**The fuse.** A reversal is a person retracting or correcting an automatically accepted fact, removing
it for good because it was added by mistake, undoing the link, or deciding otherwise on a sampled one.
Two reversals within seven days of each other switch that kind off, however old the decisions are.
So does `meets_bar` becoming false. All of this takes the workspace's name lock, as every acceptance
does, so two workers agree. An admin's inbox says so, and switching on again is their choice; the count
starts again then.

**API.** `GET` and `PUT /world/settings/auto-accept`; `409` with the numbers when the bar is not met.
`GET /world/proposals?automatic=true` lists what SCF accepted.

**Screens.** A switch per kind beside its numbers, and a list of what SCF accepted, each to take back.

**On failure.** Anything unexpected leaves the suggestion for a person.

**Tests.** Criteria 1 to 5 of #767; a hash-chosen sample; the fuse on Postgres with two workers.
Nothing ships switched on. Whether to switch a kind on is the owner's decision, after seeing the
report (criterion 6), and the issue stays open until then.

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
- Scenarios, chat and export: H3 and H4, in §12.

## 12. H3 and H4 design

**Status:** H3 and H4 Approved, 2026-12-22, with every recommendation in §12.1.

Covers #773 to #778, #780, #781 and #783 to #788. It follows §11: the same rules (R1 to R8), the same
queue, the same tables. Each part says what is stored, which API and screens change, what happens on
failure and how it is tested. Statements about existing code were checked on `main` at `1460552a9`.

### 12.1 Decisions the owner made

The owner approved every recommendation below on 2026-12-22. For D11 the owner names a person later:
#788 can be built, and stays open until that person has checked the text.

| # | Decision | Options | Recommended | What follows from it |
|---|---|---|---|---|
| D1 | Are original files kept? | (a) only until they are read; (b) for good, in Postgres; (c) for good, in an object store | **(a)** | SCF keeps the text, not the file. It can't show the original page or play a recording. No file store is added, backups stay small, and removal for good (§11.6) has no files to rewrite. |
| D2 | Where are PDF and Office files opened? | (a) a small service of its own, with no keys and no internet; (b) a child process in the worker | **(a)** | One more container in Compose and Helm by default. With (b), a file that takes over its reader runs as the worker's own user, beside its keys, so #784's fifth criterion is only half met. |
| D3 | How do Notion and Google Drive connect? | (a) their own web APIs; (b) their MCP servers, as #780 says | **(a)** | Changes #780's second criterion. SCF's MCP sync needs a server that lists its documents; the published documentation of both describes tools and no such list (§12.10). |
| D4 | Who sees a chat, how long is it kept, and how much may it cost? | (a) only its owner, until they delete it, 200 questions a day per workspace; (b) the same, deleted after 90 days; (c) admins can read chats too | **(a)** | An admin can't read a member's chats. The daily number is an admin's setting, and 0 switches chat off. |
| D5 | How far back can documents be searched? | (a) 365 days; (b) for ever; (c) 90 days | **(a)** | Old passages take space, about 8 KB each with their vector. An admin can change the number. History starts the day #781 is installed. |
| D6 | How are scans and recordings read? | (a) on the user's own machine only, with an optional image; (b) also through an outside service that an admin can switch on | **(a)** | No file leaves the machine, and there is no outside service to agree terms with. It is slower, and the operator downloads the speech models. The optional image contains the `ffmpeg` program, which Debian builds under the GPL; SCF runs it as a separate program and links nothing to it. |
| D7 | Who may use a connected database, and who writes the query? | (a) an admin connects it, every member may ask, and SCF builds the query from a fixed form the model fills in; (b) the same, but the model writes SQL and SCF checks it; (c) only admins may ask | **(a)** | Every member can read the chosen columns, so an admin must choose them with that in mind. Some questions can't be asked: no subqueries and no window functions. In return there is no SQL text to check, and no parser to add. |
| D8 | Which vocabularies ship? | (a) two that SCF writes itself; (b) one of ours and one published by others | **(a)** | ADR-0010 stays as it is: it says that others' vocabularies are never bundled. Anyone can still import those files. |
| D9 | Who may export all facts? | (a) admins; (b) every member, since each can already read every fact | **(a)** | A member asks an admin. One call that copies everything out is worth a named person and an audit entry. |
| D10 | Are the new dependencies in §12.5 accepted? | (a) all; (b) strike some out | **(a)** | Each belongs to one issue. Striking one out drops that issue's file type or feature only. |
| D11 | Who checks the Chinese text? | A person the owner names | No recommendation | #788 can be built without them, and can't be closed without them. |

### 12.2 Rules for every part

R1 to R8 in §11.1 apply. These are added:

- **R9. Text from outside is data, whatever carried it.** A web page, a feed, a file, a spoken
  sentence, a database row and an imported vocabulary are treated as a document is (R6). They can
  become passages, suggestions, and facts read from a source that is switched on. They can't call a
  tool, change a setting, choose an address to fetch, or decide anything.
- **R10. Nothing inside a file is run or followed.** No macros, scripts, formulas, embedded files,
  outside pictures, outside links, or `imports`. A link is kept as text.
- **R11. One way out.** Every fetch of an address that a person typed, or that a fetched page supplied,
  goes through `SsrfPinnedTransport` (§12.4).
- **R12. One way in.** Everything becomes checked Markdown (R4), then takes today's path: chunks,
  `KnowledgeSource`, `KnowledgeSyncRun`, `world_document`. No second index and no second job table.
- **R13. A failed read removes nothing.** A source that can't be reached, refuses a key, or suddenly
  lists nothing at all ends as a failed sync, and keeps what it had.
- **R14. New words, same removal.** A new table that holds text is added to §11.6's list in the same
  pull request, and to its Postgres test, which looks for a marker in every column.

### 12.3 Build order

| Step | Issue | Why here | Needs from H2 |
|---|---|---|---|
| 1 | #777 add, paste, send; the library | The way in that the later steps reuse | #753 for paging |
| 2 | #778 web pages, feeds, refresh times | Adds the schedule and the fetcher | |
| 3 | #773 chat | Its reading tools exist | |
| 4 | #774 chat screen | Needs step 3 | |
| 5 | #776 export | Small. #787 is tested against it | |
| 6 | #775 spec approvals record facts | #783 needs it | |
| 7 | #780 boards, then the rest | Needs step 2's schedule | |
| 8 | #781 search at a past date | Sooner is better: history starts here | |
| 9 | #783 scenarios | Needs step 6 | #768, #770 |
| 10 | #784 PDF and Word, then the rest | The owner's order starts here. Adds the file reader | |
| 11 | #785 scans, then recordings | Needs step 10 | |
| 12 | #786 database questions, then links | Needs step 3 | #762 |
| 13 | #787 standard vocabularies | Needs steps 5 and 10 | #754 (built) |
| 14 | #788 Chinese screens | Last, so that no screen is translated twice | |

Steps 1 to 9 don't wait for each other beyond what the table says; #781 can move to the front. Steps
10 to 14 keep the owner's order. An issue with two halves is two pull requests, as those issues allow.
Migration numbers are taken at merge (ADR-0009). New tables and routes are declared in
`tests/security/tenant_matrix.py` and `route_matrix.py`.

**Tables.** All are `WorkspaceScopedModel`.

| New table | Columns | Changes to a row | Issue |
|---|---|---|---|
| `knowledge_upload` | `document_id`, `part`, `data` (bytes), `expires_at`; unique `(document_id, part)` | deleted once read | #784 |
| `world_conversation` | `user_id`, `title` | editable, deleted by its owner | #774 |
| `world_message` | `conversation_id`, `role`, `text`, `sources` (JSON), `at` null, `as_of` null, `status` (`running`/`done`/`stopped`/`failed`), `error`, `retry_of` null, `cost_usd` | editable, goes with its conversation | #774 |
| `world_decision_due` | `key` unique per workspace, `spec_id`, `payload` (JSON), `attempts`, `next_attempt_at`, `error` | deleted once recorded | #775 |
| `retrieval_chunk_past` | the columns of `retrieval_chunk`, and `gone_at` | deleted when too old | #781 |
| `world_scenario` | `user_id`, `name`, `at`, `as_of`, `started_at` | editable, deleted for real | #783 |
| `world_scenario_change` | `scenario_id`, `action` (`add`/`change`/`withdraw`), `fact_id` null, `payload` (JSON) | the same | #783 |
| `world_speaker` | `document_id`, `label`, `name`, `named_by`; unique `(document_id, label)` | editable, audited | #785 |
| `world_database` | `name`, `host`, `port`, `database`, `username`, `secret_ref`, `tls`, `tables` (JSON), `row_limit`, `created_by` | editable, audited | #786 |
| `world_table_link` | `database_id`, `table_name`, `type_key`, `key_column`, `columns` (JSON), `decided_by`, `proposal_id` | editable, audited | #786 |
| `world_vocabulary_import` | `name`, `content_hash`, `source`, `licence`, `created_by`; unique `(workspace_id, content_hash)` | deleted when taken out | #787 |

| Existing table | New | Issue |
|---|---|---|
| `knowledge_source` | `refresh_minutes` null, `next_refresh_at` null, `failures` default 0 | #778 |
| `world_document` | `title`, `added_by`, `client_ref` null, `index_state`, `index_error`; status `unread` | #777 |
| `world_decision` | `key` null, unique per workspace | #775 |
| `world_class`, `world_relation` | `import_id` null | #787 |

Every new column is null or has a default that keeps today's behaviour.

### 12.4 Shared parts

#### Files: who opens them, where they are, for how long

Text, Markdown and HTML are read where text is read now. Everything else goes to the **file reader**
(D2), added by #784:

- It is a service in Compose and Helm that uses the worker's image with another command. It gets no
  database address, no keys and no volume. Its network has the API and the worker on it and no way to
  the internet; Helm gets a matching NetworkPolicy. Its file system is read-only but for a temporary
  directory in memory.
- It has one route: a file and its type in, Markdown with positions or a reason out. It stores nothing.
- Each file gets its own process, stopped after 120 seconds, with 1 GB of memory (`RLIMIT_AS`; #785 sets
  its own numbers for speech), no core dump and no child process beyond the programs #785 names. A crash loses one file.
- With no `SCF_FILE_READER_URL`, these files are skipped with the reason "the file reader is not set
  up". Text sources work as before.

The code sandbox isn't reused: its local mode has no boundary, and its container mode needs a
container engine that the worker doesn't always have.

| What | Where | How long |
|---|---|---|
| A file from a repository, board, folder or bucket | The worker's memory, on its way to the reader | Until it is read |
| A file a person uploaded | `knowledge_upload`, in parts of 1 MB | Until it is read; 7 days when reading failed, so that Retry works |
| The text taken from it | `world_document.text` and the passages | As any document (§11.7) |
| A page picture, or sound made for the reader | The reader's temporary directory | Until that file is done |

| Limit | Value |
|---|---|
| Text, Markdown, HTML or pasted text | 1 MB, today's limit for a synced file |
| PDF, Word, PowerPoint, Excel, CSV, picture | 25 MB, and 200 MB once expanded |
| Pages, slides or sheets | 500 |
| Cells in one workbook | 200,000 |
| Recording | 100 MB and 2 hours |
| Text taken from one file | 200,000 characters are read for facts, as today. All of it is searchable, up to 2 million |

The upload route gets its own entry in `BodySizeLimitMiddleware`'s `path_limits`, as the hand-off
route has. Every other route keeps 1 MiB. nginx allows 50 MB today, so #785 raises that one path.

The type is decided from the file's first bytes and its ending together. When they disagree the file is
refused.

#### Fetching an address

`apps/api/scf_api/security/ssrf.py` already does this work, and the worker already imports it. Every
fetch uses `SsrfPinnedTransport`, which checks each request, redirects included, and connects to the
address it checked. On top of it, one small client in `packages/knowledge-core` gets the transport
passed in, and adds:

- `http` and `https` on their usual ports, unless the operator listed the host;
- at most 5 redirects; a key is never sent on to another host;
- 10 seconds to connect and 30 in all; the body is counted as it arrives, after decompression, and cut
  off at the limits above;
- at most 5,000 documents a sync, which is the MCP sync's number today;
- one request at a time to a host.

A private address is refused, with the operator's setting named in the message. Only the operator can
allow one, by listing the host in `outbound_allowlist` or by setting `ssrf_allow_private`. An admin
can't do it from a screen. A web page, a feed or a feed's entry never uses either: those are always
public, which is what #778 asks.

#### Connectors

`McpSyncIndexer` already does what a folder, a bucket, a feed or a page needs: list, compare a change
token, fetch what is new, take out what is gone, keep a ledger (`mcp_indexed_resource`). Its input is a
two-method protocol, `McpResourceFetcher`. Each new connector is one class with those two methods, so
its passages, chunker, ledger and errors are today's. Three changes, made once in #778:

- A fetcher can say that its list is **partial**. Then nothing is taken as gone. Feeds do.
- A list that comes back empty where the source had documents is a failed sync (R13). Repository syncs
  already work this way.
- Its run is opened with the same rule as a repository's: one open run for a source.

Rejected: a plug-in system for connectors, and a second ledger. Seven classes don't need either.

#### Keys

A connector's or database's key goes into the vault (`SecretVault`), one for each connection. The row
holds only the reference. No route returns a key; the screen says that one is set. A test searches the
logs, the audit record and every response for a marker key.

### 12.5 New dependencies

ADR-0010 bars code with no licence and code under terms SCF can't meet, and asks for notices where code
is copied. None of these is copied. Licences were read in the tagged source or in the published
package, except where noted. Versions follow the rule that a release is at least 7 days old, as of
2026-12-22; the builder takes the newest that meets it.

| Dependency | Version | Licence | ADR-0010 | Issue |
|---|---|---|---|---|
| `lxml` (already installed) | 6.2.1 | BSD-3-Clause | Allowed | #777, #778 |
| `rdflib` | 7.6.0 | BSD-3-Clause | Allowed | #776 (tests only), #787 |
| `pyparsing`, needed by `rdflib` | 3.3.3 | MIT | Allowed | #776, #787 |
| `pdfplumber`, with `pdfminer.six` | 0.11.11, 20260107 | MIT, MIT | Allowed | #784 |
| `pypdfium2`, needed by `pdfplumber` | 5.15.2 | BSD-3-Clause or Apache-2.0; the PDFium inside lists its own | Allowed | #784, #785 |
| `Pillow`, needed by `pdfplumber` | 13.0.0 | MIT-CMU | Allowed | #784, #785 |
| `python-docx` | 1.2.0 | MIT | Allowed | #784 |
| `python-pptx`, with `XlsxWriter` | 1.0.2, 3.3.5 | MIT, BSD-2-Clause | Allowed | #784, second half |
| `openpyxl`, with `et-xmlfile` | 3.1.5, 2.0.0 | MIT, MIT | Allowed | #784, second half |
| Tesseract, a Debian package | 5.3.0 in the image's Debian | Apache-2.0; its fast language data too | Allowed | #785 |
| `sherpa-onnx` | 2.0.4 | Apache-2.0 | Allowed; see below | #785 |
| `ffmpeg`, a Debian package, run as a program | 5.1.9 in the image's Debian | GPL: Debian builds it with `--enable-gpl` | Allowed if D6 is; optional image only | #785 |

Feeds need no parser of their own (`lxml`), `robots.txt` is `urllib.robotparser`, WebDAV and S3 are
plain requests (`httpx`), and databases use `psycopg`. Chat, scenarios, export, past dates, spec
approvals and the Chinese screens add nothing.

**Speech models** aren't in the image or the repository. The operator downloads them (D6). Whisper's
code is MIT and its `small` model's card says Apache-2.0. The model that separates speakers is MIT,
and the 3D-Speaker voice model is listed as Apache-2.0. The licence files inside the converted
downloads, and the libraries bundled in the `sherpa-onnx` package, were **not** checked. #785 does so
before it names a download.

Rejected for their licence: `pglast` (GPL-3.0-or-later). `PyAV`: its packages bundle x264 and x265,
which are GPL, inside a library that SCF would load. `PyMuPDF` is published under the AGPL as far as we
know; that wasn't checked, because it isn't needed. Rejected as heavier: `faster-whisper`. Rejected
because it brings its own HTTP client and so would go round R11: `boto3`.

### 12.6 Add text, files and statements, and a library (#777)

**Stored.** `world_document` becomes the row for every document a person or a program adds, and gains
the columns in §12.3. `index_state` is `pending`, `done` or `failed`. The new status `unread` means that
its facts aren't being read, because the source's switch is off. The document belongs to a source of the
existing kind `document`, called "Added by hand" and made on first use, one per workspace. Its reading
switch and daily limit are those of §11.5: off at first.

**How it works.**
1. Text arrives as a file, pasted, or in a call. It is decoded, turned into Markdown, checked (R4), and
   stored with its hash. The answer is `202` and an id. The worker indexes it through the normal chunker.
2. HTML goes through `lxml`'s HTML parser: headings, paragraphs, lists, tables, code and links as text
   survive; `script`, `style`, `template`, `iframe`, forms, comments and hidden parts are dropped with
   their contents. This replaces the pattern that strips tags for MCP documents today, so both get it.
3. **Sent twice, added once.** The caller may name the document (`client_ref`). The same name with the
   same text returns the same id; with other text it is a new version (§11.7). Without a name, the text's
   hash decides. A unique index settles two calls at once.
4. **Statements.** One call takes up to 500, each with its quote, for one document. Each goes through the
   checks that a model's reply goes through, in its own savepoint. The answer lists each one as
   recorded, already known, or refused with the reason. As with `POST /world/facts` today, the caller
   needs write access. An agent without it makes suggestions instead.
5. **`world_remember`** takes a sentence. It is checked, stored as a short document marked as said by
   that agent, read by one model call without tools, and turned into `fact` suggestions that quote it.
   Nothing is recorded as a fact. It counts towards the `upkeep` limit
   (§11.4). That limit starts at 0, and then the tool answers that it is off. The setting isn't built yet:
   #777 adds it, unless an H2 step came first.

**API.** `POST /knowledge/documents` (file or JSON), `GET /knowledge/documents/{id}` for its state, and
`POST /knowledge/documents/{id}/statements`. `GET /world/documents` gains `source`, `kind`, `state`,
`q` (name) and paging, with #753. Versions, delete, restore and removal exist and stay as they are.

**Screens.** "Add" on the Knowledge page: a file or a text box. A Library tab: source, kind, state and
name; a row opens the existing document page with its versions and facts.

**On failure.** Too large, the wrong type or not text: `413` or `415` with the reason, and nothing is
stored. Indexing failed: the row says why and has Retry. A file is never half added.

**Tests.** The six criteria in #777. HTML with a script, an event handler, hidden text and an outside
picture: none of it is in the passages. Postgres: the same document sent by two sessions gives one row.
500 statements of which 3 are bad give 497 and 3 reasons. `world_remember` leaves `world_fact` unchanged.

Left out: folders, tags, editing a document in SCF.

### 12.7 Web pages, feeds, and when a source refreshes (#778)

**Stored.** Sources of the existing kind `url`, with `config.format` = `page`, `feed` or `json_feed`.
`knowledge_source` gains the three columns in §12.3. `ETag` and `Last-Modified` live in the ledger's
change token.

**How it works.**
- **A page** is one document. **A feed** (RSS or Atom) is one document for each entry, from the text in
  the feed; when an entry has only a summary, its page is fetched too, under the same rules, at most 50 a
  sync. Feeds are parsed by `lxml` with the settings `parse_xml_hardened` uses: no entities, no DTD, no
  network.
- **A custom JSON feed** is `{"items": [{"id", "title", "url", "updated", "text" or "markdown" or
  "html"}], "next"}`, documented in `docs/integrations/`. `next` must be on the same host.
- **`robots.txt`** is fetched through the same client, kept for a day, and followed for the user agent
  `scf-knowledge`. A `404` means allowed; a server error means not now. The sync's result lists the
  pages it refused.
- **Unchanged isn't fetched again:** the request carries the last `ETag` and date, a `304` ends it, and
  otherwise the text's hash decides. A feed's entry is compared by its id and its `updated`.
- **Refreshing.** `refresh_minutes` is null (by hand), 60, 1,440 or 10,080, for every kind of source.
  One sweep every five minutes takes the due sources and opens a run through the function that the
  button uses, which refuses a second open run. It replaces today's MCP-only sweep. Every source keeps
  the behaviour it has now: an MCP source that syncs starts with its current number of minutes, and all
  others start as by hand. `freshness_sla_minutes` isn't reused: on a repository it only says when to call
  the source old, and reusing it would start syncs that nobody asked for.
- A repository source must remember which revision or checkout it last used, so that a refresh needs no
  person. #778 stores that in `config`.
- **Failing.** Each failure in a row doubles the wait, up to a week. The first success clears it.

**API.** `POST /knowledge/sources` accepts `kind: url`. `PATCH /knowledge/sources/{id}` sets the refresh
time. Both need what adding a source needs today.

**Screens.** "Add a source" gains Web page, Feed and Custom feed. Each source's card has "Refresh:
hourly, daily, weekly, by hand", the next time, and, when it is failing, the reason.

**On failure.** R13. The card shows, for example, "The server said 503. Next try in 4 hours."

**Tests.** The six criteria in #778. A local server that redirects to a private address, sends without
end, sends a small body that expands, answers slowly, and changes its address between two lookups: each
is refused. A feed that drops its oldest entry keeps it in search. Two sweeps at once open one run
(Postgres).

Left out: following links through a site, pages with a login, running a page's scripts. A page that
needs scripts to show its text gives little text, and the result says so.

### 12.8 Ask a question (#773) and the chat screen (#774)

**Stored.** Nothing in #773; `world_conversation` and `world_message` in #774. A message's `sources` keep
each number with its fact or passage id, the excerpt that was shown, and its moment, so that an old
answer still opens after a document changed. Usage goes through `UsageMeter`, phase `world_chat`.

**How it works.**
1. **Reading.** The model gets the question, the last 10 messages, and the read tools in the MCP
   registry: `knowledge_search`, `knowledge_document`, and the `world_*` tools marked as not writing. It
   can call at most 8, in at most 4 rounds. Each call runs through `ToolRegistry.call` as the person who
   asked, so rights, redaction and size limits are today's. A tool that writes isn't in the list, and the
   server refuses one by name as well.
2. **Numbers.** SCF, not the model, numbers what the tools returned. Each item is labelled: "plan",
   "disputed: 2 values", "worked out by a rule", or its dates.
3. **Writing.** A last call, without tools, writes the answer as a stream. SCF sends it on sentence by
   sentence. A number that isn't in the list is removed before its sentence is sent. A sentence without a
   source is sent marked "no source". If no sentence has one, the answer is one fixed line: "I found no
   source for this."
4. **Two moments.** `at` is when something was true and `as_of` is what SCF knew by then (§3.1). The
   model sets them through the fact tools' existing arguments, and a person can fix them on the screen,
   which overrides the model. The answer says which moment it used. "Who led it in March?" sets `at`;
   "What did we know in March?" sets `as_of`. Until #781 is built, a passage in an answer about the past
   is labelled "as it is today".
5. **Documents are data.** Tool results are marked as data (ADR-0014). The worst a document can do is
   spoil one answer: there is no tool that writes, sends or fetches.

`ModelClient.stream` yields only text today. #773 adds one closing event that carries the usage, or the
cost would be a guess. A model without a price records its tokens and a cost of 0, as elsewhere.

**Privacy.** A conversation belongs to one user. Every query filters on `user_id` as well as the
workspace, and anyone else, an admin too, gets `404`. Deleting deletes the rows. The audit record says
that a question was asked, by whom, and its cost; not its words. Removal for good (§11.6) covers
`world_message`.

**API.** `POST /world/chat` answers with server-sent events, like the run events route: `step`, `text`,
`sources`, `done`, `error`. #774 adds `GET` and `POST /world/conversations`, and `GET`, `PATCH` and
`DELETE /world/conversations/{id}`. A person's session is needed for those. `GET` and
`PUT /world/settings/chat` hold the daily number (`PUT` is admin), counted in `world_allowance` under
the bucket `chat`.

**Screens.** A Chat page beside World: conversations at the left, the answer in the middle, the opened
source at the right with the quote marked.
- **Stop** closes the request. The server sees that, closes the model's stream, and saves what was
  written as `stopped`. A test watches the model client being closed.
- **Retry** adds a second answer with `retry_of`. The first stays, and both can be opened.
- **The moment** is shown over each answer ("About 14 March, as known today"). Changing it asks again.
- **A dropped connection** keeps the text and says "The connection was lost. This answer isn't
  complete", with Retry. The server saves what it had.
- **Keyboard and screen readers.** Everything can be reached by keyboard. Text that is still arriving is
  not in a live region; when the answer is done, it is announced once.
- Links in an answer are shown as text, and pictures aren't loaded.

**On failure.** No model configured: `503` with today's message. The daily number reached: `429` that
says when it starts again. The model fails half way: the text stays, marked `failed`, with the reason. A
tool that fails is told to the model, and shown in the steps.

**Tests.** The seven criteria in #773 and the six in #774. A fixed set of 30 or more questions with
recorded replies in `packages/evaluation`: `at` against `as_of`, a plan, a dispute, a worked-out fact,
nothing found, and 5 documents holding instructions. Postgres: another member, an admin and an API key
each get `404` for a conversation. axe on the page.

Left out: sharing a conversation, voice, chat in Slack, changing facts from chat, long-term memory
between conversations. Rejected: letting the model write its own source list.

### 12.9 Export (#776), and spec approvals that remember their facts (#775)

#### Export

**Stored.** Nothing. The file is made while it is sent.

**How it works.** Facts are read 1,000 at a time in id order, inside one read-only `REPEATABLE READ`
transaction, so that the file shows one moment. Each fact is written as a statement node: subject,
relation, value, mood, layer, state, both pairs of dates with their precision, and confidence. PROV-O
says where it came from: the source, the quote, or the rule and the facts it was worked out from.

A **plain triple** is written beside the node only when the fact is recorded, holds at that moment, is
undisputed, and isn't a plan or worked out. A tool that reads only plain triples therefore never takes a
plan for a fact. Addresses are `urn:scf:<workspace>:…`; nothing on the web is promised.

- Turtle and JSON-LD are written line by line by a small writer in
  `packages/world-model/scf_world/export.py`. `rdflib` reads them back in the tests. It isn't used to
  write, because it holds the whole graph in memory.
- The vocabulary is OWL: kinds as `owl:Class` with parents and exclusions; relations as object or
  datatype properties with ends, parent, inverse, symmetric, transitive, asymmetric and irreflexive.
  What OWL has no word for, such as "one value at a time", is a property under `urn:scf:vocab:`.
- Removed facts appear neither blanked nor counted.

**API.** `GET /world/export?format=turtle|jsonld&at=&as_of=`, and
`GET /world/export/ontology?format=`. Admin (D9), audited with who, the moment and the count.

**Screens.** "Export" in the World page's menu, with the format and the moment.

**On failure.** An error half way breaks the transfer off, so the download fails and doesn't look
complete. The last line of a whole Turtle file is a comment with the counts.

**Tests.** The seven criteria in #776. 100,000 facts on Postgres with the process's memory growing by
less than 100 MB. Values with quotes, line breaks and Chinese text survive.

#### Spec approvals

**Stored.** One `world_decision` for each approval, with `key` = `spec:<spec id>:v<version>`. It is
append-only already. `links` holds the spec, the version, and `shown`: whether the approver had these
facts on the screen.

**How it works.**
1. The facts for a spec are chosen by the code that picks facts for a task's brief in
   `context_service`, given the spec's text and names, at most 30. The spec's page and the workflow's
   spec gate show them (through `SpecGateProvider`).
2. The person's screen sends back the ids it showed. An approval that sends none, such as a script's or
   a policy's, records what SCF would have shown at that moment, with `shown: false`.
3. **Approval first, record second.** The three ways to approve (the API, which the web uses, the
   workflow's gate, and a policy that answers the gate) call one function. It writes a
   `world_decision_due` row and approves. Then it records the decision and deletes the row. If
   recording fails, the approval stands, the spec's page says "The facts behind this approval aren't
   recorded yet", and the minute sweep tries again. A row whose spec was never approved is dropped after
   an hour. The unique key makes twice once.
4. **A change that matters** is a change in what the fact says: subject, relation, value, mood, dates, or
   that it no longer holds. A new quote, another confidence or a merge of two names is not.
   `decision_drift` finds the successor today; #775 adds this comparison, as a pure function.
5. **Telling people once.** The inbox stores nothing and works its items out from what is recorded. A new
   kind, `spec_fact_changed`, goes to the approver and the spec version's author. Its id holds a hash of
   the changed facts, so that it comes once for each change and not again after it is dismissed.
6. **A run isn't stopped.** When its pull request is opened, the text names the facts that changed since
   the approval. For a pull request that is already open, a comment is added once.

**API.** `POST /spec/specs/{id}/approve` and the gate's decision accept an optional `fact_ids`.
`GET /spec/specs/{id}/facts` returns those behind the approval, with what each was and is.

**Screens.** The spec's page has "Facts this rests on". After a change: what it was, what it is, since
when.

**On failure.** Above. Choosing the facts takes 5 seconds at most; when it fails, the page says so and
approving works, with `shown: false`.

**Tests.** The seven criteria in #775, with one test for each route. Postgres: two approvals at once give
one decision. A table of changes that matter and changes that don't.

Left out: plan approvals, stopping a run, asking for a new approval.

### 12.10 More places to read from (#780)

**Boards first.** GitHub issues are already a source: `sync_tracker` turns an issue and its comments into
passages. A connected GitLab or Jira board becomes a source the same way, with `config.tracker` set to
`gitlab` or `jira`. The adapter maps its issue and comments to the shape `issue_chunks` takes, and
Jira's format goes through the existing `adf_to_markdown`. Neither client can list comments today; that
is the one method each gains. The board's own stored key is used, so none is asked for twice. After the
first sync only issues changed since the last one are fetched, with an hour of overlap. GitHub's own
board source is #757.

**Then folders and buckets**, as fetchers (§12.4):

| Place | Lists with | Changed when | Key |
|---|---|---|---|
| WebDAV folder | `PROPFIND`, one level at a time | `ETag`, else date and size | user and password |
| S3-compatible bucket and prefix | `ListObjectsV2`, by page | `ETag` | access key and secret, signed with AWS Signature Version 4 in about 60 lines, tested against Amazon's published examples |
| Notion | its API: the pages shared with the integration, then each page's Markdown | last edited time | integration token |
| Google Drive folder | its API: `files.list` for a folder; Google Docs are exported as Markdown | modified time | a service account's key, read-only scope |

**Notion and Drive (D3).** #780 planned to use their MCP servers. SCF's MCP sync asks a server for its
list of resources, with times. Notion's documentation for its server describes tools and a sign-in in
the browser that has to be repeated at least every 180 days. Google's lists 18 tools. Neither mentions a
list of resources. This was read in the documentation, **not tried live**. Reading through their tools
would need code written for each server and a model or a guess to find what changed. Their own APIs say
so directly. How each lists its pages, and Drive's sign-in with a service account, are to be confirmed by the
builder against a real account before the code is written. A deployment with an MCP server that does list resources can still use it, as today.

PDF and Office files in these places are skipped with the reason until #784, then read by the file
reader.

**Stored.** `KnowledgeSource` with `config.connector`; the key in the vault; the ledger.

**API.** `POST /knowledge/sources` accepts the connectors. `POST /knowledge/sources/check` tries a
connection and lists the first ten names, without saving.

**Screens.** One form for each. Before saving: "Everyone in this workspace will be able to read what is
synced from here. SCF doesn't copy this service's own permissions." The person must tick it.

**On failure.** R13. A refused key is a failed sync that says "access was refused". A file that can't be
read is skipped with its reason and doesn't stop the sync.

**Tests.** The six criteria in #780. Recorded replies for GitLab and Jira; a fake server each for Notion
and Drive. In CI, `rclone serve webdav` and `rclone serve s3` over a folder: add, change, delete, sync,
and only that is fetched. rclone (MIT) is a test tool and isn't shipped; its S3 server is marked
experimental, and its WebDAV server wasn't tried for this design. A key withdrawn between two syncs
deletes nothing. `docs/integrations/` gets a guide for each.

Left out: writing back, copying permissions, being told of a change by the service.

### 12.11 Search what the documents said on a past date (#781)

**Stored.** `retrieval_chunk_past`. All deletes of passages go through one function,
`PgVectorStore._delete_in`, whose `DELETE … RETURNING` already hands back the text of each. It returns the
other columns too, and in the same transaction writes the document passages to this table with `gone_at`. Code, commits and summaries aren't copied: git has them.
A passage taken out by a removal for good is never copied. Each source gets `config.history_from`, the
day this was installed or the source was added.

**How it works.** A search with a date reads the live passages created by that date, and the past ones
with `created_at <= date < gone_at`. Word and meaning search each run over both, and are ranked together
by today's code. Meaning search uses the stored vectors, so nothing is embedded again. The date means
**as SCF had it**: a document written in March and first synced in June is found from June.

- A date before `history_from` returns no results from that source, and the answer says "History for
  this source starts on 3 May". It never falls back to today's text without saying so.
- A sweep deletes rows older than the limit (D5) and moves `history_from` on.
- Changing the embedding model drops the past vectors; word search still works on the past, and the
  answer says that meaning search doesn't.

**A search without a date doesn't touch the new table.** Its query, its statistics and its results stay
as they are.

**API.** `at` on `POST /knowledge/search`, on `knowledge_search`, on `knowledge_document`, and on
`POST /context/assemble` and `assemble_context`. For a brief, the one date is used for passages and is
both `at` and `as_of` for facts.

**Screens.** A date beside the search box. A notice stays above the results while a date is set.

**On failure.** The copy is part of the delete's transaction: both happen or neither.

**Tests.** The six criteria in #781, on Postgres with three versions. A removal, then a search at every
earlier date, finds nothing. Without a date: the same queries before and after the migration give
identical results, and the benchmark's floors hold. A sync that replaces 10,000 passages may take at
most 20% longer.

Rejected: `valid_from` and `valid_to` on `retrieval_chunk`. Every search and both indexes would carry
the past for ever, and a missing filter would show old text as current. Rejected: searching
`world_document.text`: it has no vectors, and only sources that are read for facts have it.

### 12.12 Scenarios (#783)

**Stored.** `world_scenario` and `world_scenario_change`: what was changed, never what follows from it.

**How it works.** SCF reads the facts at the scenario's moment, lays the changes over them in memory, and
runs the functions the ledger uses: `derive`, the contradictions of §11.14 and the business rules of
§11.16. They take facts and return facts, and none of them writes. The answer is the difference
from the same run without the changes: added, gone, new contradictions, and the spec approvals (#775)
whose decision holds a fact that the scenario changes.

- **Nothing can see it**, because nothing in it is a fact. Search, agents, the brief and chat read
  `world_fact`, and a scenario writes no row there. The one way in is its own route, by its id. #783's
  "unless they ask for it by name" is met by that route; chat and agents get no such option in the first
  version.
- It belongs to the workspace, so that a plan can be discussed: members can open it, and its owner or an
  admin can change or delete it.
- **What has really changed** compares the ledger now with `started_at`, for the things in the scenario.
- **Turn into suggestions** makes one `world_proposal` for each change, through the normal function: an
  addition is `fact`, a withdrawal is `withdraw`. A person decides each one, and not the same person who
  proposed it.
- Limits: 200 changes, 50,000 facts and 30 seconds. Beyond one, it says which, and shows no half result.

**API.** `GET` and `POST /world/scenarios`; `GET`, `PATCH` and `DELETE /world/scenarios/{id}`;
`PUT /world/scenarios/{id}/changes`; `GET /world/scenarios/{id}/result`;
`POST /world/scenarios/{id}/suggest`.

**Screens.** "What if" on the World page and in a fact's menu. Changes at the left, consequences at the
right, and a coloured bar with the words "Scenario: nothing here is real".

**On failure.** Nothing real can be affected. A rule that fails is named, and the rest is shown.

**Tests.** The six criteria in #783. Postgres: a hash of every world table before and after a scenario is
made, worked out and thrown away is the same. A marker value in a scenario is looked for through search,
every MCP read tool, the brief and chat.

Rejected: a scenario column on `world_fact`. One query without the filter would show an invention as a
fact.

### 12.13 PDF, Word, PowerPoint, Excel and CSV (#784)

**Stored.** `knowledge_upload` while a file waits (§12.4). A passage's metadata gains `page`, `slide`, or
`sheet` and `cells` (`B4:F19`). These endings leave the skip list in `sync.py`.

**How it works.** The reader returns Markdown and, for each block, its position. From there it is a
document like any other.

| Type | Read as |
|---|---|
| PDF | Text by position. Lines are grouped into columns by the gaps between words, then read column by column. Ruled tables become tables. Repeated headers and footers are dropped. |
| Word | Headings by their style, lists, tables, footnotes. Deleted text in tracked changes is left out; comments too. |
| PowerPoint | One section a slide: title, text in reading order, tables, notes. |
| Excel | Each sheet's used cells as tables, split at empty rows. The value that was last saved, never the formula. Hidden sheets are left out, and the result says so. |
| CSV | One table. The separator is worked out by `csv.Sniffer`, else a comma. Its first row is the heading. |

- **Tables, everywhere.** The chunker gets one rule: a table is cut only between rows, and each part
  starts with the heading row. It replaces the cut by lines in `_split_long_block`, so Markdown and HTML
  tables gain it too. A single row over the limit is cut inside its longest cell. `CHUNKER_VERSION` goes
  up, so documents are indexed again at their next sync.
- **A fact from a table** quotes its row, and the heading row is part of the quote. The check for a
  verbatim quote accepts "heading row, then one row of the same table", and nothing else that is not
  continuous.
- **Refused, with the reason, and the sync goes on:** a password, a broken file, over a limit in §12.4,
  an entry in the archive that expands more than 100 times, a type that doesn't match its contents, and
  macro files (`.docm`, `.xlsm`, `.pptm`). A PDF without text says "This looks like a scan".

**API.** `POST /knowledge/documents` accepts the types. Results gain the position.

**Screens.** A result shows "page 12", "slide 4" or "Budget, B4:F19". The document's page shows the text
with page marks, and says that the original isn't kept (D1).

**On failure.** The reader is down: uploads wait and are retried like readings (§11.4); a sync records
the file as skipped, and it is tried again at the next one, because no change token is stored for it.

**Tests.** The seven criteria in #784. One small file of each type made by a script in the test, and the
hostile ones: locked, cut off, an archive that expands, an outside picture, an external entity, a macro.
From inside the reader's container, a test tries the database, the internet and the environment's keys,
and finds none. It changes the Compose and Helm defaults, so it needs an end-to-end run on a stack of its
own.

Two pull requests: the reader with PDF and Word, then the rest. Left out: charts, `.doc`, `.xls`, `.ppt`,
pictures inside documents.

### 12.14 Scans and recordings (#785)

**Stored.** The text, as a document. For a recording each passage's metadata has `start`, `end` and
`speaker`. `world_speaker` holds names that a person gave. No voice print is stored: the numbers used to
tell speakers apart are dropped when the file is done.

**How it works.** Both live in the file reader, in a second, optional image (D6): the same service with
Tesseract, `ffmpeg`, `sherpa-onnx` and a read-only folder of models that the operator fills. It still has
no internet.

- **Scans.** A PDF page with no text of its own, or a PNG, JPEG or TIFF, is drawn at 300 dpi and read by
  Tesseract. English and Simplified Chinese language data are in the image.
- **Recordings.** `ffmpeg` turns WAV, MP3, M4A, OGG or FLAC into plain sound, allowed to open that one
  file only. Whisper `small` writes the words, and a second model separates the speakers. They are
  "Speaker 1", "Speaker 2", in the order they speak. A person can name one, in this recording only.
- **Unsure text.** A word under 60 (Tesseract's scale of 0 to 100), or a stretch of speech under a limit
  that #785 sets by measurement, is marked. A statement whose quote contains marked text becomes a
  suggestion, never a fact, and it isn't open to automatic acceptance (§11.13).
- **Off by default**, for each source and each kind: `config.read_scans` and `config.read_recordings`,
  set by an admin. A page of a scan, or 10 minutes of a recording, uses one page of the source's daily
  limit, before any reading for facts.

**API.** `PUT /knowledge/sources/{id}/reading` gains the two switches.
`PUT /world/documents/{id}/speakers/{label}` names a speaker.

**Screens.** The switches, with a line that says what is missing when the image isn't installed. A
transcript with times and speakers; a search result opens it at its time. SCF doesn't keep the recording
(D1), so it scrolls to the time and plays nothing.

**On failure.** A scan or recording fails alone, with its reason. Writing out speech can take as long as
the recording or longer: the process limit for one recording is 4 hours, one at a time, with a lease that is
renewed as it goes.

**Tests.** The six criteria in #785. Pictures and speech made for the test: small and free of anyone's
voice. The models are replaced by recorded output in unit tests; one job with the real ones runs on a
schedule, not for each pull request. Real speed and accuracy are measured then and written here.

Left out: an outside service (D6), so "off until an admin turns it on" holds because there is none;
video, live recording, handwriting.

### 12.15 Ask a database (#786)

**Stored.** `world_database`: the connection, and in `tables` the tables and columns that may be read.
The password is in the vault. Rows are never stored, except the ones a saved chat answer shows.

**How it works.**
1. An admin, in a web session, enters the connection. SCF connects, and lists tables and columns from
   the catalogue. The admin ticks what may be read; nothing is ticked at first.
2. **The login must be a weak one.** SCF refuses a superuser, and one that can write to a ticked table.
   The guide gives the four lines of SQL that make a read-only login. SCF checks this at every
   connection, not only the first.
3. **The model doesn't write SQL (D7).** It fills in a form: a table; columns; conditions, as the
   existing `ConditionGroup`; joins, only along foreign keys between ticked tables; count, sum, average,
   minimum or maximum with a grouping; an order; a number of rows. SCF checks each name against the
   ticked list, and writes the one `SELECT` with `psycopg.sql`, with every value as a parameter.
4. **The session.** `BEGIN READ ONLY`, a `statement_timeout` of 10 seconds, a `lock_timeout` of 1 second,
   an empty `search_path` with full names, then `ROLLBACK`. At most 200 rows (an admin can set 1 to
   1,000) and 1 MB. One question at a time for a database.
5. The rows go to the model as data (R9), after `redact_secrets`. The answer shows the query and the
   rows, by number, like any other source.

PostgreSQL's own documentation calls a read-only transaction a high-level notion that doesn't prevent
all writes to disk. So it is one of three walls: the login's own rights, the form that can name neither a
function nor another table, and the session. A ticked view runs whatever its owner put in it; the screen
says so.

**Where it may connect.** `approved_address` picks the address; `psycopg` gets it as `hostaddr`, with the
name in `host`, so that the certificate is checked against the name. A private address needs the
operator's list (§12.4). Encryption with `verify-full` is the default. Without encryption is possible only
for a host on that list.

**Links (second pull request).** A table can stand for a kind, one column for the thing's name, and
others for relations. SCF suggests links from the names of the columns and never from the rows. They are
`link` suggestions, with two more values for what is linked, and wait for a person (R1). When a question
is about a linked thing, its row is read then, shown beside its facts, and compared with
`value_norm` (§11.15). Where they differ, both show. Nothing is copied into the ledger.

**API.** `GET` and `POST /world/databases`; `GET`, `PATCH` and `DELETE /world/databases/{id}`;
`GET /world/databases/{id}/catalogue`, all but the reads admin and web session. Members see names and
ticked columns, not the host or the user. `POST /world/databases/{id}/ask`; chat gains one read tool,
`database_ask`, only for a person's chat and not over MCP. `GET` and `DELETE /world/databases/{id}/links`.

**Screens.** Settings: connections, with a tree of tables to tick. Chat shows the query, folded, over a
table of rows.

**On failure.** Each limit has its own message: "The database took longer than 10 seconds." A question
that the form can't express says so. When a ticked column no longer exists, it is shown as missing and
not read. Error text from the database is shown to admins only, since it can hold values.

**Audit.** Who, which database, the question, the query, its parameters, the number of rows and the time.
Not the rows. The question passes `redact_secrets` first.

**Tests.** The seven criteria in #786, on a real Postgres with a second login. Attempts to read an
unticked column or table, a system table, by join, condition, order and total; to write; to sleep; to
return a million rows; with names and values that hold quotes and SQL. Each must fail for its own reason,
with the other two walls switched off in the test.

Left out: other databases, subqueries, asking two databases at once, agents asking.

### 12.16 Standard vocabularies (#787)

**Stored.** `world_vocabulary_import`, and `import_id` on the kinds and relations it added. The file isn't
kept.

**How it works.**
1. A Turtle, RDF/XML or JSON-LD file goes to the file reader (§12.4) and is parsed there by `rdflib`. It
   has no internet, so `owl:imports` and an outside JSON-LD context can't be fetched; the first is listed
   in the preview, and the second is refused with that reason. At most 5 MB, 100,000 triples and 5,000
   kinds and relations.
2. It is mapped to what SCF has: classes, parents, exclusions, properties with their ends, parent,
   inverse, symmetric, transitive, asymmetric, irreflexive, functional, and labels (English first). The
   rest, such as restrictions and unions, is listed as "can't be used", with counts.
3. **The preview** has three lists: new, different from what is here, and can't be used. For each one
   that differs, a person chooses "keep mine" or "use theirs". "Keep mine" is preset, and nothing is
   overwritten without that choice. Applying is one transaction, and is refused with `409` when the
   vocabulary changed since the preview.
4. The same file again gives an empty preview. **Taking an import out** removes what it added, if no
   fact, link, rule or other kind uses it; otherwise it lists what does, and removes nothing.
5. Kinds and relations change through the functions that #754 built, so stale links (§11.9) and the
   refresh job follow by themselves.

**The two packs** (D8) are Turtle files in `packages/world-model/scf_world/packs/`, written by SCF under
its own Apache-2.0 licence, and imported like any file:
- *Software teams*: service, repository, team, person, release, incident, environment, requirement,
  decision, and how they relate.
- *Organisation and suppliers*: company, department, role, contract, supplier, product, place.

Each names its source ("written for SCF") and its licence, in the file and on the screen. None is
installed until a person picks it. They are written from general knowledge of the field, not from a
published vocabulary (ADR-0010).

**API.** `POST /world/ontology/imports/preview`, `GET` and `POST /world/ontology/imports`,
`DELETE /world/ontology/imports/{id}`, and `GET /world/ontology/packs`. Changes are for people (R3) and audited.

**Screens.** "Import" in the vocabulary editor: a file or a pack, the preview, Apply.

**On failure.** All or nothing. A broken file is refused with the line, where the parser gives one.

**Tests.** The six criteria in #787. What #776 exports, imported into an empty workspace and exported
again, is the same. A file that names an outside address, one that expands, one with a loop of parents.

Left out: OWL's full reasoning, downloading packs, updating an import from its source.

### 12.17 Screens in Chinese (#788)

**Stored.** The choice, in a cookie of one year. No table: a language belongs to a browser, and the first
page must know it before anyone signs in.

**How it works.** Two typed files, `en.ts` and `zh-CN.ts`, and one small function,
`t("knowledge.add.title", {count})`, for server and browser. Dates and numbers go through one helper on
`Intl` that takes the language; today's code mixes the browser's default with fixed `en-US`. Without a
cookie, `Accept-Language` decides, else English. `<html lang>` follows, where it is a fixed `en` today.

TypeScript makes the entries equal: `zh-CN` must have the type of `en`. A test compares the placeholders.
An entry that is empty in Chinese shows the English text.

Rejected: `next-intl`. It would work, but two languages, fixed text and simple placeholders need about 80
lines. If a third language or complicated plurals arrive, change to it; the call has the same shape.

**API.** None. An error from the API stays in English, beneath a translated heading.

**Screens.** All: about 170 components have their text inline today. One pull request brings the
function, the language menu, the test and the frame of the page; one for each area follows. Until an area
is done it is on a list of exceptions in the test, and that list may only get shorter.

**On failure.** English, never a key.

**Tests.** The six criteria in #788. A test reads each component with the TypeScript parser and fails on
text a person would read, in the page and in `aria-label`, `title`, `placeholder` and `alt`, that isn't
in the catalogue. Playwright opens the main screens in Chinese at 1,280 and 390 pixels and fails when
text is wider than its box. **Someone who reads Chinese checks it (D11).** A translation made by a model
is a draft until then.

Left out: other languages, translating documents, facts, API errors or guides.

### 12.18 What H3 and H4 do not do

- Act on real systems. The H3 row in §4 lists actions; #772 puts them out of scope. They would need a
  design of their own.
- Work out only what changed in reasoning, version proofs, or read in parallel with a model chosen for
  each task. The H4 row in §4 lists these; no issue asks for them, and nothing measured needs them.
- Keep original files, play recordings, or send a file to an outside service.
- Copy another service's permissions. What is synced can be read by the whole workspace.
- Let an agent, a document, a feed or a database row decide anything.

**If this is approved**, two records follow in the first pull request that needs them: ADR-0010 gets a
note about programs that the optional image runs (D6), and #780's second criterion is changed to match
D3.
