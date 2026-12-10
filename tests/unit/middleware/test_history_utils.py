"""Unit tests for the shared history helpers (G10 + G26).

``safe_window_split`` and ``summarise_turns`` moved out of ``g10_memory`` so G26 could
reuse them without a cross-group import. These tests pin the two properties that make
that move safe: G10's private aliases still resolve to the shared functions (so every
existing patch target keeps working), and the summariser's new span/length caps default
to G10's original values.
"""
import sys, os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "proxy")))

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from middleware.history_utils import safe_window_split, summarise_turns


class TestSafeWindowSplit:
    def test_plain_cut_when_no_tool_messages(self):
        turns = [{"role": "user"}, {"role": "assistant"}, {"role": "user"}, {"role": "assistant"}]
        assert safe_window_split(turns, 2) == 2

    def test_snaps_back_over_leading_tool_results(self):
        # A blind cut at index 2 would start the tail on a tool result whose declaring
        # assistant turn is in the summarised region → unmatched tool_call_id → provider 400.
        turns = [
            {"role": "user"},
            {"role": "assistant", "tool_calls": [{"id": "c1"}]},
            {"role": "tool", "tool_call_id": "c1"},
            {"role": "tool", "tool_call_id": "c2"},
            {"role": "assistant"},
        ]
        assert safe_window_split(turns, 3) == 1  # back to the assistant that declared them

    def test_returns_zero_when_no_clean_boundary(self):
        turns = [{"role": "tool", "tool_call_id": "c1"} for _ in range(4)]
        assert safe_window_split(turns, 2) == 0

    def test_keep_larger_than_history_keeps_everything(self):
        turns = [{"role": "user"}, {"role": "assistant"}]
        assert safe_window_split(turns, 99) == 0

    def test_negative_keep_is_clamped_not_an_indexerror(self):
        """A negative value used to push `start` past the end of the list and raise
        IndexError — which a caller's broad handler swallows, silently disabling
        compaction for good instead of failing loudly."""
        turns = [{"role": "user"}, {"role": "assistant"}, {"role": "user"}]
        assert safe_window_split(turns, -5) == 0
        assert safe_window_split([], -1) == 0


class TestG10AliasesStillResolve:
    def test_g10_private_names_are_the_shared_functions(self):
        """G10 alias-imports both helpers under their old private names, so existing call
        sites and test patch targets (`middleware.g10_memory._summarise`) keep working."""
        from middleware import g10_memory
        assert g10_memory._safe_window_split is safe_window_split
        assert g10_memory._summarise is summarise_turns


