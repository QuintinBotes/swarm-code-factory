# A2A: agents that delegate work to SCF

SCF serves one [A2A](https://github.com/a2aproject/A2A) interface, so another agent platform can
discover SCF, start a governed run and follow it. An A2A task **is** a governed workflow run: the
same gates, caps, pauses and evidence apply, and people approve the gates in SCF.

| Pin | Value |
|---|---|
| Specification | release [v1.0.1](https://github.com/a2aproject/A2A/releases/tag/v1.0.1) (2026-05-28), the latest release when checked on 2026-12-22 |
| Protocol version in cards and requests | `1.0` (`A2A_VERSION` in `apps/api/scf_api/a2a/card.py`); the specification keeps patch numbers out of both |
| Binding | JSON-RPC 2.0, at `POST {SCF_PUBLIC_URL}/a2a` |
| Card | `GET /.well-known/agent-card.json` at the domain root, without credentials |

The card says the same to everyone. It names the public address, what SCF does and how to
authenticate, and holds no workspace data. The Caddy, nginx and Helm edges in `deploy/` send its
path to the API; another proxy must do the same.

## The card's signature

The card carries one signature when the installation has an attestation key that outlives a restart:
`SCF_ATTEST_SIGNING_KEY`, or the stored key SCF makes for its first attestation
([the trust layer](../trust-layer.md#attested-changesets)). It follows section 8.4 of the
specification (v1.0.1, read again on 2026-12-22): the card without `signatures` and without default
values, as RFC 8785 canonical JSON, in a JWS signed with Ed25519 (`alg` `EdDSA`). `kid` is the
attestation `keyid`, and `jku` is the key set's address.

`GET {SCF_PUBLIC_URL}/a2a/jwks.json` serves the public key as a JWK Set, without credentials.

To verify a card with any JWS library:

1. Take `signatures[0]` out of the card.
2. Write the rest as RFC 8785 JSON. SCF's card holds no default values, so there are none to remove.
   It holds no floating-point numbers and only ASCII field names, so compact JSON with sorted keys
   and unescaped UTF-8 is the same bytes.
3. Verify the compact JWS `protected + "." + base64url(those bytes) + "." + signature` with the key
   whose `kid` the protected header names, allowing only `EdDSA`.

```python
import base64, json, jwt, urllib.request


def get(url):
    return json.load(urllib.request.urlopen(url))


card = get("https://scf.example.com/.well-known/agent-card.json")
keys = jwt.PyJWKSet.from_dict(get("https://scf.example.com/api/a2a/jwks.json"))
[signature] = card.pop("signatures")
body = json.dumps(card, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
payload = base64.urlsafe_b64encode(body).rstrip(b"=").decode()
token = f"{signature['protected']}.{payload}.{signature['signature']}"
key = keys[jwt.get_unverified_header(token)["kid"]]
jwt.PyJWS().decode(token, key.key, algorithms=["EdDSA"])  # raises when it does not verify
```

Use the key set's address you were given for the installation, not one a card names: a forged card
names its own. A key fetched from the same host as the card proves only that they belong together,
so keep the `kid` you first trusted and compare it.

**An unsigned card** has no `signatures` field, and the key set is empty. It means the installation
has no such key yet, its key cannot be read (also while its database is down), or it is a development one whose key changes at each
restart. It says nothing against the card, but there is nothing to check: trust it as far as the
HTTPS connection it came over. SCF never signs with a temporary key, and a request for the card
never makes one. Signed cards and their key set may be cached for an hour, so after a key change
fetch both again. Without a key both are cached for a minute.

## Operations

The specification requires a server to implement `SendMessage`, `GetTask`, `ListTasks` and
`CancelTask` (sections 3.1 and 9.4). SCF implements those four.

| Operation | What SCF does | Permission |
|---|---|---|
| `SendMessage` | Creates a board task for the message and starts its governed run | run agents |
| `GetTask` | Reads the run | read |
| `ListTasks` | The workspace's workflow runs, last updated first | read |
| `CancelTask` | The workflow's cancel transition, as `POST /workflow/runs/{id}/transition` | write |
| `SendStreamingMessage`, `SubscribeToTask`, `GetExtendedAgentCard` | Refused, `-32004` | |
| The four `…TaskPushNotificationConfig(s)` operations | Refused, `-32003` | |

Send an SCF API key as `Authorization: Bearer <key>` and the header `A2A-Version: 1.0`. A request
with no version means 0.3 by the specification, which SCF does not speak, so it is refused
(`-32009`). A task of another workspace reads as not found.

## Send a message

```bash
curl -s https://scf.example.com/api/a2a \
  -H "Authorization: Bearer $SCF_API_KEY" -H "A2A-Version: 1.0" \
  -H "Content-Type: application/json" -d '{
  "jsonrpc": "2.0", "id": 1, "method": "SendMessage",
  "params": {
    "message": {
      "messageId": "7f0c1c0e", "role": "ROLE_USER",
      "parts": [
        {"text": "Label every widget\n\n## Acceptance criteria\n- every widget has a label"},
        {"data": {"repository": "acme/widgets"}}
      ]
    },
    "configuration": {"returnImmediately": true}
  }
}'
```

- **`returnImmediately` must be `true`.** By default A2A holds the request until the task ends or
  needs input. A governed run takes minutes to days and waits for people, so SCF refuses a waiting
  send with `-32004` and starts nothing. Poll `GetTask` instead.
- **The text** describes the change, in at most 20,000 characters. Its first line is the board
  task's title, and items under `## Acceptance criteria` become its criteria.
- **The repository** is named by one data part, `{"repository": "owner/name"}`, and must be
  connected to the workspace. Without it, SCF uses the workspace's repository when it has exactly
  one, and otherwise refuses the message.
- **The project** is the workspace's default one, as for a task made without naming a project.
- **`contextId`** is kept when you send one of up to 128 characters. Otherwise the task's context
  is its board task's id.
- Files and URLs are refused (`-32005`). A message that names a `taskId` is refused (`-32004`): a
  run is not continued by a message.
- SCF does not detect a repeated `messageId`. To retry safely, send an `Idempotency-Key` header, as
  on every other SCF write.
- A paused factory, a spent spend cap or any other refusal answers `-32000` with the reason, and
  leaves no board task.
- Governed runs need the durable engine (`WORKFLOW_ENGINE_BACKEND=temporal`, the Compose default).
  Without it a send is refused with `-32004`.

The text is untrusted ([ADR-0014](../architecture/adr/0014-untrusted-content-cannot-drive-privileged-tools.md)).
The agent reads it as data, in a block labelled `a2a`, and it cannot choose a model, a permission
or a path. Each `SendMessage` writes one audit event, `a2a.message_sent`, with the caller, the
workspace, the outcome and a SHA-256 of the message, never its text.

## Task states

| Run status | Task state |
|---|---|
| `pending` | `TASK_STATE_SUBMITTED` |
| `running`, including while it waits at an approval gate | `TASK_STATE_WORKING` |
| `escalated`: a person must act in SCF | `TASK_STATE_INPUT_REQUIRED` |
| `succeeded` | `TASK_STATE_COMPLETED` |
| `failed` | `TASK_STATE_FAILED` |
| `cancelled` | `TASK_STATE_CANCELED` |

`metadata.state` is the workflow state, such as `spec_review`, so a client can tell a run that is
waiting for approval from one that is building. The input an escalated run needs is given by a
person in SCF, not by a message.

`CancelTask` returns the run as it is when the cancellation has been requested. The workflow
applies it a moment later, so the answer can still say `TASK_STATE_WORKING`; read the task again.

SCF keeps no message history and attaches no artifacts, so tasks carry neither.

## Compatibility kit

Run on 2026-12-22 with [`a2aproject/a2a-tck`](https://github.com/a2aproject/a2a-tck) at commit
`5e6f37c`, `./run_tck.py --sut-host http://127.0.0.1:9971 --level must`:

| MUST requirements | Passed | Failed | Skipped | Manual | Not tested |
|---|---|---|---|---|---|
| 115 | 31 | 6 | 45 | 7 | 26 |

**SCF does not pass the kit.** All six failures have one cause: the kit sends messages that wait,
and SCF refuses those on purpose (`CORE-SEND-001`, `CORE-EXECUTION-MODE-001`, `CORE-MULTI-001a`,
`CORE-MULTI-002a`, `CORE-MULTI-003`, `JSONRPC-FMT-001`). `CORE-EXECUTION-MODE-001` is a MUST of
section 3.2.2 that SCF does not meet. The kit's checks that first need a task from such a message
were skipped for the same reason, so the kit has not exercised them; the rest of the skips are for
bindings and capabilities the card does not declare.

How SCF was run: this branch's API under uvicorn with its real API-key authentication, an SQLite
database with one workspace and one repository, and a stand-in for the Temporal client, so runs
were recorded and never progressed. The kit sends no credentials, so a wrapper added a member's
API key to each request. Caddy and Postgres were not in the path.

SCF's own tests are `apps/api/tests/test_a2a_card.py` and `apps/api/tests/test_a2a_interface.py`.
