# Developer Onboarding — Token Optimisation Proxy

## What is this?

A transparent proxy (run locally or GCP-hosted) that intercepts your LLM calls and automatically
applies 28 token optimisation techniques (G0–G28, G27 reserved — 27 implemented), reducing cost and
latency without changing your code.

## Getting your proxy key

Contact your platform team to receive:
- `PROXY_ENDPOINT` — the proxy URL (e.g. `https://token-proxy-abc123-uc.a.run.app`)
- `PROXY_API_KEY` — your personal/team proxy key

> **You will never receive LLM provider keys.** The proxy handles all provider authentication securely via GCP Secret Manager.

## Verify your savings before going live

Want to see what the proxy will save you *before* sending real traffic? Run a **true A/B**
against your live proxy with one command — every request is fired once **direct to the
provider** and once **through your proxy**, compared on the **provider's own billed usage**
over a bundled set of **recognized public datasets** (SQuAD v2 / MT-Bench / SWE-bench Lite /
HumanEval / GSM8K). It prints a cold-floor + realistic-replay savings table at the end.

```bash
git clone https://github.com/cbeyondcloud/TokenLean.git
cd TokenLean/examples/benchmark
./verify.sh --proxy-url "$PROXY_ENDPOINT" --api-key "$PROXY_API_KEY" --provider-key sk-...
```

(Windows: `.\verify.ps1 ...`.) The launcher makes its own throwaway Python venv — no Docker,
no local stack.

- **A provider key is required.** This flow always does the true side-by-side, so it needs your
  own provider key for the direct arm (`--provider-key` for OpenAI, or set `LLM_KEY_<PROVIDER>`
  and pass `--providers`). BYOK tenants already have theirs; the proxy still never hands one out.
- **Only the bundled public dataset is sent** to the provider — never your data.
- **Cost is capped** (`--max-spend-per-provider`, default $1) and spends your own provider budget.
- The result is **workload-dependent** and will differ from any published headline; it's a preview
  of the proxy's effect on a standard mix, not a guarantee for your specific traffic.

## Integration (one-line change)

### Python
```python
# Before
from openai import OpenAI
client = OpenAI(api_key="sk-openai-...")

# After — only these two values change
from openai import OpenAI
import os
client = OpenAI(
    api_key=os.environ["PROXY_API_KEY"],
    base_url=os.environ["PROXY_ENDPOINT"] + "/v1",
)
```

### Anthropic SDK / Claude Code (native `/v1/messages`)
The proxy speaks Anthropic natively — point the Claude SDK at it and keep using
`client.messages.create(...)`. Your **proxy** key goes in `x-api-key` (the tenant's
real provider key is resolved server-side); every optimisation still applies.
Multi-turn tool use round-trips structurally (not as text): `tool_use`/`tool_result`
blocks map to well-formed tool calls on the way in and out, both streaming and
non-streaming, so an agentic Claude Code session keeps full tool-call fidelity.
```python
# Before
from anthropic import Anthropic
client = Anthropic(api_key="sk-ant-...")

# After — only these two values change
import os
from anthropic import Anthropic
client = Anthropic(
    api_key=os.environ["PROXY_API_KEY"],
    base_url=os.environ["PROXY_ENDPOINT"],   # proxy exposes /v1/messages
)
```

#### Claude Code (CLI)
Claude Code appends `/v1/messages` itself, so configure it with environment variables
and **no** `/v1` suffix on the base URL (persist them in `~/.claude/settings.json`
under `"env"`, or export them for a one-off session):
```bash
export ANTHROPIC_BASE_URL="$PROXY_ENDPOINT"    # e.g. http://localhost:4000 — no /v1
export ANTHROPIC_AUTH_TOKEN="$PROXY_API_KEY"   # Bearer; or ANTHROPIC_API_KEY → x-api-key
claude
```
Two operational notes:
- The proxy serves `/v1/messages` but **not** `/v1/messages/count_tokens`, so Claude
  Code's optional token-count preflight isn't proxied; the message flow itself is
  unaffected.
- Claude Code sends real Anthropic model ids (`claude-…`), so the tenant's config needs
  an Anthropic provider whose `model_prefixes` cover `claude-` (or pin `ANTHROPIC_MODEL`
  to a model the proxy routes).

#### Coding-agent plugin: delegate large-file reads (optional)
The `delegate` plugin in this repo works with Claude Code, Codex CLI, Gemini CLI and
Cursor. It stops the agent reading a large file whole (over 350 lines by default) and
has a cheap worker model answer the question about it instead, through the proxy. Only
the short answer, which cites `path:line`, enters the main model's context. The worker
can be any model the proxy routes; the agent's own model is unaffected.

