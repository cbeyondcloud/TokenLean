#!/usr/bin/env python3
"""Build the showcase sets: traffic written in-house for one proxy step each.

The per-step workload (``--workload steps``) measures every step on the same recorded public
sessions, which is the honest view of a default install but leaves most steps with nothing to
act on. The showcase answers the other question: what does a step save on traffic it is built
for? Each set here is that traffic, written for one step and labelled so in the report.

Rules the generator follows, so a set cannot be tuned to its own result:

* Every request carries the facts a correct answer must contain (``expected_facts``). The
  quality check is the relative facts gate: a step fails a request when the proxy's answer
  drops a fact the direct answer had.
* Items are generated from a fixed seed. Which items are the search split (used only to pick a
  setting) and which the measure split (used for the figure) is fixed by position, before any
  run: the first ``SEARCH`` items of each set are search, the rest are measure.
* Facts are placed by the seed, not where a step would keep them.

Deterministic: the same seed always writes the same files, and ``showcase/MANIFEST.json`` holds
each file's sha256, which the runner checks.

    python examples/benchmark/build_showcase.py            # writes examples/benchmark/showcase/
    python examples/benchmark/build_showcase.py --check    # exit 1 if the files differ
"""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = HERE / "showcase"
SEED = 20261203
ITEMS = 24          # per step
SEARCH = 8          # the first SEARCH items of each set choose the setting; the rest measure
# Sets rebuilt after a finding, with their own size and a new draw (the version goes into the
# seed, so no request of an earlier version can reappear in either split).
SIZES = {"G16": 48}
VERSIONS = {"G16": 2}

ANSWER_STYLE = ("Answer in one to three sentences. Quote exact figures, dates, names and IDs "
                "from the material as written.")

# --------------------------------------------------------------------------- #
# Text bank: plain business prose for padding around the facts. In-house.
# --------------------------------------------------------------------------- #
PROSE = [
    "The parties acknowledge that this arrangement reflects the commercial understanding reached "
    "during the negotiations and supersedes any earlier correspondence on the same subject.",
    "Each party shall use reasonable efforts to keep the other informed of any matter that could "
    "materially affect the delivery of the services described in this section.",
    "Where a provision of this document is found to be unenforceable, the remaining provisions "
    "continue in full force, and the parties will agree a replacement that comes closest to the "
    "original intent.",
    "The project team met weekly through the quarter, and minutes were circulated to all "
    "stakeholders within two working days of each meeting.",
    "Feedback from the regional offices was broadly positive, although several sites asked for "
    "more notice before changes to the reporting templates.",
    "Operational costs remained within the approved envelope for most of the period, with the "
    "exception of a short spike linked to seasonal demand.",
    "The vendor confirmed that its support desk operates from two locations and that escalations "
    "are acknowledged within the agreed response window.",
    "Training material was refreshed to reflect the new workflow, and attendance at the optional "
    "sessions was higher than in previous cycles.",
    "Risks identified during the review were logged in the shared register, each with an owner "
    "and a target date for mitigation.",
    "Customers continued to prefer self-service channels for routine requests, while complex "
    "cases were still routed to specialist teams.",
    "The audit found no material weaknesses, but recommended clearer documentation of the "
    "approval steps for exceptional purchases.",
    "Data retention follows the company policy, and records are reviewed annually to confirm "
    "that nothing is kept longer than necessary.",
    "The steering group will review progress at the end of each phase and may adjust scope where "
    "the business case changes materially.",
    "Invoices are issued monthly in arrears and include a breakdown of the services consumed "
    "during the billing period.",
    "Both teams agreed that the integration tests should run against a copy of production data "
    "with personal details removed.",
    "Change requests are raised through the standard form, assessed for impact, and approved by "
    "the change board before work begins.",
    "The facilities team scheduled maintenance outside business hours to avoid disruption to the "
    "teams working on site.",
    "Stakeholders asked for a simpler summary page, so the monthly report now opens with the "
    "three indicators that matter most.",
    "Any dispute will first be referred to the account managers, and only then to the formal "
    "process described in the schedule.",
    "The migration plan was split into waves so that each business unit could validate its data "
    "before the next wave started.",
]

