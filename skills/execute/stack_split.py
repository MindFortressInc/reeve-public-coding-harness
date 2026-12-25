#!/usr/bin/env python3
"""Split an XL unit into stacked PRs, and restack a child after its parent merges.

  stack_split.py plan [-C <dir>] [<target>] [--threshold N]
      Reads hooks/review-size.sh --json for <target>...HEAD (same target rules)
      and prints one JSON object:
        {"range", "base", "head", "raw", "filtered", "threshold", "verdict",
         "children": [{"n", "seams", "lines", "over", "files", "pathspec", "diff_cmd"}]}
      verdict: "ship" (filtered <= threshold, children []), "split" (2+
      children, bottom first) or "unsplittable" (one child: a single file or
      directory run holds the excess; split by hand or waive). A child with
      "over": true is still over the threshold. Files are cut
      along model/migration -> service -> router -> ui, then "other" on top.
      A test rides with the highest seam whose source shares its stem, else
      with its own directory's seam, else "other". Adjacent groups merge while
      they fit; a group over the threshold is packed by path, whole files
      only. Excluded files (lockfiles, generated) count 0 but still ship.
      Build child k with `<diff_cmd> | git apply --index` (literal paths) on
      top of child k-1, or on <base> for k=1.

  stack_split.py restack [-C <dir>] --old-parent <sha> [--onto <ref>] [--cascade]
      After the parent PR merged: moves HEAD's own commits (those not
      reachable from <old-parent>, the parent's last head, nor from the
      <onto> commits the child merged) onto <onto> (default origin/HEAD,
      else origin/main) with `git rebase --onto`. Refuses, HEAD unchanged:
      busy (uncommitted changes, detached HEAD, a rebase/merge/cherry-pick
      in progress, or an untracked or ignored file where the rebase would
      write); remote_ahead (origin/<branch> has commits HEAD has no copy
      of: pull them first); parent_not_landed (merging <old-parent> into
      <onto> would change it; true for merge, rebase and squash landings;
      --cascade skips this when <onto> is the child below, just restacked);
      conflict. HEAD already on <onto> is "already_restacked". A linear
      rebase drops what the child's merge commits added, so the result is
      checked against `git merge-tree` of the same three points and any
      missing content is restored in one commit ("restack: keep the merge
      resolutions"). Pushes nothing: push with
      --force-with-lease=refs/heads/<branch>:<remote_head>.
      Prints {"status", "old_head", "new_head", "old_base", "onto",
      "remote_head", "restored", "files", "detail"}.

Exit: 0 ok; 1 plan: review-size failed or hooks/review-size.sh is missing; restack: refused (status and detail
say why), HEAD unchanged; 2 usage or git error.
"""
import json
import os
import re
import shlex
import subprocess
import sys

THRESHOLD = 2000
SEAMS = ("model", "service", "router", "ui", "other")
REVIEW_SIZE = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                           "hooks", "review-size.sh")
DIR = {
    "model": re.compile(r"(^|/)(models?|migrations?|alembic|schemas?|db|database|prisma)/", re.I),
    "router": re.compile(r"(^|/)(routers?|routes?|controllers?|endpoints?|handlers?|views?)/", re.I),
    "ui": re.compile(r"(^|/)(components?|pages|ui|styles|frontend|web|public)/", re.I),
    "service": re.compile(r"(^|/)(services?|lib|core|domain|workers?|jobs|tasks|clients?|utils|helpers)/", re.I),
}
NAME = {
    "model": re.compile(r"\.sql$|(^|/)schema\.prisma$", re.I),
    "router": re.compile(r"(^|/)(route\.[jt]sx?|urls\.py)$", re.I),
    "ui": re.compile(r"\.(tsx|jsx|vue|svelte|css|scss|sass|less|html)$", re.I),
    "service": re.compile(r"\.(py|ts|js|mjs|go|rb|rs|java|kt|swift)$", re.I),
}
TEST_DIR = re.compile(r"(^|/)(tests?|__tests__|specs?)/")
TEST_NAME = re.compile(r"(^test_.+|.+_test\.[^.]+|.+\.(test|spec)\.[^.]+)$")
GIT_TIMEOUT = 120


class Refused(Exception):
    pass


def die(msg, rc):
    print(f"stack_split: {msg}", file=sys.stderr)
    sys.exit(rc)


