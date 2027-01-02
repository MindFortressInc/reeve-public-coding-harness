"""PRlaunch trims every 300+ line PR before review, and again when review grows it."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HookSandbox, _GIT_ENV, run_hook_args  # noqa: E402
from test_review_size import Repo, git  # noqa: E402


class TrimCheckTest(unittest.TestCase):
    def setUp(self):
        self.r = Repo(self)
        self.sbx = HookSandbox()
        self.addCleanup(self.sbx.close)
        self.env = {**_GIT_ENV, "REVIEW_TARGET": "main"}

    def hook(self, name, *args, **env):
        rc, out, err = run_hook_args(self.sbx, name, args, cwd=self.r.d, extra_env={**self.env, **env})
        return rc, out + err

    def tc(self, *args, **env):
        return self.hook("trim-check.sh", *args, **env)

    def record(self, gate, **env):
        return self.hook("prlaunch-gate.sh", "record", gate, **env)

    def rows(self, event):
        with open(os.path.join(self.sbx.claude, "automation-ledger.jsonl")) as fh:
            return [r for r in map(json.loads, fh) if r["event"] == event]

    def head(self):
        return git(self.r.d, "rev-parse", "HEAD")

    def test_a_400_line_branch_records_deep_review_only_after_a_trim_at_any_size(self):
        self.r.commit({"app/a.py": 350, "tests/test_a.py": 50})
        rc, out = self.record("deep_review")
        self.assertEqual(rc, 1, out)
        self.assertIn("400 filtered lines and no trim recorded", out)
        self.assertEqual(self.record("deep_review", REVIEW_TARGET="main...HEAD")[0], 1, "a range measures from its base")
        self.tc("round", "deep_review", "1")
        self.tc("round", "cr_cli", "1")
        pre = self.head()
        self.r.commit({"app/a.py": 300, "tests/test_a.py": 20})
        base = git(self.r.d, "rev-parse", "main")  # a commit-id range, measured at --before and at HEAD
        self.assertEqual(self.tc("trim", "1", "--before", pre, REVIEW_TARGET=base + "...HEAD")[0], 0)
        self.assertEqual(self.record("deep_review")[0], 0, "a trimmed PR passes at 320 lines")
        self.assertEqual(self.tc("trim", "1", "--skipped", "again")[0], 1, "one first trim")
        row = self.rows("trim")[0]
        self.assertEqual({k: row[k] for k in ("n", "head", "filtered_before", "filtered_after", "test_lines_before",
                                              "test_lines_after")}, {"n": 1, "head": self.head(),
                         "filtered_before": 400, "filtered_after": 320, "test_lines_before": 50,
                         "test_lines_after": 20})
        self.assertEqual(json.loads(self.tc("last")[1])["filtered_after"], 320)
        # the trim is the new baseline for size and rounds: +200 lines is the floor, a growth trim is always n:2
        self.r.commit({"app/a.py": 500})
        self.assertEqual(self.tc("round", "deep_review", "1")[0], 0)
        self.r.commit({"app/a.py": 501})
        self.assertEqual(self.tc("round", "deep_review", "1")[:1], (10,))
        self.assertEqual(self.tc("trim", "1", "--skipped", "mechanical")[0], 1)
        git(self.r.d, "push", "-q", "origin", "HEAD:main")  # merged; the branch name is then reused for a new PR
        git(self.r.d, "fetch", "-q")
        git(self.r.d, "reset", "-q", "--hard", "origin/main")
        self.r.commit({"app/b.py": 400})
        self.assertIn("400 filtered lines and no trim recorded", self.record("deep_review")[1])
        self.assertEqual(self.tc("last")[1], "", "nor is its trim this PR's")
        git(self.r.d, "remote", "set-head", "origin", "-d")
        self.assertEqual(self.tc("last")[1], "", "with no origin/HEAD either")

    def test_a_branch_at_main_that_targets_a_release_branch_keeps_its_own_trim(self):
        git(self.r.d, "push", "-q", "origin", "HEAD:release")
        self.r.commit({"app/a.py": 400})
        git(self.r.d, "push", "-q", "origin", "HEAD:main")
        git(self.r.d, "fetch", "-q")
        self.assertEqual(self.tc("trim", "1", "--skipped", "generated", REVIEW_TARGET="release")[0], 0)
        rc, out = self.record("deep_review", REVIEW_TARGET="release")
        self.assertEqual(rc, 0, out)

    def test_growth_past_the_limit_stops_patching_until_a_second_trim(self):
        self.r.commit({"app/a.py": 1000})
        first = self.head()
        self.assertEqual(self.tc("round", "deep_review", "2")[0], 0)
        self.r.commit({"app/a.py": 1250})  # +25% is the limit over 800 lines, not past it
        self.assertEqual(self.tc("round", "deep_review", "0")[0], 0)
        self.r.commit({"app/a.py": 1251})
        rc, out = self.tc("round", "deep_review", "1")
        self.assertEqual(rc, 10, out)
        self.assertIn("grew from 1000 to 1251", out)
        self.assertEqual(self.tc("trim", "2", "--before", first)[0], 1, "nothing committed since the due round")
        self.r.commit({"app/a.py": 1250})  # a one-line cut after the due round never clears it
        for gate in ("deep_review", "cr_cli"):
            rc, out = self.record(gate)
            self.assertEqual(rc, 1, out)
            self.assertIn("trim-check.sh trim 2 --before <pre-trim head>", out)
        self.assertEqual(self.tc("trim", "1", "--before", first, "--skipped", "mechanical")[0], 1, "growth is n:2")
        self.assertEqual(self.tc("trim", "2", "--skipped", "explained in the commit")[0], 1,
                         "an explanation alone never clears a 300+ line growth trim")
        pre = self.head()
        rc, out = self.tc("trim", "2", "--before", pre)
        self.assertEqual(rc, 1, out)
        self.assertIn("git commit --allow-empty", out, "a trim that rightly cuts nothing commits empty")
        self.r.commit({"app/a.py": 1260})  # back to the pre-review version, fixes and tests ported: no net cut
        self.assertEqual(self.tc("trim", "2", "--before", pre)[0], 0)
        self.assertEqual(self.record("cr_cli")[0], 0)
        self.assertTrue(self.rows("trim")[-1]["over_bar"], "1260 is over the 1000-line baseline + 10%")
        self.assertEqual(set(self.rows("review_round")[0]) - {"ts"},
                         {"event", "skill", "repo", "branch", "gate", "head", "lines_raw", "lines_filtered",
                          "findings"})

    def test_under_300_a_third_round_skips_the_trim_run_and_still_records(self):
        with open(os.path.join(self.sbx.claude, "automation-ledger.jsonl"), "a") as fh:
            for repo, branch, i in [("origin", "other", i) for i in range(3)] + [("elsewhere", "feature", 0)] * 3:
                fh.write(json.dumps({"event": "review_round", "repo": repo, "branch": branch, "gate": "cr_cli",
                                     "head": str(i), "findings": 1}, separators=(",", ":")) + "\n")
        self.r.commit({"app/a.py": 100})
        self.assertEqual(self.tc("trim", "2", "--skipped", "under 300 lines")[0], 1, "no second trim is due")
        self.tc("round", "deep_review", "3")
        self.assertEqual(self.tc("round", "deep_review", "3")[0], 0, "the same head and gate is one round")
        self.r.commit({"app/b.py": 5})
        self.tc("round", "deep_review", "2")
        self.assertEqual(self.tc("round", "cr_cli", "0")[0], 0, "a round that found nothing")
        self.r.commit({"app/c.py": 5})
        self.assertEqual(self.tc("round", "cr_cli", "1")[0], 10)
        self.assertEqual(self.record("cr_cli")[0], 1)
        self.assertEqual(self.tc("trim", "2", "--skipped", "under 300 lines")[0], 0)
        self.assertEqual(self.record("cr_cli")[0], 0)
        self.r.commit({"app/d.py": 5})
        self.assertEqual(self.tc("round", "cr_cli", "1")[0], 0, "there is no third trim")
        self.r.commit({"app/e.py": 185})  # 300 lines, +200 is not growth: only the rounds before the skip count
        self.assertEqual(self.tc("round", "cr_cli", "1")[0], 10, "a skipped n:2 stops counting at 300 lines")

    def test_a_malformed_ledger_row_is_skipped_not_a_crash_that_passes_the_gate(self):
        self.r.commit({"app/a.py": 400})
        self.tc("round", "deep_review", "1")
        pre = self.head()
        self.r.commit({"app/a.py": 320})
        self.assertEqual(self.tc("trim", "1", "--before", pre)[0], 0)
        self.r.commit({"app/a.py": 600})
        row = self.rows("review_round")[0]
        with open(os.path.join(self.sbx.claude, "automation-ledger.jsonl"), "a") as fh:
            for bad in ({"lines_filtered": None}, {"lines_filtered": "x"}, {"findings": "x"}, {"head": "a\u0000"}):
                fh.write(json.dumps({**row, **bad}, separators=(",", ":")) + "\n")
        rc, out = self.record("deep_review")
        self.assertEqual(rc, 1, out)
        self.assertIn("grew from 320 to 600", out)

    def test_a_size_it_cannot_measure_never_blocks(self):
        self.r.commit({"app/a.py": 400})
        self.assertEqual(self.record("deep_review", REVIEW_TARGET="no-such-branch")[0], 0)
        self.assertEqual(self.tc("trim", "1", REVIEW_TARGET="no-such-branch")[0], 3)
        for gate in ("deep_review", "cr_cli"):
            rc, out = self.tc("round", gate, "1", REVIEW_TARGET="no-such-branch")
            self.assertEqual(rc, 0, out)


if __name__ == "__main__":
    unittest.main()
