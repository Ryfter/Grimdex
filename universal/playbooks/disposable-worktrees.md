# Playbook: disposable worktree agents

Read when you're about to start a non-trivial implementation item. The pattern:
**small parcel → its own worktree → a throwaway agent → a fresh reviewer.**
Backs grimdex-d035. Composes with `labor-split.md` (that one picks *which*
worker; this one shapes the *parcel* and enforces the review seam).

## 1. Size the parcel — and cut it along the right seams

Aim for a change one fresh agent can carry start-to-finish in a single focused
pass — **~200–300 lines of diff** as a working ceiling. Bigger than that:
decompose first, ship each piece on its own. A parcel that needs the agent to
hold a large mental model, or to survive a compaction, is too big.

Signs a parcel is right-sized: you can state its done-condition in one sentence;
its review fits in one sitting; discarding it costs nothing.

**Cut at capability boundaries, not just by line count.** When a procedure needs
a distinct capability partway through — OCR, image generation, web scraping,
heavy numeric compute, a specific language toolchain — that step becomes its own
parcel, routed to the tool or model that is actually good at it. Don't make one
generalist agent stumble through an OCR pass mid-task; spawn the OCR job on an
OCR tool, take its artifact, and feed it to the next parcel. The seams of the
work are where the required tools change.

**Small parcels buy sharper model choice.** A sprawling task forces one
frontier model for the whole thing because *some* of it is hard. Split it and
each parcel can take the cheapest model that clears its bar — economy tier for
the boilerplate parcel, a strong reasoner only for the genuinely hard one.
Per-parcel routing is `labor-split.md`'s job (classify the role, then
`Select-FleetWorker`); this playbook just makes the parcels small enough that
the routing decision is meaningful.

## 2. One worktree per parcel

```
git worktree add .claude/worktrees/<slug> -b <branch>
# ... agent works in that worktree ...
git worktree remove .claude/worktrees/<slug>
```

Merge or discard, then **remove the worktree**. Nothing dangles — no
stale-named directories, no half-branches (standing operator order).

Put it under `<repo>/.claude/worktrees/<slug>`, never beside the repo at the
Dev root. Remembering to remove it is not enough: one project's orchestrator
sessions left 61 checkouts behind before this was enforced. Grimdex's
`scripts/worktree_reaper.py` (Python 3.10+, stdlib only) does the removal
(grimdex-d060):

- **Owner:** the session that runs `git worktree add` is recorded
  automatically. An orchestrator running several parcels ties each checkout to
  its task: `worktree_reaper.py claim <path> --task <id>`.
- **Task closes:** after the merge, run `worktree_reaper.py closeout --task <id>
  --apply`, or `close <path> --apply`. Session end and a weekly sweep catch
  whatever is left.
- **It removes only what is safe:** the checkout must be clean, merged, hold no
  ignored data beyond caches, and nothing may be using it. The branch is
  always kept. Everything else stays, with the reason printed. Read that reason
  and resolve it; never answer it with `--force`.
- **To keep one on purpose:** `git worktree lock <path> --reason "<why>"`.
- **Preview:** `worktree_reaper.py inventory` shows what is kept and why,
  across `~/Dev`. Set `WORKTREE_REAPER_ROOT` if your repos live elsewhere.

**Wiring.** Add the two hooks to `~/.claude/settings.json`, with `<grimdex>` as
your Grimdex checkout:

```json
"PostToolUse": [{ "matcher": "Bash", "hooks": [{ "type": "command",
  "command": "python3 \"<grimdex>/scripts/worktree-claim.py\"", "timeout": 15 }] }],
"SessionEnd":  [{ "matcher": "", "hooks": [{ "type": "command",
  "command": "python3 \"<grimdex>/scripts/worktree-closeout.py\"", "timeout": 90 }] }]
```

Schedule the weekly sweep with launchd or cron, e.g. Sundays at 3:21:
`21 3 * * 0 python3 <grimdex>/scripts/worktree_reaper.py sweep --apply`. The
ownership records and reports go in `~/.claude/grimdex-worktrees/`.

## 3. The author does not review its own work

When the parcel is written, hand it to a **separate, fresh thread** for review
and fix dispatch. The author's context is the exact context that could not see
its own blind spots. The reviewer gets: the diff, the spec/done-condition, and
nothing else it doesn't need. This is the `review` role from `labor-split.md`,
invoked **every parcel** — not only on request.

## 4. The agent is disposable

Spin it up, give it the whole problem (a cold agent inherits nothing — see
`delegating-cli.md`, "give the cold agent everything": evidence, exact output
paths, style to match, explicit non-goals), let it finish, close it. Its context
window is not a resource to nurse. That anxiety — "am I about to run out, should
I compact" — is what small parcels + disposable agents remove.

## 5. Tainted thread → handoff, not escalation

If a thread has gone in circles, piled up contradictory state, or burned its
context on dead ends: **do not** swap in a bigger model and keep talking in the
same conversation. Escalating a model inside a polluted context inherits the
pollution. Instead write a clean handoff —

- the problem statement, fresh
- what was tried and what happened
- current state of the code / the artifacts, by path
- the specific next question

— and start a new thread (same model is usually fine; a bigger one if the work
genuinely needs it). Evidence: arXiv 2608.24358, "The Handoff Tax".
