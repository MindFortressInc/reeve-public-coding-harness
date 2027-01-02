# Stacked split: one XL unit becomes stacked PRs

`/execute` and `/orchestrate` read this at the build → `/PRlaunch` hand-off: reviewer recall falls as a diff grows, and sharding one big review barely helps. The size is `hooks/review-size.sh`'s FILTERED count (lockfiles, generated code, build output, vendored trees and snapshots don't count). Without that helper, `plan` exits 1 and names it; install it rather than guessing the size.

## 1. Before building: the plan already crosses 2,000

If the plan's own estimate is over 2,000 changed lines, split it now. File sibling tickets under the same epic, one per seam (model/migration → service → router → UI), chained with blocked-by. Then build them as dependent units: each one branches off the previous unit's branch, and its title ends "(stacked on #NNNN)". This is the same convention as `SKILL.md` Batch runs #3.

## 2. At the hand-off: measure, then split or ship

Commit the unit's implementation first: `plan` measures only the committed `<target>...HEAD` range.

```bash
python3 -I ~/.claude/skills/execute/stack_split.py plan <target> > <scratchpad>/<unit>/split.json
```

`<target>` is the branch the PR targets: the default branch, or the parent branch for a unit that is already stacked. The script's header documents the output.

| verdict | do |
|---|---|
| `ship` | `/PRlaunch` as usual |
| `split` | the procedure below |
| `unsplittable` | one file or one directory run carries the excess. Split it by hand along a seam you can name, or waive it |

A child with `"over": true` is still over the threshold: split it by hand, or waive it on its own unit row.

**Waiver (the escape hatch).** A mechanical diff ships whole: a rename, codegen the filter misses, or a vendored tree. Write the one-line reason (at most 200 characters) with the Write tool to `split_waived.txt` in the PRlaunch unit dir of the branch that ships whole, so no shell quoting touches it. PRlaunch's Phase 6 unit row reads it into `split_waived`. `ledger-append.sh` warns `dropping split_waived` on a blank, multi-line or longer reason and keeps the row without it. "It's all one feature" is not a waiver.

**Split procedure.** The plan's `children` run bottom first. Each child carries a ready `diff_cmd` (quoted, literal paths, so a Next.js `[id]` or `(group)` path is safe). Child 1 builds on the plan's `<base>`, the merge base the unit was built on, and child `k` on child `k-1`'s branch. Run it from the repository root (`git apply` skips paths outside the current directory), as one chain:

```bash
cd "$(git rev-parse --show-toplevel)" &&
git diff --quiet && git diff --cached --quiet &&   # a staged file would ride into the child's commit
cmd=$(jq -er '.children[<k-1>].diff_cmd' <scratchpad>/<unit>/split.json) &&
git switch --no-overwrite-ignore -c <unit branch>-p<k> <child k-1 branch, or <base> for k=1> &&
(set -o pipefail; eval "$cmd" | git apply --index --whitespace=nowarn) &&
git commit -m "DEV-NNNN: part <k>/<N> — <seams>"
```

- The top child's tree must equal `<head>`'s tree (`git diff <head> HEAD` is empty). Otherwise a file was dropped or added.
- Each child must pass its own targeted tests and the repo's ratchet tests. A child that fails without a file from a higher child gets that file moved down, then you re-check the tree.
- All children share the ticket: every PR body says `Part k/N of DEV-NNNN`, and only the top one says `Closes DEV-NNNN`. Children 2..N end their title with "(stacked on #NNNN)", naming the PR below.
- Run `/PRlaunch` on each child, bottom first, with its `<target>` set to its **parent branch**. That target reaches deep-review and `review-size.sh`, CR CLI (`--base-commit $(git merge-base HEAD origin/<target>)`), `REVIEW_TARGET` on the gate stamps, and `gh pr create --base <target>`. Each review then sees only that child's own files.

## 3. After the parent merges: rebase, re-gate, push, retarget

When the parent squash-merges, GitHub may delete its branch, so a child still targeting it can't open a PR. While this session still owns the child, run as one chain:

```bash
OLD=$(gh pr view <parent pr> --json headRefOid -q .headRefOid) && [ -n "$OLD" ] &&   # still works after the branch is deleted
git fetch origin && git fetch origin refs/pull/<parent pr>/head &&   # the pull ref keeps $OLD fetchable
git switch --no-overwrite-ignore <child branch> &&
python3 -I ~/.claude/skills/execute/stack_split.py restack --old-parent "$OLD" --onto origin/<default>
```

Only the child's own commits move onto `<default>`. What a linear rebase would drop from the child's merge commits comes back in one commit, listed in `restored`. A rerun after the push prints `already_restacked`. Before the push, the old remote tip still holds the parent's commits, so a rerun reports `remote_ahead`: push the first run's result instead of pulling. The branch itself moves last: after an interrupted or failed run, `git switch <child branch>` (finish or abort a rebase first) and run it again.

It refuses with exit 1 and leaves HEAD alone in these cases; `status` says which:
- `busy`: uncommitted changes, a detached HEAD, a rebase, merge or cherry-pick in progress, or an untracked or ignored file (a local `.env`) where the rebase would write. Move that file aside.
- `remote_ahead`: `origin/<child branch>` has commits HEAD lacks (a suggestion applied on GitHub, a babysit fix, a merge with edits of its own). Pull them first.
- `parent_not_landed`: merging `$OLD` into `<default>` would change it. This also fires if main has since rewritten the parent's lines: once `gh pr view <parent pr> --json state` says MERGED, rerun with `--cascade`, which skips only this check.
- `conflict`: the rebase hit a conflict. Resolve it by hand on a fresh branch.

When it prints `restacked`, check that `files` lists only this child's own files. A parent file there means the parent was rewritten after this child was built, and restack brought back what the rewrite dropped: stop and rebuild the child on `<default>` from its own files. Save the output (`<scratchpad>/<unit>/restack-<child branch>.json`): step 4 needs its `old_head`. Then:
1. Re-run every PRlaunch gate with `<target>` = `<default>`. HEAD changed, so every stamp is stale.
2. Push with the lease the script printed, never a bare lease (a background fetch would let it overwrite a newer remote commit): `git push --force-with-lease=refs/heads/<branch>:<remote_head> origin <branch>`. If `remote_head` is empty (never pushed), `git push -u origin <branch>`. Then `~/.claude/hooks/prlaunch-gate.sh publish-cr-cli`, as PRlaunch Phase 5 does after a push.
3. `gh pr edit <pr> --base <default>` (skip it if the PR isn't open yet; Phase 5 opens it against `<default>`).
4. **Then every child above it, bottom up.** Each still carries the old commits of the child below. `git fetch origin && git switch --no-overwrite-ignore <its branch>`, then `restack --old-parent <the old_head saved for the child below> --onto origin/<that child's branch> --cascade` (`--cascade` skips the landing check, which a review fix on the merged parent would fail). Save its output, re-run its gates with `<target>` = `<that child's branch>` (its PR's base), and push as in step 2.

Once a child has been handed to `/babysit-prs`, babysit's `retarget` rung owns this step. Don't run both.
