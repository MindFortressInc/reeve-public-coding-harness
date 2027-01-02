#!/usr/bin/env bash
# check-careful.sh — PreToolUse hook on Bash.
#
# Goal: stop nagging on routine cleanup, and when it DOES ask, ask in plain
# English a human can actually answer.
#
# For `rm -r`: every delete target is classified. If all targets are
# routine/regenerable (virtualenvs, build caches, test DBs, temp/log files)
# the command is ALLOWED SILENTLY. If any target isn't recognized, the prompt
# lists each item with a ✓ (routine) or ⚠ (please check) and a plain label —
# not a regex verdict. Other rare-but-catastrophic commands (true force-push,
# SQL DROP/TRUNCATE, kubectl delete, docker prune) get a plain-English warning.
#
# Deletes NEVER block a goal/loop. Because a /goal is an undetectable Stop hook
# (no env/stdin/file signal), the hook can't know whether a loop is driving it —
# so it never prompts on a delete in ANY context: recognized-safe deletes run
# silently; an unrecognized ⚠ delete is DEFERRED (not run) and appended as JSON
# to ~/.claude/cleanup-needed.log for a later cleanup sweep (/cleanup, /wrapup,
# /PRlaunch resolve it; babysit surfaces it). The only interactive prompt left
# is for rare non-delete catastrophes (force-push, SQL DROP, kubectl/docker).
#
# Loop-mode (~/.claude/hooks/loop-mode): only affects those non-delete commands
# now — when armed, they auto-proceed instead of prompting. See loop-mode-arm.sh
# and cleanup-sweep.py.
#   enable:  ~/.claude/hooks/loop-mode-arm.sh [minutes]   (or: touch the file)
#   disable: rm ~/.claude/hooks/loop-mode
# Adapted from garrytan/gstack careful/bin/check-careful.sh.
set -euo pipefail

INPUT=$(cat)

# Extract the "command" field from tool_input (jq, python3, then naive grep).
CMD=$(printf '%s' "$INPUT" | jq -r '.tool_input.command // ""' 2>/dev/null || true)
if [ -z "$CMD" ]; then
  CMD=$(printf '%s' "$INPUT" | python3 -c 'import sys,json; print(json.loads(sys.stdin.read()).get("tool_input",{}).get("command",""))' 2>/dev/null || true)
fi
if [ -z "$CMD" ]; then
  CMD=$(printf '%s' "$INPUT" | grep -o '"command"[[:space:]]*:[[:space:]]*"[^"]*"' | head -1 | sed 's/.*:[[:space:]]*"//;s/"$//' || true)
fi
if [ -z "$CMD" ]; then
  echo '{}'
  exit 0
fi

CMD_LOWER=$(printf '%s' "$CMD" | tr '[:upper:]' '[:lower:]')
WARN=""
WARN_IS_RM=false   # whether WARN came from the rm parser (deferrable cleanup)

# --- rm -r handling: delegate to the parser (quote/comment/newline aware) -
# careful-rm.py prints a plain itemized WARN when an rm -r targets anything not
# routine/regenerable, and nothing when every target is safe (or no gated rm).
# A bash word-loop can't be trusted here — it mis-reads comments, newlines, and
# `rm` mentioned inside quoted arguments. The pre-filter only skips python when
# no word `rm` appears at all, so /bin/rm, (rm and `rm` still reach the parser.
RM_HELPER="$HOME/.claude/hooks/careful-rm.py"
if printf '%s' "$CMD" | grep -qE '(^|[^[:alnum:]_.-])rm([^[:alnum:]_.-]|$)' 2>/dev/null; then
  if [ -f "$RM_HELPER" ]; then
    if ! WARN=$(printf '%s' "$CMD" | python3 "$RM_HELPER" 2>/dev/null); then
      # parser errored -> conservative gate only if a recursive rm is present
      WARN=""
      printf '%s' "$CMD" | grep -qE 'rm\s+(-[a-zA-Z]*[rR]|--recursive)' 2>/dev/null \
        && WARN="This command includes a recursive delete (rm -r) I couldn't fully analyze — review the paths before approving."
    fi
  elif printf '%s' "$CMD" | grep -qE 'rm\s+(-[a-zA-Z]*[rR]|--recursive)' 2>/dev/null; then
    WARN="This command includes a recursive delete (rm -r). Review the paths before approving."
  fi
  [ -n "$WARN" ] && WARN_IS_RM=true
