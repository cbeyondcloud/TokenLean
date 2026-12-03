"""Offline tests for the per-step savings benchmark (examples/benchmark/, `--workload steps`).

No network, no LLM calls, no Docker. Covers the step registry and arm tenants, the config
pin, the selection and probe rules, the three quality verdicts and the blend, the run
manifest and folder rule, and the orchestrator end to end against a fake proxy whose answer
depends on the tenant each arm sends.
"""
import argparse
import json
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent.parent
BENCH = REPO / "examples" / "benchmark"
sys.path.insert(0, str(BENCH))

import pin_config  # noqa: E402
import render_results  # noqa: E402
import run_ab  # noqa: E402
import step_arms as sa  # noqa: E402
import step_workload as sw  # noqa: E402
import trajectory_workload as tw  # noqa: E402

TEMPLATE = yaml.safe_load((REPO / "config" / "config.yaml.template").read_text(encoding="utf-8"))
PRICES = {"as_of": "test", "models": {
    "gpt-4o-mini": {"input_per_1m": 0.15, "output_per_1m": 0.60, "cached_input_per_1m": 0.075}}}


# --------------------------------------------------------------------------- #
# Registry and arms
# --------------------------------------------------------------------------- #
def test_every_step_g00_to_g32_has_a_disposition_and_a_real_config_key():
    assert list(sa.STEPS) == [f"G{n:02d}" for n in range(33)]
    for code, step in sa.STEPS.items():
        assert step.disposition in ("arm", "cache_arm", "not_measured",
                                    "not_credited", "no_arm", "excluded")
        if step.disposition != "arm":
            assert len(step.reason) > 20, f"{code} needs a stated reason"
        if code == "G00":
            assert step.config_key == "rate_limit"
        else:
            assert step.config_key in TEMPLATE["groups"], f"{code}: {step.config_key}"


def test_the_measured_steps_are_the_seven_the_plan_names():
    assert set(sa.ARM_STEPS) == {"G01", "G08", "G10", "G16", "G19", "G22"}
    assert sa.STEPS["G05"].disposition == "cache_arm"
    assert sa.STEPS["G26"].disposition == "not_measured"     # cannot act at its shipped trigger


def test_control_switches_off_every_optimisation_group_and_nothing_else():
    off = set(sa.CONTROL_OFF)
    assert "G18_observability" not in off
    for key in ("G29_pii_redaction", "G30_guardrails", "G31_context_trust", "G32_tool_eligibility"):
        assert key not in off
    assert off == {s.config_key for c, s in sa.STEPS.items()
                   if c not in ("G00", "G18") and int(c[1:]) <= 28}


def test_each_step_tenant_enables_exactly_its_own_step():
    block = sa.tenants_block(sa.arms("final"))
    assert "bench-def" not in block                          # defaults: no overlay at all
    ctl = block["bench-ctl"]["groups"]
    assert all(v == {"enabled": False} for v in ctl.values())
    for code in sa.ARM_STEPS:
        g = block[f"bench-{code.lower()}"]["groups"]
        on = [k for k, v in g.items() if v.get("enabled")]
        assert on == [sa.STEPS[code].config_key]
        assert set(g) == set(ctl)
    for tid in block:
        assert sa._TENANT_RE.match(tid)


def test_the_cache_arm_allows_the_cache_with_the_look_alike_layer_off():
    cache = next(a for a in sa.arms("final") if a.kind == "cache")
    assert "x_no_cache" not in cache.x_controls()
    assert cache.x_controls()["x_cache_semantic"] is False
    assert cache.passes == 2 and cache.scenarios == ("traj_support",)
    for a in sa.arms("final"):
        if a.kind != "cache":
            assert a.x_controls()["x_no_cache"] is True


