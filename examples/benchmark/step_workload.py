#!/usr/bin/env python3
"""Savings per proxy step and blended: ``run_ab.py --workload steps``.

The recorded agent sessions (``build_trajectory_dataset.py``) are replayed once direct to the
provider and once per *arm*, each arm a tenant of one running proxy (``step_arms.py``,
pinned by ``pin_config.py --profile steps``):

* ``control``      every optimisation step off. Its billed prompt tokens must equal the
                   direct arm's exactly, or nothing else here can be trusted.
* ``step-GNN``     control plus one step. Offered every scenario; a seeded probe of five
                   final checkpoints decides whether the step acts there at all.
* ``step-G05``     the answer cache, on its own two-pass procedure (an instrument).
* ``defaults``     the default install: the headline "out of the box" column.
* ``recommended``  the settings that passed calibration: the "recommended" column.

Three stages, each in a run folder of its own named by a hash of its run manifest (model,
config, dataset, grader, arms), so a free or quick run can never be resumed into a paid one:

* ``--stage quick``      two sessions per scenario, every arm: a plumbing check.
* ``--stage calibrate``  the calibration sets: which candidate settings hold quality.
* ``--stage final``      the published set: the figures.

Every call is logged as it completes and the report is a pure function of the log, the
manifest and the orchestrator's state, so ``--report-only`` rebuilds it without a call.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import step_arms as sa  # noqa: E402
import trajectory_workload as tw  # noqa: E402

REPO = HERE.parent.parent
CONFIG = REPO / "config" / "config.yaml"
RUN_BASE = HERE / "temp" / "steps_run"
CALIBRATION_DATASETS = (HERE / "temp" / "trajectory_calibration.jsonl",
                        HERE / "temp" / "step_calibration_extra.jsonl")
MANIFEST_FILE = "run_manifest.json"
STATE_FILE = "steps_state.json"
RESULTS_FILE = "step_results.json"
RESULTS_MD = "step_results.md"
STAGES = ("quick", "calibrate", "final")
QUICK_SESSIONS = 2
ARM_CAP_MARGIN = 1.25          # an arm's cap is its estimated bill times this
ARM_CAP_FLOOR = 0.05
CACHE_LIFETIME_S = 45 * 60     # the answer cache's shortest entry lifetime
NOT_HELD_P = 0.05
OUTPUT_TOKENS_PER_CALL = 150   # estimate only, for --dry-run-cost
JUDGE_TOKENS = (1500, 20)      # prompt, completion per judge verdict (estimate)
JUDGED_SHARE = 0.4             # share of non-gold proxy answers expected to need a judge

EXIT_OK, EXIT_CONFIG, EXIT_CAP, EXIT_INCOMPLETE = 0, 1, 3, 5


# --------------------------------------------------------------------------- #
# Selection: which sessions each arm replays
# --------------------------------------------------------------------------- #
def _seeded(key: str, salt: str) -> str:
    return hashlib.sha256(f"{tw.SEED}:{salt}:{key}".encode("utf-8")).hexdigest()


def by_profile(sessions: list) -> dict:
    out: dict = {}
    for s in sessions:
        out.setdefault(s["profile"], []).append(s)
    return out


def approx_tokens(req: dict) -> int:
    """Prompt tokens of one request, estimated from its text (about four characters each)."""
    return max(1, len(json.dumps(req["messages"])) // 4 + len(json.dumps(req["tools"])) // 4)


def request_tokens(sessions: list, manifest: dict | None = None) -> dict:
    """{label: prompt tokens}: the manifest's counted figure where it has one, else an
    estimate from the text."""
    counted = {}
    for name, sc in ((manifest or {}).get("scenarios") or {}).items():
        for sel in sc.get("selected") or []:
            for n, tok in enumerate(sel.get("prompt_tokens") or [], 1):
                counted[f"{name}/{sel['session_id']}/c{n}"] = int(tok)
    out = {}
    for s in sessions:
        for r in tw.requests_of(s):
            out[r["label"]] = counted.get(r["label"]) or approx_tokens(r)
    return out


def scenario_sizes(sessions: list, tokens: dict) -> dict:
    """{profile: (requests, direct prompt tokens)} over the whole stage dataset."""
    out: dict = {}
    for s in sessions:
        n, t = out.get(s["profile"], (0, 0))
        reqs = tw.requests_of(s)
        out[s["profile"]] = (n + len(reqs), t + sum(tokens[r["label"]] for r in reqs))
    return out


def second_answer_share(stage: str, profile: str, sizes: dict) -> float:
    """Share of a scenario's requests the direct arm answers a second time."""
    if stage == "calibrate":
        return 1.0                     # the calibration rule needs every request paired
    n = sizes.get(profile, (0, 0))[0]
    return 1.0 if n <= sa.SMALL_SCENARIO_REQUESTS else sa.SECOND_ANSWER_SHARE_LARGE


