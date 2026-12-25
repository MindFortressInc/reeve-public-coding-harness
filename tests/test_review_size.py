#!/usr/bin/env python3
"""Tests for hooks/review-size.sh, the one diff-size definition.

PRlaunch's deep-review size row and /execute's stacked-PR split both
read it, and prlaunch-gate.sh stamps it on every gate_findings ledger row, so
cr-parity can bucket escapes by size offline. Its CLI and output are a contract.
"""
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import REAL_HOOKS, REPO_ROOT, HookSandbox, run_hook_args, _GIT_ENV  # noqa: E402

SCRIPT = os.path.join(REAL_HOOKS, "review-size.sh")
ENV = {**os.environ, **_GIT_ENV}


def git(d, *args):
    return subprocess.run(["git", "-C", d, *args], check=True, env=ENV, capture_output=True,
                          text=True).stdout.strip()


def write(d, path, n, tag="x"):
    full = os.path.join(d, path)
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write("".join(f"{tag} {i}\n" for i in range(n)))


def shard_diff_names(d, j, s):
    """The files a shard's documented diff command reads (review-size.sh's header)."""
    spec = [f":(literal){p}" for p in s["pathspec"]] + [f":(literal,exclude){p}" for p in s["exclude"]]
    return subprocess.run(["git", "--no-literal-pathspecs", "-C", d, "diff", "--name-only", "-M", j["range"],
                           "--", *spec], env=ENV,
                          capture_output=True, text=True, check=True).stdout.split()


class Repo:
    """origin (bare) + a clone with `main` pushed and a feature branch checked out."""

    def __init__(self, tc):
        self.tmp = tempfile.mkdtemp(prefix="review-size-")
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

    def commit(self, files):
        for path, n in files.items():
            write(self.d, path, n)
        git(self.d, "add", "-A")
        git(self.d, "commit", "-q", "-m", "change")

    def run(self, *args):
        p = subprocess.run(["bash", SCRIPT, *args], cwd=self.d, env=ENV, capture_output=True, text=True)
        return p.returncode, p.stdout, p.stderr

    def json(self, *args):
        rc, out, err = self.run(*args, "--json")
        assert rc == 0, err
        return json.loads(out)


