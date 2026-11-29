#!/usr/bin/env python3
"""Pre-tool hook: stop a whole-file read of a large file and point at the worker script.

    python check_read.py [--client claude|codex|gemini|cursor]
    python check_read.py --print-config gemini|cursor|codex

One decision, four ways of being asked. Each coding agent sends its own JSON on stdin and
expects its own reply; the adapter for ``--client`` translates both, and the decision in
between is the same for every agent:

* a read is denied only if it is a whole-file read of a text file over the threshold
  (default 350 lines, ``TOKENLEAN_DELEGATE_MIN_LINES``);
* a shell command counts only if it is a single unpiped, unredirected ``cat`` / ``type`` /
  ``Get-Content`` of one file;
* it never blocks a read that delegation cannot serve: with no proxy configured, with
  ``TOKENLEAN_DELEGATE=off``, on unrecognised input, or on any error it lets the call run.

``--print-config`` prints the hook registration for that agent with this file's absolute
path filled in, for pasting into the agent's config (it writes nothing).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple

from _common import SKIP_SUFFIXES, count_lines, endpoint, min_lines, shell_read

HERE = Path(__file__).resolve().parent
# Any of these in a read tool's input means the agent asked for a range, not the file.
_RANGE_KEYS = ("offset", "limit", "start_line", "end_line", "line_start", "line_end", "lines")
_PATH_KEYS = ("file_path", "path", "target_file", "filePath", "absolute_path")


def _inp(payload: dict) -> dict:
    for key in ("tool_input", "tool_args", "arguments", "args"):
        if isinstance(payload.get(key), dict):
            return payload[key]
    return {}


def _read_target(inp: dict) -> Optional[str]:
    if any(inp.get(k) is not None for k in _RANGE_KEYS):
        return None
    for k in _PATH_KEYS:
        if isinstance(inp.get(k), str) and inp[k].strip():
            return inp[k]
    return None


# client -> (read tool names, shell tool names, key holding the shell's working directory)
TOOLS: Dict[str, Tuple[set, set, Optional[str]]] = {
    "claude": ({"Read"}, {"Bash", "PowerShell"}, None),
    # Codex documents no file-read tool: reads it does through the shell arrive as Bash.
    "codex": (set(), {"Bash"}, None),
    "gemini": ({"read_file"}, {"run_shell_command"}, "dir_path"),
    "cursor": ({"Read"}, {"Shell"}, "working_directory"),
}


def target(payload: dict, client: str) -> Tuple[Optional[str], Optional[str]]:
    """(path the call would read whole, directory a relative path is relative to)."""
    reads, shells, cwd_key = TOOLS[client]
    tool, inp = payload.get("tool_name"), _inp(payload)
    cwd = payload.get("cwd")
    if not cwd and isinstance(payload.get("workspace_roots"), list) and payload["workspace_roots"]:
        cwd = payload["workspace_roots"][0]
    if tool in reads:
        return _read_target(inp), cwd
    if tool in shells:
        if cwd_key and isinstance(inp.get(cwd_key), str) and inp[cwd_key]:
            cwd = inp[cwd_key] if os.path.isabs(inp[cwd_key]) else os.path.join(cwd or "", inp[cwd_key])
        return shell_read(inp.get("command") or ""), cwd
    return None, cwd


def decide(payload: dict, env: Mapping[str, str] = os.environ, client: str = "claude") -> Optional[str]:
    """The reason to deny this tool call, or None to let it run."""
    if endpoint(env) is None:
        return None
    raw, cwd = target(payload, client)
    if not raw or not isinstance(raw, str):
        return None
    path = Path(os.path.expanduser(raw))
    if not path.is_absolute():
        path = Path(cwd or os.getcwd()) / path
    if path.suffix.lower() in SKIP_SUFFIXES:
        return None
    threshold = min_lines(env)
    n = count_lines(str(path), threshold)
    if n is None or n <= threshold:
        return None
    script = (HERE / "bulk_read.py").as_posix()
    return (
        f"{raw} has more than {threshold} lines, so it is not read whole. To find or "
        f"understand something in it, ask a worker model instead: "
        f'python "{script}" --question "<what you need to know>" "{raw}" '
        f"(several paths are allowed; the answer cites path:line). To edit it, or if the "
        f"worker call fails, read only the lines you need (a line range, not the whole file)."
    )


def reply(client: str, reason: Optional[str]) -> Tuple[str, int]:
    """(stdout, exit code) in the agent's own format. No reason means let the call run."""
    if client == "cursor":
        # Cursor treats unparseable output from a permission hook as a deny, so even
        # "carry on" has to be said explicitly.
        if reason is None:
            return json.dumps({"permission": "allow"}), 0
        return json.dumps({"permission": "deny", "agent_message": reason,
                           "user_message": "Large file: delegated to the worker model (TokenLean)."}), 0
    if reason is None:
        return "", 0
    if client == "gemini":
        return json.dumps({"decision": "deny", "reason": reason}), 0
    # Claude Code and Codex share the PreToolUse reply.
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                              "permissionDecision": "deny",
                                              "permissionDecisionReason": reason}}), 0


