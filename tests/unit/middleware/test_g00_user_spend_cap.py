"""G00 per-person monthly spend cap (#172).

A person is the user a proxy key is bound to (``/admin/keys`` ``user``), never an
``X-User-ID`` header. Their cap (``users.<user>.monthly_spend_cap_usd``, a tenant's
``tenants.<id>.users.<user>`` block winning) is checked against their own counter
(``<tenant prefix>user:<tag>:spend:<YYYYMM>``) under the same switch, grace and exemptions as
the tenant's and the team's. Unlike those two it fails closed: with a cap set and the counter
unreadable, the request is refused. A person with no cap is not affected by any of it.
"""
import sys, os
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "proxy")))

import time
from unittest.mock import patch

import pytest

from middleware.g00_rate_limit import G00RateLimit, RateLimitExceeded, add_to_spend

_TENANT = "ACME-PRD-01"
_ALICE = "alice@acme.test"


class _Ctx:
    def __init__(self, user=_ALICE, tenant_id=_TENANT, config=None, team="default"):
        self.tenant_id = tenant_id
        self.pricing_tier = "free"
        self.redis_prefix = f"t:{tenant_id}:"
        self.request_id = "req-1"
        self.team = team
        self.key_user = user
        self.config = config if config is not None else _cfg()


class _Redis:
    def __init__(self, values=None, fail=False):
        self.values = dict(values or {})
        self.fail = fail
        self.reads, self.incrs, self.expires = [], [], []

    async def get(self, key):
        self.reads.append(key)
        if self.fail:
            raise ConnectionError("redis down")
        return self.values.get(key)

    async def incrbyfloat(self, key, amount):
        self.values[key] = float(self.values.get(key) or 0) + amount
        self.incrs.append((key, amount))
        return self.values[key]

    async def expire(self, key, ttl):
        self.expires.append((key, ttl))


def _cfg(cap=10, enabled=True, grace=0, exempt=None, tenant_users=None):
    conf = {
        "rate_limit": {"spend_cap": {"enabled": enabled, "grace_pct": grace,
                                     "exempt_tenants": exempt or ["admin", "default"]}},
        "billing": {"rate_card": {"free": {}}},
        "users": {_ALICE: {"monthly_spend_cap_usd": cap}},
    }
    if tenant_users is not None:
        conf["tenants"] = {_TENANT: {"users": tenant_users}}
    return conf


def _key(user=_ALICE, tenant=_TENANT):
    return G00RateLimit.user_spend_key(f"t:{tenant}:", user)


async def _run(ctx, redis):
    with patch("middleware.g00_rate_limit._get_redis", return_value=redis):
        await G00RateLimit().process_request(ctx)


class TestTheKey:
    def test_monthly_tenant_scoped_and_without_the_address(self):
        month = time.strftime("%Y%m", time.gmtime())
        key = _key()
        assert key.startswith(f"t:{_TENANT}:user:") and key.endswith(f":spend:{month}")
        assert "alice" not in key
        assert key != _key("bob@acme.test")


class TestTheGate:
    async def test_under_the_cap_is_admitted(self):
        await _run(_Ctx(), _Redis({_key(): "9.99"}))

    async def test_at_the_cap_is_refused(self):
        with pytest.raises(RateLimitExceeded) as ei:
            await _run(_Ctx(), _Redis({_key(): "10"}))
        assert ei.value.limit_type == "user_spend_cap_exceeded"
        assert f"user={_ALICE}" in ei.value.scope and ei.value.retry_after == 86400

    async def test_grace_is_the_tenant_cap_s(self):
        await _run(_Ctx(config=_cfg(grace=10)), _Redis({_key(): "10.5"}))
        with pytest.raises(RateLimitExceeded):
            await _run(_Ctx(config=_cfg(grace=10)), _Redis({_key(): "11"}))

    async def test_the_tenant_s_own_block_wins(self):
        cfg = _cfg(tenant_users={_ALICE: {"monthly_spend_cap_usd": 50}})
        await _run(_Ctx(config=cfg), _Redis({_key(): "49"}))
        with pytest.raises(RateLimitExceeded):
            await _run(_Ctx(config=cfg), _Redis({_key(): "50"}))

    async def test_another_person_s_spend_does_not_count(self):
        await _run(_Ctx(), _Redis({_key("bob@acme.test"): "999"}))

    @pytest.mark.parametrize("ctx", [
        _Ctx(config=_cfg(enabled=False)), _Ctx(user=""), _Ctx(user="bob@acme.test"),
        _Ctx(config=_cfg(cap=0)), _Ctx(config=_cfg(cap=None)),
        _Ctx(config=_cfg(exempt=[_TENANT])),
    ], ids=["switch off", "key bound to nobody", "no cap for this person", "cap 0",
            "cap null", "exempt tenant"])
    async def test_not_checked_when(self, ctx):
        redis = _Redis(fail=True)
        await _run(ctx, redis)
        assert not any(":user:" in k for k in redis.reads)


