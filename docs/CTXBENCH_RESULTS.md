# ctxbench results

ctxbench (spec J §2.4, §2.4.1) asks whether the context Swarm Code Factory assembles for a
question holds the evidence a correct answer needs, and how large that context is. Its suite,
`ctxbench-scf` 1.0.0 (`packages/evaluation/scf_eval/benchmarks/ctxbench-scf/1.0.0/`), holds 60
questions written for SCF about Quayline, an invented berth-booking project, and the corpus they
are asked against, committed beside them: 39 repository files, 180 commits, 141 issues and 44 pull
requests, 468 chunks once ingested. No question, answer or corpus text comes from another
project's benchmark.

| Frozen by | Hash |
|---|---|
| Question set (questions and prompts) | `sha256:bdcb8ce30d5827b29b3fa63f77a86443ee9ab6aac95766e2a9f889ad48152c50` |
| Corpus (`corpus.jsonl`) | `sha256:ba44b1e91cf5b2ebad2cfdb015819e20a5a22fcf18daeec7e75b9b5fa9950a66` |

## Proxy lane: a regression gate over the committed corpus

The proxy builds the corpus into a fresh BM25-only workspace (no network, no embedder, no model),
calls `assemble_context` once per question with the MCP tool's defaults (8,000 tokens, the
`default` template), and counts a hit when the bundle holds any of the question's evidence. It is
a regression gate over this corpus, not a measure of answer quality. The default test suite
(`apps/api/tests/test_cli_ctxbench.py`) runs it and gates it against the committed baseline: it
fails when a question that hit in the baseline misses, or when the p50 bundle size rises more than
10% over the baseline's. A missing retrieval leg is an error, never a score. The gate and the test
also check spec J's 17,800-token p50 ceiling, but a proxy bundle is assembled within its
8,000-token budget and can never reach it. The live lane has a ceiling of its own, below.

