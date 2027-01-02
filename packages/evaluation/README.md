# scf-eval

Golden task set, retrieval metrics, and quality evaluation harness.

Part of the [Swarm Code Factory](../../README.md) monorepo. Apache-2.0 licensed.

## Retrieval eval — two tracks

### 1. Honest real-corpus eval (the numbers to quote) — `scf_eval.corpus_eval`

The production hybrid pipeline (semantic pgvector leg + BM25 keyword leg → RRF
k=60 → cross-encoder rerank → attributed top-k) run with a **learned local
`sentence-transformers` embedder** (`all-MiniLM-L6-v2`, 384-dim, **no API key**)
over the **real SCF monorepo** (982 files, ~14.3k chunks), scored against a
curated 36-case golden set authored *against the real repo*:

```
recall@5 = 0.778   recall@10 = 0.861   MRR = 0.597   nDCG@10 = 0.660   (36 cases)
regression gate: recall@5 >= 0.70 AND nDCG@10 >= 0.60 → PASS
```

These are **honest** numbers — not perfect by construction. A mean recall@5 of
1.000 on the real corpus is treated as a **red flag** (suspected leakage /
trivial golden set), not a pass. Full scorecard, the fusion-vs-single-leg
ablation, the regression baseline, and the Track 1.4 resolution live in
[`docs/EVAL_RESULTS.md`](../../docs/EVAL_RESULTS.md).

```bash
# First run downloads the small model to the HF cache; later runs are offline.
uv run --with sentence-transformers python -m scf_eval.corpus_eval --write-report

# The opt-in test lane (learned model; skips without the extra / the flag):
SCF_RUN_REALEVAL=1 uv run --with sentence-transformers pytest -m realeval -q

# Optional hosted-reranker (Jina/Cohere) delta — needs a BYOK key in
# .env.integration (keys are never logged or written to the report):
SCF_EVAL_RERANKER=jina uv run python -m scf_eval.corpus_eval
```

### 2. Deterministic wiring check (NOT a quality headline) — `scf_eval.retrieval_eval`

A synthetic 25-file corpus + 27-case golden set scored with a deterministic
feature-hashing embedder and a fixture reranker. It scores a perfect
`recall@5 = 1.000` **by construction** and exists only to prove the pipeline
wiring and ranking logic end-to-end with **no network and no model** — it is a
wiring check, not a measurement of retrieval quality. It runs in the default
hermetic suite (`uv run pytest packages/evaluation -q`).

## Context benchmark — `scf_eval.ctxbench`

60 questions SCF wrote about Quayline, an invented project, with the corpus they
are asked against committed beside them and both frozen by hash
(`scf_eval/benchmarks/ctxbench-scf/1.0.0/`). Two lanes, wired to the database by
`scf-cli ctxbench` (`apps/api/scf_api/cli_ctxbench.py`):

- **Proxy** (no network, no model): does `assemble_context` return each
  question's evidence, and how large is the bundle? It runs in the default test
  suite against the committed `proxy-baseline.json` and fails on a lost hit or
  a p50 rise over 10%. Its bundles are capped at 8,000 tokens, so spec J's
  17,800-token ceiling never binds it. Baseline, after the
  suite was hardened once before it was frozen: recall 0.9821, p50 2,086 tokens.
- **Live** (by hand, needs `ANTHROPIC_API_KEY`, or the
  `CLAUDE_CODE_OAUTH_TOKEN` that `claude setup-token` makes for a Claude
  subscription): Claude Code answers through SCF's MCP server and an Opus judge grades the answers. A run passes
  with a score of at least 0.95, at most 7% hallucinated answers and a p50 of at most 60,000
  tokens per ask. Baseline, one run with BM25 only: 0.9833, 0% and 49,552 tokens.

Results and how to reproduce them: [`docs/CTXBENCH_RESULTS.md`](../../docs/CTXBENCH_RESULTS.md).

## End-to-end benchmark — `forge-factory-bench` (`scf_eval.sweval`)

Each case is an issue, a small repository and held-out tests the solver never sees,
split into fail-to-pass and pass-to-pass. A case is **resolved** when every
fail-to-pass test passes and no pass-to-pass test fails, run in a sandbox; it is
**not resolved** otherwise, and an **infrastructure error** when it could not be
scored at all (a setup command failed, the solver or the sandbox crashed).

The suite lives in `scf_eval/benchmarks/forge-factory-bench/<version>/`:

- `manifest.yaml` lists the case files; the suite is identified by its content hash.
- `cases/<id>.yaml` holds one case: the issue text (`query`), the repository tree
  (`metadata.repo`), the held-out test files (`metadata.held_out`) and the test ids
  (`metadata.fail_to_pass`, `metadata.pass_to_pass`). The harness strips the
  held-out keys before the solver sees the case and writes the held-out files over
  the solver's change before the tests run.
- `reference.yaml` holds each case's known-good patch. Only the reference solver
  reads it.

The solver's change is untrusted input to the scorer. A change that writes pytest's
configuration or shadows pytest (any `conftest.py`, `pytest.ini`, `tox.ini`,
`setup.cfg`, `pyproject.toml`, `sitecustomize.py` or `usercustomize.py`, or a
top-level `pytest.py`, `pytest/` or `_pytest/`) is refused and scored not resolved,
with the reason in the report. A held-out test counts as passing only when pytest's
JUnit report says it ran and passed; a skipped test does not count. Candidate code
still runs inside the test process, so a change built to tamper with pytest from
within can still lie; the sandbox is the boundary for that.