fi

# --- Other rare-but-catastrophic commands (plain-English) ----------------
# True force-push only. The command is tokenized with shlex (review rounds kept
# finding shapes a regex missed: `A\&B`, `--force>log`, `'--mirror'`), split into parts at unquoted, unescaped `;`, `&`, `|` and
# newlines, and each part's `git [global options] push` arguments are checked
# (a `$(...)` or backtick substitution stays in its part, separators and all).
# Global-option values sit before `push`, so `git -C /x/-f push` is not -f. A
# quoted token holding whitespace (`bash -c '...'`) is checked as a command
# too. Three spellings ask:
# - Flag form: --force, or -f alone or in a short cluster (`-uf`, `-fu`,
#   `-foX=1`). `-o` takes the rest of its cluster, or else the next argument,
#   as its value (as does `--push-option`), so neither `-ofoo` nor `-o +ci` is
#   a force. A lease does NOT exempt it. git's docs say -f "disables
#   all these checks", lease included, and on git 2.54 with a local bare remote
#   and a stale tracking ref `--force-with-lease --force origin main` printed
#   "(forced update)" over a teammate's commit while `--force-with-lease origin
#   main` was rejected "(stale info)". The old command-wide lease exemption
#   also let `echo --force-with-lease; git push --force` through.
# - Refspec form: a leading `+` on a refspec (`+main`, `+a:b`,
#   `"+main"`, `+@:main`, `+équipe`), anchored on whitespace, with any
#   non-space character after `+`. The lease
#   does not guard it either: measured the same way, `--force-with-lease origin
#   +main` printed "(forced update)". An escaped or ANSI-C-quoted `+` (`\+main`,
#   `$'+main'`) reaches git as `+main` too.
# - --mirror (always asks). git's docs say it force-updates
#   every remote ref that differs and DELETES every remote ref with no local
#   counterpart, so one stale clone can wipe teammates' branches. git takes any
#   unambiguous prefix of a long option, and `--m` is one: on git 2.54
#   `git push -n --m origin` printed "(forced update)". `--forc` and shorter are
#   ambiguous (--force-with-lease, --force-if-includes) and git rejects them.
# --force-with-lease alone and --force-if-includes stay unprompted: alone the
# latter forces nothing (measured on git 2.54: a diverged push was rejected
# "non-fast-forward"), and beside a lease it only adds a check.
# Backslash-newline continuations are folded first, as bash folds them before
# running, so `git push origin \<newline> +main` stays one part. Bash quoting
# shlex lacks is spelled out first: `$'...'` is decoded (`git $'push'` and
# `git pu$'\x73'h` are pushes), and `$"x"` is "x". A redirection and its operand
# are not arguments (`git 2>/dev/null push --force` is a push), and a push-option
# value is data git sends (`-o 'note: git push --force'`), unless it holds a
# `$(...)`, which bash may run. A subcommand the text does not name (`git $SUB`,
# `git {push,-f}`, an inline `-c alias.*`) asks as unanalyzed.
PUSH_RC=0
# The parser is a -c string, not a heredoc: a heredoc needs a writable TMPDIR on
# bash 3.2, and a failed redirect would skip the check silently. The `push`
# precheck drops quotes, backslashes, `$` and newlines first, so `pu""sh` is
# parsed, and so is any `$'...'`, whose escapes can spell `push`.
[[ "${CMD//[\"\'\\\$$'\n']/}" != *push* && "$CMD" != *"\$'"* ]] || python3 -c '
import re, shlex, sys

