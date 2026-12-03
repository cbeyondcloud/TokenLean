# Dataset licenses & attribution

The A/B benchmark (`run_ab.py`) runs items pulled **verbatim** from recognized-standard
public datasets. We invent no question content. This file records each source, its
pinned revision, and its license. The **code** in this repo is Apache-2.0; the **data**
below is distributed under its own license, which coexists with (and is not overridden
by) the code license.

`build_public_dataset.py --hf` reads each corpus at the pinned revision. The checked-in
`public_dataset.jsonl` records its provenance in `public_dataset.meta.json`
(`build_source: "huggingface"` = the real verbatim build; `"fixture"` = a structural
placeholder from the offline sample that must be regenerated from Hugging Face before
publishing any headline number).

| Profile | Dataset | Hugging Face id | Revision | License | Grading |
|---------|---------|-----------------|----------|---------|---------|
| `rag` | HotpotQA (distractor) | `hotpotqa/hotpot_qa` | `main` (*pin a sha before publish*) | CC BY-SA 4.0 | gold-answer facts |
| `chat` | MT-Bench | `HuggingFaceH4/mt_bench_prompts` | `main` (*pin a sha before publish*) | Apache-2.0 | LLM judge |
| `swe` | SWE-bench Lite | `princeton-nlp/SWE-bench_Lite` | `main` (*pin a sha before publish*) | permissive research use | gold-patch paths/symbols facts |
| `code` | HumanEval | `openai/openai_humaneval` | `main` (*pin a sha before publish*) | MIT | judge / opt-in exec pass@1 |
| `reason` | GSM8K | `openai/gsm8k` (`main` config) | `main` (*pin a sha before publish*) | MIT | final-numeric-answer facts |
| `agentic` | BFCL v3 multi_turn (schemas + first user turn); **`tool_results` are ours** | `gorilla-llm/Berkeley-Function-Calling-Leaderboard` | `main` (*pin a sha before publish*) | Apache-2.0 | relative tool-trajectory (proxy vs direct arm) |
| `ops` | **production-shaped (NOT a recognized benchmark)** — `ops_seed.jsonl`, this repo | n/a | Apache-2.0 (this repo) | relative gold-fact substrings |
| `provider_cache` | HotpotQA (distractor) paragraphs + questions, **re-assembled** into one shared dossier by `build_provider_cache_dataset.py`; **the instruction header above the dossier is ours** | *(none — derived offline from the checked-in `rag` items, no download)* | CC BY-SA 4.0 (HotpotQA) | gold-answer facts (inherited unchanged from the source item) |

> Replace *"pin before publish"* with the actual commit sha printed by `datasets` at
> build time, and mirror it into `build_public_dataset.py:PINNED` + `public_dataset.meta.json`.

## Recorded agent sessions (`--workload trajectories`)

`build_trajectory_dataset.py` fetches these at the pinned revisions and normalises them to OpenAI
chat format. The built file is **not** redistributed here: only `trajectory_manifest.json` is
checked in (session ids, the steps replayed, token counts, and the sha256 of the built file).
System prompts, tool definitions, tool results and conversations are the datasets' own.

| Profile | Dataset | Host and revision | License | What is used | Grading |
|---------|---------|-------------------|---------|--------------|---------|
| `traj_code_openhands`, `traj_code_long` | SWE-rebench OpenHands trajectories | Hugging Face `nebius/SWE-rebench-openhands-trajectories` @ `35455389ab51` | CC BY 4.0 | resolved sessions; messages; `tools.json` | next step |
| `traj_code_sweagent` | SWE-smith trajectories (`tool` split) | Hugging Face `SWE-bench/SWE-smith-trajectories` @ `08e109b4a59e` | MIT | resolved sessions that use native tool calls (many in this split write each call as text and are left out) | next step |
| (tools for the row above) | SWE-agent | GitHub `SWE-agent/SWE-agent` @ `3ea751c087f3` | MIT | `tools/edit_anthropic/config.yaml`, `tools/submit/config.yaml`; the `bash` tool is transcribed from `sweagent/tools/commands.py` | n/a |
| `traj_support` | tau-bench historical trajectories (gpt-4o, retail and airline) | GitHub `sierra-research/tau-bench` @ `59a200c6d575` | MIT | reward-1 episodes, one per task; policy prompt; tool definitions read from each tool's `get_info()` literal | next step |
| `traj_mcp_task_tools`, `traj_mcp_all_tools` | Toucan-1.5M (`Kimi-K2` subset, one shard) | Hugging Face `Agent-Ark/Toucan-1.5M` @ `0df3cf37f2ab` | Apache-2.0 | messages and each row's MCP tool definitions. The user questions in this dataset are LLM-written; the tool calls and results are real | next step |
| `traj_longmem` | LongMemEval (S, cleaned) | Hugging Face `xiaowu0162/longmemeval-cleaned` @ `98d7416c24c7` | MIT | chat histories, questions, gold answers; abstention questions left out | gold answer (judge) |

Attribution: *SWE-rebench* (Nebius); *SWE-smith* and *SWE-agent* (Yang et al., Princeton/Stanford);
*tau-bench* (Yao et al., Sierra); *Toucan* (Xu et al.); *LongMemEval* (Wu et al., 2024).

**Calibration sets** (`--set calibration`, `--set heldout`, `--step-calibration`) come from the same
sources, revisions and licences as the rows above: the sessions that follow the published ones in each
source's seeded order, so none is in the published set. `--step-calibration` covers `traj_support`
and both MCP rows (10 sessions each) for the per-step benchmark's recommended settings.

