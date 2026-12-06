# `run_ab.py` — true A/B benchmark (proxy vs direct)

`run_ab.py` proves the proxy's savings **without trusting the proxy's own numbers**. Every
request is fired twice — once **direct to the provider** and once **through the proxy** — and
the two are compared on the **provider's own billed usage**, priced identically. It is the
independently-verifiable counterpart to the single-arm [`run_benchmark.py`](run_benchmark.py)
(which uses the proxy's internal counterfactual).

- [How it works](#how-it-works)
- [The two arms & where keys come from](#the-two-arms--where-keys-come-from)
- [Local vs GCP](#local-vs-gcp)
- [Providers & running more than one](#providers--running-more-than-one)
- [Arm B for a non-OpenAI provider — routing + provider key](#arm-b-for-a-non-openai-provider--routing--provider-key)
- [Workloads: per-lever, transparent](#workloads-per-lever-transparent)
- [Datasets & quality gate](#datasets--quality-gate)
- [Spend caps & budget](#spend-caps--budget)
- [Output](#output)
- [CLI reference](#cli-reference)
- [Tenant self-verify](#tenant-self-verify)
- [Troubleshooting](#troubleshooting)

---

## How it works

For each request in the bundled dataset:

1. **Arm A (direct):** `litellm.completion(model="<provider>/<model>")` straight to the provider
   — the proxy is not involved at all. This is the honest "cost without TokenLean".
2. **Arm B (proxy):** the same request body, sent to the proxy, which applies its optimisations
   and calls the provider.

Both arms are measured on **provider-billed tokens** — arm A from the provider's `usage`, arm B
from `_token_opt.tokens_provider_billed` (the real provider prompt tokens the proxy saw; **0** on
a cache hit, because the provider was never called). Cost for both arms comes from the checked-in,
dated [`prices.json`](prices.json), applied identically. Token savings and cost savings are
reported **separately** (routing changes cost without always cutting input tokens).

> The baseline is a **real external call**, not the proxy running with optimisations off — that's
> what makes the result defensible.

---

## The two arms & where keys come from

Two different credentials, because the arms authenticate differently:

| | Auth | Source |
|---|---|---|
| **Arm B (proxy)** | `Authorization: Bearer <proxy key>` | `--api-key` (or `PROXY_API_KEY`). Your **tenant** key `tok-…`. The proxy holds the provider keys server-side; you never pass one to arm B. |
| **Arm A (direct)** | provider key in the **process environment** | native var (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, …) **or** the `LLM_KEY_<PROVIDER>` fallback, which `apply_litellm_env()` mirrors to the native var litellm expects. |

Per-provider environment variables for the direct arm:

| Provider | Native var | Fallback | Extra required |
|---|---|---|---|
| openai | `OPENAI_API_KEY` | `LLM_KEY_OPENAI` | — |
| anthropic | `ANTHROPIC_API_KEY` | `LLM_KEY_ANTHROPIC` | — |
| gemini | `GEMINI_API_KEY` | `LLM_KEY_GEMINI` | — |
| mistral | `MISTRAL_API_KEY` | `LLM_KEY_MISTRAL` | — |
| groq | `GROQ_API_KEY` | `LLM_KEY_GROQ` | — |
| deepseek | `DEEPSEEK_API_KEY` | `LLM_KEY_DEEPSEEK` | — |
| xai | `XAI_API_KEY` | `LLM_KEY_XAI` | — |
| cohere | `COHERE_API_KEY` | `LLM_KEY_COHERE` | — |
| azure | `AZURE_API_KEY` | `LLM_KEY_AZURE` | `AZURE_API_BASE` |
| bedrock | `AWS_ACCESS_KEY_ID` | `LLM_KEY_BEDROCK` | `AWS_SECRET_ACCESS_KEY`, `AWS_REGION_NAME` |

`run_ab.py` reads **`os.environ`, not `.env`.** How the environment gets populated depends on how
you launch it (see below).

---

## Local vs GCP

The only thing that changes between targets is **`--proxy-url`** (arm B's endpoint) and the
matching **`--api-key`**. Arm A always goes direct to the provider.

**Local (Docker stack on `:4000`)** — easiest via the launcher, which boots the stack, pins a
known-good config, finds a proxy key, loads `.env` credentials, and runs:

```bash
./examples/benchmark/run.sh --ab
./examples/benchmark/run.sh --ab --judge --providers all
```

The launcher discovers the proxy key in this order: `$PROXY_API_KEY` in the shell → a
`PROXY_API_KEY=tok-…` line in `.env` → the first `ROI_PROXY_API_KEY_*` in `.env` → a generated
local key. **Set `PROXY_API_KEY=tok-…` in `.env` to run with a fixed key and pass nothing at the
command line.** Against an **already-running** proxy (e.g. a commercial deploy), add
`--no-pin-config` so the launcher measures the live config and does not rewrite/restart it — but
note that for a **non-OpenAI** provider the pin is what sets provider-correct G06 routing, so
prefer letting it pin (see [Arm B for a non-OpenAI provider](#arm-b-for-a-non-openai-provider--routing--provider-key)).

Or call the script directly against an already-running local proxy:

```bash
export OPENAI_API_KEY=sk-...
python examples/benchmark/run_ab.py \
  --proxy-url http://localhost:4000 --api-key tok-<local-key> --tenant bench
```

**GCP (live Cloud Run proxy)** — easiest via the tenant launcher (no Docker, own venv):

```bash
./examples/benchmark/verify.sh \
  --proxy-url https://<your-proxy>.run.app --api-key tok-<tenant-key> --provider-key sk-...
```

Or directly:

```bash
export OPENAI_API_KEY=sk-...
python examples/benchmark/run_ab.py \
  --proxy-url https://<your-proxy>.run.app --api-key tok-<tenant-key> \
  --require-direct --no-cache-flush        # NOTE: no --tenant (the tok- key self-identifies)
```

| | Local | GCP |
|---|---|---|
| `--proxy-url` | `http://localhost:4000` (default) | `https://<your-proxy>.run.app` |
| `--api-key` | local admin key (from `run.sh` / `config/local-keys.json`) | your tenant key `tok-…` |
| `--tenant` | `bench` (admin key namespaces cache) | **omit** — tenant key is self-identifying |
| cache flush | `run.sh` clears the `bench` tenant | `--no-cache-flush` (can't flush a live proxy; not needed) |

---

## Providers & running more than one

**It does not run every provider by default.** Selection is opt-in via `--providers`:

```bash
--providers openai                 # default
--providers openai,anthropic,groq  # a subset
--providers all                    # every provider whose creds are detected
```

With `--providers all`, a provider runs only if its key (native **or** `LLM_KEY_<P>`) is in the
environment **and** its extras are present (azure → `AZURE_API_BASE`; bedrock →
`AWS_SECRET_ACCESS_KEY` + `AWS_REGION_NAME`). Others are **skipped-with-note** — or a **hard
error** under `--require-direct` (the tenant self-verify contract).

### Multiple keys in `.env`

`run_ab.py` reads the environment, not `.env`. The **`run.sh` / `run.ps1` launchers auto-export
every provider credential found in `.env`** when you pass `--ab`, so a multi-key `.env` "just
works" with `--providers all`. The launcher exports only these allow-listed names (the rest of
`.env` is left untouched):

```
LLM_KEY_*   AZURE_API_BASE   AZURE_API_VERSION
AWS_ACCESS_KEY_ID   AWS_SECRET_ACCESS_KEY   AWS_REGION_NAME   AWS_SESSION_TOKEN
```

Example `.env`:

```dotenv
LLM_KEY_OPENAI=sk-...
LLM_KEY_ANTHROPIC=sk-ant-...
LLM_KEY_GROQ=gsk-...
AWS_ACCESS_KEY_ID=AKIA...
AWS_SECRET_ACCESS_KEY=...
AWS_REGION_NAME=us-east-1
```

```bash
./examples/benchmark/run.sh --ab --providers all      # runs openai, anthropic, groq, bedrock
```

If you invoke `run_ab.py` **directly** (not through a launcher), export the vars yourself first —
nothing reads `.env` for you in that path.

---

## Arm B for a non-OpenAI provider — routing + provider key

Pick any provider with `--providers <name>` — the launcher handles routing for you:

```bash
./examples/benchmark/run.sh --ab --providers anthropic
```

**Routing is automatic.** Arm B sends the provider's model (e.g. `claude-haiku-4-5`), and G06's
default tiers are OpenAI-only — so a naive run would silently reroute a Claude request to
`gpt-4o-mini` and benchmark the wrong model. The launcher prevents that from its `--providers`
value: a **single non-OpenAI** provider gets its pinned G06 tiers set to *that provider's own*
model ladder (`claude-haiku-4-5` → `claude-sonnet-5`), so the cascade stays within the provider; a
**mixed / `all`** run disables G06 (pass-through — each model measured on its own provider, no
cross-model routing lever); **OpenAI** keeps its calibrated tiers unchanged. The decision is
printed during the pin step (`G06 routing: tiers set to 'anthropic' ladder …`), and every ladder
model is checked against `prices.json` so a run can't crash on an unpriced routed model.

> This routing is applied by the launcher's config **pin**. If you point the launcher at an
> already-running proxy with **`--no-pin-config`**, it measures the live config as-is and does
> **not** apply per-provider routing — so for a non-OpenAI provider either let the launcher pin
> (recommended), or set that live stack's `G6_routing` tiers to the target provider (or disable
> G06) yourself, else the request reroutes to `gpt-4o-mini`.

**The proxy must hold a key for that provider.** The two arms read keys from different places
(see [the two arms](#the-two-arms--where-keys-come-from)) — arm A's `.env` key does **not** satisfy
arm B. Self-hosted core: the global `LLM_KEY_<PROVIDER>` in the proxy's environment. Managed /
strict-BYOK stack: your tenant's stored provider key for that provider — without it arm B returns
**`402 provider_key_missing`** (add it through the managed onboarding; the OpenAI key is usually
already present, others you add explicitly).

> **OpenAI needs neither** — it's the default routing target and its key is already seeded, which
> is why `--providers openai` "just works". Every other provider gets the routing handled for you
> and only needs its key present in the proxy.

---

## Workloads: per-lever, transparent

No recognized capability benchmark has repeat/traffic structure — they run each item once. So the
harness reproduces **each production lever as its own workload** and reports every number
separately. `--workload` selects which run: `standard` (default), `cache`, `agentic`, `full`
(all three in one pass), or `provider-cache` (a cache-economics probe that is NOT a savings
workload and is NOT part of `full`). The **per-workload numbers are the primary artifact**; the
blend is derived arithmetic (see below).

- **standard** (cold) — first-occurrence items with **G05 caching fully bypassed** per request
  (`x_no_cache`). Savings come from the **stateless** optimisations only (compression, routing,
  pruning, lazy tools, schema). The indisputable **floor**. Bypassing the cache is deliberate: it
  stops same-context near-duplicate items (e.g. several HotpotQA questions sharing a passage) from
  colliding in the semantic (L2) cache — which would otherwise both *inflate* the floor and *serve a
  neighbour's answer*. (`--mode cold|replay|both` further splits this workload into a cold floor and
  a disclosed-repeat replay ceiling; `full` uses the cold slice for its prose/reasoning numbers.)
  The cold pass also carries one **disclosed** `ops` profile — verbose DevOps payloads (pasted
  JSON/logs/config) flagged in `DATA_LICENSES.md` as **not** a recognized benchmark — because the
  small recognized-Q&A items don't exercise the **structured-pruning (G19) / dedup (G22)** levers on
  a first-ask. `ops` reads ~43% and lifts the combined prose lever (`rag`+`chat`+`ops`) to ~8%; it is
  facts-gated and never tuned to a target.
- **cache** — a **disclosed** warm-repeat burst from `cache_schedule.json` (verbatim repeats, L1
  exact-match via `x_cache_semantic:false`) that reproduces the caching lever at **0 quality loss**.
  Every original precedes its repeats, so nothing cross-contaminates.
- **agentic** — a multi-turn BFCL tool loop (`agentic_dataset.jsonl`) run on both arms via
  `run_episode`. Reproduces the **tool-catalogue-pruning** lever (G08/G16) only; the larger
  tool-output-projection lever (G14/G15) **structurally cannot fire in a live single-loop A/B** (it
  acts on `role:"tool"` results a live model never inlines), so this reads ~12% (run-variable 7–22% over 7 runs
  under model nondeterminism) vs the internal 46% — disclosed, not hidden. Graded by a **relative
  tool-trajectory gate** (the proxy arm's tool calls must cover the direct arm's, minus forbidden)
  alongside the answer facts gate.

- **provider-cache** (`provider_cache_dataset.jsonl`, backlog #71) — **not a savings workload.**
  Many *distinct* questions over **one** long shared prefix (~13.5k tokens, byte-identical across
  every request), proxy cache bypassed so every call reaches the provider. It measures the
  **provider's own prompt cache**: read and write tokens, per arm, as absolute counts. The four
  workloads above report those columns as `0` and structurally always will — on a warm repeat
  neither arm reaches the provider, and their distinct originals share only a ~15-token prefix,
  far under the ~1,024 tokens providers require. The dossier is re-assembled from HotpotQA
  paragraphs already in `public_dataset.jsonl` (offline, no download) and each question is that
  item's own, so the existing facts gate applies unchanged. **No savings percentage is emitted and
  the slice is excluded from the blend** (`_BLEND_EXCLUDED_PROFILES`): the prefix size is a knob we
  chose, so a ratio built from it would describe the instrument as much as the proxy. A provider
  that reports no cache counters is recorded as **unreported**, never as zero.

- **trajectories** (recorded agent sessions) — see the next section. Its own ranked rows; **not**
  part of `full` and **not** in the blend.

The cold pass writes **nothing** to the cache (`x_no_cache` skips both lookup *and* store), so it
leaves no residue — which is what lets the same design run against a live remote proxy (`verify.sh`).
The direct arm is memoised (temperature 0 → pass-independent), so your provider is never billed twice
for a shared original.

### Recorded agent sessions (`--workload trajectories`)

The workloads above send short single-turn prompts or run a live tool loop with small mocked tool
results. Real agent traffic is long histories, large tool outputs, many tool definitions and a
system prompt repeated on every step. This workload takes **recorded sessions from public
datasets** and replays them step by step.

```bash
pip install pyarrow huggingface_hub tiktoken pyyaml
python examples/benchmark/build_trajectory_dataset.py        # fetch at pinned revisions, build
python examples/benchmark/run_ab.py --workload trajectories --passes 3 --judge --max-spend 15
python examples/benchmark/render_results.py \
    --trajectories examples/benchmark/temp/trajectory_run/trajectory_results.json \
    --commit "$(git rev-parse --short HEAD)" --date "$(date +%F)"
```

**Data.** Coding agents (OpenHands on SWE-rebench, SWE-agent on SWE-smith), a customer-support
tool agent with a policy prompt (tau-bench), an MCP tool agent with its servers' own tool
definitions (Toucan), and long multi-session chat with a gold answer (LongMemEval). Sources,
revisions and licences are in [`DATA_LICENSES.md`](DATA_LICENSES.md). The built file
(`temp/trajectory_dataset.jsonl`, about 50 MB) is not checked
in; `trajectory_manifest.json` is, with the sha256 that `build_trajectory_dataset.py --check`
reproduces. Sessions are picked by a seeded order on public outcome labels (resolved, reward 1),
never on anything measured here.

Two sizes are set by what a provider will accept, not by choice. The wide MCP row exposes **128**
tool definitions because OpenAI rejects a request with more. The long coding row takes sessions
of **80K-95K** tokens because a gateway can refuse a request on its own size estimate: OpenRouter's
estimate for code ran about 24% above the tokenizer count, so nothing longer can be sent on the
direct arm of a 128K-window model.

**Replay.** For each session a few assistant steps are chosen, evenly spaced, leaving out the
final hand-off step. At each one both arms receive the identical recorded conversation up to that
point and are asked for the next step. The direct arm's prompt tokens are therefore a constant of
the dataset, and neither arm can wander off down a different path, which is what made the live
tool loop's figure swing from run to run. The proxy cache is bypassed (`x_no_cache`): each step of
a session is a new request.

**Quality check, fixed before the published run.**

- *Next step* (tool-using sessions): the proxy arm passes when its step is the same as the direct
  arm's or the recorded one. All tool calls of the step are compared, in any order, and a
  different number of calls is never passed by rule. Argument values are compared character for
  character (indentation counts); text written beside a tool call is not compared. A rule decides what it can: a different tool, a different file or
  record, or a tool call where a reply was expected fails; only identical steps pass. Everything
  else (two differently worded replies, or the same tool on the same file or record with other
  arguments that differ, such as other items or other text to write) goes to a model judge, which
  sees only the references the rule could not decide and says whether it is the same step. A
  request with no verdict, or with a step too long to show the judge whole, is **ungraded**.
  An edit that replaces text the session never showed fails, unless the direct arm did the same.
  Only requests where the direct arm returned a usable step are graded.
- *Gold answer* (LongMemEval): a judge marks each arm's answer against the dataset's answer. The
  proxy arm passes when its answer is correct, regresses when the direct arm was right and it was
  not, and is ungraded when both were wrong. Both arms' accuracy is printed beside the row.
- *Noise floor:* the direct arm answers a seeded quarter of the requests a second time, graded the
  same way against its first answer. That rate is printed beside the proxy arm's.
- `--judge` adds a 1-to-5 score on a seeded fifth of the steps, as a second signal only.

Each row says how many requests were decided by rule, by the judge, or left ungraded. The judge
is a model reading another model's output: treat a row decided mostly by judge accordingly.

**What is reported.** The *quality-held saving*: a request counts its saving only when a check
ran on it and passed; a failed or ungraded request contributes none, and a request where the proxy arm used more tokens counts in full.
The raw saving is shown beside it. `--passes N` repeats the proxy arm; the median is reported with
the lowest and highest pass and a 95% interval from resampling whole sessions.

The renderer refuses to write results that are incomplete, hit the spend cap, or whose passes
differ by more than 2 points (`--draft` writes them labelled as a draft). Two rows are listed
without a rank: the repeated-question burst (an instrument for the cache lever) and the live tool
loop (its check compares tool names only). On the existing workloads a saving is held only where
the proxy's own answer holds every expected fact.

**Limits, stated on every result.** Matching the next step does not show the task would still be
solved end to end. With a few spaced checkpoints the direct arm re-reads less of its own previous
prompt from the provider's cache than a live session would, so the cache-aware cost column still
favours the proxy. Later passes can reuse a summary an earlier pass cached, so pass 1 is the cold
figure.

**Opt-in arms.** The harness measures whatever config the proxy is running and cannot change it.
`pin_config.py --profile budget-compaction` writes the default pin with budget-driven history
compaction on and the default history window off; run with `--config-arm budget-compaction` so
its rows are labelled as not a default install. If the group an arm exists to measure records no
step on the first requests, the run stops with exit 4. A profile changes only what its entry in `pin_config.py` lists.
On the scenarios built here budget compaction does not reach its shipped trigger (85% of the
usable window): the long chats are about 82% of a 128K window and no longer session can be sent on
the direct arm. A published table says so instead of carrying a row for it.

The run log (`temp/trajectory_run/calls.jsonl`) is appended as calls complete, so an interrupted run
resumes without paying twice, and `--report-only` rebuilds the results from it.

### Choosing a history-compaction share (calibration)

`G10_memory.compact_pct` ships at 0. This is how a level is tested before anyone raises it.

```bash
python examples/benchmark/build_trajectory_dataset.py --set calibration     # and --set heldout
python examples/benchmark/pin_config.py --profile history-25                # then restart the proxy
python examples/benchmark/run_ab.py --workload trajectories --passes 1 --noise-fraction 1.0     --dataset-file examples/benchmark/temp/trajectory_calibration.jsonl --config-arm history-25 \
    --run-dir examples/benchmark/temp/calibration_run
```

The two sample sets are the sessions that come next in each source's seeded order after the
published ones (30 long-chat questions and 20 coding sessions each). They share no session with
the published set or with each other; they are not independent of it in every respect (one coding
session works on the same SWE-rebench task as a published one, and a few long-chat turns recur,
because the source reuses filler conversations). `--dataset-file` needs its own `--run-dir`.

With `--noise-fraction 1.0` the direct arm answers every request twice and the run prints a pass
rule: on long chat and on coding, each on its own, the proxy must fail no more often than the
direct arm does against itself. The rule passes nothing on partial evidence: a missing session or
request, a missing second answer, an unanswered judge verdict, or a proxy that does not show the
setting its label names, all fail it. A request the direct provider refuses as larger than the
model's window is left out of both arms and counted. This holds for every recorded-session run:
the affected table row says how many were left out, and a scenario missing more than 5% of its
requests (or all of them) is not publishable. `--profile no-compression` is the control
arm with prompt compression off.

**Read the rule's limit before using it.** It allows no margin for chance, so two arms that do not
really differ will often "fail" it. The run therefore prints the paired comparison beside it (how
many requests only the proxy failed, how many only the second direct answer failed, and a sign
test). A rule failure counts as harm only when that comparison says the difference is not chance.

**What the 2026-12-01 run showed** (gpt-4o-mini; 80 coding requests all graded, and 29 long-chat
requests of which 15 or 16 could be graded; a configuration check, not a published benchmark
result; run before this tooling was committed, with the 25% arm about 2.5 hours before the two
arms at 0).
Every arm failed the rule, including the shipped default and the compression-off arm. At 25%
compaction, coding harm was clear in the paired comparison (21 requests only the proxy failed
against 5 only the direct arm failed, p = 0.0025), so the default stays at 0. At 0, with
compression on or off, coding differences could not be told apart from chance; that does not
certify 0 as free of quality effects at this sample size. Long chat had too few graded requests
to settle either way.

### Each step at its best (`--workload showcase`)

Per step, a small set of requests written for it (`showcase/<step>.jsonl`, in-house, seeded; see
`DATA_LICENSES.md`), once direct and once through a tenant with only that step on, at the setting
chosen from a short grid on a separate search split and frozen before the measure split runs
([`showcase.py`](showcase.py)). Answers are graded by their gold facts, the same relative rule as
the other workloads: a step whose answers lose a fact the direct answer kept shows no figure.
Steps that need your setup (a rule, a tool registry, a small window) are labelled, and steps whose
saving depends on traffic (cache repeat rate, bypass share) are shown at several rates.

```powershell
.\examples\benchmark\run.ps1 --showcase --dry-run-cost   # the bill, nothing sent, no Docker
.\examples\benchmark\run.ps1 --showcase --quick          # 6 requests per step
.\examples\benchmark\run.ps1 --showcase                  # every measure request, then report.html
```

`--model provider/model` picks the model (default: the first provider with a key in `.env`);
`--showcase-steps G05,G16` runs only those; `--showcase-answer-tokens` sets the answer budget
(default 4,000). Best cases on purpose, never blended and never added together; what a default
install saves on real sessions is the `--steps` run below.

### Savings per step and blended (`--workload steps`)

The recorded sessions above, replayed once direct and once per **arm**. Each arm is a tenant of the
same running proxy with its own `tenants.<id>.groups` overlay, so no config is rewritten between
arms. The arms and every rule below live in [`step_arms.py`](step_arms.py) and
[`step_workload.py`](step_workload.py).

```powershell
.\examples\benchmark\run.ps1 --quick --dry-run-cost   # bill per arm, nothing sent
.\examples\benchmark\run.ps1 --quick                  # two sessions per scenario, every arm
.\examples\benchmark\run.ps1 --calibrate              # chooses the recommended settings
.\examples\benchmark\run.ps1 --steps --max-spend 19   # the final run on the published set
```

(`run.sh` takes the same flags.) The launcher pins `pin_config.py --profile steps`, which writes one
tenant per arm. The key must be an **admin** key: a tenant key ignores `X-Tenant-ID`, and the run
refuses to start when the proxy answers as the wrong tenant. On a stack with strict key policy
(`BYOK_ENFORCE=true`) the arm tenants hold no provider key and are refused, so run with it off.

| Arm | What it is |
|---|---|
| `defaults` | the default install: the **out of the box** column and its blend |
| `recommended` | the settings that passed calibration, per workload class (conversation / tool and coding agents): the **recommended settings** column |
| `control` | every optimisation step off. Its billed prompt tokens must equal the direct arm's exactly, or the results are marked not publishable |
| `step-GNN` | control plus one step: its own figure. Offered every scenario; a seeded probe of five final checkpoints decides whether the step acts there, and a scenario where it does not is listed under "does not act here" |
| `step-G05` | the answer cache: pass 1 must show no hits, pass 2 repeats every request. An instrument, outside the blend |

Every step G00-G32 is listed in the results, with its figure or the reason it has none.

**Rules.** A step's figure is the provider's billed prompt tokens, direct against its own arm, over
every request of the scenario, with every provider call the proxy made counted. Beside it: on how
many requests the step acted. Quality has three verdicts from the requests where the direct arm also
answered twice: *held*, *not held* (p < 0.05, the figure is withheld and the scenario counts no
saving in the blend), or *inconclusive* (shown with its pair counts). The blend is Σ saved ÷ Σ direct
over the seven published scenarios, withheld if a pooled test over every pair says quality did not
hold. Per-step figures do not add up to the blend: steps overlap.

**Folders.** Each stage runs in `temp/steps_run/<stage>-<hash>`, named by its run manifest (model,
config, dataset, grader, arms), so a free or quick run is never resumed into a paid one.
`--report-only` rebuilds `step_results.json` and `step_results.md` from the log without a call.

**Calibration data.** `build_trajectory_dataset.py --set calibration` (long chat and coding) and
`--step-calibration` (support and both MCP scenarios), both the sessions that follow the published
ones in each source's seeded order.

### The illustrative blend (`--workload full`)

`full` also prints a **disclosed weighted average** of the reproducible parts —
`Σ wᵢ·savingᵢ` over `{cache, agentic, prose, reasoning}` — with default balanced weights
`cache=0.30 prose=0.35 agentic=0.20 reasoning=0.15`, overridable via
`--weights cache=..,agentic=..,prose=..,reasoning=..`. The weights + their citations are echoed into
`ab_results.json` under `meta.blend` (the **prose** lever = combined `rag`+`chat`+`ops` cold savings,
≈8%). There is **no authoritative token-level split of enterprise LLM traffic**, so the defaults are
labelled **ILLUSTRATIVE** — never tuned to land on a target. The blend lands **below the internal
54.1% by construction** (agentic only partially live-reproducible; recognized public prose payloads
are small/stateless); recompute it with your own weights to see the sensitivity. On OpenAI at the
default weights it prints **~32%** (31–34% across runs, inheriting the agentic lever's spread).

---

## Datasets & quality gate

Items come **verbatim** from recognized public datasets (pinned revisions + licenses in
[`DATA_LICENSES.md`](DATA_LICENSES.md)):

| Profile | Dataset | License | Grading |
|---------|---------|---------|---------|
| `rag` | HotpotQA (distractor) | CC BY-SA 4.0 | gold-answer facts |
| `chat` | MT-Bench | Apache-2.0 | LLM judge |
| `swe` | SWE-bench Lite | permissive research | gold-patch paths/symbols facts |
| `code` | HumanEval | MIT | judge / opt-in exec pass@1 |
| `reason` | GSM8K | MIT | final-numeric-answer facts |
| `agentic` | BFCL v3 multi_turn | Apache-2.0 | relative tool-trajectory (proxy vs direct) |

`public_dataset.jsonl` + `cache_schedule.json` + `agentic_dataset.jsonl` are checked in (no HF
account needed). Regenerate from source with `python build_public_dataset.py --hf`
(`pip install datasets huggingface_hub`); `build_source` in `public_dataset.meta.json` records the
provenance (`"huggingface"` = the real verbatim build, `"fixture"` = a structural placeholder to
regenerate before publishing any headline number).

**Quality gate is relative:** a record fails only if arm B (proxy) drops a required fact that arm A
(direct) had — the proxy is never penalised for a fact the direct model itself missed. The agentic
workload adds a **relative tool-trajectory gate** (the proxy arm's tool calls must cover the direct
arm's, minus forbidden). `--judge` adds an LLM-judge pass over both arms (warns if the proxy mean
drops >0.5 below direct).
`--exec-humaneval` runs HumanEval canonical tests in a subprocess for a true pass@1 (executes model
code — opt-in only).

---

## Spend caps & budget

`--max-spend-per-provider` (default **$1**) caps each provider's cumulative A+B spend;
`--max-spend` (default $10) is the overall ceiling. On a breach the provider is stopped
(`stopped_at_cap: true`) and the run exits non-zero. OpenAI-only default is ~$0.20–0.40 including
the judge; `--providers all` scales roughly linearly with configured-provider count.

Exit codes: `0` clean · `1` config error (before any spend) · `2` a quality regression occurred ·
`3` a spend cap tripped · `4` a lever the run asked for never fired · `5` incomplete (a call
raised; not a result).

**Every provider call is counted.** A request can pay for more than one call (a history summary,
a routing judge, a repair re-ask). The proxy lists them in `_token_opt.provider_calls` whenever a
request made more than one, and arm B's tokens and cost are the sum over all of them, each priced
at its own model. Before 2026-11-30 only the call that served the answer was counted.

**Two cost columns.** `cost_saving_pct` prices every input token at list price, as it always has.
`cost_saving_cache_aware_pct` applies the provider's cached-input rate (`cached_input_per_1m` in
`prices.json`) to the tokens each arm reported as read from the provider's cache. It is `null`
(unreported) when either arm reported nothing or the model has no dated cached rate; it is never
shown as zero. In an agent session the direct arm re-reads most of its prompt from cache, so the
cache-aware saving is usually the smaller of the two.

---

## Output

- **`ab_results.json`** — per provider → per workload slice (`cold`/`cache`/`agentic`/`provider_cache`) → per dataset
  + total (both arms' tokens/cost/calls/cache-hits, `token_saving_pct`, `cost_saving_pct`, facts) + a
  top-level meta block (`prices_as_of`, `seed`, `dataset_sha256`, `workload`, `providers_run`,
  `providers_skipped`, `spend_total_usd`, `stopped_at_cap`, optional `judge`, and — under
  `--workload full` — a `blend` block with the weight vector, citations, and blended result).
- **`ab_cost_log.jsonl`** — one line per pair (provider, kind, per-arm cost, cache hit).
- Console — per-workload savings + `by_profile` breakdown per provider, and (for `full`) the
  illustrative blend with its weights.

All three are gitignored (the harness + built dataset ship; per-run outputs do not).

---

## CLI reference

| Flag | Default | Meaning |
|---|---|---|
| `--providers` | `openai` | `openai` · `all` · comma list |
| `--workload` | `standard` | `standard` · `cache` · `agentic` · `full` (all + blend) · `provider-cache` (cache read/write probe, no savings figure, outside the blend) · `trajectories` (recorded agent sessions, own ranked rows, outside `full` and the blend) |
| `--weights` | `""` | override blend weights for `full`, e.g. `cache=.4,agentic=.3,prose=.2,reasoning=.1` |
| `--mode` | `both` | `cold` · `replay` · `both` (splits the `standard` workload) |
| `--proxy-url` | `http://localhost:4000` (or `PROXY_URL`) | arm B endpoint |
| `--api-key` | `PROXY_API_KEY` | proxy tenant key `tok-…` |
| `--tenant` | `BENCHMARK_TENANT` | `X-Tenant-ID`; **omit for tenant self-verify** |
| `--prices` | `prices.json` | price table path |
| `--max-spend-per-provider` | `1.0` | per-provider USD cap |
| `--max-spend` | `10.0` | overall USD ceiling |
| `--limit` | `0` (all) | cap trace length per provider |
| `--judge` | off | LLM-judge both arms |
| `--exec-humaneval` | off | run HumanEval tests (executes model code) |
| `--require-direct` | off | hard-fail if a selected provider has no direct-arm key |
| `--no-cache-flush` | off | don't attempt a local cache flush (always for remote) |
| `--timeout` | `180` | per-request timeout (s) |
| `--scenarios` | all built | `trajectories`: comma list of scenario profiles |
| `--passes` | `1` | `trajectories`: proxy-arm passes (the median is reported) |
| `--config-arm` | `defaults` | `trajectories`: a label for the proxy config being measured (`pin_config.py --profile` name) |
| `--workers` | `4` | `trajectories`: sessions replayed in parallel |
| `--run-dir` | `temp/trajectory_run/` | `trajectories`: resumable run log and results |
| `--report-only` | off | `trajectories`: no calls; rebuild the results from the run log |
| `--showcase-stage` | `measure` | `showcase`: `search` · `measure` · `quick` |
| `--showcase-steps` | all | `showcase`: comma list of steps to run |
| `--showcase-answer-tokens` | `4000` | `showcase`: answer budget per request |
| `--model` / `--provider` | first provider with a key | `showcase`: the model under test and its provider |

---

## Tenant self-verify

Onboarded on a live proxy and want to preview savings before first prod traffic? Use `verify.sh`
/ `verify.ps1` — remote, no Docker, makes its own venv, always a **true A/B** (so it **requires
your own provider key**; onboarding never gives you one, BYOK tenants already have theirs). Only
the bundled **public** dataset is sent to the provider — never your data.

```bash
git clone https://github.com/cbeyondcloud/TokenLean.git
cd TokenLean/examples/benchmark
./verify.sh --proxy-url https://<your-proxy>.run.app --api-key tok-... --provider-key sk-...
```

See also [`../../docs/client-onboarding.md`](../../docs/client-onboarding.md).

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| "no runnable providers" | No provider key in the environment. Export `OPENAI_API_KEY` / `LLM_KEY_<P>`, or use a launcher that loads `.env`. |
| `--providers all` only ran OpenAI | Other keys weren't in the environment. Put them in `.env` and use `run.sh --ab`, or `export` them before a direct `run_ab.py` call. |
| "provider … has no direct-arm credentials" | `--require-direct` (tenant flow) with a missing key — supply `--provider-key` or the provider's env vars. |
| "no price for model …" | The routed/mapped model isn't in `prices.json`. Add it (never priced at $0 silently). |
| non-OpenAI results look wrong / came back from `gpt-4o-mini` | G06 rerouted the request. Let the launcher **pin** (don't pass `--no-pin-config`) so it sets that provider's routing tiers, or set the live stack's `G6_routing` tiers to the target provider. |
| azure/bedrock skipped | Missing extras — set `AZURE_API_BASE`, or `AWS_SECRET_ACCESS_KEY` + `AWS_REGION_NAME`. |
| exit 3 | A spend cap tripped — raise `--max-spend-per-provider` / `--max-spend` or lower `--limit`. |
| exit 4 | `--compress-user` was requested but the compression group recorded no step on any prose record. The run measured the DEFAULT side; do not publish it as the compressed side. Usually the LLMLingua sidecar is unreachable from the proxy (`groups.G1_compression.sidecar_url`). |
| exit 5 | At least one A/B pair raised (e.g. the proxy restarted mid-run) and was not measured. `ab_results.json` says `"complete": false` and lists them in `errored_pairs`. Not a result — fix the cause and re-run. (Before 2026-09-18 this printed ERROR per pair and exited 0.) |
| exit 1, "did not serve the warm-up request" | Nothing answered `/health`, or the one unmeasured warm-up request failed. Nothing was measured. Check the stack (`docker compose logs proxy`) and the `--proxy-url`. |