VALUE_OPTS = {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--config-env", "--attr-source"}
FORCE = re.compile(r"--force$|--m(i(r(r(o(r)?)?)?)?)?$|-[a-np-zA-Z46]*f|\+.")
PUSH_OPT = re.compile(r"-[a-np-zA-Z46]*o|--pu(s(h(-(o(p(t(i(o(n)?)?)?)?)?)?)?)?)?(=|$)")  # value: attached, else the next argument
REDIRECT = re.compile(r"[<>&|]*[<>][<>&|]*$")  # `>`, `>&`, `&>>`, `<<<`: the next token is its operand
FD = re.compile(r"(\d+|\{\w+\})(?=[<>])")  # the fd of `2>x` or `{fd}>x`, which shlex would split off as a word
ALIAS = re.compile(r"(--config-env=)?alias\.", re.I)
OPAQUE = re.compile(r"(p(u(sh?)?)?)?[${]")  # `$SUB`, `$(...)`, `{push,-f}`: may spell push (`stash$x` cannot)
UNREAD = []  # subcommands that may be a push but that the text does not name
ANSI_C = re.compile(r"\$\x27((?:[^\x27\\]|\\.)*)\x27")
C_ESC = re.compile(r"\\(?:x([0-9a-fA-F]{1,2})|u([0-9a-fA-F]{1,4})|U([0-9a-fA-F]{1,8})|([0-7]{1,3})|c(.)|(.))")
C_CHR = dict(zip("abeEfnrtv\\\x27\"?", "\a\b\x1b\x1b\f\n\r\t\v\\\x27\"?"))
HIDE = {ord(c): 0xE000 + ord(c) for c in ";&|<>"}
SHOW = {v: k for k, v in HIDE.items()}

def unescape(m):
    """One backslash escape inside ANSI-C quoting, decoded as bash does."""
    h = m.group(1) or m.group(2) or m.group(3)
    if h:
        return chr(int(h, 16))  # past U+10FFFF this raises, so the push asks as unanalyzed
    if m.group(4):
        return chr(int(m.group(4), 8) & 0xFF)
    if m.group(5):
        return chr(ord(m.group(5)) & 0x1F)
    return C_CHR.get(m.group(6), "\\" + m.group(6))

def hide_quoted(cmd, first):
    """Mask ; & | < > inside quotes or after a backslash: shlex drops quoting, so it would split on
    them, or read a quoted > as a redirect. Decode ANSI-C quoting, read $"x" as "x", drop fd numbers.
    Drop an unclosed quote and read its tail as unquoted. If first, stop at an unquoted `;`."""
    out, q, i, opened = [], None, 0, (0, 0)
    while i < len(cmd) and not (first and q is None and cmd[i] == ";"):
        c, nxt = cmd[i], cmd[i + 1:i + 2]
        ansi = q is None and ANSI_C.match(cmd, i)
        if ansi:  # decoded, as one single-quoted word
            out.append("\x27" + C_ESC.sub(unescape, ansi.group(1)).translate(HIDE).replace("\x27", "\x27\\\x27\x27") + "\x27")
            i = ansi.end()
            continue
        fd = q is None and (not out or out[-1] in " \t;&|()") and FD.match(cmd, i)
        if fd or q is None and c == "$" and nxt == "\"":
            i = fd.end() if fd else i + 1
            continue
        if c == "\\" and q != "\x27":
            out.append(nxt.translate(HIDE) if nxt and ord(nxt) in HIDE else nxt and c + nxt)
            i += 2
            continue
        if c in "\x27\"" and q in (None, c):
            q, opened = (None, opened) if q else (c, (len(out), i + 1))
        out.append(c.translate(HIDE) if q else c)
        i += 1
    if q:
        return "".join(out[:opened[0]]) + hide_quoted(cmd[opened[1]:], first)
    return "".join(out)

def words(cmd, first):
    cmd = hide_quoted(re.sub("`([^`]*)`", r"$(\1)", cmd.replace("\n", ";")).replace("`", " "), first)
    lx = shlex.shlex(cmd, posix=True, punctuation_chars=True)
    lx.whitespace_split, lx.commenters = True, ""
    return list(lx)  # still masked: only the separator, redirect and recursion checks see the difference

def push_forces(part):
    """Whether this part force-pushes, through its git push arguments or a command string in it."""
    argv, cmds, it = [], [], iter(part)
    for t in it:  # bash drops a redirection and its operand from the arguments
        if REDIRECT.match(t):
            cmds.append(next(it, ""))  # but `bash <<<"..."` runs that operand
        else:
            argv.append(t)
    data = set()  # positions of push-option values: git sends them as data
    for i, t in enumerate(argv):
        if re.search(r"(^|[/=])git$", t):  # CMD=git: `CMD="git push ..."; $CMD` runs the string
            j = i + 1
            while j < len(argv) and argv[j].startswith("-"):
                j += 2 if argv[j] in VALUE_OPTS else 1
            sub = "".join(argv[j:j + 1])
            if sub != "push" and any(map(ALIAS.match, argv[i + 1:j])):
                UNREAD.append(sub)
            elif OPAQUE.match(sub) or sub == "(" and argv[j - 1].endswith("$"):  # `-C $(pwd)` is split at "("
                if "push" in argv[j:]:
                    j = argv.index("push", j)
                elif sub != "(":
                    UNREAD.append(sub)
            args, nested = enumerate(argv[j + 1:] if argv[j:j + 1] == ["push"] else [], j + 1), 0
            for k, a in args:
                m = PUSH_OPT.match(a)
                nested += (a == "(") - (a == ")")
                if FORCE.match(a) and not (nested and a[0] == "+"):  # v$(date +%Y) is no +ref
                    return True
                if m:
                    data.add(k if m.end() < len(a) or a.endswith("=") else next(args, (None,))[0])
    cmds += [t for k, t in enumerate(argv) if k not in data or "$(" in t]  # bash runs "$(...)" in a value
    return any(re.search(r"[ \t\r\n]", t) and forces(t.translate(SHOW)) for t in cmds)  # shlex whitespace only

def forces(cmd, first=False):
    # An apostrophe in a heredoc or comment pairs with a quote in a later command and hides what is
    # between, so each line that names git is also read on its own.
    if not first and any(forces(cmd[m.end():], True) for m in re.finditer(r"[;\n](?=[^;\n]*git)", cmd)):
        return True
    part, depth = [], 0  # depth: open $( ... ), whose separators stay in the outer part
    for t in words(cmd, first):
        if not t or set(t) - set(";&|()"):
            part.append(t)
            continue
        for c in t:
            if depth or c == "(" and part and part[-1].endswith("$"):
                depth += (c == "(") - (c == ")")
            if depth or c in "()":
                part.append(c)
            elif push_forces(part):
                return True
            else:
                part = []
    return push_forces(part)

sys.exit(10 if forces(sys.argv[1].replace("\\\n", "")) else 1 if UNREAD else 0)
' "$CMD" 2>/dev/null || PUSH_RC=$?
if [ -z "$WARN" ] && [ "$PUSH_RC" = 10 ]; then
  WARN="This force-pushes and OVERWRITES the remote branch's history — anyone else's commits on that branch can be lost, and --mirror also deletes remote branches you don't have locally. (The safe version is --force-with-lease on its own: no -f or --force beside it, no --mirror, and no leading + on the branch name.)"
elif [ -z "$WARN" ] && [ "$PUSH_RC" != 0 ]; then
  WARN="This command includes a push I couldn't fully analyze — check it for --force, -f, --mirror or a leading + on a branch name before approving."
fi
# SQL DROP/TRUNCATE only when a SQL client is being invoked.
if [ -z "$WARN" ] && printf '%s' "$CMD_LOWER" | grep -qE '(psql|mysql|sqlite3)\b' 2>/dev/null \
  && printf '%s' "$CMD_LOWER" | grep -qE 'drop\s+(table|database)|truncate\s' 2>/dev/null; then
  WARN="This runs a SQL DROP/TRUNCATE — it permanently deletes a table (or all of its rows) from the database."
fi
if [ -z "$WARN" ] && printf '%s' "$CMD" | grep -qE 'kubectl\s+delete' 2>/dev/null; then
  WARN="This deletes Kubernetes resources — it could take down something that's running (possibly in production)."
fi
if [ -z "$WARN" ] && printf '%s' "$CMD" | grep -qE 'docker\s+(rm\s+-f|system\s+prune)' 2>/dev/null; then
  WARN="This force-removes Docker containers or prunes images/volumes — running containers or cached data can be lost."
fi

# --- Credential redaction --------------------------------------------------
# cleanup-needed.log stores the full verbatim command text of every deferred
# delete, so a command that happened to carry a token inline would otherwise
# park a live credential in plaintext on disk (we hit this: a GitHub PAT did
# exactly that). Scrub credential-shaped strings before anything is persisted.
# Covered: GitHub fine-grained PATs, classic GitHub tokens (ghp_/gho_/ghu_/
# ghs_/ghr_), sk- API keys, AWS access key IDs (AKIA, permanent) and AWS STS
# temporary access-key IDs (ASIA), Linear lin_api_ keys, Slack xox?- tokens, and
# Authorization headers (Bearer/Token/Basic, or a raw `Authorization: <key>`). The
# leading (^|[^A-Za-z0-9_]) guard keeps short prefixes like sk- from matching
# inside ordinary words (e.g. "task-...").
redact_secrets() {
  printf '%s' "$1" | sed -E \
    -e 's/github_pat_[A-Za-z0-9_]{20,}/***REDACTED***/g' \
    -e 's/(^|[^A-Za-z0-9_])gh[pousr]_[A-Za-z0-9]{20,}/\1***REDACTED***/g' \
    -e 's/(^|[^A-Za-z0-9_])sk-[A-Za-z0-9_-]{20,}/\1***REDACTED***/g' \
    -e 's/(^|[^A-Za-z0-9_])(AKIA|ASIA)[0-9A-Z]{16}/\1***REDACTED***/g' \
    -e 's/(^|[^A-Za-z0-9_])lin_api_[A-Za-z0-9]{20,}/\1***REDACTED***/g' \
    -e 's/(^|[^A-Za-z0-9_])xox[abposr]-[A-Za-z0-9-]{10,}/\1***REDACTED***/g' \
    -e 's/([Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]:?[[:space:]]*([Bb][Ee][Aa][Rr][Ee][Rr]|[Tt][Oo][Kk][Ee][Nn]|[Bb][Aa][Ss][Ii][Cc])[[:space:]]+)[^[:space:]"'"'"']+/\1***REDACTED***/g' \
    -e 's/([Aa][Uu][Tt][Hh][Oo][Rr][Ii][Zz][Aa][Tt][Ii][Oo][Nn]:[[:space:]]*)[^[:space:]"'"'"'*]{8,}/\1***REDACTED***/g'
}

# --- Output --------------------------------------------------------------
LOOPMODE_FILE="$HOME/.claude/hooks/loop-mode"
CLEANUP_LOG="$HOME/.claude/cleanup-needed.log"

# loop-mode active = file exists AND unexpired. Content: empty/non-numeric =>
# armed indefinitely (manual touch); numeric epoch => armed until it passes
# (expired => self-disarm so a leftover never poisons an interactive session).
loop_mode_active() {
  [ -f "$LOOPMODE_FILE" ] || return 1
  local content now
  content=$(tr -d '[:space:]' < "$LOOPMODE_FILE" 2>/dev/null || true)
  case "$content" in
    ''|*[!0-9]*) return 0 ;;
  esac
  now=$(date +%s 2>/dev/null || echo 0)
  [ "$now" -lt "$content" ] && return 0
  rm -f "$LOOPMODE_FILE" 2>/dev/null || true
  return 1
}