**Looked at and left out**, so the gap is on the record: `ScaleAI/MCP-Atlas` (CC BY 4.0, but it
publishes no tool definitions, so the request an agent sends cannot be rebuilt); tau2-bench result
files (no tool definitions either); ITBench-Trajectories (non-commercial); BrowseComp-Plus
trajectories (no licence); GAIA (gated); `Salesforce/APIGen-MT-5k`, LoCoMo, WebLINX
(non-commercial). Ops/incident agents and deep-research agents are therefore **not measured**.

## Showcase sets (`--workload showcase`)

`showcase/<step>.jsonl` is **written in-house** by `build_showcase.py`, one set per proxy step,
each built to be the kind of traffic that step acts on (long pasted documents for prompt
compression, repeated questions for the answer cache, and so on). It is not drawn from any
public benchmark and is not presented as one: every figure from it is labelled "on traffic
built for this step". Apache-2.0 (this repo). The generator is seeded; `showcase/MANIFEST.json`
holds each file's sha256, and `build_showcase.py --check` confirms the files match the seed.

## Share-alike / attribution notices

- **HotpotQA (CC BY-SA 4.0):** © the HotpotQA authors (Yang, Qi, Zhang et al.). The
  `distractor` setting ships each question with 10 paragraphs (2 gold + 8 distractors),
  which we stuff verbatim into one multi-document retrieval context — production-realistic
  RAG (~1–2k tokens) so the cold-floor compression lever actually fires. Derivative
  distributions of HotpotQA text — including `public_dataset.jsonl` when built from it —
  are licensed **CC BY-SA 4.0**. Attribution: *"HotpotQA: A Dataset for Diverse,
  Explainable Multi-hop Question Answering"*, Yang, Qi, Zhang, Bengio, Cohen, Salakhutdinov,
  Manning (2018).
- **MT-Bench (Apache-2.0):** from LMSYS FastChat. Attribution: *"Judging LLM-as-a-Judge
  with MT-Bench and Chatbot Arena"*, Zheng et al. (2023).
- **SWE-bench Lite:** from *"SWE-bench: Can Language Models Resolve Real-World GitHub
  Issues?"*, Jimenez et al. (2024). The underlying repositories carry their own OSS
  licenses; we ship only issue text + bounded code-context excerpts for measurement.
- **HumanEval (MIT):** © OpenAI. Attribution: *"Evaluating Large Language Models Trained
  on Code"*, Chen et al. (2021).
- **GSM8K (MIT):** © OpenAI. Attribution: *"Training Verifiers to Solve Math Word
  Problems"*, Cobbe et al. (2021).
- **BFCL v3 multi_turn (Apache-2.0):** Berkeley Function Calling Leaderboard, Gorilla team
  (Patil, Mao et al.), UC Berkeley. Only the **tool schemas** (`multi_turn_func_doc`) and the
  **first user turn** of each task are bundled, verbatim, in `agentic_dataset.jsonl`
  (`build_agentic_dataset.py`). The system prompt is disclosed harness scaffolding, and the
  **`tool_results` are OURS, not BFCL's** — BFCL ships tool schemas and user turns but no result
  payloads, so whatever the loop hands back is authored here either way. They are generated
  deterministically from each tool's own schema and **size-capped to the band the internal
  agentic dataset uses for the same job** (median ≈243 chars, ceiling 1,794). Until 2026-09-10
  they were a twelve-token `{"status": "success", "detail": "<name> completed"}`, which left the
  request-side structured-pruning lever nothing to act on and reduced this slice to catalogue
  pruning alone; a tool result re-enters the prompt on every later turn, which is where much of
  a real agent's context sits. The cap is the honesty control — larger mocks would raise the
  measured percentage without representing anything real. Regenerate them offline with
  `build_agentic_dataset.py --results-only`. The live A/B still does **not** attempt tool-output
  projection (G14/G15), which is response-side and not live-reproducible.
  Each task's catalogue is its own BFCL `involved_classes` toolset (verbatim, 18–39 tools),
  from which G08/G16 prune the tools irrelevant to the turn; every tool the direct arm actually
  calls is protected by the relative tool-trajectory gate, so pruning can never mask a dropped
  required tool.
- **`ops` (production-shaped — NOT a recognized public benchmark):** the `ops` profile is the one
  deliberately non-recognized source. It bundles verbose DevOps/support payloads (pasted JSON,
  logs, config) in `ops_seed.jsonl` (Apache-2.0, this repo), adapted from the single-arm harness
  (`dataset.jsonl`, itself already published in the single-arm result). It exists because the
  recognized Q&A profiles are too small/stateless to exercise the **structured-pruning (G19)** and
  **dedup (G22)** levers on a first-ask; `ops` is where those fire. It is **facts-gated** (relative)
  and disclosed as production-shaped in `public_dataset.meta.json` (`ops_profile`). We report
  whatever it yields; we do not tune it to a target.

## Deliberately excluded

- **LMSYS-Chat-1M** — the recognized *real-traffic* dataset (natural repeats, ideal for
  cache realism) is **not** bundled: its click-through **non-commercial** research license
  and residual PII are incompatible with an Apache-2.0, commercially-offered repo. It may
  only ever be an opt-in a verifier fetches and accepts terms for themselves.
