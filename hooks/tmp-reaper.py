#!/usr/bin/env python3
"""Reap temp dirs this repo's own tests leaked into $TMPDIR.

A test that calls mkdtemp() and never removes the result leaves one dir per run;
on a machine that runs the suite all day (a self-hosted CI runner, a fleet of
agent workers) that is hundreds of thousands of entries and eventually a full
disk. tests/test_tmp_leak_ratchet.py stops new leaks at the source; this script
clears the backlog and anything a crashed or killed run leaves behind.

OPT-IN. Nothing runs it unless you do, or you load the example launchd job in
launchd/examples/. It is a DRY RUN unless you pass --apply.

Safe by construction. An entry is removed only when ALL of these hold:
  - it is a top-level entry of the temp dir whose name is an allowlisted prefix
    (a literal from one of this repo's tests) followed by the random suffix
    mkdtemp/mktemp appends, and nothing else
  - it is not a symlink; nothing under it is followed either
  - it is owned by the user running this
  - its own mtime is at least --min-age-hours old (default 6, and --apply
    refuses less), checked again immediately before removal
  - no live process has it, or anything under it, as cwd or as an open file.
    One `lsof` snapshot, matched by path prefix; never `lsof +D`. If that
    snapshot cannot be taken, or looks truncated (lsof killed, crashed, or
    missing this very process), --apply refuses to delete anything.

macOS only: Chrome's code-sign clones are reaped the same way. At launch,
Chrome copies itself to <T>/../X/<bundle>.code_sign_clone/code_sign_clone.XXXXXX
and removes the copy only on a clean exit, so every crashed or killed instance
(Playwright, other automation) strands a multi-GB copy there. Each Chrome
<bundle>.code_sign_clone dir (com.google.chrome*, any case) is a second root
whose only allowlisted names are `code_sign_clone.` plus the 6-char mktemp
suffix. A copy is live when lsof shows a process holding it, or when a running
Chrome browser started at most OWNER_SLACK before the copy was born: a Chrome
started by direct exec (Playwright, headless) runs from /Applications and holds
nothing in its copy, but makes the copy seconds after it starts. One ps snapshot
supplies those start times; if it cannot be read, --apply refuses, as it does
for lsof. Clone roots are derived from the default temp dir only: with --dir,
pass --clone-dir to add one.

The temp dir is streamed with os.scandir, never listed into memory. Output is
one summary line per root: the temp dir, then each clone dir.

usage: tmp-reaper.py [--apply] [--dir DIR] [--clone-dir DIR]... [--min-age-hours H]
"""
import argparse
import calendar
import fcntl
import math
import os
import re
import stat
import subprocess
import sys
import tempfile
import time

# Every prefix below is a literal from one of this repo's tests (a test pins
# that). The suffix rule is strict: tempfile.mkdtemp/mktemp append 8 chars of
# [a-z0-9_]; nothing longer, shorter, or with a dash matches, so "mergeguard-"
# does not cover "mergeguard-mp-xxxxxxxx" (listed apart).
TEST_PREFIXES = (
    "hooktest-", "lq-test-", "lq-nolib-", "trial-merge-test-", "titles-test-",
    "scorecard-test-", "reconcile-repo-", "dwe-state-", "dwe-standing-", "dwe-cli-",
    "mergeguard-", "mergeguard-gen-", "mergeguard-mp-", "mergeguard-region-",
    "babysit-test-", "babysit-gh-shim-", "babysit-retarget-", "babysit-digest-test-",
    "babysit-lock-test-", "babysit-jq-shadow-", "babysit-progress-test-",
    "babysit-progress-roundtrip-", "babysit-progress-readers-",
    "babysit-progress-policy-", "babysit-progress-fixplan-", "babysit-lease-test-",
    "babysit-lease-cli-", "babysit-lease-race-", "babysit-lease-watch-",
    "babysit-lease-daemon-",
)
NAME_RE = re.compile(  # used with fullmatch: `$` would accept a trailing newline
    "^(?:" + "|".join(re.escape(p) for p in sorted(TEST_PREFIXES, key=len, reverse=True))
    + ")[a-z0-9_]{8}")
