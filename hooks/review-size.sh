#!/usr/bin/env bash
# review-size.sh — the ONE definition of a diff's review size.
#
# Deep-review's size row (playbooks/deep-review/reviewer-prompts.md § Size row:
# shard the review), /execute's stacked-PR split and the ledger
# stamps prlaunch-gate.sh writes on every gate_findings row (read back by
# hooks/cr-parity.py) all call this. Never re-derive the count elsewhere.
#
# STABLE CLI — callers depend on it; extend, never change:
#
#   review-size.sh [-C <dir>] [--head <rev>] [<target> | <base>...<head> | <base>..<head>] [--json|--raw|--files]
#
#   <target>   a branch name: diffs origin/<target>...HEAD (or <target>...HEAD
#              when there is no origin/<target>). Only branch refs count
#              (refs/remotes/origin/<target>, then refs/heads/<target>), and
#              only one that exists exactly: a tag, a commit id or a revision
#              expression (main~1, main@{1}, main^) by that name exits 1. A range is used as given,
#              tags and commit ids included.
#              Omitted: the branch's upstream unless that is origin/<itself>,
#              else origin/HEAD, origin/main, origin/master.
#   -C <dir>   run in <dir> instead of the current directory.
#   --head <rev>  measure up to <rev> instead of HEAD (a target or the default
#              base is still resolved as above). Not with an explicit range.
#
#   (default)  one line: the FILTERED changed-line count, an integer.
#   --raw      one line: the RAW count (every file, as GitHub additions+deletions).
#   --files    one TSV line per changed file: <lines>\t<kept|excluded>\t<path>.
#              For humans: a path holding a tab, newline, backslash or quote
#              is printed JSON-quoted. Machines read --json.
#   --json     one object:
#                {"range", "raw", "filtered", "excluded_files",
#                 "files": [{"path", "lines", "excluded"[, "old_path"]}],
#                 "shard_threshold": 1500, "shard_target": 800, "shard_cap": 6,
#                 "shards": [{"n", "lines", "files": [path, ...],
#                             "pathspec": [path, ..., renamed-from path, ...],
#                             "exclude": [path, ...]}],
#                 "exclude": [path, ...], "over_cap": bool}
#              range is the measured range with both sides pinned to commit
#              ids (<base-sha>...<head-sha>, or .. when given ..), so a shard
#              diff reads what was counted even if a ref moves.
#              old_path is set on a rename. shards is [] at or under
#              shard_threshold filtered lines, or when one file or one group of
#              inseparable paths (below) holds every changed line (zero-line
#              files such as binaries do not count as a second unit): review it as one
#              unsharded diff, over_cap still reported; otherwise there are at least 2 and at most shard_cap. The kept files are split into at most
#              min(cap, ceil(filtered/target)) shards in tree order (a
#              directory, then its subdirectories), cutting at directory
#              boundaries and keeping every file whole (paths whose literal
#              pathspecs overlap, like a deleted file a and an added a/x.py,
#              share a shard); a shard under 200 lines
#              merges into its smaller neighbour while more than two remain.
#              Diff a shard from the repository root (paths are root-relative) with
#              `git diff -M --ignore-submodules=none <range> -- ':(literal)<pathspec>'... ':(literal,exclude)<exclude>'...`:
#              the pathspec carries a rename's old path, so the rename shows as its
#              edits, not as a whole-file add. A literal pathspec `a` also selects
#              a/vendor/x.py, so exclude names each excluded file a shard's
#              pathspec would pull in (usually none). The top-level exclude is
#              the same for one diff of every kept path and old path, so an
#              unsharded diff built that way leaves them out too, shards or not.
#              over_cap is filtered > cap *
#              target: shards grow past the target and deep-review records a
#              MEDIUM "split this PR" finding.
#
#   exit 0 ok; 1 the range cannot be resolved or git failed or timed out
#   (stderr says why, stdout is empty); 2 usage error.
#
# A branch pushed with -u has upstream origin/<itself>, which is skipped, so a
# STACKED branch measured with no target after its push counts against
# origin/HEAD, parent included. Pass the target when you know it.
#
# Lines = added + deleted from `git diff --numstat -M` (a rename counts only its
# edits; a binary file counts 0). FILTERED drops lockfiles, generated code,
# build output, vendored trees and snapshots: reviewer-prompts.md
# § Generated-code exclusions, matched case-insensitively. Alembic migrations (a .py file anywhere
# under alembic/versions/ or migrations/versions/, nested directories too) are
# never excluded, even under a vendored tree, and a rename with a migration on
# either side counts as one.
# Change the list here and in reviewer-prompts.md.
#
# python3 -I: the cwd is the repo under review, and a plain `python3 -` puts it
# first on sys.path, so a committed json.py would run inside the gate.
set -uo pipefail

