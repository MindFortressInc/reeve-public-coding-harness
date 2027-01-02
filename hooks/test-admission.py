#!/usr/bin/env python3
"""Machine-wide local test admission.

PreToolUse Bash gate that bounds how much pytest one Mac runs at once, for
EVERY fleet: Claude subagents, bulldozer/babysit workers, and the `claude -p`
workers Codex spawns (they load ~/.claude/settings.json hooks too -- 184
PreToolUse events in one Codex-spawned session, measured 2026-09-25).

2026-09-25: a Codex /orchestrate (5 `claude -p` workers) and a Claude /execute
(9 builders, "run the full suite with -n auto" in every brief) overlapped. 39+
full-suite runs at 14 xdist workers each (~4GB/run) took the 64GB Mac to
37.5/38.9GB swap; minute-long runs took 2h14m-2h31m and their red was thrash.
Codex throttled its own workers mid-run; that rule lived in one brief file and
never reached the other fleet. So the limit lives here, below every harness.

Rules, DENY only:
  1. Worker cap: `-n auto|logical` or `-n N` with N > TEST_MAX_WORKERS (2).
  2. Full-suite admission: at most TEST_MAX_FULL (1) full-suite runs alive.
     "Full" = no positional path, or only a test root (tests/, .).
  3. Machine-wide load: live xdist workers + serial pytest
     controllers + this run's workers <= TEST_MAX_TOTAL_WORKERS (10). The
     per-command cap alone let two `-n 2` runs, or nine builders, stack.
     Jobs of the machine's own self-hosted GitHub Actions runners don't count
     here or in rule 2. A refused run that names no test files is sent to CI.
  4. No `--timeout=0`: it switches off pytest-timeout, the one
     in-process brake on a runaway.
  5. Vitest: with no cap it starts one worker per core minus one. A run --
     `vitest`, `npx|pnpm|yarn vitest`, `node .../vitest.mjs`, or an npm/pnpm/yarn
     script whose package.json body runs vitest (nested `npm run` and workspace
     selectors followed) -- must carry VITEST_MAX_WORKERS (v4) +
     VITEST_MAX_THREADS/FORKS (v2) <= TEST_MAX_WORKERS, or, on an installed
     vitest 4+, `--maxWorkers=N` <= it; and is held to rule 3. The deny hands
     back the env form: it passes through package-manager scripts and in v4
     overrides the config file. Live vitest workers count toward rule 3: fork
     workers carry `--require .../vitest/suppress-warnings.cjs`; a controller
     with none (threads pool) counts as TEST_MAX_WORKERS. Fails open on a
     script body that launches vitest through something other than a package
     manager (a shell script, concurrently, npm-run-all) and on `cd $VAR`.

Wrapper scripts are read too: a `cap.sh` running `pytest -n 2 --timeout=0`
once slipped past and panicked the kernel. A segment that executes a shell script
(`./x.sh`, `/abs/x.sh`, `bash|sh|zsh x.sh`) has the script's pytest lines held
to rules 1, 3 and 4, and its vitest lines to rule 5; what a sourced file does
to the caps and the directory carries on after it. Rule 2 is not applied
inside scripts: their path args are usually variables. An unreadable or
oversized script fails open, and so do arguments a caller forwards into a
script or `bash -c` body (`"$@"`, `$1`).

WHY DENY, NEVER REWRITE: PreToolUse `updatedInput` does not chain. With two
rewriting hooks on one command only one rewrite lands and the winner is
nondeterministic (measured: HOOK_A one run, HOOK_B the next), so a `-n 2`
rewrite would silently lose to bash-stdin-guard.py on any heredoc command. A
deny beat both rewrites, even under bypassPermissions.

Liveness comes from `ps`, so a crashed or finished run frees its slot with
nothing to reap. A claim file covers the gap between admission and the pytest
process appearing (cd, fetch, venv start): it holds its workers until they are
seen under the shell running its command, and is ignored past CLAIM_TTL. A
session's own full-suite claim never blocks it, but its worker claims count:
it can admit another run before its first shows up in `ps`.

Escape hatch: TEST_ADMISSION_BYPASS=1 inline or in the env (logged).
Ledger: JSONL at TEST_ADMISSION_LOG (default ~/.claude/test-admission.log).
The gate fails OPEN on its own errors -- a bug here must not brick Bash.
"""
import fcntl
import fnmatch
import functools
import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
import warnings

HOME = os.path.expanduser("~")
STATE_DIR = os.environ.get("TEST_ADMISSION_DIR", f"{HOME}/.claude/test-admission")
LEDGER = os.environ.get("TEST_ADMISSION_LOG", f"{HOME}/.claude/test-admission.log")
PS_FILE = os.environ.get("TEST_ADMISSION_PS_FILE")  # tests: stub `ps` output
CLAIM_TTL = 30


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


MAX_WORKERS = _int_env("TEST_MAX_WORKERS", 2)
MAX_FULL = _int_env("TEST_MAX_FULL", 1)
MAX_TOTAL = _int_env("TEST_MAX_TOTAL_WORKERS", 10)
SCRIPT_MAX_BYTES = 64 * 1024
SHELLS = {"bash", "sh", "zsh"}
XDIST_WORKER = "import sys;exec(eval(sys.stdin.readline()))"
RUNNER_WORKER = re.compile(r"\S*/Runner\.Worker(\s|$)")  # argv[0] only: the process that runs one CI job

# pytest options that consume the NEXT token as their value.
VALUE_OPTS = {
    "-n", "--numprocesses", "-k", "-m", "-p", "-c", "-o", "-W", "-r",
    "--dist", "--rootdir", "--timeout", "--maxfail", "--tb", "--junitxml",
    "--junit-xml", "--basetemp", "--log-level", "--durations", "--ignore",
    "--ignore-glob", "--deselect", "--confcutdir", "--override-ini",
    "--maxprocesses", "--timeout-method", "--color", "--capture",
    "--cov", "--cov-report", "--cov-config", "--cov-fail-under",
}
# Options under which pytest collects or reports but runs no tests: exempt.
NO_RUN_OPTS = {"--collect-only", "--co", "--version", "-V", "-h", "--help",
               "--fixtures", "--markers"}
TEST_ROOTS = {"tests", "tests/", ".", "./", "./tests", "./tests/", "test", "test/"}
WRAPPERS = {"env", "nice", "nohup", "time", "exec", "command", "caffeinate", "cross-env", "sudo"}
# Per wrapper, the options that take the next token as their value (`nice -n 5`, `env -u X`).
WRAPPER_VALUE_OPTS = {"nice": {"-n"},
                      "env": {"-u", "--unset", "-C", "--chdir", "-S", "--split-string", "-P", "-L", "-U"},
                      "sudo": {"-u", "-g", "-p", "-C", "-D", "-h", "-U", "-T", "-r", "-t", "--user",
                               "--group",
                               "--prompt", "--chdir", "--close-from", "--host", "--other-user", "--role",
                               "--type", "--command-timeout"},
                      "caffeinate": {"-t", "-w"}, "exec": {"-a"}}
SEPARATORS = {";", "&&", "||", "|", "&", "(", ")", "|&"}
# Shell words that can head a simple command without being the command.
CONTROL = {"if", "then", "elif", "else", "do", "while", "until", "!", "{"}
ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
# Builtins that set shell variables like a bare assignment; with -x they export like `export`.
DECLARE = {"declare", "typeset", "local", "readonly"}
UNKNOWN_CAP = "?"  # a cap whose value the gate cannot see (`export NAME` of an untracked shell value)

# vitest. v4 reads VITEST_MAX_WORKERS, v2 the THREADS/FORKS pair.
VITEST_ENV = ("VITEST_MAX_WORKERS", "VITEST_MAX_THREADS", "VITEST_MAX_FORKS")
VITEST_NO_RUN = {"-h", "--help", "-v", "--version"}
VITEST_NO_RUN_CMDS = {"init"}  # not `list`: it collects in the worker pool
VITEST_WORKER = re.compile(r"vitest\S*/suppress-warnings\.cjs")
# vitest 2 retitles its processes, so ps shows `node (vitest)` / `node (vitest 3)`, not argv.
VITEST_TITLE = re.compile(r"\S*node\S* \(vitest( \d+)?\)")
# Options that take the next token as their value, so it is not a file filter. An
# option missing here reads its value as a filter: the run gets the "wait" wording.
VITEST_VALUE_OPTS = {"-c", "--config", "-r", "--root", "--reporter", "--outputFile", "--pool", "--project",
                     "-t", "--testNamePattern", "--maxWorkers", "--max-workers", "--environment", "--mode",
                     "--testTimeout", "--hookTimeout", "--retry", "--bail", "--exclude"}
VITEST_SELECT = re.compile(r"--(dir|changed|shard)(=|$)")  # options that select files themselves
VITEST_RUN_CMDS = {"run", "watch", "dev"}  # commands that select none
VITEST_POOL_OVERRIDE = re.compile(r"--poolOptions\.\w+\.max(Forks|Threads)\b")
# v2 pools default min* to cores-1 and tinypool refuses min > max, so a max-only cap
# fails before any test runs: the suggested fix sets these too.
VITEST_MIN_ENV = ("VITEST_MIN_THREADS", "VITEST_MIN_FORKS")
VITEST_CONFIGS = tuple(f"{n}.config.{e}" for n in ("vitest", "vite") for e in ("ts", "mts", "cts", "js", "mjs", "cjs"))
# A config that can define projects (each project's own maxWorkers beats the CLI's), or
# pull one in from a local file the hook doesn't read.
VITEST_PROJECTS = re.compile(r"\b(projects|workspace)\b|(\bfrom|\bimport|\brequire\s*\()\s*\(?\s*['\"`]\.")
NODE_VALUE_OPTS = {"-r", "--require", "--import", "--loader", "--experimental-loader",
                   "--conditions", "-C", "--env-file", "--stack-size", "--title"}
PACKAGE_MANAGERS = {"npm", "pnpm", "yarn"}
TEST_ALIASES = {"test", "t", "tst"}
RUN_ALIASES = {"run", "run-script", "rum", "urn"}
PM_DIR_OPTS = {"--prefix", "-C", "--dir", "--cwd"}
PM_SELECT_OPTS = {"--filter", "-F", "--workspace", "--include"}  # value names or paths members
PM_WS_VALUE_OPTS = PM_SELECT_OPTS | {"--exclude", "--from"}
PM_WS_FLAGS = {"-r", "--recursive", "-ws", "--workspaces", "-A", "--all"}  # every member
PM_VALUE_OPTS = PM_DIR_OPTS | PM_WS_VALUE_OPTS | {"--loglevel", "--workspace-concurrency", "-j", "--jobs"}
PNPM_CONCURRENCY = 4  # pnpm's default workspace-concurrency
EXEC_ALIASES = {"npm": {"exec", "x"}, "pnpm": {"exec", "dlx"}, "yarn": {"exec", "dlx"}}
EXEC = "\0exec"
NPX = {"npx", "pnpx", "bunx"}  # pm_script's name for `exec`/`dlx`: no package.json script can be called this
PACKAGE_MAX_BYTES = 1024 * 1024
PACKAGE_EXPANSIONS = 128  # script expansions per top-level command (a hostile package.json can't stall it)


