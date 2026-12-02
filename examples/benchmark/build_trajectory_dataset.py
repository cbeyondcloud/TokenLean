#!/usr/bin/env python3
"""Build the recorded-agent-session dataset for ``run_ab.py --workload trajectories``.

Every session comes from a public dataset of agent trajectories, fetched at a pinned
revision and normalised to OpenAI chat format. Nothing here is written by us: the system
prompts, tool definitions, tool results and conversations are the datasets' own. The
datasets, revisions and licences are in ``SOURCES`` below and in ``DATA_LICENSES.md``.

The built file is large and is NOT checked in. What is checked in is the manifest
(``trajectory_manifest.json``): each source's revision, the sessions selected, their
checkpoints and token counts, and the sha256 of the built file, so a rebuild can be
verified byte for byte (``--check``).

    pip install pyarrow huggingface_hub tiktoken pyyaml
    python examples/benchmark/build_trajectory_dataset.py            # build + write manifest
    python examples/benchmark/build_trajectory_dataset.py --check    # rebuild, compare sha256

Selection is seeded and deterministic. Sessions are chosen on public outcome labels only
(resolved / reward), never on anything this benchmark measures.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
# Build and run outputs live under temp/, which the repo already ignores.
OUT = HERE / "temp" / "trajectory_dataset.jsonl"
MANIFEST = HERE / "trajectory_manifest.json"
DEFAULT_CACHE = REPO / "temp" / "trajectory_cache"
SEED = 20261130

# Sizes are counted with the gpt-4o tokenizer (see count_tokens) against a 128,000-token
# window (gpt-4o-mini).
#   STANDARD_MAX  the ordinary coding scenarios take sessions up to this size.
#   LONG_BAND     the long-session coding scenario takes sessions in this band. Its top is
#                 set by what a request can actually be: a gateway may refuse a request on
#                 its OWN estimate of the size, and OpenRouter's estimate for these
#                 code-heavy sessions ran about 24% above this count (2026-11-30: a session
#                 counted here at 111,700 tokens was refused as "about 138,701"). 95,000
#                 here is about 118,000 there, which leaves room for tools and the answer.
#   WINDOW_MAX    upper bound for the long-chat scenario, whose text the gateway counts
#                 the same as this tokenizer does.
STANDARD_MAX = 80_000
LONG_BAND = (80_000, 95_000)
WINDOW_MAX = 120_000

SOURCES = {
    "openhands": {
        "dataset": "nebius/SWE-rebench-openhands-trajectories", "host": "huggingface",
        "revision": "35455389ab51bf5e2306bfd436ef72d0f98bf882", "license": "CC-BY-4.0",
        "files": ["trajectories.parquet (row groups in order, until both sets are full)",
                  "tools.json"],
        "note": "OpenHands coding-agent sessions on SWE-rebench tasks; resolved sessions only.",
    },
    "swesmith": {
        "dataset": "SWE-bench/SWE-smith-trajectories", "host": "huggingface",
        "revision": "08e109b4a59eaeebf80e4675cd125d42e7ac99a4", "license": "MIT",
        "files": ["data/tool-00004-of-00008.parquet"],
        "note": "SWE-agent sessions that use native tool calls (many in this set write calls "
                "as text and are left out); resolved sessions only.",
    },
    "sweagent_tools": {
        "dataset": "SWE-agent/SWE-agent", "host": "github",
        "revision": "3ea751c087f32b16e039a2233dd6eefecef325d5", "license": "MIT",
        "files": ["tools/edit_anthropic/config.yaml", "tools/submit/config.yaml",
                  "sweagent/tools/commands.py (the `bash` tool, transcribed)"],
        "note": "Tool definitions the SWE-agent sessions were recorded with.",
    },
    "taubench": {
        "dataset": "sierra-research/tau-bench", "host": "github",
        "revision": "59a200c6d575d595120f1cb70fea53cef0632f6b", "license": "MIT",
        "files": ["historical_trajectories/gpt-4o-retail.json",
                  "historical_trajectories/gpt-4o-airline.json",
                  "tau_bench/envs/{retail,airline}/tools/*.py"],
        "note": "Customer-support tool-agent episodes with a policy system prompt; "
                "reward-1 episodes only, one per task.",
    },
    "toucan": {
        "dataset": "Agent-Ark/Toucan-1.5M", "host": "huggingface",
        "revision": "0df3cf37f2abefb380370cfb02eabea2a35ae782", "license": "Apache-2.0",
        "files": ["Kimi-K2/train-00003-of-00040.parquet"],
        "note": "Tool-use sessions run against real MCP servers, each with the servers' own "
                "tool definitions. The user questions are LLM-written; tool calls and "
                "results are real.",
    },
    "longmemeval": {
        "dataset": "xiaowu0162/longmemeval-cleaned", "host": "huggingface",
        "revision": "98d7416c24c778c2fee6e6f3006e7a073259d48f", "license": "MIT",
        "files": ["longmemeval_s_cleaned.json"],
        "note": "Long multi-session chat histories, each followed by one question with a "
                "gold answer. Abstention questions are left out. Not selected by size.",
    },
}

# scenario profile -> (source, sessions wanted, description)
SCENARIOS = {
    "traj_code_openhands": ("openhands", 40, "Coding agent (OpenHands)"),
    "traj_code_long": ("openhands", 20, "Coding agent, long sessions of 80K-95K tokens (OpenHands)"),
    "traj_code_sweagent": ("swesmith", 40, "Coding agent (SWE-agent)"),
    "traj_support": ("taubench", 60, "Customer-support tool agent with a policy prompt"),
    "traj_mcp_task_tools": ("toucan", 60, "MCP tool agent, the task's own servers' tools"),
    "traj_mcp_all_tools": ("toucan", 60, "MCP tool agent, a 128-tool catalogue exposed"),
    "traj_longmem": ("longmemeval", 40, "Long-conversation memory question"),
}
# Samples for choosing the shipped history-compaction share (G10 compact_pct). They are the
# sessions that come NEXT in each source's seeded order after the published ones, so they
# cannot overlap what is published: `calibration` picks the level, `heldout` confirms it.
CALIBRATION_SIZES = {"traj_longmem": 30, "traj_code_openhands": 10, "traj_code_sweagent": 10}
SETS = ("published", "calibration", "heldout")


def pick_set(sessions_in_seeded_order: list, profile: str, which: str) -> list:
    """The slice of one scenario's seeded order that belongs to ``which``."""
    published = SCENARIOS[profile][1]
    size = CALIBRATION_SIZES[profile]
    start = {"published": 0, "calibration": published, "heldout": published + size}[which]
    stop = start + (published if which == "published" else size)
    return sessions_in_seeded_order[start:stop]


