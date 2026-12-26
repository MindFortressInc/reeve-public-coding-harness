#!/usr/bin/env python3
"""Regression tests for cr-parity.py (the parity scoreboard).

PRlaunch runs deep-review first and requires it clean before the CodeRabbit CLI,
so a CR CLI finding recorded on a branch AFTER its first deep-review is a miss
by construction. cr-parity.py turns the automation ledger's `gate_findings`
rows into that miss rate, per ISO week and per repo x class.

Each test pins a property the ad-hoc measurement had to get right:
  test_a_worktree_suffix_folds_into_repo     .dev-NNNN / -devNNNN are one repo
  test_b_cr_before_deep_review_is_not_escape  t0 is the first deep_review
  test_c_repeated_cr_runs_dedupe             same (file, title[:80]) counts once
  test_d_smoke_rows_never_count              both smoke shapes are excluded
  test_e_uncovered_branch_is_unknown_not_clean   the coverage discipline
  test_f_weekly_rates_use_covered_denominator    the number that reproduces W41
  test_g_severity_folds_to_major_plus        MAJOR / HIGH / major/high
  test_h_classifier_is_deterministic_with_other  no LLM; `other` is explicit
  test_i_every_class_reported_even_at_zero   no class silently absent
  test_j_cli_reports_coverage_other_and_bar  stated every run
  test_k_absent_ledger_is_no_data            never a traceback; --json stays JSON
  test_l_cr_only_ledger_still_reports_cr_only  CR-only rows are not "no data"

SizeDriverTests pin the s1 rate, size x era and driver x era tables;
SizesFetchTests pin hooks/cr-parity-sizes.py, the networked cache fill.
"""
import contextlib
import importlib.util
import io
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
SCRIPT = os.path.join(REPO_ROOT, "hooks", "cr-parity.py")


