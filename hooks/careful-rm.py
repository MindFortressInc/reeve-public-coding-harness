#!/usr/bin/env python3
"""Analyze a shell command (on stdin) for risky `rm -r` deletes.

Prints a plain-English, itemized WARN to stdout when an `rm -r` targets
anything that isn't routine/regenerable. Prints NOTHING when every target is
safe (virtualenv / build cache / test DB / temp / log) or when there's no
gated recursive rm. Quote-, comment-, newline-, and redirection-aware, so
`rm` mentioned inside a quoted argument or after a `#` comment is not treated
as a real delete. A heredoc body may be read by a shell, so an rm in it is
treated as one, except in the `$(cat <<EOF ...)` text idiom.

Used by check-careful.sh. Kept as a real parser because a bash word-loop
mis-reads comments, newlines, and quotes.
"""
import functools
import os
import re
import sys
import shlex

ASSIGN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*=')
BODY = '\x01'   # marks a segment from a heredoc body; a user cannot type it
LINE = '\x05'   # marks a heredoc line read as a command only if its quoting holds
QUOTED = {'<': '\x03', '>': '\x04'}
UNQUOTE = str.maketrans({v: k for k, v in QUOTED.items()})
OPEN = '\x02'   # last segment when a quote, ( or $( is never closed
WORD = 'word'    # stack marker: a ( inside a word, not a subshell
HEREDOC = re.compile(r"<<(-?)[ \t]*([^\s;&|<>()]+)")
KEYWORDS = {'!', '{', '}', 'do', 'then', 'else', 'elif', 'if', 'while', 'until'}
SHELLS = {'sh', 'bash', 'zsh', 'dash', 'ksh', 'fish', 'su', 'flock'}   # each runs its -c script
RUNS_TEXT = SHELLS | {'eval', 'trap', 'watch', 'source', '.'}
FIND_EXEC = {'-exec', '-execdir', '-ok', '-okdir'}
# a heredoc line that starts with one of these is read as a command, wherever the body goes
LINE_CMDS = {'rm', 'sudo', 'doas', 'env', 'nohup', 'time', 'command', 'exec', 'xargs', 'find',
             'nice', 'timeout', 'for', 'if', 'while', 'until'}
# rm in their arguments is text, or another tool's delete (git rm, aws s3 rm, a remote host's rm)
NOT_LOCAL_RM = {'git', 'echo', 'printf', 'grep', 'egrep', 'fgrep', 'rg', 'man', 'aws', 'gsutil', 'gcloud', 'ssh'}
# ... and a package manager's own remove subcommand. Not `npm exec rm` (that is the host's rm), nor
# any rm run through docker, podman or kubectl: a container path can be a folder on this machine.
PKG_REMOVE = {'npm': {'rm', 'r', 'remove', 'uninstall', 'un'}, 'pnpm': {'rm', 'remove', 'uninstall', 'un'},
              'yarn': {'remove'}}
ROOT = ''   # the whole command, set by main()


@functools.lru_cache(maxsize=None)
def _redefined(name, root):
    """A function or alias of that name in the command runs whatever it was given."""
    n = re.escape(name)
    return re.search(r'(^|[\s;&|(){}])%s\s*\(\s*\)|function\s+%s\b|alias\s+(?:[^;&|\n]*[\s\'"])?[\'"]?%s=' % (n, n, n), root)


