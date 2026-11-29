"""Shared by the hook, the worker script and the measurement script. Standard library only."""
from __future__ import annotations

import os
import re
from typing import Mapping, Optional, Tuple

DEFAULT_MIN_LINES = 350
_OFF = {"off", "0", "false", "no"}
# Whole-file shell reads. head/tail are partial by nature and are never treated as one.
_WHOLE_FILE_CMDS = {"cat", "less", "more", "type", "get-content", "gc"}
# Flags that make Get-Content partial.
_PARTIAL_FLAGS = {"-totalcount", "-tail", "-first", "-head", "-last"}
_SPLIT = re.compile(r"\s+")
# Never delegated: the worker is sent text.
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".pdf", ".ipynb",
                 ".zip", ".gz", ".tar", ".whl", ".exe", ".dll", ".so", ".bin"}


def endpoint(env: Mapping[str, str] = os.environ) -> Optional[Tuple[str, str]]:
    """(base_url, key) of the proxy the worker call goes to, or None when delegation is off.

    ``TOKENLEAN_BASE_URL`` / ``TOKENLEAN_API_KEY`` win. Otherwise a Claude Code that is
    already routed through the proxy (``ANTHROPIC_BASE_URL`` + ``ANTHROPIC_AUTH_TOKEN``)
    needs no further setup. A key is never sent anywhere without an explicit base URL.
    """
    if env.get("TOKENLEAN_DELEGATE", "").strip().lower() in _OFF:
        return None
    base = env.get("TOKENLEAN_BASE_URL") or env.get("ANTHROPIC_BASE_URL") or ""
    key = env.get("TOKENLEAN_API_KEY") or env.get("ANTHROPIC_AUTH_TOKEN") or ""
    base = base.strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[:-3]
    if not base or not key.strip() or "api.anthropic.com" in base:
        return None
    return base, key.strip()


def min_lines(env: Mapping[str, str] = os.environ) -> int:
    try:
        n = int(env.get("TOKENLEAN_DELEGATE_MIN_LINES", ""))
    except ValueError:
        return DEFAULT_MIN_LINES
    return n if n > 0 else DEFAULT_MIN_LINES


def shell_read(command: str) -> Optional[str]:
    """The path a shell command reads whole, or None.

    Only a single, unpiped, unredirected ``cat`` / ``type`` / ``Get-Content`` (and the
    like) of one file counts; anything piped, redirected, chained or partial is left alone.
    """
    cmd = (command or "").strip()
    if not cmd or any(ch in cmd for ch in "|><;&\n"):
        return None
    parts = [p for p in _SPLIT.split(cmd) if p]
    if parts[0].lower() not in _WHOLE_FILE_CMDS:
        return None
    flags = {p.lower() for p in parts[1:] if p.startswith("-")}
    if flags & _PARTIAL_FLAGS:
        return None
    args = [p for p in parts[1:] if not p.startswith("-")]
    if len(args) != 1:
        return None
    return args[0].strip("\"'")


def count_lines(path: str, stop_after: int) -> Optional[int]:
    """Lines in a text file, counting no further than ``stop_after + 1``.

    None for a file that is missing, unreadable or binary (a NUL byte in the first 8 KiB).
    """
    try:
        with open(path, "rb") as fh:
            head = fh.read(8192)
            if b"\0" in head:
                return None
            n = head.count(b"\n")
            last = head[-1:] if head else b"\n"
            while n <= stop_after:
                chunk = fh.read(1 << 16)
                if not chunk:
                    break
                n += chunk.count(b"\n")
                last = chunk[-1:]
            return n + (0 if last == b"\n" else 1)
    except OSError:
        return None
