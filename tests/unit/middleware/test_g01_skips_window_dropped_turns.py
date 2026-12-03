"""G01 must not pay a sidecar call for a turn the history window is about to throw away.

G10's history window runs later in the same stage. It replaces the oldest part of the
conversation with a summary written from as much of that part as fits the summariser's
input budget, and drops the rest unread. Compressing those dropped turns cost one sidecar
call each (hundreds on a long chat, minutes per request) for text nobody then reads, and
credited G01 with tokens the window removes anyway. What is sent to the model must be
identical with and without the skip; these tests pin both halves.
"""
import copy
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "proxy")))

import pytest

from middleware import g01_compression, g10_memory
from middleware.g01_compression import G01Compression
from middleware.history_utils import window_unread_indices

FILLER = "The weather was really very pleasant today and we walked a long way along the river. "
READ_BUDGET = 600      # tokens of the replaced span the summariser is shown (about 9 turns)


def _chat(turns: int):
    msgs = [{"role": "system", "content": "You are a helpful assistant."}]
    for i in range(turns):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"turn {i:02d}: " + FILLER * 3})
    return msgs


def _cfg(minimal_config, window=6, g10=True, pct=100, budget=READ_BUDGET):
    cfg = copy.deepcopy(minimal_config)
    cfg["groups"]["G10_memory"] = {"enabled": g10, "sliding_window_turns": window,
                                   "summary_model": "gpt-4o-mini", "compact_pct": pct,
                                   "summary_max_input_tokens": budget}
    return cfg


@pytest.fixture
def sidecar(monkeypatch):
    """A compressor that drops two filler words (faithful) and records what it was sent."""
    seen = []

    async def fake(url, text, ratio, force_reserve_digit=True):
        seen.append(text)
        return text.replace(" really very", "")

    monkeypatch.setattr(g01_compression, "_call_llmlingua", fake)
    return seen


def _turn_numbers(texts):
    return sorted(int(t.split(":")[0].split()[1]) for t in texts)


class TestWindowUnreadIndices:
    def test_the_oldest_part_of_the_replaced_span_is_unread(self, make_ctx, minimal_config):
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        unread = window_unread_indices(ctx.messages, 6, 100, READ_BUDGET, ctx)
        # 60 turns, newest 12 protected, so 48 are replaced; the summariser reads the newest
        # few of those and everything older is dropped unread. Index 0 is the system message.
        assert unread and unread == set(range(1, 1 + len(unread)))
        assert 30 < len(unread) < 48

    def test_nothing_is_unread_when_nothing_is_replaced(self, make_ctx, minimal_config):
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        assert window_unread_indices(ctx.messages, 6, 0, READ_BUDGET, ctx) == set()
        short = make_ctx(messages=_chat(12), config=_cfg(minimal_config))
        assert window_unread_indices(short.messages, 6, 100, READ_BUDGET, short) == set()

    def test_the_decision_is_made_once_and_survives_rewritten_text(self, make_ctx, minimal_config):
        """G01 rewrites turns between the decision and the window; counting the rewritten
        text again would move the cut, and a turn G01 skipped could then be summarised."""
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        first = window_unread_indices(ctx.messages, 6, 50, READ_BUDGET, ctx)
        for m in ctx.messages[len(ctx.messages) // 2:]:
            m["content"] = "short"
        assert window_unread_indices(ctx.messages, 6, 50, READ_BUDGET, ctx) == first
        # A different number of turns, or a different setting, is a new decision.
        del ctx.messages[1:5]
        assert window_unread_indices(ctx.messages, 6, 50, READ_BUDGET, ctx) != first

    def test_nothing_is_unread_when_the_replaced_span_fits_the_summariser(self, make_ctx, minimal_config):
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        assert window_unread_indices(ctx.messages, 6, 100, 10 ** 9, ctx) == set()
        assert window_unread_indices(ctx.messages, 6, 100, 0, ctx) == set()     # 0 = unbounded

    def test_a_smaller_share_leaves_fewer_turns_unread(self, make_ctx, minimal_config):
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        sizes = [len(window_unread_indices(ctx.messages, 6, p, READ_BUDGET, ctx))
                 for p in (0, 25, 50, 75, 100)]
        assert sizes == sorted(sizes) and sizes[0] == 0 and sizes[1] < sizes[-1]


class TestG01SkipsWhatTheWindowDrops:
    @pytest.mark.parametrize("pct", [25, 50, 100])
    async def test_sidecar_is_not_called_for_dropped_turns(self, make_ctx, minimal_config, sidecar, pct):
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config, pct=pct))
        unread = window_unread_indices(ctx.messages, 6, pct, READ_BUDGET, ctx)
        await G01Compression().process_request(ctx)
        # Turn n sits at message index n + 1 (the system message is index 0).
        assert _turn_numbers(sidecar) == [n for n in range(1, 60, 2) if n + 1 not in unread]
        assert unread and len(sidecar) < 30
        # A dropped turn is left as written; a turn that will be sent is compressed.
        assert " really very" in ctx.messages[2]["content"]            # turn 1: oldest, unread
        assert " really very" not in ctx.messages[60]["content"]       # turn 59: sent

    @pytest.mark.parametrize("case", ["g10_off", "session", "skipped", "short", "pct_zero"])
    async def test_every_turn_is_compressed_when_nothing_will_be_dropped(
            self, make_ctx, minimal_config, sidecar, case):
        cfg = _cfg(minimal_config, g10=(case != "g10_off"), pct=0 if case == "pct_zero" else 100)
        params = {"session_id": "s1"} if case == "session" else {}
        turns = 12 if case == "short" else 60
        ctx = make_ctx(messages=_chat(turns), config=cfg, params=params)
        if case == "skipped":
            ctx.skip_groups = ["G10"]
        await G01Compression().process_request(ctx)
        assert _turn_numbers(sidecar) == list(range(1, turns, 2))

    @pytest.mark.parametrize("pct", [50, 100])
    async def test_what_is_sent_is_identical_with_and_without_the_skip(
            self, make_ctx, minimal_config, sidecar, monkeypatch, pct):
        """Same messages to the model and the same text shown to the summariser."""
        shown = []

        async def fake_summary(turns, model, ctx, max_turns=20, max_tokens=150, max_input_tokens=0,
                               empty_retry_max_tokens=0):
            shown.append([m["content"] for m in turns[:max_turns]])
            return "summary"

        monkeypatch.setattr(g10_memory, "_summarise", fake_summary)

        async def run(skip: bool):
            ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config, pct=pct))
            if not skip:
                # The window's decision is still made before G01 runs, as in the pipeline;
                # G01 is just not told about it, so it compresses every turn.
                real = g10_memory.turns_window_will_drop_unread
                monkeypatch.setattr(g10_memory, "turns_window_will_drop_unread",
                                    lambda c: real(c) and set())
            del sidecar[:]
            await G01Compression().process_request(ctx)
            calls = len(sidecar)
            await g10_memory._apply_sliding_window(ctx, 6, "gpt-4o-mini", pct, READ_BUDGET)
            return ctx.messages, calls

        with_skip, calls_with = await run(True)
        without_skip, calls_without = await run(False)
        assert with_skip == without_skip
        assert shown[0] == shown[1] and shown[0]
        assert calls_without == 30 and calls_with < 30

    async def test_a_failed_prediction_falls_back_to_compressing_everything(
            self, make_ctx, minimal_config, sidecar, monkeypatch):
        def boom(ctx):
            raise RuntimeError("no")

        monkeypatch.setattr(g10_memory, "turns_window_will_drop_unread", boom)
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        await G01Compression().process_request(ctx)
        assert len(sidecar) == 30
