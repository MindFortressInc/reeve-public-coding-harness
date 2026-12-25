#!/usr/bin/env python3
"""The parity scoreboard: per-class deep-review miss rate against CodeRabbit.

PRlaunch runs deep-review first and requires it clean before the CodeRabbit CLI
runs, so a CR CLI finding recorded on a branch AFTER that branch's first
deep-review is a miss by construction. Both gates write `gate_findings` rows to
the automation ledger (PRlaunch records deep-review's side too), so the miss set
AND the matched set are now computable from one file:

  branch   (repo with worktree suffixes folded unless --sizes names the
           suffixed repo itself, branch)
  t0       the branch's first deep_review row
  caught   deep_review findings on the branch
  escape   cr_cli findings with ts >= t0
           both deduped by (file, title[:80]) across runs, a run's own distinct
           findings (file, line, full title) all kept; smoke rows excluded

Coverage discipline: a deep-reviewed branch with no CR run at or
after t0 is UNKNOWN, not clean, and is excluded from every rate; the coverage is
printed on every run because a rate over a shrinking denominator looks like
improvement. Clean CR runs are ledgered (findings_count 0), so "no cr_cli row"
really means CR never ran.

An escape is every CR finding at/after t0; nothing is subtracted for what
deep-review already flagged, because the two tools title findings differently.
So a deep-review finding that was waived or ticketed rather than fixed, and
that CR then re-flags, counts as a miss. That is deliberate: it was not fixed.

Classes are deterministic keyword/path rules seeded from a hand-labelled set of
372 major+ escapes (2026-10-16); first match wins and the rest land in an
explicit `other` bucket whose size is reported. No LLM, no network.

Size and driver. `s1` rates count only the FIRST cr_cli gate stamp
at/after t0, next to the every-stamp rate. That is NOT the first CR run: PRlaunch
stamps cr_cli once, after its CR loop, so one stamp holds every CR round before
it, at the final head. No ledger row records a single CR run. Each branch is bucketed by changed lines (<200, 200-799,
800-2000, >2000) on one basis, never mixed:
  raw       GitHub additions+deletions of the PR, from the --sizes cache only.
            The historical baseline is raw. The lines_raw prlaunch-gate.sh
            stamps (kept as stamp_raw) is a different measurement, taken at
            review time against a resolved base, so it never fills this.
  filtered  lines_filtered prlaunch-gate.sh stamps on the branch's first
            deep_review gate_findings row (hooks/review-size.sh: lockfiles,
            generated and vendored files out). Only rows stamped since that field
            existed.
A branch with no size on the chosen basis is `unknown`. History comes from the
optional --sizes cache (hooks/cr-parity-sizes.py fills it from `gh pr list`; this
script never touches the network). The driver is the gate rows' `driver`, else
the PRlaunch unit row joined through the cache's PR number, else `unknown`.
A branch name a later cached PR reused, with a stamp after the picked PR opened,
is left out of both tables (gate rows carry no PR number to split the stamps).

    hooks/cr-parity.py                       # weekly trend + repo x class table
    hooks/cr-parity.py --since 2026-09-01 --json
    hooks/cr-parity.py --sizes ~/.claude/cr-parity-sizes.json --eras 2026-11-01
"""
import argparse
import collections
import datetime
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
_spec = importlib.util.spec_from_file_location(
    "scorecard_for_cr_parity", os.path.join(HERE, "..", "skills", "scorecard", "scorecard.py"))
_scorecard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_scorecard)
parse_ledger, parse_ts, LEDGER = _scorecard.parse_ledger, _scorecard.parse_ts, _scorecard.LEDGER

MAJOR_PLUS = ("critical", "major", "high")
SEV_RANK = {"critical": 3, "major": 2, "high": 2, "medium": 1}  # anything else is 0
WORKTREE_SUFFIX = re.compile(r"(\.dev-\d+|-dev\d+)$")
TITLE_KEY = 80