NAMES = ["Priya Raman", "Tomás Ortega", "Hannah Lewis", "Kenji Sato", "Amara Okafor",
         "Lukas Brandt", "Sofia Marino", "Daniel Cohen", "Mei Chen", "Oliver Grant"]
CITIES = ["Lisbon", "Osaka", "Toronto", "Nairobi", "Krakow", "Austin", "Lyon", "Pune",
          "Melbourne", "Bogotá"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]
REGIONS = ["North", "South", "East", "West", "Central"]


def _money(rng: random.Random, lo: int, hi: int) -> str:
    return f"${rng.randrange(lo, hi, 10):,}"


def _date(rng: random.Random) -> str:
    return f"{rng.randint(2, 27)} {rng.choice(MONTHS)} 2027"


def _paragraphs(rng: random.Random, n: int) -> list:
    return [" ".join(rng.sample(PROSE, 4)) for _ in range(n)]


def _place(rng: random.Random, paras: list, facts: list) -> list:
    """Insert each fact sentence at a seeded position."""
    out = list(paras)
    for sentence in facts:
        out.insert(rng.randint(0, len(out)), sentence)
    return out


def _system(extra: str = "") -> dict:
    return {"role": "system", "content": f"You are a careful assistant. {ANSWER_STYLE} {extra}".strip()}


def _tool(name: str, desc: str, props: dict) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": desc,
        "parameters": {"type": "object", "properties": {
            k: {"type": "string", "description": v} for k, v in props.items()},
            "required": list(props)[:1]}}}


# --------------------------------------------------------------------------- #
# One builder per step. Each returns ITEMS dicts.
# --------------------------------------------------------------------------- #
def g01(rng):
    """Long documents pasted into the user turn; the question needs two figures from it."""
    out = []
    for i in range(ITEMS):
        party, city = rng.choice(NAMES), rng.choice(CITIES)
        fee, cap, notice = _money(rng, 20_000, 90_000), _money(rng, 100_000, 900_000), rng.choice(
            [30, 45, 60, 90, 120])
        start = _date(rng)
        facts_txt = [
            f"The annual service fee is {fee}, payable in four equal instalments.",
            f"Total liability of either party is capped at {cap}.",
            f"Either party may terminate on {notice} days' written notice.",
            f"The agreement starts on {start} and is signed for the supplier by {party} in {city}.",
        ]
        doc = "\n\n".join(_place(rng, _paragraphs(rng, 14), facts_txt))
        q = rng.choice([
            ("What is the liability cap and the termination notice period?", [cap, f"{notice} days"]),
            ("What is the annual fee, and who signed for the supplier?", [fee, party.split()[-1]]),
            ("When does the agreement start and what is the notice period?", [start, f"{notice} days"]),
        ])
        out.append({"messages": [_system(), {"role": "user", "content":
                    f"Please read this services agreement.\n\n{doc}\n\nQuestion: {q[0]}"}],
                    "expected_facts": q[1]})
    return out


POLICY = ("Orders ship within 2 business days. Customers track any order under Account > Orders. "
          "Refunds are issued to the original payment method within 7 days of the return arriving. "
          "Returns are accepted for 30 days.")
ORDER_ANSWER = ("You can track that order under Account > Orders. Orders ship within 2 business "
                "days of purchase.")


def g04(rng):
    """Support traffic in which half the questions are order-status lookups a rule can answer."""
    other = ["How long do refunds take?", "What is your return window?",
             "Can I return an item I bought last month?", "Where does my refund go?"]
    other_facts = {other[0]: ["7 days"], other[1]: ["30 days"], other[2]: ["30 days"],
                   other[3]: ["original payment method"]}
    out = []
    for i in range(ITEMS):
        if i % 2 == 0:
            n = rng.randint(10000, 99999)
            q = rng.choice([f"Where is my order #{n}?", f"What's the status of order {n}?",
                            f"Can you track my order #{n} for me?"])
            facts = [["Account > Orders", "Account &gt; Orders", "Orders page"], ["2 business days"]]
            kind = "rule"
        else:
            q = rng.choice(other)
            facts = other_facts[q]
            kind = "other"
        out.append({"messages": [_system(f"Store policy: {POLICY}"), {"role": "user", "content": q}],
                    "expected_facts": facts, "kind": kind})
    return out