class TestItFailsClosed:
    async def test_an_unreadable_counter_refuses_a_capped_person(self):
        with pytest.raises(RateLimitExceeded) as ei:
            await _run(_Ctx(), _Redis(fail=True))
        assert ei.value.limit_type == "user_spend_cap_exceeded"
        assert "check_failed=true" in ei.value.scope and ei.value.retry_after == 60

    async def test_no_store_at_all_refuses_a_capped_person(self):
        with patch("middleware.g00_rate_limit._get_redis",
                   side_effect=RuntimeError("no pool")):
            with pytest.raises(RateLimitExceeded):
                await G00RateLimit().process_request(_Ctx())

    async def test_a_counter_that_is_not_a_number_refuses(self):
        with pytest.raises(RateLimitExceeded):
            await _run(_Ctx(), _Redis({_key(): "garbage"}))

    @pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), "ten", True])
    async def test_a_broken_cap_refuses_without_reading_the_counter(self, value):
        redis = _Redis()
        with pytest.raises(RateLimitExceeded) as ei:
            await _run(_Ctx(config=_cfg(cap=value)), redis)
        assert "cap_invalid=true" in ei.value.scope
        assert not any(":user:" in k for k in redis.reads)


class TestTheCounter:
    async def test_a_person_s_cost_is_added_to_the_tenant_s_the_team_s_and_theirs(self):
        redis = _Redis()
        with patch("middleware.g00_rate_limit._get_redis", return_value=redis):
            await add_to_spend(f"t:{_TENANT}:", 0.5, team="payments", user=_ALICE)
        assert [k for k, _ in redis.incrs] == [
            G00RateLimit.spend_key(f"t:{_TENANT}:"),
            G00RateLimit.team_spend_key(f"t:{_TENANT}:", "payments"), _key()]
        assert len(redis.expires) == 3

    async def test_no_person_counter_without_a_bound_user(self):
        redis = _Redis()
        with patch("middleware.g00_rate_limit._get_redis", return_value=redis):
            await add_to_spend(f"t:{_TENANT}:", 0.5, user="")
        assert len(redis.incrs) == 1


class TestWhoTheCapIsFor:
    async def test_a_numeric_id_yaml_read_as_a_number_still_matches(self, caplog):
        cfg = _cfg()
        cfg["users"] = {10042: {"monthly_spend_cap_usd": 5}}
        ctx = _Ctx(user="10042", config=cfg)
        with caplog.at_level("WARNING"), pytest.raises(RateLimitExceeded):
            await _run(ctx, _Redis({_key("10042"): "5"}))
        assert "10042" in caplog.text and "quote" in caplog.text

    async def test_a_numeric_id_in_the_tenant_s_block_wins(self):
        cfg = _cfg(tenant_users={10042: {"monthly_spend_cap_usd": 50}})
        cfg["users"] = {"10042": {"monthly_spend_cap_usd": 1}}
        await _run(_Ctx(user="10042", config=cfg), _Redis({_key("10042"): "49"}))

    @pytest.mark.parametrize("entry", [25, -1, "25", [25], False])
    async def test_an_entry_that_is_not_a_block_refuses(self, entry):
        cfg = _cfg()
        cfg["users"] = {_ALICE: entry}
        for config in (cfg, _cfg(tenant_users={_ALICE: entry})):
            with pytest.raises(RateLimitExceeded) as ei:
                await _run(_Ctx(config=config), _Redis())
            assert "cap_invalid" in ei.value.scope and ei.value.retry_after == 3600

    @pytest.mark.parametrize("entry", [None, {}, {"other": 1}])
    async def test_an_empty_block_is_no_cap(self, entry):
        cfg = _cfg()
        cfg["users"] = {_ALICE: entry}
        redis = _Redis(fail=True)
        await _run(_Ctx(config=cfg), redis)
        assert not any(":user:" in k for k in redis.reads)

    def test_a_user_named_like_a_digest_has_a_counter_of_their_own(self):
        digest = _key().split(":user:")[1].split(":")[0]      # what the e-mail is stored as
        assert digest.startswith("h-")
        assert _key(digest) != _key()


class TestAFailedWriteIsSaid:
    async def test_it_warns_without_the_store_s_message(self, caplog):
        class _Refusing(_Redis):
            async def incrbyfloat(self, key, amount):
                raise ConnectionError("redis://:s3cret@cache:6379 refused")

        with patch("middleware.g00_rate_limit._get_redis", return_value=_Refusing()), \
             caplog.at_level("WARNING"):
            await add_to_spend(f"t:{_TENANT}:", 1.5, user=_ALICE)
        records = [r for r in caplog.records if "spend counter" in r.getMessage()]
        assert records and all(r.levelname == "WARNING" for r in records)
        assert "ConnectionError" in caplog.text and "s3cret" not in caplog.text
