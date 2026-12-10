#!/usr/bin/env python3
"""What the per-step benchmark measures, and the proxy tenants it measures them on.

``run_ab.py --workload steps`` replays the recorded agent sessions once direct to the
provider and once per *arm*: a proxy tenant configured to switch on one step, no step, the
benchmark's default config, or the recommended settings. Every arm is a tenant of ONE
running proxy, configured by a ``tenants:`` block in ``config/config.yaml`` that
``pin_config.py --profile steps`` writes from this module, so nothing is rewritten or
reloaded between arms.

This file is the single statement of:

* ``STEPS``: every step G00-G32, and whether and how it is measured. A step with no figure
  says why, so the results can list it instead of leaving it out.
* ``arms(stage)``: the arms of each stage (``quick``, ``calibrate``, ``final``), in the order
  they run, with their tenant, scenarios and request switches.
* ``CANDIDATES`` / ``RECOMMENDED``: the settings tried for the "recommended" column, and
  the ones that passed calibration. ``RECOMMENDED`` is frozen in the repo before the final
  run; until then the recommended arms are not generated.

Pure: no I/O, so every rule here is unit-tested directly.
"""
from __future__ import annotations

import copy
import hashlib
import re
from dataclasses import dataclass, field

# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
PUBLISHED_SCENARIOS = ("traj_code_openhands", "traj_code_long", "traj_code_sweagent",
                       "traj_support", "traj_mcp_task_tools", "traj_mcp_all_tools",
                       "traj_longmem")

# Workload classes for the recommended settings. The proxy is configured per tenant, so a
# setting can be recommended for one kind of traffic and not another; history compaction
# failed the coding check at 25% on 2026-12-01 and is only a candidate for conversations.
SCENARIO_CLASS = {"traj_longmem": "chat"}
DEFAULT_CLASS = "agent"


def scenario_class(profile: str) -> str:
    return SCENARIO_CLASS.get(profile, DEFAULT_CLASS)


# Scenarios with this many requests or fewer get a second direct answer on EVERY request,
# the rest on a quarter, so the quality rule has pairs to work with where samples are small.
SMALL_SCENARIO_REQUESTS = 60
SECOND_ANSWER_SHARE_LARGE = 0.25

# Step arms take a seeded half of the sessions of the scenarios this large (direct prompt
# tokens), to keep the bill inside the cap. The whole-mix arms take everything.
HALF_SAMPLE_ABOVE_TOKENS = 3_000_000
HALF_SAMPLE_SHARE = 0.5

# The probe sent before an arm runs a scenario: the final checkpoint of this many sessions.
PROBE_SESSIONS = 5


# --------------------------------------------------------------------------- #
# Steps
# --------------------------------------------------------------------------- #
# Dispositions:
#   arm          a one-step tenant, offered every published scenario
#   cache_arm    the answer cache: its own two-pass procedure on one scenario, never blended
#   not_measured cannot be measured honestly in a replay of recorded sessions
#   not_credited changes output or reasoning tokens only, not what is sent
#   no_arm       acts, but cannot be isolated in this design
#   excluded     not a token-saving step
@dataclass(frozen=True)
class Step:
    code: str
    config_key: str
    name: str
    disposition: str
    reason: str = ""
    metric: str = ""
    in_blend: str = ""


