#!/usr/bin/env python3
"""Showcase: what each proxy step saves on traffic built for it.

``run_ab.py --workload showcase`` sends each step's set in ``showcase/`` (written in-house
for that step by ``build_showcase.py``) once directly to the provider, twice in fact, and once
through a proxy tenant that has every optimisation off except that one step, at a chosen
setting. It reports, per step:

* the input-token saving on that set, over every request of it, with "acted on N of M";
* whether answers kept their facts: a fact the direct answer had and the proxy's answer
  lacks counts against the step, beyond what a second direct answer of the same request
  drops on its own (the model's own run-to-run noise);
* the setup the step needs from you, where it needs any;
* for a step whose saving depends on the traffic mix, the figure for each kind of request.

These are best cases by construction and are labelled so. They are never added together or
blended with anything: each is one step on its own traffic.

Stages:
  search   the first items of each set, every setting in the step's grid. Picks, per step,
           the highest-saving setting that keeps the facts. Frozen into ``FROZEN`` by hand.
  measure  the remaining items, the frozen setting. This is the published figure.
  quick    the first QUICK measure items, the frozen setting. For a first look.

Any provider: the model is whichever provider key is configured (``pick_model``), or
``--model``. Summaries the proxy writes (history, context budget) use the same model, and
routing is off in every arm, so no request is sent to a model you did not choose.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import step_arms as sa  # noqa: E402

DATA = HERE / "showcase"
RUN_BASE = HERE / "temp" / "showcase_run"
REPORT_JSON = "showcase_results.json"
REGISTRY_FILE = "config/benchmark-showcase-tool-registry.yaml"   # path the proxy reads
STAGES = ("search", "measure", "quick")
QUICK = 6
# Room for the answer: some models reason before answering and would otherwise return
# nothing, which leaves no facts to check.
# Answer budget per request. 4,000 since 2026-12-05 (#234): at 1,000 two reasoning models ran out
# before 7 answers began. A budget is a ceiling; providers bill only the tokens written.
ANSWER_TOKENS = 4000
# Runs before #234 were keyed without the budget, all at 1,000. Every other budget is in the key,
# so a run never reuses calls logged at a different budget.
LEGACY_KEY_BUDGET = 1000
AGENT_LOOP_ROUNDS = 2
EXIT_OK, EXIT_SPEND, EXIT_INCOMPLETE = 0, 3, 5
OUTPUT_TOKENS = 120          # estimate per call, for the cost preview


# --------------------------------------------------------------------------- #
# What each step is shown on
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Showcase:
    code: str
    traffic: str                    # what the set is
    setup: str = ""                 # what a customer must configure for the step to act
    grid: dict = field(default_factory=dict)   # {label: {config_key: settings}}
    regime: str = ""                # item field whose values split the figure
    regime_labels: dict = field(default_factory=dict)
    sequential: bool = False        # run in order, one at a time (the cache)
    agent_loop: bool = False        # send a proxy-run tool result back, as an agent would
    switches: tuple = (("x_no_cache", True), ("x_jit_retrieval", False))
    extra_on: tuple = ()            # other groups the step needs switched on
    note: str = ""


ORDER_RULE = {
    "name": "order-status", "rule_id": "showcase-order-status", "category": "order",
    "confidence_threshold": 0.5, "keywords": ["order", "track"],
    "patterns": [r"order\s*#?\s*\d+"],
    "static_response": ("You can track that order under Account > Orders. Orders ship within "
                        "2 business days of purchase."),
}
SUMMARY_MODEL = "{model}"          # replaced by the model under test
SHOWCASE_WINDOW = 12000

SHOWCASES = {s.code: s for s in (
    Showcase("G01", "long documents pasted into the question",
             note="user-message compression is off by default; the setting turns it on",
             grid={f"ratio-{r}": {"G1_compression": {"compress_user_messages": True,
                                                     "compression_ratio_target": r}}
                   for r in (0.5, 0.7, 0.85)}),
    Showcase("G04", "support questions, half of them order-status lookups",
             setup="a bypass rule with a fixed answer for order-status questions",
             grid={"rule": {"G4_bypass": {"database_first": False, "rules": [ORDER_RULE]}}},
             regime="kind", regime_labels={"rule": "order-status (answered by the rule)",
                                           "other": "other questions"}),
    Showcase("G05", "FAQ questions, each asked three times (twice word for word, once reworded)",
             grid={f"semantic-{t}": {"G5_cache": {"l2_similarity_threshold": t}}
                   for t in (0.95, 0.90)},
             regime="repeat", regime_labels={"0": "first time asked", "1": "asked again word for word",
                                             "2": "asked again, reworded"},
             sequential=True, switches=(("x_jit_retrieval", False),),
             note="the saving is your repeat rate times the per-repeat figure"),
    Showcase("G08", "an agent offered 40 tools, each request needing one",
             setup="a tool registry tagging each tool with what it is for",
             grid={"registry": {"G8_tools": {"registry_path": REGISTRY_FILE}},
                   "registry+short-descriptions": {"G8_tools": {"registry_path": REGISTRY_FILE,
                                                                "compress_descriptions": True}}}),
    Showcase("G10", "long chats asking about something agreed early on",
             sequential=True,
             note="history compaction ships at 0%; the setting is the share of history summarised",
             grid={f"share-{p}": {"G10_memory": {"compact_pct": p, "summary_model": SUMMARY_MODEL}}
                   for p in (25, 50)}),
    Showcase("G13", "a table of records pasted as JSON",
             grid={"auto-detect": {"G13_batch": {"toon_auto_detect": True}}}),
    Showcase("G16", "an agent offered 42 tools with a long operating policy",
             grid={f"max-{m}": {"G16_agent_arch": {"max_tools_per_agent": m,
                                                   "system_prompt_overflow": "compact"}}
                   for m in (10, 20)}),
    Showcase("G19", "a large JSON tool result earlier in the chat",
             grid={"shipped": {}}),
    Showcase("G22", "chats where the user re-sent a message several times",
             grid={f"threshold-{t}": {"g22_deduplication": {"dedup_threshold": t}}
                   for t in (0.92, 0.85)}),
    Showcase("G26", "very long chats that fill most of the model's window",
             sequential=True,
             setup=f"the model's context window set to {SHOWCASE_WINDOW:,} tokens, so the "
                   "chats fill it as they would a real window",
             grid={f"at-{p}": {"G26_context_budget": {
                 "compact_at_pct": p, "default_context_window": SHOWCASE_WINDOW,
                 "summary_model": SUMMARY_MODEL}}
                 for p in (85, 70)}),
    Showcase("G28", "large tool results kept in the chat; some questions need a detail",
             sequential=True, agent_loop=True,
             setup="context reuse switched on, with the proxy fetching references back itself",
             grid={"on": {"G28_ccr": {"require_proven_resolver": False}}},
             extra_on=("G15_server_compute",),
             regime="needs_detail", regime_labels={"True": "needs a detail from the result",
                                                   "False": "needs only the overall picture"}),
)}
STEP_ORDER = tuple(SHOWCASES)

# Not shown, with the reason the report prints.
NOT_SHOWN = {
    "G06": "routing changes which model answers, not how many tokens are sent; it needs a "
           "more expensive model to route down from",
    "G21": "it improves the provider's own prompt-cache hits, which only a cost comparison on "
           "a provider with a prompt cache shows (see the provider-cache workload)",
    "G11": "changes output only", "G12": "acts on reasoning models only",
    "G25": "acts on reasoning models only",
}

# FROZEN after the search stage, before any published figure: {step: grid label or None}.
# None = no setting kept the facts on the search items; the step is shown with no figure.
# Chosen by the search stage on the search split (2026-12-03, openrouter/deepseek/
# deepseek-v4.1-flash-1017, $0.03): per step, the highest-saving setting that kept every fact.
# None = no setting both saved tokens and kept the facts; the step is reported with the reason.
# G16 re-searched 2026-12-03 on its v2 set after the #230 fix ($0.02): max-10 and max-20 both
# 7.4% (system-prompt compaction only; no request matched enough tools' words to prune).
# G08 re-searched 2026-12-09 on its v2 set (#229, $0.01): registry 74.6% kept the facts; adding
# short descriptions (75.0%) lost one more than direct, so the earlier choice no longer holds.
# The model the frozen settings were chosen on. A figure holds only for the model it was measured
# on: on other models some of these settings lost facts (#233), so the report names both.
FROZEN_ON = "openrouter/deepseek/deepseek-v4.1-flash-1017"
FROZEN: dict = {"G01": "ratio-0.85", "G04": "rule", "G05": "semantic-0.95",
                "G08": "registry", "G10": None, "G13": "auto-detect",
                "G16": "max-10", "G19": "shipped", "G22": "threshold-0.92", "G26": "at-70",
                "G28": None}
NO_SETTING = {
    "G10": "no setting saved tokens on these chats: the summary of older turns is written "
           "again on every request, so at 25% and 50% the proxy sent 31% and 55% more than "
           "direct (search, 2026-12-03)",
    "G28": "the model fetched the stored block back on every turn, so with the fetch counted "
           "the proxy sent 76% more than direct (search, 2026-12-03); it saves only where "
           "most turns do not need the stored detail",
}


def tenant_for(step: str, label: str) -> str:
    return sa.tenant_id(f"show-{step.lower()}-{re.sub(r'[^a-z0-9]+', '-', label.lower())}"[:58])


def _fill(obj, model: str):
    if isinstance(obj, dict):
        return {k: _fill(v, model) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_fill(v, model) for v in obj]
    return model if obj == SUMMARY_MODEL else obj


def overlay(step: str, label: str, model: str) -> dict:
    """``tenants.<id>.groups`` for one step at one setting: every optimisation off, the step
    on with its setting, and any group it needs to run."""
    s = SHOWCASES[step]
    out = sa.control_overlay()
    key = sa.STEPS[step].config_key
    for k, v in _fill(s.grid[label], model).items():
        out[k] = {**out.get(k, {}), **v}
    out[key] = {**out.get(key, {}), "enabled": True}
    if step == "G26":
        # Keyed by the model under test: the window table is matched before the default.
        out[key]["model_context_window"] = {model: SHOWCASE_WINDOW}
    for k in s.extra_on:
        out[k] = {**out.get(k, {}), "enabled": True}
    return out


def tenants_block(model: str) -> dict:
    return {tenant_for(step, label): {"groups": overlay(step, label, model)}
            for step, s in SHOWCASES.items() for label in s.grid}


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
EXTRA_PROVIDERS = {
    "openrouter": {"model": "openrouter/openai/gpt-4o-mini", "litellm": "openrouter/openai/gpt-4o-mini",
                   "key_env": "OPENROUTER_API_KEY", "routes": []},
}


def providers() -> dict:
    import run_ab as ab
    return {**ab.PROVIDER_MODELS, **EXTRA_PROVIDERS}


def pick_model(env: dict, model: str = "", provider: str = "") -> dict:
    """{provider, proxy, direct, key_env} for the run, or {error}.

    ``model`` wins when given (``provider/model`` or a bare name of the given provider);
    otherwise the first provider with a key in the environment, at its default model."""
    table = providers()
    if model:
        prov = provider or (model.split("/", 1)[0] if "/" in model and model.split("/", 1)[0] in table
                            else _guess_provider(model, table))
        if prov not in table:
            return {"error": f"cannot tell which provider serves {model!r}; pass --provider"}
        proxy_model = model
        if prov not in ("openai", "openrouter", "groq", "bedrock", "azure", "opencode", "xai",
                        "deepseek") and model.startswith(prov + "/"):
            proxy_model = model.split("/", 1)[1]
        direct = model if "/" in model else (model if prov == "openai" else f"{prov}/{model}")
        spec = table[prov]
        return {"provider": prov, "proxy": proxy_model, "direct": direct,
                "key_env": spec["key_env"], "api_base": spec.get("api_base")}
    for prov, spec in table.items():
        if provider and prov != provider:
            continue
        if env.get(spec["key_env"]) or env.get(f"LLM_KEY_{prov.upper()}"):
            return {"provider": prov, "proxy": spec["model"], "direct": spec["litellm"],
                    "key_env": spec["key_env"], "api_base": spec.get("api_base")}
    return {"error": "no provider key found: set LLM_KEY_<PROVIDER> in .env (e.g. LLM_KEY_OPENAI)"}


def _guess_provider(model: str, table: dict) -> str:
    low = model.lower()
    for prefix, prov in (("gpt", "openai"), ("o1", "openai"), ("o3", "openai"), ("o4", "openai"),
                         ("claude", "anthropic"), ("gemini", "gemini"), ("mistral", "mistral"),
                         ("ministral", "mistral"), ("command", "cohere"), ("grok", "xai"),
                         ("deepseek", "deepseek")):
        if low.startswith(prefix):
            return prov
    return ""


def mirror_key(choice: dict, env: dict) -> None:
    """litellm reads the provider's native variable; mirror LLM_KEY_<P> into it."""
    native = choice["key_env"]
    if not env.get(native):
        val = env.get(f"LLM_KEY_{choice['provider'].upper()}")
        if val:
            os.environ[native] = val


