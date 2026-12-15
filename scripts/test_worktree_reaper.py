"""worktree_reaper: a finished checkout goes; anything that could lose work stays (grimdex-d035)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import worktree_reaper as wr  # noqa: E402

HOOKS = Path(__file__).resolve().parent


def sh(cwd, *args):
    return subprocess.run(list(args), cwd=cwd, check=True, capture_output=True, text=True).stdout


@pytest.fixture
def env(tmp_path, monkeypatch):
    """A ~/Dev-like root holding one repo with a main branch, isolated state."""
    root = tmp_path / "Dev"
    repo = root / "app"
    repo.mkdir(parents=True)
    sh(repo, "git", "init", "-q", "-b", "main")
    sh(repo, "git", "config", "user.email", "worktree-test")
    sh(repo, "git", "config", "user.name", "t")
    (repo / ".gitignore").write_text("node_modules/\n.private/\n")
    (repo / "a.txt").write_text("a\n")
    sh(repo, "git", "add", ".gitignore", "a.txt")
    sh(repo, "git", "commit", "-q", "-m", "init")
    state = tmp_path / "state"
    monkeypatch.setattr(wr, "STATE_DIR", state)
    monkeypatch.setattr(wr, "OWNERS", state / "owners.json")
    monkeypatch.setattr(wr, "REPORT_DIR", tmp_path / "reports")
    monkeypatch.setattr(wr, "LAUNCH_AGENTS", tmp_path / "LaunchAgents")
    monkeypatch.setattr(wr, "claude_sessions", lambda: [])
    monkeypatch.setenv("WORKTREE_REAPER_HOME", str(state))
    monkeypatch.setenv("WORKTREE_REAPER_REPORTS", str(tmp_path / "reports"))
    monkeypatch.setenv("WORKTREE_REAPER_ROOT", str(root))
    return root, repo


def add_wt(repo, name, branch=None, base="main"):
    path = repo.parent / name
    args = ["git", "worktree", "add", "-q"] + (["-b", branch] if branch else ["--detach"]) + [str(path), base]
    sh(repo, *args)
    return path


def commit(wt, name="b.txt"):
    (wt / name).write_text("x\n")
    sh(wt, "git", "add", name)
    sh(wt, "git", "commit", "-q", "-m", f"add {name}")


def merge(repo, branch):
    sh(repo, "git", "merge", "-q", "--ff-only", branch)


def classify(root, path, min_idle=0):
    rows = wr.by_paths([str(path)], root)
    assert rows, f"{path} not registered"
    return wr.classify(rows[0], wr.Live(), time.time(), min_idle, {})


def registered(repo, path):
    return any(os.path.realpath(w["worktree"]) == os.path.realpath(path) for w in wr.worktrees(repo))


def test_completed_task_checkout_disappears_and_branch_survives(env):
    root, repo = env
    wt = add_wt(repo, "app-feat", "feat")
    commit(wt)
    merge(repo, "feat")
    (wt / "node_modules").mkdir()
    (wt / "node_modules" / "x.js").write_text("cache")  # generated cache does not block
    wr.main(["--root", str(root), "claim", str(wt), "--task", "T-1"])
    assert wr.main(["--root", str(root), "closeout", "--task", "T-1", "--apply"]) == 0
    assert not wt.exists()
    assert not registered(repo, wt)
    assert sh(repo, "git", "rev-parse", "--verify", "refs/heads/feat").strip()
    assert wr.load_owners() == {}


@pytest.mark.parametrize("setup, reason", [
    (lambda wt: (wt / "a.txt").write_text("changed\n"), "uncommitted"),
    (lambda wt: (wt / "new.txt").write_text("n\n"), "uncommitted or untracked"),
    (lambda wt: ((wt / ".private").mkdir(), (wt / ".private" / "report.md").write_text("r")),
     "ignored local data that removal would delete: .private/"),
    (lambda wt: commit(wt, "c.txt"), "1 commit(s) not in main"),
    (lambda wt: sh(wt, "git", "worktree", "lock", "--reason", "deploy", str(wt)), "locked: deploy"),
])
def test_unsafe_checkouts_are_kept_with_reason(env, setup, reason):
    root, repo = env
    wt = add_wt(repo, "app-x", "x")
    setup(wt)
    row = classify(root, wt)
    assert row["action"] == "keep"
    assert any(reason in r for r in row["reasons"]), row["reasons"]
    wr.main(["--root", str(root), "close", str(wt), "--apply"])
    assert wt.exists() and registered(repo, wt)


def test_detached_head_with_unique_commit_is_kept(env):
    root, repo = env
    wt = add_wt(repo, "app-det")
    commit(wt)
    row = classify(root, wt)
    assert row["action"] == "keep" and "1 commit(s) not in main" in "; ".join(row["reasons"])


def test_process_working_inside_keeps_it(env):
    root, repo = env
    wt = add_wt(repo, "app-busy", "busy")
    p = subprocess.Popen(["sleep", "30"], cwd=wt)
    try:
        row = classify(root, wt)
        assert row["action"] == "keep"
        assert any("working in it" in r for r in row["reasons"]), row["reasons"]
    finally:
        p.kill()


def test_claude_session_opened_inside_keeps_it(env, monkeypatch):
    root, repo = env
    wt = add_wt(repo, "app-sess", "sess")
    monkeypatch.setattr(wr, "claude_sessions", lambda: [{"cwd": str(wt), "name": "s", "status": "idle"}])
    row = classify(root, wt)
    assert any("Claude session s is opened in it" in r for r in row["reasons"])


def test_schedule_script_reference_keeps_it(env, tmp_path):
    root, repo = env
    wt = add_wt(repo, "app-run")
    script = tmp_path / "run.sh"
    script.write_text(f"F={wt}\ncd $F\n")
    wr.LAUNCH_AGENTS.mkdir()
    (wr.LAUNCH_AGENTS / "x.plist").write_text(f"<string>{script}</string>")
    row = classify(root, wt)
    assert row["action"] == "keep"
    assert any("x.plist -> run.sh references it" in r for r in row["reasons"]), row["reasons"]


def test_sweep_waits_for_idle_and_prunes_stale_registrations(env):
    root, repo = env
    fresh = add_wt(repo, "app-fresh", "fresh")
    assert any("sweep waits 24h" in r for r in classify(root, fresh, min_idle=24)["reasons"])
    gone = add_wt(repo, "app-gone", "gone")
    shutil.rmtree(gone)  # simulate a hand-deleted directory
    wr.main(["--root", str(root), "sweep", "--apply"])
    assert fresh.exists() and registered(repo, fresh)
    assert not registered(repo, gone)


def run_hook(name, payload):
    return subprocess.run([sys.executable, str(HOOKS / name)], input=json.dumps(payload),
                          capture_output=True, text=True, env=os.environ.copy(), timeout=120)


def test_hooks_claim_for_creating_session_and_close_only_its_own(env, monkeypatch):
    root, repo = env
    mine = add_wt(repo, "app-mine", "mine")
    r = run_hook("worktree-claim.py", {"tool_name": "Bash", "session_id": "S1", "cwd": str(repo),
                                        "tool_input": {"command": "git worktree add -b mine ../app-mine main"}})
    assert r.returncode == 0
    other = add_wt(repo, "app-other", "other")
    wr.main(["--root", str(root), "claim", str(other), "--session", "S2"])
    owners = json.loads(wr.OWNERS.read_text())
    assert owners[os.path.realpath(mine)]["session"] == "S1"
    monkeypatch.setenv("WORKTREE_CLOSEOUT_IDLE_HOURS", "0")
    r = run_hook("worktree-closeout.py", {"session_id": "S1", "hook_event_name": "SessionEnd"})
    assert r.returncode == 0, r.stderr
    assert not mine.exists() and not registered(repo, mine)
    assert other.exists() and registered(repo, other)


def test_closeout_hook_ignores_sessions_without_worktrees(env):
    r = run_hook("worktree-closeout.py", {"session_id": "nobody"})
    assert r.returncode == 0 and r.stdout == ""


def test_claim_skips_other_repos_checkouts_the_command_did_not_name(env, tmp_path):
    root, repo = env
    other_repo = root / "other"
    other_repo.mkdir()
    sh(other_repo, "git", "init", "-q", "-b", "main")
    sh(other_repo, "git", "-c", "user.email=worktree-test", "-c", "user.name=t",
       "commit", "-q", "--allow-empty", "-m", "i")
    theirs = add_wt(other_repo, "other-review", "review")      # another session's, same minute
    named = add_wt(other_repo, "other-named", "named")
    mine = add_wt(repo, "app-mine2", "mine2")
    got = wr.claim_recent("S1", str(repo), root, "git worktree add ../app-mine2; git -C ../other worktree add ../other-named")
    assert set(got) == {os.path.realpath(mine), os.path.realpath(named)}
    assert os.path.realpath(theirs) not in wr.load_owners()


def test_cannot_see_processes_means_nothing_is_removed(env, monkeypatch):
    root, repo = env
    wt = add_wt(repo, "app-blind", "blind")
    def boom():
        raise FileNotFoundError("lsof")
    monkeypatch.setattr(wr, "process_cwds", boom)
    row = classify(root, wt)
    assert row["action"] == "keep" and "could not check running processes" in row["reasons"][-1]


def test_sweep_leaves_worktrees_outside_root_to_their_tool(env, tmp_path):
    root, repo = env
    outside = tmp_path / "othertool" / "wt1"
    sh(repo, "git", "worktree", "add", "-q", "-b", "o", str(outside), "main")
    wr.main(["--root", str(root), "sweep", "--apply", "--min-idle-hours", "0"])
    assert outside.exists() and registered(repo, outside)


def test_claim_takes_only_the_named_checkout_when_the_command_names_one(env):
    root, repo = env
    theirs = add_wt(repo, "app-theirs", "theirs")   # another session, same repo, same minute
    mine = add_wt(repo, "app-named", "named")
    got = wr.claim_recent("S1", str(repo), root, "git worktree add -b named ../app-named main")
    assert got == [os.path.realpath(mine)]
    assert os.path.realpath(theirs) not in wr.load_owners()


def test_claim_record_does_not_follow_a_new_checkout_at_the_same_path(env):
    root, repo = env
    wt = add_wt(repo, "app-reused", "first")
    wr.claim_recent("S1", str(repo), root, "git worktree add ../app-reused")
    sh(repo, "git", "worktree", "remove", str(wt))           # removed by hand, record left behind
    time.sleep(1.1)
    add_wt(repo, "app-reused", "second")                      # another session reuses the path
    assert wr.main(["--root", str(root), "closeout", "--session", "S1", "--apply"]) == 0
    assert wt.exists() and registered(repo, wt)
    assert os.path.realpath(wt) not in wr.load_owners()