class CountTests(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self)

    def test_default_prints_one_integer_the_filtered_count(self):
        self.r.commit({"app/a.py": 120, "package-lock.json": 5000})
        rc, out, err = self.r.run("main")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, "120\n")

    def test_raw_counts_everything(self):
        self.r.commit({"app/a.py": 120, "package-lock.json": 5000})
        rc, out, _ = self.r.run("main", "--raw")
        self.assertEqual((rc, out), (0, "5120\n"))

    def test_exclusions_match_reviewer_prompts_and_escape_audit(self):
        excluded = ["pnpm-lock.yaml", "web/yarn.lock", "poetry.lock", "uv.lock", "Cargo.lock",
                    "go.sum", "api/foo_pb2.py", "svc/foo.pb.go", "api/foo_grpc.py", "x/foo_gen.go",
                    "web/src/__generated__/types.ts", "client/openapi_client/api.py",
                    "web/schema.generated.ts", "web/q.graphql.ts", "web/types/index.d.ts",
                    ".next/static/chunk.js", "web/app.min.js", "dist/bundle.js", "vendor/lib.go",
                    "node_modules/x/index.js", "coverage/lcov.info", "web/__snapshots__/a.snap",
                    "web/a.test.tsx.snap"]
        self.r.commit({p: 10 for p in excluded} | {"alembic/versions/0001_add.py": 7,
                                                    "app/models.py": 3})
        j = self.r.json("main")
        kept = {f["path"] for f in j["files"] if not f["excluded"]}
        self.assertEqual(kept, {"alembic/versions/0001_add.py", "app/models.py"},
                         "alembic migrations are never excluded (reviewer-prompts.md)")
        self.assertEqual((j["filtered"], j["raw"]), (10, 10 + 10 * len(excluded)))
        self.assertEqual(j["excluded_files"], len(excluded))

    def test_a_migration_under_a_vendored_tree_is_never_excluded(self):
        self.r.commit({"service/vendor/alembic/versions/001_add.py": 7, "service/vendor/lib.go": 10,
                       "migrations/versions/002_x.py": 4})
        j = self.r.json("main")
        kept = {f["path"] for f in j["files"] if not f["excluded"]}
        self.assertEqual(kept, {"service/vendor/alembic/versions/001_add.py", "migrations/versions/002_x.py"},
                         "ordinary vendored files stay excluded")

    def test_a_migration_renamed_into_a_vendored_tree_is_never_excluded(self):
        self.r.commit({"migrations/versions/001.py": 40})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        os.makedirs(os.path.join(self.r.d, "vendor", "archive"))
        git(self.r.d, "mv", "migrations/versions/001.py", "vendor/archive/001.py")
        with open(os.path.join(self.r.d, "vendor", "archive", "001.py"), "a") as fh:
            fh.write("edit\n")
        write(self.r.d, "vendor/lib.go", 10, tag="go")
        self.r.commit({})
        files = {f["path"]: f for f in self.r.json("main")["files"]}
        self.assertEqual(files["vendor/archive/001.py"].get("old_path"), "migrations/versions/001.py")
        self.assertFalse(files["vendor/archive/001.py"]["excluded"])
        self.assertTrue(files["vendor/lib.go"]["excluded"], "ordinary vendored files stay excluded")

    def test_head_measures_up_to_the_given_commit(self):
        self.r.commit({"app/a.py": 10})
        a = git(self.r.d, "rev-parse", "HEAD")
        self.r.commit({"app/b.py": 20})
        self.assertEqual(self.r.run("main", "--head", a)[:2], (0, "10\n"))
        self.assertEqual(self.r.run("--head", a)[:2], (0, "10\n"), "the default base, measured to --head")
        self.assertEqual(self.r.run("main")[:2], (0, "30\n"))
        self.assertEqual(self.r.run("origin/main...HEAD", "--head", a)[0], 2, "--head never rewrites a range")
        self.assertEqual(self.r.run("main", "--head", "nope")[0], 1)

    def test_a_range_is_always_a_revision_range_never_a_path(self):
        write(self.r.d, "missing...HEAD", 1)
        git(self.r.d, "add", "-A")
        git(self.r.d, "commit", "-q", "-m", "a file named like a range")
        rc, out, err = self.r.run("missing...HEAD")
        self.assertEqual((rc, out), (1, ""), "a clean file of that name is not a zero-line diff")

    def test_deletions_count_and_renames_count_only_their_edits(self):
        self.r.commit({"app/old.py": 50})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "mv", "app/old.py", "app/new.py")
        with open(os.path.join(self.r.d, "app", "new.py"), "a") as fh:
            fh.write("extra\n")
        os.remove(os.path.join(self.r.d, "README.md"))
        git(self.r.d, "add", "-A")
        git(self.r.d, "commit", "-q", "-m", "mv")
        j = self.r.json("main")
        self.assertEqual(j["filtered"], 1 + 3)
        self.assertIn("app/new.py", [f["path"] for f in j["files"]])

    def test_target_auto_resolves_to_the_tracked_base(self):
        self.r.commit({"app/a.py": 9})
        rc, out, err = self.r.run()
        self.assertEqual((rc, out), (0, "9\n"), err)

    def test_target_auto_skips_an_upstream_that_is_the_branch_itself(self):
        self.r.commit({"app/a.py": 9})
        git(self.r.d, "push", "-q", "-u", "origin", "feature")
        j = self.r.json()
        self.assertEqual(j["filtered"], 9)
        main, head = git(self.r.d, "rev-parse", "origin/main"), git(self.r.d, "rev-parse", "HEAD")
        self.assertEqual(j["range"], f"{main}...{head}", "origin/main...HEAD, pinned")

    def test_an_ambiguous_upstream_name_is_still_the_branch_itself(self):
        """A tag `origin/feature` makes git abbreviate the upstream to remotes/origin/feature: the
        self check compares the full ref, so the pushed branch is never measured against itself."""
        self.r.commit({"app/a.py": 9})
        git(self.r.d, "push", "-q", "-u", "origin", "feature")
        git(self.r.d, "tag", "origin/feature", "HEAD")
        main = git(self.r.d, "rev-parse", "refs/remotes/origin/main")
        j = self.r.json()
        self.assertEqual((j["filtered"], j["range"].split("...")[0]), (9, main))

    def test_a_tag_named_like_the_default_base_never_replaces_it(self):
        """A tag origin/main outranks refs/remotes/origin/main for the short name."""
        self.r.commit({"app/a.py": 9})
        git(self.r.d, "push", "-q", "-u", "origin", "feature")
        git(self.r.d, "tag", "origin/main", "HEAD")
        main = git(self.r.d, "rev-parse", "refs/remotes/origin/main")
        j = self.r.json()
        self.assertEqual((j["filtered"], j["range"].split("...")[0]), (9, main), "via origin/HEAD")
        git(self.r.d, "remote", "set-head", "origin", "-d")
        j = self.r.json()
        self.assertEqual((j["filtered"], j["range"].split("...")[0]), (9, main), "via the origin/main candidate")

    def test_the_range_is_pinned_so_a_later_commit_never_reaches_a_shard(self):
        self.r.commit({"app/a.py": 9})
        j = self.r.json("main")
        self.r.commit({"app/late.py": 5})
        p = subprocess.run(["git", "-C", self.r.d, "diff", "--name-only", j["range"]], env=ENV,
                           capture_output=True, text=True, check=True)
        self.assertEqual(p.stdout.split(), ["app/a.py"])
        base = git(self.r.d, "rev-parse", "HEAD~1")
        self.assertEqual(self.r.json(f"{base}..")["range"], f"{base}..{git(self.r.d, 'rev-parse', 'HEAD')}",
                         "a given .. range keeps .., an empty side is HEAD")

    def test_explicit_range_and_dash_C(self):
        base = git(self.r.d, "rev-parse", "HEAD")
        self.r.commit({"app/a.py": 4})
        head = git(self.r.d, "rev-parse", "HEAD")
        p = subprocess.run(["bash", SCRIPT, "-C", self.r.d, f"{base}...{head}"], env=ENV,
                           capture_output=True, text=True, cwd=self.r.tmp)
        self.assertEqual((p.returncode, p.stdout), (0, "4\n"), p.stderr)

    def test_unknown_target_fails_loudly(self):
        rc, out, err = self.r.run("no-such-branch")
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("review-size", err)

    def test_bad_flag_is_a_usage_error(self):
        rc, _, err = self.r.run("--bogus")
        self.assertEqual(rc, 2)
        self.assertIn("usage", err.lower())

    def test_files_mode_is_tsv(self):
        self.r.commit({"app/a.py": 2, "yarn.lock": 3})
        rc, out, _ = self.r.run("main", "--files")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(out.splitlines()), ["2\tkept\tapp/a.py", "3\texcluded\tyarn.lock"])

    def test_a_migration_in_a_nested_versions_directory_is_never_excluded(self):
        self.r.commit({"service/vendor/migrations/versions/release/001.py": 7,
                       "alembic/versions/2026/11/002_x.py": 4, "service/vendor/lib.py": 10})
        j = self.r.json("main")
        kept = {f["path"] for f in j["files"] if not f["excluded"]}
        self.assertEqual(kept, {"service/vendor/migrations/versions/release/001.py",
                                "alembic/versions/2026/11/002_x.py"}, "ordinary vendored files stay excluded")
        self.assertEqual(j["filtered"], 11)

    def test_a_target_resolves_through_branch_refs_only(self):
        """PRlaunch stops when neither origin/<target> nor <target> is a branch: a tag is neither."""
        self.r.commit({"app/a.py": 9})
        git(self.r.d, "tag", "parent", "HEAD~1")
        rc, out, err = self.r.run("parent")
        self.assertEqual((rc, out), (1, ""), "a tag named like the target is not its branch")
        self.assertIn("unknown target", err)
        git(self.r.d, "branch", "local-only", "HEAD~1")
        self.assertEqual(self.r.run("local-only")[:2], (0, "9\n"), "a local branch with no origin/ still resolves")
        self.assertEqual(self.r.run("parent...HEAD")[:2], (0, "9\n"), "a tag in an explicit range is kept")

    def test_a_bare_target_must_name_an_existing_branch_ref_exactly(self):
        """refs/heads/main~1 parses as a commit expression: a bare target is a branch, never an expression."""
        self.r.commit({"app/a.py": 9})
        git(self.r.d, "branch", "local-only", "HEAD~1")
        for expr in ("main~1", "main^", "local-only@{0}", "main^{commit}"):
            rc, out, err = self.r.run(expr)
            self.assertEqual((rc, out), (1, ""), expr)
            self.assertIn("unknown target", err)
        self.assertEqual(self.r.run("main~0...HEAD")[:2], (0, "9\n"), "an explicit range still takes expressions")


