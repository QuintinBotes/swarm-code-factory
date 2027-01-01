# Changelog

> **Renamed.** This project was renamed from "Forge" to "Swarm Code Factory" (SCF) on 2026-11-15. Entries below keep the name the project had when they were written.

All notable changes to SCF are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres
to [Semantic Versioning](https://semver.org/). The 0.1.1 and 0.1.0
sections were written by hand. Later sections are generated from the
[Conventional Commits](https://www.conventionalcommits.org/) history by
`uv run cz changelog` (run by `make bump`). The release workflow uses a version's section
as its release notes and fails when there is none.

## v0.1.1

The first release of Swarm Code Factory (SCF): a self-hosted platform on which AI agents
turn a written work item into a pull request, with people deciding at the gates.

**It is for evaluation, not for production.** Read the known limits below first.

### What it does

- **From an issue or a spec to a pull request.** Label an issue, or write and approve a
  spec. SCF plans the change, an agent makes it on a branch of its own, your repository's
  checks run, and SCF opens the pull request. A person decides at the pull request gate.
- **Agents work in a sandbox.** By default each command runs in a container without root
  and without a network, in an image for Python, Node, Rust, Go or .NET. On Kubernetes each
  run is a Job and each sandbox a pod.
- **You set the rules.** `.scf/policy.yaml` in a repository names the commands, the paths
  an agent may change and the approvals a change needs. You bring your own model key
  (Anthropic or OpenAI), and a workspace can have a budget.
- **Everything is on record.** Each run keeps its steps, costs, checks and decisions, and
  the audit log is append-only. SCF signs a statement about each change it attests, which
  you can check without SCF.
- **It works with what you have.** Code on GitHub or GitLab. Issues from GitHub, GitLab, Jira,
  Linear, Asana, monday.com, ClickUp and Trello, or SCF's own board. Agents and people can
  search your code and documents, and an admin can connect a PostgreSQL database to ask
  questions about, read-only.
- **You run it yourself**, with Docker Compose on one machine or with the Helm chart on
  Kubernetes 1.28 or newer.

### Install

With Docker Compose you need Docker Engine 26.1 or newer, 4 CPU cores and 8 GB of memory:

```bash
git clone --branch v0.1.1 https://github.com/QuintinBotes/swarm-code-factory.git
cd swarm-code-factory
```

Follow the
[quickstart](https://github.com/QuintinBotes/swarm-code-factory/blob/v0.1.1/docs/self-hosting/quickstart.md).
At its step 4, use these two commands to run this release's images instead of building them:

```bash
docker compose -f deploy/docker-compose.yml pull
docker compose -f deploy/docker-compose.yml up -d
```

On Kubernetes, the chart is `oci://ghcr.io/quintinbotes/charts/swarm-code-factory`,
version `0.1.1`. It needs shared storage for the runs, or a setting that does without:
read the
[Kubernetes guide](https://github.com/QuintinBotes/swarm-code-factory/blob/v0.1.1/docs/self-hosting/kubernetes.md)
before you install. The same page shows how to check the signatures and how to copy
everything in `images.txt` to a registry of your own.

The images are for `linux/amd64` and `linux/arm64`. The Python packages are attached to the
release and are not on PyPI.

### Known limits

- **Not ready for production.** This version was published before its release checks were
  met. `RELEASE_READINESS.md`, attached to the release, lists each check and its result. No
  outside party has tested SCF, and it has not run for weeks with many teams on it.
- **Settings, the API and the database may still change** in any 0.x release.
- **Connections to outside services are tested mostly against stand-ins.** Try GitHub, your
  issue tracker, Slack, your identity provider and your model provider with a test
  repository or account first. GitLab as the place where your code lives has never been
  tried against a real GitLab, and does less than GitHub; see
  [GitLab as a code host](https://github.com/QuintinBotes/swarm-code-factory/blob/v0.1.1/docs/integrations/gitlab.md).
- **Only the container sandbox is tested.** The gVisor and Firecracker options exist, but
  no test on the real thing backs them. The `worktree` option isolates nothing and is for
  development only.
- **The single-user Compose file cannot change a repository.** Use the full stack for that.
- **The chart's own Postgres and Redis are for evaluation**: one pod each, without backups
  or failover.
- **The chart's optional reranker does not start with its default image**, which cannot be
  downloaded. Leave `reranker.enabled` off, or name another image.
- **Reading scans and recordings needs an image you build yourself**; see
  [scans](https://github.com/QuintinBotes/swarm-code-factory/blob/v0.1.1/docs/self-hosting/knowledge-sync.md#scans-and-pictures)
  and
  [recordings](https://github.com/QuintinBotes/swarm-code-factory/blob/v0.1.1/docs/self-hosting/knowledge-sync.md#recordings).
- **No upgrade from a release has been tested**, because this is the first. If you ran SCF
  from source under its earlier name, read
  [the rename guide](https://github.com/QuintinBotes/swarm-code-factory/blob/v0.1.1/docs/self-hosting/rename-to-swarm-code-factory.md):
  this release still accepts the old names, and 0.2.0 will not.

## v0.1.0

Not published. The tag and its images exist, but the release page was never made public. Use
0.1.1, which has everything 0.1.0 had and these changes:

- **Issues from GitHub Issues start runs again.** SCF could not read GitHub's compressed
  answers, so a labelled issue started nothing.
- **Only merged commits can be deployed.** SCF refuses a commit that is not on the
  repository's default branch.
- **Helm: the worker autoscaler signs in to Redis.** It could not before, so workers did not
  scale with Redis authentication on.
- **Uploaded JSON-LD vocabularies** are read with one JSON reader, also for deeply nested files.
- **A run's context comes from its own repositories.** `assemble_context` for a run no longer
  returns files and issues of other repositories in the workspace.
- **Helm: the evaluation Temporal gets its image** also when `image.pullPolicy` is `Never`.
- **Red text and buttons** have enough contrast in both themes.
