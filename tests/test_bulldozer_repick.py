"""Tests for /bulldozer's Step 1 dedup + re-entry scan, and the Step 2 gates around it.

The scan is shell that the orchestrator copies out of commands/bulldozer.md, so
these extract the REAL block from the skill and run it, under bash and under zsh
(the Bash tool's shell, which does not word-split `$var`). HOME is a sandbox, git
is real and `gh` is a shim, so no live ledger, marker or PR is read.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HookSandbox, REPO_ROOT, make_worktree, set_remote  # noqa: E402

SKILL = os.path.join(REPO_ROOT, "commands", "bulldozer.md")
OWNERS = "acme:acme-dev"
# `timeout N cmd...` -> run cmd, so the test does not depend on coreutils.
TIMEOUT_SHIM = '#!/bin/sh\nshift\nexec "$@"\n'

GH_SHIM = r"""#!/usr/bin/env python3
import json, os, sys
fx = json.load(open(os.environ["GH_FIXTURE"]))
a = sys.argv[1:]
if a[:2] == ["search", "prs"]:
    assert "--owner=acme" in a and "--owner=acme-dev" in a, a
    if a[2].startswith("--owner"):
        if fx["pr_scan"] is None:
            sys.exit(1)
        fields = a[a.index("--json") + 1].split(",")
        print(json.dumps([{f: pr[f] for f in fields} for pr in fx["pr_scan"]]))
        sys.exit(0)
    assert a[2].startswith("EX-"), a
    assert a[a.index("--match") + 1] == "title,body", a
    hit = fx["mentions"].get(a[2], 0)
    if hit == "error":
        sys.exit(1)
    print(hit)
elif a[:2] == ["pr", "view"]:
    state = fx["prs"].get("%s#%s" % (a[a.index("-R") + 1], a[2]))
    if state is None:
        sys.exit(1)
    print(state)
elif a[:2] == ["repo", "view"]:
    repo = fx["repos"].get(a[2])
    if repo is None:
        sys.exit(1)
    print(repo)
else:
    sys.exit(2)
