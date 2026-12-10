"""Unit tests for the LLMLingua-2 sidecar's digit-preservation contract (G01 5e).

The sidecar must pass `force_reserve_digit` (and date/id separators in
`force_tokens`) into `compress_prompt`, so a value like an incident date
`2023-10-18` is not silently corrupted by the compressor. The model itself is
mocked — these tests assert the wiring, not LLMLingua's behaviour.
"""
import asyncio
import importlib.util
import os
import sys

import pytest

# The sidecar app imports fastapi/pydantic/uvicorn; skip cleanly if absent.
pytest.importorskip("fastapi")
pytest.importorskip("pydantic")
pytest.importorskip("uvicorn")

_SIDECAR_APP = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "src", "llmlingua-sidecar", "app.py")
)


def _load_sidecar():
    # Load by file path under a unique module name so it can't collide with the
    # proxy's own `app` module.
    spec = importlib.util.spec_from_file_location("llmlingua_sidecar_app", _SIDECAR_APP)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _RecordingCompressor:
    def __init__(self):
        self.calls = []

    def compress_prompt(self, text, rate, force_tokens, force_reserve_digit):
        self.calls.append({
            "rate": rate,
            "force_tokens": force_tokens,
            "force_reserve_digit": force_reserve_digit,
        })
        # Echo a "compressed" string that keeps the date intact.
        return {"compressed_prompt": "Incident 2023-10-18 logs reviewed"}


def test_compress_passes_force_reserve_digit_on_by_default(monkeypatch):
    sidecar = _load_sidecar()
    rec = _RecordingCompressor()
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: rec)

    req = sidecar.CompressRequest(
        text="Investigate the incident that occurred on 2023-10-18 across all systems.",
        ratio=0.5,
    )
    resp = asyncio.run(sidecar.compress(req))

    assert rec.calls[0]["force_reserve_digit"] is True          # default on
    assert "-" in rec.calls[0]["force_tokens"]                  # date separators preserved
    assert "2023-10-18" in resp.compressed


def test_compress_respects_explicit_force_reserve_digit_false(monkeypatch):
    sidecar = _load_sidecar()
    rec = _RecordingCompressor()
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: rec)

    req = sidecar.CompressRequest(text="x" * 100, ratio=0.5, force_reserve_digit=False)
    asyncio.run(sidecar.compress(req))

    assert rec.calls[0]["force_reserve_digit"] is False


def test_compress_allows_custom_force_tokens(monkeypatch):
    sidecar = _load_sidecar()
    rec = _RecordingCompressor()
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: rec)

    req = sidecar.CompressRequest(text="y" * 100, ratio=0.5, force_tokens=["\n", "%"])
    asyncio.run(sidecar.compress(req))

    assert rec.calls[0]["force_tokens"] == ["\n", "%"]


# ─── Request bounds ───────────────────────────────────────────────────────────
# One CPU instance serves every caller, so an oversized or malformed request is refused
# before the model runs; the proxy then skips compression for that message.

def _refusal(sidecar, req):
    with pytest.raises(sidecar.HTTPException) as exc:
        asyncio.run(sidecar.compress(req))
    return exc.value.status_code


def test_an_oversized_text_is_refused_before_the_model_runs(monkeypatch):
    sidecar = _load_sidecar()
    rec = _RecordingCompressor()
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: rec)
    too_long = sidecar.CompressRequest(text="z" * (sidecar._MAX_TEXT_CHARS + 1), ratio=0.5)
    assert _refusal(sidecar, too_long) == 413 and rec.calls == []
    asyncio.run(sidecar.compress(
        sidecar.CompressRequest(text="z" * sidecar._MAX_TEXT_CHARS, ratio=0.5)))
    assert len(rec.calls) == 1                      # the limit itself is allowed


