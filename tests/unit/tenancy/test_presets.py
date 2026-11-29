"""Worker presets (#180 Phase 3): X-Preset → stored instructions + model + temperature."""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..", "src", "proxy")))

import copy
import logging
from datetime import datetime, timezone

import pytest

from middleware import RequestContext
from protocols.base import header_params
from savings.models import SavingsRecord
from tenancy import presets as P
from tenancy.config import deep_merge
from tenancy.presets import PresetNotFoundError, apply_preset, configured_presets, find_preset


def _preset(name="bulk-reader", **kw):
    p = {"name": name, "model": "gpt-4o-mini", "instructions": "Answer from the files."}
    p.update(kw)
    return p


def _ctx(params=None, presets=None, team="default", messages=None):
    msgs = messages or [{"role": "user", "content": "where is X?"}]
    cfg = {"groups": {}}
    if presets is not None:
        cfg["delegation"] = {"presets": presets}
    ctx = RequestContext(
        request_id="r1", user_id="u1",
        original_messages=copy.deepcopy(msgs), messages=copy.deepcopy(msgs),
        model="gpt-4o", routed_model="gpt-4o", params=dict(params or {}), config=cfg,
        savings=SavingsRecord(request_id="r1", user_id="u1",
                              timestamp=datetime.now(timezone.utc), model_requested="gpt-4o",
                              routed_model="gpt-4o", baseline_tokens=10),
    )
    ctx.tenant_id = "NOVA-STG-01"
    ctx.team = team
    return ctx


@pytest.fixture(autouse=True)
def _reset_warned():
    P._WARNED.clear()
    yield
    P._WARNED.clear()


def test_header_becomes_param():
    assert header_params({"x-preset": "bulk-reader"}) == {"x_preset": "bulk-reader"}


def test_no_header_is_byte_identical():
    ctx = _ctx(presets=[_preset()])
    before = (copy.deepcopy(ctx.messages), copy.deepcopy(ctx.original_messages), ctx.model,
              dict(ctx.params), ctx.usage_tags)
    assert apply_preset(ctx) is None
    assert (ctx.messages, ctx.original_messages, ctx.model, ctx.params, ctx.usage_tags) == before


def test_blank_header_is_ignored():
    ctx = _ctx(params={"x_preset": "  "}, presets=[_preset()])
    assert apply_preset(ctx) is None and ctx.model == "gpt-4o"


def test_known_preset_applied_to_messages_baseline_model_temperature_and_tag():
    ctx = _ctx(params={"x_preset": "bulk-reader", "_model_defaulted": True},
               presets=[_preset(temperature=0.2)])
    ctx.usage_tags = {"agent": "bulk-reader"}
    assert apply_preset(ctx) == "bulk-reader"
    system = {"role": "system", "content": "Answer from the files."}
    assert ctx.messages[0] == system and ctx.messages[1]["role"] == "user"
    assert ctx.original_messages[0] == system  # the baseline counts the added text
    assert ctx.model == ctx.routed_model == "gpt-4o-mini"
    assert ctx.params["temperature"] == 0.2
    assert "_model_defaulted" not in ctx.params
    assert ctx.usage_tags == {"agent": "bulk-reader", "preset": "bulk-reader"}


def test_temperature_left_alone_when_preset_has_none():
    ctx = _ctx(params={"x_preset": "bulk-reader", "temperature": 0.9}, presets=[_preset()])
    apply_preset(ctx)
    assert ctx.params["temperature"] == 0.9


def test_unknown_name_raises():
    ctx = _ctx(params={"x_preset": "nope"}, presets=[_preset()])
    with pytest.raises(PresetNotFoundError) as e:
        apply_preset(ctx)
    assert e.value.name == "nope"
    assert ctx.model == "gpt-4o" and len(ctx.messages) == 1  # untouched


def test_no_presets_configured_raises_for_a_named_preset():
    with pytest.raises(PresetNotFoundError):
        apply_preset(_ctx(params={"x_preset": "bulk-reader"}))


def test_team_preset_beats_shared_and_other_teams_cannot_use_it():
    presets = [_preset(model="shared-model"), _preset(model="team-model", team="platform")]
    assert find_preset(presets, "bulk-reader", "platform")["model"] == "team-model"
    assert find_preset(presets, "bulk-reader", "payments")["model"] == "shared-model"
    only_team = [_preset(team="platform")]
    assert find_preset(only_team, "bulk-reader", "payments") is None
    assert find_preset(only_team, "bulk-reader", "") is None


def test_last_duplicate_wins():
    presets = [_preset(model="first"), _preset(model="second")]
    assert find_preset(presets, "bulk-reader", "")["model"] == "second"


def test_tenant_list_replaces_global():
    merged = deep_merge({"delegation": {"presets": [_preset("global-only")]}},
                       {"delegation": {"presets": [_preset("tenant-only")]}})
    names = [p["name"] for p in configured_presets(merged)]
    assert names == ["tenant-only"]


@pytest.mark.parametrize("bad", [
    "not-a-dict",
    {"model": "m", "instructions": "i"},
    {"name": "has space", "model": "m", "instructions": "i"},
    {"name": "x", "instructions": "i"},
    {"name": "x", "model": "m"},
    {"name": "x", "model": "m", "instructions": "i" * (P.MAX_INSTRUCTIONS_CHARS + 1)},
    {"name": "x", "model": "m", "instructions": "i", "temperature": 3},
    {"name": "x", "model": "m", "instructions": "i", "temperature": True},
    {"name": "x", "model": "m", "instructions": "i", "team": ""},
])
def test_invalid_entries_skipped_with_one_warning(bad, caplog):
    cfg = {"delegation": {"presets": [bad, _preset("ok")]}}
    with caplog.at_level(logging.WARNING, logger="tenancy.presets"):
        assert [p["name"] for p in configured_presets(cfg, "T")] == ["ok"]
        configured_presets(cfg, "T")
    assert len([r for r in caplog.records if "entry skipped" in r.message]) == 1


def test_presets_not_a_list_gives_none():
    assert configured_presets({"delegation": {"presets": {"name": "x"}}}) == []


def test_preset_count_is_capped():
    cfg = {"delegation": {"presets": [_preset(f"p{i}") for i in range(P.MAX_PRESETS + 5)]}}
    assert len(configured_presets(cfg)) == P.MAX_PRESETS


def test_openai_only_config_adds_no_provider_fields():
    ctx = _ctx(params={"x_preset": "bulk-reader"}, presets=[_preset()])
    ctx.config["providers"] = [{"name": "openai", "enabled": True}]
    apply_preset(ctx)
    assert all("cache_control" not in m for m in ctx.messages)
    assert "thinking" not in str(ctx.params) and "budget_tokens" not in str(ctx.params)


def test_main_maps_preset_not_found_to_400():
    src = open(os.path.join(os.path.dirname(P.__file__), "..", "main.py"), encoding="utf-8").read()
    i = src.index("except PresetNotFoundError")
    block = src[i:i + 1500]
    assert "status_code=400" in block and '"preset_not_found"' in block
    assert '_record_outcome(ctx, _request_start, "400")' in block