def test_recommended_arms_follow_the_class_of_each_scenario():
    rec = {"chat": ["g10-25", "g01u"], "agent": ["g01u"]}
    arms = {a.name: a for a in sa.arms("final", rec)}
    r = arms["recommended"]
    assert r.tenant_for("traj_longmem") == "bench-rec-chat"
    assert r.tenant_for("traj_support") == "bench-rec-agent"
    assert sa.overlay_for(r, "traj_longmem") == {"G10_memory": {"compact_pct": 25},
                                                 "G1_compression": {"compress_user_messages": True}}
    assert sa.overlay_for(r, "traj_support") == {"G1_compression": {"compress_user_messages": True}}
    g10 = arms["step-G10-rec-chat"]
    assert g10.offered(list(sa.PUBLISHED_SCENARIOS)) == ["traj_longmem"]
    assert sa.overlay_for(g10)["G10_memory"] == {"enabled": True, "compact_pct": 25}


def test_a_class_with_nothing_recommended_runs_the_default_config():
    arms = {a.name: a for a in sa.arms("final", {"chat": [], "agent": ["g01u"]})}
    assert sa.overlay_for(arms["recommended"], "traj_longmem") == {}
    assert "bench-rec-chat" not in sa.tenants_block([arms["recommended"]])
    assert not any(n.startswith("step-G10-rec") for n in arms)


def test_when_nothing_is_recommended_there_is_no_recommended_arm():
    """Frozen 2026-12-02: calibration passed no candidate, so the recommended column is the
    default install and an arm for it would only replay the defaults."""
    assert sa.RECOMMENDED == {"chat": [], "agent": []} and sa.RECOMMENDED_NOTE
    assert all(a.kind != "recommended" for a in sa.arms("final"))
    assert all(a.kind != "recommended" for a in sa.arms("final", {"chat": [], "agent": []}))


def test_defaults_runs_first_and_the_steps_expected_to_do_nothing_last():
    names = [a.name for a in sa.arms("final", {"chat": ["g10-25"], "agent": []})]
    assert names[0] == "defaults" and names[1] == "recommended"
    assert names[-3:] == ["step-G22", "step-G08", "step-G10"]
    assert names.index("step-G10-rec-chat") < names.index("step-G01")


def test_calibration_combines_one_history_share_with_the_other_candidates(monkeypatch):
    # Shipped: history shares only for chat (alternatives, never combined), one agent candidate.
    assert sa.combos("chat") == [] and sa.combos("agent") == []
    assert "g01u" not in sa.CLASS_CANDIDATES["chat"]
    cal = {a.name: a for a in sa.arms("calibrate")}
    assert list(cal) == ["control", "cand-chat-g10-25", "cand-chat-g10-50", "cand-agent-g01u"]
    monkeypatch.setitem(sa.CLASS_CANDIDATES, "chat", ("g10-25", "g10-50", "g01u"))
    assert sa.combos("chat") == [("g10-25", "g01u"), ("g10-50", "g01u")]
    cal = {a.name: a for a in sa.arms("calibrate")}
    assert cal["cand-chat-g10-25+g01u"].classes == ("chat",)
    assert sa.overlay_for(cal["cand-chat-g10-50+g01u"]) == {
        "G10_memory": {"compact_pct": 50}, "G1_compression": {"compress_user_messages": True}}


# --------------------------------------------------------------------------- #
# Config pin
# --------------------------------------------------------------------------- #
def _tmpl():
    import copy
    return copy.deepcopy(TEMPLATE)


def test_the_steps_pin_adds_tenants_and_leaves_the_default_install_alone():
    base, _ = pin_config.build(_tmpl(), None, "openai")
    steps, notes = pin_config.build(_tmpl(), None, "openai", "steps")
    assert steps.pop("tenants") == sa.tenants_block()
    assert steps["groups"]["G24_adaptive_bypass"].pop("rules_file") == sa.NO_BYPASS_RULES_FILE
    base["groups"]["G24_adaptive_bypass"].pop("rules_file")
    # Routing keeps the shipped per-provider ladders, so a gateway model is never rerouted to
    # an OpenAI model in the defaults arm (2026-12-03 final run: 99 requests were).
    assert steps["groups"]["G6_routing"].pop("tiers_by_provider") ==         TEMPLATE["groups"]["G6_routing"]["tiers_by_provider"]
    assert "tiers_by_provider" not in base["groups"]["G6_routing"]
    assert steps == base
    assert any("arm tenants" in n for n in notes)
    assert not (REPO / sa.NO_BYPASS_RULES_FILE).exists()


