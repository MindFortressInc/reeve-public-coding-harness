# Lean: the same feature in less code

Read this before you write, fix or trim code. The goal is the same functionality in the least code that is still clear. There is no maximum PR size: a big feature can need a big PR. What has to go is code no requirement needs.

## Building

First list everything the change must reach: callers, tests, config, exports, and anything it could break for users. That is the scope. Then take the first option that fully works:

1. Don't build it. Skip features, options and flexibility nobody asked for, and name them in one line.
2. Use what the repo already has, the way nearby code uses it.
3. Use the standard library, the platform, or a dependency already installed.
4. Write the least code that works.

- Add no wrapper, abstraction, option, setting or "for later" code that has only one user.
- Fix a bug once, in the shared code, after grepping every caller.
- Comment only a "why" the code can't show, in one line; a guard's "don't remove: <ticket>" note is a why. History goes in the commit message.
- Be lazy about the solution, never about the change: finish every caller, test and fixture it breaks.

## Fixing a review finding

A real defect still gets fixed, and the code (not the tests, which follow the Tests rules below) should end no bigger than it started. Take the first option that fixes it:

1. Delete or simplify the code that caused it.
2. If an earlier fix in this PR added that code (`git blame`), don't add to it. Replace it with something simpler that has neither problem, or revert it if the problem it fixed wasn't real.
3. Add the smallest guard, in the one place every caller goes through.

Then check `git diff --numstat`. If the code grew, cut what the fix made unnecessary. If it still grew, say why in the commit. Shorter names, denser lines and deleted comments don't count as cuts.

## Tests

One test per behaviour, not one per finding.

- A fix adds a case to an existing test, or rewrites that test if the fix changes what it pins. Write a new test only when none covers that behaviour, and at most one per fix.
- A minor finding (CodeRabbit minor or nitpick, deep-review LOW) adds no test, unless its fix adds risky logic (next line).
- New risky logic (a branch, a loop, a parser, money, security, data writes) gets one test that fails when it breaks.

## Trimming a PR

1. List what the ticket asks for. All of it must still work at the end.
2. Pick the starting point. If review grew the PR, undo every review commit but keep the build commits of every ticket the PR now ships, stacked children it absorbed included (not by restoring whole files, which would also undo what base merges brought in). Then port back only the fixes for security, money, data loss, a bug a normal user would hit (operators are users too), or anything under Never cut. File one follow-up ticket for the real fixes you leave out. Otherwise cut in place. Always commit forward; never force-push.
3. Cut the biggest things first:
   - retry, race and state handling for cases nobody can write the steps to reach
   - tests for code you cut, and tests that repeat a behaviour
   - options nobody sets, and code only tests call
   - hand-written versions of something the repo or platform has
   - one-caller wrappers, near copies, comments that tell history

   Before cutting a helper, grep the diffs of the PR's open stacked children for it, and keep what a child calls.
4. Run the affected tests, then use the feature for real. A trim can break things too.
5. Put "Trimmed: before → after" and a short list of the cuts in the PR body. Name any cut fix that was ruled FIXED on the PR, and have someone who didn't trim read the cut list before you push.

## Never cut

This list overrides everything above.

- checks on untrusted input, auth, permissions, tenant isolation
- money: charges, credits, caps, idempotency
- error handling that prevents data loss, and safe migrations
- a test that pins any of the above
- accessibility
- a repo's own rules and ratchets
- anything the ticket or the user asked for

---

Adapted from [ponytail](https://github.com/dietrichgebert/ponytail) at c018488. MIT License, Copyright (c) 2026 DietrichGebert. Permission is hereby granted, free of charge, to any person obtaining a copy of this software and associated documentation files (the "Software"), to deal in the Software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the following conditions: The above copyright notice and this permission notice shall be included in all copies or substantial portions of the Software. THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
