# Beta gates, 2026-12-24

The record #200 asks for: what each of the six gates that had never run did. The commit is `main` at
`1a0c66429` plus the corrected gate commands that arrive with this record. The gates ran on a
developer's Mac through `make release-readiness`, which wrote [`RELEASE_READINESS.md`](../../RELEASE_READINESS.md).

| Gate | Command | Outcome |
|---|---|---|
| `G-DB` | `uv run pytest -m postgres -q packages/db` | Passed, on a disposable Postgres 16 with pgvector |
| `G-RAG-REAL` | `uv run --with sentence-transformers pytest packages/evaluation/tests -m realeval -q` | Passed, with the local learned embedder |
| `G-MCP` | `uv run pytest -m live_mcp -q` | Passed over real HTTP and stdio, against the repository's own reference server, not another vendor's |
| `G-MODEL` | `uv run --group providers pytest -m live_model -q -k 'not provider_swap'` | Not run: needs a model key |
| `G-GH` | `uv run pytest -m live_github -q` | Not run: needs a GitHub App and a test repository |
| `G-SLACK` | `uv run pytest -m live_slack -q` | Not run: needs a Slack test workspace |

The Beta bar is not met until the last three have run.

## What was wrong with the gates

- `G-MODEL` and `G-GH` selected no test, so they would have failed with every credential in place.
- `G-MCP` passed with both of its tests skipped, and `G-SLACK` with nothing posted, when only the
  settings they named were set.

Each gate now selects its tests by the mark they carry and names every setting they need. A gate
that needs settings fails when any of its tests is skipped.

`G-GH` therefore needs one real webhook delivery in the App's log. Leave the App's webhook on, with
any address, and push to the test repository once before the run ([runbook](../runbooks/live-github.md)).
