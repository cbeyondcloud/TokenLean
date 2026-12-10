"""``ProviderAdapter.no_reasoning_params`` (backlog #237): what the proxy's own side calls
(conversation summaries) send to ask a provider not to reason."""
from providers import get_adapter


def _cfg(entry):
    return {"providers": [entry]}


OPENROUTER = {"name": "openrouter", "adapter": "generic", "litellm_prefix": "openrouter",
              "model_prefixes": ["openrouter/"]}


def test_provider_entry_states_the_params_exactly():
    params = {"extra_body": {"reasoning": {"enabled": False}}}
    cfg = _cfg({**OPENROUTER, "no_reasoning_params": params})
    adapter = get_adapter("openrouter/deepseek/x", cfg["providers"])
    assert adapter.no_reasoning_params(cfg) == params


def test_without_an_entry_the_adapter_off_mapping_is_used():
    cfg = _cfg(OPENROUTER)
    adapter = get_adapter("openrouter/deepseek/x", cfg["providers"])
    assert adapter.no_reasoning_params(cfg) == {}
    gemini = get_adapter("gemini/gemini-2.5-flash", [])
    assert gemini.no_reasoning_params({}) == gemini.map_reasoning_effort("off", {})
    for model in ("gpt-4o-mini", "claude-sonnet-4-5"):
        assert get_adapter(model, []).no_reasoning_params({}) == {}


def test_malformed_entry_reads_as_absent():
    cfg = _cfg({**OPENROUTER, "no_reasoning_params": "off"})
    adapter = get_adapter("openrouter/deepseek/x", cfg["providers"])
    assert adapter.no_reasoning_params(cfg) == {}
    assert adapter.no_reasoning_params(None) == {}
