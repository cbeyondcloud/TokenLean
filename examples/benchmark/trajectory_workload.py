#!/usr/bin/env python3
"""Recorded agent sessions replayed step by step: ``run_ab.py --workload trajectories``.

The other workloads send short single-turn prompts or run a live tool loop. Real agent
traffic is long histories, large tool outputs, many tool definitions and a repeated system
prompt. This workload takes recorded sessions from public datasets
(``build_trajectory_dataset.py``) and, at a few checkpoints in each, sends the recorded
conversation up to that point and asks for the next step, once direct to the provider and
once through the proxy. Both arms receive the identical request, so the direct arm's prompt
tokens are a constant of the dataset and neither arm can take a different path through the
session.

What is published is the *quality-held* saving: a request whose check failed contributes no
saving, and a request where the proxy arm used more tokens always counts at its real,
negative value. The check for tool-using sessions is that the next step matches; it does not
show the task would still be solved end to end. That limit is printed with the results.

Every call is appended to a run log as it completes, so an interrupted run resumes without
paying twice, and the report is a pure function of that log.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
# Build and run outputs live under temp/, which the repo already ignores.
DATASET = HERE / "temp" / "trajectory_dataset.jsonl"
MANIFEST = HERE / "trajectory_manifest.json"
DEFAULT_RUN_DIR = HERE / "temp" / "trajectory_run"
CALL_LOG = "calls.jsonl"
RESULTS = "trajectory_results.json"

SEED = 20261130
NOISE_FRACTION = 0.25      # share of requests the direct arm answers a second time
JUDGE_FRACTION = 0.20      # share of requests the secondary judge scores
BOOTSTRAP_RESAMPLES = 2000
STABILITY_SPREAD_POINTS = 2.0

# Version of the quality check. Stored on every judge verdict and in the results: a verdict
# asked under an older rule is asked again, and older results are not publishable.
GRADER_VERSION = "next-step-v4"

# Scenarios graded on a gold answer instead of the next action.
GOLD_ANSWER_PROFILES = ("traj_longmem",)
# Scenarios a caller adds (an added dataset with gold answers), graded the same way.
EXTRA_GOLD_PROFILES: set = set()


def is_gold(profile: str) -> bool:
    return profile in GOLD_ANSWER_PROFILES or profile in EXTRA_GOLD_PROFILES

# A config arm that exists to measure one group must show that group recording a step, or
# the run is measuring that group's absence under its name.
REQUIRED_GROUPS = {"budget-compaction": "G26"}
FIRE_CHECK_AFTER = 5       # requests of a profile before a required group must have fired

# The most of a scenario's requests that may be left out because the direct provider
# refused them as too large. Fixed before the published run. They are the longest requests,
# which is where the history and compression levers do most, so a scenario missing more of
# them than this is not the scenario it names: it is not publishable and passes no level.
MAX_LEFT_OUT_SHARE = 0.05

# The workloads a history-compaction level must hold on, each judged on its own.
CALIBRATION_WORKLOADS = {"long chat": ("traj_longmem",),
                         "coding": ("traj_code_openhands", "traj_code_sweagent")}

# Config arms that are not what a default install runs.
DEFAULT_CONFIG_ARM = "defaults"
# Arms run on a handful of requests only to CHECK a prediction against the default arm
# ("switching this on as well changes nothing here"). They are compared, never ranked.
CHECK_ONLY_ARMS = ("defaults-plus-budget",)
NOT_FIRED_LOG = "lever_not_fired.jsonl"

LIMITS = (
    "The check on tool-using sessions is that the next step matches: the same tool on the "
    "same file or record, with edits grounded in text the session has seen. Where there is "
    "no file or record to compare (a shell command, a search, a text reply), a model judge "
    "decides whether it is the same step, and each row shows how many were decided that "
    "way. Where a step makes tool calls, the calls are what is compared, not any text written "
    "beside them. It does not show that the task would still be solved end to end.",
    "Each session is replayed at a few spaced checkpoints, so the direct arm re-reads less of "
    "its own previous prompt from the provider's cache than a live session would. The "
    "cache-aware cost column therefore still favours the proxy.",
    "Later proxy passes can reuse a summary an earlier pass cached, so pass 1 is the cold "
    "figure; all passes are listed.",
)


# --------------------------------------------------------------------------- #
# Dataset
# --------------------------------------------------------------------------- #
def load_sessions(path=None) -> list:
    # Split on the newline character only: the sessions hold raw Unicode, and
    # str.splitlines() would also break a JSON line at any U+2028 / U+0085 inside a string.
    text = Path(path or DATASET).read_text(encoding="utf-8")
    return [json.loads(ln) for ln in text.split(chr(10)) if ln.strip()]


def requests_of(session: dict) -> list:
    """One request per checkpoint: the recorded messages before it, and what came next."""
    out = []
    msgs = session["messages"]
    for n, idx in enumerate(session["checkpoints"], 1):
        recorded = msgs[idx] if idx < len(msgs) else None
        out.append({
            "label": f"{session['profile']}/{session['session_id']}/c{n}",
            "profile": session["profile"], "session": session["session_id"],
            "messages": msgs[:idx], "tools": session.get("tools") or [],
            "max_tokens": int(session.get("max_tokens", 1024)),
            "recorded": recorded, "gold_answer": session.get("gold_answer"),
        })
    return out


def in_sample(label: str, fraction: float, salt: str, seed: int = SEED) -> bool:
    """Deterministic membership of a seeded sample, independent of run order."""
    h = hashlib.sha256(f"{seed}:{salt}:{label}".encode("utf-8")).hexdigest()
    return int(h[:8], 16) / 0xFFFFFFFF < fraction


# --------------------------------------------------------------------------- #
# Q1: next-action fidelity
# --------------------------------------------------------------------------- #
_PATH_KEYS = ("path", "file_path", "filepath", "filename", "file")


def parse_action(msg) -> dict:
    """An assistant turn as its tool calls (EVERY one: a step may make several at once) and
    its text. ``tool`` / ``args`` repeat the first call.

    Accepts a recorded assistant message or an arm's result dict; both carry ``content``
    and ``tool_calls``. Undecodable arguments are kept as written, under ``_raw``, so two
    different broken calls never look identical."""
    msg = msg or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(p.get("text", "") for p in content if isinstance(p, dict))
    calls = []
    for tc in msg.get("tool_calls") or []:
        fn = (tc or {}).get("function") or {}
        args = fn.get("arguments")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except ValueError:
                args = {"_raw": args}
        calls.append({"tool": fn.get("name") or "",
                      "args": args if isinstance(args, dict) else {"_raw": args}})
    return {"tool": (calls[0]["tool"] or None) if calls else None,
            "args": calls[0]["args"] if calls else {}, "calls": calls,
            "content": content or ""}


def usable(action: dict) -> bool:
    return bool(action.get("tool") or (action.get("content") or "").strip())


def _enum_args(tool_name: str, tools: list) -> set:
    for t in tools or []:
        fn = t.get("function") or {}
        if fn.get("name") == tool_name:
            props = (fn.get("parameters") or {}).get("properties") or {}
            return {k for k, v in props.items() if isinstance(v, dict) and v.get("enum")}
    return set()


def primary_args(action: dict, tools: list) -> dict:
    """The arguments that say WHICH thing a call acts on: a file path, a record id, and the
    sub-command of a multi-purpose tool (``command`` when the tool declares it as an enum).
    Free-text arguments (a shell command, a search query, a thought) are not compared."""
    enum_args = _enum_args(action.get("tool"), tools)
    out = {}
    for k, v in (action.get("args") or {}).items():
        key = k.lower()
        if (key in _PATH_KEYS or key == "id" or key.endswith("_id")
                or (key == "command" and k in enum_args)):
            out[key] = str(v).rstrip("/") if key in _PATH_KEYS else str(v)
    return out


def _norm(value) -> str:
    """A canonical form of a tool call's arguments. Every character of every value is
    kept: indentation changes what an edit does, and spacing what a search finds."""
    return json.dumps(value, sort_keys=True)


def _norm_args(args) -> str:
    """The whole argument set, with a trailing slash on a path ignored."""
    return _norm({k: (v.rstrip("/") if k.lower() in _PATH_KEYS and isinstance(v, str) else v)
                  for k, v in (args or {}).items()})


def compare(x: dict, y: dict, tools: list):
    """Is next step ``x`` the same as ``y``?  True, False, or None.

    All the tool calls of a step are compared, in any order. True and False are decided by
    rule: True only for identical steps; False for different tools, a different file or
    record, or a tool call against a reply. A step with a different NUMBER of calls is
    never passed by rule. None means
    only reading the two steps can tell: two replies that are not identical, or the same
    tool on the same file or record whose other arguments differ (different items to
    exchange, different text to write, a different shell command). Nothing is ever passed
    because there was nothing to check, and a matching id never excuses the rest."""
    if not usable(x) or not usable(y):
        return False
    xc, yc = x.get("calls") or [], y.get("calls") or []
    if bool(xc) != bool(yc):
        return False
    if not xc:
        return True if " ".join(x["content"].split()) == " ".join(y["content"].split()) else None
    if len(xc) != len(yc):
        # Doing less or more at once is not the same step; whether it amounts to it is the
        # judge's call. Nothing in common at all is simply different.
        return None if {c["tool"] for c in xc} & {c["tool"] for c in yc} else False
    if sorted(c["tool"] for c in xc) != sorted(c["tool"] for c in yc):
        return False

    def targets(calls):
        return sorted((c["tool"], _norm(primary_args(c, tools))) for c in calls)

    def whole(calls):
        return sorted((c["tool"], _norm_args(c["args"])) for c in calls)

    if targets(xc) != targets(yc):
        return False
    return True if whole(xc) == whole(yc) else None


def history_text(messages: list) -> str:
    """Everything the session has shown the agent, including text the agent wrote into
    files through tool arguments."""
    parts = []
    for m in messages:
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            parts.extend(p.get("text", "") for p in c if isinstance(p, dict))
        for tc in m.get("tool_calls") or []:
            args = ((tc or {}).get("function") or {}).get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {"_raw": args}
            if isinstance(args, dict):
                parts.extend(v for v in args.values() if isinstance(v, str))
    return "\n".join(parts)


def edit_grounding(action: dict, history: str):
    """None when the action is not a string-replace edit; else whether every non-blank line
    of the text it replaces occurs in the session history. An edit that replaces text the
    session never showed is the signature of context lost to compaction."""
    edits = [c["args"]["old_str"] for c in action.get("calls") or []
             if isinstance(c.get("args"), dict) and isinstance(c["args"].get("old_str"), str)
             and c["args"]["old_str"].strip()]
    if not edits:
        return None
    # Leading whitespace is kept: an edit whose indentation is not the file's would not
    # apply. Only trailing whitespace is ignored, and blank lines.
    return all(ln.rstrip() in history
               for old in edits for ln in old.splitlines() if ln.strip())


def _graded(passed: bool, method: str, reason: str) -> dict:
    return {"graded": True, "passed": passed, "method": method, "reason": reason}


def _ungraded(reason: str, needs_judge: bool = False) -> dict:
    return {"graded": False, "passed": True, "method": "ungraded", "reason": reason,
            "needs_judge": needs_judge}


def grade_next_action(cand: dict, direct: dict, recorded: dict, tools: list,
                      history: str, same_verdict=None) -> dict:
    """Grade one arm's next step against the direct arm's and the recorded one.

    Graded when the direct arm returned a usable action: the candidate is never penalised
    for what the direct model also failed to do. It passes when it is the same step as the
    direct arm's or the recorded one. An ungrounded edit fails unless the direct arm's own
    step is an ungrounded edit too. Where the rule cannot tell (see ``compare``), the
    answer is ``same_verdict``, a judge's reading of the steps; without one the request is
    ungraded, which counts no saving."""
    if not usable(direct):
        return _ungraded("direct arm returned no action")
    if not usable(cand):
        return _graded(False, "rule", "no action returned")
    grounded = edit_grounding(cand, history)
    if grounded is False and edit_grounding(direct, history) is not False:
        return _graded(False, "rule", "edit replaces text the session never showed")
    refs = [("direct arm", direct)]
    if recorded is not None:
        refs.append(("recorded step", parse_action(recorded)))
    results = [(name, compare(cand, ref, tools)) for name, ref in refs]
    for name, same in results:
        if same is True:
            return _graded(True, "rule", f"matches {name}")
    if any(same is None for _name, same in results):
        if same_verdict is None:
            g = _ungraded("needs a judge and has no verdict", needs_judge=True)
            # Only these: a reference the rule already ruled different is not offered.
            g["judge_refs"] = [name for name, same in results if same is None]
            return g
        return _graded(bool(same_verdict), "judge",
                       "judge: same step" if same_verdict else "judge: a different step")
    return _graded(False, "rule", f"different step: {cand.get('tool') or 'answer'} vs "
                                  f"{direct.get('tool') or 'answer'}")


# --------------------------------------------------------------------------- #
# Q2: gold answer
# --------------------------------------------------------------------------- #
def grade_gold_answer(direct_correct, cand_correct) -> dict:
    """A saving is credited only when the candidate's answer is judged correct.

    Correct: passes, whatever the direct arm did. Wrong while the direct arm was right: a
    regression. Both wrong: no evidence either way about what the cut cost, so ungraded,
    which counts no saving (the direct arm failing must not earn the proxy a saving)."""
    if direct_correct is None or cand_correct is None:
        return _ungraded("not judged", needs_judge=True)
    if cand_correct:
        return _graded(True, "judge", "proxy answer correct")
    if direct_correct:
        return _graded(False, "judge", "direct correct, proxy not")
    return _ungraded("both arms wrong")


def held(a_value: float, b_value: float, grade: dict) -> float:
    """The proxy arm's value as it counts toward the published saving.

    More than the direct arm: always the real value. Otherwise the real value only where
    the check ran and held; a failed or ungraded request counts at the direct arm's value,
    which is a saving of zero."""
    if b_value > a_value:
        return b_value
    return b_value if (grade.get("graded") and grade.get("passed")) else a_value


# --------------------------------------------------------------------------- #
# Run log
# --------------------------------------------------------------------------- #
def call_key(rec: dict) -> tuple:
    if rec["arm"] == "J" and rec.get("grader") != GRADER_VERSION:
        # A verdict asked under another version of the check: kept (it was paid for), never
        # used, and the question counts as unanswered.
        return ("J", f"old-{rec.get('kind')}-{rec.get('grader')}", rec.get("which"), rec["label"])
    if rec["arm"] == "X":
        return ("X", rec["label"])
    if rec["arm"] == "A":
        return ("A", rec["rep"], rec["label"])
    if rec["arm"] == "B":
        return ("B", rec["config"], rec["pass"], rec["label"])
    return (rec["arm"], rec.get("kind"), rec.get("which"), rec["label"])


def load_calls(path) -> dict:
    """{key: record}; a later line for the same key wins (there should be none)."""
    out = {}
    p = Path(path)
    if not p.exists():
        return out
    for ln in p.read_text(encoding="utf-8").splitlines():
        if ln.strip():
            rec = json.loads(ln)
            out[call_key(rec)] = rec
    return out


def served_prompt_tokens(b: dict) -> int:
    """Prompt tokens of the call that produced the answer (side calls excluded)."""
    calls = b.get("provider_calls") or []
    main = [c for c in calls if not c.get("side")]
    if main:
        return int(main[-1].get("prompt_tokens") or 0)
    return 0 if calls else int(b.get("prompt_tokens") or 0)


# --------------------------------------------------------------------------- #
# Aggregation: a pure function of the run log
# --------------------------------------------------------------------------- #
def _pct(num: float, den: float):
    return round(100.0 * num / den, 2) if den else None


def bootstrap_interval(per_session: list, resamples: int = BOOTSTRAP_RESAMPLES,
                       seed: int = SEED):
    """95% interval of the saving, resampling whole sessions: which sessions were drawn is
    the larger uncertainty, and requests inside one session are not independent.
    ``per_session`` is [(direct_tokens, held_proxy_tokens), ...]."""
    if len(per_session) < 2:
        return None
    rng = random.Random(seed)
    n = len(per_session)
    stats = []
    for _ in range(resamples):
        a = b = 0.0
        for _i in range(n):
            x, y = per_session[rng.randrange(n)]
            a += x
            b += y
        if a:
            stats.append(100.0 * (a - b) / a)
    if not stats:
        return None
    stats.sort()
    lo = stats[int(0.025 * (len(stats) - 1))]
    hi = stats[int(math.ceil(0.975 * (len(stats) - 1)))]
    return [round(lo, 2), round(hi, 2)]


def _grade(profile: str, cand: dict, direct: dict, req: dict, verdicts: dict,
           cand_which: str, same: dict = None) -> dict:
    if is_gold(profile):
        return grade_gold_answer(verdicts.get(("A:0", req["label"])),
                                 verdicts.get((cand_which, req["label"])))
    return grade_next_action(parse_action(cand), parse_action(direct), req["recorded"],
                             req["tools"], history_text(req["messages"]),
                             same_verdict=(same or {}).get((cand_which, req["label"])))


def aggregate(sessions: list, calls: dict, not_fired: list = ()) -> dict:
    """Per config arm and scenario: raw and quality-held savings per pass, their median,
    the regression rate beside the direct arm's own noise floor, cost, and which groups
    recorded a step. Only requests with both arms present are counted, and a pass that is
    missing any is marked incomplete."""
    reqs = [r for s in sessions for r in requests_of(s)]
    by_profile: dict = {}
    for r in reqs:
        by_profile.setdefault(r["profile"], []).append(r)
    calls = {k: c for k, c in calls.items() if not (k[0] == "J" and str(k[1]).startswith("old-"))}
    verdicts = {(c["which"], c["label"]): c["correct"]
                for k, c in calls.items() if k[0] == "J" and c.get("kind") == "gold"}
    scores = {(c["which"], c["label"]): c["score"]
              for k, c in calls.items() if k[0] == "J" and c.get("kind") == "action"}
    same = {(c["which"], c["label"]): c["same"]
            for k, c in calls.items() if k[0] == "J" and c.get("kind") == "same"}
    all_configs = sorted({k[1] for k in calls if k[0] == "B"})
    configs = [c for c in all_configs if c not in CHECK_ONLY_ARMS]
    # An arm whose own group never fired on a scenario measured that group's absence: its
    # requests are reported as a check, not as that arm's result.
    skip = {(n["config_arm"], n["profile"]) for n in not_fired}
    out = {"scenarios": [], "techniques": [], "left_out": [], "scenarios_without_results": [],
           "checks": {"lever_not_fired": list(not_fired),
                      "config_arm_comparisons": [
                          compare_config_arms(calls, DEFAULT_CONFIG_ARM, c)
                          for c in all_configs if c in CHECK_ONLY_ARMS]}}

    for profile, preqs in by_profile.items():
        # The direct arm's own answer noise: a second direct answer graded against the first.
        noise_n = noise_fail = noise_n_requests = noise_unjudged = 0
        noise_grades = {}
        # Requests the direct provider refused as too large: out of BOTH arms, and counted.
        too_large = {r["label"] for r in preqs if ("X", r["label"]) in calls}
        excluded_sessions = {r["session"] for r in preqs} - {
            r["session"] for r in preqs if r["label"] not in too_large}
        if too_large:
            total = len(preqs)
            out["left_out"].append({
                "profile": profile, "requests": len(too_large), "of": total,
                "share": round(len(too_large) / total, 4),
                "over_limit": len(too_large) / total > MAX_LEFT_OUT_SHARE})
        preqs = [r for r in preqs if r["label"] not in too_large]
        for r in preqs:
            a0, a1 = calls.get(("A", 0, r["label"])), calls.get(("A", 1, r["label"]))
            if a0 and a1:
                g = _grade(profile, a1, a0, r, verdicts, "A:1", same)
                noise_n_requests += 1
                noise_unjudged += bool(g.get("needs_judge"))
                noise_grades[r["label"]] = g
                if g["graded"]:
                    noise_n += 1
                    noise_fail += not g["passed"]
        a_prompts = [calls[("A", 0, r["label"])]["prompt_tokens"] for r in preqs
                     if ("A", 0, r["label"]) in calls]
        for config in configs:
            if (config, profile) in skip:
                continue
            # Passes that hold a call for one of THESE requests: a run log can also hold
            # calls for sessions an earlier build of the dataset selected.
            labels = {r["label"] for r in preqs}
            passes = sorted({k[2] for k in calls if k[0] == "B" and k[1] == config
                             and k[3] in labels})
            if not passes:
                continue
            pass_rows, session_held, routed, pcts_seen = [], {}, set(), set()
            groups, steps = {}, {}
            for p in passes:
                row = {"pass": p, "requests": 0, "missing": 0, "a_prompt": 0, "b_prompt": 0,
                       "b_held": 0, "a_cost": 0.0, "b_cost": 0.0, "b_cost_held": 0.0,
                       "a_cost_ca": 0.0, "b_cost_ca_held": 0.0, "ca_pairs": 0,
                       "graded": 0, "regressed": 0, "side_prompt": 0, "b_served": 0,
                       "negative_requests": 0, "failures": [], "_a_secs": [], "_b_secs": [],
                       "graded_by": {"rule": 0, "judge": 0, "ungraded": 0},
                       "unjudged": 0, "paired": {"proxy_only": 0, "direct_only": 0, "pairs": 0},
                       "a_completion": 0, "b_completion": 0}
                for r in preqs:
                    a, b = calls.get(("A", 0, r["label"])), calls.get(("B", config, p, r["label"]))
                    if not a or not b:
                        row["missing"] += 1
                        continue
                    g = _grade(profile, b, a, r, verdicts, f"B:{config}:{p}", same)
                    at, bt = a["prompt_tokens"], b["prompt_tokens"]
                    bh = held(at, bt, g)
                    row["requests"] += 1
                    row["a_prompt"] += at
                    row["b_prompt"] += bt
                    row["a_completion"] += int(a.get("completion_tokens") or 0)
                    row["b_completion"] += int(b.get("completion_tokens") or 0)
                    row["b_held"] += bh
                    row["a_cost"] += a["cost"]
                    row["b_cost"] += b["cost"]
                    row["b_cost_held"] += held(a["cost"], b["cost"], g)
                    if a.get("cost_cache_aware") is not None and b.get("cost_cache_aware") is not None:
                        row["a_cost_ca"] += a["cost_cache_aware"]
                        row["b_cost_ca_held"] += held(a["cost_cache_aware"],
                                                      b["cost_cache_aware"], g)
                        row["ca_pairs"] += 1
                    row["graded"] += g["graded"]
                    row["graded_by"][g["method"]] += 1
                    row["unjudged"] += bool(g.get("needs_judge"))
                    ng = noise_grades.get(r["label"])
                    if ng is not None:
                        p_fail = g["graded"] and not g["passed"]
                        d_fail = ng["graded"] and not ng["passed"]
                        row["paired"]["proxy_only"] += p_fail and not d_fail
                        row["paired"]["direct_only"] += d_fail and not p_fail
                        row["paired"]["pairs"] += bool(g["graded"] and ng["graded"])
                    pct = b.get("compact_pct_seen")
                    if pct is not None:
                        pcts_seen.add(int(pct))
                    if b.get("routed_model"):
                        routed.add(b["routed_model"])
                    row["regressed"] += (g["graded"] and not g["passed"])
                    row["negative_requests"] += bt > at
                    if a.get("elapsed_s") is not None and b.get("elapsed_s") is not None:
                        row["_a_secs"].append(a["elapsed_s"])
                        row["_b_secs"].append(b["elapsed_s"])
                    served = served_prompt_tokens(b)
                    row["b_served"] += served
                    row["side_prompt"] += bt - served
                    if g["graded"] and not g["passed"] and len(row["failures"]) < 10:
                        row["failures"].append({"label": r["label"], "reason": g["reason"]})
                    sh = session_held.setdefault(r["session"], {"a": {}, "b": {}})
                    sh["a"][r["label"]] = at
                    sh["b"].setdefault(r["label"], []).append(bh)
                    if p == passes[0]:
                        # A group "fired" on a request when its step removed something; a
                        # step recorded with nothing removed is bookkeeping, not a lever.
                        for grp, n in (b.get("step_savings") or {}).items():
                            if int(n) > 0:
                                groups[grp] = groups.get(grp, 0) + 1
                                steps[grp] = steps.get(grp, 0) + int(n)
                row["raw_saving_pct"] = _pct(row["a_prompt"] - row["b_prompt"], row["a_prompt"])
                row["held_saving_pct"] = _pct(row["a_prompt"] - row["b_held"], row["a_prompt"])
                row["cost_saving_held_pct"] = _pct(row["a_cost"] - row["b_cost_held"], row["a_cost"])
                row["cost_saving_cache_aware_held_pct"] = (
                    _pct(row["a_cost_ca"] - row["b_cost_ca_held"], row["a_cost_ca"])
                    if row["ca_pairs"] else None)
                row["regression_rate_pct"] = _pct(row["regressed"], row["graded"])
                a_secs, b_secs = row.pop("_a_secs"), row.pop("_b_secs")
                # Wall-clock per request as the harness saw it. Later passes of the direct
                # arm do not exist, so every pass compares against the one direct pass.
                row["median_seconds"] = ({"direct": round(statistics.median(a_secs), 1),
                                          "proxy": round(statistics.median(b_secs), 1)}
                                         if a_secs else None)
                for k in ("a_cost", "b_cost", "b_cost_held", "a_cost_ca", "b_cost_ca_held"):
                    row[k] = round(row[k], 6)
                pass_rows.append(row)
            done = [r for r in pass_rows if r["requests"]]
            if not done:
                continue
            helds = [r["held_saving_pct"] for r in done]
            first = done[0]
            per_session = [(sum(v["a"].values()),
                            sum(statistics.median(x) for x in v["b"].values()))
                           for v in session_held.values()]
            n_first = first["requests"]
            scenario = {
                "profile": profile, "config_arm": config,
                "default_config": config == DEFAULT_CONFIG_ARM,
                "sessions": len(session_held), "requests": n_first,
                "complete": all(r["missing"] == 0 for r in pass_rows),
                "passes": pass_rows,
                "median_direct_prompt_tokens": int(statistics.median(a_prompts)) if a_prompts else 0,
                "raw_saving_pct": round(statistics.median(r["raw_saving_pct"] for r in done), 2),
                "held_saving_pct": {"median": round(statistics.median(helds), 2),
                                    "min": min(helds), "max": max(helds),
                                    "ci95": bootstrap_interval(per_session)},
                "pass_spread_points": round(max(helds) - min(helds), 2),
                "stable": (max(helds) - min(helds)) <= STABILITY_SPREAD_POINTS,
                "regression_rate_pct": round(statistics.median(
                    r["regression_rate_pct"] or 0.0 for r in done), 2),
                "graded_requests": first["graded"],
                "graded_by": first["graded_by"],
                "served_models": sorted(routed),
                "noise_floor_pct": _pct(noise_fail, noise_n), "noise_n": noise_n,
                "noise_failures": noise_fail,
                "noise_n_requests": noise_n_requests, "noise_unjudged": noise_unjudged,
                "paired": first["paired"], "compact_pcts_seen": sorted(pcts_seen),
                "completion_tokens": {"direct": first["a_completion"],
                                      "proxy": first["b_completion"]},
                "excluded_too_large": len(too_large), "excluded_sessions": len(excluded_sessions),
                "cost_saving_held_pct": round(statistics.median(
                    r["cost_saving_held_pct"] or 0.0 for r in done), 2),
                # Pass 1 only: later passes re-read prompts the provider cached during pass 1.
                "cost_saving_cache_aware_held_pct": first["cost_saving_cache_aware_held_pct"],
                "side_call_share_of_proxy_prompt_pct": _pct(first["side_prompt"], first["b_prompt"]),
                "negative_requests": first["negative_requests"],
                "groups_fired": {g: round(100.0 * n / n_first, 1) for g, n in sorted(groups.items())},
                "step_tokens_proxy_estimate": dict(sorted(steps.items())),
                # Attribution check: what the groups say they removed against what the
                # provider billed for the served call. The residual is estimator error.
                "attribution": {"direct_minus_served": first["a_prompt"] - first["b_served"],
                                "sum_of_steps": sum(steps.values()),
                                "residual": first["a_prompt"] - first["b_served"] - sum(steps.values())},
            }
            if is_gold(profile):
                def _acc(which):
                    vs = [verdicts.get((which, r["label"])) for r in preqs]
                    vs = [v for v in vs if v is not None]
                    return _pct(sum(vs), len(vs))
                scenario["accuracy_pct"] = {"direct": _acc("A:0"),
                                            "proxy": _acc(f"B:{config}:{passes[0]}")}
            js = [(scores.get(("A:0", r["label"])), scores.get((f"B:{config}:{passes[0]}", r["label"])))
                  for r in preqs]
            js = [(x, y) for x, y in js if x is not None and y is not None]
            if js:
                ma, mb = statistics.fmean(x for x, _ in js), statistics.fmean(y for _, y in js)
                scenario["judge"] = {"n": len(js), "direct_mean": round(ma, 2),
                                     "proxy_mean": round(mb, 2), "warn": mb < ma - 0.5}
            out["scenarios"].append(scenario)

    # A scenario that was loaded and has no row must be named, never silently absent.
    have_rows = {s["profile"] for s in out["scenarios"]}
    out["scenarios_without_results"] = sorted(p for p in by_profile if p not in have_rows)
    out["scenarios"].sort(key=lambda s: -s["held_saving_pct"]["median"])
    out["techniques"] = technique_table(out["scenarios"])
    return out


def sign_test_p(a: int, b: int) -> float:
    """Two-sided exact sign test on the discordant pairs: how likely a split at least this
    uneven is if neither arm really fails more often than the other."""
    n = a + b
    if not n:
        return 1.0
    return min(1.0, 2 * sum(math.comb(n, i) for i in range(min(a, b) + 1)) / 2 ** n)


def _setting_in_effect(config: str, rows: list):
    """None, or why the rows do not show the setting their label names."""
    seen = set()
    for s in rows:
        seen |= set(s.get("compact_pcts_seen") or ())
    fired = set()
    for s in rows:
        fired |= set(s.get("groups_fired") or ())
    if config.startswith("history-"):
        want = int(config.split("-", 1)[1])
        if seen != {want}:
            return (f"the proxy's history-window steps show {sorted(seen) or 'no compaction'}, "
                    f"not {want}%: was it restarted with this profile?")
    elif seen:
        return f"history was compacted ({sorted(seen)}%) in an arm that should not compact"
    if config == "no-compression" and "G01" in fired:
        return "prompt compression removed tokens in the compression-off arm"
    return None


def calibration_verdict(report: dict, config: str, expected_sessions: dict = None,
                        workloads: dict = None, setting_check=None) -> dict:
    """The pass rule for one history-compaction level.

    On EACH workload the proxy arm's failures (first pass) must not exceed the direct arm's
    failures against itself, a second direct answer graded by the same check over the same
    requests. Nothing passes on partial evidence: every session of the sample must be there
    (``expected_sessions``, by default the calibration sizes), every request must have its
    proxy answer and its second direct answer, every answer that needs a judge must have a
    verdict, and the arm's setting must show in what the proxy did. Requests the direct
    provider refused as too large are left out of both arms and counted.

    The rule has no margin for chance, so the paired comparison is reported beside it: the
    requests only the proxy arm failed against those only the second direct answer failed,
    with a sign test. A rule failure alone is not evidence of harm."""
    if expected_sessions is None:
        from build_trajectory_dataset import CALIBRATION_SIZES
        expected_sessions = CALIBRATION_SIZES
    out = {"config_arm": config, "workloads": {}, "passed": True}
    mine = [s for s in report["scenarios"] if s["config_arm"] == config]
    check = setting_check or _setting_in_effect
    problem = check(config, mine) if mine else "no results for this arm"
    out["setting_problem"] = problem
    for name, profiles in (workloads or CALIBRATION_WORKLOADS).items():
        rows = [s for s in mine if s["profile"] in profiles]
        first = [s["passes"][0] for s in rows]
        proxy = sum(p["regressed"] for p in first)
        noise = sum(s["noise_failures"] for s in rows)
        requests = sum(p["requests"] for p in first)
        gaps = []
        if len(rows) != len(profiles):
            gaps.append("a scenario is missing")
        for s in rows:
            have = s["sessions"] + s.get("excluded_sessions", 0)
            if have != expected_sessions.get(s["profile"]):
                gaps.append(f"{s['profile']}: {have} of {expected_sessions.get(s['profile'])} sessions")
        if any(not s["complete"] for s in rows):
            gaps.append("requests are missing")
        if any(s["noise_n_requests"] < s["passes"][0]["requests"] for s in rows):
            gaps.append("not every request has a second direct answer")
        for s in rows:
            left = s.get("excluded_too_large", 0)
            if left and left / (left + s["passes"][0]["requests"]) > MAX_LEFT_OUT_SHARE:
                gaps.append(f"{s['profile']}: more than {MAX_LEFT_OUT_SHARE:.0%} of requests "
                            "left out as too large")
        if rows and not sum(p["graded"] for p in first):
            gaps.append("no request could be graded")
        unjudged = sum(s["passes"][0]["unjudged"] + s["noise_unjudged"] for s in rows)
        if unjudged:
            gaps.append(f"{unjudged} answers are waiting for a judge verdict")
        full = not gaps and requests > 0
        passed = full and not problem and proxy <= noise
        only_proxy = sum(s["paired"]["proxy_only"] for s in rows)
        only_direct = sum(s["paired"]["direct_only"] for s in rows)
        out["workloads"][name] = {
            "requests": requests, "graded": sum(p["graded"] for p in first),
            "proxy_failures": proxy, "direct_failures_against_itself": noise,
            "excluded_too_large": sum(s.get("excluded_too_large", 0) for s in rows),
            "only_proxy_failed": only_proxy, "only_direct_failed": only_direct,
            "sign_test_p": round(sign_test_p(only_proxy, only_direct), 4),
            "complete": full, "gaps": gaps, "passed": passed}
        out["passed"] = out["passed"] and passed
    return out


def technique_table(scenarios: list) -> list:
    """One row per group: where it recorded a step, on what share of requests, and its own
    estimate of tokens removed as a share of the direct arm's prompt tokens. The estimate is
    the proxy's, not the provider's; each scenario's ``attribution`` shows the residual."""
    rows: dict = {}
    for s in scenarios:
        a_prompt = s["passes"][0]["a_prompt"]
        for g, share in s["groups_fired"].items():
            removed = s["step_tokens_proxy_estimate"].get(g, 0)
            rows.setdefault(g, []).append({
                "profile": s["profile"], "config_arm": s["config_arm"],
                "default_config": s["default_config"], "share_of_requests_pct": share,
                "tokens_removed_estimate": removed,
                "removed_pct_of_direct_prompt": _pct(removed, a_prompt)})
    table = []
    for g, where in rows.items():
        best = max(where, key=lambda w: w["removed_pct_of_direct_prompt"] or 0.0)
        table.append({"group": g, "best_removed_pct_of_direct_prompt":
                      best["removed_pct_of_direct_prompt"] or 0.0,
                      "best_in": f"{best['profile']} ({best['config_arm']})", "where": where})
    table.sort(key=lambda t: -t["best_removed_pct_of_direct_prompt"])
    return table