def build_set(cache: Path, which: str) -> list:
    """The calibration or held-out sessions, with the published ones checked to be first."""
    want = {p: SCENARIOS[p][1] + 2 * n for p, n in CALIBRATION_SIZES.items()}
    openhands, _long = build_openhands(cache, want["traj_code_openhands"], 0)
    ordered = {"traj_code_openhands": openhands,
               "traj_code_sweagent": build_swesmith(cache, want["traj_code_sweagent"]),
               "traj_longmem": build_longmem(cache, want["traj_longmem"])}
    published = json.loads(MANIFEST.read_text(encoding="utf-8"))["scenarios"]
    out = []
    for profile, sessions in ordered.items():
        if len(sessions) < want[profile]:
            raise RuntimeError(f"{profile}: only {len(sessions)} sessions, need {want[profile]}")
        first = {s["session_id"] for s in pick_set(sessions, profile, "published")}
        if first != {s["session_id"] for s in published[profile]["selected"]}:
            raise RuntimeError(f"{profile}: the seeded order no longer starts with the published "
                               "sessions, so the other sets cannot be shown to be disjoint")
        out += pick_set(sessions, profile, which)
    order = list(SCENARIOS)
    out.sort(key=lambda s: (order.index(s["profile"]), s["session_id"]))
    return out


# Calibration sets for the per-step benchmark's tool-agent scenarios (`step_workload.py`):
# the sessions that come next in each source's seeded order after the published ones. Kept
# apart from CALIBRATION_SIZES, so the history-compaction sets, the published set and their
# hashes are unchanged, and written to a file of their own.
STEP_CALIBRATION_SIZES = {"traj_support": 10, "traj_mcp_task_tools": 10, "traj_mcp_all_tools": 10}
STEP_CALIBRATION_OUT = OUT.parent / "step_calibration_extra.jsonl"


def build_step_calibration(cache: Path) -> list:
    """The next sessions after the published ones, checked to be disjoint from them."""
    extra = STEP_CALIBRATION_SIZES
    support = build_taubench(cache, SCENARIOS["traj_support"][1] + extra["traj_support"])
    own, wide = build_toucan(cache, SCENARIOS["traj_mcp_task_tools"][1]
                             + max(extra["traj_mcp_task_tools"], extra["traj_mcp_all_tools"]))
    published = json.loads(MANIFEST.read_text(encoding="utf-8"))["scenarios"]
    out = []
    for profile, sessions in (("traj_support", support), ("traj_mcp_task_tools", own),
                              ("traj_mcp_all_tools", wide)):
        pub = {s["session_id"] for s in published[profile]["selected"]}
        ids = [s["session_id"] for s in sessions]
        if not pub <= set(ids):
            raise RuntimeError(f"{profile}: the seeded order no longer contains the published "
                               "sessions, so the new set cannot be shown to be disjoint")
        new = [s for s in sessions if s["session_id"] not in pub][:extra[profile]]
        if len(new) < extra[profile]:
            raise RuntimeError(f"{profile}: only {len(new)} sessions past the published ones")
        out += new
    order = list(SCENARIOS)
    out.sort(key=lambda s: (order.index(s["profile"]), s["session_id"]))
    return out