# (class, path regex, title regex): a finding matches if either matches. Order
# is precedence: the specific trust/data classes before the broad mechanical
# ones, and logic/contract last because its vocabulary is the most generic.
RULES = [
    ("secret_pii_consent", None,
     r"secret|credential|api[ _-]?key|password|\bpii\b|redact|plaintext|consent|opt[- ]?out|"
     r"unsubscribe|gdpr|tcpa|ghsa|\bcve\b|vulnerab|scrub|(email|phone|token)s?\b.*\b(log|expos|leak)"),
    ("authz_trust", None,
     r"\bauth|permission|tenant|cross[- ]?(org|tenant|account|user)|\borg[_ ]?id\b|\bscope|"
     r"trust|spoof|forg|impersonat|membership|\broles?\b|\badmin|owner|\bidor\b|signature|hmac|"
     r"csrf|ssrf|privilege|access control|bypass|(caller|client|user)[- ]supplied|\borgs?\b|"
     r"organi[sz]ation|scoping|\bmembers?\b|keychain|allowlist|\bgate\b|\bbind"),
    ("migration_backfill", r"(^|/)(alembic|migrations?)/",
     r"migration|backfill|legacy|existing rows|pre-existing (rows|data)|alembic|downgrade|"
     r"schema drift|\bexisting\b|pre-fix|forward[- ]compat|re-?key"),
    ("ci_runner", r"(^|/)\.github/|dockerfile|compose\.ya?ml|(^|/)(ops|deploy|infra|terraform)/",
     r"\bci\b|runner|workflow|deploy|provision|packag|lockfile|\bpip\b|\bnpm\b|docker|"
     r"github actions?|\benv(ironment)?\b|\bprod(uction)?\b|\bhost\b"),
    ("test_fixtures", r"(^|/)tests?/|(^|/)test_[^/]*$|_test\.(py|go)$|\.(test|spec)\.[jt]sx?$|conftest",
     r"\btests?\b|fixture|\bmock|\bassert"),
    ("concurrency_stale", None,
     r"\brace|concurren|\bstale|idempot|double[- ]|twice|duplicate|\block(s|ed|ing)?\b|toctou|"
     r"atomic|in parallel|simultaneous|lost update|dedup|retr(y|ies)|replay|out[- ]of[- ]order|overwr|"
     r"collid|collision|between .* and|mid-run|re-?claim|shallow copy|shared with"),
    ("async_session", None,
     r"\basync|\bawait|event loop|blocking|\bsession|transaction|\bcommit|rollback|\btxn|thread|"
     r"connection|cursor|\bflush"),
    ("error_path", None,
     r"error|exception|\bfail|\braise|swallow|\bexcept\b|release|clean ?up|finally|partial|crash|"
     r"timeout|unhandled|fallback|\bleak|orphan|exit code|non-?zero|\blost\b|cancel|deadline|abort|"
     r"\|\| ?true|starv"),
    ("input_bounds", None,
     r"validat|bound|\blimit|overflow|negative|\bempty|\bnone\b|\bnull|regex|redos|length|\bmax|"
     r"\bmin\b|range|sanitiz|inject|escap|pars(e|ing)|encod|unicode|truncat|whitespace|"
     r"case[- ]?insensitiv|malformed|degenerate|quadratic|backtrack|\boom\b|allocat|metachar|clamp|"
     r"headroom|prefix|exact match|\bzero\b|spaces"),
    ("propagation", None,
     r"sibling|\bcallers?\b|registry|propagat|call ?sites?|also needs?|parity|mirror|out of sync|"
     r"not updated"),
    ("frontend_ui", r"\.(tsx|jsx|css|scss|vue|svelte)$|(^|/)components/",
     r"\bui\b|render|button|modal|dialog|\ba11y|aria|focus|hydrat|layout|tooltip|spinner|toast|"
     r"scroll|keyboard|click"),
    ("house_convention", None,
     r"convention|docstring|naming|claude\.md|\blint|style guide|readme|one[- ]brain|\brule\b|"
     r"swept into|copied"),
    ("domain_specific", None,
     r"\bbill|pric|\brates?\b|credit|invoice|\bpdf|font|margin|video|audio|geocod|\btax|currenc|"
     r"property|payout|stripe|usage|underbill|\btokens?\b|model|catalog|temperature|thinking|refusal|"
     r"budget|spend|cents|\bads?\b|campaign|lien|chapter|scene|grammar|persona|lore|heading|embedding|"
     r"knowledge|interview|prospect|brand"),
    ("logic_contract", None,
     r"contract|mismatch|wrong|incorrect|ignor|invert|off[- ]by[- ]one|never|always|silently|"
     r"instead of|does(n'?t| not) match|returns?\b|should|miss(es|ing)|drops?\b|unused|dead code|"
     r"not (applied|honou?red|respected)|accept|reject|exclud|preserv|honou?r|lacks?\b|omit|skip|"
     r"not recorded|keyed|mis-?classif|fake|treat|default|requir|discard|\bonly\b"),
]
_COMPILED = [(c, re.compile(p) if p else None, re.compile(t)) for c, p, t in RULES]
CLASSES = [c for c, _, _ in RULES] + ["other"]

PARITY_MISS_RATE = 0.05          # the proposed bar's major miss rate
MIN_CLASS_N = 10                 # below this a class's rate is noise
SIZE_BUCKETS = ("<200", "200-799", "800-2000", ">2000", "unknown")
DEFAULT_ERAS = ""                # no cut: one era, "all"; pass --eras to compare periods


def size_bucket(n):
    if not isinstance(n, int) or isinstance(n, bool):
        return "unknown"
    return "<200" if n < 200 else "200-799" if n < 800 else "800-2000" if n <= 2000 else ">2000"


