#!/usr/bin/env python3
"""Measure how much of a coding agent's input went to full reads of large files.

Run this BEFORE installing the delegate plugin: it tells you whether delegation can
save you anything. It reads Claude Code transcripts (``~/.claude/projects/**/*.jsonl``)
locally, prints counts only (never file content), and makes no network call.

For each transcript it finds:

* full-file reads: a ``Read`` with neither ``offset`` nor ``limit``, of a file longer
  than the threshold (``toolUseResult.file.totalLines``);
* shell reads: a ``Bash`` / ``PowerShell`` command that is a single ``cat``, ``less``,
  ``more``, ``type``, ``Get-Content`` or ``gc`` of one file, neither piped, redirected nor
  partial, whose output is longer than the threshold. This is the rule the hook applies.

Each figure is reported two-sided:

* upper bound: every such read;
* lower bound: excluding reads of a file the same transcript later edits (an edit needs
  the exact content, so that read could not have been delegated).

and in two units:

* tokens: tool-result characters / 4. An ESTIMATE, not a tokenizer count.
* input cost: what that content cost while it stayed in context, in base-input-token
  units: the cache-write rate on the call it entered (1.25x for 5-minute, 2x for 1-hour
  writes), then the cache-read rate (0.1x) on every later call until the next
  compaction. The denominator is the transcript's real ``usage`` priced the same way.
  Model price differences between calls are ignored (both sides of the ratio use the
  same per-call multipliers). The total-cost share also adds output at 5x input.

What it does NOT measure: what delegation costs (the worker call, and the answer that
replaces the file in context). Those come from the plugin's benchmark. The gross share
here is the most delegation could save, before that cost.
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from _common import shell_read  # the same rule the hook applies

DEFAULT_THRESHOLDS = (200, 350, 500, 1000)

# Anthropic's published prompt-caching multipliers on the base input price.
CACHE_WRITE_5M = 1.25
CACHE_WRITE_1H = 2.0
CACHE_READ = 0.1
# Output is priced at 5x input on current Claude models; used only for the total-cost share.
OUTPUT_MULTIPLIER = 5.0

EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
SHELL_TOOLS = {"Bash", "PowerShell"}


def norm_path(p: Optional[str]) -> str:
    return (p or "").strip().strip("\"'").replace("\\", "/").lower()


def result_text(content) -> str:
    """Text of a tool_result block's content (str, or a list of text parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


@dataclass
class Call:
    fresh: int = 0          # uncached input
    write: int = 0          # cache-creation tokens
    write_rate: float = CACHE_WRITE_5M
    cached: int = 0         # cache-read tokens
    output: int = 0

    @property
    def context(self) -> int:
        return self.fresh + self.write + self.cached

    @property
    def input_cost(self) -> float:
        return self.fresh + self.write * self.write_rate + self.cached * CACHE_READ


@dataclass
class ReadEvent:
    tool: str
    path: str
    lines: int        # file length for Read, output length for shell reads
    tokens: int       # chars / 4 that entered context
    enter_call: int   # index of the first call that saw it
    order: int        # event position, for "edited later"
    later_edited: bool = False


@dataclass
class Transcript:
    calls: List[Call] = field(default_factory=list)
    boundaries: List[int] = field(default_factory=list)  # call index where a compaction lands
    reads: List[ReadEvent] = field(default_factory=list)
    tool_result_tokens: int = 0
    bad_lines: int = 0