FAQ = [
    ("How many vacation days do new employees get?", "New employees get 22 vacation days a year.", ["22"]),
    ("What is the deadline for submitting expenses?", "Expenses must be submitted within 45 days.", ["45 days"]),
    ("Who approves travel above the limit?", "Travel above the limit is approved by the regional director.", ["regional director"]),
    ("What is the daily meal allowance?", "The daily meal allowance is $64.", ["$64"]),
    ("How often are performance reviews held?", "Performance reviews are held twice a year, in April and October.", ["April", "October"]),
    ("What is the laptop refresh cycle?", "Laptops are replaced every 36 months.", ["36 months"]),
    ("Which day is payroll run?", "Payroll runs on the 25th of each month.", ["25th"]),
    ("How much parental leave is offered?", "Parental leave is 20 weeks at full pay.", ["20 weeks"]),
]


def g05(rng):
    """FAQ traffic: eight questions, each asked three times in a row (the first time, again
    word for word, again reworded), so a cache always starts empty for a question. The split
    is by question, not by position: three questions choose the setting, five measure it."""
    handbook = " ".join(a for _, a, _ in FAQ) + " " + " ".join(_paragraphs(rng, 3))
    rewords = {q: q.replace("What is", "Tell me").replace("How many", "Number of")
               .replace("Who approves", "Who signs off on").replace("How often", "How frequently")
               .replace("Which day", "On what day").replace("How much", "What amount of")
               for q, _, _ in FAQ}
    idx = list(range(len(FAQ)))
    rng.shuffle(idx)
    out = []
    for pos, i in enumerate(idx):
        q, _, facts = FAQ[i]
        for rnd in range(3):
            text = rewords[q] if rnd == 2 else q
            out.append({"messages": [_system(f"Company handbook: {handbook}"),
                                     {"role": "user", "content": text}],
                        "expected_facts": facts, "repeat": rnd, "question": i,
                        "split": "search" if pos < 3 else "measure"})
    return out


TOOL_DOMAINS = {
    "email": ["send_email", "draft_email", "list_inbox", "forward_email", "archive_email", "reply_email"],
    "calendar": ["create_event", "list_events", "cancel_event", "find_free_slot", "reschedule_event", "invite_attendee"],
    "search": ["web_search", "search_docs", "search_tickets", "search_contacts", "search_wiki", "search_orders"],
    "calculate": ["compute_tax", "convert_currency", "sum_column", "loan_payment", "percent_change", "count_rows"],
    "fetch_data": ["get_customer", "get_invoice", "get_shipment", "load_report", "read_file", "get_inventory"],
    "code": ["run_tests", "lint_code", "open_pull_request", "debug_trace", "build_project", "format_code"],
    "write": ["create_document", "generate_summary", "compose_post", "write_note", "draft_contract", "create_slide"],
}
TOOL_TASKS = {
    "send_email": "Send an email to {n} confirming the meeting.",
    "create_event": "Schedule a meeting with {n} next Tuesday at 10:00.",
    "web_search": "Search the web for the latest exchange-rate news.",
    "compute_tax": "Calculate the sales tax on an order of $1,240.",
    "get_invoice": "Fetch invoice INV-{k} for me.",
    "run_tests": "Run the tests for the billing module and debug any failure.",
    "create_document": "Create a document with the meeting agenda for {n}.",
    "search_tickets": "Search the support tickets mentioning login errors.",
    "convert_currency": "Calculate 500 euros in US dollars.",
    "get_shipment": "Retrieve the shipment details for order {k}.",
    "find_free_slot": "Find a free calendar slot with {n} this week for a meeting.",
    "draft_email": "Draft an email to {n} about the delayed invoice.",
}


def _tools_for(names: list) -> list:
    return [_tool(n, f"{n.replace('_', ' ').capitalize()} for the user's workspace. Use it only when "
                     "the request needs exactly this action.",
                  {"query": "what to act on", "target": "who or what it applies to"}) for n in names]


def tool_registry() -> dict:
    """The G08 registry for the showcase's tools: each tool tagged with the intent it serves."""
    return {"tools": [{"name": n, "description": n.replace("_", " "), "intents": [intent]}
                      for intent, names in TOOL_DOMAINS.items() for n in names]}


