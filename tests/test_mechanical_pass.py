"""Tests for hooks/mechanical-pass.py -- PRlaunch Phase 0.5.

Every tool is a PATH shim reading markers out of the files it is pointed at,
so the suite is hermetic: no ruff, mypy, tsc, eslint or vitest needs to be
installed, and PATH holds only the shim dir plus /usr/bin:/bin, so a real
tool on the developer's PATH can never answer for a shim. One integration
test uses the real ruff when it is installed.

Markers: a line `# RUFF <code> <message>` is a ruff diagnostic, `# MYPY
<message>` a mypy error, `// TSERR <code> <message>` a tsc error and
`// LINT <rule> <message>` an eslint error.
"""
import os
import re
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from harness import HookSandbox, make_git_repo, make_worktree

FAKE_RUFF = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
log = os.environ.get("FAKE_TOOL_LOG")
if log:
    open(log, "a").write("ruff " + " ".join(args) + "\n")
out = []
# Stand-in for the repo's ruff config: codes listed here are not enabled.
off = open(".fakeruff-off").read().split() if os.path.exists(".fakeruff-off") else []
def scan(name, text):
    for n, line in enumerate(text.splitlines(), 1):
        if "# RUFF " in line:
            code, msg = line.split("# RUFF ", 1)[1].split(" ", 1)
            if code in off:
                continue
            out.append({"code": code, "message": msg, "filename": os.path.abspath(name),
                        "location": {"row": n, "column": 1}})
if "--stdin-filename" in args:
    scan(args[args.index("--stdin-filename") + 1], sys.stdin.read())
else:
    for a in args:
        if "--force-exclude" in args and a.startswith("excluded/"):
            continue
        if a.endswith(".py") and os.path.isfile(a):
            scan(a, open(a).read())
print(json.dumps(out))
'''

FAKE_MYPY = r'''#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
if os.environ.get("FAKE_TOOL_LOG"):
    open(os.environ["FAKE_TOOL_LOG"], "a").write("mypy " + " ".join(args) + "\n")
shadow, files, i = {}, [], 0
while i < len(args):
    if args[i] == "--shadow-file":
        shadow[args[i + 1]] = args[i + 2]; i += 3; continue
    if args[i].endswith(".py"):
        files.append(args[i])
    i += 1
rc = 0
for f in files:
    for n, line in enumerate(open(shadow.get(f, f)).read().splitlines(), 1):
        if "# MYPY " in line:
            print("%s:%d: error: %s  [misc]" % (f, n, line.split("# MYPY ", 1)[1])); rc = 1
        if "# MYPYNOTE" in line:
            print("%s:%d: note: just a note" % (f, n))
sys.exit(rc)
'''

FAKE_TSC = r'''#!/usr/bin/env python3
import os, sys
rc = 0
for root, dirs, names in os.walk("."):
    dirs[:] = [d for d in dirs if d != "node_modules"]
    for name in sorted(names):
        if name.endswith((".ts", ".tsx")):
            path = os.path.normpath(os.path.join(root, name))
            for n, line in enumerate(open(path).read().splitlines(), 1):
                if "// IMPORTS " in line:  # a missing module is a TS2307 here
                    dep = line.split("// IMPORTS ", 1)[1].strip()
                    if not os.path.exists(os.path.join(root, dep)):
                        print("%s(%d,1): error TS2307: Cannot find module './%s'." % (path, n, dep)); rc = 2
                if "// TSERR " in line:
                    code, msg = line.split("// TSERR ", 1)[1].split(" ", 1)
                    # tsc names some files by absolute path, a sibling package's too
                    msg = msg.replace("{cwd}", os.getcwd()).replace("{up}", os.path.dirname(os.getcwd()))
                    print("%s(%d,1): error %s: %s" % (path, n, code, msg)); rc = 2
sys.exit(rc)
'''

FAKE_ESLINT = r'''#!/usr/bin/env python3
import json, os, sys
res = []
for a in sys.argv[1:]:
    if a.endswith((".ts", ".tsx", ".js")) and os.path.isfile(a):
        msgs = []
        for n, line in enumerate(open(a).read().splitlines(), 1):
            if "// LINT " in line:
                rule, msg = line.split("// LINT ", 1)[1].split(" ", 1)
                msgs.append({"ruleId": rule, "message": msg, "severity": 2, "line": n})
            if "// LINTWARN " in line:
                msgs.append({"ruleId": "w", "message": "warn only", "severity": 1, "line": n})
        res.append({"filePath": os.path.abspath(a), "messages": msgs})