CLONE_RE = re.compile(r"code_sign_clone\.[A-Za-z0-9]{6}")  # mktemp's XXXXXX
LSOF = os.environ.get("TMP_REAPER_LSOF", "/usr/sbin/lsof")
PS = os.environ.get("TMP_REAPER_PS", "/bin/ps")
OWNER_SLACK = 300  # s from a browser's start to its copy's birth; measured 4-6s


def default_dir():
    # launchd agents inherit TMPDIR; gettempdir() covers a bare environment.
    return os.environ.get("TMPDIR") or tempfile.gettempdir()


def clone_roots(tmp):
    """The Chrome <bundle>.code_sign_clone dirs in the X dir beside temp dir
    `tmp`. Only Chrome's are reaped: it is the one bundle measured to map its
    copy while running. A temp dir with no real parent (`/`) has no X."""
    real = os.path.realpath(tmp).rstrip("/")
    parent = os.path.dirname(real)
    if not real or parent == real or not os.path.isabs(parent):
        return []
    try:
        with os.scandir(os.path.join(parent, "X")) as it:
            return sorted(e.path for e in it if e.name.lower().startswith("com.google.chrome")
                          and e.name.endswith(".code_sign_clone")
                          and e.is_dir(follow_symlinks=False))
    except OSError:
        return []


def canonical(root):
    """`root` spelled the way the filesystem stores it, the form lsof prints.
    APFS is case-insensitive: a mis-cased path opens fine, but realpath keeps
    the caller's case, and a case mismatch would hide every live holder."""
    try:
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            return os.fsdecode(fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).split(b"\0", 1)[0])
        finally:
            os.close(fd)
    except (OSError, AttributeError):  # AttributeError: no F_GETPATH off macOS
        return os.path.realpath(root)


def lsof_paths():
    """Every path in one lsof snapshot, or None when it could not be taken."""
    try:
        proc = subprocess.run([LSOF, "-n", "-P", "-w", "-F", "n"], capture_output=True,
                              text=True, errors="replace", timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return None
    # Only a clean exit counts. Exit 1 means some process could not be read,
    # a signal or crash means a truncated listing, and a listing without this
    # very process is not a full one either: all of them fail closed. ($TMPDIR
    # is 0700, so the processes that matter are this user's own, which lsof
    # reads in full: lsof -w exits 0 for them.)
    lines = proc.stdout.splitlines()
    if proc.returncode != 0 or f"p{os.getpid()}" not in lines:
        return None
    return [ln[1:] for ln in lines if ln.startswith("n")]


def chrome_starts():
    """Start times (epoch s) of every running Chrome browser process (not its
    helpers), or None when the ps snapshot cannot be taken or looks truncated.
    ucomm is the kernel's name for the executed file (16 chars: helpers read
    "Google Chrome He"), so a Chrome launched via a symlink or a different
    argv[0] still counts. Chrome for Testing's browser and helpers both
    truncate to "Google Chrome fo", so a Chrome-named process whose parent is
    a Chrome-named browser is a helper too: the browser spawns every helper
    (measured). UTC keeps lstart unambiguous across DST."""
    try:
        proc = subprocess.run([PS, "-axo", "pid=,ppid=,lstart=,ucomm="], capture_output=True,
                              text=True, errors="replace", timeout=60,
                              env={**os.environ, "LC_ALL": "C", "TZ": "UTC0"})
    except (OSError, subprocess.TimeoutExpired):
        return None
    browsers, me = {}, False
    for ln in proc.stdout.splitlines():
        parts = ln.split(None, 2)
        if len(parts) < 3 or len(parts[2]) < 24:
            continue
        me = me or parts[0] == str(os.getpid())
        name = parts[2][24:].strip()
        if name.startswith("Google Chrome") and not name.startswith("Google Chrome He"):
            try:
                start = calendar.timegm(time.strptime(parts[2][:24], "%a %b %d %H:%M:%S %Y"))
            except ValueError:
                return None
            browsers[parts[0]] = (parts[1], start)
    starts = [s for ppid, s in browsers.values() if ppid not in browsers]
    return starts if proc.returncode == 0 and me else None


def owned_clones(root, starts):
    """Names under clone root `root` born within OWNER_SLACK after a running
    Chrome started: that browser's own copy. Unknown birth time counts as owned."""
    owned = set()
    with os.scandir(root) as it:
        for e in it:
            try:
                born = e.stat(follow_symlinks=False).st_birthtime
            except (OSError, AttributeError):
                owned.add(e.name)
                continue
            if any(s - 5 <= born <= s + OWNER_SLACK for s in starts):
                owned.add(e.name)
    return owned


def busy_names(root, paths=None):
    """Top-level names under `root` that a live process holds as cwd, an open
    file or a mapped executable. `paths` is one lsof_paths() snapshot (taken
    here when omitted); None when the snapshot could not be taken."""
    if paths is None:
        paths = lsof_paths()
    if paths is None:
        return None
    roots = {p.rstrip("/") for p in (os.path.abspath(root), os.path.realpath(root),
                                     canonical(root))}
    for r in list(roots):
        if r.startswith("/private/"):  # lsof may print either form
            roots.add(r[len("/private"):])
    busy = set()
    for path in paths:
        for r in roots:
            if path.startswith(r + "/"):
                busy.add(path[len(r) + 1:].split("/", 1)[0])
    return busy


def _blocks(st):
    return getattr(st, "st_blocks", 0) * 512 or st.st_size


_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)