Version 1.0.0 has 20 cases and is frozen;
[`docs/benchmarks/forge-factory-bench.md`](../../docs/benchmarks/forge-factory-bench.md)
describes it and its reference baseline. Run it offline with the reference solver
(every case should resolve) or the empty solver (none should):

```bash
uv run python -m scf_api.cli_bench run \
  --suite-dir packages/evaluation/scf_eval/benchmarks/forge-factory-bench/1.0.0 \
  --solver reference --out bench-out
```

The report (printed as Markdown; with `--out`, also `report.json` and `report.md`)
states the suite slug, version and content hash, the SCF commit, the solver, its
model identifiers and total cost when it reports them, the sandbox tier, each
case's outcome with the pass-to-pass tests it regressed, the resolve rate and the
wall time. The command exits non-zero when any case is an infrastructure error.
With `--out`, every finished case is stored in `results.jsonl`; rerunning the same
command skips the stored cases, so an interrupted run resumes. A stored
infrastructure error is run again; delete a case's line to rerun any other. The file
belongs to one run: results from another suite version, SCF commit, sandbox tier or
solver (another reference patch set, another instance) are refused, never reported
under this run's provenance.

Any solver works through one interface (`scf_eval.sweval.Solver`): a public case in,
the files its change writes out. `run_suite` takes the sandbox provider as a
parameter. To score a running **development** SCF instance, push each case's
repository tree to branch `bench/<case id>` of a repository connected to the
instance, then:

```python
from scf_agent.sandbox import LocalSandboxProvider
from scf_eval.sweval import ScfInstanceSolver, run_suite

solver = ScfInstanceSolver(
    base_url="https://scf.example.com/api/v1",
    token=token,
    repository="acme/bench",
    clone_dir="path/to/local/clone/of/acme/bench",
    model="the-model-id",
)
report = await run_suite(suite_dir, solver, sandbox_provider=LocalSandboxProvider())
```

The adapter submits the issue to `POST /agent/runs` on the instance's direct run
path, waits for the run to finish, and collects the change from the branch the run
pushed. A run that made no commits scores not resolved.

### Scoring a governed (production) instance

Outside development the API refuses a repository-changing run that has no task (409
`governed_run_requires_task`, `governed_run_unsupported`, `ungoverned_run_refused`),
and a governed run delivers its branch only after its workflow's checks and gates.
Pass `governed=True`:

```python
solver = ScfInstanceSolver(
    base_url="https://scf.example.com/api/v1",
    token=run_token,
    repository="acme/bench",
    clone_dir="path/to/local/clone/of/acme/bench",
    model="the-model-id",  # the model the instance runs, checked, never sent
    governed=True,
    suite_version="forge-factory-bench@1.0.0",
    approver_token=approver_token,  # omit to approve each gate yourself in SCF
)
```

For each case the adapter finds the board task labelled
`bench:<suite_version>:<case id>`, or creates it on the case's base branch, and starts
a governed run on it with `POST /agent/runs`. It follows the workflow run
(`GET /workflow/runs/{id}`), not one agent run, so a retried step is followed too.
When the run waits at its spec or plan gate, the bench approver approves that gate.
It never decides the pull request gate: each case ends at a pull request awaiting
review, and nothing lands without a person (FR-018). The change is collected from
the pull request's branch. The case's cost is the sum over every attempt's agent
run; the model identifiers are the builder and reviewer models the run's reviews
name. A run that parks because its agent failed or its checks spent the retry
budget scores not resolved.

A refusal, a timeout, a cancelled run (a rejected gate), a run that pauses for a
person for any other reason, or a run on another model than `model` raises
`ScfInstanceError`, which the harness records as an infrastructure error naming the
reason.

The instance needs:

- the durable engine (`WORKFLOW_ENGINE_BACKEND=temporal`, a worker running) and the
  database board (`SCF_BOARD_BACKEND=db`), with a default project in the workspace
  the bench's tasks go to;
- the bench repository connected to the workspace, with the GitHub App able to push
  to it and open pull requests, and each case's tree on `bench/<case id>`;
- the builder's model set through the instance's model configuration
  (`SCF_MODEL_PROVIDER`, `SCF_MODEL_NAME`), since a governed run refuses a
  per-run `model`, and a reviewer model of another family set for the reviewer
  role, or every run pauses before its pull request;
- a run token (an API key) allowed to run agents and write board tasks;
- a named bench approver: a person's API key, or a bench-only credential an explicit
  approval policy allows to decide spec and plan gates in the bench's project. When
  the verifier drafts held-out scenarios for a spec, a person decides them before
  the spec gate can be approved (409 `held_out_scenarios_undecided`).

A task has one active run at a time. Before a case runs again, decide the pull
request gate of its previous run (or cancel the run); otherwise the start is refused
with `governed_run_active`. The reviewer's own model usage is not yet returned by
`GET /agent/runs/{id}`, so it is left out of the cost.

`forge-swe` 1.0.0 (`scf_eval/benchmarks/forge-swe/`) is a **wiring fixture, not an
agent benchmark**: it is frozen so the leaderboard, freeze and verify paths have a
suite to run, and its agent-task cases have no repository and no tests.

## Metrics — `scf_eval.metrics`

Pure, deterministic ranked-list metrics: `recall_at_k`, `precision_at_k`,
`reciprocal_rank`, `average_precision`, `hit_at_k`, and `ndcg_at_k`
(binary or graded-gain normalised DCG). The runner (`scf_eval.runner`) scores
golden cases into a `Scorecard` with a recall + nDCG dual regression gate.