class Op(str):
    """A shell control operator (`;` `&&` `|` `(` ...), seen unquoted."""


class Word(str):
    """A word holding command substitutions (`"$(npx vitest run)"`, a backtick
    span): .subs are their bodies, which bash runs to build the word."""
    subs = ()


class Redir(str):
    """A redirection as typed (`2>&1`, `>/tmp/o`, `&>/dev/null`): never a
    separator, never re-quoted in a fix text. wants_target: its target is the
    next word (`> f`, or a quoted one: `>"f"`)."""
    wants_target = False
    body = None  # a heredoc's text
    expands = False  # an unquoted heredoc delimiter: bash expands `$( ... )` in the body


def _redir(text, wants_target):
    tok = Redir(text)
    tok.wants_target = wants_target
    return tok


REDIR_OP = re.compile(r"&>>|&>|>>|>\||>&|<<<|<<-|<<|<&|<>|>|<")
MAX_NESTING = 64  # deeper `(` levels share their parent's scope: keeps segments() linear
# Commands whose heredoc is data, not shell: messages (git, gh) and other languages' code.
# Not `cat`: what it prints is too often run (`| bash`, `> run.sh && bash run.sh`, `eval "$(cat ...)"`).
DATA_READERS = {"git", "gh", "jq", "node", "deno", "ruby", "perl", "psql", "mysql", "sqlite3", "osascript", "read"}


class Seg(list):
    """A simple command's words; its redirections (with their targets) are
    kept apart in .redirs, so `> /dev/null vitest run` or `vitest > --help`
    reads as plain `vitest run`, and a fix text can put them back."""

    def __init__(self, words=()):
        super().__init__(words)
        self.redirs = []
        self.writes = []  # (target file, heredoc body): `cat <<EOF > run.sh` (rescanned if run.sh is run)


class Chain(list):
    """An and-or list's items so far; .member: where its current pipeline member starts."""
    member = 0


def _with_redirs(text, seg):
    return " ".join([text] + [_q(t) for t in getattr(seg, "redirs", ())])
CTRL_OP = re.compile(r"&&|\|\||\|&|;;|[;&|()]")


def _newline(line):
    tok = Op("\n")
    tok.line = line  # the line the next command starts on
    return tok


def _ansi(body):
    """The text of a `$'...'` string, escapes decoded as bash does (best effort)."""
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            return body.encode("latin-1", "backslashreplace").decode("unicode_escape")
    except (UnicodeDecodeError, UnicodeEncodeError):
        return body


def _heredoc_word(text, k):
    """(delimiter, index after it, quoted?) for a heredoc word at text[k]:
    quotes, `$'...'` / `$"..."` and backslashes resolved, as bash compares
    it. A quoted delimiter means bash does not expand the body."""
    n, delim, start = len(text), [], k
    while k < n and text[k] in " \t":
        k += 1
    while k < n and text[k] not in " \t\r\n;&|()<>":
        if text[k] == "$" and text[k + 1:k + 2] == "'" and (e := text.find("'", k + 2)) > 0:
            delim.append(_ansi(text[k + 2:e]))  # `$'E\x4fF'`: bash decodes the escapes before comparing
            k = e + 1
        elif text[k] == "$" and text[k + 1:k + 2] == '"':
            k += 1
        elif text[k] in "'\"" and (e := text.find(text[k], k + 1)) > 0:
            delim.append(text[k + 1:e])
            k = e + 1
        elif text[k] == "\\":
            delim.append(text[k + 1:k + 2])
            k += 2
        else:
            delim.append(text[k])
            k += 1
    return "".join(delim), k, any(c in "'\"\\" for c in text[start:k])


def _skip_body(text, k, delim, dash, in_subst=False):
    """(index where the command text resumes, body lines) for a heredoc body
    starting at text[k], the line after `<<delim`. In a `$( ... )`, bash also
    ends it at a `delim)` line, and the `)` then closes the substitution."""
    n, lines = len(text), []
    while k < n:
        j = text.find("\n", k)
        j = n if j < 0 else j
        body = text[k:j].rstrip("\r")
        bare = body.lstrip("\t") if dash else body
        if bare == delim:
            return min(j + 1, n), lines
        if in_subst and bare.startswith(delim) and bare[len(delim):].lstrip().startswith(")"):
            return k + (len(body) - len(bare)) + len(delim), lines
        lines.append(body)
        k = j + 1
    return n, lines


def _subst_end(text, k):
    """Index after the `)` closing a `$(` whose body starts at text[k]:
    nested quotes, substitutions, backticks and heredoc bodies skipped."""
    n, depth, pending = len(text), 1, []
    while k < n:
        c = text[k]
        if c == "#" and (k == 0 or text[k - 1] in " \t\n;&|("):  # a comment: a `)` in it closes nothing
            e = text.find("\n", k)
            k = n if e < 0 else e
        elif c == "\\":
            k += 2
        elif c == "'":
            e = text.find("'", k + 1)
            k = n if e < 0 else e + 1
        elif c == '"':
            k = _dq_end(text, k + 1)
        elif c == "`":
            e = text.find("`", k + 1)
            k = n if e < 0 else e + 1
        elif text.startswith("$(", k):
            k = _subst_end(text, k + 2)
        elif text.startswith("<<", k) and not text.startswith("<<<", k):
            dash = text.startswith("<<-", k)
            delim, k, _quoted = _heredoc_word(text, k + (3 if dash else 2))
            if delim:
                pending.append((delim, dash))
        elif c == "\n":
            k += 1
            for delim, dash in pending:
                k, _lines = _skip_body(text, k, delim, dash, in_subst=True)
            pending = []
        elif c == "(":
            depth, k = depth + 1, k + 1
        elif c == ")":
            depth, k = depth - 1, k + 1
            if not depth:
                return k
        else:
            k += 1
    return n


def _substitutions(text):
    """The commands inside each `$( ... )` and backtick span of text."""
    out, k, n = [], 0, len(text)
    while k < n:
        if text.startswith("$(", k):
            e = _subst_end(text, k + 2)
            out.append(text[k + 2:e - 1])
            k = e
        elif text[k] == "`" and (e := text.find("`", k + 1)) > 0:
            out.append(text[k + 1:e])
            k = e + 1
        elif text[k] == "\\":
            k += 2
        else:
            k += 1
    return out


def _dq_end(text, k):
    """Index after the `"` closing a double-quoted string whose body starts
    at text[k]; a `$( ... )` or backtick inside may hold quotes of its own."""
    n = len(text)
    while k < n:
        c = text[k]
        if c == "\\":
            k += 2
        elif c == '"':
            return k + 1
        elif text.startswith("$(", k):
            k = _subst_end(text, k + 2)
        elif c == "`":
            e = text.find("`", k + 1)
            k = n if e < 0 else e + 1
        else:
            k += 1
    return n + 1  # unterminated


def _per_line(text):
    """Unbalanced quotes in a multi-line command: lex each line on its own
    (a `\\` line continuation joins its lines first, as bash does)."""
    out, lines, k = [], text.split("\n"), 0
    while k < len(lines):
        start, parts = k, [lines[k]]
        while re.search(r"(?<!\\)(\\\\)*\\$", lines[k]) and k + 1 < len(lines):  # an odd run of \ at the end
            parts[-1] = parts[-1][:-1]
            k += 1
            parts.append(lines[k])
        cur = "".join(parts)
        if start:
            out.append(_newline(start + 1))
        out.extend(tokenize(cur, whole=False))
        k += 1
    return out


def tokenize(text, whole=True):
    """Shell words of a command: quotes and backslashes resolved (quotes may
    span lines), operators as Op, redirections as Redir, `#` comments
    dropped, an unquoted newline as Op("\\n") carrying the next line's number,
    and heredoc bodies skipped (they are data, not commands). Quote-aware, so
    a quoted `';'` or `'->'` stays a plain word. Unbalanced quotes: a plain
    split per line."""
    out, word, has, quoted, i, n = [], [], False, False, 0, len(text)
    line, heredocs, parens, subs = 1, [], [], []  # parens: per open `(`, its kind; subs: this word's

    def flush():
        nonlocal word, has, quoted, subs
        if has:
            tok = Word("".join(word)) if subs else "".join(word)
            if subs:
                tok.subs = tuple(subs)
            out.append(tok)
        word, has, quoted, subs = [], False, False, []

    while i < n:
        c = text[i]
        if c == "\n":
            flush()
            i, line = i + 1, line + 1
            for delim, dash, redir in heredocs:  # each body runs through its delimiter line
                start = i
                i, lines = _skip_body(text, i, delim, dash, in_subst="subst" in parens)
                line += text.count("\n", start, i)
                redir.body = "\n".join(lines)  # scanned unless a data reader takes it (segments)
            heredocs = []
            out.append(_newline(line))
        elif c in " \t\r":
            flush()
            i += 1
        elif c == "$" and text.startswith("${", i):  # `${x%% #*}`: `#` and spaces inside are the expansion's
            j, depth = i + 2, 1
            while j < n and depth:
                depth += {"{": 1, "}": -1}.get(text[j], 0)
                j += 2 if text[j] == "\\" else 1
            subs.extend(_substitutions(text[i + 2:j - 1]))  # `${X:-$(vitest run)}` runs it
            word.append(text[i:j])
            line += text.count("\n", i, j)
            has, i = True, j
        elif c == "#" and not has:
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c == "\\":
            if text[i + 1:i + 2] == "\n":  # a line continuation
                i, line = i + 2, line + 1
                continue
            word.append(text[i + 1:i + 2])
            has, quoted, i = True, True, i + 2
        elif c == "'":
            j = text.find("'", i + 1)
            ansi = "".join(word)
            ansi = has and not quoted and ansi.endswith("$") and not ansi.endswith("$$")  # `$'..'`, not `$$'`
            if ansi:
                j = i + 1
                while j < n and text[j] != "'":
                    j += 2 if text[j] == "\\" else 1
                j = j if j < n else -1
            if j < 0:
                return _per_line(text) if whole and "\n" in text else _plain(text)
            if ansi:  # `$'vitest'` is the word vitest: the `$` is quoting, the escapes are decoded
                word[-1] = word[-1][:-1]
                word.append(_ansi(text[i + 1:j]))
            else:
                word.append(text[i + 1:j])
            line += text.count("\n", i, j)
            has, quoted, i = True, True, j + 1
        elif c == '"':
            j = _dq_end(text, i + 1)  # a `$( ... )` inside may hold quotes and heredocs of its own
            if j > n:
                return _per_line(text) if whole and "\n" in text else _plain(text)
            subs.extend(_substitutions(text[i + 1:j - 1]))  # `x="$(vitest run)"` still runs it
            if word and word[-1].endswith("$") and not "".join(word).endswith("$$") and not quoted:
                word[-1] = word[-1][:-1]  # `$"vitest"` (locale quoting) is the word vitest
            word.append(re.sub(r'\\(["\\$`\n])', lambda m: "" if m[1] == "\n" else m[1], text[i + 1:j - 1]))
            line += text.count("\n", i, j)
            has, quoted, i = True, True, j
        elif c in "<>" or text.startswith("&>", i):
            so_far = "".join(word)  # `$[1<<2]`, `${a[1<<2]}`: an open index is arithmetic, not a heredoc
            open_index = so_far.count("$[") > so_far.count("]") or so_far.count("${") > so_far.count("}")
            # `2>`: an all-unquoted digit word right before is its fd (`"8">f` is the word 8)
            fd = "".join(word) if has and not quoted and "".join(word).isdigit() else ""
            if fd:
                word, has = [], False
            else:
                flush()
            op = REDIR_OP.match(text, i).group()
            j = i + len(op)
            while j < n and text[j] not in " \t\r\n;&|()<>'\"":
                j += 1  # an unquoted target glued on: `>/dev/null`, `>&2`
            if op in ("<<", "<<-") and "arith" not in parens and not open_index:  # a heredoc, not `1<<2`
                delim, k, tok_quoted = _heredoc_word(text, i + len(op))
                tok = _redir(fd + text[i:k], False)
                tok.expands = not tok_quoted  # bash runs `$( ... )` in an unquoted body
                if delim:
                    heredocs.append((delim, op == "<<-", tok))
                out.append(tok)
                i = k
                continue
            tok = _redir(fd + text[i:j], j == i + len(op) or text[j:j + 1] in ("'", '"'))
            out.append(tok)
            i = j
        elif c == "`" and (j := text.find("`", i + 1)) > 0:  # a backtick substitution: part of this word
            subs.append(text[i + 1:j])
            word.append(text[i:j + 1])
            line += text.count("\n", i, j)
            has, i = True, j + 1
        elif c in ";&|()":
            flush()
            op = CTRL_OP.match(text, i).group()
            if op == "(":
                parens.append("arith" if text.startswith("((", i) or (i > 0 and text[i - 1] == "(")
                              else "subst" if i > 0 and text[i - 1] == "$" else "group")
            elif op == ")" and parens:
                parens.pop()
            out.extend([Op(";"), Op(";")] if op == ";;" else [Op(op)])
            i += len(op)
        else:
            word.append(c)
            has, i = True, i + 1
    flush()
    return out


