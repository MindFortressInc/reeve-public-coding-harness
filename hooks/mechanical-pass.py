#!/usr/bin/env python3
"""mechanical-pass.py -- PRlaunch Phase 0.5: lint, typecheck and ratchets
before deep-review.

  mechanical-pass.py [--repo-dir D] [--base REF]

Runs over the files changed since the merge-base of HEAD and REF (default:
origin/HEAD), working-tree edits included, and blocks only on what is NEW:

  * Python: the repo's `scripts/lint_ratchet.py` when it tracks one (so local
    and CI can run one command), else `ruff check` and `mypy` on the changed
    .py files with the repo's own config.
  * TypeScript, per package (nearest package.json) holding a changed file:
    `tsc --noEmit` (when it has a tsconfig.json), `eslint` on the changed
    files, and `vitest run` on the package's `no-*.test.ts(x)` and
    `*guard*.test.ts(x)` files.
  * Ratchets: every `test_*ratchet*.py` / `test_*allowlist*.py`, through
    invariants_gate.py's runner (the Phase 1.5 gate), with its semantics.

Baseline: ruff, mypy, tsc and eslint also run on the same scope in a full
checkout of the merge-base (node_modules linked in), so the base side uses
the base's own configs. A diagnostic's identity is (file, code, normalized
message), never its line, renames mapped to the new path, and identities are
counted: a moved diagnostic passes, a second copy or a swapped one fails. tsc
is project-wide, so whole error sets are compared. The vitest guards and the
ratchets are tests, not diagnostics: they run on the current tree only, and a
failure blocks whether or not the base already had it.

Python tools come from the repo's .venv/bin, else the MAIN clone's (a
worktree has none), else PATH; the ratchet interpreter likewise, unless
RATCHET_PYTHON is set.

Statuses: PASS, FAIL, WARN (tool missing, not runnable, killed, timed
out -- never blocks), SKIP. Exit 1 when any check FAILs, 2 on a usage error, else 0.
MECH_TIMEOUT (default 300s) caps each tool run.
"""
import argparse
import collections
import concurrent.futures
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))
import invariants_gate  # noqa: E402  (the Phase 1.5 gate: ratchet runner + base_ref)

PY_EXT = (".py",)
LINT_EXT = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")
GUARD_RE = re.compile(r"(^|/)(no-[^/]*|[^/]*guard[^/]*)\.test\.tsx?$")
# file:line[:col[:end_line:end_col]]: error: msg  [code] (show_error_end adds the end span)
MYPY_RE = re.compile(r"^(?P<file>[^:\n]+\.pyi?):(?P<line>\d+)(?::\d+){0,3}: error: (?P<msg>.*?)(?:  \[(?P<code>[\w-]+)\])?$")
TSC_RE = re.compile(r"^(?P<file>.+?)\((?P<line>\d+),\d+\): error (?P<code>TS\d+): (?P<msg>.*)$")
TSC_PROJECT_RE = re.compile(r"^error (?P<code>TS\d+): (?P<msg>.*)$")
LINE_RE = re.compile(r"\bline \d+\b")
TIMEOUT = int(os.environ.get("MECH_TIMEOUT", "300"))
TS_CFG_RE = re.compile(r"(^|/)(tsconfig[^/]*\.json|package\.json)$")
LAUNCH_FAILED = 127  # run()'s rc when the tool could not start at all: always WARN
SIGNALS = (signal.SIGHUP, signal.SIGINT, signal.SIGTERM)
LIVE: set = set()  # running tool processes, killed with the pass (see on_signal)
STOPPING = threading.Event()  # set by on_signal: queued checks must not start a tool
RENAMES: dict[str, str] = {}  # new path -> merge-base path, set once in main() before any check runs


class Result:
    def __init__(self, name, status, detail="", lines=()):
        self.name, self.status, self.detail, self.lines = name, status, detail, list(lines)
        self.secs = 0.0


def timed(fn, *args):
    t0 = time.time()
    r = fn(*args)
    r.secs = time.time() - t0
    return r


