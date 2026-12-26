---
name: cleanup
description: Resolve cleanup debt — delete the targets the careful hook deferred during unattended /loop or /goal runs, approving each with a human present. Reads ~/.claude/cleanup-needed.log.
argument-hint: "(no args) — review and clear the cleanup queue"
allowed-tools:
  - Bash
  - Read
  - AskUserQuestion
---

<objective>
Clear the cleanup debt accrued during unattended loops. The careful hook (`check-careful.sh`) NEVER runs an unrecognized `rm -r` — for deletes it can't tell loop from attended, so it always defers them to `~/.claude/cleanup-needed.log` rather than risk wedging a loop. This command reviews that queue now that a human is present, deletes the approved targets, and clears them.

The queue holds only ⚠ *unrecognized* deletes — anything the classifier recognized as routine (virtualenvs, caches, test DBs) was already done silently and never queued.

**Do NOT re-run the queued `cmd` to clean up.** The hook would just re-defer it, AND a queued `cmd` is the *original* command that happened to contain the rm (e.g. a `git worktree add` or `git clone` whose `rm -rf` was incidental) — replaying it RECREATES the scratch. Use `--run`, which parses the command for its actual delete targets and deletes only those, via `shutil`/`os` (no re-defer, no side effects).
</objective>

<process>

## Step 1 — Show the queue
```bash
python3 ~/.claude/hooks/cleanup-sweep.py
```
If it prints "No cleanups pending," report that and STOP — nothing to do. The header reads `N actionable, M to review`: **`0 actionable, M to review` is NOT an empty queue**, so carry on and walk the review entries with the user.

## Step 2 — Load the entries
```bash
python3 ~/.claude/hooks/cleanup-sweep.py --json
```
Each line is `{i, ts, cwd, cmd, reason, status, runnable, review}`. `reason` already itemizes every target with ✓ (routine) / ⚠ (please check) — use it to brief the user. `status` is `actionable` (`--run` can fully process it) or `review_required`: `review` says why (an unresolved shell variable, a refused path, a redacted path, a shell construct it does not follow, nothing parsed), and `runnable` lists the targets `--run` would still delete.

## Step 3 — Confirm with the user
Summarize the pending deletes and ask which to run. Show each entry's `runnable` paths: they are the resolved absolute paths `--run` deletes, which can differ from the bare names in `cmd` and `reason`. Offer **all / select / none**. Never bulk-run without confirmation; these are the deletes that were held back precisely because they weren't recognized.

## Step 4 — Delete the approved targets
`--run <i>` deletes the parsed targets for entry `<i>` (glob-expanded, relative to the entry's cwd) and drops the entry on success. It follows a list of `cd`, `pushd`/`popd`, `VAR=value`, `set -u`/`-o pipefail`, `rm` and common external commands (`git`, `mkdir`, `cp`, `grep`, `python3` ...; their arguments, redirections and pipes between them are skipped, and they never add a target), joined by newlines, `;`, `&&`, `||` and `( )` subshells. Anything else is refused and the entry kept: an rm behind `sudo`/`xargs`/`find`/`sh -c` or in a pipe, an rm after a test's `&&` or any `||`, `&`, heredocs, `if`/loops/functions/`{ }`, an unknown command, escapes, a quoted `~` or glob, an empty, `.` or `..` target, or a relative target after a directory change it cannot be sure happened:
```bash
python3 ~/.claude/hooks/cleanup-sweep.py --run <i>
```
Run several approved entries in descending index order: a successful run drops its entry and shifts every later index down by one. It replays only the deletes, never the commands around them: in `tar czf d.tgz d && rm -rf d` it deletes `d` and makes no archive. When a command before the rm saves or checks something, tell the user before they approve.

It prints each target as `✓ deleted` / `· already gone` / `⚠ skipped` (unresolved shell var, or a catastrophic path, checked again after glob expansion). If anything is skipped or errors, the entry is KEPT for manual handling. To action the whole queue at once (descending, so indices stay valid):
```bash
python3 ~/.claude/hooks/cleanup-sweep.py --run-all
```
For an entry the user **declines**, drop it without deleting: `--remove <i>` (descending order).

A `review_required` entry never leaves by `--run` (it deletes the `runnable` targets and keeps the entry). Tell the user what could not be resolved. Once they have checked it, drop it with `--remove <i>`. Leave it queued otherwise: never guess a variable's value, and never drop an entry because it is old or its cwd is gone. A delete inside a container (`docker exec web rm -rf /app/src`) names the container's path: check whether it is mounted from this machine before the user runs it by hand.

## Step 5 — Report
State what was cleaned and what remains, as `N actionable, M to review` (`--stats-json`). Say "empty" only when `total` is 0.

</process>
