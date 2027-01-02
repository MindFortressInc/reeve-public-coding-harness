# PRlaunch — pre-review gates

Procedure detail for the phases `~/.claude/commands/PRlaunch.md` keeps short. Read a section the first time you run its phase in a session, or when the phase says something you don't understand.

## Why they exist

Without them, local PRlaunch first ran lint and tests in Phase 4, after the CodeRabbit CLI, so CR was the first thing to see a ratchet failure. Phase 1.5 makes the agent answer the repo's review invariants and re-runs its ratchet tests on the HEAD it records.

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
