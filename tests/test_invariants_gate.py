"""Tests for hooks/invariants_gate.py — the pre-PR Review Invariants checklist +
ratchet gate (PRlaunch Phase 1.5). With no lens file configured the sandbox gets
the gate's built-in generic set.

The ratchet runner is exercised through a fake interpreter (RATCHET_PYTHON
shim) so the suite needs no pytest and never runs a real repo's tests; one
integration test uses a real pytest when it is importable.
"""
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HookSandbox, make_git_repo

INVARIANTS_SECTION = """# Some repo

## Quick Start

### Not an invariant either

## Review Invariants

Rules every reviewer loads.

### 1. Tenancy scoping

Every query binds the tenant column.

### 2. Fail closed

No silent fallback.

## Documentation Tree

### Not an invariant
"""

# Answers that satisfy INVARIANTS_SECTION against the repo committed in setUp.
GOOD_ANSWERS = """## Review Invariants checklist

### 1. Tenancy scoping
Bound at api/query.py:2 (`WHERE org_id = :org`).

### 2. Fail closed
N/A because the diff adds no fallback or config read.
"""

FAKE_PY = """#!/bin/bash
# Fake interpreter: `-c "import pytest"` succeeds unless FAKE_NO_PYTEST is set;
# `-m pytest ...` logs its env + args and exits FAKE_PYTEST_RC.
if [[ "$1" == "-c" ]]; then
  case "$2" in
    *xdist*) [[ -n "${FAKE_XDIST:-}" ]] || exit 1 ;;
    *) [[ -z "${FAKE_NO_PYTEST:-}" ]] || exit 1 ;;
  esac
  exit 0
fi
{ printf 'RDS=[%s]\\n' "${RDS_DATABASE_URL-unset}"
  printf 'DB=[%s]\\n' "${DATABASE_URL-unset}"
  printf 'DSN=[%s]\\n' "${WAREHOUSE_DSN-unset}"
  printf 'ADDOPTS=[%s]\\n' "${PYTEST_ADDOPTS-unset}"
  printf 'ARG %s\\n' "$@"; } > "$FAKE_LOG"
# Real pytest names its failures only in the summary, which an interrupt makes it print.
[[ -z "${FAKE_ON_INT:-}" ]] || trap 'printf "%s\\n" "$FAKE_ON_INT"; exit 2' INT
[[ -z "${FAKE_SLEEP:-}" ]] || { sleep "$FAKE_SLEEP" & wait; }
# A detached grandchild that inherits stdout and outlives pytest.
[[ -z "${FAKE_DAEMON:-}" ]] || python3 -c 'import subprocess; subprocess.Popen(["sleep", "30"], start_new_session=True)'
printf '%s\\n' "${FAKE_SUMMARY-3 passed in 0.10s}"
[[ -z "${FAKE_STALL:-}" ]] || { sleep "$FAKE_STALL" & wait; }
[[ -z "${FAKE_TRAILER:-}" ]] || printf '%s\\n' "$FAKE_TRAILER" >&2
exit "${FAKE_PYTEST_RC:-0}"
"""


