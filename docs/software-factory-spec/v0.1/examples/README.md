# Example evidence bundles (Software Factory Specification v0.1)

These bundles illustrate the evidence format of [the specification](../spec.md). They
describe an invented factory, repository and work item.

- `valid/<level>/`: one bundle per level that meets that level and claims it.
- `valid/contained-policy-decider/`: a second `contained` bundle, whose change a
  versioned policy approved. A decider is a policy's identity (`policy:<id>@<digest>`)
  as well as a person's; the decisions people made are listed beside it.
- `invalid/<name>/`: bundles that each break exactly one requirement. The file
  `invalid/<name>.breaks` beside each one names the requirement it breaks.

| Invalid example | Breaks | How |
| --- | --- | --- |
| `traceable-digest-mismatch` | TRC-04 | the run record changed after its digest was recorded |
| `attested-payload-altered` | ATT-03 | one byte was added to the signed payload after signing |
| `verified-reviewer-is-builder` | VER-11 | the reviewer's identity is the builder's |
| `contained-credential-other-repository` | CON-04 | a credential names a repository other than the change's |

## The example key

The attestations are signed with an Ed25519 key made for these examples only. Its public
key is [`example-key.pub.pem`](./example-key.pub.pem). The private key was discarded
when the examples were made and is not in the repository. Do not trust this key for
anything but checking these examples.

## Regenerating

`python make_examples.py` (needs the `cryptography` package) rewrites `valid/`,
`invalid/` and `example-key.pub.pem` with a new key.
