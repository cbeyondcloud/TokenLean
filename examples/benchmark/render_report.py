#!/usr/bin/env python3
"""Render a showcase run as one self-contained HTML page (no scripts, no network).

    python examples/benchmark/render_report.py temp/showcase_run/<folder>/showcase_results.json

The showcase run writes ``report.html`` beside its JSON itself; this re-renders it.
"""
from __future__ import annotations

import html
import json
import sys
from pathlib import Path

STEP_NAMES = {
    "G01": "Prompt compression", "G04": "Rules bypass", "G05": "Answer cache",
    "G08": "Tool loading", "G10": "History compaction", "G13": "Table compaction",
    "G16": "Agent limits", "G19": "Structured pruning", "G22": "Duplicate removal",
    "G26": "Context budget", "G28": "Context reuse", "G06": "Routing",
    "G21": "Cache alignment", "G11": "Output format", "G12": "Reasoning budget",
    "G25": "Adaptive reasoning",
}

CSS = """
:root{--bg:#fbfaf8;--fg:#1d1c1a;--muted:#6b6862;--line:#e4e1db;--bar:#2f6f5e;--bar2:#cfe3dc;
--warn:#9a4b16;--warnbg:#fbeee3;--ok:#2f6f5e;--card:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--fg:#ecebe8;--muted:#a3a09a;--line:#2e2d2a;
--bar:#6cc2a8;--bar2:#24433a;--warn:#f0a36b;--warnbg:#3a2516;--ok:#6cc2a8;--card:#1e1e1c}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:15px/1.5 system-ui,-apple-system,Segoe UI,Roboto,sans-serif}
main{max-width:920px;margin:0 auto;padding:40px 20px 64px}
h1{font-size:26px;margin:0 0 6px;letter-spacing:-.01em}h2{font-size:17px;margin:36px 0 12px}
.meta{color:var(--muted);font-size:13px}
.note{border-left:3px solid var(--line);padding:10px 14px;margin:20px 0;color:var(--muted);font-size:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:12px 0}
.head{display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap}
.name{font-weight:600}.code{color:var(--muted);font-size:12px;margin-left:6px}
.fig{font-variant-numeric:tabular-nums;font-size:22px;font-weight:650}
.track{height:10px;background:var(--bar2);border-radius:5px;margin:10px 0 8px;overflow:hidden}
.fill{height:100%;background:var(--bar);border-radius:5px}
.small{font-size:13px;color:var(--muted)}.small b{color:var(--fg);font-weight:600}
.chip{display:inline-block;font-size:12px;padding:1px 8px;border-radius:10px;border:1px solid var(--line);margin-right:6px}
.chip.ok{color:var(--ok);border-color:var(--ok)}.chip.bad{color:var(--warn);border-color:var(--warn);background:var(--warnbg)}
.setup{color:var(--warn)}
table{border-collapse:collapse;width:100%;font-size:13px;margin-top:8px}
td{padding:3px 0;border-top:1px solid var(--line)}td.n{text-align:right;font-variant-numeric:tabular-nums}
ul{padding-left:18px}li{margin:3px 0}
"""


def _e(x) -> str:
    return html.escape(str(x))


def _card(r: dict, sc: dict, model: str = "") -> str:
    code = r["step"]
    fig = r.get("saving_pct")
    shown = fig is not None and r.get("held")
    width = max(0.0, min(100.0, fig or 0.0)) if shown else 0.0
    figure = f"{fig}%" if shown else ("no figure" if fig is not None else "-")
    verdict = ('<span class="chip ok">kept the facts</span>' if r.get("held") else
               '<span class="chip bad">no answer to check: figure withheld</span>'
               if not r.get("checked", 1) else
               '<span class="chip bad">lost facts: figure withheld</span>')
    parts = [f'<div class="card"><div class="head"><div><span class="name">{_e(STEP_NAMES.get(code, code))}'
             f'</span><span class="code">{_e(code)}</span></div><div class="fig">{_e(figure)}</div></div>',
             f'<div class="track"><div class="fill" style="width:{width:.1f}%"></div></div>',
             f'<div class="small">Measured on <b>{_e(model)}</b>, on {_e(sc.get("traffic", ""))}. '
             f'Setting: <b>{_e(r["label"])}</b>. '
             f'Acted on <b>{r["acted"]} of {r["requests"]}</b> requests. '
             f'Input tokens {r["direct_prompt"]:,} direct, {r["proxy_prompt"]:,} through the proxy.</div>',
             f'<div class="small" style="margin-top:6px">{verdict} facts lost: <b>{r["facts_lost"]}</b> '
             f'through the proxy, {r["facts_lost_direct_repeat"]} when the same request was simply '
             f'sent again directly.</div>']
    if sc.get("setup"):
        parts.append(f'<div class="small setup" style="margin-top:6px">Needs your setup: {_e(sc["setup"])}.</div>')
    if sc.get("note"):
        parts.append(f'<div class="small" style="margin-top:4px">{_e(sc["note"])}.</div>')
    if r.get("regimes"):
        rows = "".join(f'<tr><td>{_e(k)}</td><td class="n">{"-" if v is None else _e(v) + "%"}</td></tr>'
                       for k, v in r["regimes"].items())
        parts.append(f'<table>{rows}</table>')
    if r.get("missing"):
        parts.append(f'<div class="small setup">{r["missing"]} request(s) not completed.</div>')
    parts.append("</div>")
    return "".join(parts)


