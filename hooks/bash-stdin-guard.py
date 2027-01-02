#!/usr/bin/env python3
"""Restore the missing `< /dev/null` guard on heredoc Bash commands.

Claude Code appends `< /dev/null` to every Bash tool command EXCEPT when the
command contains a heredoc -- see the CLI's own H5n()/xSt() pair:

    function H5n(e,n=!0){ if(xSt(e)||pds(e)){ let d=quote(e);
                          if(xSt(e)) return d;            // <-- no redirect
                          return n?`${d} < /dev/null`:d } ... }

Without it the tool shell inherits the CLI's own stdin, a unix socketpair that
never reaches EOF.  Any command in that block that reads stdin with no file
argument (`jq -r .`, `sort`, `cat`, `grep pat`, `python3 -`, `read`) blocks
forever, the Bash tool call never returns, and the terminal -- plain zsh tab or
tmux pane -- looks wedged.  Measured 2026-09-15: a `jq -r` missing its filename
held a session for 6h10m.

Prepending `exec < /dev/null` gives the shell the same stdin the CLI would have
given it anyway.  Heredocs are unaffected: a heredoc redirect overrides the
shell's fd 0 for its own command.

Second job: under zsh, deny `$VAR:<path>` and hand back the braced
command.  zsh reads `:t` after an unbraced parameter as a history modifier, so
`git show $SHA:tests/x` runs `git show <sha>ests/x`, even inside double quotes.
Switching the tool shell to /bin/bash was piloted and rejected: bash 3.2 cannot
parse an apostrophe in `-m "$(cat <<'EOF' ...)"`, the commit and PR body shape.

Third job: under zsh, deny an unquoted word that starts with `=` and
hand back the escaped command.  zsh's EQUALS option replaces `=name` with the path
of the command `name`, and a miss aborts the whole command: `echo =====` dies with
`==== not found` before anything runs.

Fourth job: under zsh, deny an unquoted bare `$name` / `${name}` in a
`for ... in` list or after `set --` and hand back the command with `${=name}`.  zsh
does not word-split parameters, so `for r in $list` runs once with the whole string
and every per-item ledger row or merge built from it comes out malformed.
"""
from __future__ import annotations
import bisect
import json
import os
import re
import shutil
import sys

# Ported verbatim from the CLI's xSt(): the same test that suppresses the guard.
_BITSHIFT = (
    re.compile(r"\d\s*<<\s*\d"),
    re.compile(r"\[\[\s*\d+\s*<<\s*\d+\s*\]\]"),
    re.compile(r"\$\(\(.*<<.*\)\)"),
)
# re.ASCII so \w means [A-Za-z0-9_] exactly as it does in the CLI's JS regex;
# Python's default unicode \w would classify a non-ASCII delimiter as a heredoc
# the CLI does not, and we would guard a command it already guarded.
_HEREDOC = re.compile(r"<<-?\s*(?:(['\"]?)(\w+)\1|\\(\w+))", re.ASCII)

GUARD = "exec < /dev/null"

# Modifier letters tabulated against real zsh 5.9; the test suite spot-checks them
# when zsh is installed.  A word character must follow, which is what separates
# `$SHA:tests/x` from a deliberate `$f:t`, `$f:t:r`, `$f:h/lib`, `$f:r.jpg` or
# `$f:s/a/b/`: bracing those would change what they mean.  So a one-letter directory
# (`$SHA:t/x`) stays undetected, as do `:F` and `:W`, which take a delimiter argument
# and so depend on the whole path.  The 7-day replay lost no real command to this.
_MODIFIER = re.compile(
    r"(?<!\$)\$(?P<var>[A-Za-z_]\w*|\d+):"
    r"(?:[APQacehlqrstu]|[fgw][APQacehlqrstu])"
    r"[\w-][\w./-]*",
    re.ASCII,
)
# Wider than _HEREDOC: a delimiter like 'PY-EOF' is not a heredoc to the CLI, but
# it is to the shell, and its literal body must not be scanned as code.
_HEREDOC_OPEN = re.compile(r"<<(-?)\s*(?:'([^']+)'|\"([^\"]+)\"|\\([\w.-]+)|([A-Za-z_][\w.-]*))", re.ASCII)


