"""The showcase workload: each proxy step on traffic built for it (examples/benchmark/).

Offline: no proxy, no provider. Covers the data (deterministic, answerable, split fixed before
any run), the tenant per step (only that step on), model choice for any provider, the facts
rule that decides whether a figure is shown, the pin profile, the launcher's admin key, and
the HTML report.
"""
import json
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "examples" / "benchmark"
sys.path.insert(0, str(BENCH))

import build_showcase as bs  # noqa: E402
import pin_config as pc  # noqa: E402
import render_report as rr  # noqa: E402
import showcase as sc  # noqa: E402
import step_arms as sa  # noqa: E402

MODEL = "openrouter/deepseek/deepseek-v4.1-flash-1017"


# --------------------------------------------------------------------------- data
def test_the_files_on_disk_are_what_the_builder_writes():
    """The published sets are reproducible from the seed, and the manifest hashes match."""
    files = bs.render(bs.build())
    for name, text in files.items():
        assert (BENCH / "showcase" / name).read_text(encoding="utf-8") == text, name
    sets, digest = sc.load_sets()
    assert set(sets) == set(sc.STEP_ORDER) and len(digest) == 12


def test_every_set_has_its_size_split_and_a_check():
    for step, items in bs.build().items():
        size = bs.SIZES.get(step, bs.ITEMS)
        assert len(items) == size
        assert {i["split"] for i in items} == {"search", "measure"}
        assert len({i["id"] for i in items}) == size
        checked = {}
        for it in items:
            has = bool(it["expected_facts"] or it.get("expected_tool"))
            # A chat may have an open turn (an agenda, a suggestion) between checked ones;
            # every single-request item is checked, and every chat mostly is.
            assert has or "conversation" in it, it["id"]
            if "conversation" in it:
                checked.setdefault(it["conversation"], []).append(has)
        for conv, flags in checked.items():
            assert len(flags) == bs.TURNS and sum(flags) >= bs.TURNS // 2 + 1, (step, conv)


def test_chat_sets_are_whole_conversations_in_turn_order():
    """The chat steps save by building up turn by turn, so each chat is kept whole, in order,
    in one split, and the step runs one call at a time."""
    for step in ("G10", "G26", "G28"):
        items = bs.build()[step]
        assert [(i["conversation"], i["turn"]) for i in items] == \
            [(c, t) for c in range(bs.CONVERSATIONS) for t in range(bs.TURNS)]
        for c in range(bs.CONVERSATIONS):
            assert len({i["split"] for i in items if i["conversation"] == c}) == 1
        for a, b in zip(items, items[1:]):
            if a["conversation"] == b["conversation"]:
                assert b["messages"][:len(a["messages"])] == a["messages"][:len(b["messages"])]
                assert len(b["messages"]) > len(a["messages"])
        assert sc.SHOWCASES[step].sequential
        assert len(sc.stage_items(items, "quick")) == bs.TURNS


def _text(item) -> str:
    return json.dumps(item["messages"], ensure_ascii=False)


@pytest.mark.parametrize("step", [s for s in bs.BUILDERS if s != "G04"])
def test_every_fact_is_in_the_material(step):
    """A fact the model could not have read would make the check meaningless."""
    for it in bs.build()[step]:
        if it.get("needs_detail") is False:
            continue          # "how many invoices": a count, not a string in the material
        text = _text(it)
        for fact in it["expected_facts"]:
            options = fact if isinstance(fact, list) else [fact]
            assert any(o.rstrip("%") in text or o.replace(",", "") in text for o in options),                 (it["id"], fact)


def test_the_cache_set_asks_each_question_three_times_in_order_and_splits_by_question():
    items = bs.build()["G05"]
    by_q = {}
    for it in items:
        by_q.setdefault(it["question"], []).append(it)
    for q, its in by_q.items():
        assert [i["repeat"] for i in its] == [0, 1, 2]
        assert len({i["split"] for i in its}) == 1, "a question is never split across stages"
        assert its[0]["messages"] == its[1]["messages"], "the second asking is word for word"
        assert its[2]["messages"][-1]["content"] != its[0]["messages"][-1]["content"]
    positions = [items.index(i) for i in items if i["question"] == items[0]["question"]]
    assert positions == [0, 1, 2], "the three askings are consecutive"