def git(top, *args, check=True):
    proc = subprocess.run(["git", "-C", top, *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise RuntimeError("git %s: %s" % (" ".join(args), proc.stderr.strip()))
    return proc.stdout


def run(cmd, cwd, stdin=None):
    """(rc, stdout, stderr); rc None on timeout, which kills the tool's whole
    process group (tsc/eslint/vitest workers included)."""
    if STOPPING.is_set():
        return None, "", ""
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace",
                                start_new_session=True)
    except OSError as exc:  # e.g. a shebang naming a removed interpreter
        return LAUNCH_FAILED, "", "could not launch %s: %s" % (cmd[0], exc)
    LIVE.add(proc)
    if STOPPING.is_set():  # the signal landed between the check above and LIVE.add
        kill_group(proc)
    try:
        out, err = proc.communicate(stdin, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        kill_group(proc)
        try:
            proc.communicate(timeout=10)
        except subprocess.TimeoutExpired:  # a detached helper still holds the pipe: stop reading
            for pipe in (proc.stdout, proc.stderr):
                pipe.close()
            proc.wait()
        return None, "", ""
    finally:
        LIVE.discard(proc)
    return proc.returncode, out, err


def kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        proc.kill()


def on_signal(signum, _frame):
    """Each tool runs in its own session (so a timeout can kill its workers),
    which also puts it out of reach of a kill aimed at the pass: take them down.
    That includes the ratchet pytest, which invariants_gate starts in a session
    of its own without telling us: every direct child leading its own group."""
    for sig in SIGNALS:  # a second one would cut the cleanup short
        signal.signal(sig, signal.SIG_IGN)
    STOPPING.set()
    for proc in list(LIVE):
        kill_group(proc)
    try:
        kids = subprocess.run(["pgrep", "-P", str(os.getpid())], capture_output=True, text=True).stdout.split()
    except OSError:  # no pgrep (slim images): the LIVE tools are down, the ratchet run times out on its own
        kids = []
    for pid in map(int, kids):
        try:
            if os.getpgid(pid) == pid:
                os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
    sys.exit(128 + signum)


def main_clone(top):
    common = git(top, "rev-parse", "--path-format=absolute", "--git-common-dir", check=False).strip()
    return os.path.dirname(common) if common else top


def venv_bin(top):
    """The repo's .venv/bin, falling back to the main clone's for a worktree."""
    for root in (top, main_clone(top)):
        if root and os.path.isdir(os.path.join(root, ".venv", "bin")):
            return os.path.join(root, ".venv", "bin")
    return os.path.join(top, ".venv", "bin")


def find_tool(name, *dirs):
    for d in dirs:
        cand = os.path.join(d, name)
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return shutil.which(name)


def norm(msg):
    return LINE_RE.sub("line N", " ".join(msg.split()))


def new_diags(head, base):
    """Identities in `head` beyond their count in `base`, as display lines."""
    extra = collections.Counter(head) - collections.Counter(base)
    return ["%s %s %s" % ident for ident in sorted(extra.elements())]


def verdict(name, head, base, scope):
    new = new_diags(head, base)
    if new:
        return Result(name, "FAIL", "%d new diagnostic(s) in %s" % (len(new), scope), new)
    return Result(name, "PASS", "no new diagnostics in %s (%d already on the base)" % (scope, len(base)))


def tail(text, n=30):
    return [ln for ln in invariants_gate.redact(text).splitlines() if ln.strip()][-n:]


def no_verdict(rc, err):
    """Why a test-like tool said nothing about the code, or None when it did."""
    if rc is None:
        return "timed out after %ds" % TIMEOUT
    if rc < 0:
        return "killed by signal %d" % -rc
    return err if rc == LAUNCH_FAILED else None


# ---- python ---------------------------------------------------------------
def check_lint_ratchet(top):
    py = invariants_gate.interpreter(top)
    rc, out, err = run([py, "scripts/lint_ratchet.py"], top)
    why = no_verdict(rc, err)
    if why is not None:
        return Result("lint_ratchet", "WARN", why)
    if rc == 2:  # lint_ratchet.py convention: tool missing/failed, baseline unreadable, usage error -- not a new diagnostic
        why = " | ".join(tail(out + err, 3)) or "no output"
        return Result("lint_ratchet", "WARN", "scripts/lint_ratchet.py exit 2 -- %s (not blocking; CI is the backstop)"
                      % why)
    status = "PASS" if rc == 0 else "FAIL"
    return Result("lint_ratchet", status, "scripts/lint_ratchet.py exit %d" % rc, tail(out + err))


def ruff_ids(root, payload, moved=None):
    moved = moved or {}
    out = []
    for d in json.loads(payload or "[]"):
        rel = os.path.relpath(os.path.realpath(d["filename"]), os.path.realpath(root))
        out.append((moved.get(rel, rel), d.get("code") or "?", norm(d["message"])))
    return out


def check_ruff(top, base_tree, files):
    ruff = find_tool("ruff", venv_bin(top))
    if not ruff:
        return Result("ruff", "WARN", "ruff not found (.venv or PATH) -- not checked")
    cmd = [ruff, "check", "--output-format", "json", "--exit-zero", "--no-fix",
           "--force-exclude"]  # a file named on the command line still obeys the repo's excludes
    rc, out, err = run(cmd + ["--"] + files, top)
    if rc != 0:
        return Result("ruff", "WARN", "ruff did not run cleanly (%s)" % ("timeout" if rc is None else "exit %d" % rc),
                      tail(err))
    try:
        head = ruff_ids(top, out)
    except (ValueError, KeyError, TypeError):
        return Result("ruff", "WARN", "ruff output is not the JSON this pass reads", tail(out + err))
    # The base side runs in the base tree, so it uses the base's ruff config: a
    # rule this branch turns on reports its hits in touched files as new.
    moved = {RENAMES.get(f, f): f for f in files}
    olds = [o for o in moved if os.path.isfile(os.path.join(base_tree, o))]
    old = []
    if olds:
        rc, out, err = run(cmd + ["--"] + olds, base_tree)
        if rc != 0:
            return Result("ruff", "WARN", "ruff failed on the base versions", tail(err))
        try:
            old = ruff_ids(base_tree, out, moved)
        except (ValueError, KeyError, TypeError):
            return Result("ruff", "WARN", "ruff output on the base is not the JSON this pass reads", tail(out + err))
    return verdict("ruff", head, old, "%d changed .py file(s)" % len(files))


def mypy_ids(top, out, files):
    """(ids in `files`, number of error lines parsed anywhere). Absolute paths
    (show_absolute_path) are made relative to the repo."""
    ids, parsed = [], 0
    for line in out.splitlines():
        m = MYPY_RE.match(line.strip())
        if not m:
            continue
        parsed += 1
        path = m["file"]
        if os.path.isabs(path):
            path = os.path.relpath(os.path.realpath(path), os.path.realpath(top))
        if os.path.normpath(path) in files:
            ids.append((os.path.normpath(path), m["code"] or "?", norm(m["msg"])))
    return ids, parsed


def check_mypy(top, base_tree, files):
    mypy = find_tool("mypy", venv_bin(top))
    if not mypy:
        return Result("mypy", "WARN", "mypy not found (.venv or PATH) -- not checked")
    # One cache per repo, in the main clone: a worktree's own would start cold
    # every time (measured: 122s for one changed file in a fresh worktree).
    cmd = [mypy, "--show-error-codes", "--no-error-summary", "--no-color-output", "--no-pretty",
           "--cache-dir", os.path.join(main_clone(top), ".mypy_cache")]
    rc, out, err = run(cmd + ["--"] + files, top)
    if rc not in (0, 1):  # None = timeout, <0 = killed by a signal
        return Result("mypy", "WARN", "mypy did not run (%s)" % ("timeout" if rc is None else "exit %d" % rc),
                      tail(out + err))
    head, parsed = mypy_ids(top, out, set(files))
    if rc == 1 and not parsed:  # it failed, and we could not read why: never a PASS
        return Result("mypy", "WARN", "mypy exit 1 with no error line this pass can read", tail(out + err))
    # The base side runs in the base tree, with the base's mypy config.
    moved = {RENAMES.get(f, f): f for f in files}
    olds = [o for o in moved if os.path.isfile(os.path.join(base_tree, o))]
    old = []
    if olds:
        # Its own cache: the paths are the same, and mypy trusts an entry whose size and second match.
        cmd[-1] = os.path.join(cmd[-1], "merge-base")
        rc, out, err = run(cmd + ["--"] + olds, base_tree)
        if rc not in (0, 1):  # None = timeout, <0 = killed by a signal
            return Result("mypy", "WARN", "mypy failed on the base versions", tail(out + err))
        old, parsed = mypy_ids(base_tree, out, set(olds))
        if rc == 1 and not parsed:
            return Result("mypy", "WARN", "mypy exit 1 on the base versions with no readable error line",
                          tail(out + err))
        old = [(moved[f], code, msg) for f, code, msg in old]
    if os.path.dirname(mypy) != venv_bin(top):  # a global mypy cannot see the repo's packages
        head = [d for d in head if d[1] not in ("import-not-found", "import-untyped")]
    return verdict("mypy", head, old, "%d changed .py file(s)" % len(files))


# ---- typescript -----------------------------------------------------------
def package_of(top, rel):
    d = os.path.dirname(rel)
    while True:
        if os.path.isfile(os.path.join(top, d, "package.json")):
            return d
        if not d:
            return None
        d = os.path.dirname(d)


def ancestors(pkg):
    """pkg, its parent, ... up to the repo root ("")."""
    out = [pkg]
    while out[-1]:
        out.append(os.path.dirname(out[-1]))
    return out


def node_bins(top, pkg):
    """node_modules/.bin of the package and of every workspace root above it
    (tools are usually hoisted to a workspace root)."""
    return [os.path.join(top, d, "node_modules", ".bin") for d in ancestors(pkg)]


def extract_base(top, base, dest):
    """The whole merge-base tree, so the base side of every tool sees the base's
    own configs, wherever they live (tsconfig `extends` into a sibling, ruff in
    pyproject.toml). A throwaway index + checkout-index, not `git archive`:
    archive honours export-ignore/export-subst, and its tar can't be extracted
    safely when the repo commits a symlink pointing out of the tree.
    (About 2s on a 16k-file repo.)"""
    tree = os.path.join(dest, "merge-base-tree")  # a name no repo excludes: ruff tests it too
    os.makedirs(tree)
    env = dict(os.environ, GIT_INDEX_FILE=os.path.join(dest, "index"))
    subprocess.run(["git", "-C", top, "read-tree", base], env=env, check=True, capture_output=True)
    subprocess.run(["git", "-C", top, "checkout-index", "-a", "--prefix=%s/" % tree],
                   env=env, check=True, capture_output=True)
    return tree


def link_node_modules(top, tree, pkg):
    """The working tree's node_modules, at the package and every level above it."""
    for d in ancestors(pkg):
        nm = os.path.join(top, d, "node_modules")
        link = os.path.join(tree, d, "node_modules")
        if os.path.isdir(nm) and not os.path.lexists(link):
            os.makedirs(os.path.dirname(link), exist_ok=True)
            try:
                os.symlink(nm, link)
            except FileExistsError:  # a parallel eslint check linked it first
                pass


def tsc_ids(out):
    """Per-file errors, plus project-level ones (TS18003 "No inputs were
    found", a bad option) under the file "<project>"."""
    ids = []
    for line in out.splitlines():
        m = TSC_RE.match(line)
        if m:
            ids.append((os.path.normpath(m["file"]), m["code"], norm(m["msg"])))
        elif (m := TSC_PROJECT_RE.match(line)):
            ids.append(("<project>", m["code"], norm(m["msg"])))
        elif ids and line.startswith(" ") and line.strip():
            # An indented continuation (the "Types of property 'x'..." chain) is part
            # of the identity: the same first line can hide a different mismatch.
            f, code, msg = ids[-1]
            ids[-1] = (f, code, msg + " / " + norm(line))
    return ids


def same_names(ids, tree, head_pkg, repos):
    """Make the two runs' identities comparable: a file (the base tree's linked
    node_modules resolve into the head package) relative to whichever root holds
    it, and the absolute path of either root, or of either repo (a sibling
    package), dropped from the message."""
    roots = [os.path.realpath(head_pkg), os.path.realpath(tree), tree, head_pkg]
    out = []
    for f, code, msg in ids:
        real = os.path.realpath(f if os.path.isabs(f) else os.path.join(tree, f))
        if f != "<project>":
            f = next((os.path.relpath(real, r) for r in roots[:2] if real.startswith(r + os.sep)), f)
        for r in (*roots, *repos):
            msg = msg.replace(r + os.sep, "")
        out.append((f, code, msg))
    return out


def check_tsc(top, pkg, base_tree):
    name = "tsc (%s)" % (pkg or ".")
    tsc = find_tool("tsc", *node_bins(top, pkg))
    if not tsc:
        return Result(name, "WARN", "tsc not found (node_modules/.bin or PATH) -- not checked")
    cmd = [tsc, "--noEmit", "-p", "tsconfig.json", "--pretty", "false"]
    repos = [p for r in (top, base_tree) for p in (os.path.realpath(r), r)]
    results = []
    for tree in (os.path.join(top, pkg), os.path.join(base_tree, pkg)):
        if not os.path.isfile(os.path.join(tree, "tsconfig.json")):  # project is new on this branch
            results.append([])
            continue
        rc, out, err = run(cmd, tree)
        if rc is None:
            return Result(name, "WARN", "timed out after %ds" % TIMEOUT)
        ids = same_names(tsc_ids(out), tree, os.path.join(top, pkg), repos)
        if rc != 0 and not ids:
            return Result(name, "WARN", "tsc exit %d with no parseable errors" % rc, tail(out + err))
        results.append(ids)
    # A file renamed on this branch keeps its pre-existing errors under its new name.
    moved = {os.path.normpath(os.path.relpath(old, pkg or ".")): os.path.normpath(os.path.relpath(new, pkg or "."))
             for new, old in RENAMES.items()}
    base_ids = [(moved.get(f, f), code, msg) for f, code, msg in results[1]]
    return verdict(name, results[0], base_ids, "the project")


def eslint_ids(out, root):
    ids = []
    for f in json.loads(out or "[]"):
        rel = os.path.relpath(os.path.realpath(f["filePath"]), os.path.realpath(root))
        ids += [(rel, m.get("ruleId") or "?", norm(m["message"])) for m in f["messages"] if m.get("severity") == 2]
    return ids


def check_eslint(top, pkg, base_tree, files):
    name = "eslint (%s)" % (pkg or ".")
    if not files:
        return Result(name, "SKIP", "no changed source in this package")
    eslint = find_tool("eslint", *node_bins(top, pkg))
    if not eslint:
        return Result(name, "WARN", "eslint not found (node_modules/.bin or PATH) -- not checked")
    # The base side lints each file where it lived at the merge-base: one moved
    # in from another package (maybe into a package that did not exist yet) has
    # its baseline there, under that package's config. names: path -> new path.
    runs = [(pkg, os.path.join(top, pkg), {os.path.relpath(f, pkg or "."): os.path.relpath(f, pkg or ".")
                                           for f in files})]
    sides = collections.defaultdict(dict)
    for f in files:
        old = RENAMES.get(f, f)
        src = pkg if package_of(top, old) == pkg else package_of(base_tree, old)
        if src is not None:
            sides[src][os.path.relpath(old, src or ".")] = os.path.relpath(f, pkg or ".")
    runs += [(src, os.path.join(base_tree, src), names) for src, names in sorted(sides.items())]
    results = []
    for src, tree, names in runs:
        present = [f for f in names if os.path.isfile(os.path.join(tree, f))]
        if not present:
            results.append([])
            continue
        if src != pkg:
            link_node_modules(top, base_tree, src)
        rc, out, err = run([eslint, "-f", "json", *("./" + f if f.startswith("-") else f for f in present)], tree)
        if rc not in (0, 1):  # 2 = config/fatal error, None = timeout: nothing was checked
            return Result(name, "WARN", "eslint did not run (%s)" % ("timeout" if rc is None else "exit %d" % rc),
                          tail(err))
        try:
            results.append([(names.get(f, f), code, msg) for f, code, msg in eslint_ids(out, tree)])
        except (ValueError, KeyError):
            return Result(name, "WARN", "eslint %s with unreadable output" % (
                "timed out" if rc is None else "exit %d" % rc), tail(err))
    return verdict(name, results[0], [i for r in results[1:] for i in r], "%d changed file(s)" % len(files))


def check_vitest(top, pkg):
    name = "vitest guards (%s)" % (pkg or ".")
    prefix = (pkg + "/") if pkg else ""
    guards = [f[len(prefix):] for f in git(top, "ls-files", "-z", "--cached", "--others", "--exclude-standard",
                                              "--", pkg or ".").split("\0")
              if f.startswith(prefix) and GUARD_RE.search(f) and package_of(top, f) == pkg]
    if not guards:
        return Result(name, "SKIP", "no no-*.test.ts(x) / *guard*.test.ts(x) in the package")
    vitest = find_tool("vitest", *node_bins(top, pkg))
    if not vitest:
        return Result(name, "WARN", "vitest not found (node_modules/.bin or PATH) -- %d guard file(s) not run"
                      % len(guards))
    # The repo's config may name another reporter; the lines below are the default one's.
    rc, out, err = run([vitest, "run", *guards, "--reporter=default"], os.path.join(top, pkg))
    why = no_verdict(rc, err)
    text = out + err  # with a "Test Files" summary a guard ran, and the message is its own
    if rc and "No test files found, exiting with code" in text and "Test Files" not in text:
        why = "vitest's config includes none of the %d guard file(s)" % len(guards)
    if why is not None:
        return Result(name, "WARN", why)
    return Result(name, "PASS" if rc == 0 else "FAIL", "%d guard file(s), exit %d" % (len(guards), rc),
                  [] if rc == 0 else tail(text))


# ---- ratchets -------------------------------------------------------------
def check_ratchets(top):
    if STOPPING.is_set():
        return Result("ratchets", "WARN", "not run: the pass was interrupted")
    status, detail, output = invariants_gate.run_ratchets(top)
    if status == "PASS":
        return Result("ratchets", "PASS", detail)
    if status == "FAIL":
        named = [ln for ln in output.splitlines() if ln.startswith(("FAILED ", "ERROR "))]
        return Result("ratchets", "FAIL", detail, named or tail(output))
    return Result("ratchets", "WARN", "%s -- %s (not blocking; CI is the backstop)" % (status, detail))


# ---- driver ---------------------------------------------------------------
def resolve_base(top, ref):
    if ref:
        out = git(top, "merge-base", "HEAD", ref, check=False).strip()
        return out or git(top, "rev-parse", "--verify", ref).strip()
    base = invariants_gate.base_ref(top)
    return git(top, "rev-parse", base).strip() if base else None


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo-dir", default=os.getcwd())
    ap.add_argument("--base", help="branch the PR targets, e.g. origin/main (default: origin/HEAD)")
    args = ap.parse_args()
    for var in invariants_gate.GIT_LOCATION_VARS:  # in a git hook: a ratchet's own temp repo would be this one
        os.environ.pop(var, None)
    for sig in SIGNALS:
        if signal.getsignal(sig) is not signal.SIG_IGN:  # under nohup a hangup stays ignored
            signal.signal(sig, on_signal)
    started = time.time()
    try:
        top = git(args.repo_dir, "rev-parse", "--show-toplevel").strip()
        base = resolve_base(top, args.base)
    except RuntimeError as exc:
        print("mechanical-pass: %s" % exc, file=sys.stderr)
        return 2
    if not base:
        print("mechanical-pass: no origin/HEAD to compare against -- pass --base origin/<target>", file=sys.stderr)
        return 2
    # -z: no core.quotePath escaping of non-ASCII names; untracked new files count too.
    status = git(top, "diff", "-z", "--name-status", "-M", "--diff-filter=ACMRD", base, "--").split("\0")
    names, deleted, i = [], [], 0
    while i < len(status) and status[i]:
        if status[i].startswith(("R", "C")):
            RENAMES[status[i + 2]] = status[i + 1]
            names.append(status[i + 2])
            i += 3
        else:
            (deleted if status[i] == "D" else names).append(status[i + 1])
            i += 2
    names += git(top, "ls-files", "-z", "--others", "--exclude-standard").split("\0")
    changed = sorted({f for f in names if f and os.path.isfile(os.path.join(top, f))})
    py = [f for f in changed if f.endswith(PY_EXT)]
    lint = [f for f in changed if f.endswith(LINT_EXT)]
    # A project config change re-types the whole package even with no source edit.
    ts_cfg = [f for f in changed + deleted + list(RENAMES.values()) if TS_CFG_RE.search(f)]
    print("mechanical-pass: base %s, %d changed file(s) (%d .py, %d ts/js)"
          % (base[:8], len(changed), len(py), len(lint)))
    # A deleted source still needs its package checked (tsc for .ts, the guards
    # for any): whatever imported it may now be broken. Same for a move across
    # packages, from the source package's side.
    gone = [f for f in deleted if f.endswith(LINT_EXT)]
    gone += [old for new, old in RENAMES.items()
             if old.endswith(LINT_EXT) and package_of(top, old) != package_of(top, new)]
    if not changed and not deleted:
        print("mechanical-pass: OK -- no changed files in %.1fs" % (time.time() - started))
        return 0

    vpy = os.path.join(venv_bin(top), "python")
    if not os.environ.get("RATCHET_PYTHON") and os.access(vpy, os.X_OK):
        os.environ["RATCHET_PYTHON"] = vpy  # invariants_gate.interpreter() honours it first
    tmp = tempfile.mkdtemp(prefix="mechanical-pass-")
    try:
        jobs = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            lint_ratchet = bool(py) and os.path.isfile(os.path.join(top, "scripts", "lint_ratchet.py")) \
                and bool(git(top, "ls-files", "scripts/lint_ratchet.py").strip())
            pkgs = collections.defaultdict(list)
            for f in lint + gone + ts_cfg:
                pkg = package_of(top, f)
                if pkg is not None:
                    pkgs[pkg].append(f)
            tree = None
            if (py and not lint_ratchet) or pkgs:
                try:
                    tree = extract_base(top, base, tmp)
                except (OSError, subprocess.CalledProcessError) as exc:
                    jobs.append(pool.submit(Result, "base tree", "WARN",
                                            "could not extract the merge-base tree, no ruff/mypy/tsc/eslint: %s" % exc))
            if lint_ratchet:
                jobs.append(pool.submit(timed, check_lint_ratchet, top))
            elif py and tree:
                jobs.append(pool.submit(timed, check_ruff, top, tree, py))
                jobs.append(pool.submit(timed, check_mypy, top, tree, py))
            for pkg, files in sorted(pkgs.items()):
                if tree:  # tsc/eslint compare against the base; the guards are tests and need no base
                    link_node_modules(top, tree, pkg)
                    live = [f for f in files if f.endswith(LINT_EXT) and f not in gone]
                    # Any scheduled package with a tsconfig: a .js edit can break a
                    # project that checks JavaScript (allowJs/checkJs) too.
                    if os.path.isfile(os.path.join(top, pkg, "tsconfig.json")):
                        jobs.append(pool.submit(timed, check_tsc, top, pkg, tree))
                    jobs.append(pool.submit(timed, check_eslint, top, pkg, tree, live))
                jobs.append(pool.submit(timed, check_vitest, top, pkg))
            jobs.append(pool.submit(timed, check_ratchets, top))
            results = [j.result() for j in jobs]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

    for r in results:
        print("  %-24s %-4s %6.1fs  %s" % (r.name, r.status, r.secs, r.detail))
        for line in r.lines:
            print("      %s" % line)
    failed = [r.name for r in results if r.status == "FAIL"]
    warned = [r.name for r in results if r.status == "WARN"]
    elapsed = time.time() - started
    if failed:
        print("mechanical-pass: FAIL -- %s in %.1fs. Fix these before deep-review." % (", ".join(failed), elapsed))
        return 1
    print("mechanical-pass: OK%s in %.1fs" % (" (WARN: %s)" % ", ".join(warned) if warned else "", elapsed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
