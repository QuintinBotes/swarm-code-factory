# Single-user profile

The single-user profile runs a small Swarm Code Factory on one machine for one
person: the API, the worker, the database, and nothing those do not strictly
need. It is the instance a desktop client such as tervin talks to (spec
`specs/006-tervin-bridge`, FR-019). For a shared or internet-facing instance use
the full stack instead ([docker-compose.md](docker-compose.md)).

> **This profile cannot change a repository.** A run that would is refused with
> `ungoverned_run_refused`: outside development such a run must be governed by the
> workflow engine, which this profile does not start, and no setting allows it here
> ([why](../trust-layer.md)). To take a task to a branch and a pull request, use
> the full stack ([quickstart.md](quickstart.md)), or the development stack
> (`make dev`, [getting-started.md](../getting-started.md)) to try it out on one
> machine.

The profile is [`deploy/docker-compose.single-user.yml`](../../deploy/docker-compose.single-user.yml).
It has its own Compose project name, `scf-single-user`, so it can run beside the
full stack or the development stack without sharing containers, volumes or ports.

## What runs

| Service | Role |
|---|---|
| `db` | Postgres with pgvector |
| `redis` | The Celery broker. The worker cannot run without it, so it stays. The API also uses it to fan realtime (`/ws`) events out |
| `migrate` | One-shot `alembic upgrade head`. The API and the worker start only after it exits successfully |
| `api` | The API, published on `127.0.0.1` only |
| `worker` | The Celery worker, which also runs the one beat scheduler for the periodic jobs ([docker-compose.md](docker-compose.md#periodic-jobs-celery-beat)). Do not scale it |
| `file-reader` | Opens PDF and Office files, apart from everything else ([PDF and Office files](knowledge-sync.md#pdf-and-office-files)) |
| `docker-proxy` | The Docker socket proxy the worker's container sandbox tier goes through ([Sandbox tier](#sandbox-tier)) |

Two more services start only when you ask for [the board in a
browser](#the-board-in-a-browser): `web`, the web app, and `caddy`, the edge that
serves it and the API on one address.

Every long-running service has a healthcheck. The API's healthcheck probes
`/health/ready`, which returns 503 until the database answers.

## Before the first start: the secrets file

The profile refuses to start without two secrets. Nothing in the Compose file
supplies a default for them. Generate them once into `deploy/.env.single-user`,
which git ignores (every `.env.*` file is ignored):

```bash
umask 077
[ -e deploy/.env.single-user ] || printf 'SCF_SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\n' \
  "$(openssl rand -hex 32)" "$(openssl rand -hex 24)" > deploy/.env.single-user
```

The command writes the file only when it does not exist yet, so running it again
never replaces the secrets of an instance already in use. Keep this file. `SCF_SECRET_KEY` encrypts stored credentials and keys the
API-key hashes: a new key makes the credentials unreadable and every issued key
invalid. `POSTGRES_PASSWORD` is fixed when the database
volume is first created.

Optional variables, read from the same file:

| Variable | Default | Effect |
|---|---|---|
| `SCF_API_PORT` | `8100` | Host port of the API, on `127.0.0.1`. The default avoids port 8000, which the development stack uses |
| `SCF_WEB_PORT` | `8101` | Host port of the web app's edge, on `127.0.0.1` ([the board in a browser](#the-board-in-a-browser)) |
| `SCF_PUBLIC_URL` | `http://127.0.0.1:<SCF_API_PORT>` | The address at which a browser reaches the API. The CLI sign-in link and the cookie checks use it. If you put a proxy in front, set it to the proxy's `https://` address plus the path the proxy serves the API under |
| `SCF_MODEL_PROVIDER`, `SCF_MODEL_NAME` | unset | `anthropic` or `openai`. Unset, the API refuses agent runs (HTTP 503) |
| `SCF_MODEL_API_KEY`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY` | unset | The model key (BYOK) |
| `SCF_EMBEDDING_PROVIDER`, `SCF_EMBEDDING_MODEL`, `SCF_EMBEDDING_BASE_URL`, `SCF_EMBEDDING_DIMENSION`, `SCF_EMBEDDING_API_KEY` | unset | The embedder. Unset, knowledge search is keyword (BM25) only |
| `SCF_OUTBOUND_ALLOWLIST` | `[]` | JSON list of private hostnames SCF may call, such as a code host or an embedder on your own network: `["embedder"]` ([security.md](security.md)) |
| `SCF_SSRF_ALLOW_PRIVATE` | `false` | Let SCF call every private host on your network, not only listed ones ([security.md](security.md)) |
| `SCF_OSV_LOOKUP` | `true` | Look up the dependencies a change adds at `api.osv.dev`, which is sent their names and versions. `false` turns it off, and such a change then waits for a person ([trust layer](../trust-layer.md)) |
| `SCF_OSV_MIRROR_DIR` | unset | A directory in the worker with a copy of OSV's data, read instead of `api.osv.dev` |
| `POSTGRES_USER`, `POSTGRES_DB` | `scf` | Database user and name. An install from before the rename keeps `forge`: set both, or rename them ([the rename](rename-to-swarm-code-factory.md#data-names)) |
| `SCF_VERSION` | `0.1.0` | Tag of the locally built `api` and `worker` images |
| `SCF_SANDBOX_KIND` | `container` | The sandbox tier agent commands run in: `container`, `gvisor` or `microvm` ([Sandbox tier](#sandbox-tier)) |

## Start and stop

Start (builds the images on the first run and waits until the API and the worker
are healthy):

```bash
docker compose -f deploy/docker-compose.single-user.yml --env-file deploy/.env.single-user up -d --build --wait api worker
```

Naming `api worker` starts their dependencies too. It keeps `--wait` from
treating the finished `migrate` step as a failure on older Compose releases.

Stop (containers removed, data kept in the named volumes):

```bash
docker compose -p scf-single-user down
```

Add `-v` to delete the database, the broker, the spec and the worktree volumes as well.

Check the API:

```bash
curl -fsS http://127.0.0.1:8100/health
```

## The first admin and a token

Every route is authenticated, and a fresh install has no account. Create the
first workspace and admin and print a one-time admin API key:

```bash
docker compose -p scf-single-user exec -e SCF_SEED_ADMIN_KEY=1 api python -m scf_api.scripts.seed
```

The seed creates the workspace `demo` and the admin `admin@scf.local`, and
prints the key once. The `curl` example it prints names the development stack's
address. On this profile use `http://127.0.0.1:8100` (no `/api` prefix):

```bash
curl -fsS -H "Authorization: Bearer $ADMIN_KEY" http://127.0.0.1:8100/auth/me
```

The admin key carries the whole admin role. Give a desktop client a personal
access token instead. It reads as a viewer, can also decide approvals when
`decide` is true, and expires (90 days unless `expires_in_days` says otherwise):

```bash
curl -fsS -X POST http://127.0.0.1:8100/auth/personal-tokens \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' \
  -d '{"name": "tervin", "surface": "tervin", "decide": true}'
```

The response carries the token once. Then revoke the admin key: list the keys
with `GET /auth/api-keys` and delete the `seed-bootstrap` one with
`DELETE /auth/api-keys/{id}`. Running the seed again replaces that key, which
is how to get back in after losing it.

## The board in a browser

The web app and its edge are off by default. To start them as well, first tell the
API the address the browser will use, once, then start the two services:

```bash
echo 'SCF_PUBLIC_URL=http://localhost:8101/api' >> deploy/.env.single-user
docker compose -f deploy/docker-compose.single-user.yml --env-file deploy/.env.single-user --profile web up -d --build --wait api worker web caddy
```

Create the first admin as above, then print a sign-in link and open it:

```bash
docker compose -p scf-single-user exec api scf-cli admin sign-in-link --workspace demo --email admin@scf.local
```

The link signs you in and takes you to the app; the board is at
<http://localhost:8101/board>. The link works once and expires after 15 minutes. Print
another to sign in again. Use `localhost`, not `127.0.0.1`: the session is good
only on the address in `SCF_PUBLIC_URL`. A client that uses a token still reaches
the API at `http://127.0.0.1:8100`.

The edge speaks plain HTTP and listens on loopback only. Do not publish it.

## Deciding your own requests

By default, another member must decide an approval request you raise, such as
the held action of an automation rule you wrote ([concepts](../concepts.md#approvals)).
Gates an agent's run opens are not affected. If you're the only person on the
instance, enable `requester_may_decide` once for your workspace. This also lets
you approve a spec when you saved its latest version.

```bash
curl -fsS -X PUT http://127.0.0.1:8100/approvals/settings \
  -H "Authorization: Bearer $ADMIN_KEY" -H 'Content-Type: application/json' \
  -d '{"requester_may_decide": true}'
```

This does not cover a change your own external runner made
([security](security.md#external-runners)): another person must decide its `pr`
gate, so on a one-person instance such a run waits there. Add a second person who
may approve, or let SCF's own agent make the change.

## What is left out

Compared with the full stack (`deploy/docker-compose.yml`):

| Left out | What that means here |
|---|---|
| TLS | The API, and the edge when you start it, speak plain HTTP on loopback only |
| Web app and edge (`web`, `caddy`), by default | Use the API, `scf-cli` or a desktop client, or [start them](#the-board-in-a-browser) |
| MCP gateway (`mcp-gateway`) | The standalone gateway service is not started. The API serves its own `/mcp` routes |
| Workflow server (`temporal`, `temporal-worker`) | No durable engine, so **this stack cannot change repositories**. A repository-changing agent run is refused with `ungoverned_run_refused` (#277), and the API logs a warning saying so at startup. Runs that change no repository, the board, specs, approvals and knowledge work. For repository runs, use the full stack (`deploy/docker-compose.yml`), which runs the durable engine by default |
| Observability (the `observability` profile) | No collector, metrics, logs or traces stack |
| `autoheal` | Compose restarts a container that exits (`restart: unless-stopped`), but nothing restarts one that only turns unhealthy |
| Sandbox egress proxy (`sandbox-proxy`) | A sandbox gets no network. See the next section |

The profile fails closed like the production file (FR-023, ADR-0007): it runs
with `SCF_ENVIRONMENT=production`, sets none of the development-only flags
(`SCF_DEV_INSECURE`, `SCF_ALLOW_SCRIPTED_AGENT`, `SCF_ALLOW_FAKE_ACTIVITIES`,
`SCF_DEBUG`, `SCF_SEED_ADMIN_KEY`), and keeps authentication on. The API
docs pages (`/docs`) are off, as in production.

## Sandbox tier

The worker runs agent commands in the `container` sandbox tier
(`SCF_SANDBOX_KIND=container`, the default), as the full stack does: each run's
commands execute in a locked-down container that mounts only that run's part of
the `scf-single-user_repos` volume. The worker reaches the Docker daemon only
through `docker-proxy`, which holds the host's Docker socket read-only, allows
the same few API verbs as in the full stack, and sits on an internal network that
only the worker joins. The worker never mounts the socket. So the host needs a
Docker Engine (26.1 or newer, for volume subpath mounts) and the curated sandbox
images ([security.md](security.md#container-sandboxing-f19)).

There is no egress proxy here, so a repository policy that asks for
`network: egress`, or declares a `setup` with `registries`, fails the run. `gvisor` and `microvm` work when the host
daemon has those runtimes registered. Set `SCF_SANDBOX_KIND` in
`deploy/.env.single-user` to choose one.

The `worktree` tier (host subprocesses of the worker, no isolation boundary) is
for development only. This profile runs with `SCF_ENVIRONMENT=production`, so
a worker set to `worktree` refuses to start.