# Repo names the --sizes cache holds (cache_key spelling), set by know_repos().
KNOWN_REPOS = frozenset()


def know_repos(cache):
    """Tell norm_repo which names are real repos: call it with the --sizes cache
    before branches() so every join folds the same way."""
    global KNOWN_REPOS
    KNOWN_REPOS = frozenset(cache_key(k) for k in (cache or {}))


def norm_repo(repo):
    """A ledger label with a worktree suffix folded onto its repo. A label the
    --sizes cache names exactly (case-insensitive) is that repo and keeps its
    name, so a real `widget-dev42` never folds onto `widget`: the gate writer
    takes the name from the origin URL, and only a legacy label written from a
    worktree directory carries a suffix."""
    s = str(repo or "")
    return s if cache_key(s) in KNOWN_REPOS else WORKTREE_SUFFIX.sub("", s)


def cache_key(repo):
    """A --sizes cache key as hooks/cr-parity-sizes.py writes it: the bare
    GitHub name, lowercased (names are case-insensitive). No worktree fold: a
    real repo may be named widget-dev42."""
    return str(repo or "").split("/")[-1].lower()


def repo_key(repo):
    """A ledger label's join key into the cache: worktree suffix folded, then cache_key."""
    return cache_key(norm_repo(str(repo or "").split("/")[-1]))


def norm_sev(s):
    """`major/minor (recurring)` -> `major`: the first word is the verdict."""
    m = re.match(r"[a-z]+", str(s or "").strip().lower())
    return m.group(0) if m else "unknown"


def major_plus(s):
    return norm_sev(s) in MAJOR_PLUS


def classify(file, title):
    path, text = str(file or "").lower(), str(title or "").lower()
    for cls, p, t in _COMPILED:
        if (p and p.search(path)) or t.search(text):
            return cls
    return "other"


def disposition(d):
    d = str(d or "").strip().lower()
    for k in ("fixed", "waived", "ticket"):
        if d.startswith(k):
            return k
    return "none"


def _is_smoke(f):
    return (str(f.get("title") or "").strip().lower() == "smoke"
            or f.get("disposition") == "waived: smoke test")


def distinct_findings(findings):
    """One run's findings, {(file, line, full title or summary): finding}, smoke
    rows left out. The same identity listed twice is one finding at the highest
    severity it was given, whichever came first."""
    out = {}
    for f in findings if isinstance(findings, list) else []:
        if not isinstance(f, dict) or _is_smoke(f):
            continue
        ident = (str(f.get("file") or ""), str(f.get("line")), str(f.get("title") or f.get("summary") or ""))
        if ident not in out or _sev_rank(f) > _sev_rank(out[ident]):
            out[ident] = f
    return out


def _sev_rank(f):
    return SEV_RANK.get(norm_sev(f.get("severity")), 0)


# Which of (full title, line, major+) must agree for a finding to be an earlier
# run's, strongest evidence first. (): the title prefix alone, re-run wording drift.
SAME_FINDING = ((0, 1), (0, 2), (0,), (1, 2), (1,), (2,), ())


def _dedupe(runs):
    """[(ts, findings)] -> {(file, title[:80], n): finding}, earliest run wins.

    Within one run a finding is distinct as distinct_findings says, so two
    findings sharing a file and a title prefix stay two. Across runs each slot
    of a (file, title[:80]) key takes at most one of a run's findings, matched by
    the strongest evidence first (SAME_FINDING): its own full title before a
    same line, a same line before a same severity class, and only then the
    prefix. A key keeps as many slots as any one run held, so the first stamp's
    count never exceeds every stamp's. A run's findings are taken in sorted
    order, so the order a stamp lists them in never changes which are kept."""
    out, slots = {}, collections.defaultdict(list)  # slots: key -> [(slot, (title, line, major+))]
    for _, findings in sorted(runs, key=lambda r: r[0]):
        # a summary-only finding keys on its summary, never on ""
        todo = [((file, text[:TITLE_KEY]), (text, line, major_plus(f.get("severity"))), f)
                for (file, line, text), f in sorted(distinct_findings(findings).items(), key=lambda x: x[0])]
        taken = set()
        for same in SAME_FINDING:
            left = []
            for key, me, f in todo:
                s = next((s for s, held in slots[key]
                          if s not in taken and all(held[i] == me[i] for i in same)), None)
                if s is None:
                    left.append((key, me, f))
                else:
                    taken.add(s)
            todo = left
        for key, me, f in todo:  # more of this key than any earlier run held
            s = key + (len(slots[key]),)
            slots[key].append((s, me))
            out[s] = f
    return out


def reviewed(r):
    """A gate row that is a review: `record cr_cli --skipped` attests none, even
    with an empty --findings beside it, so it is never a branch's first stamp."""
    return not (r.get("gate") == "cr_cli" and "skipped" in r)