def parse(lines: Iterable[str]) -> Transcript:
    t = Transcript()
    call_index: Dict[str, int] = {}
    tool_uses: Dict[str, tuple] = {}
    edits: Dict[str, List[int]] = {}
    order = 0
    for raw in lines:
        order += 1
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            t.bad_lines += 1
            continue
        if not isinstance(d, dict):
            continue
        kind = d.get("type")
        if kind == "system" and d.get("subtype") == "compact_boundary":
            t.boundaries.append(len(t.calls))
            continue
        msg = d.get("message")
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if kind == "assistant":
            mid = msg.get("id") or d.get("requestId") or f"line{order}"
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
            if mid not in call_index:
                call_index[mid] = len(t.calls)
                t.calls.append(Call())
            if usage:  # one API response is split across several lines carrying the same usage
                c = t.calls[call_index[mid]]
                c.fresh = int(usage.get("input_tokens") or 0)
                c.write = int(usage.get("cache_creation_input_tokens") or 0)
                c.cached = int(usage.get("cache_read_input_tokens") or 0)
                c.output = int(usage.get("output_tokens") or 0)
                split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), dict) else {}
                w5 = int(split.get("ephemeral_5m_input_tokens") or 0)
                w1 = int(split.get("ephemeral_1h_input_tokens") or 0)
                if w5 + w1:
                    c.write_rate = (w5 * CACHE_WRITE_5M + w1 * CACHE_WRITE_1H) / (w5 + w1)
            if isinstance(content, list):
                for b in content:
                    if isinstance(b, dict) and b.get("type") == "tool_use":
                        inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                        tool_uses[b.get("id")] = (b.get("name"), inp)
                        if b.get("name") in EDIT_TOOLS:
                            p = norm_path(inp.get("file_path") or inp.get("notebook_path"))
                            if p:
                                edits.setdefault(p, []).append(order)
        elif kind == "user" and isinstance(content, list):
            tur = d.get("toolUseResult") if isinstance(d.get("toolUseResult"), dict) else {}
            for b in content:
                if not isinstance(b, dict) or b.get("type") != "tool_result":
                    continue
                tokens = len(result_text(b.get("content"))) // 4
                t.tool_result_tokens += tokens
                if b.get("is_error"):
                    continue
                name, inp = tool_uses.get(b.get("tool_use_id"), (None, {}))
                ev = None
                if name == "Read" and "offset" not in inp and "limit" not in inp:
                    f = tur.get("file") if isinstance(tur.get("file"), dict) else None
                    if f:
                        lines_ = int(f.get("totalLines") or f.get("numLines") or 0)
                        ev = ReadEvent("Read", norm_path(inp.get("file_path") or f.get("filePath")),
                                       lines_, tokens, len(t.calls), order)
                elif name in SHELL_TOOLS:
                    path = shell_read(inp.get("command", ""))
                    if path:
                        n = result_text(b.get("content")).count("\n") + 1
                        ev = ReadEvent(name, norm_path(path), n, tokens, len(t.calls), order)
                if ev:
                    t.reads.append(ev)
    for ev in t.reads:
        ev.later_edited = any(o > ev.order for o in edits.get(ev.path, ()))
    return t


def delegable_cost(t: Transcript, reads: List[ReadEvent]) -> float:
    """Input cost of `reads` while resident, clamped per call to that call's real context."""
    n = len(t.calls)
    entering = [0] * (n + 1)
    carried = [0] * (n + 1)
    bounds = sorted(t.boundaries)
    for ev in reads:
        if ev.enter_call >= n:
            continue  # the transcript ends before any call saw it
        end = next((b for b in bounds if b > ev.enter_call), n)
        entering[ev.enter_call] += ev.tokens
        for j in range(ev.enter_call + 1, end):
            carried[j] += ev.tokens
    cost = 0.0
    for j, c in enumerate(t.calls):
        total = entering[j] + carried[j]
        if not total:
            continue
        scale = min(1.0, c.context / total) if c.context else 0.0
        cost += scale * (entering[j] * c.write_rate + carried[j] * CACHE_READ)
    return cost


def measure(t: Transcript, thresholds=DEFAULT_THRESHOLDS) -> dict:
    input_cost = sum(c.input_cost for c in t.calls)
    output = sum(c.output for c in t.calls)
    out = {
        "calls": len(t.calls),
        "input_cost": input_cost,
        "output_tokens": output,
        "tool_result_tokens": t.tool_result_tokens,
        "compactions": len(t.boundaries),
        "bad_lines": t.bad_lines,
        "by_threshold": {},
    }
    for th in thresholds:
        big = [r for r in t.reads if r.lines > th]
        row = {}
        for bound, rs in (("upper", big), ("lower", [r for r in big if not r.later_edited])):
            row[bound] = {
                "reads": len(rs),
                "tokens": sum(r.tokens for r in rs),
                "cost": delegable_cost(t, rs),
            }
        out["by_threshold"][str(th)] = row
    return out


def _share(num: float, den: float) -> Optional[float]:
    return (num / den) if den else None