# --------------------------------------------------------------------------- #
# Prices: prices.json, then litellm's own table; unknown = cost not shown
# --------------------------------------------------------------------------- #
def price_of(model: str, prices: dict):
    """(input $/1M, output $/1M) or None."""
    import run_ab as ab
    try:
        row = ab._price_row(model, prices)
        return row["input_per_1m"], row["output_per_1m"]
    except KeyError:
        pass
    try:
        import litellm
        table = litellm.model_cost
        for name in (model, model.split("/", 1)[-1], model.rsplit("/", 1)[-1]):
            row = table.get(name)
            if row and row.get("input_cost_per_token") is not None:
                return (row["input_cost_per_token"] * 1e6, row.get("output_cost_per_token", 0) * 1e6)
    except Exception:  # noqa: BLE001
        pass
    return None


def cost(rate, prompt: int, completion: int):
    if rate is None:
        return None
    return (prompt * rate[0] + completion * rate[1]) / 1e6


# --------------------------------------------------------------------------- #
# Data
# --------------------------------------------------------------------------- #
def load_sets() -> tuple:
    """({step: [item]}, manifest hash). Refuses files that differ from the manifest."""
    manifest = json.loads((DATA / "MANIFEST.json").read_text(encoding="utf-8"))
    sets = {}
    for step in STEP_ORDER:
        path = DATA / f"{step}.jsonl"
        text = path.read_text(encoding="utf-8")
        if hashlib.sha256(text.encode("utf-8")).hexdigest() != manifest["files"][f"{step}.jsonl"]:
            raise ValueError(f"{path.name} differs from showcase/MANIFEST.json: rebuild with "
                             "build_showcase.py")
        sets[step] = [json.loads(ln) for ln in text.splitlines() if ln.strip()]
    digest = hashlib.sha256(json.dumps(manifest["files"], sort_keys=True).encode()).hexdigest()
    return sets, digest[:12]


