"""hooks/tmp-reaper.py: every guard, on tiny trees in a private dir.

Fixture tests drive reap() directly with a fake `busy` set; the live tests run
the real script, with the real lsof, against real processes holding a dir as
cwd and a file open, and assert both survive --apply. Every run is pointed at a
throwaway root with --dir (or a throwaway TMPDIR): never the real temp dir."""
import importlib.machinery
import importlib.util
import os
import plistlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "hooks", "tmp-reaper.py")
EXAMPLES = os.path.join(REPO, "launchd", "examples")
sys.dont_write_bytecode = True

_loader = importlib.machinery.SourceFileLoader("tmp_reaper", SCRIPT)
_spec = importlib.util.spec_from_loader(_loader.name, _loader)
assert _spec is not None
R = importlib.util.module_from_spec(_spec)
_loader.exec_module(R)

OLD = time.time() - 7 * 3600
NAME = "hooktest-abcd1234"


def run(*args, env=None):
    return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True,
                          env={**os.environ, **(env or {})}, timeout=600)


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp(prefix="tmp-reaper-test-")
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def make(self, name, age=OLD):
        path = os.path.join(self.root, name)
        os.makedirs(os.path.join(path, "sub"))
        with open(os.path.join(path, "sub", "f"), "wb") as fh:
            fh.write(b"x" * 5000)
        os.utime(path, (age, age))
        return path

    def exists(self, name):
        return os.path.lexists(os.path.join(self.root, name))


class GuardTests(Base):
    def test_allowlisted_old_dir_is_removed_and_bytes_counted(self):
        self.make(NAME)
        c = R.reap(self.root, apply=True, busy=set())
        self.assertFalse(self.exists(NAME))
        self.assertEqual((c["candidates"], c["removed"], c["errors"]), (1, 1, 0))
        self.assertGreaterEqual(c["freed"], 5000)

    def test_young_live_and_foreign_entries_are_kept(self):
        self.make("hooktest-young000", age=time.time() - 5 * 3600)
        self.make("hooktest-held0000")
        c = R.reap(self.root, apply=True, busy={"hooktest-held0000"})
        self.assertTrue(self.exists("hooktest-young000"))
        self.assertTrue(self.exists("hooktest-held0000"))
        self.assertEqual((c["young"], c["live"], c["removed"]), (1, 1, 0))
        self.make(NAME)
        c = R.reap(self.root, apply=True, busy=set(), uid=os.getuid() + 1)
        self.assertTrue(self.exists(NAME))
        self.assertEqual(c["not-owned"], 3)

    def test_symlinks_are_never_followed(self):
        target = tempfile.mkdtemp(prefix="tmp-reaper-target-")
        self.addCleanup(shutil.rmtree, target, ignore_errors=True)
        open(os.path.join(target, "keep"), "w").close()
        link = os.path.join(self.root, "hooktest-link0000")
        os.symlink(target, link)
        os.utime(link, (OLD, OLD), follow_symlinks=False)
        path = self.make(NAME)
        os.symlink(target, os.path.join(path, "sub", "escape"))
        os.utime(path, (OLD, OLD))
        c = R.reap(self.root, apply=True, busy=set())
        self.assertTrue(os.path.islink(link))
        self.assertFalse(self.exists(NAME))
        self.assertTrue(os.path.exists(os.path.join(target, "keep")))
        self.assertEqual((c["symlink"], c["removed"]), (1, 1))

    def test_apply_without_a_live_snapshot_is_refused(self):
        self.make(NAME)
        with self.assertRaises(ValueError):
            R.reap(self.root, apply=True, busy=None)
        self.assertTrue(self.exists(NAME))

    def test_allowlist_is_prefix_plus_exact_mkdtemp_suffix(self):
        keep = ["tmpabcd1234",              # default prefix: every Python program
                "hooktest-abcd12345",       # suffix too long
                "hooktest-abc123",          # too short
                "hooktest-ab-d1234",        # dash in suffix
                "mergeguard-zz-abcd1234",   # unlisted sub-prefix
                "xhooktest-abcd1234",       # prefix not anchored
                NAME + "\n"]                # fullmatch, not `$`
        gone = [NAME, "mergeguard-mp-a_c9e1z0"]
        for n in keep[:-1] + gone:
            self.make(n)
        c = R.reap(self.root, apply=True, busy=set())
        for n in keep[:-1]:
            self.assertTrue(self.exists(n), n)
        for n in gone:
            self.assertFalse(self.exists(n), n)
        self.assertEqual(c["other"], len(keep) - 1)
        self.assertIsNone(R.NAME_RE.fullmatch(keep[-1]))

    def test_every_allowlisted_prefix_is_still_a_literal_in_a_test(self):
        """A prefix may only be reaped while a test in this repo creates it."""
        files = subprocess.run(["git", "-C", REPO, "ls-files", "tests", "*/tests/*"],
                               capture_output=True, text=True, check=True).stdout.split()
        corpus = ""
        for f in files:
            if f.endswith(".py") and f != "tests/test_tmp_reaper.py":
                with open(os.path.join(REPO, f), encoding="utf-8") as fh:
                    corpus += fh.read()
        missing = [p for p in R.TEST_PREFIXES if f'"{p}"' not in corpus and f"'{p}'" not in corpus]
        self.assertEqual(missing, [])