exec python3 -I - "$@" <<'PY'
import json, math, os, re, subprocess, sys

THRESHOLD, TARGET, CAP = 1500, 800, 6
EXCLUDE = re.compile(r"""(^|/)(
    ( [^/]*\.lock | package-lock\.json | npm-shrinkwrap\.json | pnpm-lock\.yaml | go\.sum | bun\.lockb
    | [^/]*_pb2(_grpc)?\.pyi? | [^/]*\.pb\.go | [^/]*_grpc\.py | [^/]*_gen\.go
    | [^/]*\.generated\.[^/]+ | [^/]*\.graphql\.ts | [^/]*\.d\.ts | [^/]*\.min\.(js|css) | [^/]*\.snap
    )\Z  # \Z, not $: $ also matches before a final newline, which a path can end in
  | ( __generated__ | openapi_client | \.next | dist | vendor | node_modules | coverage | __snapshots__ )/
)""", re.X | re.I)
MIGRATION = re.compile(r"(^|/)(alembic|migrations)/versions/([^/]+/)*[^/]+\.py\Z", re.I)
GIT_TIMEOUT = 60
USAGE = ("usage: review-size.sh [-C <dir>] [--head <rev>] [<target> | <base>...<head> | <base>..<head>]"
         " [--json|--raw|--files]")


def die(msg, rc=1):
    print(f"review-size: {msg}", file=sys.stderr)
    sys.exit(rc)