class ShardPlanTests(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self)

    def test_at_threshold_no_shards(self):
        self.r.commit({"a/x.py": 1500})
        j = self.r.json("main")
        self.assertEqual(j["shards"], [])
        self.assertFalse(j["over_cap"])
        self.assertEqual((j["shard_threshold"], j["shard_target"], j["shard_cap"]), (1500, 800, 6))

    def test_over_threshold_shards_at_directory_boundaries_files_whole(self):
        self.r.commit({"a/x.py": 400, "a/y.py": 400, "b/x.py": 300, "b/y.py": 300, "c/z.py": 200})
        j = self.r.json("main")
        self.assertEqual(j["filtered"], 1600)
        shards = j["shards"]
        self.assertEqual(len(shards), 2)
        self.assertEqual(sum(s["lines"] for s in shards), 1600)
        every = [p for s in shards for p in s["files"]]
        self.assertEqual(sorted(every), sorted(["a/x.py", "a/y.py", "b/x.py", "b/y.py", "c/z.py"]))
        for s in shards:  # a directory is never split when it fits a shard
            dirs = {p.split("/")[0] for p in s["files"]}
            for d in dirs:
                self.assertTrue(all(p in s["files"] for p in every if p.startswith(d + "/")))

    def test_excluded_files_are_never_sharded(self):
        self.r.commit({"a/x.py": 1000, "b/y.py": 1000, "package-lock.json": 9000})
        j = self.r.json("main")
        self.assertNotIn("package-lock.json", [p for s in j["shards"] for p in s["files"]])

    def test_cap_is_six_and_over_cap_flags_split(self):
        self.r.commit({f"d{i}/f.py": 700 for i in range(10)})
        j = self.r.json("main")
        self.assertEqual(j["filtered"], 7000)
        self.assertLessEqual(len(j["shards"]), 6)
        self.assertEqual(max(s["lines"] for s in j["shards"]), 1400, "balanced: 5 x 1400")
        self.assertTrue(j["over_cap"])
        self.r.commit({f"e{i}/f.py": 100 for i in range(60)})
        j = self.r.json("main")
        self.assertEqual(len(j["shards"]), 6, "many small dirs fill all six")

    def test_just_under_cap_is_not_over(self):
        self.r.commit({f"d{i}/f.py": 800 for i in range(6)})
        j = self.r.json("main")
        self.assertEqual(len(j["shards"]), 6)
        self.assertFalse(j["over_cap"])

    def test_a_tiny_shard_merges_into_its_neighbour(self):
        """1,636 lines as a/ 11, b/ 966, c/ 659: an 11-line shard wastes a reviewer pair."""
        self.r.commit({"a/x.py": 11, "b/y.py": 966, "c/z.py": 659})
        j = self.r.json("main")
        self.assertEqual([s["lines"] for s in j["shards"]], [977, 659])
        self.assertTrue(all(s["lines"] >= 200 for s in j["shards"]))

    def test_above_threshold_is_never_a_single_shard(self):
        """A tiny shard does not merge away the split: one shard above 1,500 is no shard plan."""
        self.r.commit({"a/big.py": 1400, "b/x.py": 150})
        j = self.r.json("main")
        self.assertEqual([s["lines"] for s in j["shards"]], [1400, 150])

    def test_one_file_holding_the_diff_is_no_shard_plan(self):
        self.r.commit({"big.py": 1600, "yarn.lock": 3000})
        self.assertEqual(self.r.json("main")["shards"], [])

    def test_a_zero_line_file_beside_one_big_file_is_no_shard_plan(self):
        """A binary counts 0 lines: it is no second unit worth a reviewer pair, so one file still holds the diff."""
        os.makedirs(os.path.join(self.r.d, "assets"))
        with open(os.path.join(self.r.d, "assets", "logo.bin"), "wb") as fh:
            fh.write(b"\x00\x01binary\x00")
        self.r.commit({"src/big.py": 1600})
        j = self.r.json("main")
        self.assertEqual(({f["path"]: f["lines"] for f in j["files"]}, j["shards"]),
                         ({"src/big.py": 1600, "assets/logo.bin": 0}, []))

    def test_one_inseparable_group_holding_the_diff_is_no_shard_plan(self):
        """Deleted file `a` + added a/x.py and a/y.py: one literal pathspec group holds all of it."""
        write(self.r.d, "a", 900, tag="old")
        self.r.commit({})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "rm", "-q", "a")
        self.r.commit({"a/x.py": 900, "a/y.py": 900})
        j = self.r.json("main")
        self.assertGreater(j["filtered"], j["shard_threshold"])
        self.assertEqual(j["shards"], [])

    def test_shards_follow_tree_order_not_string_order(self):
        """`a-c/` sorts between `a/` and `a/b/` as a string; a parent and its subdir stay adjacent."""
        self.r.commit({"a/z.py": 500, "a-c/y.py": 500, "a/b/x.py": 400, "a/b/w.py": 400})
        j = self.r.json("main")
        order = [p for s in j["shards"] for p in s["files"]]
        self.assertEqual(order, ["a/z.py", "a/b/w.py", "a/b/x.py", "a-c/y.py"])

    def test_a_rename_carries_its_old_path_into_the_shard_pathspec(self):
        self.r.commit({"a/big.py": 300, "z/other.py": 1400})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        os.makedirs(os.path.join(self.r.d, "b"))
        git(self.r.d, "mv", "a/big.py", "b/moved.py")
        self.r.commit({"b/moved.py": 301, "c/new.py": 1600})
        j = self.r.json("main")
        moved = next(f for f in j["files"] if f["path"] == "b/moved.py")
        self.assertEqual((moved["lines"], moved["old_path"]), (1, "a/big.py"))
        spec = next(s["pathspec"] for s in j["shards"] if "b/moved.py" in s["files"])
        self.assertIn("a/big.py", spec)
        p = subprocess.run(["git", "-C", self.r.d, "diff", "--numstat", "-M", j["range"], "--", *spec],
                           env=ENV, capture_output=True, text=True)
        self.assertIn("1\t0\t", p.stdout, "with both paths the shard diff is the 1-line edit, not 301 adds")

    def test_exclusions_are_case_insensitive_like_escape_audit(self):
        self.r.commit({"Dist/app.js": 10, "lib/x.MIN.js": 10, "app/a.py": 3})
        self.assertEqual(self.r.json("main")["filtered"], 3)

    def test_files_mode_quotes_a_path_with_a_newline_or_tab(self):
        self.r.commit({"a/ok.py": 1})
        with open(os.path.join(self.r.d, "a", "x\n99\tkept\tforged"), "w") as fh:
            fh.write("1\n")
        git(self.r.d, "add", "-A")
        git(self.r.d, "commit", "-q", "-m", "evil")
        rc, out, _ = self.r.run("main", "--files")
        self.assertEqual(rc, 0)
        self.assertEqual(len(out.splitlines()), 2, "one line per file, whatever the name")
        self.assertIn('"a/x\\n99\\tkept\\tforged"', out)

    def test_an_excluded_suffix_must_end_the_name(self):
        """`$` also matches before a final newline: `x.lock\\n` is no lockfile and `m.py\\n` no migration."""
        self.r.commit({"app/a.py": 3, "y.lock": 4})
        for name, n in (("x.lock\n", 2), ("vendor/alembic/versions/m.py\n", 6)):
            os.makedirs(os.path.join(self.r.d, os.path.dirname(name)), exist_ok=True)
            with open(os.path.join(self.r.d, name), "w") as fh:
                fh.write("1\n" * n)
        git(self.r.d, "add", "-A")
        git(self.r.d, "commit", "-q", "-m", "newline")
        files = {f["path"]: f["excluded"] for f in self.r.json("main")["files"]}
        self.assertEqual((files["x.lock\n"], files["y.lock"], files["vendor/alembic/versions/m.py\n"]),
                         (False, True, True))
        self.assertEqual(self.r.json("main")["filtered"], 5)

    def test_a_carriage_return_in_a_path_survives(self):
        with open(os.path.join(self.r.d, "a\r.py"), "w") as fh:
            fh.write("1\n")
        self.r.commit({"b/ok.py": 1})
        self.assertIn("a\r.py", [f["path"] for f in self.r.json("main")["files"]])

    def test_an_undecodable_path_is_quoted_not_a_crash(self):
        blob = git(self.r.d, "hash-object", "-w", os.path.join(self.r.d, "README.md"))
        subprocess.run(["git", "-C", self.r.d, "update-index", "--index-info"], check=True, env=ENV,
                       input=f"100644 {blob} 0\tbad\udcff.py\n".encode("utf-8", "surrogateescape"))
        git(self.r.d, "commit", "-q", "-m", "odd name")
        rc, out, err = self.r.run("main", "--files")
        self.assertEqual(rc, 0, err)
        self.assertIn('"bad\\udcff.py"', out)
        self.assertEqual(self.r.json("main")["raw"], 3)

    def test_a_module_named_like_stdlib_in_the_repo_never_runs(self):
        with open(os.path.join(self.r.d, "json.py"), "w") as fh:
            fh.write("raise SystemExit('shadowed')\n")
        self.r.commit({"app/a.py": 4})
        rc, out, err = self.r.run("main")
        self.assertEqual((rc, out), (0, "5\n"), err)  # json.py (1) + app/a.py (4)

    def test_a_directory_that_fits_a_shard_is_never_split(self):
        """File-level packing would put a/x.py with b/x.py and strand b/y.py; grouping keeps b/ whole."""
        self.r.commit({"a/x.py": 500, "b/x.py": 300, "b/y.py": 300, "c/z.py": 1000})
        j = self.r.json("main")
        self.assertEqual([s["files"] for s in j["shards"]],
                         [["a/x.py"], ["b/x.py", "b/y.py"], ["c/z.py"]])

    def test_a_file_replaced_by_a_directory_never_lands_in_two_shard_diffs(self):
        """A literal pathspec `a` also matches a/x.py: the deleted file and the new directory share a shard."""
        write(self.r.d, "a", 900, tag="old")  # unlike a/x.py, so -M never pairs them as a rename
        self.r.commit({})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "rm", "-q", "a")
        self.r.commit({"a/x.py": 900, "z/y.py": 900})
        j = self.r.json("main")
        self.assertGreaterEqual(len(j["shards"]), 2)
        seen = []
        for s in j["shards"]:
            got = shard_diff_names(self.r.d, j, s)
            self.assertEqual(sorted(got), sorted(s["files"]), "a shard diff holds only its own files")
            seen += got
        self.assertEqual(sorted(seen), ["a", "a/x.py", "z/y.py"], "every file in exactly one shard")

    def test_an_excluded_file_under_a_kept_path_stays_out_of_the_shard_diff(self):
        """Deleted kept file `a` + added a/vendor/lib.py: the literal pathspec `a` selects both."""
        write(self.r.d, "a", 900, tag="old")
        self.r.commit({})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "rm", "-q", "a")
        self.r.commit({"a/vendor/lib.py": 400, "a/x.py": 300, "z/y.py": 900})
        j = self.r.json("main")
        self.assertGreaterEqual(len(j["shards"]), 2)
        s = next(s for s in j["shards"] if "a" in s["files"])
        self.assertEqual(s["exclude"], ["a/vendor/lib.py"])
        self.assertEqual(sorted(shard_diff_names(self.r.d, j, s)), sorted(s["files"]),
                         "the vendored file is neither listed nor diffed; kept a/x.py still is")
        self.assertIn("a/x.py", s["files"])
        self.assertEqual([x["exclude"] for x in j["shards"] if x is not s], [[]] * (len(j["shards"]) - 1))
        self.assertEqual(j["exclude"], ["a/vendor/lib.py"])

    def test_the_top_level_exclude_covers_an_unsharded_diff(self):
        """No shards: a diff of every kept path still needs a/vendor/lib.py named as excluded."""
        write(self.r.d, "a", 50, tag="old")
        self.r.commit({})
        git(self.r.d, "push", "-q", "origin", "feature:main")
        git(self.r.d, "fetch", "-q", "origin")
        git(self.r.d, "rm", "-q", "a")
        self.r.commit({"a/vendor/lib.py": 40, "a/x.py": 30})
        j = self.r.json("main")
        self.assertEqual(j["shards"], [])
        self.assertEqual(j["exclude"], ["a/vendor/lib.py"])
        spec = ([f":(literal){p}" for f in j["files"] if not f["excluded"]
                 for p in (f["path"], f.get("old_path")) if p]
                + [f":(literal,exclude){p}" for p in j["exclude"]])
        got = subprocess.run(["git", "--no-literal-pathspecs", "-C", self.r.d, "diff", "--name-only", "-M",
                              j["range"], "--", *spec],
                             env=ENV, capture_output=True, text=True, check=True).stdout.split()
        self.assertEqual(sorted(got), ["a", "a/x.py"])

    def test_a_directory_bigger_than_the_budget_splits_into_its_files(self):
        self.r.commit({"a/x.py": 900, "a/y.py": 900, "b/z.py": 300})
        j = self.r.json("main")
        owners = {p: s["n"] for s in j["shards"] for p in s["files"]}
        self.assertNotEqual(owners["a/x.py"], owners["a/y.py"])