class CliTests(Base):
    """The real script, with the real lsof and ps (or stand-ins for broken ones)."""

    def test_cwd_and_open_file_holders_survive_apply(self):
        cwd_dir = self.make("hooktest-cwdcwd00")
        open_dir = self.make("hooktest-openfil0")
        self.make("hooktest-idleidl0")
        p = subprocess.Popen(["/bin/sleep", "60"], cwd=os.path.join(cwd_dir, "sub"))
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        fh = open(os.path.join(open_dir, "sub", "f"), "rb")  # this process holds it
        self.addCleanup(fh.close)
        for d in (cwd_dir, open_dir):
            os.utime(d, (OLD, OLD))
        r = run("--apply", "--dir", self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(self.exists("hooktest-cwdcwd00"))
        self.assertTrue(self.exists("hooktest-openfil0"))
        self.assertFalse(self.exists("hooktest-idleidl0"))
        self.assertIn("live=2", r.stdout)
        self.assertIn("removed=1", r.stdout)

    def test_default_is_a_dry_run_with_one_summary_line(self):
        self.make(NAME)
        self.make("tmpabcd1234")
        r = run("--dir", self.root)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = r.stdout.strip().splitlines()
        self.assertEqual(len(lines), 1, r.stdout)
        for key in ("mode=dry-run", "scanned=2", "candidates=1", "removed=0", "freed=0B"):
            self.assertIn(key, lines[0])
        self.assertTrue(self.exists(NAME))

    def test_apply_refuses_without_lsof_or_with_a_low_age_floor(self):
        self.make(NAME, age=time.time() - 7 * 3600)
        fake = os.path.join(self.root, "fake-lsof")  # killed mid-listing
        with open(fake, "w") as fh:
            fh.write("#!/bin/sh\necho p1\necho n/usr/lib/dyld\nkill -9 $$\n")
        unread = os.path.join(self.root, "unread-lsof")  # exit 0, but one process unread
        with open(unread, "w") as fh:
            fh.write("#!/bin/sh\necho p$PPID\necho n/usr/lib/dyld\necho p1\necho 'ncwd|rtd info error: Operation not permitted'\n")
        for f in (fake, unread):
            os.chmod(f, 0o755)
        for args, env, rc in ((["--apply"], {"TMP_REAPER_LSOF": "/nonexistent/lsof"}, 3),
                              (["--apply"], {"TMP_REAPER_LSOF": fake}, 3),
                              (["--apply"], {"TMP_REAPER_LSOF": unread}, 3),
                              (["--apply", "--min-age-hours", "0"], {}, 2),
                              (["--apply", "--min-age-hours", "nan"], {}, 2)):
            with self.subTest(args=args, env=env):
                r = run(*args, "--dir", self.root, env=env)
                self.assertEqual(r.returncode, rc, r.stdout + r.stderr)
                self.assertTrue(self.exists(NAME))


@unittest.skipUnless(sys.platform == "darwin", "Chrome code-sign clones are macOS-only")
class CodeSignCloneTests(Base):
    """Chrome's stranded code_sign_clone copies under <T>/../X/."""

    def setUp(self):
        super().setUp()
        self.t = os.path.join(self.root, "T")
        self.x = os.path.join(self.root, "X")
        self.croot = os.path.join(self.x, "com.google.Chrome.code_sign_clone")
        os.makedirs(self.t)
        os.makedirs(self.croot)

    def clone(self, name, age=OLD):
        path = os.path.join(self.croot, name)
        os.makedirs(os.path.join(path, "Google Chrome.app"))
        os.utime(path, (age, age))
        return path

    def there(self, name):
        return os.path.lexists(os.path.join(self.croot, name))

    def fake_ps(self, starts):
        """A ps listing the reaper plus a Chrome browser started at each of `starts`."""
        fmt = lambda t: time.strftime("%a %b %e %H:%M:%S %Y", time.gmtime(t))  # noqa: E731
        rows = [f"$PPID 1 {fmt(OLD)} python3"] + [f"4242 1 {fmt(t)} Google Chrome" for t in starts]
        path = os.path.join(self.root, "fake-ps")
        with open(path, "w") as fh:
            fh.write("#!/bin/sh\n" + "".join(f'echo "{r}"\n' for r in rows))
        os.chmod(path, 0o755)
        return path

    def test_only_stale_unowned_clones_are_removed(self):
        self.clone("code_sign_clone.young1", age=time.time() - 60)
        self.clone("code_sign_clone.owned1")
        self.clone("code_sign_clone.orphan")
        self.clone("code_sign_clone.abcdefg")  # not mktemp's 6 chars
        os.utime(os.path.join(self.croot, "code_sign_clone.orphan"), (OLD - 3600,) * 2)
        born = os.stat(os.path.join(self.croot, "code_sign_clone.owned1")).st_birthtime
        r = run("--apply", env={"TMPDIR": self.t + "/", "TMP_REAPER_PS": self.fake_ps([born - 4])})
        self.assertEqual(r.returncode, 0, r.stderr)
        for kept in ("young1", "owned1", "abcdefg"):
            self.assertTrue(self.there("code_sign_clone." + kept), kept)
        self.assertFalse(self.there("code_sign_clone.orphan"))
        lines = r.stdout.strip().splitlines()
        self.assertEqual(len(lines), 2, r.stdout)
        self.assertIn("removed=1", lines[1])

    def test_apply_refuses_clone_roots_when_ps_is_unavailable(self):
        self.clone("code_sign_clone.idle01")
        r = run("--apply", "--dir", self.t, "--clone-dir", self.croot,
                env={"TMP_REAPER_PS": "/nonexistent/ps"})
        self.assertEqual(r.returncode, 3)
        self.assertIn("ps snapshot unavailable", r.stderr)
        self.assertTrue(self.there("code_sign_clone.idle01"))

    def test_explicit_dir_skips_clone_roots_unless_named(self):
        self.clone("code_sign_clone.idle01")
        r = run("--apply", "--dir", self.t)
        self.assertEqual(len(r.stdout.strip().splitlines()), 1, r.stdout)
        self.assertTrue(self.there("code_sign_clone.idle01"))


class ExamplePlistTest(unittest.TestCase):
    def test_both_reaper_examples_are_dry_runs_with_portable_paths(self):
        for label, script in (("com.you.claude-tmp-reaper", "$HOME/.claude/hooks/tmp-reaper.py"),
                              ("com.you.worktree-reap-merged", "$HOME/.claude/bin/worktree-reap-merged")):
            with self.subTest(label=label):
                with open(os.path.join(EXAMPLES, label + ".plist"), "rb") as fh:
                    p = plistlib.load(fh)
                self.assertEqual(p["Label"], label)
                cmd = " ".join(p["ProgramArguments"])
                self.assertIn(script, cmd)
                self.assertNotIn("--apply", cmd)
        self.assertEqual(p["EnvironmentVariables"]["WORKTREE_REAP_ROOTS"], "")


if __name__ == "__main__":
    unittest.main()