def git(*args):
    """(rc, stdout). Bytes decoded with surrogateescape and no newline
    translation, so a path with \\r or invalid UTF-8 comes back as git wrote it."""
    try:
        p = subprocess.run(["git", "-C", WD, *args], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        die(f"git {args[0]} timed out after {GIT_TIMEOUT}s")
    return p.returncode, p.stdout.decode("utf-8", "surrogateescape")


def ref_ok(ref):
    return git("rev-parse", "-q", "--verify", f"{ref}^{{commit}}")[0] == 0


def branch_ok(ref):
    """`ref` names an existing ref exactly: rev-parse alone would also take
    refs/heads/main~1 as a commit expression."""
    return git("show-ref", "--verify", "-q", ref)[0] == 0 and ref_ok(ref)


def resolve(target, head="HEAD"):
    if target and ".." in target:
        return target
    if target:  # branch refs only: a tag or commit id named like the target is not its branch
        for ref in (f"refs/remotes/origin/{target}", f"refs/heads/{target}"):
            if branch_ok(ref):
                return f"{ref}...{head}"
        die(f"unknown target {target!r} (no branch origin/{target} or {target})")
    # the full ref: an abbreviation can come back as remotes/origin/<me> when a
    # tag or branch shares the short name, and would then miss the self check
    rc, up = git("rev-parse", "--symbolic-full-name", "@{upstream}")
    rc2, me = git("branch", "--show-current")
    up, me = up.strip(), me.strip()
    if rc == 0 and up and up != f"refs/remotes/origin/{me}" and ref_ok(up):
        return f"{up}...{head}"
    # full refs: a tag named origin/main would win the short name's lookup
    rc, oh = git("symbolic-ref", "-q", "refs/remotes/origin/HEAD")
    for ref in ([oh.strip()] if rc == 0 and oh.strip() else []) + ["refs/remotes/origin/main",
                                                                   "refs/remotes/origin/master"]:
        if ref_ok(ref):
            return f"{ref}...{head}"
    die("no target given and none resolvable (upstream, origin/HEAD, origin/main, origin/master)")


def pin(rng):
    """The range with each side resolved to a commit id, so a shard diff run
    later reads the commits measured here even after a ref moves. `...` stays
    `...`: git diff still compares against the merge base."""
    sep = "..." if "..." in rng else ".."
    out = []
    for side in rng.split(sep, 1):
        rc, sha = git("rev-parse", "-q", "--verify", f"{side or 'HEAD'}^{{commit}}")
        if rc != 0:
            die(f"cannot resolve {side!r} in {rng!r}")
        out.append(sha.strip())
    return sep.join(out)


def numstat(rng):
    # --no-relative: under diff.relative=true, -C <subdir> would count only that subdir.
    # --ignore-submodules=none: diff.ignoreSubmodules (or a submodule's own ignore) would hide a pointer change.
    rc, out = git("diff", "--numstat", "-z", "-M", "--no-relative", "--no-textconv", "--no-ext-diff",
                  "--ignore-submodules=none", rng, "--")
    if rc != 0:
        die(f"git diff {rng} failed")
    files, parts, i = [], out.split("\0"), 0
    while i < len(parts):
        rec = parts[i]
        if not rec:
            i += 1
            continue
        a, d, path = rec.split("\t", 2)
        old = None
        if path == "":  # rename/copy: the next two fields are old and new path
            old, path, i = parts[i + 1], parts[i + 2], i + 3
        else:
            i += 1
        n = (int(a) if a.isdigit() else 0) + (int(d) if d.isdigit() else 0)
        migration = MIGRATION.search(path) or (old is not None and MIGRATION.search(old))
        f = {"path": path, "lines": n, "excluded": not migration and bool(EXCLUDE.search(path))}
        if old is not None:
            f["old_path"] = old
        files.append(f)
    return files


def tree_key(path):
    """Directory components first, so a/ and a/b/ stay adjacent and a-c/ follows both."""
    return tuple(os.path.dirname(path).split("/")) if os.path.dirname(path) else ()


def together(units):
    """A literal pathspec also matches everything under it, so a deleted file
    `a` and an added `a/x.py` in two shards would put a/x.py in both shard
    diffs. Units sharing a path, or holding a path that is a directory of
    another's, merge into one at the first one's place (old paths included)."""
    parent = list(range(len(units)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    specs = [[p for f in u for p in (f["path"], f.get("old_path")) if p] for u in units]
    owner = {}
    for i, ps in enumerate(specs):
        for p in ps:
            owner.setdefault(p, i)
    for i, ps in enumerate(specs):
        for p in ps:
            parts = p.split("/")
            for k in range(1, len(parts) + 1):
                j = owner.get("/".join(parts[:k]))
                if j is not None:
                    parent[find(i)] = find(j)
    groups = {}
    for i, u in enumerate(units):
        groups.setdefault(find(i), []).extend(u)
    return list(groups.values())


def shadowed(spec, excluded):
    """Excluded paths (old paths too) that a literal pathspec in `spec` also
    selects as a directory: `a` pulls in a/vendor/x.py. The shard diff names
    them with :(exclude)."""
    s, out = set(spec), set()
    for f in excluded:
        for p in (f["path"], f.get("old_path")):
            parts = p.split("/") if p else []
            if p and p not in s and any("/".join(parts[:k]) in s for k in range(1, len(parts))):
                out.add(p)
    return sorted(out)


def plan(kept, total, excluded=()):
    """At most k contiguous tree-ordered shards with the smallest possible
    largest shard, then any shard under TARGET/4 merged into a neighbour while
    more than two remain. A directory moves as one unit unless it alone exceeds
    the per-shard budget (total / k); a file is never split."""
    if total <= THRESHOLD:
        return []
    k = min(CAP, math.ceil(total / TARGET))
    budget = total / k
    units, by_dir = [], {}
    for f in sorted(kept, key=lambda f: (tree_key(f["path"]), f["path"])):
        by_dir.setdefault(tree_key(f["path"]), []).append(f)
    for _, group in sorted(by_dir.items()):
        size = sum(f["lines"] for f in group)
        units.extend([[f] for f in group] if size > budget else [group])
    units = together(units)
    sizes = [sum(f["lines"] for f in u) for u in units]

    def greedy(cap_lines):
        out, cur, cur_n = [], [], 0
        for u, n in zip(units, sizes):
            if cur and cur_n + n > cap_lines:
                out.append(cur)
                cur, cur_n = [], 0
            cur.extend(u)  # cur is this shard's own list: no copy per append
            cur_n += n
        return out + [cur] if cur else out

    lo, hi = max(sizes), total  # smallest largest-shard that fits in k shards
    while lo < hi:
        mid = (lo + hi) // 2
        lo, hi = (lo, mid) if len(greedy(mid)) <= k else (mid + 1, hi)
    shards = greedy(lo)
    # A shard under a quarter of the target wastes a reviewer pair: fold it
    # into its smaller neighbour (contiguity, and so directory order, holds).
    while len(shards) > 2:
        n = [sum(f["lines"] for f in s) for s in shards]
        i = min(range(len(shards)), key=lambda j: n[j])
        if n[i] >= TARGET // 4:
            break
        j = i - 1 if i == len(shards) - 1 or (i > 0 and n[i - 1] <= n[i + 1]) else i + 1
        lo_i, hi_i = min(i, j), max(i, j)
        shards[lo_i:hi_i + 1] = [shards[lo_i] + shards[hi_i]]
    # One file or inseparable group holds every changed line: nothing to split.
    # A zero-line file (a binary, a pure rename) beside it rides in that one
    # shard and never forces a split: a reviewer pair for no lines is waste.
    if len(shards) < 2:
        return []
    out = []
    for i, s in enumerate(shards):
        spec = [f["path"] for f in s] + [f["old_path"] for f in s if "old_path" in f]
        out.append({"n": i + 1, "lines": sum(f["lines"] for f in s), "files": [f["path"] for f in s],
                    "pathspec": spec, "exclude": shadowed(spec, excluded)})
    return out


def show(path):
    odd = any(c in '\t\n\r\\"' or '\udc80' <= c <= '\udcff' for c in path)  # surrogate: an undecodable byte
    return json.dumps(path) if odd else path


args, mode, target, head, WD = sys.argv[1:], "count", None, None, "."
while args:
    a = args.pop(0)
    if a == "-C" and args:
        WD = args.pop(0)
    elif a == "--head" and args:
        head = args.pop(0)
    elif a in ("--json", "--raw", "--files"):
        mode = a[2:]
    elif a in ("-h", "--help"):
        print(USAGE)
        sys.exit(0)
    elif a.startswith("-") or target is not None:
        die(f"bad argument {a!r}\n{USAGE}", 2)
    else:
        target = a
if git("rev-parse", "--git-dir")[0] != 0:
    die(f"not a git repository: {WD}")

if head is not None and target and ".." in target:
    die(f"--head goes with a target, not a range\n{USAGE}", 2)
if head is not None and not ref_ok(head):
    die(f"unknown --head {head!r}")
rng = pin(resolve(target, head or "HEAD"))
files = numstat(rng)
kept = [f for f in files if not f["excluded"]]
raw, filtered = sum(f["lines"] for f in files), sum(f["lines"] for f in kept)
if mode == "count":
    print(filtered)
elif mode == "raw":
    print(raw)
elif mode == "files":
    for f in files:
        print(f"{f['lines']}\t{'excluded' if f['excluded'] else 'kept'}\t{show(f['path'])}")
else:
    print(json.dumps({
        "range": rng, "raw": raw, "filtered": filtered,
        "excluded_files": len(files) - len(kept), "files": files,
        "shard_threshold": THRESHOLD, "shard_target": TARGET, "shard_cap": CAP,
        "shards": plan(kept, filtered, [f for f in files if f["excluded"]]),
        "exclude": shadowed([p for f in kept for p in (f["path"], f.get("old_path")) if p],
                            [f for f in files if f["excluded"]]),
        "over_cap": filtered > CAP * TARGET,
    }))
PY
