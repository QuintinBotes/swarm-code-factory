# Release Readiness

- **Target bar:** Beta
- **Overall verdict:** ❌ **NOT MET**
- **Generated (UTC):** 2027-01-02T17:38:34Z
- **Commit:** `2050c254238301fd910868cbc07ac6a76cd05db2`
- **Version (cz):** `0.1.1`

> A bar is **MET** only when every gate at-or-below it is `GREEN` or `MANUAL_ATTESTED`. `SKIPPED_NO_CREDS`, `MISSING_EVIDENCE`, `STALE`, `MANUAL_PENDING`, and `RED` all mean **NOT MET** — the engine never infers a pass.

## Beta gates (included)

| Gate | Blocker | Workstream | Status | Evidence (cmd/artifact) | Last-checked |
|---|---|---|---|---|---|
| `G-DB` | #6 | HARD-01 | 🟢 GREEN | uv run pytest -m postgres -q packages/db | 2027-01-02T17:38:34Z |
| `G-MODEL` | #1 | HARD-02 | ⏭️ SKIPPED_NO_CREDS | uv run --group providers pytest -m live_model -q -k 'not provider_swap' | 2027-01-02T17:38:34Z |
| `G-RAG-REAL` | #2 | HARD-04 | 🟢 GREEN | uv run --with sentence-transformers pytest packages/evaluation/tests -m realeval -q | 2027-01-02T17:38:34Z |
| `G-GH` | #1 | HARD-05 | 🟢 GREEN | uv run pytest -m live_github -q | 2027-01-02T17:38:34Z |
| `G-MCP` | #1 | HARD-06 | 🟢 GREEN | uv run pytest -m live_mcp -q | 2027-01-02T17:38:34Z |
| `G-SLACK` | #1 | HARD-07 | ⏭️ SKIPPED_NO_CREDS | uv run pytest -m live_slack -q | 2027-01-02T17:38:34Z |
| `G-BUILD` | #3 | HARD-08 | 🟢 GREEN | deploy/build-manifest.json | 2027-01-02T17:38:34Z |
| `G-TYPES` | #6 | HARD-12 | 🟢 GREEN | make typecheck | 2027-01-02T17:38:34Z |
| `G-SEC-AUTOMATED` | #4 | HARD-09 | 🟢 GREEN | uv run pytest -m security -q | 2027-01-02T17:38:34Z |
| `G-CRYPTO` | #5 | HARD-10 | 🟢 GREEN | uv run pytest -q apps/api/tests/test_auth_crypto_envelope.py apps/api/tests/test_cli_secrets.py | 2027-01-02T17:38:34Z |

## Verdict

The **Beta** bar is **NOT MET**: 2/10 selected gates are not satisfied.

- `G-MODEL` — SKIPPED_NO_CREDS: required env not set: ANTHROPIC_API_KEY, SCF_MODEL_PROVIDER (command not run)
- `G-SLACK` — SKIPPED_NO_CREDS: required env not set: SLACK_BOT_TOKEN, SLACK_SIGNING_SECRET, SLACK_TEST_CHANNEL (command not run)

## Honest asterisk (verbatim)

> Code- and evidence-ready for production, pending an external human penetration test and a real multi-week multi-tenant fleet soak — neither performable by the build agents; both are named, scoped, and handed off.
>
> Compliance attestation (SOC2 etc.) is out of scope.

