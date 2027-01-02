#!/usr/bin/env python3
"""Cleanup-queue helper for check-careful.sh's deferred deletes.

Reads ~/.claude/cleanup-needed.log (JSON-lines: {ts,cwd,cmd,reason}) — written
by the careful hook when an unrecognized delete is deferred during an
unattended loop. Shared by the cleanup sweep:
  - /babysit-prs (unattended)        -> `--stats-json` (surface only)
  - /cleanup, /wrapup, /PRlaunch     -> `--run` to action, `--remove` to decline.

  cleanup-sweep.py            human-readable summary (default)
  cleanup-sweep.py --count    ONE bare integer: the entries --run can fully
                              process (0 does NOT mean the queue is empty)
  cleanup-sweep.py --stats-json  {total, actionable, review_required, reasons}
  cleanup-sweep.py --json     one entry per line with an 'i' index (for resolve)
                              plus its status, runnable targets and review reasons
  cleanup-sweep.py --run N    DELETE entry N's parsed targets, then drop entry N
  cleanup-sweep.py --run-all  --run every entry (descending, so indices hold)
  cleanup-sweep.py --remove N drop entry index N WITHOUT deleting (declined)
  cleanup-sweep.py --append   queue one JSON entry read from stdin (the hook)

Every path that writes the log does so under one shared lock (`queue_lock()`),
including check-careful.sh's append — see that function for why.

Why `--run` instead of re-running the queued command:
  The careful hook (check-careful.sh) defers ANY unrecognized `rm -r` — so
  replaying the stored `cmd` just re-defers it. Worse, a queued `cmd` is the
  *original* command that happened to contain the rm (e.g. `git worktree add`
  after an `rm -rf`, or a `git clone` into a scratch dir) — re-running it would
  RECREATE the scratch, not clear it. So `--run` parses the command for its
  actual delete targets (cd-, pushd-, subshell- and VAR=-aware, glob-expanded,
  relative to the entry's cwd), reusing careful-rm.py's parser, and deletes ONLY
  those, via shutil/os — no side effects, no re-defer. A command shape it does
  not follow is refused and stays queued.
"""
import sys
import os
import re
import glob
import shutil
import json
import fcntl
import importlib.util
from contextlib import contextmanager

LOG = os.path.expanduser("~/.claude/cleanup-needed.log")
LOCK = LOG + ".lock"

# Credential-shaped strings must never rest in the queue (we hit this: a GitHub
# PAT sat in cleanup-needed.log in plaintext). check-careful.sh redacts on
# write; this mirror scrubs entries written before that fix (or by an older
# hook) the first time any sweep touches the log. Keep in sync with
# redact_secrets() in check-careful.sh.
_SECRET_PATTERNS = [
    # {20,} mirrors the gh*_/sk-/AKIA patterns below: without a minimum,
    # an ordinary path like `github_pat_backup` was redacted as a secret.
    (re.compile(r"github_pat_[A-Za-z0-9_]{20,}"), "***REDACTED***"),
    (re.compile(r"(^|[^A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}"), r"\1***REDACTED***"),
    (re.compile(r"(^|[^A-Za-z0-9_])sk-[A-Za-z0-9_-]{20,}"), r"\1***REDACTED***"),
    # AKIA = permanent AWS access-key ID; ASIA = AWS STS temporary access-key
    # ID — same 4-letter-prefix + 16-alnum shape, must be redacted the same.
    (re.compile(r"(^|[^A-Za-z0-9_])(?:AKIA|ASIA)[0-9A-Z]{16}"), r"\1***REDACTED***"),
    # IGNORECASE: an all-caps `AUTHORIZATION: BEARER <secret>` slipped past
    # the first-letter-only classes.
    (re.compile(r"(^|[^A-Za-z0-9_])lin_api_[A-Za-z0-9]{20,}"), r"\1***REDACTED***"),
    (re.compile(r"(^|[^A-Za-z0-9_])xox[abposr]-[A-Za-z0-9-]{10,}"), r"\1***REDACTED***"),
    (re.compile(r"(authorization:?\s*(?:bearer|token|basic)\s+)[^\s\"']+", re.IGNORECASE), r"\1***REDACTED***"),
    # A raw `Authorization: <key>` (Linear personal keys are sent bare). {8,}
    # keeps a scheme word already handled above (Bearer/Token/Basic) unmatched.
    (re.compile(r"(authorization:\s*)[^\s\"'*]{8,}", re.IGNORECASE), r"\1***REDACTED***"),
]