def stage_items(items: list, stage: str) -> list:
    if stage == "search":
        return [i for i in items if i["split"] == "search"]
    measure = [i for i in items if i["split"] == "measure"]
    return measure[:QUICK] if stage == "quick" else measure


def arms_for(stage: str, frozen: dict | None = None, steps=None) -> list:
    """[(step, label)] the stage runs, in order; ``steps`` limits it to those steps."""
    frozen = FROZEN if frozen is None else frozen
    out = []
    for step, s in SHOWCASES.items():
        if steps and step not in steps:
            continue
        if stage == "search":
            out += [(step, label) for label in s.grid]
        elif frozen.get(step):
            out.append((step, frozen[step]))
        elif step not in frozen:
            out.append((step, next(iter(s.grid))))     # not searched yet: first setting
    return out


# --------------------------------------------------------------------------- #
# Grading
# --------------------------------------------------------------------------- #
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_WORD = re.compile(r"[a-z]+")
_LINK = r"\s*(?:of|is|was|at|:|=)?\s*"
# Words that join a field to its value; never evidence that two phrases name the same field.
_JOINERS = {"a", "an", "and", "at", "by", "for", "in", "is", "of", "on", "the", "to", "was", "with"}


def _question(item: dict) -> str:
    for m in reversed(item.get("messages") or []):
        if m.get("role") == "user" and isinstance(m.get("content"), str):
            return m["content"]
    return ""