def arm_sessions(arm: sa.Arm, stage: str, groups: dict, sizes: dict) -> dict:
    """{profile: [session, ...]} that ``arm`` replays in ``stage``. Whole sessions only."""
    out = {}
    for profile in arm.offered(list(groups)):
        ss = groups[profile]
        if stage == "quick":
            ss = ss[:QUICK_SESSIONS]
        elif arm.sessions_per_scenario:
            ss = ss[:arm.sessions_per_scenario]
        elif stage == "final" and (arm.kind == "cache" or (
                arm.kind == "step" and sizes[profile][1] > sa.HALF_SAMPLE_ABOVE_TOKENS)):
            ss = [s for s in ss if tw.in_sample(s["session_id"], sa.HALF_SAMPLE_SHARE, "steps-half")]
        if ss:
            out[profile] = ss
    return out


def probe_labels(sessions: list) -> list:
    """The seeded probe: the final checkpoint of PROBE_SESSIONS sessions (all of them when
    there are fewer). Final checkpoints are the longest prompts, where a step has most to
    act on. The same labels every time."""
    picked = sorted(sessions, key=lambda s: _seeded(s["session_id"], "probe"))[:sa.PROBE_SESSIONS]
    return [tw.requests_of(s)[-1]["label"] for s in picked]


# --------------------------------------------------------------------------- #
# Manifest, folder, state
# --------------------------------------------------------------------------- #
def _arm_entry(arm: sa.Arm, sel: dict, stage: str, sizes: dict) -> dict:
    return {"name": arm.name, "kind": arm.kind, "step": arm.step,
            "tenants": {p: arm.tenant_for(p) for p in sel},
            "sessions": {p: [s["session_id"] for s in ss] for p, ss in sel.items()},
            "second_answer_share": {p: second_answer_share(stage, p, sizes) for p in sel},
            "passes": arm.passes, "switches": arm.x_controls(), "probe": arm.probe,
            "settings": [list(x) for x in arm.settings]}


def build_manifest(stage: str, arm_list: list, groups: dict, sizes: dict, model: dict,
                   config_text: str, dataset_hash: str) -> dict:
    arms = [_arm_entry(a, arm_sessions(a, stage, groups, sizes), stage, sizes) for a in arm_list]
    return {"stage": stage, "model": model, "config_hash": sa.config_hash(config_text),
            "dataset_hash": dataset_hash, "grader": tw.GRADER_VERSION, "arms": arms}


def manifest_hash(manifest: dict) -> str:
    return hashlib.sha256(json.dumps(manifest, sort_keys=True).encode("utf-8")).hexdigest()


def run_folder(manifest: dict, explicit: str = "") -> tuple:
    """(folder, error). One folder per manifest: a resume against another manifest, model
    or dataset is refused, so a free run's direct answers are never reused as a paid one's
    (the direct arm's log key carries no model)."""
    folder = Path(explicit) if explicit else RUN_BASE / f"{manifest['stage']}-{manifest_hash(manifest)[:12]}"
    p = folder / MANIFEST_FILE
    if p.exists():
        have = json.loads(p.read_text(encoding="utf-8"))
        if manifest_hash(have) != manifest_hash(manifest):
            diff = [k for k in manifest if have.get(k) != manifest.get(k)]
            return folder, (f"{folder} holds a run with a different manifest ({', '.join(diff)} "
                            "differ); it cannot be resumed with this one. Use a new folder.")
    return folder, None


def load_state(folder: Path) -> dict:
    p = folder / STATE_FILE
    base = {"not_acting": [], "invalid": {}, "arm_spend": {}, "cache": {}, "skipped": {},
            "not_run": {}}
    if p.exists():
        base.update(json.loads(p.read_text(encoding="utf-8")))
    return base


def save_state(folder: Path, st: dict) -> None:
    (folder / STATE_FILE).write_text(json.dumps(st, indent=2, sort_keys=True), encoding="utf-8")


def is_not_acting(st: dict, arm: str, profile: str) -> bool:
    return any(x["arm"] == arm and x["profile"] == profile for x in st["not_acting"])


# --------------------------------------------------------------------------- #
# Cost estimate
# --------------------------------------------------------------------------- #
def estimate(manifest: dict, groups: dict, tokens: dict, prices: dict, price_model: str,
             judge_model: str) -> list:
    """Per arm, in priority order: (name, upper-bound USD, probe-only USD, prompt tokens).
    Direct calls are charged to the first arm that needs them, as they are at run time.
    The upper bound assumes a probed step acts on every scenario it is offered; the
    probe-only figure assumes it acts on none."""
    import run_ab as ab

    def usd(pt, calls):
        return ab.price(price_model, pt, calls * OUTPUT_TOKENS_PER_CALL, prices)

    def judge_usd(n):
        try:
            return n * ab.price(judge_model, *JUDGE_TOKENS, prices)
        except KeyError:
            return 0.0

    sessions_by_id = {(s["profile"], s["session_id"]): s for ss in groups.values() for s in ss}
    have_direct, have_second = set(), set()
    out = []
    for a in manifest["arms"]:
        full = probe = 0.0
        full_tok = 0
        for profile, ids in a["sessions"].items():
            reqs = [r for sid in ids for r in tw.requests_of(sessions_by_id[(profile, sid)])]
            probe_set = set(probe_labels([sessions_by_id[(profile, sid)] for sid in ids])) \
                if a["probe"] else {r["label"] for r in reqs}
            share = a["second_answer_share"][profile]
            for r in reqs:
                lb, pt = r["label"], tokens[r["label"]]
                cost = usd(pt, 1) * a["passes"]
                if lb not in have_direct:
                    have_direct.add(lb)
                    cost += usd(pt, 1)
                if tw.in_sample(lb, share, "noise") and lb not in have_second:
                    have_second.add(lb)
                    cost += usd(pt, 1)
                gold = tw.is_gold(profile)
                cost += judge_usd(1 if gold else JUDGED_SHARE)
                full += cost
                full_tok += pt * a["passes"]
                if lb in probe_set:
                    probe += cost
        out.append((a["name"], round(full, 4), round(probe, 4), full_tok))
    return out


