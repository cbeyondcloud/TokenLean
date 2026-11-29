"""The delegate benchmark's answer key (derived with ast) and its scoring."""
import importlib.util
import json
import sys
from pathlib import Path

import _common

EVALS = Path(_common.__file__).resolve().parents[1] / "evals"
# A name of its own: as "run_benchmark" it shadowed examples/benchmark/run_benchmark.py in
# sys.modules, and every later test importing that module failed to collect.
_spec = importlib.util.spec_from_file_location("delegate_run_benchmark", EVALS / "run_benchmark.py")
rb = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = rb
_spec.loader.exec_module(rb)

SOURCE = '''import os


def alpha():
    def inner():
        pass


class Beta:
    def method(self):
        pass


async def gamma():
    pass
'''


def test_expected_definitions_are_top_level_only(tmp_path):
    f = tmp_path / "m.py"
    f.write_text(SOURCE, encoding="utf-8")
    assert rb.expected_definitions(f) == [("alpha", 4), ("Beta", 9), ("gamma", 14)]


def test_score_counts_names_and_lines_within_one():
    expected = [("alpha", 4), ("Beta", 9), ("gamma", 14)]
    answer = "- m.py:4 alpha\n- m.py:10 Beta\n- m.py:30 alphabet\n"
    s = rb.score(answer, expected)
    assert s == {"expected": 3, "found": 2, "name_recall": 2 / 3, "line_accuracy": 1.0}
    wrong_line = rb.score("- m.py:40 alpha", [("alpha", 4)])
    assert wrong_line["line_accuracy"] == 0.0


def test_a_name_inside_another_identifier_is_not_a_hit():
    assert rb.score("- m.py:4 self.alpha_x\n- m.py:4 obj.alpha", [("alpha", 4)])["found"] == 0


def test_empty_expectation_is_reported_not_divided():
    assert rb.score("anything", []) == {"expected": 0, "found": 0, "name_recall": None, "line_accuracy": None}


def test_every_scenario_path_exists_and_parses():
    root = EVALS.parents[2]
    for sc in json.loads((EVALS / "benchmarks.json").read_text(encoding="utf-8"))["scenarios"]:
        for p in sc["paths"]:
            assert rb.expected_definitions(root / p), p
