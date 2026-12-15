#!/usr/bin/env python3
"""Remove disposable git worktrees once their work is merged (grimdex-d035).

A linked worktree is removed only when every check passes; otherwise it is kept
and the exact reason is printed. Removal is `git worktree remove` WITHOUT
--force, so the branch ref always survives and git itself refuses a dirty tree.

Checks (any failure keeps the checkout):
  - not the main worktree, not locked (`git worktree lock` = keep it)
  - no modified, staged or untracked files
  - no ignored files except generated caches (node_modules, __pycache__, ...);
    `git worktree remove` deletes ignored files, so anything else is kept
  - HEAD is reachable from an integration branch (main/master/staging/develop
    or their upstreams), so no commit depends on this checkout
  - no process has its cwd inside it, no Claude session is opened in it, and no
    running command line, launchd plist or crontab names it
  - sweep and inventory: inside --root (~/Dev, or $WORKTREE_REAPER_ROOT); worktree
    folders other tools keep elsewhere are reported, never removed
  - sweep: untouched for --min-idle-hours (default 24; SessionEnd closeout 1)

Ownership: `claim` records which task/session made a checkout
(~/.claude/grimdex-worktrees/owners.json). The PostToolUse hook claims new worktrees for
the session that ran `git worktree add`; the SessionEnd hook runs
`closeout --session <id> --apply`.

Wiring and the weekly schedule: universal/playbooks/disposable-worktrees.md.

Usage:
  worktree_reaper.py inventory [--root ~/Dev] [--json]
  worktree_reaper.py sweep [--root ~/Dev] [--min-idle-hours 24] [--apply]
  worktree_reaper.py close <path>... [--apply]
  worktree_reaper.py claim <path> (--task T | --session S)
  worktree_reaper.py closeout (--task T | --session S) [--min-idle-hours 0] [--apply]
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HOME = Path.home()
STATE_DIR = Path(os.environ.get("WORKTREE_REAPER_HOME", HOME / ".claude" / "grimdex-worktrees"))
OWNERS = STATE_DIR / "owners.json"
REPORT_DIR = Path(os.environ.get("WORKTREE_REAPER_REPORTS", STATE_DIR / "logs"))
DEFAULT_ROOT = Path(os.environ.get("WORKTREE_REAPER_ROOT", HOME / "Dev"))
LAUNCH_AGENTS = HOME / "Library" / "LaunchAgents"
TARGET_NAMES = ("main", "master", "staging", "develop")
GENERATED = (
    "node_modules", "__pycache__", "*.pyc", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".venv", "venv", "dist", "build", ".next", ".turbo", ".vite", ".svelte-kit", ".cache",
    ".parcel-cache", "coverage", ".coverage", "*.egg-info", ".DS_Store", "test-results",
    "playwright-report", "*.tsbuildinfo", ".eslintcache", ".nyc_output", ".hypothesis",
)


def git(cwd, *args, check=False) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          check=check, timeout=60)


# ---------------------------------------------------------------- discovery

def find_repos(root: Path) -> list[Path]:
    """Main checkouts directly under root (their .git is a directory)."""
    return sorted(p for p in root.iterdir() if (p / ".git").is_dir())


def worktrees(repo: Path) -> list[dict]:
    out = git(repo, "worktree", "list", "--porcelain")
    items, cur = [], {}
    for line in out.stdout.splitlines() + [""]:
        if not line:
            if cur:
                items.append(cur)
            cur = {}
            continue
        key, _, val = line.partition(" ")
        cur[key] = val if val else True
    for i, w in enumerate(items):
        w["main"] = i == 0
        w["repo"] = str(repo)
    return items


def admin_dir(path: str) -> Path | None:
    try:
        txt = (Path(path) / ".git").read_text().strip()
    except OSError:
        return None
    return Path(txt.split("gitdir:", 1)[1].strip()) if txt.startswith("gitdir:") else None


# ---------------------------------------------------------------- checks

def last_touched(path: str) -> float:
    """Latest mtime among the checkout's git admin files and its top level."""
    cands = [Path(path)]
    ad = admin_dir(path)
    if ad:
        cands += [ad / "HEAD", ad / "index", ad / "logs" / "HEAD"]
    try:
        cands += list(Path(path).iterdir())
    except OSError:
        pass
    best = 0.0
    for c in cands:
        try:
            best = max(best, c.lstat().st_mtime)
        except OSError:
            pass
    return best


