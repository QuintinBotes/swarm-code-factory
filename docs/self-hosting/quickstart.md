# Swarm Code Factory self-hosting quickstart

One page from a clone to a signed-in board on one machine with Docker Compose.
It runs the full production stack, [`deploy/docker-compose.yml`](../../deploy/docker-compose.yml),
behind the Caddy edge at `https://localhost`. Agent commands run in the
container sandbox tier, the default (`SCF_SANDBOX_KIND=container`). You sign
in with a single-use link that a command on the server prints. No step mints an
API key or pastes one into the browser.

The aim is ten minutes on a clean machine. See [Last measured run](#last-measured-run)
for what has been measured so far.

This page is checked by `deploy/tests/test_quickstart_reference.py`: every
compose file, service, script and variable it names must exist in the
repository.

## Before you start

- Docker Engine 26.1 or newer with the Docker Compose v2 plugin. The container
  sandbox mounts volume subpaths, which needs 26.1.
- `git`, `openssl` and `python3` on the host.
- 4 CPU cores and 8 GB of memory available to Docker, and about 10 GB of free
  disk. The images built here take about 8 GB.
- Ports 80 and 443 free on the host. Caddy publishes them.
- A network connection. The first start downloads base images and dependencies
  and builds four images from source. To use a release's images instead, see
  [Pull the released images](docker-compose.md#pull-the-released-images).

## Steps

1. **Clone the repository.**

   ```bash
   git clone https://github.com/QuintinBotes/swarm-code-factory.git
   cd swarm-code-factory
   ```

   Run every later command from this directory.

2. **Check the host.**

   ```bash
   deploy/scripts/preflight.sh
   ```

   It fails when the Docker Engine is older than 26.1.

3. **Write the secrets file.**

   ```bash
   umask 077
   [ -e deploy/.env ] || cat > deploy/.env <<EOF
   SCF_SECRET_KEY=$(openssl rand -hex 32)
   POSTGRES_PASSWORD=$(openssl rand -hex 24)
   DOMAIN=localhost
   SCF_PUBLIC_URL=https://localhost/api
   EOF
   ```

   Compose reads `deploy/.env` because the compose file is in `deploy/`; a
   `.env` in the repository root is not read by these commands. The command
   writes the file only when it does not exist, so running it again never
   replaces the secrets of a stack in use. Git ignores the file. Keep it:
   `SCF_SECRET_KEY` encrypts stored credentials, and `POSTGRES_PASSWORD` is
   fixed when the database volume is first created.

   `SCF_PUBLIC_URL` is the address at which the browser reaches the API
   through Caddy, with the `/api` prefix. For a real host name, set `DOMAIN` to
   it and `SCF_PUBLIC_URL` to `https://<DOMAIN>/api` before the first start.
   [`.env.example`](../../.env.example) documents the other variables.

4. **Build and start the stack.**

   ```bash
   docker compose -f deploy/docker-compose.yml up -d --build
   ```

   This builds the `api`, `worker`, `mcp-gateway` and `web` images, then starts
   them with Postgres (pgvector), Redis, the Temporal server and its
   worker, the Docker socket proxy and the sandbox egress proxy for the
   container sandbox, the Caddy edge and the autoheal sidecar. The one-shot
   `migrate` service applies the database migrations first and exits; the
   services that use the database start after it. Most of the time goes to the
   first build.

5. **Verify the stack.**

   ```bash
   python3 deploy/scripts/verify_stack.py --wait 600
   ```

   It checks that every service Compose started is healthy, then that the web
   app, the API and the MCP gateway answer through the edge at
   `https://localhost`. It keeps checking for up to 600 seconds, prints `OK`
   and exits 0 when everything passes, and otherwise exits 1 and names the
   first failing service. For another address, pass `--url https://<DOMAIN>`.

6. **Create the workspace.**

   ```bash
   docker compose -f deploy/docker-compose.yml exec api python -m scf_api.scripts.seed
   ```

   This creates the workspace `demo`, its administrator `admin@scf.local` and
   a demo project. Its last line says no API key was minted and points to the
   sign-in link of the next step.

7. **Sign in.**

   ```bash
   docker compose -f deploy/docker-compose.yml exec api scf-cli admin sign-in-link --workspace demo --email admin@scf.local
   ```

   The command prints a link and the time it expires (15 minutes). Open the
   link in your browser. With `DOMAIN=localhost`, Caddy serves a certificate
   from its own local authority, which the browser does not know, so it shows
   a warning first: accept it for `localhost`. The link sets a session cookie
   and takes you to the app. Open the board at <https://localhost/board>. The
   top bar shows `admin` and a **Sign out** control.

   The link works once. To sign in again, run the command again. See
   [the sign-in link](security.md#first-administrator-a-sign-in-link-from-the-cli)
   for how it works, and [signing in](security.md#signing-in-to-the-web-app) for
   sign-in through your identity provider once one is configured.

## Stop and start

```bash
docker compose -f deploy/docker-compose.yml down
docker compose -f deploy/docker-compose.yml up -d
```

`down` removes the containers and keeps the data in the named volumes. Add `-v`
to `down` to delete the data as well.

## Next steps

- **Run agents.** Without a model provider, the API refuses agent runs with
  HTTP 503. Add `SCF_MODEL_PROVIDER` (`anthropic` or `openai`) and
  `SCF_MODEL_API_KEY` to `deploy/.env`, then run step 4 again. Keys are
  bring-your-own; see [security.md](security.md).
- **Add your identity provider** so people sign in through it: see
  [security.md](security.md#signing-in-to-the-web-app).
- **Schedule backups** before you put real data in: [backup.md](backup.md).
- **Operate the stack:** [docker-compose.md](docker-compose.md),
  [reverse-proxy.md](reverse-proxy.md), [upgrade.md](upgrade.md) and
  [troubleshooting.md](troubleshooting.md).

Other ways to run SCF:

- [single-user.md](single-user.md): the single-user profile runs the API, the
  worker and their data stores only, for one person and a desktop client. Its
  web app is optional, and it refuses runs that change a repository, so this
  page uses the full stack.
- [CONTRIBUTING.md](../../CONTRIBUTING.md#running-the-local-stack): the
  development stack (`make dev`) for working on the code.

## Last measured run

The time runs from the first command of step 1 to the signed-in board in step 7.

| Run | Date | Commit | Machine | Network | Minutes |
|---|---|---|---|---|---|
| Clean machine (4 cores, 8 GB, nothing cached) | not yet measured | | | | not yet measured |
| Not a clean machine | 2026-12-09 | `b54ccc08` | arm64 laptop, 18 cores, 64 GB; Docker (OrbStack) with 18 CPUs and 16 GB | about 350 Mbit/s download | 2.1 |

The second row does not stand in for the clean-machine run. The Docker build
cache was warm and every base image was already present. Only the Python
dependency layers were rebuilt, and nothing was pulled. A headless browser opened
the sign-in link, accepting the local certificate, and waited for the board's
**Sign out** control. The run used its own compose project, image tag and
worktree volume name so that it stayed apart from the other stacks on the
machine. Building the four images from nothing on a 4-core, 8 GB machine is the
part still to measure.