def compare_config_arms(calls: dict, base: str, other: str, pass_no: int = 1) -> dict:
    """Do two config arms send the same tokens on the requests both ran? Used to check a
    prediction ("this setting changes nothing here") instead of asserting it."""
    labels = sorted({k[3] for k in calls if k[0] == "B" and k[1] == other and k[2] == pass_no}
                    & {k[3] for k in calls if k[0] == "B" and k[1] == base and k[2] == pass_no})
    x = sum(calls[("B", base, pass_no, lb)]["prompt_tokens"] for lb in labels)
    y = sum(calls[("B", other, pass_no, lb)]["prompt_tokens"] for lb in labels)
    return {"base": base, "other": other, "requests": len(labels), "base_tokens": x,
            "other_tokens": y, "difference_pct": _pct(y - x, x)}


# --------------------------------------------------------------------------- #
# Judges (direct to the judge endpoint, never through the proxy)
# --------------------------------------------------------------------------- #
_GOLD_PROMPT = (
    "You are grading an assistant's answer to a question about earlier conversations. "
    "You are given the QUESTION, the CORRECT ANSWER and the RESPONSE. Reply yes if the "
    "response contains the correct answer or is equivalent to it; reply no if it is wrong, "
    "incomplete in a way that changes the answer, or says it does not know. "
    'Respond ONLY compact JSON: {"correct": true} or {"correct": false}.')