def aggregate(results: List[dict], thresholds) -> dict:
    agg = {
        "transcripts": len(results),
        "calls": sum(r["calls"] for r in results),
        "input_cost": sum(r["input_cost"] for r in results),
        "output_tokens": sum(r["output_tokens"] for r in results),
        "tool_result_tokens": sum(r["tool_result_tokens"] for r in results),
        "by_threshold": {},
    }
    total_cost = agg["input_cost"] + OUTPUT_MULTIPLIER * agg["output_tokens"]
    for th in map(str, thresholds):
        row = {}
        for bound in ("upper", "lower"):
            reads = sum(r["by_threshold"][th][bound]["reads"] for r in results)
            tokens = sum(r["by_threshold"][th][bound]["tokens"] for r in results)
            cost = sum(r["by_threshold"][th][bound]["cost"] for r in results)
            per = [
                r["by_threshold"][th][bound]["cost"] / r["input_cost"]
                for r in results if r["input_cost"] > 0
            ]
            row[bound] = {
                "reads": reads,
                "tokens": tokens,
                "tool_result_share": _share(tokens, agg["tool_result_tokens"]),
                "input_cost_share": _share(cost, agg["input_cost"]),
                "total_cost_share": _share(cost, total_cost),
                "median_transcript_input_cost_share": statistics.median(per) if per else None,
                "transcripts_with_any": sum(
                    1 for r in results if r["by_threshold"][th][bound]["reads"]
                ),
            }
        agg["by_threshold"][th] = row
    return agg


def find_transcripts(root: Path) -> List[Path]:
    return sorted(root.rglob("*.jsonl"))


def _pct(x: Optional[float]) -> str:
    return "  n/a" if x is None else f"{100 * x:5.1f}%"


def render(name: str, agg: dict) -> str:
    lines = [
        f"{name}: {agg['transcripts']} transcripts, {agg['calls']} model calls, "
        f"~{agg['tool_result_tokens']:,} tool-result tokens (chars/4)",
        "  threshold  bound  reads   ~tokens  tool-result  input-cost  total-cost  median-transcript  transcripts",
    ]
    for th, row in agg["by_threshold"].items():
        for bound in ("upper", "lower"):
            r = row[bound]
            lines.append(
                f"  >{th:>5} ln  {bound:5}  {r['reads']:5}  {r['tokens']:>9,}  "
                f"{_pct(r['tool_result_share']):>11}  {_pct(r['input_cost_share']):>10}  "
                f"{_pct(r['total_cost_share']):>10}  {_pct(r['median_transcript_input_cost_share']):>17}  "
                f"{r['transcripts_with_any']:>11}"
            )
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--root", default=str(Path.home() / ".claude" / "projects"),
                    help="directory holding Claude Code transcripts (default: ~/.claude/projects)")
    ap.add_argument("--thresholds", default=",".join(map(str, DEFAULT_THRESHOLDS)),
                    help="comma-separated line thresholds (default: 200,350,500,1000)")
    ap.add_argument("--json", dest="json_out", help="also write the full result (counts only) here")
    args = ap.parse_args(argv)
    thresholds = tuple(int(x) for x in args.thresholds.split(",") if x.strip())
    root = Path(args.root)
    if not root.is_dir():
        print(f"no transcript directory at {root}", file=sys.stderr)
        return 2
    groups: Dict[str, List[dict]] = {"main": [], "subagent": []}
    per_file = []
    for p in find_transcripts(root):
        try:
            with open(p, encoding="utf-8", errors="replace") as fh:
                res = measure(parse(fh), thresholds)
        except OSError as exc:
            print(f"skipped {p}: {exc}", file=sys.stderr)
            continue
        kind = "subagent" if "subagents" in p.parts else "main"
        groups[kind].append(res)
        per_file.append({"file": str(p.relative_to(root)), "kind": kind, **res})
    report = {k: aggregate(v, thresholds) for k, v in groups.items()}
    report["all"] = aggregate(groups["main"] + groups["subagent"], thresholds)
    for k in ("all", "main", "subagent"):
        print(render(k, report[k]))
        print()
    print("tokens are chars/4 estimates; cost shares are gross (before the worker call and its answer).")
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        with open(args.json_out, "w", encoding="utf-8") as fh:
            json.dump({"thresholds": thresholds, "report": report, "files": per_file}, fh, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
