# Knowledge sync from checked-out repositories

The knowledge index can be filled from a repository checkout that already sits
on the server. This page covers the setting that turns it on, the
directory layout both the `api` and `worker` containers must share, the three
calls that create a source, start a sync and follow its progress, and what a
sync reads.

Inline content (`files` in the request body) and GitHub tracker sources need
none of this: only a sync that reads a server path (`root`) does.

## The settings

Set `SCF_KNOWLEDGE_SYNC_ROOT` on **both** `api` and `worker`, to the same path.
The API checks a request's path against it, and the worker checks the path
again before it reads it. With it set on only one of them, no checkout syncs.

| Variable | Default | Read by | Meaning |
| --- | --- | --- | --- |
| `SCF_KNOWLEDGE_SYNC_ROOT` | unset | `api`, `worker` | Base directory of the checkouts a sync may read. Unset on `api`, any request with a `root` is refused with `403` (`reading a server path is disabled (SCF_KNOWLEDGE_SYNC_ROOT is unset)`). Unset on `worker`, such a sync's run fails with `the worker has no knowledge sync root (SCF_KNOWLEDGE_SYNC_ROOT)`. |
| `SCF_KNOWLEDGE_SYNC_TIME_LIMIT` | `3600` | `worker` | Seconds a sync may run before it is stopped (see [Time limit](#time-limit)). |
| `SCF_KNOWLEDGE_SYNC_STALE_SECONDS` | `3600` | `worker` | How long a sync run may go without progress before the sweep fails it (see [Stuck runs](#stuck-runs)). |

The same directory also bounds the `repo_root` the `/policy` routes accept.

The Compose files pass a container only the variables they name, so a value in
`.env` alone does not reach it. Add these to the `environment` of the service
that reads them, as the example under [Directory layout](#directory-layout)
does.

## Directory layout

Each workspace gets its own directory under the root, named by the workspace
id:

```text
<SCF_KNOWLEDGE_SYNC_ROOT>/
  <workspace_id>/
    <checkout>/        # e.g. example-app, a git checkout
```

A request's `root` is taken relative to `<SCF_KNOWLEDGE_SYNC_ROOT>/<workspace_id>`
(an absolute `root` must point inside it). The API resolves links and `..`
before it checks containment, so a path that resolves outside the workspace's
directory is refused with `403` (`path is outside the workspace's sync
directory`). Put checkouts there as real directories or bind mounts, not
symlinks to somewhere else.

### Mount the same path in both containers

The API resolves the path, records a pending run and hands the **absolute**
path to the worker, which reads the files. Nothing is copied between them, so
the directory must be mounted at the same path in the `api` and `worker`
containers. When the worker lacks the mount, the API accepts the request and
the run fails with `the sync root is missing or not a directory`.

The worker checks the path again, just before it reads the tree: links and
`..` are resolved once more and the result must still lie in the workspace's
directory, which must itself lie in `SCF_KNOWLEDGE_SYNC_ROOT`. A link put in
place of the checkout, or of a directory above it, after the API's check fails
the run with `path is outside the workspace's sync directory`, and nothing is
read or indexed.

When the worker sees the directory but it is empty, the sync reads no files.
For a source that already has chunks, the run fails with `the sync read no
files, so the source's indexed chunks were kept` and deletes nothing. For a
source with no chunks yet, the run ends `succeeded` with `resources_seen: 0`.

Check the mount before the first sync. On the production stack:

```bash
docker compose -f deploy/docker-compose.yml exec worker \
  ls /srv/scf/knowledge/00000000-0000-0000-0000-000000000001
```

On the dev stack:

```bash
docker compose -p forge-dev -f deploy/docker-compose.dev.yml exec worker \
  ls /srv/scf/knowledge/00000000-0000-0000-0000-000000000001
```

- Both images run as uid 1000. The checkouts must be readable by it. Git
  refuses to read a repository owned by another user, and an incremental sync
  and commit history use git, so give the checkouts to uid 1000.
- The worker only reads the tree, so a read-only mount is enough.
- An incremental sync and commit history need a git checkout (with its
  `.git` directory). A full sync without commit history reads any directory.

**Docker Compose.** `deploy/docker-compose.yml` and
`deploy/docker-compose.dev.yml` carry the lines commented out. Uncomment the
setting and the mount on both `api` and `worker`:

```yaml
services:
  api:
    environment:
      SCF_KNOWLEDGE_SYNC_ROOT: /srv/scf/knowledge
    volumes:
      - /srv/scf/knowledge:/srv/scf/knowledge:ro
  worker:
    environment:
      SCF_KNOWLEDGE_SYNC_ROOT: /srv/scf/knowledge
    volumes:
      - /srv/scf/knowledge:/srv/scf/knowledge:ro
```

**Helm.** The chart carries the same lines commented out in
`templates/_config-env.tpl` (the setting, in the ConfigMap every pod reads)
and in `templates/api/deployment.yaml` and `templates/worker/deployment.yaml`
(the mount). Pods on different nodes need a `ReadWriteMany` claim, as the spec
store does; replace `knowledge-sync` with your own claim name.

## The calls

Paths below are relative to the API. `$SCF_API` is its base URL and `$KEY` an
API key whose role may write. The base URL depends on the stack:

- Production stack: `https://<DOMAIN>/api`, through the bundled proxy.
- Dev stack with the proxy (`caddy`) up: `http://localhost:8080/api`.
- Dev stack with only `api` and `worker` up: `http://localhost:8000`.

The example uses workspace `00000000-0000-0000-0000-000000000001` and a
checkout of `example-app` at
`/srv/scf/knowledge/00000000-0000-0000-0000-000000000001/example-app`.

### 1. `POST /knowledge/sources`: create the source

A source names either its checkout (`root`) or a repository connection in your
workspace. A `root` needs no repository connection and no GitHub App:

```bash
curl -fsS -X POST "$SCF_API/knowledge/sources" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"root": "example-app"}'
```

The `root` is checked as a sync's is (see [Directory layout](#directory-layout)):
outside the workspace's directory it is refused with `403`, and when it is
missing or not a directory with `422`. The source keeps the root relative to
that directory as its `uri`, and every sync resolves it again.

Two sources never cover the same files. A `root` that is the workspace's whole
directory (`.`), or that is, contains or lies inside another source's root, is
refused with `409`.

Any role that may write can create a source this way through the API, as it
can a source on a repository connection. The web app's knowledge page
(`/knowledge`) offers the same under **Add a source**, **Files**, but only to
admins, who then start the sync with **Sync now** on its row.

With a GitHub App configured, a source can bind to a repository connection
instead (its `id` from `POST /integration/repositories` or
`GET /integration/repositories`). One repository source per connection; a
second is refused with `409`.

```bash
curl -fsS -X POST "$SCF_API/knowledge/sources" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"repository_connection_id": "00000000-0000-0000-0000-00000000000a"}'
```

| Field | Required | Meaning |
| --- | --- | --- |
| `root` | one of these two | The checkout, relative to the workspace's directory |
| `repository_connection_id` | one of these two | An active repository connection in the caller's workspace (`404` otherwise) |
| `content` | no | With a `repository_connection_id`: `files` (the default) or `issues` |
| `name` | no | Defaults to the checkout's directory name, or the connection's name |
| `freshness_sla_minutes` | no | The source is reported `stale` after this long without a sync |

A body with both or neither of `root` and `repository_connection_id` is
refused with `422`. The response (`201`) is the source; keep its `id`.

#### Issues and pull requests

With `"content": "issues"` the source is the connected repository's issues, pull
requests and their comments. The web app offers it under **Add a source**,
**Issues and pull requests**. There is one per repository (`409` on a second), and
the repository must be on github.com (`422` otherwise).

A sync takes only the source's id, reads GitHub in the worker and always reads
everything. It uses the workspace's GitHub Issues integration for that repository
if there is one, and otherwise the workspace's GitHub App, which then needs the
**Issues: read** permission. An App created by `scf github create-app` before this
permission was added lacks it: add it in the App's settings on GitHub and accept it
for the installation.

If GitHub cannot be read, the run fails and says why, in the source's
`sync_status` and `sync_error`, on the knowledge page and in the source's sync run.
Nothing already indexed is changed. A search result that is an issue or pull request
carries its `url` on GitHub.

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
| `root` | the source's own | The checkout, relative to the workspace's directory; a source made with a `root` syncs it when the request names none |
| `base_ref`, `head_ref` | none | Incremental only: `base_ref` is required, `head_ref` defaults to the working tree |
| `prune` | `true` | A full sync removes chunks of files that are gone |

A sync with a `root` returns `202` and runs in the worker:

```json
{"status": "enqueued", "source_id": "00000000-0000-0000-0000-0000000000b1", "sync_run_id": "00000000-0000-0000-0000-0000000000c1"}
```

A request is refused with `422` when:

- the `root` is missing or not a directory (`root is missing or not a
  directory`), as the API container sees it;
- a full sync has neither `files` nor a `root` (the request's or the source's);
- an incremental sync has no `root` (the request's or the source's) or no
  `base_ref`.

A `root` that resolves outside the workspace's directory is refused with
`403`, also when it is the source's own and a link was put in its place since.

A source has one open sync run at a time. While a run is `pending` or
`running`, every other sync of that source is refused with `409`
(`sync run <id> of this source is pending`, or `running`), inline `files`
included. Wait for the run to end, then sync again.

### 3. `GET /knowledge/sources/{id}/sync`: follow it

```bash
curl -fsS "$SCF_API/knowledge/sources/00000000-0000-0000-0000-0000000000b1/sync" \
  -H "Authorization: Bearer $KEY"
```

It returns the source's latest enqueued run (`null` before the first one).
`status` moves from `pending` to `running` to `succeeded` or `failed`. While
it runs, `resources_seen` (files read and written) and the chunk counts grow
batch by batch. The skipped files are set when it ends.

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

`resources_skipped` is how many files the sync left out, and `files_skipped`
counts them per reason:

| Reason | The file |
| --- | --- |
| `too_large` | is over 1 MB |
| `unreadable` | could not be opened |
| `not_text` | is binary |
| `encoding` | is text that is neither UTF-8 nor UTF-16 |
| `nul` | is text that holds a NUL character |
| `excluded_dir` | sits under an excluded directory (see [What a sync reads](#what-a-sync-reads)) |
| `link` | is a link, to a file or a directory |
| `special` | is a special file, such as a FIFO |
| `no_file_reader` | is a PDF or Office file and the file reader did not answer; what search held of it stays |
| a sentence | is a PDF or Office file the reader refused, and says why, such as `it is locked with a password` |

`files_skipped_sample` lists up to 20 of them as `"<path> (<reason>)"`. For
example, a run that left out one large file and two binaries ends with:

```json
{
  "resources_skipped": 3,
  "files_skipped": {"not_text": 2, "too_large": 1},
  "files_skipped_sample": ["data/a.dat (not_text)", "data/b.dat (not_text)", "data/dump.sql (too_large)"]
}
```

Files left out by name are not counted: lock files, media types, files git
ignores, and files `knowledge_rules` leaves out.

A failed run carries the reason in `error`. A git failure reads `git failed:`
followed by git's first error line, with server paths replaced by `<path>`.
Other errors that may name a server path are reported by their type only. A
run that ends `succeeded` with `resources_seen: 0` read nothing: check the
worker's mount (see above).

### Syncing on a push

A source on a repository connection is synced by itself when the connection's
default branch is pushed. This needs no checkout: the worker fetches the
repository with the connection's own credentials, as it does for a run, so
`SCF_KNOWLEDGE_SYNC_ROOT` need not be set.

- **GitHub App**: pushes arrive at the App's webhook
  (`https://<domain>/api/integration/github/webhooks`), signed with `SCF_GITHUB_WEBHOOK_SECRET`.
  An App made with `scf-cli github create-app` subscribes to **Push** events, with
  its webhook off until you give it that URL and the secret; on another App,
  tick **Push** under **Permissions & events**.
- **GitLab, or GitHub without an App webhook**: pushes to the webhook of a
  GitLab or GitHub Issues connection count too, for that connection's
  workspace. SCF asks for push events when it registers a GitLab hook; on a
  hook made before, tick **Push events**.

The run starts a minute after the push, and the pushes that follow meanwhile
join it. If another sync of the source is running, it waits for that one. It
reads the files that changed since the source's `last_synced_commit`, so a
delivery that went missing is made up for by the next. It reads the whole
repository when that commit is not known, when it is gone from the repository,
or when `.scf/policy.yaml` changed. So the first push to a source that was
filled from a `root` that is only part of the repository indexes all of it.

`GET /knowledge/sources` and the knowledge page show `last_synced_commit`. It
is empty before the first sync, while a sync writes, after a sync that failed,
and after one of a checkout with uncommitted changes.

### 4. `DELETE /knowledge/sources/{id}`: remove the source

```bash
curl -fsS -X DELETE "$SCF_API/knowledge/sources/00000000-0000-0000-0000-0000000000b1" \
  -H "Authorization: Bearer $KEY"
```

This deletes the source, its chunks and its sync history. Any role that may
create a source may delete one, and the audit log records who did. The files
in the checkout are left alone.

It returns `202`: the worker deletes the chunks, and the source stays listed
until it is done. The call in step 3 shows the deletion's run, then `404` once
the source is gone. A deletion is refused with `409` while a sync is open, and
no sync starts while a deletion is. When the run ends `failed`, delete the
source again.

The knowledge page offers it to admins as **Delete** on the source's row.

## Web pages and feeds

A source can be a public web address instead: one page, an RSS or Atom feed, or
a [custom feed](../integrations/custom-feed.md) in JSON. It needs none of the
settings above. An admin adds one on the Knowledge page under **Add a web page
or feed**; through the API any role that may write can:

```bash
curl -fsS -X POST "$SCF_API/knowledge/sources" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"url": "https://docs.example.com/guide", "format": "page", "refresh_minutes": 1440}'
```

`format` is `page` (the default), `feed` or `json_feed`. The first sync starts
at once. An address that is already a source is refused with `409`, and one that
is not public with `422`.

- **A page is one document.** SCF reads the text of the page and leaves out its
  menus, scripts and forms. It follows no links, and a page that shows its text
  with a script cannot be read.
- **A feed has one document for each entry.** An entry that the feed no longer
  lists is kept. Where a feed has only summaries, SCF reads the linked pages, 50
  in one sync. While a page cannot be read, its last text is kept, or the summary
  if there is none, and every sync tries it again.
- **A page that starts to redirect to another site**, such as a login, keeps the
  text it had, and its sync fails with the reason.
- **Limits**: 1 MB for a page or an entry, before and after it is turned into
  text, 10 MB for a feed, 50 MB for all
  the pages of a custom feed together, 30 seconds and 5 redirects for each address. `robots.txt` is respected for the user agent `scf-knowledge`.
- **Every address is checked before it is read**, redirects included: one on a
  private or local network is refused.
- **Everyone in the workspace** can find what was read. Do not add a page whose
  address holds a secret key: the address of a page is shown with its passages.

## Issues of a GitLab or Jira board

The issues and comments of a [connected](../integrations/byok-and-boards.md)
GitLab or Jira board can be a source too. An admin adds it on the Knowledge page
under **Add a board's issues**, or with the connection's id:

```bash
curl -fsS -X POST "$SCF_API/knowledge/sources" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"pm_connection_id": "00000000-0000-0000-0000-0000000000c1", "refresh_minutes": 1440}'
```

- SCF reads with the key that the board was connected with, and only reads. The
  key needs to see the issues and their comments: `read_api` on GitLab, browse
  access to the project on Jira.
- **Everyone in the workspace can find what that key can see**, also a
  confidential issue, an internal note or a comment for one group. SCF does not
  copy the board's own permissions. Connect the board with a key that sees less
  if that is not what you want.
- A sync lists every issue, up to the 5,000 that changed last
  (`MCP_INDEX_MAX_RESOURCES`), and reads the comments of those that changed. An
  issue that a sync no longer finds is asked for by itself, and goes from the
  index when the board says that it is gone, that it moved to another project, or
  that the key can't see it any more. One sync asks for 500 at most, and the next
  syncs for the rest.
- **On a board with more issues than `MCP_INDEX_MAX_RESOURCES`, nothing is
  removed**: a sync can't tell a deleted issue from one it did not get to, so a
  deleted issue stays findable. Set it higher than the number of issues to have
  deleted ones removed.
- An issue whose comments can't be read does not stop the others. What was read
  of it before stays; a new one is kept without its comments. The next sync tries
  again. `files_skipped` counts these as `comments_not_found`, or as `too_large`
  above 25 MB in one answer or 50 pages of comments.
- A key that is refused or can't be read, or a connection that is switched off, is
  a failed sync: what was read stays.
- Only Jira Cloud is read. A GitLab of your own on a private network needs its
  host in `SCF_OUTBOUND_ALLOWLIST`.

## MCP connections that change

Search follows an MCP connection's current settings at once, before the next sync:

- When you take a namespace away from `allowed_namespaces`, its passages are no longer found.
  An empty list allows every namespace.
- When you stop indexing the connection (`index_strategy: query_through`), none of its
  passages are found.
- This holds for everyone and for every way to read them: search, `assemble_context`, opening
  a document, the chat, a search at a past date and reading for facts.
- Facts that were read before stay, with the words they were read from. A later sync
  withdraws those whose document is gone. Earlier chats and runs keep what they were given.
- Only an admin can change the settings of an indexed connection, also by registering it again.

## Shared drives and cloud storage

A Nextcloud or other WebDAV folder, an S3 bucket, a Notion workspace and a
Google Drive folder can be sources too: see
[Shared drives and cloud storage](../integrations/shared-drives.md).

## Refresh times

Every source that SCF can read by itself can be read again **hourly**,
**daily** or **weekly**, or only by hand, which is how a new repository source
starts. Whoever adds a page or a feed chooses its first one. Only an admin can change
it, or set it for another source, with **Read again** on the source's row, or:

```bash
curl -fsS -X PATCH "$SCF_API/knowledge/sources/00000000-0000-0000-0000-0000000000b1" \
  -H "Authorization: Bearer $KEY" -H "Content-Type: application/json" \
  -d '{"refresh_minutes": 1440}'
```

`refresh_minutes` is `60`, `1440`, `10080` or `null`.

- A repository source must have been synced once from a `root`. Later refreshes,
  and **Sync now**, read that same directory. SCF does not pull it: whatever
  updates the checkout stays yours.
- A connected MCP server that is synced keeps the interval of its freshness SLA,
  30 minutes without one.
- The worker looks for sources that are due every 5 minutes
  (`MCP_INDEX_POLL_SECONDS`). One source has one sync at a time.
- After a failed sync the wait doubles with each failure, up to a week. The row
  shows the reason and the next try. A sync that succeeds resets it.
- A source that suddenly lists nothing keeps its documents, and its sync fails
  with the reason.

## Time limit

A sync stops after `SCF_KNOWLEDGE_SYNC_TIME_LIMIT` seconds, 3600 by default. The
300 s limit most worker tasks have (`SCF_TASK_SOFT_TIME_LIMIT`, see
[reliability.md](reliability.md)) does not apply to it. Its run ends `failed`
with `time limit exceeded after N files`.

The chunks written so far are kept, and the next full sync skips the ones that
did not change. Raise the limit when a first sync of a large repository does
not finish in time.

A sync that does not stop within another 300 s is killed. Its run stays
`running` until the sweep below ends it.

## Stuck runs

A worker that is restarted or redeployed ends the syncs it runs: they fail with
`abandoned: the worker was stopped`, and can be started again straight away. The
next full sync skips the files already indexed.

A worker that crashes or is killed mid-sync leaves its run `pending` or
`running`. Until that run ends, every new sync of the source is refused with
`409`.

A sweep on the beat schedule ends such runs. Every 5 minutes it fails each
`pending` or `running` run whose progress has not moved for
`SCF_KNOWLEDGE_SYNC_STALE_SECONDS` (default 3600). Its error reads
`abandoned: no progress reported before the staleness timeout`. A sync of the
source is accepted again after that. A run that is still working but writes no
batch for that long is failed too, so raise the setting for very large trees.

## What a sync reads

A sync leaves out these directories at any depth:

```text
.git .hg .svn node_modules __pycache__ .venv venv .mypy_cache .pytest_cache
.ruff_cache .tox .idea .vscode dist build .next .turbo target bin obj generated
```

It also leaves out binary, media and archive files, lock files, `*.min.js`,
`*.g.cs`, `*.designer.cs`, files over 1 MB, and files that are not UTF-8 or
UTF-16 text. PDF and Office files are read too, up to 25 MB each (see
[PDF and Office files](#pdf-and-office-files)). In a git checkout it reads only the files git lists, so
everything git's ignore rules leave out stays out.

A sync never follows a link, to a file or a directory, and never opens a
special file such as a FIFO. Each one it meets is counted in `files_skipped`,
under `link` or `special`.

A repository can narrow the sync with a `knowledge_rules` block in
`.scf/policy.yaml` at the sync root. A policy file that does not parse fails
the run with `policy file is not valid`.

```yaml
knowledge_rules:
  index_paths: [src/**, docs/**]
  exclude_paths: [docs/archive/**]
```

- `index_paths`: when given, only files that match one of these globs are read.
- `exclude_paths`: files that match one of these globs are left out.

The next sync takes the files that these rules now leave out from the index, and
from what a [search at a past date](#searching-a-past-date) finds.

An `index_paths` glob that names an excluded directory as a path segment, such
as `generated/**`, brings that directory back. `.git`, `.hg` and `.svn` never
come back. A directory left out this way counts in `resources_skipped`: in a
git checkout as the files git lists under it, elsewhere as one entry.

## Searching and reading what was synced

`POST /knowledge/search`, the `knowledge_search` tool and the knowledge page can
narrow a search and show more than one page:

| In `scope` | In the tool | Meaning |
| --- | --- | --- |
| `source_types` | `kinds` | Only these kinds: `repo`, `mcp`, `document`, `url` |
| `source_ids` | `source` | Only these sources; the tool also takes a name or uri |
| `path_globs` | `path` | Only this path and what is under it, or a pattern: `*` is any text, `?` one character |
| `indexed_after`, `indexed_before` | the same | Only passages that entered the index, as new or changed text, from or until then |

The date is when SCF indexed the text, not the date of the commit or the issue.

Pass a response's `next_offset` as `offset` for the next page; it is `null` after the
last one. The pages hold the best 200 matches of each search method, so narrow a
search that has more. `GET /knowledge/document` and `knowledge_document` return a long
document in parts: pass `next_cursor` as `cursor` to read on. If the document was
indexed again with other text in between, the cursor is refused with `409`.

SCF's own guides are searched separately, on the **Help** page (`/help`), with
`GET /help/search` or with the `help_search` tool. They ship with the API image, so
this needs no internet connection.

## Workspace documents in runs

Some sources belong to the whole workspace and not to one repository: documents you add by
hand, web pages, feeds, shared drives, Jira boards and MCP servers. An agent run does not
get passages from them unless you allow it for its repository. It is off by default.

An administrator turns it on under **Settings > Repositories**, or with
`PATCH /integration/repositories/{id}` and `{"workspace_documents": true}`. The audit log
records each change. A file in the repository can't turn it on, because a change to that
repository could then do it.

What it does:

- Off: a run gets passages of its own repository only: its files and its issues.
- On: before each attempt SCF also searches the workspace documents. What fits the task goes
  into the agent's prompt, marked as untrusted data. It gives the agent no extra tools.
- A run on several repositories gets them only when all of those repositories allow it.
- Passages of an MCP server follow its connection's
  [current settings](#mcp-connections-that-change).
- `assemble_context` with an `agent_run_id` follows the setting of that run's repositories. A
  run without a repository gets none. It returns files and issues of the run's repositories
  only; a run without a repository can still get those of every repository.
- An agent that searches with its own token (`knowledge_search`) still searches every
  repository of the workspace: the token does not say which one the agent works on.
- An agent's own token can't search or open workspace documents. It gets them only through
  `assemble_context` with its run.
- SCF sends an external runner no retrieved passages, on or off.

Turn it on only if everyone who can read the repository may see those documents: what the
agent reads can end up in its code and its pull request. Turning it off counts from the next
attempt. The records of earlier runs keep what they were given.

Your own searches don't depend on this setting. Facts are not part of this setting: a run gets the accepted
facts about its repository with the words they were read from, also marked as untrusted.

## Reading documents for facts

SCF can read a source's documents with the configured model and add what they
state to the world model. Every source starts off. An admin switches one on
with the switch under **Facts** on the Knowledge page, or with
`PUT /knowledge/sources/{id}/reading` and `{"pages_per_day": 100}`; `0`
switches it off again. This sends the documents' text to the model provider
and costs tokens.

- **What is read**: Markdown and plain-text files, tracker issues, and MCP
  resources that are text. Code, commits and pull requests are not read, and
  neither is a document over 200,000 characters.
- **When**: the worker queues new and changed documents within a minute of a
  sync, or of switching the source on. Search works before they are read. An
  unchanged document is not read again, and of a changed one only the
  paragraphs that changed.
- **The daily limit** counts pages. A page is one model call over at most
  6,000 characters. A document that does not fit in what is left of the day
  waits until the next day (UTC). One with more pages than the whole limit
  fails, and says so. Every try counts.
- **Failures**: a reading that fails is tried again after 1, 5 and 25 minutes.
  After that the Knowledge page shows the document as failed, with the reason.
  Saving the limit again tries the failed and waiting documents once more.
- **Cost**: each reading records its model, tokens and cost. The Knowledge
  page shows a source's total, and `GET /world/documents` each document's.

**Handing in a document**: `POST /world/ingest` reads one document of up to
50,000 characters for facts, without a source. One page (6,000 characters) is
read in the request and answered with `200` and the counts. A longer one is
answered with `202` and a `document_id`, and read in the background within the
same limits on failures, but no daily limit. Follow it at
`GET /world/documents/{document_id}` until `status` is `done` or `failed`; a
failed one says why in `error`. Sending the same text again while it waits
returns the same `document_id`.

A document is data to the model: its text cannot call a tool. A reading adds
facts and suggestions, and withdraws a fact only as described below.

## Adding documents by hand

A document needs no source: a member adds one on the Knowledge page, and a
program does it with a person's key that has write access. A text, Markdown, CSV or
HTML document of up to 1 MB is taken, before and after an HTML page is turned into
text, and a PDF or Office file of up to 25 MB; secrets in it are masked before it is
kept.

| Call | What it does |
| --- | --- |
| `POST /knowledge/documents` | Adds `text` (`format`: `text`, `markdown` or `html`), with an optional `title` and `client_ref`. |
| `POST /knowledge/documents/file?name=note.md` | Adds the file sent as the request's body. |
| `POST /knowledge/documents/{id}/retry` | Reads a PDF or Office file again that could not be read, within 7 days. |
| `POST /knowledge/documents/{id}/statements` | Records up to 500 statements the document makes, each with its `quote`. One that fails the check says why; the rest are kept. |
| `GET /world/documents/{id}` | The document. `index_state` is `done` once search holds it. |

The same text is added once. Send your own `client_ref` to replace a document:
other text under the same one is a new version.

They all belong to the source "Added by hand". Its documents are read for facts
like any other source's, once an admin sets its limit (see
[Reading documents for facts](#reading-documents-for-facts)). An agent can't add
a document or a fact. Over MCP it can call `world_remember` with a sentence: SCF
makes suggestions from it that a person decides. That is off until an admin sets
how many model calls a day it may make, on the Knowledge page.

## PDF and Office files

A PDF, Word (`.docx`), PowerPoint (`.pptx`) or Excel (`.xlsx`) file becomes text when
a sync meets it or a person adds it. Search and the world model use that text, and a result says which page,
slide or cells it is from. Text in two columns is read one column after the other, a table stays a
table, and what repeats at the top or the bottom of each page is left out. The
file itself isn't kept: one that a person added is deleted once it is read, or
after 7 days.

- **PowerPoint**: each slide with its title, text, tables and speaker notes. Pictures and
  charts aren't read.
- **Excel**: the values last saved, not the formulas. Rows that follow each other are one
  table; an empty row starts the next.
- **Hidden** slides and sheets are left out, and the text says how many.
- **CSV** is read as one table without the reader, up to 1 MB.

| Limit | Value |
| --- | --- |
| One file | 25 MB |
| Pages of a PDF, slides or sheets | 500 |
| Filled cells in an Excel file | 200,000 |
| What an Office file unpacks to | 200 MB, 10,000 parts |
| Text in one file | 2,000,000 characters |
| Time to read one | 2 minutes |
| Memory to read one | 1 GB |
| Files waiting to be read in a workspace | 100 |

A file over a limit is refused, never cut short. When only some pages of a PDF have
no text, the last line of its text names them.

A sync asks for a refused file again only when the file changes. When the reader stops
three times on the same file, that file counts as one that can't be read; until then it
waits behind the others.

Not read either: files locked with a password, files with macros, `.doc`, `.ppt` and
`.xls` files, and scans, unless [an admin has switched those on](#scans-and-pictures).

These files can come from anyone, so they are opened only in the `file-reader`
service. Every Compose file and the Helm chart start it. It runs from the worker's
image, as a user without rights, on a read-only disk. It is given no secret, no
settings and no volume. Its network has only the API and the worker on it, and no
route to the internet; ports that your host publishes may still be reachable from
there. From it, the API answers on port 8000, where it asks for a key as it does
anywhere, and with Compose on port 9100, which gives its
[metrics](observability.md) without one. Each file is read in a process of its own
that ends with it.

On Kubernetes that isolation is a NetworkPolicy, so it needs a network plugin that
enforces those. To do without the reader, set `SCF_FILE_READER_URL` to an empty
value (Compose) or `fileReader.enabled: false` (Helm). Adding a PDF or Office file,
or importing a vocabulary from a file of your own, then answers `503`, and a sync
counts such files as `no_file_reader`. Once the reader is on, the next sync after
a push reads the whole repository, those files too.

A file that the reader refused is not asked for again until it changes. One of a
repository that took too long is also tried again by a full sync that a person
starts.

## Scans and pictures

SCF can also read the words in a scanned PDF page and in a PNG, JPEG or TIFF picture,
in English and Simplified Chinese. That happens on your own server, with Tesseract,
and nothing is sent anywhere. It is off until you do both of these:

1. **Give the file reader Tesseract.** It is not in the worker's image. With Compose:

   ```bash
   docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.scans.yml \
     up -d --build file-reader
   ```

   For Kubernetes, build `deploy/docker/file-reader.Dockerfile` with `--target scans`
   and `--build-arg WORKER_IMAGE=<your worker image>`, push it, and name it in
   `fileReader.image`. Build it again with every upgrade.
2. **Switch it on for a source.** An admin turns on **Read scans and pictures** on the
   Knowledge page, below the switch that has the source read for facts. The source
   "Added by hand" is there once it has its first document.

- **Each page counts as one page of the source's daily limit**, the same limit that
  reading for facts uses. A file with more pages than are left waits: an added one is
  tried again every hour, and one in a repository at the next sync. A file with more
  pages than the whole limit is not read.
- **Every picture counts**, also a logo. In a repository with many of them, set
  `index_paths` to the folders you want read. One that is under 100 dots wide or
  high is refused without counting.
- **`[?]` follows a word that may be read wrong**, one that Tesseract gives less than 60
  out of 100. What such a passage states is never recorded as a fact: it becomes
  a suggestion, for a person to compare with the original.
- **Switched off again**, the next sync removes the text of a repository's scans and
  pictures from search. Documents added by hand keep theirs.
- **Limits**: 200 scanned pages in a file and 40 million dots in a picture, besides those
  of [PDF and Office files](#pdf-and-office-files). A page takes about a second or
  more.
- Pictures inside a Word, PowerPoint or Excel file, and handwriting, are not read.

## Recordings

SCF can write out what is said in a WAV, MP3, M4A, OGG or FLAC file that a person adds:
the words, when they were said, and by which speaker. A search result opens at its
time. That happens on your own server and nothing is sent anywhere. It is off until you
do these three things:

1. **Download the speech models**, about 700 MB and twice that once unpacked, into one folder. SCF never
   does this itself, and they are in none of its images:

   ```bash
   mkdir -p /srv/speech-models && cd /srv/speech-models
   from=https://github.com/k2-fsa/sherpa-onnx/releases/download
   curl -fLO $from/asr-models/sherpa-onnx-whisper-small.tar.bz2
   curl -fLO $from/speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2
   curl -fLO $from/speaker-recongition-models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx
   sha256sum -c <<'SUMS'
   486a46afbb7ba798507190ffe02fea2dd726049af212e774537efac6afb210a6  sherpa-onnx-whisper-small.tar.bz2
   24615ee884c897d9d2ba09bb4d30da6bb1b15e685065962db5b02e76e4996488  sherpa-onnx-pyannote-segmentation-3-0.tar.bz2
   53cab20ba8f2eb2f6e2d89ecc18e88ef3222169b61b4419cbc13666744a4574b  3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx
   SUMS
   for file in *.tar.bz2; do tar xjf "$file" && rm "$file"; done
   ```

   | Model | What it does | Made by | Licence |
   | --- | --- | --- | --- |
   | Whisper small | writes the words | [OpenAI](https://huggingface.co/openai/whisper-small) | Apache-2.0, says its model card. **The converted download has no licence file of its own.** |
   | pyannote segmentation 3.0 | finds where a speaker starts and stops | [pyannote](https://huggingface.co/pyannote/segmentation-3.0) | MIT, in the download |
   | 3D-Speaker CAM++ | tells the voices apart | [3D-Speaker](https://modelscope.cn/models/iic/speech_campplus_sv_zh_en_16k-common_advanced) | Apache-2.0, says its model page; the download is a single file without a licence |

   The [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx/releases) project converted all three
   and publishes the downloads.
2. **Give the file reader what it needs.** With Compose, where `SCF_SPEECH_MODELS` is
   that folder, which the reader gets read-only:

   ```bash
   SCF_SPEECH_MODELS=/srv/speech-models docker compose -f deploy/docker-compose.yml \
     -f deploy/docker-compose.recordings.yml up -d --build file-reader
   ```

   For Kubernetes, build `deploy/docker/file-reader.Dockerfile` with
   `--target recordings`, name it in `fileReader.image`, and put the models in a volume
   claim named in `fileReader.speechModels.existingClaim`. Set `fileReader.tmpSize` to
   `512Mi` and `fileReader.resources.limits.memory` to `5Gi`. This image reads scans too. It
   adds `ffmpeg`, which Debian builds under the GPL and SCF runs as a separate program, and
   `sherpa-onnx` (Apache-2.0).
3. **Switch it on.** An admin turns on **Write out recordings** at the source "Added by
   hand" on the Knowledge page. That source is there once it has its first document.

- **Ten minutes count as one page** of that source's daily limit. A recording that needs
  more than is left today waits and is tried again every hour. One that needs more than
  the whole limit is not read.
- **Limits**: 100 MB and 2 hours for a recording, and 10 waiting in a workspace. They are
  read one at a time, which keeps one worker process busy for as long as it takes, 4
  hours at most.
- **Speakers are "Speaker 1" and "Speaker 2"**, in the order they speak, until a person
  names them on the document's page. A name counts for that recording only. SCF keeps
  nothing of a voice, so it recognises nobody in another recording.
- **`[?]` follows a word that may be wrong.** Whisper doesn't say how sure it is, so SCF
  has it listen twice, the second time to a softer copy, and marks the words that
  differ. What such a passage states becomes a suggestion, never a fact.
  **It does not find every mistake**: a word that is heard wrong both times has no mark, so
  what a poor recording states can become a wrong fact.
- SCF keeps the text and not the recording, so a result opens the text at its time and
  plays nothing.
- Recordings in a repository, video and live recording are not read.

## Versions of a document

A changed document keeps its earlier versions. A quote under a fact opens the
version it was read from, scrolled to the quote. That page lists the other
versions and the facts read from the document.

After a changed document is read, a fact is withdrawn with the reason
`unstated` when all of these hold:

- None of its quotes is in the newest version that was read of any document,
  ignoring spacing. The model is not asked, so a fact it fails to repeat stays.
- It comes from documents alone: nobody entered, corrected or accepted it.
- It has no end. A fact that a later value ended is history.

A reading that fails withdraws nothing.

**How many versions are kept**: the text of the newest 5 by default. An admin
sets 1 to 50 for a source on the Knowledge page, or with `versions_kept` in
`PUT /knowledge/sources/{id}/reading`. An older version keeps its text while a
fact still quotes it.

**Deleting a document**: anyone with write access who is signed in on the web
can delete one, on its page or under **Documents** on the Knowledge page. It
leaves search, the facts that only it states are withdrawn with the reason
`source_deleted`, and later syncs leave it out. **Undo** brings all of it back
for 30 days; its passages are found by meaning again after the next sync. Then
its text is deleted. To leave no trace of a fact's words, use
[Removing a fact for good](#removing-a-fact-for-good).

**A document gone from its source** is treated the same way once a sync has
removed it from the index, and it returns by itself when the source has it
again. A sync that fails, stops half-way or reads nothing never counts, and
neither does a file that is there but could not be read.

## Searching a past date

**On a past date** beside the search box finds what the documents said at the
end of that day. The API and the agent tools take the moment as `at`:
`POST /knowledge/search`, `GET /knowledge/document`, `POST /context/assemble`,
`knowledge_search`, `knowledge_document` and `assemble_context`. A brief for a
past moment has the facts, passages and instruction files of that moment; its
specs are today's.

- The date is when **SCF** had the text. A document written in March and first
  synced in June is found from June on.
- **What is kept**: passages of documents, tracker items, pages and MCP
  resources that changed or went. Code and commits are not, for git has them: a
  past search finds only the code that did not change since.
- **Where history begins**: at the upgrade that added this, or when the source
  was added. For an earlier date a source gives nothing, and the answer names it
  in `history_starts`.
- **How long**: 365 days. An admin changes it under the search box, or with
  `PUT /knowledge/settings/history` and `{"days": 90}`. What is older is deleted
  the next night, about 8 KB for each passage that is searched by meaning.
- Deleting a source deletes its past too. Leaving out a path with
  `knowledge_rules` deletes the past of that path at the next sync. A document
  that a person deleted is found at earlier dates for 30 days, as long as it can
  be brought back.
- A passage that SCF would mask today, because it holds a removed quote or what
  looks like a credential, is not kept when it leaves the index.
- A passage that was replaced before it got its vector is found by its words
  only.

## Letting SCF accept easy suggestions

**This is off, and nothing in SCF switches it on.** Until an admin does, a person
decides on every suggestion.

**World model > Links** shows how often people decided the same way as SCF, per kind
of suggestion. An admin who is signed in on the web can let SCF accept **facts** or
**links** by itself there, one kind at a time, once the numbers are good enough: with
95% certainty, people agree at least 95% of the time, over at least 50 decisions. In
practice that takes 73 agreements in a row. Below that, the switch is refused and the
answer gives the numbers. Look at the report, and at the reasons behind any
disagreement, before you switch a kind on.

When a kind is on:

- SCF accepts only what its own opinion and its checks both call right. It never
  rejects anything.
- One in ten of those still waits for a person, without saying what SCF thinks. Those
  decisions keep the numbers honest: SCF's own decisions never count.
- A person always decides on merges, vocabulary changes, withdrawals and how a
  database is read, and on anything that would replace or contradict a fact, that
  repeats a known fact, or that is masked or hard to read.
- **Accepted by SCF itself** on the same page lists what it accepted, each with a
  button to take it back.

SCF switches the kind off again when people take back two of its decisions within seven
days, or when they no longer agree often enough. An admin's inbox then says why. It stays off
until an admin switches it on again.

## Removing a fact for good

Withdrawing a fact keeps it readable at a past moment. When its words have to
go, such as a person's data or a customer's after the agreement ends, an admin
signed in on the web opens the thing on the Knowledge graph page and chooses
**Remove for good** beside the fact. An API key, an agent and a member can't.

The dialog lists what goes: the fact, its earlier and later versions, copies,
facts worked out from it, their quotes, and the suggestions, stored documents
and search passages that hold a quote. Other facts with the same value are
listed unticked. The words are then blanked, in one transaction, and can't be
brought back. What stays is which fact it was, who removed it, when, and the
kind of reason. A read at a past moment says "Removed".

Reading the same document again brings back neither the fact nor the passage,
and a person who states the fact again is refused (`409`). A rewritten passage
is found by its words at once, and by its meaning after the source's next sync.
A search at a date before the removal finds neither the words nor the rest of
the passages that held them.

It does not reach:

- **Older backups.** They still hold the words. Restoring one brings them back,
  and the removal has to be repeated.
- **The original document.** Whoever owns it has to change it.
- **A file that waits to be read**, or could not be. It is kept for 7 days at most, and is
  not opened to look for the words. They are taken out of its text once it is read.
- **Records of past agent work** that used the fact: run transcripts, pull
  requests and logs, and what the model provider keeps under its own terms.
- **Audit entries from before this release**, which hold up to 200 characters
  of a fact. They are chained and can't change. Later ones hold ids only.
- **The same information in other words**, which is not recognised.

What was removed is recognised by hashes made with the instance secret. After
that secret changes, reading a document that still holds the words brings them
back, and they have to be removed again.

## Credentials in indexed text

Before a file's text is chunked and stored, a sync masks credentials in it
with `[redacted]`: private-key blocks, bearer tokens, JWTs, cloud and provider
tokens, the values of secret-named assignments (`password: "..."`,
`clientSecret = "..."`, `signingKey: "..."`, `API_TOKEN=...`), `;`-separated
connection-string fields (`AccountKey=...;`, `Pwd=...;`), a `sig=` URL
parameter, the path of a chat webhook URL, and the `user:password@` part of a
URL. The value of such a name is also masked as XML text or the `value` next to
a `name` or `key`, on the line after it, as a `||` or `??` fallback, and after a
command-line flag (`--password ...`). A key name stays, so code that names a
secret is still found by search.

Chunks already in the index keep the text they were stored with. After an
upgrade that masks more shapes, run a full sync (`"mode": "full"`) of each
source to rewrite them; an incremental sync rewrites only the files it re-reads.
