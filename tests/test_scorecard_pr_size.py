#!/usr/bin/env python3
"""Tests for scorecard.py's "PR size" section."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
spec = importlib.util.spec_from_file_location("scorecard_pr_size_under_test",
                                              os.path.join(REPO_ROOT, "skills", "scorecard", "scorecard.py"))
assert spec and spec.loader
scorecard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scorecard)


def trim(branch, before, after, ts="2026-12-20T00:00:00Z", **kw):
    return dict({"event": "trim", "skill": "prlaunch", "repo": "config", "branch": branch, "n": 1,
                 "filtered_before": before, "filtered_after": after, "ts": ts}, **kw)


class PrSizeTests(unittest.TestCase):
    def test_growth_shrank_and_untrimmed(self):
        prs = {
            ("acme/config", 1): {"head": "big-trimmed", "raw": 900, "commits": [
                ["DEV-1: build it", 500, 0, 1],
                ["Merge main into DEV-1", 9000, 4000, 2],         # merges count nowhere
                ["DEV-1: deep-review fixes: guard the input", 60, 10, 1],
                ["fix(CR PR #1): drop the dead branch", 5, 45, 1],  # made the PR smaller
                ["trim: back to the pre-review version", 0, 0, 1],  # a trim is not a review commit
                ["DEV-1: second trim of the review fixes", 2, 33, 1],  # ...even when it names the review
            ]},
            ("acme/api-service", 2): {"head": "big-untrimmed", "raw": 400, "commits": [
                ["DEV-2: build it", 300, 0, 1],
                ["DEV-2: CR CLI pass 2 - tighten", 30, 0, 1],
            ]},
            ("acme/api-service", 3): {"head": "small", "raw": 50, "commits": [
                ["DEV-3: review wall demo", 50, 0, 1]]},                # a feature named "review wall" is build
            ("acme/api-service", 4): None,  # unread: counted as merged, not read
        }
        rows = [trim("big-trimmed", 900, 500, skipped="mechanical"),  # the gate takes a skipped trim too
                {"event": "review_round", "skill": "prlaunch", "repo": "api-service", "branch": "small",
                 "lines_filtered": 320}]  # filtered size beats GitHub's raw 50
        got = scorecard.pr_size(prs, rows)
        # review net = (60-10) + (5-45) + 30 = 40 over build net 500 + (2-33) + 300 + 50 = 819
        self.assertEqual(got, {"merged": 4, "read": 3, "growth_pct": 4.9, "shrank_pct": 33.3,
                               "untrimmed": 2, "untrimmed_refs": ["api-service#2", "api-service#3"]})

    def test_trims_and_merged_prs_from_the_window(self):
        rows = [trim("a", 900, 500), trim("b", 400, 380), trim("c", 300, 250),
                trim("d", 350, 350, skipped="under 300"),
                {"skill": "babysit", "event": "merge_deploy", "ts": "2026-12-20T00:00:00Z",
                 "prs": ["config#5", "Acme/config#5", "api-service#9,ci-tools#3", "Other/lib#4", "junk"]}]
        agg = scorecard.aggregate(rows)["size"]
        self.assertEqual((agg["trims"], agg["lines_cut"], agg["median_cut"]), (3, 470, 50))
        self.assertEqual(scorecard.merged_prs(rows, "acme"),
                         [("acme/api-service", 9), ("acme/ci-tools", 3), ("acme/config", 5), ("other/lib", 4)])
        # No default owner: a bare repo name is left out, never guessed.
        self.assertEqual(scorecard.merged_prs(rows), [("acme/config", 5), ("other/lib", 4)])

    def test_fetch_pages_commits_and_the_cache_keeps_each_read(self):
        def page(nodes, more):
            pr = {"headRefName": "b", "additions": 7, "deletions": 1, "commits": {
                "nodes": [{"commit": {"messageHeadline": h, "additions": 1, "deletions": 0,
                                      "parents": {"totalCount": 1}}} for h in nodes],
                "pageInfo": {"hasNextPage": more, "endCursor": "c1"}}}
            return mock.Mock(stdout=json.dumps({"data": {"repository": {"pullRequest": pr}}}))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(
                scorecard.subprocess, "run", side_effect=[page(["one"], True), page(["two"], False)]) as run:
            cache = os.path.join(d, "c.jsonl")
            first = scorecard.read_prs([("o/r", 1)], cache)
            again = scorecard.read_prs([("o/r", 1)], cache)  # from the cache: no third gh call
        self.assertEqual(run.call_count, 2)
        self.assertIn("after=c1", run.call_args_list[1].args[0])
        self.assertEqual(first, again)
        self.assertEqual(first[("o/r", 1)], {"head": "b", "raw": 8, "commits": [["one", 1, 0, 1], ["two", 1, 0, 1]]})

    def test_an_undefined_ratio_is_unavailable_not_zero(self):
        prs = {("o/r", 1): {"head": "b", "raw": 200, "commits": [["DEV-1: rewrite", 100, 100, 1]]}}
        got = scorecard.pr_size(prs, [])
        self.assertEqual((got["read"], got["growth_pct"], got["shrank_pct"]), (1, None, None))
        cur, prev = scorecard.aggregate([]), scorecard.aggregate([])
        cur["size"].update(got)
        text = scorecard.render(cur, prev, None, 0, 0, 7, [], scorecard.datetime.now(scorecard.timezone.utc))
        self.assertIn("| PR size | lines review added, % of build lines (target ≤10) | — | — | — |", text)
        self.assertIn("| PR size | median cut per trim | — | — | — |", text)  # no trim ran

    def test_a_repeated_cursor_ends_the_paging(self):
        pr = {"headRefName": "b", "additions": 1, "deletions": 0, "commits": {
            "nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}
        same = mock.Mock(stdout=json.dumps({"data": {"repository": {"pullRequest": pr}}}))
        with mock.patch.object(scorecard.subprocess, "run", side_effect=[same, same, same]) as run:
            self.assertIsNone(scorecard.fetch_pr("o/r", 1))  # partial: left unread, so not cached
        self.assertEqual(run.call_count, 2)

    def test_bare_names_with_no_owner_are_counted_not_hidden(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = os.path.join(d, "ledger.jsonl")
            with open(ledger, "w") as fh:
                fh.write(json.dumps({"skill": "babysit", "event": "merge_deploy", "ts": "2026-12-20T00:00:00Z",
                                     "prs": ["api-service#1"]}) + "\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(scorecard, "cleanup_depth", return_value=0), \
                    mock.patch.object(scorecard, "orphan_markers", return_value=0), \
                    mock.patch.object(scorecard, "stale_ops_count", return_value=None):
                scorecard.main(["--ledger", ledger, "--now", "2026-12-21T00:00:00Z", "--gh-owner", "",
                                "--pr-cache", os.path.join(d, "c.jsonl")])
        self.assertIn("0 of 0 PRs babysit merged", out.getvalue())
        self.assertIn("1 bare-name PR(s) left out: set --gh-owner", out.getvalue())

    def test_a_null_commit_or_an_unwritable_cache_never_stops_the_report(self):
        def reply(nodes):
            pr = {"headRefName": "b", "additions": 7, "deletions": 1,
                  "commits": {"nodes": nodes, "pageInfo": {"hasNextPage": False, "endCursor": None}}}
            return mock.Mock(stdout=json.dumps({"data": {"repository": {"pullRequest": pr}}}))
        with tempfile.TemporaryDirectory() as d, contextlib.redirect_stderr(io.StringIO()) as err, mock.patch.object(
                scorecard.subprocess, "run", side_effect=[reply([None]), reply(None), reply([])]):
            got = scorecard.read_prs([("o/r", 1), ("o/r", 2), ("o/r", 3)], os.path.join(d, "missing", "c.jsonl"))
        self.assertEqual(got, {("o/r", 1): None, ("o/r", 2): None, ("o/r", 3): {"head": "b", "raw": 8, "commits": []}})
        self.assertIn("o/r#3 not cached", err.getvalue())

    def test_section_renders_next_to_the_prior_week_and_skips_github_under_no_gh(self):
        with tempfile.TemporaryDirectory() as d:
            ledger = os.path.join(d, "ledger.jsonl")
            with open(ledger, "w") as fh:
                for r in (trim("a", 900, 500), trim("b", 400, 380, ts="2026-12-12T00:00:00Z")):
                    fh.write(json.dumps(r) + "\n")
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(scorecard, "cleanup_depth", return_value=0), \
                    mock.patch.object(scorecard, "orphan_markers", return_value=0):  # never the real ~/.claude
                scorecard.main(["--ledger", ledger, "--now", "2026-12-21T00:00:00Z", "--no-gh"])
        text = out.getvalue()
        self.assertIn("| PR size | lines cut by trims | 400 | 20 | +1900% |", text)
        self.assertIn("merged-PR numbers: _skipped (--no-gh)_", text)


if __name__ == "__main__":
    unittest.main()
