#!/usr/bin/env python3
"""PreToolUse(Bash) hook: deny expanding a process environment into argv.

An agent session on a production host copied a service's /proc/<pid>/environ to
a file and ran `sudo xargs -0 -a FILE env -i ... sudo -u <user> --preserve-env
...`. xargs turned every KEY=value into an argument of the inner sudo, and sudo
logs its whole command line to journald, so every production secret landed in
the system journal. The fix was a journal purge and a full secret rotation.

Denied, anywhere in the command, after unwrapping `ssh host '...'` (single or
double quotes), `bash -c '...'` and heredocs fed to ssh or a shell, directly or
through a pipe (`cat <<'EOF' | ssh host bash`):
  * `xargs [opts] [sudo [opts]] env ...`: whatever xargs reads (a NUL-separated
    environ dump, a `.env` file, stdin), it becomes env's argv. This catches the
    second half of that shape when the dump was written by an earlier
    call. `find -print0 | xargs -0 rm` and `xargs -0 grep env` are not this;
  * `sudo` or `env` given a `$(...)` / backtick argument that reads an environ
    file or a `.env` file;
  * a `/proc/<pid|$VAR|$(...)|self>/environ` read together with an argv sink:
    `xargs`, `env -i` / `env -` / `--ignore-environment`, `--preserve-env` /
    `sudo -E`, a `$(...)` / backtick substitution of the environ file, or any
    `$(...)` / backtick argument to `sudo` or `env`.

Allowed: `systemd-run -p EnvironmentFile=...`, `systemctl show -p
EnvironmentFiles`, reading key NAMES (`... environ | tr '\\0' '\\n' | cut -d= -f1`),
`find -print0 | xargs -0 rm`, and text commands whose arguments are data, not
code (grep/rg/journalctl/echo/git/gh ...), so a `grep -c` over the journal for the
leak shape, or a commit message describing it, is not denied.

The environ-plus-sink test runs over the whole command, so an unrelated `xargs`
in a later segment of a names-only environ read is denied too; that errs toward
denying, and the `&&`-split leak shape needs the whole-command view.

Known gaps: a leak split across two calls where the second names neither environ,
an env file nor `xargs ... env` (e.g. `sudo env -i $(cat /tmp/snap) ...`), a
substitution nested inside a data command's argument, a heredoc inside a `( )` or
`{ }` group that is piped as a whole, and a `$(...)` that reads an env file from
a `< <(...)` outside it. A crash falls back to
scanning the raw command without unwrapping, which can only deny more.
"""
import json
import re
import shlex
import sys

# Mutually exclusive alternatives (here and in ALWAYS's xargs options), so a
# long word with no match cannot backtrack exponentially.
ENVIRON = re.compile(r"/proc/(?:\$\([^)]*\)|\$\{[^}]*\}|\$(?![({])|[^\s/$])+/environ\b")
_BODY = r"(?:[^()`]|\([^()]*\))*"
# `<(...)` passes a /dev/fd path, not the contents, so it counts only inside a $(...).
_SUBST = r"(?:\$\(|`)" + _BODY + r"(?:<\([^()`]*)?"
ARGV_SINK = re.compile(
    r"\bxargs\b"
    r"|\benv\s+(?:-\S+\s+)*?(?:-i|--ignore-environment|-)(?:\s|$)"
    r"|--preserve-env\b"
    r"|\bsudo\b[^\n|;&]*\s-[A-Za-z]*E\b"
    r"|" + _SUBST + r"/environ\b"
    # `mapfile -t E < <(... environ); sudo env "${E[@]}"`: read into a variable first
    r"|<\(" + _BODY + r"/environ\b[\s\S]*\b(?:sudo|env)\b[^\n|;&]*[\s=]\"?\$[\w{]"
    r"|\b(?:sudo|env)\b[^\n|;&]*[\s=]\"?(?:\$\(|`)"
)
# Leak shapes that need no environ read in the same command.
ALWAYS = re.compile(
    # xargs running env: options (value-taking ones with their value), then an
    # optional sudo or doas with its options, then env as the command xargs execs.
    r"\bxargs(?:\s+(?:-[^\W_adEILnPs]*[adEILnPs]\s*\S+|--[\w-]+=\S+|--(?:arg-file|delimiter|max-args|max-lines|max-procs|max-chars|process-slot-var)\s+\S+|--[\w-]+|-[^\W_adEILnPs]+))*(?:\s+--)?"
    # sudo's options: a cluster ending in one that takes a value (`-Hu app`), a long
    # option (with its value), or a cluster without one; then wrappers that exec their argument.
    r"\s+(?:(?:\S*/)?(?:sudo|doas)(?:\s+(?:-[^\W_ugCDhprtUT]*[ugCDhprtUT]\s*\S+|--(?:user|group|chdir|close-from|host|prompt|role|type|other-user|command-timeout)(?:=|\s+)\S+"
    r"|--(?!(?:user|group|chdir|close-from|host|prompt|role|type|other-user|command-timeout)\b)[\w-]+(?:=\S+)?"
    r"|-[^\W_ugCDhprtUT]+))*(?:\s+--)?\s+)?"
    r"(?:(?:\S*/)?(?:timeout(?:\s+(?:-[sk]|--(?:signal|kill-after))\s+\S+|\s+-(?![sk]\s|-(?:signal|kill-after)\s)\S+)*\s+\S+"
    r"|nice(?:\s+-n)?(?:\s+-?\d+)?|ionice(?:\s+(?:-[cnpP]|--(?:class|classdata|pid|pgid|uid))\s*\S+|\s+(?:-t|--ignore))*"
    r"|stdbuf(?:\s+-\S+)*|command|nohup)\s+)*"
    r"(?:\S*/)?env(?:\s|$)"
    # sudo / env handed a substitution that reads an env dump or env file, as a word
    # of its own or a value (`KEY=$(...)`, `-p Environment="$(...)"`, `--preserve-env=$(...)`).
    r"|\b(?:sudo|env)\b[^\n|;&]*[\s=]\"?" + _SUBST + r"(?:/environ\b|\.env\b)"
)

SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
# Commands whose arguments are text, not code to run.
DATA = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "echo", "printf", "git", "gh",
        "journalctl", "jq"}
PREFIX = {"{", "}", "!", "then", "do", "else", "elif", "if", "while", "until",
          "time", "nohup", "command", "builtin", "exec", "nice", "stdbuf"}
SUDO_OPTS_WITH_VALUE = {"-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T"}
SSH_OPTS_WITH_VALUE = set("BbcDEeFIiJLlmOoPpQRSWw")
SHELL_OPTS_WITH_VALUE = {"-o", "+o", "-O", "+O", "--rcfile", "--init-file"}
GIT_SHELL_ALIAS = re.compile(r"=['\"]?!")   # git -c alias.x='!cmd' runs cmd in a shell
SPAN = re.compile(r"[$<>]\((?:[^()]|\([^()]*\))*\)|`[^`]*`")
QUOTES = re.compile(r"[\"'\\]")
ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
HEREDOC = re.compile(r"(?<!<)<<(?!<)(-?)[ \t]*(?:'([^']+)'|\"([^\"]+)\"|\\?([A-Za-z_][\w.-]*))")

REASON = (
    "This command expands a process environment (/proc/<pid>/environ, a NUL-separated env "
    "dump or a .env file) into a command line (xargs / env -i / --preserve-env / $(...)). "
    "sudo logs every argument to the system journal, so every secret in that environment "
    "lands there in plaintext. Let the service manager load the env from FILE PATHS instead, "
    "so only paths reach argv: `sudo systemd-run --quiet --uid=<user> --pipe --wait --collect "
    "-p WorkingDirectory=<dir> -p EnvironmentFile=<dir>/.env <dir>/.venv/bin/python -m <module>`. "
    "Feed a script on stdin with `python -` and `< script.py`. Never write env snapshots to "
    "/tmp. Reading key NAMES only (`... environ | tr '\\0' '\\n' | cut -d= -f1`) is allowed."
)


