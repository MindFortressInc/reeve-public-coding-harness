#!/usr/bin/env python3
"""Tests for skills/execute/stack_split.py: /execute's stacked-PR split and restack.

Everything but the missing-helper test needs hooks/review-size.sh; without it they skip.
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import REAL_HOOKS, REPO_ROOT, _GIT_ENV  # noqa: E402

SCRIPT = os.path.join(REPO_ROOT, "skills", "execute", "stack_split.py")
REVIEW_SIZE = os.path.join(REAL_HOOKS, "review-size.sh")
EXECUTE_MD = os.path.join(REPO_ROOT, "skills", "execute", "SKILL.md")
SPLIT_MD = os.path.join(REPO_ROOT, "skills", "execute", "stacked-split.md")
ORCHESTRATE_MD = os.path.join(REPO_ROOT, "skills", "orchestrate", "SKILL.md")
ENV = {**os.environ, **_GIT_ENV}
needs_review_size = unittest.skipUnless(os.path.isfile(REVIEW_SIZE),
                                        "hooks/review-size.sh is not installed (it ships with the PRlaunch port)")


def read(path):
    with open(path) as fh:
        return fh.read()


def git(d, *args):
    return subprocess.run(["git", "-C", d, *args], check=True, env=ENV, capture_output=True,
                          text=True).stdout.strip()


def write(d, path, n, tag="x"):
    full = os.path.join(d, path)
    os.makedirs(os.path.dirname(full) or d, exist_ok=True)
    with open(full, "w") as fh:
        fh.write("".join(f"{tag} {i}\n" for i in range(n)))


class Repo:
    """origin (bare) + a clone with `main` pushed and a feature branch checked out."""

    def __init__(self, tc):
        self.tmp = tempfile.mkdtemp(prefix="stack-split-")
        tc.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.origin = os.path.join(self.tmp, "origin.git")
        self.d = os.path.join(self.tmp, "clone")
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", self.origin], check=True, env=ENV)
        subprocess.run(["git", "clone", "-q", self.origin, self.d], check=True, env=ENV,
                       capture_output=True)
        git(self.d, "checkout", "-q", "-b", "main")
        write(self.d, "README.md", 3)
        git(self.d, "add", "-A")
        git(self.d, "commit", "-q", "-m", "base")
        git(self.d, "push", "-q", "origin", "main")
        git(self.d, "remote", "set-head", "origin", "main")
        git(self.d, "checkout", "-q", "-b", "feature", "--track", "origin/main")

    def commit(self, files, msg="change", tag="x"):
        for path, n in files.items():
            write(self.d, path, n, tag)
        git(self.d, "add", "-A")
        git(self.d, "commit", "-q", "-m", msg)
        return git(self.d, "rev-parse", "HEAD")

    def run(self, *args):
        p = subprocess.run([sys.executable, "-I", SCRIPT, *args], cwd=self.d, env=ENV,
                           capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def plan(self, *args):
        rc, out, err = self.run("plan", *args)
        assert rc == 0, err
        return json.loads(out)

    def size_files(self, target):
        """The paths review-size.sh reports for <target>...HEAD: what deep-review sees."""
        p = subprocess.run(["bash", REVIEW_SIZE, target, "--json"], cwd=self.d, env=ENV,
                           capture_output=True, text=True)
        assert p.returncode == 0, p.stderr
        return sorted(f["path"] for f in json.loads(p.stdout)["files"])


def files_of(plan):
    return [sorted(c["files"]) for c in plan["children"]]


class MissingHelperTests(unittest.TestCase):
    def test_plan_names_the_missing_review_size_helper(self):
        tmp = tempfile.mkdtemp(prefix="stack-split-nohelper-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        os.makedirs(os.path.join(tmp, "skills", "execute"))
        script = shutil.copy(SCRIPT, os.path.join(tmp, "skills", "execute"))  # no hooks/ beside this copy
        p = subprocess.run([sys.executable, "-I", script, "plan", "main"], cwd=tmp, env=ENV,
                           capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (1, ""))
        self.assertIn("hooks/review-size.sh is missing", p.stderr)
        self.assertNotIn("Traceback", p.stderr)


@needs_review_size
class PlanTests(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self)

    def test_at_or_under_the_threshold_ships_whole(self):
        self.r.commit({"api/services/a.py": 1500, "api/routers/a.py": 500})
        p = self.r.plan("main")
        self.assertEqual((p["verdict"], p["filtered"], p["threshold"], p["children"]),
                         ("ship", 2000, 2000, []))

    def test_excluded_lines_never_push_a_unit_over(self):
        self.r.commit({"api/services/a.py": 1200, "web/pnpm-lock.yaml": 9000})
        p = self.r.plan("main")
        self.assertEqual((p["verdict"], p["filtered"], p["raw"]), ("ship", 1200, 10200))

    def test_over_the_threshold_splits_along_model_service_router_ui(self):
        self.r.commit({
            "web/components/Panel.tsx": 900,
            "api/routers/widgets.py": 900,
            "api/services/widgets.py": 900,
            "api/models/widget.py": 300,
            "alembic/versions/0042_widgets.py": 200,
        })
        p = self.r.plan("main")
        self.assertEqual(p["verdict"], "split")
        self.assertEqual([c["seams"] for c in p["children"]],
                         [["model", "service"], ["router", "ui"]])
        self.assertEqual(files_of(p), [
            ["alembic/versions/0042_widgets.py", "api/models/widget.py", "api/services/widgets.py"],
            ["api/routers/widgets.py", "web/components/Panel.tsx"],
        ])
        self.assertEqual([c["lines"] for c in p["children"]], [1400, 1800])
        self.assertEqual([c["n"] for c in p["children"]], [1, 2])

    def test_tests_ride_with_the_code_they_test(self):
        self.r.commit({
            "api/services/billing.py": 1500, "tests/test_billing.py": 200,
            "api/routers/billing_api.py": 1500, "tests/routers/test_misc.py": 100,
            "web/components/Bill.tsx": 300, "web/components/Bill.test.tsx": 50,
            "api/services/w.py": 100, "api/routers/w.py": 100, "tests/test_w.py": 10,
        })
        p = self.r.plan("main")
        by_file = {f: c["n"] for c in p["children"] for f in c["files"]}
        self.assertEqual(by_file["tests/test_billing.py"], by_file["api/services/billing.py"])
        self.assertEqual(by_file["tests/routers/test_misc.py"], by_file["api/routers/billing_api.py"])
        self.assertEqual(by_file["web/components/Bill.test.tsx"], by_file["web/components/Bill.tsx"])
        self.assertEqual(by_file["tests/test_w.py"], by_file["api/routers/w.py"])  # the highest matching seam
        self.assertNotEqual(by_file["api/services/w.py"], by_file["api/routers/w.py"])

    def test_unclassified_files_go_on_top_of_the_stack(self):
        self.r.commit({"api/services/a.py": 1900, "api/routers/a.py": 1900, "docs/a.md": 50})
        p = self.r.plan("main")
        self.assertIn("docs/a.md", p["children"][-1]["files"])
        self.assertEqual(p["children"][-1]["seams"], ["router", "other"])

    def test_a_seam_over_the_threshold_is_packed_by_directory(self):
        self.r.commit({"api/services/a/x.py": 1500, "api/services/a/y.py": 400,
                       "api/services/b/z.py": 1500})
        p = self.r.plan("main")
        self.assertEqual(p["verdict"], "split")
        self.assertEqual(files_of(p), [["api/services/a/x.py", "api/services/a/y.py"],
                                       ["api/services/b/z.py"]])

    def test_a_file_replaced_by_a_directory_stays_in_one_child(self):
        git(self.r.d, "checkout", "-q", "main")
        self.r.commit({"db": 300}, tag="old")
        git(self.r.d, "push", "-q", "origin", "main")
        git(self.r.d, "checkout", "-q", "feature")
        git(self.r.d, "merge", "-q", "--ff-only", "origin/main")
        git(self.r.d, "rm", "-q", "db")
        self.r.commit({"db/schema.sql": 1500, "web/components/A.tsx": 1000})
        p = self.r.plan("main")
        self.assertEqual(files_of(p), [["db", "db/schema.sql"], ["web/components/A.tsx"]])

    def test_one_file_over_the_threshold_is_unsplittable(self):
        self.r.commit({"api/services/huge.py": 2600, "web/pnpm-lock.yaml": 100})  # a 0-line file opens no child
        p = self.r.plan("main")
        self.assertEqual(p["verdict"], "unsplittable")
        self.assertEqual([c["over"] for c in p["children"]], [True])

    def test_a_packed_seam_keeps_a_test_with_its_source(self):
        self.r.commit({"web/components/A.tsx": 1900, "web/components/Bill.test.tsx": 50,
                       "web/components/Bill.tsx": 300})
        self.assertEqual(files_of(self.r.plan("main")), [["web/components/A.tsx"],
                                                         ["web/components/Bill.test.tsx", "web/components/Bill.tsx"]])

    def test_diff_cmd_reads_next_js_paths_literally(self):
        """`[id]` is a glob that also matches app/i/; `(group)` breaks an unquoted shell line."""
        self.r.commit({"web/app/(shop)/[id]/page.tsx": 1500, "web/app/(shop)/i/page.tsx": 1})
        p = self.r.plan("main", "--threshold", "1500")
        child = p["children"][0]
        self.assertEqual(child["files"], ["web/app/(shop)/[id]/page.tsx"])
        git(self.r.d, "config", "diff.noprefix", "true")  # the patch must not depend on user diff config
        out = subprocess.run(["bash", "-c", child["diff_cmd"] + " | git apply --numstat"], cwd=self.r.d, env=ENV,
                             capture_output=True, text=True, check=True).stdout
        self.assertEqual(sorted(x.split("\t")[2] for x in out.splitlines()), sorted(child["files"]))

    def test_a_rename_carries_its_old_path_in_the_pathspec(self):
        self.r.commit({"api/services/old.py": 40})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "mv", "api/services/old.py", "api/services/new.py")
        with open(os.path.join(self.r.d, "api/services/new.py"), "a") as fh:
            fh.write("extra\n")
        git(self.r.d, "add", "-A")
        git(self.r.d, "commit", "-q", "-m", "mv")
        self.r.commit({"api/routers/r.py": 2100})
        p = self.r.plan("main")
        child = next(c for c in p["children"] if "api/services/new.py" in c["files"])
        self.assertIn("api/services/old.py", child["pathspec"])

    def test_unresolvable_target_fails_loudly(self):
        rc, out, err = self.r.run("plan", "no-such-branch")
        self.assertEqual((rc, out), (1, ""))
        self.assertIn("stack_split", err)

    def test_usage_error(self):
        self.assertEqual(self.r.run("bogus")[0], 2)
        self.assertEqual(self.r.run("plan", "--threshold", "x")[0], 2)
        self.assertEqual(self.r.run("restack")[0], 2)


def squash_merge(r, branch, msg="squash parent"):
    """Land <branch> on origin/main as ONE commit, like GitHub's squash merge, and delete it."""
    git(r.d, "fetch", "-q", "origin")
    wt = os.path.join(r.tmp, "merger")
    git(r.d, "worktree", "add", "-q", "--detach", wt, "origin/main")
    git(wt, "merge", "-q", "--squash", f"origin/{branch}")
    git(wt, "commit", "-q", "-m", msg)
    git(wt, "push", "-q", "origin", "HEAD:main")
    git(r.d, "worktree", "remove", "--force", wt)
    git(r.d, "push", "-q", "origin", "--delete", branch)
    git(r.d, "fetch", "-q", "--prune", "origin")


