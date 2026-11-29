"""Decision table for the delegate plugin's PreToolUse hook (plugins/delegate/scripts/check_read.py)."""
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

import check_read

PLUGIN = Path(check_read.__file__).resolve().parents[1]

ENV = {"TOKENLEAN_BASE_URL": "http://localhost:4000", "TOKENLEAN_API_KEY": "placeholder-key"}


@pytest.fixture
def big(tmp_path):
    p = tmp_path / "big.py"
    p.write_text("x = 1\n" * 400, encoding="utf-8")
    return p


@pytest.fixture
def small(tmp_path):
    p = tmp_path / "small.py"
    p.write_text("x = 1\n" * 350, encoding="utf-8")  # exactly at the threshold
    return p


def read(path, **extra):
    return {"tool_name": "Read", "tool_input": {"file_path": str(path), **extra}}


def test_whole_read_of_large_file_is_denied_with_a_usable_reason(big):
    reason = check_read.decide(read(big), ENV)
    assert reason and "bulk_read.py" in reason and "--question" in reason
    assert "line range" in reason and str(big) in reason


@pytest.mark.parametrize("extra", [{"offset": 10}, {"limit": 50}, {"offset": 0, "limit": 2000}])
def test_partial_reads_are_left_alone(big, extra):
    assert check_read.decide(read(big, **extra), ENV) is None


def test_file_at_the_threshold_is_left_alone(small):
    assert check_read.decide(read(small), ENV) is None


def test_threshold_is_configurable(small):
    assert check_read.decide(read(small), {**ENV, "TOKENLEAN_DELEGATE_MIN_LINES": "100"})
    assert check_read.decide(read(small), {**ENV, "TOKENLEAN_DELEGATE_MIN_LINES": "junk"}) is None


@pytest.mark.parametrize("env", [
    {},                                                       # nothing configured
    {"TOKENLEAN_BASE_URL": "http://localhost:4000"},          # no key
    {"TOKENLEAN_API_KEY": "placeholder-key"},                 # no URL: never guess one
    {**ENV, "TOKENLEAN_DELEGATE": "off"},
    {"ANTHROPIC_BASE_URL": "https://api.anthropic.com", "ANTHROPIC_AUTH_TOKEN": "placeholder"},
])
def test_fails_open_when_delegation_cannot_serve_the_read(big, env):
    assert check_read.decide(read(big), env) is None


def test_claude_code_already_on_the_proxy_needs_no_extra_setup(big):
    env = {"ANTHROPIC_BASE_URL": "http://localhost:4000/", "ANTHROPIC_AUTH_TOKEN": "placeholder-key"}
    assert check_read.decide(read(big), env)


def test_missing_binary_and_non_text_files_are_left_alone(tmp_path, big):
    assert check_read.decide(read(tmp_path / "nope.py"), ENV) is None
    binary = tmp_path / "blob.dat"
    binary.write_bytes(b"\0\n" * 1000)
    assert check_read.decide(read(binary), ENV) is None
    pdf = tmp_path / "doc.pdf"
    pdf.write_text("x\n" * 1000, encoding="utf-8")
    assert check_read.decide(read(pdf), ENV) is None


def test_file_without_trailing_newline_counts_its_last_line(tmp_path):
    p = tmp_path / "f.py"
    p.write_text("\n".join(["x"] * 351), encoding="utf-8")
    assert check_read.decide(read(p), ENV)


@pytest.mark.parametrize("tool", ["Bash", "PowerShell"])
def test_shell_whole_file_read_is_denied_relative_to_cwd(big, tool):
    payload = {"tool_name": tool, "tool_input": {"command": "cat big.py"}, "cwd": str(big.parent)}
    assert check_read.decide(payload, ENV)


@pytest.mark.parametrize("cmd", [
    "cat big.py | grep x", "head -n 20 big.py", "cat big.py > copy.py",
    "Get-Content big.py -TotalCount 20", "pytest big.py", "python big.py",
])
def test_other_shell_commands_are_left_alone(big, cmd):
    payload = {"tool_name": "Bash", "tool_input": {"command": cmd}, "cwd": str(big.parent)}
    assert check_read.decide(payload, ENV) is None


def test_other_tools_are_left_alone(big):
    assert check_read.decide({"tool_name": "Edit", "tool_input": {"file_path": str(big)}}, ENV) is None


def test_main_emits_the_current_deny_schema(big, monkeypatch, capsys):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(read(big))))
    assert check_read.main([]) == 0
    out = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert out["hookEventName"] == "PreToolUse" and out["permissionDecision"] == "deny"
    assert out["permissionDecisionReason"]


@pytest.mark.parametrize("stdin", ["", "not json", "[1, 2]", '{"tool_name": "Read", "tool_input": 7}'])
def test_main_is_silent_and_exits_zero_on_garbage(stdin, monkeypatch, capsys):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    assert check_read.main([]) == 0
    assert capsys.readouterr().out == ""


def test_runs_as_a_script_the_way_the_hook_invokes_it(big):
    """The hook runs `python <root>/scripts/check_read.py`; the sibling import must resolve."""
    import os
    env = {**os.environ, **ENV}
    env.pop("TOKENLEAN_DELEGATE", None)
    proc = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "check_read.py")],
                          input=json.dumps(read(big)), capture_output=True, text=True, env=env, timeout=30)
    assert proc.returncode == 0, proc.stderr
    assert json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