def has_heredoc(cmd: str) -> bool:
    if any(p.search(cmd) for p in _BITSHIFT):
        return False
    return bool(_HEREDOC.search(cmd))


def needs_guard(cmd: str) -> bool:
    if not has_heredoc(cmd):
        return False                      # CLI already appends < /dev/null
    head = cmd.lstrip()
    return not head.startswith(GUARD)     # idempotent


def blank_literals(cmd: str, words_only: bool = False) -> str:
    """Same-length copy of `cmd` with text the shell will not expand blanked:
    single quotes, $'...', backslash escapes, comments, quoted heredoc bodies.
    hooks/shell-code-only.sh drops double quotes and offsets, and both matter
    here: `"$SHA:tests/x"` corrupts too, and the fix is spliced in by position.
    words_only also blanks what the shell expands but never splits into words:
    double-quoted text (the quotes stay) and unquoted heredoc bodies."""
    out = list(cmd)
    n = len(cmd)
    in_dq = in_backticks = False
    stack: list[bool] = []             # in_dq to restore at each closing paren
    pending: list[tuple[bool, str, bool]] = []
    last_close = cmd.rfind("))")       # no rescan to the end for each unclosed `((`
    i = 0

    def blank(start: int, end: int) -> None:
        out[start:end] = " " * (min(end, n) - start)

    while i < n:
        c = cmd[i]
        if c == "\\":
            blank(i, i + 2)
            i += 2
        elif cmd.startswith("$((", i) and i < last_close and (end := cmd.find("))", i)) >= 0:
            i = end + 2                # arithmetic: its `<<` is a shift, not a heredoc
        elif c == "`":                 # re-enters code even inside double quotes
            if in_backticks:
                in_dq = stack.pop() if stack else False
            else:
                stack.append(in_dq)
                in_dq = False
            in_backticks = not in_backticks
            i += 1
        elif in_dq:
            if c == '"':
                in_dq = False
            elif cmd.startswith("$(", i):
                stack.append(True)
                in_dq = False
                i += 1
            elif words_only:
                blank(i, i + 1)
            i += 1
        elif c == "'":
            end = cmd.find("'", i + 1)
            end = n if end < 0 else end + 1
            blank(i, end)
            i = end
        elif cmd.startswith("$'", i):
            end = i + 2
            while end < n and cmd[end] != "'":
                end += 2 if cmd[end] == "\\" else 1
            blank(i, end + 1)
            i = end + 1
        elif c == '"':
            in_dq = True
            i += 1
        elif cmd.startswith("((", i) and i < last_close and (end := cmd.find("))", i)) >= 0:
            i = end + 2                # same for an arithmetic command
        elif c == "(":
            stack.append(False)
            i += 1
        elif c == ")":
            in_dq = stack.pop() if stack else False
            i += 1
        elif c == "#" and (i == 0 or cmd[i - 1] in " \t\n;|&("):
            end = cmd.find("\n", i)
            end = n if end < 0 else end
            blank(i, end)
            i = end
        elif cmd.startswith("<<<", i):
            i += 3
        elif cmd.startswith("<<", i) and (m := _HEREDOC_OPEN.match(cmd, i)):
            literal = m.group(5) is None
            delim = m.group(2) or m.group(3) or m.group(4) or m.group(5)
            pending.append((m.group(1) == "-", delim, literal))
            i = m.end()
        elif c == "\n" and pending:
            i += 1
            for strip_tabs, delim, literal in pending:
                start = i
                while i < n:
                    end = cmd.find("\n", i)
                    end = n if end < 0 else end
                    line = cmd[i:end]
                    i = min(end + 1, n)
                    if (line.lstrip("\t") if strip_tabs else line) == delim:
                        break
                if literal or words_only:
                    blank(start, i)
                else:                  # an unquoted body still honours `\$`
                    for esc in re.finditer(r"\\.", cmd[start:i]):
                        blank(start + esc.start(), start + esc.end())
            pending = []
        else:
            i += 1
    return "".join(out)


