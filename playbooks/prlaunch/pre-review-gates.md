# PRlaunch — Phase 0.5 mechanical pass and Phase 1.5 invariants gate

Procedure detail for the phases `~/.claude/commands/PRlaunch.md` keeps short. Read this the first time you run one of them in a session, or when one of them says something you don't understand.

## Why they exist

Without them, local PRlaunch first ran lint and tests in Phase 4, after the CodeRabbit CLI, so CR was the first thing to see a ruff, mypy, tsc or ratchet failure. Phase 0.5 is a mechanical pre-filter in front of deep-review; Phase 1.5 makes the agent answer the repo's review invariants and re-runs its ratchet tests on the HEAD it records.

## Phase 0.5: `~/.claude/hooks/mechanical-pass.py`

```bash
python3 ~/.claude/hooks/mechanical-pass.py --base origin/<target>
```

Run it from inside the repo. Scope is the files changed since the merge-base of HEAD and `origin/<target>`, working-tree edits included.

| Lane | What runs |
| --- | --- |
| Python | The repo's `scripts/lint_ratchet.py` when it tracks one, so local and CI run one command. Otherwise `ruff check` and `mypy` on the changed `.py` files, from the repo's `.venv/bin` or PATH, with the repo's own config. |
| TypeScript | Per package (nearest `package.json`) that holds a changed, deleted or moved-away `.ts(x)`/`.js(x)` file, or a changed `tsconfig*.json`/`package.json` inside that package: `tsc --noEmit` when it has a `tsconfig.json`, `eslint` on the changed files, and `vitest run` on the package's `no-*.test.ts(x)` and `*guard*.test.ts(x)` files. Tools come from `node_modules/.bin` or PATH. |
| Ratchets | Every tracked `test_*ratchet*.py` / `test_*allowlist*.py`, through `invariants_gate.py`'s runner: one pytest call, DB URLs blanked, `-n 2 --dist loadfile` when the interpreter imports xdist and `PYTEST_DISABLE_PLUGIN_AUTOLOAD` is unset (one process otherwise), `RATCHET_TIMEOUT` (300 s) cap. |

**Nothing to configure.** Every lane is optional: a repo with no Python, no `package.json` or no ratchet tests skips that lane, and a tool that is not installed reports `WARN <tool> not found -- not checked` by name instead of failing.

**For the linters and type checkers, only new diagnostics block.** ruff, mypy, tsc and eslint also run on the same scope in a full checkout of the merge-base (`checkout-index` into a temp dir, with `node_modules` linked in), so the base side uses the base's own configs. A diagnostic's identity is (file, code, normalized message); line numbers are ignored, and a renamed file keeps its baseline. Identities are counted, so a moved diagnostic passes, while a second copy of one or a swap of one for another fails. tsc is project-wide, so whole error sets are compared. **The vitest guards and the ratchets are tests:** they run on the current tree only, so a failure blocks even when the merge-base already had it. Check `origin/<target>` before you chase one.

**Statuses.** `FAIL` blocks: fix it before deep-review, because deep-review must judge the code you ship. `WARN` never blocks. It covers a missing tool, a tool that would not run, a timeout, and ratchets that are `NONE`, `NOT RUNNABLE` or `TIMED OUT`. Say each WARN in the PR body's Testing section. Phase 4's full-suite re-gate and CI are the backstop. `SKIP` means there was nothing to run.

**Timing.** Each check prints its own time, and the last line prints the wall time. Large ratchet suites dominate; under load they can hit `RATCHET_TIMEOUT` and record `TIMED OUT`, which does not block. Raise it for the run (`RATCHET_TIMEOUT=900`) when you need the verdict before deep-review. `MECH_TIMEOUT` (default 300 s) caps each ruff, mypy, tsc, eslint and vitest run. mypy keeps one cache per repo in the main clone, so worktrees start warm.

A `.ts` file moved into another package is type-checked by that package's project, so its old errors count as new there. That is intended: the destination project has never compiled it.

A fix for a Phase 0.5 failure is ordinary code: commit it, then re-run the pass before you start deep-review.

## Phase 0.7: Trim

300 filtered lines (`review-size.sh`, the one size) decides when a trim runs. It is not a PR size limit: a trimmed PR passes the gate at any size. Every `trim-check.sh` call below runs from the repo with `REVIEW_TARGET=<target-branch> LEDGER_DRIVER='<driver>'` inline.