def _git(repo, env, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


def commit_files(repo, env, files):
    for rel, body in files.items():
        path = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write(body)
    _git(repo, env, "add", "-A")
    _git(repo, env, "commit", "-q", "-m", "files")
    return _git(repo, env, "rev-parse", "HEAD")


class InvariantsGateTest(unittest.TestCase):
    def setUp(self):
        self.sbx = HookSandbox()
        self.repo = os.path.join(self.sbx.dir, "svc")
        self.branch = "me/eng-7-x"
        make_git_repo(self.repo, self.branch, self.sbx.env())
        self.head = commit_files(self.repo, self.sbx.env(), {
            "CLAUDE.md": INVARIANTS_SECTION,
            "api/query.py": "def q(db, org):\n    return db.execute('WHERE org_id = :org', org=org)\n",
        })
        self.answers = os.path.join(self.sbx.dir, "answers.md")
        self.fakepy = self.sbx.add_shim("fakepy", FAKE_PY)
        self.fakelog = os.path.join(self.sbx.dir, "fakepy.log")

    def tearDown(self):
        self.sbx.close()

    # -- helpers ----------------------------------------------------------
    def run_gate(self, *args, env=None):
        extra = {"RATCHET_PYTHON": self.fakepy, "FAKE_LOG": self.fakelog}
        extra.update(env or {})
        proc = subprocess.run(
            ["python3", self.sbx.hook_path("invariants_gate.py"), *args,
             "--repo-dir", self.repo],
            capture_output=True, text=True, env=self.sbx.env(extra),
        )
        return proc.returncode, proc.stdout + proc.stderr

    def write_answers(self, text):
        with open(self.answers, "w") as fh:
            fh.write(text)

    def read_answers(self):
        with open(self.answers) as fh:
            return fh.read()

    # -- template -----------------------------------------------------------
    def test_template_lists_exactly_the_repo_invariants(self):
        rc, out = self.run_gate("template", "-o", self.answers)
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        self.assertIn("## Review Invariants checklist", text)
        self.assertIn("### 1. Tenancy scoping", text)
        self.assertIn("### 2. Fail closed", text)
        self.assertNotIn("Not an invariant", text)
        self.assertIn("CLAUDE.md", text)  # names its source

    def test_template_reads_agents_md_when_claude_md_has_no_section(self):
        commit_files(self.repo, self.sbx.env(), {
            "CLAUDE.md": "# nothing here\n",
            "AGENTS.md": "## Review Invariants\n\n### 1. Codex rule\n",
        })
        rc, out = self.run_gate("template", "-o", self.answers)
        self.assertEqual(rc, 0, out)
        self.assertIn("### 1. Codex rule", self.read_answers())

    def test_template_falls_back_to_generic_set_without_a_section(self):
        commit_files(self.repo, self.sbx.env(), {"CLAUDE.md": "# no invariants\n"})
        rc, out = self.run_gate("template", "-o", self.answers)
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        for title in ("Fail closed", "Tests must be able to fail", "No secrets in logs"):
            self.assertIn(title, text)
        self.assertIn("generic", text.lower())

    def test_invariants_deleted_by_the_diff_are_still_required(self):
        # A diff must not be able to shrink its own checklist by deleting rules
        # from CLAUDE.md: the base branch's invariants still count.
        env = self.sbx.env()
        bare = os.path.join(self.sbx.dir, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare], check=True,
                       env=env, capture_output=True)
        _git(self.repo, env, "remote", "add", "origin", bare)
        _git(self.repo, env, "fetch", "-q", "origin")
        _git(self.repo, env, "remote", "set-head", "origin", self.branch)
        commit_files(self.repo, env, {
            "CLAUDE.md": INVARIANTS_SECTION.replace("### 2. Fail closed", "### 3. Brand new rule"),
        })
        rc, out = self.run_gate("template", "-o", self.answers)
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        for title in ("1. Tenancy scoping", "2. Fail closed", "3. Brand new rule"):
            self.assertIn("### " + title, text)
        # Moving the rules to AGENTS.md: each revision picks its own file.
        commit_files(self.repo, env, {
            "CLAUDE.md": "# moved\n",
            "AGENTS.md": "## Review Invariants\n\n### 4. Agents rule\n",
        })
        rc, out = self.run_gate("template", "-o", self.answers, "--force")
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        for title in ("1. Tenancy scoping", "2. Fail closed", "4. Agents rule"):
            self.assertIn("### " + title, text)

    def test_template_refuses_to_clobber_answers(self):
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("template", "-o", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("already exists", out)
        self.assertEqual(self.read_answers(), GOOD_ANSWERS)

    def test_template_default_path_is_beside_the_ledger(self):
        # Keyed by repo identity (the origin's name), not by the checkout's dirname.
        _git(self.repo, self.sbx.env(), "remote", "add", "origin", "https://example.com/acme/api.git")
        rc, out = self.run_gate("template")
        self.assertEqual(rc, 0, out)
        want = os.path.join(self.sbx.prlaunch_ok, "api--me-eng-7-x.invariants.md")
        self.assertTrue(os.path.isfile(want), out)

    def test_inherited_git_dir_does_not_redirect_the_gate(self):
        other = os.path.join(self.sbx.dir, "other")
        make_git_repo(other, "me/eng-8-y", self.sbx.env())
        self.write_answers(GOOD_ANSWERS)
        env = {"GIT_DIR": os.path.join(other, ".git")}
        rc, out = self.run_gate("check", self.answers, env=env)
        self.assertEqual(rc, 0, out)
        rc, out = self.run_gate("template", env=env)
        self.assertIn("svc--me-eng-7-x.invariants.md", out)

    # -- check: seeded violations -------------------------------------------
    def test_unanswered_checklist_fails_fast_without_running_ratchets(self):
        commit_files(self.repo, self.sbx.env(), {"tests/test_x_ratchet.py": "def test_ok():\n    pass\n"})
        self.assertEqual(self.run_gate("template", "-o", self.answers)[0], 0)
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertFalse(os.path.exists(self.fakelog), "answer problems must short-circuit the slow ratchet run")

    def test_untouched_template_is_blocked_naming_each_invariant(self):
        self.assertEqual(self.run_gate("template", "-o", self.answers)[0], 0)
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("1. Tenancy scoping", out)
        self.assertIn("2. Fail closed", out)
        self.assertIn("unanswered", out)

    def test_missing_invariant_heading_is_blocked(self):
        self.write_answers("## Review Invariants checklist\n\n### 1. Tenancy scoping\n"
                           "Bound at api/query.py:2.\n")
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("2. Fail closed", out)
        self.assertIn("missing", out)

    def test_bare_na_without_reason_is_blocked(self):
        self.write_answers(GOOD_ANSWERS.replace(
            "N/A because the diff adds no fallback or config read.", "N/A"))
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("2. Fail closed", out)

    def test_evidence_pointing_at_a_missing_file_is_blocked(self):
        self.write_answers(GOOD_ANSWERS.replace("api/query.py:2", "api/nope.py:2"))
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("api/nope.py", out)

    def test_evidence_line_out_of_range_is_blocked(self):
        self.write_answers(GOOD_ANSWERS.replace("api/query.py:2", "api/query.py:99"))
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("api/query.py:99", out)

    def test_evidence_escaping_the_repo_is_blocked(self):
        self.write_answers(GOOD_ANSWERS.replace("api/query.py:2", "../svc/api/query.py:2"))
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)

    def test_prose_without_evidence_is_blocked(self):
        self.write_answers(GOOD_ANSWERS.replace(
            "Bound at api/query.py:2 (`WHERE org_id = :org`).", "Looks fine to me."))
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("1. Tenancy scoping", out)

    def test_fully_answered_checklist_passes_and_records_ratchets(self):
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 0, out)
        self.assertIn("### Ratchets", self.read_answers())

    # -- ratchets -----------------------------------------------------------
    def _add_ratchets(self):
        commit_files(self.repo, self.sbx.env(), {
            "tests/test_pointer_ratchet.py": "def test_ok():\n    pass\n",
            "tests/sub/test_model_literal_allowlist.py": "def test_ok():\n    pass\n",
            "tests/test_unrelated.py": "def test_ok():\n    pass\n",
            "tests/ratchet_helper.py": "X = 1\n",
        })

    def _fake_log(self):
        with open(self.fakelog) as fh:
            return fh.read()

    def test_no_ratchets_records_none(self):
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 0, out)
        self.assertIn("NONE", self.read_answers())
        self.assertIn("no Python ratchet tests", self.read_answers())
        self.assertFalse(os.path.exists(self.fakelog), "nothing to run, so pytest must not run")

    def test_ratchets_run_only_matching_test_files_with_prod_db_url_blanked(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers,
                                env={"RDS_DATABASE_URL": "postgres://prod.example/db"})
        self.assertEqual(rc, 0, out)
        log = self._fake_log()
        self.assertIn("RDS=[]", log)  # blanked, not inherited
        self.assertIn("tests/test_pointer_ratchet.py", log)
        self.assertIn("tests/sub/test_model_literal_allowlist.py", log)
        self.assertNotIn("test_unrelated.py", log)
        self.assertNotIn("ratchet_helper.py", log)
        self.assertIn("PASS", self.read_answers())

    def test_failing_ratchet_blocks(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        for prc in ("1", "2"):  # 2: interrupted after the failure was reported
            rc, out = self.run_gate("check", self.answers,
                                    env={"FAKE_PYTEST_RC": prc, "FAKE_SUMMARY": "1 failed, 2 passed in 0.2s"})
            self.assertEqual(rc, 1, prc)
            self.assertIn("FAIL", self.read_answers())
            self.assertIn("1 failed", out)

    def test_ratchets_not_runnable_is_recorded_not_blocking(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={"FAKE_NO_PYTEST": "1"})
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        self.assertIn("NOT RUNNABLE", text)
        self.assertIn("CI", text)

    def test_ratchet_collection_error_is_not_runnable(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={"FAKE_PYTEST_RC": "2"})
        self.assertEqual(rc, 0, out)
        self.assertIn("NOT RUNNABLE", self.read_answers())

    def test_ratchet_timeout_is_recorded_not_blocking(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers,
                                env={"FAKE_SLEEP": "20", "RATCHET_TIMEOUT": "1"})
        self.assertEqual(rc, 0, out)
        self.assertIn("TIMED OUT", self.read_answers())
        # A failure reported before pytest stalls on shutdown still blocks.
        rc, out = self.run_gate("check", self.answers, env={
            "FAKE_STALL": "20", "RATCHET_TIMEOUT": "1", "FAKE_SUMMARY": "1 failed, 2 passed in 0.2s"})
        self.assertEqual(rc, 1, out)
        self.assertIn("1 failed", out)
        # So does one pytest had seen but not yet reported when a later test hung.
        rc, out = self.run_gate("check", self.answers, env={
            "FAKE_SLEEP": "20", "RATCHET_TIMEOUT": "1", "FAKE_ON_INT": "1 failed, 2 passed in 1.0s"})
        self.assertEqual(rc, 1, out)
        self.assertIn("1 failed", out)

    def test_ratchet_with_a_non_ascii_name_is_run(self):
        commit_files(self.repo, self.sbx.env(), {"tests/test_café_ratchet.py": "def test_ok():\n    pass\n"})
        self.write_answers(GOOD_ANSWERS)
        self.assertEqual(self.run_gate("check", self.answers)[0], 0)
        self.assertIn("ARG tests/test_café_ratchet.py\n", self._fake_log())

    def test_setup_errors_without_failures_are_not_runnable(self):
        # Fixture/DB setup errors are the environment, not a ratchet verdict.
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers,
                                env={"FAKE_PYTEST_RC": "1", "FAKE_SUMMARY": "5 passed, 2 errors in 3s"})
        self.assertEqual(rc, 0, out)
        self.assertIn("NOT RUNNABLE", self.read_answers())

    def test_failures_alongside_errors_still_block(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers,
                                env={"FAKE_PYTEST_RC": "1", "FAKE_SUMMARY": "1 failed, 2 errors in 3s"})
        self.assertEqual(rc, 1)

    def test_xdist_used_with_two_workers_when_importable(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        env = {"FAKE_XDIST": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": ""}
        self.assertEqual(self.run_gate("check", self.answers, env=env)[0], 0)
        # --dist loadfile: some conftests refuse -n without it.
        self.assertIn("ARG -n\nARG 2\nARG --dist\nARG loadfile\n", self._fake_log())

    def test_no_xdist_flag_when_plugin_autoload_is_disabled(self):
        # `-n` is a usage error without the autoloaded plugin.
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        env = {"FAKE_XDIST": "1", "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}
        self.assertEqual(self.run_gate("check", self.answers, env=env)[0], 0)
        self.assertNotIn("ARG -n\n", self._fake_log())

    def test_no_xdist_flag_without_xdist(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        self.assertEqual(self.run_gate("check", self.answers)[0], 0)
        self.assertNotIn("ARG -n\n", self._fake_log())

    # -- review hardening ------------------------------------------------------
    def test_failure_is_read_from_the_summary_not_the_last_line(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={
            "FAKE_PYTEST_RC": "1", "FAKE_SUMMARY": "1 failed, 2 passed in 0.3s",
            "FAKE_TRAILER": "WARNING: connection pool closed at shutdown"})
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL", self.read_answers())

    def test_collection_errors_do_not_hide_other_ratchets(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        self.assertEqual(self.run_gate("check", self.answers)[0], 0)
        self.assertIn("ARG --continue-on-collection-errors\n", self._fake_log())

    def test_all_skipped_is_not_pass(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={"FAKE_SUMMARY": "2 skipped in 0.7s"})
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        self.assertNotIn("**PASS**", text)
        self.assertIn("NOT RUNNABLE", text)

    def test_exit_zero_with_no_summary_is_not_pass(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={"FAKE_SUMMARY": ""})
        self.assertEqual(rc, 0, out)
        self.assertNotIn("**PASS**", self.read_answers())

    def test_dirty_tracked_tree_is_refused(self):
        with open(os.path.join(self.repo, "api", "query.py"), "a") as fh:
            fh.write("# uncommitted\n")
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("uncommitted", out)

    def test_evidence_must_be_committed_at_head(self):
        with open(os.path.join(self.repo, "proof.txt"), "w") as fh:
            fh.write("a\nb\nc\n")  # untracked
        self.write_answers(GOOD_ANSWERS.replace("api/query.py:2", "proof.txt:2"))
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("proof.txt", out)

    def test_evidence_under_nextjs_route_segments_is_checked(self):
        # Route groups `(app)` and dynamic segments `[id]` are real paths.
        commit_files(self.repo, self.sbx.env(), {"src/app/(app)/x.tsx": "export default 1\n",
                                                 "src/app/[id]/page.tsx": "export default 1\n"})
        for ref, rc_want in (("src/app/(app)/x.tsx:1", 0), ("src/app/[id]/page.tsx:1", 0),
                             ("(src/app/(app)/x.tsx:1)", 0), ("[x](src/app/[id]/page.tsx:1)", 0),
                             ("src/app/(app)/x.tsx:2", 1), ("src/app/[id]/nope.tsx:1", 1)):
            self.write_answers(GOOD_ANSWERS.replace("api/query.py:2", ref))
            rc, out = self.run_gate("check", self.answers)
            self.assertEqual(rc, rc_want, ref + "\n" + out)
            if rc_want:
                self.assertIn(ref.split(":")[0], out)

    def test_evidence_without_an_extension_counts_only_when_the_file_exists(self):
        commit_files(self.repo, self.sbx.env(), {"Dockerfile": "FROM x\nRUN y\n", ".gitignore": "x\n"})
        for answer, rc_want in (("Dockerfile:2", 0), (".gitignore:1", 0), ("./Dockerfile:1", 0),
                                ("api/query.py:2, served on localhost:8080", 0),
                                ("Dockerfile:3", 1), ("localhost:8080", 1),
                                ("api:1", 1)):  # a directory is not evidence
            self.write_answers(GOOD_ANSWERS.replace("api/query.py:2", answer))
            rc, out = self.run_gate("check", self.answers)
            self.assertEqual(rc, rc_want, answer + "\n" + out)

    def test_evidence_under_dot_git_is_refused(self):
        self.write_answers(GOOD_ANSWERS.replace("api/query.py:2", ".git/hooks/pre-commit.sample:5"))
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)

    def test_credentials_are_redacted_from_the_checklist(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={
            "FAKE_PYTEST_RC": "4",
            "FAKE_SUMMARY": "E RuntimeError: could not connect to postgresql://admin:S3cretPw@db:5432/app"})
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        self.assertIn("NOT RUNNABLE", text)
        self.assertNotIn("S3cretPw", text)
        self.assertNotIn("S3cretPw", out)

    def test_database_urls_and_addopts_are_scrubbed(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={
            "DATABASE_URL": "postgresql://u:p@prod/db", "WAREHOUSE_DSN": "dsn://prod",
            "PYTEST_ADDOPTS": "-k nomatch"})
        self.assertEqual(rc, 0, out)
        log = self._fake_log()
        self.assertIn("DB=[]", log)
        self.assertIn("DSN=[]", log)
        self.assertIn("ADDOPTS=[unset]", log)

    def test_overrides_are_recorded_in_the_ratchets_line(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers, env={"RATCHET_TIMEOUT": "45"})
        self.assertEqual(rc, 0, out)
        self.assertIn("RATCHET_TIMEOUT=45", self.read_answers())
        self.assertIn("RATCHET_PYTHON=", self.read_answers())  # the shim itself is an override

    def test_no_local_path_reaches_the_checklist(self):
        """It is pasted into the PR, where a path shows the author's login and folders."""
        self._add_ratchets()
        top, home = os.path.realpath(self.repo), self.sbx.env()["HOME"]
        for env in ({"FAKE_PYTEST_RC": "4", "FAKE_SUMMARY": "rootdir: %s, plugins: %s/x" % (top, home)},
                    {"FAKE_NO_PYTEST": "1"}):
            self.write_answers(GOOD_ANSWERS)
            rc, out = self.run_gate("check", self.answers, env=env)
            self.assertEqual(rc, 0, out)
            text = self.read_answers()
            self.assertIn("RATCHET_PYTHON=%s" % os.path.basename(self.fakepy), text)
            for path in (top, home, os.path.dirname(self.fakepy)):
                self.assertNotIn(path, text)

    def test_absolute_paths_keep_only_their_last_part(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
        import invariants_gate as g
        home = os.path.expanduser("~")
        cases = {
            "rootdir: /w/acme/repo": "rootdir: .",
            "/w/acme/repo/tests/test_a.py:3: error": "./tests/test_a.py:3: error",
            "from 'lib' (/w/acme/repo-main/.venv/lib/__init__.py)": "from 'lib' (__init__.py)",
            "rootdir: %s" % home: "rootdir: ~",
            "no module in %s/client/main/conf.py" % home: "no module in conf.py",
            "connect to postgresql://***@db:5432/app": "connect to postgresql://***@db:5432/app",
            "pytest exit 4: 1/2 tests in tests/unit/test_a.py": "pytest exit 4: 1/2 tests in tests/unit/test_a.py",
        }
        for raw, want in cases.items():
            self.assertEqual(g.no_local_paths("/w/acme/repo", raw), want)

    def test_generic_source_is_named_without_its_folder(self):
        commit_files(self.repo, self.sbx.env(), {"CLAUDE.md": "# no section here\n"})
        lens = os.path.join(self.sbx.dir, "lens.md")
        with open(lens, "w") as fh:
            fh.write("## Generic Review Invariants\n\n### Only rule\nText.\n")
        rc, out = self.run_gate("template", "-o", self.answers, env={"COMMONLY_MISSED_SOURCE": lens})
        self.assertEqual(rc, 0, out)
        self.assertIn("`lens.md`", self.read_answers())
        self.assertNotIn(self.sbx.dir, self.read_answers())

    def test_detached_grandchild_does_not_hang_the_gate(self):
        import time
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        t0 = time.time()
        rc, out = self.run_gate("check", self.answers, env={"FAKE_DAEMON": "1"})
        self.assertEqual(rc, 0, out)
        self.assertLess(time.time() - t0, 20, "must not wait on a grandchild holding stdout")
        self.assertIn("**PASS**", self.read_answers())

    def _with_origin(self):
        env = self.sbx.env()
        bare = os.path.join(self.sbx.dir, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare], check=True,
                       env=env, capture_output=True)
        _git(self.repo, env, "remote", "add", "origin", bare)
        _git(self.repo, env, "fetch", "-q", "origin")
        _git(self.repo, env, "remote", "set-head", "origin", self.branch)

    def test_ratchet_removed_by_the_diff_is_flagged(self):
        self._add_ratchets()
        self._with_origin()
        env = self.sbx.env()
        _git(self.repo, env, "mv", "tests/test_pointer_ratchet.py", "tests/test_pointer_guard.py")
        _git(self.repo, env, "commit", "-q", "-m", "rename")
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 0, out)
        text = self.read_answers()
        self.assertIn("REMOVED by this diff", text)
        self.assertIn("tests/test_pointer_ratchet.py", text)

    def test_source_line_says_when_base_branch_is_unresolvable(self):
        rc, out = self.run_gate("template", "-o", self.answers)
        self.assertEqual(rc, 0, out)
        self.assertIn("default branch not resolvable", self.read_answers())
        commit_files(self.repo, self.sbx.env(), {"CLAUDE.md": "# none\n"})
        rc, out = self.run_gate("template", "-o", self.answers, "--force")
        self.assertEqual(rc, 0, out)
        self.assertIn("this branch has no `## Review Invariants` section (default branch not "
                      "resolvable", self.read_answers())

    def test_markdown_shaped_na_is_accepted(self):
        for shape in ("**N/A because** the diff adds no fallback.",
                      "> N/A because the diff adds no fallback.",
                      "1. N/A because the diff adds no fallback."):
            self.write_answers(GOOD_ANSWERS.replace(
                "N/A because the diff adds no fallback or config read.", shape))
            rc, out = self.run_gate("check", self.answers)
            self.assertEqual(rc, 0, shape + "\n" + out)

    # -- re-review hardening -------------------------------------------------
    def _real_pytest_env(self, extra=None):
        try:
            import pytest
        except ImportError:
            self.skipTest("pytest not importable — SKIPPED")
        env = {"RATCHET_PYTHON": sys.executable,
               "PYTHONPATH": os.path.dirname(os.path.dirname(pytest.__file__))}
        env.update(extra or {})
        return env

    def _failing_ratchet(self, extra_files=None):
        files = {"tests/test_a_ratchet.py": "def test_a():\n    assert False, 'real violation'\n"}
        files.update(extra_files or {})
        commit_files(self.repo, self.sbx.env(), files)
        self.write_answers(GOOD_ANSWERS)

    def test_repo_addopts_quiet_does_not_hide_a_failure(self):
        self._failing_ratchet({"pytest.ini": "[pytest]\naddopts = -q\n"})
        rc, out = self.run_gate("check", self.answers, env=self._real_pytest_env())
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL", self.read_answers())

    def test_coloured_output_does_not_hide_a_failure(self):
        self._failing_ratchet({"pytest.ini": "[pytest]\naddopts = --color=yes\n"})
        env = self._real_pytest_env({"PY_COLORS": "1", "FORCE_COLOR": "1"})
        rc, out = self.run_gate("check", self.answers, env=env)
        self.assertEqual(rc, 1, out)

    def test_exit_one_without_a_summary_fails_closed(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers,
                                env={"FAKE_PYTEST_RC": "1", "FAKE_SUMMARY": ""})
        self.assertEqual(rc, 1, out)

    def test_untracked_python_files_are_refused(self):
        # An untracked conftest can rewrite outcomes; an untracked helper can
        # make a committed ratchet pass only in this tree.
        self._failing_ratchet()
        with open(os.path.join(self.repo, "conftest.py"), "w") as fh:
            fh.write("# untracked\n")
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("conftest.py", out)

    def test_credential_shaped_env_values_are_blanked(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        self.assertEqual(self.run_gate("check", self.answers, env={
            "WAREHOUSE_DSN": "x", "DATABASE_URL": "postgresql://u:p@prod/db"})[0], 0)
        self.assertIn("DB=[]", self._fake_log())
        # Value-based blanking: any env var whose value carries URL userinfo.
        env = {"POSTGRES_URL": "postgresql://admin:p@ss@prod-db:5432/app",
               "FAKE_PYTEST_RC": "4"}
        shim = self.sbx.add_shim("echopy", FAKE_PY.replace(
            'printf \'%s\\n\' "${FAKE_SUMMARY-3 passed in 0.10s}"',
            'printf \'E could not connect to [%s]\\n\' "${POSTGRES_URL-unset}"'))
        env["RATCHET_PYTHON"] = shim
        rc, out = self.run_gate("check", self.answers, env=env)
        self.assertEqual(rc, 0, out)
        self.assertIn("could not connect to []", self.read_answers())

    def test_redact_covers_common_secret_shapes(self):
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hooks"))
        import invariants_gate as g
        cases = {
            "postgresql://admin:p@ss@prod-db:5432/app": "p@ss",
            "Authorization: Bearer sk-live-abc123": "sk-live-abc123",
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI": "wJalrXUtnFEMI",
            "dsn=admin/S3cret@db": "S3cret",
            "api_key: abc123def": "abc123def",
            '{"password": "Hunter2FromConfig"}': "Hunter2FromConfig",
            r'{"password": "a\"AfterTheQuote"}': "AfterTheQuote",
            r"password='a\'AfterTheQuote'": "AfterTheQuote",
            'password="ends in a backslash\\"': "backslash",
            "{'x-api-key': 'sk_live_JSONKEY'}": "sk_live_JSONKEY",
            "pass\x1b[0mword=ANSIhidden": "ANSIhidden",
        }
        for raw, secret in cases.items():
            self.assertNotIn(secret, g.redact(raw), raw)

    def test_removed_ratchets_are_judged_against_the_merge_base(self):
        # main gaining a new ratchet after this branch forked is not a removal.
        self._add_ratchets()
        self._with_origin()
        env = self.sbx.env()
        bare = os.path.join(self.sbx.dir, "origin.git")
        other = os.path.join(self.sbx.dir, "other")
        subprocess.run(["git", "clone", "-q", "-b", self.branch, bare, other], check=True,
                       env=env, capture_output=True)
        commit_files(other, env, {"tests/test_new_ratchet.py": "def test_ok():\n    pass\n"})
        _git(other, env, "push", "-q", "origin", self.branch)
        _git(self.repo, env, "fetch", "-q", "origin")
        self.write_answers(GOOD_ANSWERS)
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("REMOVED", self.read_answers())

    def test_ignored_conftest_is_refused(self):
        # An outcome-rewriting conftest hidden by .git/info/exclude never shows
        # in the diff, so it must not be allowed to steer the run either.
        self._failing_ratchet()
        with open(os.path.join(self.repo, ".git", "info", "exclude"), "a") as fh:
            fh.write("conftest.py\n")
        with open(os.path.join(self.repo, "conftest.py"), "w") as fh:
            fh.write("# ignored\n")
        rc, out = self.run_gate("check", self.answers)
        self.assertEqual(rc, 1)
        self.assertIn("conftest.py", out)
        self.assertNotIn(".gitignore them", out)

    def test_shallow_clone_still_counts_default_branch_invariants(self):
        env = self.sbx.env()
        bare = os.path.join(self.sbx.dir, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare], check=True,
                       env=env, capture_output=True)
        shallow = os.path.join(self.sbx.dir, "shallow")
        subprocess.run(["git", "clone", "-q", "--depth", "1", "--no-single-branch",
                        "file://" + bare, shallow], check=True, env=env, capture_output=True)
        _git(shallow, env, "checkout", "-q", "-b", "me/eng-8-y")
        commit_files(shallow, env, {"CLAUDE.md": "# section deleted by this diff\n"})
        # main moves on; a depth-1 fetch cuts the history, so no merge-base exists.
        _git(self.repo, env, "remote", "add", "origin", bare)
        commit_files(self.repo, env, {"later.txt": "x\n"})
        _git(self.repo, env, "push", "-q", "origin", self.branch)
        _git(shallow, env, "fetch", "-q", "--depth", "1", "origin")
        self.assertNotEqual(subprocess.run(["git", "-C", shallow, "merge-base", "HEAD", "origin/HEAD"],
                                           env=env, capture_output=True).returncode, 0)
        proc = subprocess.run(
            ["python3", self.sbx.hook_path("invariants_gate.py"), "template",
             "-o", self.answers, "--repo-dir", shallow],
            capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("### 1. Tenancy scoping", self.read_answers())

    def test_rerun_replaces_the_ratchets_section(self):
        self._add_ratchets()
        self.write_answers(GOOD_ANSWERS)
        self.assertEqual(self.run_gate("check", self.answers, env={"FAKE_NO_PYTEST": "1"})[0], 0)
        self.assertEqual(self.run_gate("check", self.answers)[0], 0)
        text = self.read_answers()
        self.assertEqual(text.count("### Ratchets"), 1)
        self.assertNotIn("NOT RUNNABLE", text)

    def test_real_pytest_failing_ratchet_blocks(self):
        try:
            import pytest
        except ImportError:
            self.skipTest("pytest not importable — SKIPPED")
        commit_files(self.repo, self.sbx.env(), {
            "tests/test_seeded_ratchet.py": "def test_seeded():\n    assert False, 'seeded violation'\n",
        })
        self.write_answers(GOOD_ANSWERS)
        # The sandbox HOME hides a user-site pytest; point the child at it.
        site = os.path.dirname(os.path.dirname(pytest.__file__))
        rc, out = self.run_gate("check", self.answers,
                                env={"RATCHET_PYTHON": sys.executable, "PYTHONPATH": site})
        self.assertEqual(rc, 1, out)
        self.assertIn("FAIL", self.read_answers())


if __name__ == "__main__":
    unittest.main()
