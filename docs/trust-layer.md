# Trust layer

Four features that make autonomous change *verifiable* rather than merely
recorded. Where the [run-trace viewer](./concepts.md) answers *what did the
agent do*, the trust layer answers *can I prove it, could I replay it, did
anything adversarial catch it, and did this config change quietly make the
system worse*. Each feature is a self-contained, append-only record backed by
one Postgres table; none of them can mutate existing behaviour (every migration
is purely additive).

This document is written from the code. Where a capability is parked or
Phase-A, that is stated plainly in the feature's **Current limitations** — a
parked stand-in that looks like a pass is a trust hazard, so it is named.

For where these sit in the platform, see [Architecture](./architecture.md); for
the mental model, see [Concepts](./concepts.md).

| Feature | One line | Table | Migration |
|---------|----------|-------|-----------|
| [Attested Changesets](#attested-changesets) | DSSE-signed in-toto provenance over a changeset | `attestation` | `0036` |
| [Time-Travel Runs](#time-travel-runs) | Deterministic record-replay (and counterfactual fork) of an agent run | `run_recording` | `0037` |
| [Red-Team Gate](#red-team-gate) | A heterogeneous adversary must fail to break the change before the human gate | `red_team_record` | `0038` |
| [Self-Eval Gate](#self-eval-gate) | Block a config change that regresses a workspace's private per-repo suite | `benchmark_suite` (+cols), `self_eval_baseline` | `0039`, `0040` |

## The governed pipeline on Temporal

A feature run on the Temporal engine (`FeatureWorkflow`) now runs on real
activities from start to the `pr` gate (#170, split into #250 to #253). The
worker (`apps/worker/scf_worker/temporal_main.py` and `temporal_services.py`)
binds every activity except `scf.resume_agent`:

- **Guard inputs** read the execute preconditions from stored data. A connected
  repository target is always required, and so is a policy that parses, or none.
  A skill profile and a knowledge sync are required once the workspace has
  configured one.
- **The agent** runs the task's objective in a per-run worktree, on one
  `agent_run` row per attempt, and records the run branch and its head commit.
- **The clarifier** (#625) reads an attempt that stopped to ask a person something
  (`model_choice` or `confidence_gate`), before that person is asked. It is a
  read-only agent on the builder's model, over the spec and the commit the attempt
  left. It answers only with what the spec or a file it names says; then the agent
  runs once more and sees the question and the answer, as data. With no such
  answer, a failure, or a second question, the run pauses for a person as before.
  Each question and answer is on the run's context under `clarifications`. A stop
  for any other reason (a denied tool call, a spent cap) never reaches it.
- **What the agent is told about the repository** (#936,
  `apps/worker/scf_worker/run_knowledge.py`): before each attempt SCF searches the
  workspace's knowledge index and world model with the objective, its description
  and its criteria, and puts the passages, facts and accepted lessons it finds in
  the prompt, at most 8,000 tokens (4 characters each) of them. Each carries its
  source, and the whole block is data, not instructions. An issue's author chooses
  the words searched for, so the search never reaches another repository: none of
  its passages, and only facts and lessons about this one. Documents of the whole
  workspace come in only when every repository of the run
  [allows it](self-hosting/knowledge-sync.md#workspace-documents-in-runs). The agent run
  records the items and `knowledge_status` (`supplied`, `none` or `failed`, with
  counts) in its inputs and the ids in `context_refs`. A failed search does not stop
  the run.
- **The checks** run the repository's declared `policy.commands`, from the
  default branch, on a fresh worktree of that head commit, in a sandbox asked for
  no network (see the limitations below). A repository that declares none fails
  with `no_checks_declared`. Each check is recorded on the run's context under
  `checks` (command id, exit status, commit, start time, duration and a redacted
  tail of at most 400 lines of each output stream), and the agent's next attempt
  sees the failing ones in its prompt, as data. A declared check that fails runs
  again in the same worktree, up to the policy's `flaky_reruns` times (0 to 3,
  default 1), while the stage's time allows (#402). One that passes only on a
  rerun is `flaky`, with every attempt's exit status and duration recorded; it
  counts as failed and reaches the builder marked flaky, unless the policy sets
  `allow_flaky_pass: true`, when it counts as passed and the pull request body
  names it. The check stage's time limit is `CHECKS_ACTIVITY_TIMEOUT` (two hours
  by default). A policy's `setup` installs the repository's dependencies first
  (#693): it is recorded as the check `dependency_setup`, and when it fails no
  command runs ([dependencies](self-hosting/security.md#dependencies)).
- **An attempt after failed checks** continues on the last attempt's commit, as a revision
  after a review does (#1071, #387), so what was already looked at stays. The prompt says
  so. Everything that judges the change judges all of its commits against the base: the
  gates, each criterion's proof, the risk class, the reviewer (independent of the model of
  every attempt that wrote a part) and the evidence. It starts from the base branch, or
  from the pull request's head within a revision, when the last checked attempt left no
  commit, its commit is gone from the mirror or conflicts with the base, or it failed
  `secret_scan`, which reads every commit: a later one cannot take a credential out. A run over
  several repositories decides this for each. An
  [external runner](architecture/runner-protocol.md) always starts from the leased commit:
  the last attempt's commit is on no server the runner can fetch it from.
- **The diff gates** (#187, #316) run beside the declared checks, in the worker, on
  the diff from the merge base to the head commit
  (`apps/worker/scf_worker/diff_gates.py` over `scf_policy`'s `secret_gate`,
  `dependency_gate` and `sast_gate`). Each is one check, recorded like the others
  with a finding per line (file, line, rule), and fails on a finding or when it
  could not verify the change (`could_not_verify`, with the reason). A failed gate
  means no review and no pull request. A gate the worker could not run (no
  `bandit` or `semgrep`, a registry that errors or times out) pauses the run for a person with
  the reason, instead of spending the builder's retries. What they allow comes from
  the run's policy: its base branch's `diff_gates` block, at the commit the run
  started from (#681), so a change cannot loosen its own
  gates. Nothing from the change runs.
  - **`secret_scan`** matches the lines each commit adds, each commit message and
    each path a commit adds or renames against a small set of high-precision
    credential shapes (private keys; AWS, GitHub, GitLab, Slack, Stripe, Google,
    Anthropic, OpenAI, npm and PyPI tokens). A finding never holds the value, and
    a path that holds one is masked in every gate's recorded output.
    `secret_allowed_files` allows matches in named files only (no wildcard; a path
    is matched exactly), never in a commit message or a path; allowed matches are
    recorded as `allowed by policy`.
  - **`dependency_check`** compares each changed `pyproject.toml`, pip requirements
    or constraints file (`.txt`, `.in`) and `package.json`, and a `uv.lock` or
    `package-lock.json` changed beside its manifest, before and after the change.
    It asks PyPI or npm about every dependency or locked version the change adds,
    and fails on one the registry does not know or one published less than
    `min_dependency_age_days` ago (7 by default) unless `allowed_packages` names
    it. A pin is dated by its release's newest file (PyPI takes new files for an
    old release); a range by the newest release it may install (on PyPI
    pre-releases included, as pip and uv fall back to them). A
    locked package is identified by what is downloaded: a `uv.lock` entry's files
    must be its release's on `files.pythonhosted.org` and a `package-lock.json`
    entry's `resolved` its own tarball on `registry.npmjs.org`; files or a hash
    that change under the same release cannot be verified. A package counts as
    local (not looked up) only when the base branch's `[tool.uv.sources]` (the
    project's own, or the root's for a member of the base branch's workspace)
    takes it from the workspace or a directory in the repository and the change
    leaves that source as it was; a path to an archive is not local.
  - **Known vulnerabilities** (#945) are part of `dependency_check`. Each version the
    change adds is looked up in [OSV](https://osv.dev), and one with a known
    vulnerability at or above `diff_gates.vulnerability_severity` (`high` by default;
    `low`, `medium` or `critical`) fails as `vulnerable-dependency`, naming the
    advisory. One nobody has rated fails at any setting; `allowed_packages` exempts a
    package from the age check only. This covers PyPI and npm, and also what a change
    adds to `go.mod`, `Cargo.lock` and NuGet's files (`.csproj`, `.fsproj`, `.vbproj`,
    `.props`, `.targets`, `packages.config`, `packages.lock.json`), whose existence
    and age are not checked; `go.mod` and `Cargo.lock` still could not be verified for
    that reason. A range in a manifest is judged by the versions in the `uv.lock` or
    `package-lock.json` changed with it. Without one, or for a NuGet version the gate
    cannot resolve, the gate cannot tell what installs: it passes a package that has
    no advisory at that severity in any version, and asks the builder to pin the
    others. When OSV does not answer or the lookup is turned off, the check says that
    the lookup did not run and the run pauses for a person: that is never a pass.
    - The worker sends OSV's API (`https://api.osv.dev`) the ecosystem, name and
      version of each added dependency, and nothing else. A PyPI or npm name its
      registry does not know is not sent; Go and NuGet names are sent as written, so
      use the mirror when those names are private.
    - `SCF_OSV_LOOKUP=false` (Helm: `config.osvLookup: false`) turns the API off. It is
      on by default. Off and without a mirror, every change that adds a dependency
      pauses for a person.
    - Offline, set `SCF_OSV_MIRROR_DIR` (Helm: `config.osvMirrorDir`) to a directory
      that `worker` and `temporal-worker` can both read, such as
      `/srv/scf/worktrees/osv` on the Compose worktree volume, holding
      [OSV's data dumps](https://google.github.io/osv.dev/data/#data-dumps) as
      `PyPI/all.zip`, `npm/all.zip`, `Go/all.zip`, `crates.io/all.zip` and
      `NuGet/all.zip`. The API is then never called. A missing or broken dump pauses
      the run; an old one does not, so refresh them daily, writing each new file
      beside the old one and renaming it into place.
  - **The dependency gate is a deny-list over the install inputs it names, and
    fails closed on anything it cannot read**: a manifest or lockfile that is a
    symlink or does not parse; a requirements file pip may decode other than as
    UTF-8 (a BOM, or a `coding:` comment naming another codec); a URL, VCS, path
    or archive requirement (pip reads `stream.zip` as a local file); an option
    line (`-r`, `--extra-index-url`); an
    npm dist-tag (`latest`, `next`), `*`, or a range with a pre-release tag; a
    change to `[tool.uv]`, a `[tool.uv.sources]` entry that is neither a
    workspace member nor a path in the repository, another tool's table
    (`[tool.poetry]`, `[tool.hatch]`, `[tool.pixi]`...) or npm's `overrides`,
    `workspaces` or `packageManager`; another installer's or ecosystem's file
    (`uv.toml`, `pip.conf`, `.npmrc`, `pylock.toml`, `requirements.lock`,
    `hatch.toml`, `pixi.toml`, `environment.yml`, `poetry.lock`, `yarn.lock`,
    `go.mod`...), its name compared case-folded (`.NPMRC`, `Package.json`); and
    a lockfile changed without its manifest. Install inputs
    outside that list are not seen: a Dockerfile, a CI workflow, `tox.ini`, a
    pre-commit config, or a script that runs an installer.
  - **`sast`** runs `bandit` over the changed Python files and `semgrep` over the
    changed JavaScript, TypeScript, C#, Go, Java and Rust files (#946), ignoring
    `# nosec` and `nosemgrep`, and fails on a finding at or above `sast_severity`
    (`high` by default; `low` and `medium` are stricter). A changed path either
    reads that is a symlink or not a regular file, and a worker without the
    analyser, cannot be verified. Both are in the worker image. semgrep's rules are
    SCF's own, in `packages/policy-sdk/scf_policy/sast_rules.yaml`: commands run in
    a shell, code built at run time, TLS that is not verified, unsafe
    deserialisers, SQL built from text, unescaped HTML, MD5 and SHA-1. It fetches
    nothing and reports nothing. Where its parser does not know new syntax inside
    a line, the check's output notes the line and the rest of the file still
    counts; where it skips whole lines, the run pauses for a person. Other
    languages (Vue, Kotlin, PHP, Ruby, shell...) are not analysed.
  - **`test_integrity`** (#390) finds tests the change weakens: a deleted test
    file; a test present at the base and gone at the head (Python `def test_*`,
    JavaScript and TypeScript `it(`/`test(` names); an added skip,
    expected-failure or focus marker (`mark.skip`, `skipif`, `xfail`,
    `pytest.skip(`, `unittest.skip`, `it`/`describe`/`test.skip`, `.only(`,
    `xit(`, `@Disabled`), matched on any added line, in strings and comments too;
    and a changed test hook, as the held-out scenarios define one. Test files are
    `scf_policy.diff_gate.TEST_FILE_GLOBS`. A finding pauses the run for a person
    with `tests_weakened` and the files; the builder is not retried. With
    `diff_gates.test_integrity: report` the findings are recorded as allowed and
    the run goes on. Test files the change modifies without a finding are listed
    on the attempt as `tests_modified`, and the reviewer reads their diff first.
    The attestation counts each kind of finding.
  - **`scope`** (#396) holds every path the change adds, changes or deletes to
    the default branch's `write_rules`, with the tool-time matcher
    (`scf_policy.evaluator.first_match`): deny first, then allow, anything else
    denied. A denied path fails the check and reaches the builder's next attempt.
    A policy whose `write_rules.allow` is empty allows nothing, so it pauses for a
    person instead. A task's `allowed_paths` (globs, settable through the task API)
    narrow it further: a path outside them pauses the run with `out_of_scope` and
    the paths, and the builder is not retried. With none declared the attempt
    records `scope: undeclared`. Generated files get no exemption. Agent
    instruction files the change touches (`AGENTS.md`, `CLAUDE.md`, `GEMINI.md` at
    any depth, `.claude/**`, `.cursor/rules/**`, `.github/copilot-instructions.md`,
    and `CONTRIBUTING.md` at the root, in `.github/` or in `docs/`;
    case-insensitive, deletions included) are listed as `instruction_files`, and
    the reviewer reads their diff first. The attestation records the scope result
    and how many instruction files changed.
- **The end-to-end check** (#404) runs a repository's declared journeys when the
  change adds, changes or removes a file matching `e2e.paths`:

  ```yaml
  e2e:
    command: "make e2e"        # starts the app, waits for it, runs the journeys
    paths: ["web/**", "api/routes/**"]
    timeout_seconds: 900       # 1800 by default; never above the sandbox's limit
  ```

  The command runs, beside the declared checks, on its own fresh worktree of the
  head commit, in a sandbox asked for no network: a container tier keeps loopback,
  so the app can listen on a local port and the journeys reach it, but nothing
  outside. Its result is the check `e2e`; a failure or a timeout goes back to the
  builder with its output tail, like any check. When it does not run, the attempt
  records `e2e: not_required` (no path in `e2e.paths` touched) or
  `e2e: none_declared` (no `e2e` block), neither counted as a pass, and the pull
  request body says which. SCF does not install browsers: a journey that drives one
  needs a sandbox image that has it (and its driver, such as Playwright's), since
  the sandbox cannot download one.
- **Mutation testing** (#401) shows the reviewer where the tests pin nothing. A policy may
  declare a command that writes a
  [mutation-testing-report-schema](https://github.com/stryker-mutator/mutation-testing-elements)
  JSON report, which several engines produce:

  ```yaml
  mutation:
    command: "npx stryker run"
    report_path: "reports/mutation/mutation.json"   # from the repository root
    timeout_seconds: 900       # the default; never above the sandbox's limit
  ```

  It runs once the checks and the criterion proof passed, on a fresh worktree of the
  head commit, with the same network as the checks: none. Paths in the report are read
  from the repository root. Mutants that survive on lines the change adds go to the
  reviewer, up to 20 of them, and to the attestation with their counts. They block
  nothing. A report that is missing, malformed or late is recorded as `not_run` with
  its reason, and a policy without the block as `none_declared`; neither counts as a
  pass. Like every check, the block is read from the base branch, so a change cannot
  alter it for itself.
- **Admission** (#609) is a governed run's first step, before any model spend. It
  checks what every later step needs of the repository: a readable policy on the base
  branch that declares a `tests_command` and at least one check, a usable reviewer and
  adversary (below), the static analyser on the worker, and each declared command's
  program in the sandbox. A run with a gap ends `failed` with `admission_refused` and
  the list of gaps on its transition. `GET /repositories/{id}/readiness` gives the same
  list for a connected repository (`{id}` is its connection's), read with the
  workspace's roles.
- **The independent reviewer** (#173) judges a change whose checks all pass,
  before its pull request. It is an agent run with role `reviewer` on the
  workflow run, with read-only tools (`read_file`, `list_dir`, `search_code`).
  It is given the diff against the base branch and the acceptance criteria as
  untrusted data, cut at 60,000 characters (the verdict then says `truncated`).
  Its repository instructions are the base branch's root `AGENTS.md` (or the
  file that stands in for it, such as `CONTRIBUTING.md`), never one the change adds or edits.
  - **Its model** is the `reviewer` role's model in the workspace's or project's
    role configuration. The built-in default and a tier name count as not
    configured, and the provider's key comes from the worker's environment
    (`ANTHROPIC_API_KEY` or `OPENAI_API_KEY`). `local-cli:codex` runs the Codex CLI
    through the [CLI bridge](self-hosting/local-cli-provider.md#review-with-the-codex-cli)
    instead, with no key.
  - **Its family** must differ from the builder's model, which the builder's run
    records; the red-team harness uses the same family comparison
    (`scf_agent.providers.family`).
  - **Its verdict** is the check `independent_review`. `approve` lets the pull
    request open and is named in its body. `request_changes` (also any output
    that does not parse, as `unparseable_verdict`, and a reviewer run that did
    not succeed, as `reviewer_run_failed`) fails the checks, so the
    builder's next attempt sees the findings within the retry budget. A reviewer
    that is only unsure (low confidence, or asking for a person) never approves.
    The changes it asks for go to the builder with their findings. A doubted
    approval leaves the builder nothing to act on, so the run moves to
    `needs_human_input` with `reviewer_unsure` and the reviewer's own reason.
  - **Without a usable reviewer**, the run moves to `needs_human_input` with
    the reason: `reviewer_not_configured`, `reviewer_same_family`,
    `reviewer_family_unknown`, or `reviewer_unavailable` when its local CLI gave no
    answer. Every model that wrote the change counts as the builder's, also one a
    busy provider made it fall back to ([runbook](runbooks/live-model.md), #944).
  - **Each verdict**, its findings and both model ids are on the run's context
    under `reviews`.
- **The red-team adversary** (#283) attacks a change the reviewer approved,
  before its pull request, inside the same `scf.run_checks` activity
  (`apps/worker/scf_worker/red_team.py`). It is given the diff against the base
  branch and the acceptance criteria only as untrusted data, in the same fenced
  block as the reviewer, cut at the same 60,000 characters (the record's
  evidence then says `truncated`). Its repository instructions are the base
  branch's, as for the reviewer. Its test runs in the sandbox the declared checks
  get (the workspace's settings strengthened by the run's policy, no
  network) on a fresh, detached worktree of the head commit, which is removed
  afterwards, so the test never reaches the run branch.
  - **Its model** is the `adversary` role's model in the role configuration,
    resolved and keyed as for the reviewer, and its family must differ from the
    builder's (`HomogeneousAdversaryError` before any model call).
  - **The off switch** is the `adversary` role's model `off`, in any case (a
    workspace or project override): the run goes on, and the record reads
    `not_run` with the reason `red_team_off`.
  - **Its verdict** is the check `red_team` and a `red_team_record` row at phase
    `pr` with the head commit and both model ids, once per head commit. `blocked`
    fails the checks, so the builder's next attempt sees the failing test's
    output within the retry budget, and a new head commit is scanned again;
    `survived` lets the pull request open.
  - **Without a usable adversary**, the run moves to `needs_human_input` with
    the reason, and the record reads `not_run`: `red_team_not_configured`,
    `red_team_same_family`, `red_team_failed` (an unknown model family, an
    adversary run that did not finish, or a sandbox fault), or `could_not_verify`
    (its test could not start, for example because the test runner is not
    installed in the sandbox).
- **The pull request** is opened once: a retry finds the one already opened. A
  branch with no commits is not delivered, and without GitHub App credentials
  the step refuses.
- **A run with no plan has no `plan` gate.** SCF works a plan out from a spec, so a
  task without a spec document, such as one made from an issue, has none. Its `spec`
  gate says so before anyone decides ("What approving starts", and
  `gate_payload.no_plan`), and a person's approval of it starts the build.
  - **What is recorded:** the transition `plan_gate_skipped` and the audit entry
    `plan_gate.skipped`, both by `system`, with the reason, the spec approval's id and
    who gave it. Nothing is recorded as an approved plan: the builder is told that
    there is none.
  - **When the `plan` gate opens all the same:** the task has a spec document, also one
    that cannot be read or lists no requirements; the task or the run's objective sets
    `requires_approval.plan`; the `spec` request did not say it, as one opened before an
    update; or policy, not a person, approved the spec. Repository policy has no setting
    that asks for a plan approval.
  - **The `postgres_fsm` engine** always opens the `plan` gate: approving a
    spec there starts nothing by itself.
- **The gates** (`spec`, `plan`, `pr`) open approval requests, and only an
  approval moves the run past one: the transition route refuses the gate events
  (`409 gate_events_come_from_approvals`), and the web app decides them in the
  approvals inbox. Approving a `pr` request records its
  attestation when the decision is made. When the run's engine refuses the event
  (unreachable, or the merge guard: CI has not reported yet), the request's
  `gate_payload.workflow_event.status` reads `failed`, and the audit log gets an
  `approval` entry with status `workflow_event_failed` (the decider, the event
  and the error) before the decision's own entry (#182). The request's status
  stays `failed` until `POST /workflow/runs/{id}/gates/{gate}/sync` applies the
  event (for `pr`, with the same attestation); then the request reads
  `submitted`, and the audit log gets a further `workflow_event_synced` entry
  naming who ran the sync (audit entries are never changed). A failed audit
  write is logged and changes nothing else.
- **The merge guard reads CI and the spec itself** (#280, FR-011). For each `pr`
  approval, the workflow reads the check runs on the agent's head commit, with a
  token for the one repository that can only read checks. CI is green only when
  there is at least one check run and every one completed as `success`,
  `neutral` or `skipped`; none, a pending one, or any other conclusion is not
  green, and so is CI that cannot be read. The GitHub App needs the **Checks:
  Read-only** permission for this read. `spec_validated` comes from the gate's
  own criterion proof (#384, #392):
  - **A task with a spec:** the spec is read from the workspace's spec engine
    (#820), and each run records the spec version its proof was made against.
    `spec_validated` is true only when the spec is approved and the run has a passing
    proof, at the spec's current version and on its head commit, of every criterion
    its own task carries (#828; reason `spec_rollup`). A task that carries none must
    prove the whole spec. The reason names the others (`not approved`, `not in the
    approved spec` for a criterion the spec no longer has or words differently,
    `not validated`, `stale`, `proven on another commit`, `waiting for a person`).
    A criterion of the spec that no open task carries does not hold the change: the
    reason ends in `carried by no task: <ids>`, the run's gates show a warning that
    names it, and the spec dashboard keeps it uncovered.
    A spec that cannot be read also fails the run's checks, as `spec_readable`.
  - **A task with no spec but with acceptance criteria:** the run's own proof on
    its head commit decides (reason `task_criteria`). Only a task with neither is
    true with `no_spec`.
  - **A `person` criterion** counts once a person has approved the run's `pr`
    gate through the approvals service; until then the reason names it.
  - **A spec or store that cannot be read** leaves `spec_validated` false
    (`spec_unreadable: <error>`).

  A caller's `ci_status_green` or `spec_validated` is ignored. The run's
  `merge_guard` context records the head commit, the reason (`ci_green`,
  `ci_no_check_runs`, `ci_pending: <names>`, `ci_failed: <names>`,
  `ci_unreadable: <why>`) and where `spec_validated` came from. A refused
  approval is applied later through `gates/pr/sync`, which reads CI again.
- **An issue's `scf:run` label** starts a governed run for the issue's board
  task (creating the task when it has none). The label is not a spec approval
  (owner decision, 2026-11-15, FR-005): the spec gate still opens and waits for a
  person, and the label's sender is recorded as the run's starter on its first
  transition, never as an approver. The agent works from the objective built from
  the re-fetched issue, kept on the run. Tracker write-back for governed runs
  (#278) follows. The backend is read per process: the API, the Celery worker
  and the Temporal worker must all see the same `WORKFLOW_ENGINE_BACKEND` and
  `TEMPORAL_*` settings. A Celery worker without them treats the durable engine
  as not selected: in development it sends issues down the direct, ungoverned
  path, and elsewhere it refuses them.
- **`POST /agent/runs`** (#276) does the same for an objective that names a
  repository: it starts a governed run for the objective's `task_id`, and the
  agent works from the objective's text after the gates. An objective that names
  no repository is still run directly. The 202 names the run (`workflow_run_id`)
  and the agent run its first agent step will create (`run_id`). Until a person
  approves the spec and the agent starts, `GET /agent/runs/{run_id}` answers
  `pending`, with the run's state and `workflow_run_id` under `artifacts`. The
  request is refused with a 409 that names every problem it has, when it:
  - has no `task_id` and comes from a tracker reference, an agent or a key bound to no
    person (`governed_run_requires_task`). A person who names no task, also with a personal
    token that starts runs, gets a new one in the workspace's oldest project, with the
    objective's title, description and criteria;
  - names a task already on another repository (`task_repository_mismatch`), or
    asks for another `delivery` than the task's target (`task_delivery_mismatch`);
  - names a task with an active run (`governed_run_active`);
  - sets anything the governed agent would not apply, such as instructions, a
    model, a skill profile, actions or a second repository
    (`governed_run_unsupported: <fields>`, each with where it goes instead).
    Instructions go in the task's description, and the task sets the others.
- **An ungoverned run** is an agent run with no workflow run: one on the direct
  path, or a supervised multi-agent run (ADR-0007). Owner decision, 2026-11-15
  (spec FR-005): when the durable engine is unavailable, a production deployment
  refuses a repository-changing run; an ungoverned run is allowed only in a
  development environment (`SCF_ENVIRONMENT=development`), labelled as such
  (#277). So:
  - Outside development, a repository-changing run that would not get a workflow
    run is refused before it runs: `POST /agent/runs` answers 409
    `ungoverned_run_refused: <why>`, an issue's label is skipped with
    `ungoverned_run_refused`, and the worker refuses one already enqueued.
  - When the durable engine is selected but cannot start the run, the request
    is refused (503 `durable_engine_unavailable`, or the issue skipped with that
    reason). SCF never falls back to the direct path.
  - With the durable engine selected, the direct path delivers nothing: a run
    with no workflow run gets `pull_request: {"status": "ungoverned_refused"}`.
  - In development without the durable engine, the direct path runs as before.
    Its pull request body says the run was ungoverned, and every run with no
    workflow run records `governance: none` in its artifacts. The repository's
    declared checks run there only to judge acceptance criteria the agent claims;
    a change none of them judged says so in `artifacts.checks_not_run`, its summary
    and its pull request (#928).
  - Deployment: the production compose file passes `WORKFLOW_ENGINE_BACKEND`
    (default `temporal`) and the `TEMPORAL_*` settings to the API and the
    Celery worker, and starts the Temporal server and worker without a profile;
    only `temporal-ui` sits behind the `temporal` profile. A stack that sets
    another engine refuses repository changes. The Helm chart does the same with `temporal.enabled`
    and `temporal.host` (an external Temporal frontend; the chart bundles no
    server) and `TEMPORAL_CODEC_KEY` in its Secret: it renders a Temporal worker
    and gives the API, the Celery worker and that worker the same settings
    (#293). With the engine off, a Helm install refuses repository changes too.
    The dev stack (`make dev`) runs no engine by default, so its repository
    runs are ungoverned; set `COMPOSE_PROFILES=temporal` and
    `WORKFLOW_ENGINE_BACKEND=temporal` in `deploy/.env.dev` to start a dev
    Temporal and the Temporal worker and take the governed path (#638).
  - A report run (`run_kind: report`, #649) changes no repository, so it takes the
    direct path on every stack. Its checkout is mounted read-only and the agent has no
    tool that writes, commits or pushes; its report is in `artifacts.report`.
  - A repository target's `delivery` (#638, #931) says how a run delivers:
    `pull_request` (the default) pushes the run branch and opens a pull
    request; `branch` pushes the branch with a `contents:write` token and opens
    none, and records `delivery: {"mode": "branch", "branch", "commit",
    "status"}` with `pushed`, `not_configured` (no credentials) or `failed`
    (which fails the run). A governed run takes the task's target. With `branch`
    it still passes its gates, checks, review and adversary and gets its signed
    attestation; it then pushes the branch, or keeps it in the mirror when the
    workspace has no code host credentials (`not_configured`), records `delivery`
    on the workflow run and ends `closed` (event `branch_delivered`). It opens no
    `pr` gate: SCF merges nothing, so there is nothing for that gate to decide.
- **A cancel** at a gate expires that gate's open request with the reason
  `run_cancelled`, recorded as whoever cancelled the run. The workflow's own
  cancel path does it again, for a request it opened after the cancel arrived.

### One run over several repositories (#381)

A governed run changes every repository its task names: one agent, one set of gates and one
approval. A task gets several when a board route with several targets matches a labelled
issue, or when `POST /agent/runs` names them in `repo_targets`; one is `primary`, and
`depends_on` orders the merge. Names given twice, no or two primaries, a dependency
cycle and `delivery: branch` are refused before anything is cloned. Such a run needs
`SCF_RUN_EXECUTOR=inline` ([run executor](self-hosting/reliability.md#run-executor)).

- **The agent** gets a worktree and a sandbox per repository, each under that repository's
  own policy, and names the repository in every tool call. The run first claims its paths
  in all of them, so two runs do not change the same repositories at once.
- **Checks, the independent review and the adversary** run per repository, on its own commit
  and policy. Each is shown the acceptance criteria whose proof the agent put there (`repo`
  in `criterion_proof`); the primary has the rest. A repository left unchanged is not
  reviewed and gets no pull request.
- **Pull requests** open in merge order. Each description lists all of them. When one cannot
  open, or a later check fails, the ones already open get a comment and stay open; a retry
  opens only what is missing.
- **The `pr` gate** opens once every changed repository has green CI, an approving review and
  validated criteria. `merge_guard` on the run's context lists each repository and what it lacks.

A person merges the pull requests, in the listed order: SCF neither merges a group nor
integrates it automatically, and policy never approves its gates. All repositories must be on
one code host. Held-out scenarios run on the primary only, the agent is given retrieved
knowledge (#936) of the primary only, and the run record's evidence page and the exported
evidence bundle (#218) show the primary only.

### Current limitations

- **The adversary's test runs on the checks' sandbox tier (#184).** On the
  `worktree` tier that is the worker's host, and the command is the one the
  adversary chose.
- **Nothing retries a refused `pr` approval when CI turns green.** It waits for
  `gates/pr/sync`.
- **A repository with no declared checks spends the agent's retries** before it
  pauses (#272, an owner decision).
- **No .NET sandbox image ships (#528).** `deploy/sandbox` has python, node and
  go recipes. With no `languages` in the policy, the sandbox language is
  detected from the repository root (`package.json` gives node, `go.mod` gives
  go, `*.sln` or `*.csproj` gives dotnet, anything else python), and dotnet
  falls back to the python image. Before any model call, the agent's run
  checks that the program each declared command starts exists in its sandbox,
  and fails with `toolchain_missing: <program>` (for example
  `toolchain_missing: dotnet`) when it does not. To run .NET checks, build an
  image with the SDK on `sandbox-base`, list it in
  `SCF_SANDBOX_ALLOWED_IMAGES` and name it in the policy's `sandbox.image`.
- **Some builders cannot be reviewed.** A scripted builder records no model,
  and a local CLI other than Claude's or Codex's (`local-cli:muse`, for example) names
  no family the reviewer can be shown to differ from, so their runs pause with
  `reviewer_family_unknown` once their checks pass. A `local-cli:claude`
  builder is of Anthropic's family, and a `local-cli:codex` one of OpenAI's.
- **The review shares the check stage's time limit.** It runs in
  `scf.run_checks` after the declared checks, within `CHECKS_ACTIVITY_TIMEOUT`;
  an attempt that runs out of time runs the checks again.
- **The checks have network on the worktree tier (#184).** Only the container
  tiers enforce the no-network sandbox; the development-only `worktree` tier runs the
  commands on the worker's host with its network and environment.
- **Held-out scenarios run with network on the worktree tier (#184, #286).**
  As for the checks, only the container tiers enforce their no-network sandbox.
- **A retried check attempt runs the held-out scenarios again (#286).** Each run
  adds its own `held_out.ran` entries; the results route returns them all.
- **The held-out scenarios share the check stage's time limit (#286).** Each has
  its own limit (`SCF_HELD_OUT_TIMEOUT_SECONDS`, 300 s by default), so a hung
  one is recorded as `timed_out`; they run one after another, so many slow ones
  can still run the stage out of time.
- **The held-out test-hook guard is a deny-list, not a boundary (#286).** A
  scenario runs in the change's own checkout. The guard refuses the ways we know
  for a change to hook into the test run; the boundary is #184's container tier
  running the scenarios with the base branch's test setup.
- **The diff gates have limits (#187).** `sast` reads Python only; the worker
  image installs no `bandit` (`uv sync --no-dev`), so until it does (#311) every
  Python change fails `sast` as `could_not_verify` and the run pauses for a
  person. `secret_scan` finds only the shapes it names. `dependency_check` reads
  PyPI and npm only (no private registry or mirror), judges a range by the
  package's newest release rather than the newest one the range admits (so a
  range can fail on a release it excludes), reads only the root
  `pyproject.toml` as the workspace root, and does not follow a symlink the base
  branch already has to a file the change edits.
- **Drafts stored before migration `0051` name no run (#288).** The spec gate
  does not list, wait on or withdraw them; decide them through the scenario
  routes. A verifier's such draft (`drafted_by` `agent:...`) is never run, even
  approved (#286): it was drafted for some run's spec, not the current one.

### Held-out acceptance scenarios (#176)

A task can carry executable acceptance scenarios that the builder never sees:
files to overlay on the change's checkout and a command to run there. They are
stored in `held_out_scenario` (migration `0049`). No agent-facing surface reads
that table: not the context assembler, the MCP tools, the agent-run routes or
the builder's objective.

- **Who may manage them:** `POST`, `GET` and `DELETE
  /tasks/{task_id}/held-out-scenarios` need write access, so a reader gets `403`
  and a task in another workspace reads as `404`.
- **Drafts:** a scenario is created as a draft, recording the identity that
  drafted it. A file path that could leave the checkout is refused with `422`:
  an absolute path, a `..` segment, or a `.git` segment.
- **Approval and rejection:** `POST .../{id}/approve` and `POST .../{id}/reject`
  are a person's decision. An approval is recorded with who and when. A
  credential that is not a person (an agent, or an API key that does not decide
  approvals) is refused, and so is the user who drafted the scenario, through any
  credential. Only a draft is decided: approving a rejected or withdrawn
  scenario, or rejecting an approved or withdrawn one, is refused with `409`, so
  a rejected or withdrawn scenario can never become approved, and only approved
  scenarios are run.
- **Audit:** creating, approving, rejecting, withdrawing and deleting a scenario
  are chained into the audit log with who did it and, for a verifier's draft, the
  workflow run, never the files or the command.
- **Who drafts them (#258):** per the owner decision of 2026-11-15 (spec FR-022),
  a verifier agent drafts scenarios from the spec before the first `spec`
  approval opens (`scf.draft_held_out_scenarios`, behind the patch marker
  `held-out-drafting-258`, so recorded histories replay unchanged).
  - **Its model:** the reviewer role's configured model, which must be of
    another family than the builder's. A same-family model is refused before any
    model call (`verifier_same_family`); with none configured the run records
    `held_out: verifier_not_configured` and drafts nothing.
  - **What it sees:** the spec (the issue's or the task's text and its
    acceptance criteria) as untrusted data, and no tools.
  - **What is stored:** each scenario is checked against the store's rules and
    stored as a draft, drafted by `agent:<verifier run>/<model>`, with its own
    `held_out.created` audit entry. A scenario the store refuses is dropped with
    its reason.
  - **Why nothing was drafted:** the run's `held_out` records the reason, and the
    spec gate opens as before. The reasons:
    - `verifier_not_configured`: no reviewer model is configured, or there is no
      key for its provider;
    - `verifier_same_family`: the reviewer model is of the builder's family;
    - `verifier_family_unknown`: the builder's family cannot be shown to differ;
    - `verifier_run_failed`: the verifier's run failed or stopped early (a provider
      error, a refusal, its budget or its iteration cap);
    - `unparseable_scenarios`: its output did not parse;
    - `no_scenarios_drafted`: its output parsed, but nothing could be stored;
    - `no_spec_to_draft_from`: the spec has neither a description nor
      acceptance criteria.
  - **When the verifier is unsure:** it sees no repository, so it may finish below
    the confidence threshold or ask for a person. Scenarios that parse are then
    stored as drafts like any other, and the `spec` gate carries a warning with
    the confidence. What it says its risks are is not kept, since that text may
    quote a scenario.
  - **What is kept out of records:** scenario content. The verifier's agent run
    keeps only ids and titles, with no steps and no events; the workflow run
    keeps only ids and counts; the audit entry keeps only counts and the model.
- **Who approves them (#288):** the person who decides the run's `spec` gate,
  there, before the spec is approved.
  - **Where:** the `spec` approval request names the scenarios drafted for the
    run's spec in `gate_payload.held_out_scenarios`, by id and title only. A
    person with write access reads each one's files and command through `GET
    /tasks/{task_id}/held-out-scenarios` and approves or rejects it with the
    routes above. Each scenario records the run it was drafted for
    (`workflow_run_id`, migration `0051`); one a person wrote has none.
  - **An undecided scenario:** approving the `spec` gate is refused with `409`
    and `{"error": "held_out_scenarios_undecided", "scenario_ids": [...]}` while
    a scenario drafted for that spec is still a draft. This is a closed default
    (ADR-0007): an undecided scenario is neither run nor silently dropped; the
    person decides each one, then approves the spec. Requesting changes or
    rejecting the spec is never refused. A verifier's draft cannot be deleted
    (`409`), since deleting it would pass the gate undecided.
  - **When the spec changes:** each time the `spec` gate returns changes, before
    the gate opens again, the drafting step runs again (behind the patch marker
    `held-out-redraft-288`, so recorded histories replay unchanged). It first
    withdraws every scenario drafted for the run's earlier spec text, whatever
    its state, an approved one included, each with a `held_out.withdrawn` audit
    entry by `system`; then the verifier drafts again from the spec text the
    run now holds. For a run started on a task that is the task's current
    description and criteria, which a person can revise. A run started from an
    issue keeps the issue text fetched at dispatch (spec 001), so its redraft
    reads the same text and its earlier decisions are lost (an open question
    for the owner on #288). A withdrawn scenario is never decided and never run. If the redraft drafts
    nothing, the run's `held_out` records why, as for the first draft.
  - **What the builder can and cannot see:** no agent-facing surface reads a
    scenario's files or command, whatever its state, and the approval request
    and audit entries carry none. The titles are on the `spec` approval
    request, which any reader of the workspace can see, so a title should name
    the check, not spell it out. The builder learns nothing else about the
    scenarios beyond how many failed (#286).
- **Running them (#286):** in `scf.run_checks`, once the declared checks, the
  independent review and the red-team scan pass, the run's approved scenarios
  run on the change. The result is one more check, `held_out_scenarios`, so a
  failure takes the existing `checks_failed` route: no pull request, and the
  run goes back to the builder within the retry budget.
  - **Which run:** every scenario a person wrote for the task and every one the
    verifier drafted for this run, approved and not withdrawn. One drafted for
    another run of the task was decided against that run's spec and does not run,
    nor does a verifier's draft stored before migration `0051`.
  - **A change that hooks into the test run:** the scenarios run in the change's
    own checkout, so a change could make any of them pass, for example with a
    `conftest.py` that resets pytest's exit status. When `base...head` adds,
    changes or removes such a file, no scenario runs: the attempt's verdict is
    `could_not_verify` and the run pauses for a person with the reason
    `held_out_test_hooks_changed: <files>`. It never goes back to the builder.
    The deny-list, matched on file names in any letter case: any `conftest.py`,
    `pytest.ini`, `tox.ini`, `setup.cfg`,
    `sitecustomize.py`, `usercustomize.py`, `*.pth`, `jest.config.*`,
    `vitest.config.*`, `.mocharc*`, `build.rs`, `.pnpmfile.*` or `.npmrc`; a
    `pyproject.toml` whose `[tool.pytest*]` tables changed; a `package.json` whose `scripts`, `jest` or `mocha` changed;
    and a top-level module or package named like a program, or `-m` module, of
    an approved scenario's command (`pytest.py` or `pytest/` for `pytest`). It
    is a deny-list, not a boundary (see the limitations above).
  - **How:** each scenario gets its own fresh, detached worktree of the head
    commit. Its files are overlaid there, never through a link the change made:
    a link in a file's directory path is refused, and a link at the file's own
    path is replaced. Its command runs in the sandbox the declared checks get,
    with no network, within `SCF_HELD_OUT_TIMEOUT_SECONDS` (300 s by default,
    or the sandbox's own limit if lower). The worktree is removed afterwards, so
    the overlay never reaches the run branch.
  - **Pass or fail:** a scenario passes when its command exits `0` in time. One
    that times out (`timed_out`), cannot start (`could_not_start`: the overlay
    was refused, the sandbox failed, or the shell exited `126` or `127`) or
    exits otherwise (`exited_nonzero`) fails, with that reason.
  - **Where the results go:** each scenario's outcome (pass or fail, exit status,
    whether it timed out, duration, reason, the run, attempt and head commit) is
    a `held_out.ran` entry in the audit log, by scenario id, written as the
    scenario finishes. The output is not kept.
    `GET /tasks/{task_id}/held-out-scenarios/results` (optionally
    `?workflow_run_id=`) reads them back by scenario id and title, for people
    with write access only. They are not on the workflow run: its context, which
    `GET /workflow/runs/{id}` serves to readers, keeps only the check and, on
    each check attempt, the counts `held_out: {verdict, defined, passed, failed}`.
    `defined` counts the run's scenarios that are not withdrawn, whatever their
    state.
  - **No approved scenario:** with none, the check attempt records `held_out`
    with the verdict `none_defined`; with only undecided or rejected ones,
    `none_approved`. The run proceeds, and no check reports a pass. The run's own
    `held_out` stays the drafting step's reason (#258).
  - **What the builder learns:** the failing check is left out of the feedback
    its next attempt gets (`failing_checks`); the objective carries only
    `held_out_failed`, the number of scenarios that failed.
  - **The attestation:** the pull request's verification summary records
    `held_out` as the verdict and the counts `defined`, `passed` and `failed`,
    never a scenario id or title.

### Criterion proof (#384)

A task's acceptance criteria are proven by the gate itself, not claimed by the
builder. In `scf.run_checks`, once the declared checks and the diff gates pass
and before the independent review, each criterion is proven on the change. The
result is one more check, `criterion_proof`, so a failure takes the existing
`checks_failed` route.

- **The test command:** the run's `.scf/policy.yaml` (its base branch, at the
  commit the run started from) declares
  `tests_command`. The gate appends one test path or node id to it as a single,
  shell-quoted argument. A test id that is absolute, contains `..` or starts with
  `-` is refused (`invalid_test_id`).
- **The map:** the builder passes `criterion_proof` to `finish`, mapping each
  criterion id to `{"kind", "tests"}` (and `"check"` for kind `check`). The kinds:
  - `change` (the default): each test must fail on the code before the change and
    pass on the change;
  - `keep`: each test must pass on both;
  - `check`: proven when the named declared policy command, or `e2e` for the
    policy's end-to-end check (#404), passed on the head in the same run. A change
    that touches no path in `e2e.paths` runs no journey, so `e2e` proves nothing there;
  - `person`: neither run nor proven; listed as waiting for a person.

  An unknown criterion id or a malformed entry invalidates the whole map
  (`invalid_map`). A criterion the map leaves out is `not_mapped`. A mapped test
  whose file is not in the head commit is `test_not_in_head: <file>`.
- **The two trees:** each `change` and `keep` test runs alone, in the sandbox the
  declared checks get, with no network. Before: a fresh worktree of the merge base
  with the head's test files laid over it (the files the head adds or changes
  matching `tests/**`, `**/test_*.py`, `**/*_test.*`, `**/*.test.*` or
  `**/*.spec.*`, overlaid as held-out scenario files are). After: a fresh worktree
  of the head commit. Only the exit status is read. Any other outcome leaves the
  criterion unproven with its reason: `passed_before`, `failed_before` (a `keep`
  test), `failed_after` or `could_not_run` (a timeout, an exit of `126` or `127`,
  a sandbox or overlay failure, more than 10 tests, or the time budget,
  the policy's `proof_timeout_seconds` or else
  `SCF_CRITERION_PROOF_BUDGET_SECONDS` (900 s by default), ran out).
- **Pauses:** a task with criteria on a repository whose default branch declares
  no `tests_command` pauses for a person with `no_tests_command`; the builder is
  not retried. When the map would run a `change` or `keep` test, a change to a
  test hook, as the held-out guard defines it, pauses with
  `could_not_verify: <files>`. A task with no criteria runs no proof.
- **What the builder learns:** its next attempt gets the failing check's output:
  each unproven criterion id with its reason.
- **Where the results go:** each check attempt records `criteria`: per criterion
  its `id`, `kind`, `tests`, `before` and `after` exit statuses, `verdict`
  (`proven`, `unproven` or `waiting_for_person`) and `reason`. The attestation's
  verification summary records `criteria`: the proven, unproven and
  person-waiting counts and their criterion ids.
- **Limits:** the builder chooses the map; a test that fails for the wrong reason
  is #399's to catch. As for the checks, only the container tiers enforce the
  no-network sandbox (#184).

### Criterion audit (#399)

A test can fail before and pass after for the wrong reason. When
`criterion_proof` passes, a verifier audits each proven `change` or `keep`
criterion: one run per criterion, role `verifier`, no tools, on the reviewer
role's model, which must be of another family than the builder's
(`ensure_heterogeneous`). Its prompt holds the criterion text, the mapped test
files and the test files they import (Python imports of files matching the test
globs above), all from the head commit and labelled as untrusted data. It never
sees the implementation, the diff, the plan or the builder's report.

- **The question:** would these tests still pass if the criterion were false? It
  answers `{"would_still_pass": "yes" | "no", "reason"}`. `yes`, output that does
  not parse, a failed verifier run, or test text over 60 000 characters (reason
  `truncated`, and the verifier is not asked) leaves the criterion unproven with
  reason `audit_failed`. So does a verifier that is only unsure (low confidence, or
  asking for a person); the reason it gave for a `yes` is kept.
- **A doubted `no`** proves nothing, and the builder could do nothing with it. When
  that is all that failed, the run pauses with `verifier_unsure`, the criterion ids and
  the verifier's reason. When another criterion failed for sure, the builder goes on.
- **The check:** `criterion_audit`, before the independent review, through the
  existing `checks_failed` route. The builder's next attempt gets each failed
  criterion id with the verifier's reason. A retry of the same attempt reuses the
  recorded answers.
- **Pause:** with no reviewer model configured, or one of the builder's family,
  the run pauses with `verifier_not_configured` and nothing is audited.
- **Where the results go:** each audited criterion's record gains `audit`
  (`would_still_pass`, `reason`, `model`, `agent_run_id`). The attestation's
  `criteria` summary gains `audit`: `source: model`, the passed and failed counts
  and the failed ids.

### Audit sampling: how often each gate is wrong (#403)

When a governed run's `pr` gate opens, the run may be selected for a person's
audit. It is selected when a hash of its id falls under the workspace's
`audit_sample_rate` (0 to 1, default 0.1, set with `PUT /change-audits/settings`
by an admin), and always when a shadow-mode risk gate disagreed with what it let
through (#194). The selection is stored only in `change_audit`, with each gate's
outcome at that moment (`criterion_proof`, `criterion_audit`,
`independent_review`, `red_team`, `held_out_scenarios`: passed last, failed
before). No agent sees it. A person with write access lists the selected changes
(`GET /change-audits`) and records one verdict per criterion (`met`, `not_met`,
`cannot_tell`), whether they would accept the change, and a note
(`PUT /change-audits/{id}`). `GET /change-audits/report?since&until` returns, per
gate, the audited changes, the false accepts (the gate passed, the person found a
criterion `not_met` or would not accept) and the false rejects (the gate failed
earlier on the run, and the person accepted). It never names the auditor.
`failed_outcomes` stays `unmeasured` until #228 records outcome verdicts.

### Gate approval by policy (#615)

When a governed run's `spec`, `plan` or `pr` gate opens, the worker records what
policy would decide there, and why, as an `autonomy.gate_opinion` audit entry.
People deciding a pending gate never see this opinion. Policy considers approval
under these conditions:

- **`spec`:** the run has acceptance criteria and none is of kind `person`
  (`- **AC-1** (kind=person): ...` in `spec.md`), a held-out scenario is present
  that nobody rejected, and the risk estimate is `low` or below.
- **`plan`:** the run's plan covers every criterion, its predicted paths are inside
  the task's `allowed_paths`, and the estimate is `low` or below.
- **`pr`:** the change is eligible for automatic integration (below), standing
  authorisation aside, and its final class is `low` or below.

The **estimate** is the highest class the policy's `derive` rules could give a change
in the plan's predicted paths, or in the task's `allowed_paths` when it predicts none.
With neither, the rules' `fallback` applies. A change whose final class is above its
run's estimate is an estimate miss, and is not integrated automatically.

For each gate separately, the repository needs at least 50 human decisions and a
95% Wilson lower bound of at least 0.95 for agreement. Even perfect agreement needs
73 decisions to clear that bound. The worker checks the effective level at decision
time. Only `exception_only` and `dark` repositories with enforcing risk rules can
use policy approval. Requirements for a person and the risk threshold still apply.

An earned approval goes straight into the gate history and audit log as
`policy:<id>@<digest>`. It opens no inbox request and never counts toward agreement.
A fuse trip, pause or kill switch returns undecided gates to human review. A retry
of an already approved gate keeps its original decision.

A `pr` gate can open before its checks finish, so it is judged again within five
minutes of a person's decision, and only that opinion counts.
`GET /autonomy/agreement` reports, per repository, how many built changes were
compared with their estimate and how many were above it, and per gate how many people
decided, the share that agreed with the opinion, the lower end of that share's 95%
Wilson interval, and each disagreement. It does not name who decided.

### Autonomy levels per repository (#624)

Each repository is `supervised`, `exception_only` or `dark` (ADR-0021). It starts at
`supervised`. Every hour the worker computes the bar for the next level over the last
30 days. When every condition passes, it opens a promotion proposal in the admins'
inbox. Only an admin raises a level, one step at a time, and only on a pending
proposal whose bar still holds when they confirm it. A repository that fails readiness
(#609) is never raised. An input that is not measured yet reads "not met". At present
that is the canary restore rehearsal, and on the `dark` bar the exception, paging,
repair, benchmark and autonomy-budget figures of #625, #629, #627 and #626. Nothing
reaches `dark` until those exist.

The revert rate is read over the 30 days before the window, so every change in it has
had its full revert period and is not provisional.

The fuse drops a repository to `supervised` on its own, withdraws any proposal, writes
a critical audit entry, pages a person (`fuse_tripped`), and shows
it in the inbox for a day. It trips when two policy-approved changes are reverted or
get a `failed` verdict within 7 days (checked every five minutes), when an admin
records open critical or high security work, and when the factory is paused or stopped
over the repository. An admin may lower a level at any time.

The level decides what policy may do (`scf_api.services.autonomy.controls`). At
`supervised` a person decides everything. From `exception_only`, the auto-approver may
decide gates for changes at or below the policy's `automatic_threshold`, which is never
above `low`. Only `dark` deploys under a standing authorisation, and never a class the
policy gates. Without enforcing `risk_rules`, every level acts as `supervised`.

- `GET /repositories/{id}/autonomy`: the level, the policy's always-ask rules, each
  next-level condition with its value and whether it passes, and the history (from,
  to, cause, actor, time).
- `PUT /repositories/{id}/autonomy` (admin): `{"level", "reason"}` confirms the
  pending proposal or lowers the level. A raise with no proposal answers 409.
- `PUT /repositories/{id}/autonomy/security-work` (admin): `{"open": true|false}`.

---

## Automatic integration (#195)

An automation rule's `auto_merge` action integrates a low-risk agent change
into its target branch without a person, through a real call to the
repository host. It is off unless the rule sets `enabled: true`, and the task
repository's own policy must allow merging
(`review_rules.approval_required_for_merge: false`, `merge` in
`allowed_actions`); without a readable policy the secure default refuses it.

- **Which change.** The board task resolves to exactly one open pull request
  that an agent run opened for it. None, or more than one, is an error and
  nothing is integrated.
- **Eligibility.** All must hold, and a refusal names each one that does not:
  `risk_rules` are `enforcing`; a stored classification exists for the pull
  request's head commit, did not use the fallback, and its final class is at or
  below `risk_rules.automatic_threshold` (default `low`; a policy setting it
  above `low` does not load, and `high` or `critical` is never eligible); every
  check run on that head passed; the latest independent review approved; the
  run's attestation names that head; and the final class is not above the run's
  estimate from before the build, when it has one (#615).
- **Standing authorisation.** A repository is opted in by an approved
  `automation_action` request with `subject_type: auto_integration` and
  `gate_payload: {"repository": "<owner>/<name>"}` (`POST /approvals`), decided
  by a person; a reason is recorded when given. The newest such request a
  person decided stands: a later one they reject revokes it. While one stands,
  an eligible integration is not held; without one it is held for a person as
  every irreversible automatic action is (#191). The audit entry of each
  integration names the classification id and the authorisation id.
- **The queue.** SCF's own queue, unless the target branch requires the host's
  (see "The host's merge queue" below). An eligible change becomes an
  `integration_queue_entry` keyed by repository and target branch, and the
  action reports `queued`. The worker
  takes the oldest active entry of a key under a row lock, so one entry per
  key is processed at a time, in arrival order. It brings the branch up to the
  target's head, classifies an updated head again, confirms its checks, and
  integrates it at exactly that head; the action's result is `ok` only with the
  commit the host returned. An entry whose checks fail, whose branch conflicts
  or whose class changes leaves the queue with the reason, and the next one
  proceeds. A pull request already merged, by a person or by an attempt that
  did not record it, is done and is never merged twice. A beat entry resumes
  every key with an active entry every five minutes.
- **Tokens.** Checking a change reads with `contents`, `pull_requests` and
  `checks` read; a queue step adds `contents` and `pull_requests` write. Each is
  minted for the one repository from the workspace's own credentials (#186).
- **The host's merge queue (#259).** Each time an eligible change is handed
  to a queue, SCF asks the host whether the target branch's active rules
  require its merge queue (`select_queue`; on GitHub, a `merge_queue` rule from
  `GET /repos/{owner}/{repo}/rules/branches/{branch}`, which needs only
  `metadata` read, granted to every installation token). If they do, the entry
  is marked `native` and handed to the host's queue; otherwise, and for a host
  with no such queue, SCF's own queue is used. There is no setting that
  overrides the answer. When the host cannot be asked, the action returns an
  error that names the cause and neither queue is chosen.
  - *What SCF checks first.* Every eligibility precondition above, on the head
    the check read. The queue step hands the pull request in with that head as
    the expected head (GraphQL `enqueuePullRequest`), and that is the only
    write SCF sends: it never updates the branch and never calls the direct
    merge. When the host refuses because the head moved, the refusal is
    recorded (`auto_integration.refused`) and the new head is classified
    again; a change of class takes the entry out, otherwise it is handed in at
    the new head. Any other refusal takes the entry out with the host's reason.
  - *What the host checks.* The host re-runs the branch's required checks on
    its own combined commit and integrates in its own order. SCF does not
    classify that combined commit. **The repository owner must configure the
    required checks to run for the merge queue** (on GitHub, workflows
    triggered by `merge_group`); otherwise the host's queue waits on checks
    that never start.
  - *Following it.* The queue step reads the pull request's queue state on
    every pass and sends nothing again for one already in the host's queue,
    also after a worker restart. The action reports `queued` while it is
    there, and `ok` with the commit only once the host reports it integrated;
    a pull request a person integrated is recorded as done. One the host takes
    out of its queue leaves with `removed_by_host: <the host's reason>`, and
    handing in the same head again returns an error. If the repository's
    standing authorisation is revoked meanwhile, SCF removes the entry from the
    host's queue (`dequeuePullRequest`) and records `authorisation_revoked`.
    Every audit entry also names the queue used (`scf` or `native`).

Limits: an entry waits without a deadline for checks to start on an updated
branch; a held `auto_merge` that a person approves runs in the API process,
which has no repository policy, so it is refused there as before (the person
merges through the `pr` gate); a pull request opened by a direct agent run has
no independent review or attestation, so it is never eligible.

---

## Attested Changesets

### What it is

An **Attested Changeset** is a cryptographically signed, tamper-evident record
of the *truthful runtime provenance* of the agent run that produced a change —
what actually ran, never a planned or intended value. It is a
[DSSE](https://github.com/secure-systems-lab/dsse) (Dead Simple Signing
Envelope) wrapping an [in-toto v1 Statement](https://github.com/in-toto/attestation),
whose predicate (`ChangesetProvenance`) records the agent role and model, the
model version the provider reported, the spec revision the prompt was built
against, the sandbox isolation tier the commands executed under, a content hash
of the policy file (of an empty policy in statements signed before #1068, or when
the repository has none), the ordered tool names invoked (names only — no
arguments, since an attestation may be exported outside the trust boundary the
raw step log lives in), the human approver, the linked workflow/agent run, the
PR numbers, and the spec key/version.

The contract lives in
`packages/contracts/scf_contracts/attestation.py`. The signer/verifier
(`packages/observability/scf_obs/attest/signing.py`) uses raw **Ed25519** keys
and signs over the DSSE **PAE** (Pre-Authentication Encoding) of
`(payloadType, payload)`, so relabeling the payload type invalidates the
signature. Signing and verifying are pure and total — malformed input is "not
verified", never an exception.

#### A change an external runner made

SCF does not run, contain or gate what an [external runner](./architecture/runner-protocol.md) does
(#262). The predicate type is the same, with one more field, `external_execution`:

- `runner` is `runner:<id>`, read from SCF's own record of the lease.
- `reported_by_runner` holds what the runner said about its run: `model`, `tool_calls` and `isolation`.
  `provided` is `false`, and the values are empty, when it said nothing.

`sandbox_tier` is then `null`, `model` and `model_version` are empty, and `tool_calls` and `assisted_by`
are empty lists. A predicate that puts a runner's value there does not validate. A change SCF's worker
made has no `external_execution` field at all, so its signed bytes are what they were before #262.

Such an attestation proves what SCF did itself: the head commit, the policy in effect, the results of
SCF's own checks and the approver. It proves nothing about the runner's machine, the model or tools it
used, or the isolation it claims. `scf-verify` prints `execution: external, by runner:<id>`, and the
reported values as not verified.

**The signing key (#175).** `SCF_ATTEST_SIGNING_KEY` (a base64 32-byte Ed25519
seed) wins when it is set, and a set but malformed key fails *closed*. When it is
unset, the API and the worker use the deployment's **stored key**
(`apps/api/scf_api/services/attestation_keys.py`):

- **Where it lives:** the one-row table `attestation_signing_key` (migration
  `0048`). The private seed is encrypted under a subkey of the instance master
  key `SCF_SECRET_KEY` and is never stored in the clear.
- **How it is made:** the first process that signs generates the key and inserts
  it. A process that loses the insert race reads the winner's key, so the API,
  the worker and a restarted process all sign and verify with one key.
- **Who needs the master key:** every process that signs, so the API and the
  Temporal worker both need `SCF_SECRET_KEY` (the compose file passes it to
  both) unless `SCF_ATTEST_SIGNING_KEY` is set. Verifying reads only the public
  key, which is stored in the clear: `scf-verify` needs no master key.
- **If it cannot be read:** a stored key that cannot be decrypted with the
  current `SCF_SECRET_KEY` or a retained `SCF_SECRET_KEY_V<n>` fails closed
  instead of being replaced.
- **Development:** with no master key, a process-ephemeral key (one per process,
  nothing stored) is used only under the explicit `SCF_DEV_INSECURE` opt-in.

The `keyid` is the sha256 of the raw public key bytes: a content-derived id that
a verifier looks up, rather than trusting one the signer asserts.

**The key also signs the A2A Agent Card (#212).** When the installation has a key
that outlives a restart, set or stored, its public Agent Card carries a signature by
it, and `GET /a2a/jwks.json` serves the public half with the same `keyid`. A
development key never signs the card
([how a client verifies it](integrations/a2a.md#the-cards-signature)).

**Rotating the key.** Set `SCF_ATTEST_SIGNING_KEY` to a new seed on every
process: it takes precedence over the stored key, which is kept. Verification
uses the current key, so keep the old public key for the attestations it signed
and verify those with `scf-verify --public-key`.

**Rotating the master key.** The stored key follows the KEK rotation drill
(`docs/self-hosting/security.md`). While the old master key is kept as
`SCF_SECRET_KEY_V<n>`, the stored key is read with it and re-encrypted under the
new `SCF_SECRET_KEY`. Retiring the old key afterwards is safe once each process
has signed once. Replacing `SCF_SECRET_KEY` without keeping the old version
makes the stored key unreadable: set `SCF_ATTEST_SIGNING_KEY` instead.

**The commit (#175, #214).** The statement for a change that made commits has
two subjects:

- the workflow run, with the sha256 of the predicate. It is the same as before,
  so stored records keep their meaning;
- the change, named `<owner>/<repository>@refs/heads/<run branch>`, with the full
  head commit id as its `gitCommit` digest.

The pull-request attestation and the approver's attestation both name the commit.
The approver's attestation takes it from the run record: the latest builder run
whose recorded head differs from the commit the change starts from. A run that
made no commit names none, and its `head_commit` is `null`. Statements signed
before #214 keep their old subjects: the pull-request statement's commit subject
is named `<owner>/<repository>`, and an earlier approver's statement has no commit
subject.

The predicate adds the `repository`, the `base_commit`, the `head_commit` and
`assisted_by`: the agent and the model of the run that made the commits, or
`[]` when there are none. All are optional. Attestations signed before them still
decode and verify: a fixture signed by the code before #214 is checked in
`apps/api/tests/attest/test_attestation_api.py`.

**Commit trailers (#214).** Every commit made through the agent's `git_commit`
tool ends with two trailers:

```text
Assisted-by: scf-agent:claude-sonnet-4-5
Scf-Run: 6f1c...  (the agent run id)
```

- `Assisted-by:` names the agent and the model the run's client runs: the pinned
  or configured model for a provider, `local-cli:<cli>` for a local CLI (which
  ignores a pinned model), and `scf-agent` alone for the scripted client or an
  unknown model. A model is never guessed. The format is SCF's own (ADR-0016).
- The author and committer are `scf-agent <agent@scf.local>`, or the `name` and
  `email` of the `commit_identity` block in the default branch's policy file.
- No agent commit carries `Signed-off-by`: only a person can certify the
  Developer Certificate of Origin. A `Signed-off-by` line in an agent's message,
  in any letter case and behind any invisible format character (such as a
  zero-width space), is removed, and the tool result says so. So are
  `Assisted-by` and `Scf-Run` lines (and the `Forge-Run` lines agent commits
  carried before the rename), so that each commit has one of each, written by SCF.
- A message with a line starting with `---` is refused: `git interpret-trailers`
  and `git am` end the message there, which would hide the trailers.
- A squash merge or a cherry-pick makes a new commit. Its id is not the attested
  head, and its message may lose the trailers. The signed statement is the
  durable record, not the trailer: the pull request names its attestation, and
  the attestation names the head commit the agent made.

**What was verified (#175).** The predicate's `verification` block records:

- **`checks`:** each check's id, outcome (`passed`, `failed` or `flaky`, #402),
  number of attempts and `source` (#394), with a `checks_verdict`. The source says who produced the result: `gate` (SCF ran it),
  `ci` (read from the repository host), `model` (the adversary's verdict) or
  `agent` (the builder reported it). Only `gate` and `model` entries count toward
  `checks_verdict`; an `agent` entry never does. A `gate` entry carries the sha256
  of its command text (`command_sha256`), the commit it ran on (`commit`), the
  sandbox tier (`sandbox_tier`) and, for a digest-pinned container image, its
  digest (`image_digest`). The gates on the diff (`secret_scan`,
  `dependency_check`, `sast`) run in the worker, not in a sandbox: they name no
  tier, and their hash is over their rules. The held-out check's hash is over the
  scenario commands, which the run never records in the clear;
- **`ci`:** `pending` when the pull request opens; once the merge guard has read
  CI on the head commit, `passed`, `failed`, `pending`, `no_check_runs` or
  `unreadable` (#280, #394). The guard's read is kept once, under the run's
  `merge_guard` context key, which both the guard and the attestation read;
- **`phase`:** `pr` when signed as the pull request opens, `merge` when signed
  after the merge guard read CI; **`spec_validated`:** the guard's read of the
  spec's validation, `null` before it;
- **`reviewer`:** the independent reviewer's verdict and model;
- **`red_team`:** the verdict and model of a scan at the `pr` phase;
- **`held_out`:** the held-out scenarios' verdict (`passed`, `failed`,
  `none_defined` or `none_approved`) and the counts `defined`, `passed` and
  `failed`, never a scenario id or title (#286).

A stage that did not run reads `not_run`: never omitted, never a pass.
Attestations made before #175 have none of these fields and still verify. The
predicate type is `changeset-provenance/v2` since #394; a `v1` statement has no
`source`, `phase` or `spec_validated` and still verifies.

### Data model

`AttestationService` (`apps/api/scf_api/services/attestation_service.py`)
reads the strongly-linked rows for a workflow run (`AgentRun`,
`TraceabilityCriterionLink`, `SpecVersion`), assembles the `ChangesetProvenance`
predicate inside an in-toto `Statement`, signs it, inserts one append-only
`Attestation` row, and emits a `changeset.attested` event through the F39 audit
hash chain — whose `detail_ref` points back at the attestation row, and whose
returned `seq` is recorded on the row (`audit_seq`). Because the table is
append-only, the id is pre-generated so the audit event can reference it and
`audit_seq` lands in the single INSERT.

The `attestation` table (migration `0036`,
`packages/db/scf_db/models/attestation.py`) is append-only, hardened by the
shared Postgres BEFORE UPDATE/DELETE immutability trigger. Columns:
`subject_digest`, `predicate_type`, `envelope` (the full DSSE JSON),
`payload_hash` (sha256 of the PAE-encoded payload the signature covers),
`keyid`, nullable `workflow_run_id`/`agent_run_id`, `pr_numbers`, `spec_key`,
`spec_version`, `audit_seq`, and `merkle_leaf_hash` (reserved for a future
batch-Merkle anchoring scheme, unused today).

### API / CLI surface

Attestations are minted at two points, and no HTTP route mints one:

- **When a governed run opens its pull request.** `scf.open_pr_with_spec_traceability`
  signs one for the run's head commit before the pull request exists, once per
  run and head commit (a retry finds it). The pull request description names its
  id, payload digest and key id, and the command that verifies that attestation:
  `scf-verify --run <run> --attestation-id <id>`.
- **When the merge guard has read CI (#394).** `scf.load_guard_inputs` at the
  `merge` phase signs a second attestation for the same head commit, with
  `phase: merge`, each check run's name and conclusion as a `ci` entry, the CI
  verdict and `spec_validated`. A repeated read with the same verdict finds it; a
  read with another verdict (pending, then green) is signed again.
- **When the `pr` gate is approved.** `PrAttestationResolutionHook` is
  registered against the F36 approval system, so approving a `pr` gate that
  carries a `workflow_run_id` records a further attestation naming the approving
  user as `human_approver`.

**The specification's statement (#1068).** The first of these for a change also signs, with
the same key, a second statement: the
[Software Factory Specification](./software-factory-spec/v0.1/spec.md#54-attestation)'s
change-provenance predicate, which a tool can check without knowing SCF. It names the work
item and its revision, the base and head commits, the run, every model whose commits are in
the change, the digest of the policy file and the isolation tier. It is a row of its own in
`attestation`, told apart by `predicate_type`, with its own audit event. SCF's own
statement stays as it was, and it is the one the pull request, the approval and the run's
evidence name. A change with no recorded base commit, work item or policy file gets no
second statement. How another tool checks it is in
[SCF's conformance](./software-factory-spec/scf-conformance.md#check-the-statement-with-another-tool).

Records are surfaced **read-only over REST**
(`apps/api/scf_api/routers/attestations.py`), workspace-scoped with the same
auth/tenancy contract as the approvals router (cross-workspace ids read as
`404` — no existence leak):

| Endpoint | Returns |
|----------|---------|
| `GET /attestations` | One workspace-scoped page (`limit`/`offset`, newest first; filters: `workflow_run_id`, `agent_run_id`, `spec_key`) |
| `GET /attestations/{id}` | One record (`404` for unknown or foreign ids) |
| `GET /attestations/{id}/envelope` | The stored DSSE envelope as JSON (`payloadType`, `payload`, `signatures`), unchanged, for offline verification (`404` for unknown or foreign ids) |
| `GET /approvals/{id}/attestation` | The gate's linked run's newest attestation that names an approver, else its pull-request attestation (`404` when the run has none) |

Every attestation record (the list, the detail and the approval's read) carries a
computed `verified: bool`. The `/envelope` read does not: it returns the stored
envelope unverified, for the caller to verify. `verified` is produced by the **same
verification seam `scf-verify --run` uses**
(`scf_api.cli_verify.verify_stored_attestation`): re-derive `payload_hash`
from the envelope's PAE encoding, confirm it matches the recorded column, then
Ed25519-verify the signature against the deployment's verification key (the
public half of its signing key, configured or stored). A record this deployment cannot
vouch for honestly reads `verified: false` — the flag is computed per request,
never stored.

In the web app, the approvals review surface renders an attestation panel
(`apps/web/src/components/attestations/attestation-panel.tsx`, on the gate's
run-trace section next to the red-team badge) with three honest states:
signed + verified, signed + verification-failed, and confirmed-absent ("not
attested"). A failed fetch renders nothing: an error is not proof of absence.

Verification is offline-first via the `scf-verify` CLI (`python -m
scf_api.cli_verify`, `apps/api/scf_api/cli_verify.py`). Four
mutually-exclusive modes, all exiting **non-zero on any verification failure** so
they can gate a release:

| Mode | Does | Needs a DB? |
|------|------|-------------|
| `--attestation <file\|->` | Offline DSSE-verify an envelope's Ed25519 signature against `--public-key` (or the public half of `SCF_ATTEST_SIGNING_KEY`; without either it exits `3`) | No |
| `--run <id>` | Load every `Attestation` of the run (or only the one `--attestation-id` names), re-derive each `payload_hash` from the envelope's PAE and confirm it matches the recorded column, then verify the signature against `--public-key` or the public half of the deployment's signing key (configured or stored). It prints `missing:` for a head commit attested when its pull request opened but not yet once CI was read; that alone does not fail it | Yes |
| `--audit-export <ndjson>` | Re-walk an F39 audit-chain export offline: recompute each row's `payload_hash`/`entry_hash` and re-check the per-workspace `prev_hash` linkage | No |
| `--observability-audit <json>` | Check an answer of `GET /observability/audit`, the chain that holds approval decisions (#209): recompute each entry's `entry_hash`, and compare it with the `prev_hash` of the entry after it. It lists each approval with who decided it and where | No |

The `/observability/audit` chain runs across workspaces, and an answer holds one workspace's entries, the
newest 1,000 at most. So entries in between can be missing. `CHAIN INTACT WHERE PRESENT` then names the
number of gaps. An entry marked `not linked` has none after it in the export: its own hash matches, but a
change that also recomputed that hash would not show.

Exit codes: `0` verified / chain intact, `1` rejected or tampered, `3` no
database or no key to verify against (a "can't check" distinguished from a
"checked and it's tampered").

**From a commit to a verified statement.** A third party needs read access to the
workspace's API and the deployment's public key, and no access to its database:

1. Find the attestation. The pull request's description names its id. From the
   commit alone, read the agent run id from its trailer
   (`git log -1 --format='%(trailers:key=Scf-Run,valueonly)' <commit>`; a commit
   made before the rename carries `Forge-Run` instead) and list
   `GET /attestations?agent_run_id=<id>`.
2. Fetch the envelope: `GET /attestations/<id>/envelope > envelope.json`.
3. Verify it offline:
   `scf-verify --attestation envelope.json --public-key <deployment public key>`.
   It exits `0` and prints `VERIFIED` and each subject.
4. Check that a subject's `gitCommit` is the full id of the commit, and that its
   name is the repository and branch expected.

**A run's evidence as a bundle.** `scf-verify --export-evidence <run> --workspace <id>
--out <dir>` writes what SCF recorded for a completed workflow run in the
[Software Factory Specification](./software-factory-spec/v0.1/spec.md)'s format, which
its conformance suite checks offline. What it holds and the level SCF claims are in
[SCF's conformance](./software-factory-spec/scf-conformance.md).

The envelope is a standard DSSE envelope with an in-toto v1 Statement and an
Ed25519 signature over the PAE. Other DSSE and in-toto tooling can verify it with
the same public key. The signature's `keyid` is the sha256 of the raw public key,
so a verifier can check that it holds the key that signed.

### Current limitations

- **Minted only by the pipeline.** The REST surface and the approvals-UI panel
  are **read-only**: there is deliberately no endpoint to trigger or mint an
  attestation.
- **REST `verified` is deployment-relative.** The endpoints verify against the
  public half of this deployment's current signing key. After a rotation, older
  attestations read `verified: false` here and verify with `--public-key`.
- **The public key is handed out by the operator.** No endpoint publishes it. It
  is the public half of `SCF_ATTEST_SIGNING_KEY` when that is set, else the
  `public_key_b64` column of the `attestation_signing_key` row.
- **CI reads `pending`** in the attestation signed when the pull request opens;
  the CI verdict is in the second, `merge`-phase attestation (#394). The red-team scan reads the latest `pr` scan's verdict: `not_run` when
  the workspace turned the scan off.
- `merkle_leaf_hash` is reserved and unused; there is no batch-Merkle-root
  anchoring yet.

---

## Time-Travel Runs

### What it is

**Time-Travel Runs** is deterministic record-replay of an agent run. The two
nondeterministic boundaries — LLM completions and tool calls — are recorded into
a redacted **cassette** (`RunCassette`) keyed by call-order. Replay does **not**
re-seed the model (the target providers 400 on `seed`/`temperature`); it
substitutes the recorded response/result back in by call-index, so no live model
or tool is ever touched during a replay. A per-call divergence canary reports
the first point where a re-run stops matching the tape.

Recording is opt-in behind `SCF_RECORD_RUNS=1` (default **off**). When
enabled, `build_agent_runner`
(`apps/worker/scf_worker/agent_runner.py`) wraps the model and tools with
`RecordingModelClient` / `RecordingToolRegistry` bound to a fresh cassette;
`persist_run_recording` then redacts the cassette, offloads oversized tool
outputs to the artifact store, and inserts an append-only `RunRecording` row.

### Data model

The `run_recording` table (migration `0037`,
`packages/db/scf_db/models/run_recording.py`) is append-only via the shared
immutability trigger. Columns: nullable `agent_run_id`/`workflow_run_id`, the
redacted `cassette` snapshot (LLM calls, tool calls, and the redacted env, keyed
by call-index), `model` (the id the run was driven under — nullable, since a
tool-only run has no model to report), and `content_hash` (sha256 of the
cassette's canonical JSON — a whole-tape fingerprint).

### API / CLI surface

Two endpoints on the agent router (`apps/api/scf_api/routers/agent.py`), both
loading the workspace-scoped recording (404 for a missing or foreign-tenant
one):

| Endpoint | Permission | Behaviour |
|----------|-----------|-----------|
| `POST /agent/runs/{run_id}/replay` | `READ` | Re-run the objective by substitution and return a per-step diff plus any divergence. Read-only — never mutates the recording or produces a new persisted run. |
| `POST /agent/runs/{run_id}/fork` | `RUN_AGENT` | Counterfactual fork: replay up to `fork_index`, then from the fork on, LLM completions run against a **different** model (`model`, optionally with a `prompt_override` appended to the system prompt) and tool dispatches run **live**. If the pre-fork prefix no longer reproduces the tape, the fork aborts and the divergence is reported. |

The `scf-replay` CLI (`python -m scf_api.cli_replay`,
`apps/api/scf_api/cli_replay.py`) loads a persisted cassette by id, replays a
supplied objective by substitution, and prints a step-by-step diff. Exit codes:
`0` reproduced, `1` diverged or error, `3` no database configured.

A web surface exists at
`apps/web/src/components/run-trace/time-travel-replay.tsx`.

### Current limitations

- **Recording is opt-in and off by default** (`SCF_RECORD_RUNS=1`). A run not
  recorded has no cassette to replay or fork.
- Replay is **by call-index substitution**, not model re-seeding — a structural
  change to the run (different tool order) diverges rather than silently
  re-running.
- A tool-only run (zero LLM calls) records `model=None`.

---

## Red-Team Gate

### What it is

The **Red-Team Gate** puts a distinct **adversary** agent between a candidate
change and the human implementation gate. The adversary runs a **heterogeneous**
model — a different provider than the coder used — and is scoped to the
`ADVERSARY` role tools: it may read the repo, author a candidate failing test,
and run SAST, but it can **never edit product code**. It attacks the candidate
diff, and a change is **BLOCKED** only when:

- the adversary's authored test **actually fails when executed in a sandbox**
  (non-zero exit) — an *executed* failing test, never the adversary's own
  self-reported pass; or
- the adversary reports a structured spec-violation that references a **real**
  `AcceptanceCriterion` of the spec.

Otherwise the change earns a `survived` verdict — the "survived adversarial
review" signal that feeds the Attested Changeset. Heterogeneity is enforced up
front: a homogeneous adversary (same provider as the coder) is rejected with
`HomogeneousAdversaryError` before any model or sandbox work. The harness lives
in `packages/multi-agent-coordinator/scf_coordinator/red_team.py`
(`run_red_team`).

### Data model

The `red_team_record` table (migration `0038`,
`packages/db/scf_db/models/red_team.py`) is append-only via the shared
immutability trigger. Columns: nullable `workflow_run_id`, `verdict`
(`blocked`, `survived` or `not_run`), `kind` (`failing_test`, `spec_violation`
or `not_run`; `parked` on records made before #174), `evidence` (the structured
attack result, and the `phase` the scan ran at: `spec` or `pr`), and the
heterogeneous `adversary_model` / `coder_model` pair (both nullable — a
`not_run` record has no adversary model). The table has no phase column, so the
phase lives in `evidence`; a record without one is a `spec` scan.

### API / CLI surface

The gate runs on **both** engine spines, minting the same verdict contract
through the shared `scf_workflow.red_team_gate` helper:

- **Temporal (V2)** — driven inside the workflow
  (`packages/workflow-engine/scf_workflow/temporal/workflows.py`): after the
  spec is drafted and clarified but **before** the human spec-approval gate, the
  workflow runs a red-team scan. A `blocked` verdict routes the change back for
  changes (→ clarification → spec review) so a human must address the finding;
  any other verdict proceeds unchanged. The `scf.run_red_team_scan` activity
  (`packages/workflow-engine/scf_workflow/temporal/activities.py`) returns
  exactly `self._red_team_fn(inp)` and persists nothing itself; the worker's
  bound `red_team_fn` (`apps/worker/scf_worker/temporal_services.py`) records
  the `RedTeamRecord` and, on a survive, the `redteam.survived` audit event
  through `ensure_red_team_verdict`, once per run and phase. At the `pr` phase,
  after the checks and the independent review pass, `scf.run_checks` runs the
  real adversary and records its verdict once per head commit (#283), as
  described under [The governed pipeline on Temporal](#the-governed-pipeline-on-temporal).
- **V1 (Postgres FSM)** — the FSM is a plain transition graph with no gate
  hooks, and its one production driver is the workflow router: when a
  transition lands a V1 run in `spec_review` (the human spec gate — the same
  position the Temporal spine scans), the handler **unconditionally** mints the
  run's verdict once per phase via `ensure_red_team_verdict` (idempotent across
  gate re-entries: a block → changes → resubmit loop does not rescan) and appends it
  to `red_team_record` with the same `redteam.survived` audit chaining — no
  extra step or injected recorder required.

The verdict is surfaced at `GET /workflow/runs/{run_id}/red-team`
(`apps/api/scf_api/routers/workflow.py`), returning the latest verdict plus the
full scan history, each record with its `phase` (a `blocked` scan followed by a re-submitted `survived` one is
common). It reads the append-only table scoped to the caller's workspace on the
row itself; an unscanned or foreign run reads as `latest=None` with an empty
history — never a 404, so the endpoint never leaks cross-tenant existence.

A scan can also be triggered explicitly: `POST /workflow/runs/{run_id}/red-team`
(write permission, same pattern as the router's other write endpoints) runs the
configured adversary — or records `not_run` when none is wired —
and **appends** a fresh verdict to the run's history, returning `202` with the
new `record_id` (+ `verdict`/`kind`); the follow-up GET returns it. It answers
`409` when the run is not at a gateable state (`spec_review` for the spec
phase; `pr_opened`/`awaiting_review` for the pr phase) and `404` for unknown or
foreign runs (no existence leak).

### Current limitations

- **`not_run` when no adversary is wired (#174, FR-017).** The default
  `red_team_fn` on both spines (`scf_workflow.red_team_gate.not_run_verdict`,
  which the Temporal activity's `_default_red_team` and the API's
  `get_red_team_fn` default to) records `verdict=not_run`, `kind=not_run`, with
  the reason in its evidence: `no_candidate_diff` at the `spec` phase (there is
  no code to attack yet) and `red_team_not_configured` at a later phase. A stand-in
  is never recorded as `survived`, chains no `redteam.survived` audit event, and
  the approval page's badge shows it as "Red-team scan not run". Records made
  before #174 as `survived`/`parked` show the same way.
- **It is persisted on both spines.** The V1 router transition handler calls
  `ensure_red_team_verdict` when a run reaches `spec_review`. The Temporal
  worker binds the same function to `scf.run_red_team_scan`
  (`apps/worker/scf_worker/temporal_services.py`), so a Temporal run also has
  one `not_run` row at the `spec` phase, and one row per head commit at the
  `pr` phase. A retried scan records no second row. A `WorkflowActivities`
  built without a `red_team_fn` and without `allow_fakes` refuses the scan
  instead of passing it.
- **The adversary runs on the Temporal spine only (#283).** The V1 router and
  the explicit trigger keep the `not_run` default; on Temporal a run with no
  adversary configured stops for a person instead (FR-017).
- **Two overlapping scans of one head commit can disagree (#283).** The
  once-per-head check reads before it records, with no lock or unique index. When
  a checks activity times out, its thread runs on beside the retry, so both can
  run an adversary and record different verdicts (say `blocked` and
  `survived`) for the same head commit. Each row is an honest scan; the
  attestation reads the newest.

---

## Self-Eval Gate

### What it is

The **Self-Eval Gate** refuses a model / prompt / router **config change** if,
re-evaluated on a workspace's **private per-repo regression suite**, its
resolution rate drops below a frozen baseline. The private suite is a *living
accumulator* minted from the org's own merged PRs: each merge can mint one hidden
regression case, and those minted test ids live only on disk in the suite dir —
they never enter a model prompt.

The gate itself (`packages/evaluation/scf_eval/sweval/gate.py`,
`SelfEvalGate.check_config`) is small and injectable: it looks up the baseline,
runs the eval runner over the proposed config, and raises
`SelfEvalRegressionError` when the new resolution rate is below the baseline. It
is a **no-op on cold start** (no baseline, or no private suite) so existing
config flows stay green until a suite exists, and a `force=True` override skips
the check (audited).

### Data model

Two migrations:

- **`0039`** extends `benchmark_suite` with three additive columns:
  `workspace_id` (nullable FK), `repo_id` (nullable, free-form), and `private`
  (`NOT NULL`, default `false`). A NULL `workspace_id` / `private=false`
  preserves today's shared/community-suite semantics for every pre-existing row;
  only a newly-minted self-eval suite opts into `private=true`.
- **`0040`** adds the `self_eval_baseline` table
  (`packages/db/scf_db/models/benchmark.py`, `SelfEvalBaseline`): exactly one
  baseline per `(workspace, suite)` (unique constraint), carrying
  `baseline_rate`, `resolved`, `total`, a **redacted** `config` snapshot (no
  secrets ever land in this table), and `recorded_by`. A run upserts the row.

`SelfEvalService`
(`apps/api/scf_api/services/self_eval_service.py`) is the storage layer:
`workspace_baseline` is the gate's baseline lookup (most-recently-updated wins;
`None` on cold start), and `record_baseline` upserts — with `overwrite=False`, an
existing baseline is left untouched so a regressing run can never silently
*lower* the bar it defends.

### API / CLI surface

The gate is consulted at the Adaptive Orchestration config-change API
(`apps/api/scf_api/routers/ao_settings.py`) on `PUT /ao/role-config/{role}`
and `PUT /ao/settings`. Enforcement is behind the `self_eval_enforce` app
setting (a no-op unless set). On a regression the block is **audited**
(`ao.config.self_eval_blocked`, its own committed row) and a `409` is raised
*before* the mutation is applied; a `force=true` override is audited
(`ao.config.self_eval_forced`) and allowed through.

Two thin endpoints back the web panel (same router):

- `GET /ao/self-eval/status` (READ) — raw facts, no derived verdicts: the
  `self_eval_enforce` flag, the workspace's private suite (published
  preferred; case content is never exposed), and the most recently updated
  baseline (`baseline_rate`, `resolved`/`total`, `recorded_at`). `null`s on
  cold start.
- `POST /ao/self-eval/runs` (ADMIN, `202`) — enqueues the worker-owned
  `scf.self_eval.run` Celery task with the workspace's current effective AO
  config snapshot (redacted) via the api->worker `send_task` seam
  (`enqueue_self_eval_run` in
  `apps/api/scf_api/services/self_eval_service.py`, mirroring
  `pm_service.py`). `409 no_private_suite` when no published private suite
  exists (nothing the worker could score); the request is audited
  (`ao.self_eval.run_requested`). The run itself still executes only in the
  worker — this endpoint queues it, nothing more.

Two worker tasks own the offline, agent-driven halves (they run in the worker,
never a request path, because a real run is minutes-long):

- `scf.self_eval.mint` (`apps/worker/scf_worker/tasks/self_eval_mint.py`) —
  mints a hidden regression case from each merged PR and appends it to the
  private suite, re-freezing the manifest with a fresh `content_hash`.
- `scf.self_eval.run` (`apps/worker/scf_worker/tasks/self_eval_run.py`) —
  drives the `ProductionEvalRunner` over the private suite and records the
  baseline the gate blocks against. It is an honest **no-op** until an operator
  provisions the prerequisites (a published private suite, `SCF_BENCHMARK_DIR`,
  a local clone under `SCF_SELF_EVAL_REPO_ROOT/<repo_id>`, and a BYOK model) —
  every missing piece resolves to a `scored: false` reason rather than
  fabricating a score.

### Current limitations

- **Phase A: the API-layer gate no-ops without an injected runner.** The default
  eval runner at the API layer (`_unavailable_runner` in
  `apps/api/scf_api/services/self_eval_gate.py`) returns `None`, because
  running a workspace's private suite is a minutes-long worker job and
  `apps/api` cannot import `scf_worker` without an import cycle. So at
  config-change time the API gate has **no fresh scorecard for the proposed
  config and no-ops** — the gate *mechanism* (baseline lookup, regression block,
  force override, audit) is fully wired and exercised in tests by injecting a
  runner, but a stock API deployment does not evaluate the proposed config
  inline.
- **Enforcement is off by default** (`self_eval_enforce`).
- **Baseline establishment/refresh is worker-executed.** The run is the
  `scf.self_eval.run` Celery task; `POST /ao/self-eval/runs` is only a thin
  admin trigger that enqueues it (there is still no inline run in any request
  path — `benchmarks.py`'s "no inline `POST /runs`" note stands for the
  community-suite router).
- **Web UI**: the Self-Eval Gate settings panel
  (`apps/web/src/components/self-eval/self-eval-panel.tsx`, rendered on
  Settings -> "Models & effort" beneath the AO config it guards) shows the
  private suite, the frozen baseline (rate + recorded-at), the last scoring
  run, the derived gate posture, and a "Run self-eval" action over
  `POST /ao/self-eval/runs`. The Phase-A limitation above is stated inline in
  the panel — a no-baseline workspace is told plainly that the gate cannot
  block until a baseline exists. Phase B (inline evaluation of the proposed
  config at the API layer) remains out of scope.
