# SCF as an ACP agent

`scf-cli acp` makes SCF an agent for any client of the
[Agent Client Protocol](https://agentclientprotocol.com) (ACP), such as an editor or the tervin
desktop terminal. The client starts the command and talks to it over standard input and output. A
prompt starts one run on your SCF server. The run's events appear in the session as they happen, and
an approval that SCF holds for you is asked in the client and recorded in SCF.

The run executes on the SCF server, not on your machine. The shim only starts it, shows it and
passes on your answers.

**Pinned version:** ACP protocol version **1**. A client that offers another version is answered
with 1 and decides for itself whether to go on.

## Set it up

1. Create a personal token that starts runs and, if you want to decide approvals from the client, a
   second one that decides ([how](../self-hosting/security.md#personal-access-tokens-for-desktop-clients-and-the-cli)).
   No SCF token can do both.
2. Export them in the environment the client starts agents from.
3. In the client, add an agent with this command:

   ```bash
   scf-cli acp --decide-token-env SCF_DECIDE_TOKEN
   ```

| Setting | Meaning |
|---|---|
| `SCF_URL`, or `--url` | The server's API address, for example `https://scf.example.com/api` |
| `SCF_TOKEN`, or the variable named by `--token-env` | The token that starts and follows runs (`start_runs`) |
| The variable named by `--decide-token-env` | The token that decides approvals (`decide`). Without it, the first token is used, and an approval is only announced unless that token may decide |
| `--repo owner/name` | The connected repository every run of this agent works on. Without it a run has no repository and no tools |
| `--task-id` | The board task every run belongs to. A run that a workflow governs needs one |

With `--repo` the server applies what it applies to any run that changes a repository: the repository must be
connected to your workspace, your token must allow starting runs, a spent spend cap refuses the run, and the
repository's policy decides each tool call. The single-user profile refuses such a run. Where a workflow governs
it, the session says so and shows the run's events once its agent starts. Decide the workflow's own approvals,
such as the spec and the plan, in SCF. If the workflow ends before an agent starts, because it was cancelled, its
plan was rejected or it failed, the turn ends and says how. A rejected spec does not end it: SCF opens the spec
approval again, and the turn goes on until you cancel it.

A token is never accepted as an argument and never printed. With no server or no token the command
exits with code 2 and says on standard error which variable is missing. Standard output carries
protocol messages only.

Both tokens are in the environment of one process. A program that can read that environment can start
a run and approve its gates as you, so leave out the deciding token where you do not need it.

## How the protocol maps to SCF

| ACP | SCF |
|---|---|
| `initialize` | Answers version 1 with no optional capabilities |
| `session/new` | Opens a session. The working directory and MCP servers the client names are not used |
| `session/prompt` | `POST /agent/runs` with the prompt's text and resource links as the objective, and the command's repository and task. The answer comes when the run ends |
| `session/update` | One update per run event, in order. Agent text and other events are message chunks; a requested tool is a `tool_call`; the policy decision and the outcome are `tool_call_update`s |
| `session/request_permission` | One question per pending approval of this run that your token may decide |
| `session/cancel` | Ends the turn with `cancelled`. The run continues on the server |

Each update carries `_meta.scf` with the event's `type`, `seq`, `enforcement` (`gated` or
`observed`), `observed_by`, and the `run_id`. An event that an external runner reported names that
runner in `observed_by`, is never `gated`, and says in `gated_by` who gated the action (ADR-0022).

A run that succeeds ends the turn with `end_turn`. ACP has no stop reason for a failed run, so any
other outcome ends it with `refusal`, and `_meta.scf.status` in the answer says which.

One session follows one run at a time. A second prompt while the run is active is refused. If the
connection to SCF drops, the shim reconnects and continues after the last event it showed.

## What the client is asked, and what it is not

- **Asked:** an approval that exists in SCF, is pending, belongs to this session's run, and that you
  may decide. Your answer is posted as that approval's decision. If it was already decided, the
  recorded decision stands and the client is told.
- **Announced only:** a pending approval of this run that someone else must decide.
- **Never asked:** a tool call. SCF's policy has decided it by the time it is shown. A call that
  needed approval is recorded as denied and the run goes on without it, so it appears as failed.
