"""/bulldozer reports throughput and what's left, holds review-objected tickets, and (opt-in) freshens stale ones.

Two things a wake now owes its owner. The report says how much bulldozer shipped in
the last 7 and 30 days and how much eligible work is left, split into fresh and
stale. And, only when the owner opts in, each batch pays a freshen tax: up to
five stale tickets go through a Codex ticket-review, so an old ticket is
re-aligned with the code before a worker builds it. These tests pin the slots a wake fills in, so a later edit
cannot quietly drop one.
"""
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import REPO_ROOT  # noqa: E402

CMD = os.path.join(REPO_ROOT, "commands", "bulldozer.md")


def _section(text, start, end):
    i = text.index(start)
    j = text.index(end, i + len(start))
    return text[i:j]


class BulldozerLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(CMD, encoding="utf-8") as f:
            cls.text = f.read()

    def test_report_names_throughput_and_remaining(self):
        report = _section(self.text, "## Step 3", "</process>")
        self.assertIn("Bulldozed: <X> in last 7 days · <Y> in last 30 days", report)
        self.assertIn(
            "Remaining 1-offs: <E> eligible (fresh ≤7d) · <S> stale · freshened this batch <F>/<quota>",
            report,
        )

    def test_throughput_counts_come_from_the_ledger(self):
        report = _section(self.text, "## Step 3", "</process>")
        self.assertIn("~/.claude/automation-ledger.jsonl", report)
        self.assertRegex(report, r'select\(\.skill=="bulldozer"')
        # Distinct tickets, not rows: a worker can append more than one row.
        self.assertIn("sort -u", report)

    def test_freshen_tax_is_half_the_batch_target(self):
        # A default batch of 10 PRs pays 5 freshens in total, not 5 per
        # ticket and not 5 per wake.
        step = _section(self.text, "## Step 1b", "## Step 2")
        self.assertIn("quota = ceil(target / 2)", step)
        self.assertIn("up to 5", step)
        self.assertIn("not per ticket and not per wake", step)
        self.assertIn("quota − freshened_batch", step)
        step0 = _section(self.text, "## Step 0", "## Step 1 ")
        self.assertIn("`freshened_batch=0`", step0)
        self.assertIn("--via codex", step)
        self.assertIn("ticket-review", step)
        self.assertIn("oldest first", step)
        self.assertIn("superseded", step)

    def test_fresh_means_created_or_reviewed_recently(self):
        criteria = _section(self.text, "<selection-criteria>", "</selection-criteria>")
        self.assertIn("**Fresh**", criteria)
        self.assertIn("${TICKET_REVIEW_HOME:-~/.claude/ticket-reviews}/*/coverage.json", criteria)
        self.assertNotIn("is EXEMPT from this criterion", criteria)

    def test_freshen_is_opt_in_and_off_by_default(self):
        # A second model family is optional: with nothing set, bulldozer must
        # build what it built before (1-offs children at any age), never park
        # tickets behind a review that will never run.
        step0 = _section(self.text, "## Step 0", "## Step 1 ")
        self.assertIn("**Freshen is opt-in and off by default.**", step0)
        self.assertIn('[ "${BULLDOZER_FRESHEN:-}" = 1 ] && [ "${CODEX_REVIEW_ENABLED:-}" = 1 ]', step0)
        criteria = _section(self.text, "<selection-criteria>", "</selection-criteria>")
        self.assertIn("**With freshen off (the default)**", criteria)
        self.assertIn("every ticket that passes 2-6 counts as fresh", criteria)
        step = _section(self.text, "## Step 1b", "## Step 2")
        self.assertIn("With freshen off, that retry is all of Step 1b.", step)
        report = _section(self.text, "## Step 3", "</process>")
        self.assertIn("With freshen off, `S` counts only review-held 1-offs", report)
        self.assertIn("`<F>/<quota>` reads `off`", report)
        step1 = _section(self.text, "## Step 1 ", "## Step 1b")
        self.assertIn("`FRESHEN=on` or `FRESHEN=off`", step1)
        self.assertIn("append any it returned to the end of `shortlist`", step1)
        # Nothing reviews a held ticket while freshen is off, so it is never built from its text.
        self.assertIn("except a ticket in `review_held.txt`, and every ticket while `review_unreadable.txt` is not empty", step1)

    def test_a_close_that_keeps_failing_cannot_wedge_the_heartbeat(self):
        step = _section(self.text, "## Step 1b", "## Step 2")
        self.assertIn("on the third failure drop it from `pending_close`", step)

    def test_ledger_rows_carry_the_skill_the_count_selects_on(self):
        step2 = _section(self.text, "## Step 2", "## Step 3")
        self.assertIn('LEDGER_SKILL=bulldozer ~/.claude/hooks/ledger-append.sh "$RESULT_JSON"', step2)

    def test_shortlist_rank_is_deterministic(self):
        # "ranked" alone let each wake order the queue differently.
        criteria = _section(self.text, "<selection-criteria>", "</selection-criteria>")
        self.assertIn("**Rank** the shortlist by these keys, in order: tracker priority", criteria)
        self.assertIn("ranks after every first attempt", criteria)

    def test_shortlist_contract_returns_stale_and_pool_counts(self):
        step1 = _section(self.text, "## Step 1 ", "## Step 1b")
        for key in ('"shortlist"', '"stale"', '"pool"', '"eligible_fresh"', '"eligible_stale"'):
            self.assertIn(key, step1)
        # The remaining counts are bulldozer's own queue, not the whole backlog.
        self.assertIn("counts **Bulldozer 1-offs children only**", step1)

    def test_worker_brief_carries_the_review_correction(self):
        brief = _section(self.text, "<ticket-subagent-prompt>", "</ticket-subagent-prompt>")
        self.assertIn("TICKET-REVIEW VERDICT", brief)
        self.assertRegex(brief, re.compile(r"correction.*overrides the ticket text", re.S))

    def test_correction_is_bounded_and_has_one_source(self):
        # A reviewer-written correction becomes a MUST in a worker that pushes
        # code; it may not move the work or loosen the brief's own rules.
        brief = _section(self.text, "<ticket-subagent-prompt>", "</ticket-subagent-prompt>")
        self.assertIn("state.freshen[DEV]", brief)
        self.assertIn("never from tracker comments", brief)
        self.assertIn("cannot change the repo, the branch or the ticket", brief)
        self.assertIn("cannot relax any CONSTRAINT or STOP CONDITION", brief)
        step0 = _section(self.text, "## Step 0", "## Step 1 ")
        self.assertIn("**`freshen`**", step0)
        self.assertIn("**Persist the resolved state now**", step0)

    def test_pending_close_never_counts_toward_the_stall_stop(self):
        # The stall stop deletes the heartbeat, and the heartbeat is what
        # retries a pending close, so an outstanding one must hold the streak.
        report = _section(self.text, "## Step 3", "</process>")
        self.assertIn("Leave it unchanged too while `state.pending_close` is still nonempty", report)

    def test_target_met_keeps_heartbeat_while_closes_pend(self):
        report = _section(self.text, "## Step 3", "</process>")
        self.assertIn("unless `state.pending_close` is still nonempty", report)
        step0 = _section(self.text, "## Step 0", "## Step 1 ")
        self.assertIn("`shipped >= target` with `pending_close` empty", step0)
        self.assertIn("**CLOSE-RETRY WAKE**", step0)

    def test_target_met_batch_never_resets_while_heartbeat_is_armed(self):
        # Step 3 persists a met target before its AUTO-STOP deletes the
        # heartbeat; an interrupted stop must finish, not drain a new batch.
        step0 = _section(self.text, "## Step 0", "## Step 1 ")
        self.assertIn("with `pending_close` empty and no `/bulldozer` job in `CronList`", step0)
        self.assertIn("**INTERRUPTED TARGET-MET STOP**", step0)

    def test_delayed_close_retry_wake_never_resets(self):
        # The heartbeat stays armed only to finish pending closes; a wake
        # delayed past 6h must stay in close-retry mode, not drain a new batch.
        step0 = _section(self.text, "## Step 0", "## Step 1 ")
        self.assertIn("which is always a CLOSE-RETRY WAKE (below) whatever its age", step0)
        self.assertIn("at any `last_iter_at` age (checked before the 6h stale reset)", step0)

    def test_newly_failed_review_holds_the_stall_streak(self):
        report = _section(self.text, "## Step 3", "</process>")
        self.assertIn("or recorded ≥1 new `failed` verdict this wake", report)

    def test_freshen_reviews_each_ticket_once_per_window(self):
        step = _section(self.text, "## Step 1b", "## Step 2")
        self.assertIn("one review per window", step)
        self.assertIn("criterion 5", step)

    def test_superseded_by_another_ticket_is_never_done(self):
        step = _section(self.text, "## Step 1b", "## Step 2")
        self.assertIn("already fixed on the default branch → Done", step)
        self.assertIn("never Done", step)