The baseline, `proxy-baseline.json`, was taken with `scf-cli ctxbench proxy` after the suite was
hardened (see [Hardening before the freeze](#hardening-before-the-freeze)):

| | |
|---|---|
| Lane, embedder | proxy, none (BM25 only), on SQLite |
| Commit | `40dc252` (the hardening commit, on a clean tree) |
| Evidence recall | **0.9821** (55 of 56 answerable questions) |
| p50 bundle size | **2,086 tokens** (budget 8,000) |

| Category | Recall |
|---|---|
| decision | 1.00 |
| requirement | 1.00 |
| code-location | 1.00 |
| history | 0.875 |
| tracker | 1.00 |
| learned | 1.00 |
| temporal | 1.00 |

The one miss is `scf-hist-04`, which asks whether the time a visitor gets to finish paying was ever
cut without saying "hold", the word its two commits use. The four unanswerable questions have no
evidence and are not scored.

On Postgres the result is the same 55 hits, and the same bytes on every fresh database, but three
bundles are a little larger (`scf-hist-03`, `scf-temp-03`, `scf-trk-05`); the p50 is the same,
2,086 tokens.
Postgres rescores only the 200 chunks that `ts_rank_cd` ranks first (spec J §2.5), and those
questions match more than 200 chunks, so its top 20 can differ from SQLite's full scan. The gate
passes there too.

The corpus was grown once before it was frozen. With only the project's own documents and the
issues the questions are about (135 chunks), every question hit: a perfect score by construction,
which `docs/EVAL_RESULTS.md` treats as a red flag. Routine project traffic (maintenance tickets,
small requests, dependency bumps, routine commits and a berth table) was added until the corpus
held 452 chunks. The questions were not changed.

### Hardening before the freeze

The first baseline (recall 0.9643, 54 of 56, p50 1,708.5 tokens) was taken before #267 improved
retrieval with a symbol-definition boost and BM25 `b` lowered from 0.75 to 0.5. On the merged
retriever every question hit: 56 of 56, p50 1,889 tokens on SQLite and 1,893.5 on Postgres. That
is the saturation this suite's test refuses (`recall < 1`), so the owner chose, on 2026-12-08, to
harden the suite once before 1.0.0 is first frozen on main, record it here and keep the check.
This reacts to an observed score, so it is a form of tuning; it was done once, in two steps, with
the per-question evidence ranks in view, and is not repeated for later retriever changes: from
now on a perfect score fails the test and calls for a new suite version.

**Step 1: traps in the corpus (16 records).** Real repositories keep stale and look-alike text
beside the current truth, and a retriever has to rank past it. None of these records holds a
question's gold answer, and no question's evidence was changed.

| Trap type | Count | Records, and why each is tempting |
|---|---|---|
| Superseded decision | 3 | `docs/runbooks/nightly-invoice-run.md`, the runbook for the 02:00 invoice run that ADR-0009 removed, never updated. `docs/office-guide.md`, the office guide written for 1.0.0: every message by SMS, invoices from the 02:00 run. `docs/archive/requirements-draft.md`, the requirements draft the 2026-01-15 agreement replaced: a 30-minute hold, 14 nights, VAT included, winter from October to April, 0.3 m at mean low water. |
| Tempting wrong document | 3 | `docs/vendor/tide-feed.md`, the feed's own notes, which say its times are local time (`CLAUDE.md` says they are UTC). `docs/vendor/textwell.md`, the SMS gateway's notes (batches of 50, 429, 4p a segment). `deploy/quayline.env.example`, deployment overrides that look like the defaults. |
| Look-alike issue | 4 | #182, a storm text lost to a wrong mobile number, closed. #183, a card statement a penny out from a currency conversion, closed. #184, a slow tide fetch on Sunday afternoons, open. #185, seeded depths at North Basin that are wrong, open (beside `CLAUDE.md`'s E7, which is right). |
| Commits adding the files | 6 | One routine commit per new file, as the rest of the corpus has. |

Alone, the traps changed no hit: 56 of 56 still. They ranked high (the stale runbook came first for
`scf-dec-08`), and evidence fell in 12 bundles, for example `scf-trk-08` from 10th to 14th and
`scf-code-05` from 11th to 14th, but every piece stayed in the 20 chunks a bundle retrieves.

**Step 2: eight easy questions replaced by harder ones in the same category.** Each replaced
question had its evidence among the first three items and took its key words from the evidence
itself. Each new one is asked the way a user would ask it, in words the evidence does not use, and
most also meet one of the step 1 traps. The ids, categories and mix are unchanged.

| Id | Was | Now asks | Why it is harder |
|---|---|---|---|
| `scf-dec-01` | background work from a Postgres table instead of a message broker | why Redis or RabbitMQ was never brought in to run the jobs | names neither "Postgres" nor "background work" |
| `scf-req-08` | water a berth must leave under a keel | water a berth needs at low tide for a yacht drawing 1.8 m | needs the arithmetic, and the superseded draft's 0.3 m competes |
| `scf-code-01` | the check that decides whether a vessel fits a berth | the code that turns a catamaran away for a narrow slot | "fits", "vessel" and "berth" are gone |
| `scf-code-04` | the function that decides whether a night is at the winter rate | where a night in March is treated as off-season | "winter" is gone; "March" is everywhere |
| `scf-hist-04` | whether the booking hold was shortened from 15 minutes | whether the time to finish paying was cut, and why it was undone | "hold" is gone; the commits are one-line subjects |
| `scf-trk-07` | the issue about penny differences on invoices | the ticket about invoices not agreeing with the card machine | the look-alike #183 competes |
| `scf-learn-06` | billing tests, per the winter-rate postmortem | the dates tests for the charges should span after the July incident | `CLAUDE.md`'s clock-change lesson competes |
| `scf-temp-05` | which decisions have been superseded | which ADRs no longer describe how it works today | "superseded" is gone; the stale runbook and guide compete |

After both steps: 55 of 56 on SQLite and on Postgres, the miss above. Seven of the eight new
questions still hit; `scf-req-08` fell from 3rd to 10th and `scf-dec-01` from 2nd to 6th.

To reproduce, against any migrated database (each run builds a fresh workspace):

```bash
SCF_CTXBENCH_SUBJECT=example/quayline scf-cli ctxbench proxy --out proxy-result.json
scf-cli ctxbench gate proxy-result.json \
  --baseline packages/evaluation/scf_eval/benchmarks/ctxbench-scf/1.0.0/proxy-baseline.json
```

## Live lane: the baseline and the pass bar (#249)

In the live lane (`scf-cli ctxbench run`, `grade`, `report`, `gate`) Claude Code answers each
question through SCF's MCP server and another model grades the answer. It runs only when invoked by
hand, never in CI, and refuses without `ANTHROPIC_API_KEY` or `CLAUDE_CODE_OAUTH_TOKEN`. The second
comes from `claude setup-token` and uses a Claude subscription, not API credit; the costs in the
run's record are then what the API would have charged.

### The baseline

One run on 2027-01-01, at commit `ed10f2142`, of the question set and corpus above: 60 questions,
each asked three times. The agent was `claude-sonnet-5-5` at medium effort, the judge
`claude-opus-5-5`. Retrieval was BM25 only, without an embedder or a reranker, on Postgres.

| | |
|---|---|
| Score | **0.9833** (each of the three rounds alone: 0.9833) |
| Hallucinated answers | **0%** |
| Tokens per ask, over all its turns, p50 / p95 | **49,552** / 142,129 |
| The judge's agreement with itself | 0.9833 (the first ask of each question, graded twice) |
| Cost per ask at API prices, mean | $0.06 |

| Category | Score |
|---|---|
| decision | 0.97 |
| requirement | 1.00 |
| code-location | 1.00 |
| history | 0.94 |
| tracker | 1.00 |
| learned | 0.97 |
| temporal | 1.00 |
| unanswerable | 1.00 |

`scf-hist-06` was partly right all three times. `scf-dec-03`, `scf-dec-08` and `scf-learn-05` were
partly right once.

### The pass bar

| | A run passes when | How it was chosen |
|---|---|---|
| Score | 0.95 or more | 0.033 under the baseline: two of the 60 questions may be lost completely |
| Hallucinated answers | 7% or less | Spec J's figure, unchanged |
| Tokens per ask, p50 | 60,000 or less | About a fifth over the baseline |

The score bar is `packages/evaluation/scf_eval/ctxbench/live-bar.json`, with the baseline it came
from. `gate` refuses a run on another question set or corpus until the bar is set again.

Spec J's 17,800-token ceiling was another system's figure for the context it gathered. Here the
count is every token the agent used over all its turns, and the cheapest of the 180 asks took
25,372, so no run could have met it.

### What to know about these numbers

- **The rules were set after the results were seen.** The owner confirmed the bar, the token
  ceiling and the next point on 2027-01-02, with this run's figures in view.
- **An agent's own mistake no longer makes an ask invalid.** Under the first rule four of the 180
  asks did not count: in three the agent named a knowledge source wrongly, in one it called a tool
  that does not exist, and each time it went on to answer. Those answers were then graded, and all
  four were correct. Without them the score was the same, 0.9833. Any other tool error still makes
  an ask invalid.
- **15 of the 180 answers are second attempts.** The first rule asked again after any problem, and
  only the last attempt is kept, so why the first ones were refused is not on record.
- **It is one run.** How much the score moves from run to run is not known, and a score just under
  the bar may be chance. Run it again before you act on one.
- **It measures BM25 alone.** A server with an embedder or a reranker may score differently.
