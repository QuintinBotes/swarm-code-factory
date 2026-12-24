# The rename from Forge to Swarm Code Factory

On 2026-11-15 the project was renamed from "Forge" to **Swarm Code Factory** (SCF), because
other software-factory projects already use the name Forge. This page is for someone who runs
a deployment or builds on the code. It says what changed, what did not, and what you must
update by hand.

The rename changed names in the source tree, and moved the default published image location
(see [Images](#if-you-run-a-deployment)). It changed no other behaviour, and every name that
a running deployment, stored data or another system depends on was kept. **Once the images are
published at the new location, an existing deployment keeps working with its current `.env`,
database, secrets and dashboards.** One exception: the production Compose files need
`SCF_SECRET_KEY`, and `deploy/docker-compose.yml` also `SCF_PUBLIC_URL`, under these names.

The rename was done by `scripts/rename_project.py`. Every place the old name remains is listed,
with its reason, in `tests/rename_allowlist.toml`, and `tests/test_rename_allowlist.py` fails
if the old name appears anywhere else.

## What changed

| Thing | Before | After |
|---|---|---|
| Product name | Forge | Swarm Code Factory (SCF) |
| Repository | `QuintinBotes/forge` | `QuintinBotes/swarm-code-factory` |
| Python import packages (25) | `forge_api`, `forge_worker`, `forge_contracts`, ... | `scf_api`, `scf_worker`, `scf_contracts`, ... |
| Python distributions | `forge-api`, `forge-db`, ... | `scf-api`, `scf-db`, ... |
| Root project and root web package | `forge` | `swarm-code-factory` |
| Console scripts | `forge-cli`, `forge-verify`, `forge-replay`, `forge-release-readiness` | `scf-cli`, `scf-verify`, `scf-replay`, `scf-release-readiness` |
| Web workspace package | `@forge/web` | `@scf/web` |
| Locally built images | `forge/api`, `forge/worker`, `forge/web`, `forge/mcp-gateway`, `forge/mcp-reference` | `swarm-code-factory/api`, ... |
| Helm chart | `deploy/helm/forge`, chart name `forge` | `deploy/helm/swarm-code-factory`, chart name `swarm-code-factory` |
| Files | `docs/FORGE_SPEC.md`, `.semgrep/forge.yml`, `deploy/nginx/forge.conf` | `docs/SCF_SPEC.md`, `.semgrep/swarm-code-factory.yml`, `deploy/nginx/swarm-code-factory.conf` |
| Published images | `ghcr.io/forge-platform/forge-api`, `.../forge-sandbox-python`, ... | `ghcr.io/quintinbotes/swarm-code-factory/api`, `.../sandbox-python`, ... |
| Helm image defaults | `image.registry: ghcr.io/forge-platform`, `repository: forge-api` | `image.registry: ghcr.io/quintinbotes/swarm-code-factory`, `repository: api` |
| Sandbox image defaults (`FORGE_SANDBOX_IMAGE_*`) | `ghcr.io/forge-platform/forge-sandbox-{python,node,go}:0.1.0` | `ghcr.io/quintinbotes/swarm-code-factory/sandbox-{python,node,go}:0.1.0` |
| Locally built sandbox base | `forge-sandbox-base` | `swarm-code-factory/sandbox-base` |
| Other repository addresses | `github.com/forge-platform/forge`, `service-hive/forge`, `<org>/forge` | `QuintinBotes/swarm-code-factory`, `<org>/swarm-code-factory` |
| Command spellings in help and docs | `forge bench`, `forge cost`, `forge marketplace`, `forge policy`, `forge spec ...` | `scf bench`, `scf cost`, `scf marketplace`, `scf policy`, `scf spec ...`; `forge verify` and `forge replay` are `scf-verify` and `scf-replay` |
| Class and type names (9) | `ForgeApiClient`, `ForgeError`, `ForgeModel`, `ForgeTask`, `ForgeTaskPatch`, `ForgePriority`, `ForgeMetrics`, `ForgeReliableTask`, `ForgeVersionIncompatible` | `ScfApiClient`, `ScfError`, `ScfModel`, ... |
| Internal identifiers | `forge_task`, `forge_content_hash`, `get_by_forge_task`, `default_forge_status`, ... | `scf_task`, `scf_content_hash`, `get_by_scf_task`, `default_scf_status`, ... |
| Copyright holder | The Forge Authors | The Swarm Code Factory Authors (`LICENSE`, package metadata, chart maintainers; the licence text is unchanged) |
| Model-facing prompts | "You are a Forge execution agent", "You are Forge's spec author", "Forge is a software factory" | name Swarm Code Factory |
| Logo | anvil mark, "Forge" wordmark, `apps/web/public/forge-*.svg`, favicon | removed; the sidebar shows a plain-text SCF mark, and there is no favicon until new artwork exists |

The old console script names are still installed as extra entry points, so `forge-cli ...` in
an existing script or cron job still runs.

These change as a side effect:

- **Module paths.** `celery -A forge_worker` is now `celery -A scf_worker`, and
  `python -m forge_api...` is now `python -m scf_api...`. The shipped Compose files, Dockerfiles
  and Helm chart already use the new paths.
- **Logger names.** Loggers named after a module now start with `scf_` (for example
  `scf_api.routers.agent`). Log field names did not change.
- **Python names.** Code that imports the renamed classes (`ForgeError`, `ForgeTask`, ...) or
  calls `forge_content_hash`, or passes `forge_task=` / `forge_project_id=` as a keyword to a
  PM adapter or the sync engine, must use the `Scf*` / `scf_*` names. Fields that are stored or
  sent over the wire kept their names; see below.
- **Prompts.** The agent system prompt, the spec-author prompt and the MCP server
  instructions now name Swarm Code Factory, so model input differs from a run recorded
  before the rename. Replaying such a recording (`scf-replay`) can report a divergence on the
  first model call.

## What did not change

These names are read by systems outside the repository, or are stored in data that already
exists. Renaming any of them would change how an existing deployment behaves, so they are
kept, and a later change will need a migration or a staged rollout.

**Configuration**

- Every `FORGE_*` environment variable was kept at first. They are now `SCF_*`, and the old
  names are still read until 0.2.0: see [Compatibility aliases due for removal](#compatibility-aliases-due-for-removal).
- The Compose defaults for the database, volumes and data paths changed later, with a
  migration: see [Data names](#data-names).
- The Helm chart's object names, values keys and datastore names changed later; a release
  installed before keeps its names with one values file. See [Helm](#helm) below.

**Stored data**

- Database tables, indexes, constraints and enum values. Alembic revision identifiers and
  existing migrations: only their first-party import lines changed, and the revision chain is
  the same. Three columns were renamed later, by a migration: see
  [Database columns and API fields](#database-columns-and-api-fields).
- The key-derivation and MAC labels behind stored secrets and issued tokens
  (`forge-secret-enc-v1`, `forge-internal-service-token-v1`, ...). Credentials are now issued
  with `scf_` prefixes, and those issued before still work: see
  [Wire names and credentials](#wire-names-and-credentials).
- Marketplace manifest fields (`min_forge_version`). The `forge-swe` benchmark suite and the
  `forge-official` registry slug. The manifest file name changed later: see
  [Wire names and credentials](#wire-names-and-credentials).
- Values that are persisted or on the wire: `min_forge_version` (the field of signed
  marketplace manifests and registry indexes, and the API field, column and CLI flag that
  mirror it), the `forge_version_incompatible` error code, the `forge_wins` conflict policy,
  the `forge_run_marker` webhook payload key, and the `forge_task_id` key of stored audit
  metadata.
- Database trigger and function names. The Terraform variables changed later: see
  [Wire names and credentials](#wire-names-and-credentials).

**Signed and hashed material**

- The attestation predicate type
  (`https://github.com/QuintinBotes/forge/attestations/changeset-provenance/v1`) and statement
  fields. An attestation signed before the rename verifies after it.
- Audit-chain fields and run-event payload values. An exported audit chain still verifies.
- The session JWT audience and issuer (`forge-api`, `forge-web`).

**Wire names**

- HTTP routes. The headers, the session cookie, credential prefixes and browser storage keys
  changed later: see [Wire names and credentials](#wire-names-and-credentials).
- MCP tool names and the MCP server and client names.
- Webhook payload fields and the `/forge` Slack command.
- ctxbench: the `forge` arm (`--arms none,forge`), the MCP server name `forge` and the
  `mcp__forge__*` tool names the Claude CLI derives from it, the `forge_sha` and
  `forge_dirty` keys of a run manifest, and the problem strings that name them
  (`mcp server forge failed`, `forge tool error: ...`). Stored runs stay comparable.
- The command spellings the tervin integration reads: the planned `forge acp` command and the
  JSON CLI mode (`forge-cli --json`, also installed as `scf-cli --json`).

**Names stored in other systems**

- Metric, recording rule, alert and OpenTelemetry service names changed later, with the old
  metric names still recorded: see [Observability names](#observability-names).
- Semgrep rule ids (`forge-no-*`).
- Agent role identifiers, skill and line definitions, and everything under `examples/`.

**History**

- `CHANGELOG.md`, the ADRs and the dated specs and plans under `docs/superpowers/` describe the
  project as it was named then. The changelog and the roadmap each carry one line noting the
  rename.

## What you must update by hand

**If you run a deployment**

1. **Git remote.** After the repository is renamed, GitHub redirects the old address, but
   update it: `git remote set-url origin https://github.com/QuintinBotes/swarm-code-factory.git`.
2. **Rebuild images.** The Compose files now build and reference `swarm-code-factory/<service>`.
   Run your usual build and `up`; the old `forge/<service>` images can then be removed. If you
   pin digests, regenerate `deploy/build-manifest.json` with `deploy/scripts/pin-digests.sh`.
3. **Your own commands.** Anything of yours that calls `celery -A forge_worker`,
   `python -m forge_*` or imports a `forge_*` package must use `scf_*`. Console scripts may
   keep the old names.
4. **Images.** The default published images moved to `ghcr.io/quintinbotes/swarm-code-factory`
   (`.../api`, `.../worker`, `.../web`, `.../mcp-gateway`, `.../sandbox-python`,
   `.../sandbox-node`, `.../sandbox-go`). If your `.env` sets `FORGE_SANDBOX_IMAGE_*` or
   `FORGE_SANDBOX_ALLOWED_IMAGES`, or your Helm values set `image.registry` or a workload's
   `image.repository`, either keep your values (they still work while the old images exist) or
   move them to the new names. A Helm values file that sets only `image.registry` to the old
   namespace must also set each `image.repository` back to `forge-api`, ..., because the
   defaults are now `api`, `worker`, `web` and `mcp-gateway`. Upgrade only after the new
   images are published.
5. **Mounted file paths.** If you mount `deploy/nginx/forge.conf` or point a tool at
   `.semgrep/forge.yml`, use the new file names.
6. **Log queries.** Queries or alerts that filter on a logger name starting with `forge_`
   need `scf_`.

Leave your database, your GitHub secrets and your dashboards as they are. In the `.env` of a
production Compose install, rename `FORGE_SECRET_KEY` to `SCF_SECRET_KEY` and `FORGE_PUBLIC_URL`
to `SCF_PUBLIC_URL` now: Compose stops with a message naming the one that is missing. Your other
old names keep working until 0.2.0; rename them before then (see below).

### Helm

The chart now names everything after `scf`. A new install gets:

| What | Before | Now |
|---|---|---|
| `nameOverride`: object names (`<release>-scf-api`, or `scf-api` for a release named `scf`) and the `app.kubernetes.io/name` selector label | `forge` | `scf` |
| Documented release and namespace | `forge` | `scf` |
| The settings block in values | `forge:` (`forge.domain`, ...) | `scf:` (`scf.domain`, ...) |
| Bundled Postgres role and database, `externalDatabase.user` / `database` | `forge` | `scf` |
| Default `POSTGRES_PASSWORD` in `secrets.data` | `forge` | `scf` |
| Secret and CA mounts | `/etc/forge/secrets`, `/etc/forge/db-ca` | `/etc/scf/secrets`, `/etc/scf/db-ca` |
| RuntimeClasses | `forge-gvisor`, `forge-kata-fc` | `scf-gvisor`, `scf-kata-fc` |
| Sandbox node label and taint key | `forge.dev/sandbox-runtime` | `scf.dev/sandbox-runtime` |
| Sandbox namespace (`SCF_SANDBOX_K8S_NAMESPACE`) | `forge-sandbox` | `scf-sandbox` |

**Upgrading a release installed before the rename.** Selector labels cannot change, and the
specs claim and the bundled datastore Services are named after the release's base name, so
the release keeps `forge`. Put the chart's `values-pre-rename.yaml` first and your own values
after it:

```bash
helm upgrade forge deploy/helm/swarm-code-factory -n forge \
  -f deploy/helm/swarm-code-factory/values-pre-rename.yaml -f my-values.yaml
```

It sets `nameOverride: forge` and the old Postgres role and database and default
password. With it the upgrade renders the same object names, selectors, claims and
connection settings as before (the chart tests check this). Without it the chart refuses the
upgrade: it finds the release's `forge` Deployments and names this file. The check uses
`lookup`, so it does not run under `helm template` or a client-side dry run, or in tools that
render without a cluster: there, add the file yourself. From the OCI chart, get the file with
`helm pull oci://ghcr.io/quintinbotes/charts/swarm-code-factory --untar`.

Your values file keeps working with a `forge:` block until 0.2.0: its keys are read, win over
the chart defaults, and NOTES warns. Rename it to `scf:`.

**Moving a release to the new names** means a new release. Back up the database and the specs
claim, install a new release (for example `scf` in namespace `scf`) without the file, restore
into it, then uninstall the old release. `helm uninstall` keeps the `forge-specs` claim.

**Sandbox pods on Kubernetes** (`SCF_SANDBOX_BACKEND=kubernetes`):

- The worker uses `scf-sandbox` and the `scf-*` RuntimeClasses. While only the `forge-*`
  object of a default name exists in the cluster, or the worker's role covers only that one,
  it uses that one and logs the deprecation; a name you set yourself is never replaced. The
  reaper also sweeps `forge-sandbox`. To move, create `scf-sandbox` and grant the worker the
  same role there.
- The chart renders the RuntimeClasses under the new names, selecting nodes labelled
  `scf.dev/sandbox-runtime`. Label your sandbox nodes before upgrading:
  `kubectl label nodes -l forge.dev/sandbox-runtime=gvisor scf.dev/sandbox-runtime=gvisor`
  (and `kata-fc`). The RuntimeClasses also tolerate the old taint key until 0.2.0, so the
  taints can stay.

**If you maintain the project**

1. **Rename the repository** to `QuintinBotes/swarm-code-factory` once this change is on
   `main` and CI is green. Update branch protection, required check names and any webhook or
   GitHub App that names the repository.
2. **GitHub secrets and variables.** The workflows still set `FORGE_*` variables, which the
   code reads as fallbacks until 0.2.0. Rename them to `SCF_*` in `.github/workflows/` (and
   any repository secret or variable of that name) before 0.2.0.
3. **Container registry.** The defaults now point at `ghcr.io/quintinbotes/swarm-code-factory`.
   Publish every image there (`api`, `worker`, `web`, `mcp-gateway`, `sandbox-python`,
   `sandbox-node`, `sandbox-go`) before this change reaches a release, pin the production
   digests in `values-production.yaml`, and keep the old `ghcr.io/forge-platform` images
   available until deployments have moved.
4. **Published packages.** The distributions are now `scf-*` and the web package is
   `@scf/web`. If any `forge-*` distribution was ever published to a package index, publish
   the new name there and deprecate the old one.
5. **CODEOWNERS.** Done on 2026-12-24: `.github/CODEOWNERS` names `@QuintinBotes` instead of the
   `@service-hive/*` teams.
6. **Generated artifacts.** Regenerate the SBOMs at the next release (`make source-sbom`,
   `make sbom`); `release/sbom/forge-source.cdx.json` keeps its name until then. The recorded
   scanner output and SBOM under `docs/security/evidence/` are snapshots that still list the
   old distribution names; re-run `scripts/security/run.sh` to refresh them.
7. **Brand assets.** The anvil mark, wordmark and favicon were removed; the UI shows a
   plain-text SCF mark. Commission new artwork, then add a favicon and update `docs/brand/`.
8. **External dashboards and alerting.** Move them to the `scf_*` names before 0.2.0: see
   [Observability names](#observability-names).
9. **The tervin integration.** Tervin is a separate repository and was not touched. The names
   the bridge spec (`specs/006-tervin-bridge`) gives it are all unchanged: the `forge acp`
   command spelling, the `TERVIN_FORGE_TOKEN` environment variable, MCP tool names,
   `forge-cli --json` (`scf-cli` is also installed) and the run-event stream. Check tervin for
   any `forge_*` Python import, `Forge*` class import, `forge/<service>` or
   `ghcr.io/forge-platform` image name, and update its documentation to the new product name.
   The MCP server instructions now say "Swarm Code Factory"; if tervin matches that text,
   update it.
10. **Open issues and branches.** Open roadmap issues and in-flight branches name `forge_*`
    paths. Re-run `uv run python scripts/rename_project.py` on a branch after rebasing it.
11. **Diagrams and prose.** Framed ASCII diagrams were renamed and re-padded by the script;
    check that they still read well. Lower-case "forge" in comments, docstrings and help text
    was renamed where it names the product; the English verb was left alone.

## Runtime names

The names the running system gives to containers, pods, labels and monitoring objects
changed from `forge` to `scf`. None of them holds data; the names that do are under
[Data names](#data-names).

| What | Before | Now | Overlap until 0.2.0 |
|---|---|---|---|
| Sandbox container and pod names | `forge-sbx-<run>` | `scf-sbx-<run>` | none needed: a name is only read back from the session |
| Sandbox labels | `forge.sandbox`, `forge.agent_run_id`, `forge.workspace_id`, `forge.sandbox_network` | `scf.*` | the reaper also finds and reaps `forge.*` sandboxes; pods carry both keys |
| Sandbox scratch home | `/home/forge` | `/home/scf` | both are mounted in-memory, for images built before the rename |
| Unix user in the images | `forge` (uid 1000; 10001 in sandboxes) | `scf`, same uids | none needed: files are owned by uid |
| Jailer chroot root default | `/var/lib/forge/jailer` | `/var/lib/scf/jailer` | the old root is still swept |
| Worktree temp directories | `forge-wt-*` | `scf-wt-*` | cleanup recognises both |
| Temporal config mount (Compose) | `/etc/forge/temporal` | `/etc/scf/temporal` | none needed: a bind mount of `deploy/temporal` |
| Helm `app.kubernetes.io/part-of` | `forge` | `scf` | not a selector |
| Prometheus jobs | `forge-api`, `forge-worker`, `forge-mcp-gateway` | `scf-*` | none: series under the old `job` label stay queryable for their retention |
| Alertmanager receivers, Grafana dashboard provider | `forge-default`, `forge-critical`, `forge` | `scf-*` | none needed |

If you wrote your own network policy, alert or query against `forge.*` labels or a
`job="forge-*"` label, move it to the new names.

## Observability names

The metrics, the shipped Prometheus rules and Grafana dashboards, and the telemetry service
names changed from `forge` to `scf`.

| What | Before | Now | Overlap until 0.2.0 |
|---|---|---|---|
| Metric names | `forge_model_tokens_total`, `forge_mcp_calls_total`, ... | `scf_*` | `legacy-names.rules.yml` records every `forge_*` series from its `scf_*` one |
| Recording rules and their groups | `forge:model_cost_usd:rate5m`, ..., groups `forge_cost`, ... | `scf:*`, `scf_*` | the same file records every `forge:*` rule |
| Rule files | `forge.rules.yml`, `forge.alerts.yml` | `scf.rules.yml`, `scf.alerts.yml`, `legacy-names.rules.yml` | none needed: `prometheus.yml` loads all three |
| Alert names | `ForgeOtlpExporterDown`, `ForgeApiScrapeDown`, `ForgeCostEmitFailures`, ... | `ScfOtlpExporterDown`, ... | none: an alert has one name |
| OpenTelemetry `service.name`, and the `service` label of the scrape jobs | `forge-api`, `forge-worker`, `forge-mcp-gateway` | `scf-*` | none: set `OTEL_SERVICE_NAME` to keep the old one |
| Grafana datasource uids | `forge-prometheus`, `forge-loki`, `forge-tempo` | `scf-*` | none: Grafana has no uid alias |
| Grafana dashboard tag | `forge` | `scf` | none needed |
| Prometheus external labels | `cluster: forge`, `monitor: forge-observability` | `scf`, `scf-observability` | none |

What to do:

- **Your own dashboards, alerts and queries** that read `forge_*` or `forge:*` keep working
  while Prometheus loads `deploy/observability/prometheus/rules/legacy-names.rules.yml` (the
  Compose observability profile does). If you run your own Prometheus, add that file to its
  `rule_files`. Move your queries to `scf_*` before 0.2.0. A recorded `forge_*` series starts
  at the upgrade; history before it is under the old name.
- **Alert routing, silences and inhibitions** keyed on `alertname="Forge..."` need the new
  names. The shipped Alertmanager config already uses them.
- **Grafana dashboards of your own** that name the `forge-prometheus`, `forge-loki` or
  `forge-tempo` datasource uid need the new uids: Grafana renames the provisioned datasource in
  place, and has no uid alias. The shipped dashboards keep their uids (`forge-cost`, ...), so
  links and bookmarks keep working: Grafana cannot change the uid of a dashboard it already
  provisioned from a file.
- **Traces and logs** are labelled with the new service names from the upgrade on. To keep
  one name across it, set `OTEL_SERVICE_NAME` (for example `forge-api` on the api) until your
  queries move. Logs and traces from before keep the old name for their retention.

## Data names

A new install creates its data under `scf` names. An existing Compose install keeps its data
under the old names until you move it, which takes one stop of the stack. Do it before
upgrading, or keep the old names with the settings in the last column.

| What | Before | Now | To keep the old name |
|---|---|---|---|
| Postgres user and database (Compose) | `forge`, `forge` | `scf`, `scf` (password default `scf`) | `POSTGRES_USER=forge`, `POSTGRES_DB=forge` (and your `POSTGRES_PASSWORD`) |
| Worktrees volume | `forge_repos` | `scf_repos` | `SCF_WORKTREE_VOLUME=forge_repos` |
| Specs volume | `<project>_forge-specs` | `<project>_scf-specs` | none: copy it |
| Data paths in the images | `/srv/forge/...` | `/srv/scf/...` | none needed: `/srv/forge` is a link to `/srv/scf` until 0.2.0, so a setting or a git worktree that names the old path still works |
| Default mirrors directory (outside Compose and Helm) | `/var/lib/forge/mirrors` | `/var/lib/scf/mirrors` | none needed: the old one is used while only it exists, until 0.2.0 |
| Sandbox egress network, secret key file | `forge_sandbox_egress`, `forge_secret_key` | `scf_*` | none needed: Compose creates them; they hold no data |
| Dev stack project (`scripts/dev.sh`) | `forge-dev` | `scf-dev` | none: `scripts/dev.sh up` moves it |

**Moving a Compose install.** `deploy/scripts/migrate-names.sh` does each step once and skips
it when it is done. It never deletes the old volumes; remove them yourself once the stack runs
on the new ones.

```bash
docker compose -f deploy/docker-compose.yml stop
deploy/scripts/migrate-names.sh volumes          # forge_repos and <project>_forge-specs, copied
docker compose -f deploy/docker-compose.yml up -d --wait db
deploy/scripts/migrate-names.sh postgres "$(docker compose -f deploy/docker-compose.yml ps -q db)"
# then upgrade as docs/self-hosting/upgrade.md says
```

- `volumes [PROJECT]` takes the Compose project (default `$COMPOSE_PROJECT_NAME`, else
  `deploy`).
- `postgres` renames the role and the database in place. Temporal's databases are owned by the
  role and follow it. It sets the role's password to `$POSTGRES_PASSWORD`, so export the value
  your `.env` sets. It refuses while anything but itself is connected.

**The dev stack.** `scripts/dev.sh up` runs the same steps for the dev project:
- It copies every `forge-dev_*` volume to `scf-dev_*`, and `forge-specs` to `scf-specs`.
  A volume that already has its new copy is left alone, including a `scf-dev_forge-specs`
  made by hand, which wins over the `forge-dev` one.
- It renames the role and database when the dev env file does not pin the old user.

**Helm.** The chart's Postgres names are covered in [Helm](#helm). Its mounts moved
to `/srv/scf` and `/etc/scf`; the volumes behind them are the same claims.

## Agent-facing names

The names SCF writes into repositories, trackers and commits changed from `forge` to `scf`.
The old ones are still recognised until 0.2.0 (see the table below), and each first read
under an old name logs `<old> is deprecated, use <new> (removed in 0.2.0)` once per process.

| What | Before | Now |
|---|---|---|
| Repository policy directory | `.forge/policy.yaml`, `.forge/policy.tests.yaml` | `.scf/...`; `.forge/` is read when `.scf/` is absent |
| Issue label that starts a run, comment marker | `forge:run`, `forge:run:<id>` | `scf:run`, `scf:run:<id>`; both are recognised |
| Run branches | `forge/run-<id>`, `forge/<KEY>/run-<id>` | `scf/...`; a run started before the upgrade keeps its branch |
| Commit trailer, commit author | `Forge-Run:`, `forge-agent <agent@forge.local>` | `Scf-Run:`, `scf-agent <agent@scf.local>` |
| Demo admin the seed creates | `admin@forge.local` | `admin@scf.local`; an existing `admin@forge.local` stays the admin and is not duplicated |

## Wire names and credentials

Headers, the session cookie, credential prefixes and the Vault path changed from `forge` to
`scf`. SCF writes the new names and still accepts the old ones until 0.2.0, so signed-in
browsers, issued keys and configured webhooks keep working through the upgrade.

| What | Before | Now | Until 0.2.0 |
|---|---|---|---|
| Browser session cookie | `forge_session` | `scf_session` | a browser that signed in before stays signed in; sign-out clears both |
| Jira and monday.com webhook secret header | `X-Forge-PM-Secret` | `X-Scf-PM-Secret` | both are accepted; the new one wins |
| Deploy webhook secret header (no `secret_header` configured) | `X-Forge-Signature` | `X-Scf-Signature` | SCF sends both |
| API key, personal, service and agent key prefixes | `forge_<kind>_`, `forge_pat_`, `forge_svc_`, `forge_agt_` | `scf_...` | keys issued before keep working; they are looked up by their stored prefix |
| SCIM token prefix | `forge_scim_` | `scf_scim_` | tokens issued before keep working |
| Internal service token prefix | `forge_int_` | `scf_int_` | a service not yet upgraded is still let in |
| Vault KV path (`SCF_VAULT_PATH` unset) | `forge` | `scf` | `forge` is read when `scf` cannot be |
| Browser storage keys (saved board views, theme, walkthrough, dev banner) | `forge.board.savedViews`, `forge-theme`, ... | `scf.board.savedViews`, `scf-theme`, ... | a value under the old key moves to the new one when first read |
| Marketplace manifest file | `forge-package.yaml` | `scf-package.yaml` (`scf-cli marketplace package` writes it) | a manifest URI naming `scf-package.yaml` that the registry does not have is fetched as `forge-package.yaml`; an index naming the old file still works |
| Terraform variables in `infra/envs/*` | `forge_repo_url`, `forge_repo_ref` | `scf_repo_url`, `scf_repo_ref` | the old ones are read when set, and win; `plan` warns (check `legacy_repo_variables`) |
| Paths on hosts the Hetzner module provisions | `/opt/forge`, `/mnt/forge/*`, `/etc/forge/bootstrap.env` | `/opt/scf`, `/mnt/scf/*`, `/etc/scf/bootstrap.env` | new hosts only: the module ignores `user_data` changes, so existing hosts keep their paths |

No Terraform resource or module address contains `forge`, so no state moves and no `moved`
blocks are needed. The module's own inputs were renamed outright, as only `infra/envs/*` call it.

**What to do.** Change the header in your Jira automation or monday.com integration to
`X-Scf-PM-Secret`, and a deploy receiver to check `X-Scf-Signature`. Rename `forge_repo_url` and
`forge_repo_ref` in your `*.auto.tfvars`. Move your Vault secrets
to `secret/scf`, or set `SCF_VAULT_PATH=forge`. Keys and tokens need nothing: rotate them
when you would anyway. The key-derivation labels did not change, so nothing stored is
re-encrypted.

## Database columns and API fields

Migration `0095_scf_column_names` renames three columns, keeping their values, indexes and
constraints. The API emits the new field names and still accepts the old ones as input until
0.2.0; reading one logs `the <old> field is deprecated, use <new> (removed in 0.2.0)` once.

| Column | Before | Now | API field |
|---|---|---|---|
| `pm_task_link` | `forge_task_id` | `scf_task_id` | `scf_task_id` in task links and sync outcomes; `forge_task_id` is accepted in a sync outcome |
| `pm_task_link` | `forge_version_at_sync` | `scf_version_at_sync` | not in the API |
| `benchmark_submission` | `forge_version` | `scf_version` | `scf_version` in submissions and the leaderboard; `forge_version` is accepted when submitting |

**What to do.** Run the migrations as on any upgrade (`alembic upgrade head`; the Compose and
Helm installs do it for you). API clients that read `forge_task_id` or `forge_version` from a
response must read the new names; a client that sends `forge_version` keeps working until
0.2.0. `alembic downgrade 0089_world_reading` renames the columns back.

## Queue and workflow names

Celery tasks, the worker queue and the Temporal namespace, task queue, workflow and activity
types changed from `forge` to `scf`. New work goes out under the new names only; work queued
or started before the upgrade finishes under the old ones, which the workers keep serving
until 0.2.0.

| What | Before | Now | Until 0.2.0 |
|---|---|---|---|
| Celery task names | `forge.agent.run`, `forge.pm.*`, `forge.knowledge.*`, ... | `scf.*` | the workers also register every old name, so a message queued under one still runs (logs the deprecation once) |
| Celery worker queue | `forge` | `scf` | the workers consume `scf,forge,incident`; KEDA scales on both lists (`worker.keda.legacyListName`) |
| Temporal namespace, task queue | `forge`, `forge-feature` | `scf`, `scf-feature` | the Temporal worker also polls the old ones when the namespace exists (`TEMPORAL_LEGACY_NAMESPACE`, `TEMPORAL_LEGACY_TASK_QUEUE`) |
| Temporal workflow and activity types | `forge.FeatureWorkflow`, `forge.StationWorkflow`, `forge.<activity>` | `scf.*` | that worker registers the old types, so a workflow started before the upgrade replays and finishes |
| Service names in a line definition | `forge.<service>` | `scf.<service>` | a saved line naming `forge.<service>` runs the renamed service |

The API records, for each run, the namespace its workflow was started in. A run started
before the upgrade recorded none: its signals, updates and cancels go to the old namespace.

**Compose.** Nothing to do. The `temporal-namespace` step registers `scf` next to the
existing `forge` namespace, and the Temporal worker drains `forge`. A new install never had
`forge`, so it runs one worker only.

**Helm with an external Temporal.** SCF does not create namespaces there. Before upgrading,
create the `scf` namespace on your server (`temporal operator namespace create -n scf`), or
keep the old names with `temporal.namespace=forge` and `temporal.taskQueue=forge-feature`.
An install that keeps them runs one worker for both type names; there is nothing to drain.
The evaluation dev server (`temporal.dev.enabled`) creates `scf` itself and keeps `forge` in
its database.

**When the old names are drained.** Before upgrading to 0.2.0:

1. Check that the old namespace has no open workflows:
   `temporal workflow count --namespace forge --query 'ExecutionStatus="Running"'` returns 0.
   With Compose: `docker compose run --rm --entrypoint temporal temporal-namespace workflow
   count --address temporal:7233 --namespace forge --query 'ExecutionStatus="Running"'`, or
   the Web UI under `/_temporal`.
2. Check that the old Celery queue is empty: `redis-cli LLEN forge` returns 0 (pass the Redis
   password with `-a`).
3. Set `TEMPORAL_LEGACY_NAMESPACE=` (empty) on the api and the Temporal worker (Helm:
   `temporal.legacyNamespace=""`) to stop polling. The namespace can then be deleted.

## What stays forge and why

These names keep `forge` for good. Each would break something that cannot be migrated, or
names a thing that is not ours to rename. `tests/rename_allowlist.toml` lists each with its
reason, and the rename check fails on any other use.

| Name | Why it stays |
|---|---|
| Key-derivation and MAC labels (`forge-secret-enc-v1`, `forge-cipher`, `forge-apikey`, `forge-internal-service-token-v1`, `forge-vault-dek`, ...) | They are inputs to the derivation: a new label makes every stored ciphertext and issued token unreadable. |
| The attestation predicate type (`https://github.com/QuintinBotes/forge/attestations/changeset-provenance/v1`) | It is inside every signed in-toto statement and the `attestation.predicate_type` column, and outside verifiers match it. |
| Values in hashed audit and run-event payloads (`"authority": "forge_policy"`, ...) | The audit chain hashes them: a new value breaks verification of every exported chain. |
| The frozen benchmark suites and golden sets (`forge-swe`, `forge-golden-retrieval-v1`, `forge-factory-bench`), and the ctxbench `forge` arm, MCP server name and manifest keys (`forge_sha`, `forge_dirty`) | Their slugs and keys are stored with leaderboard submissions and run manifests; results stay comparable only under the same names. |
| Real cloud names: the Terraform `project` default (`forge`, so `forge-<env>-*` resources), the `forge-tfstate` bucket and `forge/<env>/terraform.tfstate` keys, the Fly apps `forge-agents-<env>` | They name live resources and state. A new name means destroying and recreating them. |
| Grafana dashboard uids (`forge-cost`, ...) | Grafana's file provisioning cannot change the uid of a dashboard it already has: see [Observability names](#observability-names). |
| The `forge-official` registry slug, and Semgrep rule ids (`forge-no-*`) | Stored in installs, waivers, `nosemgrep` comments and code-scanning alerts. |
| `TERVIN_FORGE_TOKEN` | It belongs to the tervin client. |
| `min_forge_version` | A field of signed package manifests and of registry indexes other registries publish; its API field, column and CLI flag mirror it. |
| The `forge_task_id` key of stored audit metadata, the `forge_wins` conflict policy, the `forge_version_incompatible` error code, the `forge_run_marker` webhook payload key, and the `forge_version` key of `deploy/build-manifest.json` | Stored in rows and settings, or read by clients on the wire. |
| `CHANGELOG.md`, the ADRs, `docs/superpowers/`, recorded scanner output and SBOM snapshots, the triage fixture | History and recorded data, as they were written. SBOMs change at the next release. |

## Compatibility aliases due for removal

| Alias | Read since | Removed in | What to do |
|---|---|---|---|
| Every `FORGE_X` environment variable, read as a fallback for `SCF_X` (#595) | 0.1.0 | 0.2.0 | Rename your keys: `scf-cli admin migrate-env <file>`. The production Compose files already need `SCF_SECRET_KEY` and `SCF_PUBLIC_URL` |
| `.forge/policy.yaml` and `.forge/policy.tests.yaml`, read when the repository has no `.scf/` policy | 0.1.0 | 0.2.0 | `git mv .forge .scf` in each governed repository |
| The `forge:run` issue label, accepted next to `scf:run` while the connection's label is the default | 0.1.0 | 0.2.0 | Rename the label in your tracker to `scf:run` |
| The `forge:run:<id>` comment marker, recognised on comments SCF wrote before the rename | 0.1.0 | 0.2.0 | Nothing; old comments stop being recognised as SCF's own |
| `forge/run-<id>` branches of runs started before the rename, used until the run ends | 0.1.0 | 0.2.0 | Let in-flight runs finish before upgrading to 0.2.0 |
| The `Forge-Run:` commit trailer, still stripped from an agent's message as SCF's own | 0.1.0 | 0.2.0 | Query `Scf-Run` (and `Forge-Run` for older commits) |
| Celery task names `forge.*` and the `forge` queue, still consumed | 0.1.0 | 0.2.0 | Nothing; check the queue is empty before 0.2.0 |
| The `forge` Temporal namespace and `forge-feature` queue, drained with the `forge.*` workflow and activity types | 0.1.0 | 0.2.0 | Let open workflows finish, then set `TEMPORAL_LEGACY_NAMESPACE=` |
| `forge.<service>` service names in a saved line definition | 0.1.0 | 0.2.0 | Save the line again (the editor writes `scf.<service>`) |
| `legacy-names.rules.yml`: every metric and recording rule recorded under its `forge_*` / `forge:*` name | 0.1.0 | 0.2.0 | Move your dashboards, alerts and queries to `scf_*` / `scf:*` |
| The `/srv/forge` link to `/srv/scf` in the images, and the `/var/lib/forge/mirrors` default while only it exists | 0.1.0 | 0.2.0 | Set paths under `/srv/scf`; move the mirrors directory |
| The `/etc/forge` link to `/etc/scf` in the api and worker images | 0.1.0 | 0.2.0 | Set `config.githubAppPrivateKeyPath` and other paths under `/etc/scf` |
| The Helm `forge:` values block, read when set | 0.1.0 | 0.2.0 | Rename it to `scf:` |
| The `forge_session` cookie, the `X-Forge-PM-Secret` header, and `X-Forge-Signature` sent next to `X-Scf-Signature` | 0.1.0 | 0.2.0 | Change the header in your trackers and deploy receivers; browsers sign in again |
| Credentials issued with `forge_` prefixes | 0.1.0 | 0.2.0 | Rotate keys and SCIM tokens issued before the rename |
| The `forge` Vault path, read when `scf` cannot be | 0.1.0 | 0.2.0 | Move the secrets to `secret/scf`, or set `SCF_VAULT_PATH=forge` |
| Browser storage keys `forge.*` / `forge-theme`, moved when first read | 0.1.0 | 0.2.0 | Nothing; a browser that has not opened SCF since the upgrade loses its saved views and theme |
| `forge-package.yaml`, fetched when a registry has no `scf-package.yaml` | 0.1.0 | 0.2.0 | Publish manifests as `scf-package.yaml` |
| Terraform variables `forge_repo_url` and `forge_repo_ref` | 0.1.0 | 0.2.0 | Rename them in your tfvars to `scf_repo_url` and `scf_repo_ref` |
| `forge_version` and `forge_task_id` accepted as input fields | 0.1.0 | 0.2.0 | Send `scf_version` and `scf_task_id` |
| The `forge-sandbox` namespace and `forge-gvisor` / `forge-kata-fc` RuntimeClasses, used while only they exist, and the `forge.dev/sandbox-runtime` toleration | 0.1.0 | 0.2.0 | Create the `scf-*` objects, label nodes `scf.dev/sandbox-runtime`, and retaint them |

**`FORGE_*` environment variables (#595).** Every setting is read as `SCF_X` first, then as
the old `FORGE_X`. This holds for the API and worker settings, every other place the code
reads a variable (`scf_contracts.env`), mounted secret files and Vault keys, and the shell
scripts (`scripts/lib/scf-env.sh`).

- A value set only under the old name is used, and the process logs
  `FORGE_X is deprecated, set SCF_X (removed in 0.2.0)` once per name. The value is never
  logged.
- Both names set to different values is a half-migrated `.env`: the process refuses to start
  and names the variable. The same value under both names is fine.
- `scf-cli admin migrate-env <file>` renames an env file's `FORGE_*` keys to `SCF_*` in
  place. It copies the file to `<file>.bak` first, changes no value, leaves comments alone,
  and refuses a file that already sets both names of one variable.

### Moving to the `SCF_*` names

The code, the Compose files, the Helm chart, the example env files and the docs now use the
`SCF_*` names. On the day you upgrade, only a production Compose install has something to
change (step 1); do the rest before 0.2.0.

1. **Docker Compose.** Run `scf-cli admin migrate-env deploy/.env` (and on any other env file
   you pass with `--env-file`). The production files stop until `SCF_SECRET_KEY`, and in
   `deploy/docker-compose.yml` also `SCF_PUBLIC_URL`, are set under these names. For every other
   variable the Compose files read `${SCF_X:-${FORGE_X:-default}}` until 0.2.0, so the old name
   keeps working. Image build arguments are read the same way.
2. **Helm, values.** A `secrets.data.FORGE_X` key in your values file or `--set` is written to
   the Secret as `SCF_X` and wins over the chart's default, so an old values file keeps working.
   Rename the keys when convenient.
3. **Helm, `secrets.existingSecret`.** Rename the keys of your own Secret to `SCF_*` **before**
   upgrading the chart. The chart's ConfigMap now sets `SCF_*` names (`SCF_DATABASE_URL`,
   `SCF_REDIS_URL`, the backend selectors, ...); a Secret that still carries the old name of one
   of them with a different value is a conflict, and the pods refuse to start, naming the
   variable.
4. **Shell, systemd units and CI.** Rename exported variables. The repository's scripts accept
   either name until 0.2.0.
5. **Hosts provisioned by the Hetzner module.** The bootstrap marker on new hosts is
   `/etc/scf/bootstrap.env` (`/etc/forge/bootstrap.env` on older hosts) and uses `SCF_REPO_URL`, `SCF_REPO_REF`, `SCF_COMPOSE_FILE` and `SCF_BOOTSTRAP_AT`.
   Existing hosts keep their file (the module ignores `user_data` changes); update any tooling
   of yours that reads it.

**Names that stay.** `TERVIN_FORGE_TOKEN` belongs to the tervin client and is not renamed;
`scf-cli --token-env TERVIN_FORGE_TOKEN` still reads it. Lower-case Terraform variables are
not environment names: see [Wire names and credentials](#wire-names-and-credentials).

Release 0.2.0 stops reading the old names. Migrate before upgrading to it.