def dirty(path: str) -> list[str]:
    out = git(path, "status", "--porcelain=v1", "--untracked-files=all")
    return [l for l in out.stdout.splitlines() if l.strip()]


def is_generated(rel: str) -> bool:
    parts = [p for p in rel.rstrip("/").split("/") if p]
    return any(fnmatch.fnmatch(p, pat) for p in parts for pat in GENERATED)


def ignored_local_data(path: str) -> list[str]:
    out = git(path, "status", "--porcelain=v1", "--ignored=matching", "--untracked-files=normal")
    return [l[3:] for l in out.stdout.splitlines() if l.startswith("!! ") and not is_generated(l[3:])]


def targets(repo: Path) -> list[str]:
    refs = []
    for name in TARGET_NAMES:
        if git(repo, "rev-parse", "--verify", "-q", f"refs/heads/{name}").returncode == 0:
            refs.append(name)
            up = git(repo, "rev-parse", "--abbrev-ref", f"{name}@{{u}}")
            if up.returncode == 0 and up.stdout.strip():
                refs.append(up.stdout.strip())
    return refs


def unmerged(repo: Path, head: str, tgts: list[str]) -> str | None:
    if not tgts:
        return "no main/master/staging/develop branch to check it against"
    for t in tgts:
        if git(repo, "merge-base", "--is-ancestor", head, t).returncode == 0:
            return None
    n = git(repo, "rev-list", "--count", head, *[f"^{t}" for t in tgts]).stdout.strip()
    return f"{n} commit(s) not in {', '.join(tgts)}"


def under(child: str, parent: str) -> bool:
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    return child == parent or child.startswith(parent.rstrip("/") + "/")


def tool(name: str) -> str:
    """launchd's PATH lacks /usr/sbin, where lsof lives."""
    import shutil
    return shutil.which(name, path=os.environ.get("PATH", "") + ":/usr/sbin:/sbin:/usr/bin:/bin") or name


def process_cwds() -> list[tuple[str, str]]:
    """Every process's cwd. Raises if lsof cannot run: Live then refuses all removals."""
    out = subprocess.run([tool("lsof"), "-nP", "-a", "-d", "cwd", "-F", "pcn"],
                         capture_output=True, text=True, timeout=60)
    if not out.stdout.strip():
        raise RuntimeError(f"lsof returned nothing (exit {out.returncode})")
    rows, pid, cmd = [], "", ""
    for line in out.stdout.splitlines():
        tag, val = line[:1], line[1:]
        if tag == "p":
            pid = val
        elif tag == "c":
            cmd = val
        elif tag == "n":
            rows.append((f"{cmd}[{pid}]", val))
    return rows


def process_args() -> list[tuple[str, str]]:
    out = subprocess.run([tool("ps"), "-axww", "-o", "pid=,args="], capture_output=True, text=True, timeout=60)
    me = str(os.getpid())
    rows = []
    for line in out.stdout.splitlines():
        pid, _, args = line.strip().partition(" ")
        if pid != me and "worktree_reaper" not in args:
            rows.append((pid, args))
    return rows


def claude_sessions() -> list[dict]:
    try:
        out = subprocess.run(["claude", "agents", "--json", "--all"], capture_output=True,
                             text=True, timeout=60)
        data = json.loads(out.stdout or "[]")
        return data if isinstance(data, list) else data.get("agents", [])
    except Exception:
        return []


SCRIPT_REF = re.compile(r"(?:/|~/)[\w./@+-]+\.(?:sh|zsh|bash|py|ps1|command|js|mjs)\b")


def schedule_texts() -> list[tuple[str, str]]:
    """launchd plists and crontab, plus the scripts they run (one level deep): a
    deployment checkout is often named only inside the script a plist runs
    (observed 2026-12-14)."""
    texts = []
    if LAUNCH_AGENTS.is_dir():
        for p in LAUNCH_AGENTS.glob("*.plist"):
            try:
                texts.append((p.name, p.read_text(errors="replace")))
            except OSError:
                pass
    ct = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    if ct.returncode == 0:
        texts.append(("crontab", ct.stdout))
    for name, txt in list(texts):
        for ref in set(SCRIPT_REF.findall(txt)):
            f = Path(os.path.expanduser(ref))
            try:
                if f.is_file() and f.stat().st_size < 1_000_000:
                    texts.append((f"{name} -> {f.name}", f.read_text(errors="replace")))
            except OSError:
                pass
    return texts