def git(cwd, *args, check=True):
    try:
        p = subprocess.run(["git", "-C", cwd, *args], text=True, capture_output=True, timeout=GIT_TIMEOUT)
    except subprocess.TimeoutExpired:
        die(f"git {args[0]} exceeded {GIT_TIMEOUT}s", 2)
    if check and p.returncode:
        die(f"git {' '.join(args[:2])} failed: {p.stderr.strip()}", 2)
    return p


def stem(path):
    name = path.rsplit("/", 1)[-1]
    name = re.sub(r"^test_", "", name)
    name = re.sub(r"(_test)?(\.(test|spec))?\.[^.]+$", "", name)
    return name


def is_test(path):
    return bool(TEST_DIR.search(path) or TEST_NAME.match(path.rsplit("/", 1)[-1]))


def seam_of(path, by_dir_only=False):
    for seam in ("model", "router", "ui", "service"):
        if DIR[seam].search(path):
            return seam
    if not by_dir_only:
        for seam in ("model", "router", "ui", "service"):
            if NAME[seam].search(path):
                return seam
    return "other"


def classify(files):
    """{path: seam}. Sources first, so a test can follow the source it tests."""
    out, stems = {}, {}
    for f in files:
        if not is_test(f["path"]):
            out[f["path"]] = s = seam_of(f["path"])
            stems.setdefault(stem(f["path"]), set()).add(s)
    for f in files:
        if is_test(f["path"]):
            matches = stems.get(stem(f["path"]), set()) - {"other"}
            out[f["path"]] = (max(matches, key=SEAMS.index) if matches
                              else seam_of(TEST_DIR.sub(r"\1", f["path"]), by_dir_only=True))
    return out


def lines(f):
    return 0 if f["excluded"] else f["lines"]


def chunk(files, seam, threshold):
    """[(seams, files)] for one seam: whole, or packed by path when it does not fit."""
    if sum(map(lines, files)) <= threshold:
        return [([seam], files)]
    out, cur = [], []
    for f in sorted(files, key=lambda f: f["path"]):
        if cur and sum(map(lines, cur)) + lines(f) > threshold:
            out.append(([seam], cur))
            cur = []
        cur.append(f)
    return out + [([seam], cur)] if cur else out


def plan(cwd, target, threshold):
    if not os.path.isfile(REVIEW_SIZE):
        die(f"hooks/review-size.sh is missing (looked for {REVIEW_SIZE}); install it with the PRlaunch "
            "hooks, then rerun", 1)
    args = ["bash", REVIEW_SIZE, "-C", cwd, "--json"] + ([target] if target else [])
    p = subprocess.run(args, text=True, capture_output=True)
    if p.returncode:
        die(f"review-size.sh failed (exit {p.returncode}): {p.stderr.strip()}", 1)
    size = json.loads(p.stdout)
    left, sep, right = size["range"].partition("...")
    if sep:
        base = git(cwd, "merge-base", left, right).stdout.strip()
    else:
        left, _, right = size["range"].partition("..")
        base = git(cwd, "rev-parse", f"{left}^{{commit}}").stdout.strip()
    head = git(cwd, "rev-parse", f"{right}^{{commit}}").stdout.strip()
    out = {"range": size["range"], "base": base, "head": head, "raw": size["raw"],
           "filtered": size["filtered"], "threshold": threshold, "verdict": "ship", "children": []}
    if size["filtered"] <= threshold:
        return out
    seams = classify(size["files"])
    groups = []
    for seam in SEAMS:
        members = [f for f in size["files"] if seams[f["path"]] == seam]
        if members:
            groups += chunk(members, seam, threshold)
    merged = [groups[0]]
    for g_seams, g_files in groups[1:]:
        m_seams, m_files = merged[-1]
        if sum(map(lines, m_files + g_files)) <= threshold:
            merged[-1] = (m_seams + [s for s in g_seams if s not in m_seams], m_files + g_files)
        else:
            merged.append((g_seams, g_files))
    for n, (g_seams, g_files) in enumerate(merged, 1):
        paths = sorted(f["path"] for f in g_files)
        spec = paths + sorted(f["old_path"] for f in g_files if f.get("old_path"))
        n_lines = sum(map(lines, g_files))
        # --literal-pathspecs: a Next.js app/[id]/ path is a glob that also matches app/i/ and app/d/
        diff = ["git", "--literal-pathspecs", "diff", "--binary", "-M", base, head, "--", *spec]
        out["children"].append({"n": n, "seams": g_seams, "lines": n_lines, "over": n_lines > threshold,
                                "files": paths, "pathspec": spec, "diff_cmd": shlex.join(diff)})
    out["verdict"] = "split" if len(merged) > 1 else "unsplittable"
    return out