"""

# What `gh repo view <owner>/<name>` answers. Only repo-a is cloned locally.
REPOS = {
    "acme/repo-a": "acme/repo-a main",
    "acme/repo-b": "acme/repo-b develop",
    # An empty repo has no default branch, and gh's filter renders that null as "".
    "acme/repo-c": "acme/repo-c ",
    "acme-dev/repo-personal": "acme-dev/repo-personal main",
    # A transferred repo answers under its old owner too, as the same repo.
    "acme/repo-moved": "acme/repo-moved main",
    "acme-dev/repo-moved": "acme/repo-moved main",
    # Two different repos share this name, and a PR number means nothing without the owner.
    "acme/repo-both": "acme/repo-both main",
    "acme-dev/repo-both": "acme-dev/repo-both main",
}
PRS = {"acme/" + ref: state for ref, state in {
    "repo-a#11": "MERGED main", "repo-a#12": "MERGED main", "repo-b#21": "MERGED develop",
    "repo-a#30": "OPEN main", "repo-a#31": "CLOSED main",
    # Merged, but into a stack parent or a branch that isn't the default.
    "repo-a#32": "MERGED me/ex-1-parent", "repo-b#22": "MERGED main",
    # repo-c's default branch can't be read.
    "repo-c#1": "MERGED main",
    # A ledger value cut at "(#64" names an unrelated old PR that really is merged,
    # while the base it was cut from is still open.
    "repo-a#64": "MERGED main", "repo-a#6408": "OPEN main",
    "repo-moved#2": "MERGED main", "repo-both#1": "MERGED main",
}.items()} | {
    "acme-dev/repo-personal#1": "MERGED main", "acme-dev/repo-personal#2": "OPEN main",
    "acme-dev/repo-both#1": "MERGED main",
}

# A reason cut at the ledger's 80 characters: every ref left in it is merged, while
# the one it was cut from (repo-a#6408) is open and a further base may be gone.
CUT_REASON = "Stacked on the pricing and billing rework, each still open: repo-a#11, repo-a#6408"[:80]
assert CUT_REASON.endswith("repo-a#64"), CUT_REASON

# ticket -> (actioned value, results reason or None for no results entry)
LEDGER = {
    "EX-100": ("resolved:Stacked on unmerged PR #11 (EX-1)", "Stacked on unmerged PR #11 (EX-1)"),
    "EX-101": ("resolved:Depends on unmerged PR #11: X not on main", "Depends on unmerged PR #11: X not on main yet"),
    "EX-102": ("resolved:Stacked on unmerged repo-b#21 (+#11)", "Stacked on unmerged repo-b#21 (+#11)"),
    "EX-103": ("stacked:repo-a#11,repo-b#21", None),
    "EX-104": ("resolved:Stacked on #11->#12", "Stacked on #11->#12"),
    "EX-105": ("resolved:Stacked on repo-a#11", None),
    "EX-106": ("resolved:Depends on unmerged repo-a#11 (+repo-b#21); left in Backlog", None),
    "EX-110": ("resolved:Stacked on unmerged PR #30", "Stacked on unmerged PR #30"),
    "EX-111": ("stacked:repo-a#31", None),
    "EX-112": ("resolved:Stacked on #11->#30", "Stacked on #11->#30"),
    "EX-113": ("resolved:Stacked on #11 (#64", "Stacked on #11 (#6408) still open"),
    "EX-114": ("resolved:Stacked on #11 (#64", None),
    "EX-115": ("resolved:Stacked on the pricing work", "Stacked on the pricing work"),
    "EX-116": ("stacked:repo-a#999", None),
    "EX-117": ("resolved:Stacked on nosuchrepo#11", "Stacked on nosuchrepo#11"),
    "EX-118": ("stacked:#11", None),
    "EX-119": ("stacked:repo-a#32", None),
    "EX-124": ("stacked:repo-b#22", None),
    "EX-125": ("stacked:repo-c#1", None),
    "EX-127": ("resolved:Stacked on repo-a#30", None),
    "EX-128": ("resolved:" + CUT_REASON, None),
    "EX-140": ("stacked:repo-personal#1", None),
    "EX-141": ("stacked:repo-moved#2", None),
    "EX-142": ("stacked:repo-personal#2", None),
    "EX-143": ("stacked:repo-both#1", None),
    "EX-120": ("resolved:Stacked on #11", "Stacked on #11"),
    "EX-121": ("stacked:repo-a#11", None),
    "EX-122": ("stacked:repo-a#11", None),
    "EX-123": ("stacked:repo-a#11", None),
    "EX-126": ("stacked:repo-a#11", None),
    "EX-129": ("stacked:repo-a#11", None),
    "EX-136": ("stacked:repo-a#11", None),
    "EX-130": ("resolved:Already fixed on main by #11", "Already fixed on main by #11"),
    "EX-131": ("repo-a#11", None),
    "EX-200": ("failed:CR gate exited 1", "CR gate exited 1"),
    "EX-201": ("failed:No marker at all", "No marker at all"),
    "EX-210": ("failed:left a worktree", "left a worktree"),
    "EX-211": ("failed:PR opened", "PR opened"),
    "EX-212": ("failed:PR opened, title has no ref", "x"),
    "EX-213": ("failed:gh down for this one", "x"),
    "EX-214": ("failed:bare mention in a PR body", "x"),
    "EX-220": ("failedx2:gave up", "gave up"),
    "EX-221": ("failedx2:gave up, no marker", "gave up"),
}

MARKERS = [
    "repo-a--me-ex-120-x.json",
    "repo-a--me-ex-200-x.json", "repo-a--me-ex-200-x.scenarios.md",
    "repo-a--me-ex-210-x.json", "repo-a--me-ex-211-x.json",
    "repo-a--me-ex-212-x.json", "repo-a--me-ex-213-x.json",
    "repo-a--me-ex-220-x.json",
    "repo-a--me-ex-300-not-in-the-ledger.json",
]
WORKTREES = ["ex-121", "ex-210"]
OPEN_PRS = [{"title": title, "body": ""} for title in (
    "EX-122: open PR", "EX-211: open PR", "fix: ex400 no ledger entry",
    "EX-126: opened by a bot")] + [
    {"title": "fix: generic title", "body": "Fixes EX-129 for good."},
    {"title": "fix: another generic title", "body": "## Summary\nCloses EX-132, EX-133 and ex134\n\nResolves: EX-137"},
    {"title": "fix: no body at all", "body": None},
    {"title": "feat: lists follow-ups", "body": "- EX-135: after deploy, flip the flag\nhotfixes EX-138"},
]
# What the per-ticket title-and-body search finds that the bulk scan doesn't.
MENTIONS = {"EX-123": 1, "EX-136": 1, "EX-212": 1, "EX-213": "error", "EX-214": 1}

REPICK = {"EX-100", "EX-101", "EX-102", "EX-103", "EX-104", "EX-105", "EX-106", "EX-120",
          "EX-140", "EX-141"}
RETRY = {"EX-200", "EX-201"}


def shell_args(shell):
    # No rc files: a real ~/.zshenv could put the real gh back ahead of the shim.
    return [shell, "-f", "-c"] if shell == "zsh" else [shell, "--noprofile", "--norc", "-c"]


def fenced(name):
    """The (possibly indented) bash block in the skill that defines `name`."""
    with open(SKILL) as fh:
        text = fh.read()
    found = [textwrap.dedent(b) for b in re.findall(r"^ *```bash\n(.*?)^ *```$", text, re.S | re.M) if name in b]
    assert len(found) == 1, "expected one block defining %s, found %d" % (name, len(found))
    return found[0]


class Scan:
    """A sandbox HOME holding the fixture, plus the scan's parsed output."""

    def __init__(self, shell, pr_scan=OPEN_PRS, owners=OWNERS):
        self.sb = HookSandbox()
        extra = {"GH_FIXTURE": os.path.join(self.sb.dir, "gh.json"),
                 "BULLDOZER_STATE": os.path.join(self.sb.dir, "state.json"),
                 "LINEAR_BRANCH_PREFIX": "ex"}
        if owners:
            extra["COLLISION_CHECK_OWN_ORGS"] = owners
        self.env = self.sb.env(shim_path=True, extra=extra)
        if not owners:
            self.env.pop("COLLISION_CHECK_OWN_ORGS", None)
        self.sb.add_shim("gh", GH_SHIM)
        self.sb.add_shim("timeout", TIMEOUT_SHIM)
        with open(self.env["GH_FIXTURE"], "w") as fh:
            json.dump({"pr_scan": pr_scan, "mentions": MENTIONS, "prs": PRS, "repos": REPOS}, fh)
        results = {t: {"status": "resolved", "repo": "repo-a", "reason": why}
                   for t, (_, why) in LEDGER.items() if why is not None}
        with open(self.env["BULLDOZER_STATE"], "w") as fh:
            json.dump({"actioned": {t: v for t, (v, _) in LEDGER.items()}, "results": results}, fh, indent=1)
        self._make_repos()
        os.makedirs(self.sb.prlaunch_ok, exist_ok=True)
        for name in MARKERS:
            open(os.path.join(self.sb.prlaunch_ok, name), "w").close()
        with open(self.env["BULLDOZER_STATE"], "rb") as fh:
            self.state_before = fh.read()
        self.proc = subprocess.run(shell_args(shell) + [fenced("BULLDOZER_STATE")], env=self.env,
                                   cwd=self.sb.home, capture_output=True, text=True, timeout=120)
        self.out = {"DEDUP": set(), "RETRY": set(), "REPICK": set()}
        for line in self.proc.stdout.splitlines():
            label, ticket = line.split()
            self.out[label].add(ticket)
        with open(self.env["BULLDOZER_STATE"], "rb") as fh:
            self.state_after = fh.read()

    def _make_repos(self):
        root = os.path.join(self.sb.home, "code")
        top = os.path.join(root, "repo-a")
        os.makedirs(top)
        subprocess.run(["git", "init", "-q", top], check=True, env=self.env)
        subprocess.run(["git", "-C", top, "commit", "-q", "--allow-empty", "-m", "base"], check=True, env=self.env)
        set_remote(top, "https://github.com/acme/repo-a.git", self.env)
        for slug in WORKTREES:
            make_worktree(top, os.path.join(root, "repo-a.%s" % slug), "me/%s-x" % slug, self.env, msg=slug)

    def close(self):
        self.sb.close()


