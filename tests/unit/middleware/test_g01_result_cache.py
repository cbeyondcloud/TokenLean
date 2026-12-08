"""G01's compression result cache and the oldest-N limit.

A chat resends its history every turn, and compression is one sidecar call per message. These
tests pin the two things that make remembering the results safe: the messages sent to the
model are the same with the cache on, off or broken, and nothing is remembered that should
not be (a failed call, text after PII was found and left in, a system message).
"""
import asyncio

import pytest

from middleware import RequestContext, compression_cache, g01_compression
from middleware.g01_compression import G01Compression

_URL = "http://llmlingua.test/compress"


def _message(n: int) -> str:
    return " ".join(
        f"In order to finish step {n}.{i}, the team basically reviewed the deployment "
        "logs and then wrote down each of the differences it had found." for i in range(6))


class _Redis:
    """The three calls the cache makes, with the expiry each key was given."""

    def __init__(self, broken=()):
        self.store, self.ttls, self.calls = {}, {}, []
        self.broken = set(broken)

    async def _do(self, name):
        self.calls.append(name)
        if name in self.broken:
            raise ConnectionError("redis down")

    async def get(self, key):
        await self._do("get")
        return self.store.get(key)

    async def set(self, key, value, ex=None):
        await self._do("set")
        self.store[key], self.ttls[key] = value, ex
        return True

    async def expire(self, key, ttl):
        await self._do("expire")
        self.ttls[key] = ttl
        return True


class _Sidecar:
    """Stands in for `_call_llmlingua`. By default drops filler, which is faithful."""

    def __init__(self, behave=None):
        self.texts, self.rates = [], []
        self.behave = behave or (lambda text: text.replace(" basically", ""))

    async def __call__(self, url, text, ratio, force_reserve_digit=True):
        self.texts.append(text)
        self.rates.append(ratio)
        return self.behave(text)


@pytest.fixture
def redis(monkeypatch):
    fake = _Redis()
    monkeypatch.setattr(compression_cache, "_redis", lambda: fake)
    return fake


def _install(monkeypatch, sidecar):
    monkeypatch.setattr(g01_compression, "_call_llmlingua", sidecar)
    return sidecar


def _ctx(messages, params=None, prefix="t:acme:", **g01):
    cfg = {"enabled": True, "min_tokens_to_compress": 10, "sidecar_url": _URL,
           "selective_context_enabled": False, **g01}
    ctx = RequestContext.create(
        request_id="r1", user_id="u@x.test", messages=[dict(m) for m in messages],
        model="gpt-4o-mini", params=dict(params or {}),
        config={"proxy": {"default_model": "gpt-4o-mini"},
                "groups": {"G1_compression": cfg}})
    ctx.redis_prefix = prefix
    return ctx


def _chat(turns: int, question: str = "What next?"):
    messages = [{"role": "system", "content": "You are an operations assistant."}]
    for n in range(turns):
        messages += [{"role": "user", "content": f"Question {n}"},
                     {"role": "assistant", "content": _message(n)}]
    return messages + [{"role": "user", "content": question}]


async def _run(ctx):
    return await G01Compression().process_request(ctx)


def _steps(ctx):
    return [(s.group, s.tokens_before, s.tokens_after) for s in ctx.savings.step_savings]


@pytest.mark.asyncio
async def test_a_repeat_request_calls_the_sidecar_for_nothing_and_sends_the_same(
        monkeypatch, redis):
    sidecar = _install(monkeypatch, _Sidecar())
    first = await _run(_ctx(_chat(3)))
    assert len(sidecar.texts) == 3
    second = await _run(_ctx(_chat(3)))
    assert len(sidecar.texts) == 3, "every message was already known"
    assert second.messages == first.messages
    assert first.messages != _chat(3), "compression actually happened"
    assert _steps(second) == _steps(first), "a hit is credited exactly like a miss"