def tool_shell_is_zsh() -> bool:
    """The CLI's own pick: the first executable one of these naming bash or zsh,
    else zsh if it is installed."""
    for shell in (os.environ.get("CLAUDE_CODE_SHELL"), os.environ.get("SHELL")):
        if shell and ("zsh" in shell or "bash" in shell) and os.access(shell, os.X_OK):
            return "zsh" in os.path.basename(shell)
    return shutil.which("zsh") is not None


def _brace(m: re.Match) -> str:
    return f"${{{m['var']}}}{m[0][len(m['var']) + 1:]}"


def brace_modifiers(cmd: str) -> tuple[str, list[str]]:
    """(corrected command, the `$VAR:` fragments it changed)."""
    matches = list(_MODIFIER.finditer(blank_literals(cmd)))
    fixed = cmd
    for m in reversed(matches):
        fixed = f"{fixed[:m.start()]}{_brace(m)}{fixed[m.end():]}"
    return fixed, [m[0] for m in matches]


def modifier_reason(fragments: list[str]) -> str:
    var = _MODIFIER.match(fragments[0])["var"]
    braced = ", ".join(sorted({_MODIFIER.sub(_brace, f) for f in fragments}))
    return (
        f"zsh reads the letter after `${var}:` in `{fragments[0]}` as a history modifier, "
        f"so the value and the path both get corrupted. Brace it: {braced}. "
        f"If you did mean a zsh modifier, put it inside the braces, as in `${{{var}:h}}`."
    )


# A word, or an assignment's value, that opens with `=`.  `[[ a == b ]]` and
# `(( a == b ))` are operators, not words, so those spans are blanked first.
_WORD_BREAK = " \t\n;|&()<>`"
_EQUALS_WORD = re.compile(r"(?:^|(?<=[\s;|&()<>`]))(?:[A-Za-z_]\w*=)?(?P<word>=[^\s;|&()<>`]+)", re.ASCII)
_TEST_OR_MATH = re.compile(r"(?:^|(?<=[\s;|&(`]))(?:\[\[(?=\s)|\(\()|\$\(\(")
_TEST_CLOSE = re.compile(r"(?<=\s)\]\](?=[\s;|&)`]|$)")   # a word of its own, so not `[[:digit:]]`


def _span_end(code: str, m: re.Match) -> int:
    """End of the `[[ ... ]]` or `(( ... ))` opened at m, or -1 when it never closes."""
    if m[0] == "[[":
        close = _TEST_CLOSE.search(code, m.end())
        return close.end() if close else -1
    depth = 0
    for i in range(m.end() - 2, len(code)):   # counted, so `(( $((1)) == 1 ))` is one span
        depth += {"(": 1, ")": -1}.get(code[i], 0)
        if depth == 0:
            return i + 1
    return -1


def _blank_tests_and_math(code: str) -> str:
    """Blank each `[[ ... ]]` and `(( ... ))` span.  Linear: once a span of one kind
    runs off the end, no later one of that kind is searched for again."""
    out, i, open_ = list(code), 0, {"[[": True, "((": True}
    while (m := _TEST_OR_MATH.search(code, i)):
        kind = m[0][-2:]
        end = _span_end(code, m) if open_[kind] else -1
        if end < 0:
            open_[kind] = False
            i = m.end()
            continue
        out[m.start():end] = " " * (end - m.start())
        i = end
    return "".join(out)


