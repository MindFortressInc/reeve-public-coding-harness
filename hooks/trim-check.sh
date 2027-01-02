#!/usr/bin/env bash
# trim-check.sh -- records PRlaunch's trims and fix passes, and says when a
# trim is due (the rules: playbooks/prlaunch/pre-review-gates.md § Phase 0.7).
#
# STABLE CLI -- a scorecard or PR babysitter may read its rows:
#
#   trim-check.sh [-C <dir>] round <gate> <findings>
#       Run after every review pass, BEFORE fixing. Appends
#         {event:"review_round", skill:"prlaunch", repo, branch, gate, head,
#          lines_raw, lines_filtered, findings}
#       then exits 10 when a second trim is due (stop patching), else 0.
#   trim-check.sh [-C <dir>] trim <1|2> [--before <sha>] [--skipped <reason>]
#       Run after a trim. Appends
#         {event:"trim", skill:"prlaunch", repo, branch, n, head, raw_before,
#          raw_after, filtered_before, filtered_after, test_lines_before,
#          test_lines_after[, skipped][, over_bar]}
#       "before" is measured at --before (the pre-trim head, default HEAD),
#       "after" at HEAD. Refused (exit 1): n:1 when any trim row exists or a
#       second trim is due, n:2 when none is due, a skipped n:2 at 300+
#       filtered lines, and an unskipped trim with nothing committed since
#       --before or the newest row (a trim that cuts nothing commits empty).
#       "Due" is judged at the larger of the two sizes.
#       over_bar: an n:2 that ends more than 10% above its baseline.
#   trim-check.sh [-C <dir>] gate <deep_review|cr_cli>
#       prlaunch-gate.sh's backstop. Exit 10 refuses either gate while a
#       second trim is due, and deep_review on 300+ filtered lines with no
#       trim row.
#   trim-check.sh [-C <dir>] last
#       The newest trim row as one JSON line, nothing when there is none.
#
# A second trim is due, until an n:2 row exists (there is no third), when
# since the baseline (newest trim row, else first review_round row) the
# largest filtered size seen grew by more than max(25%, 200 lines), or
# review_round rows with findings span 3 distinct (head, gate) pairs. A
# skipped n:2 does not count at 300+ filtered lines. Nothing
# else clears it: no commit message or PR-body explanation counts.
#
# Rows go through ledger-append.sh, keyed by repo (prlaunch-gate.sh path
# --repo) + branch; a row whose head is already in the review base is an
# earlier PR's on a reused branch name and does not count (squash merges excepted).
# Sizes come from review-size.sh only, against $REVIEW_TARGET (a range:
# <its base>...<rev>; else its default base). When it cannot measure, this says
# so and never blocks: round and gate exit 0, trim exits 3 writing nothing.
# Exit 2 is a usage error.
set -uo pipefail

exec python3 -I - "$0" "$@" <<'PY'
import argparse, json, os, re, subprocess, sys

LIMIT, GROW_MIN, GROW_PCT, ROUNDS, BAR = 300, 200, 0.25, 3, 0.10
TESTS = re.compile(r"(^|/)(tests?|__tests__)/|(^|/)(test_[^/]*|conftest\.py)$|_test\.(py|go)$|\.(test|spec)\.[jt]sx?$")
HOOKS = os.path.dirname(os.path.realpath(sys.argv[1]))
os.environ["GIT_NO_LAZY_FETCH"] = "1"  # a partial clone's missing blob is "cannot measure", never a fetch in a gate


def die(msg, rc):
    print(f"trim-check: {msg}", file=sys.stderr)
    sys.exit(rc)


def run(*cmd):
    p = subprocess.run(cmd, capture_output=True, text=True, stdin=subprocess.DEVNULL)
    return p.returncode, p.stdout.strip(), p.stderr.strip()


ap = argparse.ArgumentParser(prog="trim-check.sh")
ap.add_argument("-C", dest="wd", default=".")
sub = ap.add_subparsers(dest="cmd", required=True)
p = sub.add_parser("round")
p.add_argument("gate")
p.add_argument("findings", type=int)
p = sub.add_parser("trim")
p.add_argument("n", type=int, choices=(1, 2))
p.add_argument("--before", default="HEAD")
p.add_argument("--skipped")
sub.add_parser("gate").add_argument("gate", choices=("deep_review", "cr_cli"))
sub.add_parser("last")
args = ap.parse_args(sys.argv[2:])
cmd, wd = args.cmd, args.wd
if (cmd == "round" and args.findings < 0) or (cmd == "trim" and "" in (args.before, args.skipped)):
    ap.error("findings is a count, and --before and --skipped need a value")
repo, branch, head = (run("bash", f"{HOOKS}/prlaunch-gate.sh", "--repo-dir", wd, "path", "--repo")[1],
                      run("git", "-C", wd, "branch", "--show-current")[1], run("git", "-C", wd, "rev-parse", "HEAD")[1])
if not (repo and branch and head):
    die(f"cannot resolve repo, branch and HEAD in {wd}", 3)


BASE = ""  # the review base's commit, set by every size() that measures


def size(rev):
    global BASE
    t = os.environ.get("REVIEW_TARGET", "")
    rng = [re.split(r"\.\.\.?", t)[0] + "..." + rev] if ".." in t else ["--head", rev, *([t] if t else [])]
    rc, out, err = run("bash", f"{HOOKS}/review-size.sh", "-C", wd, "--json", *rng)
    if rc:
        print(f"trim-check: cannot measure {rev[:12]} ({err or 'review-size.sh failed'})", file=sys.stderr)
        return None
    j = json.loads(out)
    BASE = re.split(r"\.\.\.?", j["range"])[0]
    return {"raw": j["raw"], "filtered": j["filtered"],
            "tests": sum(f["lines"] for f in j["files"] if not f["excluded"] and TESTS.search(f["path"]))}