# The most tool definitions one request may carry on the model this is run with (OpenAI
# rejects more than 128), so it is the largest catalogue a direct call can send at all.
MCP_CATALOGUE_SIZE = 128
_TOOL_NAME = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

LONGMEM_SYSTEM = (
    "You are a helpful assistant. The conversation so far is this user's chat history with "
    "you across several sessions; each session starts with its date. Answer the user's last "
    "question from that history. Be concise.")

# SWE-agent defines `bash` in code (sweagent/tools/commands.py, BASH_COMMAND), not in a
# tool-bundle YAML. Transcribed from the pinned revision.
SWEAGENT_BASH = {"type": "function", "function": {
    "name": "bash", "description": "runs the given command directly in bash",
    "parameters": {"type": "object", "properties": {
        "command": {"type": "string", "description": "The bash command to execute."}},
        "required": ["command"]}}}


# --------------------------------------------------------------------------- #
# Deterministic helpers
# --------------------------------------------------------------------------- #
def seeded_order(ids, seed: int = SEED, salt: str = "") -> list:
    """A stable pseudo-random order of ids, independent of input order and platform."""
    return sorted(ids, key=lambda i: hashlib.sha256(f"{seed}:{salt}:{i}".encode()).hexdigest())


def text_of(content) -> str:
    """Message content as a plain string (the datasets mix strings and text-part lists)."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


def clean_tool_calls(tcs) -> list:
    out = []
    for n, tc in enumerate(tcs or []):
        fn = tc.get("function") or {}
        args = fn.get("arguments")
        if not isinstance(args, str):
            args = json.dumps(args if args is not None else {})
        out.append({"id": tc.get("id") or f"call_{n}", "type": "function",
                    "function": {"name": fn.get("name") or "", "arguments": args}})
    return out


def assistant_steps(messages: list) -> list:
    return [i for i, m in enumerate(messages) if m["role"] == "assistant"]


def pick_checkpoints(messages: list, quantiles=(0.25, 0.5, 0.75, 1.0)) -> list:
    """Message indices of the assistant steps to replay, evenly spaced through the session.

    The session's LAST assistant step is left out when there is more than one: it is the
    hand-off ("finish", "submit", a closing reply), which any arm reproduces, so grading it
    would count the easiest step of every session at the session's largest prompt."""
    steps = assistant_steps(messages)
    if len(steps) > 1:
        steps = steps[:-1]
    picked = []
    for q in quantiles:
        idx = steps[max(0, min(len(steps) - 1, int(round(q * len(steps))) - 1))]
        if idx not in picked and messages[idx - 1]["role"] in ("user", "tool"):
            picked.append(idx)
    return picked


_ENC = None


def count_tokens(messages: list, tools: list) -> int:
    """Prompt tokens of a request, counted with the gpt-4o family tokenizer plus the chat
    format's per-message overhead. Close to the provider's own count, not identical."""
    global _ENC
    if _ENC is None:
        import tiktoken
        _ENC = tiktoken.get_encoding("o200k_base")
    n = 3
    for m in messages:
        n += 4 + len(_ENC.encode(text_of(m.get("content")), disallowed_special=()))
        for tc in m.get("tool_calls") or []:
            n += 8 + len(_ENC.encode(tc["function"]["name"] + tc["function"]["arguments"],
                                     disallowed_special=()))
    if tools:
        n += len(_ENC.encode(json.dumps(tools), disallowed_special=()))
    return n


def valid_session(messages: list, tools: list) -> bool:
    """Every tool result answers a call in the turn before it, and every tool name the
    session calls is defined: a provider rejects anything else."""
    names = {t["function"]["name"] for t in tools}
    open_ids: set = set()
    for m in messages:
        if m["role"] == "assistant":
            open_ids = {tc["id"] for tc in m.get("tool_calls") or []}
            if any(tc["function"]["name"] not in names for tc in m.get("tool_calls") or []):
                return False
        elif m["role"] == "tool":
            if m.get("tool_call_id") not in open_ids:
                return False
    return bool(tools) and all(_TOOL_NAME.match(n) for n in names)


