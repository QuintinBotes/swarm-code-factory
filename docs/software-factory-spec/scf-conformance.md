# SCF's conformance to the Software Factory Specification

**Claim:** level **traceable** of [version 0.1](./v0.1/spec.md), recorded in
[`conformance/scf-claim.yaml`](../../conformance/scf-claim.yaml).

The claim covers the machine-checkable requirements. Under
[section 7](./v0.1/spec.md#7-making-a-conformance-claim) a claim holds only once a named
person has also confirmed the person-checked ones (TRC-08, TRC-09 and TRC-10 at this
level). Nobody is named yet, so read this as "the suite passes", not as a completed claim.

## Export a run's bundle

```bash
scf-verify --export-evidence <workflow run id> --workspace <workspace id> --out bundle/
python conformance/software_factory/check_bundle.py bundle/ --key scf-public-key.pem
```

The export holds only what SCF recorded for the run. An item with nothing recorded behind
it is absent, stored attestations are copied and not signed again, and text written by
people, agents and models stays out. The export stops if an item would hold a value shaped
like a secret.

| Item | Read from |
| --- | --- |
| `run-record` | the workflow run and the inputs its builder read; the work item's `revision` is a digest of those inputs |
| `attestation` | each stored attestation that names the change's head commit |
| `check-results` | the check attempt on the head commit, and CI as the merge guard read it |
| `criterion-proof` | the criterion proofs of that attempt, with their audit |
| `review-verdict` | the independent review of that attempt, unless the reviewer saw only part of the diff |
| `credential-scope` | the audit log's record of each repository token issued to the run |
| `decision-record` | the votes on the run's pull request gate |

Three item types are never exported. SCF records a run's isolation tier but not the status
of each attempt class for it (`isolation-declaration`). Its metrics describe a workspace,
not a run (`metrics`). It does not record the window an outcome was decided over
(`outcome-verdict`).

`change.repository` is the repository's name as SCF records it (`owner/name`), not a URI.
`factory.version` is the version that made the export.

## How the claim is tested

`tests/conformance/test_scf_passes_conformance.py` runs in the default test lane on every
change. It takes a governed run through SCF's check stage and attestation service with a
test key, exports it, and runs the suite on the bundle. The models are scripted, and the
test records the run's end itself, because a merge needs a repository host. The test fails
when the claimed level is above the level the suite reports, and when the table below
differs from the suite's report.

## The suite's report on that bundle

Result `pass` at `traceable`; highest level met: `traceable`.

| Requirement | Status | Reason |
| --- | --- | --- |
| TRC-01 | pass |  |
| TRC-02 | pass |  |
| TRC-03 | pass |  |
| TRC-04 | pass |  |
| TRC-05 | pass |  |
| TRC-06 | pass |  |
| TRC-07 | pass |  |
| TRC-08 | not_tested | A person: needs the factory's record of which work item revision the run read |
| TRC-09 | not_tested | A person: needs the work item revision itself, which the bundle only identifies |
| TRC-10 | not_tested | A person: no program can prove that a file holds no secret and no source text |
| TRC-11 | pass |  |
| TRC-12 | pass |  |
| ATT-01 | pass |  |
| ATT-02 | fail | $.predicateType breaks the statement schema (const) |
| ATT-03 | pass |  |
| ATT-04 | not_tested | the attestation's statement is not valid |
| ATT-05 | not_tested | the attestation's statement is not valid |
| ATT-06 | not_tested | the attestation's statement is not valid |
| ATT-07 | not_tested | A person: needs the factory's own record of which agents and models ran |
| VER-01 | pass |  |
| VER-02 | pass |  |
| VER-03 | pass |  |
| VER-04 | not_tested | A person: needs the factory's record of who produced each check result |
| VER-05 | pass |  |
| VER-06 | pass |  |
| VER-07 | pass |  |
| VER-08 | not_tested | the attestation's statement is not valid |
| VER-09 | not_tested | A person: needs the factory's record of what the auditor was shown |
| VER-10 | pass |  |
| VER-11 | not_tested | the attestation's statement is not valid |
| VER-12 | not_tested | A person: needs the factory's record of what the reviewer was shown |
| CON-01 | fail | the bundle has no isolation-declaration item |
| CON-02 | not_tested | the bundle has no isolation-declaration item |
| CON-03 | not_tested | A person: needs the isolation-levels document, which the bundle only identifies |
| CON-04 | fail | the bundle has no credential-scope item |
| CON-05 | not_tested | A person: needs the factory's record of every credential it issued to the run |
| CON-06 | fail | the bundle has no decision-record item |
| CON-07 | not_tested | the bundle has no decision-record item |
| CON-08 | not_tested | the attestation's statement is not valid |
| CON-09 | not_tested | A person: needs the factory's record of every decision people made |

The test's run has no repository host and no pull request gate, so it has no credential
and no decision to export (CON-04, CON-06). A run that opened a pull request has both.

## What the next level needs

Level **attested** needs these, which SCF does not yet meet:

| Requirement | Gap | Roadmap issue |
| --- | --- | --- |
| ATT-02 | SCF signs its own predicate (`changeset-provenance/v2`), not the specification's change-provenance predicate, and that predicate does not name the work item's revision | none yet |
| ATT-04, ATT-05, ATT-06 | read from that statement, so they cannot be checked until ATT-02 holds | none yet |

The signature itself verifies (ATT-01, ATT-03). Rewriting the statement at export time
would mean signing something SCF did not sign when the change was made, so the export does
not do it.
