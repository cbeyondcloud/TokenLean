#!/usr/bin/env python3
"""Write the ranked savings tables (``RESULTS.md``) from benchmark run artifacts.

Two tables, both listing EVERY row, with the top ten first because the table is ranked:

  1. savings by scenario   one row per workload and proxy config, ranked on the
                           quality-held token saving
  2. savings by technique  one row per optimisation group, from the proxy's own per-step
                           record (labelled as its estimate, not the provider's count)

Inputs are the artifacts the harness writes: ``trajectory_results.json`` (recorded agent
sessions, ``run_ab.py --workload trajectories``) and, optionally, ``ab_results.json`` from a
``--workload full`` run of the same day and commit. Nothing is computed here that is not in
those files; this script only arranges it.

    python examples/benchmark/render_results.py \
        --trajectories examples/benchmark/temp/trajectory_run/trajectory_results.json \
        --full examples/benchmark/ab_results.json --commit <sha> --date 2026-12-01
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from trajectory_workload import GRADER_VERSION  # noqa: E402 — the one version of the check
OUT = HERE / "RESULTS.md"

# The existing workloads, as rows: (slice, profile or None for the slice total, label, source).
FULL_ROWS = (
    ("cache", None, "Repeated questions (warm-cache burst)", "public Q&A mix, verbatim repeats"),
    ("agentic", None, "Live tool loop, mocked tools", "BFCL v3 multi-turn (15 episodes)"),
    ("cold", "ops", "Structured ops payloads, first ask", "ops seed set"),
    ("cold", "rag", "Retrieval Q&A, first ask", "public RAG items"),
    ("cold", "chat", "Chat, first ask", "public chat items"),
    ("cold", "code", "Code completion, first ask", "HumanEval"),
    ("cold", "swe", "Repository context, first ask", "SWE-bench Lite"),
    ("cold", "reason", "Maths and logic, first ask", "GSM8K-style items"),
)
NOT_MEASURED = (
    "Budget-driven history compaction (G26, off by default): it acts when a prompt passes 85% "
    "of the model window. No session here that can be sent to the provider directly gets that "
    "far: the long chats are about 82% of a 128K window, and the gateway refuses longer coding "
    "sessions on its own size estimate.",
    "Ops and incident agents: the public trajectory set for them (ITBench-Trajectories) is "
    "licensed non-commercial.",
    "Deep-research agents: BrowseComp-Plus trajectories carry no licence and GAIA is gated.",
)
GROUP_NAMES = {
    "G01": "Prompt compression", "G05": "Response cache", "G06": "Model routing",
    "G08": "Lazy tool loading", "G10": "History window + summary",
    "G14": "Tool-output minimisation", "G16": "Tool pruning by relevance",
    "G19": "Structured pruning", "G21": "Cache-prefix alignment", "G22": "Deduplication",
    "G26": "Budget-driven history compaction", "G13": "Batching / TOON",
    "G12": "Reasoning budget", "G25": "Adaptive reasoning", "G20": "Prompt optimiser",
    "G09": "Context schema", "G11": "Output format", "G02": "Template registry",
}
# Listed, never ranked. The repeated-question burst is not a mix of traffic. The live tool
# loop's check compares only which tools were called, so it cannot meet the rule every
# ranked row meets.
INSTRUMENT_SLICES = ("cache", "agentic")
UNRANKED_WHY = {"cache": "an instrument, not a mix of traffic",
                "agentic": "its check compares tool names only"}
# Groups that are on in the default config. Anything else needs an opt-in.
DEFAULT_ON = {"G01", "G05", "G06", "G08", "G10", "G14", "G16", "G19", "G21", "G22"}
CANNOT_FIRE = {
    "G14": "Acts only on tool results the proxy itself wrote; a caller's own tool results "
           "pass through untouched, so it cannot fire on these sessions.",
    "G05": "Bypassed on purpose (every step of a session is a new request); its saving is "
           "the separate repeated-questions row.",
}


def _f(v, suffix="%", nd=1) -> str:
    return "unreported" if v is None else f"{v:.{nd}f}{suffix}"


def _check_text(s: dict) -> str:
    by = s.get("graded_by") or {}
    parts = ", ".join(f"{by[k]} {label}" for k, label in
                      (("rule", "by rule"), ("judge", "by judge"), ("ungraded", "ungraded"))
                      if by.get(k))
    kind = "gold answer" if "accuracy_pct" in s else "next step"
    if "accuracy_pct" in s:
        acc = s["accuracy_pct"]
        parts += f"; correct: direct {_f(acc['direct'])}, proxy {_f(acc['proxy'])}"
    return f"{kind} ({parts})" if parts else kind


def unpublishable(traj: dict | None, full: dict | None) -> list:
    """Why these artifacts must not be published as results, or an empty list."""
    why = []
    for s in (traj or {}).get("scenarios", []):
        if not s["complete"]:
            why.append(f"{s['profile']} [{s['config_arm']}]: requests are missing")
        if s["stable"] is False:
            why.append(f"{s['profile']} [{s['config_arm']}]: passes differ by more than 2 "
                       "points; enlarge the sample or rerun")
    for x in (traj or {}).get("left_out", []):
        if x["over_limit"]:
            why.append(f"{x['profile']}: {x['requests']} of {x['of']} requests left out as too "
                       "large, over the limit")
    for name in (traj or {}).get("scenarios_without_results", []):
        why.append(f"{name}: no results at all, so it would be missing from the table")
    meta = (traj or {}).get("meta") or {}
    if traj is not None and meta.get("grader") != GRADER_VERSION:
        why.append("the recorded-session results were graded by an older quality check")
    for key, label in (("errored", "calls raised"), ("stopped_at_cap", "the spend cap was hit"),
                       ("abort", "a lever did not fire")):
        if meta.get(key):
            why.append(f"recorded sessions: {label}")
    if full is not None and not (full.get("meta") or {}).get("complete", True):
        why.append("the existing-workloads run is incomplete")
    if full is not None and (full.get("meta") or {}).get("held_rule") != "verified-v2":
        why.append("the existing-workloads file was written under an older held rule")
    return why


def scenario_rows(traj: dict | None, full: dict | None) -> list:
    rows = []
    for s in (traj or {}).get("scenarios", []):
        info = ((traj["meta"].get("scenario_info") or {}).get(s["profile"]) or {})
        src = (traj["meta"].get("datasets") or {}).get(info.get("source") or "", {})
        h = s["held_saving_pct"]
        rows.append({
            "scenario": info.get("description") or s["profile"], "profile": s["profile"],
            "dataset": f"{src.get('dataset', '?')} ({src.get('license', '?')})",
            "config": "default" if s["default_config"] else f"opt-in: {s['config_arm']}",
            "requests": s["requests"], "sessions": s["sessions"],
            "median_prompt": s["median_direct_prompt_tokens"],
            "raw": s["raw_saving_pct"], "held": h["median"],
            "held_range": f"{h['min']:.1f} to {h['max']:.1f}",
            "ci": (f"{h['ci95'][0]:.1f} to {h['ci95'][1]:.1f}" if h.get("ci95") else "n/a"),
            "regress": s["regression_rate_pct"], "graded": s["graded_requests"],
            "noise": s["noise_floor_pct"], "noise_n": s["noise_n"],
            "cost": s["cost_saving_held_pct"], "cost_ca": s["cost_saving_cache_aware_held_pct"],
            "check": _check_text(s), "instrument": False,
            "complete": s["complete"], "stable": s["stable"], "run": "recorded sessions",
            "passes": len(s["passes"]),
        })
    if full:
        for prov, slices in (full.get("results") or {}).items():
            for slice_name, profile, label, dataset in FULL_ROWS:
                sl = slices.get(slice_name)
                b = (sl or {}).get("total") if profile is None else \
                    ((sl or {}).get("by_profile") or {}).get(profile)
                if not b:
                    continue
                checked, regressed = b.get("facts_checked", 0), b.get("facts_regressed", 0)
                rows.append({
                    "scenario": label, "profile": profile or slice_name, "dataset": dataset,
                    "config": "default", "requests": b.get("b_calls", 0), "sessions": None,
                    "median_prompt": None, "raw": b.get("token_saving_pct"),
                    "held": b.get("token_saving_held_pct"),     # never the raw figure
                    "held_range": "single pass", "ci": "n/a",
                    "regress": round(100.0 * regressed / checked, 1) if checked else None,
                    "graded": checked, "noise": None, "noise_n": 0,
                    "cost": b.get("cost_saving_pct"),
                    "cost_ca": b.get("cost_saving_cache_aware_pct"),
                    "check": "tool trajectory" if slice_name == "agentic" else "facts",
                    "instrument": slice_name in INSTRUMENT_SLICES,
                    "unranked_why": UNRANKED_WHY.get(slice_name, ""),
                    "complete": bool((full.get("meta") or {}).get("complete", True)),
                    "stable": None, "run": f"existing workloads ({prov})", "passes": 1,
                })
    rows.sort(key=lambda r: -(r["held"] if r["held"] is not None else -1e9))
    return rows


def technique_rows(traj: dict | None) -> list:
    rows = []
    seen = set()
    for t in (traj or {}).get("techniques", []):
        seen.add(t["group"])
        where = sorted(t["where"], key=lambda w: -(w["removed_pct_of_direct_prompt"] or 0))
        rows.append({
            "group": t["group"], "name": GROUP_NAMES.get(t["group"], t["group"]),
            "default": t["group"] in DEFAULT_ON, "best": t["best_removed_pct_of_direct_prompt"],
            "best_in": t["best_in"],
            "where": "; ".join(
                f"{w['profile']}{'' if w['default_config'] else ' [' + w['config_arm'] + ']'} "
                f"{_f(w['removed_pct_of_direct_prompt'])} on {w['share_of_requests_pct']:.0f}% "
                f"of requests" for w in where),
            "note": ""})
    for g, why in CANNOT_FIRE.items():
        if g not in seen:
            rows.append({"group": g, "name": GROUP_NAMES.get(g, g), "default": g in DEFAULT_ON,
                         "best": 0.0, "best_in": "none", "where": "did not fire", "note": why})
    for g in sorted(DEFAULT_ON - seen - set(CANNOT_FIRE)):
        rows.append({"group": g, "name": GROUP_NAMES.get(g, g), "default": True, "best": 0.0,
                     "best_in": "none", "where": "recorded no step on any session",
                     "note": "On by default; removed nothing here."})
    rows.sort(key=lambda r: -r["best"])
    return rows


def render(traj: dict | None, full: dict | None, commit: str, date: str,
           draft: list = None) -> str:
    meta = (traj or {}).get("meta") or {}
    allrows, trows = scenario_rows(traj, full), technique_rows(traj)
    srows = [r for r in allrows if not r["instrument"]]
    instruments = [r for r in allrows if r["instrument"]]
    nonpos = sum(1 for r in srows if r["held"] is None or r["held"] <= 0)
    L = []
    L.append("# Benchmark results: savings by scenario and by technique")
    L.append("")
    if draft:
        L.append("**DRAFT, NOT FOR PUBLICATION.** " + "; ".join(draft) + ".")
        L.append("")
    served = sorted({m for s in (traj or {}).get("scenarios", [])
                     for m in s.get("served_models") or []})
    L.append(f"Run date {date}. Code at commit `{commit}`. Both arms request "
             f"`{meta.get('model', 'unknown')}` at temperature 0"
             + (f"; the proxy served {', '.join('`' + m + '`' for m in served)}" if served else "")
             + (f", reached through `{meta['direct_route']}`" if meta.get("direct_route") else "")
             + f". Prices as of {meta.get('prices_as_of', '?')}.")
    L.append("")
    L.append("Every figure compares the provider's own billed prompt tokens with and without the "
             "proxy, on identical requests, and counts every provider call the proxy made for a "
             "request (a history summary is a billed call too).")
    L.append("")
    L.append("**Quality-held saving** is the figure to quote. A request counts its saving only "
             "when a quality check ran on it and passed; a failed or unchecked request counts none. "
             "A request where the proxy used more tokens counts in full, as a loss. The raw saving "
             "is shown beside it. Every ranked row follows this rule; rows whose check cannot "
             "are listed without a rank.")
    L.append("")
    L.append("## What these numbers do not show")
    L.append("")
    for lim in meta.get("limits") or []:
        L.append(f"- {lim}")
    L.append("- Rows marked opt-in are not what a default install does. They need the setting "
             "named in the row.")
    L.append("- Scenarios are separate rows. They are not blended into one headline, and the "
             "blend printed by `--workload full` does not include the recorded-session rows.")
    L.append("")
    L.append("## 1. Savings by scenario")
    L.append("")
    L.append(f"{len(srows)} rows, ranked on the quality-held token saving. {nonpos} of them saved "
             "nothing or cost more; they are in the table.")
    L.append("")
    L.append("| # | Scenario | Config | Requests | Typical prompt (tokens) | Raw saving | "
             "**Quality-held saving** | Across passes | 95% interval | Failed check (direct "
             "arm's own rate) | Cost saving, list price | Cost saving, cache-aware | Check | Data |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for i, r in enumerate(srows, 1):
        noise = (f"{r['noise']:.1f}% of {r['noise_n']}" if r["noise"] is not None else "n/a")
        regress = "n/a" if r["regress"] is None else f"{r['regress']:.1f}% of {r['graded']}"
        left = next((x for x in (traj or {}).get("left_out", [])
                     if x["profile"] == r["profile"]), None)
        flags = ("" if r["complete"] else " (INCOMPLETE)") + \
                (f" ({left['requests']} of {left['of']} requests left out: too large to send "
                 "directly)" if left else "") + \
                (" (passes differ by more than 2 points)" if r["stable"] is False else "")
        prompt = f"{r['median_prompt']:,}" if r["median_prompt"] else "n/a"
        L.append(f"| {i} | {r['scenario']}{flags} | {r['config']} | {r['requests']} | {prompt} | "
                 f"{_f(r['raw'])} | **{_f(r['held'])}** | {r['held_range']} | {r['ci']} | "
                 f"{regress} ({noise}) | {_f(r['cost'])} | {_f(r['cost_ca'])} | {r['check']} | "
                 f"{r['dataset']} |")
    L.append("")
    if instruments:
        L.append("Not ranked: " + "; ".join(
            f"{r['scenario']} ({r['run']}), because {r['unranked_why']}: raw {_f(r['raw'])} "
            f"over {r['requests']} requests" for r in instruments) + ".")
        L.append("")
    L.append("Reading the columns: *Across passes* is the lowest and highest of the proxy "
             "passes (the bold figure is their median). *95% interval* resamples whole sessions. "
             "*Failed check* is the share of graded requests where the proxy arm's answer failed; "
             "the figure in brackets is how often the direct arm fails the same check against "
             "itself on a second call, which is the noise this check has. *Cache-aware* cost "
             "applies the provider's cached-input rate where the provider reported cache reads.")
    L.append("")
    L.append("## 2. Savings by technique")
    L.append("")
    L.append("From the proxy's own per-step record on the recorded sessions (first pass). These "
             "are the proxy's estimates of tokens removed, as a share of the direct arm's prompt "
             "tokens; they are attribution, not a second savings figure, and they are not "
             "quality-adjusted. Table 1 is the measured result.")
    L.append("")
    L.append("| # | Technique | On by default | Largest share of prompt removed | Where | Note |")
    L.append("|---|---|---|---|---|---|")
    for i, t in enumerate(trows, 1):
        L.append(f"| {i} | {t['name']} ({t['group']}) | {'yes' if t['default'] else 'no (opt-in)'} | "
                 f"{t['best']:.1f}% in {t['best_in']} | {t['where']} | {t['note']} |")
    L.append("")
    if traj:
        L.append("## Per-pass detail (recorded sessions)")
        L.append("")
        L.append("| Scenario | Config | Pass | Requests | Direct prompt tokens | Proxy prompt tokens "
                 "(all calls) | of which side calls | Raw | Quality-held | Failed check | "
                 "Requests that cost more | Median seconds per request, direct / proxy |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|---|")
        for s in traj["scenarios"]:
            for p in s["passes"]:
                L.append(f"| {s['profile']} | {s['config_arm']} | {p['pass']} | {p['requests']} | "
                         f"{p['a_prompt']:,} | {p['b_prompt']:,} | {p['side_prompt']:,} | "
                         f"{_f(p['raw_saving_pct'])} | {_f(p['held_saving_pct'])} | "
                         f"{p['regressed']} of {p['graded']} | {p['negative_requests']} | "
                         + (f"{p['median_seconds']['direct']} / {p['median_seconds']['proxy']}"
                            if p.get("median_seconds") else "n/a") + " |")
        L.append("")
        acc = [s for s in traj["scenarios"] if "accuracy_pct" in s]
        if acc:
            L.append("Answer accuracy against the gold answer (first pass): "
                     + "; ".join(f"{s['profile']} [{s['config_arm']}] direct "
                                 f"{_f(s['accuracy_pct']['direct'])}, proxy "
                                 f"{_f(s['accuracy_pct']['proxy'])}" for s in acc) + ".")
            L.append("")
        judged = [s for s in traj["scenarios"] if "judge" in s]
        if judged:
            L.append("Judge score of the next step, 1 to 5, on a seeded sample (second signal "
                     "only): " + "; ".join(
                         f"{s['profile']} [{s['config_arm']}] direct {s['judge']['direct_mean']}, "
                         f"proxy {s['judge']['proxy_mean']} (n={s['judge']['n']})" for s in judged) + ".")
            L.append("")
        left_out = [s for s in traj["scenarios"] if s.get("excluded_too_large")]
        if left_out:
            L.append("Left out of both arms because the direct provider refused them as larger "
                     "than the model's window, so there was nothing to compare: " + "; ".join(
                         f"{s['profile']} [{s['config_arm']}] {s['excluded_too_large']}"
                         for s in left_out) + ".")
            L.append("")
        checks = traj.get("checks") or {}
        for n in checks.get("lever_not_fired") or []:
            L.append(f"Check: the `{n['config_arm']}` setting was tried on `{n['profile']}` and "
                     f"its group ({n['group']}) recorded no step on the first {n['requests']} "
                     "requests, so it has no row there. At shipped thresholds it does not act "
                     "on that scenario.")
            L.append("")
        for c in checks.get("config_arm_comparisons") or []:
            if c["requests"]:
                L.append(f"Check: `{c['other']}` against `{c['base']}` on the same {c['requests']} "
                         f"requests sent {c['other_tokens']:,} against {c['base_tokens']:,} prompt "
                         f"tokens ({_f(c['difference_pct'], nd=2)} difference).")
                L.append("")
        rec = meta.get("reconciliation")
        if rec:
            L.append(f"Spend check: the gateway's own usage counter moved by "
                     f"${rec['gateway_usage_usd']}; the harness added up "
                     f"${rec.get('harness_cost_cache_aware_usd', rec['harness_cost_usd'])} with "
                     f"cached input at the cached rate ({rec['harness_pct_of_gateway']}% of it), "
                     f"and ${rec['harness_cost_usd']} at list price.")
            L.append("")
    L.append("## Not measured")
    L.append("")
    for n in NOT_MEASURED:
        L.append(f"- {n}")
    L.append("")
    L.append("## Data")
    L.append("")
    for key, src in sorted((meta.get("datasets") or {}).items()):
        L.append(f"- `{src['dataset']}` at `{src['revision'][:12]}`, {src['license']}. {src['note']}")
    if meta.get("checkpoint_rule"):
        L.append(f"- Steps replayed per session: {meta['checkpoint_rule']}.")
    if meta.get("dataset_sha256"):
        L.append(f"- Built dataset sha256 `{meta['dataset_sha256']}` "
                 "(`build_trajectory_dataset.py --check` reproduces it).")
    L.append("")
    L.append("Reproduce: `examples/benchmark/run_ab.md`, section \"Recorded agent sessions\".")
    L.append("")
    return "\n".join(L)


# --------------------------------------------------------------------------- #
# Savings per step (`run_ab.py --workload steps`)
# --------------------------------------------------------------------------- #
STEP_LIMITS = (
    "Each step's figure comes from a tenant with only that step on. Steps overlap and act on "
    "each other's output, so the per-step figures do not add up to the blend.",
    "A step is offered every scenario and probed on the final checkpoint of five sessions; a "
    "step that acts on none of them is listed under 'does not act here'. A step that acts "
    "only rarely can be listed that way, which understates it.",
    "Quality: 'held' means the proxy alone failed no more often than a second direct answer "
    "did on the same requests; 'not held' (p < 0.05) withholds the figure and counts that "
    "scenario as no saving in the blend; 'inconclusive' is shown with its pair counts.",
    "Arms that write history summaries depend on a model's output and are run once: their "
    "figures vary run to run.",
)


def step_unpublishable(rep: dict) -> list:
    why = []
    if rep.get("control_mismatches"):
        why.append(f"the control arm billed different prompt tokens from the direct arm on "
                   f"{len(rep['control_mismatches'])} request(s)")
    why.extend(rep.get("incomplete") or [])
    meta = rep.get("meta") or {}
    if meta.get("grader") not in (None, GRADER_VERSION):
        why.append("graded by an older quality check")
    for name, reason in (rep.get("skipped") or {}).items():
        why.append(f"{name}: {reason}")
    if meta.get("errored"):
        why.append(f"{len(meta['errored'])} call(s) raised")
    return why


def _fig(s: dict) -> str:
    if s["withheld"]:
        return "withheld (quality not held)"
    acted = "" if s.get("acted_on") is None else f"; acted on {s['acted_on']} of {s['requests']}"
    q = s["quality"]
    return (f"{_f(s['held_saving_pct'])} on {s['profile']} (raw {_f(s['raw_saving_pct'])}; "
            f"{s['requests']} requests{acted}; quality {q['verdict']}, {q['pairs']} pairs)")


def render_steps(rep: dict) -> str:
    meta = rep.get("meta") or {}
    model = (meta.get("model") or {}).get("proxy", "unknown")
    L = ["# Savings per step and blended", ""]
    problems = step_unpublishable(rep)
    if problems:
        L += ["**NOT PUBLISHABLE AS IT STANDS.** " + "; ".join(problems) + ".", ""]
    L += [f"Stage `{rep.get('stage')}`, generated {meta.get('generated_at', '?')}. Model "
          f"`{model}`; quality judge `{meta.get('judge_model', '?')}`. Prices as of "
          f"{meta.get('prices_as_of', '?')}. Config `{str(meta.get('config_hash'))[:12]}`, "
          f"dataset `{str(meta.get('dataset_hash'))[:12]}`, run manifest "
          f"`{str(meta.get('manifest_hash'))[:12]}`. Spent ${meta.get('spend_usd', 0):.2f}.", "",
          "Every figure is the provider's billed prompt tokens, direct against through the "
          "proxy, on identical requests, with every provider call the proxy made counted. A "
          "request whose quality check failed or could not run counts no saving.", ""]
    L += ["## Blended", "", "| Column | Saving | Scenarios | Pooled quality |", "|---|---|---|---|"]
    for a in rep.get("arms") or []:
        b = a.get("blend")
        if not b:
            continue
        col = "Out of the box" if a["kind"] == "defaults" else "Recommended settings"
        fig = "withheld (pooled quality not held)" if b["withheld"] else f"**{_f(b['saving_pct'])}**"
        q = b["pooled_quality"]
        shares = ", ".join(f"{p} {v}%" for p, v in b["shares"].items())
        L.append(f"| {col} | {fig} | {b['scenarios']} ({shares}) | {q['verdict']}: proxy alone "
                 f"failed {q['proxy_only_failed']}, second direct answer alone "
                 f"{q['direct_only_failed']}, {q['pairs']} pairs |")
    if meta.get("recommended_note") and not any(a["kind"] == "recommended" for a in rep.get("arms") or []):
        L += ["", f"Recommended settings: {meta['recommended_note']}"]
    L += ["", "## Per step", "",
          "| Step | Out of the box | Recommended settings | Does not act here | Note |",
          "|---|---|---|---|---|"]
    for r in rep.get("steps") or []:
        oob = "<br>".join(_fig(s) for s in r["out_of_the_box"]) or "—"
        rec = "<br>".join(_fig(s) for s in r["recommended"]) or (
            "same as out of the box" if r["out_of_the_box"] else "—")
        if r["invalid"]:
            oob = f"invalid: {r['invalid']}"
        note = r["reason"] or ""
        if r["disposition"] not in ("arm", "cache_arm"):
            oob = rec = "no figure"
            note = f"{r['disposition'].replace('_', ' ')}: {r['reason']}"
        L.append(f"| {r['step']} {r['name']} | {oob} | {rec} | "
                 f"{', '.join(r['not_acting']) or '—'} | {note} |")
    cal = rep.get("calibration") or []
    if cal:
        L += ["", "## Calibration", "", "| Candidate | Workload | Proxy failures | Direct "
              "against itself | Paired (proxy only / direct only, p) | Result |", "|---|---|---|---|---|---|"]
        for v in cal:
            for name, w in v["workloads"].items():
                L.append(f"| {v['config_arm']} | {name} | {w['proxy_failures']} | "
                         f"{w['direct_failures_against_itself']} | {w['only_proxy_failed']} / "
                         f"{w['only_direct_failed']}, p={w['sign_test_p']} | "
                         f"{'PASS' if w['passed'] else 'FAIL'}"
                         + (f" ({'; '.join(w['gaps'])})" if w["gaps"] else "") + " |")
        if rep.get("recommendation") is not None:
            L += ["", f"Settings to freeze: `{json.dumps(rep['recommendation'])}`."]
    limits = meta.get("limits") or []
    L += ["", "## Limits", ""] + [f"- {x}" for x in STEP_LIMITS]
    if limits:
        L.append("- Sampled arms: " + "; ".join(
            f"{x['arm']} on {x['scenario']}: {x['sessions']} of {x['of']} sessions" for x in limits))
    for name, why in (rep.get("not_run") or {}).items():
        L.append(f"- {name} was not run: {why}")
    return "\n".join(L) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--trajectories", default="")
    ap.add_argument("--full", default="")
    ap.add_argument("--commit", required=True)
    ap.add_argument("--date", required=True)
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--draft", action="store_true",
                    help="write even incomplete or unstable results, labelled as a draft")
    args = ap.parse_args()
    traj = json.loads(Path(args.trajectories).read_text(encoding="utf-8")) if args.trajectories else None
    full = json.loads(Path(args.full).read_text(encoding="utf-8")) if args.full else None
    if not traj and not full:
        print("ERROR: give --trajectories and/or --full")
        return 1
    problems = unpublishable(traj, full)
    if problems and not args.draft:
        print("ERROR: these results must not be published:\n  " + "\n  ".join(problems)
              + "\n  Rerun them, or write a labelled draft with --draft.")
        return 2
    Path(args.out).write_text(render(traj, full, args.commit, args.date, draft=problems),
                              encoding="utf-8", newline="\n")
    print(f"wrote {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
