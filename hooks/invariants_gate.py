#!/usr/bin/env python3
"""invariants_gate.py -- the pre-PR Review Invariants checklist + ratchet gate.

PRlaunch Phase 1.5. Harness-agnostic on purpose: it is a CLI that PRlaunch.md
tells every agent to run, and `prlaunch-gate.sh record invariants` calls
`check` before stamping the ledger, so it does not depend on Claude Code hooks
(a codex run gets no hooks at all).

  template [--repo-dir D] [-o PATH] [--force]
      Write a checklist skeleton: one `### <invariant>` per rule in the target
      repo's `## Review Invariants` section (CLAUDE.md, then AGENTS.md), or the
      generic set when the repo has none: the `## Generic Review Invariants`
      section of the commonly-missed lens file (COMMONLY_MISSED_SOURCE when it
      is a local file, else commonly-missed.py's cache), else a built-in three.
      PATH defaults to `prlaunch-gate.sh path --invariants`, outside the work
      tree so it is never committed.

  check [--repo-dir D] [PATH]
      1. Run the repo's ratchet/allowlist tests and (re)write the `### Ratchets`
         section of PATH with the result.
      2. Validate that every invariant is answered with `path:line` evidence
         (repo-relative, the file exists at HEAD, the line is in range; a name
         with no extension that is not a file at HEAD is read as prose) or
         `N/A because <reason>`.
      Exit 1 on an unanswered invariant, bad evidence, or a failing ratchet.

`check` refuses a tree with uncommitted changes to tracked files, or untracked
files pytest would load: the ledger stamps HEAD, so HEAD is what gets checked,
and evidence must be committed there.

Ratchets: every tracked `test_*.py` whose name contains `ratchet` or
`allowlist`, run in ONE pytest call (--continue-on-collection-errors, -rfE,
--color=no) with database-looking variables and any credentialed URL blanked and
PYTEST_ADDOPTS / PY_COLORS / FORCE_COLOR dropped (some suites refuse to start
while a DB URL points at a production host) under a hard timeout
(RATCHET_TIMEOUT, default 300s), with `-n 2` when pytest-xdist is importable.
A real test failure ("N failed" or a FAILED line) blocks, even one reported
before a timeout (pytest is interrupted first, so it prints its summary), and so
does an exit 1 with no parseable output (fail closed). pytest missing, setup
errors with no failures, nothing executed (all skipped), or a timeout with no
failure reported is recorded as NOT RUNNABLE / TIMED OUT -- CI on the PR is the
backstop.
Ratchets on the default branch but gone at HEAD are listed as REMOVED, and
RATCHET_PYTHON / RATCHET_TIMEOUT overrides are written into the checklist.
Output written to the checklist is redacted of URL credentials and key=value
secrets. The interpreter is
RATCHET_PYTHON, else <repo>/.venv/bin/python, else python3.
"""
import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile

LENS_CACHE = os.path.join("~", ".claude", "review", "commonly-missed.md")
# Used when no lens file is configured, so an unconfigured install still has
# something to answer.
BUILTIN_GENERIC = """## Generic Review Invariants

### 1. Fail closed

### 2. Tests must be able to fail

### 3. No secrets in logs
"""
SECTION = "## Review Invariants"
GENERIC_SECTION = "## Generic Review Invariants"
CHECKLIST_HEADER = "## Review Invariants checklist"
RATCHETS = "Ratchets"
UNRESOLVED = "default branch not resolvable -- rules deleted by this diff are not checked"

# ( ) [ ] only after the first segment: Next.js routes match, "(a/b.py:1)" still reads a/b.py.
REF_RE = re.compile(r"(?<![\w/.-])((?:\.{1,2}/)*[\w.-]+(?:/[\w.()\[\]-]+)*):(\d+)\b")
EXTENSION_RE = re.compile(r"[^/]\.[A-Za-z0-9]+$")
# Tolerates list bullets, numbering, quotes and bold: `- `, `1. `, `> `, `**N/A because**`.
NA_RE = re.compile(r"^\s*(?:[-*>]\s*|\d+[.)]\s*)*(?:\*\*|__)?N/A because(?:\*\*|__)?\s+(.+)$",
                   re.I | re.M)
