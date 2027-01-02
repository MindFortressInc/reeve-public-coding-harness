"""bin/worktree-reap-merged: remove merged worktrees under the configured roots.

Real git repos in a throwaway dir (the reaper's root is that dir, never a real
one); only `gh` is faked. The origin is a bare repo at
<tmp>/github.com/acme/app.git, so the script's slug parsing and its fetches both
run for real. Every refusal the reaper exists for -- uncommitted, untracked or
unpushed work, a process using the worktree -- is pinned here, and so is the
dry-run default."""
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(REPO, "bin", "worktree-reap-merged")

# Returns only the fields --json asked for, so a field the script forgets to
# request is missing here exactly as it would be from the real gh.
FAKE_GH = """#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
opt = lambda k: a[a.index(k) + 1] if k in a else None
if a[:2] != ["pr", "list"] or os.environ.get("FAKE_GH_FAIL", "-") == opt("--head"):
    sys.exit("gh: HTTP 403: API rate limit exceeded")
rows = json.load(open(os.environ["FAKE_GH_PRS"]))
if opt("--head"):
    rows = [r for r in rows if r["headRefName"] == opt("--head")]
rows = rows[:int(opt("--limit") or 30)]
print(json.dumps([{k: r[k] for k in opt("--json").split(",")} for r in rows]))
"""


# A git hook exports these; they override cwd, so the fixtures would write to the real repo.
GIT_LOCATION = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY",
                "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX", "GIT_CONFIG")


