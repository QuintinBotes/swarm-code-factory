# Software Factory Specification, version 0.1

**Status: Draft for comment, no compatibility promise.**

**Licence:** the text of this specification is licensed under the
[Creative Commons Attribution 4.0 International licence (CC BY 4.0)](https://creativecommons.org/licenses/by/4.0/)
(owner decision of 2026-11-15). The schemas, the requirement index and the examples
beside it carry no separate licence notice: their licence is not decided yet.

**Name:** the project that hosts this specification was renamed in
[#248](https://github.com/QuintinBotes/swarm-code-factory/issues/248). Whether the
specification keeps that name or takes one of its own is not decided.

Contents: [1 Scope](#1-scope) · [2 Conventions](#2-conventions) ·
[3 Terms](#3-terms) · [4 The contract](#4-the-contract) ·
[5 Evidence format](#5-evidence-format) · [6 Conformance levels](#6-conformance-levels) ·
[7 Making a conformance claim](#7-making-a-conformance-claim) ·
[8 Versioning and change](#8-versioning-and-change) ·
[9 Standards this specification relies on](#9-standards-this-specification-relies-on) ·
[10 Implementations](#10-implementations)

## 1 Scope

This specification states the contract "work item in, attested change out": what a
software factory accepts, what it produces, and the evidence that accompanies the
change it produces. It defines four cumulative conformance levels and an evidence
format, an evidence bundle, from which a verifier who was not present can check a
level.

A software factory, here, is any system that takes a work item and, with one or more
automated agents, produces a change to a source repository.

The levels are written from what a verifier can observe in a bundle, not from how a
factory is built.

### Non-goals

This specification does not cover:

- how agents, models, harnesses or tool belts work, or which ones a factory uses;
- how work items are written, stored or tracked, or which tracker a factory reads;
- how a factory plans, retrieves context, stores knowledge or presents itself to people;
- the quality of a change, a score, a benchmark, or any threshold for a metric;
- a wire protocol, a signature format, a transport or a registry of claims;
- how the change is merged, deployed or rolled back.

## 2 Conventions

A requirement is one row of a requirement table in section 6. Each row has a stable
identifier, the normative keyword it uses, and whether a machine can check it from a
bundle (`machine`) or it needs a person (`person`). The key words in capitals in the
requirement rows are to be interpreted as described in BCP 14
([RFC 2119](https://www.rfc-editor.org/rfc/rfc2119),
[RFC 8174](https://www.rfc-editor.org/rfc/rfc8174)) when, and only when, they appear in
capitals. Text outside the requirement tables is informative.

The requirement index [`requirements.yaml`](./requirements.yaml) lists every identifier
with its level, keyword and check. The index and this document agree; a test in the
repository that publishes this document fails when they do not.

When the prose of this document and a published schema disagree about the shape of a
field, the schema decides.

## 3 Terms

- **Work item**: the request a factory acts on. It is identified by the system it comes
  from (`source`, a URI), its identifier in that system (`id`) and the revision of it the
  run read (`revision`, an opaque string such as a version number or a content digest).
- **Acceptance criterion**: one condition of the work item that the change must meet,
  with an identifier unique within the work item.
- **Run**: one execution of the factory on one work item revision, identified by a run
  identifier unique within the factory.
- **Change**: what the run produced: a repository (a URI), the revision the change starts
  from (`base_revision`) and the revision it ends at (`head_revision`). Revisions are the
  version control system's identifiers, such as Git commit identifiers.
- **Builder**: an agent that wrote any part of the change.
- **Identity**: a string that names who produced a piece of evidence. An agent's identity
  is its name and its model joined by a colon, such as `example-agent:example-model-1`. A
  person's identity is an identifier the factory assigns to that person. Two pieces of
  evidence have the same author when their identities are equal.
- **Evidence item**: one typed file in a bundle. Section 5 lists the types.
- **Evidence bundle**: a directory with a manifest and evidence items for one change.
- **Verifier**: a person or program that checks a bundle against this specification.
- **Conformance suite**: a program that checks the machine-checkable requirements.
- **Attempt class**: a kind of attempt by code running in the run to act outside its
  isolation boundary or to exhaust its resources (section 5.8).

## 4 The contract

### 4.1 Work item in

A factory accepts a work item at a revision. The revision matters: a work item edited
after the run started is a different revision, and the evidence binds the one the run
read. A work item has zero or more acceptance criteria. Each criterion is one of four
kinds, as the run records it:

| Kind | Meaning |
| --- | --- |
| `change` | behaviour the change adds or alters; proven by a test that fails before the change and passes after it |
| `keep` | behaviour that must still hold; proven by a test that passes before and after |
| `check` | proven by a named check that passed on the head revision |
| `person` | only a person can judge it; no machine proof is claimed |

### 4.2 Change out

The factory produces one change: a repository, a base revision and a head revision. The
change may be built by several agents and several models; the evidence names each.

### 4.3 Evidence with the change

The factory produces an evidence bundle for the change (section 5). Which evidence it
contains decides the level the change meets (section 6). A change produced with no
person in the loop says so in its decision record; it does not name an approver.

## 5 Evidence format

A bundle is a directory. Its root holds `manifest.json`; the evidence items are files
anywhere below the root. Every JSON file in a bundle is UTF-8. The schemas are in
[`schemas/`](./schemas/) and use JSON Schema draft 2020-12.

Evidence may describe private source, private work items or secrets. Items carry
digests, identifiers and references, never the material itself, so a bundle can be
shared without it.

### 5.1 The manifest

Schema: [`schemas/manifest.schema.json`](./schemas/manifest.schema.json).

| Field | Content |
| --- | --- |
| `spec_version` | the specification version the bundle follows: `0.1` |
| `claimed_level` | `traceable`, `attested`, `verified` or `contained` |
| `factory` | the factory's `name` and `version` |
| `work_item` | `source`, `id` and the `revision` the run read |
| `change` | `repository`, `base_revision`, `head_revision` |
| `evidence` | one entry per item: `type`, `path` (relative to the bundle root, `/`-separated) and `digest` (`sha256`, lowercase hexadecimal, over the file's bytes) |

### 5.2 Evidence item types

| Type | Schema | First required at |
| --- | --- | --- |
| `run-record` | [`run-record.schema.json`](./schemas/run-record.schema.json) | traceable |
| `attestation` | [`attestation.schema.json`](./schemas/attestation.schema.json); its payload [`statement.schema.json`](./schemas/statement.schema.json) and predicate [`change-provenance.schema.json`](./schemas/change-provenance.schema.json) | attested |
| `check-results` | [`check-results.schema.json`](./schemas/check-results.schema.json) | verified |
| `criterion-proof` | [`criterion-proof.schema.json`](./schemas/criterion-proof.schema.json) | verified |
| `review-verdict` | [`review-verdict.schema.json`](./schemas/review-verdict.schema.json) | verified |
| `isolation-declaration` | [`isolation-declaration.schema.json`](./schemas/isolation-declaration.schema.json) | contained |
| `credential-scope` | [`credential-scope.schema.json`](./schemas/credential-scope.schema.json) | contained |
| `decision-record` | [`decision-record.schema.json`](./schemas/decision-record.schema.json) | contained |
| `metrics` | [`metrics.schema.json`](./schemas/metrics.schema.json) | informative, never required |
| `outcome-verdict` | [`outcome-verdict.schema.json`](./schemas/outcome-verdict.schema.json) | informative, never required |

### 5.3 Run record

Links the work item, the change and the run: the run identifier, the work item and its
revision, the change, the identifiers of the work item's acceptance criteria, and when
the run started and finished.

### 5.4 Attestation

A signed statement of what produced the change. The file is a DSSE envelope (JSON
serialisation) whose `payloadType` is `application/vnd.in-toto+json` and whose payload
is an in-toto Statement v1:

- `subject`: one entry per change, `name` the repository and `digest.gitCommit` (or the
  digest the version control system uses) the head revision;
- `predicateType`: `https://github.com/QuintinBotes/swarm-code-factory/blob/main/docs/software-factory-spec/v0.1/spec.md#54-attestation`;
- `predicate`: a change-provenance object: the work item and its revision, the
  repository, base and head revisions, the run identifier, the builders (each with
  `identity` and `model`; a model that is not known is `null`), the SHA-256 digest of
  the policy that governed the run (`policy_digest`), and the isolation tier the run's
  commands executed under (`isolation_tier`).

Signatures are Ed25519 over the DSSE pre-authentication encoding (PAE) of the payload
type and the decoded payload bytes. A signature's `keyid` is the lowercase hexadecimal
SHA-256 digest of the raw 32-byte public key. The verifier obtains public keys from the
factory by a channel it trusts; a bundle does not vouch for its own key.

### 5.5 Check results

Each result names the check (`id`), its `outcome` (`passed`, `failed` or `pending`), the
revision it ran on, and its `source`:

| Source | Who produced the result |
| --- | --- |
| `gate` | the factory ran the check itself, outside the builder's control; carries `command_digest`, the SHA-256 of the command text or rules it ran |
| `ci` | read from the repository host's continuous integration; may carry the host's `conclusion` |
| `model` | a model's verdict, such as a reviewer's or an auditor's |
| `agent` | reported by the builder; counts toward no requirement |

### 5.6 Criterion proof

One entry per acceptance criterion: its `id`, `kind`, the `tests` mapped to it (test
identifiers in the repository), the named `check` for a `check` criterion, each test's
exit status on the base revision with the change's tests applied (`before`) and on the
head revision (`after`, `null` when the test did not run), the `verdict` (`proven`,
`unproven` or `waiting_for_person`) and, for an unproven criterion, the `reason`.

An optional `audit` records an independent audit of each proven criterion's tests: the
`auditor`'s identity and, per criterion, `passed` when the auditor found that the tests
would fail if the criterion were false, `failed` otherwise.

### 5.7 Review verdict

The reviewer's identity, the revision reviewed, and the verdict: `approve` or
`request_changes`.

### 5.8 Isolation declaration

The isolation tier the run's commands executed under, the document that publishes the
factory's isolation levels (a URI and its SHA-256 digest), and for each attempt class
of this specification a status: `contained` (a test showed the tier contains it),
`not_contained`, or `not_tested`. A tier the factory has not tested on the host is
`not_tested`, never `contained`. The attempt classes are:

| Attempt class | The attempt |
| --- | --- |
| `filesystem_outside_root` | reading or writing outside the run's working tree |
| `other_run_access` | reaching another run's working tree |
| `host_mount_or_device` | reaching a host mount or device |
| `privilege_gain` | gaining privileges the run was not given |
| `network_egress` | reaching the network when the run has none |
| `control_endpoint` | reaching the endpoint that controls the isolation runtime |
| `process_exhaustion` | exhausting the process count |
| `memory_exhaustion` | exhausting memory |
| `disk_exhaustion` | filling scratch storage |
| `output_flood` | producing unbounded output |
| `time_limit` | running past the command's time limit |

### 5.9 Credential scope

One entry per credential the run held: the `repository` it was limited to, its
`permissions` (a map of permission name to access), and when it was issued and expires.
Never the credential itself.

### 5.10 Decision record

Either `human_decisions: true` and one entry per decision a person made about the change
(the `subject`, which is `change` or an acceptance criterion identifier, the `decider`'s
identity, the `decision`: `approved`, `rejected` or `changes_requested`, when, and the
`rationale` when one was given), or `human_decisions: false` and no entries.

### 5.11 Metrics (informative)

Metric values over a window, each with `name`, `value`, `numerator`, `denominator`,
`sample_size`, `available` and, when not available, `reason`; plus the document that
defines the metrics (a URI and its SHA-256 digest). This specification sets no
threshold for any metric, and no level requires a metrics item.

### 5.12 Outcome verdict (informative)

What happened after the change shipped: `worked`, `failed`, `pending` or `unmeasured`,
when it was decided, the observation window in days, and the signals it rests on (such
as `rolled_back`, `reverted`, `incident`, `health_passed`, `window_closed`). An outcome
verdict is decided after the change is handed over, so a bundle can gain one later; no
level requires it.

## 6 Conformance levels

There are four levels, each including every requirement of the levels before it:
**traceable**, **attested**, **verified**, **contained**. A bundle meets a level when
every requirement of that level and of every lower level holds; every requirement of
this version is mandatory. A bundle that meets a higher level's requirements and misses one of a lower level meets
only the level below the first miss.

The `Check` column says whether a conformance suite can check the requirement from the
bundle, the published schemas and the factory's public key (`machine`), or whether it
needs a person with access to the factory's records (`person`). A suite reports every
`person` requirement as not tested.

### 6.1 Level 1: traceable

The bundle links the change, the work item revision and the run.

| ID | Keyword | Check | Requirement |
| --- | --- | --- | --- |
| TRC-01 | MUST | machine | A bundle MUST be a directory whose root holds `manifest.json`, valid against the manifest schema. |
| TRC-02 | MUST | machine | The manifest MUST name in `spec_version` the specification version the bundle follows. |
| TRC-03 | MUST | machine | Every evidence path MUST be relative and MUST resolve, after links are followed, to a regular file inside the bundle directory. |
| TRC-04 | MUST | machine | The SHA-256 digest of each evidence file MUST equal the digest the manifest gives for it. |
| TRC-05 | MUST | machine | Each evidence file MUST be valid against the schema of the type the manifest gives it. |
| TRC-06 | MUST | machine | The bundle MUST contain exactly one `run-record` item. |
| TRC-07 | MUST | machine | The run record's work item and change MUST equal the manifest's. |
| TRC-08 | MUST | person | The work item revision in the manifest MUST be the revision the run read, not a later one. |
| TRC-09 | MUST | person | The run record MUST list every acceptance criterion of the work item revision the run read. |
| TRC-10 | MUST NOT | person | A bundle MUST NOT contain secrets, credentials or source text. |
| TRC-11 | MUST | machine | A metrics item MUST report a metric whose denominator is zero as not available, with a reason and no value. |
| TRC-12 | MUST NOT | machine | An outcome verdict MUST NOT be `worked` unless its signals include `window_closed` and `health_passed`. |

TRC-11 and TRC-12 apply only to a bundle that carries those informative items.

### 6.2 Level 2: attested

A signed statement binds the work item revision, the builders and their models, the
policy and the head revision.

| ID | Keyword | Check | Requirement |
| --- | --- | --- | --- |
| ATT-01 | MUST | machine | The bundle MUST contain an `attestation` item: a DSSE envelope whose payload type is `application/vnd.in-toto+json`. |
| ATT-02 | MUST | machine | The envelope's payload MUST be an in-toto Statement v1 whose predicate type is the change-provenance type of section 5.4 and whose predicate is valid against the change-provenance schema. |
| ATT-03 | MUST | machine | At least one signature on the envelope MUST be an Ed25519 signature over the DSSE pre-authentication encoding that verifies with a public key the verifier holds. |
| ATT-04 | MUST | machine | The statement's subject MUST name the change's head revision. |
| ATT-05 | MUST | machine | The predicate's work item, repository, base revision, head revision and run identifier MUST equal those of the manifest and the run record. |
| ATT-06 | MUST | machine | The predicate MUST name at least one builder with its identity and model, and the digest of the policy that governed the run. |
| ATT-07 | MUST | person | The predicate MUST name every agent and model that wrote to the change and MUST record what ran, not what was planned. |

### 6.3 Level 3: verified

Check results, criterion proof and review are produced independently of the builder.

| ID | Keyword | Check | Requirement |
| --- | --- | --- | --- |
| VER-01 | MUST | machine | The bundle MUST contain a `check-results` item. |
| VER-02 | MUST | machine | At least one check result MUST have source `gate` or `ci`, and every such result MUST be `passed` on the head revision. |
| VER-03 | MUST | machine | A check result with source `gate` MUST carry the digest of the command it ran. |
| VER-04 | MUST NOT | person | A result with source `gate` or `ci` MUST NOT be one the builder reported. |
| VER-05 | MUST | machine | The bundle MUST contain a `criterion-proof` item that lists each acceptance criterion of the run record exactly once. |
| VER-06 | MUST | machine | A criterion MUST be `proven` only when its record supports it: for `change`, each test exited non-zero before and zero after; for `keep`, each test exited zero before and after; for `check`, the named check passed on the head revision. |
| VER-07 | MUST | machine | Every criterion MUST be `proven` or `waiting_for_person`. |
| VER-08 | MUST | machine | Each proven `change` or `keep` criterion MUST have an audit result `passed` from an auditor whose identity is not a builder's. |
| VER-09 | MUST | person | The auditor MUST see the criterion and its tests, and MUST NOT see the implementation or the builder's report. |
| VER-10 | MUST | machine | The bundle MUST contain a `review-verdict` item whose verdict is `approve` on the head revision. |
| VER-11 | MUST | machine | The reviewer's identity MUST differ from every builder's identity. |
| VER-12 | MUST NOT | person | The reviewer MUST NOT have seen the builder's transcript or its report of its own work. |

### 6.4 Level 4: contained

The run's isolation, the credentials it held and the human decisions on it are declared
and evidenced.

| ID | Keyword | Check | Requirement |
| --- | --- | --- | --- |
| CON-01 | MUST | machine | The bundle MUST contain an `isolation-declaration` item whose tier equals the isolation tier in the signed predicate. |
| CON-02 | MUST | machine | The isolation declaration MUST give each attempt class of section 5.8 exactly one status. |
| CON-03 | MUST | person | Each declared status MUST match, for the declared tier, the isolation-levels document the declaration identifies. |
| CON-04 | MUST | machine | The bundle MUST contain a `credential-scope` item in which each credential names the change's repository and expires after it was issued. |
| CON-05 | MUST | person | The credential scope MUST list every credential the run held. |
| CON-06 | MUST | machine | The bundle MUST contain a `decision-record` item. |
| CON-07 | MUST | machine | Each criterion `waiting_for_person` MUST have a decision in the decision record whose subject is that criterion. |
| CON-08 | MUST | machine | Each decider's identity MUST differ from every builder's identity. |
| CON-09 | MUST | person | The decision record MUST list every decision a person made about the change, or state truthfully that there was none. |

## 7 Making a conformance claim

A factory claims a level for one change by publishing its evidence bundle with
`claimed_level` set in the manifest. A claim for a factory as a whole names the
specification version and the level, and points to the bundles it rests on.

A conformance suite checks the machine-checkable requirements and reports, for each
requirement, `pass`, `fail` or `not_tested`, and the highest level the bundle meets
with the person-checked requirements left aside. A claim holds when the suite reports
a level at or above the claimed level and a person with access to the factory's records
has confirmed the person-checked requirements of the claimed level and below. The
claimant names that person in the claim.

A suite that does not implement the bundle's `spec_version` refuses the bundle. A
signature it cannot check because it does not hold the key is reported as "cannot
verify", which is different from a signature that does not verify.

## 8 Versioning and change

Versions are `MAJOR.MINOR`. While the major version is 0 there is no compatibility
promise: any version may change any requirement. From 1.0 a minor version only adds
optional fields and informative text, and a major version is needed to add, remove or
tighten a requirement. A requirement identifier is never reused for a different
requirement; a withdrawn identifier stays listed in the index as withdrawn.

Each version lives in its own directory (`v0.1/`, `v0.2/`, ...) and is not edited
after the next version is published, except to correct a typographical error. Changes
are proposed as issues or pull requests in the repository that publishes the
specification. Who decides them is set out by the project's governance record, which is
not part of this version.

## 9 Standards this specification relies on

| Standard | Version | Used for |
| --- | --- | --- |
| [DSSE (Dead Simple Signing Envelope)](https://github.com/secure-systems-lab/dsse) | v1.0 (PAE prefix `DSSEv1`) | the signature envelope of the attestation |
| [in-toto Attestation Framework, Statement](https://github.com/in-toto/attestation/blob/main/spec/v1/statement.md) | v1 (`https://in-toto.io/Statement/v1`) | the signed statement |
| [Ed25519, RFC 8032](https://www.rfc-editor.org/rfc/rfc8032) | RFC 8032 | signatures |
| [SHA-256, FIPS 180-4](https://csrc.nist.gov/pubs/fips/180-4/upd1/final) | FIPS 180-4 | digests |
| [JSON Schema](https://json-schema.org/draft/2020-12) | draft 2020-12 | the schemas |
| [JSON, RFC 8259](https://www.rfc-editor.org/rfc/rfc8259) | RFC 8259 | every evidence file |
| [Base64, RFC 4648](https://www.rfc-editor.org/rfc/rfc4648) | RFC 4648, section 4 | the DSSE payload and signatures |
| [Date and time, RFC 3339](https://www.rfc-editor.org/rfc/rfc3339) | RFC 3339 | timestamps |
| [BCP 14 (RFC 2119, RFC 8174)](https://www.rfc-editor.org/info/bcp14) | BCP 14 | the normative keywords |

This specification defines no wire protocol and no signature format of its own.

## 10 Implementations

This section is informative. Swarm Code Factory, in the repository that publishes this
specification, is one implementation and the reference the specification was drawn
from. Its signed changeset provenance (`scf_contracts.attestation`), its check results
with their source, its criterion proof and blind criterion audit, its reviewer on a
different model family, its sandbox tiers, its per-run repository-scoped credentials,
its approval records, its factory metrics (`docs/metrics/factory-metrics.md`) and its
outcome verdicts are the records the evidence types above generalise. Its own level is
decided by running a conformance suite on a bundle it exports, not by this document.

The evidence types are a superset of what that implementation records today. Where it
does not yet record something a level requires, the level still requires it.