print(json.dumps(res))
sys.exit(1 if any(m["severity"] == 2 for r in res for m in r["messages"]) else 0)
'''

FAKE_VITEST = r'''#!/bin/bash
echo "vitest $*" >> "${FAKE_TOOL_LOG:-/dev/null}"
echo "vitest ran: $*"
exit "${FAKE_VITEST_RC:-0}"
'''

FAKE_RATCHET_PY = r'''#!/bin/bash
[[ "$1" == "-c" ]] && { [[ "$2" == *xdist* ]] && exit 1; exit 0; }
printf '%s\n' "${FAKE_SUMMARY-3 passed in 0.10s}"
exit "${FAKE_PYTEST_RC:-0}"
'''


def _alive(pid):
    """Running, not merely an unreaped zombie."""
    st = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(st) and not st.startswith("Z")


def _git(repo, env, *args):
    return subprocess.run(["git", "-C", repo, *args], check=True, env=env,
                          capture_output=True, text=True).stdout.strip()


class MechanicalPassTest(unittest.TestCase):
    def setUp(self):
        self.sbx = HookSandbox()
        self.repo = os.path.join(self.sbx.dir, "svc")
        self.base = make_git_repo(self.repo, "me/eng-1-x", self.sbx.env())
        self.log = os.path.join(self.sbx.dir, "tools.log")
        self.shims = {}
        # The Python shims run under `env python3` with PATH cut down to the
        # shim dir + /usr/bin:/bin: give them this interpreter, wherever it lives.
        os.symlink(sys.executable, os.path.join(self.sbx.bin, "python3"))

    def tearDown(self):
        self.sbx.close()

    # -- helpers ----------------------------------------------------------
    def tools(self, *names):
        table = {"ruff": FAKE_RUFF, "mypy": FAKE_MYPY, "tsc": FAKE_TSC,
                 "eslint": FAKE_ESLINT, "vitest": FAKE_VITEST}
        for name in names:
            self.shims[name] = self.sbx.add_shim(name, table[name])

    def commit(self, files, msg="change"):
        for rel, body in files.items():
            path = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as fh:
                fh.write(body)
        _git(self.repo, self.sbx.env(), "add", "-A")
        _git(self.repo, self.sbx.env(), "commit", "-q", "-m", msg)
        return _git(self.repo, self.sbx.env(), "rev-parse", "HEAD")

    def _git_only(self):
        """A PATH dir holding only git, resolved on the host PATH before a test cuts
        PATH down: git may live outside /usr/bin:/bin (Homebrew)."""
        d = os.path.join(self.sbx.dir, "gitonly")
        if not os.path.isdir(d):
            os.makedirs(d)
            os.symlink(shutil.which("git"), os.path.join(d, "git"))
        return d

    def _path(self, *dirs):
        """The shim dir (or `dirs`), then git, then /usr/bin:/bin."""
        return os.pathsep.join((*(dirs or (self.sbx.bin,)), self._git_only(), "/usr/bin:/bin"))

    def run_pass(self, base=None, env=None):
        extra = {"PATH": self._path(), "FAKE_TOOL_LOG": self.log,
                 "RATCHET_PYTHON": self.sbx.add_shim("ratchetpy", FAKE_RATCHET_PY)}
        extra.update(env or {})
        proc = subprocess.run(
            [sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", self.repo,
             "--base", base or self.base],
            capture_output=True, text=True, env=self.sbx.env(extra))
        return proc.returncode, proc.stdout + proc.stderr

    def _python_only(self):
        """A PATH dir holding only this interpreter as python3 (no tool shims)."""
        d = os.path.join(self.sbx.dir, "pyonly")
        if not os.path.isdir(d):
            os.makedirs(d)
            os.symlink(sys.executable, os.path.join(d, "python3"))
        return d

    def tool_log(self):
        return open(self.log).read() if os.path.exists(self.log) else ""

    # -- python: ruff -------------------------------------------------------
    def test_new_ruff_diagnostic_fails(self):
        self.tools("ruff")
        self.commit({"api/x.py": "import os\n# RUFF F821 Undefined name `foo`\n"})
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertIn("ruff", out)
        self.assertIn("FAIL", out)
        self.assertIn("api/x.py", out)
        self.assertIn("F821", out)

    def test_preexisting_ruff_diagnostic_passes_even_when_its_line_moves(self):
        self.tools("ruff")
        base = self.commit({"api/x.py": "# RUFF F401 `os` imported but unused\n"})
        self.commit({"api/x.py": "x = 1\ny = 2\n# RUFF F401 `os` imported but unused\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"ruff\s+PASS")

    def test_replacing_one_diagnostic_with_another_fails(self):
        # Same count, different identity: the new one is new.
        self.tools("ruff")
        base = self.commit({"api/x.py": "# RUFF F821 Undefined name `a`\n"})
        self.commit({"api/x.py": "# RUFF F821 Undefined name `b`\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertIn("Undefined name `b`", out)
        self.assertNotIn("Undefined name `a`", out)

    def test_a_second_copy_of_an_existing_diagnostic_fails(self):
        self.tools("ruff")
        base = self.commit({"api/x.py": "# RUFF E711 comparison to None\n"})
        self.commit({"api/x.py": "# RUFF E711 comparison to None\n# RUFF E711 comparison to None\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)

    def test_a_new_file_the_ruff_config_excludes_passes(self):
        self.tools("ruff")
        self.commit({"excluded/gen.py": "# RUFF F821 Undefined name `foo`\n"})
        rc, out = self.run_pass()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"ruff\s+PASS")

    def test_only_changed_python_files_are_linted(self):
        self.tools("ruff")
        base = self.commit({"api/old.py": "# RUFF F821 Undefined name `legacy`\n"})
        self.commit({"api/new.py": "x = 1\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertNotIn("api/old.py", self.tool_log())

    # -- python: mypy ---------------------------------------------------------
    def test_new_mypy_error_fails_and_notes_are_ignored(self):
        self.tools("ruff", "mypy")
        base = self.commit({"api/x.py": "x = 1  # MYPYNOTE\n"})
        self.commit({"api/x.py": "x = 1  # MYPYNOTE\ny: int = 'a'  # MYPY Incompatible types\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"mypy\s+FAIL")
        self.assertIn("Incompatible types", out)
        self.assertNotIn("just a note", out)

    def test_preexisting_mypy_error_passes_via_the_base_tree(self):
        self.tools("ruff", "mypy")
        base = self.commit({"api/x.py": "y: int = 'a'  # MYPY Incompatible types\n"})
        self.commit({"api/x.py": "z = 0\ny: int = 'a'  # MYPY Incompatible types\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"mypy\s+PASS")
        caches = re.findall(r"--cache-dir (\S+)", self.tool_log())
        self.assertEqual(caches[1:], [os.path.join(caches[0], "merge-base")])  # shared, a new error reads as old

    def _raw_mypy(self, out, rc=1):
        self.sbx.add_shim("mypy", "#!/bin/bash\ncat <<'X'\n%s\nX\nexit %d\n" % (out, rc))

    def test_mypy_error_end_columns_and_absolute_paths_are_parsed(self):
        # show_error_end / show_absolute_path change the line shape; an error
        # the parser cannot read must never become a PASS.
        self.tools("ruff")
        self.commit({"api/x.py": "x = 1\n"})
        self._raw_mypy("api/x.py:1:10:1:12: error: Incompatible types  [assignment]\n"
                       "%s/api/x.py:1: error: Name \"q\" is not defined  [name-defined]"
                       % os.path.realpath(self.repo))
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertIn("Incompatible types", out)
        self.assertIn("name-defined", out)

    def test_mypy_exit_1_with_no_readable_error_warns(self):
        self.tools("ruff")
        self.commit({"api/x.py": "x = 1\n"})
        self._raw_mypy("something mypy printed that is not an error line")
        rc, out = self.run_pass()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"mypy\s+WARN")

    def test_a_missing_import_counts_only_for_the_repos_own_mypy(self):
        for code in ("import-not-found", "import-untyped"):
            self._raw_mypy("api/x.py:1: error: no such module  [%s]" % code)
            self.commit({"api/x.py": "import fastapi  # %s\n" % code})
            rc, out = self.run_pass()
            self.assertEqual(rc, 0, out)
            self.assertRegex(out, r"mypy\s+PASS")
        vbin = os.path.join(self.repo, ".venv", "bin")
        os.makedirs(vbin)
        shutil.copy(os.path.join(self.sbx.bin, "mypy"), vbin)
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"mypy\s+FAIL")

    def test_mypy_errors_only_in_unchanged_imports_pass(self):
        self.tools("ruff")
        self.commit({"api/x.py": "x = 1\n"})
        self._raw_mypy("api/other.py:3: error: Incompatible types  [assignment]")
        rc, out = self.run_pass()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"mypy\s+PASS")

    def test_non_ascii_file_names_are_checked(self):
        self.tools("ruff")
        self.commit({"api/caf\u00e9.py": "# RUFF F821 Undefined name `foo`\n"})
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertIn("caf\u00e9.py", out)

    def test_untracked_new_files_are_checked(self):
        self.tools("ruff")
        with open(os.path.join(self.repo, "new.py"), "w") as fh:
            fh.write("# RUFF F821 Undefined name `z`\n")
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertIn("new.py", out)

    def test_missing_tool_warns_and_does_not_block(self):
        self.tools("ruff")
        self.commit({"api/x.py": "x = 1\n"})
        # PATH = the shims + git only, so a system mypy can't answer for the missing one.
        rc, out = self.run_pass(env={"PATH": self.sbx.bin + os.pathsep + self._git_only()})
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"mypy\s+WARN")
        self.assertIn("not found", out)

    def test_repo_lint_ratchet_replaces_ruff_and_mypy(self):
        # The repo's one lint command: when the repo ships it, CI and local agree.
        self.tools("ruff", "mypy")
        self.commit({"scripts/lint_ratchet.py": "import sys\nprint('lint-ratchet: 1 new F821')\nsys.exit(1)\n",
                     "api/x.py": "# RUFF F821 Undefined name `foo`\n"})
        rc, out = self.run_pass(env={"RATCHET_PYTHON": sys.executable})
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"lint_ratchet\s+FAIL")
        self.assertIn("lint-ratchet: 1 new F821", out)
        self.assertNotIn("ruff ", self.tool_log())

    def test_repo_lint_ratchet_exit_2_warns_and_does_not_block(self):
        # lint_ratchet.py's contract: exit 2 = tool missing/failed, baseline unreadable
        # or a usage error -- not a new diagnostic, so it warns like check_ratchets.
        self.tools("ruff")
        self.commit({"scripts/lint_ratchet.py":
                     "import sys\nprint('lint-ratchet: mypy not found', file=sys.stderr)\nsys.exit(2)\n",
                     "api/x.py": "x = 1\n"})
        rc, out = self.run_pass(env={"RATCHET_PYTHON": sys.executable})
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"lint_ratchet\s+WARN\s.*lint-ratchet: mypy not found "
                              r"\(not blocking; CI is the backstop\)")

    def test_a_killed_lint_ratchet_warns(self):
        self.commit({"scripts/lint_ratchet.py": "import os\nos.kill(os.getpid(), 9)\n", "api/x.py": "x = 1\n"})
        rc, out = self.run_pass(env={"RATCHET_PYTHON": sys.executable})
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"lint_ratchet\s+WARN\s.*killed by signal 9")

    def test_lint_ratchet_output_is_redacted_and_may_be_any_bytes(self):
        self.commit({"scripts/lint_ratchet.py": "import sys\nsys.stdout.buffer.write("
                     "b'caf\\xe9 postgres://app:hunter2@db/x\\n')\nsys.exit(1)\n", "api/x.py": "x = 1\n"})
        rc, out = self.run_pass(env={"RATCHET_PYTHON": sys.executable})
        self.assertRegex(out, r"lint_ratchet\s+FAIL")
        self.assertIn("caf", out)
        self.assertNotIn("hunter2", out)
        self.assertNotIn("Traceback", out)

    def test_repo_lint_ratchet_green_passes(self):
        self.tools("ruff")
        self.commit({"scripts/lint_ratchet.py": "print('clean')\n",
                     "api/x.py": "# RUFF F821 Undefined name `foo`\n"})
        rc, out = self.run_pass(env={"RATCHET_PYTHON": sys.executable})
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"lint_ratchet\s+PASS")

    # -- typescript -----------------------------------------------------------
    def _ts_project(self, extra=None):
        files = {"web/package.json": "{}\n", "web/tsconfig.json": "{}\n",
                 "web/src/a.ts": "export const a = 1;\n"}
        files.update(extra or {})
        return self.commit(files, "ts project")

    def test_new_tsc_error_fails(self):
        self.tools("tsc", "eslint")
        base = self._ts_project()
        self.commit({"web/src/a.ts": "export const a: number = 'x'; // TSERR TS2322 Type 'string' is not assignable\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"tsc \(web\)\s+FAIL")
        self.assertIn("TS2322", out)

    def test_preexisting_tsc_error_elsewhere_passes_and_cleans_up(self):
        self.tools("tsc", "eslint")
        base = self._ts_project({"web/src/old.ts": "// TSERR TS7006 Parameter 'x' implicitly has an 'any' type\n",
                                 "web/src/abs.ts": "// TSERR TS6059 File '{cwd}/x.ts' is not under 'rootDir'\n",
                                 "web/src/up.ts": "// TSERR TS2339 No 'y' on 'import(\"{up}/shared/x\")'\n"})
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"tsc \(web\)\s+PASS")
        wts = _git(self.repo, self.sbx.env(), "worktree", "list")
        self.assertEqual(len(wts.splitlines()), 1, wts)

    def test_the_base_copy_is_removed_afterwards(self):
        self.tools("tsc", "eslint")
        base = self._ts_project()
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        tmpdir = os.path.join(self.sbx.dir, "tmp")
        os.makedirs(tmpdir)
        rc, out = self.run_pass(base=base, env={"TMPDIR": tmpdir})
        self.assertEqual(rc, 0, out)
        self.assertEqual([d for d in os.listdir(tmpdir) if d.startswith("mechanical-pass-")], [])

    def test_root_package_baseline_includes_its_source_dirs(self):
        # package.json at the repo root: the base copy must hold src/, or every
        # pre-existing tsc error there would read as new.
        self.tools("tsc", "eslint")
        base = self.commit({"package.json": "{}\n", "tsconfig.json": "{}\n",
                            "src/old.ts": "// TSERR TS7006 Parameter 'x' implicitly has an 'any' type\n",
                            "src/a.ts": "export const a = 1;\n"})
        self.commit({"src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"tsc \(\.\)\s+PASS")

    def test_eslint_that_cannot_run_warns_instead_of_passing(self):
        self.tools("tsc")
        self.sbx.add_shim("eslint", "#!/bin/bash\necho 'Invalid configuration' >&2\nexit 2\n")
        base = self._ts_project()
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"eslint \(web\)\s+WARN")
        self.assertNotRegex(out, r"eslint \(web\)\s+PASS")

    def test_a_package_new_on_this_branch_is_baselined_empty(self):
        self.tools("tsc", "eslint")
        self.commit({"web/src/a.ts": "export const a: number = 'x'; // TSERR TS2322 Type 'string' is not assignable\n",
                     "web/package.json": "{}\n", "web/tsconfig.json": "{}\n"})
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"tsc \(web\)\s+FAIL")
        self.assertNotIn("Traceback", out)

    def test_out_of_tree_symlinks_do_not_stop_the_baseline(self):
        # A committed symlink pointing out of the tree, at the root or nested,
        # must not cost the package its tsc/eslint comparison.
        self.tools("tsc", "eslint")
        self.commit({"package.json": "{}\n", "tsconfig.json": "{}\n",
                     "src/old.ts": "// TSERR TS7006 Parameter 'x' implicitly has an 'any' type\n",
                     "src/a.ts": "x\n"})
        os.symlink("../../outside/.env", os.path.join(self.repo, "env-link"))
        os.makedirs(os.path.join(self.repo, "docs"))
        os.symlink("../../outside", os.path.join(self.repo, "docs", "up"))
        base = self.commit({}, "symlinks")
        self.commit({"src/a.ts": "y\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"tsc \(\.\)\s+PASS")
        self.assertNotIn("base tree", out)

    def test_export_ignored_paths_stay_in_the_baseline(self):
        # git archive drops export-ignore paths; the base copy must not.
        self.tools("tsc", "eslint")
        base = self.commit({"package.json": "{}\n", "tsconfig.json": "{}\n", ".gitattributes": "/tests export-ignore\n",
                            "tests/a.ts": "x // LINT r1 existing\n"})
        self.commit({"tests/a.ts": "x // LINT r1 existing\ny\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"eslint \(\.\)\s+PASS")

    def test_killing_the_pass_starts_no_queued_tool(self):
        import signal
        import time
        started = os.path.join(self.sbx.dir, "started")
        sleeper = "#!/bin/bash\necho $$ >> %s\nexec sleep 30\n" % started
        for name in ("ruff", "mypy", "tsc", "eslint"):  # fill all 4 workers
            self.sbx.add_shim(name, sleeper)
        self.tools("vitest")
        base = self._ts_project({"web/src/no-x.test.ts": "x\n"})
        self.commit({"api/x.py": "x = 1\n", "web/src/a.ts": "export const a = 2;\n"})
        env = self.sbx.env({"PATH": self._path(), "FAKE_TOOL_LOG": self.log})
        proc = subprocess.Popen([sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", self.repo,
                                 "--base", base], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 20
        while time.time() < deadline and (not os.path.exists(started) or len(open(started).read().split()) < 4):
            time.sleep(0.1)
        try:
            n = len(open(started).read().split()) if os.path.exists(started) else 0
            self.assertEqual(n, 4, "setup: the 4 workers were not all busy, so vitest was never queued")
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=20)
            time.sleep(0.5)
        finally:
            proc.kill()
            live = [p for p in open(started).read().split() if _alive(p)] if os.path.exists(started) else []
            for p in live:
                subprocess.run(["kill", "-9", p])
        self.assertNotIn("vitest", self.tool_log(), "a queued tool started after the pass was killed")
        self.assertEqual(live, [])

    def test_a_hangup_then_a_second_signal_leaves_no_base_copy(self):
        # mypy hangs the pass up, and a TERM lands while the base copy is being removed.
        tmp = os.path.join(self.sbx.dir, "tmp")
        os.makedirs(tmp)
        self.tools("ruff")
        self.sbx.add_shim("mypy", "#!/bin/bash\nkill -HUP $PPID\nexec sleep 30\n")
        self.commit({"api/x.py": "x = 1\n"})
        hook = self.sbx.hook_path("mechanical-pass.py")
        driver = (
            "import importlib.util, os, shutil, signal, sys\n"
            "signal.signal(signal.SIGHUP, signal.SIG_DFL)\n"
            "spec = importlib.util.spec_from_file_location('mp', sys.argv[1])\n"
            "mp = importlib.util.module_from_spec(spec); spec.loader.exec_module(mp)\n"
            "real = shutil.rmtree\n"
            "def rmtree(path, **kw):\n"
            "    os.kill(os.getpid(), signal.SIGTERM)\n"
            "    real(path, **kw)\n"
            "shutil.rmtree = rmtree\n"
            "del sys.argv[1]\n"
            "sys.exit(mp.main())\n")
        proc = subprocess.run([sys.executable, "-c", driver, hook, "--repo-dir", self.repo, "--base", self.base],
                              capture_output=True, text=True, timeout=60,
                              env=self.sbx.env({"PATH": self._path(), "TMPDIR": tmp}))
        self.assertEqual(proc.returncode, 128 + 1, proc.stdout + proc.stderr)
        self.assertEqual([d for d in os.listdir(tmp) if d.startswith("mechanical-pass-")], [])

    def test_killing_the_pass_takes_its_tools_with_it(self):
        import signal
        import time
        pidfile = os.path.join(self.sbx.dir, "mypy.pid")
        self.tools("ruff")
        self.sbx.add_shim("mypy", "#!/bin/bash\necho $$ > %s\nexec sleep 30\n" % pidfile)
        self.commit({"api/x.py": "x = 1\n"})
        env = self.sbx.env({"PATH": self._path()})
        proc = subprocess.Popen([sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", self.repo,
                                 "--base", self.base], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 20
        while not os.path.exists(pidfile) and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.3)
        try:
            self.assertTrue(os.path.exists(pidfile), "mypy never started")
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=20)
            time.sleep(0.3)
        finally:
            proc.kill()
            pid = int(open(pidfile).read()) if os.path.exists(pidfile) else None
            alive = pid is not None and _alive(pid)
            if alive:
                subprocess.run(["kill", "-9", str(pid)])
        self.assertFalse(alive, "mypy outlived the killed pass")

    def test_killing_the_pass_takes_a_running_ratchet_run_with_it(self):
        import signal
        import time
        pidfile = os.path.join(self.sbx.dir, "pytest.pid")
        self.tools("ruff", "mypy")
        py = self.sbx.add_shim("slowpy", '#!/bin/bash\n[[ "$1" == "-c" ]] && { [[ "$2" == *xdist* ]] && exit 1; exit 0; }\necho $$ > %s\nexec sleep 30\n' % pidfile)
        self.commit({"api/x.py": "x = 1\n", "tests/test_x_ratchet.py": "def test_ok():\n    pass\n"})
        env = self.sbx.env({"PATH": self._path(), "RATCHET_PYTHON": py})
        proc = subprocess.Popen([sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", self.repo,
                                 "--base", self.base], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.time() + 20
        while not os.path.exists(pidfile) and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.3)
        t0 = time.time()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(timeout=15)
        finally:
            proc.kill()
            proc.wait()
            pid = int(open(pidfile).read()) if os.path.exists(pidfile) else None
            time.sleep(0.3)
            alive = pid is not None and _alive(pid)
            if alive:
                subprocess.run(["kill", "-9", str(pid)])
        self.assertIsNotNone(pid, "the ratchet pytest never started")
        self.assertLess(time.time() - t0, 15)
        self.assertFalse(alive, "the ratchet pytest outlived the killed pass")

    def test_killing_the_pass_without_pgrep_still_exits_cleanly(self):
        import signal
        import time
        pidfile = os.path.join(self.sbx.dir, "mypy.pid")
        self.tools("ruff")
        self.sbx.add_shim("mypy", "#!/bin/bash\necho $$ > %s\nexec /bin/sleep 30\n" % pidfile)
        self.commit({"api/x.py": "x = 1\n"})
        env = self.sbx.env({"PATH": self.sbx.bin + os.pathsep + self._git_only()})
        proc = subprocess.Popen([sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", self.repo,
                                 "--base", self.base], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True)
        deadline = time.time() + 20
        while not os.path.exists(pidfile) and time.time() < deadline:
            time.sleep(0.1)
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 128 + signal.SIGTERM, out)
        self.assertNotIn("Traceback", out)

    def test_guards_still_run_when_the_base_tree_cannot_be_extracted(self):
        self.tools("tsc", "eslint", "vitest")
        base = self._ts_project({"web/src/no-fetch.test.ts": "x\n"})
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        real = shutil.which("git")
        self.sbx.add_shim("git", '#!/bin/bash\nfor a in "$@"; do [[ "$a" == checkout-index ]] && '
                          '{ echo "fatal: disk full" >&2; exit 128; }; done\nexec %s "$@"\n' % real)
        rc, out = self.run_pass(base=base)
        self.assertRegex(out, r"base tree\s+WARN")
        self.assertRegex(out, r"vitest guards \(web\)\s+PASS")

    def test_a_timed_out_tool_takes_its_children_with_it(self):
        self.tools("tsc")
        pidfile = os.path.join(self.sbx.dir, "child.pid")
        self.sbx.add_shim("eslint", "#!/bin/bash\nsleep 60 &\necho $! > %s\nwait\n" % pidfile)
        base = self._ts_project()
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base, env={"MECH_TIMEOUT": "2"})
        self.assertRegex(out, r"eslint \(web\)\s+WARN")
        pid = int(open(pidfile).read())
        alive = _alive(pid)
        if alive:
            subprocess.run(["kill", str(pid)])
        self.assertFalse(alive, "the timed-out tool's child is still running")

    def test_nested_workspace_package_finds_hoisted_tools_and_ancestor_configs(self):
        # A nested workspace package (frontend/apps/embed): tsc lives in frontend/node_modules/.bin
        # and the package's tsconfig extends ../../tsconfig.base.json.
        nm = os.path.join(self.repo, "frontend", "node_modules", ".bin")
        os.makedirs(nm)
        with open(os.path.join(self.repo, ".git", "info", "exclude"), "a") as fh:
            fh.write("node_modules/\n")
        tsc = FAKE_TSC.replace("rc = 0\n", "rc = 0\nimport json\next = json.load(open('tsconfig.json')).get('extends')\n"
                               "if ext and not os.path.isfile(ext):\n"
                               "    print(\"error TS5083: Cannot read file '%s'.\" % ext); sys.exit(2)\n", 1)
        with open(os.path.join(nm, "tsc"), "w") as fh:
            fh.write(tsc)
        os.chmod(os.path.join(nm, "tsc"), 0o755)
        self.tools("eslint")
        base = self.commit({
            "frontend/package.json": "{}\n", "frontend/tsconfig.base.json": "{}\n",
            "frontend/apps/embed/package.json": "{}\n",
            "frontend/apps/embed/tsconfig.json": '{"extends": "../../tsconfig.base.json"}\n',
            "frontend/apps/embed/src/old.ts": "// TSERR TS7006 Parameter 'init' implicitly has an 'any' type\n",
            "frontend/apps/embed/src/a.ts": "export const a = 1;\n"})
        self.commit({"frontend/apps/embed/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"tsc \(frontend/apps/embed\)\s+PASS")

    def test_a_renamed_file_keeps_its_baseline(self):
        self.tools("ruff", "mypy")
        base = self.commit({"api/old_name.py": "import os  # RUFF F401 `os` imported but unused\n"
                                               "y: int = 'a'  # MYPY Incompatible types\n"})
        _git(self.repo, self.sbx.env(), "mv", "api/old_name.py", "api/new_name.py")
        _git(self.repo, self.sbx.env(), "commit", "-qm", "rename")
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"ruff\s+PASS")
        self.assertRegex(out, r"mypy\s+PASS")

    def test_a_renamed_ts_file_keeps_its_eslint_baseline(self):
        self.tools("tsc", "eslint")
        base = self._ts_project({"web/src/old.ts": "x // LINT no-var Unexpected var\n"})
        _git(self.repo, self.sbx.env(), "mv", "web/src/old.ts", "web/src/renamed.ts")
        _git(self.repo, self.sbx.env(), "commit", "-qm", "rename")
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"eslint \(web\)\s+PASS")

    def test_a_file_moved_into_a_new_package_keeps_its_eslint_baseline(self):
        # shared/ did not exist at the merge-base: the baseline is the file's
        # source package, not a lookup inside a directory that wasn't there.
        self.tools("eslint")
        base = self.commit({"web/package.json": "{}\n", "web/src/old.ts": "x // LINT no-var Unexpected var\n"})
        os.makedirs(os.path.join(self.repo, "shared", "src"))
        with open(os.path.join(self.repo, "shared", "package.json"), "w") as fh:
            fh.write("{}\n")
        _git(self.repo, self.sbx.env(), "add", "shared/package.json")
        _git(self.repo, self.sbx.env(), "mv", "web/src/old.ts", "shared/src/old.ts")
        _git(self.repo, self.sbx.env(), "commit", "-qm", "move")
        rc, out = self.run_pass(base=base)
        self.assertRegex(out, r"eslint \(shared\)\s+PASS")
        self.assertEqual(rc, 0, out)

    def test_a_js_only_change_runs_tsc(self):
        # A project that checks JavaScript (allowJs/checkJs) type-checks .js too.
        self.tools("eslint")
        self.sbx.add_shim("tsc", "#!/bin/bash\nif grep -q TSERR src/a.js; then\n"
                          "  echo \"src/a.js(1,1): error TS2322: Type 'string' is not assignable to type 'number'.\"; exit 2\nfi\n")
        base = self.commit({"web/package.json": "{}\n", "web/tsconfig.json": "{}\n", "web/src/a.js": "x\n"})
        self.commit({"web/src/a.js": "x // TSERR\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"tsc \(web\)\s+FAIL")

    def test_ruff_baseline_uses_the_merge_base_config(self):
        # This branch turns F401 on: a file it touches that already had an
        # unused import gets a diagnostic the base config never reported.
        self.tools("ruff")
        base = self.commit({".fakeruff-off": "F401\n", "api/x.py": "import os  # RUFF F401 `os` imported but unused\n"})
        _git(self.repo, self.sbx.env(), "rm", "-q", ".fakeruff-off")
        self.commit({"api/x.py": "import os  # RUFF F401 `os` imported but unused\nx = 1\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertIn("F401", out)

    def test_tsconfig_extending_a_sibling_directory_keeps_its_baseline(self):
        nm = os.path.join(self.repo, "apps", "node_modules", ".bin")
        os.makedirs(nm)
        with open(os.path.join(self.repo, ".git", "info", "exclude"), "a") as fh:
            fh.write("node_modules/\n")
        tsc = FAKE_TSC.replace("rc = 0\n", "rc = 0\nimport json\next = json.load(open('tsconfig.json')).get('extends')\n"
                               "if ext and not os.path.isfile(ext):\n"
                               "    print(\"error TS5083: Cannot read file '%s'.\" % ext); sys.exit(2)\n", 1)
        with open(os.path.join(nm, "tsc"), "w") as fh:
            fh.write(tsc)
        os.chmod(os.path.join(nm, "tsc"), 0o755)
        self.tools("eslint")
        base = self.commit({"apps/package.json": "{}\n", "apps/shared/tsconfig.json": "{}\n",
                            "apps/web/package.json": "{}\n",
                            "apps/web/tsconfig.json": '{"extends": "../shared/tsconfig.json"}\n',
                            "apps/web/src/old.ts": "// TSERR TS7006 Parameter 'x' implicitly has an 'any' type\n",
                            "apps/web/src/a.ts": "export const a = 1;\n"})
        self.commit({"apps/web/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"tsc \(apps/web\)\s+PASS")

    def test_a_deleted_source_still_runs_tsc(self):
        self.tools("tsc", "eslint")
        base = self._ts_project({"web/src/b.ts": "// IMPORTS a.ts\n"})
        _git(self.repo, self.sbx.env(), "rm", "-q", "web/src/a.ts")
        _git(self.repo, self.sbx.env(), "commit", "-qm", "delete a.ts")
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"tsc \(web\)\s+FAIL")
        self.assertIn("TS2307", out)

    def test_guard_tests_belong_to_their_own_package(self):
        self.tools("tsc", "eslint", "vitest")
        base = self.commit({"package.json": "{}\n", "tsconfig.json": "{}\n", "src/a.ts": "x\n",
                            "src/no-root.test.ts": "x\n",
                            "web/package.json": "{}\n", "web/src/no-web.test.ts": "x\n"})
        self.commit({"src/a.ts": "y\n"})
        rc, out = self.run_pass(base=base)
        line = [ln for ln in self.tool_log().splitlines() if ln.startswith("vitest")][0]
        self.assertIn("src/no-root.test.ts", line)
        self.assertNotIn("no-web", line)

    def test_a_detached_helper_holding_the_pipe_cannot_hang_a_timeout(self):
        import time
        self.tools("tsc")
        self.sbx.add_shim("eslint", "#!/bin/bash\n%s -c 'import subprocess; subprocess.Popen([\"sleep\", \"40\"], "
                          "start_new_session=True)'\nsleep 40\n" % sys.executable)
        base = self._ts_project()
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        t0 = time.time()
        rc, out = self.run_pass(base=base, env={"MECH_TIMEOUT": "2"})
        self.assertLess(time.time() - t0, 30, out)
        self.assertRegex(out, r"eslint \(web\)\s+WARN")

    def test_mypy_baseline_uses_the_merge_base_config(self):
        # Stand-in config: a .fakemypy-off file disables the check on its side.
        self.tools("ruff")
        self.sbx.add_shim("mypy", FAKE_MYPY.replace("rc = 0\n", "rc = 0\nif os.path.exists('.fakemypy-off'): files = []\n", 1))
        base = self.commit({".fakemypy-off": "x\n", "api/x.py": "def f(a):  # MYPY Function is missing a type annotation\n"})
        _git(self.repo, self.sbx.env(), "rm", "-q", ".fakemypy-off")
        self.commit({"api/x.py": "def f(a):  # MYPY Function is missing a type annotation\n    return a\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"mypy\s+FAIL")

    def test_a_tool_that_cannot_launch_warns_and_the_rest_still_report(self):
        self.tools("ruff")
        self.sbx.add_shim("mypy", "#!/no/such/interpreter\n")
        self.commit({"api/x.py": "# RUFF F821 Undefined name `foo`\n"})
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"ruff\s+FAIL")
        self.assertRegex(out, r"mypy\s+WARN")
        self.assertNotIn("Traceback", out)

    def test_non_ascii_guard_files_are_found(self):
        self.tools("tsc", "eslint", "vitest")
        base = self._ts_project({"web/src/caf\u00e9/no-fetch.test.ts": "x\n"})
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base)
        self.assertRegex(out, r"vitest guards \(web\)\s+PASS")

    def test_a_cross_package_move_type_checks_the_source_package(self):
        self.tools("tsc", "eslint")
        base = self.commit({"web/package.json": "{}\n", "web/tsconfig.json": "{}\n",
                            "web/src/a.ts": "export const a = 1;\n", "web/src/b.ts": "// IMPORTS a.ts\n",
                            "shared/package.json": "{}\n", "shared/tsconfig.json": "{}\n"})
        os.makedirs(os.path.join(self.repo, "shared", "src"))
        _git(self.repo, self.sbx.env(), "mv", "web/src/a.ts", "shared/src/a.ts")
        _git(self.repo, self.sbx.env(), "commit", "-qm", "move")
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"tsc \(web\)\s+FAIL")

    def test_a_deletion_only_branch_still_runs_the_ratchets(self):
        self.tools("ruff")
        base = self.commit({"api/old.py": "x = 1\n", "tests/test_x_ratchet.py": "def test_ok():\n    pass\n"})
        _git(self.repo, self.sbx.env(), "rm", "-q", "api/old.py")
        _git(self.repo, self.sbx.env(), "commit", "-qm", "delete")
        rc, out = self.run_pass(base=base, env={"FAKE_SUMMARY": "1 failed in 0.1s", "FAKE_PYTEST_RC": "1"})
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"ratchets\s+FAIL")

    def test_a_config_only_change_runs_tsc(self):
        self.tools("tsc", "eslint")
        base = self._ts_project()
        self.commit({"web/tsconfig.json": '{"strict": true}\n'})  # the only change
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"tsc \(web\)\s+PASS")
        self.assertNotRegex(out, r"eslint \(web\)\s+(PASS|FAIL)")  # no source to lint

    def test_deleting_an_extended_config_runs_tsc(self):
        self.tools("eslint")
        tsc = FAKE_TSC.replace("rc = 0\n", "rc = 0\nimport json\next = json.load(open('tsconfig.json')).get('extends')\n"
                               "if ext and not os.path.isfile(ext):\n"
                               "    print(\"error TS5083: Cannot read file '%s'.\" % ext); sys.exit(2)\n", 1)
        self.sbx.add_shim("tsc", tsc)
        base = self._ts_project({"web/tsconfig.base.json": "{}\n",
                                 "web/tsconfig.json": '{"extends": "./tsconfig.base.json"}\n'})
        os.unlink(os.path.join(self.repo, "web/tsconfig.base.json"))  # the only change
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"tsc \(web\)\s+FAIL")
        self.assertIn("TS5083", out)

    def test_unreadable_ruff_output_warns_and_the_rest_still_report(self):
        self.tools("mypy")
        self.sbx.add_shim("ruff", "#!/bin/bash\necho 'ruff 9.9 -- a new version is available'\necho '[]'\n")
        self.commit({"api/x.py": "x = 1  # MYPY Name is not defined\n"})
        rc, out = self.run_pass()
        self.assertRegex(out, r"ruff\s+WARN")
        self.assertRegex(out, r"mypy\s+FAIL")
        self.assertNotIn("Traceback", out)

    def test_a_project_level_tsc_error_is_compared(self):
        self.tools("eslint")
        self.sbx.add_shim("tsc", "#!/bin/bash\nif grep -q broken tsconfig.json; then\n"
                          "  echo \"error TS18003: No inputs were found in config file 'tsconfig.json'.\"; exit 2\nfi\n")
        base = self._ts_project()
        self.commit({"web/tsconfig.json": '{"include": ["broken/**"]}\n'})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"tsc \(web\)\s+FAIL")
        self.assertIn("TS18003", out)

    def test_a_tsc_error_whose_detail_changes_is_new(self):
        self.tools("eslint")
        self.sbx.add_shim("tsc", "#!/bin/bash\nt=$(cat src/a.ts)\n"
                          "echo \"src/a.ts(1,1): error TS2322: Type '{ x: $t; }' is not assignable to type 'T'.\" | sed 's/{ x: [a-z]*; }/{ x: ... }/'\n"
                          "echo \"  Types of property 'x' are incompatible.\"\n"
                          "echo \"    Type '$t' is not assignable to type 'number'.\"\nexit 2\n")
        base = self.commit({"web/package.json": "{}\n", "web/tsconfig.json": "{}\n", "web/src/a.ts": "string\n"})
        self.commit({"web/src/a.ts": "boolean\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertIn("boolean", out)

    def test_a_deleted_js_file_still_runs_the_guards(self):
        self.tools("tsc", "eslint", "vitest")
        base = self._ts_project({"web/src/client.js": "x\n", "web/src/no-x.test.ts": "x\n"})
        _git(self.repo, self.sbx.env(), "rm", "-q", "web/src/client.js")
        _git(self.repo, self.sbx.env(), "commit", "-qm", "delete")
        rc, out = self.run_pass(base=base)
        self.assertRegex(out, r"vitest guards \(web\)\s+PASS")

    def test_new_eslint_error_fails_and_warnings_do_not(self):
        self.tools("tsc", "eslint")
        base = self._ts_project()
        self.commit({"web/src/a.ts": "export const a = 1; // LINT no-unused-vars 'q' is unused\n// LINTWARN\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"eslint \(web\)\s+FAIL")
        self.assertIn("no-unused-vars", out)
        self.assertNotIn("warn only", out)

    def test_guard_tests_in_the_changed_area_run_with_vitest(self):
        self.tools("tsc", "eslint", "vitest")
        base = self._ts_project({"web/src/no-raw-fetch.test.ts": "x\n", "web/src/auth-guard.test.tsx": "x\n",
                                 "web/src/plain.test.ts": "x\n", "other/no-x.test.ts": "x\n"})
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base, env={"FAKE_VITEST_RC": "1"})
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"vitest guards \(web\)\s+FAIL")
        line = [ln for ln in self.tool_log().splitlines() if ln.startswith("vitest")][0]
        self.assertIn("src/no-raw-fetch.test.ts", line)
        self.assertIn("src/auth-guard.test.tsx", line)
        self.assertNotIn("plain.test.ts", line)
        self.assertNotIn("other/", line)
        self.assertIn("--reporter=default", line)  # a config's junit or json has none of the text we read

    def test_guard_tests_passing(self):
        self.tools("tsc", "eslint", "vitest")
        base = self._ts_project({"web/src/no-raw-fetch.test.ts": "x\n"})
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"vitest guards \(web\)\s+PASS")

    def test_guards_without_a_verdict_warn(self):
        self.tools("tsc", "eslint")
        base = self._ts_project({"web/e2e/auth-guard.test.ts": "x\n"})
        self.commit({"web/src/a.ts": "export const a = 2;\n"})
        for body, why in (("echo 'No test files found, exiting with code 1' >&2; exit 1", "includes none of the 1"),
                          ("kill -9 $$", "killed by signal 9")):
            self.sbx.add_shim("vitest", "#!/bin/bash\n%s\n" % body)
            rc, out = self.run_pass(base=base)
            self.assertEqual(rc, 0, out)
            self.assertRegex(out, r"vitest guards \(web\)\s+WARN\s.*" + why)
        # A guard that fails with such a message of its own still fails the pass.
        for text in ("Error: No test files found for src/pay.ts",
                     "No test files found, exiting with code 1\n Test Files  1 failed (1)"):
            self.sbx.add_shim("vitest", "#!/bin/bash\necho '%s'; exit 1\n" % text)
            rc, out = self.run_pass(base=base)
            self.assertEqual(rc, 1, out)
            self.assertRegex(out, r"vitest guards \(web\)\s+FAIL")

    def test_an_untracked_guard_file_runs(self):
        self.tools("tsc", "eslint", "vitest")
        base = self._ts_project()
        with open(os.path.join(self.repo, "web", "src", "no-x.test.ts"), "w") as fh:
            fh.write("x\n")
        rc, out = self.run_pass(base=base)
        self.assertRegex(out, r"vitest guards \(web\)\s+PASS")
        self.assertIn("vitest run src/no-x.test.ts", self.tool_log())

    # -- ratchets (via invariants_gate.py) ------------------------------------
    def test_failing_ratchet_fails_the_pass(self):
        self.tools("ruff")
        self.commit({"tests/test_x_ratchet.py": "def test_ok():\n    pass\n"})
        rc, out = self.run_pass(env={
            "FAKE_SUMMARY": "WARNING noisy log line\nFAILED tests/test_x_ratchet.py::test_ok - boom\n"
                            "1 failed, 2 passed in 0.10s", "FAKE_PYTEST_RC": "1"})
        self.assertEqual(rc, 1, out)
        self.assertRegex(out, r"ratchets\s+FAIL")
        self.assertIn("FAILED tests/test_x_ratchet.py::test_ok", out)  # names the failing ratchet
        self.assertNotIn("noisy log line", out)

    def test_a_ratchets_own_repo_is_not_the_users_inside_a_git_hook(self):
        self.tools("ruff")
        head = self.commit({"tests/test_x_ratchet.py": "def test_ok():\n    pass\n"})
        own = os.path.join(self.sbx.dir, "own")
        os.makedirs(own)
        py = self.sbx.add_shim("committer", '#!/bin/bash\n[[ "$1" == "-c" ]] && { [[ "$2" == *xdist* ]] && exit 1; exit 0; }\n'
                               'cd %s && git init -q . && git -c user.name=t -c user.email=t@example.com '
                               'commit -q --allow-empty -m stray && echo "1 passed in 0.10s"\n' % own)
        rc, out = self.run_pass(env={"RATCHET_PYTHON": py, "GIT_DIR": os.path.join(self.repo, ".git")})
        self.assertRegex(out, r"ratchets\s+PASS")
        self.assertEqual(_git(self.repo, self.sbx.env(), "rev-parse", "HEAD"), head)

    def test_unrunnable_ratchets_warn(self):
        self.tools("ruff")
        self.commit({"tests/test_x_ratchet.py": "def test_ok():\n    pass\n"})
        rc, out = self.run_pass(env={"FAKE_SUMMARY": "2 errors in 0.10s", "FAKE_PYTEST_RC": "1"})
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"ratchets\s+WARN")
        self.assertIn("NOT RUNNABLE", out)

    def test_passing_ratchets(self):
        self.tools("ruff")
        self.commit({"tests/test_x_ratchet.py": "def test_ok():\n    pass\n"})
        rc, out = self.run_pass()
        self.assertEqual(rc, 0, out)
        self.assertRegex(out, r"ratchets\s+PASS")

    # -- plumbing -------------------------------------------------------------
    def test_no_changes_is_a_clean_no_op(self):
        rc, out = self.run_pass()
        self.assertEqual(rc, 0, out)
        self.assertIn("no changed files", out)

    def test_uncommitted_changes_are_included(self):
        self.tools("ruff")
        with open(os.path.join(self.repo, "dirty.py"), "w") as fh:
            fh.write("# RUFF F821 Undefined name `z`\n")
        _git(self.repo, self.sbx.env(), "add", "dirty.py")
        rc, out = self.run_pass()
        self.assertEqual(rc, 1, out)
        self.assertIn("dirty.py", out)

    def test_reports_wall_time(self):
        self.tools("ruff")
        self.commit({"api/x.py": "x = 1\n"})
        rc, out = self.run_pass()
        self.assertRegex(out, r"mechanical-pass: (OK|FAIL).* in \d+\.\ds")

    def test_default_base_is_the_merge_base_with_origin_head(self):
        self.tools("ruff")
        env = self.sbx.env()
        bare = os.path.join(self.sbx.dir, "origin.git")
        subprocess.run(["git", "clone", "-q", "--bare", self.repo, bare], check=True, env=env,
                       capture_output=True)
        _git(self.repo, env, "remote", "add", "origin", bare)
        _git(self.repo, env, "fetch", "-q", "origin")
        _git(self.repo, env, "remote", "set-head", "origin", "me/eng-1-x")
        self.commit({"api/x.py": "# RUFF F821 Undefined name `foo`\n"})
        proc = subprocess.run(
            [sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", self.repo],
            capture_output=True, text=True,
            env=self.sbx.env({"PATH": self._path()}))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(self.base[:8], proc.stdout)

    def test_unresolvable_base_is_a_usage_error(self):
        proc = subprocess.run(
            [sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", self.repo],
            capture_output=True, text=True, env=self.sbx.env())
        self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
        self.assertIn("--base", proc.stderr)

    def test_a_worktree_uses_the_main_clones_venv(self):
        # Worktrees have no .venv; the main clone's is the repo's environment,
        # so ruff and the ratchet interpreter come from there.
        vbin = os.path.join(self.repo, ".venv", "bin")
        os.makedirs(vbin)
        for name, body in (("ruff", FAKE_RUFF), ("python", FAKE_RATCHET_PY)):
            with open(os.path.join(vbin, name), "w") as fh:
                fh.write(body)
            os.chmod(os.path.join(vbin, name), 0o755)
        with open(os.path.join(self.repo, ".git", "info", "exclude"), "a") as fh:
            fh.write(".venv/\n")
        wt = os.path.join(self.sbx.dir, "wt")
        make_worktree(self.repo, wt, "me/eng-2-y", self.sbx.env())
        for rel, body in (("tests/test_x_ratchet.py", "def test_ok():\n    pass\n"),
                          ("api/x.py", "# RUFF F821 Undefined name `foo`\n")):
            os.makedirs(os.path.dirname(os.path.join(wt, rel)), exist_ok=True)
            with open(os.path.join(wt, rel), "w") as fh:
                fh.write(body)
        _git(wt, self.sbx.env(), "add", "-A")
        proc = subprocess.run(
            [sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", wt, "--base", self.base],
            capture_output=True, text=True,
            env=self.sbx.env({"PATH": self._path(self._python_only()),
                              "FAKE_SUMMARY": "1 failed in 0.1s", "FAKE_PYTEST_RC": "1"}))
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, out)
        self.assertRegex(out, r"ruff\s+FAIL")
        self.assertRegex(out, r"ratchets\s+FAIL")

    def test_mypy_cache_lives_in_the_main_clone(self):
        self.tools("ruff", "mypy")
        wt = os.path.join(self.sbx.dir, "wt")
        make_worktree(self.repo, wt, "me/eng-3-z", self.sbx.env())
        with open(os.path.join(wt, "x.py"), "w") as fh:
            fh.write("x = 1\n")
        _git(wt, self.sbx.env(), "add", "-A")
        proc = subprocess.run(
            [sys.executable, self.sbx.hook_path("mechanical-pass.py"), "--repo-dir", wt, "--base", self.base],
            capture_output=True, text=True,
            env=self.sbx.env({"PATH": self._path(), "FAKE_TOOL_LOG": self.log}))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        mypy_line = [ln for ln in self.tool_log().splitlines() if ln.startswith("mypy ")][0]
        self.assertIn("--cache-dir %s" % os.path.join(os.path.realpath(self.repo), ".mypy_cache"), mypy_line)

    def test_real_ruff_catches_a_new_undefined_name(self):
        ruff = shutil.which("ruff")
        if not ruff:
            self.skipTest("ruff not installed -- SKIPPED")
        os.symlink(ruff, os.path.join(self.sbx.bin, "ruff"))
        base = self.commit({"pyproject.toml": "[tool.ruff.lint]\nselect = [\"F\"]\n",
                            "api/x.py": "import os\n"})
        self.commit({"api/x.py": "import os\n\n\ndef f():\n    return undefined_thing\n"})
        rc, out = self.run_pass(base=base)
        self.assertEqual(rc, 1, out)
        self.assertIn("F821", out)
        self.assertNotIn("F401", out)  # pre-existing unused import: baseline


if __name__ == "__main__":
    unittest.main()