def branches(records):
    """Ledger records -> {(repo, branch): {t0, dr, esc, covered}}.

    t0 is None for a branch CR reviewed but deep-review never stamped: it is
    unknown, counted by coverage(), and never enters a rate.
    """
    runs = collections.defaultdict(lambda: {"deep_review": [], "cr_cli": [], "rows": []})
    spelling = {}  # repo_key -> the first ledger spelling: `Demo` and `demo` rows are one branch
    for r in records:
        gate = r.get("gate")
        if r.get("event") != "gate_findings" or gate not in ("deep_review", "cr_cli") or not reviewed(r):
            continue
        ts, branch = parse_ts(r), r.get("branch")
        if ts is None or not branch or not isinstance(branch, str):
            continue
        name = norm_repo(r.get("repo"))
        g = runs[(spelling.setdefault(repo_key(name), name), branch)]
        g[gate].append((ts, r.get("findings")))
        g["rows"].append((ts, gate != "deep_review", r))
    out = {}
    for key, g in runs.items():
        t0 = min((ts for ts, _ in g["deep_review"]), default=None)
        after = sorted(((ts, fs) for ts, fs in g["cr_cli"] if t0 is not None and ts >= t0),
                       key=lambda r: r[0])
        rows = [r for _, _, r in sorted(g["rows"], key=lambda x: (x[1], x[0]))]
        # A cr_cli stamp before t0 is no review of this branch's deep-reviewed
        # work (another lane, or an earlier PR on the name): never its driver.
        attributable = [r for ts, cr, r in sorted(g["rows"], key=lambda x: (x[1], x[0]))
                        if not cr or (t0 is not None and ts >= t0)]
        out[key] = {"t0": t0, "dr": _dedupe(g["deep_review"]), "esc": _dedupe(after),
                    "last": max((ts for ts, _ in g["deep_review"] + after), default=None),
                    "stamp1": _dedupe(after[:1]), "covered": bool(after),  # esc's identity, so s1 <= every stamp
                    "lines": {"raw": None, "filtered": _first_int(rows, "lines_filtered")},
                    "stamp_raw": _first_int(rows, "lines_raw"),
                    "driver": next((r["driver"] for r in attributable
                                    if isinstance(r.get("driver"), str) and r["driver"]), None),
                    "pr": None}
    return out


def _first_int(rows, key):
    """The first deep_review row's stamp: the size that was reviewed. No stamp
    there (or no deep_review) is unknown, never a later review's size."""
    v = rows[0].get(key) if rows and rows[0].get("gate") == "deep_review" else None
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _pr_num(v):
    s = str(v if v is not None else "").lstrip("#")
    return int(s) if s.isascii() and s.isdigit() else None  # "²".isdigit(), but int() refuses it


def _own_head(p):
    """A fork's PR from a same-named branch is not the reviewed branch's: a
    cross-repository row counts only when its head repo is the row's own repo.
    Rows cached before the head fields existed count."""
    if p.get("isCrossRepository") is not True:
        return True
    owner, head = p.get("headRepositoryOwner"), p.get("headRepository")
    login = owner.get("login") if isinstance(owner, dict) else None
    name = head.get("name") if isinstance(head, dict) else None
    return (all(isinstance(x, str) for x in (login, name, p.get("repo")))
            and f"{login}/{name}".lower() == p["repo"].lower())


def pr_index(cache):
    """{(cache_key, headRefName): [gh pr list rows, by number]} from a --sizes
    cache, forks' same-named branches left out. Look a ledger repo up with
    repo_key()."""
    out = collections.defaultdict(list)
    for repo, prs in (cache or {}).items():
        for p in prs if isinstance(prs, list) else []:
            if isinstance(p, dict) and isinstance(p.get("headRefName"), str) and _own_head(p):
                out[(cache_key(repo), p["headRefName"])].append(p)
    for v in out.values():
        v.sort(key=lambda p: _pr_num(p.get("number")) or 0)
    return dict(out)


def _closed(p):
    """(known, closed at): GitHub's closedAt, null while the PR is open. A row
    cached before closedAt was fetched, or an unreadable one, is unknown."""
    if "closedAt" not in p:
        return False, None
    if not p["closedAt"]:
        return True, None
    closed = parse_ts({"ts": p["closedAt"]})
    return closed is not None, closed


def _seen_open_at(p, t):
    """The cache proves p was open at t: it closed at or after t, or a fetch at
    or after t (fetchedAt) still read it open. A null closedAt read before t
    proves nothing: p may have closed since, and a partial refresh keeps that
    old row."""
    known, closed = _closed(p)
    if not known:
        return False
    if closed is not None:
        return closed >= t
    seen = parse_ts({"ts": p.get("fetchedAt")}) if isinstance(p.get("fetchedAt"), str) else None
    return seen is not None and seen >= t


