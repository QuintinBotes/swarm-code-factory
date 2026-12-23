# Runbook — Live BYOK model provider (HARD-02)

The agent runtime (`scf_agent.AgentRunner`) runs its plan→act→observe loop
against a **provider-agnostic BYOK model client**. Two real adapters ship behind
the frozen `scf_contracts.ModelClient` seam:

- `AnthropicModelClient` — official `anthropic` SDK (reference/default provider,
  default model `claude-opus-4-8`, adaptive thinking + `output_config.effort`,
  streaming with `get_final_message()`).
- `OpenAIModelClient` — official `openai` SDK (operator picks `SCF_MODEL_NAME`).

The provider SDKs are an **optional extra** (`scf-agent[providers]`) imported
lazily inside the adapters, so the default hermetic suite needs neither installed
and runs network-free. This runbook covers turning the live path on.

---

## 1. When it activates

`SCF_MODEL_PROVIDER` is the master switch. With it **unset**, the worker keeps
the offline deterministic `ScriptedModelClient` — the agent still runs end-to-end
(degraded, no network). Set it (plus a BYOK key) and the worker resolves a real
client per run:

```
build_agent_runner()               # apps/worker/scf_worker/agent_runner.py
  1. injected model_client?  -> use it
  2. ModelClientConfig.from_env() -> real AnthropicModelClient / OpenAIModelClient
  3. otherwise                -> ScriptedModelClient (offline)
```

If the provider SDK extra is missing while creds are present, the build raises
`ModelClientUnavailable` and the worker degrades to the scripted client rather
than crashing.

The API-side, vault-backed path is
`scf_api.auth.service.AuthService.resolve_model_client(workspace_id, secret_id=…)`:
it reads the BYOK key from the per-workspace vault (`APIKeyKind.MODEL_PROVIDER`),
merges the `SCF_MODEL_*` provider/limits from env, and returns a client. The
key is read per call, handed straight to the SDK client, and never held in a
module global, logged, or written to a trace/audit row.

---

## 2. Configure credentials (never commit values)

Copy the template and fill in a real key. `.env.integration` is gitignored.

```bash
cp .env.integration.example .env.integration
# edit .env.integration:
#   SCF_MODEL_PROVIDER=anthropic
#   ANTHROPIC_API_KEY=sk-ant-…            (or OPENAI_API_KEY + SCF_MODEL_NAME for openai)
#   SCF_MODEL_MAX_TOKENS=1024           (keep the live smoke run cheap)
```

Env vars (names only — values live in the gitignored `.env.integration` or the
per-workspace vault):

