#!/usr/bin/env python3
"""scorecard.py — weekly automation quality report for the fleet.

Reads the durable automation ledger ($HOME/.claude/automation-ledger.jsonl,
appended by hooks/ledger-append.sh) and computes, over a --days window vs the
prior equal window:

  * bulldozer  — shipped / resolved / failed counts, plus merged-vs-still-open-
    vs-closed-unmerged for the shipped PRs (live `gh pr view` state per recorded
    <repo>#<pr>, retry-on-empty; skip with --no-gh).
  * babysit    — sweeps + bumps + fixes + red_ci (from its `sweep` events).
  * prlaunch   — gate integrity: cr_cli skips / outcome_eval N/A / PRLAUNCH_SKIP
    uses (from its `unit` events).
  * /execute   — PRlaunch units whose `driver` is execute, plus the split across
    every driver. Rows written before the driver field existed count as untagged.
  * escapes    — deep-review → CodeRabbit CLI escape rate for branches first
    deep-reviewed in each window, with CR coverage stated (hooks/cr-parity.py).
  * PR size    — for PRs babysit merged in each window: review commits' net lines
    as a share of build lines, the share of review commits that made the PR
    smaller, trims run and lines cut, and merged SIZE_LIMIT+ line PRs with no trim.
  * housekeeping — cleanup-queue depth now (cleanup-sweep.py --count), the
    count of prlaunch-ok orphan ledgers/markers older than 7 days, and the count
    of open `Ops:` Linear tickets with no update in 14 days (skip with --no-gh).

Output: a compact markdown table + a one-paragraph verdict that flags any metric
that regressed >20% window-over-window. Degrades gracefully — an absent/partial
ledger yields "no data yet — ledger empty" per section, never a traceback.

Design note: all ledger parsing + aggregation is PURE (no gh / no clock / no
filesystem beyond the ledger path you pass) so it can be unit-tested against a
fixture ledger. Live enrichment (gh, cleanup-sweep, orphan scan) lives in main()
and is skippable via --no-gh, so tests never touch the network.
"""
import argparse
import importlib.util
import json
import os
import re
import statistics
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone

HOME = os.path.expanduser("~")
LEDGER = os.path.join(HOME, ".claude", "automation-ledger.jsonl")
PRLAUNCH_OK = os.path.join(HOME, ".claude", "prlaunch-ok")
CLEANUP_SWEEP = os.path.join(HOME, ".claude", "hooks", "cleanup-sweep.py")
CR_PARITY = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "..", "hooks", "cr-parity.py")
LINEAR_CLIENT = os.path.join(os.path.dirname(os.path.realpath(__file__)), "..", "done-without-evidence",
                             "done_without_evidence.py")
PR_CACHE = os.path.join(HOME, ".claude", "scorecard-pr-commits.jsonl")
SIZE_LIMIT = 300  # trim-check.sh's LIMIT: a PR this big is trimmed before review
# Bare "review" would also match build commits for a feature that is named Review.
# A trim commit is never a review commit, even when its headline names the review it trims.
REVIEW_COMMIT = re.compile(r"(?i)^(?!.*\btrim)(?=.*(?:(?-i:\bCR\b)|coderabbit|\b(deep|codex|re)[- ]review"
                           r"|review( fix| round| pass| r\d|\)| findings)|fix\(review))")
PR_REF = re.compile(r"(?:([\w.-]+)/)?([\w.-]+)#(\d+)")
PR_COMMITS_QUERY = """
query($o: String!, $r: String!, $n: Int!, $after: String) {
  repository(owner: $o, name: $r) { pullRequest(number: $n) {
    headRefName additions deletions
    commits(first: 100, after: $after) {
      nodes { commit { messageHeadline additions deletions parents { totalCount } } }
      pageInfo { hasNextPage endCursor }
    }
  } }
}
"""
DRIVERS = ("execute", "orchestrate", "bulldozer", "manual")
STALE_OPS_DAYS = 14
STALE_OPS_MAX_PAGES = 20
STALE_OPS_QUERY = """
query($cutoff: DateTimeOrDuration!, $after: String) {
  issues(first: 250, after: $after, filter: {
    title: {startsWith: "Ops:"},
    state: {type: {nin: ["completed", "canceled", "duplicate"]}},
    updatedAt: {lt: $cutoff}
  }) {
    nodes { id }
    pageInfo { hasNextPage endCursor }
  }
}
"""