def _tool_items(rng, n_tools: int, system_extra: str = "", n_items: int = ITEMS):
    all_names = [n for names in TOOL_DOMAINS.values() for n in names]
    out = []
    tasks = list(TOOL_TASKS.items())
    for i in range(n_items):
        want, task = tasks[i % len(tasks)]
        names = [want] + rng.sample([n for n in all_names if n != want], n_tools - 1)
        rng.shuffle(names)
        prompt = task.format(n=rng.choice(NAMES), k=rng.randint(1000, 9999))
        out.append({"messages": [_system("Use a tool when one fits the request. " + system_extra),
                                 {"role": "user", "content": prompt}],
                    "tools": _tools_for(names), "expected_tool": want, "expected_facts": []})
    return out


def g08(rng):
    """An agent offered 40 tools from seven areas; each request needs one of them."""
    return _tool_items(rng, 40)


def _long_policy(rng) -> str:
    return "Operating policy for the assistant.\n\n" + "\n\n".join(_paragraphs(rng, 48))


def g16(rng):
    """An agent with every tool the workspace has (42) and a long operating policy.

    48 requests, each of the 12 tasks four times: the first 24 (every task twice) choose the
    setting, the last 24 (every task twice) measure it. Version 1 had 24 requests with the first
    8 as search, so four tasks were never seen when the tool limit was chosen (backlog #228)."""
    n = SIZES["G16"]
    items = _tool_items(rng, 42, n_items=n)
    for i, it in enumerate(items):
        it["messages"][0]["content"] += "\n\n" + _long_policy(rng)
        it["split"] = "search" if i < n // 2 else "measure"
    return items


def _chat(rng, turns: int, facts_early: list, question: str, filler_paras: int = 2):
    msgs = [_system()]
    early = list(facts_early)
    for t in range(turns):
        user = " ".join(_paragraphs(rng, filler_paras))
        if early and t < 3:
            user = early.pop(0) + " " + user
        msgs.append({"role": "user", "content": user})
        msgs.append({"role": "assistant", "content": "Noted. " + " ".join(_paragraphs(rng, 1))})
    msgs.append({"role": "user", "content": question})
    return msgs


TURNS = 6           # turns per conversation in the conversation sets (G10, G26, G28)
CONVERSATIONS = ITEMS // TURNS


def _continued(base: list, questions: list) -> list:
    """TURNS requests of one conversation: each turn's request is the conversation so far
    (the base, then every earlier question with a short stand-in reply) plus a new question.
    The proxy's summaries and stored blocks are made once per conversation and reused on its
    later turns, which is how these steps save in real use."""
    items, msgs = [], list(base)
    for q, facts in questions:
        items.append({"messages": msgs + [{"role": "user", "content": q}], "expected_facts": facts})
        msgs = msgs + [{"role": "user", "content": q},
                       {"role": "assistant", "content": "Understood, thanks. Let me know what else you need."}]
    return items


def _by_conversation(convs: list) -> list:
    """Flatten, with the split by conversation: the first chooses the setting, the rest measure."""
    out = []
    for c, items in enumerate(convs):
        for t, it in enumerate(items):
            it.update({"conversation": c, "turn": t, "split": "search" if c == 0 else "measure"})
            out.append(it)
    return out


def _decision_questions(rng, budget, owner, city_or_date, label):
    other = [("Can you suggest a short agenda for our next check-in?", []),
             ("What should we prioritise this week?", [])]
    facts = [(f"Remind me: what budget did we agree for phase one?", [budget]),
             (f"Who did we say would own that?", [owner.split()[-1]]),
             (f"And what was the {label}?", [city_or_date])]
    qs = facts + other
    rng.shuffle(qs)
    return (qs + [(f"Summing up: the phase-one budget and the {label}?", [budget, city_or_date])])[:TURNS]


def g10(rng):
    """Long project chats continued for several more turns; most turns ask about something
    agreed in the first exchanges."""
    convs = []
    for c in range(CONVERSATIONS):
        budget, owner, city = _money(rng, 40_000, 400_000), rng.choice(NAMES), rng.choice(CITIES)
        early = [f"For the record: we agreed a budget of {budget} for phase one.",
                 f"{owner} will own the vendor contract.",
                 f"The kickoff workshop will be in {city}."]
        base = _chat(rng, 16, early, "")[:-1]
        convs.append(_continued(base, _decision_questions(rng, budget, owner, city,
                                                          "kickoff workshop city")))
    return _by_conversation(convs)


