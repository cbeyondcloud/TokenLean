---
name: bulk-reader
description: Answer a question about one or more large files without reading them into context. Use when you need to find, locate or understand something in files over a few hundred lines (where a function is defined, how modules connect, what a config sets), or when a whole-file read was denied by the delegate hook. Not for editing, and not when you need the exact text.
allowed-tools: Bash, PowerShell
---

# bulk-reader

A cheap worker model reads the files and answers your question. Only its short answer
enters your context. The call goes through the TokenLean proxy.

## Run it

```
python "${CLAUDE_PLUGIN_ROOT}/scripts/bulk_read.py" --question "<one specific question>" <path> [<path> ...]
```

Use `python3` if `python` is not on the PATH.

## Write a good question

- Ask one specific thing and say what form you want back: "List every function that writes to
  Redis, with its line number", not "summarise this file".
- Send every file the answer depends on in one call.
- The answer cites `path:line`. Follow up with `Read` using `offset` and `limit` on those lines
  when you need the exact text.

## When not to use it

- **Editing.** An edit needs the exact content. Read the range with `offset` and `limit`.
- **Subtle correctness questions** (race conditions, security review, off-by-one). The worker
  can miss them. Use it to find where to look, then read that range yourself.
- **Small files.** Reading them directly is cheaper than a second model call.

## If it fails

The script prints the reason on stderr and exits non-zero (file too large for the worker,
proxy unreachable, quota, a guardrail blocked the request, or the worker returned an empty answer
twice: the script already asks once more after an empty one). Do not retry in a loop: read
the files directly in ranges with `offset` and `limit`.
