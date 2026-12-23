# SCF documentation

> **SCF is pre-1.0 and under active development** — usable for evaluation and
> self-host testing, not yet for production. See
> [`RELEASE_READINESS.md`](../RELEASE_READINESS.md) for the honest per-area
> status.

Start here and follow the path that fits you.

## Learn SCF

| Doc | What it covers |
|-----|----------------|
| **[Getting started](./getting-started.md)** | From a clone to your first orchestrated run in ~15 minutes |
| **[Concepts](./concepts.md)** | The mental model: specs, workflows, agents, runs, knowledge, approvals, policies + a glossary |
| **[Architecture](./architecture.md)** | Services, package map, and how a change flows through the platform |
| **[Trust layer](./trust-layer.md)** | Attested Changesets, Time-Travel Runs, Red-Team Gate, and the Self-Eval Gate — verifiable autonomous change |

## Connect your tools

| Doc | What it covers |
|-----|----------------|
| **[BYOK & bring-your-own board](./integrations/byok-and-boards.md)** | Model-provider keys, reranker, and syncing to Jira / Linear / Asana / Monday / GitHub Projects / ClickUp / Trello / GitLab |
| **[Shared drives and cloud storage](./integrations/shared-drives.md)** | Reading documents from WebDAV, S3, Notion and Google Drive |
| **[SCF as an ACP agent](./integrations/acp.md)** | Watch and approve a run from any Agent Client Protocol client with `scf-cli acp` |
| **[Paired test: watch and approve in tervin](./integrations/tervin-paired-test.md)** · **[tervin as a runner](./integrations/tervin-runner-paired-test.md)** | Step-by-step scripts a person follows on a Mac; not run yet |
| **[Runner protocol](./architecture/runner-protocol.md)** | How an external runner leases a parked run and reports back; off by default |
| **[Deploy providers and health checks](./integrations/deploy-providers.md)** | What a project deploys with, and what decides that the deploy worked |
| **[Ask your own database](./integrations/databases.md)** | Connect a PostgreSQL database read-only, choose what may be read, and ask about it in chat |
| **[A2A](./integrations/a2a.md)** | The Agent Card and the interface other agent platforms use to start and follow governed runs |
| **[Runbooks](./runbooks)** | Live setup for GitHub App, model providers, reranker, MCP, and Slack; [publishing a release](./runbooks/release.md) |
| **[Examples](../examples/README.md)** | Copy-paste, schema-validated policies, skills, workflows, MCP connectors, and specs |

## Run it yourself

| Doc | What it covers |
|-----|----------------|
| **[Self-hosting quickstart](./self-hosting/quickstart.md)** | Single-host Docker Compose walkthrough |
| **[Docker Compose (production)](./self-hosting/docker-compose.md)** | Hardened, digest-pinned production stack |
| **[Kubernetes / Helm](./self-hosting/kubernetes.md)** | Clustered deployment |
| **[Infrastructure as Code](./self-hosting/iac.md)** | OpenTofu apply for Hetzner + Cloudflare + Fly.io (dev/staging/prod) |
| **[Local agent CLI provider](./self-hosting/local-cli-provider.md)** | Drive a locally installed `claude`/`codex` CLI instead of a BYOK API key (dev/self-host only) |
| **[Knowledge sync from checkouts](./self-hosting/knowledge-sync.md)** | `SCF_KNOWLEDGE_SYNC_ROOT`, the mount the api and worker share, and the source and sync calls |
| **[Backup](./self-hosting/backup.md)** · **[Restore](./self-hosting/restore.md)** · **[Recovery objectives](./self-hosting/recovery.md)** · **[Workspace data](./self-hosting/workspace-data.md)** · **[Upgrade](./self-hosting/upgrade.md)** · **[Rename to Swarm Code Factory](./self-hosting/rename-to-swarm-code-factory.md)** | Day-2 operations |
| **[Test an install](./self-hosting/testing-installs.md)** | From a GitHub issue to a pull request on a fresh install, on kind and on Compose |
| **[Observability](./self-hosting/observability.md)** · **[Reliability](./self-hosting/reliability.md)** · **[Performance](./self-hosting/performance.md)** | Running it well |
| **[Troubleshooting](./self-hosting/troubleshooting.md)** | When something won't come up |
| **[Retention](./self-hosting/retention.md)** | Delete old run logs and unused search content |

## Security

| Doc | What it covers |
|-----|----------------|
| **[Security policy](../SECURITY.md)** | How to report a vulnerability |
| **[Threat model](./security/threat-model.md)** | STRIDE threat model |
| **[Self-hosting security](./self-hosting/security.md)** | Secret management + hardening |

## Reference & internals

| Doc | What it covers |
|-----|----------------|
| **[Platform specification](./SCF_SPEC.md)** | The full SCF spec |
| **[Software Factory Specification v0.1](./software-factory-spec/v0.1/spec.md)** | The open "work item in, attested change out" contract: conformance levels, evidence bundle format, schemas and examples (draft for comment) |
| **[Checking a bundle](./software-factory-spec/v0.1/conformance.md)** | Run the conformance suite on an evidence bundle and read its report |
| **[SCF's conformance](./software-factory-spec/scf-conformance.md)** | The level SCF claims, how the claim is tested, and what the next level needs |
| **[SCF on its own roadmap](./dogfood/README.md)** | Set up, start and stop the roadmap queue, and handle a blocked issue; not started yet |
| **[Release readiness](../RELEASE_READINESS.md)** | Automated gate status at the beta bar |
| **[Eval results](./EVAL_RESULTS.md)** | Real-corpus retrieval evaluation |
| **[Factory benchmark](./benchmarks/forge-factory-bench.md)** | The end-to-end benchmark: what it measures, how to run it, its reference baseline |

## Contributing

Contributions go through pull requests — see
[CONTRIBUTING.md](../CONTRIBUTING.md) and the
[Code of Conduct](../CODE_OF_CONDUCT.md).
