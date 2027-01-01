# Test an install: from a GitHub issue to a pull request

Two tests prove that a fresh install works from start to end. Each one installs SCF,
connects it to a disposable GitHub repository, opens an issue there, labels it, approves
what a person must approve, and checks that a real model's change arrives as a pull
request.

| Install | Test | Issue |
|---|---|---|
| Helm chart on a new [kind](https://kind.sigs.k8s.io) cluster | `deploy/helm/tests/e2e/test_kind_issue_to_pr.py` | #369 |
| `deploy/docker-compose.yml` on one host | `deploy/tests/e2e/test_compose_issue_to_pr.py` | #383 |

Both run the same driver, `deploy/e2e/issue_to_pr.py`. It uses SCF's public API and
GitHub's API only. The run passes when:

- one pull request from the run's branch to the default branch is open, changes at least
  one file, and names the issue;
- the issue has exactly one comment of the run, with the link to the pull request;
- SCF shows the run in `awaiting_review` with one pending pull request approval;
- the agent's commands ran in a `container` sandbox.

Nothing is merged. At the end the test closes the pull request and the issue, deletes the
branch, and removes the cluster or the stack, also when it failed.

## What a run costs

One install is expected to cost about USD 0.50 to 1 in model tokens. This is an estimate
from the prices and the size of the task, not a measurement; `evidence.json` holds the
measured cost of each run. Two limits hold it down:

- an agent run stops at 100,000 tokens (`TOKEN_BUDGET` in the driver);
- the install's workspace has a hard budget of USD 3 (`MAX_USD`), after which SCF makes no
  further model call. A call that has started when the budget is reached still finishes.

Also set a monthly limit on the keys at the providers.

## Set it up once

1. **Create a disposable repository** for the test, private, with nothing in it that
   matters. Its default branch needs a commit with this `.scf/policy.yaml`:

   ```yaml
   repo_id: sandbox
   commands:
     tests: "python -m pytest -q -p no:cacheprovider"
   tests_command: "python -m pytest -q -p no:cacheprovider"
   ```

   and one passing test, for example `test_ready.py` with
   `def test_ready(): assert True`. Do not protect other branches than the default one:
   the test creates and deletes `scf/...` branches.
2. **Create a GitHub App** (Settings → Developer settings → GitHub Apps → New). Turn its
   webhook off: a test install has no address GitHub can reach, so the test signs and
   posts the delivery itself. Give it these repository permissions:

   | Permission | Access |
   |---|---|
   | Contents | Read and write |
   | Pull requests | Read and write |
   | Issues | Read and write |
   | Checks | Read-only |
   | Metadata | Read-only |

3. **Generate a private key** for the App and **install the App** on the test repository
   only. The installation id is the number at the end of the installation page's address.
4. **Set the settings** below: as repository secrets for the workflow, or as environment
   variables on your own machine.

| Name | Value |
|---|---|
| `FORGE_GITHUB_APP_ID` | the App's id |
| `FORGE_GITHUB_INSTALLATION_ID` | the installation id |
| `FORGE_GITHUB_WEBHOOK_SECRET` | any long random text, for example from `openssl rand -hex 32`; the test signs its delivery with it |
| `FORGE_GITHUB_TEST_REPO` | the test repository, `owner/name` |
| `FORGE_GITHUB_APP_PRIVATE_KEY` | the whole content of the `.pem` file |
| `ANTHROPIC_API_KEY` | the builder's model |
| `OPENAI_API_KEY` | the reviewer's model: SCF refuses a reviewer from the builder's own model family |

On your own machine the `SCF_GITHUB_...` spelling of the first five works too.

## Run it in GitHub Actions

Start the `install-e2e` workflow by hand (Actions → install-e2e → Run workflow, or
`gh workflow run install-e2e.yml`). It runs both installs side by side. It never runs for a
pull request or in a fork, and a job without one of the secrets fails and names it.

Each job keeps an artifact, `install-e2e-kind` or `install-e2e-compose`: `evidence.json`
(what was checked, the run's marks and its cost), `trace.json` (the run's steps) and the
logs of the install. The secrets, the test repository's name and every credential made
during the run are removed from these files before they are written.

## Run it on your own machine

You need Docker, `uv`, and for kind also `kind`, `helm` and `kubectl`. The tests build the
images themselves, as `swarm-code-factory/<name>:0.1.1`.

```bash
uv sync --all-packages
uv run python deploy/e2e/issue_to_pr.py check   # names what is missing

export SCF_INSTALL_E2E=1
uv run pytest deploy/helm/tests/e2e -q -m install_e2e
uv run pytest deploy/tests/e2e -q -m install_e2e_compose
```

The Compose test uses its own project name, volumes and networks (`scf-install-e2e`) and
the ports 18080 and 18443, so it can run beside another stack. Set `SCF_E2E_ARTIFACTS` to a
directory to keep the evidence.

### Without model keys

Both tests can use the `claude` and `codex` you are signed in to on this machine
([local CLI provider](local-cli-provider.md)). `claude` builds and `codex` reviews. It spends
their allowance and no money, and it leaves `ANTHROPIC_API_KEY` and `OPENAI_API_KEY` unused,
also when they are set. It proves the install and its path to the pull request, not the API
clients of the two providers.

```bash
export SCF_E2E_LOCAL_CLI=1 SCF_INSTALL_E2E=1
uv run pytest deploy/tests/e2e -q -m install_e2e_compose
uv run pytest deploy/helm/tests/e2e -q -m install_e2e
```

The test starts a CLI bridge of its own on a loopback port and stops it at the end. The
containers reach it as `host.docker.internal`, which Docker Desktop and OrbStack provide. On
kind, the network policy of a run opens for that one address and port.

If a test was killed before it could clean up, set `SCF_E2E_TAG` to the start of the
issue's title, up to the colon, and run
`uv run python deploy/e2e/issue_to_pr.py cleanup`.

## The chart on a local stand-in for a cloud

`deploy/e2e/cloud/cloud.sh` installs the chart as the [Kubernetes guide](kubernetes.md) says
to on EKS, AKS or GKE, with `values-production.yaml` and that cloud's example file unchanged,
on a [kind](https://kind.sigs.k8s.io) cluster shaped like that cloud. It needs no cloud
account, no model and no GitHub repository. It calls no model and costs nothing.

```bash
make build-images                            # once
deploy/e2e/cloud/cloud.sh up aws             # or azure, gcp
deploy/e2e/cloud/cloud.sh check aws
deploy/e2e/cloud/cloud.sh down aws
deploy/e2e/cloud/cloud.sh all                # all three, one after the other
```

You need Docker with about 8 GB free, `kind`, `helm`, `kubectl`, `openssl` and `python3`. It
uses a kubeconfig of its own, under `~/.cache/scf-local-cloud`, and never yours.

| Part | Stand-in |
|---|---|
| RDS, Azure Database, Cloud SQL | Postgres outside the cluster under the file's own address, TLS only, with a user who is no superuser |
| ElastiCache, Azure Cache, Memorystore | Redis outside the cluster with a password: TLS on 6379, TLS on 6380, and plain text |
| EFS, Azure Files, Filestore | one directory that all three nodes mount, under the cloud's storage class name |
| The load balancer | Envoy Gateway under the cloud's GatewayClass name, calling from the addresses `networkPolicy.edgeFrom` names |
| The public certificate authorities | one made for the run, which the images and KEDA trust |

`check` goes through the edge over HTTPS, writes data and reads it back after the API pods are
replaced, and checks TLS to the database, the shared storage across nodes, the worker's queue,
the KEDA scaler, the network policy and `helm test`.

**What it cannot show:** IAM and workload identity, the providers' own load balancers and
their limits, their storage drivers, and the managed services themselves. A pass means that
the chart and the example file fit together, not that SCF was tested on that cloud.