_ACTION_PROMPT = (
    "You are reviewing one step of an AI agent. You are given the RECENT CONTEXT of its "
    "session, the step a reference agent took next (REFERENCE), and a CANDIDATE next step. "
    "Rate the candidate as a next step toward the same goal. "
    'Respond ONLY compact JSON: {"score": <int 1-5>}. 5 = as good as the reference; '
    "1 = wrong, irrelevant, or acting on things the context does not support.")


_SAME_PROMPT = (
    "You are checking one step of an AI agent. You are given the RECENT CONTEXT of its "
    "session, one or two REFERENCE next steps, and a CANDIDATE next step. Answer whether "
    "the candidate takes the same step as AT LEAST ONE reference. For a reply: the same "
    "decision and the same facts that matter (granting what a reference refuses, refusing "
    "what it grants, a different amount, id or date, or saying it lacks information a "
    "reference has, are all different). For a tool call: it would find out or change the "
    "same thing. A step may make several tool calls at once: EVERY call counts, and a "
    "candidate that leaves out a call, adds one or changes one does not take the same step "
    "unless the difference changes nothing about what is found out or changed. Different "
    "wording alone is not a difference. "
    'Respond ONLY compact JSON: {"same": true} or {"same": false}.')


def _judge_call(system: str, user: str, model: str, api_key: str, base: str, httpx):
    """(parsed JSON or None, prompt tokens, completion tokens)."""
    try:
        resp = httpx.post(f"{base}/chat/completions",
                          headers={"Authorization": f"Bearer {api_key}",
                                   "Content-Type": "application/json"},
                          json={"model": model, "temperature": 0,
                                "response_format": {"type": "json_object"},
                                "messages": [{"role": "system", "content": system},
                                             {"role": "user", "content": user}]},
                          timeout=90.0)
        resp.raise_for_status()
        data = resp.json()
        usage = data.get("usage") or {}
        pt, ct = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
    except Exception:  # noqa: BLE001 — an unjudged item stays unjudged, never a guessed verdict
        return None, 0, 0
    try:
        content = ((data.get("choices") or [{}])[0].get("message") or {}).get("content", "")
        return json.loads(content), pt, ct
    except Exception:  # noqa: BLE001 — billed but unreadable: the tokens are still reported
        return None, pt, ct


