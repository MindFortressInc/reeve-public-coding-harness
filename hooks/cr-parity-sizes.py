#!/usr/bin/env python3
"""Fill cr-parity's PR size cache from GitHub.

cr-parity.py stays offline: it reads this cache with --sizes. This is the one
network step: `gh pr list --state all` per repo in weekly `created:` windows,
merged into the cache by PR number, this run's rows winning:

  {"api-service": [{"number", "headRefName", "baseRefName", "baseRefOid", "additions",
                    "deletions", "createdAt", "closedAt", "headRepository",
                    "headRepositoryOwner", "isCrossRepository", "repo": "OWNER/NAME"}]}

The ledger names a repo without its owner, so the key is the bare name,
lowercased (GitHub names are case-insensitive); two owners' repos with one name
are refused, never merged under one key. Fetch and merge run under an exclusive
lock on <out>.lock, so concurrent refreshes take turns and keep each other's rows.
additions + deletions is GitHub's RAW size, never mixed with review-size.sh's.

    hooks/cr-parity-sizes.py --repo <owner>/api-service \\
        --repo <owner>/web-app --since 2026-10-01 --out ~/.claude/cr-parity-sizes.json

A failing gh call, a window at the search limit, an existing cache that is not
{name: [PR rows]}, or a name the cache holds for another owner exits 1 and leaves
the cache as it was. Two --repo values with one name are a usage error (exit 2).
"""
import argparse
import contextlib
import datetime
import fcntl
import json
import os
import subprocess
import sys
import tempfile

FIELDS = ("number,headRefName,baseRefName,baseRefOid,additions,deletions,createdAt,closedAt,"
          "headRepository,headRepositoryOwner,isCrossRepository")
LIMIT = 1000


def key(repo):
    return repo.split("/")[-1].lower()


def fetch(repo, lo, hi):
    p = subprocess.run(["gh", "pr", "list", "--repo", repo, "--state", "all", "--limit", str(LIMIT),
                        "--search", f"created:{lo}..{hi}", "--json", FIELDS],
                       capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=300)
    if p.returncode != 0:
        raise RuntimeError(f"gh pr list {repo} created:{lo}..{hi} failed: {p.stderr.strip()[:500]}")
    try:
        rows = json.loads(p.stdout)
    except ValueError:
        rows = None
    if not (isinstance(rows, list) and all(isinstance(r, dict) and "number" in r for r in rows)):
        raise RuntimeError(f"gh pr list {repo} created:{lo}..{hi} printed no JSON array of PRs: "
                           f"{p.stdout.strip()[:200]!r}")
    if len(rows) >= LIMIT:  # a capped refresh must never publish as complete
        raise RuntimeError(f"gh pr list {repo} created:{lo}..{hi} hit the {LIMIT}-row limit; "
                           "some PRs would be missing")
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", action="append", required=True, help="OWNER/NAME (repeatable)")
    ap.add_argument("--since", type=datetime.date.fromisoformat, required=True)
    ap.add_argument("--until", type=datetime.date.fromisoformat, default=datetime.date.today())
    ap.add_argument("--out", required=True)
    a = ap.parse_args(argv)
    if a.until < a.since:
        ap.error(f"--until {a.until} is before --since {a.since}")

    full = {}
    for repo in a.repo:
        name = key(repo)
        if full.setdefault(name, repo).lower() != repo.lower():
            ap.error(f"--repo {full[name]} and {repo} share the name {name!r}; the cache keys by name")
    try:
        with open(a.out + ".lock", "a") as lock:  # "a": a symlinked lock file is never truncated
            fcntl.flock(lock, fcntl.LOCK_EX)
            cache = {}
            if os.path.exists(a.out):
                with open(a.out) as fh:
                    cache = json.load(fh)
                if not (isinstance(cache, dict) and all(
                        k == key(k) and isinstance(v, list) and all(isinstance(r, dict) and type(r.get("number")) is int for r in v)
                        for k, v in cache.items())):
                    raise RuntimeError(f"{a.out} is not a sizes cache ({{name: [rows]}}); left as it was")
            for name, repo in full.items():
                old = cache.get(name, [])
                other = sorted({str(r.get("repo")) for r in old if str(r.get("repo")).lower() != repo.lower()})
                if other:
                    raise RuntimeError(f"the cache already holds {other[0]} under {name!r}, not {repo}")
                by_num = {r["number"]: r for r in old}
                d = a.since
                while d <= a.until:
                    hi = min(d + datetime.timedelta(days=6), a.until)
                    by_num.update((r["number"], {**r, "repo": repo}) for r in fetch(repo, d, hi))
                    d = hi + datetime.timedelta(days=1)
                cache[name] = sorted(by_num.values(), key=lambda r: r["number"])
            fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(a.out)), suffix=".tmp")
            try:
                with os.fdopen(fd, "w") as fh:
                    json.dump(cache, fh)
                os.replace(tmp, a.out)
            except BaseException:
                with contextlib.suppress(OSError):
                    os.unlink(tmp)
                raise
    except (RuntimeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"cr-parity-sizes: {exc}", file=sys.stderr)
        return 1
    print(f"cr-parity-sizes: {sum(len(v) for v in cache.values())} PRs across {len(cache)} repo(s) -> {a.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
