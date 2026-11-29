"""Tests for plugins/delegate/scripts/measure_read_share.py (stdlib only, synthetic transcripts)."""
import json

import pytest

import measure_read_share as m

SECRET = "SECRET-FILE-BODY-must-never-be-printed"


class T:
    """Builds a transcript line by line in Claude Code's JSONL shape."""

    def __init__(self):
        self.lines = []
        self._n = 0

    def call(self, fresh=0, write=0, cached=0, output=0, tools=(), mid=None, w1h=0, split=1):
        self._n += 1
        mid = mid or f"msg_{self._n}"
        usage = {"input_tokens": fresh, "cache_creation_input_tokens": write,
                 "cache_read_input_tokens": cached, "output_tokens": output,
                 "cache_creation": {"ephemeral_5m_input_tokens": write - w1h,
                                    "ephemeral_1h_input_tokens": w1h}}
        blocks = [{"type": "tool_use", "id": tid, "name": name, "input": inp} for tid, name, inp in tools]
        # Claude Code splits one response over several lines, each repeating the usage
        for i in range(split):
            self.lines.append(json.dumps({"type": "assistant", "message": {
                "id": mid, "model": "claude-x", "usage": usage,
                "content": blocks if i == split - 1 else [{"type": "text", "text": "x"}]}}))
        return self

    def result(self, tid, text, file=None, is_error=False):
        rec = {"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": tid, "content": text, "is_error": is_error}]}}
        if file:
            rec["toolUseResult"] = {"type": "text", "file": file}
        self.lines.append(json.dumps(rec))
        return self

    def compact(self):
        self.lines.append(json.dumps({"type": "system", "subtype": "compact_boundary"}))
        return self

    def parse(self):
        return m.parse(self.lines)


def _file(path, total, num=None):
    return {"filePath": path, "numLines": num or total, "startLine": 1, "totalLines": total, "content": SECRET}


def _read(t, tid, path, total, chars, inp_extra=None):
    inp = {"file_path": path, **(inp_extra or {})}
    t.call(fresh=10, tools=[(tid, "Read", inp)])
    t.result(tid, "a" * chars, file=_file(path, total))


def test_full_read_of_large_file_counts_partial_and_small_do_not():
    t = T()
    _read(t, "r1", "D:\\repo\\Big.py", 800, 4000)
    _read(t, "r2", "D:/repo/big2.py", 800, 4000, {"offset": 10, "limit": 50})
    _read(t, "r3", "D:/repo/small.py", 100, 4000)
    t.call(fresh=10)
    reads = t.parse().reads
    assert [(r.path, r.lines, r.tokens) for r in reads] == [("d:/repo/big.py", 800, 1000), ("d:/repo/small.py", 100, 1000)]
    res = m.measure(t.parse(), thresholds=(350,))
    assert res["by_threshold"]["350"]["upper"]["reads"] == 1


def test_split_assistant_lines_are_one_call():
    t = T().call(fresh=100, output=5, split=3).call(fresh=7)
    tr = t.parse()
    assert len(tr.calls) == 2
    assert tr.calls[0].fresh == 100 and tr.calls[0].output == 5


def test_later_edit_excludes_from_lower_bound_only():
    t = T()
    _read(t, "r1", "/r/a.py", 900, 400)
    _read(t, "r2", "/r/b.py", 900, 400)
    t.call(fresh=1, tools=[("e1", "Edit", {"file_path": "/R/A.py"})])
    t.call(fresh=1)
    row = m.measure(t.parse(), thresholds=(350,))["by_threshold"]["350"]
    assert row["upper"]["reads"] == 2
    assert row["lower"]["reads"] == 1


def test_edit_before_the_read_does_not_exclude_it():
    t = T().call(fresh=1, tools=[("e1", "Write", {"file_path": "/r/a.py"})])
    _read(t, "r1", "/r/a.py", 900, 400)
    t.call(fresh=1)
    assert m.measure(t.parse(), thresholds=(350,))["by_threshold"]["350"]["lower"]["reads"] == 1


@pytest.mark.parametrize("cmd,path", [
    ("cat src/big.py", "src/big.py"),
    ("Get-Content D:\\x\\big.py", "D:\\x\\big.py"),
    ("type 'big.py'", "big.py"),
    ("head -n 50 src/big.py", None),
    ("Get-Content big.py -TotalCount 20", None),
    ("cat a.py && rm a.py", None),
    ("cat a.py b.py", None),
    ("cat big.py | grep foo", None),
    ("cat big.py > out.txt", None),
    ("grep foo big.py", None),
    ("cat", None),
])
def test_shell_read_detection(cmd, path):
    assert m.shell_read(cmd) == path


