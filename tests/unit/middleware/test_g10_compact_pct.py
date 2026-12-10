"""The history window's one customer-facing setting: how much of a conversation it may
replace with a summary (``G10_memory.compact_pct``, 0 to 100).

It is a share of the conversation's own history, by tokens, oldest first. It is not G26's
pair of percentages, which are shares of the MODEL WINDOW and act only when a prompt is
about to overflow.
"""
import copy
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "proxy")))

import pytest
import yaml

from middleware import g10_memory
from middleware.g10_memory import G10Memory
from middleware.history_utils import (
    DEFAULT_COMPACT_PCT, DEFAULT_WINDOW_SUMMARY_INPUT_TOKENS, clamp_compact_pct,
    plan_history_compaction)

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
TEXT = "We agreed the launch moves to the ninth and the budget stays as it was. "


def _chat(turns: int, system: bool = True):
    msgs = [{"role": "system", "content": "policy"}] if system else []
    for i in range(turns):
        msgs.append({"role": "user" if i % 2 == 0 else "assistant",
                     "content": f"turn {i:02d}: " + TEXT * 4})
    return msgs


def _tool_chat():
    """user, then eight assistant-call/tool-result pairs, then a closing user turn."""
    msgs = [{"role": "user", "content": "start: " + TEXT * 4}]
    for i in range(8):
        msgs.append({"role": "assistant", "content": TEXT, "tool_calls": [
            {"id": f"c{i}", "type": "function", "function": {"name": "f", "arguments": "{}"}}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": TEXT * 6})
    msgs.append({"role": "user", "content": "and now?"})
    return msgs


class TestPlan:
    def test_zero_replaces_nothing(self):
        assert plan_history_compaction(_chat(60), 6, 0, "gpt-4o")[1] == 0

    def test_hundred_replaces_everything_older_than_the_protected_exchanges(self):
        idx, cut = plan_history_compaction(_chat(60), 6, 100, "gpt-4o")
        assert cut == 48 and idx[0] == 1 and len(idx) == 60        # system message is not a turn

    @pytest.mark.parametrize("pct", [10, 25, 50, 75, 90])
    def test_a_share_replaces_no_more_than_that_share_of_the_tokens(self, pct):
        from savings.calculator import count_messages_tokens
        msgs = _chat(60)
        idx, cut = plan_history_compaction(msgs, 6, pct, "gpt-4o")
        turns = [msgs[i] for i in idx]
        replaced = sum(count_messages_tokens([t], "gpt-4o") for t in turns[:cut])
        total = sum(count_messages_tokens([t], "gpt-4o") for t in turns)
        assert 0 < replaced <= total * pct / 100
        assert cut <= 48                                           # never into the protected tail

    def test_more_share_never_replaces_less(self):
        cuts = [plan_history_compaction(_chat(60), 6, p, "gpt-4o")[1] for p in range(0, 101, 5)]
        assert cuts == sorted(cuts) and cuts[0] == 0 and cuts[-1] == 48

    def test_the_protected_exchanges_survive_any_share(self):
        for pct in (1, 50, 99, 100):
            idx, cut = plan_history_compaction(_chat(14), 6, pct, "gpt-4o")
            assert cut <= 2                                        # 14 turns, 12 protected

    def test_a_short_conversation_is_never_touched(self):
        assert plan_history_compaction(_chat(12), 6, 100, "gpt-4o")[1] == 0

    @pytest.mark.parametrize("pct", range(5, 101, 5))
    def test_a_tool_result_always_keeps_the_turn_that_asked_for_it(self, pct):
        msgs = _tool_chat()
        idx, cut = plan_history_compaction(msgs, 2, pct, "gpt-4o")
        kept = [msgs[i] for i in idx[cut:]]
        assert kept[0]["role"] != "tool"
        declared = set()
        for m in kept:
            declared |= {tc["id"] for tc in m.get("tool_calls") or []}
            if m["role"] == "tool":
                assert m["tool_call_id"] in declared

    @pytest.mark.parametrize("bad", [None, "", "lots", [], -5, float("inf"), float("nan")])
    def test_an_unreadable_setting_never_turns_compaction_on(self, bad):
        assert clamp_compact_pct(bad) == 0

    def test_values_are_clamped_to_the_range(self):
        assert clamp_compact_pct(250) == 100 and clamp_compact_pct("40") == 40
        assert clamp_compact_pct(12.9) == 12


def _ctx(make_ctx, minimal_config, pct, messages=None, **g10):
    cfg = copy.deepcopy(minimal_config)
    block = {"enabled": True, "sliding_window_turns": 6, "summary_model": "gpt-4o-mini"}
    if pct is not None:
        block["compact_pct"] = pct
    block.update(g10)
    cfg["groups"]["G10_memory"] = block
    return make_ctx(messages=messages or _chat(60), config=cfg)


@pytest.fixture
def summariser(monkeypatch):
    calls = []

    async def fake(turns, model, ctx, max_turns=20, max_tokens=150, max_input_tokens=0,
                   empty_retry_max_tokens=0):
        calls.append({"turns": len(turns), "max_turns": max_turns,
                      "max_input_tokens": max_input_tokens})
        return "summary"

    monkeypatch.setattr(g10_memory, "_summarise", fake)
    return calls


class TestGroup:
    async def test_at_zero_the_history_is_sent_as_written_and_no_summary_is_paid_for(
            self, make_ctx, minimal_config, summariser):
        ctx = _ctx(make_ctx, minimal_config, 0)
        before = copy.deepcopy(ctx.messages)
        await G10Memory().process_request(ctx)
        assert ctx.messages == before and summariser == []
        assert not [s for s in ctx.savings.step_savings if s.group == "G10"]

    async def test_an_absent_setting_is_the_shipped_default(self, make_ctx, minimal_config, summariser):
        ctx = _ctx(make_ctx, minimal_config, None)
        await G10Memory().process_request(ctx)
        default_ctx = _ctx(make_ctx, minimal_config, DEFAULT_COMPACT_PCT)
        await G10Memory().process_request(default_ctx)
        assert ctx.messages == default_ctx.messages

    async def test_at_hundred_only_the_protected_exchanges_remain(
            self, make_ctx, minimal_config, summariser):
        ctx = _ctx(make_ctx, minimal_config, 100)
        await G10Memory().process_request(ctx)
        roles = [m["role"] for m in ctx.messages]
        assert roles.count("system") == 2 and len(ctx.messages) == 2 + 12
        assert ctx.messages[1]["content"].startswith("[Conversation summary — earlier turns]")
        assert ctx.messages[-1]["content"].startswith("turn 59")

    async def test_a_share_keeps_more_than_the_protected_exchanges(
            self, make_ctx, minimal_config, summariser):
        kept = {}
        for pct in (25, 50, 100):
            ctx = _ctx(make_ctx, minimal_config, pct)
            await G10Memory().process_request(ctx)
            kept[pct] = len([m for m in ctx.messages if m["role"] != "system"])
        assert kept[25] > kept[50] > kept[100] == 12

    async def test_the_summariser_is_shown_the_replaced_span_within_its_budget(
            self, make_ctx, minimal_config, summariser):
        """It used to be shown the 20 oldest turns whatever was replaced."""
        ctx = _ctx(make_ctx, minimal_config, 100, summary_max_input_tokens=3000)
        await G10Memory().process_request(ctx)
        # 48 turns are replaced; the newest of them that fit 3,000 tokens are read, in full.
        assert len(summariser) == 1 and 20 < summariser[0]["turns"] < 48
        assert summariser[0]["max_turns"] == summariser[0]["turns"]
        whole = _ctx(make_ctx, minimal_config, 100, summary_max_input_tokens=10 ** 9)
        del summariser[:]
        await G10Memory().process_request(whole)
        assert summariser[0]["turns"] == 48

    async def test_the_step_says_what_share_was_asked_for(self, make_ctx, minimal_config, summariser):
        ctx = _ctx(make_ctx, minimal_config, 50)
        await G10Memory().process_request(ctx)
        step = [s for s in ctx.savings.step_savings if s.group == "G10"][0]
        assert "50% of history" in step.description and step.tokens_after < step.tokens_before


async def test_an_unreadable_read_budget_does_not_fail_the_request(make_ctx, minimal_config, summariser):
    ctx = _ctx(make_ctx, minimal_config, 100, summary_max_input_tokens="a lot")
    await G10Memory().process_request(ctx)
    assert summariser and len(ctx.messages) == 2 + 12


def test_a_change_in_the_shape_of_the_history_is_a_new_decision(make_ctx, minimal_config):
    from middleware.history_utils import history_window_plan
    ctx = _ctx(make_ctx, minimal_config, 100)
    first = history_window_plan(ctx, 6, 100, 8000)
    ctx.messages[1] = {"role": "tool", "tool_call_id": "c", "content": "x"}   # same count
    assert history_window_plan(ctx, 6, 100, 8000)[0] != first[0]


class TestShippedConfig:
    @pytest.mark.parametrize("path", ["config/config.yaml.template",
                                      "deploy/lite/cloud/helm/tokenlean-lite/files/config.yaml.template"])
    def test_the_template_ships_the_code_default(self, path):
        block = yaml.safe_load(open(os.path.join(REPO, path), encoding="utf-8"))["groups"]["G10_memory"]
        assert block["compact_pct"] == DEFAULT_COMPACT_PCT
        assert block["summary_max_input_tokens"] == DEFAULT_WINDOW_SUMMARY_INPUT_TOKENS
        assert 0 <= block["compact_pct"] <= 100