def remove(name, dir_fd):
    """Delete entry `name` of the open dir `dir_fd`; return bytes freed.

    Every step is relative to an fd and refuses symlinks (O_NOFOLLOW, lstat
    via follow_symlinks=False), so swapping a dir for a symlink mid-walk can
    make a step fail but can never send it outside the tree."""
    st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=dir_fd)
        return _blocks(st)
    if st.st_mode & stat.S_IRWXU != stat.S_IRWXU:  # read-only test fixtures
        os.chmod(name, stat.S_IRWXU, dir_fd=dir_fd, follow_symlinks=False)
    fd = os.open(name, _DIR_FLAGS, dir_fd=dir_fd)
    freed = 0
    try:
        with os.scandir(fd) as it:
            children = [e.name for e in it]  # one candidate's own entries
        for child in children:
            freed += remove(child, fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=dir_fd)
    return freed + _blocks(st)


def reap(root, apply=False, min_age_hours=6.0, now=None, busy=None, uid=None,
         name_re=NAME_RE, nofollow=True):
    """Stream `root` and remove what passes every guard. Returns the counters.
    `busy` is busy_names(root); without it nothing may be deleted. `name_re`
    is the root's allowlist.
    `nofollow` refuses a root that is a symlink: clone roots are vetted by
    path in clone_roots(), so one swapped for a link must not be followed.
    Only the temp dir passes False: it may legitimately be one (/tmp)."""
    if apply and busy is None:
        raise ValueError("apply needs a live-process snapshot")
    now = time.time() if now is None else now
    uid = os.getuid() if uid is None else uid
    cutoff = now - min_age_hours * 3600
    c = {"scanned": 0, "candidates": 0, "removed": 0, "errors": 0, "freed": 0,
         "other": 0, "symlink": 0, "not-owned": 0, "young": 0,
         "live": 0, "vanished": 0}
    root_fd = os.open(root, _DIR_FLAGS if nofollow else os.O_RDONLY | os.O_DIRECTORY)
    try:
        _scan(root_fd, apply, cutoff, busy, uid, c, name_re)
    finally:
        os.close(root_fd)
    return c


def _scan(root_fd, apply, cutoff, busy, uid, c, name_re):
    with os.scandir(root_fd) as it:  # the fd checked above, not the path again
        for e in it:
            c["scanned"] += 1
            name = e.name
            if not name_re.fullmatch(name):
                c["other"] += 1
                continue
            try:
                st = e.stat(follow_symlinks=False)
            except FileNotFoundError:  # its own test cleaned it up mid-scan
                c["vanished"] += 1
                continue
            except OSError:
                c["errors"] += 1
                continue
            if stat.S_ISLNK(st.st_mode):
                c["symlink"] += 1
                continue
            if st.st_uid != uid:
                c["not-owned"] += 1
                continue
            if st.st_mtime > cutoff:
                c["young"] += 1
                continue
            if busy is not None and name in busy:
                c["live"] += 1
                continue
            c["candidates"] += 1
            if not apply:
                continue
            try:
                again = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
                if stat.S_ISLNK(again.st_mode):
                    c["symlink"] += 1
                    continue
                if again.st_uid != uid:
                    c["not-owned"] += 1
                    continue
                if again.st_mtime > cutoff:  # touched since the scan
                    c["young"] += 1
                    continue
                c["freed"] += remove(name, root_fd)
                c["removed"] += 1
            except FileNotFoundError:
                c["vanished"] += 1
            except (OSError, RecursionError):  # RecursionError: absurdly deep tree
                c["errors"] += 1