def test_shell_read_counts_by_output_lines():
    t = T().call(fresh=1, tools=[("b1", "Bash", {"command": "cat big.py"}),
                                ("b2", "PowerShell", {"command": "Get-Content small.py"})])
    t.result("b1", "line\n" * 600)
    t.result("b2", "line\n" * 10)
    t.call(fresh=1)
    reads = t.parse().reads
    assert [(r.tool, r.lines > 350) for r in reads] == [("Bash", True), ("PowerShell", False)]


def test_error_results_are_not_reads_but_count_as_tool_result_tokens():
    t = T().call(fresh=1, tools=[("r1", "Read", {"file_path": "/x"})])
    t.result("r1", "b" * 40, file=_file("/x", 900), is_error=True)
    tr = t.parse()
    assert tr.reads == [] and tr.tool_result_tokens == 10


def test_cost_is_write_rate_on_entry_then_read_rate_until_compaction():
    t = T()
    t.call(fresh=1, tools=[("r1", "Read", {"file_path": "/a"})])           # call 0
    t.result("r1", "a" * 4000, file=_file("/a", 900))                      # 1000 tokens
    t.call(fresh=0, write=2000, cached=5000)                               # call 1: enters (5m write)
    t.call(cached=5000)                                                    # call 2: carried
    t.call(cached=5000)                                                    # call 3: carried
    t.compact()
    t.call(cached=5000)                                                    # call 4: gone
    tr = t.parse()
    cost = m.delegable_cost(tr, tr.reads)
    assert cost == pytest.approx(1000 * 1.25 + 2 * 1000 * 0.1)


def test_one_hour_write_rate_is_used():
    t = T()
    t.call(fresh=1, tools=[("r1", "Read", {"file_path": "/a"})])
    t.result("r1", "a" * 4000, file=_file("/a", 900))
    t.call(write=2000, w1h=2000)
    tr = t.parse()
    assert m.delegable_cost(tr, tr.reads) == pytest.approx(1000 * 2.0)


def test_resident_tokens_are_clamped_to_the_calls_real_context():
    t = T()
    t.call(fresh=1, tools=[("r1", "Read", {"file_path": "/a"})])
    t.result("r1", "a" * 40000, file=_file("/a", 900))   # claims 10,000 tokens
    t.call(write=500)                                    # but the call only had 500
    tr = t.parse()
    assert m.delegable_cost(tr, tr.reads) == pytest.approx(500 * 1.25)


def test_read_after_the_last_call_costs_nothing():
    t = T().call(fresh=1, tools=[("r1", "Read", {"file_path": "/a"})])
    t.result("r1", "a" * 4000, file=_file("/a", 900))
    tr = t.parse()
    assert m.delegable_cost(tr, tr.reads) == 0.0


def test_bad_lines_are_counted_not_fatal():
    tr = m.parse(["not json", "[1,2]", json.dumps({"type": "user"})])
    assert tr.bad_lines == 1 and tr.calls == []


def test_main_splits_subagents_and_never_prints_content(tmp_path, capsys):
    root = tmp_path / "projects"
    for rel in ("p1/s1.jsonl", "p1/s1/subagents/agent-a.jsonl"):
        t = T()
        _read(t, "r1", "/repo/big.py", 900, 4000)
        t.call(write=1500)
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("\n".join(t.lines), encoding="utf-8")
    out_json = tmp_path / "out" / "share.json"
    assert m.main(["--root", str(root), "--json", str(out_json), "--thresholds", "350"]) == 0
    stdout = capsys.readouterr().out
    data = out_json.read_text(encoding="utf-8")
    assert SECRET not in stdout and SECRET not in data
    report = json.loads(data)["report"]
    assert report["main"]["transcripts"] == 1 and report["subagent"]["transcripts"] == 1
    lower = report["all"]["by_threshold"]["350"]["lower"]
    assert lower["reads"] == 2 and lower["input_cost_share"] > 0


def test_missing_root_returns_2(tmp_path):
    assert m.main(["--root", str(tmp_path / "nope")]) == 2