# --------------------------------------------------------------------------- #
# Live checks
# --------------------------------------------------------------------------- #
def preflight(httpx, proxy_url: str, api_key: str, tenant: str, expected: dict) -> str | None:
    """None, or why this tenant does not show the arm's configuration."""
    try:
        resp = httpx.get(proxy_url.rstrip("/") + "/v1/groups",
                         headers={"Authorization": f"Bearer {api_key}", "X-Tenant-ID": tenant},
                         timeout=30.0)
        resp.raise_for_status()
        body = resp.json()
    except Exception as exc:  # noqa: BLE001
        return f"GET /v1/groups failed: {type(exc).__name__}: {exc}"[:300]
    if body.get("tenant_id") != tenant:
        return (f"the proxy answered as tenant {body.get('tenant_id')!r}, not {tenant!r}: is the "
                "key an admin key? A non-admin key ignores X-Tenant-ID")
    got = body.get("groups") or {}
    wrong = sorted(k for k in set(got) | set(expected) if got.get(k) != expected.get(k))
    if wrong:
        return ("enable map differs from the arm's: " + ", ".join(
            f"{k} is {got.get(k)} not {expected.get(k)}" for k in wrong[:6])
            + ": was the proxy restarted after `pin_config.py --profile steps`?")
    return None


def pinned_overlay_problem(config: dict, arm: sa.Arm, profile: str) -> str | None:
    """None, or why the pinned config's tenant block is not the arm's. The endpoint shows
    booleans only, so a sub-setting rests on this check of the file plus its hash."""
    tid = arm.tenant_for(profile)
    want = sa.overlay_for(arm, profile)
    have = (((config.get("tenants") or {}).get(tid) or {}).get("groups"))
    if (want or None) != (have or None):
        return (f"config.yaml's tenants.{tid} is not this arm's configuration: re-run "
                "`pin_config.py --profile steps` and restart the proxy")
    return None


def flush_tenant(tenant: str) -> str:
    """Delete one tenant's cached answers and compression results (Redis prefix and the
    Postgres semantic-cache rows), as clear-cache.sh does for the benchmark tenant."""
    script = ('prefix="t:$1:"; keys=$(redis-cli KEYS "${prefix}*"); '
              'n=$(printf "%s" "$keys" | grep -c .); '
              'if [ "$n" -gt 0 ]; then printf "%s\\n" "$keys" | xargs redis-cli del >/dev/null; fi; '
              'echo "$n"')
    try:
        r = subprocess.run(["docker", "compose", "exec", "-T", "redis", "sh", "-c", script,
                            "sh", tenant], cwd=REPO, capture_output=True, text=True, timeout=60)
        n = (r.stdout or "").strip().splitlines()[-1:] or ["?"]
        subprocess.run(["docker", "compose", "exec", "-T", "postgres", "psql", "-U", "token_opt",
                        "-d", "token_opt", "-c",
                        f"DELETE FROM cache_l2 WHERE tenant_id = '{tenant}';"],
                       cwd=REPO, capture_output=True, text=True, timeout=60)
        return f"flushed {n[0]} cached key(s) of {tenant}"
    except Exception as exc:  # noqa: BLE001 — the pass-1 cache-hit check still guards
        return f"could not flush {tenant}: {type(exc).__name__}"


# --------------------------------------------------------------------------- #
# Per-arm results
# --------------------------------------------------------------------------- #
def acted(rec: dict, step: str) -> bool:
    if step == sa.CACHE_STEP:
        return bool(rec.get("cache_hit"))
    return int((rec.get("step_savings") or {}).get(step) or 0) > 0


def arm_calls(calls: dict, arm: str) -> dict:
    """The direct calls, verdicts on them and on this arm's answers, and this arm's calls."""
    out = {}
    for k, c in calls.items():
        if k[0] in ("A", "X"):
            out[k] = c
        elif k[0] == "B" and k[1] == arm:
            out[k] = c
        elif k[0] == "J" and (str(k[2] or "").startswith("A:")
                              or str(k[2] or "").startswith(f"B:{arm}:")):
            out[k] = c
    return out


def foreign_savings(calls: dict, arm: str, step: str) -> list:
    """Labels where an arm recorded a saving for a step it does not have on."""
    bad = []
    for k, c in calls.items():
        if k[0] == "B" and k[1] == arm:
            for g, n in (c.get("step_savings") or {}).items():
                if g in sa.SAVINGS_GROUPS and g != step and int(n or 0) > 0:
                    bad.append(f"{k[3]} ({g})")
    return bad


