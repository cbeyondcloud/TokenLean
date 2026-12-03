#!/usr/bin/env python3
"""Write the benchmark's pinned proxy config. Shared by run.sh and run.ps1.

The benchmark only measures techniques it can credit honestly black-box, and it can only do
that if those groups are actually enabled. Rather than trust whatever config happens to be
loaded (a config with these groups OFF silently reports a gutted pipeline), the launchers pin a
config derived from config.yaml.template (the calibrated baseline) with the six measured groups
force-enabled: G01 compression, G05 cache, G06 routing, G08 lazy tools, G19 pruning, G22 dedup.
G28 CCR is force-DISABLED: in a pass-through chat completion (no agent loop) it replaces an
over-threshold system prompt with a CCR reference token the model can't resolve, shredding the
policy facts the answers depend on - and it isn't one of the six measured techniques anyway.

This lived as a heredoc inside run.sh until 2026-09-18, so run.ps1 - the README's Windows
quick-start - had no pin at all and measured whatever config.yaml held. On a fresh clone that is
the template, whose G01 sidecar URL (`llmlingua-svc`) does not resolve in the compose stack, so
a Windows viewer could not reproduce the published number. One file, two launchers.

Observability is the one thing carried over from the operator's own config: whether Langfuse
tracing is on. It changes no token count, and the template ships it off, so pinning the template
value switched tracing OFF for every benchmark run and left the Langfuse-backed dashboards empty
for exactly the traffic an operator runs the benchmark to look at.

    python examples/benchmark/pin_config.py [--operator-config PATH] [--providers openai]

``--profile`` writes an OPT-IN or control arm for the recorded-session workload instead of
the default pin. A profile changes only what its entry in ``PROFILES`` lists (an `enabled`
flag, or the history-compaction share); everything else stays as shipped. Results measured
under a profile are labelled as not a default install.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
TEMPLATE = REPO / "config" / "config.yaml.template"
OUT = REPO / "config" / "config.yaml"

# Reporting-only G18 keys that follow the operator's config instead of the template. Nothing here
# may change what is sent to a provider - a key that could move a measured number must never be
# inherited from a local config, or the benchmark stops measuring what a customer runs.
OBSERVABILITY_CARRY_OVER = ("langfuse_enabled", "capture_trace_content")

# Opt-in arms for `run_ab.py --workload trajectories`: {profile: {group: enabled}}.
#   budget-compaction      budget-driven history compaction (ships off) INSTEAD OF the default
#                          sliding window, which runs first and would pre-empt it.
#   defaults-plus-budget   the default install with budget compaction also switched on, to
#                          check the prediction that this changes nothing while the sliding
#                          window is on.
#   no-compression         the default install with prompt compression switched off: the control
#                          that says whether compression is what changes an agent's next step.
#   history-<N>            the default install with the history-compaction share set to N%
#                          (G10 compact_pct), for choosing and for publishing that setting.
# A value is True/False for a group's `enabled`, or a dict of settings for that group.
PROFILES = {
    "budget-compaction": {"G26_context_budget": True, "G10_memory": False},
    "defaults-plus-budget": {"G26_context_budget": True},
    "no-compression": {"G1_compression": False},
    **{f"history-{n}": {"G10_memory": {"compact_pct": n}} for n in (25, 50, 75, 100)},
}
# `run_ab.py --workload steps`: the base config stays the default install, and every arm of
# the per-step benchmark is a tenant with its own `tenants.<id>.groups` overlay
# (examples/benchmark/step_arms.py), so one running proxy serves every arm.
STEPS_PROFILE = "steps"
# `run_ab.py --workload showcase`: one tenant per step and setting (showcase.py), each with
# every optimisation off except that step. Needs the model under test (--model), because the
# summaries some steps write must use it and it must be in its provider's catalog.
SHOWCASE_PROFILE = "showcase"
SHOWCASE_REGISTRY = REPO / "config" / "benchmark-showcase-tool-registry.yaml"


def build(template: dict, operator: dict | None, providers: str = "openai",
          profile: str = "", model: str = "") -> tuple[dict, list[str]]:
    """Return (pinned_config, notes). Pure - no I/O - so it can be unit-tested directly."""
    if profile and profile not in PROFILES and profile not in (STEPS_PROFILE, SHOWCASE_PROFILE):
        raise ValueError(f"unknown profile {profile!r}; known: "
                         f"{', '.join([*PROFILES, STEPS_PROFILE, SHOWCASE_PROFILE])}")
    if profile == SHOWCASE_PROFILE and not model:
        raise ValueError("profile showcase needs --model (the model under test)")
    c = template
    notes: list[str] = []
    groups = c.setdefault('groups', {})
    # The six techniques this benchmark measures black-box.
    enable = ['G1_compression', 'G5_cache', 'G6_routing', 'G8_tools',
              'G19_headroom', 'g22_deduplication']
    # G28 CCR shreds an over-threshold system prompt into an unresolvable reference
    # token in pass-through mode (no agent loop to retrieve it) - keep it off.
    disable = ['G28_ccr']
    created = []

    def _block(k):
        blk = groups.get(k)
        if not isinstance(blk, dict):
            blk = {}
            groups[k] = blk
            created.append(k)
        return blk

    for k in enable:
        _block(k)['enabled'] = True
    for k in disable:
        _block(k)['enabled'] = False
    # Agentic lever (G08/G16 tool-catalogue pruning). Safe to enable globally: the
    # standard/cache workloads carry no tools and <=32-token system prompts, so G16 is a no-op
    # there; it only bites on the --workload agentic tool-heavy episodes.
    _block('G8_tools').update({'enabled': True, 'max_tools_per_agent': 20})
    # The system-prompt cap is deliberately NOT pinned here (2026-09-06). It used to be set to
    # 800 against a shipped default of 4096, and every BFCL episode carries a ~1,046-token system
    # prompt - so the cap fired on all 15 and contributed 7.22 percentage points of agentic
    # savings that nobody running a default install would ever see. This benchmark's whole claim
    # is that a skeptic can reproduce it, so it now runs the shipped default.
    _block('G16_agent_arch').update({'enabled': True, 'max_tools_per_agent': 20})
    # Provider-aware G06 routing. The template's tiers are OpenAI-only (simple->gpt-4o-mini, ...),
    # so a non-OpenAI `--ab --providers <p>` request would be silently rerouted to gpt-4o-mini and
    # the A/B would compare two different models. Set the tiers to the *target* provider's own
    # model ladder so G06 cascades within that provider. The OpenAI (default) path is left
    # untouched so its calibrated numbers stay byte-identical; a mixed/`all` run disables G06
    # (one static tier map can't route each provider within its own family).
    try:
        sys.path.insert(0, str(HERE))
        from run_ab import g06_pin_plan, resolve_providers
        action, tiers = g06_pin_plan(resolve_providers(providers))
    except Exception as exc:                       # fail safe: keep template tiers
        action, tiers = 'keep', None
        notes.append(f"note: G06 provider-aware pin skipped ({exc!r}); keeping template tiers")
    # The benchmark drives its OWN routing via the flat `tiers` map + g06_pin_plan (models
    # guaranteed present in prices.json), so drop the template's per-provider ladders - their
    # declared models aren't necessarily priced in the benchmark's prices.json and would crash
    # arm-B pricing on an escalation. Production keeps tiers_by_provider; the harness doesn't.
    # The per-step profile keeps them: its defaults arm must route as a default install does,
    # and without the per-provider ladders a request for a model outside the flat OpenAI tiers
    # (any gateway model) is rerouted to an OpenAI model, which a default install never does
    # (G06's never-cross-provider guarantee). Found 2026-12-03: the final run's defaults arm
    # sent 99 requests to gpt-4o-mini instead of the model under test.
    if profile not in (STEPS_PROFILE, SHOWCASE_PROFILE):
        _block('G6_routing').pop('tiers_by_provider', None)
    if action == 'disable':
        _block('G6_routing')['enabled'] = False
        notes.append(f"G06 routing: DISABLED for mixed providers '{providers}' (pass-through - no misroute)")
    elif action == 'tiers':
        _block('G6_routing')['tiers'] = tiers
        notes.append(f"G06 routing: tiers set to '{providers}' ladder {tiers}")
    else:
        notes.append(f"G06 routing: template tiers kept (providers='{providers}')")
    # G00 rate-limiting is a production THROUGHPUT guard, not a token-savings lever. The
    # --workload cache burst fires ~500 requests back-to-back (well over the template's 60/min
    # default), so the un-pinned limit 429s most of arm B and corrupts the measurement. Lift the
    # ceiling for the controlled benchmark burst so every request reaches the pipeline (savings
    # are unaffected - throttled vs served changes nothing about per-request token counts).
    rl = c.setdefault('rate_limit', {})
    rl['enabled'] = True
    rl.setdefault('default', {}).update({'requests_per_minute': 100000,
                                         'requests_per_hour': 1000000})
    # G01 LLMLingua sidecar URL: the template defaults to the DEPLOYED service name
    # (`llmlingua-svc`, the GCP/Cloud-Run convention), but the local docker-compose.yml names the
    # service `llmlingua` (no -svc alias) - so G01's compression calls silently DNS-fail here and
    # the prose-compression lever never fires. Point it at the compose service.
    _block('G1_compression')['sidecar_url'] = 'http://llmlingua:8080/compress'
    c.setdefault('services', {})['llmlingua_url'] = 'http://llmlingua:8080/compress'
    # Observability follows the operator (see module docstring) - reporting only.
    op_g18 = (((operator or {}).get('groups') or {}).get('G18_observability') or {})
    carried = []
    for key in OBSERVABILITY_CARRY_OVER:
        if key in op_g18:
            _block('G18_observability')[key] = op_g18[key]
            carried.append(f"{key}={op_g18[key]!r}")
    if carried:
        notes.append("observability kept from your config: " + ", ".join(carried))
    if profile == STEPS_PROFILE:
        import step_arms
        # The adaptive-bypass rules file is learned local state (untracked); a rule in it
        # would skip a step for some requests in the default arm. Point at a file that does
        # not exist, which the step reads as "no rules". Not a tuning knob.
        _block('G24_adaptive_bypass')['rules_file'] = 'config/benchmark-no-adaptive-bypass-rules.yaml'
        assert groups['G24_adaptive_bypass']['rules_file'] == step_arms.NO_BYPASS_RULES_FILE
        c['tenants'] = step_arms.tenants_block()
        notes.append(f"profile steps: {len(c['tenants'])} arm tenants written under tenants:; "
                     "the base config is the benchmark's default install")
        notes.append("profile steps: adaptive-bypass rules file pointed away from local state")
    if profile == SHOWCASE_PROFILE:
        import showcase
        _block('G24_adaptive_bypass')['rules_file'] = 'config/benchmark-no-adaptive-bypass-rules.yaml'
        c['tenants'] = showcase.tenants_block(model)
        notes.append(f"profile showcase: {len(c['tenants'])} step tenants written for model {model}")
        added = add_to_catalog(c, model)
        if added:
            notes.append(f"profile showcase: {model} added to provider {added}'s model catalog")
    for group, change in PROFILES.get(profile, {}).items():
        values = change if isinstance(change, dict) else {"enabled": change}
        _block(group).update(values)
        for key, value in values.items():
            notes.append(f"profile {profile}: {group}.{key} = {value} (NOT the shipped default)")
    if created:
        notes.append("note: created missing group blocks: " + ", ".join(created))
    return c, notes


def add_to_catalog(config: dict, model: str) -> str:
    """Add ``model`` to its provider's catalog when no catalog entry covers it (a model the
    catalog does not know is downgraded to the default model). Returns the provider name, or
    "" when nothing was added."""
    import showcase
    provs = config.get("providers") or []
    choice = showcase.pick_model({}, model)
    name = choice.get("provider", "")
    for p in provs:
        if not isinstance(p, dict) or p.get("name") != name:
            continue
        models = p.setdefault("models", []) or []
        if any(model.startswith(str(m).rstrip("*")) for m in models):
            return ""
        p["models"] = [model] + list(models)
        return name
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--template", default=str(TEMPLATE))
    ap.add_argument("--operator-config", default="",
                    help="the operator's pre-pin config.yaml (its backup), for the observability "
                         "carry-over. Omit on a first run with no config.")
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--providers", default=os.environ.get("AB_PROVIDERS", "openai"))
    ap.add_argument("--model", default="", help="the model under test (profile showcase)")
    ap.add_argument("--profile", default="", choices=["", *PROFILES, STEPS_PROFILE, SHOWCASE_PROFILE],
                    help="an opt-in or control arm for --workload trajectories (see PROFILES), "
                         "or 'steps' for every arm of --workload steps")
    args = ap.parse_args()

    template = yaml.safe_load(Path(args.template).read_text(encoding="utf-8")) or {}
    operator = None
    if args.operator_config and Path(args.operator_config).exists():
        try:
            operator = yaml.safe_load(Path(args.operator_config).read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            print(f"  note: could not read {args.operator_config} ({exc}); observability "
                  "follows the template")
    pinned, notes = build(template, operator, args.providers, args.profile, args.model)
    if args.profile == SHOWCASE_PROFILE:
        # The G08 showcase registry, at the path its tenant names (the proxy reads config/).
        SHOWCASE_REGISTRY.write_text((HERE / "showcase" / "tool-registry.yaml").read_text(
            encoding="utf-8"), encoding="utf-8")
        notes.append(f"profile showcase: tool registry written to {SHOWCASE_REGISTRY.name}")
    with open(args.out, "w", encoding="utf-8") as fh:
        yaml.safe_dump(pinned, fh, sort_keys=False)
    for n in notes:
        print("  " + n)
    print("  pinned config written; six groups + G16 agentic pruning enabled, G28 CCR disabled,")
    print("  G00 burst headroom raised, G01 LLMLingua sidecar pointed at the local compose service")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