@pytest.mark.asyncio
class TestSummariseTurnsCaps:
    @staticmethod
    def _wire(monkeypatch, seen):
        fake_adapter = MagicMock()
        fake_adapter.name = "openai"
        fake_adapter.requires_api_key.return_value = True
        fake_adapter.build_call.return_value = ("gpt-4o-mini", {"api_key": "sk"})
        fake_adapter.no_reasoning_params.return_value = {}

        async def _acompletion(**kwargs):
            seen.update(kwargs)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="summary"))])

        import litellm
        monkeypatch.setattr("providers.get_adapter", lambda *a, **k: fake_adapter)
        monkeypatch.setattr("providers.get_provider_entry", lambda *a, **k: {})
        monkeypatch.setattr("auth.api_key_manager.get_llm_provider_key", lambda *a, **k: "sk")
        monkeypatch.setattr(litellm, "acompletion", _acompletion)
        return fake_adapter

    async def test_defaults_reproduce_g10_behaviour(self, make_ctx, monkeypatch):
        seen = {}
        self._wire(monkeypatch, seen)
        turns = [{"role": "user", "content": f"turn {i}"} for i in range(40)]
        assert await summarise_turns(turns, "gpt-4o-mini", make_ctx([])) == "summary"
        assert seen["max_tokens"] == 150                       # G10's original cap
        prompt = seen["messages"][0]["content"]
        assert "turn 19" in prompt and "turn 20" not in prompt  # G10's original 20-turn window

    async def test_prompt_keeps_specific_details_and_sets_no_sentence_count(self, make_ctx,
                                                                           monkeypatch):
        """#237: the notes replace the turns, so the prompt must ask for every figure, date and
        name verbatim; "3-4 compact sentences" dropped a go-live date stated once among filler."""
        from middleware.history_utils import SUMMARY_PROMPT
        seen = {}
        self._wire(monkeypatch, seen)
        turns = [{"role": "user", "content": "The go-live date is 12 July 2027. Filler."}]
        await summarise_turns(turns, "gpt-4o-mini", make_ctx([]))
        prompt = seen["messages"][0]["content"]
        assert prompt.startswith(SUMMARY_PROMPT) and "12 July 2027" in prompt
        for word in ("numbers", "amounts", "dates", "names", "exactly as written"):
            assert word in SUMMARY_PROMPT
        assert "sentences" not in SUMMARY_PROMPT
        # details first, so a summary cut at its token cap loses filler, not the figures
        assert SUMMARY_PROMPT.index("dates") < SUMMARY_PROMPT.index("everything else")

    async def test_summary_call_asks_the_provider_for_no_reasoning(self, make_ctx, monkeypatch):
        """#237: on a model that reasons by default the thinking spent the whole budget and
        the summary came back empty; the call carries the adapter's no-reasoning params,
        merged into (never replacing) what ``build_call`` returned."""
        seen = {}
        adapter = self._wire(monkeypatch, seen)
        adapter.build_call.return_value = ("m", {"api_key": "sk", "extra_body": {"a": 1}})
        adapter.no_reasoning_params.return_value = {"extra_body": {"reasoning": {"enabled": False}},
                                                    "api_key": "other"}
        await summarise_turns([{"role": "user", "content": "x"}], "m", make_ctx([]))
        assert seen["extra_body"] == {"a": 1, "reasoning": {"enabled": False}}
        assert seen["api_key"] == "sk"

    async def test_g26_can_widen_the_span_and_the_summary(self, make_ctx, monkeypatch):
        """G26's span is a whole conversation, not a sliding window — a 20-turn view would
        silently drop everything said in the MIDDLE of a long thread."""
        seen = {}
        self._wire(monkeypatch, seen)
        turns = [{"role": "user", "content": f"turn {i}"} for i in range(40)]
        await summarise_turns(turns, "gpt-4o-mini", make_ctx([]), max_turns=80, max_tokens=400)
        assert seen["max_tokens"] == 400
        assert "turn 39" in seen["messages"][0]["content"]

    async def test_empty_span_short_circuits(self, make_ctx):
        assert await summarise_turns([], "gpt-4o-mini", make_ctx([])) == ""

    async def test_oversized_span_is_trimmed_to_the_token_budget(self, make_ctx, monkeypatch):
        """A message COUNT cap cannot bound SIZE: 80 messages of a large-payload agentic
        thread can exceed the summariser model's own window, and a failed summariser means
        no compaction happens at all. The oldest turns go first."""
        seen = {}
        self._wire(monkeypatch, seen)
        turns = [{"role": "user", "content": f"turn {i} " + "x" * 4000} for i in range(20)]
        await summarise_turns(turns, "gpt-4o-mini", make_ctx([]),
                              max_turns=80, max_input_tokens=3000)
        prompt = seen["messages"][0]["content"]
        assert "turn 19" in prompt, "the newest turns must be kept"
        assert "turn 0 " not in prompt, "the oldest turns must be dropped to fit the budget"

    async def test_multimodal_parts_become_placeholders_not_base64(self, make_ctx, monkeypatch):
        """Serialising an image_url part would paste a megabyte of base64 into the
        summarisation prompt — burning the budget on data the summariser cannot read."""
        seen = {}
        self._wire(monkeypatch, seen)
        blob = "data:image/png;base64," + "A" * 5000
        turns = [{"role": "user", "content": [
            {"type": "text", "text": "describe this diagram"},
            {"type": "image_url", "image_url": {"url": blob}},
        ]}]
        await summarise_turns(turns, "gpt-4o-mini", make_ctx([]))
        prompt = seen["messages"][0]["content"]
        assert "describe this diagram" in prompt
        assert "AAAA" not in prompt
        assert "[image_url]" in prompt