def rev(cwd, ref):
    p = git(cwd, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", check=False)
    return p.stdout.strip() if p.returncode == 0 else ""


def busy(cwd):
    if git(cwd, "status", "--porcelain", "--untracked-files=no").stdout.strip():
        return "uncommitted changes"
    for marker in ("rebase-merge", "rebase-apply", "MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD"):
        if os.path.exists(os.path.join(cwd, git(cwd, "rev-parse", "--git-path", marker).stdout.strip())):
            return f"{marker} in progress"  # rebase --abort below would throw that work away
    return ""


def blocked(top, path, tracked):
    """An untracked or ignored file at <path>, or where one of its directories must go: a rebase
    checkout overwrites an ignored one (a local .env) silently."""
    parts = path.split("/")
    for k in range(1, len(parts) + 1):
        d = "/".join(parts[:k])
        full = os.path.join(top, d)
        if not os.path.isdir(full) or os.path.islink(full):
            return os.path.lexists(full) and d not in tracked
    return False


def restack(cwd, old_parent, onto, cascade=False):
    if not onto:
        onto = "origin/HEAD" if rev(cwd, "origin/HEAD") else "origin/main"
    head, parent, onto_sha = rev(cwd, "HEAD"), rev(cwd, old_parent), rev(cwd, onto)
    if not (head and parent and onto_sha):
        die(f"cannot resolve HEAD, {old_parent} or {onto}", 2)
    ref = git(cwd, "symbolic-ref", "-q", "HEAD", check=False).stdout.strip()
    branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ""
    remote = rev(cwd, f"refs/remotes/origin/{branch}") if branch else ""
    res = {"status": "", "old_head": head, "new_head": head, "old_base": "", "onto": onto_sha,
           "remote_head": remote, "restored": [], "files": [], "detail": ""}
    res["detail"] = busy(cwd) or ("" if branch else "HEAD is detached: switch to the child branch")
    if res["detail"]:
        raise Refused("busy", res)

    def has(a, b):
        return not git(cwd, "merge-base", "--is-ancestor", a, b, check=False).returncode
    # Someone else's commits on origin/<branch> (a GitHub suggestion, a babysit fix) that the
    # lease push would erase. A copy of each in HEAD (a rerun after the restack) is not foreign,
    # and neither is a merge that adds nothing of its own (GitHub's Update branch).
    foreign = []
    if remote:
        rng = (f"{head}...{remote}", f"^{parent}", f"^{onto_sha}")
        foreign = git(cwd, "rev-list", "--cherry-pick", "--right-only", "--no-merges", *rng).stdout.split()
        for m in git(cwd, "rev-list", "--right-only", "--min-parents=2", *rng).stdout.split():
            clean = merge_tree(cwd, *git(cwd, "rev-parse", f"{m}^1", f"{m}^2").stdout.split())
            if clean.returncode or clean.stdout.split()[0] != git(cwd, "rev-parse", f"{m}^{{tree}}").stdout.strip():
                foreign.append(m)
    if foreign:
        res["detail"] = f"origin/{branch} has {len(foreign)} commit(s) HEAD lacks, e.g. {foreign[0][:12]}"
        raise Refused("remote_ahead", res)
    if not cascade:
        landed = merge_tree(cwd, onto_sha, parent)
        if landed.returncode or landed.stdout.split()[0] != git(cwd, "rev-parse", f"{onto_sha}^{{tree}}").stdout.strip():
            raise Refused("parent_not_landed", res)
    res["old_base"] = old_base = git(cwd, "merge-base", head, parent).stdout.strip()
    if has(onto_sha, head) and has(old_base, onto_sha):
        res["status"], res["files"] = "already_restacked", changed(cwd, onto_sha, head)
        return res
    # The child's own work is HEAD against both sides it took in: the parent's and, when the
    # child merged <onto> past that, <onto>'s. From old_base alone, a change the child merged
    # and <onto> later reverted would be restored, and <onto> re-editing it would conflict.
    base, fork = old_base, git(cwd, "merge-base", head, onto_sha).stdout.strip()
    if not has(fork, old_base):
        syn = merge_tree(cwd, old_base, fork)
        if syn.returncode:
            res["detail"] = "the child merged <onto> past the parent's base, and the two sides conflict"
            raise Refused("conflict", res)
        base = git(cwd, "commit-tree", syn.stdout.split()[0], "-p", old_base, "-p", fork,
                   "-m", "restack base").stdout.strip()
    want = merge_tree(cwd, "--merge-base", base, onto_sha, head)
    if want.returncode:
        raise Refused("conflict", res)
    want_tree = want.stdout.split()[0]
    # Paths the replay writes that HEAD does not track: what <onto> adds, and what a replayed
    # commit adds, even when a later one deletes it again.
    names = ["-z", "--name-only", "--no-renames", "--diff-filter=A"]
    tracked = set(git(cwd, "ls-tree", "-r", "-z", "--full-tree", "--name-only", head).stdout.split("\0"))
    added = git(cwd, "diff", *names, head, onto_sha).stdout.split("\0")
    added += git(cwd, "log", *names, "--no-merges", "--format=", f"{base}..{head}").stdout.split("\0")
    top = git(cwd, "rev-parse", "--show-toplevel").stdout.strip()
    at_risk = sorted({f for f in added if f and f not in tracked and blocked(top, f, tracked)})
    if at_risk:
        res["detail"] = "move aside the untracked or ignored files the rebase would overwrite: " + ", ".join(at_risk[:5])
        raise Refused("busy", res)
    if git(cwd, "rebase", "-q", "--onto", onto_sha, base, check=False).returncode:
        git(cwd, "rebase", "--abort", check=False)
        raise Refused("conflict", res)
    new = rev(cwd, "HEAD")
    if git(cwd, "rev-parse", f"{new}^{{tree}}").stdout.strip() != want_tree:
        res["restored"] = changed(cwd, new, want_tree)
        fix = git(cwd, "commit-tree", want_tree, "-p", new, "-m",
                  "restack: keep the merge resolutions").stdout.strip()
        git(cwd, "reset", "-q", "--keep", fix)
        new = fix
    res["new_head"], res["files"] = new, changed(cwd, onto_sha, new)
    res["status"] = "restacked"
    return res


def merge_tree(cwd, *args):
    """git merge-tree --write-tree: exit 0 clean, 1 conflicts; anything else is a git error."""
    p = git(cwd, "merge-tree", "--write-tree", *args, check=False)
    if p.returncode not in (0, 1):
        die(f"git merge-tree failed (it needs git 2.40+): {(p.stderr or p.stdout).strip()}", 2)
    return p


def changed(cwd, a, b):
    return sorted(p for p in git(cwd, "diff", "-z", "--name-only", a, b).stdout.split("\0") if p)


def main(argv):
    usage = __doc__.split("\n\n")[1]
    if not argv or argv[0] not in ("plan", "restack"):
        die(f"usage:\n{usage}", 2)
    cmd, rest = argv[0], argv[1:]
    opts, pos, cascade = {"-C": ".", "--threshold": str(THRESHOLD), "--old-parent": "", "--onto": ""}, [], False
    while rest:
        a = rest.pop(0)
        if a == "--cascade" and cmd == "restack":
            cascade = True
        elif a in opts:
            if not rest:
                die(f"{a} needs a value", 2)
            opts[a] = rest.pop(0)
        elif a.startswith("-"):
            die(f"unknown option {a}", 2)
        else:
            pos.append(a)
    cwd = opts["-C"]
    if cmd == "plan":
        if len(pos) > 1 or not opts["--threshold"].isdigit() or opts["--old-parent"] or opts["--onto"]:
            die(f"usage:\n{usage}", 2)
        print(json.dumps(plan(cwd, pos[0] if pos else "", int(opts["--threshold"]))))
        return 0
    if pos or not opts["--old-parent"]:
        die(f"usage:\n{usage}", 2)
    try:
        print(json.dumps(restack(cwd, opts["--old-parent"], opts["--onto"], cascade)))
        return 0
    except Refused as e:
        status, res = e.args
        res["status"] = status
        print(json.dumps(res))
        print(f"stack_split: restack refused: {status} {res['detail']}".rstrip(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