# --------------------------------------------------------------------------
# Pure parsing + aggregation (unit-tested; no gh / clock / network)
# --------------------------------------------------------------------------
def parse_ledger(path):
    """Read a JSONL ledger into a list of dicts.

    Tolerates an absent file (→ []) and partial/corrupt lines (skipped), so a
    half-written record from a crashed run never breaks the report.
    """
    recs = []
    try:
        with open(path) as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    recs.append(obj)
    except (FileNotFoundError, OSError):
        return []
    return recs


def parse_ts(rec):
    """Return the record's `ts` as an aware UTC datetime, or None if unusable."""
    ts = rec.get("ts")
    if not isinstance(ts, str):
        return None
    try:
        return datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def classify(rec):
    """Map a record to its producing skill.

    babysit/prlaunch/wrapup records carry an explicit `skill`. Bulldozer appends
    the raw worker RESULT_JSON, which has no `skill` field of its own; its call
    site exports LEDGER_SKILL=bulldozer so ledger-append.sh stamps one, but rows
    written before that stamp existed have no `skill` at all and are still
    identified structurally from a `status` in the shipped/resolved/failed set.
    Keep BOTH paths: dropping the structural fallback would silently reclassify
    every historical bulldozer row as "unknown" and make window-over-window
    comparisons lie.
    """
    skill = rec.get("skill")
    if skill in ("babysit", "prlaunch", "wrapup", "bulldozer"):
        return skill
    if rec.get("status") in ("shipped", "resolved", "failed"):
        return "bulldozer"
    return "unknown"


def split_windows(records, now, days):
    """Partition records into (current, prior) equal windows by `ts`.

    current = (now-days, now]; prior = (now-2*days, now-days]. Records without a
    parseable ts belong to neither.
    """
    cur_start = now - timedelta(days=days)
    prev_start = now - timedelta(days=2 * days)
    cur, prev = [], []
    for r in records:
        ts = parse_ts(r)
        if ts is None:
            continue
        if cur_start < ts <= now:
            cur.append(r)
        elif prev_start < ts <= cur_start:
            prev.append(r)
    return cur, prev