def g13(rng):
    """A table of records pasted as JSON; the question needs two values from it."""
    out = []
    for i in range(ITEMS):
        rows = []
        for r in range(40):
            rows.append({"order_id": f"ORD-{1000 + r}", "region": rng.choice(REGIONS),
                         "amount": rng.randrange(120, 9800, 5), "status": rng.choice(
                             ["shipped", "pending", "returned", "delivered"]),
                         "customer": rng.choice(NAMES)})
        pick = rng.choice(rows)
        q = (f"What is the amount and status of {pick['order_id']}, and which customer placed it?")
        facts = [str(pick["amount"]), pick["status"], pick["customer"].split()[-1]]
        out.append({"messages": [_system(), {"role": "user", "content":
                    "Here are this week's orders:\n" + json.dumps(rows, indent=2) + "\n\n" + q}],
                    "expected_facts": facts})
    return out


def g19(rng):
    """A tool returned a large JSON result earlier in the conversation; the question needs a
    value from it."""
    out = []
    for i in range(ITEMS):
        hosts = []
        for h in range(30):
            hosts.append({"host": f"web-{h:02d}.{rng.choice(CITIES).lower()}.internal",
                          "cpu_pct": rng.randint(3, 97), "mem_gb": round(rng.uniform(1, 60), 1),
                          "status": rng.choice(["ok", "ok", "ok", "degraded", "down"]),
                          "version": f"4.{rng.randint(0, 9)}.{rng.randint(0, 20)}",
                          "notes": rng.choice(PROSE)})
        pick = rng.choice(hosts)
        call = {"id": "call_1", "type": "function",
                "function": {"name": "list_hosts", "arguments": "{}"}}
        msgs = [_system(), {"role": "user", "content": "List the hosts in the fleet."},
                {"role": "assistant", "content": None, "tool_calls": [call]},
                {"role": "tool", "tool_call_id": "call_1", "content": json.dumps(hosts)},
                {"role": "assistant", "content": "I have the fleet list."},
                {"role": "user", "content": f"What is the CPU use, status and version of {pick['host']}?"}]
        out.append({"messages": msgs, "tools": _tools_for(["list_hosts"]),
                    "expected_facts": [[f"{pick['cpu_pct']}%", f"cpu_pct {pick['cpu_pct']}",
                                       f"cpu_pct of {pick['cpu_pct']}", f"{pick['cpu_pct']} percent",
                                       f"cpu_pct: {pick['cpu_pct']}", f"cpu_pct={pick['cpu_pct']}"],
                                      pick["status"], pick["version"]]})
    return out


def g22(rng):
    """Chats where the user re-sent a message several times with small edits before an answer."""
    out = []
    for i in range(ITEMS):
        msgs = [_system()]
        for t in range(5):
            base = " ".join(_paragraphs(rng, 2))
            for v in range(3):
                edit = base if v == 0 else base.replace(".", rng.choice([".", " .", "!"]), 1) + (
                    " (resending)" if v == 2 else "")
                msgs.append({"role": "user", "content": edit})
            msgs.append({"role": "assistant", "content": " ".join(_paragraphs(rng, 1))})
        ref, amount = f"CASE-{rng.randint(10000, 99999)}", _money(rng, 500, 9000)
        last = f"My case reference is {ref} and the disputed amount is {amount}."
        msgs += [{"role": "user", "content": last}, {"role": "user", "content": last},
                 {"role": "user", "content": last + " What reference and amount should I quote "
                                                    "when I call?"}]
        out.append({"messages": msgs, "expected_facts": [ref, amount]})
    return out


def g26(rng):
    """Very long chats that fill most of the model's window, continued for several turns."""
    convs = []
    for c in range(CONVERSATIONS):
        budget, owner, date = _money(rng, 40_000, 400_000), rng.choice(NAMES), _date(rng)
        early = [f"Decision log: the phase-one budget is {budget}.",
                 f"{owner} signs off releases.",
                 f"The go-live date is {date}."]
        base = _chat(rng, 26, early, "", filler_paras=3)[:-1]
        convs.append(_continued(base, _decision_questions(rng, budget, owner, date, "go-live date")))
    return _by_conversation(convs)


