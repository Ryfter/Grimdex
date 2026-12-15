#!/usr/bin/env python3
"""PostToolUse(Bash) hook: record which session created a git worktree (grimdex-d035).

When a Bash command contains `worktree add`, every linked worktree created in the
last 10 minutes that nobody owns yet is claimed for this session in
~/.claude/grimdex-worktrees/owners.json. The SessionEnd hook (worktree-closeout.py) then
removes the session's checkouts that are clean, merged and unused.

Never blocks and never prints on success; any error is swallowed (fail open).
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> int:
    try:
        evt = json.loads(sys.stdin.read() or "{}")
        if evt.get("tool_name") != "Bash":
            return 0
        cmd = (evt.get("tool_input") or {}).get("command") or ""
        if "worktree" not in cmd or " add" not in cmd:
            return 0
        import worktree_reaper as wr
        root = wr.DEFAULT_ROOT
        wr.claim_recent(evt.get("session_id") or "unknown", evt.get("cwd") or os.getcwd(), root, cmd)
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