def control_mismatches(calls: dict) -> list:
    out = []
    for k, c in calls.items():
        if k[0] == "B" and k[1] == "control":
            a = calls.get(("A", 0, k[3]))
            if a and int(a["prompt_tokens"]) != int(c["prompt_tokens"]):
                out.append({"label": k[3], "direct": a["prompt_tokens"],
                            "control": c["prompt_tokens"]})
    return out


def verdict(paired: dict) -> dict:
    """Held / not held / inconclusive, from the pairs where the direct arm answered twice."""
    po, do, n = paired.get("proxy_only", 0), paired.get("direct_only", 0), paired.get("pairs", 0)
    p = tw.sign_test_p(po, do)
    if po > do and p < NOT_HELD_P:
        v = "not held"
    elif n >= 1 and po <= do:
        v = "held"
    else:
        v = "inconclusive"
    return {"verdict": v, "proxy_only_failed": po, "direct_only_failed": do, "pairs": n,
            "p": round(p, 4)}


def scenario_result(row: dict, calls: dict, arm: str, step: str, pass_no: int = 1) -> dict:
    p = next(x for x in row["passes"] if x["pass"] == pass_no)
    labels = [k[3] for k in calls if k[0] == "B" and k[1] == arm and k[2] == pass_no
              and k[3].startswith(row["profile"] + "/")]
    fired = sum(acted(calls[("B", arm, pass_no, lb)], step) for lb in labels) if step else None
    q = verdict(p["paired"])
    figure = p["held_saving_pct"]
    return {"profile": row["profile"], "pass": pass_no, "requests": p["requests"],
            "direct_prompt": p["a_prompt"], "arm_prompt": p["b_prompt"], "arm_held": p["b_held"],
            "side_prompt": p["side_prompt"], "raw_saving_pct": p["raw_saving_pct"],
            "held_saving_pct": figure if q["verdict"] != "not held" else None,
            "withheld": q["verdict"] == "not held", "ci95": row["held_saving_pct"]["ci95"],
            "acted_on": fired, "quality": q, "regression_rate_pct": p["regression_rate_pct"],
            "direct_disagreement_pct": row["noise_floor_pct"],
            "completion_tokens": {"direct": p["a_completion"], "proxy": p["b_completion"]},
            "complete": row["complete"], "graded_by": p["graded_by"]}


def blend(rows: list) -> dict | None:
    """Σ saved ÷ Σ direct over the scenarios; a not-held scenario counts zero saving with its
    tokens kept in the denominator. A pooled test over every pair decides the headline."""
    if not rows:
        return None
    a = sum(r["direct_prompt"] for r in rows)
    b = sum(r["direct_prompt"] if r["withheld"] else r["arm_held"] for r in rows)
    pooled = verdict({"proxy_only": sum(r["quality"]["proxy_only_failed"] for r in rows),
                      "direct_only": sum(r["quality"]["direct_only_failed"] for r in rows),
                      "pairs": sum(r["quality"]["pairs"] for r in rows)})
    pct = round(100.0 * (a - b) / a, 2) if a else None
    return {"saving_pct": None if pooled["verdict"] == "not held" else pct,
            "withheld": pooled["verdict"] == "not held", "computed_pct": pct,
            "direct_prompt": a, "scenarios": len(rows), "pooled_quality": pooled,
            "shares": {r["profile"]: round(100.0 * r["direct_prompt"] / a, 1) if a else None
                       for r in rows}}


def history_check(want):
    """The calibration setting check for a candidate: the history share the proxy reports
    must be the candidate's (or none, when the candidate does not set one)."""
    def check(_config, rows):
        seen = set()
        for s in rows:
            seen |= set(s.get("compact_pcts_seen") or ())
        if want is not None and seen != {want}:
            return (f"the proxy's history steps show {sorted(seen) or 'no compaction'}, not "
                    f"{want}%: was it restarted with the steps pin?")
        if want is None and seen:
            return f"history was compacted ({sorted(seen)}%) in an arm that should not compact"
        return None
    return check


CODING = ("traj_code_openhands", "traj_code_sweagent", "traj_code_long")


def class_workloads(cls: str, available) -> dict:
    """The workloads a candidate of ``cls`` must hold on, each judged on its own."""
    if cls == "chat":
        w = {"long chat": tuple(p for p in available if sa.scenario_class(p) == "chat")}
    else:
        agent = [p for p in available if sa.scenario_class(p) == cls]
        w = {"coding": tuple(p for p in agent if p in CODING),
             "tool agents": tuple(p for p in agent if p not in CODING)}
    return {k: v for k, v in w.items() if v}