def _plain(text):
    """Unbalanced quotes: whitespace words per line, operators and redirections still marked."""
    out = []
    for k, line in enumerate(text.split("\n")):
        if k:
            out.append(_newline(k + 1))
        for t in line.split():
            if t in SEPARATORS:
                out.append(Op(t))
            elif (m := re.match(r"\d*(&>>|&>|>>|>\||>&|<<<|<<-|<<|<&|<>|>|<)", t)):
                out.append(_redir(t, m.end() == len(t)))
            else:
                out.append(t)
    return out


def _q(tok):
    """shlex.quote, except a redirection or operator stays as typed."""
    return tok if isinstance(tok, (Redir, Op)) else shlex.quote(tok)


def _control(seg):
    """(seg without leading control words, whether one of them makes it conditional)."""
    k = 0
    while k < len(seg) and seg[k] in CONTROL:
        k += 1
    return seg[k:], any(t in ("then", "else", "elif", "do", "if", "while", "until", "{") for t in seg[:k])


def cd_target(seg):
    """The directory of a plain `cd DIR` (redirections like `&>/dev/null` and
    leading control words like `{` / `then` ignored), else None."""
    seg, _ = _control(seg)
    args = [t for t in seg[1:] if not isinstance(t, Redir)] if seg[:1] == ["cd"] else []
    return args[0] if len(args) == 1 else None


def segments(command, depth=False, lines=False, _nest=0, _tokens=None, _in_word=False):
    """Yield (tokens, lane), one per simple command. lane is False in the
    foreground, else an id shared by commands that follow one another while
    overlapping every other lane (see reserve): an and-or list ending in a lone
    `&` (`a && b &`, `( ... ) &`), or a member feeding a pipe, each with all
    its groups, substitutions and heredocs run. With depth, also the path
    of subshells it sits in (a tuple of ids, () at top level: each `( ... )`,
    each backgrounded list and each pipeline member is its own subshell) and
    whether it runs only conditionally (after `&&` / `||`). With lines, also
    its 1-based line number."""
    ids, opened, bufs, chains, deep = 0, [], [[]], [Chain()], 0  # per open group: commands, current list
    values = set()  # open groups that are a variable's `NAME=$( )`
    stages = [(object(), 0)]  # per open group: the lane of the pipeline member being read, by position

    def heredocs(seg, piped_out):
        """Items for the heredoc bodies seg feeds, scanned as a child shell
        unless seg's command reads data (git commit -F -, gh, python -) and
        its output isn't piped on. A body that goes into a file is also kept
        on seg.writes, so running that file later in the command rescans it."""
        nonlocal ids
        head = command_word(seg)[0]
        head = os.path.basename(seg[head]) if head < len(seg) else ""
        reader = head in DATA_READERS or head.startswith("python") or (
            head == "cat" and (_in_word or opened and opened[-1] in values))
        data = reader and not piped_out  # in a word's `$( )`, a `cat` heredoc is that word's text
        for r in seg.redirs:
            if getattr(r, "body", None) is None:
                continue
            for j, w in enumerate(seg.redirs):
                m = re.fullmatch(r"(?:1|&)?>>?\|?(.*)", w) if isinstance(w, Redir) else None
                if m and (target := m[1] or (seg.redirs[j + 1] if j + 1 < len(seg.redirs) else "")):
                    seg.writes.append((target, r.body))
            if head == "tee":
                seg.writes.extend((t, r.body) for t in seg[1:] if not t.startswith("-"))
            to_file = head in ("cat", "tee") and seg.writes and not piped_out
            if _nest >= MAX_NESTING:
                continue
            if data or to_file:  # text: a doc that names a test command. Running the file is seen later.
                code = "\n".join(_substitutions(r.body)) if r.expands else ""
            else:
                code = r.body
            ids += 1
            base = tuple(opened) + (ids,)
            for s2, b2, p2, c2 in segments(code, depth=True, _nest=_nest + 1):
                yield [s2, b2, base + p2, (), (), n, c2]  # its lines run in order, as the command's input

    def word_subs(tok, seg):
        """Items for the substitutions a word holds, scanned as child shells.
        As an argument, a `cat` heredoc inside is the word's text; in command
        position (`` `cat <<EOF ...` ``) the output runs, so it is code. Words
        of `eval` / `bash -c` are skipped: inline_command rescans that text."""
        nonlocal ids
        if not getattr(tok, "subs", ()):
            return
        if _nest >= MAX_NESTING:  # too deep to recurse: every nested body, flat, in one shared scope
            ids += 1
            base, queue, seen = tuple(opened) + (ids,), list(tok.subs), 0
            while queue and seen < 4096:
                body, seen = queue.pop(), seen + 1
                toks = tokenize(body)
                queue.extend(b for t in toks for b in getattr(t, "subs", ()))
                flat = [str(t) if type(t) is Word else t for t in toks]  # its bodies are in the queue already
                for s2, _b2, p2, c2 in segments(None, depth=True, _nest=_nest + 1, _tokens=flat):
                    yield [s2, object(), base + p2, (), (), n, c2]
            return
        h = command_word(seg)[0]
        if h < len(seg) and (seg[h] == "eval" or (os.path.basename(seg[h]) in SHELLS
                                                  and re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", seg[-1])
                                                  and all(t[:1] in "-+" for t in seg[h + 1:]))):
            return  # eval's words / the `-c` operand: inline_command rescans that text
        head = os.path.basename(seg[h]) if h < len(seg) else ""
        # a message/data argument or a variable's value, not code
        as_arg = head in DATA_READERS or head.startswith("python") or ASSIGN.match(tok)
        for body in tok.subs:
            ids += 1
            base = tuple(opened) + (ids,)
            for s2, b2, p2, c2 in segments(body, depth=True, _nest=_nest + 1, _in_word=as_arg):
                yield [s2, b2, base + p2, (), (), n, c2]  # runs before the command, in order

    def done(items):
        for seg, lane, grp, lst, pipe, n, cond in items:
            yield (seg, lane) + ((grp + lst + pipe, cond) if depth else ()) + ((n,) if lines else ())

    piped = cond = False
    psub, inner, owner, n = 0, [], None, 1
    seg, at, target, last = Seg(), (), False, None
    for tok in (tokenize(command) if _tokens is None else _tokens) + [_newline(0)]:
        if tok == "\n" and isinstance(tok, Op) and not psub:
            if seg:
                ids += 1 if piped else 0
                bufs[-1].append([seg, False, at, (), (ids,) if piped else (), n, cond])
                kids = list(heredocs(seg, False))
                bufs[-1].extend(kids)
                chains[-1].extend(kids)
            if not (isinstance(last, Op) and last in ("&&", "||", "|", "|&")):  # else the list goes on
                chains, piped, cond = [Chain() for _ in chains], False, False  # a newline ends every list
                stages[-1] = (stages[-1][0], 0)
            if len(bufs) == 1 and not chains[-1]:  # a list still open (`a &&` at line end) may yet be `&`-ed
                yield from done(bufs[0])
                bufs[0] = []
            seg, at, target, last, n = Seg(), (), False, None, tok.line
            continue
        last = tok
        if psub:  # inside `>( ... )` / `<( ... )`: part of that redirection, not a command
            psub += {"(": 1, ")": -1}.get(tok, 0) if isinstance(tok, Op) else 0
            if psub:
                inner.append(tok)
            else:  # close it on the command it opened in, even if that was lines ago
                body = " ".join(map(_q, inner))
                owner.redirs[-1] = _redir(owner.redirs[-1] + "(" + body + ")", False)
                ids += 1  # its body still runs, alongside the command: a backgrounded subshell
                base, lane = tuple(opened) + (ids,), object()
                bufs[-1].extend([s2, b2 or lane, base + p2, (), (), n, c2]
                                for s2, b2, p2, c2 in segments(None, depth=True, _nest=_nest + 1,
                                                                _tokens=list(inner)))
            continue
        if target and tok == "(" and isinstance(tok, Op) and _nest < MAX_NESTING:  # deeper: a plain group
            psub, inner, owner, target = 1, [], seg, False
            continue
        if not isinstance(tok, Op):
            kids = list(word_subs(tok, seg))  # `OUT="$(npx vitest run)"`: bash runs it first
            bufs[-1].extend(kids)
            chains[-1].extend(kids)
            if target or isinstance(tok, Redir):
                seg.redirs.append(tok)
                target = isinstance(tok, Redir) and tok.wants_target
                continue
            at = tuple(opened) if not seg else at
            seg.append(tok)
            continue
        target = False
        pipe = tok in ("|", "|&")
        if seg:
            if piped or pipe:
                ids += 1
            item = [seg, False, at, (), (ids,) if piped or pipe else (), n, cond]
            bufs[-1].append(item)
            chains[-1].append(item)
            kids = list(heredocs(seg, pipe))
            bufs[-1].extend(kids)
            chains[-1].extend(kids)
        value = tok == "(" and len(seg) > 0 and ASSIGN.match(seg[-1]) and seg[-1].endswith("$")
        seg, piped = Seg(), pipe
        cond = tok in ("&&", "||") or (pipe and cond)
        chain, (job, pos) = chains[-1], stages[-1]
        if pipe:  # all this member runs overlaps the next one
            for item in chain[chain.member:]:
                item[1] = item[1] or stages[-1]
        if tok not in ("(", ")"):  # the next pipeline reuses these lanes, unless a `&` left them running
            chain.member, stages[-1] = len(chain), (object() if tok == "&" else job, pos + 1 if pipe else 0)
        if tok == "&":  # the list runs as one background subshell
            ids, lane = ids + 1, object()
            for item in chain:
                item[1] = item[1] or lane
                if item[2] == tuple(opened):  # a closed group inside is already its own subshell
                    item[3] = (ids,)
            chains[-1] = Chain()
        elif tok == ";":
            chains[-1] = Chain()
        elif tok == "(" and len(opened) >= MAX_NESTING:
            deep += 1
            cond = False
        elif tok == "(":
            ids += 1
            opened.append(ids)
            values.update([ids] if value else [])
            bufs.append([])
            chains.append(Chain())
            stages.append((object(), 0))
            cond = False
        elif tok == ")" and deep:
            deep -= 1
        elif tok == ")" and opened:
            opened.pop()
            closed = bufs.pop()
            chains.pop()
            stages.pop()
            bufs[-1].extend(closed)
            chains[-1].extend(closed)  # `( ... ) &` backgrounds the whole group
    for buf in bufs:  # unbalanced `(`: flush what is left
        yield from done(buf)