@pytest.mark.parametrize("ratio", [0, -0.5, 1.01])
def test_a_ratio_outside_0_to_1_is_refused(monkeypatch, ratio):
    sidecar = _load_sidecar()
    rec = _RecordingCompressor()
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: rec)
    assert _refusal(sidecar, sidecar.CompressRequest(text="y" * 100, ratio=ratio)) == 422
    assert rec.calls == []


def test_a_ratio_of_1_is_allowed(monkeypatch):
    sidecar = _load_sidecar()
    rec = _RecordingCompressor()
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: rec)
    asyncio.run(sidecar.compress(sidecar.CompressRequest(text="y" * 100, ratio=1.0)))
    assert rec.calls[0]["rate"] == 1.0


def test_too_many_force_tokens_are_refused(monkeypatch):
    sidecar = _load_sidecar()
    rec = _RecordingCompressor()
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: rec)
    many = [str(i) for i in range(sidecar._MAX_FORCE_TOKENS + 1)]
    too_many = sidecar.CompressRequest(text="y" * 100, ratio=0.5, force_tokens=many)
    assert _refusal(sidecar, too_many) == 422 and rec.calls == []
    asyncio.run(sidecar.compress(
        sidecar.CompressRequest(text="y" * 100, ratio=0.5, force_tokens=many[:-1])))
    assert len(rec.calls) == 1


# ── The model never runs on the event loop ────────────────────────────────────
# One worker serves every caller: inference (seconds on a long prompt) and the first
# request's model load (tens of seconds) ran inside the async handler, so /health and every
# other tenant's request queued behind it until the proxy gave up.

def _on_the_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False


class _ThreadNoting(_RecordingCompressor):
    def compress_prompt(self, text, rate, force_tokens, force_reserve_digit):
        self.on_loop = _on_the_loop()
        return super().compress_prompt(text, rate, force_tokens, force_reserve_digit)


def test_inference_runs_off_the_event_loop(monkeypatch):
    sidecar = _load_sidecar()
    rec = _ThreadNoting()
    loaded_on_loop = []
    monkeypatch.setattr(sidecar, "_get_compressor", lambda: loaded_on_loop.append(_on_the_loop()) or rec)
    asyncio.run(sidecar.compress(sidecar.CompressRequest(text="y" * 100, ratio=0.5)))
    assert rec.on_loop is False and loaded_on_loop == [False]


def test_health_answers_while_a_compression_runs(monkeypatch):
    import threading
    sidecar = _load_sidecar()
    started, release = threading.Event(), threading.Event()

    class _Slow:
        def compress_prompt(self, text, **_kw):
            started.set()
            release.wait(5)
            return {"compressed_prompt": "done"}

    monkeypatch.setattr(sidecar, "_get_compressor", lambda: _Slow())

    async def scenario():
        work = asyncio.create_task(sidecar.compress(sidecar.CompressRequest(text="y" * 100)))
        assert await asyncio.to_thread(started.wait, 5)
        health = await asyncio.wait_for(sidecar.health(), 1)
        still_running = not work.done()
        release.set()
        return health, still_running, await work

    health, still_running, result = asyncio.run(scenario())
    assert health == {"status": "ok"} and still_running and result.compressed == "done"