| Var | Meaning |
|---|---|
| `SCF_MODEL_PROVIDER` | `anthropic` \| `openai` (master switch) |
| `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` | provider BYOK key (or `SCF_MODEL_API_KEY`) |
| `SCF_MODEL_NAME` | model id (anthropic default `claude-opus-4-8`; required for openai) |
| `SCF_MODEL_EFFORT` | `low\|medium\|high\|xhigh\|max` (anthropic) |
| `SCF_MODEL_MAX_TOKENS` | per-response cap (default 16000) |
| `SCF_MODEL_TIMEOUT_S` | SDK request timeout (default 600), [less in a worker task](../self-hosting/reliability.md#agent-run-time-limit) |
| `SCF_MODEL_MAX_RETRIES` | SDK auto-retries on 429/5xx (default 2) in the API's own calls. A run waits as below instead; `0` turns that off too |
| `SCF_MODEL_FALLBACKS` | the model that takes over per role, such as `builder=gpt-6.1-sol,reviewer=claude-opus-5-5` (unset: none) |
| `SCF_MODEL_BASE_URL` | optional gateway/proxy base URL |
| `SCF_MODEL_PROMPT_CACHE` | anthropic system-prompt caching (default true) |

### A busy provider, and a second one (#944)

On a rate limit, a 5xx or a lost connection a run waits and asks again: as long as
`Retry-After` says, else 1 s, 2 s, 4 s and so on up to a minute. One call waits at most
5 minutes in all, and never so long that the run's own time limit would pass. After that,
or after 30 s when a fallback is configured, or at once when the account has no credit
left, the role's model in `SCF_MODEL_FALLBACKS` takes over for the rest of the run.

- The roles are `builder`, `reviewer` (which also audits proofs and drafts held-out
  scenarios) and `adversary`. A model's name gives its provider, whose own key
  (`ANTHROPIC_API_KEY` or `OPENAI_API_KEY`) must be set. A model behind a gateway cannot
  be a fallback, unless it is the builder's own provider with another model.
- **The reviewer stays independent.** It must be of another family than every model that
  wrote the change, the fallback included. A builder that starts on Anthropic and falls
  back to OpenAI has used both, so with only these two providers the run then pauses for a
  person (`reviewer_same_family`). A builder fallback of the same family, such as a
  smaller model, keeps the review automatic. A reviewer or adversary never falls back to
  the builder's family.
- Each wait and the fallback are events of the run (`model_retry`, `model_fallback`), its
  result keeps `artifacts.model_fallback`, each commit's `Assisted-by:` names the model
  that ran, and the cost ledger records every call under the provider and model that
  answered it. The reviewer's and the adversary's waits and fallback are events of the
  builder's run they judge, each with its `role`; as they come after the run's end, a
  client that followed it live reads them by asking for its events again.

---

## 3. Install the extra + run the live lane

```bash
uv sync --group providers                 # installs anthropic + openai
set -a; source .env.integration; set +a   # export the BYOK creds
export SCF_MODEL_PROVIDER=anthropic SCF_MODEL_MAX_TOKENS=1024

# Live model lane (creds-gated; skips cleanly without creds/SDK):
uv run pytest -m live_model packages/agent-runtime apps/worker -q
```

The live tests (`packages/agent-runtime/tests/test_providers_live.py`,
`apps/worker/tests/test_agent_runner_live.py`) assert:

- **G-MODEL / AC9** — a minimal `AgentObjective` runs to a terminal state
  (`SUCCEEDED`/`ESCALATED`) through the real `langgraph.StateGraph`.
- **AC10** — `artifacts["model_usage"]["input_tokens"] > 0` and `cost_usd >= 0`.
- **AC11** — no BYOK key (or any `redact_text`-matching secret) appears anywhere
  in the run trace.
- **AC12** — the same objective routes through `openai` with no code change when
  that provider's creds are present (parametrized over available providers).

The default lane stays hermetic:

```bash
uv run pytest -q -m "not live_model and not integration"   # network-free
```

---

## 4. Cost & safety notes

- **Cost visibility** — per-run token totals + a derived USD cost land in
  `AgentRunResult.artifacts["model_usage"]` (`input_tokens`, `output_tokens`,
  `cost_usd`, `calls`, `cache_read_input_tokens`), priced from
  `scf_agent.providers.pricing.MODEL_PRICING`. Keep `SCF_MODEL_MAX_TOKENS`
  low for smoke runs.
- **Refusal is fail-safe** — a provider safety stop (`stop_reason == "refusal"`)
  escalates to a human (`RunStatus.ESCALATED`, `needs_human`) with the refusal
  category recorded; the flagged prompt is **not** blindly retried.
- **Redaction** — adapters never log request/response bodies; any provider
  exception passes through the injected `redact_text` before it is re-raised as
  `ModelClientError`, so a key echoed in an error surfaces as `[REDACTED]`.

---

## 5. PARKED — live verification (needs a real BYOK key)

The G-MODEL gate cannot be closed in the no-network sandbox: it needs a real
Anthropic **or** OpenAI key and outbound network. Run the exact command below on
a networked runner with a key configured to close it:

```bash
uv sync --group providers
set -a; source .env.integration; set +a
export SCF_MODEL_PROVIDER=anthropic SCF_MODEL_MAX_TOKENS=1024
uv run pytest -m live_model packages/agent-runtime apps/worker -q
```