STEPS = {s.code: s for s in (
    Step("G00", "rate_limit", "rate limit", "excluded",
         "a throttle on request rate, not a saving"),
    Step("G01", "G1_compression", "prompt compression", "arm", metric="input",
         in_blend="via defaults"),
    Step("G02", "G2_template_registry", "template registry", "excluded",
         "read-only: it observes prompts and never edits them"),
    Step("G03", "G3_doc_pipeline", "document pipeline", "excluded",
         "document ingestion, not a request step"),
    Step("G04", "G4_bypass", "rules bypass", "not_measured",
         "the shipped rule has no backend, and the saving is whatever share of traffic an "
         "operator's own rule answers, so no public data shows it", metric="calls avoided"),
    Step("G05", "G5_cache", "answer cache", "cache_arm",
         "an instrument: what one full repeat of a request saves; a real saving is that "
         "times the caller's repeat rate", metric="billed tokens, two passes"),
    Step("G06", "G6_routing", "routing", "no_arm",
         "it changes which model answers, not how many tokens are sent, and has nothing to "
         "route down to when the request already names the cheapest model", metric="cost"),
    Step("G07", "G7_retrieval", "retrieval", "not_measured",
         "it needs a seeded corpus and an assumed 'what you would have sent' prompt, so "
         "there is no honest direct arm"),
    Step("G08", "G8_tools", "tool loading", "arm",
         "acts only on tools listed in a registry; no recommended variant, since a "
         "registry written for these sessions would be fitted to the test",
         metric="input", in_blend="via defaults"),
    Step("G09", "G9_context_schema", "context schema", "not_measured",
         "ships off, and nothing in public data triggers it"),
    Step("G10", "G10_memory", "history compaction", "arm",
         "does nothing at the shipped share (0%); its recommended arm runs at the "
         "calibrated share", metric="input incl. summary calls", in_blend="via recommended"),
    Step("G11", "G11_output", "output format", "not_credited",
         "changes output tokens only"),
    Step("G12", "G12_reasoning", "reasoning budget", "not_credited",
         "acts on reasoning models only"),
    Step("G13", "G13_batch", "batching and tables", "not_measured",
         "its batch lane defers the answer, so there is no pair to compare"),
    Step("G14", "G14_tool_output", "tool output", "excluded",
         "acts only on results of tools the proxy ran itself (backlog #49)"),
    Step("G15", "G15_server_compute", "server compute", "excluded",
         "only runs the tools context reuse injects"),
    Step("G16", "G16_agent_arch", "agent limits", "arm", metric="input",
         in_blend="via defaults"),
    Step("G17", "G17_loop", "loop control", "excluded",
         "inert without a caller workflow id"),
    Step("G18", "G18_observability", "observability", "excluded",
         "reporting only: it records what the other steps did"),
    Step("G19", "G19_headroom", "structured pruning", "arm", metric="input",
         in_blend="via defaults"),
    Step("G20", "g20_prompt_optimizer", "prompt optimiser", "excluded",
         "needs templates learned offline"),
    Step("G21", "G21_cache_alignment", "cache alignment", "no_arm",
         "arms share the provider's prompt cache, so it cannot be isolated; it stays with "
         "the provider-cache workload", metric="cost"),
    Step("G22", "g22_deduplication", "deduplication", "arm", metric="input",
         in_blend="via defaults"),
    Step("G23", "G23_streaming_compression", "streaming", "excluded",
         "it measures and changes nothing"),
    Step("G24", "G24_adaptive_bypass", "adaptive bypass", "excluded",
         "plumbing; neutralised in every arm"),
    Step("G25", "G25_adaptive_reasoning", "adaptive reasoning", "not_credited",
         "acts on reasoning models only and needs routing's tier"),
    Step("G26", "G26_context_budget", "context budget", "not_measured",
         "cannot act on this data at its shipped trigger: the largest published request is "
         "106,159 tokens and the trigger is at least 108,582, 85% of the proxy's own window "
         "table; lowering the trigger to fit the data would be a setting tuned to the test",
         metric="input incl. summary calls"),
    Step("G27", "G27_multimodal", "multimodal", "excluded",
         "a reserved slot: it does nothing in this release"),
    Step("G28", "G28_ccr", "context reuse", "not_measured",
         "a replay cannot fetch a reference back"),
    Step("G29", "G29_pii_redaction", "PII redaction", "excluded",
         "trust and safety; on in every arm"),
    Step("G30", "G30_guardrails", "injection guardrails", "excluded",
         "trust and safety; on in every arm"),
    Step("G31", "G31_context_trust", "context trust", "excluded",
         "trust and safety; on in every arm"),
    Step("G32", "G32_tool_eligibility", "tool eligibility", "excluded",
         "trust and safety; on in every arm"),
)}

ARM_STEPS = tuple(c for c, s in STEPS.items() if s.disposition == "arm")
CACHE_STEP = "G05"

# The optimisation groups the control arm switches off: G01-G28 except observability. Rate
# limiting and trust and safety stay as shipped in every arm.
CONTROL_OFF = tuple(s.config_key for c, s in STEPS.items()
                    if c not in ("G00", "G18") and int(c[1:]) <= 28)
SAVINGS_GROUPS = tuple(c for c in STEPS if c not in ("G00", "G18") and int(c[1:]) <= 28)

# The adaptive-bypass rules file is operator-learned local state (untracked). Every arm,
# defaults included, points away from it, so a local rule cannot move a measured number.
NO_BYPASS_RULES_FILE = "config/benchmark-no-adaptive-bypass-rules.yaml"

# --------------------------------------------------------------------------- #
# Recommended settings
# --------------------------------------------------------------------------- #
# Tried on the calibration sets, on top of the default config. A candidate enters the
# recommended profile of a class only if the calibration rule passes on every workload of
# that class.
CANDIDATES = {
    "g10-25": {"G10_memory": {"compact_pct": 25}},
    "g10-50": {"G10_memory": {"compact_pct": 50}},
    "g01u": {"G1_compression": {"compress_user_messages": True}},
}
# User-message compression is not a long-chat candidate: on a 100K-token chat it took a median
# 823 s per request through the proxy against 12 s direct (calibration, 2026-12-02), so it
# could not be recommended to anyone whatever its quality. It stays a candidate for agents.
CLASS_CANDIDATES = {"chat": ("g10-25", "g10-50"), "agent": ("g01u",)}