def test_the_expected_enable_map_applies_the_tenant_overlay():
    groups = {"G1_compression": {"enabled": True}, "G5_cache": {"enabled": True}, "x": "y"}
    m = sa.expected_enable_map(groups, {"G5_cache": {"enabled": False}}, {"enabled": True})
    assert m == {"G1_compression": True, "G5_cache": False, "x": None, "rate_limit": True}


def test_the_report_maps_agree_with_the_registry():
    on = {c for c, s in sa.STEPS.items()
          if s.config_key != "rate_limit" and TEMPLATE["groups"][s.config_key].get("enabled")}
    assert render_results.DEFAULT_ON <= on
    assert sa.STEPS["G14"].disposition == "excluded"
    assert sa.STEPS["G05"].disposition == "cache_arm"
    assert "G26" in render_results.NOT_MEASURED[0] and sa.STEPS["G26"].disposition == "not_measured"


# --------------------------------------------------------------------------- #
# Selection and probe
# --------------------------------------------------------------------------- #
TOOLS = [{"type": "function", "function": {"name": "get_order_details", "parameters": {
    "type": "object", "properties": {"order_id": {"type": "string"}}}}}]


def _tc(order):
    return [{"id": "c", "type": "function", "function": {
        "name": "get_order_details", "arguments": json.dumps({"order_id": order})}}]


def _session(sid, profile="traj_support"):
    msgs = [{"role": "system", "content": f"policy for {sid}"}, {"role": "user", "content": "order W1?"},
            {"role": "assistant", "content": "", "tool_calls": _tc("W1")},
            {"role": "tool", "tool_call_id": "c", "content": "{}"},
            {"role": "assistant", "content": "It shipped."},
            {"role": "user", "content": "and W2?"},
            {"role": "assistant", "content": "", "tool_calls": _tc("W2")},
            {"role": "tool", "tool_call_id": "c", "content": "{}"},
            {"role": "assistant", "content": "Also shipped."}]
    return {"profile": profile, "session_id": sid, "source": {}, "max_tokens": 64,
            "checkpoints": [2, 6], "tools": TOOLS, "messages": msgs}


def test_the_probe_is_the_final_checkpoint_of_the_same_five_sessions_every_time():
    ss = [_session(f"s{i}") for i in range(9)]
    a, b = sw.probe_labels(ss), sw.probe_labels(list(reversed(ss)))
    assert a == b and len(a) == 5 and all(x.endswith("/c2") for x in a)
    assert len(sw.probe_labels(ss[:3])) == 3                  # fewer sessions: all of them


def test_second_answers_cover_small_scenarios_in_full_and_a_quarter_of_the_rest():
    sizes = {"small": (60, 1), "big": (61, 1)}
    assert sw.second_answer_share("final", "small", sizes) == 1.0
    assert sw.second_answer_share("final", "big", sizes) == 0.25
    assert sw.second_answer_share("calibrate", "big", sizes) == 1.0


def test_step_arms_take_a_seeded_half_of_the_big_scenarios_only():
    groups = {"traj_support": [_session(f"s{i}") for i in range(40)],
              "traj_mcp_all_tools": [_session(f"m{i}", "traj_mcp_all_tools") for i in range(10)]}
    sizes = {"traj_support": (80, 4_000_000), "traj_mcp_all_tools": (20, 10_000)}
    step = next(a for a in sa.arms("final") if a.name == "step-G19")
    sel = sw.arm_sessions(step, "final", groups, sizes)
    assert 10 < len(sel["traj_support"]) < 30 and len(sel["traj_mcp_all_tools"]) == 10
    defaults = sa.arms("final")[0]
    assert len(sw.arm_sessions(defaults, "final", groups, sizes)["traj_support"]) == 40
    assert len(sw.arm_sessions(step, "quick", groups, sizes)["traj_support"]) == sw.QUICK_SESSIONS