def pick_pr(prs, t0):
    """The PR a branch's first deep-review belongs to, when the name was reused.
    A PR opened before t0 that the cache proves was still open at t0
    (_seen_open_at) is the one reviewed then: the ledger may hold no stamp from
    before it opened (a PR opened outside PRlaunch, or a row the mirror never
    wrote). With no such PR (one last read open before t0 may have closed since),
    PRlaunch's order decides: it reviews before it opens the PR, so the first PR
    created at/after t0, else the latest created before it. No t0 or no
    createdAt: the newest PR."""
    if not prs:
        return None
    created = [(parse_ts({"ts": p.get("createdAt")}), p) for p in prs]
    if t0 is None or any(c is None for c, _ in created):
        return prs[-1]
    live = [x for x in created if x[0] <= t0 and _seen_open_at(x[1], t0)]
    if live:
        return max(live, key=lambda x: x[0])[1]
    after = [x for x in created if x[0] >= t0]
    return min(after, key=lambda x: x[0])[1] if after else max(created, key=lambda x: x[0])[1]


def _mixed(prs, p, last):
    """A later PR reused the name and a stamp postdates the picked PR's opening:
    that stamp may be the later PR's review, and gate rows carry no PR number to
    split them, so the branch stays out of the per-PR size and driver tables.
    A stamp while the picked PR was still open (_seen_open_at) is its own."""
    opened = parse_ts({"ts": p.get("createdAt")})
    if opened is None or last is None or last <= opened:
        return False
    if _seen_open_at(p, last):  # a push while p is open updates p: that stamp is p's
        return False
    return any((parse_ts({"ts": q.get("createdAt")}) or opened) > opened for q in prs)


def valid_cache(doc):
    return isinstance(doc, dict) and all(isinstance(v, list) for v in doc.values())


def apply_sizes(b, cache, records):
    """Fill the raw size (GitHub's, the only raw source) and PR number from a
    --sizes cache ({repo: [gh pr list rows]}), and the driver from PRlaunch unit
    rows (repo, pr)."""
    by_branch = pr_index(cache)
    unit_driver = {}
    for r in records:
        if r.get("event") == "unit" and r.get("skill") == "prlaunch":
            n = _pr_num(r.get("pr"))
            if n is not None and isinstance(r.get("driver"), str) and r["driver"]:
                unit_driver[(repo_key(r.get("repo")), n)] = r["driver"]
    for key, v in b.items():
        p = pick_pr(by_branch.get((repo_key(key[0]), key[1])), v.get("t0"))
        if p:
            v["mixed"] = _mixed(by_branch.get((repo_key(key[0]), key[1])), p, v.get("last"))
            v["pr"] = _pr_num(p.get("number"))
            a, d = p.get("additions"), p.get("deletions")
            if all(isinstance(x, int) and not isinstance(x, bool) for x in (a, d)):
                v["lines"]["raw"] = a + d
        if not v["driver"]:
            v["driver"] = unit_driver.get((repo_key(key[0]), v["pr"])) if v["pr"] is not None else None
        v["driver"] = v["driver"] or "unknown"
    return b


def _week(dt):
    y, w, _ = dt.isocalendar()
    return f"{y}-W{w:02d}"


def _ratio(a, b):
    return a / b if b else None


def coverage(b, keep=lambda v: True):
    dr = [v for v in b.values() if v["t0"] is not None and keep(v)]
    cov = sum(1 for v in dr if v["covered"])
    return {"deep_reviewed": len(dr), "covered": cov, "coverage_pct": _ratio(cov, len(dr)),
            "cr_only": sum(1 for v in b.values() if v["t0"] is None)}


def _rates(vals):
    """Escape rates over the COVERED branches in `vals` (deep-reviewed ones)."""
    cov = [v for v in vals if v["covered"]]
    esc = [f for v in cov for f in v["esc"].values()]
    disp = collections.Counter(disposition(f.get("disposition")) for f in esc)
    n = len(cov)
    return {
        "deep_reviewed": len(vals),
        "covered": n,
        "coverage_pct": _ratio(n, len(vals)),
        "with_escape_pct": _ratio(sum(1 for v in cov if v["esc"]), n),
        "escapes_per_branch": _ratio(len(esc), n),
        "major_per_branch": _ratio(sum(1 for f in esc if major_plus(f.get("severity"))), n),
        "stamp1_major_per_branch": _ratio(_stamp1_major(cov), n),
        "dr_per_branch": _ratio(sum(len(v["dr"]) for v in cov), n),
        "disposition": {k: disp.get(k, 0) for k in ("fixed", "waived", "ticket", "none")},
    }


def _stamp1_major(vals):
    return sum(1 for v in vals for f in v["stamp1"].values() if major_plus(f.get("severity")))