def _in_question_wording(item: dict, answer: str) -> dict:
    """{fact index: matched text} for number facts the answer gives in the question's own
    wording (#235).

    A fact listed as variants of one number ("20%", "cpu_pct 20", ...) also counts when the
    answer writes that number straight after the words the question used for the field
    ("What is the CPU use ..." -> "a CPU use of 20"). Those words must share a word with the
    fact's own variants, so the number has to be attached to that field, not another."""
    q_words = _WORD.findall(_question(item).lower())
    text = (answer or "").lower()
    found = {}
    for i, fact in enumerate(item.get("expected_facts") or []):
        if not isinstance(fact, (list, tuple)) or not fact:
            continue
        nums = set.intersection(*(set(_NUM.findall(str(v))) for v in fact))
        field = {w for v in fact for w in _WORD.findall(str(v).lower().replace("_", " "))} - _JOINERS
        if len(nums) != 1 or not field:
            continue
        num = re.escape(next(iter(nums)))
        for size in (3, 2, 1):
            for k in range(len(q_words) - size + 1):
                gram = q_words[k:k + size]
                if i in found or not field & set(gram):
                    continue
                pat = r"\b" + r"\s+".join(map(re.escape, gram)) + _LINK + num + r"(?![\d.,]*\d)"
                m = re.search(pat, text)
                if m:
                    found[i] = m.group(0)
    return found