def apply_cd(scope, to, maybe):
    """`cd to` in scope. It moves the cwd either way (`git fetch && cd fe`
    nearly always runs); a conditional one (`[ -d x ] && cd x`) may not, so
    the cwd it left stays an alternate that script lookups also try (up to
    16)."""
    def join(base):
        return os.path.normpath(os.path.join(base or "/", os.path.expanduser(to)))

    old, moved = scope["cwd"], [join(a) for a in scope["alt"]]  # a later cd moves the alternates too
    scope["cwd"] = join(old)
    keep = (scope["alt"] + [old] + moved) if maybe else moved  # oldest first: keep where we may still be
    scope["alt"] = [a for a in dict.fromkeys(keep) if a != scope["cwd"]][:16]


def memo_runs(memo, seg, scope):
    """scope_runs with a fresh expansion budget per top-level command, the
    result shared by identical commands (`npm test; npm test; ...` costs one)."""
    key = (tuple(seg), scope["cwd"], tuple(scope["alt"]), tuple(sorted(scope["env"].items())))
    if key not in memo:
        memo[key] = scope_runs(seg, scope, [PACKAGE_EXPANSIONS])
    return memo[key]


def scope_runs(seg, scope, budget=None):
    """vitest_runs for seg from the scope's cwd and every alternate one."""
    out, w = [], 0
    for cwd in [scope["cwd"]] + scope["alt"]:
        found, n = vitest_runs(seg, cwd, scope["env"], budget)
        out.extend(f for f in found if f not in out)
        w = max(w, n)
    return out, w


class Scopes:
    """{"cwd", "env"} per subshell: a `( ... )` works on its own copy, so its
    `cd` / `export` / `unset` reach the commands inside it and nothing after."""

    def __init__(self, cwd, env):
        self.stack = [((), {"cwd": cwd, "env": dict(env), "alt": []})]

    def at(self, path):
        while self.stack[-1][0] != path[:len(self.stack[-1][0])]:
            self.stack.pop()
        while len(self.stack[-1][0]) < len(path):
            depth, top = len(self.stack[-1][0]), self.stack[-1][1]
            self.stack.append((path[:depth + 1], {"cwd": top["cwd"], "env": dict(top["env"]),
                                                  "alt": list(top["alt"])}))
        return self.stack[-1][1]


def _is_python(tok):
    return os.path.basename(tok).lower().startswith("python")


def _is_pytest(tok):
    return os.path.basename(tok) in ("pytest", "py.test")


def command_word(seg, skip_wrappers=True):
    """(index of seg's command word, {VAR: value} assigned in front of it)."""
    i, env = 0, {}
    while skip_wrappers and i < len(seg):
        tok = seg[i]
        if (m := ASSIGN.match(tok)):
            env[m[1]] = m[2]
            i += 1
        elif tok == "command" and seg[i + 1:i + 2] in (["-v"], ["-V"]):
            return len(seg), env  # `command -v pytest` looks a name up; it runs nothing
        elif tok in WRAPPERS or tok in CONTROL:
            i += 1
            if tok == "sudo":  # env_reset: caps assigned or exported in front don't reach the command
                env.update(dict.fromkeys(VITEST_ENV, ""))
            while tok in WRAPPERS and i < len(seg) and seg[i].startswith("-"):
                opt, eq, val = seg[i].partition("=")
                if opt == "-" and tok != "env":
                    break
                if tok == "env" and (opt in ("-", "--ignore-environment")
                                     or re.fullmatch(r"-[A-Za-z]*i[A-Za-z]*", opt)):
                    env.update(dict.fromkeys(VITEST_ENV, ""))  # "" = unset, the same as absent
                elif tok == "env" and opt in ("-u", "--unset"):
                    env[val if eq else (seg[i + 1] if i + 1 < len(seg) else "")] = ""
                elif tok == "env" and re.fullmatch(r"-u\S+", opt):
                    env[opt[2:]] = ""  # glued `-uNAME`
                i += 2 if not eq and opt in WRAPPER_VALUE_OPTS.get(tok, ()) else 1
        elif tok == "timeout":
            i += 1
            while i < len(seg) and seg[i].startswith("-"):
                i += 2 if seg[i] in ("-s", "-k", "--signal", "--kill-after") else 1
            i += 1  # the duration
        elif tok in ("uv", "poetry", "pipenv") and i + 1 < len(seg) and seg[i + 1] == "run":
            i += 2
            while i < len(seg) and seg[i].startswith("-"):
                i += 1
        else:
            break
    return i, env


def pytest_args(seg, skip_wrappers=True):
    """Args after `pytest` if seg runs pytest (in command position), else None."""
    i, _ = command_word(seg, skip_wrappers)
    if i >= len(seg):
        return None
    head = seg[i]
    if _is_pytest(head):
        return seg[i + 1:]
    if _is_python(head):
        rest, k = seg[i + 1:], 0
        while k < len(rest):
            tok = rest[k]
            if tok == "-m":
                return rest[k + 2:] if k + 1 < len(rest) and rest[k + 1] == "pytest" else None
            if not tok.startswith("-"):  # script path: ps shows console-script pytest as `python .../pytest`
                return rest[k + 1:] if _is_pytest(tok) else None
            k += 2 if tok in ("-X", "-W") else 1  # interpreter options taking a value
    return None


def _is_vitest(tok):
    return re.fullmatch(r"vitest(@\S*|\.mjs)?", os.path.basename(tok)) is not None


def _skip_opts(rest, value_opts):
    k = 0
    while k < len(rest) and rest[k].startswith("-"):
        k += 2 if rest[k] in value_opts else 1
    return k


def vitest_args(seg, skip_wrappers=True):
    """(args after vitest, {VAR: value} assigned in front) if seg runs vitest
    directly, via npx/pnpm exec, or as `node .../vitest.mjs`; else None."""
    i, env = command_word(seg, skip_wrappers)
    if i >= len(seg):
        return None
    head, rest = os.path.basename(seg[i]), seg[i + 1:]
    if head in NPX:
        k = _skip_opts(rest, {"-p", "--package"})  # `npx -c CMD` never reaches here: see npx_call
    elif re.fullmatch(r"node\d*", head):
        k = _skip_opts(rest, NODE_VALUE_OPTS)
    elif _is_vitest(head):
        return rest, env
    else:
        return None
    return (rest[k + 1:], env) if k < len(rest) and _is_vitest(rest[k]) else None


def vitest_options(args):
    """vitest's own args: everything after a bare `--` goes to the test files."""
    return args[:args.index("--")] if "--" in args else args


def vitest_no_run(args):
    opts = vitest_options(args)
    # `vitest init ...` only as the first argument: `--config init run` is a config file named init
    return bool(VITEST_NO_RUN.intersection(opts)) or bool(opts[:1] and opts[0] in VITEST_NO_RUN_CMDS)


def vitest_whole_suite(args):
    """Whether this vitest run names no files: no filter, --dir, --changed or
    --shard, and not `related`/`bench`/`list` (they read as a filter)."""
    skip = False
    for tok in args[1:] if args[:1] and args[0] in VITEST_RUN_CMDS else args:
        if skip:
            skip = False
        elif VITEST_SELECT.match(tok) or not tok.startswith("-"):
            return False
        else:
            skip = tok in VITEST_VALUE_OPTS or bool(VITEST_POOL_OVERRIDE.fullmatch(tok))
    return True


def _bounded(val):
    n = _num(val)
    return n is not None and 0 < n <= MAX_WORKERS


def vitest_cap(env, args):
    """Workers this vitest run can start, or None when that is unbounded or
    over TEST_MAX_WORKERS. Any VITEST_MAX_* value must be bounded (0 or a
    percentage is not). Capped = all three env vars set (they win over the CLI
    and config in v4 and v2), or a bounded `--maxWorkers` with no
    `--poolOptions.*.max*` override; _vitest_run drops the flag first unless
    cli_cap_holds shows nothing in the config can beat it."""
    vals = [env[k] for k in VITEST_ENV if env.get(k)]  # "" (unset, `env -i`) = absent
    if not all(map(_bounded, vals)):
        return None
    if len(vals) == len(VITEST_ENV):
        return max(map(int, vals))
    opts, flag = vitest_options(args), None
    for k, tok in enumerate(opts):
        name, eq, val = tok.partition("=")
        if name in ("--maxWorkers", "--max-workers"):
            flag = val if eq else (opts[k + 1] if k + 1 < len(opts) else "")
        elif VITEST_POOL_OVERRIDE.match(tok):
            return None
    return max(map(int, vals + [flag])) if _bounded(flag) else None