class WorktreeReapMerged(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="worktree-reap-test-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = os.path.join(self.tmp, "home")
        self.root = os.path.join(self.tmp, "clones")
        self.origin = os.path.join(self.tmp, "github.com", "acme", "app.git")
        bindir = os.path.join(self.tmp, "bin")
        os.makedirs(self.root)
        os.makedirs(bindir)
        with open(os.path.join(bindir, "gh"), "w") as f:
            f.write(FAKE_GH)
        os.chmod(os.path.join(bindir, "gh"), 0o755)
        self.prs = []
        self.env = {
            **{k: v for k, v in os.environ.items() if k not in GIT_LOCATION},
            "HOME": self.home, "PATH": bindir + os.pathsep + os.environ["PATH"],
            "FAKE_GH_PRS": os.path.join(self.tmp, "prs.json"), "WORKTREE_REAP_ROOTS": self.root,
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
        }
        self.git(self.tmp, "init", "-q", "--bare", "-b", "main", self.origin)
        self.main = os.path.join(self.root, "app")
        self.git(self.tmp, "clone", "-q", self.origin, self.main)
        self.git(self.main, "checkout", "-q", "-B", "main")
        self.write(self.main, ".gitignore", "node_modules\n.venv\n")
        self.commit(self.main, "base")
        self.git(self.main, "push", "-q", "origin", "main")
        self.git(self.main, "remote", "set-head", "origin", "main")

    # -- fixtures --

    def git(self, cwd, *args):
        r = subprocess.run(["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, f"git {args}: {r.stderr}")
        return r.stdout.strip()

    def write(self, cwd, name, text):
        path = os.path.join(cwd, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(text)

    def commit(self, cwd, msg):
        self.write(cwd, msg + ".txt", msg)
        self.git(cwd, "add", "-A")
        self.git(cwd, "commit", "-qm", msg)
        return self.git(cwd, "rev-parse", "HEAD")

    def worktree(self, branch):
        """A worktree on `branch` with its work pushed."""
        path = os.path.join(self.root, "app." + branch)
        self.git(self.main, "worktree", "add", "-q", "-b", branch, path, "origin/main")
        self.commit(path, f"{branch}-0")
        self.git(path, "push", "-q", "origin", branch)
        return path

    def pr(self, branch, state, head, number=1, hours_ago=48):
        at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - hours_ago * 3600))
        self.prs.append({"number": number, "headRefName": branch, "state": state,
                         "headRefOid": head, "mergedAt": at if state == "MERGED" else None})
        # GitHub keeps every PR's head here, branch deleted or not.
        self.git(self.origin, "update-ref", f"refs/pull/{number}/head", head)

    def index(self, path):
        return os.path.join(self.git(path, "rev-parse", "--absolute-git-dir"), "index")

    def age(self, path, hours=48):
        t = time.time() - hours * 3600
        os.utime(self.index(path), (t, t))

    def merged(self, branch="feat", number=1):
        """The common case: pushed, merged, idle. Returns the path."""
        path = self.worktree(branch)
        self.pr(branch, "MERGED", self.git(path, "rev-parse", "HEAD"), number)
        self.age(path)
        return path

    def shim(self, name, body):
        """Put a bash wrapper for `name` first on PATH; "$REAL" is the real one."""
        path = os.path.join(self.tmp, "bin", name)
        with open(path, "w") as f:
            f.write(f'#!/bin/bash\nREAL="{shutil.which(name)}"\n{body}\n')
        os.chmod(path, 0o755)

    def run_script(self, *args, **env):
        with open(self.env["FAKE_GH_PRS"], "w") as f:
            json.dump(self.prs, f)
        return subprocess.run([SCRIPT, *args], env={**self.env, **env}, capture_output=True, text=True)

    def reap(self, *args, **env):
        r = self.run_script(*args, **env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def branches(self):
        return self.git(self.main, "branch", "--format=%(refname:short)").split()

    def assertReaped(self, path, out):
        self.assertFalse(os.path.exists(path), out)

    def assertKept(self, path, out):
        self.assertTrue(os.path.exists(path), out)

    # -- what it removes --

    def test_merged_worktree_and_its_branch_are_removed_with_apply(self):
        path = self.merged()
        self.assertReaped(path, self.reap("--apply"))
        self.assertNotIn("feat", self.branches())

    def test_branch_moved_just_before_its_deletion_is_kept(self):
        path = self.merged()
        late = self.git(self.main, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "late")
        # Another process moves the branch right before the reaper deletes it.
        self.shim("git", 'case " $* " in *" update-ref -d "*|*" branch -D "*) '
                         '"$REAL" update-ref refs/heads/feat "$LATE";; esac\nexec "$REAL" "$@"')
        self.assertReaped(path, self.run_script("--apply", LATE=late).stdout)
        self.assertEqual(self.git(self.main, "rev-parse", "refs/heads/feat"), late)

    def test_squash_merged_branch_deleted_on_github_is_removed(self):
        path = self.merged()
        self.git(self.origin, "update-ref", "-d", "refs/heads/feat")  # as GitHub does after a squash merge
        self.assertReaped(path, self.reap("--apply"))

    def test_root_flag_works_without_the_env_var(self):
        path = self.merged()
        self.assertReaped(path, self.reap("--apply", "--root", self.root, WORKTREE_REAP_ROOTS=""))

    # -- what it never does --

    def test_default_is_a_dry_run_that_names_the_worktree(self):
        path = self.merged()
        out = self.reap()
        self.assertIn(f"WOULD REMOVE {path} ", out)
        self.assertKept(path, out)
        self.assertIn("feat", self.branches())

    def test_no_roots_scans_nothing_and_says_so(self):
        path = self.merged()
        r = self.run_script("--apply", WORKTREE_REAP_ROOTS="")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("nothing scanned, skipped", r.stdout)
        self.assertKept(path, r.stdout)

    def test_unknown_flag_removes_nothing(self):
        path = self.merged()
        r = self.run_script("--apply", "--dry-run")
        self.assertEqual(r.returncode, 2)
        self.assertKept(path, r.stdout)

    def test_merged_worktree_outside_the_roots_is_kept(self):
        path = os.path.join(self.tmp, "scratch")
        self.git(self.main, "worktree", "move", self.merged(), path)
        self.age(path)
        self.assertKept(path, self.reap("--apply"))

    # -- each refusal --

    def test_uncommitted_change_is_kept(self):
        path = self.merged()
        self.write(path, "feat-0.txt", "edited")
        out = self.reap("--apply")
        self.assertKept(path, out)
        self.assertIn(f"KEEP {path}: uncommitted changes\n", out)

    def test_untracked_file_is_kept(self):
        path = self.merged()
        self.write(path, "notes.md", "unsaved")
        out = self.reap("--apply")
        self.assertKept(path, out)
        self.assertIn(f"KEEP {path}: untracked files\n", out)

    def test_hidden_or_secret_local_files_are_kept(self):
        for name, setup in (("skip", lambda p: (self.write(p, "skip-0.txt", "local"),
                                                 self.git(p, "update-index", "--skip-worktree", "skip-0.txt"))),
                            ("env", lambda p: (self.write(self.tmp, "ignore-env", ".env\n"),
                                               self.write(p, ".env", "KEY=only-copy"),
                                               self.git(p, "config", "core.excludesFile",
                                                        os.path.join(self.tmp, "ignore-env"))))):
            with self.subTest(name):
                path = self.merged(branch=name, number=len(self.prs) + 1)
                setup(path)
                self.age(path)
                self.assertKept(path, self.reap("--apply"))

    def test_unpushed_commit_after_the_merge_is_kept(self):
        path = self.merged()
        self.commit(path, "after-merge")
        self.age(path)
        out = self.reap("--apply")
        self.assertKept(path, out)
        self.assertIn(f"KEEP {path}: commits beyond the merged PR\n", out)
        self.assertIn("feat", self.branches())

    def test_worktree_with_a_live_process_inside_is_kept(self):
        path = self.merged()
        p = subprocess.Popen(["sleep", "60"], cwd=path)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        out = self.reap("--apply")
        self.assertKept(path, out)
        self.assertIn(f"KEEP {path}: in use\n", out)

    def test_moved_worktree_behind_a_symlink_is_kept_while_in_use(self):
        for n, folder in enumerate((self.root, self.tmp), 1):  # moved within the roots, and out of them
            with self.subTest(folder):
                path, moved = self.merged(f"moved{n}", number=n), os.path.join(folder, f"elsewhere{n}")
                os.rename(path, moved)
                os.symlink(moved, path)
                p = subprocess.Popen(["sleep", "60"], cwd=moved)
                self.addCleanup(p.wait)
                self.addCleanup(p.kill)
                out = self.reap("--apply")
                self.assertTrue(os.path.exists(os.path.join(moved, ".git")), out)
                self.assertIn(f"moved{n}", self.branches())

    def test_incomplete_process_list_removes_nothing(self):
        path = self.merged()
        for name, body in (("failed", "exit 1"), ("missing us", "echo p1; echo n/"),
                           ("one unread", "\"$REAL\" \"$@\"; echo p1; echo 'ncwd|rtd info error: Operation not permitted'")):
            with self.subTest(name):
                self.shim("lsof", body)
                self.assertKept(path, self.run_script("--apply").stdout)

    def test_dependency_link_made_during_the_run_keeps_its_lender(self):
        a, b = self.merged("a"), self.merged("b", number=2)
        os.makedirs(os.path.join(a, "node_modules"))
        os.makedirs(os.path.join(b, ".venv"))
        # Links into both appear during the first removal; the second candidate must see its own.
        self.shim("lsof", f'[ -L "{self.main}/.venv" ] || {{ ln -s "{a}/node_modules" "{self.main}/node_modules"; '
                          f'ln -s "{b}/.venv" "{self.main}/.venv"; }}\nexec "$REAL" "$@"')
        out = self.reap("--apply")
        self.assertEqual(os.path.exists(a) + os.path.exists(b), 1, out)
        self.assertIn(": lends its dependencies\n", out)

    def test_open_or_missing_pr_is_kept(self):
        opened = self.worktree("open")
        self.pr("open", "OPEN", self.git(opened, "rev-parse", "HEAD"))
        bare = self.worktree("nopr")
        for p in (opened, bare):
            self.age(p)
        out = self.reap("--apply")
        self.assertIn(f"KEEP {opened}: open PR\n", out)
        self.assertIn(f"KEEP {bare}: not merged\n", out)

    def test_recently_active_or_locked_worktree_is_kept(self):
        fresh, locked = self.merged("fresh"), self.merged("held", number=2)
        self.age(fresh, hours=1)
        self.git(self.main, "worktree", "lock", locked)
        out = self.reap("--apply")
        self.assertIn(f"KEEP {fresh}: recently active\n", out)
        self.assertIn(f"KEEP {locked}: locked or protected\n", out)


if __name__ == "__main__":
    unittest.main()