# FROZEN before the final run. {class: [candidate, ...]}; None until calibration has run.
# Calibration 2026-12-02 (deepseek-v4.1-flash via OpenRouter; run calibrate-1e74c56cb46b):
# no candidate held quality. History compaction at 25% on long chat: 5 requests failed only
# through the proxy against 0, p=0.06; at 50%: 9 against 0, p=0.004. User-message
# compression for agents: tool agents 8 against 0, p=0.008. So the recommended settings
# are the default install for both classes, and the final run has no recommended arm.
RECOMMENDED: dict | None = {"chat": [], "agent": []}
RECOMMENDED_NOTE = ("No candidate setting held quality in calibration, so the recommended "
                    "settings are the default install.")


def combos(cls: str) -> list:
    """The combined profiles of a class: one history share at most, plus every other
    candidate. Single-candidate classes have none (the candidate is the profile)."""
    names = CLASS_CANDIDATES[cls]
    history = [n for n in names if n.startswith("g10-")]
    rest = [n for n in names if not n.startswith("g10-")]
    if not history:
        return [tuple(rest)] if len(rest) > 1 else []
    if not rest:
        return []                  # history shares are alternatives, never combined
    return [tuple([h] + rest) for h in history]


def merge_settings(names) -> dict:
    out: dict = {}
    for n in names:
        for key, values in CANDIDATES[n].items():
            out.setdefault(key, {}).update(values)
    return out


# --------------------------------------------------------------------------- #
# Arms
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Arm:
    name: str                  # the label calls are logged under
    kind: str                  # control | step | cache | defaults | recommended | candidate
    tenant: str = ""           # one tenant for every scenario, or ...
    tenants: tuple = ()        # ... ((profile, tenant), ...) for a per-class arm
    step: str = ""             # the step a one-step arm exists to measure
    scenarios: tuple = ()      # empty = every scenario of the stage's dataset ...
    classes: tuple = ()        # ... or only those of these workload classes
    passes: int = 1
    sessions_per_scenario: int = 0      # 0 = the stage's sample
    probe: bool = False        # send the seeded probe before running a scenario
    switches: tuple = (("x_no_cache", True), ("x_jit_retrieval", False))
    settings: tuple = ()       # ((config_key, settings), ...) for candidate / recommended arms

    def tenant_for(self, profile: str) -> str:
        return dict(self.tenants).get(profile, self.tenant)

    def offered(self, available) -> list:
        """The scenarios of ``available`` this arm is offered, in the given order."""
        out = [p for p in available if not self.scenarios or p in self.scenarios]
        if self.classes:
            out = [p for p in out if scenario_class(p) in self.classes]
        return out

    def x_controls(self) -> dict:
        return dict(self.switches)

    @property
    def headline(self) -> bool:
        return self.kind in ("defaults", "recommended")


TENANT_PREFIX = "bench-"
_TENANT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")


def tenant_id(name: str) -> str:
    tid = TENANT_PREFIX + name.lower()
    if not _TENANT_RE.match(tid):
        raise ValueError(f"{tid!r} is not a valid tenant id")
    return tid


CACHE_SWITCHES = (("x_cache_semantic", False), ("x_jit_retrieval", False))


def _recommended_arms(recommended: dict | None) -> list:
    """No arm when no class recommends anything: it would replay the default install."""
    if not recommended or not any(recommended.values()):
        return []
    tenants = tuple((p, tenant_id(f"rec-{scenario_class(p)}")) for p in PUBLISHED_SCENARIOS)
    arms = [Arm("recommended", "recommended", tenants=tenants,
                settings=tuple(sorted((cls, tuple(names)) for cls, names in recommended.items())))]
    # A step-recommended arm: control plus the step at its recommended setting, offered
    # only the scenarios of a class whose profile holds that setting.
    for cls, names in sorted(recommended.items()):
        history = [n for n in names if n.startswith("g10-")]
        if history:
            arms.append(Arm(f"step-G10-rec-{cls}", "step", tenant=tenant_id(f"g10-rec-{cls}"),
                            step="G10", probe=True, classes=(cls,),
                            settings=_freeze(CANDIDATES[history[0]])))
    return arms


