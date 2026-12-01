"""Offline tests for the recorded-agent-session workload (examples/benchmark/).

No network, no LLM calls, no Docker. Covers the two accounting fixes that apply to every
workload (all provider calls counted on the proxy arm; a separate cache-aware cost column),
the dataset normalisers, the quality checks, the quality-held saving, the resumable runner
against fake arms, the opt-in config profiles, and the ranked-table renderer.
"""
import argparse
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent.parent
BENCH = REPO / "examples" / "benchmark"
sys.path.insert(0, str(BENCH))

import build_trajectory_dataset as builder  # noqa: E402
import pin_config  # noqa: E402
import render_results  # noqa: E402
import run_ab  # noqa: E402
import trajectory_workload as tw  # noqa: E402

PRICES = {"as_of": "test", "models": {
    "gpt-4o-mini": {"input_per_1m": 0.15, "output_per_1m": 0.60, "cached_input_per_1m": 0.075},
    "gpt-4o": {"input_per_1m": 2.50, "output_per_1m": 10.00},
}}


# --------------------------------------------------------------------------- #
# Proxy arm: every provider call is counted
# --------------------------------------------------------------------------- #
class _Resp:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _FakeHttpx:
    HTTPError = Exception

    def __init__(self, payload):
        self.payload = payload

    def post(self, *a, **k):
        return _Resp(self.payload)


def _proxy_payload(**opt):
    base = {"tokens_provider_billed": 900, "response_tokens": 40, "routed_model": "gpt-4o-mini",
            "cache_hit": False, "step_savings": {"G10": {"abs_saving": 500}}}
    base.update(opt)
    return {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "_token_opt": base}


def _call_proxy(monkeypatch, payload):
    monkeypatch.setattr(run_ab, "httpx", _FakeHttpx(payload))
    return run_ab.call_proxy("http://x", "tok", "gpt-4o-mini", [{"role": "user", "content": "q"}],
                             64, {}, None, 5.0)


def test_single_call_request_is_counted_as_before(monkeypatch):
    b = _call_proxy(monkeypatch, _proxy_payload())
    assert (b["prompt_tokens"], b["completion_tokens"]) == (900, 40)
    assert b["provider_calls"] == []
    assert run_ab.proxy_arm_cost(b, PRICES)[0] == pytest.approx(
        run_ab.price("gpt-4o-mini", 900, 40, PRICES))


def test_side_calls_are_added_to_the_proxy_arm(monkeypatch):
    """A history summariser is a billed provider call. Counting only the served call left
    it out of the proxy arm, which flattered the saving."""
    calls = [{"model": "gpt-4o-mini", "prompt_tokens": 2000, "completion_tokens": 150,
              "cached_tokens": 0, "side": True},
             {"model": "gpt-4o-mini", "prompt_tokens": 900, "completion_tokens": 40,
              "cached_tokens": 0}]
    b = _call_proxy(monkeypatch, _proxy_payload(provider_calls=calls, provider_call_count=2))
    assert b["prompt_tokens"] == 2900 and b["completion_tokens"] == 190
    listed, _ = run_ab.proxy_arm_cost(b, PRICES)
    assert listed == pytest.approx(run_ab.price("gpt-4o-mini", 2900, 190, PRICES))
    assert tw.served_prompt_tokens(b) == 900


def test_a_missing_billed_count_is_not_read_as_zero_tokens(monkeypatch):
    with pytest.raises(RuntimeError, match="cannot be counted"):
        _call_proxy(monkeypatch, _proxy_payload(tokens_provider_billed=None))
    # A rules bypass really did make no provider call.
    b = _call_proxy(monkeypatch, _proxy_payload(tokens_provider_billed=None, bypassed=True,
                                                response_tokens=0))
    assert b["prompt_tokens"] == 0


def test_the_served_call_is_added_when_only_side_calls_are_listed(monkeypatch):
    sides = [{"model": "gpt-4o-mini", "prompt_tokens": 2000, "completion_tokens": 150, "side": True},
             {"model": "gpt-4o-mini", "prompt_tokens": 300, "completion_tokens": 10, "side": True}]
    b = _call_proxy(monkeypatch, _proxy_payload(provider_calls=sides))
    assert b["prompt_tokens"] == 2000 + 300 + 900 and b["completion_tokens"] == 150 + 10 + 40
    assert tw.served_prompt_tokens(b) == 900


def test_each_call_is_priced_at_its_own_model():
    b = {"routed_model": "gpt-4o", "prompt_tokens": 200, "completion_tokens": 20,
         "cache_hit": False, "cache_read_tokens": None,
         "provider_calls": [{"model": "gpt-4o-mini", "prompt_tokens": 100, "completion_tokens": 10},
                            {"model": "gpt-4o", "prompt_tokens": 100, "completion_tokens": 10}]}
    listed, aware = run_ab.proxy_arm_cost(b, PRICES)
    assert listed == pytest.approx(run_ab.price("gpt-4o-mini", 100, 10, PRICES)
                                   + run_ab.price("gpt-4o", 100, 10, PRICES))
    assert aware is None            # cache reads unreported: never priced as a zero discount


def test_a_cache_hit_still_costs_nothing(monkeypatch):
    b = _call_proxy(monkeypatch, _proxy_payload(cache_hit=True, tokens_provider_billed=None))
    assert b["prompt_tokens"] == 0 and run_ab.proxy_arm_cost(b, PRICES) == (0.0, 0.0)


def test_gateway_prefixed_model_names_resolve_to_a_price():
    assert run_ab.price("openrouter/openai/gpt-4o-mini", 1_000_000, 0, PRICES) == pytest.approx(0.15)
    with pytest.raises(KeyError):
        run_ab.price("openrouter/openai/not-a-model", 1, 1, PRICES)


# --------------------------------------------------------------------------- #
# Cache-aware cost: a separate column, never a redefinition of the list-price one
# --------------------------------------------------------------------------- #
def test_cache_aware_price_applies_the_cached_rate():
    full = run_ab.price("gpt-4o-mini", 10_000, 100, PRICES)
    aware = run_ab.price_cache_aware("gpt-4o-mini", 10_000, 8_000, 100, PRICES)
    assert aware == pytest.approx(full - 8_000 * (0.15 - 0.075) / 1e6)


def test_cache_aware_price_is_none_when_unknown():
    assert run_ab.price_cache_aware("gpt-4o-mini", 100, None, 10, PRICES) is None   # unreported
    assert run_ab.price_cache_aware("gpt-4o", 100, 50, 10, PRICES) is None          # no dated rate


def _pair(a_cached, b_cached, graded=False, passed=True, a_prompt=1000, b_prompt=600):
    a_ca = run_ab.price_cache_aware("gpt-4o-mini", a_prompt, a_cached, 10, PRICES)
    b_ca = run_ab.price_cache_aware("gpt-4o-mini", b_prompt, b_cached, 10, PRICES)
    return {"provider": "openai", "slice": "cold", "kind": "original", "profile": "rag",
            "label": "x",
            "a": {"prompt_tokens": a_prompt, "completion_tokens": 10, "_billed": True,
                  "cost": run_ab.price("gpt-4o-mini", a_prompt, 10, PRICES), "cost_cache_aware": a_ca},
            "b": {"prompt_tokens": b_prompt, "completion_tokens": 10, "cache_hit": False,
                  "cost": run_ab.price("gpt-4o-mini", b_prompt, 10, PRICES), "cost_cache_aware": b_ca},
            "facts": {"graded": graded, "passed": passed, "verified": passed}}


def test_bucket_reports_cache_aware_saving_only_when_both_arms_have_it():
    reported = run_ab.aggregate([_pair(900, 0)])["openai"]["cold"]["total"]
    # The direct arm read 90% of its prompt from cache and the proxy arm none: the
    # cache-aware saving is smaller than the list-price one.
    assert reported["cost_saving_cache_aware_pct"] < reported["cost_saving_pct"]
    unreported = run_ab.aggregate([_pair(None, None)])["openai"]["cold"]["total"]
    assert unreported["cost_saving_cache_aware_pct"] is None
    assert unreported["cost_saving_pct"] == reported["cost_saving_pct"]   # list price untouched