def segments(s, q=None):
    """Split a command into the simple commands it runs.

    Breaks on unquoted ; & | newlines, parens and backticks, and emits each
    ( ) && || | & as its own segment. Descends into $( ) and `...` inside
    double quotes and unquoted heredoc bodies too, where the shell still runs
    them. Strips comments (a # that starts a word). A heredoc body is parsed as
    commands, since a shell may read it, except in the $(cat <<EOF ...) idiom,
    where it is only text. Segments from a body are prefixed with BODY, so
    rm_calls never reports an rm there as direct.
    """
    segs, buf, stack, heredocs = [], [], [], []   # stack: (closer, outer buf, outer quote)
    braces = 0   # open ${ }, where # is not a comment
    i, n = 0, len(s)
    while i < n:
        c = s[i]
        if q == "'":                  # single quotes: copy verbatim until closed
            buf.append(c)
            q = None if c == "'" else q
            i += 1
        elif c == '\\':
            if s[i + 1:i + 2] != '\n':  # backslash-newline joins the lines
                buf.append(s[i:i + 2])
            i += 2
        elif q is None and stack and c == stack[-1][0]:   # closes ( $( or `
            _, outer, oq = stack.pop()
            if outer == WORD:   # time (rm ...), f() (rm ...): the group may run, so parse it too
                segs.append(BODY + ''.join(buf[oq:]))
                buf.append(c)
            else:
                segs += [''.join(buf), ')']
                buf, q = ([], None) if outer is None else (outer + ['$()'], oq)
            i += 1
        elif s.startswith('$(', i) or c == '`':           # command substitution
            stack.append((c if c == '`' else ')', buf, q))
            segs.append('(')
            buf, q = [], None
            i += 1 if c == '`' else 2
        elif q:                       # "..." or an unquoted heredoc body ('<<')
            buf.append(c)
            q = None if c == q else q
            i += 1
        elif s.startswith("$'", i):   # ANSI-C quote, where \' does not close it
            j = i + 2
            while j < n and s[j] != "'":
                j += 2 if s[j] == '\\' else 1
            buf.append(s[i:j + 1])
            i = j + 1
        elif s.startswith('${', i):
            braces += 1
            buf.append(c)
            i += 1
        elif c == '}' and braces:
            braces -= 1
            buf.append(c)
            i += 1
        elif c == '#' and not braces and (not buf or buf[-1] in (' ', '\t', '\n', '(')):   # comment
            while i < n and s[i] != '\n':
                i += 1
        elif s[i - 1:i] != '<' and (m := HEREDOC.match(s, i)):   # <<< never matches HEREDOC
            delim = re.sub(r"[\\'\"]", '', m.group(2))
            # The body is parsed as commands when a shell, eval or trap reads it: as the
            # command's input, piped on to one, or as $(cat <<EOF) run as a command. The commit
            # idiom git/gh ... "$(cat <<EOF)" is text, whatever the title's words are, and so
            # is X="$(cat <<EOF)"; only the quotes keep the body one word. Any
            # other body is text except lines that start like a command or chain an rm (a
            # script written to a file or a variable, at, make, sudo -s ...); an unquoted
            # EOF still runs its $( ).
            outers = [''.join(o).split() for _, o, _ in stack if isinstance(o, list)]
            inner = outers[-1] if stack and isinstance(stack[-1][1], list) else None
            eol = s.find('\n', m.end())
            line = (''.join(buf) + s[m.end():n if eol < 0 else eol]).replace('"', '').replace("'", '')
            rest = [w for w in inner or [] if not ASSIGN.match(w)]
            message = (inner is not None and stack[-1][2] == '"'
                       and (not rest or os.path.basename(rest[0]) in ('git', 'gh'))
                       and rest[1:2] not in (['bisect'], ['submodule']))   # these run their arguments
            if ({os.path.basename(w) for w in line.split() + sum(outers[:-1] if message else outers, [])} & RUNS_TEXT
                    or inner == []):
                mode, lines = None, False
            else:
                mode = m.group(2) == delim and '<<'
                lines = not (line.split()[:1] == ['cat'] and message)
            heredocs.append((delim, m.group(1), mode, lines))
            buf.append(m.group(0))
            i = m.end()
        elif c == '(' and not (all(w in KEYWORDS for w in ''.join(buf).split())
                               or ''.join(buf).rstrip()[-1:] in ('<', '>', '=')):
            buf.append(c)                 # f(, X[(, zsh glob group dist (src): part of a word
            stack.append((')', WORD, len(buf)))
            i += 1
        elif c == '|' and stack and stack[-1][1] == WORD:   # zsh (a|b)
            buf.append(c)
            i += 1
        elif c == '(' and ''.join(buf).rstrip()[-1:] in ('<', '>'):   # <( ) is read like $( )
            stack.append((')', buf, q))
            segs.append('(')
            buf = []
            i += 1
        elif c in '()':
            segs += [''.join(buf), c]
            buf = []
            if c == '(':
                stack.append((')', None, None))
            i += 1
        elif c in '&|' and (s[i - 1:i] in ('<', '>') or s[i + 1:i + 2] == '>'):   # 2>&1 &> >|
            buf.append(c)
            i += 1
        elif c in ';&|\n':
            segs.append(''.join(buf))
            buf = []
            if c == '\n':
                for delim, dash, mode, lines in heredocs:   # None: commands, '<<': text with $( ), False: text
                    body, found = [], False
                    while i < n:
                        end = s.find('\n', i + 1)
                        end = n if end < 0 else end
                        line, i = s[i + 1:end], end
                        if line == delim or (dash and line.lstrip('\t') == delim):
                            found = True
                            break
                        body.append(line)
                    if not found:   # no end line: not a heredoc after all ($((1<<n))), or a lost one
                        mode = None
                    if mode is not False:
                        segs += [BODY + x for x in segments('\n'.join(body), mode)]
                    if lines and mode is not None:
                        segs += [LINE + x for x in body
                                 if os.path.basename((x.lstrip(' \t({').split() or [''])[0])
                                 in LINE_CMDS | RUNS_TEXT or re.search(r'(^|[;&|])\s*(\w+=\S*\s+)*rm\s', x)]
                heredocs = []
            else:
                op = c * 2 if s[i + 1:i + 2] == c else c
                if c != ';':
                    segs.append(op)
                i += len(op) - 1
            i += 1
        else:
            if c in '"\'':
                q = c
            buf.append(c)
            i += 1
    if q != '<<':
        segs.append(''.join(buf))
    segs += [''.join(outer) for _, outer, oq in reversed(stack) if outer and outer != WORD and oq != '<<']
    return segs + [OPEN] if stack or q not in (None, '<<') else segs