def vitest_corrected(seg):
    head = command_word(seg)[0]  # only assignments in front: a quoted `-c` string is one token
    mins = dict(m.groups() for t in seg[:head] if (m := re.match(r"(VITEST_MIN_(?:THREADS|FORKS))=(.*)", t, re.S)))
    toks = [t for j, t in enumerate(seg)
            if j >= head or not re.match(r"VITEST_M(AX_(WORKERS|THREADS|FORKS)|IN_(THREADS|FORKS))=", t)]
    k = 0
    while k < len(toks) and toks[k] in CONTROL:
        k += 1
    head = command_word(toks)[0]
    for w in ("env", "sudo"):  # after that wrapper's own options, so it can't clear the prefix
        if w in toks[k:head]:
            k = max(k, head - toks[head - 1::-1].index(w))
            while k < head and toks[k].startswith("-"):
                k += 2 if toks[k] in WRAPPER_VALUE_OPTS[w] else 1
            k = min(k, head)
    prefix = [f"{v}={MAX_WORKERS}" for v in VITEST_ENV] + [  # an explicit compatible minimum stays
        f"{v}={mins[v] if _bounded(mins.get(v)) else 1}" for v in VITEST_MIN_ENV]
    front = [t if t in CONTROL else _q(t) for t in toks[:k]]
    return _with_redirs(" ".join(front + prefix + [_q(t) for t in toks[k:]]), seg)


@functools.lru_cache(maxsize=256)
def read_package(path):
    """A package.json as a dict, or {} (missing, oversized, malformed)."""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > PACKAGE_MAX_BYTES:  # a FIFO would hang
            return {}
        with open(path) as f:
            pkg = json.load(f)
    except (OSError, ValueError, RecursionError):
        return {}
    return pkg if isinstance(pkg, dict) else {}


def read_scripts(path):
    scripts = read_package(path).get("scripts")
    return scripts if isinstance(scripts, dict) else {}


def _picks(pm, sel, members, cwd, root):
    """The members one --filter / -w / `yarn workspace` value picks: by
    package name (globs; pnpm alone falls back to a scope-less `web` for
    `@acme/web` when no exact name matches) or by path (npm also reads a bare
    value as a directory, and runs every member under it). Graph, exclusion
    and git-range selectors (`foo...`, `!foo`, `[main]`, `{dir}`) pick all."""
    if "..." in sel or sel.startswith("!") or any(c in sel for c in "{}[]"):
        return list(members)

    def under(m):
        pdir = os.path.dirname(m)
        for base in (cwd, root):
            target = os.path.normpath(os.path.join(base, sel))
            if fnmatch.fnmatch(pdir, target) or pdir.startswith(target + os.sep):
                return True
        return False

    def named(pattern):
        return [m for m in members
                if isinstance(n := read_package(m).get("name"), str) and fnmatch.fnmatch(n, pattern)]

    if sel.startswith((".", "/")) or ("/" in sel and not sel.startswith("@")):
        return [m for m in members if under(m)]
    picked = named(sel) or (named("@*/" + sel) if pm == "pnpm" else [])
    return picked + [m for m in members if m not in picked and pm == "npm" and under(m)]


@functools.lru_cache(maxsize=64)
def package_files(cwd, sel=(), every=False, with_root=False, root_only=False):
    """The package.json files a script name resolves against: the nearest one
    walking up from cwd (like npm), or, under a workspace selector, the
    members it picks under the workspace root (pnpm-workspace.yaml or a
    `workspaces` field; with neither, pnpm treats the nearest package's dir as
    the root): `sel` (pm, value) pairs by name or path (a value matching nothing picks
    every member), `every` (-r, -ws) all members but a marked root unless
    `with_root` (--include-workspace-root), `root_only` (pnpm -w) the root."""
    d = os.path.abspath(cwd or "/")
    while not os.path.isfile(os.path.join(d, "package.json")):
        if os.path.dirname(d) == d:
            return ()
        d = os.path.dirname(d)
    near = (os.path.join(d, "package.json"),)
    root, marked = d, True
    while not (os.path.isfile(os.path.join(root, "pnpm-workspace.yaml"))
               or "workspaces" in read_package(os.path.join(root, "package.json"))):
        if os.path.dirname(root) == root:
            root, marked = d, False
            break
        root = os.path.dirname(root)
    rootpkg = os.path.join(root, "package.json")
    if root_only:
        return (rootpkg,) if os.path.isfile(rootpkg) else near
    if not (sel or every):
        return near
    members = workspace_members(root)
    if sel:
        picked = [_picks(pm, f, members, d, root) for pm, f in sel]
        if not all(picked):
            return members  # a selector we can't resolve may still pick packages
        return tuple(dict.fromkeys(m for ms in picked for m in ms))
    return tuple(m for m in members if with_root or not marked or m != rootpkg)


@functools.lru_cache(maxsize=16)
def workspace_members(root):
    """Every package.json under root, node_modules and dot dirs skipped. Bounded
    (depth 3, 1000 directories) so a huge or hostile tree can't time the hook out."""
    out = []
    for seen, (sub, dirs, files) in enumerate(os.walk(root)):
        if seen >= 1000:
            break
        deep = sub[len(root):].count(os.sep) >= 3
        dirs[:] = [] if deep else sorted(x for x in dirs if x != "node_modules" and not x.startswith("."))
        if "package.json" in files:
            out.append(os.path.join(sub, "package.json"))
    return tuple(out)


def _pm_opts(toks, k, st):
    """Consume package-manager options from toks[k]; return the next index."""
    while k < len(toks) and toks[k].startswith("-") and toks[k] != "--":
        opt, eq, val = toks[k].partition("=")
        if opt == "-w" and st["pm"] == "npm":
            opt = "--workspace"
        elif opt in ("-w", "--workspace-root") and st["pm"] == "pnpm":
            st["root_only"] = True  # pnpm's -w takes no value: run the workspace root's script
        if (opt in PM_VALUE_OPTS or (st["pm"] == "npm" and opt in ("-c", "--call"))) and not eq:
            k += 1
            val = toks[k] if k < len(toks) else ""
        if opt in PM_DIR_OPTS and val:
            st["cwd"] = os.path.join(st["cwd"] or "/", os.path.expanduser(val))
        if opt in PM_SELECT_OPTS and val:
            st["sel"].append((st["pm"], val))
        elif opt in PM_WS_VALUE_OPTS or (opt in PM_WS_FLAGS and val.lower() not in ("false", "0")):
            st["every"] = True
        elif opt == "--include-workspace-root":
            st["with_root"] = True
        if opt in ("--workspace-concurrency", "-j", "--jobs"):
            n = int(val) if re.fullmatch(r"-?[0-9]{1,6}", val) else 0
            st["conc"] = n if n > 0 else 10 ** 6  # pnpm: <= 0 means cores minus |n|
        elif opt == "--parallel" or (st["pm"] == "yarn" and re.fullmatch(r"-[A-Za-z]*p[A-Za-z]*", opt)):
            st["conc"] = st["conc"] or 10 ** 6  # no limit: every member at once
        k += 1
    return k


def pm_script(seg, cwd):
    """(cwd, script name, extra args, package_files selection, how many
    members run at once) when seg runs an npm/pnpm/yarn script, or `exec`/`dlx` (name EXEC),
    else None. npm keeps its own flags (they never reach the script unless
    after `--`); pnpm and yarn pass everything after the name. Aliases (`t`,
    `exec`) count only as the first word: after `run`, a word is a script name."""
    i, _ = command_word(seg)
    if i >= len(seg) or os.path.basename(seg[i]) not in PACKAGE_MANAGERS:
        return None
    pm, toks = os.path.basename(seg[i]), seg[i + 1:]
    st = {"pm": pm, "cwd": cwd, "sel": [], "every": False, "with_root": False, "root_only": False, "conc": 0}
    if pm == "npm":
        cut = toks.index("--") if "--" in toks else len(toks)
        pos, call, k = [], None, 0
        while (k := _pm_opts(toks[:cut], k, st)) < cut:
            pos.append(toks[k])
            k += 1
        for j, tok in enumerate(toks[:cut]):  # `npm [exec] -c|--call[=]CMD`, anywhere before --
            opt, eq, val = tok.partition("=")
            if opt in ("-c", "--call"):
                call = ["-c", val if eq else (toks[j + 1] if j + 1 < cut else "")]
        if pos[:1] and pos[0] in TEST_ALIASES:
            name, extra = "test", pos[1:] + toks[cut + 1:]
        elif pos[:1] and pos[0] in EXEC_ALIASES[pm]:
            name, extra = EXEC, call or pos[1:] + toks[cut + 1:]
        elif len(pos) > 1 and pos[0] in RUN_ALIASES:
            name, extra = pos[1], pos[2:] + toks[cut + 1:]
        else:
            return None
    else:
        words = toks[_pm_opts(toks, 0, st):]
        if pm == "yarn" and words[:1] == ["workspace"] and len(words) > 2:
            st["sel"].append(("yarn", words[1]))  # yarn workspace <name> <script>
            words = words[2:]
        elif pm == "yarn" and words[:1] == ["workspaces"]:
            st["every"], words = True, words[2 if words[1:2] == ["foreach"] else 1:]
            words = words[_pm_opts(words, 0, st):]
        if words[:1] and words[0] in RUN_ALIASES:
            words = words[_pm_opts(words, 1, st):]
            if not words:
                return None
            name = words[0]
        elif not words:
            return None
        else:
            name = ("test" if words[0] in TEST_ALIASES
                    else EXEC if words[0] in EXEC_ALIASES[pm] else words[0])
        extra = words[1:]
    pick = (tuple(st["sel"]), st["every"], st["with_root"], st["root_only"])
    if not st["conc"]:
        st["conc"] = PNPM_CONCURRENCY if pm == "pnpm" and (st["sel"] or st["every"]) else 1
    return st["cwd"], name, extra, pick, st["conc"]


def _opt(lead, sign, letter):
    """Whether a leading option word (`-x`, `-rx`, `+x`) carries letter under sign."""
    return any(re.fullmatch(rf"\{sign}[A-Za-z]*{letter}[A-Za-z]*", t) for t in lead)


def env_statement(seg, env, maybe=False):
    """Apply `export A=1` / `unset A` / `declare -x A=1` (or typeset/local/readonly)
    to env in place; True if seg was one.
    A conditional one (`false && export A=1`) may not run: a cap it sets is
    unknown, which reads as absent. (Subshell scoping is the caller's Scopes.)"""
    seg, inside = _control(seg)  # `{ export ...`, `then export ...`: a branch body may not run
    maybe = maybe or inside
    if not seg:
        return False
    lead = []
    for t in seg[1:]:
        if t == "--" or t[:1] not in ("-", "+"):
            break
        lead.append(t)
    cmd = seg[0]
    if cmd in DECLARE and _opt(lead, "-", "[pfF]"):  # prints, or acts on functions: no variable changes
        return True
    if cmd == "export" and _opt(lead, "-", "n") or cmd in DECLARE and _opt(lead, "+", "x"):
        for t in seg[1:]:  # `export -n NAME`, `declare +x NAME`: no longer passed to children
            if t[:1] not in ("-", "+"):
                env[(ASSIGN.match(t) or [None, t])[1]] = ""
    elif cmd == "export" or cmd in DECLARE and _opt(lead, "-", "x"):
        for t in seg[1:]:
            if m := ASSIGN.match(t):
                k, v = m.groups()
                env[k] = "" if maybe and k in VITEST_ENV else v
            elif t in VITEST_ENV and not env.get(t):  # `VITEST_MAX_WORKERS=8; export VITEST_MAX_WORKERS`
                env[t] = "" if maybe else UNKNOWN_CAP
    elif cmd in DECLARE:  # an exported cap stays exported in bash, but zsh's `local` (and `typeset`
        # in a function) shadows it unexported: a raise is seen, a bounded value is not credited
        for t in seg[1:]:
            if (m := ASSIGN.match(t)) and m[1] in VITEST_ENV and env.get(m[1]):
                env[m[1]] = "" if maybe or _bounded(m[2]) else m[2]
    elif cmd == "unset":
        for t in seg[1:]:
            if not t.startswith("-"):
                if maybe:
                    env[t] = ""
                else:
                    env.pop(t, None)
    elif all(ASSIGN.match(t) for t in seg):  # `VITEST_MAX_WORKERS=8` alone updates an exported cap
        env.update((k, "" if maybe else v) for t in seg for k, v in [ASSIGN.match(t).groups()]
                   if k in VITEST_ENV and env.get(k))
    else:
        return False
    return True