def _load():
    spec = importlib.util.spec_from_file_location("cr_parity_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cp = _load()


def row(gate, ts, findings, repo="api-service", branch="me/dev-1-x", **extra):
    return {"event": "gate_findings", "skill": "prlaunch", "repo": repo,
            "branch": branch, "gate": gate, "sha": "abc",
            "findings_count": len(findings), "findings": findings, "ts": ts, **extra}


def f(title, sev="major", file="api/x.py", disp="fixed"):
    return {"severity": sev, "file": file, "title": title, "disposition": disp}


class ParityTests(unittest.TestCase):
    def test_a_worktree_suffix_folds_into_repo(self):
        self.assertEqual(cp.norm_repo("config-repo.dev-7452"), "config-repo")
        self.assertEqual(cp.norm_repo("api-service-dev9278"), "api-service")
        self.assertEqual(cp.norm_repo("web-app"), "web-app")
        recs = [row("deep_review", "2026-10-06T00:00:00Z", [], repo="config-repo.dev-1"),
                row("cr_cli", "2026-10-06T01:00:00Z", [f("Guard None")], repo="config-repo")]
        b = cp.branches(recs)
        self.assertEqual(list(b), [("config-repo", "me/dev-1-x")])
        self.assertTrue(b[("config-repo", "me/dev-1-x")]["covered"])

    def test_b_cr_before_deep_review_is_not_escape(self):
        recs = [row("cr_cli", "2026-10-06T00:00:00Z", [f("early finding")]),
                row("deep_review", "2026-10-06T01:00:00Z", [f("dr", sev="HIGH")]),
                row("deep_review", "2026-10-06T05:00:00Z", []),
                row("cr_cli", "2026-10-06T02:00:00Z", [f("late finding")])]
        b = cp.branches(recs)[("api-service", "me/dev-1-x")]
        self.assertEqual([e["title"] for e in b["esc"].values()], ["late finding"])
        self.assertEqual(b["t0"].isoformat(), "2026-10-06T01:00:00+00:00")

    def test_c_repeated_cr_runs_dedupe(self):
        recs = [row("deep_review", "2026-10-06T00:00:00Z", []),
                row("cr_cli", "2026-10-06T01:00:00Z", [f("X" * 90 + "a")]),
                row("cr_cli", "2026-10-06T02:00:00Z", [f("X" * 90 + "b"),
                                                       f("X" * 90, file="api/y.py")])]
        b = cp.branches(recs)[("api-service", "me/dev-1-x")]
        self.assertEqual(len(b["esc"]), 2)

    def test_d_smoke_rows_never_count(self):
        recs = [row("deep_review", "2026-10-06T00:00:00Z",
                    [f("smoke", disp="waived: smoke test"), f("real", sev="HIGH")]),
                row("cr_cli", "2026-10-06T01:00:00Z",
                    [f("Smoke"), f("anything", disp="waived: smoke test")])]
        b = cp.branches(recs)[("api-service", "me/dev-1-x")]
        self.assertEqual(len(b["dr"]), 1)
        self.assertEqual(len(b["esc"]), 0)
        self.assertTrue(b["covered"], "a CR run with only smoke rows still ran")

    def test_e_uncovered_branch_is_unknown_not_clean(self):
        recs = [row("deep_review", "2026-10-06T00:00:00Z", [], branch="a"),
                row("cr_cli", "2026-10-06T01:00:00Z", [], branch="a"),        # clean CR
                row("deep_review", "2026-10-06T00:00:00Z", [], branch="b"),   # never CR'd
                row("cr_cli", "2026-10-05T00:00:00Z", [f("x")], branch="c"),  # CR only
                row("deep_review", "2026-10-07T00:00:00Z", [], branch="d"),
                row("cr_cli", "2026-10-06T00:00:00Z", [f("x")], branch="d")]  # CR before t0
        b = cp.branches(recs)
        self.assertTrue(b[("api-service", "a")]["covered"])
        self.assertFalse(b[("api-service", "b")]["covered"])
        self.assertFalse(b[("api-service", "d")]["covered"])
        self.assertIsNone(b[("api-service", "c")]["t0"])
        wk = cp.weekly(b)
        self.assertEqual(len(wk), 1)
        w = wk[0]
        self.assertEqual((w["deep_reviewed"], w["covered"]), (3, 1))
        self.assertEqual(w["with_escape_pct"], 0.0)
        self.assertEqual(cp.coverage(b), {"deep_reviewed": 3, "covered": 1,
                                          "coverage_pct": 1 / 3, "cr_only": 1})

    def test_f_weekly_rates_use_covered_denominator(self):
        recs = []
        for i, esc in enumerate([[f("a", "critical"), f("b", "minor", disp="waived: fp")],
                                 [f("c", "MAJOR", disp="ticket EX-9")],
                                 [], None]):
            br = f"b{i}"
            recs.append(row("deep_review", "2026-10-06T00:00:00Z",
                            [f(f"dr{i}", sev="HIGH")], branch=br))
            if esc is not None:
                recs.append(row("cr_cli", "2026-10-06T01:00:00Z", esc, branch=br))
        recs.append(row("deep_review", "2026-09-29T00:00:00Z", [], branch="old"))
        wk = {w["week"]: w for w in cp.weekly(cp.branches(recs))}
        self.assertEqual(sorted(wk), ["2026-W40", "2026-W41"])
        w = wk["2026-W41"]
        self.assertEqual(w["deep_reviewed"], 4)
        self.assertEqual(w["covered"], 3)
        self.assertAlmostEqual(w["with_escape_pct"], 2 / 3)
        self.assertAlmostEqual(w["escapes_per_branch"], 1.0)
        self.assertAlmostEqual(w["major_per_branch"], 2 / 3)
        self.assertAlmostEqual(w["dr_per_branch"], 1.0)
        self.assertEqual(w["disposition"], {"fixed": 1, "waived": 1, "ticket": 1, "none": 0})
        self.assertEqual(wk["2026-W40"]["covered"], 0)
        self.assertIsNone(wk["2026-W40"]["with_escape_pct"])

    def test_g_severity_folds_to_major_plus(self):
        for s in ("critical", "CRITICAL", "major", "MAJOR", "HIGH", "major/high"):
            self.assertTrue(cp.major_plus(s), s)
        for s in ("minor", "MEDIUM", "LOW", "trivial", "minor/major", None, "batch"):
            self.assertFalse(cp.major_plus(s), s)
        self.assertEqual(cp.norm_sev("major/minor (recurring)"), "major")

    def test_h_classifier_is_deterministic_with_other(self):
        cases = [
            ("api/routers/auth.py", "/auth/validate-app still selects inactive membership",
             "authz_trust"),
            ("api/log.py", "Raw email address written to logs", "secret_pii_consent"),
            ("alembic/versions/0123_x.py", "downgrade drops the column", "migration_backfill"),
            (".github/workflows/ci.yml", "pin the action to a sha", "ci_runner"),
            ("tests/test_x.py", "test never asserts the result", "test_fixtures"),
            ("api/jobs.py", "Race: two workers claim the same job", "concurrency_stale"),
            ("api/svc.py", "blocking call inside async handler stalls the event loop",
             "async_session"),
            ("api/svc.py", "exception swallowed, lease never released", "error_path"),
            ("api/q.py", "unbounded limit parameter allows huge query", "input_bounds"),
            ("src/components/Panel.tsx", "button stays disabled after reset", "frontend_ui"),
            ("api/x.py", "zzz qqq", "other"),
        ]
        for file, title, want in cases:
            self.assertEqual(cp.classify(file, title), want, (file, title))
            self.assertEqual(cp.classify(file, title), cp.classify(file, title))
        self.assertEqual(cp.CLASSES[-1], "other")
        self.assertEqual(len(set(cp.CLASSES)), len(cp.CLASSES))

    def test_i_every_class_reported_even_at_zero(self):
        recs = [row("deep_review", "2026-10-06T00:00:00Z",
                    [f("Race: two workers claim the same job", sev="HIGH")]),
                row("cr_cli", "2026-10-06T01:00:00Z",
                    [f("Race on retry", sev="major"), f("zzz", sev="major"),
                     f("nit wording", sev="minor")])]
        rows = cp.class_table(cp.branches(recs))
        got = {(r["repo"], r["class"]): r for r in rows}
        for repo in ("ALL", "api-service"):
            for c in cp.CLASSES:
                self.assertIn((repo, c), got)
        race = got[("ALL", "concurrency_stale")]
        self.assertEqual((race["caught"], race["misses"], race["n"]), (1, 1, 2))
        self.assertAlmostEqual(race["miss_rate"], 0.5)
        self.assertEqual(got[("ALL", "other")]["misses"], 1)
        zero = got[("ALL", "migration_backfill")]
        self.assertEqual((zero["misses"], zero["n"]), (0, 0))
        self.assertIsNone(zero["miss_rate"])

    def _ledger(self, recs):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False)
        for r in recs:
            tmp.write(json.dumps(r) + "\n")
        tmp.write("not-json\n")
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        return tmp.name

    def test_j_cli_reports_coverage_other_and_bar(self):
        path = self._ledger([
            row("deep_review", "2026-10-06T00:00:00Z", [f("dr", sev="HIGH")]),
            row("cr_cli", "2026-10-06T01:00:00Z", [f("zzz"), f("Race on retry")]),
            row("deep_review", "2026-10-06T00:00:00Z", [], branch="uncovered"),
            {"event": "unit", "skill": "prlaunch", "ts": "2026-10-06T00:00:00Z"},
        ])
        p = subprocess.run([sys.executable, SCRIPT, "--ledger", path,
                            "--since", "2026-10-01"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        out = p.stdout
        self.assertIn("2026-W41", out)
        self.assertIn("coverage: 1 of 2 deep-reviewed branches (50%)", out)
        self.assertIn("other (unclassified): 1 of 2 major+ misses (50%)", out)
        self.assertIn("proposed CR-deprecation bar", out)
        self.assertIn("informational", out)
        self.assertIn("parity statement", out)

        p = subprocess.run([sys.executable, SCRIPT, "--ledger", path, "--json",
                            "--since", "2026-10-01"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["coverage"]["covered"], 1)
        self.assertEqual(doc["weekly"][0]["week"], "2026-W41")
        self.assertEqual(len([r for r in doc["classes"] if r["repo"] == "ALL"]),
                         len(cp.CLASSES))

    def test_k_absent_ledger_is_no_data(self):
        p = subprocess.run([sys.executable, SCRIPT, "--ledger", "/no/such/ledger.jsonl"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("no data", p.stdout)

        p = subprocess.run([sys.executable, SCRIPT, "--ledger", "/no/such/ledger.jsonl",
                            "--json"], capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual((doc["weekly"], doc["coverage"]["deep_reviewed"]), ([], 0))

    def test_l_cr_only_ledger_still_reports_cr_only(self):
        path = self._ledger([row("cr_cli", "2026-10-06T01:00:00Z", [f("zzz")])])
        p = subprocess.run([sys.executable, SCRIPT, "--ledger", path],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("1 CR-reviewed branch(es) carry no deep-review stamp", p.stdout)
        p = subprocess.run([sys.executable, SCRIPT, "--ledger", path, "--json"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["coverage"]["cr_only"], 1)


class SizeDriverTests(unittest.TestCase):
    def _ledger(self, recs):
        return ParityTests._ledger(self, recs)

    def _cache(self, doc):
        tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        json.dump(doc, tmp)
        tmp.close()
        self.addCleanup(os.unlink, tmp.name)
        return tmp.name

    def test_m_size_bucket_edges(self):
        got = [cp.size_bucket(n) for n in (199, 200, 799, 800, 2000, 2001, None)]
        self.assertEqual(got, ["<200", "200-799", "200-799", "800-2000", "800-2000", ">2000", "unknown"])

    def test_n_stamp1_rate_counts_only_the_first_cr_stamp(self):
        recs = [row("cr_cli", "2026-11-10T00:00:00Z", [f("before t0")]),
                row("deep_review", "2026-11-10T01:00:00Z", []),
                row("cr_cli", "2026-11-10T02:00:00Z", [f("A"), f("minor", sev="minor")]),
                row("cr_cli", "2026-11-10T03:00:00Z", [f("B"), f("A")])]
        v = cp.branches(recs)[("api-service", "me/dev-1-x")]
        self.assertEqual(sorted(e["title"] for e in v["stamp1"].values()), ["A", "minor"])
        self.assertEqual(sorted(e["title"] for e in v["esc"].values()), ["A", "B", "minor"])
        r = cp._rates([v])
        self.assertEqual((r["stamp1_major_per_branch"], r["major_per_branch"]), (1.0, 2.0))

    def test_u2_two_findings_sharing_a_title_prefix_in_one_stamp_stay_two(self):
        """Same file, same first 80 title characters, different lines: two defects.
        A later stamp repeating one of them folds onto it, and s1 still never exceeds every stamp."""
        head = "x" * 80
        def h(line, tail):
            return {"severity": "major", "file": "api/x.py", "line": line, "title": head + tail, "disposition": "fixed"}
        recs = [row("deep_review", "2026-11-10T01:00:00Z", []),
                row("cr_cli", "2026-11-10T02:00:00Z", [h(10, " race"), h(90, " leak"), h(10, " race")]),
                row("cr_cli", "2026-11-10T03:00:00Z", [h(12, " race (reworded)")])]
        v = cp.branches(recs)[("api-service", "me/dev-1-x")]
        self.assertEqual((len(v["stamp1"]), len(v["esc"])), (2, 2))
        r = cp._rates([v])
        self.assertEqual((r["stamp1_major_per_branch"], r["major_per_branch"]), (2.0, 2.0))

    def test_o_size_is_the_first_deep_review_rows_stamp(self):
        recs = [row("deep_review", "2026-11-10T01:00:00Z", [], lines_filtered=900),
                row("deep_review", "2026-11-10T05:00:00Z", [], lines_filtered=1200),
                row("cr_cli", "2026-11-10T02:00:00Z", [], lines_filtered=1500)]
        self.assertEqual(cp.branches(recs)[("api-service", "me/dev-1-x")]["lines"], {"raw": None, "filtered": 900})
        recs[0] = row("deep_review", "2026-11-10T01:00:00Z", [])
        self.assertIsNone(cp.branches(recs)[("api-service", "me/dev-1-x")]["lines"]["filtered"],
                          "a later review's size is not this one's")

    def test_a_worktree_label_is_folded_once(self):
        """widget-dev42.dev-1 is the widget-dev42 repo; folding twice would make it widget."""
        b = cp.branches([row("deep_review", "2026-11-10T01:00:00Z", [], repo="widget-dev42.dev-1")])
        self.assertEqual(list(b), [("widget-dev42", "me/dev-1-x")])
        cp.apply_sizes(b, {"widget-dev42": [{"headRefName": "me/dev-1-x", "number": 5, "additions": 3,
                                              "deletions": 1}]}, [])
        self.assertEqual(b[("widget-dev42", "me/dev-1-x")]["pr"], 5)

    def test_p_sizes_cache_fills_raw_never_filtered(self):
        recs = [row("deep_review", "2026-11-10T01:00:00Z", []),
                row("cr_cli", "2026-11-10T02:00:00Z", []),
                row("deep_review", "2026-11-10T01:00:00Z", [], branch="b2", lines_raw=10,
                    lines_filtered=8)]
        b = cp.branches(recs)
        cache = {"api-service": [
            {"headRefName": "me/dev-1-x", "number": 5, "additions": 1500, "deletions": 600},
            {"headRefName": "b2", "number": 6, "additions": 999, "deletions": 0}]}
        cp.apply_sizes(b, cache, [])
        self.assertEqual(b[("api-service", "me/dev-1-x")]["lines"],
                         {"raw": 2100, "filtered": None})
        self.assertEqual(b[("api-service", "b2")]["lines"], {"raw": 999, "filtered": 8},
                         "raw is one measurement (GitHub's), never the local stamp")
        self.assertEqual(b[("api-service", "me/dev-1-x")]["pr"], 5)

    def test_p2_a_reused_branch_name_takes_the_pr_its_first_review_belongs_to(self):
        cache = {"api-service": [
            {"headRefName": "feat", "number": 20, "additions": 4000, "deletions": 0,
             "createdAt": "2026-11-20T00:00:00Z"},
            {"headRefName": "feat", "number": 10, "additions": 120, "deletions": 0,
             "createdAt": "2026-11-01T03:00:00Z"}]}
        b = cp.branches([row("deep_review", "2026-11-01T01:00:00Z", [], branch="feat")])
        cp.apply_sizes(b, cache, [])
        self.assertEqual((b[("api-service", "feat")]["pr"], b[("api-service", "feat")]["lines"]["raw"]),
                         (10, 120), "deep-review runs before PRlaunch opens the PR: the first PR after t0")
        b = cp.branches([row("deep_review", "2026-11-19T01:00:00Z", [], branch="feat")])
        cp.apply_sizes(b, cache, [])
        self.assertEqual(b[("api-service", "feat")]["pr"], 20)
        b = cp.branches([row("deep_review", "2026-12-01T01:00:00Z", [], branch="feat")])
        cp.apply_sizes(b, cache, [])
        self.assertEqual(b[("api-service", "feat")]["pr"], 20, "none after t0: the latest before it")

    def test_p9_a_later_prs_stamps_never_land_in_the_picked_prs_size_or_driver(self):
        cache = {"api-service": [
            {"headRefName": "feat", "number": 5, "additions": 100, "deletions": 0,
             "createdAt": "2026-11-10T03:00:00Z"},
            {"headRefName": "feat", "number": 30, "additions": 5000, "deletions": 0,
             "createdAt": "2026-11-20T03:00:00Z"}]}
        pr5 = [row("deep_review", "2026-11-10T01:00:00Z", [], branch="feat", driver="execute"),
               row("cr_cli", "2026-11-10T02:00:00Z", [], branch="feat")]
        pr30 = [row("deep_review", "2026-11-20T01:00:00Z", [], branch="feat", driver="bulldozer"),
                row("cr_cli", "2026-11-20T02:00:00Z", [f("PR 30's major")], branch="feat")]
        eras = cp.parse_eras("2026-11-09")
        b = cp.apply_sizes(cp.branches(pr5 + pr30), cache, [])
        self.assertEqual(sum(r["branches"] for r in cp.size_table(b, "raw", eras) if r["bucket"] == "ALL"), 0,
                         "PR 30's stamps share the name: no per-PR size row may hold them")
        self.assertEqual(cp.driver_table(b, eras), [])
        self.assertEqual(cp._rates(list(b.values()))["major_per_branch"], 1.0, "branch-level rates keep it")
        b = cp.apply_sizes(cp.branches(pr5), cache, [])
        xs = {r["bucket"]: r["branches"] for r in cp.size_table(b, "raw", eras) if r["era"] == ">=2026-11-09"}
        self.assertEqual((xs["<200"], len(cp.driver_table(b, eras))), (1, 1),
                         "no stamp after PR 5 opened: nothing to split, PR 5 keeps its row")
        b = cp.apply_sizes(cp.branches(pr30), cache, [])
        self.assertEqual(b[("api-service", "feat")]["pr"], 30)
        self.assertEqual(len(cp.driver_table(b, eras)), 1, "the newest PR has no later PR to leak from")

    def test_p9b_a_pr_open_at_the_first_stamp_owns_it(self):
        """PR 5 opened with no stamp the ledger kept; its first review lands while it is open, before PR 30
        reuses the name. closedAt places that review in PR 5's life, so PR 5 keeps its size and is not mixed."""
        cache = {"api-service": [
            {"headRefName": "feat", "number": 5, "additions": 100, "deletions": 0,
             "createdAt": "2026-11-10T03:00:00Z", "closedAt": "2026-11-15T00:00:00Z"},
            {"headRefName": "feat", "number": 30, "additions": 5000, "deletions": 0,
             "createdAt": "2026-11-20T03:00:00Z", "closedAt": None}]}
        recs = [row("deep_review", "2026-11-12T01:00:00Z", [], branch="feat"),
                row("cr_cli", "2026-11-12T02:00:00Z", [], branch="feat")]
        v = cp.apply_sizes(cp.branches(recs), cache, [])[("api-service", "feat")]
        self.assertEqual((v["pr"], v["lines"]["raw"], v["mixed"]), (5, 100, False))
        legacy = {"api-service": [{k: x for k, x in p.items() if k != "closedAt"}
                                     for p in cache["api-service"]]}
        v = cp.apply_sizes(cp.branches(recs), legacy, [])[("api-service", "feat")]
        self.assertEqual(v["pr"], 30, "no closedAt cached: the PRlaunch rule (first PR after t0) stands")
        pre_open = [row("deep_review", "2026-11-18T01:00:00Z", [], branch="feat")]
        v = cp.apply_sizes(cp.branches(pre_open), cache, [])[("api-service", "feat")]
        self.assertEqual(v["pr"], 30, "PR 5 had closed by then: the review is PR 30's, before it opened")
        self.assertTrue(cp._mixed(cache["api-service"], cache["api-service"][0],
                                  cp.parse_ts({"ts": "2026-11-16T00:00:00Z"})),
                        "a stamp after PR 5 closed may be PR 30's")

    def test_p9c_summary_only_findings_stay_distinct_across_stamps(self):
        """Two stamps, two different summary-only findings in one file: the later major is an escape too."""
        minor = {"severity": "minor", "file": "api/x.py", "summary": "naming nit", "disposition": "fixed"}
        major = {"severity": "major", "file": "api/x.py", "summary": "lost update on retry", "disposition": "fixed"}
        b = cp.branches([row("deep_review", "2026-11-10T00:00:00Z", []),
                         row("cr_cli", "2026-11-10T01:00:00Z", [minor]),
                         row("cr_cli", "2026-11-10T02:00:00Z", [major, dict(minor)])])
        esc = b[("api-service", "me/dev-1-x")]["esc"]
        self.assertEqual(sorted(x["summary"] for x in esc.values()), ["lost update on retry", "naming nit"],
                         "the repeated summary still folds")

    def test_p9d_a_repo_spelled_in_two_cases_is_one_branch(self):
        b = cp.branches([row("deep_review", "2026-11-10T00:00:00Z", [], repo="Demo", branch="feat"),
                         row("cr_cli", "2026-11-10T01:00:00Z", [f("x")], repo="demo", branch="feat")])
        self.assertEqual(list(b), [("Demo", "feat")], "the first spelling names the group")
        self.assertTrue(b[("Demo", "feat")]["covered"])

    def test_p9e_an_exact_title_claims_its_slot_before_a_prefix_match(self):
        """Stamp 2 lists major B before minor A under one 80-char title prefix: A keeps A's slot and B is the
        escape, whichever order the stamp lists them in. A reworded A still folds into A's slot."""
        stem = "x" * cp.TITLE_KEY
        a, b_ = f(stem + " naming nit", sev="minor"), f(stem + " lost update on retry")
        for second in ([b_, dict(a)], [dict(a), b_]):
            v = cp.branches([row("deep_review", "2026-11-10T00:00:00Z", []),
                             row("cr_cli", "2026-11-10T01:00:00Z", [a]),
                             row("cr_cli", "2026-11-10T02:00:00Z", second)])[("api-service", "me/dev-1-x")]
            self.assertEqual(sorted(x["title"][cp.TITLE_KEY:] for x in v["esc"].values()),
                             [" lost update on retry", " naming nit"], second)
            self.assertEqual(cp._rates([v])["major_per_branch"], 1.0)
        v = cp.branches([row("deep_review", "2026-11-10T00:00:00Z", []),
                         row("cr_cli", "2026-11-10T01:00:00Z", [a]),
                         row("cr_cli", "2026-11-10T02:00:00Z", [f(stem + " naming nitpick", sev="minor")])])
        self.assertEqual(len(v[("api-service", "me/dev-1-x")]["esc"]), 1, "wording drift still folds")

    def test_p9f_a_skipped_cr_run_is_never_the_first_stamp(self):
        """`record cr_cli --skipped` with an empty --findings attests no review: the completed review after it is
        the first stamp. A completed review that found nothing still is one."""
        recs = [row("deep_review", "2026-11-10T00:00:00Z", []),
                row("cr_cli", "2026-11-10T01:00:00Z", [], skipped="capacity"),
                row("cr_cli", "2026-11-10T02:00:00Z", [f("lost update")])]
        v = cp.branches(recs)[("api-service", "me/dev-1-x")]
        self.assertEqual((cp._stamp1_major([v]), v["covered"]), (1, True))
        v = cp.branches(recs[:2])[("api-service", "me/dev-1-x")]
        self.assertFalse(v["covered"], "a skip alone is no CR review")
        v = cp.branches([recs[0], row("cr_cli", "2026-11-10T01:00:00Z", []), recs[2]])[("api-service",
                                                                                          "me/dev-1-x")]
        self.assertEqual(cp._stamp1_major([v]), 0, "a clean review is the first stamp")

    def test_p9h_a_prefix_match_never_depends_on_listing_order(self):
        """One old minor slot, then a stamp with a reworded minor and a new major under the same title prefix: the
        minor is the old finding (same severity, or same line), the major is the escape, in either order."""
        stem = "x" * cp.TITLE_KEY
        for line in (None, 40):
            old = {**f(stem + " naming nit", sev="minor"), "line": line}
            minor = {**f(stem + " a naming nitpick", sev="minor"), "line": line}
            major = {**f(stem + " a lost update"), "line": 7}
            for second in ([minor, major], [major, minor], [{**major, "line": line}, minor]):
                v = cp.branches([row("deep_review", "2026-11-10T00:00:00Z", []),
                                 row("cr_cli", "2026-11-10T01:00:00Z", [old]),
                                 row("cr_cli", "2026-11-10T02:00:00Z", second)])[("api-service", "me/dev-1-x")]
                self.assertEqual((len(v["esc"]), cp._rates([v])["major_per_branch"]), (2, 1.0), second)

    def test_p9i_a_finding_listed_twice_in_a_stamp_counts_at_its_highest_severity(self):
        """A minor and a major copy of one finding: s1 counts that one major."""
        minor, major = f("lost update", sev="minor"), f("lost update")
        for stamp in ([minor, major], [major, minor]):
            v = cp.branches([row("deep_review", "2026-11-10T00:00:00Z", []),
                             row("cr_cli", "2026-11-10T01:00:00Z", stamp)])[("api-service", "me/dev-1-x")]
            self.assertEqual((cp._stamp1_major([v]), len(v["esc"])), (1, 1), stamp)

    def test_p5_a_forks_same_named_branch_is_never_the_reviewed_branch(self):
        fork = {"headRefName": "feat", "number": 4, "additions": 4000, "deletions": 0,
                "createdAt": "2026-11-01T02:00:00Z", "repo": "Org/api-service",
                "isCrossRepository": True, "headRepository": {"name": "api-service"},
                "headRepositoryOwner": {"login": "Forker"}}
        own = {"headRefName": "feat", "number": 5, "additions": 120, "deletions": 0,
               "createdAt": "2026-11-01T03:00:00Z", "repo": "Org/api-service",
               "isCrossRepository": False, "headRepository": {"name": "api-service"},
               "headRepositoryOwner": {"login": "Org"}}
        b = cp.branches([row("deep_review", "2026-11-01T01:00:00Z", [], branch="feat")])
        cp.apply_sizes(b, {"api-service": [fork, own]}, [])
        self.assertEqual((b[("api-service", "feat")]["pr"], b[("api-service", "feat")]["lines"]["raw"]),
                         (5, 120), "the fork's PR opened first, but its head is not this repo")
        self.assertTrue(cp._own_head({**fork, "headRepositoryOwner": {"login": "org"}}),
                        "a cross-repository row whose head is this repo still counts")

    def test_p6_the_cache_joins_on_a_case_insensitive_repo_name(self):
        b = cp.branches([row("deep_review", "2026-11-01T01:00:00Z", [], branch="feat")])
        cp.apply_sizes(b, {"Api-Service": [{"headRefName": "feat", "number": 5, "additions": 7,
                                               "deletions": 0}]},
                       [{"event": "unit", "skill": "prlaunch", "repo": "Org/API-service", "pr": 5,
                         "driver": "execute"}])
        v = b[("api-service", "feat")]
        self.assertEqual((v["pr"], v["lines"]["raw"], v["driver"]), (5, 7, "execute"))

    def test_p8_a_cache_repo_named_like_a_worktree_suffix_stays_its_own_repo(self):
        """The cache holds GitHub's literal names; only ledger labels fold a worktree suffix."""
        b = cp.branches([row("deep_review", "2026-11-01T01:00:00Z", [], repo="widget", branch="feat")])
        cp.apply_sizes(b, {"widget-dev42": [{"headRefName": "feat", "number": 5, "additions": 7,
                                             "deletions": 0}]}, [])
        self.assertEqual((b[("widget", "feat")]["pr"], b[("widget", "feat")]["lines"]["raw"]), (None, None),
                         "widget-dev42's PR is not widget's")
        b = cp.branches([row("deep_review", "2026-11-01T01:00:00Z", [], repo="widget-dev42", branch="feat")])
        cp.apply_sizes(b, {"Widget": [{"headRefName": "feat", "number": 6, "additions": 3, "deletions": 0}]}, [])
        self.assertEqual(b[("widget", "feat")]["pr"], 6, "a worktree label still folds onto its repo")

    def test_p7_a_malformed_pr_number_is_unknown_not_a_crash(self):
        self.assertEqual([cp._pr_num(x) for x in (5, "#5", "²", None)], [5, 5, None, None])
        b = cp.branches([row("deep_review", "2026-11-01T01:00:00Z", [], branch="feat")])
        cp.apply_sizes(b, {"api-service": [{"headRefName": "feat", "number": "²", "additions": 1,
                                               "deletions": 0}]}, [])
        self.assertIsNone(b[("api-service", "feat")]["pr"])

    def test_p3_a_malformed_sizes_cache_is_a_usage_error(self):
        path = self._ledger([row("deep_review", "2026-11-10T01:00:00Z", [])])
        for doc in ([1, 2], {"api-service": "x"}):
            p = subprocess.run([sys.executable, SCRIPT, "--ledger", path, "--sizes", self._cache(doc)],
                               capture_output=True, text=True, timeout=30)
            self.assertEqual(p.returncode, 2, p.stderr)
            self.assertNotIn("Traceback", p.stderr)

    def test_q_driver_from_gate_rows_then_unit_rows(self):
        recs = [row("deep_review", "2026-11-10T01:00:00Z", [], branch="tagged", driver="execute"),
                row("deep_review", "2026-11-10T01:00:00Z", [], branch="via-unit"),
                row("deep_review", "2026-11-10T01:00:00Z", [], branch="none")]
        units = [{"event": "unit", "skill": "prlaunch", "repo": "api-service", "pr": 7,
                  "driver": "codex-execute"},
                 {"event": "unit", "skill": "prlaunch", "repo": "api-service", "pr": "#8"}]
        b = cp.branches(recs)
        cache = {"api-service": [{"headRefName": "via-unit", "number": 7, "additions": 1,
                                     "deletions": 1},
                                    {"headRefName": "none", "number": 8, "additions": 1,
                                     "deletions": 1}]}
        cp.apply_sizes(b, cache, units)
        got = {k[1]: v["driver"] for k, v in b.items()}
        self.assertEqual(got, {"tagged": "execute", "via-unit": "codex-execute", "none": "unknown"})

    def test_q2_a_cr_stamp_before_the_first_deep_review_is_never_the_driver(self):
        recs = [row("cr_cli", "2026-11-09T01:00:00Z", [], branch="early", driver="babysit"),
                row("deep_review", "2026-11-10T01:00:00Z", [], branch="early"),
                row("cr_cli", "2026-11-10T02:00:00Z", [], branch="early", driver="execute"),
                row("cr_cli", "2026-11-09T01:00:00Z", [], branch="only-early", driver="babysit"),
                row("deep_review", "2026-11-10T01:00:00Z", [], branch="only-early")]
        b = cp.branches(recs)
        self.assertEqual(b[("api-service", "early")]["driver"], "execute")
        self.assertIsNone(b[("api-service", "only-early")]["driver"])

    ERA_CACHE = {"api-service": [{"headRefName": b, "number": i, "additions": n, "deletions": 0}
                                     for i, (b, n) in enumerate([("a1", 300), ("b1", 4000), ("b2", 6000),
                                                                 ("b3", 9000)], 1)]}

    def _era_records(self):
        recs = []
        # era A (before 2026-11-09): one 300-line branch, 1 first-stamp major
        recs += [row("deep_review", "2026-11-02T00:00:00Z", [], branch="a1", lines_raw=300,
                     driver="manual"),
                 row("cr_cli", "2026-11-02T01:00:00Z", [f("A")], branch="a1")]
        # era B: two >2000 branches (3 and 1 first-stamp majors), one uncovered
        recs += [row("deep_review", "2026-11-10T00:00:00Z", [], branch="b1", lines_raw=4000,
                     driver="execute"),
                 row("cr_cli", "2026-11-10T01:00:00Z", [f("X"), f("Y"), f("Z", sev="critical")],
                     branch="b1"),
                 row("cr_cli", "2026-11-10T02:00:00Z", [f("W")], branch="b1"),
                 row("deep_review", "2026-11-11T00:00:00Z", [], branch="b2", lines_raw=6000,
                     driver="execute"),
                 row("cr_cli", "2026-11-11T01:00:00Z", [f("Q"), f("m", sev="minor")], branch="b2"),
                 row("deep_review", "2026-11-11T00:00:00Z", [], branch="b3", lines_raw=9000)]
        return recs

    def test_r_size_era_table(self):
        b = cp.apply_sizes(cp.branches(self._era_records()), self.ERA_CACHE, [])
        eras = cp.parse_eras("2026-11-09")
        rows = {(r["era"], r["bucket"]): r for r in cp.size_table(b, "raw", eras)}
        xl = rows[(">=2026-11-09", ">2000")]
        self.assertEqual((xl["branches"], xl["stamp1_major"], xl["lines"]), (2, 4, 10000))
        self.assertEqual((xl["stamp1_major_per_branch"], xl["major_per_branch"]), (2.0, 2.5))
        self.assertAlmostEqual(xl["stamp1_major_per_kloc"], 0.4)
        self.assertEqual(xl["share"], 1.0)
        a = rows[("<2026-11-09", "200-799")]
        self.assertEqual((a["branches"], a["stamp1_major"]), (1, 1))
        self.assertEqual(rows[("<2026-11-09", ">2000")]["branches"], 0, "every bucket, zero included")
        self.assertEqual(rows[(">=2026-11-09", "ALL")]["branches"], 2, "uncovered b3 is excluded")
        none = {(r["era"], r["bucket"]) for r in cp.size_table(b, "filtered", eras)
                if r["branches"]}
        self.assertEqual(none, {("<2026-11-09", "unknown"), ("<2026-11-09", "ALL"),
                                (">=2026-11-09", "unknown"), (">=2026-11-09", "ALL")},
                         "raw sizes never stand in for filtered")
        drv = {(r["era"], r["driver"]): r for r in cp.driver_table(b, eras)}
        self.assertEqual(drv[(">=2026-11-09", "execute")]["stamp1_major_per_branch"], 2.0)
        self.assertEqual(drv[("<2026-11-09", "manual")]["branches"], 1)

    def test_s_cli_prints_size_by_era_with_basis_label(self):
        path = self._ledger(self._era_records())
        cache = self._cache(self.ERA_CACHE)
        p = subprocess.run([sys.executable, SCRIPT, "--ledger", path, "--sizes", cache,
                            "--eras", "2026-11-09", "--since", "2026-11-01"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("size x era", p.stdout)
        self.assertIn("size basis: raw", p.stdout)
        self.assertIn(">=2026-11-09", p.stdout)
        self.assertIn("driver x era", p.stdout)
        self.assertIn("s1 = major+ in the first cr_cli gate stamp", p.stdout)
        p = subprocess.run([sys.executable, SCRIPT, "--ledger", path, "--size-basis", "filtered",
                            "--json", "--since", "2026-11-01"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.loads(p.stdout)
        self.assertEqual(doc["size_basis"], "filtered")
        self.assertTrue(doc["sizes"] and doc["drivers"])
        self.assertIn("stamp1_major_per_branch", doc["weekly"][0])
        p = subprocess.run([sys.executable, SCRIPT, "--ledger", path, "--eras", "11/09"],
                           capture_output=True, text=True, timeout=30)
        self.assertEqual(p.returncode, 2)

    def test_t_stays_offline(self):
        """Run main() with every process and socket entry point booby-trapped."""
        import socket
        import unittest.mock as um
        path = self._ledger(self._era_records())
        cache = self._cache(self.ERA_CACHE)
        boom = um.Mock(side_effect=AssertionError("cr-parity went to the network or a subprocess"))
        targets = ["subprocess.run", "subprocess.Popen", "subprocess.check_output", "os.system",
                   "os.popen", "socket.socket", "socket.create_connection"]
        with contextlib.ExitStack() as st:
            for t in targets:
                st.enter_context(um.patch(t, boom))
            with contextlib.redirect_stdout(io.StringIO()) as out:
                rc = cp.main(["--ledger", path, "--sizes", cache, "--since", "2026-11-01"])
        self.assertEqual(rc, 0)
        self.assertIn("size x era", out.getvalue())
        boom.assert_not_called()
        self.assertTrue(socket.socket is not boom)
        src = open(SCRIPT).read()  # a name imported before the patch would dodge the trap
        self.assertNotRegex(src, r"(?m)^\s*(import|from)\s+[^#\n]*\b(subprocess|socket|urllib|requests|http)\b")
        self.assertNotRegex(src, r"\bos\.(system|popen)\b")



class SizesFetchTests(unittest.TestCase):
    """hooks/cr-parity-sizes.py: the explicit, networked cache fill (gh shimmed here)."""
    FETCH = os.path.join(REPO_ROOT, "hooks", "cr-parity-sizes.py")

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cr-sizes-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.log = os.path.join(self.tmp, "gh.log")
        gh = os.path.join(self.tmp, "gh")
        with open(gh, "w") as fh:
            fh.write("#!/bin/sh\n"
                     f"printf '%s\\n' \"$*\" >> {shlex.quote(self.log)}\n"
                     "case \"$*\" in\n"
                     "  *created:2026-11-01..2026-11-07*) echo '[{\"number\":1,\"headRefName\":\"a\","
                     "\"additions\":10,\"deletions\":2}]' ;;\n"
                     "  *) echo '[{\"number\":2,\"headRefName\":\"b\",\"additions\":5,"
                     "\"deletions\":0}]' ;;\n"
                     "esac\n")
        os.chmod(gh, 0o755)
        self.env = {**os.environ, "PATH": self.tmp + os.pathsep + os.environ["PATH"]}
        self.out = os.path.join(self.tmp, "sizes.json")

    def run_fetch(self, *args):
        return subprocess.run([sys.executable, self.FETCH, "--repo", "Org/ci-tools", "--since",
                               "2026-11-01", "--until", "2026-11-10", "--out", self.out, *args],
                              env=self.env, capture_output=True, text=True, timeout=30)

    def test_weekly_chunks_merge_and_dedupe(self):
        p = self.run_fetch()
        self.assertEqual(p.returncode, 0, p.stderr)
        calls = open(self.log).read().splitlines()
        self.assertEqual(len(calls), 2, calls)
        self.assertIn("created:2026-11-01..2026-11-07", calls[0])
        self.assertIn("created:2026-11-08..2026-11-10", calls[1])
        self.assertIn("--state all", calls[0])
        p = self.run_fetch()  # a re-run replaces by PR number, never duplicates
        self.assertEqual(p.returncode, 0, p.stderr)
        doc = json.load(open(self.out))
        self.assertEqual(sorted(x["number"] for x in doc["ci-tools"]), [1, 2])
        b = {("ci-tools", "a"): {"t0": None, "lines": {"raw": None, "filtered": None},
                                 "driver": None, "pr": None}}
        cp.apply_sizes(b, doc, [])
        self.assertEqual(b[("ci-tools", "a")]["lines"]["raw"], 12)

    def test_rows_keep_their_owner_and_two_owners_never_share_a_name(self):
        p = self.run_fetch()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual({x["repo"] for x in json.load(open(self.out))["ci-tools"]}, {"Org/ci-tools"})
        before = open(self.out).read()
        self.assertEqual(self.run_fetch("--repo", "Other/CI-Tools").returncode, 2, "two owners in one run")
        p = subprocess.run([sys.executable, self.FETCH, "--repo", "Other/ci-tools", "--since", "2026-11-01",
                            "--until", "2026-11-10", "--out", self.out], env=self.env, capture_output=True,
                           text=True, timeout=30)
        self.assertEqual(p.returncode, 1, "the cache already holds Org/ci-tools under ci-tools")
        self.assertIn("Org/ci-tools", p.stderr)
        self.assertEqual(open(self.out).read(), before)

    def _main(self, gh_body):
        """main() in-process with LIMIT lowered to 2 and gh replaced by `gh_body`."""
        with open(os.path.join(self.tmp, "gh"), "w") as fh:
            fh.write("#!/bin/sh\n" + gh_body + "\n")
        spec = importlib.util.spec_from_file_location("cr_parity_sizes_under_test", self.FETCH)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        mod.LIMIT = 2
        with mock.patch.dict(os.environ, {"PATH": self.env["PATH"]}), \
                contextlib.redirect_stderr(io.StringIO()) as err, contextlib.redirect_stdout(io.StringIO()):
            rc = mod.main(["--repo", "Org/ci-tools", "--since", "2026-11-01", "--until", "2026-11-03",
                           "--out", self.out])
        return rc, err.getvalue()

    def test_a_failed_refresh_keeps_the_cache(self):
        with open(self.out, "w") as fh:
            json.dump({"ci-tools": [{"number": 9, "headRefName": "z", "repo": "Org/ci-tools"}]}, fh)
        before = open(self.out).read()
        two = "echo '[{\"number\":1,\"headRefName\":\"x\"},{\"number\":2,\"headRefName\":\"y\"}]'"
        for body, msg in (("echo boom >&2; exit 1", "boom"), ("echo '{}'", "no JSON array of PRs"),
                          ("echo '[1]'", "no JSON array of PRs"), (two, "2-row limit")):
            rc, err = self._main(body)
            self.assertEqual((rc, open(self.out).read()), (1, before), body)
            self.assertIn(msg, err)
        with mock.patch("os.replace", side_effect=OSError("disk full")):
            rc, err = self._main("echo '[]'")
        self.assertEqual((rc, open(self.out).read()), (1, before))
        self.assertIn("disk full", err)
        self.assertEqual([f for f in os.listdir(self.tmp) if f.endswith(".tmp")], [])

    def test_a_symlinked_lock_file_is_never_truncated(self):
        victim = os.path.join(self.tmp, "victim.txt")
        with open(victim, "w") as fh:
            fh.write("keep me\n")
        os.symlink(victim, self.out + ".lock")
        self.assertEqual(self.run_fetch().returncode, 0)
        self.assertEqual(open(victim).read(), "keep me\n")

    def test_an_invalid_existing_cache_is_never_merged_into(self):
        for doc in ({"other": "bad"}, [1, 2], {"other": {"number": 1}}, {"other": [1]}, {"other": [{"x": 1}]},
                    {"CI-Tools": [{"number": 1, "repo": "Other/CI-Tools"}]}):  # a name cr-parity would fold
            with open(self.out, "w") as fh:
                json.dump(doc, fh)
            before = open(self.out).read()
            p = self.run_fetch()
            self.assertEqual(p.returncode, 1, doc)
            self.assertIn("not a sizes cache", p.stderr)
            self.assertNotIn("Traceback", p.stderr)
            self.assertEqual(open(self.out).read(), before, "cr-parity would reject it: left as it was")

    def test_overlapping_refreshes_take_turns(self):
        """fetchedAt is when a gh call started, not when gh read each row, so two refreshes fetching at once
        cannot be ordered by it: the second waits until the first has fetched and merged."""
        with open(os.path.join(self.tmp, "gh"), "w") as fh:
            fh.write("#!/bin/sh\n"
                     f"echo start >> {shlex.quote(self.log)}; sleep 1; echo end >> {shlex.quote(self.log)}\n"
                     "echo '[{\"number\":1,\"headRefName\":\"a\",\"additions\":1,\"deletions\":0}]'\n")
        args = [sys.executable, self.FETCH, "--repo", "Org/ci-tools", "--since", "2026-11-01", "--until",
                "2026-11-03", "--out", self.out]
        procs = [subprocess.Popen(args, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                 for _ in range(2)]
        for p in procs:
            _, err = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 0, err)
        self.assertEqual(open(self.log).read().split(), ["start", "end", "start", "end"],
                         "the two refreshes' gh calls overlapped")


if __name__ == "__main__":
    unittest.main()