def _model_note(report: dict) -> str:
    """Say which model the figures hold for, and where the settings were chosen (#233)."""
    model, chosen_on = report["model"], report.get("settings_chosen_on")
    text = (f'Every figure here holds for <b>{_e(model)}</b> only. On another model the same '
            'setting can save a different amount or lose facts, so run it on the model you use.')
    if chosen_on and chosen_on != model:
        return (f'<div class="note setup">{text} The settings were chosen on '
                f'<b>{_e(chosen_on)}</b>, not on this model: a step that lost facts here may keep '
                'them at a lighter setting. To choose settings for this model, run the search '
                'stage on it first (<code>--showcase-stage search</code>).</div>')
    return f'<div class="note">{text}</div>'


def render(report: dict) -> str:
    sc = report.get("showcases") or {}
    cost = ""
    if report.get("spent_usd") is not None:
        cost = f" · spent ${report['spent_usd']:.2f}"
    rows = sorted(report["rows"], key=lambda r: -(r["saving_pct"] or 0) if r.get("held") else 1)
    body = [f"<h1>What each step saves, on traffic built for it</h1>",
            f'<div class="meta">Model {_e(report["model"])} ({_e(report["provider"])}) · '
            f'{_e(report["date"])} · stage {_e(report["stage"])} · data {_e(report["data_hash"])}{cost}</div>',
            '<div class="note">Each figure is one proxy step on its own, measured on a small set of '
            'requests written for that step, at the setting that saved most while keeping the '
            'answers\' facts. They are best cases: your traffic will see less, and they do not add '
            'up, because steps overlap and no real workload is all one kind. Input tokens are the '
            'provider\'s own billed counts, direct against through the proxy, on the same requests.</div>',
            _model_note(report),
            "<h2>Per step</h2>"]
    body += [_card(r, sc.get(r["step"], {}), report["model"]) for r in rows]
    if report.get("chosen"):
        body.append("<h2>Settings chosen on the search items</h2><ul>" + "".join(
            f"<li>{_e(k)}: {_e(v) if v else 'none kept the facts'}</li>"
            for k, v in report["chosen"].items()) + "</ul>")
    ns = report.get("not_shown") or {}
    if ns:
        body.append("<h2>Not shown here</h2><ul>" + "".join(
            f"<li><b>{_e(STEP_NAMES.get(k, k))}</b> ({_e(k)}): {_e(v)}</li>" for k, v in ns.items())
            + "</ul>")
    if report.get("incomplete"):
        body.append("<h2>Not completed</h2><ul>" + "".join(
            f"<li>{_e(x)}</li>" for x in report["incomplete"][:30]) + "</ul>")
    body.append('<div class="note">How a fact counts as lost: each request lists the facts a '
                'correct answer must contain. A fact the direct answer had and the proxy\'s '
                'answer lacks counts against the step; the same request is also sent directly a '
                'second time, and a step keeps its figure only if it lost no more facts than that '
                'second direct answer did. A number also counts when the answer gives it in the '
                'question\'s own words for that field (asked for "the CPU use", "a CPU use of 20" '
                'counts), for both answers alike.</div>')
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>TokenLean showcase</title><style>" + CSS + "</style></head><body><main>"
            + "".join(body) + "</main></body></html>")


def write(report: dict, path) -> Path:
    path = Path(path)
    path.write_text(render(report), encoding="utf-8")
    return path


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    src = Path(sys.argv[1])
    report = json.loads(src.read_text(encoding="utf-8"))
    print(write(report, src.with_name("report.html")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