_COMMAND_START = ("", *";|&({\n")
_KEYWORD_BEFORE = re.compile(r"(?:^|[\s;|&(])(?P<kw>do|then|else|elif|if|while|until|!)$")


def _occupied(cmd: str, code: str) -> str:
    """`code` with each blanked non-space character back as `x`, so a quoted or escaped
    word still occupies its place: in `'echo' set -- $x`, `set` is an argument.  A blanked
    newline stays one (a heredoc body still ends a command) unless it is a `\\` continuation,
    which zsh drops: that backslash and newline both stay blank, so in `set -- > \\<newline>
    $log` the redirect target is `$log`."""
    return "".join(" " if c == "\\" and k == " " and cmd[i + 1:i + 2] == "\n" and code[i + 1:i + 2] == " "
                   else "x" if k == " " and not c.isspace()
                   else "\n" if c == "\n" and k == " " and cmd[i - 1:i] != "\\" else k
                   for i, (c, k) in enumerate(zip(cmd, code)))


_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*(?:\[[^\]\s]*\])?\+?=.*", re.ASCII | re.DOTALL)


def _in_command_position(code: str, i: int, memo: dict[int, bool] | None = None) -> bool:
    """Whether the word at i starts a command.  A keyword or an assignment before it
    counts only when that word is in command position itself: in `echo do X==y`, `do` is
    an argument, and in `A=1 B==x`, `B==x` is a second assignment.  Each word before it
    is read once per `memo`, so a long command with many candidates stays linear."""
    seen = []
    while True:
        while i and code[i - 1] in " \t":
            i -= 1
        if memo is not None and i in memo:
            result = memo[i]
            break
        seen.append(i)
        tail = code[max(0, i - 6):i]   # the longest keyword, `while`/`until`, plus a separator
        if tail[-1:] in _COMMAND_START:
            result = True
            break
        if (kw := _KEYWORD_BEFORE.search(tail)):
            i -= len(kw["kw"])
            continue
        k = i
        while k and code[k - 1] not in _WORD_BREAK:
            k -= 1
        if not _ASSIGNMENT.fullmatch(code, k, i):
            result = False
            break
        i = k
    if memo is not None:
        memo.update(dict.fromkeys(seen, result))
    return result


def escape_equals(cmd: str) -> tuple[str, list[str]]:
    """(command with each `=word` escaped as `\\=word`, the words it changed).
    A word naming a real command (`=python3`) is a deliberate lookup and stays."""
    code = _blank_tests_and_math(blank_literals(cmd, words_only=True))
    occ = _occupied(cmd, code)
    memo: dict[int, bool] = {}
    hits = [m for m in _EQUALS_WORD.finditer(code)
            if (m.start() == 0 or cmd[m.start() - 1] in _WORD_BREAK and cmd[m.start() - 2:m.start() - 1] != "\\")
            # (not `\==`, `'a'=b` or `a\ ==b`)
            # `X==y` is an assignment only in command position; `pip install pytest==9` is not
            and (m.start() == m.start("word") or _in_command_position(occ, m.start(), memo))
            and (name := cmd[m.start("word") + 1:m.end("word")].strip("\"'")) and not shutil.which(name)]
    # A `>` or `<` glued to a word before it (`pip install foo>=1.0`) is a version pin, and
    # `\\=` would leave a redirection writing a file named `=1.0`: that word is reported
    # whole and not escaped.
    fixed, words = cmd, []
    for m in reversed(hits):
        at = m.start("word")
        if cmd[at - 1:at] in ("<", ">") and at > 1 and cmd[at - 2] not in _WORD_BREAK:
            start = at - 1
            while start and cmd[start - 1] not in " \t\n;|&()`":
                start -= 1
            words.append(cmd[start:m.end("word")])
        else:
            fixed = f"{fixed[:at]}\\{fixed[at:]}"
            words.append(cmd[at:m.end("word")])
    return fixed, words[::-1]