@pytest.mark.asyncio
async def test_a_new_turn_sends_only_the_new_message_to_the_sidecar(monkeypatch, redis):
    sidecar = _install(monkeypatch, _Sidecar())
    await _run(_ctx(_chat(3)))
    del sidecar.texts[:]
    await _run(_ctx(_chat(4)))
    assert sidecar.texts == [_message(3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("behave", [
    lambda text: text.replace(" basically", ""),          # used
    lambda text: text,                                    # nothing removed
    lambda text: text.replace("step", "stage")[:-40],     # shorter, still faithful or not
    lambda text: None,                                    # sidecar down
    lambda text: "",                                      # an empty answer
], ids=["used", "no-gain", "cut", "down", "empty"])
@pytest.mark.parametrize("fallback", [False, True])
async def test_the_messages_sent_are_the_same_with_the_cache_on_off_or_broken(
        monkeypatch, behave, fallback):
    sent = []
    for fake, cache_on in ((_Redis(), True), (_Redis(), False),
                           (_Redis(broken={"get"}), True),
                           (_Redis(broken={"set", "expire"}), True)):
        monkeypatch.setattr(compression_cache, "_redis", lambda fake=fake: fake)
        _install(monkeypatch, _Sidecar(behave))
        for _turn in range(2):      # the second pass reads whatever the first stored
            ctx = await _run(_ctx(_chat(2), result_cache={"enabled": cache_on},
                                  deterministic_fallback=fallback))
            sent.append((ctx.messages, _steps(ctx)))
    assert all(item == sent[0] for item in sent)


@pytest.mark.asyncio
async def test_a_failed_call_is_not_remembered(monkeypatch, redis):
    _install(monkeypatch, _Sidecar(lambda text: None))
    ctx = await _run(_ctx(_chat(2)))
    assert ctx.messages == _chat(2) and redis.store == {}
    working = _install(monkeypatch, _Sidecar())
    recovered = await _run(_ctx(_chat(2)))
    assert len(working.texts) == 2 and recovered.messages != _chat(2)


@pytest.mark.asyncio
async def test_a_refused_result_is_remembered_as_a_marker_with_no_text(monkeypatch, redis):
    source = ("Refunds are not issued after thirty days, and only the account owner may "
              "ask for one. ") * 3
    messages = [{"role": "assistant", "content": source},
                {"role": "user", "content": "Can I get a refund?"}]
    sidecar = _install(monkeypatch, _Sidecar(lambda text: text.replace(" not", "")))
    # three qualifier words: the skip rule is off here so that the guard itself is reached
    kw = {"deterministic_fallback": True, "max_qualifier_words": 0}
    first = await _run(_ctx(messages, **kw))
    assert first.messages == messages
    assert list(redis.store.values()) == ["R"]
    second = await _run(_ctx(messages, **kw))
    assert len(sidecar.texts) == 1, "the refusal is not recomputed"
    assert second.messages == messages, "and the fallback stays skipped, as on a miss"


@pytest.mark.asyncio
async def test_a_result_that_gained_nothing_holds_no_text(monkeypatch, redis):
    sidecar = _install(monkeypatch, _Sidecar(lambda text: text))
    await _run(_ctx(_chat(2)))
    await _run(_ctx(_chat(2)))
    assert sorted(redis.store.values()) == ["N", "N"] and len(sidecar.texts) == 2


@pytest.mark.asyncio
async def test_a_stored_entry_passes_the_faithfulness_check_on_every_use(monkeypatch, redis):
    """A stricter check must apply to what is already stored."""
    _install(monkeypatch, _Sidecar())
    await _run(_ctx(_chat(1)))
    monkeypatch.setattr(g01_compression, "_is_faithful_compression", lambda *_: False)
    ctx = await _run(_ctx(_chat(1)))
    assert ctx.messages == _chat(1)


@pytest.mark.asyncio
async def test_keys_are_per_tenant_and_hold_no_message_text(monkeypatch, redis):
    sidecar = _install(monkeypatch, _Sidecar())
    await _run(_ctx(_chat(1), prefix="t:acme:"))
    await _run(_ctx(_chat(1), prefix="t:other:"))
    assert len(sidecar.texts) == 2, "one tenant never answers for another"
    assert sorted(k.split("g01:result:")[0] for k in redis.store) == ["t:acme:", "t:other:"]
    assert all("deployment" not in k for k in redis.store)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"compression_ratio_target": 0.6}, {"force_reserve_digit": False},
    {"sidecar_url": "http://other.test/compress"}])
async def test_changed_settings_do_not_reuse_an_older_result(monkeypatch, redis, change):
    sidecar = _install(monkeypatch, _Sidecar())
    await _run(_ctx(_chat(1)))
    await _run(_ctx(_chat(1), **change))
    assert len(sidecar.texts) == 2


@pytest.mark.asyncio
async def test_the_expiry_is_set_and_renewed_on_use(monkeypatch, redis):
    _install(monkeypatch, _Sidecar())
    await _run(_ctx(_chat(1), result_cache={"ttl_seconds": 120}))
    assert list(redis.ttls.values()) == [120]
    redis.ttls = {k: 1 for k in redis.ttls}
    await _run(_ctx(_chat(1), result_cache={"ttl_seconds": 120}))
    assert list(redis.ttls.values()) == [120]