class ScanCases:
    SHELL = None

    @classmethod
    def setUpClass(cls):
        if not shutil.which(cls.SHELL):
            raise unittest.SkipTest("%s not installed" % cls.SHELL)
        cls.scan = Scan(cls.SHELL)
        cls.addClassCleanup(cls.scan.close)
        cls.out = cls.scan.out

    def test_scan_exits_clean_and_leaves_the_state_alone(self):
        self.assertEqual(self.scan.proc.returncode, 0, self.scan.proc.stderr)
        self.assertEqual(self.scan.proc.stderr, "")
        self.assertEqual(self.scan.state_before, self.scan.state_after)

    def test_stacked_ticket_with_every_named_base_merged_is_re_eligible(self):
        self.assertEqual(self.out["REPICK"], REPICK)

    def test_stacked_ticket_stays_skipped_while_any_base_is_unmerged_or_unknown(self):
        # Open, closed unmerged, half a chain open; merged into a stack parent or a
        # non-default branch; default unknown; a cut value; no ref, unknown PR, alias, bare ref.
        held = {"EX-110", "EX-111", "EX-112", "EX-119", "EX-124", "EX-125", "EX-113", "EX-114",
                "EX-127", "EX-128", "EX-115", "EX-116", "EX-117", "EX-118"}
        self.assertFalse(self.out["REPICK"] & held)

    def test_base_resolves_through_github_under_either_owner(self):
        # 102 and 103 name a repo with no clone, 140 one under the second owner, 141 a moved one.
        self.assertTrue({"EX-102", "EX-103", "EX-140", "EX-141"} <= self.out["REPICK"])
        self.assertNotIn("EX-142", self.out["REPICK"])
        # A name held by both owners is two repos: the base is undeterminable.
        self.assertNotIn("EX-143", self.out["REPICK"])

    def test_merged_base_does_not_override_in_flight_evidence(self):
        # Worktree, open PR by title (also by a bot), by a closing keyword in its body, by any mention.
        self.assertFalse(self.out["REPICK"] & {"EX-121", "EX-122", "EX-123", "EX-126", "EX-129", "EX-136"})
        self.assertTrue({"EX-121", "EX-122", "EX-126", "EX-129"} <= self.out["DEDUP"])

    def test_pr_body_dedups_only_where_it_claims_the_ticket(self):
        self.assertTrue({"EX-129", "EX-132", "EX-133", "EX-134", "EX-137"} <= self.out["DEDUP"])
        self.assertFalse({"EX-135", "EX-138"} & self.out["DEDUP"])

    def test_stale_marker_does_not_block_a_merged_stack(self):
        self.assertIn("EX-120", self.out["REPICK"])
        self.assertNotIn("EX-120", self.out["DEDUP"])

    def test_single_failure_is_exempt_from_a_marker_alone(self):
        self.assertEqual(self.out["RETRY"], RETRY)
        self.assertNotIn("EX-200", self.out["DEDUP"])

    def test_worktree_open_pr_or_pr_check_error_still_blocks_the_failed_retry(self):
        for ticket in ("EX-210", "EX-211", "EX-212", "EX-213"):
            self.assertNotIn(ticket, self.out["RETRY"])
            self.assertIn(ticket, self.out["DEDUP"])
        self.assertNotIn("EX-214", self.out["RETRY"])

    def test_other_ledger_values_are_never_re_eligible(self):
        for ticket in ("EX-130", "EX-131", "EX-220", "EX-221"):
            self.assertNotIn(ticket, self.out["REPICK"] | self.out["RETRY"])

    def test_tickets_outside_the_ledger_keep_their_dedup(self):
        self.assertTrue({"EX-300", "EX-400"} <= self.out["DEDUP"])