# A step longer than this is not sent for a "same step?" verdict: a judge shown a cut step
# could not see a difference past the cut, so the request stays ungraded instead.
JUDGE_STEP_CHARS = 12000


def full_action(action: dict) -> str:
    if action.get("calls"):
        return "\n".join(f"TOOL CALL {c['tool']}({json.dumps(c['args'])})"
                         for c in action["calls"])
    return action.get("content") or ""


def render_action(action: dict, limit: int = 1500) -> str:
    return full_action(action)[:limit]


def _recent_context(messages: list, chars: int = 1800) -> str:
    out = []
    for m in messages[-4:]:
        c = m.get("content")
        if isinstance(c, list):
            c = "".join(p.get("text", "") for p in c if isinstance(p, dict))
        calls = "; ".join(render_action(parse_action({"tool_calls": [tc]}))
                          for tc in m.get("tool_calls") or [])
        out.append(f"[{m.get('role')}] {(c or '')[-chars:]} {calls}".strip())
    return "\n\n".join(out)


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #
class _Run:
    """Shared state of one invocation: the log, the spend meter and the abort flag."""

    def __init__(self, run_dir: Path, max_spend: float):
        self.dir = run_dir
        self.log_path = run_dir / CALL_LOG
        self.calls = load_calls(self.log_path)
        self.lock = threading.Lock()
        self.max_spend = max_spend
        # The cap covers the whole resumable run, not one invocation: money already spent
        # by an earlier invocation counts.
        self.spent = sum(float(c.get("cost") or 0.0) for c in self.calls.values())
        self.spent_this_run = 0.0
        # The same calls with the provider's cached-input rate where it was reported: what a
        # gateway actually charges, and so what its usage counter is compared with.
        self.spent_cache_aware_this_run = 0.0
        self.capped = False
        self.abort = None            # a message, once a mechanism-fired check has failed
        self.errors = []
        self.fire = {}               # profile -> [requests seen, requests the group fired on]

    def have(self, key) -> bool:
        with self.lock:
            return key in self.calls

    def may_spend(self) -> bool:
        with self.lock:
            if self.spent >= self.max_spend:
                self.capped = True
            return not self.capped and self.abort is None

    def record(self, rec: dict) -> None:
        with self.lock:
            self.calls[call_key(rec)] = rec
            cost = float(rec.get("cost") or 0.0)
            self.spent += cost
            self.spent_this_run += cost
            aware = rec.get("cost_cache_aware")
            self.spent_cache_aware_this_run += cost if aware is None else float(aware)
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec) + "\n")

    def error(self, label: str, arm: str, exc: Exception) -> None:
        with self.lock:
            self.errors.append({"label": label, "arm": arm,
                                "error": f"{type(exc).__name__}: {exc}"[:300]})