def _graded_facts(item: dict, *answers: str) -> dict:
    """The item, with each number fact that an answer gives in the question's own wording
    widened to accept that wording. The same rule applies to both arms."""
    facts = [list(f) if isinstance(f, (list, tuple)) else f for f in item.get("expected_facts") or []]
    for ans in answers:
        for i, said in _in_question_wording(item, ans).items():
            if said not in facts[i]:
                facts[i].append(said)
    return dict(item, expected_facts=facts)


def lost_facts(item: dict, reference: dict, other: dict) -> int:
    """How many facts ``reference`` had that ``other`` lacks (tool: the expected tool)."""
    if item.get("expected_tool"):
        want = item["expected_tool"]
        had = want in _tool_names(reference)
        return int(had and want not in _tool_names(other))
    from run_ab import relative_facts_gate
    ref, oth = reference.get("content") or "", other.get("content") or ""
    g = relative_facts_gate(_graded_facts(item, ref, oth), ref, oth)
    return len(g.get("regressed") or []) if g.get("graded") else 0


def _checkable(item: dict, direct: dict) -> bool:
    """The item carries a check and the direct answer gave something to check."""
    if item.get("expected_tool"):
        return True
    return bool(item.get("expected_facts")) and bool((direct.get("content") or "").strip())


def _tool_names(rec: dict) -> set:
    return {(t.get("function") or {}).get("name") for t in (rec.get("tool_calls") or [])}


def acted(rec: dict, step: str) -> bool:
    if step == "G05":
        return bool(rec.get("cache_hit"))
    if step == "G04":
        return bool(rec.get("bypassed"))
    return int((rec.get("step_savings") or {}).get(step) or 0) > 0


def summarise(step: str, label: str, items: list, calls: dict, rate) -> dict:
    """One row of the results for a step at one setting."""
    s = SHOWCASES[step]
    d_pt = p_pt = d_ct = p_ct = 0
    n = acted_n = lost = noise = missing = checked = 0
    regimes: dict = {}
    for it in items:
        d = calls.get(("direct", it["id"]))
        d2 = calls.get(("direct2", it["id"]))
        p = calls.get((f"{step}:{label}", it["id"]))
        if not (d and p and d2) or d.get("error") or p.get("error") or d2.get("error"):
            missing += 1
            continue
        n += 1
        d_pt += d["prompt_tokens"]
        p_pt += p["prompt_tokens"]
        d_ct += d["completion_tokens"]
        p_ct += p["completion_tokens"]
        acted_n += acted(p, step)
        checked += _checkable(it, d)
        lost += lost_facts(it, d, p)
        noise += lost_facts(it, d, d2)
        if s.regime:
            key = str(it.get(s.regime))
            r = regimes.setdefault(key, [0, 0])
            r[0] += d["prompt_tokens"]
            r[1] += p["prompt_tokens"]
    saving = round(100 * (d_pt - p_pt) / d_pt, 1) if d_pt else None
    # A fact can only be lost if the direct answer had it: with no checkable answer the step
    # has shown nothing about quality, so it gets no figure.
    held = lost <= noise and checked > 0
    row = {"step": step, "label": label, "requests": n, "missing": missing, "acted": acted_n,
           "direct_prompt": d_pt, "proxy_prompt": p_pt, "direct_completion": d_ct,
           "proxy_completion": p_ct, "saving_pct": saving, "facts_lost": lost,
           "facts_lost_direct_repeat": noise, "checked": checked, "held": held,
           "cost_direct": cost(rate, d_pt, d_ct), "cost_proxy": cost(rate, p_pt, p_ct)}
    if s.regime:
        row["regimes"] = {s.regime_labels.get(k, k): (round(100 * (a - b) / a, 1) if a else None)
                          for k, (a, b) in sorted(regimes.items())}
    return row