def test_an_unchecked_request_counts_no_saving_in_the_held_figure():
    """The same rule as the recorded-session rows, since the two are published together."""
    t = run_ab.aggregate([_pair(None, None, graded=False)])["openai"]["cold"]["total"]
    assert t["token_saving_pct"] == 40.0 and t["token_saving_held_pct"] == 0.0


def test_failed_check_takes_its_saving_out_of_the_held_figure():
    ok = run_ab.aggregate([_pair(None, None, graded=True, passed=True)])["openai"]["cold"]["total"]
    bad = run_ab.aggregate([_pair(None, None, graded=True, passed=False)])["openai"]["cold"]["total"]
    assert ok["token_saving_held_pct"] == ok["token_saving_pct"] == 40.0
    assert bad["token_saving_pct"] == 40.0 and bad["token_saving_held_pct"] == 0.0


# --------------------------------------------------------------------------- #
# The blend does not see the new workload
# --------------------------------------------------------------------------- #
def test_trajectory_profiles_are_excluded_from_the_blend_by_name():
    cov = run_ab.blend_profile_coverage(run_ab.TRAJECTORY_PROFILES)
    assert cov["in_lever"] == [] and cov["unclassified"] == []
    assert set(cov["excluded"]) == set(run_ab.TRAJECTORY_PROFILES)
    assert set(builder.SCENARIOS) == set(run_ab.TRAJECTORY_PROFILES)


def test_blend_is_unchanged_by_a_trajectory_record():
    base = [_pair(None, None)]
    stray = dict(_pair(None, None, a_prompt=100_000, b_prompt=10_000), profile="traj_longmem")
    w = dict(run_ab.DEFAULT_WEIGHTS)
    assert run_ab.DEFAULT_WEIGHTS == {"cache": 0.30, "prose": 0.35, "agentic": 0.20, "reasoning": 0.15}
    assert run_ab.blend(run_ab.aggregate(base), w)["openai"]["token_saving_pct"] == \
        run_ab.blend(run_ab.aggregate(base + [stray]), w)["openai"]["token_saving_pct"]


def test_full_workload_never_runs_trajectories():
    src = (BENCH / "run_ab.py").read_text(encoding="utf-8")
    dispatch = src.index('if args.workload == "trajectories":')
    assert dispatch < src.index('if args.workload == "full":'), \
        "the trajectories workload must leave main() before the `full` passes are built"


# --------------------------------------------------------------------------- #
# Dataset normalisers and selection helpers
# --------------------------------------------------------------------------- #
def test_openhands_rows_lose_their_null_fields():
    out = builder.normalise_openhands([
        {"role": "system", "content": "sys", "name": None, "tool_calls": None, "tool_call_id": None},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "execute_bash", "arguments": "{}"}}]},
        {"role": "tool", "content": "out", "name": "execute_bash", "tool_call_id": "c1"}])
    assert out[0] == {"role": "system", "content": "sys"}
    assert out[2] == {"role": "tool", "tool_call_id": "c1", "content": "out"}


def test_swesmith_text_parts_and_tool_ids():
    out = builder.normalise_swesmith([
        {"role": "user", "content": [{"type": "text", "text": "task"}], "agent": "main"},
        {"role": "assistant", "content": "look", "thought": "look", "action": "ls",
         "tool_calls": [{"index": 1, "id": "t1", "type": "function",
                         "function": {"name": "bash", "arguments": "{\"command\": \"ls\"}"}}]},
        {"role": "tool", "content": [{"type": "text", "text": "OBSERVATION:\nfile"}],
         "tool_call_ids": ["t1"]}])
    assert out[0] == {"role": "user", "content": "task"}
    assert set(out[1]) == {"role", "content", "tool_calls"}
    assert out[2] == {"role": "tool", "tool_call_id": "t1", "content": "OBSERVATION:\nfile"}


def test_toucan_function_calls_become_tool_calls():
    out = builder.normalise_toucan([
        {"role": "system", "content": "<tool declaration>"},
        {"role": "user", "content": "q"},
        {"role": "assistant", "content": "I will search."},
        {"role": "assistant", "content": "", "function_call": {"name": "search", "arguments": "{}"}},
        {"role": "function", "content": "result", "name": "search"},
        {"role": "assistant", "content": "done"}])
    assert [m["role"] for m in out] == ["user", "assistant", "tool", "assistant"]
    assert out[1]["content"] == "I will search." and out[1]["tool_calls"][0]["id"] == "call_1"
    assert out[2]["tool_call_id"] == "call_1"


def test_longmem_sessions_become_one_dated_chat():
    out = builder.normalise_longmem({
        "haystack_dates": ["2023/05/20", "2023/05/21"],
        "haystack_sessions": [[{"role": "user", "content": "a", "has_answer": True},
                               {"role": "assistant", "content": "b"}],
                              [{"role": "user", "content": "c"}]],
        "question_date": "2023/05/30", "question": "What?"})
    assert out[1] == {"role": "user", "content": "[Session date: 2023/05/20]\na"}
    assert out[3]["content"].startswith("[Session date: 2023/05/21]")
    assert out[-1]["content"] == "Current date: 2023/05/30\n\nWhat?"


def test_checkpoints_skip_the_final_handoff_step():
    msgs = [{"role": "system"}, {"role": "user"}]
    for _ in range(8):
        msgs += [{"role": "assistant"}, {"role": "tool"}]
    msgs.append({"role": "assistant"})                # the closing step
    cps = builder.pick_checkpoints(msgs)
    assert len(cps) == 4 and cps == sorted(cps)
    assert cps[-1] != len(msgs) - 1                   # never the last assistant step
    assert all(msgs[i]["role"] == "assistant" for i in cps)


def test_seeded_order_is_stable_and_input_order_free():
    ids = [f"id{i}" for i in range(50)]
    assert builder.seeded_order(ids) == builder.seeded_order(list(reversed(ids)))
    assert builder.seeded_order(ids, salt="a") != builder.seeded_order(ids, salt="b")


def test_tau_tool_definition_is_read_without_running_the_file():
    src = ('class T:\n    @staticmethod\n    def invoke(d, order_id):\n        raise SystemExit\n'
           '    @staticmethod\n    def get_info():\n        return {"type": "function", '
           '"function": {"name": "get_order_details", "parameters": {"type": "object", '
           '"properties": {"order_id": {"type": "string"}}, "required": ["order_id"]}}}\n')
    assert builder.tool_info_from_source(src)["function"]["name"] == "get_order_details"


def test_sweagent_yaml_tool_becomes_a_function_definition():
    t = builder.sweagent_tool_from_yaml("str_replace_editor", {"docstring": " edit ", "arguments": [
        {"name": "command", "type": "string", "required": True, "enum": ["view", "str_replace"]},
        {"name": "path", "type": "string", "required": True},
        {"name": "old_str", "type": "string", "required": False}]})
    params = t["function"]["parameters"]
    assert params["required"] == ["command", "path"]
    assert params["properties"]["command"]["enum"] == ["view", "str_replace"]