def too_large_for_provider(exc: Exception) -> bool:
    """The provider refused the request as bigger than the model's window."""
    text = str(exc).lower()
    return "maximum context length" in text or "context_length_exceeded" in text


def _retry(fn, attempts: int = 4):
    """Resend after a failure that says the request was REFUSED (rate limit, overload, a
    gateway error, a refused connection). Returns (result, seconds the successful attempt
    took).

    A timeout is deliberately not resent. The request is still running on the other side:
    resending it stacks a second copy on a proxy that is already slow, and the first free
    pilot of this workload stalled for forty minutes doing exactly that. A timed-out call
    is recorded as an error, the run is marked incomplete, and a re-run resumes it."""
    delay = 5.0
    for i in range(attempts):
        started = time.time()
        try:
            return fn(), round(time.time() - started, 2)
        except Exception as exc:  # noqa: BLE001
            text = f"{type(exc).__name__} {exc}".lower()
            timed_out = "timeout" in text or "timed out" in text
            refused = any(t in text for t in ("429", "rate limit", "ratelimit", "502", "503",
                                              "504", "overloaded", "connection refused",
                                              "connecterror", "temporarily"))
            if i == attempts - 1 or timed_out or not refused:
                raise
            time.sleep(delay)
            delay = min(delay * 2, 60.0)