Measure first: the saving is a share of what your sessions spend on such reads. On our
own sessions that share was 0.2–0.3% of input cost, because most reads were already
partial. Yours may differ:
```bash
python plugins/delegate/scripts/measure_read_share.py   # reads ~/.claude/projects locally; prints counts only
```
To install it:
```bash
# Claude Code
claude plugin marketplace add cbeyondcloud/TokenLean
claude plugin install delegate@tokenlean
# or, for one session only: claude --plugin-dir ./plugins/delegate

# Codex CLI: install plugins/delegate as a Codex plugin (it ships .codex-plugin/plugin.json),
# or paste the printed entry into ~/.codex/hooks.json (or a trusted project's .codex/hooks.json)
python plugins/delegate/scripts/check_read.py --print-config codex

# Gemini CLI: paste into ~/.gemini/settings.json or the project's .gemini/settings.json
python plugins/delegate/scripts/check_read.py --print-config gemini

# Cursor: paste into ~/.cursor/hooks.json or the project's .cursor/hooks.json
python plugins/delegate/scripts/check_read.py --print-config cursor
```
`--print-config` writes nothing: it prints the hook entry with the absolute paths of your
Python and of this clone filled in, so keep the clone where it is. Codex has no separate
file-read tool, so there only whole-file shell reads (`cat`, `type`, `Get-Content`) are
caught. Codex asks you to trust a new hook with `/hooks` before it runs.

Claude Code reuses `ANTHROPIC_BASE_URL` / `ANTHROPIC_AUTH_TOKEN` from above. For the other
agents, or to send the worker call to a different proxy or key, set `TOKENLEAN_BASE_URL`
(no `/v1`) and `TOKENLEAN_API_KEY` in the environment the agent runs in.
With neither configured, or `TOKENLEAN_DELEGATE=off`, the hook allows every read.
Other settings: `TOKENLEAN_DELEGATE_MODEL` (default `gpt-4o-mini`),
`TOKENLEAN_DELEGATE_MIN_LINES` (default 350), and `TOKENLEAN_DELEGATE_PRESET` (unset by
default): the name of a worker preset stored on the proxy (`delegation.presets`, or the
portal's Agents tab on Enterprise). With it set, the worker call sends `X-Preset` and the
proxy supplies the instructions, model and temperature your platform team chose; if the
proxy has no preset by that name, the script falls back to its built-in instructions once.

Each worker call is an ordinary proxy request, so redaction and injection checks, the
tenant's own provider key and billing apply. It is tagged `X-Agentic-Agent: bulk-reader`
in usage, and it sends `X-Preserve-Content: true` so the proxy's compressors do not
rewrite the files (see `docs/config-reference.md`). Editing still needs the exact text:
the hook's message tells Claude to read a range with `offset` and `limit` instead.

### Gemini (native `generateContent`)
Point the Google GenAI SDK's base URL at the proxy; the proxy exposes
`/v1beta/models/{model}:generateContent` (+ `:streamGenerateContent`) and re-serialises
to Gemini's `candidates` shape. Send the **proxy** key via `x-goog-api-key` or `?key=`.
Multi-turn tool use round-trips structurally: `functionCall`/`functionResponse` parts
map to well-formed tool calls on the way in and out, both streaming and non-streaming.
Gemini parts carry no call id, so a `functionResponse` is matched to its `functionCall`
FIFO by function name — correct for distinct functions and for same-name calls answered
in order; two *parallel* calls to the **same** function answered out of order are the one
case that can bind to the wrong call.
```python
import os
from google import genai
client = genai.Client(
    api_key=os.environ["PROXY_API_KEY"],
    http_options={"base_url": os.environ["PROXY_ENDPOINT"]},
)
```

### OpenAI Responses API / Codex CLI (native `/v1/responses`)
For clients that speak only the Responses API. The route is **stateless**: send the whole
conversation in `input` every turn (`store: false`); `previous_response_id` is refused with a 400.
Streaming and non-streaming both work, as do function tools and custom tools (Codex's
`apply_patch` comes back as a `custom_tool_call` item) and `text.format` JSON schemas. The
field-by-field mapping, the SSE events and what is refused:
[config-reference.md → /v1/responses](config-reference.md#v1responses--the-openai-responses-api).
```python
import os
from openai import OpenAI
client = OpenAI(api_key=os.environ["PROXY_API_KEY"], base_url=os.environ["PROXY_ENDPOINT"] + "/v1")
resp = client.responses.create(model="gpt-4o-mini", input="Say hello", store=False)
print(resp.output_text)
```

#### Codex CLI
Add a model provider with `wire_api = "responses"` to Codex's `config.toml` (Codex appends
`/responses` to `base_url`):
```toml
model = "gpt-4o-mini"            # any model the proxy routes
model_provider = "tokenlean"

[model_providers.tokenlean]
name = "TokenLean"
base_url = "http://localhost:4000/v1"
wire_api = "responses"
env_key = "TOKENLEAN_API_KEY"    # the environment variable holding your proxy key
```
Codex's identifying headers (`originator`, `user-agent`, `session-id`, `thread-id`,
`x-client-request-id`, `x-codex-*`) and its `client_metadata` never reach the provider. Its
`prompt_cache_key` (the thread id) reaches the provider only as an opaque digest scoped to your
tenant, which keeps prompt caching working. While the model writes a long tool call, the stream
sends `: keepalive` comments (every 15 s by default), so Codex's idle timeout does not cut it.