def report(manifest: dict, sessions: list, calls: dict, st: dict, meta: dict) -> dict:
    groups = by_profile(sessions)
    out = {"stage": manifest["stage"], "arms": [], "meta": meta,
           "control_mismatches": control_mismatches(calls), "not_acting": st["not_acting"],
           "invalid": st["invalid"], "skipped": st["skipped"], "not_run": st["not_run"],
           "steps": [],
           "calibration": [], "incomplete": []}
    by_name = {a.name: a for a in sa.arms(manifest["stage"])}
    for entry in manifest["arms"]:
        name = entry["name"]
        arm = by_name.get(name)
        label = st["cache"].get("attempt_name", name) if entry["kind"] == "cache" else name
        sel = {p: [s for s in groups.get(p, []) if s["session_id"] in ids]
               for p, ids in entry["sessions"].items()}
        ran = {p: ss for p, ss in sel.items() if not is_not_acting(st, name, p)}
        row = {"name": name, "kind": entry["kind"], "step": entry["step"],
               "scenarios": [], "not_acting": sorted(p for p in sel if p not in ran),
               "invalid": st["invalid"].get(name), "skipped": st["skipped"].get(name),
               "not_run": st["not_run"].get(name)}
        mine = arm_calls(calls, label)
        if any(k[0] == "B" for k in mine) and ran:
            agg = tw.aggregate([s for ss in ran.values() for s in ss], mine)
            for r in agg["scenarios"]:
                passes = [1] if entry["kind"] != "cache" else [x["pass"] for x in r["passes"]]
                for pn in passes:
                    row["scenarios"].append(scenario_result(r, mine, label, entry["step"], pn))
            for prof in agg["scenarios_without_results"]:
                out["incomplete"].append(f"{name}: no results for {prof}")
            for r in agg["scenarios"]:
                if not r["complete"]:
                    out["incomplete"].append(f"{name}: {r['profile']} has requests missing")
            row["left_out"] = agg["left_out"]
            if entry["kind"] in ("step", "cache", "control"):
                bad = foreign_savings(mine, label, entry["step"])
                if bad:
                    row["invalid"] = row["invalid"] or ("a step this arm has off recorded a "
                                                        f"saving: {', '.join(bad[:3])}")
            if row["kind"] in ("defaults", "recommended"):
                row["blend"] = blend([s for s in row["scenarios"]
                                      if s["profile"] in sa.PUBLISHED_SCENARIOS])
            if entry["kind"] == "candidate" and arm is not None:
                cls = arm.classes[0]
                g10 = dict(dict(arm.settings).get("G10_memory", ())).get("compact_pct")
                expected = {p: len(ss) for p, ss in ran.items()}
                v = tw.calibration_verdict(agg, label, expected,
                                           workloads=class_workloads(cls, list(ran)),
                                           setting_check=history_check(g10))
                v["class"] = cls
                out["calibration"].append(v)
        elif ran and not row["skipped"] and not row["invalid"] and not row["not_run"]:
            out["incomplete"].append(f"{name}: no calls recorded")
        if row["invalid"]:
            out["incomplete"].append(f"{name}: invalid: {row['invalid']}")
        out["arms"].append(row)
    out["steps"] = step_table(out["arms"])
    return out


def step_table(arm_rows: list) -> list:
    """One row per step G00-G32: its figure per scenario from its own arm, or why it has none."""
    by_step: dict = {}
    for a in arm_rows:
        if a["step"]:
            by_step.setdefault(a["step"], []).append(a)
    rows = []
    for code, step in sa.STEPS.items():
        entry = {"step": code, "name": step.name, "disposition": step.disposition,
                 "reason": step.reason, "metric": step.metric, "in_blend": step.in_blend,
                 "out_of_the_box": [], "recommended": [], "not_acting": [], "invalid": None}
        for a in by_step.get(code, []):
            col = "recommended" if "-rec-" in a["name"] else "out_of_the_box"
            entry[col].extend(a["scenarios"])
            entry["not_acting"].extend(f"{p} ({col})" for p in a["not_acting"])
            entry["invalid"] = entry["invalid"] or a["invalid"]
        rows.append(entry)
    return rows


def recommendation(cal: list) -> dict:
    """From the calibration verdicts, per class: the combined profile that passed (the larger
    history share if both did), else every single candidate that passed (one history share at
    most, the larger). What to freeze in ``step_arms.RECOMMENDED``; an empty list means the
    class's recommended settings are the defaults."""
    out = {}
    for cls, names in sa.CLASS_CANDIDATES.items():
        passed = {v["config_arm"] for v in cal if v["class"] == cls and v["passed"]}
        good = [c for c in sa.combos(cls) if f"cand-{cls}-" + "+".join(c) in passed]
        if good:
            out[cls] = list(max(good, key=_history_share))
            continue
        singles = [n for n in names if f"cand-{cls}-{n}" in passed]
        history = [n for n in singles if n.startswith("g10-")]
        rest = [n for n in singles if not n.startswith("g10-")]
        out[cls] = ([max(history, key=lambda n: _history_share([n]))] if history else []) + rest
    return out


def _history_share(names) -> int:
    return max([sa.CANDIDATES[n].get("G10_memory", {}).get("compact_pct", 0) for n in names] or [0])