class GateStampTests(unittest.TestCase):
    """prlaunch-gate.sh stamps lines_raw/lines_filtered on gate_findings rows."""

    def setUp(self):
        self.r = Repo(self)
        self.r.commit({"app/a.py": 12, "yarn.lock": 30})
        self.sbx = HookSandbox()
        os.symlink(SCRIPT, os.path.join(self.sbx.hooks, "review-size.sh"))
        self.ledger = os.path.join(self.sbx.claude, "automation-ledger.jsonl")
        env = mock.patch.dict(os.environ)  # the gate reads these; one exported in the caller's shell never leaks in
        env.start()
        self.addCleanup(env.stop)
        for k in ("REVIEW_BASE", "REVIEW_TARGET"):
            os.environ.pop(k, None)

    def tearDown(self):
        self.sbx.close()

    def rows(self):
        with open(self.ledger) as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def main_sha(self):
        return git(self.r.d, "rev-parse", "origin/main").strip()

    def test_findings_row_carries_both_sizes(self):
        row = self.record(REVIEW_BASE=self.main_sha())
        self.assertEqual((row["lines_raw"], row["lines_filtered"]), (42, 12))

    def test_no_captured_base_carries_no_size(self):
        """With no REVIEW_BASE the gate never guesses one from the upstream: a base that moved since the review
        (or a stacked parent behind origin/HEAD) would measure a range it never read. Unknown, not wrong."""
        row = self.record()
        self.assertFalse({"lines_raw", "lines_filtered", "review_base"} & set(row), row)

    def test_a_base_missing_from_a_partial_clone_is_never_fetched(self):
        """In a partial clone `cat-file -e` on a missing commit fetches from the promisor remote, and a stalled
        remote would hang the gate before its mirror. The check stays local: no size, no fetch, the gate done."""
        git(self.r.origin, "config", "uploadpack.allowFilter", "true")
        pc = os.path.join(self.r.tmp, "partial")
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "file://" + self.r.origin, pc], check=True,
                       env=ENV, capture_output=True)
        git(pc, "checkout", "-q", "-b", "feature")
        marker = os.path.join(self.r.tmp, "fetched")
        upload = os.path.join(self.r.tmp, "upload-pack")
        with open(upload, "w") as fh:
            fh.write(f"#!/bin/sh\necho x >> {shlex.quote(marker)}\nexit 1\n")
        os.chmod(upload, 0o755)
        git(pc, "config", "remote.origin.uploadpack", upload)
        rc, _, err = run_hook_args(self.sbx, "prlaunch-gate.sh", ["record", "deep_review", "--findings", "[]"],
                                   cwd=pc, extra_env={**_GIT_ENV, "REVIEW_BASE": "1" * 40})
        self.assertEqual(rc, 0, err)
        row = [r for r in self.rows() if r.get("event") == "gate_findings"][-1]
        self.assertFalse({"lines_raw", "review_base"} & set(row), row)
        self.assertFalse(os.path.exists(marker), "the gate fetched from the promisor remote")

    def test_a_blob_missing_from_a_partial_clone_is_never_fetched(self):
        """Both commits are local but the base's blob is not: the diff would fetch it from the promisor remote.
        The size is left out, the reviewed base and the findings are still mirrored."""
        write(self.r.d, "README.md", 9, tag="y")
        self.r.commit({})
        git(self.r.d, "push", "-q", "origin", "feature")
        git(self.r.origin, "config", "uploadpack.allowFilter", "true")
        pc = os.path.join(self.r.tmp, "partial")
        subprocess.run(["git", "clone", "-q", "--filter=blob:none", "-b", "feature", "file://" + self.r.origin, pc],
                       check=True, env=ENV, capture_output=True)
        marker = os.path.join(self.r.tmp, "fetched")
        upload = os.path.join(self.r.tmp, "upload-pack")
        with open(upload, "w") as fh:
            fh.write(f"#!/bin/sh\necho x >> {shlex.quote(marker)}\nexec git-upload-pack \"$@\"\n")
        os.chmod(upload, 0o755)
        git(pc, "config", "remote.origin.uploadpack", upload)
        base = self.main_sha()
        rc, _, err = run_hook_args(self.sbx, "prlaunch-gate.sh", ["record", "deep_review", "--findings", "[]"],
                                   cwd=pc, extra_env={**_GIT_ENV, "REVIEW_BASE": base})
        self.assertEqual(rc, 0, err)
        row = [r for r in self.rows() if r.get("event") == "gate_findings"][-1]
        self.assertFalse(os.path.exists(marker), "the size measurement fetched from the promisor remote")
        self.assertEqual((row["review_base"], "lines_raw" in row), (base, False))

    def record(self, **env):
        rc, _, err = run_hook_args(self.sbx, "prlaunch-gate.sh", ["record", "deep_review", "--findings", "[]"],
                                   cwd=self.r.d, extra_env={**_GIT_ENV, **env})
        self.assertEqual(rc, 0, err)
        return [r for r in self.rows() if r.get("event") == "gate_findings"][-1]

    def test_review_base_sizes_a_stacked_branch_against_its_parent(self):
        """A child built from the LOCAL parent has no upstream yet; only the reviewed base says what it stacks on."""
        git(self.r.d, "checkout", "-q", "-b", "child")
        self.r.commit({"app/child.py": 5})
        base = git(self.r.d, "rev-parse", "feature").strip()
        row = self.record(REVIEW_BASE=base, REVIEW_TARGET="feature")
        self.assertEqual(row["lines_filtered"], 5)
        self.assertEqual(row["review_base"], base, "escape-replay diffs against the base this review read")

    def test_a_parent_rebased_after_the_review_does_not_change_the_size(self):
        """The parent is rewritten after the review: re-resolving `feature` would put its merge base back on main
        and count the parent's 12 lines too. The pinned base keeps the reviewed 5."""
        git(self.r.d, "checkout", "-q", "-b", "child")
        self.r.commit({"app/child.py": 5})
        base = git(self.r.d, "rev-parse", "feature").strip()
        git(self.r.d, "checkout", "-q", "-B", "feature", "origin/main")
        self.r.commit({"app/other.py": 7})
        git(self.r.d, "checkout", "-q", "child")
        self.assertEqual(self.record(REVIEW_BASE=base, REVIEW_TARGET="feature")["lines_filtered"], 5)

    def test_a_target_without_a_pinned_base_carries_no_size(self):
        """Resolving the target at stamp time can measure a range the review never saw: leave the size out."""
        git(self.r.d, "checkout", "-q", "-b", "child")
        self.r.commit({"app/child.py": 5})
        self.assertNotIn("lines_raw", self.record(REVIEW_TARGET="feature"))
        row = self.record(REVIEW_BASE="feature", REVIEW_TARGET="feature")
        self.assertNotIn("lines_raw", row, "a branch name is not a pinned base")
        self.assertNotIn("review_base", row, "only a commit the gate measured from is stamped")

    def test_a_size_failure_never_blocks_the_gate(self):
        """A base that is a full commit id but not a commit in this clone: no size, and the gate still records."""
        row = self.record(REVIEW_BASE="1" * 40)
        self.assertFalse({"lines_raw", "review_base"} & set(row), row)


    def test_a_helper_that_prints_a_size_then_fails_stamps_no_size(self):
        """pipefail (prlaunch-gate.sh `set -uo pipefail`): jq's success never hides the helper's exit 1."""
        fake = os.path.join(self.sbx.hooks, "review-size.sh")
        os.remove(fake)
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\necho \'{"raw":3,"filtered":2}\'\nexit 1\n')
        os.chmod(fake, 0o755)
        row = self.record(REVIEW_BASE=git(self.r.d, "rev-parse", "origin/main").strip(), REVIEW_TARGET="main")
        self.assertFalse({"lines_raw", "lines_filtered"} & set(row), row)

    def test_the_stamp_measures_the_recorded_commit_not_a_moved_head(self):
        fake = os.path.join(self.sbx.hooks, "review-size.sh")
        os.remove(fake)
        argf = os.path.join(self.sbx.claude, "size-args")
        with open(fake, "w") as fh:
            fh.write(f'#!/bin/sh\nprintf "%s\\n" "$@" > {shlex.quote(argf)}\necho \'{{"raw":3,"filtered":2}}\'\n')
        os.chmod(fake, 0o755)
        base = git(self.r.d, "rev-parse", "origin/main").strip()
        row = self.record(REVIEW_BASE=base, REVIEW_TARGET="main")
        args = open(argf).read().splitlines()
        self.assertEqual(args[-1], "%s...%s" % (base, row["sha"]), "the reviewed base, up to the recorded commit")
        self.assertEqual(row["lines_filtered"], 2)
        os.remove(argf)
        row = self.record()
        self.assertFalse(os.path.exists(argf), "no base given: nothing to measure, so the helper never runs")
        self.assertNotIn("lines_filtered", row)

    def test_a_size_helper_printing_garbage_never_blocks_the_gate(self):
        fake = os.path.join(self.sbx.hooks, "review-size.sh")
        os.remove(fake)
        with open(fake, "w") as fh:
            fh.write('#!/bin/sh\necho \'{"raw":1,"filtered":1}\'\necho \'{"raw":2,"filtered":2}\'\n')
        os.chmod(fake, 0o755)
        self.assertNotIn("lines_raw", self.record(REVIEW_BASE=self.main_sha()))