#### Gemini CLI
Gemini CLI reads its endpoint and key from the environment (persist them in `~/.gemini/.env`
or export them for a one-off session). Point it at the proxy's native Gemini route, with no
`/v1beta` suffix, and use your proxy key as the API key:
```bash
export GOOGLE_GEMINI_BASE_URL="$PROXY_ENDPOINT"   # e.g. http://localhost:4000 (no path suffix)
export GEMINI_API_KEY="$PROXY_API_KEY"            # your proxy key, not a Google key
# Tag the traffic with the tool, so usage can be viewed per tool. The value is one string
# of `Name: value` pairs separated by commas:
export GEMINI_CLI_CUSTOM_HEADERS="X-Agentic-Tool: gemini-cli"
gemini
```
The `X-Agentic-Tool` header is optional; without it the calls show as `(none)` in the
portal's by-tool views.

#### Cursor
Cursor sends its requests through its own settings, not environment variables. In
**Settings > Models**, enter your proxy key as the OpenAI API key and turn on **Override
OpenAI Base URL**, setting it to `$PROXY_ENDPOINT/v1` (for example `http://localhost:4000/v1`).
Add the model ids your proxy routes as custom models.

Cursor cannot send a custom header, so its calls carry no `X-Agentic-Tool` tag and show as
`(none)` in the by-tool views. To attribute them anyway, ask your key administrator for a key
used by Cursor only (a key bound to a team or a user of its own): the by-team and by-user views
then tell Cursor's spend apart.

#### Managed by your organisation
An organisation may manage these tool settings centrally, with its own tooling. If you work
under your organisation's developer-tool policy, the base URL, key and tool tag may already be
set for you, and a setting you change by hand can be overwritten by it. Ask your platform team
which applies.

### Java
```java
// Before
OpenAIClient client = OpenAIOkHttpClient.builder().apiKey("sk-openai-...").build();

// After
OpenAIClient client = OpenAIOkHttpClient.builder()
    .apiKey(System.getenv("PROXY_API_KEY"))
    .baseUrl(System.getenv("PROXY_ENDPOINT") + "/v1")
    .build();
```

### Go
```go
// Before
config := openai.DefaultConfig("sk-openai-...")

// After
config := openai.DefaultConfig(os.Getenv("PROXY_API_KEY"))
config.BaseURL = os.Getenv("PROXY_ENDPOINT") + "/v1"
```

## Reading savings data

Every response includes a `_token_opt` object:

```json
{
  "choices": [...],
  "_token_opt": {
    "baseline_tokens": 450,
    "final_tokens_sent": 220,
    "total_abs_saving": 230,
    "total_pct_saving": 51.1,
    "cache_hit": false,
    "routed_model": "gpt-4o-mini",
    "cost_baseline_usd": 0.002250,
    "cost_actual_usd": 0.000033,
    "cost_saving_usd": 0.002217,
    "step_savings": {
      "G01": { "abs_saving": 85, "pct_saving_vs_baseline": 18.9 },
      "G05": { "abs_saving": 0,  "pct_saving_vs_baseline": 0.0 },
      "G06": { "abs_saving": 0,  "pct_saving_vs_baseline": 0.0, "description": "Routed gpt-4o → gpt-4o-mini" },
      "G10": { "abs_saving": 145, "pct_saving_vs_baseline": 32.2 }
    }
  }
}
```