# --------------------------------------------------------------------------- #
# Runner
# --------------------------------------------------------------------------- #
def _model_ids(args, env) -> dict:
    import run_ab as ab
    provider = ab.resolve_providers(args.providers)[0]
    spec = ab.PROVIDER_MODELS.get(provider) or {}
    return {"direct": env.get("AB_TRAJ_DIRECT_MODEL") or (ab.direct_litellm_model(spec, env)
                                                          if spec else provider),
            "proxy": env.get("AB_TRAJ_PROXY_MODEL") or spec.get("model", provider)}


def stage_sessions(stage: str, dataset_file: str = "") -> tuple:
    """(sessions, dataset hash, error)."""
    if dataset_file:
        files = [Path(dataset_file)]
    elif stage == "calibrate":
        files = [p for p in CALIBRATION_DATASETS if p.exists()]
    else:
        files = [tw.DATASET]
    if not files or not all(p.exists() for p in files):
        return [], None, (f"dataset missing ({', '.join(str(p) for p in files) or 'calibration sets'})"
                          " — run build_trajectory_dataset.py first")
    sessions, h = [], hashlib.sha256()
    for p in files:
        h.update(p.read_bytes())
        sessions.extend(tw.load_sessions(p))
    return sessions, h.hexdigest(), None


def run(args, prices: dict, env: dict) -> int:
    import run_ab as ab
    import yaml

    stage = args.stage
    if stage not in STAGES:
        return ab._fail(f"--stage must be one of {', '.join(STAGES)}")
    sessions, dataset_hash, err = stage_sessions(stage, args.dataset_file)
    if err:
        return ab._fail(err)
    config_path = Path(args.config_file) if getattr(args, "config_file", "") else CONFIG
    if not config_path.exists():
        return ab._fail(f"{config_path} missing — run `pin_config.py --profile steps` first")
    config_text = config_path.read_text(encoding="utf-8")
    config = yaml.safe_load(config_text) or {}
    manifest_meta = json.loads(tw.MANIFEST.read_text(encoding="utf-8")) if tw.MANIFEST.exists() else {}
    tokens = request_tokens(sessions, manifest_meta if stage != "calibrate" else None)
    sizes = scenario_sizes(sessions, tokens)
    groups = by_profile(sessions)
    arm_list = sa.arms(stage)
    manifest = build_manifest(stage, arm_list, groups, sizes, _model_ids(args, env),
                              config_text, dataset_hash)
    folder, err = run_folder(manifest, args.run_dir)
    if err:
        return ab._fail(err)
    judge_model = os.environ.get("QUALITY_JUDGE_MODEL", "gpt-4o-mini")
    price_model = env.get("AB_TRAJ_PROXY_MODEL") or manifest["model"]["proxy"]
    bill = estimate(manifest, groups, tokens, prices, price_model, judge_model)
    caps = {name: max(ARM_CAP_FLOOR, round(full * ARM_CAP_MARGIN, 4)) for name, full, _p, _t in bill}
    print(f"\n[steps] stage {stage}: {len(arm_list)} arms, {len(sessions)} sessions, "
          f"run folder {folder}")
    print(f"  {'arm':<26}{'if it acts everywhere':>24}{'if it acts nowhere':>20}{'prompt tokens':>16}")
    for name, full, probe, tok in bill:
        print(f"  {name:<26}{'$' + format(full, '.2f'):>24}{'$' + format(probe, '.2f'):>20}{tok:>16,}")
    upper, lower = sum(b[1] for b in bill), sum(b[2] for b in bill)
    print(f"  {'total':<26}{'$' + format(upper, '.2f'):>24}{'$' + format(lower, '.2f'):>20}"
          f"   (run cap ${args.max_spend:.2f})")
    if args.dry_run_cost:
        return EXIT_OK
    folder.mkdir(parents=True, exist_ok=True)
    (folder / MANIFEST_FILE).write_text(json.dumps(manifest, indent=2, sort_keys=True),
                                        encoding="utf-8")
    st = load_state(folder)
    state = tw._Run(folder, args.max_spend)
    tw.EXTRA_GOLD_PROFILES.update(p for p in groups if any(s.get("gold_answer") for s in groups[p]))

    if not args.report_only:
        ep = tw.prepare_endpoints(args, prices, env)
        if isinstance(ep, int):
            return ep
        usage_before = tw.openrouter_usage(env, ab.httpx)
        by_name = {a.name: a for a in arm_list}
        for entry in manifest["arms"]:
            arm = by_name[entry["name"]]
            if state.capped:
                st["skipped"].setdefault(arm.name, "the run's spend cap was reached first")
                continue
            if st["invalid"].get(arm.name) or st["not_run"].get(arm.name):
                continue
            if arm.kind == "candidate" and "+" in arm.name:
                failed = member_failures(arm, manifest, sessions, state, st)
                if failed:
                    st["not_run"][arm.name] = f"a member did not pass calibration: {', '.join(failed)}"
                    save_state(folder, st)
                    continue
            problem = run_one_arm(arm, entry, stage, groups, sizes, config, ep, state, st,
                                  caps[arm.name], judge_model, args, folder)
            save_state(folder, st)
            if problem == "stop":
                break
        tw.record_usage(folder, env, ab.httpx, usage_before, state, f"steps-{stage}")
    meta = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "grader": tw.GRADER_VERSION,
            "prices_as_of": prices.get("as_of"), "model": manifest["model"],
            "config_hash": manifest["config_hash"], "dataset_hash": dataset_hash,
            "manifest_hash": manifest_hash(manifest), "spend_usd": round(state.spent, 6),
            "stopped_at_cap": state.capped, "errored": state.errors,
            "limits": sample_limits(manifest, groups), "reconciliation":
                tw.reconciliation(folder), "judge_model": judge_model,
            "run_cap_usd": args.max_spend, "arm_caps_usd": caps,
            "recommended": sa.RECOMMENDED,
            "recommended_note": getattr(sa, "RECOMMENDED_NOTE", None)}
    rep = report(manifest, sessions, state.calls, st, meta)
    if stage == "calibrate":
        rep["recommendation"] = recommendation(rep["calibration"])
    (folder / RESULTS_FILE).write_text(json.dumps(rep, indent=2), encoding="utf-8")
    import render_results
    (folder / RESULTS_MD).write_text(render_results.render_steps(rep), encoding="utf-8")
    print_summary(rep, folder)
    if rep["control_mismatches"]:
        return EXIT_INCOMPLETE
    if state.errors or rep["incomplete"]:
        return EXIT_INCOMPLETE
    if state.capped or rep["skipped"]:
        return EXIT_CAP
    return EXIT_OK