# --------------------------------------------------------------------------- #
# Quality verdicts and blend
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("paired,want", [
    ({"proxy_only": 0, "direct_only": 1, "pairs": 5}, "held"),
    ({"proxy_only": 6, "direct_only": 0, "pairs": 20}, "not held"),
    ({"proxy_only": 2, "direct_only": 1, "pairs": 20}, "inconclusive"),
    ({"proxy_only": 0, "direct_only": 0, "pairs": 0}, "inconclusive"),   # nothing graded
])
def test_three_quality_verdicts(paired, want):
    assert sw.verdict(paired)["verdict"] == want


def _row(profile, a, b, verdict="held", po=0, do=0, pairs=10):
    return {"profile": profile, "direct_prompt": a, "arm_held": b, "withheld": verdict == "not held",
            "quality": {"verdict": verdict, "proxy_only_failed": po, "direct_only_failed": do,
                        "pairs": pairs}}


def test_a_not_held_scenario_counts_no_saving_and_keeps_its_tokens_in_the_blend():
    b = sw.blend([_row("traj_support", 1000, 500, "held", 0, 5),
                  _row("traj_longmem", 1000, 100, "not held", 6, 0)])
    assert b["saving_pct"] == 25.0 and b["direct_prompt"] == 2000
    assert b["shares"] == {"traj_support": 50.0, "traj_longmem": 50.0}


def test_a_failed_pooled_test_withholds_the_headline():
    rows = [_row(f"p{i}", 1000, 500, "inconclusive", 3, 0) for i in range(3)]
    b = sw.blend(rows)
    assert b["withheld"] and b["saving_pct"] is None and b["computed_pct"] == 50.0


# --------------------------------------------------------------------------- #
# Manifest and folder
# --------------------------------------------------------------------------- #
def test_a_resume_against_another_manifest_or_model_is_refused(tmp_path):
    m = {"stage": "final", "model": {"proxy": "a"}, "arms": []}
    folder, err = sw.run_folder(m)
    assert err is None and folder.name.startswith("final-")
    other = dict(m, model={"proxy": "b"})
    assert sw.run_folder(other)[0] != folder                   # its own folder by default
    (tmp_path / sw.MANIFEST_FILE).write_text(json.dumps(m), encoding="utf-8")
    assert sw.run_folder(other, str(tmp_path))[1] and "model" in sw.run_folder(other, str(tmp_path))[1]
    assert sw.run_folder(m, str(tmp_path))[1] is None


def test_the_cost_estimate_charges_each_direct_call_once():
    groups = {"traj_support": [_session("s0")]}
    tokens = {"traj_support/s0/c1": 1_000_000, "traj_support/s0/c2": 1_000_000}
    manifest = {"arms": [
        {"name": "x", "sessions": {"traj_support": ["s0"]}, "probe": False, "passes": 1,
         "second_answer_share": {"traj_support": 0.0}},
        {"name": "y", "sessions": {"traj_support": ["s0"]}, "probe": False, "passes": 1,
         "second_answer_share": {"traj_support": 0.0}}]}
    bill = sw.estimate(manifest, groups, tokens, PRICES, "gpt-4o-mini", "unpriced-judge")
    per_call = 0.15 + 150 * 0.60 / 1e6
    assert bill[0][1] == round(4 * per_call, 4)                # arm + direct, two requests
    assert bill[1][1] == round(2 * per_call, 4)                # direct already paid