> **Fair-disclosure note on `cost_*_usd`.** Cost figures are a **config-priced estimate** — token
> counts multiplied by the static `pricing:` table in `config.yaml`. They do **not** model negotiated
> provider discounts, batch credits, or reasoning surcharges, and `baseline_tokens` is a
> counterfactual ("what you would have sent unoptimised"). Treat them as **directional, not
> invoice-grade**. A provider's prompt-cache discount is priced from the cached tokens it reports;
> the baseline gets the same discount whenever the provider would have given it without the proxy
> (it caches repeated prompts on its own, or the caller marked the prompt for caching), so
> `cost_saving_usd` counts a cache discount only where the proxy made it possible. Token counts
> (`baseline_tokens` / `final_tokens_sent` / `*_abs_saving`) are exact.

**Requests that paid for more than one provider call.** A history summary, a routing judge, a
cascade probe or a repair re-ask is a billed call of its own. `final_tokens_sent` stays the prompt
of the call that produced the answer, and three more fields appear, only on such requests:
`provider_call_count`, `provider_call_prompt_tokens` (the sum over all calls), and
`provider_calls`, a list with each call's `model`, `prompt_tokens`, `completion_tokens`,
`cached_tokens`, `reasoning_tokens`, and `side: true` on a call that could not be the served
answer. `cost_actual_usd` already includes every call. An ordinary one-call response carries none
of the three.

## Consuming the headers in your FinOps pipeline

Every served response also carries the same per-call savings as **machine-readable response
headers**, so your cost-attribution tooling can read them **without parsing the body**. These are
emitted on every 2xx (including cache hits and the cascade short-circuit) and are carried through
unchanged to Anthropic and Gemini clients.

| Header | Example | Use |
|---|---|---|
| `x-tokenlean-routed-model` | `gpt-4o-mini` | cost by the model *actually* used (after G06 routing), not the one requested |
| `x-tokenlean-cache` | `miss` / `hit` / `hit:L2` | cache-hit rate and cache-driven savings |
| `x-tokenlean-tokens-saved` | `230` | tokens avoided vs the unoptimised baseline |
| `x-tokenlean-pct-saved` | `51.10` | savings % for the call |
| `x-tokenlean-cost-saved-usd` | `0.002217` | headline $ saved (alias of the legacy `x-savings-usd`) |
| `x-tokenlean-cost-usd` | `0.000412` | what the call actually cost (every provider call it made); `0.000000` when no provider was paid (cache hit, bypass, block) |
| `x-tokenlean-model-substituted` | `gpt-4o-mini` | only when an unconfigured model was answered by the configured default (absent when `G6_routing.on_unconfigured_model: reject`, which refuses it with a 400) |
| `x-tokenlean-latency-ms` | `812.4` | end-to-end proxy latency, to chart cost against latency |
| `x-tokenlean-request-id` | `a1b2…` | join key to your traces/logs |
| `x-trace-id` | `4bf92f35…` | the call's OpenTelemetry trace in the proxy's own tracing, when the operator exports it (`tracing.propagate_trace_id_header`, on by default); sent on streamed answers and refusals too |

**Joining your own trace.** Send a W3C `traceparent` header (and `tracestate`, if you use it)
and, when the operator exports tracing, the proxy's span for the call becomes a child of your span,
so the call appears inside your trace; `x-trace-id` then names your trace id. A malformed header is
ignored (the proxy starts its own trace), never an error.

The `x-tokenlean-*` headers are on served (2xx) non-streamed completions. They are **not** on
streamed answers (headers go out before the first chunk; with `observability.stream_cost_event`
the stream ends with a `: x-tokenlean-cost {...}` comment frame instead), on the `202` a deferred
batch request gets, on `GET /v1/batch/results/{id}` (a smaller set), or on error responses.

Pick **one** capture point — whichever your org already runs. No application or SDK change is
required for the first two:

- **APM / observability agent** (Datadog, New Relic, Grafana Agent, OTel Collector) — add a rule to
  lift the `x-tokenlean-*` response headers onto the HTTP span as tags, then chart
  `sum(x-tokenlean-cost-saved-usd) by x-tokenlean-routed-model`.
- **Log pipeline** — enable the `x-tokenlean-*` response-header fields in your gateway/ingress or
  app access log and ship them to your log store (Splunk / ELK / BigQuery); build the dashboard as a
  query.
