# Knowledge sync from checked-out repositories

The knowledge index can be filled from a repository checkout that already sits
on the server. This page covers the one setting that turns it on, the
directory layout both the `api` and `worker` containers must share, and the
three calls that create a source, start a sync and follow its progress.

Inline content (`files` in the request body) and GitHub tracker sources need
none of this: only a sync that reads a server path (`root`) does.

## The setting

| Variable | Default | Read by | Meaning |
| --- | --- | --- | --- |
| `FORGE_KNOWLEDGE_SYNC_ROOT` | unset | `api` | Base directory of the checkouts a sync may read. Unset, any request with a `root` is refused with `403` (`reading a server path is disabled (FORGE_KNOWLEDGE_SYNC_ROOT is unset)`). |

The same directory also bounds the `repo_root` the `/policy` routes accept.

A sync task has its own time limit, `FORGE_KNOWLEDGE_SYNC_TIME_LIMIT` (read by
`worker`, default `3600` seconds), in place of the worker-wide 300 second one; the
hard limit is 300 seconds later. A sync cut off by it ends `failed` with
`time limit exceeded after N files`.

## Directory layout

Each workspace gets its own directory under the root, named by the workspace
id:

```text
<FORGE_KNOWLEDGE_SYNC_ROOT>/
  <workspace_id>/
    <checkout>/        # e.g. example-app, a git checkout
```

A request's `root` is taken relative to `<FORGE_KNOWLEDGE_SYNC_ROOT>/<workspace_id>`
(an absolute `root` must point inside it). The API resolves links and `..`
before it checks containment, so a path that resolves outside the workspace's
directory is refused with `403` (`path is outside the workspace's sync
directory`). Put checkouts there as real directories or bind mounts, not
symlinks to somewhere else.

### Mount the same path in both containers

The API resolves the path, records a pending run and hands the **absolute**
path to the worker, which reads the files. Nothing is copied between them, so
the directory must be mounted at the same path in the `api` and `worker`
containers. The API cannot tell when the worker lacks the mount: it accepts
the request, and the worker finds no files. A full sync then ends
`succeeded` with `resources_seen: 0`, and with `prune` (the default) it
removes the chunks the source already had. Check the mount before the first
sync:

```bash
docker compose -f deploy/docker-compose.yml exec worker \
  ls /srv/forge/knowledge/00000000-0000-0000-0000-000000000001
```

- Both images run as uid 1000. The checkouts must be readable by it. Git
  refuses to read a repository owned by another user, and an incremental sync
  and commit history use git, so give the checkouts to uid 1000.
- The worker only reads the tree, so a read-only mount is enough.
- An incremental sync and commit history need a git checkout (with its
  `.git` directory). A full sync without commit history reads any directory.

**Docker Compose.** `deploy/docker-compose.yml` and
`deploy/docker-compose.dev.yml` carry the lines commented out. Uncomment the
setting on `api` and the mount on both `api` and `worker`:

```yaml
services:
  api:
    environment:
      FORGE_KNOWLEDGE_SYNC_ROOT: /srv/forge/knowledge
    volumes:
      - /srv/scf/knowledge:/srv/forge/knowledge:ro
  worker:
    volumes:
      - /srv/scf/knowledge:/srv/forge/knowledge:ro
```

**Helm.** The chart carries the same lines commented out in
`templates/_config-env.tpl` (the setting, in the ConfigMap every pod reads)
and in `templates/api/deployment.yaml` and `templates/worker/deployment.yaml`
(the mount). Pods on different nodes need a `ReadWriteMany` claim, as the spec
store does; replace `knowledge-sync` with your own claim name.

## The calls

Paths below are relative to the API; `$SCF_API` is its base URL (for example
`http://localhost:8080/api` behind the bundled proxy) and `$KEY` an API key
whose role may write. The example uses workspace
`00000000-0000-0000-0000-000000000001` and a checkout of `example-app` at
`/srv/forge/knowledge/00000000-0000-0000-0000-000000000001/example-app`.

### 1. `POST /knowledge/sources`: create the source

A source binds to a repository connection in your workspace (its `id` from
`POST /integration/repositories` or `GET /integration/repositories`). One
repository source per connection; a second is refused with `409`.

```bash
curl -fsS -X POST "$SCF_API/knowledge/sources" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"repository_connection_id": "00000000-0000-0000-0000-00000000000a"}'
```

| Field | Required | Meaning |
| --- | --- | --- |
| `repository_connection_id` | yes | An active repository connection in the caller's workspace (`404` otherwise) |
| `name` | no | Defaults to the connection's name |
| `freshness_sla_minutes` | no | The source is reported `stale` after this long without a sync |

The response (`201`) is the source; keep its `id`.

### 2. `POST /knowledge/sync`: start the sync

```bash
curl -fsS -X POST "$SCF_API/knowledge/sync" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"source_id": "00000000-0000-0000-0000-0000000000b1", "mode": "full", "root": "example-app"}'
```

| Field | Default | Meaning |
| --- | --- | --- |
| `source_id` | required | The source from step 1 |
| `mode` | `full` | `full` reads the whole tree; `incremental` re-reads only the files a git diff reports |
| `root` | none | The checkout, relative to the workspace's directory |
| `base_ref`, `head_ref` | none | Incremental only: `base_ref` is required, `head_ref` defaults to the working tree |
| `prune` | `true` | A full sync removes chunks of files that are gone |

A sync with a `root` returns `202` and runs in the worker:

```json
{"status": "enqueued", "source_id": "00000000-0000-0000-0000-0000000000b1", "sync_run_id": "00000000-0000-0000-0000-0000000000c1"}
```

A full sync with neither `files` nor `root`, or an incremental one without
`root` and `base_ref`, is refused with `422`.

### 3. `GET /knowledge/sources/{id}/sync`: follow it

```bash
curl -fsS "$SCF_API/knowledge/sources/00000000-0000-0000-0000-0000000000b1/sync" \
  -H "Authorization: Bearer $KEY"
```

It returns the source's latest enqueued run (`null` before the first one).
`status` moves from `pending` to `running` to `succeeded` or `failed`. While
it runs, `resources_seen` (files read and written) and the chunk counts grow
batch by batch; `resources_skipped` is set when it ends, with `files_skipped`
counting those files per reason and `files_skipped_sample` listing up to 20 of
them as `"<path> (<reason>)"`.

```json
{
  "id": "00000000-0000-0000-0000-0000000000c1",
  "mode": "full",
  "status": "running",
  "resources_seen": 1200,
  "resources_skipped": 0,
  "files_skipped": {},
  "files_skipped_sample": [],
  "chunks_indexed": 5400,
  "chunks_skipped": 0,
  "chunks_deleted": 0,
  "error": null,
  "created_at": "2026-12-09T10:00:00Z",
  "started_at": "2026-12-09T10:00:01Z",
  "finished_at": null
}
```

A failed run carries the reason in `error`. An error that may name a server
path is reported by its type only (for example `CalledProcessError` when git
fails). A run that ends `succeeded` with `resources_seen: 0` read nothing:
check the worker's mount (see above).