def native_tool_calls(messages: list) -> bool:
    """True when the session really calls its tools through the tool-call field.

    Some function-calling-format datasets hold sessions where the model wrote each call as
    TEXT (``<function=bash>...``) and the result came back as a user turn. Replaying one
    with ``tools`` attached is not the request such an agent sends, and its recorded steps
    all parse as plain replies, so the quality check would have nothing to compare. Every
    assistant step but the last must carry a tool call, and none may spell one out."""
    steps = [m for m in messages if m["role"] == "assistant"]
    return (bool(steps) and all(m.get("tool_calls") for m in steps[:-1])
            and not any("<function=" in text_of(m.get("content")) for m in steps))


def make_session(profile: str, sid: str, source: dict, messages: list, tools: list,
                 checkpoints: list, max_tokens: int = 1024, gold_answer=None) -> dict:
    s = {"profile": profile, "session_id": sid, "source": source, "max_tokens": max_tokens,
         "checkpoints": checkpoints, "tools": tools, "messages": messages,
         "prompt_tokens": [count_tokens(messages[:i], tools) for i in checkpoints]}
    if gold_answer is not None:
        s["gold_answer"] = gold_answer
    return s


# --------------------------------------------------------------------------- #
# Normalisers (pure: dataset rows in, OpenAI chat messages out)
# --------------------------------------------------------------------------- #
def normalise_openhands(trajectory: list) -> list:
    out = []
    for m in trajectory:
        role = m.get("role")
        if role == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id"),
                        "content": text_of(m.get("content"))})
        elif role == "assistant":
            msg = {"role": "assistant", "content": text_of(m.get("content"))}
            tcs = clean_tool_calls(m.get("tool_calls"))
            if tcs:
                msg["tool_calls"] = tcs
            out.append(msg)
        else:
            out.append({"role": role, "content": text_of(m.get("content"))})
    return out


def normalise_swesmith(messages: list) -> list:
    out = []
    for m in messages:
        role = m.get("role")
        if role == "tool":
            ids = m.get("tool_call_ids") or [m.get("tool_call_id")]
            out.append({"role": "tool", "tool_call_id": ids[0],
                        "content": text_of(m.get("content"))})
        elif role == "assistant":
            msg = {"role": "assistant", "content": text_of(m.get("content"))}
            tcs = clean_tool_calls(m.get("tool_calls"))
            if tcs:
                msg["tool_calls"] = tcs
            out.append(msg)
        else:
            out.append({"role": role, "content": text_of(m.get("content"))})
    return out


def normalise_taubench(traj: list) -> list:
    out = []
    for m in traj:
        role = m.get("role")
        if role == "tool":
            out.append({"role": "tool", "tool_call_id": m.get("tool_call_id"),
                        "content": text_of(m.get("content"))})
        elif role == "assistant":
            msg = {"role": "assistant", "content": text_of(m.get("content"))}
            tcs = clean_tool_calls(m.get("tool_calls"))
            if tcs:
                msg["tool_calls"] = tcs
            out.append(msg)
        else:
            out.append({"role": role, "content": text_of(m.get("content"))})
    return out


def normalise_toucan(messages: list) -> list:
    """Legacy function-call format to tool calls. The dataset's own system message is a
    model-specific tool declaration; the tools travel in the request's `tools` instead, so
    it is dropped. An assistant's text and the call that follows it are one turn."""
    out, n = [], 0
    for m in messages:
        role = m.get("role")
        if role == "system":
            continue
        if role == "assistant":
            fc = m.get("function_call")
            if out and out[-1]["role"] == "assistant" and not out[-1].get("tool_calls"):
                msg = out[-1]
                msg["content"] = (msg["content"] + "\n" + text_of(m.get("content"))).strip()
            else:
                msg = {"role": "assistant", "content": text_of(m.get("content"))}
                out.append(msg)
            if fc:
                n += 1
                args = fc.get("arguments")
                msg["tool_calls"] = [{"id": f"call_{n}", "type": "function", "function": {
                    "name": fc.get("name") or "",
                    "arguments": args if isinstance(args, str) else json.dumps(args or {})}}]
        elif role == "function":
            out.append({"role": "tool", "tool_call_id": f"call_{n}",
                        "content": text_of(m.get("content"))})
        else:
            out.append({"role": role, "content": text_of(m.get("content"))})
    return out


def normalise_longmem(item: dict) -> list:
    """All sessions as one long chat, each session's first turn stamped with its date, then
    the question. This is what an application without a memory layer sends."""
    out = [{"role": "system", "content": LONGMEM_SYSTEM}]
    for date, session in zip(item["haystack_dates"], item["haystack_sessions"]):
        first = True
        for turn in session:
            content = text_of(turn.get("content"))
            if first:
                content = f"[Session date: {date}]\n{content}"
                first = False
            out.append({"role": turn["role"], "content": content})
    out.append({"role": "user",
                "content": f"Current date: {item['question_date']}\n\n{item['question']}"})
    return out