def words(seg, mark=False):
    """Shell words of seg. With mark, a quoted < or > comes back as its QUOTED
    stand-in, so a quoted file name is never read as a redirection."""
    if mark:
        out, q = [], None
        for i, c in enumerate(seg):
            if q and c in '<>' and not (q == '"' and seg[i - 1] == '\\'):
                c = QUOTED[c]
            elif c == q and not (q == '"' and seg[i - 1] == '\\'):
                q = None
            elif q is None and c in '"\'' and seg[i - 1:i] != '\\':
                q = c
            out.append(c)
        seg = ''.join(out)
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.split()


def _other_tool(toks, j, x):
    """True if toks[x], after the command at j, is a tool whose rm is not the host's."""
    pkg = toks[x + 1] in PKG_REMOVE.get(toks[x], ())
    if toks[x - 1] == '--':   # kubectl exec pod -- git; but docker exec -- git names a container
        return 'kubectl' in toks[j:x] and (toks[x] in NOT_LOCAL_RM or pkg)
    if toks[x - 1].startswith('-') or (toks[x - 1] == 'exec' and x != j + 1):   # j + 1: the shell's own exec
        return False
    # docker exec -it web pnpm rm; but in docker exec -u root pnpm rm, pnpm is the container
    ran = 'exec' in toks[j + 1:x - 1]
    if ran and not re.match(r'[^-]|-[itdT]+$|-[uwe].|--.+=|--(tty|interactive|detach|privileged|no-TTY)$', toks[x - 2]):
        return False
    return toks[x] in NOT_LOCAL_RM or (pkg and ran)


def rm_calls(cmd, direct=True):
    """Yield (args, direct) for every rm the command runs.

    rm is matched by basename (/bin/rm) anywhere in a segment, which covers
    wrappers (sudo, env, xargs, find -exec, ...) without modelling their
    options. A shell's -c script, a trap action and eval's or watch's arguments
    are parsed too. direct is False unless rm is the segment's own command,
    outside any wrapper or nested shell.
    """
    for seg in segments(cmd):
        if seg.startswith(LINE):   # a heredoc line: lost quoting there means it was prose
            yield from (c for c in rm_calls(seg[1:], False) if c[0] != [OPEN])
            continue
        if seg == OPEN:   # the quoting was lost: what follows cannot be accounted for
            yield [OPEN], False
            continue
        if seg.startswith(BODY):   # a heredoc body line: a shell may run it, but not here
            yield from rm_calls(seg[1:], False)
            continue
        toks = words(seg)
        j = 0
        while j < len(toks) and (toks[j] in KEYWORDS or ASSIGN.match(toks[j])):
            j += 1
        head = os.path.basename(toks[j]) if j < len(toks) else ''
        if (head in NOT_LOCAL_RM or toks[j + 1:j + 2] and toks[j + 1] in PKG_REMOVE.get(head, ())) \
                and not _redefined(toks[j], ROOT):   # /usr/bin/git is never the function git
            continue
        for k in range(j, len(toks)):
            name = os.path.basename(toks[k].lstrip('{').lstrip('='))   # zsh {rm -rf x}, =rm
            if name == 'rm':
                end = next((x for x in range(k + 1, len(toks)) if toks[x] in (';', '+')), len(toks))
                # xargs git rm / env X=1 aws s3 rm: that tool's rm (but not sudo -u git rm, or
                # docker exec git rm: a container of that name)
                if not any(_other_tool(toks, j, x)
                           and not FIND_EXEC & set(toks[x + 1:k]) for x in range(j + 1, k)):
                    marked = words(seg, True)
                    args = marked[k + 1:end] if len(marked) == len(toks) else toks[k + 1:end]
                    yield args, direct and k == j   # find -exec rm ... ; stops at ;
                break
            if name in ('eval', 'watch'):
                yield from rm_calls(' '.join(toks[k + 1:]), False)
                break
            if name == 'trap':
                action = next((t for t in toks[k + 1:] if not t.startswith('-')), None)
                if action is not None:
                    yield from rm_calls(action, False)
                break
            if name in SHELLS:
                c = next((x for x in range(k + 1, len(toks))
                          if re.fullmatch(r'-[A-Za-z]*c[A-Za-z]*', toks[x])), None)
                script = next((t for t in toks[c + 1:] if not t.startswith('-')), None) if c else None
                if script is not None:
                    yield from rm_calls(script, False)
                    break