def member_failures(arm, manifest, sessions, state, st) -> list:
    """The members of a combined calibration profile that did not pass on their own."""
    cls = arm.classes[0]
    rep = report(manifest, sessions, state.calls, st, {})
    verdicts = {v["config_arm"]: v["passed"] for v in rep["calibration"]}
    members = arm.name.split(f"cand-{cls}-", 1)[1].split("+")
    return [m for m in members if not verdicts.get(f"cand-{cls}-{m}")]


def sample_limits(manifest: dict, groups: dict) -> list:
    """Every arm and scenario that replays fewer sessions than the dataset holds."""
    out = []
    for a in manifest["arms"]:
        for p, ids in a["sessions"].items():
            if len(ids) < len(groups.get(p, [])):
                out.append({"arm": a["name"], "scenario": p, "sessions": len(ids),
                            "of": len(groups[p])})
    return out


def run_one_arm(arm, entry, stage, groups, sizes, config, ep, state, st, cap, judge_model,
                args, folder) -> str | None:
    """Run one arm: preflight, flush, probe, replay, judge. Returns "stop" when the run
    must not continue (a control mismatch), else None."""
    import run_ab as ab

    name = arm.name
    sel = {p: [s for s in groups[p] if s["session_id"] in ids]
           for p, ids in entry["sessions"].items()}

    def remaining():
        return max(0.0, cap - st["arm_spend"].get(name, 0.0))

    def book(before):
        st["arm_spend"][name] = round(st["arm_spend"].get(name, 0.0) + state.spent - before, 6)

    base_groups = config.get("groups") or {}
    for tid, profile in {arm.tenant_for(p): p for p in sel}.items():
        problem = pinned_overlay_problem(config, arm, profile) or preflight(
            ab.httpx, ep["proxy_url"], ep["api_key"], tid,
            sa.expected_enable_map(base_groups, sa.overlay_for(arm, profile), config.get("rate_limit")))
        if problem:
            st["invalid"][name] = f"preflight ({tid}): {problem}"
            print(f"  {name}: INVALID - {st['invalid'][name]}")
            return None
    logged = any(k[0] == "B" and k[1] == name for k in state.calls)
    if arm.kind != "cache" and not logged and not args.no_cache_flush:
        for tid in sorted({arm.tenant_for(p) for p in sel}):
            print(f"  {name}: {flush_tenant(tid)}")

    def noise(profile):
        return second_answer_share(stage, profile, sizes)

    def go(label, ss, passes=None, only=None, workers=None):
        before = state.spent
        res = tw.run_arm(state, ss, ep, label, passes=passes or arm.passes,
                         tenant_for=arm.tenant_for, x_controls=arm.x_controls(),
                         noise_share=noise, spend_limit=remaining(), workers=workers, only=only)
        book(before)
        if res["arm_capped"]:
            st["skipped"][name] = f"stopped at its own cap (${cap:.2f})"
        return res

    if arm.kind == "cache":
        label = run_cache_arm(arm, sel, st, go, state, args)
        judge(state, [s for ss in sel.values() for s in ss], label, name, judge_model, ep,
              remaining, st)
        return None

    run_sets = {}
    for profile, ss in sel.items():
        if is_not_acting(st, name, profile):
            continue
        if arm.probe:
            labels = set(probe_labels(ss))
            go(name, ss, passes=1, only=lambda r, L=labels: r["label"] in L, workers=1)
            recs = [state.calls.get(("B", name, 1, lb)) for lb in labels]
            recs = [r for r in recs if r]
            if len(recs) < len(labels):
                continue                 # errors or cap: the run is incomplete, not "no action"
            if not any(acted(r, arm.step) for r in recs):
                st["not_acting"].append({"arm": name, "profile": profile, "probe": len(recs)})
                print(f"  {name}: does not act on {profile} (probe of {len(recs)})")
                continue
        run_sets[profile] = ss
    if run_sets and not st["skipped"].get(name):
        go(name, [s for ss in run_sets.values() for s in ss])
    if arm.kind == "control" and stage in ("calibrate", "quick"):
        bad = control_mismatches(state.calls)
        if bad:
            st["invalid"][name] = (f"control billed different prompt tokens from direct on "
                                   f"{len(bad)} request(s); nothing else is trustworthy")
            print(f"  {name}: CONTROL MISMATCH on {len(bad)} request(s); stopping")
            return "stop"
    # Only the scenarios the arm ran: a probe that found nothing to act on needs no verdict.
    judged = [s for p, ss in sel.items() if not is_not_acting(st, name, p) for s in ss]
    judge(state, judged, name, name, judge_model, ep, remaining, st)
    return None