class BashScan(ScanCases, unittest.TestCase):
    SHELL = "bash"


class ZshScan(ScanCases, unittest.TestCase):
    SHELL = "zsh"


class PrScanOutcome(unittest.TestCase):
    """A failed scan, no owners, and a scan that found nothing are different facts."""

    def run_scan(self, shell, pr_scan=OPEN_PRS, owners=OWNERS):
        scan = Scan(shell, pr_scan=pr_scan, owners=owners)
        self.addCleanup(scan.close)
        self.assertEqual(scan.proc.returncode, 0, scan.proc.stderr)
        return scan

    def test_pr_scan_error_or_no_owners_holds_every_re_entry_and_keeps_the_rest_of_dedup(self):
        for shell in filter(shutil.which, ("bash", "zsh")):
            for kwargs in ({"pr_scan": None}, {"owners": ""}):
                with self.subTest(shell=shell, **kwargs):
                    scan = self.run_scan(shell, **kwargs)
                    self.assertEqual((scan.out["RETRY"], scan.out["REPICK"]), (set(), set()))
                    # Markers and worktrees still dedup, including the held retry's own marker.
                    self.assertTrue({"EX-200", "EX-210", "EX-300"} <= scan.out["DEDUP"])
            self.assertIn("COLLISION_CHECK_OWN_ORGS is unset", self.run_scan(shell, owners="").proc.stderr)

    def test_successful_empty_pr_scan_runs_the_per_ticket_checks(self):
        for shell in filter(shutil.which, ("bash", "zsh")):
            with self.subTest(shell=shell):
                scan = self.run_scan(shell, pr_scan=[])
                # 122, 126 and 211 only had a title to block them, 129 a body. Worktree (121, 210),
                # a per-ticket hit (123, 136, 212, 214) and its error (213) still hold.
                self.assertEqual(scan.out["REPICK"], REPICK | {"EX-122", "EX-126", "EX-129"})
                self.assertEqual(scan.out["RETRY"], RETRY | {"EX-211"})