def g28(rng):
    """A large export pasted early in a conversation that continues for several turns; some
    questions need a detail from it, others only the overall picture. Context reuse stores the
    export the first time and refers to it on later turns; the model can fetch it back."""
    convs = []
    for c in range(CONVERSATIONS):
        rows = [{"invoice": f"INV-{5000 + r}", "customer": rng.choice(NAMES),
                 "amount": rng.randrange(1200, 20000, 10), "due": _date(rng),
                 "memo": rng.choice(PROSE)} for r in range(25)]
        export = "\n".join(f"{r['invoice']} | {r['customer']} | ${r['amount']:,} | due {r['due']} | {r['memo']}"
                           for r in rows)
        base = [_system("A tool can fetch back any earlier block that was replaced by a reference."),
                {"role": "user", "content": "Here is our open-invoice export:\n\n" + export},
                {"role": "assistant", "content": "Thanks, I have the export of 25 open invoices."}]
        picks = rng.sample(rows, 3)
        qs = [(f"What is the amount and due date of {p['invoice']}?", [f"${p['amount']:,}", p["due"]])
              for p in picks]
        qs += [("In one sentence, what is this export?", [["invoice", "invoices"]]),
               ("Roughly how many invoices are open?", ["25"]),
               ("What kind of follow-up would you suggest for overdue ones?", [])]
        order = [0, 3, 1, 4, 2, 5]
        items = _continued(base, [qs[i] for i in order])
        for t, it in zip(order, items):
            it["needs_detail"] = t < 3
            it["tools"] = _tools_for(["list_invoices"])
        convs.append(items)
    return _by_conversation(convs)


BUILDERS = {"G01": g01, "G04": g04, "G05": g05, "G08": g08, "G10": g10, "G13": g13,
            "G16": g16, "G19": g19, "G22": g22, "G26": g26, "G28": g28}


def build() -> dict:
    """{step: [item, ...]} for every step, with ids and splits."""
    out = {}
    for step, fn in BUILDERS.items():
        version = VERSIONS.get(step, 1)
        rng = random.Random(f"{SEED}-{step}" + (f"-v{version}" if version > 1 else ""))
        items = fn(rng)
        assert len(items) == SIZES.get(step, ITEMS), (step, len(items))
        for n, it in enumerate(items):
            it["id"] = f"{step}-{n:02d}"
            it["step"] = step
            it.setdefault("split", "search" if n < SEARCH else "measure")
            it.setdefault("max_tokens", 200)
        out[step] = items
    return out


def render(sets: dict) -> dict:
    """{relative path: text} for every file the builder writes."""
    files = {}
    for step, items in sets.items():
        files[f"{step}.jsonl"] = "".join(json.dumps(it, ensure_ascii=False, sort_keys=True) + "\n"
                                         for it in items)
    files["tool-registry.yaml"] = _yaml(tool_registry())
    manifest = {"seed": SEED, "items_per_step": ITEMS, "search_items": SEARCH,
                "sizes": SIZES, "versions": VERSIONS,
                "provenance": "written in-house for the step each file is named after",
                "files": {name: hashlib.sha256(text.encode("utf-8")).hexdigest()
                          for name, text in sorted(files.items())}}
    files["MANIFEST.json"] = json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    return files


def _yaml(obj) -> str:
    import yaml
    return yaml.safe_dump(obj, sort_keys=False)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--check", action="store_true", help="exit 1 if the files on disk differ")
    args = ap.parse_args()
    files = render(build())
    if args.check:
        stale = [n for n, t in files.items()
                 if not (OUT / n).exists() or (OUT / n).read_text(encoding="utf-8") != t]
        for n in stale:
            print(f"differs: showcase/{n}")
        return 1 if stale else 0
    OUT.mkdir(exist_ok=True)
    for name, text in files.items():
        (OUT / name).write_text(text, encoding="utf-8", newline="\n")
    print(f"wrote {len(files)} files to {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
