"""Tests for hooks/check-careful.sh (+ careful-rm.py) — destructive-command gate.

Also verifies HOME isolation: the deferred-delete path appends to the SANDBOX
cleanup log, and the REAL ~/.claude/cleanup-needed.log must not grow.
"""
import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import (
    REAL_CLEANUP_LOG, REAL_HOOKS, HookSandbox, decision, load_json, run_hook, run_python_hook,
)


class CheckCarefulTest(unittest.TestCase):
    def setUp(self):
        self.sbx = HookSandbox()

    def tearDown(self):
        self.sbx.close()

    def _run(self, cmd, cwd="/tmp"):
        return run_hook(
            self.sbx, "check-careful.sh",
            {"tool_input": {"command": cmd}, "cwd": cwd},
        )

    def test_routine_rm_allows_silently(self):
        # Routine targets, and rm -r that is only quoted text.
        for cmd in (
            "rm -rf .venv",
            "rm -rf node_modules ./dist .next build/",
            "sudo rm -rf node_modules",
            "(cd web && rm -rf node_modules)",
            "rm -rf /tmp/scratch-x",
            'git commit -m "fix rm -rf handling"',
            "git commit -m \"$(cat <<'EOF'\nfix: rm -rf /srv (x)\n1) item\nEOF\n)\"",
            "gh pr create --body \"$(cat <<'EOF'\n- `rm -rf` fix (a | b)\nEOF\n)\"",
            "cat <<'EOF' | gh pr comment 5 --body-file -\nDo not run rm -rf build-output here.\nEOF",
            "BODY=\"$(cat <<'EOF'\nSteps: cd app && rm -rf data\nrm -rf data\nEOF\n)\"\ngh pr create --body \"$BODY\"",
            'git commit -m "$(cat <<EOF\nHello world\nrm -rf /srv is gone\nEOF\n)"',
            "git commit -m 'Fix the source map' -m \"$(cat <<'EOF'\nNo more `rm -rf src`\nEOF\n)\"",
            "jq '.a | select(.b)' f 2>&1 | head",
            "grep -rn 'rm -rf' hooks/",
            "git rm -r --cached old",
            "pnpm rm -r lodash",
            "docker exec web rm -rf /app/node_modules",
            "docker exec web rm -f /app/server.pid",
            "docker compose exec web git rm -r --cached old",
            "exec git rm -r --cached old",
            'git() { command git "$@"; }; /usr/bin/git rm -r --cached old',
            "# echo() logs commands\necho rm -rf /srv/project",
            "docker exec -it web pnpm rm -r lodash",
            "docker exec --user=www-data web git rm -r --cached old",
            "docker exec --interactive --tty web git rm -r --cached old",
            "docker exec -uroot web git rm -r --cached old",
            "kubectl exec pod -- git rm -r --cached old",
            "docker compose rm -fsv web",
            "git ls-files -ci --exclude-standard | xargs git rm -r --cached",
            "find . -name '*.pyc' -exec rm {} \\; -print",
            "echo ${#arr} # rm -rf /srv",
            "git commit -F - <<'EOF'\nchore: rm -rf stale build dirs\nEOF",
            "cat > PR_BODY.md <<'EOF'\nRemoves the rm -rf /srv footgun\nEOF\ngh pr create --body-file PR_BODY.md",
            "rm -rf node_modules >& /dev/null",
            "cat > notes.md <<'EOF'\ndon't forget: rm -rf /srv/cache\nEOF\nrm -rf node_modules",
        ):
            with self.subTest(cmd=cmd):
                rc, out, _ = self._run(cmd)
                self.assertEqual(rc, 0)
                self.assertEqual(out.strip(), "{}")

    def test_every_recursive_rm_form_defers(self):
        # Each of these used to get no decision, so the delete ran.
        for cmd in (
            "rm -Rf /srv/project",
            "npm exec -- rm -rf /srv/project",
            'docker run --rm -v "$PWD":/w alpine rm -rf /w/src',
            'docker run -v "$PWD":/w alpine sh -c "exec rm -rf /w/src"',
            # inside a running container: the path may be a folder mounted from this machine
            "docker exec web rm -rf /app/src",
            "docker exec -it -w /app web rm -rf src",
            "docker exec web sh -c 'rm -rf /app/src'",
            "docker exec git rm -rf /app/src",
            "docker exec -it -- git rm -rf /app/src",
            "docker exec pnpm rm -rf /app/src",
            "docker exec -u root pnpm rm -rf /app/src",
            "docker exec -u root git rm -rf /app/src",
            "kubectl exec -n prod git -- rm -rf /data",
            "sudo docker exec web rm -rf /app/src",
            "sudo -nu deploy podman exec web rm -rf /app/src",
            "docker compose -f dc.yml exec web rm -rf /app/src",
            "docker-compose exec web rm -rf /app/src",
            "podman exec -it toolbox rm -rf /home/me/project",
            "kubectl -n prod exec pod -- rm -rf /data/cache",
            "shopt -s expand_aliases; alias noop=: 'npm=command'\nnpm rm -rf /srv/project",
            "shopt -s expand_aliases; alias npm=command\nnpm rm -rf /srv/project",
            "function npm { rm \"$@\"; }; npm rm -rf /srv/project",
            'git() { "$@"; }; git rm -rf /srv/project',
            'echo "a # b"; git() { "$@"; }; git rm -rf /srv/project',
            'echo "\n# b"; git() { "$@"; }; git rm -rf /srv/project',
            "sudo rm -rf /srv/project",
            'sudo -n docker run --rm -v "$PWD":/w alpine rm -rf /w/src',
            "sudo -u docker find exec -type d -exec rm -rf {} +",
            "/bin/rm -rf /srv/project",
            "for d in a b; do rm -rf /srv/$d; done",
            "(rm -rf /srv/project)",
            "find . -name x | xargs rm -rf",
            "find . -name x -exec rm -rf {} +",
            "rm -rf /tmp/../srv/project",
            "rm -rf /work/link/../../tmp/data",
            "rm -rf /private/tmp/",
            "trap 'rm -rf /srv/project' EXIT",
            "su root -c 'rm -rf /srv/project'",
            "trap -- 'rm -rf /srv/project' EXIT",
            "rm -rf dist (src)",
            "bash -c \"$(cat <<'EOF'\nrm -rf /srv/project\nEOF\n)\"",
            "X=$(cat <<'EOF' | bash\nrm -rf /srv/project\nEOF\n)",
            "bash -c 'rm -rf /srv/project'",
            'echo "$(rm -rf /srv/project)"',
            "bash <<'EOF'\nrm -rf /srv/project\nEOF",
            "cat <<<word\nrm -rf /srv/project",
            "echo $((1<<n))\nrm -rf /srv/project",
            "cat <<EOF\n$(rm -rf /srv/project)\nEOF",
            "rm -rf /tmp/$(printf ../srv/project)",
            "rm \\\n-rf /srv/project",
            "sh -c -- 'rm -rf /srv/project'",
            "time (rm -rf /srv/project)",
            "{rm -rf /srv/project}",
            "rm -rf node_modules 'log>|' /srv/project",
            "rm -rf node_modules log\\>\\! /srv/project",
            "rm -rf node_modules /srv/project&>/dev/null",
            "echo ${x:- #}; rm -rf /srv/project",
            "=rm -rf /srv/project",
            "find docs man -type d -exec rm -rf {} +",
            "echo \"$(cat <<'EOF'\nrm -rf /srv/project\nEOF\n)\" | sh",
            "cat <<'EOF' | $SHELL\nrm -rf /srv/project\nEOF",
            "cat > /tmp/x.sh <<'EOF'\nrm -rf /srv/project\nEOF\nbash /tmp/x.sh",
            "at now <<'EOF'\nrm -rf /srv/project\nEOF",
            "cat > x.sh <<'EOF'\ncd /srv/app && rm -rf data\nEOF\nbash x.sh",
            "cat > x.sh <<'EOF'\nset -e; rm -rf data\nEOF\nbash x.sh",
            "cat > x.sh <<'EOF'\n[ -d data ] && rm -rf data\nEOF\nbash x.sh",
            "sudo -s <<'EOF'\ncd /srv/app && rm -rf data\nEOF",
            "X=$(cat <<'EOF'\nrm -rf src\nEOF\n)\neval \"$X\"",
            "git submodule foreach eval $(cat <<'EOF'\nrm -rf src\nEOF\n)",
            "git tag $(cat <<'EOF' | $SHELL\nrm -rf src\nEOF\n)",
            "git bisect run eval $(cat <<'EOF'\nrm -rf src\nEOF\n)",
            "git bisect run sh -c \"$(cat <<'EOF'\nrm -rf src\nEOF\n)\"",
            "git submodule foreach \"$(cat <<'EOF'\nrm -rf src\nEOF\n)\"",
            "cat <<'EOF' | $SHELL\nX=1 rm -rf data\nEOF",
            "while read -r c; do eval \"$c\"; done <<'EOF'\nrm -rf /srv/project\nEOF",
            "sudo $(cat <<'EOF'\nrm -rf /srv/project\nEOF\n)",
            "cat > Makefile <<'EOF'\nclean:\n\trm -rf /srv/project\nEOF\nmake clean",
            "\"/bin/bash\" <<'EOF'\nrm -rf /srv/project\nEOF",
            "X=\"`echo '`'\"; rm -rf /srv/project",
        ):
            with self.subTest(cmd=cmd):
                self.assertEqual(decision(self._run(cmd)[1]), "deny")

    def test_unrecognized_rm_defers_and_logs(self):
        real_before = os.path.getsize(REAL_CLEANUP_LOG) if os.path.exists(REAL_CLEANUP_LOG) else 0
        self.assertFalse(os.path.exists(self.sbx.cleanup_log))

        rc, out, _ = self._run("rm -rf /Users/x/some-project", cwd="/Users/x")
        self.assertEqual(decision(out), "deny")
        reason = load_json(out)["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertIn("Deferred this delete", reason)

        # A line was appended to the SANDBOX cleanup log...
        self.assertTrue(os.path.exists(self.sbx.cleanup_log))
        with open(self.sbx.cleanup_log) as fh:
            lines = [ln for ln in fh if ln.strip()]
        self.assertEqual(len(lines), 1)

        # ...and the REAL cleanup log was untouched (isolation guarantee).
        real_after = os.path.getsize(REAL_CLEANUP_LOG) if os.path.exists(REAL_CLEANUP_LOG) else 0
        self.assertEqual(real_before, real_after, "REAL cleanup-needed.log must not grow")

    def test_deferred_rm_redacts_credentials_in_log(self):
        # A deferred command carrying tokens must not land in the queue verbatim.
        pat = "github_pat_11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"
        classic = "ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        cmd = (
            'TOK=%s; curl -H "Authorization: Bearer %s" https://x.invalid | '  # example-url: RFC 2606 .invalid fixture, never dialled
            "sed \"s/${TOK}/x/g\"; rm -rf /Users/x/some-project" % (pat, classic)
        )
        rc, out, _ = self._run(cmd, cwd="/Users/x")
        self.assertEqual(decision(out), "deny")
        with open(self.sbx.cleanup_log) as fh:
            logged = fh.read()
        self.assertNotIn(pat, logged, "fine-grained PAT must be redacted")
        self.assertNotIn(classic, logged, "classic token must be redacted")
        self.assertIn("***REDACTED***", logged)
        # the delete target itself survives redaction so /cleanup can still act
        self.assertIn("/Users/x/some-project", logged)

    def test_deferred_rm_redacts_raw_authorization_and_linear_keys(self):
        # Linear personal keys are sent bare (`Authorization: lin_api_...`, no
        # Bearer), and Basic auth carries a credential too.
        lin = "lin_api_" + "A" * 32
        basic = "dXNlcjpwYXNzd29yZDEyMzQ1"
        cmd = ('curl -H "Authorization: %s" x; curl -H "Authorization: Basic %s" y; '
               'LINEAR_API_KEY=%s rm -rf /Users/x/lin-project') % (lin, basic, lin)
        rc, out, _ = self._run(cmd, cwd="/Users/x")
        self.assertEqual(decision(out), "deny")
        with open(self.sbx.cleanup_log) as fh:
            logged = fh.read()
        self.assertNotIn(lin, logged)
        self.assertNotIn(basic, logged)
        self.assertIn("/Users/x/lin-project", logged)

    def test_deferred_rm_redacts_aws_temporary_credentials(self):
        # ASIA-prefixed IDs are AWS STS temporary access-key IDs — same shape
        # as AKIA (4-letter prefix + 16 alnum), must be redacted the same way.
        asia = "ASIA" + "Q" * 16
        cmd = "TOK=%s; echo $TOK; rm -rf /Users/x/asia-project" % asia
        rc, out, _ = self._run(cmd, cwd="/Users/x")
        self.assertEqual(decision(out), "deny")
        with open(self.sbx.cleanup_log) as fh:
            logged = fh.read()
        self.assertNotIn(asia, logged, "AWS STS temporary credential must be redacted")
        self.assertIn("***REDACTED***", logged)

    def test_deferred_rm_redacts_credentials_in_cwd(self):
        # A credential-shaped CWD (e.g. a scratch dir named after a token)
        # must not land in the queue verbatim either — same sink, same risk.
        pat = "github_pat_11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"
        cwd = "/Users/x/%s" % pat
        rc, out, _ = self._run("rm -rf /Users/x/some-project", cwd=cwd)
        self.assertEqual(decision(out), "deny")
        with open(self.sbx.cleanup_log) as fh:
            logged = fh.read()
        self.assertNotIn(pat, logged, "credential-shaped cwd must be redacted")
        self.assertIn("***REDACTED***", logged)

    def test_deferred_rm_marks_redacted_path_field_at_write_time(self):
        # The queued JSON entry must self-flag when redaction altered cmd/cwd
        # (not just reason) — cleanup-sweep.py's run_entry() relies on this
        # marker to refuse auto-resolving a path that no longer matches
        # reality. This must be set by check-careful.sh at WRITE time, not
        # just by cleanup-sweep.py's read-time self-heal for legacy entries.
        pat = "github_pat_11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"
        cwd = "/Users/x/%s" % pat
        rc, out, _ = self._run("rm -rf /Users/x/some-project", cwd=cwd)
        self.assertEqual(decision(out), "deny")
        with open(self.sbx.cleanup_log) as fh:
            entry = json.loads(fh.readline())
        self.assertTrue(
            entry.get("_redacted_path_field"),
            "entry must self-flag that cwd was credential-redacted",
        )

        # End-to-end: cleanup-sweep.py must refuse to auto-run this entry.
        rc, out, _ = run_python_hook(self.sbx, "cleanup-sweep.py", ["--run", "0"])
        self.assertEqual(rc, 0)
        self.assertIn("redact", out.lower())
        rc, out, _ = run_python_hook(self.sbx, "cleanup-sweep.py", ["--stats-json"])
        stats = json.loads(out)
        self.assertEqual((stats["total"], stats["actionable"]), (1, 0), "entry must remain queued, not auto-run")

    def test_routine_rm_with_credential_cwd_never_reaches_log(self):
        # A routine/regenerable target never gets queued at all (allowed
        # silently) — confirm the redaction plumbing doesn't fire spuriously
        # and, more importantly, that nothing is written when there's nothing
        # to defer.
        pat = "github_pat_11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"
        rc, out, _ = self._run("rm -rf .venv", cwd="/Users/x/%s" % pat)
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "{}")
        self.assertFalse(os.path.exists(self.sbx.cleanup_log))

    def test_force_push_asks(self):
        rc, out, _ = self._run("git push --force origin main")
        self.assertEqual(decision(out), "ask")
        self.assertIn("force-push", load_json(out)["hookSpecificOutput"]["permissionDecisionReason"].lower())

    def test_force_with_lease_does_not_warn(self):
        rc, out, _ = self._run("git push --force-with-lease origin main")
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "{}")

    # --- `+refspec` force push -------------------------------------------
    # A leading `+` on a refspec is a force push with no flag. Decisions are
    # read from parsed JSON: the hook prints `"permissionDecision": "ask"` with
    # a space, so a grep for the compact form would match nothing.

    PLUS_REFSPEC_PUSHES = (
        "git push origin +main",
        "git push origin +main:main",
        "git push origin +refs/heads/a:refs/heads/b",
        'git push origin "+main"',
        "git push origin '+main'",
        "git push +main",
        "git push -u origin +HEAD:feature/x",
        "git push origin +@:main",       # `@` is git's alias for HEAD
        "git push origin +équipe",       # non-ASCII branch names are valid refs
        "git push origin \\\n  +main",   # bash folds the continuation first
        "git push origin +$BRANCH",
        'git push origin "+$BRANCH"',
        "git push origin \\+main",       # bash drops the backslash
        "git push origin $'+main'",
        "git push 2>&1 origin +main",
    )

    def _force_reason(self):
        _, out, _ = self._run("git push --force origin main")
        return load_json(out)["hookSpecificOutput"]["permissionDecisionReason"]

    def test_plus_refspec_asks_with_force_push_reason(self):
        expected = self._force_reason()
        for cmd in self.PLUS_REFSPEC_PUSHES:
            with self.subTest(cmd=cmd):
                rc, out, _ = self._run(cmd)
                self.assertEqual(rc, 0)
                self.assertEqual(decision(out), "ask")
                self.assertEqual(
                    load_json(out)["hookSpecificOutput"]["permissionDecisionReason"], expected)

    def test_plus_refspec_asks_even_with_force_with_lease(self):
        # Measured on git 2.54 against a local bare remote with a stale tracking
        # ref: `--force-with-lease origin main` was rejected, while
        # `--force-with-lease origin +main` printed "(forced update)" and
        # overwrote the teammate's commit. The lease does not guard `+`.
        for cmd in ("git push --force-with-lease origin +main",
                    "git push --force-with-lease --force-if-includes origin +main:main"):
            with self.subTest(cmd=cmd):
                _, out, _ = self._run(cmd)
                self.assertEqual(decision(out), "ask")

    def test_flag_force_push_across_line_continuation_asks(self):
        _, out, _ = self._run("git push \\\n  --force origin main")
        self.assertEqual(decision(out), "ask")

    def test_ordinary_pushes_stay_silent(self):
        for cmd in (
            "git push origin main",
            "git push --force-with-lease origin main",
            # Alone, --force-if-includes forces nothing (measured: non-ff rejected).
            "git push --force-if-includes origin main",
            # A `+` outside the git push command is not a refspec.
            "git push origin main && echo a+b",
            "git push origin main && echo +x",
            "git push origin main 2>&1 && echo +x",
            "git push origin main && echo \\+x",
            "git push origin main; c++ --version",
            "git push origin main | grep +",
            "git push -o ci.variable=A+B origin main",
        ):
            with self.subTest(cmd=cmd):
                rc, out, _ = self._run(cmd)
                self.assertEqual(rc, 0)
                self.assertEqual(out.strip(), "{}")

    # --- other force-push forms ------------------------------------------
    # Each of these used to allow a real force push with no prompt.
    FORCE_PUSH_GAPS = (
        # A lease elsewhere in the command, or beside -f, exempts nothing.
        # Measured on git 2.54 with a stale tracking ref: `--force-with-lease
        # --force` printed "(forced update)" over a teammate's commit.
        "echo --force-with-lease; git push --force origin main",
        "git push --force-with-lease origin a && git push --force origin b",
        "git push --force-with-lease --force origin main",
        "git push --force-with-lease=main:abc123 -f origin main",
        # git's global options between `git` and `push`.
        "git -C /repo push --force origin main",
        "git -C /repo push origin +main",
        "git -c a=b push origin +main",
        "git -c a=b -C /repo push -f origin main",
        "git --git-dir /repo/.git push --force origin main",
        "git -c 'a=two words' push --force origin main",
        "git --git-dir='/my repo/.git' push --force origin main",
        # git 2.54 runs `git --attr-source HEAD push` as a push (HEAD is the value).
        "git --attr-source HEAD push --force origin main",
        # A quoted ;, | or & inside a push argument does not end the span.
        "git push -o 'title=A & B' --force origin main",
        # Combined short flags.
        "git push -uf origin main",
        "git push -fu origin main",
        "git push -foVALUE=1 origin main",   # -f, then -o takes `VALUE=1`
        "git push -o ci.variable=--force-with-lease --force origin main",
        # --mirror force-updates and deletes remote refs; a lease does not lift it.
        "git push --mirror origin",
        "git push --mirror --force-with-lease origin",
        "git push --mir origin",   # git expands any unambiguous long-option prefix
        "git push --m origin",
        # A `2>&1` redirect no longer ends the span for the flag form.
        "git push 2>&1 --force origin main",
        "git push &>/tmp/push.log --force origin main",
        "git push &>>/tmp/push.log origin +main",
        # Shapes a regex missed: escaped separators inside an
        # argument, a redirect glued to a flag, a quoted flag.
        "git push -o title=A\\&B --force origin main",
        "git push -o title=A\\;B origin +main",
        "git push --force>/dev/null",
        "git push origin --mirror>/tmp/push.log",
        "git push '--mirror' origin",
        'git push "--force" origin main',
        # A quoted command is still a command.
        "bash -lc 'git push --force origin main'",
        # A quoted or escaped separator is an argument, not a command boundary,
        # even when an unbalanced quote (an apostrophe in a heredoc) follows.
        "git push -o ';' --force origin main",
        "git push -o \\; --force origin main",
        "git push -o 'title=A & B' --force origin main && cat <<EOF\nit's done\nEOF",
        "cat <<EOF\nit's done\nEOF\ngit push --force; echo x",
        # That apostrophe does not pair with a quote in the push after it.
        "cat <<EOF\nit's done\nEOF\ngit push origin 'main' --force",
        "cat <<EOF\nit's done\nEOF\ngit push -o 'A & B' --force origin main",
        # A command substitution stays inside its push command, separators too.
        "git push origin $(printf main) --force",
        "git push origin `printf main` --force",
        "git push origin $(printf main; true) --force",
        "git push origin `printf main; true` --force",
        "git push origin $(printf main;) --force",
        "git push origin $(printf %s --force) main",
        "git push origin v$(date +%Y.%m.%d) +main",
        # A command kept in a variable runs later.
        'CMD="git push --force origin main"; $CMD',
        # bash drops the quotes and backslash, so this is `git push`.
        'git pu""sh --force origin main',
        "git p\\ush origin +main",
        # A push-option value is consumed; a force after it still asks.
        "git push -o +ci --force origin main",
        # `--push-option=` has its value (an empty one), so --force is a flag.
        "git push --push-option= --force origin main",
        # bash runs a substitution inside a double-quoted push-option value.
        'git push -o "$(git push --force origin main)" origin main',
        # bash decodes $'...' and drops the $ of $"...", so these are `git push`.
        "git $'push' --force origin main",
        "git pu$'\\x73'h --force origin main",
        'git $"push" --force origin main',
        "git push $'--force' origin main",
        # A redirection between git and push is not the subcommand.
        "git 2>/dev/null push --force origin main",
        "git {fd}>/tmp/x push -f origin main",
        # An unquoted $(...) or $VAR before push does not hide it.
        "git -C $(pwd) push --force origin main",
        "git $GIT_OPTS push --force origin main",
        # A quoted or escaped > is an argument, not a redirection.
        "git push -o '>' --force origin main",
        "git push -o \\> --force origin main",
        # A here-string fed to a shell is still a command.
        "bash <<<'git push --force origin main'",
    )

    def test_force_push_gaps_ask(self):
        expected = self._force_reason()
        for cmd in self.FORCE_PUSH_GAPS:
            with self.subTest(cmd=cmd):
                rc, out, _ = self._run(cmd)
                self.assertEqual(rc, 0)
                self.assertEqual(decision(out), "ask")
                self.assertEqual(
                    load_json(out)["hookSpecificOutput"]["permissionDecisionReason"], expected)

    def test_force_push_gap_neighbours_stay_silent(self):
        for cmd in (
            "git -C /repo push origin main",
            "git -c a=b push origin main",
            "git -C /repo push --force-with-lease origin main",
            "git push --force-with-lease origin a && git push origin b",
            "git push -u origin main",
            "git push -uq origin main",
            # `-o` takes the rest of its cluster as its value: `-ofoo` is not -f.
            "git push -ofoo origin main",
            # `-C` and `-c` values are not push flags or refspecs.
            "git -C /x/-f push origin main",
            "git -c a=+b push origin main",
            "git push origin main &>/dev/null && echo --force",
            "git push origin main & echo +x",
            "(cd /repo && git push origin main); echo +x",
            "git push origin $(printf main); echo +x",
            "git push origin v$(date +%Y.%m.%d)",
            'CMD="git push origin main"; $CMD',
            # `-o` / `--push-option` take the next argument as their value.
            "git push -o +ci origin main",
            "git push --push-option +ci origin main",
            # A push-option value is data git sends, never a command.
            "git push -o 'note git push --force' origin main",
            "git push -o'note git push --force' origin main",
            "git push --push-option='note git push --force' origin main",
            # A redirection target is not a refspec, and bash removes the
            # redirection before git sees `-o`, so -o takes --force as its value.
            "git push origin main >+x",
            "git push -o 2>/tmp/x --force origin main",
            "cat <<EOF\nit's done\nEOF\ngit push origin 'main' && echo +x",
            'git push -o "built $(date)" origin main',
            "git -C $(pwd) push origin main",
            "git -C $(pwd) fetch && git push origin main",
            "git $GIT_OPTS push origin main",
        ):
            with self.subTest(cmd=cmd):
                rc, out, _ = self._run(cmd)
                self.assertEqual(rc, 0)
                self.assertEqual(load_json(out), {})

    def test_plus_refspec_check_is_not_a_no_op(self):
        # Self-check: drop ONLY the `+refspec` alternative in a copy of the
        # hook. `+main` must then go silent while `--force` still asks, which
        # proves that alternative, not some other branch, produces the ask.
        with open(os.path.join(REAL_HOOKS, "check-careful.sh")) as fh:
            src = fh.read()
        plus = r"|\+."
        self.assertEqual(src.count(plus), 1, "hook must define the +refspec alternative exactly once")
        mutant = self.sbx.hook_path("check-careful-mutant.sh")
        with open(mutant, "w") as fh:
            fh.write(src.replace(plus, ""))

        def run_mutant(cmd):
            return run_hook(self.sbx, "check-careful-mutant.sh",
                            {"tool_input": {"command": cmd}, "cwd": "/tmp"})[1]

        self.assertEqual(decision(run_mutant("git push --force origin main")), "ask")
        self.assertEqual(run_mutant("git push origin +main").strip(), "{}")
        self.assertEqual(decision(self._run("git push origin +main")[1]), "ask")

    def test_push_parser_failure_asks_without_claiming_a_force_push(self):
        # A parser crash (or no python3) must neither pass a push silently nor
        # tell the user an ordinary push overwrites history.
        with open(os.path.join(REAL_HOOKS, "check-careful.sh")) as fh:
            src = fh.read()
        self.assertEqual(src.count("import re, shlex, sys\n"), 1)
        mutant = self.sbx.hook_path("check-careful-crash.sh")
        with open(mutant, "w") as fh:
            fh.write(src.replace("import re, shlex, sys\n", "import re, shlex, sys; 1/0\n"))
        _, out, _ = run_hook(self.sbx, "check-careful-crash.sh",
                             {"tool_input": {"command": "git push origin main"}, "cwd": "/tmp"})
        self.assertEqual(decision(out), "ask")
        self.assertIn("couldn't fully analyze", load_json(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_undecodable_ansi_c_quoting_asks_as_unanalyzed(self):
        # No character has this code point, so the push cannot be read.
        _, out, _ = self._run("git push origin $'\\UFFFFFFFF'")
        self.assertEqual(decision(out), "ask")
        self.assertIn("couldn't fully analyze", load_json(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_unreadable_git_subcommand_asks_as_unanalyzed(self):
        # Each of these force-pushes on git 2.39, but the text does not name
        # `push` as the subcommand, so the hook cannot say what it runs.
        for cmd in (
            'git "$(echo push)" --force origin main',
            "SUB=push; git $SUB --force origin main",
            "git {push,--force} origin main",
            "git -c alias.p='push --force' p origin main",
            "git -c ALIAS.p='push --force' p origin main",
            "P=push git --config-env=alias.p=P p --force origin main",
        ):
            with self.subTest(cmd=cmd):
                _, out, _ = self._run(cmd)
                self.assertEqual(decision(out), "ask")
                self.assertIn("couldn't fully analyze", load_json(out)["hookSpecificOutput"]["permissionDecisionReason"])

    def test_loop_mode_future_epoch_auto_proceeds(self):
        self.sbx.arm_loop_mode(int(time.time()) + 3600)
        rc, out, _ = self._run("git push --force origin main")
        self.assertEqual(decision(out), "allow")
        self.assertIn("loop-mode", load_json(out)["hookSpecificOutput"]["permissionDecisionReason"])
        # armed file survives (still in the future)
        self.assertTrue(os.path.exists(self.sbx.loop_mode))

    def test_loop_mode_past_epoch_self_disarms_and_asks(self):
        self.sbx.arm_loop_mode(100)  # long past
        rc, out, _ = self._run("git push --force origin main")
        self.assertEqual(decision(out), "ask")
        # expired loop-mode file self-disarmed (deleted) so it can't poison later
        self.assertFalse(os.path.exists(self.sbx.loop_mode))


if __name__ == "__main__":
    unittest.main()