if [ -z "$WARN" ]; then
  echo '{}'
  exit 0
fi

# A DELETE NEVER BLOCKS a goal/loop. The hook can't tell whether a /goal or
# /loop is driving it (a /goal is an undetectable Stop hook), so the only
# guarantee is to never prompt on a delete in ANY context: an unrecognized rm is
# DEFERRED (not run) and queued for a cleanup sweep, and the run continues.
# Recognized-safe deletes already returned `{}` above and ran silently.
if [ "$WARN_IS_RM" = true ]; then
  NOW=$(date +%s 2>/dev/null || echo 0)
  CWD=$(printf '%s' "$INPUT" | jq -r '.cwd // ""' 2>/dev/null || true)
  # Never persist raw credentials: redact the command text, the itemized
  # warning derived from it, and the cwd (a scratch dir can be named after a
  # token) before any of it lands in the cleanup queue.
  SAFE_CMD=$(redact_secrets "$CMD" 2>/dev/null) || SAFE_CMD="[careful] redaction failed — command text withheld"
  SAFE_WARN=$(redact_secrets "$WARN" 2>/dev/null) || SAFE_WARN=""
  SAFE_CWD=$(redact_secrets "$CWD" 2>/dev/null) || SAFE_CWD="[careful] redaction failed — cwd withheld"
  # Flag path-bearing fields that redaction altered: cleanup-sweep.py's
  # extract_targets() resolves delete targets against cmd/cwd, so a redacted
  # value no longer describes a real filesystem path — the sweep must refuse
  # to auto-run it (see _redacted_path_field in cleanup-sweep.py).
  REDACTED_PATH_FIELD=false
  if [ "$SAFE_CMD" != "$CMD" ] || [ "$SAFE_CWD" != "$CWD" ]; then
    REDACTED_PATH_FIELD=true
  fi
  # Append THROUGH cleanup-sweep.py --append so this write and a concurrent
  # sweep's read-modify-write rewrite share one lock: a bare
  # `>> "$CLEANUP_LOG"` here is silently erased if a sweep in another session
  # rewrites the queue from a snapshot taken just before it. Falls back to the
  # bare append if the helper is missing/unusable — a queued-but-racy entry
  # beats a dropped one, and this hook must never fail a delete deferral.
  ENTRY=$(jq -nc --argjson ts "${NOW:-0}" --arg cwd "$SAFE_CWD" --arg cmd "$SAFE_CMD" --arg w "$SAFE_WARN" \
    --argjson redacted_path_field "$REDACTED_PATH_FIELD" \
    '{ts:$ts, cwd:$cwd, cmd:$cmd, reason:$w, _redacted_path_field:$redacted_path_field}' 2>/dev/null || true)
  if [ -n "$ENTRY" ]; then
    printf '%s\n' "$ENTRY" | python3 "$HOME/.claude/hooks/cleanup-sweep.py" --append 2>/dev/null \
      || printf '%s\n' "$ENTRY" >> "$CLEANUP_LOG" 2>/dev/null || true
  fi
  jq -n '{
    systemMessage: "[careful] Did not run an unrecognized delete — queued it for cleanup instead (run /cleanup to review/clear). This never blocks a goal or loop.",
    hookSpecificOutput: {hookEventName:"PreToolUse", permissionDecision:"deny", permissionDecisionReason:"[careful] Deferred this delete to ~/.claude/cleanup-needed.log — NOT executed (intentional; deletes never block a goal/loop). Safe to continue; do NOT retry. Review later with /cleanup."}
  }' 2>/dev/null && exit 0
  echo '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"[careful] deferred delete to cleanup queue; continue, do not retry"}}'
  exit 0
fi

# Non-delete flagged commands (force-push, SQL DROP, kubectl/docker): rare and
# catastrophic. Auto-proceed under loop-mode; otherwise ask. (This is the only
# remaining prompt; it does not fire on deletes.)
if loop_mode_active; then
  jq -n --arg cmd "$CMD" '{
    systemMessage: "[careful/loop-mode] Auto-proceeded a flagged non-delete command.",
    hookSpecificOutput: {hookEventName:"PreToolUse", permissionDecision:"allow", permissionDecisionReason:"[careful] loop-mode active — auto-proceeded (non-delete)"},
    additionalContext: ("loop-mode auto-approved a flagged command: " + $cmd + ".")
  }' 2>/dev/null && exit 0
  echo '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"allow"}}'
  exit 0
fi

jq -n --arg reason "[careful] $WARN" '{hookSpecificOutput:{hookEventName:"PreToolUse", permissionDecision:"ask", permissionDecisionReason:$reason}}' 2>/dev/null \
  || printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"[careful] destructive command — review before approving"}}\n'