def equals_reason(words: list[str]) -> str:
    plain = [w for w in words if w[0] == "="]
    redirected = [w for w in words if w[0] != "="]
    out = []
    if plain:
        word = plain[0]
        out.append(f"zsh expands an unquoted word that starts with `=` into the path of the command it "
                   f"names, so `{word}` aborts the whole command with `{word[1:]} not found`. "
                   f"Escape or quote it: `\\{word}` or `'{word}'`.")
    if redirected:
        word = redirected[0]
        op = max(word.rfind("<"), word.rfind(">"))   # the `=word` itself holds neither
        target = word[op + 1:]
        out.append(f"In `{word}`, zsh reads `{word[op]}` as a redirection and `{target}` as a "
                   f"command lookup, so it aborts with `{target[1:]} not found`; escaping the `=` would "
                   f"redirect into a file named `{target}` instead. Quote the whole argument: `'{word}'`.")
    return " ".join(out)


# A bare `$name` / `${name}` word in a `for NAME in ...; do` list or after `set --`.
# Kept this narrow on purpose: everywhere else an unsplit value is usually what the
# author wanted, and every deny costs the session a retry.
# Known gaps, left open for the same reason: a `case` arm, `select`, and a list holding
# a `for` list holding a `$(a; b)` (its `;` ends the list early).
_FOR_HEAD = re.compile(r"\bfor\s+[A-Za-z_]\w*\s+in(?=\s)", re.ASCII)
_FOR_DO = re.compile(r"[;\n]\s*do\b")
_SET_HEAD = re.compile(r"\bset\s+--", re.ASCII)


# A redirect and its target, which can sit anywhere among a command's words and is no
# list item: `set -- >/dev/null $r` still passes `$r`.  `<(` and `>(` are substitutions.
# Whole operators, longest first, so the `|` of `&>|` is not read as a pipe.
_REDIRECT = re.compile(r"(?:&>>?[|!]?|>>?&[|!]?|>>?[|!]?|<<<|<<-?|<>|<&|<)(?!\()[ \t]*", re.ASCII)


def _word_end(occ: str, i: int) -> int:
    """End of the word starting at i, each `$(...)` and backtick span in it taken whole,
    so `>$(echo a; b).log` is one target."""
    depth, tick = 0, False
    while i < len(occ):
        c = occ[i]
        if c == "`":
            tick = not tick
        elif c == "(" and (depth or occ[i - 1:i] == "$"):
            depth += 1
        elif depth and c == ")":
            depth -= 1
        elif not (depth or tick) and c in " \t\n;&|()<>":
            break
        i += 1
    return i


def _blank_redirects(code: str, occ: str) -> str:
    """`code` with each redirect operator and its target blanked, found in `occ` so a
    quoted target (`> "a b"`) is blanked whole.  Each scan resumes past the last target,
    so an unclosed `$(` runs to the end once, not once per redirect."""
    out, i = list(code), 0
    while (m := _REDIRECT.search(occ, i)):
        i = _word_end(occ, m.end())
        out[m.start():i] = " " * (i - m.start())
    return "".join(out)


def _set_words_end(code: str, i: int) -> int:
    """Where the `set --` words from i end: the first `;`, newline, `&`, `|`, `)` or
    redirect left in `code` outside a `$(...)`, backtick or process substitution, so
    `set -- $(printf a) $r` still reaches `$r`."""
    depth, tick = 0, False
    for j in range(i, len(code)):
        c = code[j]
        if c == "`":
            tick = not tick
        elif c == "(" and (depth or code[j - 1] in "$<>" or code[j - 1] == "=" and code[j - 2].isspace()):
            depth += 1
        elif depth and c == ")":
            depth -= 1
        elif not (depth or tick) and c in ";\n&|)<>" and not (c in "<>" and code[j + 1:j + 2] == "("):
            return j
    return len(code)


