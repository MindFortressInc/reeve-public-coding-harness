#!/usr/bin/env python3
"""Split an XL unit into stacked PRs, and restack a child after its parent merges.
The procedure around both is skills/execute/stacked-split.md.

  stack_split.py plan [-C <dir>] [<target>] [--threshold N]
      Measures <target>...HEAD with hooks/review-size.sh --json and prints
        {"range", "base", "head", "raw", "filtered", "threshold", "verdict",
         "children": [{"n", "seams", "lines", "over", "files", "pathspec", "diff_cmd"}]}
      verdict: "ship" (filtered <= threshold, no children), "split" (2+
      children, bottom first) or "unsplittable" (one child). "over": true
      marks a child still over the threshold. Files are cut along
      model/migration -> service -> router -> ui, then "other" on top. A test
      rides with the highest seam whose source shares its stem, else with its
      own directory's seam. Adjacent groups merge while they fit; a group over
      the threshold is packed by path, whole files only. Excluded files
      (lockfiles, generated) count 0 but still ship.

  stack_split.py restack [-C <dir>] --old-parent <sha> [--onto <ref>] [--cascade]
      Rebases HEAD's own commits (not reachable from <old-parent>, nor from the
      <onto> commits the child merged) onto <onto> (default origin/HEAD, else
      origin/main), and restores in one commit what the linear rebase dropped
      from the child's merge commits. Pushes nothing. Refuses, HEAD unchanged:
      busy, remote_ahead, parent_not_landed (--cascade skips it), conflict.
      Prints {"status", "old_head", "new_head", "old_base", "onto",
      "remote_head", "restored", "files", "detail"}.

Exit: 0 ok; 1 plan: review-size.sh missing or failed; restack: refused; 2 usage or git error.
"""
import argparse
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


class Refused(Exception):
    pass


def die(msg, rc):
    print(f"stack_split: {msg}", file=sys.stderr)
    sys.exit(rc)


def git(cwd, *args, check=True):
    p = subprocess.run(["git", "-C", cwd, *args], text=True, capture_output=True)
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
    # A path and the paths under it (a file that became a directory, or the reverse) ship in one
    # child: neither patch applies without the other, and the path's pathspec matches them all.
    lead = {}
    for f in files:
        parts = f["path"].split("/")
        f["anchor"] = a = next(d for d in ("/".join(parts[:k]) for k in range(1, len(parts) + 1)) if d in out)
        lead[a] = min(lead.get(a, out[f["path"]]), out[f["path"]], key=SEAMS.index)
    return {f["path"]: lead[f["anchor"]] for f in files}


def lines(f):
    return 0 if f["excluded"] else f["lines"]


