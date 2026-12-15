#!/usr/bin/env python3
"""SessionEnd hook: close the worktrees this session created (grimdex-d035).

Runs `worktree_reaper.py closeout --session <id> --apply --min-idle-hours 1`.
Only checkouts that are clean, merged, free of non-generated ignored data and
unused by any process, session or schedule are removed (`git worktree remove`,
no --force, branch kept). Every kept checkout and its exact reason is written to
~/.claude/grimdex-worktrees/logs/<date>.md. The hour guard leaves a checkout another
session may have just created alone; the weekly sweep catches anything left.

Fails open: an error never blocks the session from ending.
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def main() -> int:
    try:
        evt = json.loads(sys.stdin.read() or "{}")
        sid = evt.get("session_id")
        if not sid:
            return 0
        import worktree_reaper as wr
        owners = wr.load_owners()
        if not any(o.get("session") == sid for o in owners.values()):
            return 0
        root = str(wr.DEFAULT_ROOT)
        wr.main(["--root", root, "closeout", "--session", sid, "--apply", "--min-idle-hours",
                 os.environ.get("WORKTREE_CLOSEOUT_IDLE_HOURS", "1")])
    except Exception as e:  # fail open
        print(f"worktree-closeout: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