_BARE_VAR = re.compile(r"(?<=\s)\$(?:(?P<a>[A-Za-z_]\w*)|\{(?P<b>[A-Za-z_]\w*)\})(?=\s|$)", re.ASCII)
# The flag lookaheads find the `a` once: a `[A-Za-z]*[aA][A-Za-z]*` split backtracks
# quadratically on a long run of letters.
_ARRAY_DECL = (
    re.compile(r"(?<![\w$])(?P<names>[A-Za-z_]\w*)(?:\+?=\(|\[[^\]\s]*\]\+?=)", re.ASCII),
    re.compile(r"\b(?:typeset|declare|local|readonly)(?:\s+-\w+)*?\s+-(?=[A-Za-z]*[aA])[A-Za-z]+\s+"
               r"(?P<names>[A-Za-z_]\w*(?:[ \t]+[A-Za-z_]\w*)*)", re.ASCII),
    re.compile(r"\bread(?:\s+-\w+)*?\s+-(?=[A-Za-z]*A)[A-Za-z]+\s+(?P<names>[A-Za-z_]\w*)", re.ASCII),
    re.compile(r"\bset\s+-A\s+(?P<names>[A-Za-z_]\w*)", re.ASCII),
)
# A function definition: `name()` or `function name`. Its body can run after a
# declaration that comes later in the text.
_FUNC_DEF = re.compile(r"(?:^|(?<=[\s;&|({]))(?:function\s+[A-Za-z_][\w.:-]*|[A-Za-z_][\w.:-]*\s*\(\s*\))",
                       re.ASCII)
_BODY_OPEN = re.compile(r"(?:[ \t]*\([ \t]*\))?\s*[{(]")
# `local`, or `typeset`/`declare` without -g: inside a function body the array lives
# only while that body runs, so it says nothing about the same name elsewhere.
_LOCAL_STMT = re.compile(r"\b(?:local|typeset|declare)(?=[ \t])(?P<flags>(?:[ \t]+-[A-Za-z]+)*)[^;&|\n]*",
                         re.ASCII)
# `unset NAME` drops an array, so a later scalar of that name splits again.  `-f`
# names functions and `-m` patterns, neither a variable this can track.
_UNSET = re.compile(r"\bunset(?P<flags>(?:[ \t]+-[A-Za-z]+)*)(?P<names>(?:[ \t]+[A-Za-z_]\w*)+)", re.ASCII)


def _body_owner(code: str) -> list[int]:
    """Per position, where the innermost function body holding it opens, or -1.
    Brackets are matched in one pass, so many definitions stay linear."""
    close, stack = {}, []
    for i, c in enumerate(code):
        if c in "{(":
            stack.append(i)
        elif c in "})" and stack and code[stack[-1]] == "({"[c == "}"]:
            close[stack.pop()] = i
    ends = {o.end() - 1: close.get(o.end() - 1, len(code))
            for m in _FUNC_DEF.finditer(code) if (o := _BODY_OPEN.match(code, m.end()))}
    owner, open_ = [], []
    for i in range(len(code)):
        if i in ends:
            open_.append(i)
        owner.append(open_[-1] if open_ else -1)
        while open_ and ends[open_[-1]] <= i:
            open_.pop()
    return owner


# zsh's own arrays, which already expand to one word per element.
_ZSH_ARRAYS = frozenset("argv path fpath cdpath manpath mailpath module_path pipestatus "
                        "match mbegin mend reply funcstack funcfiletrace functrace dirstack signals "
                        "precmd_functions preexec_functions chpwd_functions".split())
