#!/usr/bin/env python3
"""Benchmark the delegate plugin's worker on real files: what it costs, and what it misses.

    python run_benchmark.py [--scenarios benchmarks.json] [--root <repo>] [--json out.json]

Every scenario asks the worker to list the top-level functions and classes of some Python
files with their line numbers. The expected answer is derived from the files with ``ast``,
so recall is checked mechanically, with no hand-written answer key and no expensive-model
baseline to pay for. Reported per scenario, never averaged across scenarios:

* corpus tokens: the worker's billed ``prompt_tokens`` (what stayed out of the main model);
* answer tokens: its ``completion_tokens`` (what entered the main model instead);
* worker cost, from the proxy's ``x-tokenlean-cost-usd``;
* name recall: share of the expected names the answer mentions;
* line accuracy: share of those found whose cited line is within one of the real one.

Needs a running proxy (TOKENLEAN_BASE_URL / TOKENLEAN_API_KEY) and spends real money:
cents on a cheap model.
"""
from __future__ import annotations

import argparse
import ast
import json
import re
import sys
from pathlib import Path
from typing import Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import bulk_read  # noqa: E402

QUESTION = ("List every top-level function and class defined in these files. One bullet each, "
            "formatted as `path:line name`. Nothing else.")


def expected_definitions(path: Path) -> List[Tuple[str, int]]:
    """(name, line) of each top-level def/async def/class, from the file's own syntax tree."""
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    return [(n.name, n.lineno) for n in tree.body
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]


def score(answer: str, expected: List[Tuple[str, int]]) -> Dict[str, float]:
    """Name recall and line accuracy of `answer` against `expected`."""
    found, right_line = 0, 0
    for name, line in expected:
        hits = [m for m in re.finditer(rf"(?<![\w.]){re.escape(name)}(?!\w)", answer)]
        if not hits:
            continue
        found += 1
        cited = []
        for m in hits:  # the line number nearest before the name on the same answer line
            start = answer.rfind("\n", 0, m.start()) + 1
            cited += [int(x) for x in re.findall(r":(\d+)\b", answer[start:m.start()])]
        if any(abs(c - line) <= 1 for c in cited):
            right_line += 1
    total = len(expected)
    return {
        "expected": total,
        "found": found,
        "name_recall": found / total if total else None,
        "line_accuracy": right_line / found if found else None,
    }


def run(scenarios: List[dict], root: Path) -> List[dict]:
    rows = []
    for sc in scenarios:
        paths = [root / p for p in sc["paths"]]
        expected = [(n, ln) for p in paths for n, ln in expected_definitions(p)]
        corpus, skipped = bulk_read.build_corpus([str(p) for p in paths])
        row = {"name": sc["name"], "files": len(paths), "skipped": skipped,
               "corpus_lines": sum(len(p.read_text(encoding="utf-8", errors="replace").splitlines()) for p in paths)}
        try:
            res = bulk_read.ask(QUESTION, corpus)
        except bulk_read.DelegateError as exc:
            row["error"] = str(exc)
            rows.append(row)
            continue
        row.update({k: res[k] for k in ("model", "prompt_tokens", "completion_tokens", "cost_usd",
                                        "attempts")})
        row.update(score(res["answer"], expected))
        rows.append(row)
    return rows


def render(rows: List[dict]) -> str:
    out = ["scenario                files  lines  corpus_tok  answer_tok  worker_$   recall  line_acc"]
    for r in rows:
        if "error" in r:
            out.append(f"{r['name']:22}  {r['files']:5}  {r['corpus_lines']:5}  ERROR {r['error']}")
            continue
        pct = lambda x: "  n/a" if x is None else f"{100 * x:5.1f}%"  # noqa: E731
        cost = "n/a" if r["cost_usd"] is None else f"{r['cost_usd']:.5f}"
        out.append(f"{r['name']:22}  {r['files']:5}  {r['corpus_lines']:5}  {r['prompt_tokens'] or 0:>10,}  "
                   f"{r['completion_tokens'] or 0:>10,}  {cost:>8}  {pct(r['name_recall'])}  {pct(r['line_accuracy'])}")
    out.append("Per scenario only; not averaged. Recall is of names derived with ast, not hand-written.")
    return "\n".join(out)


def main(argv=None) -> int:
    here = Path(__file__).resolve().parent
    ap = argparse.ArgumentParser(description="Benchmark the delegate worker on real files.")
    ap.add_argument("--scenarios", default=str(here / "benchmarks.json"))
    ap.add_argument("--root", default=str(here.parents[2]), help="repo the scenario paths are relative to")
    ap.add_argument("--json", dest="json_out")
    args = ap.parse_args(argv)
    scenarios = json.loads(Path(args.scenarios).read_text(encoding="utf-8"))["scenarios"]
    rows = run(scenarios, Path(args.root))
    print(render(rows))
    if args.json_out:
        Path(args.json_out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.json_out).write_text(json.dumps(rows, indent=1), encoding="utf-8")
    return 0 if all("error" not in r for r in rows) else 3


if __name__ == "__main__":
    sys.exit(main())