def test_the_model_loads_once_before_serving_off_the_loop(monkeypatch):
    import sys
    import threading
    import time
    import types
    built = []

    class _PromptCompressor:
        def __init__(self, **_kw):
            built.append(_on_the_loop())
            self.model = types.SimpleNamespace(forward=None)
            time.sleep(0.05)

    monkeypatch.setitem(sys.modules, "llmlingua", types.SimpleNamespace(PromptCompressor=_PromptCompressor))
    sidecar = _load_sidecar()

    async def start():
        async with sidecar.app.router.lifespan_context(sidecar.app):
            pass

    asyncio.run(start())
    assert built == [False]
    # Requests racing the first load still build it once.
    sidecar._compressor = None
    built.clear()
    threads = [threading.Thread(target=sidecar._get_compressor) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(built) == 1


def test_a_model_that_fails_to_load_at_start_does_not_stop_the_service(monkeypatch):
    sidecar = _load_sidecar()

    def _broken():
        raise RuntimeError("no model")

    monkeypatch.setattr(sidecar, "_get_compressor", _broken)

    async def start():
        async with sidecar.app.router.lifespan_context(sidecar.app):
            return await sidecar.health()

    assert asyncio.run(start()) == {"status": "ok"}


# --- #238: the compressor's spaces inside figures and contractions are undone --------------------

_ORIGINAL = ("The liability is capped at $612,400 and the fee is 3.5% of $54,670. "
             "Notice of 45 days' written notice is due by 2026-12-06 at 12:30.")


@pytest.mark.parametrize("spaced, expected", [
    ("capped at $ 612, 400 and", "capped at $612,400 and"),
    ("fee is 3. 5 % of $ 54, 670", "fee is 3.5% of $54,670"),
    ("45 days ' written notice", "45 days' written notice"),
    ("due by 2026 - 12 - 06 at 12 : 30", "due by 2026-12-06 at 12:30"),
])
def test_split_amounts_dates_and_contractions_are_put_back(spaced, expected):
    sidecar = _load_sidecar()
    assert sidecar._rejoin_split_tokens(_ORIGINAL, spaced) == expected


@pytest.mark.parametrize("original, compressed", [
    # a word dropped between two numbers must not turn "4, 5" into the "4,5" the text also has
    ("Scores 4,5 then 4 and 5", "Scores 4,5 4, 5"),
    ("See section 3.2. Chapter 3. Then 2 cases", "section 3.2. Chapter 3. 2 cases"),
    ("Use v1.2 here. Steps: 1. Install 2. Run", "v1.2. Steps: 1. 2. Run"),
    ("Range 1-2 days." + chr(10) + "Total 1" + chr(10) + "- 2 apples", "Range 1-2 days. Total 1 - 2 apples"),
    # a list the original writes with spaces, and a number it never wrote joined
    ("Pick 5, 10 or 15. Totals: 510 units.", "Pick 5, 10 or 15 . 7, 8"),
    ("Totals: 510 units.", "Totals: 5 10"),
    # quotes that are not possessives
    ("James' book. Ask James 'Jim' Smith", "James' book. James ' Jim ' Smith"),
])
def test_nothing_is_joined_that_the_original_did_not_write_there(original, compressed):
    sidecar = _load_sidecar()
    assert sidecar._rejoin_split_tokens(original, compressed) == compressed


@pytest.mark.parametrize("original, compressed, expected", [
    ("Paid $1,200, 15 days late", "Paid $ 1, 200, 15 days late", "Paid $1,200, 15 days late"),
    ("Ratio 3:1. In 2024 we grew", "Ratio 3 : 1. 2024 grew", "Ratio 3:1. 2024 grew"),
    ("it don't work", "it don ' t work", "it don't work"),
])
def test_a_figure_next_to_another_number_is_still_put_back(original, compressed, expected):
    sidecar = _load_sidecar()
    assert sidecar._rejoin_split_tokens(original, compressed) == expected


@pytest.mark.parametrize("text", ["a" * 200_000, "1 " * 100_000, "1,2 " * 50_000, "x'y " * 50_000])
def test_a_text_at_the_size_limit_is_handled_in_linear_time(text):
    import time
    sidecar = _load_sidecar()
    started = time.perf_counter()
    sidecar._rejoin_split_tokens(text, text)
    assert time.perf_counter() - started < 5


def test_a_text_without_figures_is_returned_unchanged():
    sidecar = _load_sidecar()
    text = "no figures here ' at all"
    assert sidecar._rejoin_split_tokens("plain words only", text) == text


def test_compress_returns_the_rejoined_text(monkeypatch):
    sidecar = _load_sidecar()

    class _Spaced:
        def compress_prompt(self, text, rate, force_tokens, force_reserve_digit):
            return {"compressed_prompt": "capped at $ 612, 400"}

    monkeypatch.setattr(sidecar, "_get_compressor", lambda: _Spaced())
    out = sidecar._compress(sidecar.CompressRequest(text="liability capped at $612,400 total " * 3, ratio=0.5))
    assert out.compressed == "capped at $612,400"


# ─── Padding ─────────────────────────────────────────────────────────────────

def test_the_model_runs_on_the_real_length_and_answers_at_the_padded_one():
    """LLMLingua-2 pads every chunk to 512 tokens; the model need not read the padding."""
    torch = pytest.importorskip("torch")
    sidecar = _load_sidecar()
    seen = []

    class _Out:
        def __init__(self, logits):
            self.logits = logits

    class _Model(torch.nn.Module):
        def forward(self, input_ids=None, attention_mask=None):
            seen.append(tuple(input_ids.shape))
            return _Out(input_ids.unsqueeze(-1).repeat(1, 1, 2).float())

    model = _Model()
    sidecar._skip_padding(model)
    ids = torch.tensor([[5, 6, 7, 0, 0, 0], [8, 9, 0, 0, 0, 0]])
    mask = ids != 0
    out = model(input_ids=ids, attention_mask=mask)
    assert seen == [(2, 3)]                                   # longest real row
    assert out.logits.shape == (2, 6, 2)
    assert torch.equal(out.logits[:, :, 0][mask], ids[mask].float())


def test_a_masked_token_inside_a_text_does_not_cut_off_what_follows():
    torch = pytest.importorskip("torch")
    sidecar = _load_sidecar()
    seen = []

    class _Model(torch.nn.Module):
        def forward(self, input_ids=None, attention_mask=None):
            seen.append(input_ids.shape[1])
            return type("Out", (), {"logits": input_ids.unsqueeze(-1).repeat(1, 1, 2).float()})()

    model = _Model()
    sidecar._skip_padding(model)
    ids = torch.tensor([[5, 0, 7, 8, 0, 0]])
    model(input_ids=ids, attention_mask=ids != 0)
    assert seen == [4]


def test_the_loaded_model_is_wrapped(monkeypatch):
    sidecar = _load_sidecar()
    wrapped = []

    class _Compressor:
        model = object()

        def __init__(self, **kwargs):
            pass

    fake = type(sys)("llmlingua")
    fake.PromptCompressor = _Compressor
    monkeypatch.setitem(sys.modules, "llmlingua", fake)
    monkeypatch.setattr(sidecar, "_skip_padding", wrapped.append)
    sidecar._get_compressor()
    assert wrapped == [_Compressor.model]


# ─── A call that cannot start in time is refused (backlog #250) ──────────────
# The proxy gives up after 10 s. Work started behind a long queue was finished for a caller
# that had gone, so under load much of what was computed was never used.

def _request(sidecar, n):
    text = "The operations team reviewed the deployment logs of this release. " * 3 + str(n)
    return sidecar.CompressRequest(text=text)


def test_a_call_that_cannot_start_in_time_is_refused_without_being_computed(monkeypatch):
    import threading
    monkeypatch.setenv("LLMLINGUA_CONCURRENCY", "1")
    sidecar = _load_sidecar()
    release, computed = threading.Event(), []

    class _Slow:
        def compress_prompt(self, text, **_kw):
            computed.append(text)
            release.wait(5)
            return {"compressed_prompt": "done"}

    monkeypatch.setattr(sidecar, "_get_compressor", lambda: _Slow())
    monkeypatch.setattr(sidecar, "_MAX_WAIT_S", 0.1)

    async def scenario():
        first = asyncio.create_task(sidecar.compress(_request(sidecar, 0)))
        await asyncio.sleep(0.05)
        with pytest.raises(sidecar.HTTPException) as refused:
            await sidecar.compress(_request(sidecar, 1))
        release.set()
        results = [await first, await sidecar.compress(_request(sidecar, 2))]
        return refused.value.status_code, results

    status, results = asyncio.run(scenario())
    assert status == 503
    assert [r.compressed for r in results] == ["done"] * 2
    assert [t[-1] for t in computed] == ["0", "2"]


def test_many_short_calls_all_wait_their_turn(monkeypatch):
    monkeypatch.setenv("LLMLINGUA_CONCURRENCY", "1")
    sidecar = _load_sidecar()

    class _Quick:
        def compress_prompt(self, text, **_kw):
            return {"compressed_prompt": "done"}

    monkeypatch.setattr(sidecar, "_get_compressor", lambda: _Quick())

    async def scenario():
        return await asyncio.gather(*[sidecar.compress(_request(sidecar, n)) for n in range(20)])

    assert [r.compressed for r in asyncio.run(scenario())] == ["done"] * 20


def test_a_failed_compression_gives_its_slot_back(monkeypatch):
    monkeypatch.setenv("LLMLINGUA_CONCURRENCY", "1")
    sidecar = _load_sidecar()

    class _Broken:
        def compress_prompt(self, text, **_kw):
            raise RuntimeError("model")

    monkeypatch.setattr(sidecar, "_get_compressor", lambda: _Broken())
    monkeypatch.setattr(sidecar, "_MAX_WAIT_S", 0.1)

    async def scenario():
        codes = []
        for n in range(3):
            with pytest.raises(sidecar.HTTPException) as err:
                await sidecar.compress(_request(sidecar, n))
            codes.append(err.value.status_code)
        return codes

    assert asyncio.run(scenario()) == [500] * 3


@pytest.mark.parametrize("env, expected", [(None, 6.0), ("2.5", 2.5), ("0", 0.1)])
def test_the_waiting_limit_is_read_from_the_environment(monkeypatch, env, expected):
    monkeypatch.delenv("LLMLINGUA_MAX_WAIT_SECONDS", raising=False)
    if env is not None:
        monkeypatch.setenv("LLMLINGUA_MAX_WAIT_SECONDS", env)
    assert _load_sidecar()._MAX_WAIT_S == expected


# --- #252: a contraction after another apostrophe on the line, and the left curly quote ---------

@pytest.mark.parametrize("original, spaced, expected", [
    ("The users' don't policy applies.", "The users' don ' t policy applies.",
     "The users' don't policy applies."),
    ("James' can’t rule holds.", "James' can ’ t rule holds.", "James' can’t rule holds."),
    ("We don‘t agree.", "We don ‘ t agree.", "We don‘t agree."),
    ("Both users' and admins' don't count.", "users ' and admins ' don ' t count.",
     "users' and admins' don't count."),
    ("45 days' written notice", "45 days ' written notice", "45 days' written notice"),
])
def test_a_contraction_after_another_apostrophe_or_with_a_left_quote_is_put_back(
        original, spaced, expected):
    sidecar = _load_sidecar()
    assert sidecar._rejoin_split_tokens(original, spaced) == expected


def test_a_contraction_the_original_never_wrote_is_not_made_up():
    sidecar = _load_sidecar()
    assert sidecar._rejoin_split_tokens("The users' dont policy.", "users' don ' t policy") == \
        "users' don ' t policy"


def test_many_spaced_contractions_and_figures_are_put_back_in_linear_time():
    """A 200,000-character text full of matches: the original is not re-scanned per match."""
    import time
    sidecar = _load_sidecar()
    original = "don't 1,200 " * 17000
    compressed = "don ' t 1 , 200 " * 17000
    started = time.perf_counter()
    out = sidecar._rejoin_split_tokens(original, compressed)
    assert time.perf_counter() - started < 1.5
    assert out.startswith("don't 1,200 don't 1,200 ")