def _blank_substitutions(words: str) -> str:
    """Blank the inside of each `$(...)` and backtick span (the `$` and closing `)` stay,
    which no name can follow): zsh does split a command substitution, and a `$R`
    passed to the command inside one is an argument, not a list."""
    out, depth, tick = list(words), 0, False
    for i, c in enumerate(words):
        # `$(`, and process substitution: `<(`, `>(` and a word-initial `=(`
        opens = c == "(" and i and (words[i - 1] in "$<>" or words[i - 1] == "=" and (i < 2 or words[i - 2].isspace()))
        if c == "`":
            tick = not tick
        elif opens or (depth and c == "("):
            depth += 1
        elif depth and c == ")":
            depth -= 1
        if depth or tick or c == "`" or opens:
            out[i] = " "
    return "".join(out)


def _declares(occ: str, i: int, memo: dict[int, bool]) -> bool:
    """Whether the declaration (or `unset`) word at i runs as the command, itself or after `builtin`."""
    if _in_command_position(occ, i, memo):
        return True
    while i and occ[i - 1] in " \t":
        i -= 1
    k = i - len("builtin")
    return (k >= 0 and occ[k:i] == "builtin" and (not k or occ[k - 1] in _WORD_BREAK)
            and _in_command_position(occ, k, memo))


def split_words(cmd: str) -> tuple[str, list[str]]:
    """(command with each unsplit loop-list / `set --` expansion as `${=name}`, the
    expansions it changed).  Quoted text, heredoc bodies and `bash -c '...'` bodies
    are blanked first, so only what zsh itself runs is scanned."""
    code = blank_literals(cmd, words_only=True)
    occ = _occupied(cmd, code)
    memo: dict[int, bool] = {}
    words = _blank_redirects(code, occ)
    # (name, body or -1) -> where its array declarations and its `unset`s start. A
    # declaration only covers the expansions after it, up to an `unset`,
    # unless the command defines a function: then every top-level declaration counts and
    # no `unset` does, since a body written earlier can run later. A function-local one
    # covers the later expansions in its own body, and every expansion in another body,
    # which it may call (shell locals are dynamically scoped).
    anywhere = _FUNC_DEF.search(code) is not None
    owner = _body_owner(code) if anywhere else []
    in_local = bytearray(len(code))
    for m in _LOCAL_STMT.finditer(code) if anywhere else ():
        if m[0].startswith("local") or "g" not in m["flags"]:
            in_local[m.start():m.end()] = b"\1" * (m.end() - m.start())
    declared: dict[tuple[str, int], list[int]] = {}
    unset: dict[tuple[str, int], list[int]] = {}
    local_bodies: dict[str, set[int]] = {}
    for n, pattern in enumerate(_ARRAY_DECL):
        for m in pattern.finditer(code):
            # `typeset`/`read`/`set -A` declare only as the command itself: in
            # `printf %s typeset -a xs` they are arguments.  `xs=(...)` also follows `local`.
            if n and not _declares(occ, m.start(), memo):
                continue
            body = owner[m.start()] if anywhere and in_local[m.start()] else -1
            for name in m["names"].split():
                declared.setdefault((name, body), []).append(m.start())
                if body >= 0:
                    local_bodies.setdefault(name, set()).add(body)
    for m in _UNSET.finditer(code):
        if not set(m["flags"]) & set("fm") and _declares(occ, m.start(), memo):
            for name in m["names"].split():
                unset.setdefault((name, owner[m.start()] if anywhere else -1), []).append(m.start())
    for positions in (*declared.values(), *unset.values()):
        positions.sort()

    def still_declared(key: tuple[str, int], at: int) -> bool:
        """Whether the last declaration of `key` before `at` has no `unset` after it."""
        decls, gone = declared.get(key, ()), unset.get(key, ())
        if not (k := bisect.bisect_left(decls, at)):
            return False
        u = bisect.bisect_left(gone, at)
        return not u or gone[u - 1] < decls[k - 1]

    def is_array(name: str, at: int) -> bool:
        if name in _ZSH_ARRAYS:
            return True
        if not anywhere:
            return still_declared((name, -1), at)
        body = owner[at]
        return ((name, -1) in declared or still_declared((name, body), at)
                or body >= 0 and any(b != body for b in local_bodies.get(name, ())))
    spans, i = [], 0
    while (head := _SET_HEAD.search(code, i)):   # each scan resumes past the last, so linear
        i = _set_words_end(words, head.end())
        if _in_command_position(occ, head.start(), memo):
            spans.append((head.end(), i))
    # Each `for` list runs to the next `;`, newline, `&` or `|`.  Indexed once up front,
    # so a long run of `for x in` with no terminator is linear, not a rescan per match.
    ends, nxt = [len(code)] * (len(code) + 1), len(code)
    for i in range(len(code) - 1, -1, -1):
        if code[i] in ";\n&|":
            nxt = i
        ends[i] = nxt
    for m in _FOR_HEAD.finditer(code):
        end = ends[m.end()]
        if _in_command_position(occ, m.start(), memo) and _FOR_DO.match(code, end):
            spans.append((m.end(), end))
    hits = []
    for start, stop in spans:
        for v in _BARE_VAR.finditer(_blank_substitutions(words[start:stop])):
            s, e = start + v.start(), start + v.end()
            # A blanked quote or escape reads as a space: `'pre'$list` and `pre\ $list` are
            # one glued word.
            j = s - 1
            while j and cmd[j - 1] == "\\":
                j -= 1
            escapes = s - 1 - j
            glued = (not cmd[s - 1].isspace() or escapes % 2
                     or (e < len(cmd) and cmd[e] not in " \t\n;&|)<>"))
            if not glued and not is_array(v["a"] or v["b"], s):
                hits.append((s, e, v["a"] or v["b"]))
    hits = sorted(set(hits))
    fixed = cmd
    for s, e, name in reversed(hits):
        fixed = f"{fixed[:s]}${{={name}}}{fixed[e:]}"
    return fixed, [cmd[s:e] for s, e, _ in hits]


