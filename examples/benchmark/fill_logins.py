"""Give the local stack its own passwords, so a fresh clone can start.

docker-compose.yml refuses to start without the Redis password, the Qdrant key and the
Langfuse and Grafana admin passwords, and Postgres never becomes healthy without
DB_PASSWORD; `.env.template` ships all five empty. Both launchers (run.ps1 / run.sh) call
this before their first docker compose command. Python, so Windows needs no bash.

A value already set, in .env or in the environment, is kept. New values are random,
written only to .env and never printed.
"""
from __future__ import annotations

import os
import re
import secrets
import sys
from pathlib import Path

LOGINS = ("DB_PASSWORD", "REDIS_PASSWORD", "QDRANT_API_KEY",
          "LANGFUSE_INIT_USER_PASSWORD", "GRAFANA_PASSWORD")


def fill(env_file: Path, environ=os.environ) -> list:
    """Fill the empty logins in ``env_file``; return the names that were generated."""
    text = env_file.read_bytes().decode("utf-8-sig") if env_file.exists() else ""
    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    made = []
    for name in LOGINS:
        if environ.get(name):
            continue
        pattern = re.compile(rf"^\s*(?:export\s+)?{name}\s*=(.*)$")
        found = [(i, m.group(1).strip()) for i, line in enumerate(lines)
                 if (m := pattern.match(line))]
        # The last assignment is the one compose reads.
        if found:
            value = found[-1][1].strip("\"'")
            if value and not value.startswith("#"):
                continue
            lines[found[-1][0]] = f"{name}={secrets.token_hex(24)}"
        else:
            lines.append(f"{name}={secrets.token_hex(24)}")
        made.append(name)
    if made:
        env_file.write_bytes((newline.join(lines) + newline).encode("utf-8"))
    return made


def main(argv=None) -> int:
    args = sys.argv[1:] if argv is None else argv
    for name in fill(Path(args[0] if args else ".env")):
        print(f"[benchmark] generated {name} into .env (local stack only)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