def chunk(files, seam, threshold):
    """[(seams, files)] for one seam: whole, or packed by path when it does not fit."""
    if sum(map(lines, files)) <= threshold:
        return [([seam], files)]
    out, cur = [], []
    # a test sorts right after its source, so the two land in one child; a 0-line file never opens a child
    for f in sorted(files, key=lambda f: (os.path.dirname(f["anchor"]), stem(f["anchor"]), is_test(f["anchor"]),
                                         f["anchor"], f["path"])):
        if cur and lines(f) and f["anchor"] != cur[-1]["anchor"] and sum(map(lines, cur)) + lines(f) > threshold:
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
        if not sum(map(lines, g_files)) or sum(map(lines, m_files + g_files)) <= threshold:
            merged[-1] = (m_seams + [s for s in g_seams if s not in m_seams], m_files + g_files)
        else:
            merged.append((g_seams, g_files))
    for n, (g_seams, g_files) in enumerate(merged, 1):
        paths = sorted(f["path"] for f in g_files)
        spec = paths + sorted(f["old_path"] for f in g_files if f.get("old_path"))
        n_lines = sum(map(lines, g_files))
        # --literal-pathspecs: a Next.js app/[id]/ path is a glob that also matches app/i/ and app/d/.
        # The rest pin a patch `git apply` reads the same way whatever the user's diff.* config says.
        diff = ["git", "--literal-pathspecs", "diff", "--binary", "-M", "--no-ext-diff", "--no-textconv",
                "--no-color", "--no-relative", "--src-prefix=a/", "--dst-prefix=b/", base, head, "--", *spec]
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
    """An untracked or ignored file or directory at <path>, or a file where one of its directories
    must go: a rebase checkout overwrites an ignored one (a local .env) silently."""
    parts = path.split("/")
    for k in range(1, len(parts) + 1):
        d = "/".join(parts[:k])
        full = os.path.join(top, d)
        if k == len(parts) or not os.path.isdir(full) or os.path.islink(full):
            if os.path.isdir(full) and not os.path.islink(full):  # a directory <onto> makes a file
                return bool(git(top, "--literal-pathspecs", "ls-files", "-z", "--others", "--", d).stdout)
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
    # Commits on origin/<branch> the lease push would erase: not ones HEAD has a copy of (a rerun),
    # nor a merge that adds nothing of its own (GitHub's Update branch).
    if remote:
        rng = (f"{head}...{remote}", f"^{parent}", f"^{onto_sha}")
        foreign = git(cwd, "rev-list", "--cherry-pick", "--right-only", "--no-merges", *rng).stdout.split()
        foreign += [m for m in git(cwd, "rev-list", "--right-only", "--min-parents=2", *rng).stdout.split()
                    if merge_tree(cwd, *git(cwd, "rev-parse", f"{m}^1", f"{m}^2").stdout.split()) != tree(cwd, m)]
        if foreign:
            res["detail"] = f"origin/{branch} has {len(foreign)} commit(s) HEAD lacks, e.g. {foreign[0][:12]}"
            raise Refused("remote_ahead", res)
    if not cascade and merge_tree(cwd, onto_sha, parent) != tree(cwd, onto_sha):
        raise Refused("parent_not_landed", res)
    res["old_base"] = old_base = git(cwd, "merge-base", head, parent).stdout.strip()
    if has(onto_sha, head) and has(old_base, onto_sha):
        res["status"], res["files"] = "already_restacked", changed(cwd, onto_sha, head)
        return res
    # Base the replay on both sides the child took in (parent and <onto>), or a change the child
    # merged from <onto> and <onto> later reverted comes back.
    base, fork = old_base, git(cwd, "merge-base", head, onto_sha).stdout.strip()
    if not has(fork, old_base):
        if not (syn := merge_tree(cwd, old_base, fork)):
            raise Refused("conflict", res)
        base = git(cwd, "commit-tree", syn, "-p", old_base, "-p", fork, "-m", "restack base").stdout.strip()
    if not (want_tree := merge_tree(cwd, "--merge-base", base, onto_sha, head)):
        raise Refused("conflict", res)
    # Paths the replay writes that HEAD does not track, including ones a later commit deletes again.
    names = ["-z", "--name-only", "--no-renames", "--diff-filter=A"]
    tracked = set(git(cwd, "ls-tree", "-r", "-z", "--full-tree", "--name-only", head).stdout.split("\0"))
    added = git(cwd, "diff", *names, head, onto_sha).stdout.split("\0")
    added += git(cwd, "log", *names, "--no-merges", "--format=", f"{base}..{head}").stdout.split("\0")
    top = git(cwd, "rev-parse", "--show-toplevel").stdout.strip()
    at_risk = sorted({f for f in added if f and f not in tracked and blocked(top, f, tracked)})
    if at_risk:
        res["detail"] = "move aside the untracked or ignored files the rebase would overwrite: " + ", ".join(at_risk[:5])
        raise Refused("busy", res)
    # Detached, and the branch moves last: an interruption leaves it on the old commits.
    if git(cwd, "-c", "rebase.rebaseMerges=false", "-c", "rebase.updateRefs=false", "rebase", "-q",
           "--no-autostash", "--onto", onto_sha, base, head, check=False).returncode:
        git(cwd, "rebase", "--abort", check=False)
        git(cwd, "switch", "-q", branch)
        raise Refused("conflict", res)
    new = rev(cwd, "HEAD")
    if tree(cwd, new) != want_tree:
        res["restored"] = changed(cwd, new, want_tree)
        fix = git(cwd, "commit-tree", want_tree, "-p", new, "-m",
                  "restack: keep the merge resolutions").stdout.strip()
        git(cwd, "reset", "-q", "--keep", fix)
        new = fix
    git(cwd, "switch", "-q", "-C", branch)
    res["new_head"], res["files"] = new, changed(cwd, onto_sha, new)
    res["status"] = "restacked"
    return res


def merge_tree(cwd, *args):
    """The tree of a clean `git merge-tree --write-tree`, or "" when it conflicts."""
    p = git(cwd, "merge-tree", "--write-tree", *args, check=False)
    if p.returncode not in (0, 1):
        die(f"git merge-tree failed (it needs git 2.40+): {(p.stderr or p.stdout).strip()}", 2)
    return "" if p.returncode else p.stdout.split()[0]


def tree(cwd, ref):
    return git(cwd, "rev-parse", f"{ref}^{{tree}}").stdout.strip()


def changed(cwd, a, b):
    return sorted(p for p in git(cwd, "diff", "-z", "--name-only", a, b).stdout.split("\0") if p)


def main(argv):
    ap = argparse.ArgumentParser(prog="stack_split.py", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    pl = sub.add_parser("plan")
    pl.add_argument("target", nargs="?", default="")
    pl.add_argument("--threshold", type=int, default=THRESHOLD)
    rs = sub.add_parser("restack")
    rs.add_argument("--old-parent", required=True)
    rs.add_argument("--onto", default="")
    rs.add_argument("--cascade", action="store_true")
    for sp in (pl, rs):
        sp.add_argument("-C", dest="cwd", default=".")
    a = ap.parse_args(argv)
    if a.cmd == "plan":
        print(json.dumps(plan(a.cwd, a.target, a.threshold)))
        return 0
    try:
        print(json.dumps(restack(a.cwd, a.old_parent, a.onto, a.cascade)))
        return 0
    except Refused as e:
        status, res = e.args
        res["status"] = status
        print(json.dumps(res))
        print(f"stack_split: restack refused: {status} {res['detail']}".rstrip(), file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