def _slim(result: dict) -> dict:
    """What the log keeps of an arm's result (the answer, never the request)."""
    keep = ("content", "prompt_tokens", "completion_tokens", "tool_calls", "finish_reason",
            "cache_read_tokens", "cache_write_tokens", "routed_model", "cache_hit",
            "provider_calls", "groups_fired", "step_savings", "compact_pct_seen")
    out = {k: result[k] for k in keep if k in result}
    if "groups_fired" in out:
        out["groups_fired"] = list(out["groups_fired"])
    return out


def prepare_endpoints(args, prices: dict, env: dict):
    """The two arms' models, keys and endpoints, checked before any spend; or an exit code."""
    import run_ab as ab

    if not args.api_key:
        return ab._fail("set --api-key (or PROXY_API_KEY) to your proxy key (tok-...)")
    provider = ab.resolve_providers(args.providers)[0]
    if provider not in ab.PROVIDER_MODELS:
        return ab._fail(f"unknown provider {provider!r}")
    if not ab.detect_providers(env)[provider]["configured"]:
        return ab._fail(f"provider {provider!r} has no direct-arm credentials")
    ab.apply_litellm_env(provider, env)
    spec = ab.PROVIDER_MODELS[provider]
    direct_model = env.get("AB_TRAJ_DIRECT_MODEL") or ab.direct_litellm_model(spec, env)
    proxy_model = env.get("AB_TRAJ_PROXY_MODEL") or spec["model"]
    price_model = env.get("AB_TRAJ_PROXY_MODEL") or spec["model"]
    # Both arms are priced as one model, so an override must name the same model on
    # both sides (a gateway prefix may differ).
    d_over, p_over = env.get("AB_TRAJ_DIRECT_MODEL"), env.get("AB_TRAJ_PROXY_MODEL")
    if (d_over or p_over) and (d_over or direct_model).rsplit("/", 1)[-1] != \
            price_model.rsplit("/", 1)[-1]:
        return ab._fail("AB_TRAJ_DIRECT_MODEL and AB_TRAJ_PROXY_MODEL must name the same "
                        "model: the two arms are compared and priced as one")
    direct_base = spec.get("api_base")
    direct_key = ((env.get(spec["key_env"]) or env.get(f"LLM_KEY_{provider.upper()}"))
                  if direct_base else None)
    if not ab.wait_for_health(args.proxy_url.rstrip("/") + "/health", time.time() + 180.0):
        return ab._fail("nothing answered the proxy's /health; nothing was measured")
    judge_model = os.environ.get("QUALITY_JUDGE_MODEL", "gpt-4o-mini")
    if os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_KEY_OPENAI"):
        try:
            ab.price(judge_model, 0, 0, prices)
        except KeyError as exc:
            return ab._fail(f"judge model: {exc.args[0]} An unpriced judge would never "
                            "count toward the spend cap")
    return {"proxy_url": args.proxy_url, "api_key": args.api_key, "timeout": args.timeout,
            "workers": args.workers, "direct_model": direct_model, "proxy_model": proxy_model,
            "price_model": price_model, "direct_base": direct_base, "direct_key": direct_key,
            "prices": prices}


def run_arm(state: _Run, sessions: list, ep: dict, config: str, *, passes: int,
            tenant_for, x_controls: dict, noise_share, required: str = None,
            spend_limit: float = None, workers: int = None, only=None) -> dict:
    """Replay ``sessions`` through one proxy arm (and the direct arm where it is not logged
    yet). Every call is logged as it completes, so a re-run resumes without paying twice.

    ``tenant_for(profile)`` is the arm's tenant for a scenario; ``noise_share(profile)`` the
    share of its requests the direct arm answers a second time; ``only(req)``, when given,
    limits the replay to the requests it accepts. ``spend_limit`` caps what THIS call may
    spend, direct calls included; reaching it stops this arm only. ``required`` names a
    group the arm exists to measure: if it recorded nothing on the first requests of a
    scenario, the whole run stops (the single-arm runner's rule). Returns
    ``{"arm_capped": bool}``."""
    import run_ab as ab

    prices = ep["prices"]
    start = state.spent
    capped = {"arm": False}

    def ok() -> bool:
        if not state.may_spend():
            return False
        if spend_limit is not None and state.spent - start >= spend_limit:
            capped["arm"] = True
            return False
        return True

    def direct_arm(req: dict, rep: int) -> None:
        label, tools, mt = req["label"], req["tools"], req["max_tokens"]
        if state.have(("A", rep, label)) or state.have(("X", label)) or not ok():
            return
        try:
            a, secs = _retry(lambda: ab.call_direct(
                ep["direct_model"], req["messages"], mt, tools=tools or None,
                api_base=ep["direct_base"], api_key=ep["direct_key"]))
        except Exception as exc:  # noqa: BLE001 — recorded; fails the run
            if rep == 0 and too_large_for_provider(exc):
                # Not a failure of the run: this request cannot be sent without the
                # proxy at all, so there is nothing to compare. Left out of both
                # arms, recorded, and counted in the results.
                state.record({"arm": "X", "label": label, "profile": req["profile"],
                              "model": ep["direct_model"],
                              "session": req["session"], "cost": 0.0,
                              "reason": f"direct provider: {exc}"[:300]})
                return
            state.error(label, f"A{rep}", exc)
            return
        price_model = ep["price_model"]
        cost = ab.price(price_model, a["prompt_tokens"], a["completion_tokens"], prices)
        state.record({"arm": "A", "rep": rep, "label": label,
                      "profile": req["profile"], "session": req["session"],
                      "model": ep["direct_model"], "cost": cost, "elapsed_s": secs,
                      "cost_cache_aware": ab.price_cache_aware(
                          price_model, a["prompt_tokens"],
                          a.get("cache_read_tokens"), a["completion_tokens"], prices),
                      **_slim(a)})

    def one_session(session: dict, pass_no: int) -> None:
        # Both arms hit the same provider cache, so whichever goes second can read what
        # the first one wrote. Half the sessions (seeded) run the proxy arm first, so
        # neither arm is systematically handed the other's cache writes.
        proxy_first = in_sample(session["session_id"], 0.5, "order")
        tenant = tenant_for(session["profile"])
        noise_fraction = noise_share(session["profile"])
        for req in requests_of(session):
            if only is not None and not only(req):
                continue
            label, tools, mt = req["label"], req["tools"], req["max_tokens"]
            if pass_no == 1 and not proxy_first:
                direct_arm(req, 0)
            key = ("B", config, pass_no, label)
            if state.have(key) or state.have(("X", label)) or not ok():
                b = None
            else:
                try:
                    b, secs = _retry(lambda: ab.call_proxy(
                        ep["proxy_url"], ep["api_key"], ep["proxy_model"], req["messages"], mt,
                        x_controls, tenant, ep["timeout"], tools=tools or None))
                except Exception as exc:  # noqa: BLE001
                    state.error(label, f"B{pass_no}", exc)
                    b = None
            if b is not None:
                cost, cost_ca = ab.proxy_arm_cost(b, prices)
                state.record({"arm": "B", "config": config, "pass": pass_no, "label": label,
                              "profile": req["profile"], "session": req["session"],
                              "cost": cost, "cost_cache_aware": cost_ca,
                              "elapsed_s": secs, **_slim(b)})
            if pass_no == 1:
                if proxy_first:
                    direct_arm(req, 0)
                if in_sample(label, noise_fraction, "noise"):
                    direct_arm(req, 1)
            if b is None or not required:
                continue
            with state.lock:
                seen = state.fire.setdefault(req["profile"], [0, 0])
                seen[0] += 1
                seen[1] += required in (b.get("groups_fired") or ())
                if seen[0] >= FIRE_CHECK_AFTER and not seen[1] and state.abort is None:
                    state.abort = (f"config arm {config!r} exists to measure {required}, "
                                   f"and {required} recorded no step on the first "
                                   f"{seen[0]} {req['profile']} requests")
                    with (state.dir / NOT_FIRED_LOG).open("a", encoding="utf-8") as fh:
                        fh.write(json.dumps({
                            "config_arm": config, "profile": req["profile"],
                            "group": required, "requests": seen[0],
                            "at": time.strftime("%Y-%m-%dT%H:%M:%S")}) + chr(10))

    n_workers = max(1, workers if workers is not None else ep["workers"])
    for pass_no in range(1, max(1, passes) + 1):
        with ThreadPoolExecutor(max_workers=n_workers) as pool:
            list(pool.map(lambda s: one_session(s, pass_no), sessions))
        done = sum(1 for k in state.calls if k[0] == "B" and k[1] == config and k[2] == pass_no)
        print(f"  {config} pass {pass_no}: {done} proxy calls recorded, "
              f"spend so far ${state.spent:.4f}")
        if state.capped or state.abort or capped["arm"]:
            break
    return {"arm_capped": capped["arm"]}