class SkillRules(unittest.TestCase):
    """The prose the orchestrator follows has to agree with the scan."""

    @classmethod
    def setUpClass(cls):
        with open(SKILL) as fh:
            cls.text = fh.read()

    def test_ledger_conventions_state_both_behaviours(self):
        line = next(ln for ln in self.text.splitlines() if "Ledger value conventions" in ln)
        self.assertIn("`stacked:<refs>`", line)
        self.assertRegex(line, r"`failed:<reason>`.*exempt from .*marker")

    def test_re_entries_join_the_pool_and_face_the_freshness_rule(self):
        step1 = self.text[self.text.index("## Step 1 "):self.text.index("## Step 1b")]
        self.assertIn("**Third source — the scan's `RETRY` + `REPICK` tickets:**", step1)
        self.assertIn("(or In Progress for `RETRY` or `REPICK`:", step1)
        self.assertIn('"source":"backlog|bulldozer-1offs|ledger"', step1)
        criteria = self.text[self.text.index("<selection-criteria>"):]
        self.assertIn("A re-entry is held to this criterion like any other ticket", criteria)

    def test_resolved_stacked_worker_result_records_the_stacked_value(self):
        self.assertIn('actioned[<id>]="stacked:<refs>"', self.text)
        self.assertIn('"stacked_on"', self.text)


def _jq_accepts(gate, doc):
    return subprocess.run(["jq", "-e", gate], input=json.dumps(doc), capture_output=True,
                          text=True, timeout=30).returncode == 0