1. **First trim.** As PRlaunch.md 0.7 says; the agent cuts in place per lean.md § Trimming a PR and commits forward.
2. **Every fix pass.** After each deep-review or CR CLI pass, before fixing anything, run `trim-check.sh round <deep_review|cr_cli> <findings to fix>`. The round row is written first because `gate_findings` rows are stamped only once a loop is clean. Exit 0: fix as usual.
3. **Exit 10: a second trim is due**; `hooks/trim-check.sh`'s header has the rule. Only a trim row clears it; a commit message or PR-body note does not. Stop patching:
   - Under 300 filtered lines: `trim-check.sh trim 2 --skipped "<reason>"`, then go to the review below.
   - Otherwise the fresh trimmer goes back to the baseline version per lean.md § Trimming a PR step 2, ports over only the fixes that clear the bar below, files one follow-up ticket for the rest, and commits forward. Record `trim-check.sh trim 2 --before <pre-trim head>`. The result should be no bigger than the baseline plus 10%; when it is bigger, the row carries `over_bar` and the PR body says why.
   - Re-run the outcome eval (phase 3). If it cannot run, stop: the PR does not ship from this run.
   - One review. A finding blocks only if it is security or tenant isolation, money, data loss or corruption, or a failure a normal user or operator would hit, with the steps written down. Everything else goes into the PR's one follow-up ticket; a critical is never deferred. There is no third trim.
4. **PR body.** `Trimmed: <before> → <after>` filtered lines per trim, and a short list of the cuts (lean.md § Trimming a PR step 5).

When `review-size.sh` cannot measure (an unknown target, a shallow clone), `trim-check.sh` says so and never blocks.

## Phase 1.5: Review Invariants checklist + ratchets

Deep-review *reads* the repo's invariants. This phase makes you *answer* them, one by one, against your own diff, and it re-runs the ratchets on the HEAD you record.

1. **Generate the checklist**, keyed like the ledger (repo identity):

   ```bash
   python3 ~/.claude/hooks/invariants_gate.py template -o "$(~/.claude/hooks/prlaunch-gate.sh path --invariants)"
   ```

   It lists one `### <invariant>` per rule in the repo's `## Review Invariants` section (`CLAUDE.md`, else `AGENTS.md`), plus any rule the default branch still has, so a diff can't shrink its own checklist. A repo with no such section gets the generic set: the `## Generic Review Invariants` section of the commonly-missed lens file when one is configured (`COMMONLY_MISSED_SOURCE` as a local path, or the copy `commonly-missed.py sync` cached), else three built-in invariants (fail closed, tests must be able to fail, no secrets in logs).

2. **Answer every invariant** under its heading:
   - When it applies, cite repo-relative `path:line` evidence that it holds. The file must be committed at HEAD and the line must be in range, for example `Bound at api/routers/x.py:88 (WHERE org_id = :org)`.
   - When it does not apply, write `N/A because <reason>`, a real reason of at least 3 words.

   If an answer surfaces a violation, it is a deep-review finding: fix it, re-review the fix, then answer with the fixed `path:line`.

3. **Commit, then record:**

   ```bash
   ~/.claude/hooks/prlaunch-gate.sh record invariants
   ```

   It refuses a tree with uncommitted tracked changes, or untracked or ignored files pytest would load, because it stamps HEAD. It validates every answer, then runs the ratchets and writes their result into the checklist's `### Ratchets` section. Then it stamps `{sha, path, sha256, ratchets}`.

**Gate semantics:** a ratchet `FAIL` (a real `N failed`, or an exit 1 with no readable summary) blocks. `NONE`, `NOT RUNNABLE` (no pytest, setup errors only, everything skipped) and `TIMED OUT` record, print `WARN`, and keep the status in the ledger entry's `ratchets` field. Phase 6 copies it into the unit row's `invariants_ratchets`, so a scorecard can count them from the automation ledger. A ratchet the diff deleted or renamed is listed as `REMOVED` for the reviewer. There is no `--skipped` or `--na` for this gate.

**Re-gating.** Any commit after recording stales the entry, and editing the checklist after recording makes `check` report `DRIFTED gate: invariants`. Re-check that the answers still point at the right `path:line`. If the commit added or changed a rule, add its heading to the checklist and answer it; keep the existing answers. Then record again.

**PR body.** Paste the answered checklist verbatim as the body's `## Review Invariants checklist` section, and give the ratchet status in Testing.