def _command(client: str) -> str:
    """This hook's command line with absolute, forward-slash paths."""
    exe, script = Path(sys.executable).as_posix(), (HERE / "check_read.py").as_posix()
    if " " not in exe + script:
        return f"{exe} {script} --client {client}"
    if client == "cursor" and os.name == "nt":  # Cursor runs hooks through PowerShell on Windows
        return f'& "{exe}" "{script}" --client {client}'
    return f'"{exe}" "{script}" --client {client}'


def config(client: str) -> Dict[str, Any]:
    """The hook registration for `client`, to paste into its config file."""
    cmd = _command(client)
    if client == "gemini":  # .gemini/settings.json (timeout in milliseconds)
        return {"hooks": {"BeforeTool": [{"matcher": "read_file|run_shell_command", "hooks": [
            {"type": "command", "name": "tokenlean-delegate", "command": cmd, "timeout": 10000}]}]}}
    if client == "cursor":  # .cursor/hooks.json (timeout in seconds)
        return {"version": 1, "hooks": {"preToolUse": [
            {"type": "command", "matcher": "Read|Shell", "command": cmd, "timeout": 10}]}}
    if client == "codex":  # ~/.codex/hooks.json or .codex/hooks.json (timeout in seconds)
        return {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [
            {"type": "command", "command": cmd, "timeout": 10,
             "statusMessage": "TokenLean delegate: checking file size"}]}]}}
    raise ValueError(f"no printed config for {client}: Claude Code installs it as a plugin")


def _stdin_text() -> str:
    """Stdin as text. Windows hosts that pipe through PowerShell prefix a UTF-8 byte-order
    mark, which json rejects, and the hook would then let every read through."""
    buf = getattr(sys.stdin, "buffer", None)
    if buf is None:
        return sys.stdin.read().lstrip("﻿")
    return buf.read().decode("utf-8-sig", errors="replace")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Pre-tool hook for large-file reads.")
    ap.add_argument("--client", choices=sorted(TOOLS), default="claude")
    ap.add_argument("--print-config", choices=["codex", "cursor", "gemini"])
    try:
        args = ap.parse_args(argv)
    except SystemExit:
        return 0  # a hook must never break a read, not even on a bad command line
    if args.print_config:
        print(json.dumps(config(args.print_config), indent=2))
        return 0
    reason = None
    try:
        payload = json.loads(_stdin_text())
        if isinstance(payload, dict):
            reason = decide(payload, client=args.client)
    except Exception:  # noqa: BLE001 - fail open
        reason = None
    out, code = reply(args.client, reason)
    if out:
        sys.stdout.write(out)
    return code


if __name__ == "__main__":
    sys.exit(main())