def _int(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def aggregate(records):
    """Aggregate one window's records into a metrics dict. Pure."""
    agg = {
        "bulldozer": {"shipped": 0, "resolved": 0, "failed": 0, "shipped_prs": []},
        "babysit": {"sweeps": 0, "bumps": 0, "fixes": 0, "red_ci": 0},
        "prlaunch": {"units": 0, "cr_cli_skipped": 0, "outcome_na": 0, "prlaunch_skip": 0, "ratchets_unrun": 0,
                     "ratchets_tracked": 0},
        "drivers": dict.fromkeys(DRIVERS + ("untagged",), 0),
        "wrapup": {"events": 0, "cleanup_depths": []},
        # Filled by escape_windows(): escapes bucket by a branch's FIRST
        # deep-review, which needs the whole ledger, not one window's records.
        "escapes": empty_escapes(),
        # The PR keys are filled by pr_size() in main(): they need GitHub.
        "size": {"trims": 0, "lines_cut": 0, "median_cut": 0, "merged": 0, "read": 0, "growth_pct": 0,
                 "shrank_pct": 0, "untrimmed": 0, "untrimmed_refs": []},
    }
    cuts = []
    for r in records:
        kind = classify(r)
        if kind == "bulldozer":
            st = r.get("status")
            if st in ("shipped", "resolved", "failed"):
                agg["bulldozer"][st] += 1
            if st == "shipped":
                repo, pr = r.get("repo"), r.get("pr")
                if repo and pr is not None:
                    agg["bulldozer"]["shipped_prs"].append(
                        {"repo": repo, "pr": pr, "ticket": r.get("ticket")}
                    )
        elif kind == "babysit":
            if r.get("event") == "sweep":
                agg["babysit"]["sweeps"] += 1
                agg["babysit"]["bumps"] += _int(r.get("bumps"))
                agg["babysit"]["fixes"] += _int(r.get("fixes"))
                agg["babysit"]["red_ci"] += _int(r.get("red_ci"))
        elif kind == "prlaunch":
            if r.get("event") == "unit":
                gates = r.get("gates") or {}
                if not isinstance(gates, dict):
                    continue  # malformed unit record — skip, keep scoring the rest
                agg["prlaunch"]["units"] += 1
                driver = r.get("driver")
                agg["drivers"][driver if driver in DRIVERS else "untagged"] += 1
                cr = gates.get("cr_cli")
                if isinstance(cr, str) and cr not in ("clean", ""):
                    agg["prlaunch"]["cr_cli_skipped"] += 1
                oe = gates.get("outcome_eval")
                if isinstance(oe, str) and oe.startswith("na"):
                    agg["prlaunch"]["outcome_na"] += 1
                if gates.get("prlaunch_skip") is True:
                    agg["prlaunch"]["prlaunch_skip"] += 1
                # PRlaunch's invariants gate records these without blocking.
                # A unit from before the gate (or with no status) is untracked, not a 0.
                iv = gates.get("invariants_ratchets")
                if isinstance(iv, str) and iv not in ("", "missing"):
                    agg["prlaunch"]["ratchets_tracked"] += 1
                if iv in ("NOT RUNNABLE", "TIMED OUT"):
                    agg["prlaunch"]["ratchets_unrun"] += 1
            elif r.get("event") == "trim" and not r.get("skipped"):
                cuts.append(_int(r.get("filtered_before")) - _int(r.get("filtered_after")))
        elif kind == "wrapup":
            if r.get("event") == "cleanup_depth":
                agg["wrapup"]["events"] += 1
                agg["wrapup"]["cleanup_depths"].append(_int(r.get("count")))
    if cuts:
        agg["size"].update(trims=len(cuts), lines_cut=sum(cuts), median_cut=round(statistics.median(cuts)))
    return agg


def merged_prs(records, default_owner=None):
    """The (owner/name, n) PRs babysit's `merge_deploy` rows in this window say it
    merged, lowercased. An entry can hold several refs ("a#1,b#2"). A bare repo
    name resolves against `default_owner`; with none it is left out, never guessed."""
    return sorted({(("%s/%s" % (owner or default_owner, name)).lower(), int(n))
                   for r in records if classify(r) == "babysit" and r.get("event") == "merge_deploy"
                   for p in r.get("prs") or [] for owner, name, n in PR_REF.findall(str(p))
                   if owner or default_owner})


def pr_size(prs, records):
    """PR-size keys for one window. `prs` maps each merged (repo, n) to its GitHub
    {head, raw, commits: [[headline, additions, deletions, parents]]}, or None if
    unread; `records` is the whole ledger. As trim-check.sh's gate does, any trim
    row counts (skipped too) and size is the largest review_round filtered count,
    else GitHub's raw count."""
    trimmed, filtered = set(), {}
    for r in records:
        # No owner: trim rows only ever carry the bare repo name (prlaunch-gate.sh path --repo).
        key = (str(r.get("repo")).split("/")[-1].lower(), r.get("branch"))
        if classify(r) == "prlaunch" and r.get("event") == "trim":
            trimmed.add(key)
        elif classify(r) == "prlaunch" and r.get("event") == "review_round" and "lines_filtered" in r:
            filtered[key] = max(filtered.get(key, 0), _int(r.get("lines_filtered")))
    build = review = fixes = shrank = 0
    untrimmed = []
    for (repo, n), pr in prs.items():
        if pr is None:
            continue
        for headline, add, dele, parents in pr["commits"]:
            if parents > 1:
                continue
            if REVIEW_COMMIT.search(headline):
                review += add - dele
                fixes += 1
                shrank += dele > add
            else:
                build += add - dele
        key = (repo.split("/")[-1], pr["head"])
        if filtered.get(key, pr["raw"]) >= SIZE_LIMIT and key not in trimmed:
            untrimmed.append("%s#%d" % (repo.split("/")[-1], n))
    return {"merged": len(prs), "read": sum(p is not None for p in prs.values()), "untrimmed": len(untrimmed),
            "untrimmed_refs": untrimmed,
            "growth_pct": round(100.0 * review / build, 1) if build > 0 else None,
            "shrank_pct": round(100.0 * shrank / fixes, 1) if fixes else None}


ESCAPE_KEYS = ("deep_reviewed", "covered", "coverage_pct", "escape_branch_pct", "major_per_100",
               "other")


def empty_escapes(error=None):
    """Zeroed escape metrics; `error` set means cr-parity failed, not an empty ledger."""
    return dict({k: 0 for k in ESCAPE_KEYS}, classes={}, error=error)


def escape_windows(records, now, days):
    """(current, prior) deep-review escape metrics, as ints for flag_regressions.

    Branches are bucketed by their first deep-review. Each window is computed
    from the ledger as it stood at that window's end, so both windows get the
    same observation lag for CR to run; otherwise the prior window would see a
    full extra window of late CR runs and the current one would always look
    less covered. Rates are over CR-covered branches; a deep-reviewed branch CR
    never ran on is unknown (cr-parity.py's coverage discipline), hence
    coverage is a metric.
    """
    try:
        spec = importlib.util.spec_from_file_location("cr_parity", CR_PARITY)
        cp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cp)
        stamped = [(parse_ts(r), r) for r in records if isinstance(r, dict)]
        windows = []
        for s, e in ((now - timedelta(days=days), now),
                     (now - timedelta(days=2 * days), now - timedelta(days=days))):
            seen = [r for ts, r in stamped if ts is not None and ts <= e]
            windows.append(cp.window(cp.branches(seen), s, e))
    except Exception as e:  # a missing/broken cr-parity.py or malformed row must not sink the whole scorecard
        print("scorecard: escapes section skipped (%s): %s" % (CR_PARITY, e), file=sys.stderr)
        err = " ".join(("%s: %s" % (type(e).__name__, e)).split()).replace("|", "/")
        return empty_escapes(err), empty_escapes(err)

    def pct(x):
        return 0 if x is None else int(round(x * 100))

    out = []
    for w in windows:
        classes = w["classes"]
        out.append({
            "deep_reviewed": w["deep_reviewed"],
            "covered": w["covered"],
            "coverage_pct": pct(w["coverage_pct"]),
            "escape_branch_pct": pct(w["with_escape_pct"]),
            "major_per_100": pct(w["major_per_branch"]),
            "other": classes.pop("other", 0),
            "classes": dict(classes),
        })
    return out[0], out[1]