def sweagent_tool_from_yaml(name: str, spec: dict) -> dict:
    """A SWE-agent tool-bundle entry as an OpenAI function definition."""
    props, required = {}, []
    for arg in spec.get("arguments") or []:
        p = {"type": arg.get("type", "string"), "description": arg.get("description", "")}
        if arg.get("enum"):
            p["enum"] = list(arg["enum"])
        if arg.get("items"):
            p["items"] = arg["items"]
        props[arg["name"]] = p
        if arg.get("required"):
            required.append(arg["name"])
    return {"type": "function", "function": {
        "name": name, "description": (spec.get("docstring") or "").strip(),
        "parameters": {"type": "object", "properties": props, "required": required}}}


def tool_info_from_source(source: str) -> dict:
    """The literal a tau-bench tool returns from ``get_info()``, read from its source
    without running it."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.FunctionDef) and node.name == "get_info":
            for sub in ast.walk(node):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    return ast.literal_eval(sub.value)
    raise ValueError("no get_info() literal found")


# --------------------------------------------------------------------------- #
# Fetching (pinned revisions; cached; network only here)
# --------------------------------------------------------------------------- #
def github_raw(repo: str, sha: str, path: str, cache: Path) -> str:
    dest = cache / "github" / repo.replace("/", "__") / sha[:12] / path
    if not dest.exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        url = f"https://raw.githubusercontent.com/{repo}/{sha}/{path}"
        req = urllib.request.Request(url, headers={"User-Agent": "benchmark-dataset-builder"})
        dest.write_bytes(urllib.request.urlopen(req, timeout=300).read())
    return dest.read_text(encoding="utf-8")


def hf_file(src: dict, filename: str, cache: Path) -> str:
    from huggingface_hub import hf_hub_download
    return hf_hub_download(src["dataset"], filename, repo_type="dataset",
                           revision=src["revision"], cache_dir=str(cache / "hf"))


def _source_ref(key: str, row) -> dict:
    s = SOURCES[key]
    return {"dataset": s["dataset"], "revision": s["revision"], "license": s["license"],
            "row": row}


# --------------------------------------------------------------------------- #
# Scenario builders
# --------------------------------------------------------------------------- #
def build_openhands(cache: Path, want_std: int, want_long: int) -> tuple:
    import pyarrow.parquet as pq
    from huggingface_hub import HfFileSystem
    src = SOURCES["openhands"]
    tools = json.loads(Path(hf_file(src, "tools.json", cache)).read_text(encoding="utf-8"))
    fs = HfFileSystem()
    path = f"datasets/{src['dataset']}@{src['revision']}/trajectories.parquet"
    std, long_ = [], []
    # One row group at a time (each is about 1 GB in memory); later groups are read only
    # until both sets are full.
    with fs.open(path, "rb") as fh:
        pf = pq.ParquetFile(fh)
        for group in range(pf.metadata.num_row_groups):
            if len(std) >= want_std and len(long_) >= want_long:
                break
            table = pf.read_row_group(
                group, columns=["trajectory_id", "resolved", "exit_status", "trajectory"])
            ids = table.column("trajectory_id").to_pylist()
            resolved = table.column("resolved").to_pylist()
            status = table.column("exit_status").to_pylist()
            pos = {tid: i for i, tid in enumerate(ids)}
            for tid in seeded_order([t for t, r, s in zip(ids, resolved, status)
                                     if r == 1 and s == "submit"], salt="openhands"):
                if len(std) >= want_std and len(long_) >= want_long:
                    break
                raw = table.column("trajectory")[pos[tid]].as_py()
                if len(std) >= want_std and sum(
                        len(text_of(m.get("content"))) for m in raw) < 3 * LONG_BAND[0]:
                    continue               # too short for the long set; standard set is full
                messages = normalise_openhands(raw)
                steps = assistant_steps(messages)
                if (len(steps) < 9 or not native_tool_calls(messages)
                        or not valid_session(messages, tools)):
                    continue
                last_graded = steps[-2]
                n = count_tokens(messages[:last_graded], tools)
                ref = _source_ref("openhands", f"{tid} (row group {group})")
                if LONG_BAND[0] < n <= LONG_BAND[1] and len(long_) < want_long:
                    long_.append(make_session("traj_code_long", tid, ref, messages, tools,
                                              [last_graded]))
                elif n <= STANDARD_MAX and len(std) < want_std:
                    cps = pick_checkpoints(messages)
                    if len(cps) == 4:
                        std.append(make_session("traj_code_openhands", tid, ref, messages,
                                                tools, cps))
            del table
    return std, long_


def build_swesmith(cache: Path, want: int) -> list:
    import pyarrow.parquet as pq
    import yaml
    src, tsrc = SOURCES["swesmith"], SOURCES["sweagent_tools"]
    edit = yaml.safe_load(github_raw(tsrc["dataset"], tsrc["revision"],
                                     "tools/edit_anthropic/config.yaml", cache))
    submit = yaml.safe_load(github_raw(tsrc["dataset"], tsrc["revision"],
                                       "tools/submit/config.yaml", cache))
    tools = [SWEAGENT_BASH]
    tools += [sweagent_tool_from_yaml(n, s) for n, s in edit["tools"].items()]
    tools += [sweagent_tool_from_yaml(n, s) for n, s in submit["tools"].items()]
    table = pq.read_table(hf_file(src, "data/tool-00004-of-00008.parquet", cache),
                          columns=["traj_id", "resolved", "messages"])
    ids = table.column("traj_id").to_pylist()
    resolved = table.column("resolved").to_pylist()
    pos = {tid: i for i, tid in enumerate(ids)}
    out = []
    for tid in seeded_order([t for t, r in zip(ids, resolved) if r], salt="swesmith"):
        if len(out) >= want:
            break
        messages = normalise_swesmith(json.loads(table.column("messages")[pos[tid]].as_py()))
        steps = assistant_steps(messages)
        if (len(steps) < 9 or not native_tool_calls(messages)
                or not valid_session(messages, tools)):
            continue
        cps = pick_checkpoints(messages)
        if len(cps) != 4 or count_tokens(messages[:cps[-1]], tools) > STANDARD_MAX:
            continue
        out.append(make_session("traj_code_sweagent", tid, _source_ref("swesmith", tid),
                                messages, tools, cps))
    return out


def build_taubench(cache: Path, want: int) -> list:
    src = SOURCES["taubench"]
    out = []
    for domain, share in (("retail", want // 2), ("airline", want - want // 2)):
        init = github_raw(src["dataset"], src["revision"],
                          f"tau_bench/envs/{domain}/tools/__init__.py", cache)
        modules = re.findall(r"^from \.(\w+) import", init, flags=re.M)
        tools = [tool_info_from_source(github_raw(
            src["dataset"], src["revision"], f"tau_bench/envs/{domain}/tools/{m}.py", cache))
            for m in modules]
        episodes = json.loads(github_raw(
            src["dataset"], src["revision"], f"historical_trajectories/gpt-4o-{domain}.json", cache))
        by_task: dict = {}
        for ep in sorted(episodes, key=lambda e: (e["task_id"], e["trial"])):
            if ep.get("reward") == 1.0:
                by_task.setdefault(ep["task_id"], ep)      # the first rewarded trial per task
        picked = 0
        for task in seeded_order(by_task, salt=f"tau-{domain}"):
            if picked >= share:
                break
            ep = by_task[task]
            messages = normalise_taubench(ep["traj"])
            if not valid_session(messages, tools):
                continue
            cps = pick_checkpoints(messages)
            if len(cps) < 3:
                continue
            sid = f"{domain}-task{task}-trial{ep['trial']}"
            out.append(make_session("traj_support", sid, _source_ref("taubench", sid),
                                    messages, tools, cps))
            picked += 1
    return out


def build_toucan(cache: Path, want: int) -> tuple:
    import pyarrow.parquet as pq
    src = SOURCES["toucan"]
    table = pq.read_table(hf_file(src, "Kimi-K2/train-00003-of-00040.parquet", cache),
                          columns=["uuid", "messages", "available_tools"])
    ids = table.column("uuid").to_pylist()
    pos = {u: i for i, u in enumerate(ids)}
    order = seeded_order(ids, salt="toucan")

    def row(u):
        i = pos[u]
        msgs = table.column("messages")[i].as_py()
        tools = table.column("available_tools")[i].as_py()
        return (json.loads(msgs) if isinstance(msgs, str) else msgs,
                json.loads(tools) if isinstance(tools, str) else tools)

    # The catalogue an agent connected to many MCP servers would carry: the first distinct
    # tool definitions met in seeded order, sorted by name so no session's tools lead it.
    catalogue: dict = {}
    for u in order:
        if len(catalogue) >= MCP_CATALOGUE_SIZE:
            break
        for t in row(u)[1]:
            name = (t.get("function") or {}).get("name") or ""
            if _TOOL_NAME.match(name) and name not in catalogue:
                catalogue[name] = t
    own, wide = [], []
    for u in order:
        if len(own) >= want:
            break
        raw, tools = row(u)
        messages = normalise_toucan(raw)
        calling = [i for i in assistant_steps(messages) if messages[i].get("tool_calls")]
        if len(calling) < 3 or len(tools) < 5 or not valid_session(messages, tools):
            continue
        mid, last = calling[len(calling) // 2 - 1], calling[-1]
        if any(messages[i - 1]["role"] not in ("user", "tool") for i in (mid, last)):
            continue
        ref = _source_ref("toucan", u)
        own.append(make_session("traj_mcp_task_tools", u, ref, messages, tools, [mid, last]))
        # The session's own tools plus catalogue tools up to the catalogue size, by name.
        merged = {t["function"]["name"]: t for t in tools}
        for name, t in catalogue.items():
            if len(merged) >= MCP_CATALOGUE_SIZE:
                break
            merged.setdefault(name, t)
        wide.append(make_session("traj_mcp_all_tools", u, ref, messages,
                                 [merged[n] for n in sorted(merged)], [last]))
    return own, wide


def build_longmem(cache: Path, want: int) -> list:
    src = SOURCES["longmemeval"]
    items = json.loads(Path(hf_file(src, "longmemeval_s_cleaned.json", cache))
                       .read_text(encoding="utf-8"))
    by_id = {it["question_id"]: it for it in items if not str(it["question_id"]).endswith("_abs")}
    out = []
    for qid in seeded_order(by_id, salt="longmem"):
        if len(out) >= want:
            break
        it = by_id[qid]
        messages = normalise_longmem(it) + [{"role": "assistant", "content": ""}]
        idx = len(messages) - 1
        # The dataset's own size (about 101K-106K tokens here, some 82% of a 128K window):
        # no band is imposed, only the room the answer needs.
        if count_tokens(messages[:idx], []) > WINDOW_MAX:
            continue
        s = make_session("traj_longmem", str(qid), _source_ref("longmemeval", str(qid)),
                         messages[:idx], [], [idx], max_tokens=256,
                         gold_answer=str(it["answer"]))
        s["question_type"] = it.get("question_type")
        out.append(s)
    return out


# --------------------------------------------------------------------------- #
def build(cache: Path, scenarios: set) -> list:
    sessions = []
    if scenarios & {"traj_code_openhands", "traj_code_long"}:
        std, long_ = build_openhands(
            cache, SCENARIOS["traj_code_openhands"][1] if "traj_code_openhands" in scenarios else 0,
            SCENARIOS["traj_code_long"][1] if "traj_code_long" in scenarios else 0)
        sessions += std + long_
    if "traj_code_sweagent" in scenarios:
        sessions += build_swesmith(cache, SCENARIOS["traj_code_sweagent"][1])
    if "traj_support" in scenarios:
        sessions += build_taubench(cache, SCENARIOS["traj_support"][1])
    if scenarios & {"traj_mcp_task_tools", "traj_mcp_all_tools"}:
        own, wide = build_toucan(cache, SCENARIOS["traj_mcp_task_tools"][1])
        sessions += (own if "traj_mcp_task_tools" in scenarios else [])
        sessions += (wide if "traj_mcp_all_tools" in scenarios else [])
    if "traj_longmem" in scenarios:
        sessions += build_longmem(cache, SCENARIOS["traj_longmem"][1])
    order = list(SCENARIOS)
    sessions.sort(key=lambda s: (order.index(s["profile"]), s["session_id"]))
    return sessions


def serialise(sessions: list) -> bytes:
    return ("\n".join(json.dumps(s, sort_keys=True, ensure_ascii=False) for s in sessions)
            + "\n").encode("utf-8")


def manifest_for(sessions: list, blob: bytes) -> dict:
    per: dict = {}
    for s in sessions:
        p = per.setdefault(s["profile"], {
            "description": SCENARIOS[s["profile"]][2], "source": SCENARIOS[s["profile"]][0],
            "sessions": 0, "requests": 0, "direct_prompt_tokens": 0, "tools_per_request": 0,
            "selected": []})
        p["sessions"] += 1
        p["requests"] += len(s["checkpoints"])
        p["direct_prompt_tokens"] += sum(s["prompt_tokens"])
        p["tools_per_request"] = max(p["tools_per_request"], len(s["tools"]))
        p["selected"].append({"session_id": s["session_id"], "checkpoints": s["checkpoints"],
                              "prompt_tokens": s["prompt_tokens"]})
    used = {SCENARIOS[p][0] for p in per} | ({"sweagent_tools"} if "traj_code_sweagent" in per else set())
    return {
        "seed": SEED, "dataset_sha256": hashlib.sha256(blob).hexdigest(),
        "dataset_bytes": len(blob),
        "tokenizer": "tiktoken o200k_base + chat-format overhead (an estimate of the "
                     "provider's count; the run reports the provider's own)",
        "long_session_band_tokens": list(LONG_BAND), "standard_max_tokens": STANDARD_MAX,
        "mcp_catalogue_size": MCP_CATALOGUE_SIZE,
        "checkpoint_rule": "assistant steps at 25/50/75/100% of the session, the final "
                           "hand-off step left out",
        "sources": {k: SOURCES[k] for k in sorted(used)},
        "scenarios": per,
        "direct_prompt_tokens_total": sum(p["direct_prompt_tokens"] for p in per.values()),
        "requests_total": sum(p["requests"] for p in per.values()),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scenarios", default="",
                    help="comma list of scenario profiles (default: all)")
    ap.add_argument("--cache-dir", default=str(DEFAULT_CACHE))
    ap.add_argument("--check", action="store_true",
                    help="rebuild and compare with the checked-in manifest; write nothing")
    ap.add_argument("--set", default="published", choices=SETS, dest="which",
                    help="'calibration' or 'heldout' write the samples used to choose the "
                         "history-compaction default, to temp/trajectory_<set>.jsonl")
    ap.add_argument("--step-calibration", action="store_true",
                    help="write the per-step benchmark's tool-agent calibration sessions to "
                         "temp/step_calibration_extra.jsonl (set HF_HUB_OFFLINE=1 to use the "
                         "download cache only)")
    args = ap.parse_args()
    if args.step_calibration:
        cache = Path(args.cache_dir)
        sessions = build_step_calibration(cache)
        blob = serialise(sessions)
        STEP_CALIBRATION_OUT.parent.mkdir(parents=True, exist_ok=True)
        STEP_CALIBRATION_OUT.write_bytes(blob)
        per = {}
        for s in sessions:
            per[s["profile"]] = per.get(s["profile"], 0) + 1
        print(f"wrote temp/{STEP_CALIBRATION_OUT.name}: {per}, requests "
              f"{sum(len(s['checkpoints']) for s in sessions)}, sha256 "
              f"{hashlib.sha256(blob).hexdigest()}")
        return 0
    if args.which != "published":
        cache = Path(args.cache_dir)
        cache.mkdir(parents=True, exist_ok=True)
        sessions = build_set(cache, args.which)
        blob = serialise(sessions)
        dest = OUT.parent / f"trajectory_{args.which}.jsonl"
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(blob)
        per = {}
        for s in sessions:
            per[s["profile"]] = per.get(s["profile"], 0) + 1
        print(f"wrote temp/{dest.name}: {per}, requests "
              f"{sum(len(s['checkpoints']) for s in sessions)}, sha256 "
              f"{hashlib.sha256(blob).hexdigest()}")
        return 0
    wanted = {s.strip() for s in args.scenarios.split(",") if s.strip()} or set(SCENARIOS)
    unknown = wanted - set(SCENARIOS)
    if unknown:
        print(f"ERROR: unknown scenario(s): {', '.join(sorted(unknown))}", file=sys.stderr)
        return 1
    cache = Path(args.cache_dir)
    cache.mkdir(parents=True, exist_ok=True)
    sessions = build(cache, wanted)
    blob = serialise(sessions)
    manifest = manifest_for(sessions, blob)
    print(f"{'scenario':<24}{'sessions':>9}{'requests':>10}{'direct prompt tokens':>22}{'tools':>7}")
    for prof, p in manifest["scenarios"].items():
        short = "" if p["sessions"] >= SCENARIOS[prof][1] else f"   SHORT of {SCENARIOS[prof][1]}"
        print(f"{prof:<24}{p['sessions']:>9}{p['requests']:>10}{p['direct_prompt_tokens']:>22,}"
              f"{p['tools_per_request']:>7}{short}")
    print(f"{'TOTAL':<24}{len(sessions):>9}{manifest['requests_total']:>10}"
          f"{manifest['direct_prompt_tokens_total']:>22,}")
    if args.check:
        want = json.loads(MANIFEST.read_text(encoding="utf-8")).get("dataset_sha256")
        ok = want == manifest["dataset_sha256"]
        print(f"sha256 {'matches' if ok else 'DIFFERS from'} the manifest "
              f"({manifest['dataset_sha256'][:16]} vs {str(want)[:16]})")
        return 0 if ok else 2
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_bytes(blob)
    MANIFEST.write_text(json.dumps(manifest, indent=1) + "\n", encoding="utf-8")
    print(f"wrote temp/{OUT.name} ({len(blob) / 1e6:.1f} MB) and {MANIFEST.name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