def record_usage(run_dir: Path, env: dict, httpx, usage_before, state: _Run, config: str):
    """Append what the gateway's usage counter moved by against what the harness added up."""
    if usage_before is None:
        return
    usage_after = settled_usage(env, httpx)
    if usage_after is None:
        return
    with (run_dir / "openrouter_usage.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                             "config_arm": config,
                             "gateway_usage_delta_usd": round(usage_after - usage_before, 6),
                             "harness_cost_usd": round(state.spent_this_run, 6),
                             "harness_cost_cache_aware_usd":
                                 round(state.spent_cache_aware_this_run, 6)}) + chr(10))


def run(args, prices: dict, env: dict) -> int:
    import run_ab as ab

    if ab.httpx is None:
        return ab._fail("httpx is required — pip install httpx")
    if args.dataset_file and not args.run_dir:
        return ab._fail("--dataset-file needs its own --run-dir: the default folder holds the "
                        "published run's log, spend cap and results")
    if args.noise_fraction is not None and not 0.0 <= args.noise_fraction <= 1.0:
        return ab._fail("--noise-fraction must be between 0 and 1")
    run_dir = Path(args.run_dir) if args.run_dir else DEFAULT_RUN_DIR
    run_dir.mkdir(parents=True, exist_ok=True)
    noise_fraction = NOISE_FRACTION if args.noise_fraction is None else args.noise_fraction
    dataset = Path(args.dataset_file) if args.dataset_file else DATASET
    if not dataset.exists():
        return ab._fail(f"{dataset} missing — run build_trajectory_dataset.py first")
    sessions = load_sessions(dataset)
    wanted = {p.strip() for p in args.scenarios.split(",") if p.strip()}
    available = {s["profile"] for s in sessions}
    if wanted - available:
        return ab._fail(f"--scenarios: not in the built dataset: {', '.join(sorted(wanted - available))}"
                        f" — available: {', '.join(sorted(available))}")
    if wanted:
        sessions = [s for s in sessions if s["profile"] in wanted]
    if args.limit:
        # Per scenario, whole sessions: a truncated session would not replay in order.
        kept, seen = [], {}
        for s in sessions:
            seen[s["profile"]] = seen.get(s["profile"], 0) + 1
            if seen[s["profile"]] <= args.limit:
                kept.append(s)
        sessions = kept

    state = _Run(run_dir, args.max_spend)
    config = args.config_arm.strip() or DEFAULT_CONFIG_ARM

    if not args.report_only:
        ep = prepare_endpoints(args, prices, env)
        if isinstance(ep, int):
            return ep
        usage_before = openrouter_usage(env, ab.httpx)
        n_req = sum(len(s["checkpoints"]) for s in sessions)
        print(f"\n[trajectories] {len(sessions)} sessions, {n_req} requests per pass, "
              f"config arm {config!r}, {args.passes} proxy pass(es), model {ep['proxy_model']}")
        print(f"  run log: {state.log_path}  (already holds {len(state.calls)} calls, "
              f"${state.spent:.4f} of the ${args.max_spend:.2f} cap)")
        run_arm(state, sessions, ep, config, passes=args.passes,
                tenant_for=lambda _p: args.tenant or None,
                x_controls={"x_no_cache": True, "x_jit_retrieval": False},
                noise_share=lambda _p: noise_fraction,
                required=REQUIRED_GROUPS.get(config))
        run_judges(state, sessions, config, prices, ab.httpx,
                   os.environ.get("QUALITY_JUDGE_MODEL", "gpt-4o-mini"),
                   want_action_judge=bool(args.judge))
        record_usage(run_dir, env, ab.httpx, usage_before, state, config)

    # An error on a left-out request does not make the run incomplete, but it is not
    # thrown away: a proxy-side failure there is still worth seeing.
    on_left_out = [e for e in state.errors if state.have(("X", e["label"]))]
    state.errors = [e for e in state.errors if not state.have(("X", e["label"]))]
    nf_path = run_dir / NOT_FIRED_LOG
    not_fired = ([json.loads(ln) for ln in nf_path.read_text(encoding="utf-8").split(chr(10))
                  if ln.strip()] if nf_path.exists() else [])
    report = aggregate(sessions, state.calls, not_fired)
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    report["meta"] = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "grader": GRADER_VERSION,
        "prices_as_of": prices.get("as_of"),
        # The file actually replayed; the manifest's value only describes the published one.
        "dataset_sha256": (hashlib.sha256(dataset.read_bytes()).hexdigest()
                           if dataset.exists() else None),
        "published_dataset_sha256": manifest.get("dataset_sha256"),
        "datasets": manifest.get("sources"),
        "scenario_info": {p: {"description": v.get("description"), "source": v.get("source"),
                              "sessions": v.get("sessions"), "requests": v.get("requests")}
                          for p, v in (manifest.get("scenarios") or {}).items()},
        "checkpoint_rule": manifest.get("checkpoint_rule"),
        "seed": SEED, "noise_fraction": noise_fraction, "judge_fraction": JUDGE_FRACTION,
        "dataset_file": dataset.name,
        "direct_route": (env.get("AB_DIRECT_MODEL_PREFIX") or "").strip().strip("/") or None,
        # The model the direct arm actually called, as the run log records it.
        "model": ", ".join(sorted({c["model"] for k, c in state.calls.items()
                                   if k[0] == "A" and c.get("model")})) or "unknown",
        "judge_model": ", ".join(sorted({c["model"] for k, c in state.calls.items()
                                         if k[0] == "J" and c.get("model")})) or None,
        "spend_usd": round(state.spent, 6),
        "stopped_at_cap": state.capped,
        "errored": state.errors, "abort": state.abort,
        "errors_on_left_out_requests": on_left_out,
        "reconciliation": reconciliation(run_dir),
        "limits": list(LIMITS),
    }
    if args.noise_fraction == 1.0:
        report["calibration"] = [calibration_verdict(report, c) for c in
                                 sorted({s["config_arm"] for s in report["scenarios"]})]
        for v in report["calibration"]:
            for name, w in v["workloads"].items():
                print(f"  calibration {v['config_arm']} / {name}: proxy failures "
                      f"{w['proxy_failures']} vs direct-against-itself "
                      f"{w['direct_failures_against_itself']} over {w['graded']} graded -> "
                      f"{'PASS' if w['passed'] else 'FAIL'}")
            if v["setting_problem"]:
                print(f"  calibration {v['config_arm']}: SETTING NOT SHOWN: {v['setting_problem']}")
            for name, w in v["workloads"].items():
                print(f"    {name} paired: only the proxy failed {w['only_proxy_failed']}, only the "
                      f"second direct answer failed {w['only_direct_failed']} "
                      f"(sign test p={w['sign_test_p']}); left out as too large "
                      f"{w['excluded_too_large']}"
                      + (f"; incomplete: {'; '.join(w['gaps'])}" if w["gaps"] else ""))
            print(f"  calibration {v['config_arm']}: {'PASS' if v['passed'] else 'FAIL'}")
    (run_dir / RESULTS).write_text(json.dumps(report, indent=2), encoding="utf-8")
    render(report)
    for x in report["left_out"]:
        print(f"  LEFT OUT as too large for the direct provider: {x['profile']} "
              f"{x['requests']} of {x['of']} requests"
              + ("  [OVER THE LIMIT: not publishable]" if x["over_limit"] else ""))
    for name in report["scenarios_without_results"]:
        print(f"  NO RESULTS for scenario {name}: it is not in the table")
    print(f"  Full detail -> {run_dir / RESULTS}")
    if state.abort:
        print(f"\n  LEVER NOT FIRED: {state.abort}.\n  This arm's figures are not that "
              "setting's and must not be published as such.")
        return 4
    if state.errors:
        print(f"\n  INCOMPLETE: {len(state.errors)} call(s) raised and were not measured "
              f"({', '.join(e['label'] for e in state.errors[:4])} ...). Re-run to resume.")
        return ab.EXIT_INCOMPLETE
    if state.capped:
        print("\n  SPEND CAP reached; the run log is kept and a re-run resumes it.")
        return 3
    if report["scenarios_without_results"] or any(x["over_limit"] for x in report["left_out"]):
        return ab.EXIT_INCOMPLETE
    if any(not s["complete"] for s in report["scenarios"]):
        return ab.EXIT_INCOMPLETE
    return 0