def merged(h):
    """A row at a head already in the review base is an earlier PR's on a reused branch name."""
    return bool(BASE) and type(h) is str and h.isalnum() \
        and run("git", "-C", wd, "merge-base", "--is-ancestor", h, BASE)[0] == 0


def rows():
    needle, out = '"branch":' + json.dumps(branch, ensure_ascii=False), []
    try:
        with open(os.path.expanduser("~/.claude/automation-ledger.jsonl"), encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if needle in line:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        continue
                    nums = (r.get(k) for k in ("lines_filtered", "filtered_after", "findings"))  # a bad row is skipped, never a crash
                    if (r.get("repo"), r.get("branch")) == (repo, branch) and r.get("event") in ("review_round", "trim") \
                            and all(v is None or type(v) is int for v in nums) and not merged(r.get("head")):
                        out.append(r)
    except FileNotFoundError:
        pass
    return out


def due(rs, filtered):
    """(reason a second trim is due or None, baseline filtered size or None)."""
    rs = [r for r in rs if not (r.get("n") == 2 and r.get("skipped") and filtered >= LIMIT)]
    if any(r.get("n") == 2 for r in rs):
        return None, None
    last = max((i for i, r in enumerate(rs) if r["event"] == "trim"), default=-1)
    rounds = rs[last + 1:]
    base = rs[last].get("filtered_after") if last >= 0 else \
        next((r["lines_filtered"] for r in rounds if "lines_filtered" in r), None)
    found = {(r.get("head"), r.get("gate")) for r in rounds if (r.get("findings") or 0) > 0}
    if len(found) >= ROUNDS:
        return f"{len(found)} review rounds found something since the baseline", base
    filtered = max([filtered] + [r.get("lines_filtered") or 0 for r in rounds])  # a cut after the round never clears it
    if base is not None and filtered - base > max(base * GROW_PCT, GROW_MIN):
        return f"grew from {base} to {filtered} filtered lines", base
    return None, base


def append(row):
    if subprocess.run(["bash", f"{HOOKS}/ledger-append.sh", json.dumps(row)]).returncode:
        die(f"WARN: {row['event']} row REJECTED by ledger-append.sh", 1)


DUE = ("SECOND TRIM DUE -- {}. Stop patching: run PRlaunch 0.7's second trim, "
       "`trim-check.sh trim 2 --before <pre-trim head>`, re-run the outcome eval, then one review under the bar.")
key = {"skill": "prlaunch", "repo": repo, "branch": branch}
if cmd == "round":
    now = size("HEAD")
    row = {"event": "review_round", **key, "gate": args.gate, "head": head, "findings": args.findings}
    if now:
        row.update(lines_raw=now["raw"], lines_filtered=now["filtered"])
    append(row)
    reason = now and due(rows(), now["filtered"])[0]
    print("trim-check: " + (DUE.format(reason) if reason else "no trim due"))
    sys.exit(10 if reason else 0)
elif cmd == "trim":
    n, skipped, b, a, rs = args.n, args.skipped, size(args.before), size("HEAD"), rows()
    if not (a and b):
        die("cannot measure, so no trim row was written", 3)
    if skipped and n == 2 and a["filtered"] >= LIMIT:
        die(f"refused -- {a['filtered']} filtered lines: only a PR under {LIMIT} skips its second trim", 1)
    reason, base = due(rs, max(b["filtered"], a["filtered"]))
    if n == 1 and (reason or any(r["event"] == "trim" for r in rs)):
        die("refused -- " + (DUE.format(reason) if reason else "a trim is already recorded"), 1)
    if n == 2 and not reason:
        die("refused -- " + ("a second trim is already recorded and there is no third: copy it with `last`"
                             if any(r.get("n") == 2 for r in rs) else "no second trim is due"), 1)
    if not skipped and head in (run("git", "-C", wd, "rev-parse", args.before)[1], rs and rs[-1].get("head")):
        die("refused -- nothing was committed since --before or the newest round or trim (a trim that "
            "rightly cuts nothing: `git commit --allow-empty`)", 1)
    row = {"event": "trim", **key, "n": n, "head": head, "raw_before": b["raw"], "raw_after": a["raw"],
           "filtered_before": b["filtered"], "filtered_after": a["filtered"],
           "test_lines_before": b["tests"], "test_lines_after": a["tests"]}
    if skipped:
        row["skipped"] = skipped
    if n == 2 and not skipped and base is not None and a["filtered"] > base * (1 + BAR):
        row["over_bar"] = True
        print(f"trim-check: WARN -- {a['filtered']} filtered lines is over {base} + 10%; the PR body says why",
              file=sys.stderr)
    append(row)
    print(f"trim-check: trim {n} recorded, {b['filtered']} -> {a['filtered']} filtered lines")
elif cmd == "gate":
    now = size("HEAD")
    if not now:
        sys.exit(0)
    rs = rows()
    reason, _ = due(rs, now["filtered"])
    if reason:
        die(f"{args.gate} refused -- " + DUE.format(reason), 10)
    if args.gate == "deep_review" and now["filtered"] >= LIMIT and not any(r["event"] == "trim" for r in rs):
        die(f"deep_review refused -- {now['filtered']} filtered lines and no trim recorded. Run PRlaunch 0.7, then "
            "`trim-check.sh trim 1 --before <pre-trim head>` (a mechanical diff: `trim 1 --skipped \"<reason>\"`).", 10)
else:
    size("HEAD")  # sets BASE for rows()
    trims = [r for r in rows() if r["event"] == "trim"]
    if trims:
        print(json.dumps(trims[-1]))
PY