def _freshness_script(text):
    step1 = _section(text, "## Step 1 ", "## Step 1b")
    blocks = re.findall(r"```bash\n(.*?)```", step1, re.S)
    return next(b for b in blocks if "reviewed_recent.txt" in b)


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class FreshnessScriptBehaviour(unittest.TestCase):
    """Run Step 1's reviewed-recently / review-held snippet against fixture ledgers."""

    def setUp(self):
        with open(CMD, encoding="utf-8") as f:
            text = f.read()
        self.script = _freshness_script(text)
        self.step1 = _section(text, "## Step 1 ", "## Step 1b")
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        now = datetime.datetime.now(datetime.timezone.utc)
        recent = now - datetime.timedelta(days=1)
        old = recent - datetime.timedelta(days=30)
        cutoff_day = now - datetime.timedelta(days=7)
        rid = recent.strftime("%Y%m%dT%H%M%SZ") + "-ab12"
        day = recent.strftime("%Y%m%d")
        morning = recent.strftime("%Y-%m-%dT08:00:00Z")
        self.root = os.path.join(self.home, ".claude", "ticket-reviews")
        cov = {
            "reviewed": {
                "EX-1": {"run_id": rid, "verdict": "agree"},
                "EX-2": {"run_id": rid, "verdict": "revise"},
                "EX-3": {"run_id": rid, "verdict": "superseded"},
                "EX-4": {"run_id": old.strftime("%Y%m%dT%H%M%SZ"), "verdict": "agree"},
                "EX-5": {"run_id": "run-" + rid, "verdict": "agree"},
                "EX-10": {"run_id": recent.strftime("%Y%m%dT"), "verdict": "agree"},
                "EX-11": {"run_id": old.strftime("%Y%m%dT%H%M%SZ"), "verdict": "revise"},
                # Revised, then freshened build_ok a second later: the correction stands.
                "EX-12": {"run_id": rid, "verdict": "revise"},
                "EX-13": {"run_id": rid, "verdict": "revise"},
                "EX-15": {"run_id": rid, "verdict": "uncertain"},
                # Real ledgers carry run_ids in other shapes; a hold must still see them.
                "EX-16": {"run_id": recent.strftime("%Y-%m-%d") + "-garden", "verdict": "revise"},
                "EX-17": {"run_id": None, "verdict": "revise"},
                "EX-18": {"run_id": "run-" + rid, "verdict": "revise"},
                # Revised after its build_ok freshen record: the newer objection wins.
                "EX-19": {"run_id": rid, "verdict": "revise"},
                # Earlier in the day than the cutoff, but on the cutoff day: inside the window.
                "EX-21": {"run_id": cutoff_day.strftime("%Y%m%dT000000Z"), "verdict": "revise"},
                "EX-22": {"run_id": rid, "verdict": "revise (epic-wide, orchestrator)"},
                # Old verdicts in the other run_id shapes age out like any other.
                "EX-23": {"run_id": old.strftime("%Y-%m-%d") + "-garden", "verdict": "revise"},
                "EX-24": {"run_id": "run-" + old.strftime("%Y%m%dT%H%M%SZ"), "verdict": "revise"},
                "EX-25": {"run_id": old.strftime("%Y%m%d") + "-sweep", "verdict": "revise"},
                "EX-26": {"run_id": recent.strftime("%Y%m%d") + "-sweep", "verdict": "revise"},
                # Undated: a freshen record cannot be shown to follow it, so it stays held.
                "EX-27": {"run_id": "adhoc", "verdict": "revise"},
                # Revised in the evening after a morning build_ok: the later objection wins.
                "EX-28": {"run_id": day + "T200000Z-cd34", "verdict": "revise"},
                # Date-only, freshened the same day: order unknown, so held unless the record adjudicated it.
                "EX-29": {"run_id": day + "-sweep", "verdict": "revise"},
                "EX-30": {"run_id": day + "-sweep", "verdict": "revise"},
                # Undated, but Step 1b reviewed it while held: that adjudication releases it.
                "EX-31": {"run_id": "adhoc", "verdict": "revise"},
                # Date-only, same day, but the record adjudicated a different objection: still held.
                "EX-32": {"run_id": day + "-sweep2", "verdict": "revise"},
                # Freshened the same second as the objection: a tie does not show which came first, so held.
                "EX-33": {"run_id": rid, "verdict": "revise"},
            },
            "uncertain": {
                "EX-6": {"run_id": rid, "verdict": "uncertain"},
                "EX-14": {"run_id": recent.strftime("%Y%m%dT%H%MZ") + "-m9c2", "uncertainty": "why"},
            },
        }
        self._ledger("x", cov)
        # EX-13 also has an agree from another review; the objection still holds it.
        self._ledger("y", {"reviewed": {"EX-13": {"run_id": rid, "verdict": "agree"}}})
        self.day = day
        self.freshen = {
            "EX-7": {"at": recent.strftime("%FT%TZ"), "build_ok": True},
            "EX-8": {"at": recent.strftime("%FT%TZ"), "build_ok": False},
            "EX-9": {"at": old.strftime("%FT%TZ"), "build_ok": True},
            "EX-12": {"at": (recent + datetime.timedelta(seconds=1)).strftime("%FT%TZ"), "build_ok": True},
            "EX-19": {"at": (recent - datetime.timedelta(days=2)).strftime("%FT%TZ"), "build_ok": True},
            "EX-27": {"at": recent.strftime("%FT%TZ"), "build_ok": True},
            "EX-28": {"at": morning, "build_ok": True},
            "EX-29": {"at": morning, "build_ok": True},
            "EX-30": {"at": morning, "build_ok": True, "adjudicated_hold": ["x:" + day + "-sweep"]},
            "EX-31": {"at": morning, "build_ok": True, "adjudicated_hold": ["x:adhoc"]},
            "EX-32": {"at": morning, "build_ok": True, "adjudicated_hold": ["x:" + day + "-sweep"]},
            "EX-33": {"at": recent.strftime("%FT%TZ"), "build_ok": True},
        }

    def _ledger(self, scope, body, raw=None):
        path = os.path.join(self.root, scope, "coverage.json")
        os.makedirs(os.path.dirname(path))
        with open(path, "w") as f:
            f.write(raw if raw is not None else json.dumps(body))
        return path

    def _run(self, state, shell="bash", extra_env=None):
        scratch = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, scratch)
        state_path = os.path.join(scratch, "state.json")
        if state is not None:
            with open(state_path, "w") as f:
                json.dump(state, f)
        script = self.script.replace("/tmp/bulldozer-state.json", state_path)
        env = {k: v for k, v in os.environ.items() if k != "TICKET_REVIEW_HOME"}
        env.update(HOME=self.home, SCRATCH=scratch, **(extra_env or {}))
        r = subprocess.run([shell, "-c", script], env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = {}
        for name in ("reviewed_recent", "review_held", "review_unreadable"):
            with open(os.path.join(scratch, name + ".txt")) as f:
                out[name] = sorted(f.read().split())
        with open(os.path.join(scratch, "review_objections.txt")) as f:
            out["review_objections"] = sorted(f.read().splitlines())
        return out

    def _state(self):
        return {"days": 7, "freshen": self.freshen}

    HELD = sorted(["EX-2", "EX-6", "EX-13", "EX-14", "EX-15", "EX-16", "EX-17", "EX-18", "EX-19", "EX-21",
                   "EX-22", "EX-26", "EX-27", "EX-28", "EX-29", "EX-32", "EX-33"])
    FRESH = sorted(["EX-1", "EX-7", "EX-12", "EX-30", "EX-31"])
    # Every in-window build_ok record, when no ledger is there to hold any of them.
    RECORDS = sorted(["EX-7", "EX-12", "EX-19", "EX-27", "EX-28", "EX-29", "EX-30", "EX-31", "EX-32", "EX-33"])

    def test_only_buildable_recent_reviews_count(self):
        self.assertEqual(self._run(self._state())["reviewed_recent"], self.FRESH)

    def test_recent_revise_or_uncertain_is_held_unless_a_later_freshen_build_ok(self):
        # A ticket created yesterday with a recent revise verdict is not built from its text.
        got = self._run(self._state())
        self.assertEqual(got["review_held"], self.HELD)
        self.assertEqual(got["review_unreadable"], [])

    def test_held_objections_carry_the_key_a_record_adjudicates(self):
        # A record lifts only the objections whose <scope>:<run_id> keys it lists, not every same-day one.
        got = self._run(self._state())["review_objections"]
        self.assertIn("EX-29\tx:" + self.day + "-sweep", got)
        self.assertIn("EX-32\tx:" + self.day + "-sweep2", got)
        self.assertIn("EX-27\tx:adhoc", got)
        self.assertEqual(sorted({line.split("\t")[0] for line in got}), self.HELD)

    def test_held_ticket_goes_to_stale_however_recent(self):
        self.assertIn("NOT in `review_held.txt`", self.step1)
        self.assertIn("including every held ticket, however recent", self.step1)
        # A build_ok record older than the hold must not block the re-review (EX-19 shape).
        with open(CMD, encoding="utf-8") as f:
            step1b = _section(f.read(), "## Step 1b", "## Step 2")
        self.assertIn("except a `build_ok: true` entry on a ticket in Step 1's `review_held.txt`", step1b)

    def test_unreadable_ledger_inside_the_window_makes_nothing_fresh(self):
        bad = self._ledger("z", None, raw='{"reviewed":{"EX-60":{"run_id":"x","verdict":"revise"},')
        got = self._run(self._state())
        self.assertEqual(got["review_unreadable"], [bad])
        self.assertEqual(got["review_held"], self.HELD)
        self.assertIn("If `review_unreadable.txt` is not empty", self.step1)
        # An old malformed ledger must not send every ticket to stale forever, unless there is no cutoff.
        aged = (datetime.datetime.now() - datetime.timedelta(days=30)).timestamp()
        os.utime(bad, (aged, aged))
        self.assertEqual(self._run(self._state())["review_unreadable"], [])
        self.assertEqual(self._run(None)["review_unreadable"], [bad])

    def test_recent_ledger_without_reviewed_map_is_unreadable(self):
        k = self._ledger("k", {"EX-80": {"verdict": "revise", "run": "x"}})
        h = self._ledger("h", {"history": []})
        aged = (datetime.datetime.now() - datetime.timedelta(days=30)).timestamp()
        os.utime(h, (aged, aged))  # a legacy file outside the window must not stall every wake
        self.assertEqual(self._run(self._state())["review_unreadable"], [k])
        self.assertEqual(self._run(None)["review_unreadable"], sorted([h, k]))

    @unittest.skipUnless(shutil.which("zsh"), "needs zsh")
    def test_same_answer_under_zsh(self):
        # The orchestrator's Bash tool runs zsh, where an unmatched glob aborts.
        got = self._run(self._state(), "zsh")
        self.assertEqual((got["reviewed_recent"], got["review_held"]), (self.FRESH, self.HELD))
        shutil.rmtree(self.root)
        self.assertEqual(self._run(self._state(), "zsh"),
                         {"reviewed_recent": self.RECORDS, "review_held": [], "review_unreadable": [],
                          "review_objections": []})

    def test_ticket_review_home_overrides_the_default_root(self):
        moved = os.path.join(self.home, "elsewhere")
        shutil.move(self.root, moved)
        self.assertEqual(self._run(self._state())["reviewed_recent"], self.RECORDS)
        got = self._run(self._state(), extra_env={"TICKET_REVIEW_HOME": moved})
        self.assertEqual((got["reviewed_recent"], got["review_held"]), (self.FRESH, self.HELD))

    def test_missing_state_file_fails_closed(self):
        got = self._run(None)
        self.assertEqual(got["reviewed_recent"], [])
        # No cutoff and no freshen record: every revise/uncertain ticket is held, whatever its age.
        self.assertEqual(got["review_held"],
                         sorted(self.HELD + ["EX-11", "EX-12", "EX-23", "EX-24", "EX-25", "EX-30", "EX-31"]))


@unittest.skipUnless(shutil.which("jq") and shutil.which("bash"), "needs jq and bash")
class ThroughputCountBehaviour(unittest.TestCase):
    """Run Step 3's bulldozed-count snippet against a fixture ledger."""

    def setUp(self):
        with open(CMD, encoding="utf-8") as f:
            report = _section(f.read(), "## Step 3", "</process>")
        self.script = next(b for b in re.findall(r"```bash\n(.*?)```", report, re.S)
                           if "automation-ledger.jsonl" in b)
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home)
        os.makedirs(os.path.join(self.home, ".claude"))

    def _run(self, rows):
        with open(os.path.join(self.home, ".claude", "automation-ledger.jsonl"), "w") as f:
            for r in rows:
                f.write(json.dumps(r) + "\n")
        r = subprocess.run(["bash", "-c", self.script], env=dict(os.environ, HOME=self.home),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.split()

    def test_distinct_tickets_and_untagged_rows_both_count(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        recent = (now - datetime.timedelta(days=2)).strftime("%FT%TZ")
        older = (now - datetime.timedelta(days=20)).strftime("%FT%TZ")
        rows = [
            {"skill": "bulldozer", "status": "shipped", "ticket": "EX-1", "ts": recent},
            {"skill": "bulldozer", "status": "shipped", "ticket": "EX-1", "ts": recent},  # same ticket twice
            {"status": "shipped", "ticket": "EX-2", "ts": recent},  # written before the skill stamp
            {"status": "shipped", "ticket": "EX-3", "ts": older},
            {"skill": "bulldozer", "status": "resolved", "ticket": "EX-4", "ts": recent},
            {"skill": "prlaunch", "event": "unit", "status": "shipped", "ticket": "EX-5", "ts": recent},
        ]
        self.assertEqual(self._run(rows), ["2", "3"])

    def test_no_bulldozer_rows_is_unavailable_not_zero(self):
        self.assertEqual(self._run([{"skill": "babysit", "event": "sweep", "ts": "2026-01-01T00:00:00Z"}]),
                         ["unavailable"])


if __name__ == "__main__":
    unittest.main()