def choose(rows: list) -> dict:
    """{step: label or None}: the highest-saving setting that kept the facts."""
    out = {}
    for step in STEP_ORDER:
        mine = [r for r in rows if r["step"] == step and r["requests"]]
        ok = [r for r in mine if r["held"] and (r["saving_pct"] or 0) > 0]
        out[step] = max(ok, key=lambda r: r["saving_pct"])["label"] if ok else None
    return out


# --------------------------------------------------------------------------- #
# Calls
# --------------------------------------------------------------------------- #
def _log_key(kind: str, item_id: str) -> str:
    return f"{kind}|{item_id}"


def load_calls(path: Path) -> dict:
    out = {}
    if path.exists():
        for ln in path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                r = json.loads(ln)
                if not r.get("error"):
                    out[(r["kind"], r["id"])] = r
    return out


def _direct(choice, item, env):
    import run_ab as ab
    r = ab.call_direct(choice["direct"], item["messages"], item.get("max_tokens", ANSWER_TOKENS),
                       tools=item.get("tools"), api_base=choice.get("api_base"),
                       api_key=(env.get(choice["key_env"]) if choice.get("api_base") else None))
    return {k: r[k] for k in ("content", "prompt_tokens", "completion_tokens", "tool_calls")}


def _proxy(args, choice, item, tenant, switches, agent_loop=False):
    """One request through the proxy. With ``agent_loop``, a tool the proxy ran itself (context
    reuse's retrieve) is sent back with its result and the request repeated, as the caller's
    agent loop would; every call's tokens count."""
    import run_ab as ab
    messages = list(item["messages"])
    total = {"prompt_tokens": 0, "completion_tokens": 0, "rounds": 0}
    saved: dict = {}
    for _ in range(1 + (AGENT_LOOP_ROUNDS if agent_loop else 0)):
        r = ab.call_proxy(args.proxy_url, args.api_key, choice["proxy"], messages,
                          item.get("max_tokens", ANSWER_TOKENS), dict(switches), tenant,
                          args.timeout, tools=item.get("tools"))
        total["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
        total["completion_tokens"] += int(r.get("completion_tokens") or 0)
        total["rounds"] += 1
        for g, v in (r.get("step_savings") or {}).items():
            saved[g] = saved.get(g, 0) + int(v or 0)
        ran = [t for t in (r.get("tool_calls") or []) if "result" in t["function"]]
        if not (agent_loop and ran):
            break
        messages += [{"role": "assistant", "content": r.get("content") or None,
                      "tool_calls": [{"id": t["id"], "type": "function",
                                      "function": {"name": t["function"]["name"],
                                                   "arguments": t["function"]["arguments"]}}
                                     for t in r["tool_calls"]]}]
        for t in r["tool_calls"]:
            res = t["function"].get("result")
            text = res.get("text") if isinstance(res, dict) and "text" in res else json.dumps(res)
            messages.append({"role": "tool", "tool_call_id": t["id"], "content": text})
    out = {k: r.get(k) for k in ("content", "tool_calls", "cache_hit", "routed_model")}
    out.update(total, step_savings=saved)
    out["bypassed"] = bool(r.get("bypassed"))
    return out


def run(args, prices: dict, env: dict) -> int:
    import run_ab as ab
    from step_workload import preflight, flush_tenant
    import trajectory_workload as tw
    import yaml

    stage = args.showcase_stage
    choice = pick_model(env, getattr(args, "model", ""), getattr(args, "provider", ""))
    if "error" in choice:
        return ab._fail(choice["error"])
    mirror_key(choice, env)
    try:
        sets, data_hash = load_sets()
    except (OSError, ValueError, KeyError) as exc:
        return ab._fail(f"showcase data: {exc}")
    rate = price_of(choice["proxy"], prices)
    global ANSWER_TOKENS
    ANSWER_TOKENS = getattr(args, "showcase_answer_tokens", 0) or ANSWER_TOKENS
    only = [x.strip().upper() for x in (getattr(args, "showcase_steps", "") or "").split(",") if x.strip()]
    unknown = [x for x in only if x not in SHOWCASES]
    if unknown:
        return ab._fail(f"--showcase-steps: unknown step(s) {', '.join(unknown)}")
    plan = arms_for(stage, steps=only)
    per_step = {step: stage_items(items, stage) for step, items in sets.items()}

    # Cost preview from the data's own size (4 characters per token).
    def toks(it):
        return len(json.dumps(it["messages"]) + json.dumps(it.get("tools") or [])) // 4
    calls_n = sum(len(per_step[s]) for s, _ in plan) + 2 * sum(len(per_step[s]) for s in {s for s, _ in plan})
    tok_n = sum(sum(toks(i) for i in per_step[s]) for s, _ in plan) + \
        2 * sum(sum(toks(i) for i in per_step[s]) for s in {s for s, _ in plan})
    est = cost(rate, tok_n, calls_n * OUTPUT_TOKENS)
    print(f"\n[showcase] stage {stage}: model {choice['proxy']} ({choice['provider']}), "
          f"{len(plan)} arm(s), {calls_n} calls, ~{tok_n:,} input tokens, "
          + (f"estimated ${est:.2f}" if est is not None else "cost unknown (model not priced)")
          + f"; cap ${args.max_spend:.2f}")
    if args.dry_run_cost:
        return EXIT_OK

    folder = Path(args.run_dir) if args.run_dir else RUN_BASE / (
        f"{stage}-" + hashlib.sha256((f"{stage}|{choice['proxy']}|{data_hash}|{json.dumps(plan)}"
                                      + (f"|{ANSWER_TOKENS}" if ANSWER_TOKENS != LEGACY_KEY_BUDGET else "")
                                      ).encode()).hexdigest()[:10])
    folder.mkdir(parents=True, exist_ok=True)
    log_path = folder / "calls.jsonl"
    calls = load_calls(log_path)
    if not ab.wait_for_health(args.proxy_url.rstrip("/") + "/health", time.time() + 180.0):
        return ab._fail("nothing answered the proxy's /health")
    config = yaml.safe_load(Path(args.config_file or HERE.parent.parent / "config" / "config.yaml")
                            .read_text(encoding="utf-8")) or {}
    base_groups = config.get("groups") or {}
    spent = [sum(c.get("usd") or 0 for c in calls.values())]
    incomplete = []

    import threading
    lock = threading.Lock()

    def record(kind, item_id, res, err=None):
        usd = cost(rate, res.get("prompt_tokens", 0), res.get("completion_tokens", 0)) if res else None
        rec = {"kind": kind, "id": item_id, **(res or {}), "usd": usd}
        if err:
            rec["error"] = err[:300]
        with lock:
            with open(log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            if not err:
                calls[(kind, item_id)] = rec
                spent[0] += usd or 0

    def capped():
        return rate is not None and spent[0] >= args.max_spend

    def send(kind, item, fn):
        if (kind, item["id"]) in calls:
            return
        if capped():
            incomplete.append(f"{kind} {item['id']}: spend cap")
            return
        try:
            res, _secs = tw._retry(fn)
            record(kind, item["id"], res)
        except Exception as exc:  # noqa: BLE001
            record(kind, item["id"], None, f"{type(exc).__name__}: {exc}")
            incomplete.append(f"{kind} {item['id']}: {type(exc).__name__}")

    steps_run = []
    for step, label in plan:
        s = SHOWCASES[step]
        items = per_step[step]
        tenant = tenant_for(step, label)
        expected = sa.expected_enable_map(base_groups, (config.get("tenants") or {}).get(tenant, {})
                                          .get("groups"), config.get("rate_limit"))
        want = overlay(step, label, choice["proxy"])
        have = ((config.get("tenants") or {}).get(tenant) or {}).get("groups")
        if have != want:
            incomplete.append(f"{step}:{label}: config.yaml does not hold this arm; re-run "
                              "pin_config.py --profile showcase and restart the proxy")
            continue
        problem = preflight(ab.httpx, args.proxy_url, args.api_key, tenant, expected)
        if problem:
            incomplete.append(f"{step}:{label}: {problem}")
            continue
        print(f"  {step} {label:<28} {len(items)} requests ({s.traffic})", flush=True)
        # Every arm starts cold: steps keep tenant state between requests (answers, compression
        # results, summaries, stored blocks), and an earlier run's state would otherwise be
        # served into this one (#240: G26 reused hour-old summaries written by older code).
        flush_tenant(tenant)
        kind = f"{step}:{label}"
        direct_jobs = [lambda it=it, k=k: send(k, it, lambda: _direct(choice, it, env))
                       for k in ("direct", "direct2") for it in items]
        proxy_jobs = [lambda it=it: send(kind, it, lambda: _proxy(args, choice, it, tenant, s.switches, s.agent_loop))
                      for it in items]
        # The three arms of a step run at once; a sequential step (the cache, and the chat
        # steps whose summaries and stored blocks build turn by turn) runs its proxy calls in
        # order beside them.
        with cf.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
            futures = [ex.submit(j) for j in direct_jobs]
            if s.sequential:
                for j in proxy_jobs:
                    j()
            else:
                futures += [ex.submit(j) for j in proxy_jobs]
            for f in futures:
                f.result()
        steps_run.append((step, label))
        if capped():
            print(f"  spend cap ${args.max_spend:.2f} reached; stopping")
            break

    rows = [summarise(step, label, per_step[step], calls, rate) for step, label in steps_run]
    report = {"stage": stage, "model": choice["proxy"], "provider": choice["provider"],
              "answer_tokens": ANSWER_TOKENS,
              "priced": rate is not None, "data_hash": data_hash, "folder": str(folder),
              "date": time.strftime("%Y-%m-%d"), "rows": rows,
              "chosen": choose(rows) if stage == "search" else None,
              "settings_chosen_on": choice["proxy"] if stage == "search" else FROZEN_ON,
              "not_shown": NOT_SHOWN if stage == "search" else {**NOT_SHOWN, **{k: NO_SETTING.get(k, "no setting kept the facts while saving tokens") for k, v in FROZEN.items() if v is None}}, "incomplete": incomplete,
              "showcases": {k: {"traffic": v.traffic, "setup": v.setup, "note": v.note,
                                "grid": {lab: _fill(g, choice["proxy"]) for lab, g in v.grid.items()}}
                            for k, v in SHOWCASES.items()},
              "spent_usd": round(spent[0], 4) if rate is not None else None}
    (folder / REPORT_JSON).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print_summary(report)
    try:
        import render_report
        out = render_report.write(report, folder / "report.html")
        print(f"\n  report: {out}")
    except Exception as exc:  # noqa: BLE001 — the JSON is the record
        print(f"  (HTML report not written: {type(exc).__name__}: {exc})")
    if spent[0] and capped():
        return EXIT_SPEND
    return EXIT_INCOMPLETE if incomplete else EXIT_OK


def print_summary(report: dict) -> None:
    print(f"\n  {'step':<6}{'setting':<30}{'saving':>8}{'acted':>9}{'facts lost':>12}  verdict")
    for r in report["rows"]:
        fig = "-" if r["saving_pct"] is None else f"{r['saving_pct']}%"
        verdict = ("kept the facts" if r["held"] else
                   "NO FACTS CHECKED: no figure" if not r.get("checked", 1) else
                   "LOST FACTS: no figure")
        print(f"  {r['step']:<6}{r['label']:<30}{fig:>8}{str(r['acted']) + '/' + str(r['requests']):>9}"
              f"{str(r['facts_lost']) + ' vs ' + str(r['facts_lost_direct_repeat']):>12}  {verdict}")
    if report.get("chosen"):
        print("\n  chosen settings (freeze in showcase.FROZEN):", json.dumps(report["chosen"]))
    for line in report["incomplete"][:20]:
        print("  incomplete:", line)


# --------------------------------------------------------------------------- #
# Launcher helpers: python showcase.py which-model [--model M] | add-admin-key KEY FILE
# --------------------------------------------------------------------------- #
def add_admin_key(key: str, path: str) -> None:
    """Add ``key`` (by its sha256, never in clear) as an admin key of tenant ``bench`` to a
    local key file, keeping every entry already there; the old file is kept as a backup."""
    p = Path(path)
    store = {}
    if p.exists():
        text = p.read_text(encoding="utf-8")
        store = json.loads(text) if text.strip() else {}
        (p.with_name(p.name + f".backup.{time.strftime('%Y%m%d%H%M%S')}")).write_text(text, encoding="utf-8")
    store[hashlib.sha256(key.encode("utf-8")).hexdigest()] = {
        "tenant_id": "bench", "tier": "enterprise", "admin": True}
    p.write_text(json.dumps(store, indent=2), encoding="utf-8")


def _cli(argv: list) -> int:
    if argv[:1] == ["which-model"]:
        model = argv[argv.index("--model") + 1] if "--model" in argv else ""
        choice = pick_model(dict(os.environ), model)
        if "error" in choice:
            print(choice["error"])
            return 1
        print(choice["proxy"])
        return 0
    if argv[:1] == ["add-admin-key"] and len(argv) == 3:
        add_admin_key(argv[1], argv[2])
        return 0
    print("usage: showcase.py which-model [--model M] | add-admin-key KEY FILE")
    return 2


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