# --------------------------------------------------------------------------- #
# Orchestrator end to end, against a fake proxy that answers per tenant
# --------------------------------------------------------------------------- #
SAVES = {"bench-def": {"G19": 150, "G01": 50}, "bench-g19": {"G19": 150}, "bench-g01": {"G01": 50}}


class _Resp:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


@pytest.fixture
def steps(tmp_path, monkeypatch):
    ds = tmp_path / "trajectory_dataset.jsonl"
    sessions = [_session(f"s{i}") for i in range(6)] + \
               [_session(f"m{i}", "traj_mcp_all_tools") for i in range(6)]
    ds.write_text("\n".join(json.dumps(s) for s in sessions) + "\n", encoding="utf-8")
    monkeypatch.setattr(tw, "DATASET", ds)
    monkeypatch.setattr(tw, "MANIFEST", tmp_path / "none.json")
    monkeypatch.setattr(sw, "RUN_BASE", tmp_path / "runs")
    monkeypatch.setattr(sw, "flush_tenant", lambda t: f"flushed {t}")
    monkeypatch.setattr(run_ab, "wait_for_health", lambda *a, **k: True)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_KEY_OPENAI", raising=False)
    pinned, _ = pin_config.build(_tmpl(), None, "openai", "steps")
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump(pinned), encoding="utf-8")
    calls = {"a": 0, "b": [], "cache_seen": set()}
    knobs = {"control_extra": 0, "foreign": None, "echo": None, "hit_first": False}

    def _order(messages):
        return "W2" if any("W2" in (m.get("content") or "") for m in messages) else "W1"

    def direct(model, messages, mt, tools=None, api_base=None, api_key=None):
        calls["a"] += 1
        return {"content": "", "prompt_tokens": 1000, "completion_tokens": 10,
                "tool_calls": _tc(_order(messages)), "finish_reason": "tool_calls",
                "cache_read_tokens": None, "cache_write_tokens": None}

    def proxy(url, key, model, messages, mt, x, tenant, timeout, tools=None):
        calls["b"].append((tenant, dict(x)))
        saves = dict(SAVES.get(tenant, {}))
        if tenant == knobs["foreign"]:
            saves["G22"] = 9
        prompt = 1000 - sum(saves.values()) + (knobs["control_extra"] if tenant == "bench-ctl" else 0)
        hit = False
        if tenant == "bench-g05":
            key_ = (tenant, json.dumps(messages))
            hit = key_ in calls["cache_seen"] or knobs["hit_first"]
            calls["cache_seen"].add(key_)
        return {"content": "", "prompt_tokens": 0 if hit else prompt, "completion_tokens": 10,
                "tool_calls": _tc(_order(messages)), "finish_reason": "tool_calls",
                "cache_read_tokens": None, "cache_write_tokens": None,
                "routed_model": "gpt-4o-mini", "cache_hit": hit, "provider_calls": [],
                "groups_fired": tuple(saves), "step_savings": saves}

    class _Httpx:
        HTTPError = Exception

        def get(self, url, headers=None, timeout=None):
            tid = headers["X-Tenant-ID"]
            overlay = ((pinned.get("tenants") or {}).get(tid) or {}).get("groups")
            groups = sa.expected_enable_map(pinned["groups"], overlay, pinned.get("rate_limit"))
            return _Resp({"tenant_id": knobs["echo"] or tid, "groups": groups})

    monkeypatch.setattr(run_ab, "call_direct", direct)
    monkeypatch.setattr(run_ab, "call_proxy", proxy)
    monkeypatch.setattr(run_ab, "httpx", _Httpx())
    return tmp_path, cfg, calls, knobs


def _args(cfg, **over):
    base = dict(stage="final", dataset_file="", config_file=str(cfg), run_dir="", max_spend=10.0,
                dry_run_cost=False, report_only=False, api_key="tok", providers="openai",
                proxy_url="http://x", timeout=5.0, workers=2, no_cache_flush=False, judge=False)
    base.update(over)
    return argparse.Namespace(**base)