def split_reason(expansions: list[str]) -> str:
    word = expansions[0]
    name = word.strip("${}")
    return (
        f"zsh does not word-split an unquoted parameter, so `{word}` in a `for ... in` list "
        f"or after `set --` stays ONE word: the loop runs once with the whole string and the "
        f"per-item arguments come out wrong. Split it explicitly: `${{={name}}}`, "
        f"use an array (`{name}=(a b)`), or run the loop inside `bash -c '...'`."
    )


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except Exception:
        return 0
    if payload.get("tool_name") != "Bash":
        return 0
    tool_input = payload.get("tool_input") or {}
    cmd = tool_input.get("command")
    if not isinstance(cmd, str):
        return 0

    if tool_shell_is_zsh():
        fixed, fragments = brace_modifiers(cmd)
        fixed, words = escape_equals(fixed)
        fixed, expansions = split_words(fixed)
        reasons = (([modifier_reason(fragments)] if fragments else [])
                   + ([equals_reason(words)] if words else [])
                   + ([split_reason(expansions)] if expansions else []))
        if reasons:
            reason = "\n\n".join(reasons)
            if words and re.search(r"[<>]\\=|\\=[^\s;|&()`<>]*[<>]", fixed):
                # zsh stops at the `=` word before it opens the file; the escaped command would write it
                reason += "\n\nA `<` or `>` touching that word still redirects. Quote the whole text: `'==>'`, `'foo>=1.0'`."
            elif len(fixed) <= 2000 and all(w[0] == "=" for w in words):
                reason += f"\n\nCorrected command:\n{fixed}"
            json.dump(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PreToolUse",
                        "permissionDecision": "deny",
                        "permissionDecisionReason": reason,
                    }
                },
                sys.stdout,
            )
            return 0

    if not needs_guard(cmd):
        return 0

    updated = dict(tool_input)
    updated["command"] = f"{GUARD}\n{cmd}"
    json.dump(
        {
            "hookSpecificOutput": {
                "hookEventName": "PreToolUse",
                "updatedInput": updated,
            }
        },
        sys.stdout,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