class Live:
    """Snapshot of what is running, taken once per run."""

    def __init__(self, skip=False):
        self.blind = None
        try:
            self.cwds = [] if skip else process_cwds()
            self.args = [] if skip else process_args()
        except Exception as e:  # fail closed: cannot see who is working where
            self.cwds, self.args, self.blind = [], [], f"could not check running processes ({e})"
        self.sessions = [] if skip else claude_sessions()
        self.schedules = [] if skip else schedule_texts()

    def users(self, path: str) -> list[str]:
        if self.blind:
            return [self.blind]
        found = [f"process {who} is working in it" for who, cwd in self.cwds if under(cwd, path)]
        rp = os.path.realpath(path)
        rel = rp[len(str(HOME)):] if rp.startswith(str(HOME) + "/") else None
        forms = [re.escape(rp)] + ([f"(?:~|\\$HOME|\\$\\{{HOME\\}}){re.escape(rel)}"] if rel else [])
        pat = re.compile("(?:" + "|".join(forms) + r")(?![\w.-])")
        found += [f"running command names it (pid {pid}): {args[:120]}"
                  for pid, args in self.args if pat.search(args)]
        for s in self.sessions:
            cwd = s.get("cwd") or ""
            if cwd and under(cwd, path):
                found.append(f"Claude session {s.get('name') or s.get('sessionId')} is opened in it "
                             f"({s.get('status', '?')})")
        found += [f"{name} references it" for name, txt in self.schedules if pat.search(txt)]
        return found


def load_owners() -> dict:
    try:
        return json.loads(OWNERS.read_text())
    except (OSError, ValueError):
        return {}


def save_owners(d: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = OWNERS.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, indent=2, sort_keys=True))
    tmp.replace(OWNERS)


def classify(w: dict, live: Live, now: float, min_idle_h: float, tgt_cache: dict,
             root: Path | None = None) -> dict:
    path = w["worktree"]
    repo = Path(w["repo"])
    row = {"path": path, "repo": str(repo), "branch": (w.get("branch") or "").replace("refs/heads/", "")
           or "(detached)", "head": (w.get("HEAD") or "")[:7], "reasons": [], "action": "keep"}
    owner = load_owners().get(os.path.realpath(path))
    if owner:
        row["owner"] = owner
    if w["main"]:
        row["reasons"].append("main checkout of the repo")
        return row
    if w.get("prunable") or not Path(path).exists():
        row["action"] = "prune"
        row["reasons"].append("directory is gone; only the registration is left")
        return row
    if root is not None and not under(path, str(root)):
        row["reasons"].append(f"outside {str(root).replace(str(HOME), '~')}: another tool manages it")
    if w.get("locked"):
        lr = w["locked"] if isinstance(w["locked"], str) else ""
        row["reasons"].append(f"locked{': ' + lr if lr else ''} (git worktree unlock to release)")
    d = dirty(path)
    if d:
        row["reasons"].append(f"{len(d)} uncommitted or untracked file(s): "
                              + ", ".join(x[3:] for x in d[:4]) + (" ..." if len(d) > 4 else ""))
    ign = ignored_local_data(path)
    if ign:
        row["reasons"].append("ignored local data that removal would delete: "
                              + ", ".join(ign[:4]) + (" ..." if len(ign) > 4 else ""))
    if str(repo) not in tgt_cache:
        tgt_cache[str(repo)] = targets(repo)
    um = unmerged(repo, w.get("HEAD", "HEAD"), tgt_cache[str(repo)])
    if um:
        row["reasons"].append(um)
    row["reasons"] += live.users(path)
    idle_h = (now - last_touched(path)) / 3600
    row["idle_hours"] = round(idle_h, 1)
    if min_idle_h > 0 and idle_h < min_idle_h:
        row["reasons"].append(f"touched {idle_h:.1f}h ago (sweep waits {min_idle_h:g}h)")
    if not row["reasons"]:
        row["action"] = "remove"
        row["reasons"].append("clean, merged, unused")
    return row


