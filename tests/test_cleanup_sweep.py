"""Tests for hooks/cleanup-sweep.py — the deferred-delete queue helper."""
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import REPO_ROOT, HookSandbox, run_python_hook


class CleanupSweepTest(unittest.TestCase):
    def setUp(self):
        self.sbx = HookSandbox()
        self._real_home = os.environ.get("HOME")

    def tearDown(self):
        if self._real_home is not None:
            os.environ["HOME"] = self._real_home
        self.sbx.close()

    def _load_sweep_module(self):
        """Import cleanup-sweep.py in-process, bound to the sandbox HOME.

        In-process so a test can inject a real concurrent append at the exact
        point a sweep is mid-delete — the window the append-vs-rewrite race lives in —
        instead of racing two processes against the clock.
        """
        os.environ["HOME"] = self.sbx.home
        path = self.sbx.hook_path("cleanup-sweep.py")
        spec = importlib.util.spec_from_file_location("cleanup_sweep_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _run_main(self, mod, *args):
        """Call the module's main() with argv, swallowing its report output."""
        argv, stdout = sys.argv, sys.stdout
        sys.argv = ["cleanup-sweep.py", *args]
        sys.stdout = io.StringIO()
        try:
            mod.main()
        finally:
            sys.argv, sys.stdout = argv, stdout

    def _queue(self):
        try:
            with open(self.sbx.cleanup_log) as fh:
                return [json.loads(ln) for ln in fh if ln.strip()]
        except FileNotFoundError:
            return []

    def _seed(self, entry):
        with open(self.sbx.cleanup_log, "a") as fh:
            fh.write(json.dumps(entry) + "\n")

    def _sweep(self, *args):
        return run_python_hook(self.sbx, "cleanup-sweep.py", args)

    def test_count_empty_is_zero(self):
        rc, out, _ = self._sweep("--count")
        self.assertEqual(rc, 0)
        self.assertEqual(out.strip(), "0")

    def test_json_parses_seeded_entry(self):
        target = os.path.join(self.sbx.dir, "victim")
        os.makedirs(target)
        self._seed({"ts": 1, "cwd": "/tmp", "cmd": "rm -rf %s" % target, "reason": "unrecognized"})
        rc, out, _ = self._sweep("--json")
        self.assertEqual(rc, 0)
        rows = [json.loads(ln) for ln in out.splitlines() if ln.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["i"], 0)
        self.assertIn("victim", rows[0]["cmd"])

    def test_run_deletes_target_and_drops_entry(self):
        target = os.path.join(self.sbx.dir, "victim")
        os.makedirs(target)
        self._seed({"ts": 1, "cwd": "/tmp", "cmd": "rm -rf %s" % target, "reason": "unrecognized"})

        rc, out, _ = self._sweep("--run", "0")
        self.assertEqual(rc, 0)
        self.assertIn("deleted", out)
        self.assertFalse(os.path.exists(target), "target should be gone")

        rc, out, _ = self._sweep("--count")
        self.assertEqual(out.strip(), "0", "entry should be dropped after successful run")

    # -- appends and sweep rewrites share one lock ------------------

    def test_append_queues_an_entry(self):
        """check-careful.sh's append path (`--append`, JSON on stdin)."""
        entry = {"ts": 7, "cwd": "/tmp", "cmd": "rm -rf /tmp/x", "reason": "unrecognized"}
        rc, _, err = run_python_hook(
            self.sbx, "cleanup-sweep.py", ("--append",), stdin_text=json.dumps(entry)
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._queue(), [entry])

    def test_concurrent_append_during_run_is_not_lost(self):
        """A delete queued mid-sweep must survive the sweep's rewrite.

        `--run` takes an in-memory snapshot, deletes (slowly), then rewrites the
        queue. Before the shared lock the rewrite wrote that stale snapshot back, so an
        entry appended by check-careful.sh in another session during the delete
        was silently erased.
        """
        target = os.path.join(self.sbx.dir, "victim")
        os.makedirs(target)
        queued = {"ts": 1, "cwd": "/tmp", "cmd": "rm -rf %s" % target, "reason": "unrecognized"}
        self._seed(queued)

        mod = self._load_sweep_module()
        raced = {"ts": 2, "cwd": "/tmp", "cmd": "rm -rf /tmp/raced", "reason": "unrecognized"}
        real_delete = mod.delete_targets

        def delete_then_race(targets):
            out = real_delete(targets)
            # A SECOND PROCESS queues a deferred delete while this sweep is
            # mid-run, through the same --append the hook uses. The timeout is
            # load-bearing: if a future change ever held the queue lock across
            # the deletions, this would deadlock, and the test says so.
            proc = subprocess.run(
                ["python3", self.sbx.hook_path("cleanup-sweep.py"), "--append"],
                input=json.dumps(raced), text=True, capture_output=True,
                env=self.sbx.env(), timeout=30,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return out

        mod.delete_targets = delete_then_race
        self._run_main(mod, "--run", "0")

        self.assertFalse(os.path.exists(target), "the queued target should be deleted")
        self.assertEqual(
            self._queue(), [raced],
            "the concurrently appended entry must survive the sweep's rewrite",
        )

    def test_remove_preserves_a_concurrently_appended_entry(self):
        """`--remove` re-reads under the lock, so it drops only its own index."""
        first = {"ts": 1, "cwd": "/tmp", "cmd": "rm -rf /tmp/a", "reason": "x"}
        self._seed(first)
        raced = {"ts": 2, "cwd": "/tmp", "cmd": "rm -rf /tmp/b", "reason": "y"}
        rc, _, err = run_python_hook(
            self.sbx, "cleanup-sweep.py", ("--append",), stdin_text=json.dumps(raced)
        )
        self.assertEqual(rc, 0, err)
        rc, _, err = self._sweep("--remove", "0")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._queue(), [raced])
    def test_pre_existing_credentials_scrubbed_in_place(self):
        # Entries written before the careful hook redacted on write may hold a
        # raw token; any sweep must scrub the log in place and never echo it.
        pat = "github_pat_11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"
        self._seed({
            "ts": 1, "cwd": "/tmp",
            "cmd": 'curl -H "Authorization: Bearer %s" x; rm -rf /tmp/scratch-x' % pat,
            "reason": "unrecognized",
        })
        rc, out, err = self._sweep()
        self.assertEqual(rc, 0)
        self.assertNotIn(pat, out, "report must not echo the raw token")
        self.assertNotIn(pat, err, "stderr must not echo the raw token")
        with open(self.sbx.cleanup_log) as fh:
            logged = fh.read()
        self.assertNotIn(pat, logged, "log must be scrubbed in place")
        self.assertIn("***REDACTED***", logged)
        self.assertEqual(self._stats()["total"], 1, "scrub must not drop entries")

    def test_pre_existing_aws_temporary_credential_scrubbed(self):
        # ASIA (AWS STS temporary access-key ID) must be scrubbed like AKIA.
        asia = "ASIA" + "Q" * 16
        self._seed({
            "ts": 1, "cwd": "/tmp",
            "cmd": "TOK=%s; rm -rf /tmp/scratch-y" % asia,
            "reason": "unrecognized",
        })
        rc, out, _ = self._sweep()
        self.assertEqual(rc, 0)
        self.assertNotIn(asia, out, "report must not echo the raw AWS temp credential")
        with open(self.sbx.cleanup_log) as fh:
            logged = fh.read()
        self.assertNotIn(asia, logged, "log must be scrubbed in place")
        self.assertIn("***REDACTED***", logged)

    def test_pre_existing_credential_in_cwd_scrubbed(self):
        # A credential-shaped cwd field must be scrubbed too, not just cmd/reason.
        pat = "github_pat_11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"
        self._seed({
            "ts": 1, "cwd": "/tmp/%s" % pat,
            "cmd": "rm -rf /tmp/scratch-z",
            "reason": "unrecognized",
        })
        rc, out, _ = self._sweep()
        self.assertEqual(rc, 0)
        self.assertNotIn(pat, out, "report must not echo the raw token from cwd")
        with open(self.sbx.cleanup_log) as fh:
            logged = fh.read()
        self.assertNotIn(pat, logged, "cwd field must be scrubbed in place")
        self.assertIn("***REDACTED***", logged)

    def test_redacted_path_field_blocks_auto_run(self):
        # If the cwd (or cmd) was redacted, the entry's path-bearing fields no
        # longer match reality — auto-resolving --run against a redacted cwd
        # could silently clear the entry without deleting the real target, or
        # worse, resolve into an unrelated path. Such an entry must be kept
        # for manual review, never auto-run.
        pat = "github_pat_11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"
        target = os.path.join(self.sbx.dir, "victim2")
        os.makedirs(target)
        self._seed({
            "ts": 1, "cwd": os.path.join(self.sbx.dir, pat),
            "cmd": "rm -rf %s" % target,
            "reason": "unrecognized",
        })
        # First touch (any subcommand) triggers load()'s self-heal redaction.
        self.assertEqual(self._stats()["total"], 1)

        rc, out, _ = self._sweep("--run", "0")
        self.assertEqual(rc, 0)
        self.assertIn("redact", out.lower(), "must explain why it refused to auto-run")
        self.assertFalse(os.path.exists(os.path.join(target, "nonexistent")))
        self.assertTrue(os.path.isdir(target), "target must NOT be touched")

        self.assertEqual(self._stats()["total"], 1, "entry with a redacted path field must remain queued")

    def test_catastrophic_path_refused(self):
        # A parser slip pointing at "/" must be refused, and the entry kept.
        # A glob is checked after expansion too: ~/* would empty HOME.
        keep = os.path.join(self.sbx.home, "keep")
        os.makedirs(keep)
        link = os.path.join(self.sbx.dir, "home-link")
        os.symlink(self.sbx.home, link)
        for i, cmd in enumerate(("rm -rf /", "rm -rf ~/*", "rm -rf %s/*" % link)):
            self._seed({"ts": 1, "cwd": "/", "cmd": cmd, "reason": "x"})
            rc, out, _ = self._sweep("--run", str(i))
            self.assertEqual(rc, 0)
            self.assertIn("refused", out.lower())
        self.assertTrue(os.path.isdir(keep), "HOME contents must still exist")
        self.assertEqual(self._stats()["total"], 3, "refused entries must remain queued")

    def test_extract_targets_follows_directory_changes(self):
        # These resolved against the session cwd, so an approved
        # delete in /tmp/scratch removed the repo's folder of the same name.
        mod = self._load_sweep_module()
        for cmd, want in (
            ("(cd /tmp/scratch && rm -rf src && ls)", ["/tmp/scratch/src"]),
            ("pushd /tmp/scratch && rm -rf src && popd", ["/tmp/scratch/src"]),
            ("{ cd /tmp/scratch && rm -rf old src; }", None),
            ("cd /tmp/scratch && rm -rf src", ["/tmp/scratch/src"]),
            ("(cd /tmp/scratch; rm -rf src); rm -rf dist", ["/tmp/scratch/src", "/work/repo/dist"]),
            ("pushd /tmp/s >/dev/null && rm -rf src && popd", ["/tmp/s/src"]),
            ("rm -rf a; for i in 1 2; do echo $i; done", None),
            ('cd /tmp/s; cd "$PWD/b"; rm -rf src', ["/tmp/s/b/src"]),
            # shapes it does not follow are refused, never guessed
            ("for d in a; do cd $d; rm -rf src; done", None),
            ("builtin cd /tmp/scratch; rm -rf src", None),
            ("cd - && rm -rf src", None),
            ("sudo rm -rf src", None),
            # the container's path, never this machine's folder of the same name
            ("docker exec web rm -rf /srv/x", None),
            ("rm -rf a; docker compose exec web rm -rf /srv/x", None),
            ("kubectl exec pod -- sh -c 'rm -rf /srv/x'", None),
            ("popd; rm -rf src", None),
            # a change after && may not happen: OLDPWD and the stack are unknown after it
            ('cd /tmp/a; ls x && cd /tmp/b; rm -rf "$OLDPWD/src"', None),
            ("pushd /tmp/a; ls x && pushd /tmp/b; popd; rm -rf src", None),
            # mv or an earlier rm may have taken the folder a later change goes to
            ("pushd /work/scratch; mv /work/repo /work/archive; popd; rm -rf victim", None),
            ("pushd /tmp/s; rm -rf a; popd; rm -rf /tmp/abs", ["/tmp/s/a", "/tmp/abs"]),
            ("rm -rf stage; pushd stage; cd ..; rm -rf victim", None),
            ("rm -rf stage; cd stage; cd ..; rm -rf victim", None),
            ("pushd stage; rm -rf victim", ["/work/repo/stage/victim"]),
            ("pushd /tmp/s; popd; rm -rf src", ["/work/repo/src"]),
            ("cd /tmp/s || cd /tmp/t; rm -rf src", None),
            ("cd /tmp/s | cat; rm -rf src", None),
            ("f() { cd /tmp/s; }; rm -rf src", None),
            ("export HOME=/tmp/h && rm -rf ~/src", None),
            ("{ cd /tmp/s; true; } | cat; rm -rf src", None),
            ("cd /tmp/s || exit 1 & rm -rf src", None),
            ("cd 'a>b' && rm -rf src", ["/work/repo/a>b/src"]),
            ("cd '>b'; rm -rf src", ["/work/repo/>b/src"]),
            ("{ cd /tmp/s; } || true; rm -rf src", None),
            ("cd /tmp/s || exit 1; rm -rf src", None),
            ('export T=/tmp/mine; rm -rf "$T/w"', ["/work/repo/$T/w"]),
            ('readonly T=/tmp/a; T=/tmp/b; rm -rf "$T"', ["/work/repo/$T"]),
            ('X=/tmp/a; X+=b; rm -rf "$X"', ["/work/repo/$X"]),
            ('T=/tmp/a; if false; then T=/srv/b; fi; rm -rf "$T"', None),
            ("pushd /tmp/scratch-* && rm -rf src", None),
            ('rm -rf ""', None),
            ('X=; rm -rf "$X"', None),
            ('DIRS=(a b); rm -rf "$DIRS"', None),
            ("cd '>/dev/null'; rm -rf src", ["/work/repo/>/dev/null/src"]),
            ("HOME=/tmp/h cd; rm -rf src", None),
            ('X=/tmp/a; X[0]=/tmp/b; rm -rf "$X"', None),
            ('X=/tmp/a; declare -n R=X; R=/tmp/b; rm -rf "$X"', None),
            (': "${X:=/tmp/b}"; rm -rf "$X/sub"', None),
            ("rm -rf build/..", None),
            ("rm -rf src/.", None),
            ("rm -rf dist (src)", None),
            ('rm -rf "~/proj"', None),
            ("rm -rf '$HOME/proj'", None),
            ("rm -rf src >| out", None),
            ("X='*'; rm -rf \"$X\"", None),
            ('X=/srv/data; let X=0; rm -rf "$X/cache"', None),
            ("cd /tmp/s && rm -rf src && cd /tmp/t; rm -rf x", None),
            ("git pull && cd /tmp/s; rm -rf /tmp/abs", ["/tmp/abs"]),
            ("(rm -rf src", None),
            ('T=/tmp/mine >/dev/null; rm -rf "$T/w"', ["/tmp/mine/w"]),
            ('T=/tmp/a; unset T; rm -rf "/tmp/b/$T"', ["/tmp/b/$T"]),
            ("cat > notes.md <<'EOF'\nrm -rf old\nEOF", None),
            ('D=/srv/data; rm -rf "$D"/build', ["/srv/data/build"]),
            ("rm -rf ./", None),
            ('rm -rf "./"', None),
            ('echo x"; cd /srv; echo y"; rm -rf q', ["/work/repo/q"]),
            ("C=cd; $C /srv; rm -rf q", None),
            ("rm '-rf' src", ["/work/repo/src"]),
            ('rm -rf "/srv/a >/dev/null b"', ["/srv/a >/dev/null b"]),
            ("__SUBST=/srv/archive; rm -rf $(mktemp -d)", None),
            ("pushd /srv; rm -rf ~1/x", None),
            ("cdpath=(/srv); cd data; rm -rf x", None),
            ("rm -rf =ls", None),
            ("; rm -rf q", None),
            ('echo "$(rm -rf /srv/project)"; rm -rf node_modules', None),
            ('D="/srv/my project"; rm -rf "$D"', ["/srv/my project"]),
            ('D="/srv/my project"; rm -rf $D', None),
            ("F=-rf; rm $F /srv/data", None),
            ("mkdir -p /srv/x; rm -rf $_", ["/work/repo/$_"]),
            ("test -e /srv/x && rm -rf /srv/y", None),
            ("git -C wt diff --quiet || (rm -rf wt)", None),
            ("rm -rf su[^x]", None),
            ("rm marker.lock && rm -rf /srv/proj", None),
            ("read -r X && rm -rf build", None),
            ("_=foo; rm -rf $_", None),
            ("D='/srv/a\nb'; rm -rf $D", None),
            ('OPTARG=/srv/keep; getopts a: o -a /srv/x; rm -rf "$OPTARG"', ["/work/repo/$OPTARG"]),
            ("set -o pipefail; test -d x | cat && rm -rf /srv/y", None),
            ("mapfile -C 'cd /srv' -c 1 x < f; rm -rf y", None),
            ('N=T; T=/srv/keep; read "$N" < f; rm -rf "$T"', None),
            ("printf '%s' x > f; rm -rf /srv/y", ["/srv/y"]),
            ("T=/srv/keep; printf 'abc%n' T; rm -rf \"$T\"", ["/work/repo/$T"]),
            ("F=-v; T=/srv/keep; printf \"$F\" T '%s' /srv/d; rm -rf \"$T\"", None),
        ):
            with self.subTest(cmd=cmd), mock.patch("os.path.isdir", return_value=True):
                self.assertEqual(mod.extract_targets(cmd, "/work/repo"), want)
        # a cd that fails leaves the shell where it was
        self.assertIsNone(mod.extract_targets("cd /nonexistent-sweep; cd ..; rm -rf archive", "/work/repo"))
        # commands that may delete on their own are followed but never become targets
        for cmd in ("git clean -fdx; rm -rf a", "find . -name x -delete; rm -rf a",
                    "git worktree remove wt; rm -rf a"):
            self.assertEqual(mod.extract_targets(cmd, "/work/repo"), ["/work/repo/a"])
        self.assertIsNone(mod.extract_targets("bash -c 'echo'; rm -rf a", "/work/repo"))

    def test_extract_targets_matches_a_real_shell(self):
        # The shell is the oracle: rm is a function that prints its resolved
        # operands, so nothing is deleted. The sweep must agree or refuse.
        mod = self._load_sweep_module()
        base = os.path.realpath(self.sbx.dir)
        for d in ("scratch/src", "repo", "abs", "sub"):
            os.makedirs(os.path.join(base, d))
        fake_rm = 'rm() { for a; do case $a in -*) ;; /*) echo "RM:$a" ;; *) echo "RM:$PWD/$a" ;; esac; done; }\n'
        shells = [["bash", "--norc", "--noprofile", "-c"]] + ([["zsh", "-f", "-c"]] if shutil.which("zsh") else [])
        for cmd in (
            "(cd scratch && rm -rf src && ls >/dev/null)",
            "pushd scratch >/dev/null && rm -rf src && popd >/dev/null",
            "cd scratch || rm -rf src",
            "cd missing && rm -rf src",
            "cd missing; rm -rf %s/abs" % base,
            "cd missing; rm -rf rel",
            "set -uo pipefail; cd scratch; rm -rf src",
            "set -e; false; rm -rf x",
            "test -d nope &&\ncd scratch; rm -rf src",
            "cd scratch; cd missing; rm -rf \"$OLDPWD/x\"",
            "echo \"$(echo \"'\")\" \\\"; cd scratch; echo \\\"; rm -rf x",
            "mv sub sub.old; cd sub; rm -rf build",
            'D=scratch; cd "$D" && rm -rf src',
            "echo hi | grep h >/dev/null; rm -rf build",
            "ls scratch | head -1 > out.txt\nrm -rf a",
            "git --version >/dev/null && rm -rf dist",
            "test -d nope && rm -rf dist",
            "grep -q x /dev/null || rm -rf y",
            "echo x | cd scratch; rm -rf src",
            "printf 'a\\n' > f.txt; rm -rf z",
            'echo "a\\|b" >/dev/null; rm -rf q',
            "echo x\\; cd scratch; rm -rf w",
            "ls > out.txt 2>&1; rm -rf k",
        ):
            got = mod.extract_targets(cmd, base)
            for sh in shells:
                with self.subTest(cmd=cmd, shell=sh[0]):
                    out = subprocess.run(sh + [fake_rm + cmd], cwd=base, capture_output=True, text=True,
                                         env={"PATH": os.environ["PATH"], "HOME": self.sbx.home}).stdout
                    real = [os.path.normpath(x[3:]) for x in out.splitlines() if x.startswith("RM:")]
                    if got is not None:
                        self.assertEqual(got, real)
        self.assertTrue(os.path.isdir(os.path.join(base, "scratch", "src")))

    # -- --count is what --run can fully process, not queue length ---

    def _case_entries(self):
        """(entry, why --run can't fully process it or None) per triage outcome."""
        d = self.sbx.dir
        os.makedirs(os.path.join(d, "real"))
        os.makedirs(os.path.join(d, "mixed"))
        rows = [
            ("rm -rf %s/real" % d, None),
            ("rm -rf %s/already-gone" % d, None),
            ("WT=%s/gone2; rm -rf $WT" % d, None),
            ("rm -rf $SWEEP_UNSET", "unresolved shell variable"),
            ("rm -rf %s/mixed $SWEEP_UNSET/x $SWEEP_UNSET/y" % d, "unresolved shell variable"),
            ("F=$(mktemp -d); rm -rf %s/gone3 $F" % d, "unresolved shell variable"),
            ("rm -rf /", "refused: catastrophic path"),
            ("echo nothing to delete", "no delete targets parsed"),
            ("cd /a | cat; rm -rf src", "shell construct --run does not follow"),
            (None, "malformed entry"),
        ]
        return [({"ts": i, "cwd": d, "cmd": c, "reason": "x"}, why) for i, (c, why) in enumerate(rows)]

    def _stats(self):
        rc, out, err = self._sweep("--stats-json")
        self.assertEqual(rc, 0, err)
        return json.loads(out)

    def test_counts_split_actionable_from_review_required(self):
        for entry, _ in self._case_entries():
            self._seed(entry)
        before = self._queue()
        self.assertEqual(self._stats(), {
            "total": 10, "actionable": 3, "review_required": 7,
            "reasons": {
                "unresolved shell variable": 3,  # entries, not targets
                "refused: catastrophic path": 1,
                "no delete targets parsed": 1,
                "shell construct --run does not follow": 1,
                "malformed entry": 1,
            },
        })
        rc, out, _ = self._sweep("--count")
        self.assertEqual((rc, out), (0, "3\n"))
        self.assertEqual(self._queue(), before, "counting must never retire or rewrite an entry")
        self.assertTrue(os.path.isdir(os.path.join(self.sbx.dir, "real")))

    def test_run_all_clears_exactly_the_actionable_entries(self):
        """The count and --run must agree: same parser, same refusals."""
        cases = self._case_entries()
        for entry, _ in cases:
            self._seed(entry)
        rc, _, err = self._sweep("--run-all")
        self.assertEqual(rc, 0, err)
        self.assertEqual(self._queue(), [e for e, why in cases if why])
        rc, out, _ = self._sweep("--count")
        self.assertEqual(out.strip(), "0")
        self.assertEqual(self._stats()["review_required"], 7)

    def test_zero_actionable_is_not_reported_as_empty(self):
        self._seed({"ts": 1, "cwd": self.sbx.dir, "cmd": "rm -rf $SWEEP_UNSET", "reason": "x"})
        rc, out, _ = self._sweep("--count")
        self.assertEqual(out.strip(), "0")
        rc, out, _ = self._sweep()
        self.assertIn("0 actionable, 1 to review", out)
        self.assertNotIn("No cleanups pending", out)
        # Residue leaves only through an explicit --remove.
        self._sweep("--remove", "0")
        self.assertEqual(self._queue(), [])

    def test_mixed_entry_shows_its_runnable_targets(self):
        d = self.sbx.dir
        self._seed({"ts": 1, "cwd": d, "cmd": "rm -rf a $SWEEP_UNSET", "reason": "x"})
        row = json.loads(self._sweep("--json")[1])
        self.assertEqual(row["status"], "review_required")
        self.assertEqual(row["runnable"], [os.path.join(d, "a")])
        self.assertEqual(row["review"], [{
            "target": os.path.join(d, "$SWEEP_UNSET"), "why": "unresolved shell variable"}])
        out = self._sweep()[1]
        self.assertIn("--run would delete: %s" % os.path.join(d, "a"), out)

    def test_review_output_redacts_environment_values(self):
        pat = "_".join(("github", "pat", "11FAKEFAKE0abcdefghijklmnopqrstuvwxyz0123456789"))
        self._seed({"ts": 1, "cwd": self.sbx.dir, "reason": "x",
                    "cmd": "rm -rf a-$SWEEP_TOK b-$SWEEP_TOK-$SWEEP_UNSET"})
        os.environ["SWEEP_TOK"] = pat
        self.addCleanup(os.environ.pop, "SWEEP_TOK", None)
        for args in ((), ("--json",), ("--run", "0")):
            rc, out, err = self._sweep(*args)
            self.assertEqual(rc, 0, err)
            self.assertIn("a-***REDACTED***", out)
            self.assertNotIn(pat, out)
        self.assertEqual(len(self._queue()), 1, "a review_required entry stays queued after --run")

    @unittest.skipUnless(shutil.which("jq"), "jq not installed")
    def test_count_feeds_wrapup_ledger_row(self):
        """wrapup.md hands --count to `jq --argjson`."""
        for entry, _ in self._case_entries():
            self._seed(entry)
        with open(os.path.join(REPO_ROOT, "commands", "wrapup.md"), encoding="utf-8") as fh:
            lines = fh.read().splitlines()
        # The real ledger payload line, `"$(jq -nc --argjson n ...)" \`.
        payload = next(ln for ln in lines if 'event:"cleanup_depth"' in ln).strip().rstrip("\\")
        script = 'DEPTH=$(python3 "%s" --count); printf %%s %s' % (
            self.sbx.hook_path("cleanup-sweep.py"), payload)
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=self.sbx.env())
        self.assertEqual(
            json.loads(proc.stdout), {"skill": "wrapup", "event": "cleanup_depth", "count": 3}, proc.stderr)

    def test_count_feeds_scorecard(self):
        """scorecard.py calls int() on --count's stdout."""
        for entry, _ in self._case_entries():
            self._seed(entry)
        path = os.path.join(REPO_ROOT, "skills", "scorecard", "scorecard.py")
        spec = importlib.util.spec_from_file_location("scorecard_under_test", path)
        scorecard = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(scorecard)
        scorecard.CLEANUP_SWEEP = self.sbx.hook_path("cleanup-sweep.py")
        os.environ["HOME"] = self.sbx.home  # tearDown restores it
        self.assertEqual(scorecard.cleanup_depth(), 3)


if __name__ == "__main__":
    unittest.main()