@pytest.mark.asyncio
class TestEmptySummaryRetry:
    """A reasoning model counts its thinking inside max_tokens; a short summary budget can
    be spent entirely on thinking and come back empty (finish_reason "length")."""

    @staticmethod
    def _wire(monkeypatch, replies, seen):
        fake_adapter = MagicMock()
        fake_adapter.name = "openai"
        fake_adapter.requires_api_key.return_value = True
        fake_adapter.build_call.return_value = ("m", {"api_key": "sk"})

        async def _acompletion(**kwargs):
            seen.append(kwargs["max_tokens"])
            content, finish = replies[len(seen) - 1]
            return SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=content), finish_reason=finish)])

        import litellm
        monkeypatch.setattr("providers.get_adapter", lambda *a, **k: fake_adapter)
        monkeypatch.setattr("providers.get_provider_entry", lambda *a, **k: {})
        monkeypatch.setattr("auth.api_key_manager.get_llm_provider_key", lambda *a, **k: "sk")
        monkeypatch.setattr(litellm, "acompletion", _acompletion)

    async def test_empty_for_lack_of_room_is_retried_once_with_more(self, make_ctx, monkeypatch):
        seen = []
        self._wire(monkeypatch, [("", "length"), ("the summary", "stop")], seen)
        turns = [{"role": "user", "content": "a"}]
        out = await summarise_turns(turns, "m", make_ctx([]), max_tokens=400,
                                    empty_retry_max_tokens=2048)
        assert out == "the summary" and seen == [400, 2048]

    async def test_still_empty_returns_empty(self, make_ctx, monkeypatch):
        seen = []
        self._wire(monkeypatch, [("", "length"), ("", "length")], seen)
        out = await summarise_turns([{"role": "user", "content": "a"}], "m", make_ctx([]),
                                    empty_retry_max_tokens=2048)
        assert out == "" and seen == [150, 2048]

    async def test_no_retry_when_it_answered_or_stopped_for_another_reason(self, make_ctx,
                                                                         monkeypatch):
        for replies in ([("fine", "stop")], [("", "stop")]):
            seen = []
            self._wire(monkeypatch, replies + [("x", "stop")], seen)
            await summarise_turns([{"role": "user", "content": "a"}], "m", make_ctx([]),
                                  empty_retry_max_tokens=2048)
            assert seen == [150]

    async def test_zero_disables_the_retry(self, make_ctx, monkeypatch):
        seen = []
        self._wire(monkeypatch, [("", "length"), ("x", "stop")], seen)
        await summarise_turns([{"role": "user", "content": "a"}], "m", make_ctx([]),
                              empty_retry_max_tokens=0)
        assert seen == [150]


@pytest.mark.asyncio
class TestCutOffSummary:
    """#239: notes cut at the cap read like complete notes, so the facts after the cut
    vanish silently. A cut summary gets the same one retry as an empty one, and is never
    used if it is still cut."""

    _wire = staticmethod(TestEmptySummaryRetry._wire)

    async def test_cut_off_is_retried_once_with_more_room(self, make_ctx, monkeypatch):
        seen = []
        self._wire(monkeypatch, [("- budget $40,000\n- go-live", "length"),
                                 ("- budget $40,000\n- go-live 3 March", "stop")], seen)
        out = await summarise_turns([{"role": "user", "content": "a"}], "m", make_ctx([]),
                                    max_tokens=400, empty_retry_max_tokens=2048)
        assert out == "- budget $40,000\n- go-live 3 March" and seen == [400, 2048]

    async def test_still_cut_off_is_not_used(self, make_ctx, monkeypatch):
        seen = []
        self._wire(monkeypatch, [("- budget", "length"), ("- budget $40,000\n- go", "length")],
                   seen)
        out = await summarise_turns([{"role": "user", "content": "a"}], "m", make_ctx([]),
                                    empty_retry_max_tokens=2048)
        assert out == "" and seen == [150, 2048]

    async def test_cut_off_with_retry_disabled_is_not_used(self, make_ctx, monkeypatch):
        seen = []
        self._wire(monkeypatch, [("- budget", "length")], seen)
        out = await summarise_turns([{"role": "user", "content": "a"}], "m", make_ctx([]),
                                    empty_retry_max_tokens=0)
        assert out == "" and seen == [150]