ENV = {"OPENAI_API_KEY": "x"}


def _results(tmp):
    run = next((tmp / "runs").iterdir())
    return json.loads((run / sw.RESULTS_FILE).read_text(encoding="utf-8")), run


def _arm(rep, name):
    return next(a for a in rep["arms"] if a["name"] == name)


def test_a_full_run_measures_each_step_on_its_own_tenant_and_resumes_free(steps):
    tmp, cfg, calls, _ = steps
    assert sw.run(_args(cfg), PRICES, ENV) == 0
    rep, run = _results(tmp)
    g19 = _arm(rep, "step-G19")
    assert {s["profile"] for s in g19["scenarios"]} == {"traj_support", "traj_mcp_all_tools"}
    s = g19["scenarios"][0]
    assert s["held_saving_pct"] == 15.0 and s["acted_on"] == s["requests"] == 12
    # Steps that do nothing here are probed, listed, and never run in full.
    assert set(_arm(rep, "step-G22")["not_acting"]) == {"traj_support", "traj_mcp_all_tools"}
    assert _arm(rep, "step-G22")["scenarios"] == []
    d = _arm(rep, "defaults")
    assert d["blend"]["saving_pct"] == 20.0 and not rep["control_mismatches"]
    # Every request was answered direct once (plus second answers), never once per arm.
    labels = 24
    assert labels <= calls["a"] <= 2 * labels
    before = (calls["a"], len(calls["b"]))
    assert sw.run(_args(cfg), PRICES, ENV) == 0
    assert (calls["a"], len(calls["b"])) == before          # nothing called again
    md = (run / sw.RESULTS_MD).read_text(encoding="utf-8")
    assert "Out of the box" in md and "G26 context budget" in md and "NOT PUBLISHABLE" not in md
    assert "Recommended settings: No candidate setting held quality" in md


def test_each_arm_sends_its_own_tenant_and_switches(steps):
    tmp, cfg, calls, _ = steps
    sw.run(_args(cfg), PRICES, ENV)
    seen = {t for t, _ in calls["b"]}
    assert {"bench-def", "bench-ctl", "bench-g05", "bench-g19", "bench-g01"} <= seen
    for tenant, x in calls["b"]:
        if tenant == "bench-g05":
            assert "x_no_cache" not in x and x["x_cache_semantic"] is False
        else:
            assert x["x_no_cache"] is True


def test_the_cache_arm_reads_its_figure_from_the_second_pass(steps):
    tmp, cfg, _, _ = steps
    assert sw.run(_args(cfg), PRICES, ENV) == 0
    cache = _arm(_results(tmp)[0], "step-G05")
    by_pass = {s["pass"]: s for s in cache["scenarios"]}
    assert by_pass[1]["acted_on"] == 0 and by_pass[2]["acted_on"] == by_pass[2]["requests"]
    assert by_pass[2]["held_saving_pct"] == 100.0 and by_pass[1]["held_saving_pct"] == 0.0


def test_a_cache_hit_in_the_first_pass_invalidates_the_cache_arm(steps):
    tmp, cfg, _, knobs = steps
    knobs["hit_first"] = True
    assert sw.run(_args(cfg), PRICES, ENV) == sw.EXIT_INCOMPLETE
    assert "first pass" in _arm(_results(tmp)[0], "step-G05")["invalid"]


def test_a_control_arm_that_bills_one_token_more_than_direct_is_not_publishable(steps):
    tmp, cfg, _, knobs = steps
    knobs["control_extra"] = 1
    assert sw.run(_args(cfg), PRICES, ENV) == sw.EXIT_INCOMPLETE
    rep, run = _results(tmp)
    assert rep["control_mismatches"]
    assert "NOT PUBLISHABLE" in (run / sw.RESULTS_MD).read_text(encoding="utf-8")