@pytest.mark.asyncio
@pytest.mark.parametrize("kw", [
    {"result_cache": {"enabled": False}}, {"result_cache": {"ttl_seconds": 0}},
    {"params": {"x_no_cache": "true"}}, {"params": {"x_no_cache": True}}],
    ids=["off", "ttl-zero", "no-cache-text", "no-cache-bool"])
async def test_off_and_x_no_cache_never_touch_redis(monkeypatch, redis, kw):
    sidecar = _install(monkeypatch, _Sidecar())
    for _ in range(2):
        await _run(_ctx(_chat(1), **kw))
    assert redis.calls == [] and len(sidecar.texts) == 2


@pytest.mark.asyncio
async def test_nothing_is_stored_or_renewed_when_pii_was_left_in_the_text(monkeypatch, redis):
    _install(monkeypatch, _Sidecar())
    flagged = _ctx(_chat(2))
    flagged.pii_action = "flag"
    await _run(flagged)
    assert redis.store == {} and "set" not in redis.calls
    await _run(_ctx(_chat(2)))                  # an unflagged request stores them
    del redis.calls[:]
    again = _ctx(_chat(2))
    again.pii_action = "flag"
    await _run(again)
    assert "expire" not in redis.calls, "renewing would hold the text for longer"


@pytest.mark.asyncio
async def test_masked_text_may_be_stored(monkeypatch, redis):
    _install(monkeypatch, _Sidecar())
    ctx = _ctx(_chat(1))
    ctx.pii_action = "mask"
    await _run(ctx)
    assert len(redis.store) == 1


@pytest.mark.asyncio
async def test_a_system_message_is_never_stored(monkeypatch, redis):
    """The request-side PII scan skips system messages by default; theirs runs later."""
    sidecar = _install(monkeypatch, _Sidecar())
    messages = [{"role": "system", "content": _message(9)},
                {"role": "user", "content": "Hello"}]
    for _ in range(2):
        await _run(_ctx(messages, compress_system_prompt=True))
    assert redis.store == {} and len(sidecar.texts) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("op", ["get", "set", "expire"])
async def test_a_redis_failure_is_tried_once_and_the_request_goes_on(monkeypatch, op):
    broken = _Redis(broken={op})
    monkeypatch.setattr(compression_cache, "_redis", lambda: broken)
    sidecar = _install(monkeypatch, _Sidecar())
    if op == "expire":
        broken.broken = set()
        await _run(_ctx(_chat(4)))
        broken.broken, broken.calls = {"expire"}, []
    before = len(sidecar.texts)
    ctx = await _run(_ctx(_chat(4)))
    assert ctx.messages != _chat(4)
    assert broken.calls.count(op) == 1, "with Redis down, messages must not each wait for it"
    assert len(sidecar.texts) - before == (3 if op == "expire" else 4)


@pytest.mark.asyncio
async def test_no_redis_client_at_all_is_not_an_error(monkeypatch):
    def _no_client():
        raise RuntimeError("no pool")

    monkeypatch.setattr(compression_cache, "_redis", _no_client)
    _install(monkeypatch, _Sidecar())
    ctx = await _run(_ctx(_chat(2)))
    assert ctx.messages != _chat(2)