def _redact(text):
    for pat, repl in _SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text

# Reuse the rm parser (rm_calls) so target extraction matches the
# exact logic the careful hook used to defer the delete in the first place.
_CR = None


def _careful_rm():
    global _CR
    if _CR is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "careful-rm.py")
        spec = importlib.util.spec_from_file_location("careful_rm", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _CR = mod
    return _CR


@contextmanager
def queue_lock():
    """Exclusive lock over the cleanup queue — held by EVERY writer of LOG.

    The queue is a read-then-full-rewrite surface (`save()` truncates), and
    ~/.claude is shared by many parallel Claude Code workers: check-careful.sh
    queues a deferred delete on every unrecognized `rm -r`, in any session,
    while /cleanup, /wrapup, /PRlaunch and /babysit-prs all run sweeps. Without
    a shared lock, an append landing between a sweep's `load()` and its
    `save()` is silently erased — the entry was never in the list written back.
    So the hook appends through `--append` (which takes this lock) and every
    sweep rewrite happens under it, giving appends and rewrites one total order.

    Deliberately NOT held across the deletions in `--run`/`--run-all`:
    `shutil.rmtree` of a big worktree takes seconds to tens of seconds, and
    check-careful.sh is a PreToolUse hook that must never block that long. The
    sweeps instead re-read the queue under the lock and drop only the entries
    they resolved (`drop_entries`), so a concurrent append survives regardless
    of how long the deleting took.
    """
    d = os.path.dirname(LOCK)
    if d:
        os.makedirs(d, exist_ok=True)
    fh = open(LOCK, "a+")
    try:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fh.close()  # closing the fd releases the flock


def load():
    """Load queue entries, scrubbing any credential-shaped strings.

    Entries written before check-careful.sh redacted on write may hold a raw
    token; if any redaction fired, the log is rewritten in place immediately so
    the plaintext credential stops resting on disk.
    """
    out, dirty = [], False
    # cmd/cwd are path-bearing: extract_targets() resolves delete targets
    # against them. If redaction rewrites either, the entry no longer
    # describes real filesystem paths — auto-running it (--run/--run-all)
    # could silently no-op (redacted path doesn't exist -> looks "cleared"
    # without deleting anything) or resolve into an unrelated path. `reason`
    # is display-only and never feeds path resolution, so it doesn't count.
    PATH_FIELDS = ("cmd", "cwd")
    try:
        with open(LOG) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except ValueError:
                    e = {"cmd": line, "cwd": "", "reason": "", "ts": 0}
                if not isinstance(e, dict):
                    # `null`, a list or a bare number is as malformed as bad
                    # JSON here — e.get() below would raise on all of them.
                    e = {"cmd": line, "cwd": "", "reason": "", "ts": 0}
                for k in ("cmd", "reason", "cwd"):
                    v = e.get(k, "")
                    if isinstance(v, str):
                        r = _redact(v)
                        if r != v:
                            e[k] = r
                            dirty = True
                            if k in PATH_FIELDS:
                                e["_redacted_path_field"] = True
                out.append(e)
    except FileNotFoundError:
        pass
    if dirty:
        save(out)
    return out


def save(entries):
    if not entries:
        try:
            os.remove(LOG)
        except FileNotFoundError:
            pass
        return
    with open(LOG, "w") as f:
        for e in entries:
            f.write(json.dumps(e) + "\n")


def append(entry):
    """Queue one deferred delete (check-careful.sh's `--append`), under the lock."""
    with queue_lock():
        with open(LOG, "a") as f:
            f.write(json.dumps(entry) + "\n")


def drop_entries(dropped):
    """Remove `dropped` entries from the queue without clobbering concurrent appends.

    Re-reads the queue under the lock rather than writing back the caller's
    (now possibly stale) snapshot, and removes one occurrence per dropped entry
    by value — indices from the snapshot no longer hold once another process
    has appended.
    """
    if not dropped:
        return
    with queue_lock():
        current = load()
        for e in dropped:
            for i, c in enumerate(current):
                if c == e:
                    current.pop(i)
                    break
        save(current)


_VAR = re.compile(r'\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)')


def _expand(s, local_vars):
    """Expand $VAR / ${VAR} from local assignments, then the real environment.
    Unknown variables are left intact (so resolve() can detect + skip them)."""
    def repl(m):
        name = m.group(1) or m.group(2)
        if name in local_vars:
            return local_vars[name]
        return os.environ.get(name, m.group(0))
    return _VAR.sub(repl, s)


# Redirections to /dev/null are dropped; a $( ) or ` ` runs in a subshell, so
# it becomes an unknown value.
_DEVNULL = re.compile(r'(?:^|(?<=\s))(?:[12&]?>>?\s*/dev/null|2>&1)(?=\s|;|&&|\)|$)')
_REFUSE = re.compile(r'<<|\$\'|\$\[|\(\(|\$\{[^}]*[:=?]|\$\{?\w+\}?(?::[A-Za-z]|\[)|cdpath', re.I)
_ASSIGN = re.compile(r'([A-Za-z_][A-Za-z0-9_]*)(\+?)=(.*)$', re.S)
_GLOB = set('*?[')
_OPS = ('&&', '||', ';;', '|&', ';', '&', '|', '(', ')', '<', '>')
DIRCMDS = ('cd', 'pushd', 'popd')
# external commands: they cannot change the shell's folder or variables, so their
# arguments and redirections are skipped. They never add a target, even when they
# delete (git clean, find -delete). PREDICATES decide whether a later && runs.
FOLLOW = {'mkdir', 'cp', 'mv', 'ln', 'ls', 'cat', 'echo', 'git', 'gh', 'python3', 'grep', 'head',
          'tail', 'sed', 'jq', 'touch', 'test', 'wc', 'tar', 'sort', 'uniq', 'tr', 'cut', 'diff',
          'du', 'pwd', 'true', 'false', 'sleep', 'date', 'tee', 'find', 'chmod', 'shasum'}
PREDICATES = {'test', 'grep', 'diff', 'false'}
PROTECTED = {'HOME', 'CDPATH', 'PWD', 'OLDPWD', 'IFS', '__SUBST', '_'}
# builtins that set the variables they name to values we do not track
SETTERS = {'export', 'declare', 'typeset', 'readonly', 'local', 'unset', 'read', 'printf',
           'print', 'integer', 'float', 'getopts'}
# commands that change the directory, variables, options or control flow in ways we do not follow
REFUSE_CMDS = {'chdir', 'eval', 'let', 'set', 'source', '.', 'exec', 'builtin', 'command', 'time',
               'noglob', 'nocorrect', 'trap', 'alias', 'function', 'foreach', 'repeat', 'coproc',
               'select', 'if', 'then', 'else', 'elif', 'fi', 'for', 'while', 'until', 'do', 'done',
               'case', 'esac', 'end', '!', 'dirs', 'setopt', 'unsetopt', 'shopt', 'emulate',
               'enable', 'disable', 'hash', 'zstyle', 'zparseopts'}


def _mask_substitutions(cmd):
    """Replace each $( ) and ` ` outside single quotes with ${__SUBST}; None if
    one is unclosed."""
    out, i, n, dq = [], 0, len(cmd), False
    while i < n:
        c = cmd[i]
        if c == "'" and not dq:
            j = cmd.find("'", i + 1)
            if j < 0:
                return None
            out.append(cmd[i:j + 1])
            i = j + 1
        elif cmd.startswith('$(', i) or c == '`':
            closer, depth, j, q = (')', 1, i + 2, None) if c == '$' else ('`', 1, i + 1, None)
            while j < n and depth:
                if q:
                    q = None if cmd[j] == q else q
                elif cmd[j] in '"\'' and closer == ')':
                    q = cmd[j]
                elif cmd[j] == closer:
                    depth -= 1
                elif cmd[j] == '(' and closer == ')':
                    depth += 1
                j += 1
            if depth:
                return None
            out.append('${__SUBST}')
            i = j
        else:
            dq = dq != (c == '"')
            out.append(c)
            i += 1
    return ''.join(out)


def _drop_devnull(cmd):
    """cmd without its unquoted >/dev/null and 2>&1 redirections."""
    shadow, q = list(cmd), None
    for i, c in enumerate(cmd):
        if q:
            q = None if c == q else q
            shadow[i] = 'x'
        elif c in '"\'':
            q = c
    out, last = [], 0
    for m in _DEVNULL.finditer(''.join(shadow)):
        out += [cmd[last:m.start()], ' ']
        last = m.end()
    return ''.join(out) + cmd[last:]


def _escapes_ok(cmd):
    """True when every backslash is literal: in single quotes, or in double
    quotes before a character the shell does not escape (grep "a\\|b")."""
    q = None
    for i, c in enumerate(cmd):
        if c == '\\' and q != "'" and not (q == '"' and (cmd[i + 1:i + 2].isalnum()
                                                          or cmd[i + 1:i + 2] in '.|-_/,:%[]*+?^')):
            return False
        if c in '"\'' and q in (None, c):
            q = None if q else c
    return True


def _tokens(s):
    """Operators as strings, words as lists of (text, quote) parts; None if a
    quote is unclosed. "$D"/build is one word, as in the shell."""
    toks, word, i, n = [], None, 0, len(s)
    while i < n:
        c = s[i]
        if c in ' \t':
            if word is not None:
                toks.append(word)
                word = None
            i += 1
        elif c in '"\'':
            j = s.find(c, i + 1)
            if j < 0:
                return None
            word = (word or []) + [(s[i + 1:j], c)]
            i = j + 1
        elif c in ';&|()<>\n':
            if word is not None:
                toks.append(word)
                word = None
            op = ';' if c == '\n' else next(o for o in _OPS if s.startswith(o, i))
            if not (op == ';' and c == '\n' and toks and toks[-1] in ('&&', '||', '|')):
                toks.append(op)   # a newline after && || | continues the command
            i += len(op)
        else:
            j = i
            while j < n and s[j] not in ' \t\n"\';&|()<>':
                j += 1
            text = s[i:j]
            if (word is None and text.startswith('#') or re.search(r'(?<!\$)\{', text)
                    or text.count('}') > text.count('${')):
                return None   # a comment, or a brace group or expansion
            word = (word or []) + [(text, '')]
            i = j
    return toks + ([word] if word is not None else [])


def _value(word, local_vars):
    """What the shell makes of a word, or None if we cannot say for sure:
    single quotes are literal, double quotes expand $VAR only, and an
    unquoted ~ expands only as ~ or ~/ at the start."""
    out = []
    for i, (text, q) in enumerate(word):
        if q == "'":
            if set(text) & (_GLOB | set('$~')):
                return None
            out.append(text)
            continue
        if not (q or i) and text.startswith('='):
            return None   # zsh: =ls is the path of the ls command
        v = _expand(text, local_vars)
        vals = ''.join(_expand(m.group(0), local_vars) for m in _VAR.finditer(text))
        if set(vals) & (_GLOB if q else _GLOB | set(' \t\n')) or (q and set(v) & _GLOB):
            return None   # an unquoted variable's glob or space: bash and zsh disagree
        if '~' in text:
            if q or i or not (text == '~' or text.startswith('~/')) or '~' in text[1:]:
                return None
            v = os.path.expanduser(v)
        out.append(v)
    return ''.join(out)


def _resolve(t, cwd):
    """Absolute path of t, or None when it is relative to an unknown cwd."""
    if not os.path.isabs(t) and cwd is None:
        return None
    return os.path.normpath(t if os.path.isabs(t) else os.path.join(cwd, t))


def extract_targets(cmd, base_cwd):
    """Parse a queued command into its real delete targets, or None if --run
    must refuse it.

    Follows only a plain list: commands joined by ; && || and ( ) subshells,
    made of cd, pushd/popd, NAME=value and rm; for anything else it returns
    None rather than guess. A cd after && or ||, or after mv, ln, git or rm may
    have taken its folder, makes the cwd unknown, and
    export, read and similar builtins make the variables they name unknown.
    Returns resolved absolute path patterns (globs preserved for delete());
    an unknown variable stays as $NAME.
    """
    cr = _careful_rm()
    calls = list(cr.rm_calls(cmd))
    if any(not direct for _, direct in calls):
        return None
    masked = None if _REFUSE.search(cmd) else _mask_substitutions(cmd.strip())
    if masked is not None and (not _escapes_ok(masked) or masked.count('\\') != cmd.count('\\')):
        masked = None   # a backslash inside $( ) could move where the substitution ends
    toks = None if masked is None else _tokens(_drop_devnull(masked))
    if toks is None or toks and toks[0] in _OPS and toks[0] != '(' or (os.environ.get('CDPATH') and 'cd' in cmd):
        return None
    cwd = os.path.expanduser(base_cwd) if base_cwd else os.path.expanduser("~")
    if set(cwd) & _GLOB:
        return None   # delete() glob-expands the joined path
    local_vars = {'OLDPWD': '$OLDPWD', 'PWD': cwd, '__SUBST': '$__SUBST', '_': '$_'}
    targets, dirs, scopes = [], [], []
    frozen = set()   # names a setter touched (readonly, -i, nameref ...): never trust them again
    # moved: a cd or assignment happened, so || is unsafe. guard: depth of a test && or ||
    # that decides whether the rm after it runs
    state = {'moved': False, 'rms': 0, 'guard': None, 'fs': False}

    def run(words, sep):
        nonlocal cwd
        k = 0
        while k < len(words) and words[k][0][1] == '' and _ASSIGN.match(words[k][0][0]):
            k += 1
        rest = words[k:]
        if not rest:
            for w in words:
                name, plus, head = _ASSIGN.match(w[0][0]).groups()
                if name in PROTECTED:
                    return False
                v = _value(([(head, '')] if head else []) + w[1:], local_vars)
                if v is None:
                    return False
                local_vars[name] = '$' + name if plus or sep == '&&' or name in frozen else v
                state['moved'] = True
            return True
        name = rest[0][0][0] if len(rest[0]) == 1 and not rest[0][0][1] else None
        if name == 'set':
            ok = all(re.fullmatch(r'-u|-o|-uo|-ou|pipefail|nounset', ''.join(t for t, _ in w)) for w in rest[1:])
            return 'follow' if ok else False
        if name in FOLLOW:
            state['fs'] = state['fs'] or name in ('mv', 'ln', 'git')
            return 'pred' if name in PREDICATES else 'follow'
        if name is None or set(name) & set('$[=') or name in REFUSE_CMDS:
            return False   # a quoted, computed or zsh =cmd command name
        if name in SETTERS:
            for v in ('OPTARG', 'OPTIND', 'REPLY'):   # getopts and read write these unnamed
                local_vars[v] = '$' + v
                frozen.add(v)
            for w in rest[1:]:
                text = ''.join(t for t, _ in w)
                if text.startswith('-') and 'n' in text or set(text.split('=', 1)[0]) & set('$`'):
                    return False   # declare -n, read "$NAME": the name written is not known
                if (m := re.match(r'[A-Za-z_][A-Za-z0-9_]*', text)):
                    if m.group(0) in PROTECTED:
                        return False
                    local_vars[m.group(0)] = '$' + m.group(0)
                    frozen.add(m.group(0))
            return 'set'
        if name in DIRCMDS:
            args = [_value(w, local_vars) for w in rest[1:]]
            if (k or len(args) > 1 or None in args
                    or any(not a or a.startswith(('-', '+')) or '$' in a or set(a) & _GLOB for a in args)):
                return False
            state['moved'] = True
            local_vars['OLDPWD'] = cwd or '$OLDPWD'
            if name == 'popd':
                if args or not dirs or state.get('stack_unknown'):
                    return False
                cwd = dirs.pop()
            else:
                if name == 'pushd':
                    if not args:
                        return False
                    dirs.append(cwd)
                cwd = _resolve(args[0] if args else os.path.expanduser('~'), cwd)
            if cwd and not os.path.isdir(cwd) or state['fs']:   # it may fail: mv, ln, git, rm changed folders
                if name == 'pushd':
                    return False
                cwd, local_vars['PWD'], local_vars['OLDPWD'] = None, '$PWD', '$OLDPWD'
                # a failed cd or popd leaves both alone, and an && after it never runs
                return 'cd-failed'
            if sep != ';':
                cwd = None   # after && or || the change may not have happened, so
                local_vars['OLDPWD'] = '$OLDPWD'   # OLDPWD and the stack are unknown too
                state['stack_unknown'] = state.get('stack_unknown') or name != 'cd'
            local_vars['PWD'] = cwd or '$PWD'
            return 'cd'
        if os.path.basename(name) == 'rm':
            state['rms'] += 1
            state['fs'] = True
            if state['guard'] is not None:
                return False
            opts = True
            for w in rest[1:]:
                text = ''.join(t for t, _ in w)   # rm reads "-rf" as options too
                if opts and text == '--':
                    opts = False
                    continue
                if opts and text.startswith('-'):
                    continue
                v = _value(w, local_vars)
                if opts and v and v.startswith('-'):
                    return False   # F=-rf; rm $F x: options from a variable
                parts = [p for p in (v or '').split('/') if p]
                if not v or parts and ('..' in parts or '.' in parts[1:] or parts[-1] == '.'):
                    return False   # "", ./ and .. are refused by rm, not the cwd
                if '[' in v:
                    return False   # [^x] and [[:alpha:]] mean something else to Python's glob
                if cwd is None and not os.path.isabs(v):
                    return False
                targets.append(_resolve(v, cwd))
            return True
        return False   # an unknown command could be a function or alias

    words, sep, closed, piped, redir = [], ';', False, False, False
    for t in toks + [';']:
        if redir:   # 2> file, >> file, >& 2, >| file: skip the operator and its word
            if not isinstance(t, str):
                redir = False
            elif t not in ('>', '&', '|'):
                return None
            continue
        if t in ('<', '>'):
            name = next((w[0][0] for w in words if not _ASSIGN.match(w[0][0])), None)
            if name not in FOLLOW | SETTERS:
                return None
            redir = True
            continue
        if t == '|':   # a pipe of followed commands; cd, rm or an assignment there is refused
            if not words or run(words, sep) not in ('follow', 'pred', 'set'):
                return None
            words, piped = [], True
            continue
        if t in (';', '&&', '||', ')'):
            r = run(words, sep) if words else None
            if words and not r or piped and r not in ('follow', 'pred', 'set'):
                return None
            r, piped = 'pred' if piped else r, False   # with pipefail any stage decides
            if not words and t != ';' and not closed:
                return None
            if t in ('&&', '||') and r != 'cd' and not (t == '&&' and r == 'follow') \
                    and state['guard'] is None:
                state['guard'] = len(scopes)
            elif t in (';', ')') and state['guard'] == len(scopes):
                state['guard'] = None
            words, closed = [], False
            if t == ')':
                if not scopes:
                    return None
                cwd, local_vars, dirs = scopes.pop()
                closed = True
            else:
                sep = t
        elif t == '(':
            if words or closed:
                return None   # f() or a zsh glob group like dist (src)
            scopes.append((cwd, dict(local_vars), list(dirs)))
            sep = ';'
        elif isinstance(t, str) or closed:
            return None
        else:
            words.append(t)
    if scopes or ('||' in toks and state['moved']) or state['rms'] != len(calls):
        # the last: an rm inside $( ) or ` `, which the walk above never sees
        return None
    return targets


# Paths we refuse to delete even when approved — a parser slip must never nuke
# the home dir or the filesystem root. realpath and case-folding catch a
# symlink to HOME or a differently cased spelling of it.
def _is_catastrophic(ap):
    home = os.path.realpath(os.path.expanduser("~"))
    return ap == "" or os.path.realpath(ap).lower() in {
        p.lower() for p in ("/", home, os.path.dirname(home))}


def refusal(p):
    """(path, why) if a parsed target must never be deleted, else None.

    The path is for display only. It is redacted again because _expand() fills
    in environment values that load() never saw."""
    if "$" in p:
        return _redact(p), "unresolved shell variable"
    ap = os.path.abspath(p)
    # A glob is checked after expansion: each hit, and the folder it empties (~/*).
    hits = [x for h in glob.glob(ap) for x in (h, os.path.dirname(h))] if glob.has_magic(ap) else []
    if any(map(_is_catastrophic, [ap] + hits)):
        return _redact(ap), "refused: catastrophic path"
    return None


def triage(e):
    """Parse an entry the way --run does, without touching the filesystem.

    Returns (targets, review). `review` lists every (path, why) that stops --run
    from fully processing the entry, so an empty list means actionable. Nothing
    is inferred or retired here: an entry with any review reason stays queued
    until someone drops it with --remove.
    """
    cmd, cwd = e.get("cmd", ""), e.get("cwd") or ""
    if e.get("_redacted_path_field"):
        # The path no longer matches reality.
        return [], [(None, "cmd/cwd was credential-redacted")]
    if not isinstance(cmd, str) or not isinstance(cwd, str):
        return [], [(None, "malformed entry")]
    targets = extract_targets(cmd, cwd)
    if targets is None:
        return [], [(None, "shell construct --run does not follow")]
    if not targets:
        return [], [(None, "no delete targets parsed")]
    return targets, [r for r in map(refusal, targets) if r]


def runnable(targets):
    """The targets --run would still delete, redacted for display."""
    return [_redact(t) for t in targets if not refusal(t)]


def stats(entries):
    reviews = [review for _, review in map(triage, entries) if review]
    reasons = {}
    for review in reviews:
        for why in {why for _, why in review}:  # entries per reason, not targets
            reasons[why] = reasons.get(why, 0) + 1
    return {"total": len(entries), "actionable": len(entries) - len(reviews),
            "review_required": len(reviews), "reasons": reasons}


def delete_targets(targets):
    cr = _careful_rm()
    deleted, missing, errors, skipped = [], [], [], []
    for p in targets:
        refused = refusal(p)
        if refused:
            skipped.append(refused)
            continue
        ap = os.path.abspath(p)
        hits = glob.glob(ap)
        if not hits:
            missing.append(ap)
            continue
        for h in hits:
            _, label = cr.classify(h)
            try:
                if os.path.isdir(h) and not os.path.islink(h):
                    shutil.rmtree(h)
                else:
                    os.remove(h)
                deleted.append((h, label))
            except OSError as e:
                errors.append((h, str(e)))
    return deleted, missing, errors, skipped


def run_entry(entries, n):
    """Delete entry n's parsed targets; drop the entry iff fully resolved.
    Returns True if the entry was dropped."""
    e = entries[n]
    print(f"\n[{n}] in {e.get('cwd') or '?'}")
    targets, review = triage(e)
    if not targets:
        print(f"    ⚠ {review[0][1]} — left in queue for manual review, not auto-run")
        return False
    deleted, missing, errors, skipped = delete_targets(targets)
    for h, label in deleted:   # paths can hold expanded env values: display them redacted
        print(f"    ✓ deleted: {_redact(h)} — {label}")
    for ap in missing:
        print(f"    · already gone: {_redact(ap)}")
    for h, msg in errors:
        print(f"    ✗ error: {_redact(h)} — {_redact(str(msg))}")
    for p, why in skipped:
        print(f"    ⚠ skipped: {_redact(p)} — {why}")
    if review:                 # a review_required entry leaves only by --remove
        print(f"    → kept entry [{n}] for review: {review[0][1]}; --remove drops it once checked by hand")
        return False
    if errors or skipped:
        print(f"    → kept entry [{n}] (unresolved targets above); --remove drops it once checked by hand")
        return False
    entries.pop(n)
    print(f"    → cleared entry [{n}]")
    return True


def main():
    args = sys.argv[1:]

    if args and args[0] == "--append":
        # check-careful.sh pipes one JSON entry in. Appending through here (not
        # `>> $CLEANUP_LOG`) is what puts hook appends and sweep rewrites under
        # the SAME lock.
        raw = sys.stdin.read().strip()
        if not raw:
            return
        try:
            entry = json.loads(raw)
        except ValueError:
            entry = {"cmd": raw, "cwd": "", "reason": "", "ts": 0}
        append(entry)
        return

    if args and args[0] == "--remove":
        try:
            n = int(args[1])
        except (IndexError, ValueError):
            print("usage: cleanup-sweep.py --remove N", file=sys.stderr)
            sys.exit(2)
        # Whole read-modify-write under one lock: it does no slow work.
        with queue_lock():
            entries = load()
            if 0 <= n < len(entries):
                entries.pop(n)
                save(entries)
        return

    with queue_lock():
        entries = load()  # consistent snapshot (save() truncates in place)

    if args and args[0] == "--count":
        # wrapup's `jq --argjson` and scorecard's int() both parse this: never
        # print anything but one integer here.
        print(stats(entries)["actionable"])
        return
    if args and args[0] == "--stats-json":
        print(json.dumps(stats(entries)))
        return
    if args and args[0] == "--json":
        for i, e in enumerate(entries):
            targets, review = triage(e)
            e = dict(e)
            e["i"] = i
            e["status"] = "review_required" if review else "actionable"
            e["runnable"] = runnable(targets)
            e["review"] = [{"target": t, "why": why} for t, why in review]
            print(json.dumps(e))
        return
    if args and args[0] == "--run":
        try:
            n = int(args[1])
        except (IndexError, ValueError):
            print("usage: cleanup-sweep.py --run N", file=sys.stderr)
            sys.exit(2)
        if not (0 <= n < len(entries)):
            print(f"no entry [{n}] (queue has {len(entries)})", file=sys.stderr)
            sys.exit(2)
        e = entries[n]
        if run_entry(entries, n):
            drop_entries([e])
        return
    if args and args[0] == "--run-all":
        if not entries:
            print("🧹 No cleanups pending.")
            return
        dropped = []
        for n in range(len(entries) - 1, -1, -1):  # descending: indices stay valid
            e = entries[n]
            if run_entry(entries, n):
                dropped.append(e)
        drop_entries(dropped)
        print(f"\n=== {len(entries)} entr{'y' if len(entries) == 1 else 'ies'} remaining ===")
        return

    # default: human-readable report
    if not entries:
        print("🧹 No cleanups pending.")
        return
    s = stats(entries)
    print(f"🧹 {s['total']} cleanup(s) pending (deferred during unattended runs): "
          f"{s['actionable']} actionable, {s['review_required']} to review")
    for i, e in enumerate(entries):
        print(f"\n[{i}] in {e.get('cwd') or '?'}")
        print(f"    $ {e.get('cmd', '')}")
        for ln in (e.get("reason", "") or "").splitlines():
            print(f"    {ln}")
        targets, review = triage(e)
        for t, why in review:
            print(f"    ⚠ to review: {t + ' — ' if t else ''}{why}")
        for t in runnable(targets):
            print(f"    · --run would delete: {t}")


if __name__ == "__main__":
    main()
