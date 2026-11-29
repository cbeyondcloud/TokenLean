"""Worker presets for delegated calls (#180 Phase 3).

A team stores a named preset once: instructions, model and, optionally, temperature. A
caller sends ``X-Preset: <name>`` and the proxy fills those in, so a coding-agent plugin
(or any other delegating client) need not carry the instructions or know the model.

Config: ``delegation.presets`` — a list of ``{name, team?, model, temperature?,
instructions}``. Per tenant it arrives through ``TenantConfigLoader``; lists are replaced,
never merged, so a tenant's list replaces the global one.

Resolved once at pipeline entry, after the tenant, team and operator overlays and before
the provider adapter, so every later stage (rate limit, guardrails, cache key, routing)
sees an ordinary request. No ``X-Preset`` header → nothing changes.
"""
import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

NAME_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_INSTRUCTIONS_CHARS = 8000
MAX_PRESETS = 50

# Warn once per invalid entry; bounded so a misconfigured tenant cannot grow it forever.
_WARNED: set = set()
_WARNED_CAP = 256


class PresetNotFoundError(Exception):
    """The caller named a preset its tenant and team do not have: answered 400, no
    provider call, never run without the instructions the caller asked for."""

    def __init__(self, name: str):
        super().__init__(f"preset {name!r} is not configured for this tenant")
        self.name = name


def validate_preset(entry: Any) -> Optional[str]:
    """Return why ``entry`` is not a valid preset, or None when it is."""
    if not isinstance(entry, dict):
        return "a preset must be an object"
    name = entry.get("name")
    if not isinstance(name, str) or not NAME_RE.match(name):
        return "name must be 1-64 characters of letters, digits, '.', '_' or '-'"
    model = entry.get("model")
    if not isinstance(model, str) or not model.strip():
        return f"preset {name!r}: model is required"
    instructions = entry.get("instructions")
    if not isinstance(instructions, str) or not instructions.strip():
        return f"preset {name!r}: instructions are required"
    if len(instructions) > MAX_INSTRUCTIONS_CHARS:
        return f"preset {name!r}: instructions exceed {MAX_INSTRUCTIONS_CHARS} characters"
    team = entry.get("team")
    if team is not None and (not isinstance(team, str) or not team.strip()):
        return f"preset {name!r}: team must be a non-empty string when given"
    if "temperature" in entry and entry["temperature"] is not None:
        t = entry["temperature"]
        if isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 <= t <= 2:
            return f"preset {name!r}: temperature must be a number from 0 to 2"
    return None


def _warn_once(key: str, msg: str) -> None:
    if key in _WARNED:
        return
    if len(_WARNED) < _WARNED_CAP:
        _WARNED.add(key)
    logger.warning(msg)


def configured_presets(config: Dict[str, Any], tenant_id: str = "") -> List[Dict[str, Any]]:
    """The valid presets in ``config`` (invalid entries skipped with a WARNING)."""
    raw = ((config or {}).get("delegation") or {}).get("presets") or []
    if not isinstance(raw, list):
        _warn_once(f"{tenant_id}:not-a-list", f"delegation.presets for tenant {tenant_id!r} "
                   "is not a list; no presets are available")
        return []
    out = []
    for entry in raw[:MAX_PRESETS]:
        why = validate_preset(entry)
        if why:
            _warn_once(f"{tenant_id}:{why}", f"delegation.presets for tenant {tenant_id!r}: "
                       f"{why}; entry skipped")
            continue
        out.append(entry)
    return out


def find_preset(presets: List[Dict[str, Any]], name: str, team: str) -> Optional[Dict[str, Any]]:
    """A preset for this team first, then one with no team. Last entry wins on a duplicate."""
    team_match = shared = None
    for p in presets:
        if p.get("name") != name:
            continue
        if p.get("team"):
            if team and p["team"] == team:
                team_match = p
        else:
            shared = p
    return team_match or shared


def apply_preset(ctx) -> Optional[str]:
    """Apply the preset the caller named, if any. Returns the preset name or None.

    Raises ``PresetNotFoundError`` for a name this tenant and team do not have.
    """
    name = (ctx.params or {}).get("x_preset")
    if name is None:
        return None
    name = str(name).strip()
    if not name:
        return None
    preset = find_preset(configured_presets(ctx.config, ctx.tenant_id or ""), name,
                         getattr(ctx, "team", "") or "")
    if preset is None:
        raise PresetNotFoundError(name)

    system = {"role": "system", "content": preset["instructions"]}
    # In both lists: the baseline must count text the proxy added, or every later
    # group's saving reads low against a prompt the caller never sent.
    ctx.messages = [system] + list(ctx.messages or [])
    ctx.original_messages = [dict(system)] + list(ctx.original_messages or [])
    ctx.model = preset["model"]
    ctx.routed_model = preset["model"]
    ctx.params.pop("_model_defaulted", None)
    if preset.get("temperature") is not None:
        ctx.params["temperature"] = preset["temperature"]
    tags = dict(ctx.usage_tags or {})
    tags["preset"] = name
    ctx.usage_tags = tags
    logger.info("[%s] preset %r applied (model=%s, team=%s)", ctx.request_id, name,
                preset["model"], preset.get("team") or "-")
    return name
