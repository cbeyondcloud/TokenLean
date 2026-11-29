"""`X-Preserve-Content: true` keeps a caller's messages verbatim through the content compressors.

Found 2026-11-27 building the delegate plugin (backlog #180): G19's text strategy splits on
sentence ends and re-joins with one space, so a line-numbered file corpus sent to a worker
model lost its line structure (271 lines of main.py merged into their neighbours) and lost
repeated sentences outright. The header is the caller's opt-out; absent, nothing changes.
"""
import pytest

from middleware.g01_compression import G01Compression
from middleware.g05_cache import _ANSWER_NEUTRAL_PARAMS, _ANSWER_PARAMS
from middleware.g19_headroom import G19Headroom
from protocols.base import header_params

# Each line repeats a sentence on itself, which G19's text strategy still removes (#186 made
# it keep line breaks and stop removing sentences repeated across lines), so the header has
# something to keep.
_CORPUS = "\n".join(
    f"{i}: # Step {i % 3}. Then the value is set. Then the value is set." for i in range(1, 80)
)
_G19 = {"groups": {"G19_headroom": {
    "enabled": True, "request_side_enabled": True, "min_length_to_compress": 50,
    "compression_strategies": {"text": {"dedupe_sentences": True, "max_sentence_len": 0}},
}}}


@pytest.mark.parametrize("value,expected", [
    ("true", True), ("TRUE", True), ("1", True), ("yes", True), (True, True),
    ("false", False), ("", False), ("0", False), (None, False),
])
def test_the_flag_is_read_from_the_param(make_ctx, value, expected):
    params = {} if value is None else {"x_preserve_content": value}
    assert make_ctx(params=params).content_preserved is expected


def test_the_header_becomes_the_param():
    assert header_params({"X-Preserve-Content": "true"}) == {"x_preserve_content": "true"}


def test_the_cache_classifies_it_as_answer_neutral_like_its_opt_in_twin():
    # Compression preserves the answer by design (x_compress_user is neutral for the same
    # reason), so opting out of it does not need its own cache entries.
    assert "x_preserve_content" in _ANSWER_NEUTRAL_PARAMS
    assert "x_preserve_content" not in _ANSWER_PARAMS


@pytest.mark.asyncio
async def test_g19_rewrites_the_corpus_without_the_header(make_ctx):
    ctx = make_ctx([{"role": "user", "content": _CORPUS}], config=_G19)
    ctx = await G19Headroom().process_request(ctx)
    assert ctx.messages[0]["content"] != _CORPUS  # G19 still rewrites it without the header
    assert ctx.messages[0]["content"].count("\n") == _CORPUS.count("\n")  # #186: lines kept


@pytest.mark.asyncio
async def test_g19_leaves_the_corpus_verbatim_with_the_header(make_ctx):
    ctx = make_ctx([{"role": "user", "content": _CORPUS}], params={"x_preserve_content": "true"},
                   config=_G19)
    ctx = await G19Headroom().process_request(ctx)
    assert ctx.messages[0]["content"] == _CORPUS
    assert not [s for s in ctx.savings.step_savings if getattr(s, "group", None) == "G19"]


@pytest.mark.asyncio
async def test_g01_leaves_the_messages_verbatim_with_the_header(make_ctx, monkeypatch):
    def boom(*a, **k):  # the sidecar must not even be called
        raise AssertionError("G01 compressed a preserved request")

    monkeypatch.setattr("httpx.AsyncClient.post", boom)
    cfg = {"groups": {"G1_compression": {"enabled": True, "compress_user_messages": True,
                                         "min_tokens_to_compress": 1, "min_chars_to_compress": 1}}}
    msgs = [{"role": "user", "content": _CORPUS}]
    ctx = make_ctx([dict(m) for m in msgs], params={"x_preserve_content": "true"}, config=cfg)
    ctx = await G01Compression().process_request(ctx)
    assert ctx.messages == msgs