# 'up' = higher is better (regress when it drops >20%);
# 'down' = higher is worse (regress when it rises >20%).
REGRESSION_CHECKS = [
    ("bulldozer shipped", ("bulldozer", "shipped"), "up"),
    ("bulldozer failed", ("bulldozer", "failed"), "down"),
    ("babysit fixes", ("babysit", "fixes"), "up"),
    ("babysit red_ci", ("babysit", "red_ci"), "down"),
    ("prlaunch cr_cli skips", ("prlaunch", "cr_cli_skipped"), "down"),
    ("prlaunch PRLAUNCH_SKIP", ("prlaunch", "prlaunch_skip"), "down"),
    ("prlaunch ratchets not run", ("prlaunch", "ratchets_unrun"), "down"),
    ("CR coverage of deep-reviewed branches %", ("escapes", "coverage_pct"), "up"),
    ("deep-review branches w/ escape %", ("escapes", "escape_branch_pct"), "down"),
    ("deep-review major+ escapes per 100 branches", ("escapes", "major_per_100"), "down"),
]


def flag_regressions(cur_agg, prev_agg):
    """Return human strings for metrics that regressed >20% window-over-window.

    A metric with no prior baseline (prev == 0, or the section absent) is never
    flagged.
    """
    flags = []
    for name, (section, key), better in REGRESSION_CHECKS:
        cur = cur_agg.get(section, {}).get(key, 0)
        prev = prev_agg.get(section, {}).get(key, 0)
        if prev == 0:
            continue
        change = (cur - prev) / prev * 100.0
        if better == "up" and change < -20.0:
            flags.append("%s down %.0f%% (%d→%d)" % (name, abs(change), prev, cur))
        elif better == "down" and change > 20.0:
            flags.append("%s up %.0f%% (%d→%d)" % (name, change, prev, cur))
    return flags