def parse_eras(spec):
    """'YYYY-MM-DD[,YYYY-MM-DD...]' -> [(label, start, end)], start inclusive; '' -> one era, all."""
    cuts = []
    for part in [p.strip() for p in str(spec or "").split(",") if p.strip()]:
        try:
            d = datetime.datetime.fromisoformat(part)
        except ValueError:
            raise ValueError(f"--eras takes YYYY-MM-DD dates (got {part!r})")
        if d.date().isoformat() != part:
            raise ValueError(f"--eras takes YYYY-MM-DD dates (got {part!r})")
        cuts.append(d.replace(tzinfo=datetime.timezone.utc))
    cuts = sorted(set(cuts))  # a repeated date is one cut, so (era, bucket) stays a unique key
    if not cuts:
        return [("all", None, None)]
    bounds = [None] + cuts + [None]
    out = []
    for lo, hi in zip(bounds, bounds[1:]):
        label = (f"<{hi.date()}" if lo is None else f">={lo.date()}" if hi is None
                 else f"{lo.date()}..<{hi.date()}")
        out.append((label, lo, hi))
    return out


def _era(t0, eras):
    return next((lbl for lbl, lo, hi in eras if (lo is None or t0 >= lo) and (hi is None or t0 < hi)),
                None)


def size_table(b, basis, eras):
    """era x size bucket over covered branches; every bucket listed, zero included."""
    by = collections.defaultdict(list)
    for v in b.values():
        if v["t0"] is None or not v["covered"] or v.get("mixed"):
            continue
        e = _era(v["t0"], eras)
        if e is None:
            continue
        n = (v.get("lines") or {}).get(basis)
        by[(e, size_bucket(n))].append((v, n))
        by[(e, "ALL")].append((v, n))
    rows = []
    for e, _, _ in eras:
        era_major = _stamp1_major([v for v, _ in by[(e, "ALL")]])
        for bucket in SIZE_BUCKETS + ("ALL",):
            vals = by[(e, bucket)]
            vs = [v for v, _ in vals]
            sized = [(v, n) for v, n in vals if isinstance(n, int)]
            lines = sum(n for _, n in sized)
            fm = _stamp1_major(vs)
            rows.append({"era": e, "bucket": bucket, "branches": len(vs), "stamp1_major": fm,
                         "stamp1_major_per_branch": _ratio(fm, len(vs)),
                         "major_per_branch": _rates(vs)["major_per_branch"],
                         "lines": lines if sized else None,
                         "stamp1_major_per_kloc": _ratio(1000 * _stamp1_major([v for v, _ in sized]), lines),
                         "share": _ratio(fm, era_major)})
    return rows


def driver_table(b, eras):
    by = collections.defaultdict(list)
    for v in b.values():
        if v["t0"] is not None and v["covered"] and not v.get("mixed"):
            e = _era(v["t0"], eras)
            if e is not None:
                by[(e, v.get("driver") or "unknown")].append(v)
    rows = []
    for e, _, _ in eras:
        for d in sorted({d for (ee, d) in by if ee == e}):
            vs = by[(e, d)]
            rows.append({"era": e, "driver": d, "branches": len(vs),
                         "stamp1_major_per_branch": _ratio(_stamp1_major(vs), len(vs)),
                         "major_per_branch": _rates(vs)["major_per_branch"]})
    return rows


def weekly(b):
    """One row per ISO week of t0."""
    by = collections.defaultdict(list)
    for v in b.values():
        if v["t0"] is not None:
            by[_week(v["t0"])].append(v)
    return [{"week": w, **_rates(by[w])} for w in sorted(by)]


def window(b, start, end):
    """Rates + major+ miss classes for branches first deep-reviewed in (start, end]."""
    vals = [v for v in b.values() if v["t0"] is not None and start < v["t0"] <= end]
    classes = collections.Counter(
        classify(f.get("file"), f.get("title"))
        for v in vals if v["covered"] for f in v["esc"].values() if major_plus(f.get("severity")))
    return {**_rates(vals), "classes": classes}


def class_table(b, since=None):
    """repo x class over covered branches (t0 >= since), major+ only.

    Every class gets a row for ALL and for every repo, zero included: a class
    silently absent reads as "no misses" when it means "never measured".
    """
    tally = collections.defaultdict(lambda: {"caught": 0, "misses": 0})
    nbr = collections.Counter()
    for (repo, _), v in b.items():
        if not v["covered"] or (since and v["t0"] < since):
            continue
        for scope in ("ALL", repo):
            nbr[scope] += 1
        for side, key in (("dr", "caught"), ("esc", "misses")):
            for f in v[side].values():
                if major_plus(f.get("severity")):
                    c = classify(f.get("file"), f.get("title"))
                    for scope in ("ALL", repo):
                        tally[(scope, c)][key] += 1
    rows = []
    for scope in ["ALL"] + sorted(s for s in nbr if s != "ALL"):
        for c in CLASSES:
            t = tally[(scope, c)]
            n = t["caught"] + t["misses"]
            rows.append({"repo": scope, "class": c, "branches": nbr[scope], **t, "n": n,
                         "miss_rate": _ratio(t["misses"], n)})
    return rows