def human(n):
    for unit in ("B", "K", "M", "G"):
        if n < 1024 or unit == "G":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024.0


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--apply", action="store_true", help="delete (default: dry run)")
    ap.add_argument("--dir", default=None, help="temp dir to reap (default: $TMPDIR)")
    ap.add_argument("--clone-dir", action="append", default=None,
                    help="a <bundle>.code_sign_clone dir to reap (default: the ones "
                         "beside $TMPDIR, only when --dir is not given)")
    ap.add_argument("--min-age-hours", type=float, default=6.0)
    a = ap.parse_args(argv)
    root = a.dir or default_dir()
    if not root or not os.path.isdir(root):
        print(f"tmp-reaper: no temp dir ({root!r})", file=sys.stderr)
        return 2
    if a.apply and not (math.isfinite(a.min_age_hours) and a.min_age_hours >= 6):
        print("tmp-reaper: refusing --apply with --min-age-hours below 6", file=sys.stderr)
        return 2
    for d in a.clone_dir or ():
        if os.path.islink(d.rstrip("/")) or not os.path.isdir(d):
            print(f"tmp-reaper: no clone dir, or a symlink ({d!r})", file=sys.stderr)
            return 2
    # No trailing slash: it would resolve a symlinked clone dir despite O_NOFOLLOW.
    clones = ([d.rstrip("/") or d for d in a.clone_dir] if a.clone_dir is not None
              else [] if a.dir else clone_roots(root))
    t0 = time.time()
    paths = lsof_paths()
    if paths is None and a.apply:
        print("tmp-reaper: refusing --apply: lsof snapshot unavailable, "
              "cannot prove no live process uses a candidate", file=sys.stderr)
        return 3
    starts = chrome_starts() if clones else []
    if starts is None and a.apply:
        print("tmp-reaper: refusing --apply: ps snapshot unavailable, "
              "cannot prove no running Chrome owns a clone", file=sys.stderr)
        return 3
    errors = 0
    for r, name_re in [(root, NAME_RE)] + [(d, CLONE_RE) for d in clones]:
        clone = r is not root
        if not os.path.isdir(r):  # a derived clone dir removed since clone_roots()
            continue
        busy = None if paths is None or (clone and starts is None) else busy_names(r, paths)
        try:
            if clone and busy is not None:
                busy |= owned_clones(r, starts)
            c = reap(r, apply=a.apply, min_age_hours=a.min_age_hours, busy=busy,
                     name_re=name_re, nofollow=clone)
        except FileNotFoundError:
            if not clone:
                raise
            # Removed since the isdir check above: nothing left to reap there,
            # and one vanished root must not stop the roots after it.
            print(f"tmp-reaper {time.strftime('%Y-%m-%dT%H:%M:%S')} dir={r} vanished "
                  f"during inspection, skipped", flush=True)
            t0 = time.time()
            continue
        errors += c["errors"]
        print(f"tmp-reaper {time.strftime('%Y-%m-%dT%H:%M:%S')} mode={'apply' if a.apply else 'dry-run'} "
              f"dir={r} scanned={c['scanned']} candidates={c['candidates']} "
              f"removed={c['removed']} errors={c['errors']} freed={human(c['freed'])} "
              f"skipped[young={c['young']} live={c['live']} symlink={c['symlink']} "
              f"not-owned={c['not-owned']} vanished={c['vanished']} "
              f"not-allowlisted={c['other']}] busy_paths={'n/a' if busy is None else len(busy)} "
              f"elapsed={time.time() - t0:.0f}s", flush=True)
        t0 = time.time()  # each later line times its own root; the first includes lsof
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