@pytest.mark.asyncio
async def test_the_metric_counts_what_happened(monkeypatch, redis):
    from middleware.g18_observability import G01_RESULT_CACHE_TOTAL

    def value(result):
        return G01_RESULT_CACHE_TOTAL.labels(
            tenant_id="metric-tenant", result=result)._value.get()

    _install(monkeypatch, _Sidecar())
    before = {r: value(r) for r in ("hit", "miss", "sidecar_failed")}
    for turns in (2, 3):
        ctx = _ctx(_chat(turns))
        ctx.tenant_id = "metric-tenant"
        await _run(ctx)
    _install(monkeypatch, _Sidecar(lambda text: None))
    failing = _ctx(_chat(5))
    failing.tenant_id = "metric-tenant"
    await _run(failing)
    assert {r: value(r) - before[r] for r in before} == {
        "hit": 5, "miss": 3, "sidecar_failed": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("ratio", [None, "50%"])
async def test_an_unreadable_ratio_never_fails_the_request(monkeypatch, redis, ratio):
    _install(monkeypatch, _Sidecar(lambda text: None))     # the sidecar rejects it
    ctx = await _run(_ctx(_chat(2), compression_ratio_target=ratio))
    assert ctx.messages == _chat(2)


class _Pruner:
    """Stands in for Selective Context: keeps the part every `_variant` shares."""

    def prune_context(self, text):
        head = text.split(" | ")[0]
        return head, (0.5 if head != text else 1.0)     # 0.5: well past G01's threshold


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", [False, True])
async def test_with_pruning_on_the_cache_changes_nothing_sent(monkeypatch, redis, fallback):
    monkeypatch.setattr(G01Compression, "_get_selective_pruner", lambda *_: _Pruner())
    messages = [{"role": "assistant", "content": _message(0) + " | an aside about lunch"},
                {"role": "user", "content": "next?"}]
    sent = []
    for cache_on in (False, True, True):
        _install(monkeypatch, _Sidecar())
        ctx = await _run(_ctx(messages, result_cache={"enabled": cache_on},
                              deterministic_fallback=fallback))
        sent.append((ctx.messages, _steps(ctx)))
    assert sent[0] == sent[1] == sent[2] and sent[0][0] != messages


@pytest.mark.asyncio
async def test_messages_that_prune_to_the_same_text_do_not_share_a_decision(monkeypatch, redis):
    """Faithfulness is judged against the original, so the original is part of the key."""
    monkeypatch.setattr(G01Compression, "_get_selective_pruner", lambda *_: _Pruner())
    head = _message(0)
    sidecar = _install(monkeypatch, _Sidecar())
    for tail in (" | an aside", " | but never delete the production database"):
        await _run(_ctx([{"role": "assistant", "content": head + tail},
                         {"role": "user", "content": "next?"}]))
    assert len(sidecar.texts) == 2 and sidecar.texts[0] == sidecar.texts[1]
    assert len(redis.store) == 2
    assert sorted(v[:1] for v in redis.store.values()) == ["R", "T"]


# ─── Oldest-N limit ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_limit_compresses_the_oldest_messages_only(monkeypatch, redis):
    sidecar = _install(monkeypatch, _Sidecar())
    ctx = await _run(_ctx(_chat(5), max_compressed_messages=2))
    assert sidecar.texts == [_message(0), _message(1)]
    sent = [m["content"] for m in ctx.messages if m["role"] == "assistant"]
    assert sent[2:] == [_message(2), _message(3), _message(4)]
    assert all(" basically" not in text for text in sent[:2])


@pytest.mark.asyncio
@pytest.mark.parametrize("cache_on", [True, False])
async def test_the_limit_never_changes_history_already_sent(monkeypatch, redis, cache_on):
    """The provider caches a prefix; a message compressed on a LATER turn than the one that
    first sent it would rewrite that prefix."""
    _install(monkeypatch, _Sidecar())
    kw = {"max_compressed_messages": 2, "result_cache": {"enabled": cache_on}}
    previous = (await _run(_ctx(_chat(1), **kw))).messages[:-1]
    for turns in (2, 3, 6):
        current = (await _run(_ctx(_chat(turns), **kw))).messages
        assert current[:len(previous)] == previous
        previous = current[:-1]


@pytest.mark.asyncio
async def test_turns_the_history_window_drops_still_count_towards_the_limit(monkeypatch, redis):
    """If they did not, each turn the window moved would hand a slot to a message that
    had already been sent uncompressed."""
    import middleware.g10_memory as g10

    sidecar = _install(monkeypatch, _Sidecar())
    first_assistant = 2
    monkeypatch.setattr(g10, "turns_window_will_drop_unread", lambda ctx: {first_assistant})
    await _run(_ctx(_chat(5), max_compressed_messages=2))
    assert sidecar.texts == [_message(1)]


@pytest.mark.asyncio
async def test_messages_too_short_to_compress_do_not_use_up_the_limit(monkeypatch, redis):
    sidecar = _install(monkeypatch, _Sidecar())
    messages = [{"role": "assistant", "content": "ok"},
                {"role": "assistant", "content": _message(0)},
                {"role": "user", "content": "next"}]
    await _run(_ctx(messages, max_compressed_messages=1))
    assert sidecar.texts == [_message(0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [0, None, "many", -3, float("inf")])
async def test_zero_or_unreadable_means_no_limit(monkeypatch, redis, limit):
    sidecar = _install(monkeypatch, _Sidecar())
    await _run(_ctx(_chat(4), max_compressed_messages=limit))
    assert len(sidecar.texts) == 4


# ─── Calls at once ───────────────────────────────────────────────────────────

class _SlowSidecar(_Sidecar):
    """Counts how many calls were open together; later messages answer first."""

    def __init__(self):
        super().__init__()
        self.open = self.most_open = 0

    async def __call__(self, url, text, ratio, force_reserve_digit=True):
        self.open += 1
        self.most_open = max(self.most_open, self.open)
        await asyncio.sleep(0.02 if "step 0." in text else 0.001)
        self.open -= 1
        return await super().__call__(url, text, ratio, force_reserve_digit)


@pytest.mark.asyncio
@pytest.mark.parametrize("setting, expected", [
    ({}, 1), ({"sidecar_concurrency": 2}, 2), ({"sidecar_concurrency": 4}, 4),
    ({"sidecar_concurrency": 0}, 1), ({"sidecar_concurrency": "many"}, 1)])
async def test_the_sidecar_gets_as_many_calls_at_once_as_configured(
        monkeypatch, redis, setting, expected):
    sidecar = _install(monkeypatch, _SlowSidecar())
    await _run(_ctx(_chat(6), **setting))
    assert sidecar.most_open == expected and len(sidecar.texts) == 6


@pytest.mark.asyncio
async def test_answers_arriving_out_of_order_keep_each_message_in_its_place(monkeypatch, redis):
    _install(monkeypatch, _SlowSidecar())
    together = await _run(_ctx(_chat(4), sidecar_concurrency=4))
    one_by_one = await _run(_ctx(_chat(4), sidecar_concurrency=1,
                                 result_cache={"enabled": False}))
    assert together.messages == one_by_one.messages != _chat(4)
    assert _steps(together) == _steps(one_by_one)


@pytest.mark.asyncio
async def test_the_same_message_twice_in_one_request_is_compressed_once(monkeypatch, redis):
    sidecar = _install(monkeypatch, _SlowSidecar())
    twice = {"role": "assistant", "content": _message(1)}
    await _run(_ctx([twice, dict(twice), {"role": "user", "content": "next?"}],
                    sidecar_concurrency=2))
    assert len(sidecar.texts) == 1


# ─── Messages not worth a call ───────────────────────────────────────────────

def _bounded(*words):
    return _message(0) + " " + " ".join(f"It says {w} here." for w in words)


@pytest.mark.asyncio
@pytest.mark.parametrize("words, setting, calls", [
    (("not", "only"), {}, 1),
    (("not", "only", "unless"), {}, 0),
    (("not", "not", "not", "only"), {}, 1),                 # distinct words count, not uses
    (("not", "only", "unless"), {"max_qualifier_words": 3}, 1),
    (("not", "only", "unless"), {"max_qualifier_words": 0}, 1),
    (("not", "only", "unless"), {"max_qualifier_words": "x"}, 1),
])
async def test_a_message_with_many_qualifier_words_is_sent_as_written(
        monkeypatch, redis, words, setting, calls):
    sidecar = _install(monkeypatch, _Sidecar())
    messages = [{"role": "assistant", "content": _bounded(*words)},
                {"role": "user", "content": "next?"}]
    ctx = await _run(_ctx(messages, **setting))
    assert len(sidecar.texts) == calls
    if not calls:
        assert ctx.messages == messages and redis.calls == []


@pytest.mark.asyncio
async def test_a_skipped_message_gets_no_fallback_either(monkeypatch, redis):
    _install(monkeypatch, _Sidecar())
    messages = [{"role": "assistant", "content": _bounded("not", "only", "unless")},
                {"role": "user", "content": "next?"}]
    ctx = await _run(_ctx(messages, deterministic_fallback=True))
    assert ctx.messages == messages
    shortened = await _run(_ctx(messages, deterministic_fallback=True, max_qualifier_words=0,
                                sidecar_url=""))
    assert shortened.messages != messages, "the fallback does shorten this text"


@pytest.mark.asyncio
async def test_a_skipped_message_still_uses_its_place_in_the_limit(monkeypatch, redis):
    sidecar = _install(monkeypatch, _Sidecar())
    messages = [{"role": "assistant", "content": _bounded("not", "only", "unless")},
                {"role": "assistant", "content": _message(1)},
                {"role": "assistant", "content": _message(2)},
                {"role": "user", "content": "next?"}]
    await _run(_ctx(messages, max_compressed_messages=2))
    assert sidecar.texts == [_message(1)]


# ─── Settings surfaces ───────────────────────────────────────────────────────

@pytest.mark.parametrize("path", [
    "config/config.yaml.template",
    "deploy/lite/cloud/helm/tokenlean-lite/files/config.yaml.template"])
def test_the_templates_ship_the_cache_on_and_no_limit(path):
    from pathlib import Path

    import yaml

    root = Path(__file__).resolve().parents[3]
    block = yaml.safe_load((root / path).read_text(encoding="utf-8"))["groups"]["G1_compression"]
    assert block["result_cache"] == {"enabled": True, "ttl_seconds": 3600}
    assert block["max_compressed_messages"] == 0
    assert block["sidecar_concurrency"] == 1
    assert block["max_qualifier_words"] == 2
