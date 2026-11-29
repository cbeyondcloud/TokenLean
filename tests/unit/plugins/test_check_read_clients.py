"""The delegate hook's adapters for Codex CLI, Gemini CLI and Cursor.

Input and reply shapes are the ones each agent documents (fetched 2026-11-27). Where a
field is undocumented (Cursor's Read input, the nesting of Gemini's arguments) the
adapter accepts the plausible spellings and otherwise lets the call run.
"""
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


def deny(payload, client):
    return check_read.decide(payload, ENV, client=client)


# ── Codex: no read tool; shell reads arrive as Bash ──────────────────────────
def test_codex_denies_a_whole_file_shell_read(big):
    assert deny({"tool_name": "Bash", "tool_input": {"command": "cat big.py"}, "cwd": str(big.parent)}, "codex")


def test_codex_has_no_read_tool_to_intercept(big):
    assert deny({"tool_name": "Read", "tool_input": {"file_path": str(big)}}, "codex") is None


# ── Gemini CLI: read_file / run_shell_command ────────────────────────────────
def test_gemini_denies_read_file_and_allows_a_range(big):
    assert deny({"tool_name": "read_file", "tool_input": {"file_path": str(big)}}, "gemini")
    assert deny({"tool_name": "read_file", "tool_input": {"file_path": str(big), "offset": 0, "limit": 50}},
                "gemini") is None


def test_gemini_arguments_are_found_under_either_key(big):
    assert deny({"tool_name": "read_file", "tool_args": {"file_path": str(big)}}, "gemini")


def test_gemini_shell_read_honours_dir_path(big, tmp_path):
    payload = {"tool_name": "run_shell_command", "cwd": str(tmp_path.parent),
               "tool_input": {"command": "cat big.py", "dir_path": str(big.parent)}}
    assert deny(payload, "gemini")


# ── Cursor: preToolUse with Read / Shell ─────────────────────────────────────
@pytest.mark.parametrize("key", ["file_path", "path", "target_file"])
def test_cursor_read_accepts_the_plausible_path_keys(big, key):
    assert deny({"tool_name": "Read", "tool_input": {key: str(big)}}, "cursor")


@pytest.mark.parametrize("rng", [{"offset": 1}, {"limit": 20}, {"start_line": 1, "end_line": 20}])
def test_cursor_read_with_any_range_is_left_alone(big, rng):
    assert deny({"tool_name": "Read", "tool_input": {"path": str(big), **rng}}, "cursor") is None


def test_cursor_shell_uses_working_directory_then_workspace_root(big):
    assert deny({"tool_name": "Shell", "tool_input": {"command": "cat big.py",
                                                      "working_directory": str(big.parent)}}, "cursor")
    assert deny({"tool_name": "Shell", "tool_input": {"command": "cat big.py"},
                 "workspace_roots": [str(big.parent)]}, "cursor")


def test_unknown_tools_and_unconfigured_proxy_are_left_alone(big):
    for client in ("codex", "gemini", "cursor"):
        assert deny({"tool_name": "write_file", "tool_input": {"file_path": str(big)}}, client) is None
    assert check_read.decide({"tool_name": "read_file", "tool_input": {"file_path": str(big)}}, {},
                             client="gemini") is None


# ── replies in each agent's own format ───────────────────────────────────────
def test_replies():
    claude = json.loads(check_read.reply("codex", "why")[0])["hookSpecificOutput"]
    assert claude["permissionDecision"] == "deny" and claude["permissionDecisionReason"] == "why"
    assert json.loads(check_read.reply("gemini", "why")[0]) == {"decision": "deny", "reason": "why"}
    cursor = json.loads(check_read.reply("cursor", "why")[0])
    assert cursor["permission"] == "deny" and cursor["agent_message"] == "why"
    for client in ("claude", "codex", "gemini"):
        assert check_read.reply(client, None) == ("", 0)
    # Cursor reads unparseable output as a deny, so "carry on" must be explicit
    assert json.loads(check_read.reply("cursor", None)[0]) == {"permission": "allow"}


@pytest.mark.parametrize("stdin", ["", "not json", "[1]"])
def test_cursor_garbage_still_gets_an_explicit_allow(stdin, monkeypatch, capsys):
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
    assert check_read.main(["--client", "cursor"]) == 0
    assert json.loads(capsys.readouterr().out) == {"permission": "allow"}


def test_bad_command_line_fails_open(capsys):
    assert check_read.main(["--client", "nope"]) == 0


# ── printed configs and the Codex plugin manifest ────────────────────────────
def test_printed_configs_point_at_this_script_with_the_right_client():
    script = (PLUGIN / "scripts" / "check_read.py").as_posix()
    g = check_read.config("gemini")["hooks"]["BeforeTool"][0]
    assert g["matcher"] == "read_file|run_shell_command" and g["hooks"][0]["timeout"] == 10000
    c = check_read.config("cursor")
    assert c["version"] == 1 and c["hooks"]["preToolUse"][0]["matcher"] == "Read|Shell"
    x = check_read.config("codex")["hooks"]["PreToolUse"][0]
    assert x["matcher"] == "Bash"
    for client, cmd in (("gemini", g["hooks"][0]["command"]), ("cursor", c["hooks"]["preToolUse"][0]["command"]),
                        ("codex", x["hooks"][0]["command"])):
        assert script in cmd and cmd.endswith(f"--client {client}")
    with pytest.raises(ValueError):
        check_read.config("claude")


def test_print_config_runs_as_a_script():
    proc = subprocess.run([sys.executable, str(PLUGIN / "scripts" / "check_read.py"), "--print-config", "cursor"],
                          capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and json.loads(proc.stdout)["version"] == 1


def test_codex_plugin_manifest_points_at_a_codex_hook():
    manifest = json.loads((PLUGIN / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8"))
    hooks = json.loads((PLUGIN / manifest["hooks"]).read_text(encoding="utf-8"))
    (entry,) = hooks["hooks"]["PreToolUse"]
    assert entry["matcher"] == "Bash"
    cmd = entry["hooks"][0]["command"]
    assert "$PLUGIN_ROOT/scripts/check_read.py" in cmd and "--client codex" in cmd


def test_stdin_with_a_utf8_bom_is_still_read(big, monkeypatch, capsys):
    """PowerShell prefixes piped text with a byte-order mark. Unhandled, json rejects it and
    the hook fails open on every read: found 2026-11-27 driving the Cursor command by hand."""
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    raw = json.dumps({"tool_name": "Read", "tool_input": {"path": str(big)}}).encode("utf-8-sig")
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw), encoding="utf-8"))
    assert check_read.main(["--client", "cursor"]) == 0
    assert json.loads(capsys.readouterr().out)["permission"] == "deny"
