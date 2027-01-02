# Beta gates, 2027-01-02

The record #200 asks for, after the one of [2026-12-24](beta-gates-2026-12-24.md). The commit is
`2050c2542`: `main` at `102fd7049` plus the test fix that arrives with this record. The gates ran on
a developer's Mac through `make release-readiness`, which wrote
[`RELEASE_READINESS.md`](../../RELEASE_READINESS.md).

| Gate | Command | Outcome |
|---|---|---|
| `G-DB` | `uv run pytest -m postgres -q packages/db` | Passed |
| `G-MODEL` | `uv run --group providers pytest -m live_model -q -k 'not provider_swap'` | Not run: needs a paid model key. Moved to #1104 |
| `G-RAG-REAL` | `uv run --with sentence-transformers pytest packages/evaluation/tests -m realeval -q` | Passed, with the local learned embedder |
| `G-GH` | `uv run pytest -m live_github -q` | Passed for the first time, with a test GitHub App on a private test repository |
| `G-MCP` | `uv run pytest -m live_mcp -q` | Passed, against the repository's own reference server, not another vendor's |
| `G-SLACK` | `uv run pytest -m live_slack -q` | Not run: the owner skips the live Slack test for now |
| `G-BUILD` | `deploy/build-manifest.json` | Passed |
| `G-TYPES` | `make typecheck` | Passed |
| `G-SEC-AUTOMATED` | `uv run pytest -m security -q` | Passed, after the fix below |
| `G-CRYPTO` | `uv run pytest -q apps/api/tests/test_auth_crypto_envelope.py apps/api/tests/test_cli_secrets.py` | Passed |

**The Beta bar is not met.** `G-MODEL` and `G-SLACK` block it. The releases 0.1.0 and 0.1.1 were
tagged without it, by the owner's decision, and the notes of 0.1.1 say so.

## What the run found

- The webhook test in `G-GH` passed with any secret: it only checked that a changed delivery is
  refused. Once it had to verify a real delivery (#1110) it failed, because the saved secret was not
  the App's. With a new secret a real push verifies.
- `G-SEC-AUTOMATED` failed when it ran with `G-GH`'s settings. The tenant isolation test looked its
  made-up repository up on the real GitHub, so its setup stopped before it checked anything. No
  workspace reached another's data. The test now ignores those settings.