def test_a_session_that_writes_its_tool_calls_as_text_is_rejected():
    """The shape found in SWE-smith's tool split: the call is text, the result a user turn."""
    raw = [{"role": "system", "content": "sys"}, {"role": "user", "content": "task"},
           {"role": "assistant", "content": "<function=bash>\n<parameter=command>ls</parameter>\n</function>"},
           {"role": "user", "content": "OBSERVATION:\nfile"},
           {"role": "assistant", "content": "done"}]
    assert not builder.native_tool_calls(builder.normalise_swesmith(raw))
    call = {"id": "t1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
    native = [{"role": "user", "content": "task"},
              {"role": "assistant", "content": "", "tool_calls": [call]},
              {"role": "tool", "tool_call_ids": ["t1"], "content": "file"},
              {"role": "assistant", "content": "done"}]
    assert builder.native_tool_calls(builder.normalise_swesmith(native))
    # Mixed: one step native, another written out as text.
    mixed = native[:3] + [raw[2], raw[3], native[3]]
    assert not builder.native_tool_calls(builder.normalise_swesmith(mixed))


def test_a_session_with_an_orphan_tool_result_is_rejected():
    tools = [{"type": "function", "function": {"name": "bash"}}]
    call = {"id": "c1", "type": "function", "function": {"name": "bash", "arguments": "{}"}}
    good = [{"role": "assistant", "content": "", "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "c1", "content": "x"}]
    assert builder.valid_session(good, tools)
    assert not builder.valid_session([good[0], {"role": "tool", "tool_call_id": "zz", "content": "x"}], tools)
    assert not builder.valid_session(good, [{"type": "function", "function": {"name": "other"}}])


def test_checked_in_manifest_matches_the_scenario_table():
    manifest = json.loads((BENCH / "trajectory_manifest.json").read_text(encoding="utf-8"))
    assert set(manifest["scenarios"]) <= set(builder.SCENARIOS)
    for prof, p in manifest["scenarios"].items():
        assert p["sessions"] == len(p["selected"]) > 0
        assert p["requests"] == sum(len(s["checkpoints"]) for s in p["selected"])
        assert builder.SOURCES[p["source"]]["revision"] == manifest["sources"][p["source"]]["revision"]
    assert len(manifest["dataset_sha256"]) == 64


# --------------------------------------------------------------------------- #
# Quality checks
# --------------------------------------------------------------------------- #
EDITOR = [{"type": "function", "function": {"name": "str_replace_editor", "parameters": {
    "type": "object", "properties": {"command": {"type": "string", "enum": ["view", "str_replace"]},
                                     "path": {"type": "string"}, "old_str": {"type": "string"}}}}},
          {"type": "function", "function": {"name": "execute_bash", "parameters": {
              "type": "object", "properties": {"command": {"type": "string"}}}}}]


def _act(name, **args):
    return tw.parse_action({"content": "", "tool_calls": [
        {"id": "x", "function": {"name": name, "arguments": json.dumps(args)}}]})


def test_a_matching_id_or_path_does_not_excuse_other_arguments():
    """The right order id with the wrong items to exchange must not pass by rule."""
    right = _act("exchange_items", order_id="#W1", item_ids=["1", "2"])
    wrong = _act("exchange_items", order_id="#W1", item_ids=["9"])
    assert tw.compare(wrong, right, []) is None
    a = _act("str_replace_editor", command="create", path="/w/a.py", file_text="x = 1")
    b = _act("str_replace_editor", command="create", path="/w/a.py", file_text="import os")
    assert tw.compare(b, a, EDITOR) is None and tw.compare(a, a, EDITOR) is True
    g = tw.grade_next_action(wrong, right, None, [], "")
    assert not g["graded"] and g["needs_judge"] and tw.held(1000, 10, g) == 1000


def test_the_judge_is_offered_only_the_references_the_rule_could_not_decide():
    cand = _act("execute_bash", command="ls")
    direct = _act("str_replace_editor", command="view", path="/a")     # rule: different tool
    recorded = {"content": "", "tool_calls": [{"id": "r", "function": {
        "name": "execute_bash", "arguments": json.dumps({"command": "ls -la"})}}]}
    g = tw.grade_next_action(cand, direct, recorded, EDITOR, "")
    assert g["judge_refs"] == ["recorded step"]


def test_a_step_too_long_to_show_whole_stays_ungraded(harness, monkeypatch):
    tmp, _, state = harness
    asked = []
    monkeypatch.setattr(tw, "JUDGE_STEP_CHARS", 20)
    monkeypatch.setattr(tw, "_judge_call", lambda *a: (asked.append(1), ({"same": True}, 1, 1))[1])
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    state["b_order"] = "W9-" + "z" * 40          # a different id: the rule fails it, no judge
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    assert asked == []


def test_an_unpriced_judge_is_refused_before_any_spend(harness, monkeypatch):
    tmp, counts, _ = harness
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    monkeypatch.setenv("QUALITY_JUDGE_MODEL", "some/unpriced-judge")
    assert tw.run(_args(tmp / "run"), PRICES, ENV) == 1 and counts == {"a": 0, "b": 0}


def _step(*calls):
    return tw.parse_action({"content": "", "tool_calls": [
        {"id": f"c{i}", "function": {"name": n, "arguments": json.dumps(a)}}
        for i, (n, a) in enumerate(calls)]})


R1 = ("get_reservation", {"reservation_id": "R1"})
R2 = ("get_reservation", {"reservation_id": "R2"})
R3 = ("get_reservation", {"reservation_id": "R3"})
CANCEL = ("cancel_reservation", {"reservation_id": "R2"})


def test_every_tool_call_of_a_step_is_graded():
    """Grading only the first call passed one lookup for three, or a cancel for a lookup."""
    direct = _step(R1, R2, R3)
    assert tw.compare(_step(R3, R1, R2), direct, []) is True          # order does not matter
    assert tw.compare(_step(R1), direct, []) is None                  # fewer: never by rule
    assert tw.compare(_step(R1, CANCEL, R3), direct, []) is False     # swapped in a write
    assert tw.compare(_step(R1, R2, ("get_reservation", {"reservation_id": "R9"})), direct, []) is False
    assert tw.compare(_step(CANCEL), _step(R1, R2), []) is False      # nothing in common
    for cand in (_step(R1), _step(R1, CANCEL, R3)):
        g = tw.grade_next_action(cand, direct, None, [], "")
        assert tw.held(1000, 10, g) == 1000


def test_an_ungrounded_edit_in_any_call_fails():
    good = ("str_replace_editor", {"command": "str_replace", "path": "/a", "old_str": "def area(r):"})
    bad = ("str_replace_editor", {"command": "str_replace", "path": "/a", "old_str": "def volume(r):"})
    assert tw.edit_grounding(_step(good, bad), HISTORY) is False
    assert tw.edit_grounding(_step(good), HISTORY) is True


def test_the_judge_is_shown_every_call():
    shown = tw.full_action(_step(R1, CANCEL))
    assert "get_reservation" in shown and "cancel_reservation" in shown


def test_a_difference_in_spacing_is_a_difference():
    """Collapsing whitespace passed an edit with broken indentation as identical, and the
    proxy's own text compression can change spacing."""
    good = _step(("str_replace_editor", {"command": "str_replace", "path": "/a",
                                         "old_str": "    return 3.14 * r * r"}))
    flat = _step(("str_replace_editor", {"command": "str_replace", "path": "/a",
                                         "old_str": " return 3.14 * r * r"}))
    assert tw.compare(flat, good, EDITOR) is None
    assert tw.compare(_step(("execute_bash", {"command": 'grep "a  b"'})),
                      _step(("execute_bash", {"command": 'grep "a b"'})), EDITOR) is None
    assert tw.compare(good, good, EDITOR) is True
    # Grounding: the history indents by four spaces, not eight.
    deep = _step(("str_replace_editor", {"command": "str_replace", "path": "/a",
                                         "old_str": "        return 3.14 * r * r"}))
    assert tw.edit_grounding(good, HISTORY) is True and tw.edit_grounding(deep, HISTORY) is False


def test_broken_arguments_are_not_taken_as_identical():
    def raw(text):
        return tw.parse_action({"tool_calls": [{"function": {"name": "x", "arguments": text}}]})
    assert tw.compare(raw("{broken a"), raw("{broken b"), []) is None


def test_a_verdict_from_an_older_check_is_asked_again(tmp_path):
    old = {"arm": "J", "kind": "same", "which": "B:defaults:1", "label": "l", "same": True,
           "cost": 0.1}
    new = dict(old, grader=tw.GRADER_VERSION)
    assert tw.call_key(new) == ("J", "same", "B:defaults:1", "l")
    assert tw.call_key(old) != tw.call_key(new)
    log = tmp_path / "calls.jsonl"
    log.write_text(json.dumps(old) + "\n", encoding="utf-8")
    calls = tw.load_calls(log)
    assert ("J", "same", "B:defaults:1", "l") not in calls           # unanswered
    assert sum(c["cost"] for c in calls.values()) == 0.1             # still counted as spent


def test_results_graded_by_an_older_check_are_not_publishable():
    traj = _traj_report()
    del traj["meta"]["grader"]
    assert any("older quality check" in w for w in render_results.unpublishable(traj, None))


def test_a_billed_but_unreadable_judge_reply_still_reports_its_tokens():
    class R:
        def raise_for_status(self):
            pass

        def json(self):
            return {"usage": {"prompt_tokens": 70, "completion_tokens": 5},
                    "choices": [{"message": {"content": "not json at all"}}]}

    class H:
        @staticmethod
        def post(*a, **k):
            return R()

    assert tw._judge_call("s", "u", "m", "k", "http://x", H) == (None, 70, 5)


def test_same_tool_same_file_matches_and_other_file_does_not():
    a = _act("str_replace_editor", command="view", path="/w/a.py")
    assert tw.compare(_act("str_replace_editor", command="view", path="/w/a.py/"), a, EDITOR) is True
    assert tw.compare(_act("str_replace_editor", command="view", path="/w/b.py"), a, EDITOR) is False
    assert tw.compare(_act("str_replace_editor", command="str_replace", path="/w/a.py"), a, EDITOR) is False


def test_a_tool_with_nothing_to_compare_is_not_passed_by_rule():
    """A shell command names no file or record: matching on the tool name alone checked
    nothing, so only a judge can decide."""
    ls, pytest_ = _act("execute_bash", command="ls -la"), _act("execute_bash", command="pytest")
    assert tw.compare(ls, pytest_, EDITOR) is None
    assert tw.compare(ls, _act("execute_bash", command="ls -la"), EDITOR) is True
    # A sub-command alone does not say what is acted on either.
    assert tw.compare(_act("str_replace_editor", command="view", view_range=[1, 2]),
                      _act("str_replace_editor", command="view", view_range=[9, 20]), EDITOR) is None


def test_two_different_text_replies_are_not_passed_by_rule():
    """A refusal and an approval are both "a reply"."""
    yes = tw.parse_action({"content": "I have cancelled your booking."})
    no = tw.parse_action({"content": "That fare cannot be cancelled."})
    assert tw.compare(yes, no, EDITOR) is None
    assert tw.compare(yes, tw.parse_action({"content": "I have cancelled  your booking."}), EDITOR) is True
    assert tw.compare(yes, _act("execute_bash", command="ls"), EDITOR) is False
    assert tw.compare(yes, tw.parse_action({"content": ""}), EDITOR) is False


@pytest.mark.parametrize("verdict, graded, passed, method", [
    (None, False, True, "ungraded"), (True, True, True, "judge"), (False, True, False, "judge")])
def test_where_the_rule_cannot_tell_the_judge_decides_and_no_verdict_counts_nothing(
        verdict, graded, passed, method):
    cand = tw.parse_action({"content": "I cannot see that booking."})
    direct = tw.parse_action({"content": "Your booking is confirmed."})
    g = tw.grade_next_action(cand, direct, None, EDITOR, "", same_verdict=verdict)
    assert (g["graded"], g["passed"], g["method"]) == (graded, passed, method)
    assert tw.held(1000, 100, g) == (100 if graded and passed else 1000)
    assert g.get("needs_judge", False) == (verdict is None)


def test_a_rule_failure_is_not_sent_to_the_judge():
    g = tw.grade_next_action(_act("str_replace_editor", command="view", path="/b"),
                             _act("str_replace_editor", command="view", path="/a"),
                             None, EDITOR, "", same_verdict=True)
    assert g["method"] == "rule" and not g["passed"]


HISTORY = "     1\tdef area(r):\n     2\t    return 3.14 * r * r\n"


def test_ungrounded_edit_fails_even_when_it_matches_the_recorded_step():
    """The proxy arm edits text the session never showed it: context lost to compaction."""
    recorded = {"content": "", "tool_calls": [{"id": "r", "function": {
        "name": "str_replace_editor", "arguments": json.dumps(
            {"command": "str_replace", "path": "/w/a.py", "old_str": "    return 3.14 * r * r"})}}]}
    direct = _act("str_replace_editor", command="view", path="/w/a.py")
    invented = _act("str_replace_editor", command="str_replace", path="/w/a.py",
                    old_str="    return math.pi * radius ** 2")
    g = tw.grade_next_action(invented, direct, recorded, EDITOR, HISTORY)
    assert g == {"graded": True, "passed": False, "method": "rule",
                 "reason": "edit replaces text the session never showed"}
    grounded = _act("str_replace_editor", command="str_replace", path="/w/a.py",
                    old_str="def area(r):\n    return 3.14 * r * r")
    assert tw.grade_next_action(grounded, direct, recorded, EDITOR, HISTORY)["passed"]


def test_proxy_is_not_penalised_for_what_the_direct_arm_also_did():
    invented = _act("str_replace_editor", command="str_replace", path="/w/a.py", old_str="zzz")
    g = tw.grade_next_action(invented, invented, None, EDITOR, HISTORY)
    assert g["graded"] and g["passed"]
    empty = tw.parse_action({"content": ""})
    assert not tw.grade_next_action(invented, empty, None, EDITOR, HISTORY)["graded"]


def test_no_action_from_the_proxy_arm_fails():
    direct = _act("execute_bash", command="ls")
    assert not tw.grade_next_action(tw.parse_action({"content": ""}), direct, None, EDITOR, "")["passed"]


def test_gold_answer_credits_a_saving_only_when_the_proxy_answer_is_correct():
    assert not tw.grade_gold_answer(True, False)["passed"]
    for direct in (True, False):
        g = tw.grade_gold_answer(direct, True)
        assert g["graded"] and g["passed"]
    # Both wrong: the direct arm failing must not earn the proxy its whole token cut.
    both = tw.grade_gold_answer(False, False)
    assert not both["graded"] and tw.held(105_000, 6_000, both) == 105_000
    assert not tw.grade_gold_answer(None, True)["graded"]


def test_held_value_rule():
    passed, failed, ungraded = ({"graded": True, "passed": True}, {"graded": True, "passed": False},
                                {"graded": False, "passed": True})
    assert tw.held(1000, 600, passed) == 600        # saving counts
    assert tw.held(1000, 600, failed) == 1000       # failed check: no saving
    assert tw.held(1000, 600, ungraded) == 1000     # no evidence quality held: no saving
    assert tw.held(1000, 1400, failed) == 1400      # a loss always counts in full
    assert tw.held(1000, 1400, passed) == 1400


def test_bootstrap_interval_brackets_the_point_estimate_and_is_seeded():
    per_session = [(1000, 600), (1000, 700), (1000, 500), (1000, 1000), (1000, 650)]
    lo, hi = tw.bootstrap_interval(per_session)
    assert lo <= 31.0 <= hi and (lo, hi) == tuple(tw.bootstrap_interval(per_session))
    assert tw.bootstrap_interval(per_session[:1]) is None


def test_seeded_sample_is_deterministic_and_about_the_right_size():
    labels = [f"p/s{i}/c1" for i in range(2000)]
    picked = [lb for lb in labels if tw.in_sample(lb, 0.25, "noise")]
    assert picked == [lb for lb in labels if tw.in_sample(lb, 0.25, "noise")]
    assert 400 < len(picked) < 600


# --------------------------------------------------------------------------- #
# Runner against fake arms
# --------------------------------------------------------------------------- #
TOOLS = [{"type": "function", "function": {"name": "get_order_details", "parameters": {
    "type": "object", "properties": {"order_id": {"type": "string"}}}}}]


def _tc(order):
    return [{"id": "c", "type": "function", "function": {
        "name": "get_order_details", "arguments": json.dumps({"order_id": order})}}]


def _session(sid, profile="traj_support"):
    msgs = [{"role": "system", "content": "policy"}, {"role": "user", "content": "order W1?"},
            {"role": "assistant", "content": "", "tool_calls": _tc("W1")},
            {"role": "tool", "tool_call_id": "c", "content": "{}"},
            {"role": "assistant", "content": "It shipped."},
            {"role": "user", "content": "and W2?"},
            {"role": "assistant", "content": "", "tool_calls": _tc("W2")},
            {"role": "tool", "tool_call_id": "c", "content": "{}"},
            {"role": "assistant", "content": "Also shipped."}]
    return {"profile": profile, "session_id": sid, "source": {}, "max_tokens": 64,
            "checkpoints": [2, 6], "tools": TOOLS, "messages": msgs}


def _args(run_dir, **over):
    base = dict(run_dir=str(run_dir), scenarios="", limit=0, max_spend=10.0, config_arm="defaults",
                report_only=False, api_key="tok", providers="openai", proxy_url="http://x",
                tenant="", timeout=5.0, passes=2, workers=2, judge=False,
                dataset_file="", noise_fraction=None)
    base.update(over)
    return argparse.Namespace(**base)


@pytest.fixture
def harness(tmp_path, monkeypatch):
    ds = tmp_path / "trajectory_dataset.jsonl"
    ds.write_text("\n".join(json.dumps(_session(f"s{i}")) for i in range(6)) + "\n", encoding="utf-8")
    monkeypatch.setattr(tw, "DATASET", ds)
    monkeypatch.setattr(tw, "MANIFEST", tmp_path / "none.json")
    monkeypatch.setattr(run_ab, "wait_for_health", lambda *a, **k: True)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("LLM_KEY_OPENAI", raising=False)
    counts = {"a": 0, "b": 0}
    state = {"b_prompt": 600, "b_order": None, "groups": ("G10",), "fail_b": False}

    def _order(messages):
        return "W2" if any("W2" in (m.get("content") or "") for m in messages) else "W1"

    def direct(model, messages, mt, tools=None, api_base=None, api_key=None):
        counts["a"] += 1
        return {"content": "", "prompt_tokens": 1000, "completion_tokens": 10,
                "tool_calls": _tc(_order(messages)), "finish_reason": "tool_calls",
                "cache_read_tokens": None, "cache_write_tokens": None}

    def proxy(url, key, model, messages, mt, x, tenant, timeout, tools=None):
        counts["b"] += 1
        if state["fail_b"]:
            raise RuntimeError("boom")
        assert x == {"x_no_cache": True, "x_jit_retrieval": False}
        return {"content": "", "prompt_tokens": state["b_prompt"], "completion_tokens": 10,
                "tool_calls": _tc(state["b_order"] or _order(messages)), "finish_reason": "tool_calls",
                "cache_read_tokens": None, "cache_write_tokens": None, "routed_model": "gpt-4o-mini",
                "cache_hit": False, "provider_calls": [], "groups_fired": state["groups"],
                "step_savings": {g: 400 for g in state["groups"]}}

    monkeypatch.setattr(run_ab, "call_direct", direct)
    monkeypatch.setattr(run_ab, "call_proxy", proxy)
    return tmp_path, counts, state


ENV = {"OPENAI_API_KEY": "x"}


def _results(tmp):
    return json.loads((tmp / "run" / "trajectory_results.json").read_text(encoding="utf-8"))


def test_run_reports_raw_and_held_saving_and_resumes_without_paying_twice(harness):
    tmp, counts, _ = harness
    assert tw.run(_args(tmp / "run"), PRICES, ENV) == 0
    s = _results(tmp)["scenarios"][0]
    assert s["profile"] == "traj_support" and s["requests"] == 12 and s["sessions"] == 6
    assert s["raw_saving_pct"] == 40.0 and s["held_saving_pct"]["median"] == 40.0
    assert len(s["passes"]) == 2 and s["complete"] and s["stable"]
    assert s["groups_fired"] == {"G10": 100.0}
    assert s["cost_saving_cache_aware_held_pct"] is None      # unreported, not zero
    first = dict(counts)
    assert first["b"] == 24 and 12 <= first["a"] <= 24         # 12 + the seeded noise repeats
    assert tw.run(_args(tmp / "run"), PRICES, ENV) == 0
    assert counts == first                                    # nothing called again


def test_a_changed_next_step_counts_no_saving(harness):
    tmp, _, state = harness
    state["b_order"] = "W9"                 # the proxy arm looks up the wrong order every time
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    s = _results(tmp)["scenarios"][0]
    assert s["raw_saving_pct"] == 40.0 and s["held_saving_pct"]["median"] == 0.0
    assert s["regression_rate_pct"] == 100.0 and s["passes"][0]["failures"]


def test_a_proxy_arm_that_costs_more_counts_as_a_loss(harness):
    tmp, _, state = harness
    state["b_prompt"], state["b_order"] = 1500, "W9"
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    s = _results(tmp)["scenarios"][0]
    assert s["held_saving_pct"]["median"] == -50.0 and s["negative_requests"] == 12


def test_errored_calls_make_the_run_incomplete(harness):
    tmp, _, state = harness
    state["fail_b"] = True
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == run_ab.EXIT_INCOMPLETE


def test_spend_cap_stops_the_run(harness):
    tmp, counts, _ = harness
    assert tw.run(_args(tmp / "run", passes=1, max_spend=0.0003, workers=1), PRICES, ENV) == 3
    assert counts["b"] < 12


def test_opt_in_arm_aborts_when_its_group_never_fires(harness):
    """An arm that exists to measure budget compaction, where compaction recorded nothing,
    is measuring its absence under its name."""
    tmp, counts, _ = harness
    rc = tw.run(_args(tmp / "run", passes=1, config_arm="budget-compaction", workers=1), PRICES, ENV)
    assert rc == 4 and counts["b"] <= tw.FIRE_CHECK_AFTER + 1
    report = _results(tmp)
    # Its requests are a recorded check, not a ranked row under that setting's name.
    assert report["scenarios"] == []
    assert report["checks"]["lever_not_fired"][0]["profile"] == "traj_support"


def test_opt_in_arm_runs_when_its_group_fires(harness):
    tmp, _, state = harness
    state["groups"] = ("G26",)
    assert tw.run(_args(tmp / "run", passes=1, config_arm="budget-compaction"), PRICES, ENV) == 0
    s = _results(tmp)["scenarios"][0]
    assert s["config_arm"] == "budget-compaction" and s["default_config"] is False


def test_config_arms_can_be_compared_on_the_requests_both_ran(harness):
    tmp, _, state = harness
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    state["groups"] = ("G26",)
    assert tw.run(_args(tmp / "run", passes=1, config_arm="defaults-plus-budget", limit=2),
                  PRICES, ENV) == 0
    cmp_ = tw.compare_config_arms(tw.load_calls(tmp / "run" / "calls.jsonl"),
                                  "defaults", "defaults-plus-budget")
    assert cmp_["requests"] == 4 and cmp_["difference_pct"] == 0.0
    report = _results(tmp)
    # A check-only arm is compared with the default arm, never ranked as a scenario.
    assert {s["config_arm"] for s in report["scenarios"]} == {"defaults"}
    assert report["checks"]["config_arm_comparisons"][0]["requests"] == 4


def test_calls_for_sessions_no_longer_in_the_dataset_do_not_make_a_run_incomplete(harness):
    tmp, _, _ = harness
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    with (tmp / "run" / "calls.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"arm": "B", "config": "defaults", "pass": 2, "cost": 0.0,
                             "label": "traj_support/gone/c1", "profile": "traj_support",
                             "session": "gone", "prompt_tokens": 1, "completion_tokens": 1}) + "\n")
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    assert [p["pass"] for p in _results(tmp)["scenarios"][0]["passes"]] == [1]


def test_gateway_usage_is_read_once_it_has_settled(monkeypatch):
    readings = iter([1.0, 1.2, 1.5, 1.5])
    monkeypatch.setattr(tw, "openrouter_usage", lambda env, httpx: next(readings))
    monkeypatch.setattr(tw.time, "sleep", lambda s: None)
    assert tw.settled_usage({}, None) == 1.5


def test_the_run_asks_the_judge_only_for_steps_the_rule_cannot_compare(harness, monkeypatch):
    tmp, _, state = harness
    asked = []

    def judge(system, user, model, api_key, base, httpx):
        asked.append(system)
        return {"same": False}, 10, 2

    monkeypatch.setattr(tw, "_judge_call", judge)
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    assert asked == []                        # every step names an order id: the rule decides
    first = _results(tmp)["scenarios"][0]
    assert first["graded_by"] == {"rule": 12, "judge": 0, "ungraded": 0}
    assert first["served_models"] == ["gpt-4o-mini"]


def test_a_text_reply_that_differs_is_decided_by_the_judge(harness, monkeypatch):
    tmp, _, _ = harness
    sessions = tw.load_sessions()
    for s in sessions:                        # replay the two text replies of each session
        s["checkpoints"] = [4, 8]
    tw.DATASET.write_text("\n".join(json.dumps(s) for s in sessions) + "\n", encoding="utf-8")

    def reply(text):
        return lambda *a, **k: {"content": text, "prompt_tokens": 1000, "completion_tokens": 5,
                                "tool_calls": [], "finish_reason": "stop",
                                "cache_read_tokens": None, "cache_write_tokens": None}

    def proxy(*a, **k):
        return {**reply("I have no record of that order.")(), "prompt_tokens": 600,
                "routed_model": "gpt-4o-mini", "cache_hit": False, "provider_calls": [],
                "groups_fired": (), "step_savings": {}}

    monkeypatch.setattr(run_ab, "call_direct", reply("Your order shipped on Monday."))
    monkeypatch.setattr(run_ab, "call_proxy", proxy)
    monkeypatch.setattr(tw, "_judge_call", lambda *a: ({"same": False}, 10, 2))
    # No judge key: ungraded, and ungraded counts no saving.
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    s = _results(tmp)["scenarios"][0]
    assert s["raw_saving_pct"] == 40.0 and s["held_saving_pct"]["median"] == 0.0
    assert s["graded_by"]["ungraded"] == 12
    monkeypatch.setenv("OPENAI_API_KEY", "x")
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0       # resumes, now judges
    s = _results(tmp)["scenarios"][0]
    assert s["graded_by"] == {"rule": 0, "judge": 12, "ungraded": 0}
    assert s["held_saving_pct"]["median"] == 0.0 and s["regression_rate_pct"] == 100.0


def test_a_verdict_that_is_not_a_boolean_is_not_recorded(harness, monkeypatch):
    """The string "false" is truthy."""
    tmp, _, state = harness
    state["b_order"] = None
    sessions = tw.load_sessions()
    for s in sessions:
        s["profile"] = "traj_longmem"
        s["gold_answer"] = "5"
    tw.DATASET.write_text("\n".join(json.dumps(s) for s in sessions) + "\n", encoding="utf-8")
    for reply in ({"correct": "false"}, ["not", "an", "object"], None):
        monkeypatch.setattr(tw, "_judge_call", lambda *a, r=reply: (r, 1000, 2))
        monkeypatch.setenv("OPENAI_API_KEY", "x")
        assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == 0
    judged = [c for k, c in tw.load_calls(tmp / "run" / "calls.jsonl").items() if k[0] == "J"]
    # No verdict is recorded, but every billed call is counted toward the spend.
    assert judged and all(c["kind"].startswith("unusable-") and c["cost"] > 0 for c in judged)
    assert _results(tmp)["scenarios"][0]["held_saving_pct"]["median"] == 0.0


@pytest.mark.parametrize("direct, proxy", [("openrouter/x/model-a", "openrouter/x/model-b"),
                                           ("openrouter/x/model-a", "")])
def test_model_overrides_that_name_two_models_are_refused(harness, direct, proxy):
    tmp, counts, _ = harness
    env = dict(ENV, AB_TRAJ_DIRECT_MODEL=direct, AB_TRAJ_PROXY_MODEL=proxy)
    assert tw.run(_args(tmp / "run"), PRICES, env) == 1 and counts == {"a": 0, "b": 0}


def test_a_timeout_is_never_resent(monkeypatch):
    """The request is still running on the other side; a resend stacks a second copy."""
    calls = []

    def timing_out():
        calls.append(1)
        raise TimeoutError("timed out")

    monkeypatch.setattr(tw.time, "sleep", lambda s: None)
    with pytest.raises(TimeoutError):
        tw._retry(timing_out)
    assert len(calls) == 1

    def refused_then_ok():
        calls.append(1)
        if len(calls) < 4:
            raise RuntimeError("429 rate limit exceeded")
        return "ok"

    assert tw._retry(refused_then_ok)[0] == "ok" and len(calls) == 4


def test_unknown_scenario_is_refused_before_any_call(harness):
    tmp, counts, _ = harness
    assert tw.run(_args(tmp / "run", scenarios="traj_nope"), PRICES, ENV) == 1
    assert counts == {"a": 0, "b": 0}


# --------------------------------------------------------------------------- #
# Opt-in config profiles
# --------------------------------------------------------------------------- #
def _template():
    return {"groups": {"G26_context_budget": {"enabled": False, "compact_at_pct": 85},
                       "G10_memory": {"enabled": True, "sliding_window_turns": 6}}}


def test_profile_flips_enabled_flags_and_nothing_else():
    base, _ = pin_config.build(_template(), None, "openai")
    opt, notes = pin_config.build(_template(), None, "openai", "budget-compaction")
    assert opt["groups"]["G26_context_budget"] == {"enabled": True, "compact_at_pct": 85}
    assert opt["groups"]["G10_memory"] == {"enabled": False, "sliding_window_turns": 6}
    opt["groups"]["G26_context_budget"]["enabled"] = False
    opt["groups"]["G10_memory"]["enabled"] = True
    assert opt == base
    assert any("NOT the shipped default" in n for n in notes)
    assert set(tw.REQUIRED_GROUPS) <= set(pin_config.PROFILES)


def test_a_history_profile_changes_only_the_compaction_share():
    base, _ = pin_config.build(_template(), None, "openai")
    opt, notes = pin_config.build(_template(), None, "openai", "history-25")
    assert opt["groups"]["G10_memory"].pop("compact_pct") == 25
    assert opt == base and any("compact_pct = 25 (NOT the shipped default)" in n for n in notes)


def test_calibration_sets_never_overlap_the_published_sessions():
    for profile, size in builder.CALIBRATION_SIZES.items():
        order = [f"s{i}" for i in range(builder.SCENARIOS[profile][1] + 2 * size)]
        parts = {w: builder.pick_set(order, profile, w) for w in builder.SETS}
        assert [len(parts[w]) for w in builder.SETS] == [builder.SCENARIOS[profile][1], size, size]
        assert len(set().union(*map(set, parts.values()))) == len(order)
    assert builder.CALIBRATION_SIZES["traj_longmem"] == 30
    assert builder.CALIBRATION_SIZES["traj_code_openhands"] + \
        builder.CALIBRATION_SIZES["traj_code_sweagent"] == 20


SIZES = {"traj_longmem": 30, "traj_code_openhands": 10, "traj_code_sweagent": 10}


def _calib(proxy=0, noise=0, config="history-25", drop=None, **over):
    rows = []
    for p in SIZES:
        if p == drop:
            continue
        row = {"profile": p, "config_arm": config, "complete": True, "sessions": SIZES[p],
               "noise_failures": noise, "noise_n_requests": 40, "noise_unjudged": 0,
               "paired": {"proxy_only": proxy, "direct_only": noise},
               "compact_pcts_seen": [25] if config == "history-25" else [],
               "groups_fired": {"G10": 90.0} if config == "history-25" else {},
               "excluded_too_large": 0, "excluded_sessions": 0,
               "passes": [{"regressed": proxy, "graded": 40, "requests": 40, "unjudged": 0}]}
        for key, value in over.items():
            if key in row["passes"][0]:
                row["passes"][0][key] = value
            else:
                row[key] = value
        rows.append(row)
    return tw.calibration_verdict({"scenarios": rows}, config, SIZES)


def test_a_level_passes_only_if_the_proxy_fails_no_more_than_the_direct_arm_against_itself():
    assert _calib(proxy=3, noise=3)["passed"]
    assert not _calib(proxy=4, noise=3)["passed"]


@pytest.mark.parametrize("breakage", [
    {"complete": False}, {"noise_n_requests": 10},
    {"unjudged": 38},             # answers still waiting for a judge are not "no failures"
    {"noise_unjudged": 1},
    {"sessions": 2},              # --limit, or a partly built sample
    {"drop": "traj_longmem"}, {"drop": "traj_code_sweagent"}])
def test_nothing_passes_on_partial_evidence(breakage):
    v = _calib(proxy=0, noise=5, **breakage)
    assert not v["passed"]
    assert any(w["gaps"] for w in v["workloads"].values())


def test_sessions_left_out_as_too_large_count_toward_the_sample():
    rows = []
    for p, n in SIZES.items():
        out = 1 if p == "traj_longmem" else 0
        rows.append({"profile": p, "config_arm": "defaults", "complete": True,
                     "sessions": n - out, "excluded_sessions": out, "excluded_too_large": out,
                     "noise_failures": 0, "noise_n_requests": 40, "noise_unjudged": 0,
                     "paired": {"proxy_only": 0, "direct_only": 0}, "compact_pcts_seen": [],
                     "groups_fired": {},
                     "passes": [{"regressed": 0, "graded": 40, "requests": 40, "unjudged": 0}]})
    v = tw.calibration_verdict({"scenarios": rows}, "defaults", SIZES)
    assert v["passed"] and v["workloads"]["long chat"]["excluded_too_large"] == 1


def test_a_few_legitimately_ungraded_requests_do_not_reject_valid_data():
    """A long-chat answer can be ungraded because both arms were wrong: that is a result."""
    assert _calib(graded=15)["passed"]


@pytest.mark.parametrize("config, over, ok", [
    ("history-25", {}, True),
    ("history-25", {"compact_pcts_seen": [], "groups_fired": {}}, False),   # no restart
    ("history-25", {"compact_pcts_seen": [100]}, False),
    ("defaults", {}, True),
    ("defaults", {"compact_pcts_seen": [25]}, False),
    ("no-compression", {"groups_fired": {"G01": 50.0}}, False),
    ("no-compression", {}, True)])
def test_an_arm_must_show_the_setting_its_label_names(config, over, ok):
    v = _calib(config=config, **over)
    assert v["passed"] is ok and (v["setting_problem"] is None) is ok


def test_the_paired_comparison_is_reported_with_a_sign_test():
    w = _calib(proxy=7, noise=2)["workloads"]["long chat"]
    assert (w["only_proxy_failed"], w["only_direct_failed"]) == (7, 2)
    assert tw.sign_test_p(21, 5) == pytest.approx(0.0025, abs=0.0001)
    assert tw.sign_test_p(4, 0) == pytest.approx(0.125) and tw.sign_test_p(0, 0) == 1.0


def test_the_compaction_share_is_read_from_the_proxys_own_step(monkeypatch):
    b = _call_proxy(monkeypatch, _proxy_payload(step_savings={"G10": {
        "abs_saving": 9, "description": "History window: 4 turns \u2192 summary (25% of history, newest 6 exchanges kept)"}}))
    assert b["compact_pct_seen"] == 25
    assert _call_proxy(monkeypatch, _proxy_payload())["compact_pct_seen"] is None


def test_a_request_too_large_for_the_direct_provider_is_left_out_of_both_arms(harness, monkeypatch):
    """Otherwise one such request leaves the run incomplete for ever, and unpublishable."""
    tmp, counts, _ = harness
    real = run_ab.call_direct

    def direct(model, messages, mt, **kw):
        if any("order W2" not in (m.get("content") or "") and "and W2?" in (m.get("content") or "")
               for m in messages):
            raise RuntimeError("This endpoint's maximum context length is 128000 tokens")
        return real(model, messages, mt, **kw)

    monkeypatch.setattr(run_ab, "call_direct", direct)
    monkeypatch.setattr(tw, "MAX_LEFT_OUT_SHARE", 0.6)
    assert tw.run(_args(tmp / "run", passes=2, workers=1), PRICES, ENV) == 0
    report = _results(tmp)
    s = report["scenarios"][0]
    assert s["complete"] and s["requests"] == 6 and s["excluded_too_large"] == 6
    assert report["meta"]["errored"] == []
    before = dict(counts)
    assert tw.run(_args(tmp / "run", passes=2, workers=1), PRICES, ENV) == 0
    assert counts == before                                  # remembered, not retried
    assert "larger than the model's window" in render_results.render(report, None, "c", "d")


def _refuse(match):
    def direct(model, messages, mt, **kw):
        if match(messages):
            raise RuntimeError("context_length_exceeded")
        return {"content": "", "prompt_tokens": 1000, "completion_tokens": 1, "tool_calls": _tc("W1"),
                "finish_reason": "tool_calls", "cache_read_tokens": None, "cache_write_tokens": None}
    return direct


def test_a_scenario_wholly_left_out_cannot_vanish_from_the_results(harness, monkeypatch):
    tmp, _, _ = harness
    monkeypatch.setattr(run_ab, "call_direct", _refuse(lambda m: True))
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == run_ab.EXIT_INCOMPLETE
    report = _results(tmp)
    assert report["scenarios_without_results"] == ["traj_support"]
    assert report["left_out"][0]["requests"] == report["left_out"][0]["of"] == 12
    why = render_results.unpublishable(report, None)
    assert any("missing from the table" in w for w in why) and any("over the limit" in w for w in why)


def test_too_many_requests_left_out_is_not_publishable(harness, monkeypatch):
    tmp, _, _ = harness
    monkeypatch.setattr(run_ab, "call_direct",
                        _refuse(lambda m: any("and W2?" in (x.get("content") or "") for x in m)))
    assert tw.run(_args(tmp / "run", passes=1, workers=1), PRICES, ENV) == run_ab.EXIT_INCOMPLETE
    assert any("over the limit" in w for w in render_results.unpublishable(_results(tmp), None))


def test_a_left_out_request_is_named_on_its_table_row():
    traj = _traj_report()
    traj["left_out"] = [{"profile": "traj_longmem", "requests": 1, "of": 40, "share": 0.025,
                         "over_limit": False}]
    assert render_results.unpublishable(traj, None) == []
    md = render_results.render(traj, None, "c", "d")
    assert "1 of 40 requests left out: too large to send directly" in md


@pytest.mark.parametrize("over, why", [({"graded": 0}, "no request could be graded"),
                                       ({"excluded_too_large": 28, "requests": 2}, "left out")])
def test_a_level_cannot_pass_on_nothing_graded_or_mostly_left_out(over, why):
    v = _calib(**over)
    assert not v["passed"] and any(why in g for w in v["workloads"].values() for g in w["gaps"])


def test_any_other_direct_error_still_makes_the_run_incomplete(harness, monkeypatch):
    tmp, _, _ = harness

    def direct(*a, **k):
        raise RuntimeError("invalid request: bad tool schema")

    monkeypatch.setattr(run_ab, "call_direct", direct)
    assert tw.run(_args(tmp / "run", passes=1), PRICES, ENV) == run_ab.EXIT_INCOMPLETE


def test_another_dataset_needs_its_own_run_folder_and_is_stamped_with_its_own_hash(harness):
    tmp, counts, _ = harness
    other = tmp / "other.jsonl"
    other.write_bytes(tw.DATASET.read_bytes())
    assert tw.run(_args("", dataset_file=str(other)), PRICES, ENV) == 1 and counts == {"a": 0, "b": 0}
    assert tw.run(_args(tmp / "run", passes=1, dataset_file=str(other)), PRICES, ENV) == 0
    import hashlib
    assert _results(tmp)["meta"]["dataset_sha256"] == hashlib.sha256(other.read_bytes()).hexdigest()


@pytest.mark.parametrize("bad", [-0.1, 1.5])
def test_the_noise_share_must_be_a_share(harness, bad):
    tmp, counts, _ = harness
    assert tw.run(_args(tmp / "run", noise_fraction=bad), PRICES, ENV) == 1
    assert counts == {"a": 0, "b": 0}


def test_the_compression_off_profile_changes_only_compression():
    template = {"groups": {"G1_compression": {"enabled": True, "compression_ratio_target": 0.5}}}
    base, _ = pin_config.build(json.loads(json.dumps(template)), None, "openai")
    off, _ = pin_config.build(json.loads(json.dumps(template)), None, "openai", "no-compression")
    assert off["groups"]["G1_compression"]["enabled"] is False
    off["groups"]["G1_compression"]["enabled"] = True
    assert off == base


def test_every_request_gets_a_second_direct_answer_when_asked(harness):
    tmp, counts, _ = harness
    assert tw.run(_args(tmp / "run", passes=1, noise_fraction=1.0), PRICES, ENV) == 0
    assert counts == {"a": 24, "b": 12}
    report = _results(tmp)
    assert report["scenarios"][0]["noise_n"] == 12 and "calibration" in report


def test_unknown_profile_is_an_error():
    with pytest.raises(ValueError):
        pin_config.build(_template(), None, "openai", "nope")


# --------------------------------------------------------------------------- #
# Ranked tables
# --------------------------------------------------------------------------- #
def _traj_report():
    def scen(profile, held, config="defaults"):
        return {"profile": profile, "config_arm": config, "default_config": config == "defaults",
                "sessions": 3, "requests": 12, "complete": True, "stable": True,
                "median_direct_prompt_tokens": 50_000, "raw_saving_pct": 70.0,
                "held_saving_pct": {"median": held, "min": held - 1, "max": held + 1, "ci95": [1.0, 2.0]},
                "regression_rate_pct": 10.0, "graded_requests": 10, "noise_floor_pct": 5.0,
                "noise_n": 4, "cost_saving_held_pct": 20.0, "cost_saving_cache_aware_held_pct": None,
                "groups_fired": {"G10": 100.0}, "step_tokens_proxy_estimate": {"G10": 9000},
                "passes": [{"pass": 1, "requests": 12, "a_prompt": 10_000, "b_prompt": 4000,
                            "side_prompt": 500, "raw_saving_pct": 70.0, "held_saving_pct": held,
                            "regressed": 1, "graded": 10, "negative_requests": 0,
                            "median_seconds": {"direct": 2.0, "proxy": 3.5}}]}
    scenarios = [scen("traj_code_openhands", 41.5), scen("traj_longmem", -3.0),
                 scen("traj_code_long", 55.0, "budget-compaction")]
    return {"scenarios": scenarios, "techniques": tw.technique_table(scenarios),
            "meta": {"limits": list(tw.LIMITS), "model": "gpt-4o-mini", "prices_as_of": "t",
                     "grader": tw.GRADER_VERSION,
                     "datasets": {}, "scenario_info": {}}}


def test_results_table_lists_every_row_ranked_including_losses():
    full = {"meta": {"complete": True}, "results": {"openai": {"cold": {"by_profile": {
        "rag": {"token_saving_pct": 0.0, "token_saving_held_pct": 0.0, "cost_saving_pct": 0.0,
                "b_calls": 30, "facts_checked": 5, "facts_regressed": 0}}}}}}
    rows = render_results.scenario_rows(_traj_report(), full)
    assert [r["held"] for r in rows] == [55.0, 41.5, 0.0, -3.0]
    assert not any(r["instrument"] for r in rows)
    md = render_results.render(_traj_report(), full, "abc1234", "2026-12-01")
    assert "opt-in: budget-compaction" in md and "**-3.0%**" in md and "unreported" in md
    assert "2 of them saved nothing or cost more" in md
    assert "does not show that the task" in md            # the next-step limit is stated
    assert "Ops and incident agents" in md                # what was not measured is named


def _full_with_cache_burst(complete=True):
    bucket = {"token_saving_pct": 90.0, "token_saving_held_pct": 90.0, "cost_saving_pct": 90.0,
              "b_calls": 500, "facts_checked": 50, "facts_regressed": 0}
    return {"meta": {"complete": complete, "held_rule": run_ab.HELD_RULE},
            "results": {"openai": {"cache": {"total": bucket, "by_profile": {}}}}}


def test_the_repeated_question_instrument_is_listed_but_not_ranked():
    md = render_results.render(_traj_report(), _full_with_cache_burst(), "abc", "2026-12-01")
    table = md[md.index("| # | Scenario"):md.index("Not ranked:")]
    assert "Repeated questions" not in table and "| 1 | " in table
    assert "Not ranked: " in md and "an instrument, not a mix of traffic" in md and "raw 90.0%" in md
    assert "Budget-driven history compaction (G26" in md            # said, not silently absent


@pytest.mark.parametrize("breakage", ["incomplete", "unstable", "errored", "full_incomplete"])
def test_incomplete_or_unstable_results_are_not_publishable(tmp_path, monkeypatch, breakage):
    traj, full = _traj_report(), _full_with_cache_burst(complete=breakage != "full_incomplete")
    assert render_results.unpublishable(traj, _full_with_cache_burst()) == []
    if breakage == "incomplete":
        traj["scenarios"][0]["complete"] = False
    elif breakage == "unstable":
        traj["scenarios"][0]["stable"] = False
    elif breakage == "errored":
        traj["meta"]["errored"] = [{"label": "x"}]
    tj, fj, out = tmp_path / "t.json", tmp_path / "f.json", tmp_path / "RESULTS.md"
    tj.write_text(json.dumps(traj)); fj.write_text(json.dumps(full))
    argv = ["render_results.py", "--trajectories", str(tj), "--full", str(fj),
            "--commit", "abc", "--date", "2026-12-01", "--out", str(out)]
    monkeypatch.setattr(sys, "argv", argv)
    assert render_results.main() == 2 and not out.exists()
    monkeypatch.setattr(sys, "argv", argv + ["--draft"])
    assert render_results.main() == 0 and "DRAFT, NOT FOR PUBLICATION" in out.read_text(encoding="utf-8")


def test_the_live_tool_loop_is_not_ranked_because_it_compares_tool_names_only():
    full = _full_with_cache_burst()
    full["results"]["openai"]["agentic"] = {"total": dict(
        full["results"]["openai"]["cache"]["total"], token_saving_pct=15.0), "by_profile": {}}
    md = render_results.render(_traj_report(), full, "abc", "2026-12-01")
    assert "tool names only" in md and "Live tool loop" not in md[md.index("| # | Scenario"):md.index("Not ranked:")]


def test_an_older_results_file_is_never_shown_as_quality_held():
    full = _full_with_cache_burst()
    del full["meta"]["held_rule"]
    assert any("older held rule" in w for w in render_results.unpublishable(None, full))
    full["results"] = {"openai": {"cold": {"by_profile": {"rag": {
        "token_saving_pct": 40.0, "cost_saving_pct": 1.0, "b_calls": 3,
        "facts_checked": 3, "facts_regressed": 0}}}}}
    row = render_results.scenario_rows(None, full)[0]
    assert row["raw"] == 40.0 and row["held"] is None          # unreported, not the raw figure


def test_a_fact_both_arms_miss_holds_no_saving():
    item = {"expected_facts": ["berlin"]}
    both_wrong = run_ab.relative_facts_gate(item, "Paris.", "Madrid.")
    assert both_wrong["passed"] and not both_wrong["verified"]
    rec = _pair(None, None, graded=True)
    rec["facts"] = both_wrong
    assert run_ab.aggregate([rec])["openai"]["cold"]["total"]["token_saving_held_pct"] == 0.0
    assert run_ab.relative_facts_gate(item, "Berlin.", "Berlin, yes.")["verified"]


def test_technique_table_names_groups_that_could_not_fire():
    rows = render_results.technique_rows(_traj_report())
    by = {r["group"]: r for r in rows}
    assert by["G10"]["best"] == 90.0 and by["G10"]["default"]
    assert "cannot fire" in by["G14"]["note"]
    assert by["G19"]["where"] == "recorded no step on any session"
