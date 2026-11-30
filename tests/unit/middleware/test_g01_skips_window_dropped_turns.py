"""G01 must not pay a sidecar call for a turn the history window is about to throw away.

G10's sliding window runs later in the same stage. It keeps the newest turns, shows its
summariser the first ``WINDOW_SUMMARY_MAX_TURNS`` of the older ones, and drops the rest
unread. Compressing those dropped turns cost one sidecar call each (hundreds on a long
chat, minutes per request) for text nobody then reads, and credited G01 with tokens the
window removes anyway. What is sent to the model must be identical with and without the
skip; these tests pin both halves.
"""
import copy
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "proxy")))

import pytest

from middleware import g01_compression, g10_memory
from middleware.g01_compression import G01Compression
from middleware.history_utils import WINDOW_SUMMARY_MAX_TURNS, window_unread_indices

FILLER = "The weather was really very pleasant today and we walked a long way along the river. "


def _chat(turns: int):
    msgs = [{"role": "system", "content": "You are a helpful assistant."}]
    for i in range(turns):
        role = "user" if i % 2 == 0 else "assistant"
        msgs.append({"role": role, "content": f"turn {i}: " + FILLER * 3})
    return msgs


def _cfg(minimal_config, window=6, g10=True):
    cfg = copy.deepcopy(minimal_config)
    cfg["groups"]["G10_memory"] = {"enabled": g10, "sliding_window_turns": window,
                                   "summary_model": "gpt-4o-mini"}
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
    def test_only_the_middle_is_unread(self):
        msgs = _chat(60)                       # index 0 is the system message
        unread = window_unread_indices(msgs, 6)
        # 60 turns, newest 12 kept, the summariser reads the oldest 20: turns 20..47 unread.
        assert unread == set(range(1 + WINDOW_SUMMARY_MAX_TURNS, 1 + 48))

    def test_nothing_is_unread_when_the_window_will_not_trim(self):
        assert window_unread_indices(_chat(12), 6) == set()
        assert window_unread_indices(_chat(60), 0) == set()

    def test_nothing_is_unread_when_the_old_span_fits_the_summariser(self):
        assert window_unread_indices(_chat(30), 6) == set()     # 18 old turns, all read

    def test_cut_snaps_back_over_a_tool_exchange_like_the_window_does(self):
        msgs = [{"role": "user", "content": "q"}] * 30
        msgs = msgs + [{"role": "assistant", "content": "", "tool_calls": [{"id": "c"}]},
                       {"role": "tool", "tool_call_id": "c", "content": "r"},
                       {"role": "user", "content": "next"}]
        # keep=2 would start the tail on the tool result; the cut moves back to index 30,
        # so the assistant turn that declared the call is kept, not counted as dropped.
        assert window_unread_indices(msgs, 1) == set(range(WINDOW_SUMMARY_MAX_TURNS, 30))


class TestG01SkipsWhatTheWindowDrops:
    async def test_sidecar_is_not_called_for_dropped_turns(self, make_ctx, minimal_config, sidecar):
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        await G01Compression().process_request(ctx)
        called = _turn_numbers(sidecar)
        assert called == [n for n in range(1, 60, 2) if n < 20 or n >= 48]
        # The turns it did compress are compressed; the dropped ones are left as written.
        assert " really very" not in ctx.messages[1 + 1]["content"]
        assert " really very" in ctx.messages[1 + 31]["content"]

    @pytest.mark.parametrize("case", ["g10_off", "session", "skipped", "short"])
    async def test_every_turn_is_compressed_when_the_plain_window_will_not_run(
            self, make_ctx, minimal_config, sidecar, case):
        cfg = _cfg(minimal_config, g10=(case != "g10_off"))
        params = {"session_id": "s1"} if case == "session" else {}
        turns = 12 if case == "short" else 60
        ctx = make_ctx(messages=_chat(turns), config=cfg, params=params)
        if case == "skipped":
            ctx.skip_groups = ["G10"]
        await G01Compression().process_request(ctx)
        assert _turn_numbers(sidecar) == list(range(1, turns, 2))

    async def test_what_is_sent_is_identical_with_and_without_the_skip(
            self, make_ctx, minimal_config, sidecar, monkeypatch):
        """Same messages to the model and the same text shown to the summariser."""
        shown = []

        async def fake_summary(turns, model, ctx, **kw):
            shown.append([m["content"] for m in turns[:WINDOW_SUMMARY_MAX_TURNS]])
            return "summary"

        monkeypatch.setattr(g10_memory, "_summarise", fake_summary)

        async def run(skip: bool):
            if not skip:
                monkeypatch.setattr(g10_memory, "turns_window_will_drop_unread", lambda c: set())
            ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
            del sidecar[:]
            await G01Compression().process_request(ctx)
            calls = len(sidecar)
            await g10_memory._apply_sliding_window(ctx, 6, "gpt-4o-mini")
            return ctx.messages, calls

        with_skip, calls_with = await run(True)
        without_skip, calls_without = await run(False)
        assert with_skip == without_skip
        assert shown[0] == shown[1]
        assert calls_without == 30 and calls_with == 16      # 14 sidecar calls saved

    async def test_a_failed_prediction_falls_back_to_compressing_everything(
            self, make_ctx, minimal_config, sidecar, monkeypatch):
        def boom(ctx):
            raise RuntimeError("no")

        monkeypatch.setattr(g10_memory, "turns_window_will_drop_unread", boom)
        ctx = make_ctx(messages=_chat(60), config=_cfg(minimal_config))
        await G01Compression().process_request(ctx)
        assert len(sidecar) == 30