@needs_review_size
class RestackTests(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self)
        git(self.r.d, "checkout", "-q", "-b", "parent", "origin/main")
        self.parent_tip = self.r.commit({"api/models/w.py": 30}, "parent")
        git(self.r.d, "push", "-q", "-u", "origin", "parent")
        git(self.r.d, "checkout", "-q", "-b", "child", "parent")
        self.r.commit({"api/services/w.py": 20}, "child")
        git(self.r.d, "push", "-q", "-u", "origin", "child")

    def restack(self, *extra):
        rc, out, err = self.r.run("restack", "--old-parent", self.parent_tip, "--onto", "origin/main",
                                  *extra)
        return rc, (json.loads(out) if out.strip() else None), err

    def test_refuses_a_dirty_tree_and_never_aborts_a_rebase_in_progress(self):
        squash_merge(self.r, "parent")
        with open(os.path.join(self.r.d, "api/services/w.py"), "a") as fh:
            fh.write("wip\n")
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"], res["detail"]), (1, "busy", "uncommitted changes"))
        with open(os.path.join(self.r.d, "api/services/w.py")) as fh:
            self.assertTrue(fh.read().endswith("wip\n"))
        git(self.r.d, "checkout", "--", "api/services/w.py")
        env = {**ENV, "GIT_SEQUENCE_EDITOR": "sed -i.bak s/^pick/edit/"}
        subprocess.run(["git", "-C", self.r.d, "rebase", "-q", "-i", "HEAD~1"], env=env, check=True,
                       capture_output=True)
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"], res["detail"]), (1, "busy", "rebase-merge in progress"))
        self.assertTrue(os.path.isdir(os.path.join(self.r.d, ".git", "rebase-merge")))

    def test_refuses_commits_on_the_remote_branch_and_a_rerun_is_a_no_op(self):
        squash_merge(self.r, "parent")
        wt = os.path.join(self.r.tmp, "teammate")
        git(self.r.d, "worktree", "add", "-q", "--detach", wt, "origin/child")
        write(wt, "api/services/fix.py", 2)
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "babysit fix")
        git(wt, "push", "-q", "origin", "HEAD:child")
        git(self.r.d, "fetch", "-q", "origin")
        head = git(self.r.d, "rev-parse", "HEAD")
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"]), (1, "remote_ahead"))
        self.assertEqual(git(self.r.d, "rev-parse", "HEAD"), head)
        git(self.r.d, "merge", "-q", "--ff-only", "origin/child")
        rc, res, err = self.restack()
        self.assertEqual((rc, res["status"], res["remote_head"]), (0, "restacked", git(self.r.d, "rev-parse", "origin/child")))
        new = res["new_head"]
        rc, res, err = self.restack()  # before the push: the remote's old commits have copies in HEAD
        self.assertEqual((rc, res["status"], res["new_head"]), (0, "already_restacked", new), err)

    def test_a_remote_merge_with_an_edit_of_its_own_refuses_and_a_plain_one_restacks(self):
        """GitHub's Update branch on the child: the lease push would erase an edit made inside the merge."""
        squash_merge(self.r, "parent")
        wt = os.path.join(self.r.tmp, "teammate")
        git(self.r.d, "worktree", "add", "-q", "--detach", wt, "origin/child")
        git(wt, "merge", "-q", "--no-ff", "--no-commit", "origin/main")
        git(wt, "commit", "-q", "-m", "update branch")
        plain = git(wt, "rev-parse", "HEAD")
        write(wt, "api/services/by_hand.py", 2)
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "--amend", "-m", "update branch, plus an edit")
        git(wt, "push", "-q", "origin", "HEAD:child")
        git(self.r.d, "fetch", "-q", "origin")
        head = git(self.r.d, "rev-parse", "HEAD")
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"]), (1, "remote_ahead"))
        self.assertEqual(git(self.r.d, "rev-parse", "HEAD"), head)
        git(wt, "push", "-q", "--force", "origin", f"{plain}:child")
        git(self.r.d, "fetch", "-q", "origin")
        rc, res, err = self.restack()
        self.assertEqual((rc, res["status"]), (0, "restacked"), err)

    def test_never_overwrites_an_ignored_file_a_replayed_commit_adds(self):
        """A child that committed .env and then deleted it: the replay would write, then delete, the local one."""
        git(self.r.d, "checkout", "-q", "child")
        self.r.commit({".env": 1}, "oops")
        git(self.r.d, "rm", "-q", ".env")
        git(self.r.d, "commit", "-q", "-m", "drop .env")
        git(self.r.d, "push", "-q", "origin", "child")
        with open(os.path.join(self.r.d, ".gitignore"), "w") as fh:
            fh.write(".env\n")
        git(self.r.d, "add", ".gitignore")
        git(self.r.d, "commit", "-q", "-m", "ignore .env")
        git(self.r.d, "push", "-q", "origin", "child")
        write(self.r.d, ".env", 1, "SECRET")
        squash_merge(self.r, "parent")
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"]), (1, "busy"))
        self.assertIn(".env", res["detail"])
        with open(os.path.join(self.r.d, ".env")) as fh:
            self.assertEqual(fh.read(), "SECRET 0\n")

    def test_never_replaces_an_ignored_directory_with_a_replayed_file(self):
        git(self.r.d, "checkout", "-q", "child")
        self.r.commit({"cache": 1}, "oops")
        git(self.r.d, "rm", "-q", "cache")
        git(self.r.d, "commit", "-q", "-m", "drop cache")
        with open(os.path.join(self.r.d, ".gitignore"), "w") as fh:
            fh.write("cache/\n")
        git(self.r.d, "add", ".gitignore")
        git(self.r.d, "commit", "-q", "-m", "ignore cache")
        git(self.r.d, "push", "-q", "origin", "child")
        write(self.r.d, "cache/.env", 1, "SECRET")
        squash_merge(self.r, "parent")
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"]), (1, "busy"))
        self.assertIn("cache", res["detail"])
        with open(os.path.join(self.r.d, "cache/.env")) as fh:
            self.assertEqual(fh.read(), "SECRET 0\n")

    def test_restacks_onto_a_file_that_replaced_a_tracked_directory(self):
        wt = os.path.join(self.r.tmp, "mainline")
        git(self.r.d, "worktree", "add", "-q", "--detach", wt, "origin/main")
        write(wt, "cache/data.txt", 1)
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "cache dir")
        git(wt, "push", "-q", "origin", "HEAD:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "merge", "-q", "--no-edit", "origin/main")  # the child tracks cache/data.txt
        git(wt, "rm", "-q", "-r", "cache")
        write(wt, "cache", 1)
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "cache becomes a file")
        git(wt, "push", "-q", "origin", "HEAD:main")
        squash_merge(self.r, "parent")
        rc, res, err = self.restack()
        self.assertEqual((rc, res["status"]), (0, "restacked"), err)
        self.assertTrue(os.path.isfile(os.path.join(self.r.d, "cache")))

    def test_a_main_change_the_child_merged_and_main_reverted_stays_reverted(self):
        wt = os.path.join(self.r.tmp, "mainline")
        git(self.r.d, "worktree", "add", "-q", "--detach", wt, "origin/main")
        write(wt, "api/flag.py", 1, "on")
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "flag on")
        git(wt, "push", "-q", "origin", "HEAD:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "merge", "-q", "--no-edit", "origin/main")  # the child takes in main
        git(wt, "revert", "--no-edit", "HEAD")
        git(wt, "push", "-q", "origin", "HEAD:main")
        squash_merge(self.r, "parent")
        rc, res, err = self.restack()
        self.assertEqual((rc, res["status"]), (0, "restacked"), err)
        self.assertFalse(os.path.exists(os.path.join(self.r.d, "api/flag.py")))
        self.assertEqual(res["files"], ["api/services/w.py"])

    def test_conflict_aborts_and_leaves_head_alone(self):
        squash_merge(self.r, "parent")
        wt = os.path.join(self.r.tmp, "mainline")
        git(self.r.d, "worktree", "add", "-q", "--detach", wt, "origin/main")
        write(wt, "api/services/w.py", 20, "main")
        git(wt, "add", "-A")
        git(wt, "commit", "-q", "-m", "main edits the same file")
        git(wt, "push", "-q", "origin", "HEAD:main")
        git(self.r.d, "fetch", "-q", "origin")
        head = git(self.r.d, "rev-parse", "HEAD")
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"]), (1, "conflict"))
        self.assertEqual(git(self.r.d, "rev-parse", "HEAD"), head)
        self.assertEqual(git(self.r.d, "symbolic-ref", "--short", "HEAD"), "child")
        self.assertEqual(git(self.r.d, "status", "--porcelain"), "")

    def merge_with_content_of_its_own(self):
        # The parent moves on; the child merges it and adapts a file inside the merge commit.
        git(self.r.d, "checkout", "-q", "parent")
        self.parent_tip = self.r.commit({"api/models/w.py": 31}, "parent v2")
        git(self.r.d, "push", "-q", "origin", "parent")
        git(self.r.d, "checkout", "-q", "child")
        git(self.r.d, "merge", "-q", "--no-commit", "--no-ff", "parent")
        write(self.r.d, "api/services/adapt.py", 4, "merge-only")
        git(self.r.d, "add", "-A")
        git(self.r.d, "commit", "-q", "-m", "merge parent v2, adapt")
        squash_merge(self.r, "parent")

    def test_content_a_merge_commit_added_survives_the_linear_rebase(self):
        self.merge_with_content_of_its_own()
        git(self.r.d, "config", "rebase.rebaseMerges", "true")  # user config must not turn this into a conflict
        rc, res, err = self.restack()
        self.assertEqual(rc, 0, err)
        self.assertEqual(res["restored"], ["api/services/adapt.py"])
        self.assertTrue(os.path.exists(os.path.join(self.r.d, "api/services/adapt.py")))
        self.assertEqual(self.r.size_files("main"), ["api/services/adapt.py", "api/services/w.py"])
        self.assertEqual(git(self.r.d, "symbolic-ref", "--short", "HEAD"), "child")

    def test_a_failure_after_the_rebase_leaves_the_branch_and_a_rerun_restores_everything(self):
        self.merge_with_content_of_its_own()
        head = git(self.r.d, "rev-parse", "HEAD")
        lock = os.path.join(self.r.d, ".git", "index.lock")
        hook = os.path.join(self.r.d, ".git", "hooks", "post-rewrite")
        os.makedirs(os.path.dirname(hook), exist_ok=True)
        with open(hook, "w") as fh:
            fh.write("#!/bin/sh\n: > .git/index.lock\n")
        os.chmod(hook, 0o755)
        rc, _, err = self.restack()
        self.assertEqual(rc, 2, err)
        self.assertTrue(os.path.exists(lock), "the hook did not run")
        self.assertEqual(git(self.r.d, "rev-parse", "child"), head)
        os.remove(hook)
        os.remove(lock)
        rc, res, _ = self.restack()
        self.assertEqual((rc, res["status"]), (1, "busy"))
        git(self.r.d, "switch", "-q", "child")
        rc, res, err = self.restack()
        self.assertEqual((rc, res["restored"]), (0, ["api/services/adapt.py"]), err)


@needs_review_size
class ScenarioTests(unittest.TestCase):
    """Acceptance: split -> child PRlaunch against its parent -> parent merges -> rebase + retarget."""

    def test_child_review_diff_lists_only_the_childs_own_files_end_to_end(self):
        r = Repo(self)
        git(r.d, "checkout", "-q", "-b", "me/dev-1-unit")
        r.commit({"alembic/versions/0001_w.py": 200, "api/models/w.py": 600,
                  "api/services/w.py": 1000, "tests/test_w.py": 150,
                  "api/routers/w.py": 1500, "web/components/W.tsx": 1800})
        built = git(r.d, "rev-parse", "HEAD")
        # main moves on while the unit is built: the stack must still rebuild the unit exactly.
        wt = os.path.join(r.tmp, "mainline")
        git(r.d, "worktree", "add", "-q", "--detach", wt, "origin/main")
        write(wt, "docs/other.md", 3)
        git(wt, "add", "-A")
        git(wt, "commit", "-qm", "unrelated main commit")
        git(wt, "push", "-q", "origin", "HEAD:main")
        git(r.d, "fetch", "-q", "origin")

        plan = r.plan("main")
        self.assertEqual((plan["verdict"], plan["head"]), ("split", built))
        self.assertEqual(plan["base"], git(r.d, "merge-base", "origin/main", built))
        self.assertEqual(len(plan["children"]), 3)

        # 1. Materialize each child on the previous one (child 1 on <base>), as stacked-split.md says.
        parent, branches = None, []
        for c in plan["children"]:
            b = f"me/dev-1-unit-p{c['n']}"
            git(r.d, "switch", "-q", "-c", b, parent or plan["base"])
            subprocess.run(["bash", "-c", f"set -o pipefail; {c['diff_cmd']} | git apply --index"], cwd=r.d,
                           env=ENV, check=True)
            git(r.d, "commit", "-q", "-m", f"part {c['n']}")
            git(r.d, "push", "-q", "-u", "origin", b)
            branches.append((b, parent or "main", sorted(c["files"])))
            parent = b
        self.assertEqual(git(r.d, "diff", "--stat", built, "HEAD"), "")  # nothing lost, nothing added

        # 2. Each child's PRlaunch <target> is its parent branch: review-size (deep-review) and the
        #    CR CLI --base-commit diff both list only that child's files.
        for b, par, own in branches:
            git(r.d, "checkout", "-q", b)
            self.assertEqual(r.size_files(par), own, b)
            base = git(r.d, "merge-base", "HEAD", f"origin/{par}")
            self.assertEqual(sorted(git(r.d, "diff", "--name-only", base, "HEAD").splitlines()), own, b)

        # 3. The bottom PR takes a review fix to its own lines, then squash-merges; its branch is deleted.
        (p1, _, own1), (p2, _, own2), (p3, _, own3) = branches
        git(r.d, "checkout", "-q", p1)
        r.commit({own1[0]: 10}, "review fix", tag="fixed")
        git(r.d, "push", "-q", "origin", p1)
        p1_tip = git(r.d, "rev-parse", "HEAD")
        squash_merge(r, p1)

        # 4. Restack p2 onto main, push with the lease it printed: it reviews against main alone.
        git(r.d, "checkout", "-q", p2)
        rc, out, err = r.run("restack", "--old-parent", p1_tip, "--onto", "origin/main")
        self.assertEqual(rc, 0, err)
        res = json.loads(out)
        self.assertEqual(res["files"], own2)
        self.assertEqual(r.size_files("main"), own2)
        git(r.d, "push", "-q", f"--force-with-lease=refs/heads/{p2}:{res['remote_head']}", "origin", p2)
        self.assertEqual(git(r.d, "rev-parse", f"origin/{p2}"), git(r.d, "rev-parse", "HEAD"))

        # 5. Cascade: p3 still holds p2's old commits and p1's pre-fix lines. Merging those into the new p2
        #    would change it, so only --cascade restacks it; then it reviews against p2 alone.
        git(r.d, "checkout", "-q", p3)
        self.assertNotEqual(r.size_files(p2), own3)
        cascade = ("restack", "--old-parent", res["old_head"], "--onto", f"origin/{p2}")
        rc, out, _ = r.run(*cascade)
        self.assertEqual((rc, json.loads(out)["status"]), (1, "parent_not_landed"))
        rc, out, err = r.run(*cascade, "--cascade")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["files"], own3)
        self.assertEqual(r.size_files(p2), own3)