def remove(row: dict) -> str:
    repo, path = row["repo"], row["path"]
    if row["action"] == "prune":
        r = git(repo, "worktree", "prune")
        return "pruned" if r.returncode == 0 else f"prune failed: {r.stderr.strip()[:200]}"
    r = git(repo, "worktree", "remove", path)   # never --force
    if r.returncode != 0:
        return f"git refused: {r.stderr.strip()[:200]}"
    listed = any(os.path.realpath(w["worktree"]) == os.path.realpath(path) for w in worktrees(Path(repo)))
    if Path(path).exists() or listed:
        return "NOT VERIFIED: directory or registration still present"
    owners = load_owners()
    if owners.pop(os.path.realpath(path), None) is not None:
        save_owners(owners)
    return "removed (branch kept)" if row["branch"] != "(detached)" else "removed (its commit is already merged)"


# ---------------------------------------------------------------- commands

def all_worktrees(root: Path) -> list[dict]:
    return [w for repo in find_repos(root) for w in worktrees(repo)]


def by_paths(paths: list[str], root: Path) -> list[dict]:
    want = {os.path.realpath(p) for p in paths}
    found = []
    repos = {os.path.realpath(git(p, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout.strip()
                             or "/nonexistent") for p in paths if Path(p).exists()}
    for r in repos:
        repo = Path(r).parent if r.endswith("/.git") else Path(r)
        found += [w for w in worktrees(repo) if os.path.realpath(w["worktree"]) in want]
    hit = {os.path.realpath(w["worktree"]) for w in found}
    if want - hit:  # paths already gone: look through every repo for stale registrations
        found += [w for w in all_worktrees(root) if os.path.realpath(w["worktree"]) in want - hit]
    return found


def run(rows_in: list[dict], apply: bool, min_idle_h: float, title: str, as_json=False,
        root: Path | None = None) -> int:
    now = time.time()
    live = Live()
    cache: dict = {}
    rows = [classify(w, live, now, min_idle_h, cache, root) for w in rows_in]
    for row in rows:
        if apply and row["action"] in ("remove", "prune"):
            row["result"] = remove(row)
    if as_json:
        print(json.dumps(rows, indent=2))
    else:
        text = render(rows, title, apply)
        print(text)
        if apply:
            REPORT_DIR.mkdir(parents=True, exist_ok=True)
            with open(REPORT_DIR / f"{dt.date.today()}.md", "a") as fh:
                fh.write(text + "\n")
    return 1 if any(str(r.get("result", "")).startswith(("git refused", "NOT VERIFIED", "prune failed"))
                    for r in rows) else 0


def render(rows: list[dict], title: str, apply: bool) -> str:
    home = str(HOME)
    rm = [r for r in rows if r["action"] in ("remove", "prune")]
    keep = [r for r in rows if r["action"] == "keep" and not r["reasons"][0].startswith("main checkout")]
    out = [f"# {title} {dt.datetime.now():%Y-%m-%d %H:%M} ({'apply' if apply else 'dry run'})", "",
           f"Linked worktrees: {len(rm) + len(keep)}. {'Removed' if apply else 'Would remove'}: {len(rm)}. "
           f"Kept: {len(keep)}.", ""]
    if rm:
        out.append("## " + ("Removed" if apply else "Would remove"))
        for r in rm:
            out.append(f"- {r['path'].replace(home, '~')} [{r['branch']} {r['head']}]: "
                       f"{r.get('result', r['reasons'][0])}")
        out.append("")
    if keep:
        out.append("## Kept")
        for r in keep:
            own = f" (owner {r['owner'].get('task') or r['owner'].get('session')})" if r.get("owner") else ""
            out.append(f"- {r['path'].replace(home, '~')} [{r['branch']} {r['head']}]{own}: "
                       + "; ".join(r["reasons"]))
    return "\n".join(out)


def birth(p: Path) -> float:
    st = p.stat()
    return getattr(st, "st_birthtime", st.st_ctime)


def same_checkout(path: str, rec: dict) -> bool:
    """True if the checkout at `path` is the one the record was made for: a new worktree
    later created at the same path has a new git admin dir (security audit lead, v0.12.0)."""
    if "admin_born" not in rec:
        return True  # records made before this check: path is all we have
    ad = admin_dir(path)
    try:
        return ad is not None and os.path.realpath(ad) == os.path.realpath(rec.get("admin") or "") and abs(birth(ad) - rec["admin_born"]) < 1
    except OSError:
        return False


def common_dir(path: str) -> Path | None:
    r = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip() else None


def claim_recent(session: str, cwd: str, root: Path, command: str = "", window_s: float = 600,
                 now: float | None = None) -> list[str]:
    """Claim, for `session`, unowned linked worktrees created in the last `window_s`
    seconds that this command made: in the cwd's repo, or anywhere under root when
    the command names the checkout's folder. Called by the PostToolUse hook right
    after a Bash command ran `git worktree add`. (A bare time window over every
    repo claimed another session's checkouts, 2026-12-14.)"""
    now = now or time.time()
    c = common_dir(cwd) if cwd and Path(cwd).is_dir() else None
    own_repo = os.path.realpath(c) if c else None
    commons = {p / ".git" for p in find_repos(root)} if root.is_dir() else set()
    if c:
        commons.add(c)
    owners = load_owners()
    named, same_repo = [], []
    for cd in commons:
        wdir = cd / "worktrees"
        if not wdir.is_dir():
            continue
        for ad in wdir.iterdir():
            try:
                born = birth(ad)
                if now - born > window_s:
                    continue
                gitfile = Path((ad / "gitdir").read_text().strip())
            except OSError:
                continue
            wt = os.path.realpath(gitfile.parent)
            if wt in owners:
                continue
            if re.search(re.escape(Path(wt).name) + r"(?![\w.-])", command):
                named.append((wt, ad, born))
            elif os.path.realpath(cd) == own_repo:
                same_repo.append((wt, ad, born))
    # A command that names its checkout claims only that one; the same-repo fallback is
    # for paths built from variables (security audit lead, v0.12.0).
    claimed = []
    for wt, ad, born in (named or same_repo):
        owners[wt] = {"task": None, "session": session, "claimed_at": int(now), "auto": True,
                      "admin": str(ad), "admin_born": born}
        claimed.append(wt)
    if claimed:
        save_owners(owners)
    return claimed


def cmd_claim(a) -> int:
    path = os.path.realpath(a.path)
    if not (Path(path) / ".git").is_file():
        print(f"not a linked worktree: {path}", file=sys.stderr)
        return 2
    owners = load_owners()
    ad = admin_dir(path)
    owners[path] = {"task": a.task, "session": a.session, "claimed_at": int(time.time()),
                    "admin": str(ad) if ad else None, "admin_born": birth(ad) if ad else None}
    save_owners(owners)
    print(f"claimed {path} for {a.task or a.session}")
    return 0


def cmd_closeout(a, root: Path) -> int:
    owners = load_owners()
    paths = [p for p, o in owners.items()
             if (a.task and o.get("task") == a.task) or (a.session and o.get("session") == a.session)]
    if not paths:
        print(f"no worktrees owned by {a.task or a.session}")
        return 0
    stale = [p for p in paths if Path(p).exists() and not same_checkout(p, owners[p])]
    paths = [p for p in paths if p not in stale]
    rows = by_paths(paths, root) if paths else []
    gone = (set(paths) - {os.path.realpath(w["worktree"]) for w in rows}) | set(stale)
    if gone:  # removed by hand already: forget them
        for p in gone:
            owners.pop(p, None)
        save_owners(owners)
    return run(rows, a.apply, a.min_idle_hours, f"Worktree closeout for {a.task or a.session}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default=str(DEFAULT_ROOT))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("inventory"); p.add_argument("--json", action="store_true")
    p = sub.add_parser("sweep"); p.add_argument("--apply", action="store_true")
    p.add_argument("--min-idle-hours", type=float, default=24)
    p = sub.add_parser("close"); p.add_argument("paths", nargs="+"); p.add_argument("--apply", action="store_true")
    for name in ("claim", "closeout"):
        p = sub.add_parser(name)
        if name == "claim":
            p.add_argument("path")
        g = p.add_mutually_exclusive_group(required=True)
        g.add_argument("--task"); g.add_argument("--session")
        if name == "closeout":
            p.add_argument("--apply", action="store_true")
            p.add_argument("--min-idle-hours", type=float, default=0)
    a = ap.parse_args(argv)
    root = Path(a.root).expanduser()
    if a.cmd == "inventory":
        return run(all_worktrees(root), False, 0, "Worktree inventory", a.json, root)
    if a.cmd == "sweep":
        return run(all_worktrees(root), a.apply, a.min_idle_hours, "Worktree sweep", root=root)
    if a.cmd == "close":
        return run(by_paths(a.paths, root), a.apply, 0, "Worktree close")
    if a.cmd == "claim":
        return cmd_claim(a)
    return cmd_closeout(a, root)


if __name__ == "__main__":
    sys.exit(main())