def segments(s):
    """[(segment text, [(heredoc body, delimiter quoted?)], piped into the next?)],
    split on unquoted ; & | ( ) and newlines. $(...), <(...) and backticks stay
    inside their segment, with the heredoc bodies in them; comments are dropped;
    other heredoc bodies are attached to the segment that opened them."""
    segs, buf, pending = [], [], []
    i, n, q, depth, tick = 0, len(s), None, 0, False

    def close(pipe=False):
        text = "".join(buf)
        # a blank piece (`|&`, a newline after `|`, `| (`) carries the pipe on
        segs.append([text, [], pipe or (not text.strip() and bool(segs) and segs[-1][2])])
        buf.clear()

    def read_bodies(i):
        """Consume the heredoc bodies due at this newline: those opened at this
        nesting level or deeper. Returns the index after them."""
        level = depth + tick
        for doc in [d for d in pending if d[4] >= level]:
            pending.remove(doc)
            strip_tabs, delim, owner, quoted, _ = doc
            start, body = i, []
            while i < n:
                end = s.find("\n", i)
                line = s[i:] if end < 0 else s[i:end]
                text = line.lstrip("\t") if strip_tabs else line
                if level and text.startswith((delim + ")", delim + "`")):
                    i += len(line) - len(text) + len(delim)   # `EOF)` ends both
                    break
                i = n if end < 0 else end + 1
                if text == delim:
                    break
                body.append(line)
            if level:
                buf.append(s[start:i])
            else:
                segs[owner][1].append(("\n".join(body), quoted))
        return i

    while i < n:
        c = s[i]
        if q:
            buf.append(c)
            if c == "\\" and q == '"' and i + 1 < n:
                buf.append(s[i + 1])
                i += 2
                continue
            if c == q:
                q = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            if s[i + 1] != "\n":
                buf += [c, s[i + 1]]
            i += 2
            continue
        if c in ("'", '"'):
            q = c
        elif c == "`":
            tick = not tick
        elif c in "$<>" and s.startswith("(", i + 1):
            depth += 1
            buf += [c, "("]
            i += 2
            continue
        elif c == ")" and depth:
            depth -= 1
        elif c == "#" and not depth and not tick and (not buf or buf[-1] in " \t\n"):
            while i < n and s[i] != "\n":
                i += 1
            continue
        elif s.startswith("<<<", i):        # here-string: no heredoc body follows
            buf.append("<<<")
            i += 3
            continue
        elif c == "<" and s.startswith("<<", i):
            m = HEREDOC.match(s, i)
            if m:
                quoted = m.group(4) is None or "\\" in m.group(0)
                pending.append((m.group(1) == "-", m.group(2) or m.group(3) or m.group(4), len(segs), quoted, depth + tick))
                buf.append(m.group(0))
                i = m.end()
                continue
        elif c == "\n" and pending and (depth or tick):
            buf.append(c)
            i = read_bodies(i + 1)
            continue
        elif not depth and not tick and c in ";&|()\n":
            close(c == "|" and "|" not in (s[i - 1:i], s[i + 1:i + 2]))
            i = read_bodies(i + 1) if c == "\n" else i + 1
            continue
        buf.append(c)
        i += 1
    close()
    return segs


def words(seg):
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return seg.split()


def strip_prefix(toks):
    """Drop wrappers before the command word. Returns (tokens, under_sudo)."""
    sudo = False
    while toks:
        t = toks[0]
        if t in PREFIX or ASSIGN.match(t):
            toks = toks[1:]
        elif t == "sudo":
            sudo, toks = True, toks[1:]
            while toks and toks[0].startswith("-") and toks[0] != "--":
                toks = toks[2:] if toks[0] in SUDO_OPTS_WITH_VALUE else toks[1:]
            if toks[:1] == ["--"]:
                toks = toks[1:]
        elif t == "env":
            toks = toks[1:]
            while toks and (toks[0].startswith("-") or ASSIGN.match(toks[0])):
                toks = toks[2:] if toks[0] in ("-u", "--unset", "-C", "--chdir") else toks[1:]
        elif t == "timeout":
            toks = toks[1:]
            while toks and toks[0].startswith("-"):
                toks = toks[1:]
            toks = toks[1:]               # the duration
        else:
            break
    return toks, sudo


def shell_payload(toks):
    """The -c string of `bash -c '...'` / `bash -lc '...'`, else None. Like bash,
    it is the first word after all the options (`bash -c -e '...'`)."""
    k, c = 1, False
    while k < len(toks):
        t = toks[k]
        if t == "--":
            k += 1
            break
        if not t.startswith(("-", "+")):
            break
        c = c or bool(re.fullmatch(r"-[A-Za-z]*c[A-Za-z]*", t))
        k += 2 if t in SHELL_OPTS_WITH_VALUE else 1
    return (toks[k] if k < len(toks) else "") if c else None


def unescape(payload):
    """`ssh host "... \\$(x) ..."` reaches the remote shell as `$(x)`; shlex keeps
    the backslash inside double quotes, so drop it before scanning."""
    return payload.replace("\\$", "$").replace("\\`", "`")


def ssh_payload(toks):
    k = 1
    while k < len(toks) and toks[k].startswith("-"):
        opt = toks[k]
        k += 2 if len(opt) == 2 and opt[1] in SSH_OPTS_WITH_VALUE else 1
    return " ".join(toks[k + 1:])        # everything after the host