def test_the_quick_stage_of_the_cache_set_still_holds_whole_questions():
    quick = sc.stage_items(bs.build()["G05"], "quick")
    assert [i["repeat"] for i in quick] == [0, 1, 2] * (sc.QUICK // 3)


def test_the_tool_registry_tags_every_showcase_tool():
    reg = {t["name"] for t in bs.tool_registry()["tools"]}
    for step in ("G08", "G16"):
        for it in bs.build()[step]:
            names = {t["function"]["name"] for t in it["tools"]}
            assert it["expected_tool"] in names
            assert names <= reg


# --------------------------------------------------------------------------- tenants
def test_each_tenant_has_only_its_step_on():
    savings = {sa.STEPS[c].config_key for c in sa.SAVINGS_GROUPS}
    for step, s in sc.SHOWCASES.items():
        for label in s.grid:
            o = sc.overlay(step, label, MODEL)
            on = {k for k in savings if (o.get(k) or {}).get("enabled")}
            assert on == {sa.STEPS[step].config_key, *s.extra_on}, (step, label, on)
            assert o["G6_routing"]["enabled"] is False, "routing off: no request leaves the model"


def test_summaries_use_the_model_under_test_and_the_window_is_keyed_by_it():
    o = sc.overlay("G10", "share-25", MODEL)
    assert o["G10_memory"]["summary_model"] == MODEL and o["G10_memory"]["compact_pct"] == 25
    o = sc.overlay("G26", "at-85", MODEL)
    assert o["G26_context_budget"]["summary_model"] == MODEL
    assert o["G26_context_budget"]["model_context_window"] == {MODEL: sc.SHOWCASE_WINDOW}


def test_tenant_ids_are_valid_and_unique():
    block = sc.tenants_block(MODEL)
    assert len(block) == sum(len(s.grid) for s in sc.SHOWCASES.values())
    for tid in block:
        assert sa._TENANT_RE.match(tid), tid


def test_search_runs_every_setting_and_measure_the_frozen_one():
    assert len(sc.arms_for("search")) == sum(len(s.grid) for s in sc.SHOWCASES.values())
    frozen = {s: next(iter(v.grid)) for s, v in sc.SHOWCASES.items()}
    frozen["G22"] = None
    plan = sc.arms_for("measure", frozen)
    assert ("G22", None) not in plan and len(plan) == len(sc.SHOWCASES) - 1


# --------------------------------------------------------------------------- model
@pytest.mark.parametrize("env,model,want", [
    ({"LLM_KEY_OPENAI": "k"}, "", ("openai", "gpt-4o-mini", "gpt-4o-mini")),
    ({"LLM_KEY_ANTHROPIC": "k"}, "", ("anthropic", "claude-haiku-4-5", "anthropic/claude-haiku-4-5")),
    ({}, "claude-haiku-4-5", ("anthropic", "claude-haiku-4-5", "anthropic/claude-haiku-4-5")),
    ({}, "anthropic/claude-haiku-4-5", ("anthropic", "claude-haiku-4-5", "anthropic/claude-haiku-4-5")),
    ({}, MODEL, ("openrouter", MODEL, MODEL)),
    ({"LLM_KEY_OPENROUTER": "k"}, "", ("openrouter", "openrouter/openai/gpt-4o-mini",
                                      "openrouter/openai/gpt-4o-mini")),
])
def test_any_provider_key_picks_a_model(env, model, want):
    c = sc.pick_model(env, model)
    assert (c["provider"], c["proxy"], c["direct"]) == want


def test_no_key_and_no_model_is_a_clear_error():
    assert "LLM_KEY_" in sc.pick_model({}, "")["error"]


def test_an_unpriced_model_reports_no_cost_rather_than_failing():
    assert sc.price_of("no-such-vendor/no-such-model-xyz", {"models": {}}) is None
    assert sc.cost(None, 100, 10) is None
    assert sc.price_of(MODEL, json.loads((BENCH / "prices.json").read_text())) == (0.02, 0.20)


# --------------------------------------------------------------------------- facts rule
def _rec(content="", pt=100, ct=10, tools=(), **kw):
    return {"content": content, "prompt_tokens": pt, "completion_tokens": ct,
            "tool_calls": [{"function": {"name": t}} for t in tools], **kw}


def _item(i, facts=("ALPHA-1",), **kw):
    return {"id": f"X-{i}", "expected_facts": list(facts), **kw}


def test_a_step_that_loses_a_fact_the_direct_answer_had_loses_its_figure():
    items = [_item(0), _item(1)]
    calls = {("direct", "X-0"): _rec("ALPHA-1"), ("direct2", "X-0"): _rec("ALPHA-1"),
             ("G19:shipped", "X-0"): _rec("nothing", pt=50, step_savings={"G19": 50}),
             ("direct", "X-1"): _rec("ALPHA-1"), ("direct2", "X-1"): _rec("ALPHA-1"),
             ("G19:shipped", "X-1"): _rec("ALPHA-1", pt=50, step_savings={"G19": 50})}
    row = sc.summarise("G19", "shipped", items, calls, None)
    assert row["saving_pct"] == 50.0 and row["acted"] == 2
    assert (row["facts_lost"], row["facts_lost_direct_repeat"], row["held"]) == (1, 0, False)


def test_losses_within_the_models_own_repeat_noise_keep_the_figure():
    items = [_item(0)]
    calls = {("direct", "X-0"): _rec("ALPHA-1"), ("direct2", "X-0"): _rec("no"),
             ("G19:shipped", "X-0"): _rec("no", pt=80)}
    assert sc.summarise("G19", "shipped", items, calls, None)["held"] is True


def test_a_tool_request_counts_the_expected_tool_as_its_fact():
    item = {"id": "T", "expected_facts": [], "expected_tool": "send_email"}
    assert sc.lost_facts(item, _rec(tools=["send_email"]), _rec(tools=["web_search"])) == 1
    assert sc.lost_facts(item, _rec(tools=["web_search"]), _rec(tools=[])) == 0


def test_a_missing_call_is_counted_not_scored():
    calls = {("direct", "X-0"): _rec("ALPHA-1"), ("direct2", "X-0"): _rec("ALPHA-1")}
    row = sc.summarise("G19", "shipped", [_item(0)], calls, None)
    assert row["missing"] == 1 and row["requests"] == 0 and row["saving_pct"] is None


def test_regime_figures_split_by_the_item_field():
    items = [_item(0, repeat=0), _item(1, repeat=1)]
    calls = {}
    for i, (pt, hit) in enumerate(((100, False), (0, True))):
        calls[("direct", f"X-{i}")] = _rec("ALPHA-1")
        calls[("direct2", f"X-{i}")] = _rec("ALPHA-1")
        calls[("G05:semantic-0.95", f"X-{i}")] = _rec("ALPHA-1", pt=pt, cache_hit=hit)
    row = sc.summarise("G05", "semantic-0.95", items, calls, None)
    assert row["regimes"] == {"first time asked": 0.0, "asked again word for word": 100.0}
    assert row["acted"] == 1 and row["saving_pct"] == 50.0


def test_choose_takes_the_highest_saving_that_kept_the_facts():
    rows = [{"step": "G22", "label": "a", "requests": 8, "held": True, "saving_pct": 10.0},
            {"step": "G22", "label": "b", "requests": 8, "held": False, "saving_pct": 40.0},
            {"step": "G10", "label": "c", "requests": 8, "held": False, "saving_pct": 30.0}]
    chosen = sc.choose(rows)
    assert chosen["G22"] == "a" and chosen["G10"] is None


# --------------------------------------------------------------------------- pin + launcher
def _template():
    return yaml.safe_load((ROOT / "config" / "config.yaml.template").read_text(encoding="utf-8"))


def test_the_showcase_pin_writes_every_step_tenant_and_needs_a_model():
    with pytest.raises(ValueError):
        pc.build(_template(), None, "openai", "showcase", "")
    cfg, _notes = pc.build(_template(), None, "openai", "showcase", MODEL)
    assert cfg["tenants"] == sc.tenants_block(MODEL)
    assert cfg["groups"]["G24_adaptive_bypass"]["rules_file"] == sa.NO_BYPASS_RULES_FILE


def test_a_model_its_catalog_does_not_cover_is_added_and_a_covered_one_is_not():
    cfg = {"providers": [{"name": "anthropic", "models": ["claude-haiku-4-5"]}]}
    assert pc.add_to_catalog(cfg, "claude-haiku-4-5") == ""
    assert pc.add_to_catalog(cfg, "claude-opus-9") == "anthropic"
    assert cfg["providers"][0]["models"][0] == "claude-opus-9"


def test_the_admin_key_is_added_beside_the_existing_keys(tmp_path):
    keys = tmp_path / "local-keys.json"
    keys.write_text(json.dumps({"abc": {"tenant_id": "acme"}}), encoding="utf-8")
    sc.add_admin_key("tok-secret", str(keys))
    store = json.loads(keys.read_text(encoding="utf-8"))
    assert store["abc"] == {"tenant_id": "acme"}, "existing keys are kept"
    assert "tok-secret" not in keys.read_text(encoding="utf-8"), "only the hash is stored"
    assert any(v.get("admin") and v["tenant_id"] == "bench" for v in store.values())
    assert list(tmp_path.glob("local-keys.json.backup.*")), "the old file is kept"


def test_both_launchers_offer_the_showcase():
    for name in ("run.ps1", "run.sh"):
        src = (BENCH / name).read_text(encoding="utf-8")
        assert "--showcase" in src and "--workload" in src and "showcase.py which-model" in src
        assert "BENCHMARK_ADMIN_KEY" in src and "add-admin-key" in src


def test_the_showcase_workload_leaves_main_before_the_full_blend():
    src = (BENCH / "run_ab.py").read_text(encoding="utf-8")
    assert src.index('if args.workload == "showcase":') < src.index('if args.workload == "full":')


# --------------------------------------------------------------------------- report
def _report(held=True):
    row = {"step": "G19", "label": "shipped", "requests": 6, "missing": 0, "acted": 6,
           "direct_prompt": 1000, "proxy_prompt": 600, "saving_pct": 40.0, "facts_lost": 0 if held else 3,
           "facts_lost_direct_repeat": 0, "held": held}
    return {"stage": "quick", "model": MODEL, "provider": "openrouter", "date": "2026-12-03",
            "data_hash": "abc", "rows": [row], "chosen": None, "not_shown": sc.NOT_SHOWN,
            "incomplete": [], "showcases": {"G19": {"traffic": "tool results", "setup": "", "note": ""}},
            "spent_usd": 0.01}


def test_the_report_is_one_self_contained_page():
    page = rr.render(_report())
    assert page.startswith("<!doctype html>") and "<script" not in page and "http" not in page
    assert "40.0%" in page and "kept the facts" in page and "Routing" in page


def test_a_withheld_figure_is_not_drawn():
    page = rr.render(_report(held=False))
    assert "no figure" in page and "figure withheld" in page and "width:0.0%" in page


def test_every_figure_names_the_model_it_was_measured_on():
    """#233: settings frozen on one model lost facts on others, so a figure is only good for
    the model it came from, and each card says which."""
    r = _report()
    r["settings_chosen_on"] = MODEL
    page = rr.render(r)
    assert f"Measured on <b>{MODEL}</b>" in page and "holds for" in page
    assert "chosen on" not in page


def test_settings_chosen_on_another_model_are_flagged():
    r = _report()
    r["settings_chosen_on"] = "openrouter/other/model"
    page = rr.render(r)
    assert "chosen on <b>openrouter/other/model</b>, not on this model" in page
    assert "--showcase-stage search" in page


def test_measure_reports_where_the_frozen_settings_were_chosen():
    src = (BENCH / "showcase.py").read_text(encoding="utf-8")
    assert '"settings_chosen_on": choice["proxy"] if stage == "search" else FROZEN_ON' in src
    assert sc.FROZEN_ON.startswith("openrouter/deepseek/")


def test_answer_budget_can_be_raised_without_moving_default_run_folders():
    """#234: a reasoning model can spend 1,000 tokens thinking and answer nothing; the budget
    is an option, and only a non-default budget changes the run folder (so a rerun at a larger
    budget never reuses calls logged at the smaller one)."""
    src = (BENCH / "showcase.py").read_text(encoding="utf-8")
    assert '(f"|{ANSWER_TOKENS}" if ANSWER_TOKENS != LEGACY_KEY_BUDGET else "")' in src
    assert "showcase_answer_tokens" in src and sc.LEGACY_KEY_BUDGET == 1000
    # The default is not the legacy budget, so a default run gets a fresh folder.
    assert sc.ANSWER_TOKENS == 4000 != sc.LEGACY_KEY_BUDGET
    assert "--showcase-answer-tokens" in (BENCH / "run_ab.py").read_text(encoding="utf-8")


_CPU_ITEM = {"messages": [{"role": "user", "content": "What is the CPU use, status and version of web-24?"}],
             "expected_facts": [["20%", "cpu_pct 20", "cpu_pct of 20", "20 percent"], "ok", "4.2.16"]}


def test_a_fact_in_the_questions_own_wording_is_not_lost():
    """#235: the question asks for "the CPU use"; "a CPU use of 20" gives the fact."""
    d = {"content": 'web-24 has cpu_pct 20, status "ok", and version "4.2.16".'}
    p = {"content": 'web-24 has a CPU use of 20, status "ok", and version 4.2.16.'}
    assert sc.lost_facts(_CPU_ITEM, d, p) == 0


def test_question_wording_does_not_accept_a_different_number_or_field():
    d = {"content": 'web-24 has cpu_pct 20, status "ok", and version "4.2.16".'}
    for wrong in ("a CPU use of 205", "a CPU use of 20.5", "status of 20 and CPU use of 30",
                  "uptime of 20"):
        assert sc.lost_facts(_CPU_ITEM, d, {"content": wrong + ', status "ok", version 4.2.16'}) == 1, wrong


def test_question_wording_applies_to_both_arms():
    """The direct answer in the question's wording is credited too, so a proxy answer that
    lacks the number still counts as a loss."""
    d = {"content": 'a CPU use of 20, status "ok", version 4.2.16'}
    assert sc.lost_facts(_CPU_ITEM, d, {"content": 'status "ok", version 4.2.16'}) == 1


def test_the_rule_is_showcase_only():
    """check_facts is shared with the public A/B benchmark; the widening must not reach it."""
    import run_benchmark as rb
    assert not rb.check_facts("a CPU use of 20", [["20%", "cpu_pct 20"]])["passed"]


def test_an_empty_direct_answer_gives_no_figure():
    """A fact can only be lost if the direct answer had it; with nothing to check, a step
    has shown nothing about quality and must not be credited."""
    item = {"id": "G10-06", "expected_facts": ["$1,000"]}
    calls = {("direct", "G10-06"): {"content": "", "prompt_tokens": 100, "completion_tokens": 0},
             ("direct2", "G10-06"): {"content": "", "prompt_tokens": 100, "completion_tokens": 0},
             ("G10:share-25", "G10-06"): {"content": "", "prompt_tokens": 50,
                                          "completion_tokens": 0, "step_savings": {"G10": 50}}}
    row = sc.summarise("G10", "share-25", [item], calls, None)
    assert row["checked"] == 0 and not row["held"]
    calls[("direct", "G10-06")]["content"] = "It was $1,000."
    calls[("G10:share-25", "G10-06")]["content"] = "It was $1,000."
    row = sc.summarise("G10", "share-25", [item], calls, None)
    assert row["checked"] == 1 and row["held"]


def test_agent_loop_sends_the_proxy_run_result_back_and_counts_every_call(monkeypatch):
    import run_ab as ab
    sent = []

    def fake(url, key, model, messages, max_tokens, switches, tenant, timeout, tools=None):
        sent.append(list(messages))
        if len(sent) == 1:
            return {"content": "", "prompt_tokens": 100, "completion_tokens": 10,
                    "step_savings": {"G28": 400},
                    "tool_calls": [{"id": "c1", "function": {
                        "name": "headroom_retrieve", "arguments": '{"ref": "r"}',
                        "result": {"text": "INV-5001 | $1,200"}}}]}
        return {"content": "INV-5001 is $1,200.", "prompt_tokens": 120, "completion_tokens": 8,
                "tool_calls": []}

    monkeypatch.setattr(ab, "call_proxy", fake)

    class A:
        proxy_url, api_key, timeout = "http://x", "k", 5

    out = sc._proxy(A, {"proxy": "m"}, {"messages": [{"role": "user", "content": "q"}]},
                    "t", (), agent_loop=True)
    assert out["rounds"] == 2 and out["prompt_tokens"] == 220 and out["completion_tokens"] == 18
    assert out["content"] == "INV-5001 is $1,200." and out["step_savings"] == {"G28": 400}
    assert sent[1][-1] == {"role": "tool", "tool_call_id": "c1", "content": "INV-5001 | $1,200"}
    assert "result" not in json.dumps(sent[1][-2])
    one = sc._proxy(A, {"proxy": "m"}, {"messages": [{"role": "user", "content": "q"}]}, "t", ())
    assert one["rounds"] == 1


def test_proxy_tool_results_survive_normalisation():
    import run_ab as ab
    tc = ab._norm_tool_calls([{"id": "c", "function": {"name": "n", "arguments": "{}",
                                                       "result": {"text": "x"}}}])
    assert tc[0]["function"]["result"] == {"text": "x"}
    assert "result" not in ab._norm_tool_calls([{"id": "c", "function": {"name": "n"}}])[0]["function"]


def test_frozen_settings_are_real_grid_labels_and_every_step_is_decided():
    """The measure stage runs only settings chosen on the search split; a step with no
    fact-safe saving setting is named with its reason instead of silently missing."""
    assert set(sc.FROZEN) == set(sc.STEP_ORDER)
    for step, label in sc.FROZEN.items():
        if label is None:
            assert sc.NO_SETTING.get(step)
        else:
            assert label in sc.SHOWCASES[step].grid, (step, label)
    measured = dict(sc.arms_for("measure"))
    assert set(measured) == {k for k, v in sc.FROZEN.items() if v}


@pytest.mark.parametrize("step", ["G08", "G16"])
def test_tool_search_and_measure_each_cover_every_task(step):
    """Backlogs #228 and #229: version 1 chose the setting on 8 requests that never asked for
    four of the twelve tasks. Both splits now hold every task twice, from a new draw."""
    items = bs.build()[step]
    tasks = set(bs.TOOL_TASKS)
    for split in ("search", "measure"):
        got = [i["expected_tool"] for i in items if i["split"] == split]
        assert set(got) == tasks and len(got) == 2 * len(tasks)


@pytest.mark.parametrize("step", ["G08", "G16"])
def test_tool_set_v2_shares_no_tool_list_with_v1(step):
    """The version goes into the seed, so no v1 request reappears in either split."""
    import random
    v1 = bs.BUILDERS[step](random.Random(f"{bs.SEED}-{step}"))
    v2 = bs.build()[step]
    key = lambda it: tuple(t["function"]["name"] for t in it["tools"])
    assert not {key(i) for i in v1} & {key(i) for i in v2}


def test_arms_for_limits_to_named_steps():
    arms = sc.arms_for("search", steps=["G16"])
    assert arms and {s for s, _ in arms} == {"G16"}
    assert {s for s, _ in sc.arms_for("search")} == set(sc.SHOWCASES)


def test_items_leave_the_answer_budget_to_the_runner():
    """Backlog #232: a 200-token cap stamped on every item overrode ANSWER_TOKENS, and a
    reasoning model spent it all reasoning and answered empty, so no fact could be checked."""
    for step, items in bs.build().items():
        assert all("max_tokens" not in it for it in items), step
    assert sc.ANSWER_TOKENS >= 1000


def test_every_arm_starts_from_a_flushed_tenant():
    """#240: only G05's tenant was flushed, so G26 reused hour-old summaries from an earlier
    run (written by older code) and the run measured them instead of the code under test."""
    import inspect
    src = inspect.getsource(sc.run)
    before_arm = src[:src.index('kind = f"{step}:{label}"')]
    call = before_arm.rindex("flush_tenant(tenant)")
    indent = call - before_arm.rindex("\n", 0, call) - 1
    kind_at = src.index('kind = f"{step}:{label}"')
    kind_indent = kind_at - src.rindex("\n", 0, kind_at) - 1
    # same block as the arm itself, so not under an `if step == ...`
    assert indent == kind_indent
