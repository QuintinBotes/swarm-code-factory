# Checking a bundle with the conformance suite

The suite in [`conformance/software_factory/`](../../../conformance/software_factory/)
checks an evidence bundle against [this specification](./spec.md). It runs offline and
reads only the bundle, the published schemas and index, and the public keys you give it.

## Run it

```bash
python conformance/software_factory/check_bundle.py BUNDLE --key factory-public-key.pem
```

- `BUNDLE` is the directory that holds `manifest.json`.
- `--key` is an Ed25519 public key in PEM form. Give it once per key. Get the key from the
  factory by a channel you trust; a bundle does not vouch for its own key.
- `--level` judges the bundle at that level instead of the level it claims.

For example, on a bundle published with the specification:

```bash
cd docs/software-factory-spec/v0.1/examples
python ../../../../conformance/software_factory/check_bundle.py valid/verified --key example-key.pub.pem
```

## Read the report

The report is JSON on standard output
([`schemas/report.schema.json`](./schemas/report.schema.json)):

| Field | Meaning |
| --- | --- |
| `claimed_level` | the level the manifest claims; `null` when the manifest is not valid |
| `checked_level` | the level the bundle was judged at |
| `result` | `pass`, `fail` or `cannot_verify` at `checked_level` |
| `highest_level` | the highest level whose machine-checkable requirements, and those of every lower level, all pass; `null` when not even the first level is met |
| `requirements` | one entry per requirement of the specification: its `status` and, unless it passed, the `reason` |

Requirements above `checked_level` are reported too, so a bundle that claims `attested`
and passes still shows what `verified` would need. A requirement is `not_tested` when it
needs a person, or when the evidence it reads is missing or not valid; the missing or
invalid evidence is itself a `fail` under the requirement that asks for it.

## Exit statuses

| Status | Meaning |
| --- | --- |
| 0 | the bundle meets the level |
| 1 | the bundle does not meet the level, for example because it was altered |
| 2 | refused: wrong usage, an unreadable key, or a specification version the suite does not implement; no report is printed |
| 3 | cannot verify: nothing failed, but the signature was made with a key you did not give |

Status 3 is not evidence of tampering, and it is not a pass.

## What the suite does not test

- The requirements marked `person` in [the index](./requirements.yaml). Each is reported
  as `not_tested` with the reason. A claim holds only when a person with access to the
  factory's records has confirmed them ([section 7](./spec.md#7-making-a-conformance-claim)).
- Whether the evidence is true. The suite checks that the bundle is complete, unaltered,
  signed and consistent. A factory that signs a false statement passes.
- Whether timestamps are well formed, except where a requirement compares them (CON-04).
- What a decision says: CON-07 asks for a decision on each criterion that waits for a
  person, not for an approval.
- The quality of the change, or the value of any metric.

Where the specification leaves room, the suite reads it strictly: ATT-06 needs at least
one builder whose `model` is known (not `null`), a proven criterion of kind `person` fails
VER-06, and when a bundle has several items of one type every one of them has to hold,
except that one approving review of the head revision is enough for VER-10.
