# Daily Slack digest

Once a day, after a local time a workspace admin sets, SCF posts a digest of the
last 24 hours to one Slack channel, so a team that does not open SCF every day
still sees what the factory did and what waits on them. It uses the Slack bot SCF
already posts with (`SCF_SLACK_TOKEN`), so the bot must be a member of the
channel. The worker posts the digest, so the worker needs that variable as well
as the API.

## Turn it on

```bash
curl -X PUT https://<host>/api/integration/slack/digest \
  -H "Authorization: Bearer <admin key>" -H "Content-Type: application/json" \
  -d '{"enabled": true, "channel": "#factory", "local_time": "09:00", "timezone": "Europe/Amsterdam"}'
```

- `PUT /integration/slack/digest` needs the workspace admin role and records an
  `integration.slack_digest.updated` audit entry. `channel` is a channel name or
  id, `local_time` is `HH:MM` on a 24-hour clock and `timezone` an IANA name.
- `GET /integration/slack/digest` returns the setting to any member of the
  workspace, or `404` before one is set. Send `"enabled": false` to stop it.

## What it contains

Each section appears only when it has something in it; a day with nothing in any
section posts one line that says so.

- **Merged**: changes that landed, linked to their pull requests.
- **Pull requests opened and still open**, linked.
- **Runs failed or parked**, with the run's recorded reason.
- **Approvals waiting**, oldest first, with how long each has waited.
- **Waiting on a person**: how many of the inbox's other items wait, by reason.
  A failed run counts only on the day it failed. Open spec questions are in the
  inbox alone.
- **Spend** of the runs that settled in the window, with usage that has no price
  counted separately instead of being left out.

Items are named by their board task's title, or by the run or pull request number
when there is no task. Titles and reasons pass through SCF's secret redactor.
Issue and pull request bodies are never read, and every query is scoped to the
workspace the digest is for.

## When it posts

The beat job `slack.post_daily_digests` checks every five minutes
(`SCF_SLACK_DIGEST_INTERVAL_SECONDS`). After a workspace's local time has
passed, the first check claims that local day in the database
(`slack_digest_delivery`, unique per workspace and day) and posts. A second beat
process or a restarted worker finds the day claimed and posts nothing, so the
digest posts at most once per workspace and day.

A Slack failure is retried inside the notifier under its usual rules
(`SCF_SLACK_MAX_RETRIES`, honouring `Retry-After`). If it still fails, the day
is recorded as `failed` with the error and tried again on the next check that
day. A worker that stops in the middle of posting leaves the day claimed and it
is not posted again: the digest can be missed, but never posted twice.

## Pages

Everything a run needs a person for has one reason, which the inbox groups by
(`ExceptionReason` in `packages/contracts/scf_contracts/exception_reasons.py`).
Six of them cannot wait for the inbox or the digest, and are posted to a Slack
channel within about a minute:

| Reason | When |
| --- | --- |
| `security_finding` | a run used up its retries with the secret scan, the dependency check or the static analysis still failing, or the audit log's hash chain is broken |
| `canary_restore_failed` | a canary was aborted and the previous version was not restored |
| `kill_switch` | an admin stopped the factory |
| `fuse_tripped` | a repository lost its autonomy |
| `benchmark_regression` | a scheduled benchmark fell more than its margin below its baseline |
| `task_failed` | a background task failed with no retry left; once a day for each kind of task |

Nothing is posted until a workspace admin turns it on:

```bash
curl -X PUT https://<host>/api/integration/slack/paging \
  -H "Authorization: Bearer <admin key>" -H "Content-Type: application/json" \
  -d '{"enabled": true, "channel": "#oncall"}'
```

- `PUT /integration/slack/paging` needs the workspace admin role and records an
  `integration.slack_paging.updated` audit entry. `GET` returns the setting to
  any member, or `404` before one is set.
- The message names the reason, the workspace and the time, and nothing of a
  repository or a run. What it is about is in the inbox, for a week.
- The same thing pages once. A post Slack refuses is tried again every five
  minutes for an hour, so a page can arrive twice, and one raised while paging
  was off is not sent when it is turned on.