def strip_quoted_heredocs(text):
    """Drop the bodies of quoted heredocs (<<'EOF', <<"EOF", <<\\EOF): their text is
    inert, e.g. a PR body in `--body "$(cat <<'EOF' ... EOF)"` with code spans."""
    out, i = [], 0
    for m in HEREDOC.finditer(text):
        if m.start() < i or m.group(4) is not None and "\\" not in m.group(0):
            continue
        delim = m.group(2) or m.group(3) or m.group(4)
        nl = text.find("\n", m.end())
        if nl < 0:
            break
        end = re.search(r"^[ \t]*" + re.escape(delim) + r"[ \t]*$", text[nl + 1:], re.M)
        if not end:
            break
        out.append(text[i:nl + 1])
        i = nl + 1 + end.start()
    out.append(text[i:])
    return "".join(out)


def mask_single_quoted(text):
    """Blank out '...' outside double quotes: bash runs no substitution there."""
    out, q, escaped = list(text), None, False
    for i, c in enumerate(text):
        if escaped:
            escaped = False
        elif q == "'":
            if c == "'":
                q = None
            else:
                out[i] = " "
        elif c == "\\":
            escaped = True
        elif c == '"':
            q = None if q == '"' else '"'
        elif c == "'" and q is None:
            q = "'"
    return "".join(out)


def substitutions(text, depth, words=True):
    """active_text of each $(...) / <(...) / >(...) / backtick span in `text`. `words`: text is a
    command line (quote rules apply), not a heredoc body."""
    text = strip_quoted_heredocs(text)
    if words:
        text = mask_single_quoted(text)
    return [active_text(m.group(0)[1:-1] if m.group(0)[0] == "`" else m.group(0)[2:-1], depth + 1)
            for m in SPAN.finditer(text)]


def piped_to_shell(segs, k):
    """Whether a later stage of segment k's pipeline is ssh or a shell reading stdin."""
    while segs[k][2] and k + 1 < len(segs):
        k += 1
        rest = strip_prefix(words(segs[k][0]))[0]
        cmd = rest[0].rsplit("/", 1)[-1] if rest else ""
        if cmd == "ssh" or cmd in SHELLS and shell_payload(rest) is None:
            return True
    return False


def active_text(script, depth=0):
    """The parts of `script` that the shell (or a remote shell) will run, with
    ssh / bash -c / heredoc-to-shell payloads unwrapped and data commands
    (grep, echo, git, ...) dropped."""
    if depth > 6:
        return script
    out = []
    segs = segments(script)
    for k, (seg, bodies, _) in enumerate(segs):
        if bodies and piped_to_shell(segs, k):
            out += [active_text(b, depth + 1) for b, _ in bodies]
        toks = words(seg)
        rest, sudo = strip_prefix(toks)
        if not rest:
            out.append(seg)
            continue
        cmd = rest[0].rsplit("/", 1)[-1]
        if cmd == "ssh":
            out.append(active_text(unescape(ssh_payload(rest)), depth + 1))
            out += [active_text(b, depth + 1) for b, _ in bodies]
            out.append(" ".join(toks[: len(toks) - len(rest)]))
        elif cmd in SHELLS:
            payload = shell_payload(rest)
            if payload is not None:
                out.append(active_text(unescape(payload), depth + 1))
            elif not bodies:
                out.append(seg)           # a shell form we do not parse: scan it whole
            out += [active_text(b, depth + 1) for b, _ in bodies]
            out.append(" ".join(toks[: len(toks) - len(rest)]))
        elif cmd in DATA and not sudo and not GIT_SHELL_ALIAS.search(seg):
            out.append(" ".join(toks[: len(toks) - len(rest)] + rest[:1]))
            # Its text arguments are data, but a $(...) / backtick in them still runs.
            out += substitutions(seg, depth)
            out += [s for b, quoted in bodies if not quoted for s in substitutions(b, depth, False)]
        else:
            out.append(seg)
            # An unquoted heredoc's $(...) runs even when its reader is not a shell.
            out += [s for b, quoted in bodies if not quoted for s in substitutions(b, depth, False)]
    return "\n".join(out)


def leaks(text):
    # QUOTES: bash's quote removal makes `"env"` / `\\env` the same command as `env`.
    return bool(ALWAYS.search(text) or ALWAYS.search(QUOTES.sub("", text))
                or (ENVIRON.search(text) and ARGV_SINK.search(text)))


def judge(cmd):
    try:
        return leaks(active_text(cmd))
    except Exception:
        return leaks(cmd)                 # unparseable: scan raw, which only denies more


def main():
    try:
        payload = json.load(sys.stdin)
    except ValueError:
        return 0
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return 0
    cmd = (payload.get("tool_input") or {}).get("command") or ""
    if not any(w in cmd for w in ("environ", "xargs", ".env")):
        return 0
    if judge(cmd):
        json.dump({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                          "permissionDecision": "deny",
                                          "permissionDecisionReason": REASON}},
                  sys.stdout)
    return 0


if __name__ == "__main__":
    sys.exit(main())