def npx_call(seg):
    """The command string of `npx|pnpx|bunx [opts] -c|--call[=]CMD`, else None."""
    i, _ = command_word(seg)
    if i >= len(seg) or os.path.basename(seg[i]) not in NPX:
        return None
    rest, k = seg[i + 1:], 0
    while k < len(rest) and rest[k].startswith("-"):
        opt, eq, val = rest[k].partition("=")
        if opt in ("-c", "--call"):
            return val if eq else (rest[k + 1] if k + 1 < len(rest) else "")
        k += 2 if opt in ("-p", "--package") and not eq else 1
    return None


@functools.lru_cache(maxsize=64)
def vitest_major(cwd):
    """The installed vitest's major version seen from cwd (walking up), or 0 if unknown."""
    d = os.path.abspath(cwd or "/")
    while True:
        version = read_package(os.path.join(d, "node_modules", "vitest", "package.json")).get("version")
        if isinstance(version, str):
            m = re.match(r"(\d+)\.", version)
            return int(m[1]) if m else 0
        if os.path.dirname(d) == d:
            return 0
        d = os.path.dirname(d)


def vitest_config(cwd, args):
    """(path, explicit): the config file this run loads, as vitest finds it: `-c`/`--config`
    under `--root` (else cwd), or the first vitest.config.* / vite.config.* walking up."""
    opts, root, config = vitest_options(args), cwd or "/", None
    for k, tok in enumerate(opts):
        name, eq, val = tok.partition("=")
        if name in ("-c", "--config", "-r", "--root"):
            val = val if eq else (opts[k + 1] if k + 1 < len(opts) else "")
            if name in ("-r", "--root"):
                root = os.path.join(root, os.path.expanduser(val))
            else:
                config = val
    if config:
        return os.path.join(root, os.path.expanduser(config)), True
    d = os.path.abspath(root)
    while True:
        for name in VITEST_CONFIGS:
            if os.path.isfile(os.path.join(d, name)):
                return os.path.join(d, name), False
        if os.path.dirname(d) == d:
            return None, False
        d = os.path.dirname(d)


def cli_cap_holds(cwd, args):
    """True when `--maxWorkers` alone bounds every project. Before v4 a config's
    poolOptions.*.max* beats it; in v4 a project's own maxWorkers does (the CLI value
    is not one of vitest's per-project cliOverrides). So: v4+, and the loaded config is
    readable and shows no projects. No config at all is one root project."""
    if vitest_major(cwd) < 4:
        return False
    path, explicit = vitest_config(cwd, args)
    if path is None:
        return not explicit
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > PACKAGE_MAX_BYTES:
            return False
        with open(path, errors="replace") as f:
            return not VITEST_PROJECTS.search(f.read())
    except OSError:
        return False


def _vitest_run(env, args, cwd=None):
    if vitest_no_run(args):
        return [], 0
    if not cli_cap_holds(cwd, args):
        opts = vitest_options(args)
        drop = {k + 1 for k, t in enumerate(opts) if t in ("--maxWorkers", "--max-workers")}
        args = [t for k, t in enumerate(opts) if k not in drop and t.partition("=")[0]
                not in ("--maxWorkers", "--max-workers")] + args[len(opts):]
    return [(None, env, args)], vitest_cap(env, args) or MAX_WORKERS


def text_runs(text, cwd, env, budget, label=None):
    """vitest_runs over a command string (a package script body, `npx -c`):
    `cd`, `export` and `unset` followed, `&` runs added up."""
    out, items, scopes = [], [], Scopes(cwd, env)
    for s, bg, sub, maybe in segments(text, depth=True):
        scope = scopes.at(sub)
        if env_statement(s, scope["env"], maybe):
            continue
        if (to := cd_target(s)) is not None:
            apply_cd(scope, to, maybe or _control(s)[1])
            continue
        if (inline := inline_command(s)) is not None and budget[0] > 0:
            budget[0] -= 1
            found, w = text_runs(inline, wrapper_cwd(s, scope["cwd"]), {**scope["env"], **command_word(s)[1]},
                                 budget, label)
            if _runs_eval(s):
                eval_aftermath(inline, scope)
        else:
            found, w = scope_runs(s, scope, budget)
        out.extend((where or label, e, a) for where, e, a in found)
        items.append((w, bg))
    return out, reserve(items)


def wrapper_cwd(seg, cwd):
    """cwd as `env -C DIR` / `env --chdir=DIR` in front of the command leaves it
    (also behind other wrappers: `timeout 600 env -C fe npm test`)."""
    h = min(command_word(seg)[0], len(seg))  # a bare `timeout` runs past the end
    for j in range(h):
        if seg[j] != "env":
            continue
        k = j + 1
        while k < h and seg[k].startswith("-") and seg[k] != "-":
            opt, eq, val = seg[k].partition("=")
            if opt in ("-C", "--chdir"):
                val = val if eq else (seg[k + 1] if k + 1 < len(seg) else "")
                cwd = os.path.join(cwd or "/", os.path.expanduser(val))
            k += 2 if not eq and opt in WRAPPER_VALUE_OPTS["env"] else 1
    return cwd


def _runs_eval(seg):
    i = command_word(seg)[0]
    return i < len(seg) and seg[i] == "eval"


def eval_aftermath(inline, scope):
    """eval runs in this shell: a cap it may have changed reads as unknown, and
    a `cd` it ran leaves the old directory as an alternate."""
    scope["env"].update((k, "") for k in VITEST_ENV if scope["env"].get(k))
    for s2, _bg, sub, _maybe in segments(inline, depth=True):
        if not sub and (to := cd_target(s2)) is not None:
            apply_cd(scope, to, True)


def source_aftermath(scope, prefix, cwd, end, unsure):
    """A sourced file runs in this shell: a cap it left changed (end: its last
    scope) stays changed, or reads as unknown if unsure that this file ran, and a
    `cd` it made from cwd leaves the old directory as an alternate. A cap set by
    prefix (`X=1 source f`) ends with the file."""
    for k in VITEST_ENV:
        if k not in prefix and (val := end["env"].get(k) or "") != (scope["env"].get(k) or ""):
            scope["env"][k] = "" if unsure else val
    for to in end["alt"] + [end["cwd"]]:
        if to != cwd:
            apply_cd(scope, to, True)


def vitest_runs(seg, cwd, env, budget=None):
    """([(where, env, args)], workers live at once) for the vitest runs seg
    starts: directly, via `npx -c`/`pm exec`/a bin, or through a package script
    resolved in package.json (nested scripts followed, workspace members run
    `conc` at a time). env = the env in effect before seg's own assignments;
    `where` is None for a direct run."""
    env, cwd = {**env, **command_word(seg)[1]}, wrapper_cwd(seg, cwd)
    budget = [PACKAGE_EXPANSIONS] if budget is None else budget  # [expansions left, *(path, script) open]
    if (call := npx_call(seg)) is not None:
        if budget[0] <= 0:
            return [], 0
        budget[0] -= 1
        return text_runs(call, cwd, env, budget, "the npx -c command")
    if (v := vitest_args(seg)) is not None:
        return _vitest_run({**env, **v[1]}, v[0], cwd)
    if not (hit := pm_script(seg, cwd)) or budget[0] <= 0:
        return [], 0
    budget[0] -= 1
    cwd, name, extra, pick, conc = hit
    workspace = bool(pick[0] or pick[1])
    files = package_files(os.path.abspath(cwd or "/"), *pick)
    bodies = [(p, read_scripts(p)[nm], nm == name) for p in files  # npm runs `pre<name>` / `post<name>` too
              for nm in (f"pre{name}", name, f"post{name}") if isinstance(read_scripts(p).get(nm), str)
              and (nm == name or isinstance(read_scripts(p).get(name), str))]
    if name == EXEC or (not bodies and seg[command_word(seg)[0]] != "npm" and _is_vitest(name)):
        # `pnpm -r exec vitest run`, or `pnpm vitest run` with no such script (pnpm runs the bin)
        found, w = vitest_runs(["npx"] + extra if name == EXEC else [name] + extra, cwd, env, budget)
        return found, w * (min(conc, max(1, len(files))) if workspace else 1)
    out, per = [], {}
    for path, body, named in bodies:
        if (path, name) in budget[1:]:
            continue  # a script that (indirectly) runs itself
        budget.append((path, name))
        found, w = text_runs(body + ("".join(" " + shlex.quote(a) for a in extra) if named else ""),
                             os.path.dirname(path), env, budget, f'{path} script "{name}"')
        budget.remove((path, name))
        out.extend(found)
        per[path] = max(per.get(path, 0), w)  # a package's pre/test/post run one after another
    top = sorted((w for w in per.values() if w), reverse=True)
    return out, sum(top[:conc])


def worker_count(args):
    """The -n value as a string, or None when xdist isn't requested."""
    val = None
    for k, tok in enumerate(args):
        if tok in ("-n", "--numprocesses") and k + 1 < len(args):
            val = args[k + 1]
        elif tok.startswith("--numprocesses="):
            val = tok.split("=", 1)[1]
        elif re.fullmatch(r"-n\S+", tok):
            val = tok[2:].lstrip("=")
    return val


def _num(val):
    """val as a small non-negative int, else None (`int()` raises on '²' or 5000 digits)."""
    return int(val) if val and re.fullmatch(r"[0-9]{1,6}", val) else None


def over_cap(val):
    if val is None:
        return False
    n = _num(val)
    return n is None or n > MAX_WORKERS  # auto / logical / anything we can't bound