- **Application code** — if you want the values in your own DB, read them off the response:
  ```python
  resp = client.chat.completions.with_raw_response.create(
      model="gpt-4o-mini",
      messages=[{"role": "user", "content": "..."}],
  )
  h = resp.headers                                   # raw HTTP headers
  cost_saved = float(h["x-tokenlean-cost-saved-usd"])
  routed     = h["x-tokenlean-routed-model"]
  req_id     = h["x-tokenlean-request-id"]           # joins to your traces
  answer     = resp.parse()                          # the usual ChatCompletion object
  ```

> **Two caveats.** (1) **Streamed** responses (`stream=True`) from a live model call do not carry the
> full header set — they do not pass through the response-finaliser; use the non-streaming path for
> FinOps reporting, or read `_token_opt` server-side. A streamed answer served without a model call
> (a cache hit, a G04 bypass, a guardrail block) is complete before it is sent, so it does carry the
> headers. (2) The savings/cost values are the same **disclosed estimate** as
> `_token_opt` above — a value metric, **never the billed amount** (billing is request-count). Label
> them as such on your dashboard so no one reconciles them against the invoice.

> **Enterprise:** the managed portal already renders these per-call fields as cost-attribution
> dashboards — the capture options above are for teams that want the data inside their *own* FinOps
> stack. See <https://tokenlean.cbeyond.cloud/>.

## Optional optimisation hints

Pass these in `extra_body` (Python) or `putAdditionalBodyProperty` (Java) for extra savings:

| Parameter | Purpose | G-group |
|---|---|---|
| `x_session_id` | Enable multi-turn memory management | G10 |
| `workflow_id` | Enable token budget propagation across agent turns | G17 |
| `batch_topic` | Queue request for batch processing | G13 |
| `rag_query` | Trigger hybrid RAG retrieval | G07 |
| `template_id` | Reference a registered prompt template | G02 |
| `user` | Your user ID for per-user savings tracking | G18 |

## Uploading documents for retrieval (G03)

If your team uses RAG (the `rag_query` hint above), your reference documents need to be ingested
into the vector store first. Ingestion is handled by the **G03 doc pipeline** — a background Cloud
Run Job, not part of the request path.

**Per-tenant isolation.** Each tenant has its **own** GCS document bucket
(`token-opt-docs-<your-tenant>`), created automatically when you sign up — documents never mix
between tenants. Ingested chunks land in your own Qdrant collection (`rag_<your-tenant>`), and
retrieval only ever reads from it. You never need to know or manage the bucket name.

**How ingestion works:** you upload a document with your existing tenant API key via a short-lived
signed URL — no GCS credentials are ever handed to you. The upload triggers a background Job that
downloads, extracts (Apache Tika / Unstructured), strips boilerplate, chunks, embeds (dense +
sparse), and upserts into your collection for retrieval.

Typical flow:

```bash
# 1. Ask the proxy for a signed upload URL (authenticated with your tenant key).
curl -s -X POST https://<proxy>/portal/upload-url \
  -H "Authorization: Bearer $YOUR_TENANT_KEY" \
  -H "Content-Type: application/json" \
  -d '{"filename": "handbook.pdf"}'
# → {"signed_url": "https://storage.googleapis.com/...", "object": "docs/handbook.pdf", "expires_in": 900}

# 2. PUT the file bytes to the signed URL (scoped to YOUR bucket only).
curl -X PUT --upload-file handbook.pdf "<signed_url>"

# 3. Ingestion fires automatically (object notification → the Job runs).
#    Supported inputs: PDF, DOCX, HTML, TXT, and other Tika/Unstructured types.

# 4. Once ingested, retrieval works via the rag_query hint:
```
```python
resp = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "user", "content": "What is our PTO policy?"}],
    extra_body={"rag_query": "PTO policy"},   # G07 pulls the matching chunks
)
```

> **How isolation is enforced:** the signed URL is derived from your authenticated tenant — you can
> only ever obtain a URL for your own bucket. The ingestion webhook reverse-derives the tenant from
> the bucket name and refuses any bucket not registered to a tenant, so a document can never be
> ingested into a tenant it doesn't belong to. Full flow, Job steps, and env vars are documented in
> [request-flow-diagram.md](request-flow-diagram.md#document-ingestion-pipeline-g03).

## Dashboard

View your savings at: `https://grafana-<hash>-uc.a.run.app`

Dashboards: **Per-Call** · **Hourly** · **Daily** · **Weekly** · **Quarterly**

## Support

Slack: `#platform-llm` | Email: platform-team@example.com