class SkillTextTests(unittest.TestCase):
    def test_execute_runs_the_size_check_at_the_hand_off(self):
        text = read(EXECUTE_MD)
        self.assertIn("python3 -I ~/.claude/skills/execute/stack_split.py plan <target>", text)
        self.assertIn("2,000", text)
        self.assertIn("stacked-split.md", text)
        self.assertIn("Commit the unit's implementation first", text)

    def test_split_playbook_carries_the_procedure(self):
        text = read(SPLIT_MD)
        for needle in ("model/migration → service → router → UI", "(stacked on #NNNN)",
                       "diff_cmd", '(set -o pipefail; eval "$cmd" | git apply --index --whitespace=nowarn)', "<base> for k=1",
                       "stack_split.py restack --old-parent", "refs/pull/<parent pr>/head",
                       "--force-with-lease=refs/heads/<branch>:<remote_head>", "every child above it",
                       "--cascade", "gh pr edit <pr> --base <default>", "split_waived.txt", "sibling tickets",
                       "`retarget` rung", "prlaunch-gate.sh publish-cr-cli",
                       "check that `files` lists only this child's own files"):
            self.assertIn(needle, text)

    def test_orchestrate_names_the_split(self):
        text = read(ORCHESTRATE_MD)
        self.assertIn("stacked-split.md", text)
        self.assertIn("`gh pr view` every URL in `pr_url`", text)
        row = next(ln for ln in text.splitlines() if ln.startswith("| Worker dead on session cap |"))
        self.assertIn("run the size check", row)


if __name__ == "__main__":
    unittest.main()
