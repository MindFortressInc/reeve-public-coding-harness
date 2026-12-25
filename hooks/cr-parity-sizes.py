#!/usr/bin/env python3
"""Fill cr-parity's PR size cache from GitHub.

cr-parity.py stays offline: it reads this cache with --sizes and never calls the
network. This is the one explicit fetch. It runs `gh pr list --state all` per
repo in weekly `created:` windows (one window can hold more than gh's search
page, so a chunk keeps each call small; a window that reaches the limit is
halved and refetched) and merges into the cache file, keyed by repo name, one
row per PR number, newest fetch wins:

  {"api-service": [{"number", "headRefName", "baseRefName", "baseRefOid", "additions",
                       "deletions", "createdAt", "closedAt", "headRepository", "headRepositoryOwner",
                       "isCrossRepository", "repo": "OWNER/NAME", "fetchedAt"}]}

The ledger names a repo without its owner, so the key is the bare name,
lowercased: GitHub names are case-insensitive, and cr-parity joins
on the same lowercased name. Each row keeps its OWNER/NAME: two owners'
repos with one name (in any case) are refused, in one run or against what the
cache already holds under any spelling, never merged under one key. A row
cached without OWNER/NAME (written before that field) names no owner, so a
refresh drops it rather than keep it under the refreshed repo: this run's
fetch is the migration, and a PR it did not fetch needs an earlier --since. The
fetch and the read-merge-replace of the cache run under one exclusive lock on
<out>.lock, so concurrent refreshes take turns: each keeps the rows the other
wrote, every row it reads is newer than the cache it merges into, and a row
never replaces one with a later fetchedAt. The head fields let cr-parity tell a
fork's same-named branch apart, and closedAt (with fetchedAt, a time no later
than the read of a null one) which of a reused branch name's PRs was open when
a review ran. baseRefName/baseRefOid tell a stacked PR's own base from the
default branch.

additions + deletions is GitHub's RAW size; cr-parity labels it raw and never
mixes it with review-size.sh's filtered count.

    hooks/cr-parity-sizes.py --repo <owner>/api-service \\
        --repo <owner>/web-app --since 2026-10-01 --out ~/.claude/cr-parity-sizes.json

A failing gh call, a single day still at the search limit, an existing cache
that is not {name: [rows]}, or a name collision exits 1 and leaves the cache
file as it was.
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


def _date(s):
    try:
        d = datetime.date.fromisoformat(s)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected YYYY-MM-DD (got {s!r})")
    return d


def key(repo):
    """The cache key: the bare repo name, lowercased (cr-parity.cache_key's)."""
    return repo.split("/")[-1].lower()


def _fetched_at(r):
    v = r.get("fetchedAt")
    return v if isinstance(v, str) else ""


def _number(r, where):
    """A row's PR number as one int key: gh writes 23, an edited cache may hold
    "23", and both must merge into one row. Anything else is a cache error."""
    v = r["number"]
    if isinstance(v, int) and not isinstance(v, bool):
        return v
    if isinstance(v, str) and v.isascii() and v.isdigit():
        return int(v)
    raise RuntimeError(f"{where}: PR number {v!r} is not a number; left as it was")


def windows(since, until, days=7):
    """Inclusive [lo, hi] windows covering since..until. It stops AT until, never
    stepping past it: until=date.max must not overflow the date range."""
    d = since
    while True:
        end = until if (until - d).days < days else d + datetime.timedelta(days=days - 1)
        yield d, end
        if end == until:
            return
        d = end + datetime.timedelta(days=1)


def fetch(repo, lo, hi):
    """Every PR created lo..hi, each row's fetchedAt the moment before its own gh
    call started. One call can page, so a PR read open on an early page may close
    before the call returns: only the start proves it was open then. A window at
    the limit may be missing PRs, so it is split and each half refetched; a
    single day at the limit raises, since a capped refresh must never publish as
    complete."""
    at = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="microseconds")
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
    if len(rows) < LIMIT:
        return [{**r, "fetchedAt": at} for r in rows]
    if lo == hi:
        raise RuntimeError(f"gh pr list {repo} created:{lo} hit the {LIMIT}-row limit; "
                           "some PRs would be missing")
    mid = lo + (hi - lo) // 2
    return fetch(repo, lo, mid) + fetch(repo, mid + datetime.timedelta(days=1), hi)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", action="append", required=True, help="OWNER/NAME (repeatable)")
    ap.add_argument("--since", type=_date, required=True)
    ap.add_argument("--until", type=_date, default=datetime.date.today())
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
        with open(a.out + ".lock", "w") as lock:
            # Fetch AND merge under the lock. fetchedAt is when a gh call started,
            # not when gh read each row (one call can page), so two overlapping
            # refreshes cannot be ordered by it: the one that started later could
            # still have read a PR first. One at a time, the later start read later.
            fcntl.flock(lock, fcntl.LOCK_EX)
            fetched = {}
            for repo in a.repo:
                rows = fetched.setdefault(key(repo), {})
                for lo, hi in windows(a.since, a.until):
                    for r in fetch(repo, lo, hi):
                        rows[r["number"]] = {**r, "repo": repo}
            cache = {}
            if os.path.exists(a.out):
                with open(a.out) as fh:
                    cache = json.load(fh)
                if not (isinstance(cache, dict) and all(isinstance(v, list) for v in cache.values())):
                    raise RuntimeError(f"{a.out} is not a sizes cache ({{name: [rows]}}, cr-parity's "
                                       "valid_cache); left as it was")
            for name, rows in fetched.items():
                spellings = [k for k in cache if k.lower() == name]
                old = [r for k in spellings for r in cache[k] if isinstance(r, dict) and "number" in r]
                unowned = [r for r in old if not isinstance(r.get("repo"), str)]
                if unowned:
                    print(f"cr-parity-sizes: dropped {len(unowned)} {name!r} row(s) cached without an owner; "
                          "refetch with an earlier --since for any PR this run did not return", file=sys.stderr)
                old = [r for r in old if isinstance(r.get("repo"), str)]
                other = sorted({r["repo"] for r in old if r["repo"].lower() != full[name].lower()})
                if other:
                    raise RuntimeError(f"the cache already holds {other[0]} under {name!r}, not {full[name]}")
                by_num = {}
                for r in old + list(rows.values()):  # this run's rows last: a tie is theirs
                    n = _number(r, a.out)
                    if n not in by_num or _fetched_at(by_num[n]) <= _fetched_at(r):
                        by_num[n] = {**r, "number": n}
                for k in spellings:
                    del cache[k]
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