def arms(stage: str, recommended: dict | None = None) -> list:
    """The arms of a stage, in the order they run (priority order: if the cap is reached,
    the last ones are the ones not run). ``recommended`` defaults to the frozen setting."""
    recommended = RECOMMENDED if recommended is None else recommended
    control = Arm("control", "control", tenant=tenant_id("ctl"), sessions_per_scenario=5)
    defaults = Arm("defaults", "defaults", tenant=tenant_id("def"))
    cache = Arm("step-G05", "cache", tenant=tenant_id("g05"), step="G05",
                scenarios=("traj_support",), passes=2, switches=CACHE_SWITCHES)
    step = {c: Arm(f"step-{c}", "step", tenant=tenant_id(c.lower()), step=c, probe=True)
            for c in ARM_STEPS}
    if stage == "calibrate":
        # Control first: its check must hold before any candidate is paid for.
        out = [Arm("control", "control", tenant=tenant_id("ctl"), sessions_per_scenario=2)]
        for cls, names in CLASS_CANDIDATES.items():
            for n in names:
                out.append(Arm(f"cand-{cls}-{n}", "candidate", tenant=tenant_id(f"cal-{cls}-{n}"),
                               settings=_freeze(merge_settings([n])), classes=(cls,)))
            for combo in combos(cls):
                out.append(Arm(f"cand-{cls}-" + "+".join(combo), "candidate",
                               tenant=tenant_id(f"cal-{cls}-" + "-".join(combo)),
                               settings=_freeze(merge_settings(combo)), classes=(cls,)))
        return out
    rec = _recommended_arms(recommended)
    headline = [a for a in rec if a.kind == "recommended"]
    rec_steps = [a for a in rec if a.kind == "step"]
    if stage in ("quick", "final"):
        # Priority order. Defaults first, so it is the first proxy arm on every session and
        # its pairing with the direct arm's cache readings is clean. The steps expected to do
        # nothing (G22, G08, G10 at the shipped share) come last.
        return ([defaults] + headline + [control, cache, step["G16"], step["G19"]]
                + rec_steps + [step["G01"], step["G22"], step["G08"], step["G10"]])
    raise ValueError(f"unknown stage {stage!r}")


def _freeze(settings: dict) -> tuple:
    return tuple(sorted((k, tuple(sorted(v.items()))) for k, v in settings.items()))


def all_tenant_arms() -> list:
    """Every arm of every stage, for the tenants block (one pin serves all stages)."""
    seen, out = set(), []
    for stage in ("calibrate", "final"):
        for a in arms(stage):
            if a.name not in seen:
                seen.add(a.name)
                out.append(a)
    return out


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
def _settings_dict(settings) -> dict:
    out = {}
    for key, values in settings:
        out[key] = dict(values)
    return out


def control_overlay() -> dict:
    return {key: {"enabled": False} for key in CONTROL_OFF}


def overlay_for(arm: Arm, profile: str | None = None) -> dict | None:
    """The ``tenants.<id>.groups`` block of an arm's tenant (for one scenario of a per-class
    arm). None means no overlay: the tenant runs the base (pinned) config."""
    if arm.kind == "defaults":
        return None
    if arm.kind == "control":
        return control_overlay()
    if arm.kind in ("step", "cache"):
        o = control_overlay()
        key = STEPS[arm.step].config_key
        o[key] = {"enabled": True, **_settings_dict(arm.settings).get(key, {})}
        return o
    if arm.kind == "candidate":
        return {k: dict(v) for k, v in _settings_dict(arm.settings).items()}
    if arm.kind == "recommended":
        names = dict(arm.settings).get(scenario_class(profile or DEFAULT_CLASS), ())
        return merge_settings(names)
    raise ValueError(f"unknown arm kind {arm.kind!r}")


def tenants_block(arm_list=None) -> dict:
    """``tenants:`` for config.yaml: one entry per arm tenant that differs from the base."""
    out = {}
    for a in arm_list if arm_list is not None else all_tenant_arms():
        pairs = ([(p, t) for p, t in a.tenants] if a.tenants else [(None, a.tenant)])
        for profile, tid in pairs:
            o = overlay_for(a, profile)
            if o:
                out[tid] = {"groups": copy.deepcopy(o)}
    return out


def expected_enable_map(base_groups: dict, overlay: dict | None, rate_limit=None) -> dict:
    """What ``GET /v1/groups`` must return for a tenant: the base config's ``enabled``
    values with the tenant overlay applied, plus the top-level rate limit."""
    out = {}
    for key, block in (base_groups or {}).items():
        out[key] = block.get("enabled") if isinstance(block, dict) else None
    for key, block in (overlay or {}).items():
        if isinstance(block, dict) and "enabled" in block:
            out[key] = block["enabled"]
    if isinstance(rate_limit, dict):
        out["rate_limit"] = rate_limit.get("enabled", False)
    return out


def config_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