def parity(rows):
    """Which classes deep-review matches CR on (ALL scope; `other` is no class)."""
    out = {"at_parity": [], "gap": [], "insufficient": []}
    for r in rows:
        if r["repo"] != "ALL" or r["class"] == "other":
            continue
        k = ("insufficient" if r["n"] < MIN_CLASS_N
             else "at_parity" if r["miss_rate"] < PARITY_MISS_RATE else "gap")
        out[k].append(r["class"])
    return out


def bar(b, since):
    """The proposed deprecation bar's inputs. Informational: not a decision."""
    crit = major = caught = 0
    for v in b.values():
        if not v["covered"] or (since and v["t0"] < since):
            continue
        for f in v["esc"].values():
            crit += norm_sev(f.get("severity")) == "critical"
            major += major_plus(f.get("severity"))
        caught += sum(1 for f in v["dr"].values() if major_plus(f.get("severity")))
    return {"critical_misses": crit, "major_plus_misses": major, "major_plus_caught": caught,
            "major_plus_miss_rate": _ratio(major, major + caught)}


def _pct(x):
    return "n/a" if x is None else f"{x:.0%}"


def _num(x, fmt="{:.2f}"):
    return "n/a" if x is None else fmt.format(x)


def render(weeks, cov, rows, par, bar_, since, ledger, sizes=None, drivers=None, basis="raw",
           mixed=0):
    out = [f"cr-parity: deep-review -> CodeRabbit CLI escapes  (ledger {ledger})", "",
           f"{'week':<9} {'dr_br':>6} {'cr_cov':>6} {'cov%':>5} {'w/esc%':>6} {'esc/br':>6} "
           f"{'maj+/br':>7} {'s1maj/br':>8} {'dr/br':>5}  fixed waived ticket none"]
    for w in weeks:
        d = w["disposition"]
        out.append(f"{w['week']:<9} {w['deep_reviewed']:>6} {w['covered']:>6} "
                   f"{_pct(w['coverage_pct']):>5} {_pct(w['with_escape_pct']):>6} "
                   f"{_num(w['escapes_per_branch']):>6} {_num(w['major_per_branch']):>7} "
                   f"{_num(w['stamp1_major_per_branch']):>8} "
                   f"{_num(w['dr_per_branch'], '{:.1f}'):>5}  {d['fixed']:>5} {d['waived']:>6} "
                   f"{d['ticket']:>6} {d['none']:>4}")
    out.append("s1 = major+ in the first cr_cli gate stamp at/after the first deep-review; PRlaunch "
               "stamps once after its CR loop, so s1 spans every CR round before it, not the first "
               "CR run. maj+ = every stamp.")
    if sizes:
        label = ("raw = GitHub additions+deletions from --sizes" if basis == "raw"
                 else "filtered = hooks/review-size.sh lines_filtered")
        out += ["", f"size x era, covered branches (size basis: {label}; bases never mixed; "
                f"{mixed} left out of size and driver: a later PR reused the "
                f"name after this one opened, so their stamps cannot be split by PR):",
                f"{'era':<24} {'size':<9} {'br':>5} {'s1maj':>6} {'s1maj/br':>8} {'maj+/br':>7} "
                f"{'lines':>9} {'s1maj/1k':>8} {'share':>6}"]
        for r in sizes:
            out.append(f"{r['era']:<24} {r['bucket']:<9} {r['branches']:>5} {r['stamp1_major']:>6} "
                       f"{_num(r['stamp1_major_per_branch']):>8} {_num(r['major_per_branch']):>7} "
                       f"{'n/a' if r['lines'] is None else r['lines']:>9} "
                       f"{_num(r['stamp1_major_per_kloc']):>8} {_pct(r['share']):>6}")
    if drivers:
        out += ["", "driver x era, covered branches (gate-row driver, else the unit row via --sizes):",
                f"{'era':<24} {'driver':<14} {'br':>5} {'s1maj/br':>8} {'maj+/br':>7}"]
        for r in drivers:
            out.append(f"{r['era']:<24} {r['driver']:<14} {r['branches']:>5} "
                       f"{_num(r['stamp1_major_per_branch']):>8} {_num(r['major_per_branch']):>7}")
    out.append("")
    out.append(f"coverage: {cov['covered']} of {cov['deep_reviewed']} deep-reviewed branches "
               f"({_pct(cov['coverage_pct'])}) had a CR CLI run at/after their first deep-review; "
               f"the rest are unknown and excluded from every rate. {cov['cr_only']} CR-reviewed "
               f"branch(es) carry no deep-review stamp (unknown, excluded).")
    out.append("")
    out.append(f"repo x class, major+ only, covered branches first deep-reviewed since "
               f"{since.date().isoformat() if since else 'the start of the ledger'}:")
    out.append(f"{'repo':<28} {'class':<20} {'br':>5} {'caught':>6} {'misses':>6} {'n':>5} "
               f"{'miss%':>6}")
    for r in rows:
        out.append(f"{r['repo'][:28]:<28} {r['class']:<20} {r['branches']:>5} {r['caught']:>6} "
                   f"{r['misses']:>6} {r['n']:>5} {_pct(r['miss_rate']):>6}")
    other = next(r for r in rows if r["repo"] == "ALL" and r["class"] == "other")
    total = sum(r["misses"] for r in rows if r["repo"] == "ALL")
    out.append("")
    out.append(f"other (unclassified): {other['misses']} of {total} major+ misses "
               f"({_pct(_ratio(other['misses'], total))})")
    out.append(f"parity statement (informational; at parity = <{PARITY_MISS_RATE:.0%} major+ miss "
               f"rate with n>={MIN_CLASS_N}): at parity: {', '.join(par['at_parity']) or 'none'}; "
               f"gap: {', '.join(par['gap']) or 'none'}; insufficient data: "
               f"{', '.join(par['insufficient']) or 'none'}")
    out.append("proposed CR-deprecation bar (a proposal that needs the owner's sign-off; "
               "informational only, nothing is gated on it): 0 critical misses and <5% major miss "
               "rate, sustained 4 weeks over >=300 deep-reviewed diffs, CR kept in shadow. "
               f"This window: critical misses {bar_['critical_misses']}, major+ miss rate "
               f"{_pct(bar_['major_plus_miss_rate'])} ({bar_['major_plus_misses']}/"
               f"{bar_['major_plus_misses'] + bar_['major_plus_caught']}), covered branches "
               f"{other['branches']}.")
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--ledger", default=LEDGER)
    ap.add_argument("--since", help="class table: branches first deep-reviewed on/after "
                                    "YYYY-MM-DD (default: 28 days before --now)")
    ap.add_argument("--now", help="override 'now' as ISO8601 UTC (testing)")
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    ap.add_argument("--sizes", help="PR size cache from hooks/cr-parity-sizes.py "
                                    "({repo: [gh pr list rows]}); read only")
    ap.add_argument("--size-basis", choices=("raw", "filtered"), default="raw",
                    help="size column basis (default raw, the historical baseline's)")
    ap.add_argument("--eras", default=DEFAULT_ERAS,
                    help="era boundaries, comma-separated YYYY-MM-DD (default: none, one era)")
    a = ap.parse_args(argv)
    try:
        eras = parse_eras(a.eras)
    except ValueError as exc:
        ap.error(str(exc))
    cache = None
    if a.sizes:
        try:
            with open(a.sizes) as fh:
                cache = json.load(fh)
        except (OSError, ValueError) as exc:
            ap.error(f"--sizes {a.sizes}: {exc}")
        if not valid_cache(cache):
            ap.error(f"--sizes {a.sizes}: expected {{repo: [gh pr list rows]}}")

    now = (parse_ts({"ts": a.now}) if a.now else None) or datetime.datetime.now(datetime.timezone.utc)
    if a.since:
        try:
            since = datetime.datetime.fromisoformat(a.since)
            ok = since.date().isoformat() == a.since
        except ValueError:
            ok = False
        if not ok:
            ap.error(f"--since must be an exact YYYY-MM-DD date (got {a.since!r})")
        since = since.replace(tzinfo=datetime.timezone.utc)
    else:
        since = now - datetime.timedelta(days=28)

    records = parse_ledger(a.ledger)
    know_repos(cache)
    b = apply_sizes(branches(records), cache, records)
    # CR-only branches still render: their cr_only count is the coverage gap.
    if not b and not a.json:
        print(f"cr-parity: no data -- no deep_review/cr_cli gate_findings rows in {a.ledger}")
        return 0
    weeks, cov = weekly(b), coverage(b)
    rows = class_table(b, since)
    par, bar_ = parity(rows), bar(b, since)
    sizes, drivers = size_table(b, a.size_basis, eras), driver_table(b, eras)
    mixed = sum(1 for v in b.values() if v["covered"] and v.get("mixed"))
    if a.json:
        print(json.dumps({"weekly": weeks, "coverage": cov, "classes": rows,
                          "parity": par, "bar": bar_, "since": since.isoformat(),
                          "size_basis": a.size_basis, "sizes": sizes, "drivers": drivers,
                          "pr_mixed": mixed}))
    else:
        print(render(weeks, cov, rows, par, bar_, since, a.ledger, sizes, drivers, a.size_basis,
                     mixed))
    return 0


if __name__ == "__main__":
    sys.exit(main())