@unittest.skipUnless(shutil.which("jq"), "jq not installed")
class ResultGate(unittest.TestCase):
    """Step 2's gate: a result the ledger can't record correctly is not a result."""
    EVIDENCE = {"still_outstands_proof": "git show origin/main:a.py:1"}
    SHIPPED = {"status": "shipped", "repo": "repo-a", "pr": 1, "branch": "me/ex-1-x", "reason": None,
               "evidence": {"verify_cmd": "x", "verify_result": "y"}}

    @classmethod
    def setUpClass(cls):
        with open(SKILL) as fh:
            cls.gate = re.search(r"required keys: `jq -e '([^']+)'`", fh.read()).group(1)

    def _accepts(self, **fields):
        return _jq_accepts(self.gate, dict({"status": "resolved", "ticket": "EX-1", "evidence": self.EVIDENCE}, **fields))

    def test_stacked_on_is_tied_to_a_stacked_reason_both_ways(self):
        self.assertTrue(self._accepts(reason="Stacked on a#1", stacked_on=["a#1", "b.c-d_e#22"]))
        self.assertTrue(self._accepts(reason="depends on unmerged a#1", stacked_on=["a#1"]))
        self.assertTrue(self._accepts(reason="Already fixed", stacked_on=[]))
        for refs in (None, [], ["#1"], ["a"], ["a#1 (open)"], [1], "a#1"):
            self.assertFalse(self._accepts(reason="Stacked on a#1", stacked_on=refs), refs)
        self.assertFalse(self._accepts(reason="Already fixed", stacked_on=["a#1"]))
        # Only `resolved` may carry it.
        self.assertFalse(self._accepts(**dict(self.SHIPPED, stacked_on=["a#1"])))
        self.assertFalse(self._accepts(status="failed", reason="Stacked on a#1", stacked_on=["a#1"]))

    def test_status_ticket_and_reason_follow_the_contract(self):
        for status in ("merged", "SHIPPED", "", None, 1):
            self.assertFalse(self._accepts(status=status, reason="x"), status)
        for ticket in ("1", "ex-1", "EX-", "", None, 1):
            self.assertFalse(self._accepts(reason="x", ticket=ticket), ticket)
        for status in ("resolved", "failed"):
            for reason in (None, "", "  ", 1):
                self.assertFalse(self._accepts(status=status, reason=reason), (status, reason))
        self.assertTrue(self._accepts(status="failed", reason="Stacked on nothing", evidence={}))

    def test_shipped_needs_repo_pr_branch_and_evidence(self):
        self.assertTrue(self._accepts(**self.SHIPPED))
        for field, bad in (("repo", (None, "", "owner/repo", "a b")), ("pr", (None, 0, 1.5, "1", True)),
                           ("branch", (None, "", " ")), ("evidence", ({}, {"verify_cmd": "x"}))):
            for value in bad:
                self.assertFalse(self._accepts(**dict(self.SHIPPED, **{field: value})), (field, value))


@unittest.skipUnless(shutil.which("jq"), "jq not installed")
class ShortlistGate(unittest.TestCase):
    """Step 1's gate: one malformed element must not reach `get_issue` or a worker prompt."""
    GOOD = {"identifier": "EX-1", "repo": "repo-a", "one_line_fix": "x", "rank": 1,
            "gitBranchName": "me/ex-1-x", "source": "ledger"}
    STALE = {"identifier": "EX-9", "repo": "repo-a", "one_line_fix": "x", "gitBranchName": "me/ex-9-x",
             "created": "2026-01-01", "title": "t", "source": "bulldozer-1offs"}
    POOL = {"total": 1, "ineligible": 0, "eligible_fresh": 0, "eligible_stale": 1}

    @classmethod
    def setUpClass(cls):
        with open(SKILL) as fh:
            cls.gate = re.search(r"Validate it before using it:\*\* `jq -e '([^']+)'`", fh.read()).group(1)

    def _accepts(self, shortlist, stale=()):
        return _jq_accepts(self.gate, {"shortlist": shortlist, "stale": list(stale), "pool": self.POOL})

    def test_well_formed_lists_pass(self):
        self.assertTrue(self._accepts([]))
        self.assertTrue(self._accepts([self.GOOD, dict(self.GOOD, identifier="EX-2", rank=2)], [self.STALE]))

    def test_malformed_element_after_the_first_is_rejected(self):
        for field, bad in (("identifier", (None, "", "ex-1", "EX-1 x")), ("repo", (None, "owner/repo")),
                           ("one_line_fix", (None, " ")), ("gitBranchName", (None,)), ("rank", (None, "1"))):
            for value in bad:
                self.assertFalse(self._accepts([self.GOOD, dict(self.GOOD, **{"identifier": "EX-2", field: value})]),
                                 (field, value))
        self.assertFalse(self._accepts([], [self.STALE, dict(self.STALE, identifier="EX-8", repo="owner/repo")]))
        for element in ("EX-1", None, []):
            self.assertFalse(self._accepts([self.GOOD, element]), element)

    def test_a_ticket_in_both_lists_is_rejected(self):
        self.assertFalse(self._accepts([dict(self.GOOD, identifier="EX-9")], [self.STALE]))