def test_a_control_mismatch_stops_the_quick_stage_before_any_step_arm(steps):
    tmp, cfg, calls, knobs = steps
    knobs["control_extra"] = 1
    sw.run(_args(cfg, stage="quick"), PRICES, ENV)
    assert not any(t.startswith("bench-g") for t, _ in calls["b"])


def test_a_step_saving_in_an_arm_that_has_it_off_invalidates_only_that_arm(steps):
    tmp, cfg, _, knobs = steps
    knobs["foreign"] = "bench-g19"
    assert sw.run(_args(cfg), PRICES, ENV) == sw.EXIT_INCOMPLETE
    rep, _ = _results(tmp)
    assert "G22" in _arm(rep, "step-G19")["invalid"]
    assert not _arm(rep, "step-G01")["invalid"]


def test_a_key_that_ignores_the_tenant_header_blocks_every_arm(steps):
    tmp, cfg, calls, knobs = steps
    knobs["echo"] = "default"
    assert sw.run(_args(cfg), PRICES, ENV) == sw.EXIT_INCOMPLETE
    rep, _ = _results(tmp)
    assert all("admin key" in a["invalid"] for a in rep["arms"])
    assert calls["b"] == []


def test_a_stale_pin_is_caught_before_any_spend(steps, tmp_path):
    tmp, cfg, calls, _ = steps
    stale = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    stale["tenants"]["bench-g19"]["groups"]["G19_headroom"]["enabled"] = False
    cfg.write_text(yaml.safe_dump(stale), encoding="utf-8")
    assert sw.run(_args(cfg), PRICES, ENV) == sw.EXIT_INCOMPLETE
    assert "pin_config.py --profile steps" in _arm(_results(tmp)[0], "step-G19")["invalid"]


def test_an_arm_stopped_at_its_own_cap_does_not_stop_later_arms(steps, monkeypatch):
    tmp, cfg, calls, _ = steps
    monkeypatch.setattr(sw, "ARM_CAP_FLOOR", 0.0)
    real = sw.estimate

    def tight(*a, **k):
        return [(n, 0.0 if n == "step-G05" else f, p, t) for n, f, p, t in real(*a, **k)]
    monkeypatch.setattr(sw, "estimate", tight)
    assert sw.run(_args(cfg), PRICES, ENV) == sw.EXIT_CAP
    rep, _ = _results(tmp)
    assert "own cap" in rep["skipped"]["step-G05"]
    assert _arm(rep, "step-G19")["scenarios"]


def test_the_steps_workload_leaves_main_before_the_full_blend_is_built():
    src = (BENCH / "run_ab.py").read_text(encoding="utf-8")
    assert src.index('if args.workload == "steps":') < src.index('if args.workload == "full":')


def test_dry_run_cost_sends_nothing(steps, capsys):
    tmp, cfg, calls, _ = steps
    assert sw.run(_args(cfg, dry_run_cost=True), PRICES, ENV) == 0
    assert calls["a"] == 0 and calls["b"] == []
    assert "if it acts everywhere" in capsys.readouterr().out


def test_report_only_rebuilds_the_same_figures_without_a_call(steps):
    tmp, cfg, calls, _ = steps
    sw.run(_args(cfg), PRICES, ENV)
    first, run = _results(tmp)
    before = (calls["a"], len(calls["b"]))
    assert sw.run(_args(cfg, report_only=True), PRICES, ENV) == 0
    again, _ = _results(tmp)
    assert (calls["a"], len(calls["b"])) == before
    assert again["steps"] == first["steps"] and again["arms"] == first["arms"]


# --------------------------------------------------------------------------- #
# Calibration
# --------------------------------------------------------------------------- #
def _cal_row(profile, config, proxy=0, noise=0, pcts=()):
    return {"profile": profile, "config_arm": config, "complete": True, "sessions": 10,
            "noise_failures": noise, "noise_n_requests": 40, "noise_unjudged": 0,
            "paired": {"proxy_only": proxy, "direct_only": noise}, "compact_pcts_seen": list(pcts),
            "groups_fired": {}, "excluded_too_large": 0, "excluded_sessions": 0,
            "passes": [{"regressed": proxy, "graded": 40, "requests": 40, "unjudged": 0}]}