def timeout_disabled(args):
    """pytest-timeout runs only for a value > 0 (from --timeout or `-o timeout=`),
    and not at all under `-p no:timeout`."""
    vals = []
    for k, tok in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else ""
        if tok in ("-p", "-pno:timeout") and (tok != "-p" or nxt == "no:timeout"):
            return True
        if tok == "--timeout":
            vals.append(nxt)
        elif tok.startswith("--timeout="):
            vals.append(tok[10:])
        elif tok in ("-o", "--override-ini") and nxt.startswith("timeout="):
            vals.append(nxt[8:])
        elif tok.startswith(("-otimeout=", "-o=timeout=", "--override-ini=timeout=")):
            vals.append(tok.split("timeout=", 1)[1])
    for v in vals:
        try:
            if not float(v or 0) > 0:  # nan, and an empty `-o timeout=`, too
                return True
        except ValueError:
            pass
    return False


def requested(args):
    n = _num(worker_count(args))
    return n if n else 1


def serial(args):
    """True when pytest runs in-process: no -n, or `-n 0` (xdist spawns no workers)."""
    val = worker_count(args)
    return val is None or _num(val) == 0


def reserve(items):
    """Workers live at once for [(workers, lane)]: lanes overlap, so they add;
    runs in one lane follow one another, so only the largest counts."""
    lanes = {}
    for w, lane in items:
        lanes[lane] = max(w, lanes.get(lane, 0))
    return sum(lanes.values())


def script_path(seg, cwd):
    """The shell script this segment executes, or None."""
    i, _ = command_word(seg)
    if i >= len(seg) or not (path := run_target(seg, cwd)):  # a bare name runs from PATH: not ours
        return None
    explicit = os.path.basename(seg[i]) in SHELLS or seg[i] in ("source", ".")  # `bash -e x.sh`, `source x`
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > SCRIPT_MAX_BYTES:
            return None
        with open(path, errors="replace") as f:
            first = f.readline()
    except OSError:
        return None
    if explicit or (first.startswith("#!") and re.search(r"\b(ba|z)?sh\b", first)):
        return path
    return None


def run_target(seg, cwd):
    """The script path seg runs (`bash -e x.sh`, `sh x.sh`, `./x.sh`, `source x`, `. x`), on disk or not."""
    i, _ = command_word(seg)
    if i >= len(seg):
        return None
    head, rest = seg[i], seg[i + 1:]
    if os.path.basename(head) in SHELLS or head in ("source", "."):
        k = 0
        while k < len(rest) and rest[k].startswith("-") and rest[k] not in ("-", "--"):
            if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", rest[k]):
                return None  # `bash -c`: inline_command
            k += 2 if rest[k] in ("-o", "+o", "-O", "+O") else 1
        rest = rest[k + 1:] if rest[k:k + 1] == ["--"] else rest[k:]
        if not rest:
            return None
        head = rest[0]
    elif "/" not in head:
        return None
    return os.path.normpath(os.path.join(cwd or "/", os.path.expanduser(head)))


def script_runs(path, cwd, env, memo, text=None):
    """([(line_no, segment, args)] for each pytest run in a script,
    [(line_no, env, args)] for each vitest run, the workers those runs can
    have live at once, the scope it ends in). `cd`, `export` and `unset` are
    followed; a `bash -c` string is scanned in its own child scope."""
    out, vout, items, top = [], [], [], Scopes(cwd, env)
    try:
        text = open(path, errors="replace").read() if text is None else text
    except OSError:
        return out, vout, 0, top.at(())

    def run(n, seg, bg, scope, maybe):  # scope = {"cwd": ..., "env": {...}}, updated by cd/export
        if (inline := inline_command(seg)) is not None:  # a child process: its own Scopes
            child = Scopes(wrapper_cwd(seg, scope["cwd"]), {**scope["env"], **command_word(seg)[1]})
            for s, b, sub, m in segments(inline, depth=True):
                run(n, s, b or bg, child.at(sub), m)
            if _runs_eval(seg):
                eval_aftermath(inline, scope)
        elif (to := cd_target(seg)) is not None:
            apply_cd(scope, to, maybe or _control(seg)[1])
        elif env_statement(seg, scope["env"], maybe):
            pass
        elif (a := pytest_args(seg)) is not None:
            if not NO_RUN_OPTS.intersection(a):
                out.append((n, seg, a))
                items.append((requested(a), bg))
        elif (vs := memo_runs(memo, seg, scope))[0]:
            vout.extend((n, e, a) for _, e, a in vs[0])
            items.append((vs[1], bg))

    for seg, bg, sub, maybe, n in segments(text, depth=True, lines=True):  # whole text: `(` may span lines
        run(n, seg, bg, top.at(sub), maybe)
    return out, vout, reserve(items), top.at(())


def is_full_suite(args):
    positional, skip = [], False
    for tok in args:
        if skip:
            skip = False
            continue
        if tok[:1] in (">", "<") or re.match(r"^\d?>", tok):
            break  # redirection: the rest isn't pytest's
        if tok.startswith("-"):
            skip = tok in VALUE_OPTS
            continue
        positional.append(tok)
    return all(p in TEST_ROOTS for p in positional)


def corrected(seg):
    i, _ = command_word(seg)  # wrapper options in front (`nice -n 5`) are not xdist's
    out = " ".join(_q(t) for t in seg[i:])
    out = re.sub(r"(?<!\S)(--numprocesses[= ]\S+|-n ?\S+)", f"-n {MAX_WORKERS}", out)
    out = " ".join([t if t in CONTROL else _q(t) for t in seg[:i]] + [out])
    if "--dist" not in out:
        out += " --dist loadfile"
    return _with_redirs(out, seg)


def ps_rows():
    if PS_FILE:
        text = open(PS_FILE).read()
    else:
        text = subprocess.run(["ps", "-axo", "pid=,ppid=,etime=,command="],
                              capture_output=True, text=True, timeout=5).stdout
    for line in text.splitlines():
        parts = line.split(None, 3)
        if len(parts) == 4 and parts[0].isdigit() and parts[1].isdigit():
            yield int(parts[0]), int(parts[1]), parts[2], parts[3]


def descendants(rows, roots):
    """The pids in roots and every one under them."""
    children, out, todo = {}, set(roots), list(roots)
    for pid, ppid, _, _ in rows:
        children.setdefault(ppid, []).append(pid)
    while todo:
        new = [p for p in children.get(todo.pop(), ()) if p not in out]
        out.update(new)
        todo.extend(new)
    return out


def agent_rows():
    """ps_rows() without the machine's own CI jobs: every descendant of a
    self-hosted GitHub Actions `Runner.Worker`. Each runner takes one job at a
    time, so CI is bounded by its runner count already, and counting its jobs
    here would hold slots that local agents need."""
    rows = list(ps_rows())
    ci = descendants(rows, [pid for pid, _, _, cmd in rows if RUNNER_WORKER.match(cmd)])
    return [r for r in rows if r[0] not in ci]


def live_full_suites():
    """Full-suite pytest controllers: interpreter processes only (shells,
    `timeout`, and xdist workers excluded), a child of a match deduped."""
    hits = {}
    for pid, ppid, etime, cmd in agent_rows():
        toks = tokenize(cmd)
        if not toks or not (_is_python(toks[0]) or _is_pytest(toks[0])):
            continue
        args = pytest_args(toks, skip_wrappers=False)
        if args is not None and not NO_RUN_OPTS.intersection(args) and is_full_suite(args):
            hits[pid] = (ppid, etime, cmd)
    return [(pid, e, c) for pid, (ppid, e, c) in hits.items() if ppid not in hits]


def live_load(rows):
    """(a pid per worker, holders) in agent_rows(): live xdist workers plus serial pytest
    controllers (a controller with -n is represented by its workers), plus
    vitest workers: a node child of a vitest controller, or any process with
    the `--require .../vitest/suppress-warnings.cjs` signature (vitest 4; in
    vitest 2 only the vm pools carry it). A vitest controller with no worker
    processes (threads pool, or not yet forked) counts as TEST_MAX_WORKERS."""
    load, holders, ctl, vctl, vworkers = [], [], {}, {}, {}
    rows = [(pid, ppid, etime, cmd, tokenize(cmd)) for pid, ppid, etime, cmd in rows]
    for pid, ppid, etime, cmd, toks in rows:
        title = VITEST_TITLE.fullmatch(cmd.strip())
        if (title and not title[1]) or (toks and re.fullmatch(r"node\d*", os.path.basename(toks[0]))
                                       and not VITEST_WORKER.search(cmd)
                                       and vitest_args(toks, skip_wrappers=False) is not None):
            vctl[pid] = (etime, cmd)
    for pid, ppid, etime, cmd, toks in rows:
        if pid in vctl:
            continue
        node = bool(toks) and re.fullmatch(r"node\d*", os.path.basename(toks[0])) is not None
        title = VITEST_TITLE.fullmatch(cmd.strip())
        if VITEST_WORKER.search(cmd) or (title and title[1]):
            load.append(pid)
            vworkers[ppid] = vworkers.get(ppid, 0) + 1
            continue
        if node and ppid in vctl:  # vitest 2 pre-retitle forks, tsc, a setup server: load, not the pool
            load.append(pid)
            continue
        if not toks or not (_is_python(toks[0]) or _is_pytest(toks[0])):
            continue
        if XDIST_WORKER.replace(" ", "") in cmd.replace(" ", ""):
            load.append(pid)
            continue
        args = pytest_args(toks, skip_wrappers=False)
        if args is not None and not NO_RUN_OPTS.intersection(args) and serial(args):
            ctl[pid] = (ppid, etime, cmd)
    for pid, (ppid, etime, cmd) in ctl.items():
        if ppid not in ctl:
            load.append(pid)
            holders.append(f"pid {pid} ({etime}): {_redact(cmd)[:100]}")
    for pid, (etime, cmd) in vctl.items():
        n = vworkers.get(pid, 0)
        load += [] if n else [pid] * MAX_WORKERS
        holders.append(f"pid {pid} ({etime}, {n or MAX_WORKERS} vitest workers): {_redact(cmd)[:100]}")
    return load, holders


def proc_cwd(pid):
    if PS_FILE:
        return "?"
    try:
        out = subprocess.run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"],
                             capture_output=True, text=True, timeout=3).stdout
        return next((ln[1:] for ln in out.splitlines() if ln.startswith("n")), "?")
    except Exception:
        return "?"


def fresh_claims():
    now, out = time.time(), []
    for name in os.listdir(STATE_DIR):
        if not name.startswith("claim-"):
            continue
        path = os.path.join(STATE_DIR, name)
        try:
            c = json.load(open(path))
        except Exception:
            continue
        if now - c.get("ts", 0) > CLAIM_TTL:
            try:
                os.remove(path)
            except OSError:
                pass
        else:
            out.append({**c, "path": path})
    return out


def live_shells(rows):
    return {pid: cmd for pid, _, _, cmd in rows if os.path.basename(cmd.split(None, 1)[0]) in SHELLS}


