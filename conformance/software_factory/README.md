# Conformance suite for the Software Factory Specification

`check_bundle.py` checks an evidence bundle against the
[Software Factory Specification v0.1](../../docs/software-factory-spec/v0.1/spec.md) and
reports, for each requirement, `pass`, `fail` or `not_tested`, and the highest level the
bundle meets. It works on a bundle from any factory and imports nothing from the project
that hosts it.

It needs Python 3.12 or later and two packages: `cryptography` and `jsonschema`.

```bash
python check_bundle.py path/to/bundle --key factory-public-key.pem
```

To run it outside this repository, copy this directory and `docs/software-factory-spec/`,
and pass `--spec-root path/to/software-factory-spec`.

[How to read the report, the exit statuses and what the suite does not
test](../../docs/software-factory-spec/v0.1/conformance.md).

## Licence

The conformance suite is licensed under the
[Apache License, Version 2.0](https://www.apache.org/licenses/LICENSE-2.0). See
[`NOTICE`](./NOTICE). The text of the specification has its own licence, stated in the
specification.