def test_calibration_takes_its_workloads_and_setting_check_from_the_caller():
    rows = [_cal_row("traj_support", "cand-agent-g01u"), _cal_row("traj_code_sweagent", "cand-agent-g01u")]
    wl = sw.class_workloads("agent", ["traj_support", "traj_code_sweagent"])
    assert wl == {"coding": ("traj_code_sweagent",), "tool agents": ("traj_support",)}
    v = tw.calibration_verdict({"scenarios": rows}, "cand-agent-g01u",
                               {"traj_support": 10, "traj_code_sweagent": 10},
                               workloads=wl, setting_check=sw.history_check(None))
    assert v["passed"] and set(v["workloads"]) == {"coding", "tool agents"}
    rows = [_cal_row("traj_longmem", "cand-chat-g10-25", pcts=(50,))]
    v = tw.calibration_verdict({"scenarios": rows}, "cand-chat-g10-25", {"traj_longmem": 10},
                               workloads={"long chat": ("traj_longmem",)},
                               setting_check=sw.history_check(25))
    assert not v["passed"] and "not 25%" in v["setting_problem"]


def test_the_recommendation_prefers_a_passing_combination_and_one_history_share(monkeypatch):
    def v(name, cls, ok):
        return {"config_arm": name, "class": cls, "passed": ok}
    cal = [v("cand-chat-g10-25", "chat", True), v("cand-chat-g10-50", "chat", True),
           v("cand-agent-g01u", "agent", True)]
    assert sw.recommendation(cal) == {"chat": ["g10-50"], "agent": ["g01u"]}
    assert sw.recommendation([v("cand-chat-g10-25", "chat", False)]) == {"chat": [], "agent": []}
    monkeypatch.setitem(sa.CLASS_CANDIDATES, "chat", ("g10-25", "g10-50", "g01u"))
    cal += [v("cand-chat-g01u", "chat", True), v("cand-chat-g10-25+g01u", "chat", True)]
    assert sw.recommendation(cal)["chat"] == ["g10-25", "g01u"]


# --------------------------------------------------------------------------- #
# Calibration data for the tool-agent scenarios
# --------------------------------------------------------------------------- #
def test_the_step_calibration_sets_are_the_sessions_after_the_published_ones(monkeypatch):
    import build_trajectory_dataset as builder
    published = json.loads((BENCH / "trajectory_manifest.json").read_text(encoding="utf-8"))["scenarios"]

    def fake(profile, extra):
        pub = [s["session_id"] for s in published[profile]["selected"]]
        return [{"profile": profile, "session_id": sid} for sid in pub + [f"new{i}" for i in range(extra)]]

    monkeypatch.setattr(builder, "build_taubench", lambda cache, want: fake("traj_support", 12))
    monkeypatch.setattr(builder, "build_toucan", lambda cache, want: (
        fake("traj_mcp_task_tools", 12), fake("traj_mcp_all_tools", 12)))
    out = builder.build_step_calibration(Path("unused"))
    per = {}
    for s in out:
        per.setdefault(s["profile"], []).append(s["session_id"])
    assert {p: len(v) for p, v in per.items()} == builder.STEP_CALIBRATION_SIZES
    for profile, ids in per.items():
        assert not set(ids) & {s["session_id"] for s in published[profile]["selected"]}
    # A seeded order that no longer contains the published sessions cannot prove disjointness.
    monkeypatch.setattr(builder, "build_taubench", lambda cache, want: [
        {"profile": "traj_support", "session_id": f"x{i}"} for i in range(80)])
    with pytest.raises(RuntimeError, match="no longer contains the published"):
        builder.build_step_calibration(Path("unused"))
    assert builder.SETS == ("published", "calibration", "heldout")       # history sets untouched