def still_starting(claims, rows, load):
    """Workers the claims hold for runs not in ps yet. A claim's run is the
    shell that started after it with its command in argv (how Claude Code runs
    Bash). Live workers under that shell come off the claim; once all of them
    have shown up it holds none, also after they exit. No such shell: it holds
    them all."""
    def bare(text):  # that argv quotes the command once more
        return re.sub(r"[\s'\"\\]", "", text)

    pending, shells = 0, {pid: bare(_redact(cmd)) for pid, cmd in live_shells(rows).items()}
    for c in sorted(claims, key=lambda c: c.get("ts", 0)):
        n, old, want = int(c.get("workers", 1)), c.get("shells", shells), bare(c.get("command", ""))
        shell = next((pid for pid, cmd in shells.items() if pid not in old and want in cmd), None)
        if shell is not None:
            run = descendants(rows, [shell])
            shells = {pid: cmd for pid, cmd in shells.items() if pid not in run}  # one claim per shell
            n = max(0, n - sum(pid in run for pid in load))
            if not n:
                with open(c["path"], "w") as f:
                    json.dump({**c, "workers": 0}, f)
        pending += n
    return pending


TO_CI = ("Run only the test files your change affects. The full suite runs in CI on the pull request: "
         "once the work is committed, push its branch (never main) and open or update the PR. "
         "Wait for a slot only if this repo's CI runs no tests.")


def admit(session_id, cwd, command, want, full, whole):
    """Return None if admitted (claim written), else a deny reason. `want` is
    the worker count this command adds; `full` whether it runs a full pytest
    suite; `whole` whether it runs any suite, pytest or vitest, with no files
    named: its refusal points at CI, where a retry here would only wait."""
    os.makedirs(STATE_DIR, exist_ok=True)
    with open(os.path.join(STATE_DIR, ".lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        claims = fresh_claims()
        # Own full-suite claims never block (a retry); own worker claims do
        # count -- the session may admit again before its first run is in ps.
        full_claims = [c for c in claims if c.get("full", True) and c.get("session_id") != session_id]
        live = live_full_suites() if full else []
        if full and max(len(live), len(full_claims)) >= MAX_FULL:
            if live:
                pid, etime, cmd = live[0]
                who = f"pid {pid}, running {etime}, cwd {proc_cwd(pid)}: {_redact(cmd)[:160]}"
            else:
                c = full_claims[0]
                who = f"just admitted for session {c.get('session_id')} in {c.get('cwd')}"
            return (f"a full pytest suite is already running on this machine ({who}). "
                    f"Limit is {MAX_FULL} at a time. {TO_CI}")
        rows = agent_rows()
        load, holders = live_load(rows)
        pending = still_starting(claims, rows, load)
        if len(load) + pending + want > MAX_TOTAL:
            who = "; ".join(holders[:3]) or f"{len(load)} live test workers"
            return (f"{len(load)} test workers are live on this machine (pytest xdist + vitest) and "
                    f"{pending} more were just admitted; this run adds {want}, over the "
                    f"machine-wide cap of {MAX_TOTAL} "
                    f"(stacked runs once exhausted memory and panicked the machine). Live: {who}. "
                    + (TO_CI if whole else "Wait for a run to finish, or drop to fewer workers."))
        name = f"claim-{time.time():.6f}-{os.getpid()}.json"
        with open(os.path.join(STATE_DIR, name), "w") as f:
            json.dump({"ts": time.time(), "session_id": session_id, "cwd": cwd,
                       "command": _redact(command)[:300], "workers": want, "full": full,
                       "shells": list(live_shells(rows))}, f)
    return None


def _redactor():
    """cleanup-sweep.py's credential scrubber, so a token typed inline in a
    test command never rests in the ledger or a claim file. Identity when the
    helper is absent (a partial vendor of hooks/)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cleanup-sweep.py")
    try:
        spec = importlib.util.spec_from_file_location("_cleanup_sweep_redact", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod._redact
    except Exception:
        return lambda text: text


_REDACT = []


def _redact(text):
    if not _REDACT:  # lazy: only the deny/bypass/claim paths pay for the import
        _REDACT.append(_redactor())
    return _REDACT[0](text)


def log(decision, reason, payload, command):
    try:
        with open(LEDGER, "a") as f:
            f.write(json.dumps({
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "decision": decision,
                "reason": _redact(reason), "session_id": payload.get("session_id"),
                "cwd": payload.get("cwd"), "command": _redact(command)[:300]}) + "\n")
    except Exception:
        pass


def inline_command(seg):
    """The command string of `bash [opts] -c CMD` (also `-xc`, `-e -c`,
    `-o pipefail -c`), or None. Only leading options are searched, so a
    script's own `-c` argument is never mistaken for one."""
    i, _ = command_word(seg)  # `timeout 600 bash -c ...` too
    for j in range(min(i, len(seg))):  # `env -S 'npx vitest run'`: env splits that string and runs it
        if seg[j] == "env":
            for k in range(j + 1, min(i, len(seg))):
                opt, eq, val = seg[k].partition("=")
                if opt in ("-S", "--split-string"):
                    val = val if eq else (seg[k + 1] if k + 1 < len(seg) else "")
                    return " ".join([val] + [shlex.quote(t) for t in seg[i:]])
    if i < len(seg) and seg[i] == "eval":
        return " ".join(seg[i + 1:]) or None  # `eval "$(cat <<EOF ...)"` runs what it is handed
    if i >= len(seg) or os.path.basename(seg[i]) not in SHELLS:
        return None
    i += 1
    while i < len(seg) and seg[i][:1] in "-+" and seg[i] not in ("-", "--"):
        if re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", seg[i]):
            return seg[i + 1] if i + 1 < len(seg) else None
        i += 2 if seg[i] in ("-o", "+o", "-O", "+O") else 1
    return None  # a heredoc the shell reads is scanned by segments()


def scan(command, cwd, runs, scripted, vruns, env, memo=None):
    """Collect command's pytest runs into runs / scripted and its vitest runs
    into vruns as (where, segment to prefix, env in effect, args); return the
    workers they can have live at once."""
    items, scopes, memo = [], Scopes(cwd, env), {} if memo is None else memo
    written = memo.setdefault("written", {})  # heredoc bodies this command wrote to files
    for seg, bg, sub, maybe in segments(command, depth=True):
        scope = scopes.at(sub)
        cwd, env = scope["cwd"], scope["env"]
        for target, body in getattr(seg, "writes", ()):
            for base in {cwd or "/", "/" if target.startswith("$") else cwd or "/"}:  # `$F`: same file after a cd
                path = os.path.normpath(os.path.join(base, os.path.expanduser(target)))
                written[path] = written.get(path, "") + body + "\n"  # `>>` keeps what is there
        i, prefix = command_word(seg)
        outer = {**env, **prefix}
        dirs = [wrapper_cwd(seg, c) for c in [cwd] + scope["alt"]]  # everywhere the command may run
        scripts = [(p, d, written[p]) for d in dirs  # written above, run here
                   if (p := next((t for t in (run_target(seg, d), run_target(seg, "/")) if t in written), None))]
        if (inline := inline_command(seg)) is not None:  # `bash -c "pytest ..."`
            items.append((scan(inline, dirs[0], runs, scripted, vruns, outer, memo), bg))
            if _runs_eval(seg):
                eval_aftermath(inline, scope)
        elif (to := cd_target(seg)) is not None:
            apply_cd(scope, to, maybe or _control(seg)[1])
        elif env_statement(seg, env, maybe):
            pass
        elif (a := pytest_args(seg)) is not None:
            if not NO_RUN_OPTS.intersection(a):
                runs.append((seg, a))
                items.append((requested(a), bg))
        elif (vs := memo_runs(memo, seg, scope))[0]:
            vruns.extend((w, seg, e, a) for w, e, a in vs[0])
            items.append((vs[1], bg))
        else:  # the file on disk too: an append or a skipped write keeps it
            scripts += [(p, d, None) for d in dirs if (p := script_path(seg, d))]
        unsure = maybe or _control(seg)[1] or len(dirs) > 1 or len(scripts) > 1
        for path, d, text in scripts:
            found, vfound, w, end = script_runs(path, d, outer, memo, text)
            scripted.extend((f"{path}:{n}", s, a) for n, s, a in found)
            vruns.extend((f"{path}:{n}", seg, e, a) for n, e, a in vfound)
            items.append((w, bg))  # only one of them runs, and a lane keeps the largest
            if seg[i] in ("source", "."):
                source_aftermath(scope, prefix, d, end, unsure)
    return reserve(items)


def decide(payload):
    if payload.get("tool_name") != "Bash":
        return None
    command = (payload.get("tool_input") or {}).get("command")
    if not isinstance(command, str):
        return None
    runs, scripted, vruns = [], [], []
    env = {k: os.environ[k] for k in VITEST_ENV if k in os.environ}
    want = scan(command, payload.get("cwd"), runs, scripted, vruns, env)
    if not runs and not scripted and not vruns:
        return None
    if "TEST_ADMISSION_BYPASS=1" in command or os.environ.get("TEST_ADMISSION_BYPASS") == "1":
        log("bypass", "TEST_ADMISSION_BYPASS=1", payload, command)
        return None
    reasons = []
    for where, seg, args in [(None, s, a) for s, a in runs] + scripted:
        at = f"In {where}: " if where else ""
        if over_cap(worker_count(args)):
            reasons.append(
                f"{at}`-n {worker_count(args)}` exceeds the machine-wide cap of {MAX_WORKERS} xdist "
                f"workers (parallel agent fleets on one machine exhausted swap). Re-run as: "
                f"{corrected(seg)}")
        if timeout_disabled(args):
            reasons.append(
                f"{at}`--timeout=0` (or -p no:timeout) switches off pytest-timeout, the one brake on a runaway test "
                f"(an unbounded run once grew to ~108 GB and panicked the machine). "
                f"Set a real bound, e.g. --timeout=900.")
    for where, seg, env, args in vruns:
        if vitest_cap(env, args) is None:
            at = f"In {where}: " if where else ""
            reasons.append(
                f"{at}vitest has no worker cap at or below {MAX_WORKERS}, so it starts one worker "
                f"per core minus one (one `vitest run` was measured holding 23 workers at ~657% CPU). "
                f"Re-run as: {vitest_corrected(seg)}"
                + (" (if that script sets VITEST_MAX_* itself, lower it there: the inner value wins)"
                   if where else ""))
    reasons = list(dict.fromkeys(reasons))  # two vitest lines in one script share a fix
    if not reasons:
        full = any(is_full_suite(a) for _, a in runs)
        whole = (any(is_full_suite(a) for *_, a in runs + scripted)
                 or any(vitest_whole_suite(a) for *_, a in vruns))
        r = admit(payload.get("session_id"), payload.get("cwd"), command, want, full, whole)
        if r:
            reasons.append(r)
    if not reasons:
        return None
    log("deny", " | ".join(reasons), payload, command)
    return " ".join(reasons)


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    try:
        reason = decide(payload)
    except Exception as e:  # fail open, but leave a trace
        log("error", repr(e), payload if isinstance(payload, dict) else {}, "")
        return 0
    if reason:
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                          "permissionDecision": "deny",
                                          "permissionDecisionReason": reason}}, sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