def classify(t):
    """Return (is_safe, plain_label) for one rm target."""
    # /tmp/../srv, /x/link/../../tmp/y, /tmp/$X and /tmp/{a,..} are not temp paths
    if (t.startswith(('/tmp/', '/private/tmp/', '/var/folders/'))
            and '..' not in t.split('/') and not set('$`{') & set(t)
            and os.path.normpath(t) not in ('/tmp', '/private/tmp', '/var/folders')):
        return True, "temp file"
    t = os.path.normpath(t)
    base = t.rsplit('/', 1)[-1]
    low = t.lower()
    if base in ('venv', 'virtualenv') or base.startswith('.venv'):
        return True, "Python virtualenv (regenerable)"
    artifacts = {'node_modules', '.next', 'dist', 'build', '__pycache__',
                 '.cache', '.turbo', 'coverage', '.pytest_cache',
                 '.mypy_cache', '.ruff_cache'}
    if base in artifacts or base.endswith('.egg-info'):
        return True, "build/cache artifact (regenerable)"
    db_suffixes = ('.db', '.db-shm', '.db-wal', '.db-journal',
                   '.sqlite', '.sqlite3', '.sqlite-shm', '.sqlite-wal')
    if low.endswith(db_suffixes):
        if 'test' in low or base.startswith('.'):
            return True, "local test database (regenerable)"
        return False, "a database file — NOT clearly a test DB"
    if low.endswith(('.log', '.tmp', '.pyc', '.pyo', '.swp')):
        return True, "log / temp file"
    return False, "not a recognized build/temp artifact"


def is_recursive(args):
    for a in args:
        if a.startswith('--'):
            if len(a) > 2 and '--recursive'.startswith(a):
                return True
        elif a.startswith('-') and ('r' in a or 'R' in a):
            return True
    return False


def rm_targets(args):
    """Yield real delete targets, skipping flags and redirections."""
    skip_next = False
    for a in args:
        if skip_next:
            skip_next = False
            continue
        if a.startswith('-'):
            continue
        if '>' in a or '<' in a:               # a redirection: any target is glued before it
            head = re.split('[<>]', a, 1)[0].rstrip('&')
            if head and not head.isdigit():
                yield head.translate(UNQUOTE)
            if a.endswith(('>', '<')) or re.fullmatch(r'[0-9&]*>[|!&]', a):   # operator -> file is next
                skip_next = True
            continue
        yield a.translate(UNQUOTE)


def main():
    global ROOT
    lines, any_unsafe, cmd = [], False, sys.stdin.read()
    # Without comments. One with a quote, $ or \ before or in it stays: it may not be a comment.
    ROOT = re.sub(r'(?m)^((?:[^#\'"`\\$\n]|(?<=\S)#)*)(?<!\S)#[^\'"`\n]*$', r'\1', cmd)
    for args, _ in rm_calls(cmd):
        if args == [OPEN]:
            if re.search(r'rm\s+(-\S+\s+)*(-[a-zA-Z]*[rR]|--recursive)', cmd):
                any_unsafe = True
                lines.append("  ⚠ quoting the parser could not follow — cannot be checked")
            continue
        if not is_recursive(args):
            continue
        targets = list(rm_targets(args))
        if not targets:               # xargs / find supply the paths at run time
            any_unsafe = True
            lines.append("  ⚠ paths supplied at run time — cannot be checked")
        for t in targets:
            safe, label = classify(t)
            any_unsafe = any_unsafe or not safe
            lines.append(f"  {'✓' if safe else '⚠'} {t} — {label}")
    if any_unsafe:
        sys.stdout.write(
            "This 'rm' permanently deletes the items below. "
            "✓ = routine/regenerable, ⚠ = please check before approving:\n"
            + "\n".join(lines))


if __name__ == '__main__':
    main()