def judge(state, sessions, label, name, judge_model, ep, remaining, st):
    """The verdicts this arm's answers need, inside the arm's own cap."""
    import run_ab as ab
    before = state.spent
    limit = remaining()

    def ok():
        return state.may_spend() and state.spent - before < limit

    tw.run_judges(state, sessions, label, ep["prices"], ab.httpx, judge_model,
                  want_action_judge=False, spend_ok=ok)
    st["arm_spend"][name] = round(st["arm_spend"].get(name, 0.0) + state.spent - before, 6)


def run_cache_arm(arm, sel, st, go, state, args):
    """Pass 1 with the cache allowed must show no hits (a hit there is a stale entry); pass 2
    straight after, inside the cache's shortest lifetime, measures what a repeat saves. A
    resume past that lifetime starts a fresh, numbered attempt."""
    c = st["cache"]
    attempt = int(c.get("attempt", 1))
    label = f"{arm.name}-a{attempt}"
    started = c.get("started_at")
    done2 = all(("B", label, 2, r["label"]) in state.calls
                for ss in sel.values() for s in ss for r in tw.requests_of(s))
    if started and not done2 and time.time() - started > CACHE_LIFETIME_S:
        attempt += 1
        label = f"{arm.name}-a{attempt}"
        started = None
        print(f"  {arm.name}: the first pass is older than the cache lifetime; new attempt {attempt}")
    if not started:
        tid = arm.tenant
        if not args.no_cache_flush:
            print(f"  {arm.name}: {flush_tenant(tid)}")
        c.update({"attempt": attempt, "started_at": time.time()})
    c["attempt_name"] = label
    ss = [s for v in sel.values() for s in v]
    go(label, ss, passes=1)
    hits1 = [k[3] for k in state.calls if k[0] == "B" and k[1] == label and k[2] == 1
             and state.calls[k].get("cache_hit")]
    if hits1:
        st["invalid"][arm.name] = (f"{len(hits1)} cache hit(s) in the first pass: stale "
                                   "entries, so pass 2 would not measure a first repeat")
        return label
    go(label, ss, passes=2)
    return label


def print_summary(rep: dict, folder: Path) -> None:
    line = "=" * 100
    print("\n" + line)
    print(f"  SAVINGS PER STEP  stage {rep['stage']}  (provider-billed prompt tokens, quality-held)")
    print(line)
    for a in rep["arms"]:
        flag = f"  [INVALID: {a['invalid']}]" if a["invalid"] else (
            f"  [{a['skipped']}]" if a["skipped"] else "")
        print(f"  {a['name']}{flag}")
        for s in a["scenarios"]:
            fig = "withheld" if s["withheld"] else f"{s['held_saving_pct']}%"
            fig += f" (raw {s['raw_saving_pct']}%)"
            acts = "" if s["acted_on"] is None else f"  acted on {s['acted_on']} of {s['requests']}"
            print(f"    {s['profile']:<22} pass {s['pass']}  {fig:>9}  quality "
                  f"{s['quality']['verdict']} ({s['quality']['pairs']} pairs){acts}")
        if a.get("not_acting"):
            print(f"    does not act on: {', '.join(a['not_acting'])}")
        if a.get("blend"):
            b = a["blend"]
            fig = "withheld" if b["withheld"] else f"{b['saving_pct']}%"
            print(f"    BLEND over {b['scenarios']} scenarios: {fig} "
                  f"(pooled quality {b['pooled_quality']['verdict']})")
    if rep["control_mismatches"]:
        print(f"  CONTROL MISMATCH on {len(rep['control_mismatches'])} request(s): not publishable")
    for x in rep["incomplete"]:
        print(f"  INCOMPLETE: {x}")
    for v in rep.get("calibration") or []:
        print(f"  calibration {v['config_arm']}: {'PASS' if v['passed'] else 'FAIL'}"
              + (f" ({v['setting_problem']})" if v.get("setting_problem") else ""))
    if rep.get("recommendation") is not None:
        print(f"  recommended (freeze in step_arms.RECOMMENDED): {rep['recommendation']}")
    print(f"  spend ${rep['meta']['spend_usd']:.4f}; results -> {folder / RESULTS_FILE}")
    print(line)


if __name__ == "__main__":
    sys.exit("run this through run_ab.py --workload steps")