def section_has_data(cur_agg, prev_agg, section, keys):
    """True if any of `keys` is nonzero in either window (else: no data yet)."""
    return any(cur_agg[section][k] or prev_agg[section][k] for k in keys)


# --------------------------------------------------------------------------
# Live enrichment (gh / cleanup-sweep / orphan scan) — skipped by --no-gh
# --------------------------------------------------------------------------
def default_gh_runner(repo, pr, owner=None):
    """Return the PR state (OPEN/MERGED/CLOSED) via `gh pr view`, retry-on-empty.

    A bare repo name (no `owner/`) resolves against `owner`; with no owner it
    returns None (counted as unknown) rather than guessing one.

    An empty response is a transient throttle, not a closed PR (mirrors babysit's
    convention), so retry >=3 before giving up. Returns None on failure.
    """
    if "/" in str(repo):
        full = str(repo)
    elif owner:
        full = "%s/%s" % (owner, repo)
    else:
        return None
    for attempt in range(3):
        try:
            out = subprocess.run(
                ["gh", "pr", "view", str(pr), "-R", full, "--json", "state", "-q", ".state"],
                capture_output=True, text=True, timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        state = out.stdout.strip()
        if state:
            return state
        if attempt < 2:
            time.sleep(1.0)
    return None


def enrich_pr_states(shipped_prs, runner):
    """Bucket shipped PRs into merged / open / closed_unmerged / unknown."""
    counts = {"merged": 0, "open": 0, "closed_unmerged": 0, "unknown": 0}
    for ref in shipped_prs:
        state = runner(ref["repo"], ref["pr"])
        if state == "MERGED":
            counts["merged"] += 1
        elif state == "OPEN":
            counts["open"] += 1
        elif state == "CLOSED":
            counts["closed_unmerged"] += 1
        else:
            counts["unknown"] += 1
    return counts


def fetch_pr(repo, n):
    """One merged PR's head branch, raw size and per-commit counts, or None.
    One PR per request: GraphQL 502s on a busy repo when a page holds several."""
    owner, name = repo.split("/", 1)
    pr, after = None, None
    while True:
        cmd = ["gh", "api", "graphql", "-f", "query=" + PR_COMMITS_QUERY, "-f", "o=" + owner,
               "-f", "r=" + name, "-F", "n=%d" % n] + (["-f", "after=" + after] if after else [])
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
            page = json.loads(out.stdout)["data"]["repository"]["pullRequest"]
            if page is None:
                return None
            commits = [[c["commit"]["messageHeadline"], c["commit"]["additions"], c["commit"]["deletions"],
                        c["commit"]["parents"]["totalCount"]] for c in page["commits"]["nodes"]]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as e:
            print("scorecard: %s#%d unread: %r" % (repo, n, e), file=sys.stderr)
            return None
        pr = pr or {"head": page["headRefName"], "raw": page["additions"] + page["deletions"], "commits": []}
        pr["commits"] += commits
        cursor = page["commits"]["pageInfo"]["endCursor"]
        if not page["commits"]["pageInfo"]["hasNextPage"]:
            return pr
        if not cursor or cursor == after:  # refetching would loop forever; a partial read is not cached
            print("scorecard: %s#%d unread: bad commits cursor %r" % (repo, n, cursor), file=sys.stderr)
            return None
        after = cursor


def read_prs(refs, cache_path):
    """fetch_pr for each ref, through an append-only JSONL cache ({key: pr} per
    line), written per read so a killed run resumes."""
    cache = {}
    for d in parse_ledger(cache_path):
        cache.update(d)
    out = {}
    for repo, n in refs:
        key = "%s#%d" % (repo, n)
        if key not in cache:
            cache[key] = fetch_pr(repo, n)
            if cache[key] is not None:
                try:
                    with open(cache_path, "a") as fh:
                        fh.write("\n" + json.dumps({key: cache[key]}))  # newline first: a cut-off write never joins the next
                except OSError as e:
                    print("scorecard: %s not cached: %r" % (key, e), file=sys.stderr)
        out[(repo, n)] = cache[key]
    return out


def cleanup_depth():
    """Current cleanup-queue depth via cleanup-sweep.py --count (None on error)."""
    try:
        out = subprocess.run(
            ["python3", CLEANUP_SWEEP, "--count"],
            capture_output=True, text=True, timeout=30,
        )
        return int(out.stdout.strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def stale_ops_count(now, gql=None):
    """Open `Ops:` tickets with no update in STALE_OPS_DAYS, or None if unknown.

    A failed query is None, never 0: a Linear outage must not read as a clean
    board. done_without_evidence.gql() die()s on any Linear error, hence SystemExit.
    """
    cutoff = (now - timedelta(days=STALE_OPS_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        if gql is None:
            spec = importlib.util.spec_from_file_location("done_without_evidence", LINEAR_CLIENT)
            client = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(client)
            gql = client.gql
        total, after = 0, None
        for _ in range(STALE_OPS_MAX_PAGES):
            issues = gql(STALE_OPS_QUERY, {"cutoff": cutoff, "after": after})["issues"]
            total += len(issues["nodes"])
            if not issues["pageInfo"]["hasNextPage"]:
                return total
            after = issues["pageInfo"]["endCursor"]
        print("scorecard: stale Ops count gave up after %d pages" % STALE_OPS_MAX_PAGES, file=sys.stderr)
    except (Exception, SystemExit) as e:
        print("scorecard: stale Ops count unavailable: %r" % (e,), file=sys.stderr)
    return None


def orphan_markers(now, older_than_days=7):
    """Count prlaunch-ok ledgers/markers whose mtime is older than N days."""
    if not os.path.isdir(PRLAUNCH_OK):
        return 0
    cutoff = now.timestamp() - older_than_days * 86400
    n = 0
    for name in os.listdir(PRLAUNCH_OK):
        p = os.path.join(PRLAUNCH_OK, name)
        try:
            if os.path.isfile(p) and os.path.getmtime(p) < cutoff:
                n += 1
        except OSError:
            continue
    return n


# --------------------------------------------------------------------------
# Rendering
# --------------------------------------------------------------------------
def _delta(prev, cur, better):
    if prev == 0 and cur == 0:
        return "—"
    if prev == 0:
        return "new"
    change = (cur - prev) / abs(prev) * 100.0
    warn = ""
    if (better == "up" and change < -20) or (better == "down" and change > 20):
        warn = " ⚠"
    sign = "+" if change >= 0 else ""
    return "%s%.0f%%%s" % (sign, change, warn)


def render(cur_agg, prev_agg, pr_states, cleanup, orphans, days, flags, now, stale_ops="_skipped (--no-gh)_"):
    """Render the full markdown report. `stale_ops` None means the count is unknown."""
    out = []
    out.append("## Automation scorecard — last %dd vs prior %dd" % (days, days))
    out.append("_generated %s_" % now.strftime("%Y-%m-%d %H:%MZ"))
    out.append("")
    out.append("| Area | Metric | This | Prior | Δ |")
    out.append("|---|---|--:|--:|--:|")

    def row(area, metric, section, key, better, tracked=None):
        """A None metric, or a window whose `tracked` count is 0, shows "—", not 0."""
        cur, prev = cur_agg[section][key], prev_agg[section][key]
        shown = ["%s" % v if v is not None and (tracked is None or agg[section].get(tracked)) else "—"
                 for v, agg in ((cur, cur_agg), (prev, prev_agg))]
        delta = "—" if "—" in shown else _delta(prev, cur, better)
        out.append("| %s | %s | %s | %s | %s |" % (area, metric, shown[0], shown[1], delta))

    def note(area, text):
        out.append("| %s | %s |  |  |  |" % (area, text))

    # Bulldozer -----------------------------------------------------------
    if section_has_data(cur_agg, prev_agg, "bulldozer", ("shipped", "resolved", "failed")):
        row("Bulldozer", "shipped", "bulldozer", "shipped", "up")
        row("Bulldozer", "resolved (no PR)", "bulldozer", "resolved", "flat")
        row("Bulldozer", "failed", "bulldozer", "failed", "down")
        if pr_states is None:
            note("Bulldozer", "shipped-PR outcomes: _skipped (--no-gh)_")
        else:
            note("Bulldozer", "shipped-PR outcomes: merged %d · still-open %d · closed-unmerged %d · unknown %d"
                 % (pr_states["merged"], pr_states["open"], pr_states["closed_unmerged"], pr_states["unknown"]))
    else:
        note("Bulldozer", "_no data yet — ledger empty_")

    # Babysit -------------------------------------------------------------
    if section_has_data(cur_agg, prev_agg, "babysit", ("sweeps", "bumps", "fixes", "red_ci")):
        row("Babysit", "sweeps", "babysit", "sweeps", "flat")
        row("Babysit", "bumps", "babysit", "bumps", "flat")
        row("Babysit", "fixes applied", "babysit", "fixes", "up")
        row("Babysit", "red CI seen", "babysit", "red_ci", "down")
    else:
        note("Babysit", "_no data yet — ledger empty_")

    # PRlaunch ------------------------------------------------------------
    if section_has_data(cur_agg, prev_agg, "prlaunch", ("units", "cr_cli_skipped", "outcome_na", "prlaunch_skip")):
        row("PRlaunch", "units shipped", "prlaunch", "units", "up")
        row("PRlaunch", "cr_cli skipped", "prlaunch", "cr_cli_skipped", "down")
        row("PRlaunch", "outcome_eval N/A", "prlaunch", "outcome_na", "flat")
        row("PRlaunch", "PRLAUNCH_SKIP used", "prlaunch", "prlaunch_skip", "down")
        row("PRlaunch", "ratchets not run (Phase 1.5)", "prlaunch", "ratchets_unrun", "down", "ratchets_tracked")
    else:
        note("PRlaunch", "_no data yet — ledger empty_")

    # /execute ------------------------------------------------------------
    if section_has_data(cur_agg, prev_agg, "drivers", DRIVERS + ("untagged",)):
        row("/execute", "units shipped (driver=execute)", "drivers", "execute", "flat")
        d = cur_agg["drivers"]
        note("/execute", "PRlaunch units by driver: %s. Untagged rows predate the driver field or named none, "
             "so the /execute count is a floor while untagged is above 0"
             % " · ".join("%s %d" % (k, d[k]) for k in DRIVERS + ("untagged",)))
    else:
        note("/execute", "_no data yet — ledger empty_")

    # Deep-review escapes -------------------------------------------------
    if cur_agg["escapes"].get("error"):
        note("Deep-review escapes", "_skipped — cr-parity.py failed: %s_" % cur_agg["escapes"]["error"])
    elif section_has_data(cur_agg, prev_agg, "escapes", ("deep_reviewed",)):
        e = cur_agg["escapes"]
        row("Deep-review escapes", "CR coverage of deep-reviewed branches %", "escapes", "coverage_pct", "up")
        row("Deep-review escapes", "branches w/ escape %", "escapes", "escape_branch_pct", "down")
        row("Deep-review escapes", "major+ escapes per 100 branches", "escapes", "major_per_100", "down")
        note("Deep-review escapes", "%d of %d deep-reviewed branches CR-covered; %d unknown (no CR run, excluded)"
             % (e["covered"], e["deep_reviewed"], e["deep_reviewed"] - e["covered"]))
        top = sorted(e["classes"].items(), key=lambda kv: (-kv[1], kv[0]))[:5]
        note("Deep-review escapes", "major+ miss classes: %s · other %d — full table: `hooks/cr-parity.py`"
             % (", ".join("%s %d" % kv for kv in top) or "none", e["other"]))
    else:
        note("Deep-review escapes", "_no data yet — ledger empty_")

    # PR size -------------------------------------------------------------
    s = cur_agg["size"]
    row("PR size", "lines review added, % of build lines (target ≤10)", "size", "growth_pct", "down", "read")
    row("PR size", "review commits that made the PR smaller, % (target ≥25)", "size", "shrank_pct", "up", "read")
    row("PR size", "trims run", "size", "trims", "flat")
    row("PR size", "lines cut by trims", "size", "lines_cut", "up")
    row("PR size", "median cut per trim", "size", "median_cut", "up", "trims")
    row("PR size", "PRs merged at %d+ lines with no trim (target 0)" % SIZE_LIMIT, "size", "untrimmed", "down",
        "read")
    if pr_states is None:
        note("PR size", "merged-PR numbers: _skipped (--no-gh)_")
    else:
        refs = s["untrimmed_refs"]
        note("PR size", "%d of %d PRs babysit merged read from GitHub (merge commits excluded, review commits "
             "by headline). No trim: %s" % (s["read"], s["merged"], ", ".join(refs[:15]) or "none")
             + (" +%d more" % (len(refs) - 15) if len(refs) > 15 else "")
             + ("; %d bare-name PR(s) left out: set --gh-owner" % s["unresolved"] if s.get("unresolved") else ""))

    # Housekeeping --------------------------------------------------------
    note("Housekeeping", "cleanup queue depth now: %s" % ("n/a" if cleanup is None else cleanup))
    note("Housekeeping", "prlaunch-ok orphans >7d: %d" % orphans)
    note("Housekeeping", "stale open Ops tickets (no update in %dd): %s"
         % (STALE_OPS_DAYS, "n/a" if stale_ops is None else stale_ops))

    # Verdict -------------------------------------------------------------
    any_data = (
        section_has_data(cur_agg, prev_agg, "bulldozer", ("shipped", "resolved", "failed"))
        or section_has_data(cur_agg, prev_agg, "babysit", ("sweeps", "bumps", "fixes", "red_ci"))
        or section_has_data(cur_agg, prev_agg, "prlaunch", ("units", "cr_cli_skipped", "outcome_na", "prlaunch_skip"))
        or section_has_data(cur_agg, prev_agg, "escapes", ("deep_reviewed",))
    )
    out.append("")
    if not any_data:
        out.append("**Verdict:** no data yet — the automation ledger is empty for both windows. "
                   "The fleet either hasn't run or predates the ledger; nothing to grade.")
    elif flags:
        out.append("**Verdict:** ⚠ %d metric(s) regressed >20%% window-over-window: %s. "
                   "Investigate before the next batch."
                   % (len(flags), "; ".join(flags)))
    else:
        out.append("**Verdict:** fleet healthy — no tracked metric regressed >20% window-over-window. "
                   "Shipping, sweeping, and gate integrity are holding steady.")
    return "\n".join(out)


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Automation fleet scorecard.")
    ap.add_argument("--days", type=int, default=7, help="window size in days (default 7)")
    ap.add_argument("--no-gh", action="store_true",
                    help="skip live gh PR-state enrichment and the Linear stale-Ops count")
    ap.add_argument("--gh-owner", default=os.environ.get("SCORECARD_GH_OWNER"),
                    help="GitHub owner for ledger rows that record a bare repo name "
                         "(default $SCORECARD_GH_OWNER; unset → those PRs count as unknown, and the "
                         "PR size section leaves them out and says how many)")
    ap.add_argument("--ledger", default=LEDGER, help="ledger path (default ~/.claude/automation-ledger.jsonl)")
    ap.add_argument("--pr-cache", default=PR_CACHE, help="merged-PR commit cache (default %(default)s)")
    ap.add_argument("--now", default=None, help="override 'now' as ISO8601 UTC (testing)")
    args = ap.parse_args(argv)

    now = datetime.now(timezone.utc)
    if args.now:
        override = parse_ts({"ts": args.now})
        if override is not None:
            now = override

    records = parse_ledger(args.ledger)
    cur, prev = split_windows(records, now, args.days)
    cur_agg, prev_agg = aggregate(cur), aggregate(prev)
    cur_agg["escapes"], prev_agg["escapes"] = escape_windows(records, now, args.days)

    pr_states = None
    if not args.no_gh:
        pr_states = enrich_pr_states(
            cur_agg["bulldozer"]["shipped_prs"],
            lambda repo, pr: default_gh_runner(repo, pr, args.gh_owner),
        )
        for window, agg in ((cur, cur_agg), (prev, prev_agg)):
            agg["size"].update(pr_size(read_prs(merged_prs(window, args.gh_owner), args.pr_cache), records))
            if not args.gh_owner:
                agg["size"]["unresolved"] = len(merged_prs(window, "?")) - len(merged_prs(window))

    cleanup = cleanup_depth()
    orphans = orphan_markers(now)
    flags = flag_regressions(cur_agg, prev_agg)

    kwargs = {} if args.no_gh else {"stale_ops": stale_ops_count(now)}
    print(render(cur_agg, prev_agg, pr_states, cleanup, orphans, args.days, flags, now, **kwargs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