class RelativeConfigTests(unittest.TestCase):
    def test_diff_relative_config_never_narrows_the_count(self):
        """Under diff.relative=true, -C <subdir> would count only that subdir."""
        r = Repo(self)
        r.commit({"app/a.py": 10, "docs/b.md": 7})
        git(r.d, "config", "diff.relative", "true")
        p = subprocess.run(["bash", SCRIPT, "-C", os.path.join(r.d, "app"), "main"], env=ENV,
                           capture_output=True, text=True)
        self.assertEqual((p.returncode, p.stdout), (0, "17\n"), p.stderr)


    def test_submodule_config_never_hides_a_pointer_change(self):
        """diff.ignoreSubmodules=all would count a pointer-only commit as no change at all."""
        r = Repo(self)
        for pointer in ("1" * 40, "2" * 40):
            git(r.d, "update-index", "--add", "--cacheinfo", f"160000,{pointer},deps/lib")
            git(r.d, "commit", "-q", "-m", "pointer")
        git(r.d, "config", "diff.ignoreSubmodules", "all")
        j = r.json("HEAD~1..HEAD")
        self.assertEqual((j["raw"], [x["path"] for x in j["files"]]), (2, ["deps/lib"]))


class ContractDocTests(unittest.TestCase):
    def test_header_documents_the_stable_cli(self):
        with open(SCRIPT) as fh:
            head = fh.read(6000)
        for token in ("--json", "--raw", "--files", "-C", "--head", "shard_threshold", "over_cap",
                      "exit", ":(literal,exclude)", "repository root"):
            self.assertIn(token, head)

    def test_reviewer_prompts_points_at_the_helper(self):
        with open(os.path.join(REPO_ROOT, "playbooks", "deep-review", "reviewer-prompts.md")) as fh:
            self.assertIn("review-size.sh", fh.read())


if __name__ == "__main__":
    unittest.main()