# pytest's final summary, e.g. "1 failed, 2 passed, 1 error in 0.31s".
SUMMARY_RE = re.compile(r"\b\d+ (?:failed|passed|skipped|errors?|xfailed|xpassed|deselected|"
                        r"warnings?|rerun)\b.*\bin [\d.]+s")
SECRET_RES = (
    # userinfo up to the LAST "@" before the host, so a password containing "@" is covered
    (re.compile(r"(\b[a-z][\w+.-]*://)[^\s/]*@", re.I), r"\1***@"),
    (re.compile(r"(?i)\b(bearer|basic)\s+[\w.~+/=-]+"), r"\1 ***"),
    (re.compile(r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|dsn)(\w*[\"']?\s*[=:]\s*)"
                r"(?:\"(?:\\.|[^\"\\])*\"|\"[^\"]*\"|'(?:\\.|[^'\\])*'|'[^']*'|\S+)"), r"\1\2***"),
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
CREDENTIAL_VALUE_RE = re.compile(r"\b[a-z][\w+.-]*://[^\s/]*:[^\s/]*@", re.I)
DB_KEY_RE = re.compile(r"DATABASE|_DSN$|^PG|POSTGRES|SQLALCHEMY|MYSQL|MONGO|REDIS")
# Untracked files pytest would load: they would make the run differ from HEAD.
PYTEST_CONFIG_RE = re.compile(r"(^|/)(conftest\.py|pytest\.ini|pyproject\.toml|setup\.cfg|tox\.ini)$")
PYTEST_INPUT_RE = re.compile(r"(\.py|(^|/)(pytest\.ini|pyproject\.toml|setup\.cfg|tox\.ini))$")
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
# Set inside git hooks; they would override `git -C <repo>`.
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
                     "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
INTERRUPT_GRACE = 30  # seconds pytest gets to print its summary after a timeout


def die(msg, rc=1):
    print("invariants-gate: %s" % msg, file=sys.stderr)
    sys.exit(rc)


def git(repo, *args):
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True,
                          errors="surrogateescape")
    if proc.returncode != 0:
        die("git %s failed in %s: %s" % (" ".join(args), repo, proc.stderr.strip()))
    return proc.stdout.strip()


def git_names(repo, cmd, *args):
    """Filenames from a git listing. -z, because git quotes non-ASCII names otherwise."""
    return [f for f in git(repo, cmd, "-z", *args).split("\0") if f]


def default_path(repo):
    """prlaunch-gate.sh owns the ledger key (repo identity, not the checkout's dirname)."""
    owner = os.path.join(os.path.dirname(os.path.realpath(__file__)), "prlaunch-gate.sh")
    proc = subprocess.run(["bash", owner, "path", "--invariants", "--repo-dir", repo],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        die(proc.stderr.strip())
    return proc.stdout.strip()


def headings(text, section):
    """`###` headings inside `section` (up to the next `## `), fences skipped.
    Returns None when the section is absent."""
    found, out, fence = False, [], False
    for line in text.splitlines():
        if line.lstrip().startswith("```"):
            fence = not fence
            continue
        if fence:
            continue
        if line.startswith("## "):
            if found:
                break
            found = line.startswith(section)
        elif found and line.startswith("### "):
            out.append(line[4:].strip())
    return out if found else None


def read(path):
    try:
        with open(path) as fh:
            return fh.read()
    except OSError:
        return None


def base_ref(top):
    """Where this branch forked from the default branch (merge-base with
    origin/HEAD), so later main commits are not attributed to this diff; None
    when there is no default branch to compare against."""
    proc = subprocess.run(["git", "-C", top, "merge-base", "HEAD", "origin/HEAD"],
                          capture_output=True, text=True)
    if proc.returncode == 0 and proc.stdout.strip():
        return proc.stdout.strip()
    # Shallow clones often have no merge-base; the default branch's tip is still
    # a far better comparison than none.
    tip = subprocess.run(["git", "-C", top, "rev-parse", "--verify", "-q", "origin/HEAD"],
                         capture_output=True, text=True)
    return "origin/HEAD" if tip.returncode == 0 else None


def base_text(top, name):
    """`name` as of the fork point, or None."""
    base = base_ref(top)
    if not base:
        return None
    proc = subprocess.run(["git", "-C", top, "show", "%s:%s" % (base, name)],
                          capture_output=True, text=True)
    return proc.stdout if proc.returncode == 0 else None


def redact(text):
    text = ANSI_RE.sub("", text)  # first, so an escape code cannot split a secret past the patterns
    for pat, repl in SECRET_RES:
        text = pat.sub(repl, text)
    return text


def expected_invariants(top):
    """The working tree's invariants plus any the default branch still has, so a
    diff cannot shrink its own checklist by deleting or moving rules. Each
    revision picks CLAUDE.md, then AGENTS.md, on its own."""
    found, names = [], []
    for get in (lambda n: read(os.path.join(top, n)), lambda n: base_text(top, n)):
        for name in ("CLAUDE.md", "AGENTS.md"):
            invs = headings(get(name) or "", SECTION)
            if invs:
                found += [i for i in dict.fromkeys(invs) if i not in found]
                names += [] if name in names else [name]
                break
    if found:
        return found, "%s § Review Invariants (%d, %s)" % (
            " + ".join("`%s`" % n for n in names), len(found),
            "this branch + the default branch" if base_ref(top) else UNRESOLVED)
    found, src = None, "built-in"
    for cand in (os.environ.get("COMMONLY_MISSED_SOURCE", ""), LENS_CACHE):
        if cand and "://" not in cand:
            found = headings(read(os.path.expanduser(cand)) or "", GENERIC_SECTION)
            if found:
                src = "`%s`" % os.path.basename(cand)
                break
    found = found or headings(BUILTIN_GENERIC, GENERIC_SECTION)
    if base_ref(top):
        why = "neither this branch nor the default branch has a `## Review Invariants` section"
    else:
        why = "this branch has no `## Review Invariants` section (%s)" % UNRESOLVED
    return found, "generic set (%s) -- %s" % (src, why)


def answer_blocks(text):
    """{heading: body} for every `### ` heading in the answers file."""
    blocks, cur = {}, None
    for line in text.splitlines():
        if line.startswith("### "):
            cur = line[4:].strip()
            blocks[cur] = []
        elif line.startswith("## "):
            cur = None
        elif cur is not None:
            blocks[cur].append(line)
    return {k: "\n".join(v) for k, v in blocks.items()}


def head_file(top, path):
    """`path` as committed at HEAD, or None when HEAD has no such file."""
    proc = subprocess.run(["git", "-C", top, "cat-file", "blob", "HEAD:%s" % os.path.normpath(path)],
                          capture_output=True, text=True, errors="replace")
    return proc.stdout if proc.returncode == 0 else None


def ref_problem(top, path, line):
    """Evidence must point at a file committed at HEAD -- the commit the ledger stamps."""
    norm = os.path.normpath(path)
    if os.path.isabs(norm) or norm.startswith(".."):
        return "%s:%s is outside the repo" % (path, line)
    text = head_file(top, path)
    if text is None:
        return "%s:%s -- %s is not committed at HEAD" % (path, line, path)
    n = len(text.splitlines())
    if not 1 <= int(line) <= n:
        return "%s:%s -- line out of range (%s has %d lines)" % (path, line, path, n)
    return None


def validate(top, text):
    expected, _ = expected_invariants(top)
    blocks = answer_blocks(text)
    problems = []
    for inv in expected:
        if inv not in blocks:
            problems.append("%s: missing -- keep its `### %s` heading and answer it" % (inv, inv))
            continue
        body = COMMENT_RE.sub("", blocks[inv]).strip()
        if not body:
            problems.append("%s: unanswered" % inv)
            continue
        # `Dockerfile:12` is evidence, `localhost:8080` is prose: only HEAD can tell.
        refs = [(f, ln) for f, ln in REF_RE.findall(body)
                if EXTENSION_RE.search(f) or head_file(top, f) is not None]
        bad = [p for p in (ref_problem(top, f, ln) for f, ln in refs) if p]
        problems += ["%s: bad evidence %s" % (inv, b) for b in bad]
        na = [m for m in NA_RE.findall(body) if len(m.split()) >= 3]
        if not refs and not na:
            problems.append("%s: no `path:line` evidence and no `N/A because <reason>` "
                            "(a reason of at least 3 words)" % inv)
    return problems


# ---- ratchets ---------------------------------------------------------------
def is_ratchet(path):
    name = os.path.basename(path)
    return bool(re.match(r"test_.*\.py$", name) and re.search(r"ratchet|allowlist", name))


def ratchet_files(top):
    return sorted(f for f in git_names(top, "ls-files", "--", "*.py") if is_ratchet(f))


def removed_ratchets(top, files):
    """Ratchets the default branch has that HEAD no longer does (deleted/renamed)."""
    if not base_ref(top):
        return []
    base = git_names(top, "ls-tree", "-r", "--name-only", base_ref(top))
    return sorted(f for f in base if is_ratchet(f) and f not in files)


def interpreter(top):
    for cand in (os.environ.get("RATCHET_PYTHON"), os.path.join(top, ".venv", "bin", "python")):
        if cand and os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which("python3") or sys.executable


def child_env():
    """Never let a ratchet reach a real database, and never let ambient pytest
    options or colour reshape the run: database-looking variables and any value
    carrying URL credentials are blanked."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTEST_ADDOPTS", "PY_COLORS", "FORCE_COLOR")}
    for key, val in list(env.items()):
        if DB_KEY_RE.search(key) or CREDENTIAL_VALUE_RE.search(val):
            env[key] = ""
    env["RDS_DATABASE_URL"] = ""
    return env


def summary(out):
    found = [ln.strip(" =") for ln in out.splitlines() if SUMMARY_RE.search(ln)]
    return found[-1] if found else ""


def failed(out, summ):
    return bool(re.search(r"\b\d+ failed\b", summ)
                or re.search(r"^FAILED ", out, re.M))


def run_ratchets(top):
    """Return (status, detail, output). status: PASS|FAIL|NONE|NOT RUNNABLE|TIMED OUT."""
    files = ratchet_files(top)
    if not files:
        return "NONE", "no Python ratchet tests (`test_*ratchet*.py` / `test_*allowlist*.py`)", ""
    py = interpreter(top)
    env = child_env()
    try:
        probe = subprocess.run([py, "-c", "import pytest"], cwd=top, env=env,
                               capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return "NOT RUNNABLE", "%s could not start: %s" % (os.path.basename(py), type(exc).__name__), ""
    if probe.returncode != 0:
        return "NOT RUNNABLE", "pytest is not importable by %s" % os.path.basename(py), probe.stderr
    timeout = max(1, int(os.environ.get("RATCHET_TIMEOUT", "300")))  # 0 would turn a FAIL into TIMED OUT
    # --continue-on-collection-errors: one ratchet that cannot import must not
    # stop the run and hide a real failure in another.
    # No -q of our own (a repo's `addopts = -q` would make it -qq and drop the
    # stats line); -rfE lists failures/errors by name; --color=no keeps the
    # output parseable.
    cmd = [py, "-m", "pytest", "-rfE", "--color=no", "-p", "no:cacheprovider",
           "--continue-on-collection-errors"]
    try:
        xdist = subprocess.run([py, "-c", "import xdist"], cwd=top, env=env, capture_output=True,
                               timeout=60).returncode == 0
    except subprocess.TimeoutExpired:
        xdist = False
    # `-n` only exists when the plugin autoloads; with autoload disabled it is a
    # usage error that would turn every run into NOT RUNNABLE.
    if xdist and not env.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
        # 2 workers: a shared or small sandbox must not be swamped. loadfile keeps
        # each file on one worker; some conftests refuse -n without it.
        cmd += ["-n", "2", "--dist", "loadfile"]
    cmd += files
    # Output goes to a file, not a pipe: a detached grandchild holding the pipe
    # open would otherwise keep the gate waiting long after pytest exited.
    with tempfile.TemporaryFile(mode="w+") as log:
        proc = subprocess.Popen(cmd, cwd=top, env=env, stdout=log, stderr=subprocess.STDOUT,
                                start_new_session=True,
                                # a backgrounded gate inherits SIGINT ignored
                                preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL))
        try:
            rc = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            # pytest names failures only in its closing summary, which an
            # interrupt makes it print. Only pytest itself is signalled: a
            # ratchet's own subprocess dying of it could look like a failure.
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=INTERRUPT_GRACE)
            except subprocess.TimeoutExpired:
                pass
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.wait(timeout=30)
            rc = None
        log.seek(0)
        out = redact(log.read())
    summ = summary(out)
    if rc is None and not failed(out, summ):  # a failure reported before the stall still blocks
        return "TIMED OUT", "after %ds over %d files" % (timeout, len(files)), ""
    shown = "%d files, `%s -m pytest <ratchets>` with DB URLs blanked" % (len(files), os.path.basename(py))
    if rc != 0 and failed(out, summ):  # an interrupt after a failure exits 2, the failure still counts
        return "FAIL", "%s (%s)" % (summ or "FAILED tests reported", shown), out
    if rc == 1 and not summ and not re.search(r"^ERROR ", out, re.M):
        # Fail closed: a failing exit we cannot read is treated as a failure.
        return "FAIL", "pytest exit 1 with no parseable summary (%s)" % shown, out
    if rc == 0 and re.search(r"\b\d+ passed\b", summ):
        return "PASS", "%s (%s)" % (summ, shown), out
    if rc == 0:
        return "NOT RUNNABLE", "no ratchet test executed: %s" % (summ or "no pytest summary"), out
    if rc == 1:  # errors only: fixture/DB setup, i.e. the environment
        return "NOT RUNNABLE", "setup errors, no test failures: %s" % summ, out
    if rc == 5:
        return "NONE", "pytest collected no tests from %d files" % len(files), out
    tail = [ln.strip() for ln in out.splitlines() if ln.strip()]
    return "NOT RUNNABLE", "pytest exit %d: %s" % (rc, summ or (tail[-1] if tail else "no output")), out


def no_local_paths(top, text):
    """The checklist goes into the PR as it is, so no login or folder name may stay in it:
    paths in the repo become relative, any other absolute path keeps its last part."""
    home = os.path.expanduser("~")
    for folder, short in ((top, "."), (home, "~"), (os.path.realpath(home), "~")):
        if folder != "/":
            text = re.sub(re.escape(folder) + r"(?![\w.-])", short, text)
    return re.sub(r"(?<![\w.~/-])~?/(?!/)(?:[^\s/'\"()]+/)+", "", text)


def overrides():
    return ["%s=%s" % (k, os.path.basename(os.environ[k])) for k in ("RATCHET_PYTHON", "RATCHET_TIMEOUT")
            if os.environ.get(k)]


def write_ratchets(path, text, status, detail, removed=(), overridden=()):
    lines = ["- **%s** -- %s" % (status, detail)]
    if status in ("NOT RUNNABLE", "TIMED OUT"):
        lines[0] += " (CI on the PR is the backstop)"
    if overridden:
        lines.append("- overrides in effect: %s" % ", ".join(overridden))
    if removed:
        lines.append("- **REMOVED by this diff** (on the default branch, not at HEAD): %s"
                     % ", ".join("`%s`" % f for f in removed))
    section = "### %s\n\n%s\n" % (RATCHETS, "\n".join(lines))
    pat = re.compile(r"^### %s\n.*?(?=^#{2,3} |\Z)" % RATCHETS, re.S | re.M)
    if pat.search(text):
        text = pat.sub(lambda _: section + "\n", text, count=1).rstrip() + "\n"
    else:
        text = text.rstrip() + "\n\n" + section
    with open(path, "w") as fh:
        fh.write(text)
    return text


# ---- subcommands ------------------------------------------------------------
def cmd_template(args):
    top = git(args.repo_dir, "rev-parse", "--show-toplevel")
    path = args.out or default_path(args.repo_dir)
    if os.path.exists(path) and not args.force:
        die("%s already exists -- answer it, or pass --force to start over" % path)
    expected, source = expected_invariants(top)
    parts = [
        CHECKLIST_HEADER, "",
        "Source: %s." % source, "",
        "<!-- Answer EVERY invariant below against this diff: cite repo-relative "
        "path:line evidence (the file must exist at HEAD), or write "
        "\"N/A because <reason>\". An unanswered invariant blocks the PR. -->", "",
    ]
    for inv in expected:
        parts += ["### %s" % inv, "", "<!-- path:line evidence, or N/A because <reason> -->", ""]
    parts += ["### %s" % RATCHETS, "", "<!-- written by `prlaunch-gate.sh record invariants` -->", ""]
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "w") as fh:
        fh.write("\n".join(parts))
    print(path)


def blocked(path, problems):
    if problems:
        print("invariants-gate: BLOCKED (%s)" % path, file=sys.stderr)
        for p in problems:
            print("  - %s" % p, file=sys.stderr)
        sys.exit(1)


def cmd_check(args):
    top = git(args.repo_dir, "rev-parse", "--show-toplevel")
    path = args.path or default_path(args.repo_dir)
    text = read(path)
    if text is None:
        die("no checklist at %s -- run `python3 ~/.claude/hooks/invariants_gate.py template` "
            "and answer it" % path)
    # The ledger stamps HEAD, so HEAD is what must be checked: refuse a tree whose
    # tracked files differ from it (untracked files are ignored -- ratchets and
    # evidence only look at committed paths).
    dirty = git(top, "status", "--porcelain", "--untracked-files=no")
    if dirty:
        die("uncommitted changes to tracked files -- commit (or drop) them first; the gate "
            "stamps HEAD, so it must check HEAD:\n%s" % dirty)
    stray = [f for f in git_names(top, "ls-files", "--others", "--exclude-standard")
             if PYTEST_INPUT_RE.search(f)]
    # Ignored files never show in the diff, so an ignored conftest / pytest config
    # is the quiet way to rewrite outcomes. (--directory collapses wholly ignored
    # trees such as .venv/: nothing in them is an ancestor of a tracked ratchet.)
    stray += [f for f in git_names(top, "ls-files", "--others", "--ignored", "--exclude-standard",
                                   "--directory")
              if PYTEST_CONFIG_RE.search(f)]
    if stray:
        die("untracked or ignored files pytest would load -- commit or delete them so the "
            "ratchets run against HEAD:\n%s" % "\n".join(stray))
    # Answers first: they are cheap, the ratchet run can take minutes.
    blocked(path, validate(top, text))
    files = ratchet_files(top)
    status, detail, output = run_ratchets(top)
    write_ratchets(path, text, status, no_local_paths(top, redact(detail)), removed_ratchets(top, files), overrides())
    if status == "FAIL":
        blocked(path, ["ratchets FAILED: %s\n%s" % (detail, "\n".join(output.splitlines()[-30:]))])
    print("invariants-gate: OK -- every invariant answered; ratchets %s (%s)" % (status, path))


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("template")
    t.add_argument("-o", "--out")
    t.add_argument("--force", action="store_true")
    c = sub.add_parser("check")
    c.add_argument("path", nargs="?")
    for p in (t, c):
        p.add_argument("--repo-dir", default=os.getcwd())
    args = ap.parse_args()
    for var in GIT_LOCATION_VARS:
        os.environ.pop(var, None)
    {"template": cmd_template, "check": cmd_check}[args.cmd](args)


if __name__ == "__main__":
    main()
