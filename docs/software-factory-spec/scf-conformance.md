# SCF's conformance to the Software Factory Specification

**Claim:** level **attested** of [version 0.1](./v0.1/spec.md), recorded in
[`conformance/scf-claim.yaml`](../../conformance/scf-claim.yaml).

The claim covers the machine-checkable requirements. Under
[section 7](./v0.1/spec.md#7-making-a-conformance-claim) a claim holds only once a named
person has also confirmed the person-checked ones (TRC-08, TRC-09, TRC-10 and ATT-07 at
this level). Nobody is named yet, so read this as "the suite passes", not as a completed claim.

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
| `attestation` | the stored change-provenance statement that names the change's head commit; SCF's own statements when the run has none |
| `check-results` | the check attempt on the head commit, and CI as the merge guard read it |
| `criterion-proof` | the criterion proofs of that attempt, with their audit |
| `review-verdict` | the independent review of that attempt, unless the reviewer saw only part of the diff |
| `credential-scope` | the audit log's record of each repository token issued to the run |
| `decision-record` | the votes on the run's pull request gate |

A bundle claims `attested` when it holds the specification's statement, that statement says
what the run's record says, and it names a builder's model. Any other bundle claims
`traceable`:

- a run attested before SCF signed this statement (#1068). It is not signed afterwards,
  and its bundle holds SCF's own statements as before;
- a run whose repository has no `.scf/policy.yaml`, so there is no policy to name;
- a run an external runner made. The runner's model is only its own claim, so the
  statement gives it as `null`, which ATT-06 does not accept.

## Check the statement with another tool

When SCF attests a change it signs two statements with the same key and stores both: its
own (`changeset-provenance/v2`), and the one of
[section 5.4](./v0.1/spec.md#54-attestation), which needs no knowledge of SCF. The second
is a DSSE v1 envelope over an in-toto Statement v1 with an Ed25519 signature. There is one
per run, repository and head commit, unless what it states changed between two attestations.

1. Get the envelope. In an exported bundle it is `evidence/attestation-<id>.json`. Over the
   API, `GET /attestations?workflow_run_id=<run>` lists the run's statements: take the `id`
   of the one whose `predicate_type` ends in `v0.1/spec.md#54-attestation`, then
   `GET /attestations/<id>/envelope > envelope.json`.
2. Get the public key from the factory's operator, not from the bundle
   ([where it is](../trust-layer.md#current-limitations)). SCF keeps it as base64 of the
   raw 32 bytes. As a PEM file:

   ```bash
   (printf '302a300506032b6570032100' | xxd -r -p; printf %s "$PUBLIC_KEY_B64" | openssl base64 -d -A) \
     | openssl pkey -pubin -inform DER -out scf-public-key.pem
   ```

3. Verify the signature over the DSSE pre-authentication encoding of `payloadType` and the
   decoded `payload`. Any DSSE library does this, and so does
   `scf-verify --attestation envelope.json --public-key "$PUBLIC_KEY_B64"`.
4. Validate the payload against the published
   [statement](./v0.1/schemas/statement.schema.json) and
   [change-provenance](./v0.1/schemas/change-provenance.schema.json) schemas.
5. Compare it with the repository. `subject[0].digest.gitCommit` is the commit you hold.
   `policy_digest.sha256` is the digest of the policy file on the base branch when the
   run started: `git show <commit>:.scf/policy.yaml | sha256sum` gives it for a base
   branch commit with that policy.

For a whole bundle, `check_bundle.py` does steps 3 and 4 and compares the statement with
the manifest and the run record. It needs no SCF code. A statement with one changed field
fails ATT-03.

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

`apps/worker/tests/test_temporal_end_to_end.py` does the same with a run that goes from
start to merge through the worker's real activities, with a scripted model and a local
stand-in for the repository host.

## The suite's report on that bundle

Result `pass` at `attested`; highest level met: `verified`.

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
| ATT-02 | pass |  |
| ATT-03 | pass |  |
| ATT-04 | pass |  |
| ATT-05 | pass |  |
| ATT-06 | pass |  |
| ATT-07 | not_tested | A person: needs the factory's own record of which agents and models ran |
| VER-01 | pass |  |
| VER-02 | pass |  |
| VER-03 | pass |  |
| VER-04 | not_tested | A person: needs the factory's record of who produced each check result |
| VER-05 | pass |  |
| VER-06 | pass |  |
| VER-07 | pass |  |
| VER-08 | pass |  |
| VER-09 | not_tested | A person: needs the factory's record of what the auditor was shown |
| VER-10 | pass |  |
| VER-11 | pass |  |
| VER-12 | not_tested | A person: needs the factory's record of what the reviewer was shown |
| CON-01 | fail | the bundle has no isolation-declaration item |
| CON-02 | not_tested | the bundle has no isolation-declaration item |
| CON-03 | not_tested | A person: needs the isolation-levels document, which the bundle only identifies |
| CON-04 | fail | the bundle has no credential-scope item |
| CON-05 | not_tested | A person: needs the factory's record of every credential it issued to the run |
| CON-06 | fail | the bundle has no decision-record item |
| CON-07 | not_tested | the bundle has no decision-record item |
| CON-08 | not_tested | the bundle has no decision-record item |
| CON-09 | not_tested | A person: needs the factory's record of every decision people made |

The test's run has no repository host and no pull request gate, so it has no credential
and no decision to export (CON-04, CON-06). A run that opened a pull request has both.

## Why the claim is not higher

The suite finds this bundle good for **verified** as well. SCF does not claim that level.
Whether a run meets it depends on that run: its checks, its criterion proof and audit, and
its review. The export does not judge those, so a bundle's claim stops at `attested`, which
rests on the signed statement alone. To see what a run supports, check its bundle with
`--level verified`.

Level **contained** also needs these:

| Requirement | Gap |
| --- | --- |
| CON-01, CON-02 | SCF does not record the status of each attempt class for a run's isolation tier |
| CON-04, CON-06, CON-07, CON-08 | met only by a run that opened a pull request and passed its gate, which this test's run does not do |