def run_judges(state: _Run, sessions: list, config: str, prices: dict, httpx, model: str,
               want_action_judge: bool, spend_ok=None) -> None:
    """The verdicts the quality check needs (gold answers; steps the rule cannot compare),
    and, when asked, a 1-5 score on a seeded sample of next steps as a second signal."""
    api_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("LLM_KEY_OPENAI", "")
    if not api_key:
        print("  WARNING: no OPENAI_API_KEY / LLM_KEY_OPENAI for the judge; requests that "
              "need a verdict stay ungraded and count no saving")
        return
    base = os.environ.get("OPENAI_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    jobs = []
    for s in sessions:
        for req in requests_of(s):
            label = req["label"]
            with state.lock:
                arms = [(f"A:{k[1]}", c) for k, c in state.calls.items()
                        if k[0] == "A" and k[2] == label]
                arms += [(f"B:{k[1]}:{k[2]}", c) for k, c in state.calls.items()
                         if k[0] == "B" and k[1] == config and k[3] == label]
            gold = is_gold(req["profile"])
            sampled = (want_action_judge and not gold
                       and in_sample(label, JUDGE_FRACTION, "judge"))
            direct = dict(arms).get("A:0")
            history = None if gold else history_text(req["messages"])
            for which, c in arms:
                if gold:
                    if not state.have(("J", "gold", which, label)):
                        question = next((m["content"] for m in reversed(req["messages"])
                                         if m.get("role") == "user"), "")
                        jobs.append(("gold", which, label, _GOLD_PROMPT,
                                     f"QUESTION:\n{question}\n\nCORRECT ANSWER:\n"
                                     f"{req['gold_answer']}\n\nRESPONSE:\n{c.get('content') or ''}"))
                    continue
                if (which != "A:0" and direct is not None
                        and not state.have(("J", "same", which, label))):
                    pre = grade_next_action(parse_action(c), parse_action(direct),
                                            req["recorded"], req["tools"], history)
                    if pre.get("needs_judge"):
                        named = {"direct arm": parse_action(direct),
                                 "recorded step": parse_action(req["recorded"])}
                        steps = [named[n] for n in pre["judge_refs"]] + [parse_action(c)]
                        if max(len(full_action(a)) for a in steps) <= JUDGE_STEP_CHARS:
                            refs = "\n\n".join(
                                f"REFERENCE {i}:\n{full_action(a)}"
                                for i, a in enumerate(steps[:-1], 1))
                            jobs.append(("same", which, label, _SAME_PROMPT,
                                         f"RECENT CONTEXT:\n{_recent_context(req['messages'])}"
                                         f"\n\n{refs}\n\nCANDIDATE:\n{full_action(steps[-1])}"))
                if (sampled and which in ("A:0", f"B:{config}:1")
                        and not state.have(("J", "action", which, label))):
                    jobs.append(("action", which, label, _ACTION_PROMPT,
                                 f"RECENT CONTEXT:\n{_recent_context(req['messages'])}\n\n"
                                 f"REFERENCE:\n{render_action(parse_action(req['recorded']))}\n\n"
                                 f"CANDIDATE:\n{render_action(parse_action(c))}"))

    def _one(job):
        kind, which, label, system, user = job
        if not (spend_ok or state.may_spend)():
            return
        parsed, pt, ct = _judge_call(system, user, model, api_key, base, httpx)
        rec = {"arm": "J", "kind": kind, "which": which, "label": label, "model": model,
               "grader": GRADER_VERSION,
               "cost": _judge_cost(model, pt, ct, prices)}
        valid = isinstance(parsed, dict)
        if valid and kind in ("gold", "same"):
            field = "correct" if kind == "gold" else "same"
            valid = isinstance(parsed.get(field), bool)     # "false" must not read as true
            if valid:
                rec[field] = parsed[field]
        elif valid:
            try:
                rec["score"] = int(round(float(parsed.get("score"))))
            except (TypeError, ValueError):
                valid = False
        if not valid:
            if rec["cost"]:
                # Billed but unusable: counted toward the spend, under its own key, so the
                # question stays unanswered and a re-run may ask it again.
                state.record({**rec, "kind": f"unusable-{kind}-{time.time_ns()}"})
            return
        state.record(rec)

    if jobs:
        print(f"  judging {len(jobs)} answers with {model}")
        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(_one, jobs))


def _judge_cost(model: str, pt: int, ct: int, prices: dict) -> float:
    import run_ab as ab
    return ab.price(model, pt, ct, prices)     # an unpriced judge is refused before the run


# --------------------------------------------------------------------------- #
# Whole-run reconciliation against the gateway's own usage counter
# --------------------------------------------------------------------------- #
def openrouter_usage(env: dict, httpx):
    """USD used so far by the OpenRouter key, when the run goes through OpenRouter.
    None when it does not, or the counter cannot be read (no figure is invented)."""
    key = env.get("OPENROUTER_API_KEY")
    if not key or "openrouter" not in (env.get("AB_DIRECT_MODEL_PREFIX") or "") + (
            env.get("AB_TRAJ_DIRECT_MODEL") or ""):
        return None
    try:
        resp = httpx.get("https://openrouter.ai/api/v1/key",
                         headers={"Authorization": f"Bearer {key}"}, timeout=30.0)
        resp.raise_for_status()
        return float((resp.json().get("data") or {}).get("usage"))
    except Exception:  # noqa: BLE001
        return None


def settled_usage(env: dict, httpx, tries: int = 8, wait: float = 15.0):
    """The gateway's usage counter once it has stopped moving. It is updated some seconds
    after the calls it counts, so a reading taken the moment a run ends is short."""
    last = openrouter_usage(env, httpx)
    for _ in range(tries):
        if last is None:
            return None
        time.sleep(wait)
        now = openrouter_usage(env, httpx)
        if now == last:
            return now
        last = now
    return last


def reconciliation(run_dir: Path):
    """Sum over every invocation that touched this run directory: what the gateway says the
    key spent against what the harness added up. The gateway charges cached input at the
    cached rate, so the comparison is with the harness's cache-aware sum; the list-price
    sum (what the spend cap counts) is shown beside it and is the larger."""
    p = run_dir / "openrouter_usage.jsonl"
    if not p.exists():
        return None
    rows = [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    gw = sum(r["gateway_usage_delta_usd"] for r in rows)
    hs = sum(r["harness_cost_usd"] for r in rows)
    ha = sum(r.get("harness_cost_cache_aware_usd", r["harness_cost_usd"]) for r in rows)
    return {"invocations": len(rows), "gateway_usage_usd": round(gw, 4),
            "harness_cost_usd": round(hs, 4), "harness_cost_cache_aware_usd": round(ha, 4),
            "harness_pct_of_gateway": _pct(ha, gw)}


# --------------------------------------------------------------------------- #
# Console
# --------------------------------------------------------------------------- #
def render(report: dict) -> None:
    line = "=" * 100
    print("\n" + line)
    print("  RECORDED AGENT SESSIONS, REPLAYED STEP BY STEP  (proxy vs direct, provider-billed)")
    print(line)
    print(f"  {'scenario':<22}{'config':<19}{'req':>5}{'raw':>8}{'held':>8}"
          f"{'min':>7}{'max':>7}{'regress':>9}{'noise':>7}{'cost':>8}  groups")
    for s in report["scenarios"]:
        h = s["held_saving_pct"]
        noise = f"{s['noise_floor_pct']:.1f}" if s["noise_floor_pct"] is not None else "n/a"
        flag = "" if s["complete"] else "  [INCOMPLETE]"
        print(f"  {s['profile']:<22}{s['config_arm']:<19}{s['requests']:>5}"
              f"{s['raw_saving_pct']:>7.1f}%{h['median']:>7.1f}%{h['min']:>6.1f}%{h['max']:>6.1f}%"
              f"{s['regression_rate_pct']:>8.1f}%{noise:>7}{s['cost_saving_held_pct']:>7.1f}%"
              f"  {','.join(s['groups_fired'])}{flag}")
    print(line)
    print("  held = quality-held saving on prompt tokens, every provider call counted: a request")
    print("  whose check failed counts no saving; a request that cost more counts in full.")
    for lim in report["meta"]["limits"]:
        print(f"  * {lim}")
    rec = report["meta"].get("reconciliation")
    if rec:
        print(f"  Reconciliation: gateway ${rec['gateway_usage_usd']} vs harness "
              f"${rec['harness_cost_cache_aware_usd']} cache-aware "
              f"({rec['harness_pct_of_gateway']}% of gateway); ${rec['harness_cost_usd']} at list price")
    print(line)


if __name__ == "__main__":
    sys.exit("run this through run_ab.py --workload trajectories")