class GhBlockCases:
    """Step 2's two per-ticket `gh` checks: only a positive answer lets the drain go on."""
    SHELL = None

    @classmethod
    def setUpClass(cls):
        if not shutil.which(cls.SHELL):
            raise unittest.SkipTest("%s not installed" % cls.SHELL)

    def _ok(self, name, shim, env, owners=OWNERS):
        with tempfile.TemporaryDirectory() as tmp:
            for tool, body in (("gh", shim), ("timeout", TIMEOUT_SHIM)):
                with open(os.path.join(tmp, tool), "w") as fh:
                    fh.write(body)
                os.chmod(os.path.join(tmp, tool), 0o755)
            run_env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"], **env)
            run_env.pop("COLLISION_CHECK_OWN_ORGS", None)
            if owners:
                run_env["COLLISION_CHECK_OWN_ORGS"] = owners
            return subprocess.run(shell_args(self.SHELL) + [fenced(name)], env=run_env,
                                  capture_output=True, text=True, timeout=30).returncode == 0

    PR_VIEW = r"""#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
answer = json.loads(os.environ["GH_PRS"]).get("%s#%s" % (a[a.index("-R") + 1], a[2]))
sys.exit(1) if answer is None else print(answer)
"""

    def _confirmed(self, prs, owners=OWNERS):
        return self._ok("pr_open()", self.PR_VIEW,
                        {"GH_PRS": json.dumps(prs), "REPO": "repo-a", "PR": "7", "BRANCH": "me/ex-1-x"}, owners)

    def test_shipped_needs_the_pr_open_on_its_branch_under_some_owner(self):
        self.assertTrue(self._confirmed({"acme/repo-a#7": "OPEN me/ex-1-x"}))
        self.assertTrue(self._confirmed({"acme/repo-a#7": "MERGED other", "acme-dev/repo-a#7": "OPEN me/ex-1-x"}))
        self.assertFalse(self._confirmed({"acme/repo-a#7": "OPEN me/ex-1-x"}, owners=""))
        self.assertFalse(self._confirmed({}))
        for answer in ("MERGED me/ex-1-x", "CLOSED me/ex-1-x", "OPEN me/ex-2-y"):
            self.assertFalse(self._confirmed({"acme/repo-a#7": answer}), answer)

    SEARCH = r"""#!/usr/bin/env python3
import json, os, sys
assert sys.argv[3] == "EX-100", sys.argv
hits = json.loads(os.environ["GH_HITS"])
found = [hits.get(f, 0) for f in sys.argv[sys.argv.index("--match") + 1].split(",")]
sys.exit(1) if "error" in found else print(sum(found))
"""

    def _spawns(self, hits, owners=OWNERS):
        return self._ok("open_prs()", self.SEARCH, {"GH_HITS": json.dumps(hits), "T": "EX-100"}, owners)

    def test_re_entry_spawns_only_on_a_positive_zero(self):
        self.assertTrue(self._spawns({}))
        self.assertFalse(self._spawns({}, owners=""))
        for hits in ({"body": 1}, {"title": 1}, {"body": "error"}, {"title": "error"}):
            self.assertFalse(self._spawns(hits), hits)


class GhBlockBash(GhBlockCases, unittest.TestCase):
    SHELL = "bash"


class GhBlockZsh(GhBlockCases, unittest.TestCase):
    SHELL = "zsh"


if __name__ == "__main__":
    unittest.main()
