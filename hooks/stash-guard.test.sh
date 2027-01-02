#!/bin/bash
# Tests for stash-guard.py (git stash + hook bypass) -- run: bash hooks/stash-guard.test.sh
# Builds throwaway repos (a main checkout with one linked worktree, a solo repo
# with none, and a plain directory) and feeds the hook real PreToolUse payloads.
# Nothing here ever runs `git stash`; the hook is only asked to judge it.
# `VAR=val check ...` below scopes VAR to one call only in bash's default mode;
# sh / POSIX mode keeps it set afterwards, leaking a fake PATH into later checks.
[ -n "${BASH_VERSION:-}" ] || { echo "run with bash: bash $0" >&2; exit 2; }
set +o posix
HOOK="$(CDPATH= cd "$(dirname "$0")" && pwd)/stash-guard.py"  # CDPATH= : cd prints nothing
pass=0; fail=0
# Fixture paths go unquoted into the Bash payloads below, so the root must
# need no shell quoting: a TMPDIR with a space would split `-C $WT` in two.
T=$(cd "$(mktemp -d)" && pwd -P)
case "$T" in *[!A-Za-z0-9/._-]*) rmdir "$T"; T=$(cd "$(mktemp -d /tmp/stash-guard.XXXXXX)" && pwd -P) ;; esac
trap 'rm -rf "$T"' EXIT
case "$T" in *[!A-Za-z0-9/._-]*) echo "setup failed: fixture root $T needs shell quoting"; exit 1 ;; esac
unset GIT_DIR GIT_WORK_TREE GIT_COMMON_DIR GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_ALTERNATE_OBJECT_DIRECTORIES
# No developer git config reaches the fixtures or the hook's probes (a global
# commit.gpgSign or alias would change results); scoped HOME= / XDG_CONFIG_HOME=
# checks below still pick their own config dirs.
export HOME="$T/home" GIT_CONFIG_NOSYSTEM=1; mkdir -p "$HOME"
unset XDG_CONFIG_HOME GIT_CONFIG GIT_CONFIG_GLOBAL GIT_CONFIG_SYSTEM GIT_CONFIG_COUNT GIT_CONFIG_PARAMETERS
unset NOPE_UNSET_VAR F                    # the hook-bypass checks below expect these unset

g() { git -c user.email=t@t -c user.name=t -c init.defaultBranch=main "$@" >/dev/null 2>&1; }
MAIN="$T/main"; WT="$T/main.wt"; SOLO="$T/solo"; PLAIN="$T/plain"
mkdir -p "$MAIN" "$SOLO" "$PLAIN"
for r in "$MAIN" "$SOLO"; do
  g -C "$r" init && echo x > "$r/f" && g -C "$r" add f && g -C "$r" commit -m init \
    || { echo "setup failed: cannot create repo at $r"; exit 1; }
done
g -C "$MAIN" worktree add "$WT" -b wt-branch
[ -f "$WT/.git" ] || { echo "setup failed: no linked worktree at $WT"; exit 1; }

# $1 tool_name, $2 command, $3 cwd -> a Claude Code PreToolUse payload
j() { python3 -c 'import json,sys; print(json.dumps({"session_id":"s1","transcript_path":"/x.jsonl","cwd":sys.argv[3],"hook_event_name":"PreToolUse","tool_name":sys.argv[1],"tool_input":{"command":sys.argv[2],"description":"d"}}))' "$@"; }

# $1 name, $2 command, $3 cwd, $4 expect ALLOW|DENY, $5 optional substring the deny reason must contain
# A VAR=val prefix on a check call reaches the hook process's environment
check() {
  out=$(j Bash "$2" "$3" | python3 "$HOOK" 2>"$T/stderr"); rc=$?
  if [ $rc -ne 0 ]; then fail=$((fail+1)); echo "FAIL: $1 (exit $rc)"; sed 's/^/  /' "$T/stderr"; rm -f "$T/stderr"; return; fi
  rm -f "$T/stderr"
  case "$4" in
    ALLOW) [ -z "$out" ] && { pass=$((pass+1)); echo "ok   ALLOW  $1"; return; } ;;
    DENY) echo "$out" | python3 -c '
import json,sys
d=json.load(sys.stdin)["hookSpecificOutput"]
if d.get("hookEventName")!="PreToolUse" or d.get("permissionDecision")!="deny": sys.exit(1)
if sys.argv[1] not in d.get("permissionDecisionReason",""): sys.exit(1)
' "${5:-}" 2>/dev/null && { pass=$((pass+1)); echo "ok   DENY   $1"; return; } ;;
  esac
  fail=$((fail+1)); echo "FAIL: $1 (expected $4)"; echo "  got: ${out:-<empty>}"
}

# --- mutating stash inside a linked worktree: denied
check "bare git stash in linked wt"         "git stash"                       "$WT" DENY "linked worktree"
check "git stash pop in linked wt"          "git stash pop"                   "$WT" DENY "is a linked worktree"
check "git -C <wt> stash push -- f"         "git -C $WT stash push -- f"      "$PLAIN" DENY "linked worktree"
check "stash apply"                         "git stash apply stash@{1}"       "$WT" DENY
check "stash drop"                          "git stash drop"                  "$WT" DENY
check "stash save"                          "git stash save 'wip'"            "$WT" DENY
check "stash clear"                         "git stash clear"                 "$WT" DENY
check "stash -u (implicit push)"            "git stash -u"                    "$WT" DENY
check "stash -- path (implicit push)"       "git stash -- f"                  "$WT" DENY
check "stash branch"                        "git stash branch x"              "$WT" DENY
check "reason names safe alternatives"      "git stash"                       "$WT" DENY "git show <sha>:<path>"

# --- chains, wrappers, prefixes
check "after && in chain"                   "git status && git stash"         "$WT" DENY
check "after ; in chain"                    "git status; git stash pop"       "$WT" DENY
check "after || in chain"                   "false || git stash"              "$WT" DENY
check "after pipe"                          "true | git stash"                "$WT" DENY
check "on a later line"                     $'ls\ngit stash pop'              "$WT" DENY
check "list first does not launder pop"     "git stash list && git stash pop" "$WT" DENY
check "cd into wt, then stash"              "cd $WT && git stash"             "$PLAIN" DENY
check "cd relative, then stash"             "cd main.wt; git stash pop"       "$T" DENY
check "subshell cd + stash"                 "(cd $WT && git stash)"           "$PLAIN" DENY
check "env assignment prefix"               "FOO=1 git stash"                 "$WT" DENY
check "env(1) prefix with option"           "env -u X FOO=1 git stash pop"    "$WT" DENY
check "-c option before stash"              "GIT_PAGER=cat git -c core.x=y --no-pager stash" "$WT" DENY
check "absolute git binary"                 "/usr/bin/git stash pop"          "$WT" DENY
check "relative -C from parent"             "git -C main.wt stash"            "$T" DENY
check "-C via shell variable"               "W=$WT; git -C \"\$W\" stash pop" "$PLAIN" DENY
check "-C via exported variable"            "export W=$WT && git -C \${W} stash" "$PLAIN" DENY
check "bash -c wrapper"                     "bash -c 'git stash pop'"         "$WT" DENY
check "bash -lc combined flags"             "bash -lc 'git stash pop'"        "$WT" DENY
check "sh -ec combined flags"               "sh -ec 'git stash'"              "$WT" DENY
check "bash -o opt then -c"                 "bash -o pipefail -c 'git stash'" "$WT" DENY
check "command substitution"                "x=\$(git stash create); echo \$x" "$WT" DENY
check "absolute shell path -c"              "/bin/bash -c 'git stash pop'"    "$WT" DENY
check "absolute env(1) path"                "/usr/bin/env git stash"          "$WT" DENY
check "unquoted \$(...) as -C fails closed" "git -C \$(git rev-parse --show-toplevel) stash pop" "$PLAIN" DENY "could not resolve"
check "unquoted \$(...) as cd fails closed" "cd \$(git rev-parse --show-toplevel) && git stash" "$PLAIN" DENY "could not resolve"
check "untracked \$1 as -C fails closed"    "git -C \$1 stash"                "$PLAIN" DENY "could not resolve"
check "stash inside unquoted \$(...) arg"   "echo \$(git stash pop) done"     "$WT" DENY
check "\$(...) arg does not hide later cmd" "echo \$(date) && git stash"      "$WT" DENY
check "\$(...) with a ) in quotes"          "echo \$(echo ')') && git stash list" "$WT" ALLOW
check "backslash-newline continuation"      $'git \\\n  stash pop'            "$WT" DENY
check "cd - is untracked, fails closed"     "cd $SOLO && cd - && git stash"  "$WT" DENY "could not resolve"
check "unresolvable -C fails closed"       "git -C \"\$NOPE_UNSET_VAR\" stash" "$PLAIN" DENY "could not resolve"

check "nesting past the recursion bound"     "eval eval eval eval git stash pop" "$WT" DENY "nested too deeply"
check "scoped VAR= does not retarget -C \$VAR" "W=$WT; W=$SOLO git -C \"\$W\" stash pop" "$PLAIN" DENY "linked worktree"
check "subshell cd does not leak out"       "(cd $SOLO); git stash pop"       "$WT" DENY "linked worktree"
check "\$(...) cd does not leak out"        "echo \$(cd $SOLO) && git stash pop" "$WT" DENY "linked worktree"
check "subshell cd into wt stays inside"    "(cd $WT); git stash pop"         "$SOLO" ALLOW
check "env -C retargets git"                "env -C $WT git stash pop"        "$SOLO" DENY "linked worktree"
check "env --chdir= retargets git"          "env --chdir=$WT git stash"       "$SOLO" DENY "linked worktree"
check "failed cd leaves cwd unknown"        "cd $T/nope || true; git stash pop" "$WT" DENY "could not resolve"
check "\$(...) inside double quotes"        "echo \"\$(git stash pop)\""     "$WT" DENY
check "escaped \\\$( in double quotes is text" "echo \"\\\$(git stash pop)\"" "$WT" ALLOW
GIT_DIR="$MAIN/.git/worktrees/main.wt" GIT_WORK_TREE="$WT" \
check "inherited GIT_DIR names a linked wt" "git stash pop"                   "$PLAIN" DENY "linked worktree"
check "comment ) inside \$(...) does not close it" $'echo "$( # )\ngit stash pop\n)"' "$WT" DENY
check "\$# inside \$(...) is not a comment"   "echo \$(echo \$#) && git stash list" "$WT" ALLOW
check "nested env -C applies in order"       "env -C $MAIN env -C . git stash clear" "$SOLO" DENY "other worktree"
check "nested env -C relative to the last"   "env -C $T env -C main.wt git stash"  "$SOLO" DENY "linked worktree"
GIT_DIR="$SOLO/.git" \
check "env -u drops an inherited GIT_DIR"    "env -u GIT_DIR git stash clear"      "$WT" DENY "linked worktree"
GIT_DIR="$SOLO/.git" \
check "env --unset=GIT_DIR"                  "env --unset=GIT_DIR git stash"       "$WT" DENY "linked worktree"
GIT_DIR="$SOLO/.git" \
check "env -i drops an inherited GIT_DIR"    "env -i git stash clear"              "$WT" DENY "linked worktree"
GIT_DIR="$SOLO/.git" \
check "env -u GIT_DIR then reassigned"       "env -u GIT_DIR GIT_DIR=$SOLO/.git git stash" "$WT" ALLOW
check "scoped GIT_DIR reaches bash -c"       "GIT_DIR=$MAIN/.git bash -c 'git stash clear'" "$SOLO" DENY "other worktree"
check "unresolvable scoped GIT_DIR, bash -c" "GIT_DIR=\$NOPE_UNSET_VAR bash -c 'git stash'" "$SOLO" DENY "could not resolve"
check "eval cd carries to the next segment"  "eval 'cd $MAIN'; git stash clear"   "$SOLO" DENY "other worktree"
check "eval export carries on"               "eval 'export W=$WT'; git -C \"\$W\" stash" "$PLAIN" DENY "linked worktree"
check "eval in a subshell does not leak"     "(eval 'cd $WT'); git stash pop"     "$SOLO" ALLOW
check "A=b eval scopes A to the eval only"   "GIT_DIR=$SOLO/.git eval true; git stash pop" "$WT" DENY "linked worktree"
check "bash -c cd does not leak out"         "bash -c 'cd $SOLO'; git stash pop"  "$WT" DENY "linked worktree"
check "command -p wrapper option"            "command -p git stash pop"        "$WT" DENY "linked worktree"
check "time -p wrapper option"               "time -p git stash pop"           "$WT" DENY "linked worktree"
check "sudo -u USER wrapper option"          "sudo -u nobody git stash pop"    "$WT" DENY "linked worktree"
check "exec -a NAME wrapper option"          "exec -a x git stash"             "$WT" DENY "linked worktree"
check "sudo -D retargets git"                "sudo -D $WT git stash pop"       "$SOLO" DENY "linked worktree"
check "conditional cd may not have run"      "false && cd $SOLO; git stash pop" "$WT" DENY "could not resolve"
check "cd before || may have failed"         "cd $SOLO || git stash pop"       "$WT" DENY "could not resolve"
check "cd && stash keeps the cd target"      "cd $SOLO && git stash pop"       "$WT" ALLOW
check "2>&1 is not a list separator"         "cd $SOLO 2>&1 && git stash pop"  "$WT" ALLOW
check "backquote cd does not leak out"       "echo \`cd $SOLO\`; git stash pop" "$WT" DENY "linked worktree"
check "stash inside backquotes"              "echo \`git stash pop\`"          "$WT" DENY
check "stash in backquotes in double quotes" "echo \"\`git stash pop\`\""      "$WT" DENY
check "heredoc fed to bash is scanned"       $'bash <<\'EOF\'\ngit stash pop\nEOF' "$WT" DENY "linked worktree"
check "heredoc fed to sh -s is scanned"      $'sh -s <<EOF\ncd /\ngit -C '"$WT"$' stash\nEOF' "$PLAIN" DENY "linked worktree"
check "heredoc to bash -c stays data"        $'bash -c cat <<\'EOF\'\ngit stash pop\nEOF' "$WT" ALLOW
check "heredoc delimiter with a dash"        $'cat <<EOF-1\nx\nEOF-1\ngit stash pop' "$WT" DENY "linked worktree"
check "heredoc delimiter partly quoted"      $'cat <<"EO"F\nx\nEOF\ngit stash pop' "$WT" DENY "linked worktree"
check "eval of a tracked variable"           "CMD='git stash pop'; eval \"\$CMD\"" "$WT" DENY "linked worktree"
check "bash -c of a tracked variable"        "S='git stash pop'; bash -c \"\$S\"" "$WT" DENY "linked worktree"
check "quote-joined stash word"              "git sta\"\"sh pop"               "$WT" DENY "linked worktree"
check "partly quoted stash word"             "git sta\"sh\" pop"               "$WT" DENY "linked worktree"
check "quote-joined stash in bash -c body"   "bash -c 'git sta\"\"sh pop'"     "$WT" DENY "linked worktree"
check "piped cd runs in a subshell"          "cd $SOLO | cat; git stash clear" "$MAIN" DENY "other worktree"
check "backgrounded cd runs in a subshell"   "cd $SOLO & git stash clear"      "$MAIN" DENY "other worktree"
check "last pipeline cd is uncertain"        "true | cd $SOLO; git stash clear" "$MAIN" DENY "could not resolve"
check "cd before a pipeline keeps its target" "cd $SOLO && true | git stash pop" "$WT" ALLOW
check "\$(...) in an unquoted data heredoc"  $'cat <<EOF\n$(git stash clear)\nEOF' "$WT" DENY "linked worktree"
check "\$(...) in a quoted data heredoc"     $'cat <<\'EOF\'\n$(git stash clear)\nEOF' "$WT" ALLOW
check "shell heredoc uses its env -C"        $'env -C '"$MAIN"$' bash <<\'EOF\'\ngit stash clear\nEOF' "$SOLO" DENY "other worktree"
check "shell heredoc runs before a later cd" $'bash <<\'EOF\'; cd '"$SOLO"$'\ngit stash pop\nEOF' "$WT" DENY "linked worktree"
check "conditional export may not have run"  "false && export GIT_DIR=$SOLO/.git; git stash clear" "$MAIN" DENY "may not have run"
check "export in the same && list applies"   "true && export GIT_DIR=$SOLO/.git && git stash clear" "$MAIN" ALLOW
check "bash -c body assignment governs its cd" "DEST=$SOLO; bash -c 'DEST=$MAIN; cd \"\$DEST\"; git stash clear'" "$SOLO" DENY "other worktree"
check "eval body assignment governs its cd"  "DEST=$SOLO; eval 'DEST=$MAIN; cd \"\$DEST\"'; git stash clear" "$SOLO" DENY "could not resolve"
# --- redirections, $PWD, exports, unset, symlinks, here strings, branches,
#     expanded command words, wrappers and aliases
check "leading redirection before git"      "2>/dev/null git stash clear"     "$WT" DENY "linked worktree"
check "redirection between git and stash"   "git 2>/dev/null stash clear"     "$WT" DENY "linked worktree"
check "spaced leading redirection"          "> /dev/null git stash pop"       "$WT" DENY "linked worktree"
check "trailing redirection keeps list"     "git stash list 2>/dev/null"      "$WT" ALLOW
check "quoted > is not a redirection"       "bash -c '>/dev/null git stash pop'" "$WT" DENY "linked worktree"
check "cd updates \$PWD"                    "cd $MAIN && git -C \"\$PWD\" stash clear" "$SOLO" DENY "other worktree"
check "cd updates \$OLDPWD"                 "cd $SOLO && git -C \"\$OLDPWD\" stash clear" "$WT" DENY "linked worktree"
check "unexported assignment skips git"     "GIT_DIR=$SOLO/.git; git stash clear" "$WT" DENY "linked worktree"
check "unexported assignment skips bash -c" "GIT_DIR=$SOLO/.git; bash -c 'git stash clear'" "$WT" DENY "linked worktree"
check "assign then export reaches git"      "GIT_DIR=$SOLO/.git; export GIT_DIR; git stash clear" "$WT" ALLOW
check "export -n un-exports"                "export GIT_DIR=$SOLO/.git; export -n GIT_DIR; git stash clear" "$WT" DENY "linked worktree"
check "scoped assignment still reaches git" "GIT_DIR=$SOLO/.git git stash clear" "$WT" ALLOW
check "unset drops a tracked export"        "export GIT_DIR=$SOLO/.git; unset GIT_DIR; git stash clear" "$WT" DENY "linked worktree"
GIT_DIR="$SOLO/.git" \
check "unset drops an inherited GIT_DIR"    "unset GIT_DIR; git stash clear"  "$WT" DENY "linked worktree"
mkdir -p "$WT/sub"; ln -s "$WT/sub" "$PLAIN/link"
check "git -C follows a symlink before .."  "git -C link/.. stash pop"        "$PLAIN" DENY "linked worktree"
check "env -C follows a symlink before .."  "env -C link/.. git stash clear"  "$PLAIN" DENY "linked worktree"
check "cd stays logical across a symlink"   "cd link/.. && git stash pop"     "$PLAIN" ALLOW
check "cd -P follows the symlink"           "cd -P link/.. && git stash pop"  "$PLAIN" DENY "linked worktree"
g clone --bare "$MAIN" "$T/bare.git"; g -C "$T/bare.git" worktree add "$T/bare.wt" -b bare-wt
check "--work-tree reaches the probe"       "git --git-dir=$T/bare.git --work-tree=$T/bare.wt stash clear" "$PLAIN" DENY "other worktree"
check "relative --git-dir after a later -C" "git --git-dir=.git -C $MAIN stash clear" "$SOLO" DENY "other worktree"
check "here string fed to bash"             "bash <<< 'git stash clear'"      "$WT" DENY "linked worktree"
check "here string to cat stays data"       "cat <<< 'git stash clear'"       "$WT" ALLOW
check "here string is not a heredoc"        $'cat <<< text\ngit stash pop'   "$WT" DENY "linked worktree"
check "cd in a skipped if branch"           "if false; then cd $SOLO; fi; git stash clear" "$WT" DENY "could not resolve"
check "cd in then, stash in else"           "if false; then cd $SOLO; else git stash clear; fi" "$WT" DENY "linked worktree"
check "cd and stash in one branch"          "if true; then cd $SOLO && git stash pop; fi" "$WT" ALLOW
check "cd in a loop body may not run"       "while false; do cd $SOLO; done; git stash pop" "$WT" DENY "could not resolve"
check "command word from a variable"        "B=git; \"\$B\" stash pop"        "$WT" DENY "linked worktree"
check "subcommand from a variable"          "S=stash; git \"\$S\" pop"        "$WT" DENY "linked worktree"
check "read-only stash sub from a variable" "S=list; git stash \"\$S\""       "$WT" ALLOW
check "unknown subcommand word, shared"     "git \"\$NOPE_UNSET_VAR\" pop"    "$WT" DENY "could not be resolved"
check "unknown subcommand word, solo"       "git \"\$NOPE_UNSET_VAR\" pop"    "$SOLO" DENY "naming another repo"
check "unknown command word, shared"        "\"\$NOPE_UNSET_VAR\" stash pop"  "$WT" DENY "could not be resolved"
check "unknown command word, unrelated"     "\"\$NOPE_UNSET_VAR\" notes.md"   "$WT" ALLOW
check "timeout wrapper"                     "timeout 10 git stash pop"        "$WT" DENY "linked worktree"
check "timeout with options"                "timeout -k 5 --signal=TERM 10 git stash clear" "$WT" DENY "linked worktree"
check "timeout of a read-only stash"        "timeout 10 git stash list"       "$WT" ALLOW
check "nice wrapper"                        "nice -n 5 git stash"             "$WT" DENY "linked worktree"
check "xargs wrapper"                       "echo pop | xargs git stash"      "$WT" DENY "linked worktree"
check "-c shell alias runs a stash"         "git -c alias.shelf='!git stash pop' shelf" "$WT" DENY "linked worktree"
check "-c git alias runs a stash"           "git -c alias.sv='stash pop' sv"  "$WT" DENY "linked worktree"
check "chained aliases reach a stash"       "git -c alias.a=b -c 'alias.b=stash pop' a" "$WT" DENY "linked worktree"
check "shell alias calls a -c alias"        "git -c 'alias.b=stash pop' -c 'alias.a=!git b' a" "$WT" DENY "linked worktree"
check "alias to a read-only stash"          "git -c alias.sl='stash list' sl" "$WT" ALLOW
check "alias to status"                     "git -c alias.st=status st"       "$WT" ALLOW
g -C "$MAIN" config alias.shelf2 'stash pop'
check "configured alias runs a stash"       "git shelf2"                      "$WT" DENY "linked worktree"
check "configured alias, other repo"        "git shelf2"                      "$SOLO" ALLOW
check "--config-env alias runs a stash"     "A='stash clear' git --config-env=alias.s=A s" "$WT" DENY "linked worktree"
check "--config-env alias, exported var"    "export A='stash pop'; git --config-env alias.s=A s" "$WT" DENY "linked worktree"
check "--config-env alias, read-only"       "A='stash list' git --config-env=alias.s=A s" "$WT" ALLOW
check "--config-env alias, unset var"       "git --config-env=alias.s=NOPE_UNSET_VAR s" "$WT" ALLOW
check "--config-env alias, uncertain var"   "true && export A='stash pop'; git --config-env=alias.s=A s" "$WT" DENY "cannot be resolved"
mkdir -p "$MAIN/sub" "$SOLO/sub"
check "shell alias runs from the top level" "git -c 'alias.s=!git -C sub stash clear' s" "$MAIN/sub" DENY "other worktree"
check "shell alias top level, solo repo"    "git -c 'alias.s=!git -C sub stash clear' s" "$SOLO/sub" ALLOW
check "function body cd is not run"         "f() { cd $SOLO; }; git stash clear" "$WT" DENY
check "called function's cd is uncertain"   "f() { cd $WT; }; f; git stash clear" "$SOLO" DENY
check "function keyword form"               "function f { cd $SOLO; }; git stash clear" "$WT" DENY
check "function body on its own line"       $'f()\n{ cd '"$SOLO"$'; }\ngit stash clear' "$WT" DENY
check "stash inside a function body"        "f() { git stash pop; }"          "$WT" DENY "linked worktree"
check "loop's later pass sees its own cd"   "for i in 1 2; do git stash clear; cd $WT; done" "$SOLO" DENY "could not resolve"
check "while loop's later pass, too"         "while true; do git stash pop; cd $MAIN; done" "$SOLO" DENY "could not resolve"
check "loop-carried export reaches pass 2"   "for i in 1 2; do git stash pop; export GIT_DIR=$MAIN/.git; done" "$SOLO" DENY "may not have run"
check "loop-carried value chain settles"     "C=$SOLO; B=$SOLO; for i in 1 2 3; do cd \"\$C\"; git stash pop; C=\$B; B=$WT; done" "$SOLO" DENY "could not resolve"
check "loop that stays in one solo repo"     "for i in 1 2; do cd $SOLO; git stash pop; done" "$WT" ALLOW
check "loop without state changes, solo"     "for i in 1 2; do git stash pop; done" "$SOLO" ALLOW
check "command skips a shadowing function"   "git() { :; }; command git stash pop" "$WT" DENY "linked worktree"
check "exec launcher skips the function"     "git() { :; }; exec git stash pop" "$WT" DENY "linked worktree"
check "env launcher skips the function"      "git() { :; }; env git stash clear" "$WT" DENY "linked worktree"
check "time keeps function lookup"           "git() { :; }; time git stash clear" "$WT" ALLOW
check "env cd runs in a child"               "env cd $SOLO; git stash pop"     "$WT" DENY "linked worktree"
check "nohup export runs in a child"         "nohup export GIT_DIR=$SOLO/.git; git stash pop" "$WT" DENY "linked worktree"
check "env A=b sets no shell state"          "env PWD=$SOLO; git -C \"\$PWD\" stash pop" "$WT" DENY "linked worktree"
check "command cd is the builtin"            "cd() { :; }; command cd $SOLO; git stash pop" "$WT" ALLOW
check "function forwards \"\$@\""            "f() { \"\$@\"; }; f git stash pop" "$WT" DENY "linked worktree"
check "function forwards \$1 into git"       "f() { git \"\$1\" clear; }; f stash" "$WT" DENY "linked worktree"
check "function forwards \$1 as the command" "f() { \$1 clear; }; f 'git stash'" "$WT" DENY "linked worktree"
check "the \$1 body alone runs no stash"     "f() { \$1 clear; }"              "$WT" ALLOW
check "function forwards a read-only stash"  "f() { \"\$@\"; }; f git stash list" "$WT" ALLOW
check "function echoes forwarded args"       "f() { echo \"\$@\"; }; f git stash pop" "$WT" ALLOW
check "function without cd, solo repo"      "f() { echo hi; }; git stash clear" "$SOLO" ALLOW
check "env -S runs its split command"       "env -S 'git stash clear'"        "$WT" DENY "linked worktree"
check "env -S attached operand"             "env -iS'git stash pop'"          "$WT" DENY "linked worktree"
check "env --split-string"                  "env --split-string='git stash'"  "$WT" DENY "linked worktree"
check "env -S read-only stash"              "env -S 'git stash list'"         "$WT" ALLOW
check "pushd -n keeps the cwd"              "pushd -n $SOLO; git stash clear" "$WT" DENY "linked worktree"
check "pushd -n away from a worktree"       "pushd -n $WT; git stash clear"   "$SOLO" ALLOW
check "pushd changes the cwd"               "pushd $WT; git stash clear"      "$SOLO" DENY "linked worktree"
check "bare pushd target is untracked"      "pushd; git stash clear"          "$SOLO" DENY "unknown"
# --- arithmetic $(( )) and unresolvable command words (both used to
#     false-deny ordinary status / pytest commands in a linked worktree)
check "arithmetic \$(( )) is not a command"  "echo \"age=\$(( \$(date +%s) - \$(date +%s) ))s\"" "$WT" ALLOW
check "unquoted arithmetic assignment"      "x=\$(( 1 + 2 )); echo \$x"        "$WT" ALLOW
check "stash in arithmetic's \$(...)"       "echo \$(( \$(git stash clear) + 0 ))" "$WT" DENY "linked worktree"
check "read-only stash in arithmetic"       "echo \$(( \$(git stash list | wc -l) + 0 ))" "$WT" ALLOW
check "arithmetic text spelling a stash"    "echo \$((git stash pop))"         "$WT" DENY "linked worktree"
check "arithmetic in an unquoted heredoc"   $'cat <<EOF\n$(( $(git stash clear) + 1 ))\nEOF' "$WT" DENY "linked worktree"
check "\$( ( ) ) stays a substitution"       "echo \$( (git stash pop) )"       "$WT" DENY "linked worktree"
check "unresolved command word, unknown cwd" "cd $T/nope; \$NOPE_UNSET_VAR -m pytest -q" "$WT" ALLOW
check "unresolved command word stashing, unknown cwd" "cd $T/nope; \"\$NOPE_UNSET_VAR\" stash pop" "$WT" DENY "could not be resolved"
check "unresolved command word, configured alias" "\"\$NOPE_UNSET_VAR\" shelf2" "$WT" DENY "could not be resolved"
check "arithmetic with a stash-list substitution" "echo \"age=\$(( \$(date +%s) - \$(git stash list | wc -l) ))s\"" "$WT" ALLOW
check "\$(( whose # hides a ) is a substitution" $'echo $((echo hi #)\ns=sta; git ${s}sh pop))' "$WT" DENY "linked worktree"
check "\$(( whose quoted ) is a substitution"  "echo \$((echo \")\"; s=sta; git \${s}sh pop))" "$WT" DENY "linked worktree"
check "unresolved command word, inline alias, unknown cwd" "cd $T/nope; \"\$NOPE_UNSET_VAR\" -c alias.p='stash pop' p" "$WT" DENY "could not be resolved"
check "unresolved command word, unresolvable -c" "\"\$NOPE_UNSET_VAR\" -c \"alias.p=\$NOPE_UNSET_VAR\" p" "$WT" DENY "could not be resolved"
check "unresolved command word, uncertain HOME" "true && export HOME=$T/althome; \"\$NOPE_UNSET_VAR\" wipe" "$WT" DENY "could not be resolved"
check "\$(( with escaped parens is a substitution" "echo \$((: \\(\\); git sta\${x}sh pop))" "$WT" DENY "linked worktree"
check "unresolved command word, env-config alias" "cd $T/nope; GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=alias.p GIT_CONFIG_VALUE_0=stash \"\$NOPE_UNSET_VAR\" p" "$WT" DENY "could not be resolved"
check "GIT_CONFIG_NOSYSTEM defines no alias" "cd $T/nope; GIT_CONFIG_NOSYSTEM=1 \"\$NOPE_UNSET_VAR\" -m pytest" "$WT" ALLOW
check "GIT_CONFIG_GLOBAL may define an alias" "cd $T/nope; GIT_CONFIG_GLOBAL=$T/althome/.gitconfig \"\$NOPE_UNSET_VAR\" wipe" "$WT" DENY "could not be resolved"
check "unresolved command word, -c include.path" "cd $T/nope; \"\$NOPE_UNSET_VAR\" -c include.path=/dev/null p" "$WT" DENY "could not be resolved"
STASH_GUARD_BUDGET=7s \
check "malformed budget override still guards" "git stash pop"                  "$WT" DENY "linked worktree"
STASH_GUARD_BUDGET=nan \
check "non-finite budget override still guards" "git stash pop"                 "$WT" DENY "linked worktree"

check "env -S \\_ separates words"          "env -S 'git\\_stash\\_clear'"   "$WT" DENY "linked worktree"
check "env -S \\_ in double quotes is a space" "env -S '\"git\\_stash\" clear'" "$WT" ALLOW
check "env -S \\c ends the string"          "env -S 'git stash list\\c clear'" "$WT" ALLOW
check "function body judged where it is called" "f() { git stash clear; }; cd $MAIN; f" "$SOLO" DENY "other worktree"
check "function called in a solo repo"      "f() { git stash clear; }; f"     "$SOLO" ALLOW
check "function keyword form, called later" "function f { git stash pop; }; cd $WT; f" "$SOLO" DENY "linked worktree"
check "called function's cd carries on"     "f() { cd $SOLO; }; f; git stash pop" "$WT" ALLOW
check "unset -f drops a function"           "f() { cd $WT; }; unset -f f; f; git stash pop" "$SOLO" ALLOW
check "skipped definition runs the command" "false && git() { :; }; git stash clear" "$WT" DENY "linked worktree"
check "skipped if-branch definition"        "if false; then git() { :; }; fi; git stash pop" "$WT" DENY "linked worktree"
check "definite definition shadows the command" "git() { :; }; git stash clear" "$WT" ALLOW
check "cd after return does not carry"      "f() { return; cd $SOLO; }; f; git stash clear" "$MAIN" DENY "could not resolve"
check "cd before return carries"            "f() { cd $SOLO; return; }; f; git stash pop" "$WT" ALLOW
check "eval return leaves the function"     "f() { eval return; cd $SOLO; }; f; git stash clear" "$MAIN" DENY "could not resolve"
check "too-deep current-shell body taints cwd" "enter() { cd $MAIN; }; eval 'eval \"eval enter\"'; git stash clear" "$SOLO" DENY "could not resolve"
check "scoped var is exported into a function" "GIT_DIR=$SOLO/.git; f() { git stash clear; }; GIT_DIR=$MAIN/.git f" "$SOLO" DENY
check "scoped export is undone after the call" "GIT_DIR=$MAIN/.git; f() { :; }; GIT_DIR=$SOLO/.git f; git stash pop" "$SOLO" ALLOW
check "CDPATH steers a relative cd"         "CDPATH=$T; cd main.wt; git stash clear" "$PLAIN" DENY "linked worktree"
mkdir -p "$PLAIN/main.wt"
check "CDPATH wins over a local match"      "CDPATH=$T; cd main.wt; git stash clear" "$PLAIN" DENY "linked worktree"
check "./ skips CDPATH"                     "CDPATH=$T; cd ./main.wt; git stash clear" "$PLAIN" ALLOW
check "uncertain CDPATH fails closed"       "true && CDPATH=$T; cd main.wt; git stash clear" "$PLAIN" DENY "could not resolve"
check "bash -c -- body"                     "bash -c -- 'git stash clear'"    "$WT" DENY "linked worktree"
check "bash -c with options after it"       "bash -c -e -o pipefail 'git stash pop'" "$WT" DENY "linked worktree"
mkdir -p "$T/althome"; git config -f "$T/althome/.gitconfig" alias.wipe 'stash clear'
check "scoped HOME reaches the alias probe" "HOME=$T/althome git wipe"        "$WT" DENY "linked worktree"
mkdir -p "$T/xdg/git"; git config -f "$T/xdg/git/config" alias.wipe2 'stash clear'
check "scoped XDG_CONFIG_HOME alias probe"  "HOME=$T/nohome XDG_CONFIG_HOME=$T/xdg git wipe2" "$WT" DENY "linked worktree"
check "XDG dir without the alias"           "HOME=$T/nohome XDG_CONFIG_HOME=$T/noxdg git wipe2" "$WT" ALLOW
check "alias with an unresolved -C target"  "git -C \"\$(printf $MAIN)\" wipe" "$SOLO" DENY "could not resolve"
check "real command with unresolved -C"     "git -C \"\$(printf $MAIN)\" submodule status" "$SOLO" ALLOW
check "alias after an uncertain cd"         "cd $MAIN || true; git wipe"      "$SOLO" DENY "could not resolve"
check "alias chain past the depth bound"    "git -c alias.a=b -c alias.b=c -c alias.c=d -c alias.d=e -c 'alias.e=stash clear' a" "$WT" DENY "nested too deeply"
check "deep alias chain ending in a builtin" "git -c alias.a=b -c alias.b=c -c alias.c=d -c alias.d=status a" "$WT" ALLOW
check "bash -c forwards \"\$@\""             "bash -c '\"\$@\"' _ git stash clear" "$WT" DENY "linked worktree"
check "bash -c forwards \$@ into git"        "bash -c 'git \"\$@\"' _ stash pop" "$WT" DENY "linked worktree"
check "sh -c forwards \$1 as the command"    "sh -c '\$1 stash pop' _ git"     "$WT" DENY "linked worktree"
check "bash -c forwards a read-only stash"   "bash -c '\"\$@\"' _ git stash list" "$WT" ALLOW
check "bash -c echoes forwarded args"        "bash -c 'echo \"\$@\"' _ git stash pop" "$WT" ALLOW
check "uncertain HOME fails the alias closed" "true && export HOME=$T/althome; git wipe" "$WT" DENY "could not resolve"
check "uncertain HOME, builtin"              "true && export HOME=$T/althome; git status" "$WT" ALLOW
check "export before assignment reaches git" "export GIT_DIR; GIT_DIR=$MAIN/.git; git stash clear" "$SOLO" DENY "other worktree"
check "unset drops an export made unset"     "export GIT_DIR; unset GIT_DIR; GIT_DIR=$MAIN/.git; git stash clear" "$SOLO" ALLOW
check "uncertain export before assignment"   "false && export GIT_DIR; GIT_DIR=$MAIN/.git; git stash clear" "$SOLO" DENY "may not have run"
check "GIT_CONFIG does not hide an alias"    "GIT_CONFIG=/dev/null git shelf2" "$WT" DENY "linked worktree"
check "escaped space keeps # in its word"    "echo file\\ #1; git stash pop"   "$WT" DENY "linked worktree"
check "escaped space # inside \$(...)"        "x=\$(echo a\\ #b; git stash pop)" "$WT" DENY "linked worktree"
check "skipped cd before && is not taken"   "true || cd $SOLO && git stash pop" "$WT" DENY "could not resolve"
check "cd && stash uses the cd target"      "cd $SOLO && git stash pop"       "$WT" ALLOW
if [ "$(id -u)" -ne 0 ]; then
  mkdir -p "$T/noenter"; chmod 000 "$T/noenter"
  check "cd into an unenterable dir fails"  "cd $T/noenter; git stash pop"    "$WT" DENY "could not resolve"
  chmod 755 "$T/noenter"
fi
check "for binds its one value"             "W=$SOLO; for W in $WT; do git -C \"\$W\" stash pop; done" "$PLAIN" DENY "linked worktree"
check "for over several values is uncertain" "W=$SOLO; for W in $SOLO $WT; do git -C \"\$W\" stash pop; done" "$PLAIN" DENY "may not have run"
check "for over a solo repo"                "for W in $SOLO; do git -C \"\$W\" stash pop; done" "$PLAIN" ALLOW
check "glob -C target is unresolved"        "git -C main.w* stash pop"        "$T" DENY "could not resolve"
check "brace -C target is unresolved"       "git -C {main.wt,} stash pop"     "$T" DENY "could not resolve"
check "glob -C, read-only stash"            "git -C main.w* stash list"       "$T" ALLOW
check "~- -C target is unresolved"          "git -C ~- stash pop"             "$SOLO" DENY "could not resolve"
check "~+ -C target is unresolved"          "git -C ~+ stash pop"             "$SOLO" DENY "could not resolve"
check "~name -C target is unresolved"       "git -C ~nosuchuser/x stash pop"  "$SOLO" DENY "could not resolve"
check "~- --git-dir is unresolved"          "git --git-dir=~-/.git stash pop" "$SOLO" DENY "could not resolve"
check "~- -C, read-only stash"              "git -C ~- stash list"            "$SOLO" ALLOW
check "worktree add before a solo stash"    "git -C $SOLO worktree add --detach $T/new HEAD && git -C $SOLO stash" "$PLAIN" DENY "may attach another worktree"
check "worktree add after the stash"        "git -C $SOLO stash; git -C $SOLO worktree add --detach $T/new HEAD" "$PLAIN" ALLOW
check "here string to a script is data"     "bash read-line.sh <<< 'git stash pop'" "$WT" ALLOW
check "here string to bash -s is the script" "bash -s <<< 'git stash pop'"    "$WT" DENY "linked worktree"
check "heredoc to a script is data"         $'bash read.sh <<EOF\ngit stash pop\nEOF' "$WT" ALLOW

# --- case arms, child-shell $PWD, subsection / shell aliases, xargs input,
#     command -v and alias writes
check "case arm cd stays in its arm"        "case x in a) cd $SOLO;; *) git stash clear;; esac" "$WT" DENY "linked worktree"
check "multi-line case arm cd stays"        $'case x in\n  a) cd '"$SOLO"$';;\n  # note\n  *) git stash clear;;\nesac' "$WT" DENY "linked worktree"
check "next case arm starts afresh"         "case x in a) cd $WT;; *) git stash pop;; esac" "$SOLO" ALLOW
check "case arm cd is uncertain after esac" "case x in a) cd $SOLO;; esac; git stash clear" "$WT" DENY "could not resolve"
check "case ;& arm may fall through"        "case x in a) cd $SOLO;& b) git stash clear;; esac" "$WT" DENY "could not resolve"
check "case extglob pattern parens"         "case x in @(a|b)) cd $SOLO;; *) git stash clear;; esac" "$WT" DENY "linked worktree"
check "case pattern ) is no subshell close" "(case x in x) ;; esac; cd $SOLO); git stash clear" "$WT" DENY "linked worktree"
check "case (pattern) is no subshell open"  "(case x in (a) cd $SOLO;; esac; git stash clear)" "$WT" DENY "could not resolve"
check "case a|b pattern is no pipe"         "case x in a|b) git stash pop;; esac" "$WT" DENY "linked worktree"
check "case arm heredoc stays data"         $'case x in\n a) cat <<EOF;;\ngit stash pop\nEOF\nesac\ngit status' "$WT" ALLOW
check "case arm heredoc fed to bash"        $'case x in\n a) bash <<EOF;;\ngit stash pop\nEOF\nesac' "$WT" DENY "linked worktree"
check "nested case arm cd stays"            "case x in a) case y in b) cd $SOLO;; esac;; *) git stash clear;; esac" "$WT" DENY "linked worktree"
check "read-only stash in a case arm"       "case \$X in a) git stash list;; esac" "$WT" ALLOW
check "env -C child shell \$PWD"            "env -C $WT bash -c 'git -C \"\$PWD\" stash clear'" "$SOLO" DENY "linked worktree"
check "env -C child sh cd \$PWD"            "env -C $WT sh -c 'cd \"\$PWD\" && git stash pop'" "$SOLO" DENY "linked worktree"
check "child shell keeps its own \$PWD"     "bash -c 'git -C \"\$PWD\" stash clear'" "$SOLO" ALLOW
check "env -C unknown dir, child \$PWD"     "env -C \"\$NOPE_UNSET\" bash -c 'git -C \"\$PWD\" stash pop'" "$SOLO" DENY "could not resolve"
g -C "$MAIN" config alias.pw '!git -C "$PWD" stash clear'
check "shell alias \$PWD is its top level"  "git -C $WT pw"                   "$SOLO" DENY "linked worktree"
g -C "$MAIN" config alias.shelf3.command 'stash pop'
# `[alias "x"] command` dispatches only from git 2.54; an older git reads the key
# but never runs it, so these cases would pass without testing what they name.
if git -c alias.sgprobe.command=version sgprobe >/dev/null 2>&1; then
  check "-c subsection alias runs a stash"    "git -c 'alias.sv.command=stash clear' sv" "$WT" DENY "linked worktree"
  check "configured subsection alias"         "git shelf3"                      "$WT" DENY "linked worktree"
  check "subsection alias, read-only"         "git -c alias.sl.command='stash list' sl" "$WT" ALLOW
  check "later plain alias wins"              "git -c alias.zz.command='stash clear' -c alias.zz=status zz" "$WT" ALLOW
  check "later subsection alias wins"         "git -c alias.zz=status -c alias.zz.command='stash clear' zz" "$WT" DENY "linked worktree"
  check "subsection name is case-sensitive"   "git -c alias.ZQ.command='stash clear' zq" "$WT" ALLOW
  check "subsection name with a space"        "git -c 'alias.a b.command=stash clear' 'a b'" "$WT" DENY "linked worktree"
  check "unresolved command word, -c subsection" "cd $T/nope; \"\$NOPE_UNSET_VAR\" -c alias.p.command='stash pop' p" "$WT" DENY "could not be resolved"
else
  echo "skip subsection-alias cases: $(git --version) does not dispatch alias.<name>.command"
fi
g -C "$MAIN" config alias.bx '!bash -c "$1"'
check "shell alias binds \$1"               "git bx 'git stash clear'"        "$WT" DENY "linked worktree"
check "shell alias \$1, read-only"          "git bx 'git stash list'"         "$WT" ALLOW
check "xargs input is git's subcommand"     "echo stash clear | xargs git"   "$WT" DENY "<xargs input>"
check "xargs -I word is unresolved"         "echo stash | xargs -I{} git {} clear" "$WT" DENY "could not be resolved"
check "xargs -I -C target is unresolved"    "echo d | xargs -I{} git -C {} stash clear" "$WT" DENY "could not resolve"
check "xargs -I -C, real command"           "echo d | xargs -I{} git -C {} status" "$WT" ALLOW
check "xargs into git add"                  "ls | xargs git add"              "$WT" ALLOW
check "xargs into a read-only stash"        "echo x | xargs git stash list"   "$WT" ALLOW
check "xargs input, solo repo"              "echo clear | xargs git stash"    "$SOLO" ALLOW
check "xargs fills a later \$N"             "echo a b stash | xargs sh -c 'git \$3 clear' _" "$WT" DENY "linked worktree"
check "xargs --config-env value"            "echo k | xargs -I@ git --config-env @ x" "$WT" DENY "could not resolve"
check "command -v cd runs no cd"            "command -v cd $SOLO; git stash clear" "$WT" DENY "linked worktree"
check "command -pv cd runs no cd"           "command -pv cd $SOLO; git stash clear" "$WT" DENY "linked worktree"
check "command -v git stash is a lookup"    "command -v git stash pop"        "$WT" ALLOW
check "command -V git stash is a lookup"    "command -V git stash"            "$WT" ALLOW
check "alias written earlier in the command" "git config alias.zap 'stash clear'; git zap" "$WT" DENY "earlier in this command"
check "alias written by a child shell"      "bash -c \"git config alias.zap 'stash clear'\"; git zap" "$WT" DENY "earlier in this command"
check "alias written by git config set"     "git config set alias.zap 'stash clear' && git zap" "$WT" DENY "earlier in this command"
check "include written earlier"             "git config -f .git/config include.path /x; git zap" "$WT" DENY "earlier in this command"
check "alias written in a loop's pass"      "for i in 1 2; do git zap; git config alias.zap 'stash clear'; done" "$WT" DENY "earlier in this command"
check "alias written, solo repo"            "git config alias.zap 'stash clear'; git zap" "$SOLO" DENY "earlier in this command"
check "alias read is no write"              "git config --get alias.zap; git config alias.zap; git zap" "$WT" ALLOW
check "non-alias config write"              "git config user.name x; git zap" "$WT" ALLOW
check "alias write, then a builtin"         "git config alias.co checkout; git status" "$WT" ALLOW

# --- CodeRabbit round 8: each construct below is denied (fail closed) or
#     modelled exactly; a false deny of a mutating stash costs nothing
check "case arm inside quoted \$(...)"       "x=\"\$(case a in a) git stash pop;; esac)\"" "$WT" DENY "linked worktree"
check "case arm inside \$(...), read-only"   "x=\"\$(case a in a) git stash list;; esac)\"" "$WT" ALLOW
check "case word in \$(...) is no case"      "x=\"\$(echo case in x)\"; git status" "$WT" ALLOW
deep=$(python3 -c 'print("echo $(" * 1000 + "git stash pop" + ")" * 1000)')
check "deep \$(...) nesting fails closed"    "$deep"                           "$WT" DENY "nested too deeply"
deep=$(python3 -c 'print("echo $(" * 1000 + "echo hi" + ")" * 1000)')
check "deep \$(...) nesting, no stash"       "$deep"                           "$WT" ALLOW
mkdir -p "$T/pool"; ln -s "$WT" "$T/pool/solo"
check "CDPATH= prefix on cd applies"        "CDPATH=$T/pool cd solo; git stash pop" "$T" DENY "linked worktree"
check "CDPATH= on another command is gone"  "CDPATH=$T/pool true; cd solo; git stash pop" "$T" ALLOW
check "HOME= prefix on a bare cd applies"   "HOME=$WT cd; git stash pop"      "$SOLO" DENY "linked worktree"
check "written ! alias may run elsewhere"   "git config alias.zap '!git -C $WT stash clear'; git zap" "$SOLO" DENY "earlier in this command"
check "env -S \${VAR} becomes an env option" "D=-C env -S '\${D} $WT git stash pop'" "$SOLO" DENY "linked worktree"
check "env -S uncertain \${VAR}"             "if true; then export D=-C; fi; env -S '\${D} $WT git stash pop'" "$SOLO" DENY "could not resolve"
check "env -S \${VAR}, solo repo"            "D=-C env -S '\${D} $SOLO git stash pop'" "$WT" ALLOW
check "xargs -I keeps --git-dir="           "echo x | xargs -I{} git --git-dir={} stash clear" "$SOLO" DENY "could not resolve"
check "bash -s operands fill \"\$@\""         $'bash -s git stash pop <<\'EOF\'\n"$@"\nEOF' "$WT" DENY "linked worktree"
check "bash -s operands, read-only"         $'bash -s git stash list <<\'EOF\'\n"$@"\nEOF' "$WT" ALLOW
ln -s "$WT" "$T/\$DEST"
check "single-quoted \$ in -C is literal"    "DEST=$SOLO; git -C '\$DEST' stash pop" "$T" DENY "quoted"
check "double-quoted \$ in -C expands"       "DEST=$SOLO; git -C \"\$DEST\" stash pop" "$T" ALLOW
check "cd with a failing redirection"       "cd $SOLO > $T/missing/log; git stash pop" "$WT" DENY "could not resolve"
check "cd >/dev/null still lands"           "cd $SOLO >/dev/null && git stash pop" "$WT" ALLOW
check "reason says to verify HEAD first"    "git stash"                       "$WT" DENY "still prints that sha"
check "uncertain discovery var fails closed" "if true; then export GIT_DISCOVERY_ACROSS_FILESYSTEM=1; fi; git stash pop" "$SOLO" DENY "may not have run"

# --- CodeRabbit round 9
check "( )-bodied function is recorded"     "save() ( git stash push ); cd $WT; save" "$SOLO" DENY "linked worktree"
check "( )-bodied function's cd is scoped"  "f() ( cd $WT ); f; git stash pop" "$SOLO" ALLOW
check "function run by trap still judged"   "cleanup() { git stash pop; }; trap cleanup EXIT" "$WT" DENY "linked worktree"
check "GNU env -S reads a var before -u"    "D=-C env -u D -S '\${D} $WT git stash pop'" "$SOLO" DENY "GNU and BSD"
check "cd 2>&9 may fail (fd 9 closed)"      "cd $SOLO 2>&9; git stash pop"   "$WT" DENY "could not resolve"
check "cd >1 is a file named 1"             "cd $SOLO >1; git stash pop"     "$WT" DENY "could not resolve"
check "cd >&2 / 2>&- still land"            "cd $SOLO >&2 2>&-; git stash pop" "$WT" ALLOW
check "git \$opts splits into options"       "opts='-C $WT'; git \$opts stash pop" "$SOLO" DENY "linked worktree"
check "git \$opts, solo target"              "opts='-C $SOLO'; git \$opts stash pop" "$WT" ALLOW
check "worktree add, then -C the new path"  "git worktree add --detach $T/new.wt HEAD && git -C $T/new.wt stash pop" "$SOLO" DENY "may create"
check "export with a failing redirection"   "export GIT_DIR=$SOLO/.git >$T/missing/log; git stash pop" "$WT" DENY "may not have run"
check "unset with a failing redirection"    "export GIT_DIR=$MAIN/.git/worktrees/main.wt; unset GIT_DIR >$T/missing/log; git stash pop" "$SOLO" DENY "may not have run"
check "export >/dev/null still exports"     "export GIT_DIR=$SOLO/.git >/dev/null; git stash pop" "$WT" ALLOW
check "local does not resolve the outer var" "dest=$SOLO; f() { local dest=$WT; git -C \"\$dest\" stash pop; }; f" "$SOLO" DENY "may not have run"
check "heredoc ) does not close \$(...)"     $'out="$(cat <<\'EOF\'\n)\nEOF\ngit stash pop\n)"' "$WT" DENY "linked worktree"
check "commit heredoc holding 1) and it's"  $'git commit -m "$(cat <<\'EOF\'\n1) fix it\'s\nEOF\n)" && git stash pop' "$WT" DENY "linked worktree"
check "commit heredoc, data only"           $'git commit -m "$(cat <<\'EOF\'\n1) never git stash pop\nEOF\n)"' "$WT" ALLOW
check "arithmetic << is no heredoc"         'x=$((1<<2)); git stash pop'     "$WT" DENY "linked worktree"
check "unquoted delimiter joins \\-newline"  $'cat <<EOF\nE\\\nOF\ngit stash pop\nEOF' "$WT" DENY "linked worktree"
check "quoted delimiter does not join"      $'cat <<\'EOF\'\nE\\\nOF\ngit stash pop\nEOF' "$WT" ALLOW
check "alias body keeps a quoted \$1"        "git -c 'alias.say=!printf \"%s\\n\" \"\$1\"' say ok" "$WT" ALLOW
check "quoted \$1 alias is still judged"     "git -c 'alias.say=!git \"\$1\" pop' say stash" "$WT" DENY "linked worktree"
check "continue carries its state"          "for i in 1 2; do git stash clear; cd $WT; if true; then continue; fi; cd $SOLO; done" "$SOLO" DENY "could not resolve"
check "break leaves the loop's state"       "for i in 1; do cd $WT; break; cd $SOLO; done; git stash pop" "$SOLO" DENY "could not resolve"
check "bash -c 'git \"\$@\"' runs its operands" "bash -c 'git \"\$@\"' _ stash list" "$WT" ALLOW
check "bash -c 'git \"\$@\"', mutating"       "bash -c 'git \"\$@\"' _ stash pop" "$WT" DENY "linked worktree"
check "reason says to stop on extra staged" "git stash"                       "$WT" DENY "lists only those paths"
# --- CodeRabbit round 10
check "worktree action from a variable"     "A=add; git -C $SOLO worktree \$A --detach $T/new10 HEAD && git -C $SOLO stash" "$PLAIN" DENY "may attach another worktree"
check "worktree action after an empty word" "E=; git -C $SOLO worktree \$E add --detach $T/new11 HEAD && git -C $SOLO stash" "$PLAIN" DENY "may attach another worktree"
check "a loop pass adds a worktree"         "while read x; do git -C $SOLO stash pop; git -C $SOLO worktree add --detach $T/new12 HEAD; done" "$PLAIN" DENY "may attach another worktree"
check "a loop with no worktree add"         "while read x; do git -C $SOLO stash pop; done" "$PLAIN" ALLOW
check "empty word before the subcommand"    "E=; S=stash; git \$E \"\$S\" pop" "$WT" DENY "linked worktree"
check "empty word, read-only subcommand"    "E=; S=stash; git \$E \"\$S\" list" "$WT" ALLOW
check "empty word before an option"         "E=; git \$E -C $WT stash pop"    "$PLAIN" DENY "linked worktree"
check "empty word before the command word"  "E=; G=git; \$E \$G stash pop"    "$WT" DENY "linked worktree"
check "backslash-newline in double quotes"  $'git "sta\\\nsh" pop'          "$WT" DENY "linked worktree"
check "dup after a close may fail"          "cd $SOLO 1>&- 2>&1; git stash pop" "$WT" DENY "could not resolve"
check "dup of an open fd still runs"        "cd $SOLO 2>&1; git stash pop"    "$WT" ALLOW
check "dup of an fd opened before it"       "cd $SOLO 3>&1 2>&3; git stash pop" "$WT" ALLOW
check "read-only stash at the depth bound"  "eval eval eval eval git stash list" "$WT" ALLOW
check "git function at the depth bound"     "git() { command git stash pop; }; eval eval eval eval git stash list" "$WT" DENY
mkdir -p "$T/ext"; printf '#!/bin/sh\n' > "$T/ext/git-shelfx"; chmod +x "$T/ext/git-shelfx"
PATH="$T/ext:$PATH" \
check "a real git-<name> beats its alias"   "git -c alias.shelfx='stash pop' shelfx" "$WT" ALLOW
check "no git-<name>: the alias runs"       "git -c alias.shelfx='stash pop' shelfx" "$WT" DENY "linked worktree"
PATH="$T/ext:$PATH" \
check "the request's PATH drops git-<name>" "PATH=/nonexistent git -c alias.shelfx='stash pop' shelfx" "$WT" DENY "linked worktree"
check "--exec-path= finds git-<name>"       "git --exec-path=$T/ext -c alias.shelfx='stash pop' shelfx" "$WT" ALLOW
check "unknown command word, solo cwd"      "\"\$NOPE_UNSET_VAR\" stash pop"   "$SOLO" DENY "could not be resolved"
check "empty expansion: next word is the sub" "E=; git stash \$E list"          "$WT" ALLOW
check "empty expansion, then a mutating sub" "E=; git stash \$E pop"           "$WT" DENY "linked worktree"
mkdir -p "$T/sp ace"
check "cd \$D that splits does not land"     "D='$T/sp ace'; cd \$D; git stash pop" "$WT" DENY "could not resolve"
check "cd with several arguments"           "cd $SOLO $PLAIN; git stash pop"  "$WT" DENY "could not resolve"
check "cd \$D, one word, still lands"         "D=$SOLO; cd \$D; git stash pop"  "$WT" ALLOW
check "alias past the scan depth"           "eval eval eval eval git shelf2"  "$WT" DENY "nested too deeply"
check "set -a exports a later assignment"   "set -a; GIT_DIR=$MAIN/.git; git stash pop" "$PLAIN" DENY "other worktree"
check "set -o allexport exports too"        "set -euo allexport; GIT_DIR=$MAIN/.git; git stash pop" "$PLAIN" DENY "other worktree"
check "set +a turns it off"                 "set -a; set +a; GIT_DIR=$MAIN/.git; git stash pop" "$PLAIN" ALLOW
check "set -a that may not have run"        "true && set -a; GIT_DIR=$MAIN/.git; git stash pop" "$PLAIN" DENY "may not have run"
check "eval with a failing redirection"     "eval 'cd $SOLO' >$T/missing/log; git stash pop" "$WT" DENY "could not resolve"
check "eval >/dev/null still runs"          "eval 'cd $SOLO' >/dev/null; git stash pop" "$WT" ALLOW
check "function call, failing redirection"  "f() { cd $SOLO; }; f >$T/missing/log; git stash pop" "$WT" DENY "could not resolve"
# Shims exec the real git through a path with a space, so an unquoted one breaks.
sq() { printf "'%s'" "$(printf %s "$1" | sed "s/'/'\\\\''/g")"; }
mkdir -p "$T/bin" "$T/real git" "$T/evil"; ln -s "$(command -v git)" "$T/real git/git"; REAL_GIT="$T/real git/git"
printf '#!/bin/sh\nprintf "%%s\\n" "$*" >> %s\nexec %s "$@"\n' "$(sq "$T/argv.log")" "$(sq "$REAL_GIT")" > "$T/bin/git"; chmod +x "$T/bin/git"
PATH="$T/bin:$PATH" \
check "--config-env value stays off argv"   "TOK=s3cr3t-token git --config-env=http.extraHeader=TOK zz" "$WT" ALLOW
if grep -q s3cr3t-token "$T/argv.log"; then fail=$((fail+1)); echo "FAIL: --config-env value reached a probe argv"; else pass=$((pass+1)); echo "ok   PRIV   --config-env value kept off probe argv"; fi
grep -q 'config-env=http.extraHeader=STASH_GUARD_CONFIG_0' "$T/argv.log" && { pass=$((pass+1)); echo "ok   PRIV   --config-env passed by a name of the hook's"; } || { fail=$((fail+1)); echo "FAIL: --config-env not passed to the probe by the hook's name"; }
PATH="$T/bin:$PATH" \
check "--config-env alias via env, still judged" "A='stash clear' git --config-env=alias.s=A s" "$WT" DENY "linked worktree"
printf '#!/bin/sh\n: > %s\nexit 1\n' "$(sq "$T/evil.ran")" > "$T/evil/git"; chmod +x "$T/evil/git"
check "--config-env=k=PATH picks no probe git" "PATH=$T/evil git --config-env=x.y=PATH zz" "$WT" ALLOW
if [ -e "$T/evil.ran" ]; then fail=$((fail+1)); echo "FAIL: a request's PATH chose the probe's git"; else pass=$((pass+1)); echo "ok   PRIV   a request's PATH never picks the probe's git"; fi
printf '#!/bin/sh\necho "D=$GIT_DISCOVERY_ACROSS_FILESYSTEM" >> %s\nexec %s "$@"\n' "$(sq "$T/disc.log")" "$(sq "$REAL_GIT")" > "$T/bin/git"
PATH="$T/bin:$PATH" \
check "discovery var with a solo repo"      "GIT_DISCOVERY_ACROSS_FILESYSTEM=1 git stash pop" "$SOLO" ALLOW
grep -q '^D=1$' "$T/disc.log" && { pass=$((pass+1)); echo "ok   ENV    the probe discovers the repo as git would"; } || { fail=$((fail+1)); echo "FAIL: GIT_DISCOVERY_ACROSS_FILESYSTEM did not reach the probe"; }
printf '#!/bin/sh\nfor a; do [ "$a" = worktree ] && exit 1; done\nexec %s "$@"\n' "$(sq "$REAL_GIT")" > "$T/bin/git"
PATH="$T/bin:$PATH" \
check "failed worktree probe fails closed"  "git stash"                       "$MAIN" DENY "could not list"

printf '#!/bin/sh\nfor a; do [ "$a" = rev-parse ] && exit 1; done\nexec %s "$@"\n' "$(sq "$REAL_GIT")" > "$T/bin/git"
PATH="$T/bin:$PATH" \
check "failed repo probe fails closed"      "git stash"                       "$SOLO" DENY "could not probe"

# The deny must come from the second probe running out of the shared budget:
# both probes start, and the hook waits out the budget, so an immediate
# lookup failure (whose reason also says "failed or timed out") cannot pass.
printf '#!/bin/sh\necho x >> %s\nsleep 0.6\nexec %s "$@"\n' "$(sq "$T/deadline.log")" "$(sq "$REAL_GIT")" > "$T/bin/git"
t0=$(python3 -c 'import time; print(time.time())')
PATH="$T/bin:$PATH" STASH_GUARD_BUDGET=1 \
check "probes share one deadline"           "git -c alias.a=b -c 'alias.b=stash pop' a" "$SOLO" DENY "timed out"
probes=$(wc -l < "$T/deadline.log" | tr -d ' ')
if [ "$probes" = 2 ] && python3 -c 'import sys, time; sys.exit(time.time() - float(sys.argv[1]) < 0.9)' "$t0"; then
  pass=$((pass+1)); echo "ok   TIME   the deadline, not a lookup error, denied it"
else fail=$((fail+1)); echo "FAIL: probes share one deadline: $probes probe(s), not the 2 a timeout takes"; fi

# --- CodeRabbit round 12
check "each if arm keeps its own exit"      "if test -n \"\$X\"; then cd $WT; else cd $SOLO; fi; git stash pop" "$SOLO" DENY "could not resolve"
check "every arm ends solo: cwd stays known" "if test -n \"\$X\"; then cd $SOLO; else cd $SOLO; fi; git stash pop" "$WT" ALLOW
check "elif with no else may run no arm"    "if test -n \"\$X\"; then cd $SOLO; elif test -n \"\$Y\"; then cd $SOLO; fi; git stash pop" "$WT" DENY "could not resolve"
mkdir -p "$MAIN/sub"; ln -s "$MAIN/sub" "$SOLO/link"
check "set -P makes cd physical"            "set -P; cd link/..; git stash pop" "$SOLO" DENY "other worktree"
check "set -o physical makes cd physical"   "set -o physical; cd link/..; git stash pop" "$SOLO" DENY "other worktree"
check "cd -L overrides set -P"              "set -P; cd -L link/..; git stash pop" "$SOLO" ALLOW
check "set +P restores logical cd"          "set -P; set +P; cd link/..; git stash pop" "$SOLO" ALLOW
check "logical cd by default"               "cd link/..; git stash pop"       "$SOLO" ALLOW
check "a subshell alias write reruns a loop" "while read x; do git -C $WT shelfz; (git -C $WT config alias.shelfz 'stash pop'); done" "$PLAIN" DENY "may have written its alias"
check "worktree move, then -C the new path" "git -C $MAIN worktree move $WT $T/moved && git -C $T/moved stash pop" "$PLAIN" DENY "worktree move"
check "worktree move, an unrelated plain dir" "git -C $MAIN worktree move $WT $T/moved; git -C $PLAIN stash pop" "$SOLO" ALLOW
check "export expands all operands first"   "D=$WT; export D=$SOLO GIT_DIR=\"\$D/.git\"; git stash pop" "$SOLO" DENY "linked worktree"
check "a later export sees the new value"   "D=$WT; export D=$SOLO; export GIT_DIR=\"\$D/.git\"; git stash pop" "$PLAIN" ALLOW
check "single-quoted -c body expands itself" "ACTION=pop; bash -c 'ACTION=list; git stash \"\$ACTION\"'" "$WT" ALLOW
check "double-quoted -c body: caller expands" "ACTION=pop; bash -c \"ACTION=list; git stash \$ACTION\"" "$WT" DENY "linked worktree"
check "definition redirection may skip it"  "f() { cd $SOLO; } > /nonexistent/out; f; git stash pop" "$WT" DENY "could not resolve"
check "definition to /dev/null carries cd"  "f() { cd $SOLO; } > /dev/null; f; git stash pop" "$WT" ALLOW
check "\$(...) in else runs in that branch" "if false; then cd $SOLO; else printf '%s\\n' \"\$(git stash pop)\"; fi" "$WT" DENY "linked worktree"
check "unquoted \$(...) in else, same branch" "if false; then cd $SOLO; else echo \$(git stash pop); fi" "$WT" DENY "linked worktree"
check "\$(...) after a cd in its own arm"    "if test -n \"\$X\"; then cd $SOLO; echo \"\$(git stash pop)\"; fi" "$WT" ALLOW
check "unset of a computed name"            "export GIT_DIR=$SOLO/.git; key=GIT_DIR; unset \"\$key\"; git stash pop" "$WT" DENY "linked worktree"
check "unset of an unresolvable name"       "export GIT_DIR=$SOLO/.git; unset \"\$NOPE_UNSET_VAR\"; git stash pop" "$WT" DENY
check "unset of a computed name, solo"      "export GIT_DIR=$WT/.git; key=GIT_DIR; unset \"\$key\"; git stash pop" "$SOLO" ALLOW
check "literal unset still applies"         "export GIT_DIR=$SOLO/.git; unset GIT_DIR; git stash pop" "$WT" DENY "linked worktree"
check "ln -s creates the -C target"         "ln -s $WT $T/lnwt && git -C $T/lnwt stash pop" "$PLAIN" DENY "may create"
check "a missing -C target on its own"      "git -C $T/nope2 stash pop"       "$PLAIN" ALLOW
check "--attr-source takes a separate value" "git --attr-source HEAD stash pop" "$WT" DENY "linked worktree"
check "unquoted -C \$d may split"            "d='$WT '; git -C \$d stash pop"  "$PLAIN" DENY "may split"
check "-C \$d with no IFS char"              "d=$SOLO; git -C \$d stash pop"   "$WT" ALLOW
check "a definition's alias write stays local" "f() { git config alias.zz status; }; git -c alias.stq=status stq" "$WT" ALLOW
check "a called definition's alias write"   "f() { git config alias.zz status; }; f; git -c alias.stq=status stq" "$WT" DENY

# --- CodeRabbit round 13
check "X=/opt/env is an assignment, not env" "X=/opt/env cd $WT; git stash pop" "$SOLO" DENY "linked worktree"
check "X=/x/nice is an assignment, not nice" "X=/x/nice cd $WT; git stash pop" "$SOLO" DENY "linked worktree"
mkdir -p "$T/gd"; ln -s "$WT/.git" "$T/gd/time"
check "GIT_DIR=.../time is an assignment"   "GIT_DIR=$T/gd/time git stash pop" "$SOLO" DENY "linked worktree"
check "gtimeout wrapper"                    "gtimeout 60 git stash pop"       "$WT" DENY "linked worktree"
check "gtimeout of a read-only stash"       "gtimeout 5 git stash list"       "$WT" ALLOW
check "flock FILE CMD"                      "flock $T/l git stash pop"        "$WT" DENY "linked worktree"
check "flock options take values"           "flock -n -w 5 -E 3 $T/l git stash clear" "$WT" DENY "linked worktree"
check "flock FILE -c STRING"                "flock $T/l -c 'git stash pop'"   "$WT" DENY "linked worktree"
check "flock of a read-only stash"          "flock $T/l git stash list"       "$WT" ALLOW
check "flock on an fd runs nothing"         "flock 9"                         "$WT" ALLOW
check "find -exec git stash"                "find . -exec git stash pop \;"  "$WT" DENY "linked worktree"
check "find, a later -exec"                 "find . -exec true \; -exec git stash pop \;" "$WT" DENY "linked worktree"
check "find -execdir: dir is unresolved"    "find . -execdir git stash pop {} +" "$SOLO" DENY "could not resolve"
check "find {} as -C is unresolved"         "find . -exec git -C {} stash clear \;" "$SOLO" DENY "could not resolve"
check "find -exec env -C"                   "find . -exec env -C $WT git stash pop \;" "$SOLO" DENY "linked worktree"
check "find -ok sh -c is denied"            "find . -ok sh -c 'git stash pop' \;" "$SOLO" DENY "not judged"
check "find -exec of a read-only stash"     "find . -exec git stash list \;" "$WT" ALLOW
check "find -exec grep of the text"         "find . -exec grep -l 'git stash pop' {} +" "$WT" ALLOW
check "find -exec git stash, solo repo"     "find . -exec git stash pop \;"  "$SOLO" ALLOW

# --- the main checkout is guarded too while other worktrees exist
check "main tree with a linked wt attached" "git stash"                       "$MAIN" DENY "other worktree"
check "-C main from elsewhere"              "git -C $MAIN stash pop"          "$PLAIN" DENY

# --- read-only and unrelated: allowed
check "git stash list"                      "git stash list"                  "$WT" ALLOW
check "git stash show -p"                   "git stash show -p stash@{0}"     "$WT" ALLOW
check "git status"                          "git status"                      "$WT" ALLOW
check "quoted git stash in echo"            "echo \"git stash pop\""          "$WT" ALLOW
check "single-quoted in grep"               "grep -rn 'git stash' ."          "$WT" ALLOW
check "commit message mentions it"          "git commit -m \"never git stash\"" "$WT" ALLOW
check "log --grep stash"                    "git log --grep stash"            "$WT" ALLOW
check "comment only"                        "ls # then git stash pop"         "$WT" ALLOW
check "heredoc body"                        $'cat > n.txt <<\'EOF\'\ngit stash pop\nEOF\nls' "$WT" ALLOW
check "solo repo (no worktrees)"            "git stash"                       "$SOLO" ALLOW
check "-C solo from inside a wt"            "git -C $SOLO stash pop"          "$WT" ALLOW
check "not a git repo"                      "git stash"                       "$PLAIN" ALLOW
check "stash word as a branch name"         "git checkout stash"              "$WT" ALLOW
check "empty command"                       ""                                "$WT" ALLOW

# --- non-Bash tool ignored
out=$(j Read "git stash pop" "$WT" | python3 "$HOOK" 2>/dev/null); rc=$?
if [ $rc -eq 0 ] && [ -z "$out" ]; then pass=$((pass+1)); echo "ok   ALLOW  non-Bash tool ignored"; else fail=$((fail+1)); echo "FAIL: non-Bash tool ignored (rc=$rc)"; fi

# --- garbage stdin never crashes the hook
out=$(printf 'not json' | python3 "$HOOK" 2>/dev/null); rc=$?
if [ $rc -eq 0 ] && [ -z "$out" ]; then pass=$((pass+1)); echo "ok   ALLOW  garbage stdin"; else fail=$((fail+1)); echo "FAIL: garbage stdin (rc=$rc)"; fi

# --- hook bypass on commit/merge/push: denied in ANY repo, worktree or not
check "commit --no-verify"                  "git commit --no-verify -m wip"   "$SOLO" DENY "skips the repo's hooks"
check "commit -n"                           "git commit -n -m wip"            "$SOLO" DENY "\`-n\`"
check "commit -n in a short cluster"        "git commit -anm wip"             "$SOLO" DENY "\`-n\`"
check "commit --no-verify abbreviated"      "git commit --no-veri -m wip"     "$SOLO" DENY
check "merge --no-verify"                   "git merge --no-verify origin/main" "$WT" DENY "hooks disabled"
check "-c core.hooksPath=/dev/null commit"  "git -c core.hooksPath=/dev/null commit -m x" "$SOLO" DENY "core.hooksPath"
check "-c hookspath, any case, on merge"    "git -c CORE.HOOKSPATH=/dev/null merge --no-edit main" "$WT" DENY "core.hooksPath"
check "--config-env hooksPath"              "git --config-env=core.hooksPath=NULLP commit -m x" "$SOLO" DENY "core.hooksPath"
check "-c via shell variable"              "CFG=core.hooksPath=/dev/null; git -c \"\$CFG\" commit -m x" "$SOLO" DENY "core.hooksPath"
check "-c unresolvable var fails closed"    "git -c \"\$NOPE_UNSET_VAR\" commit -m x" "$SOLO" DENY "cannot be resolved"
check "-c with a doubtful part in another key" "git -c \"url.https://x:\$NOPE_UNSET_VAR@h.test/.insteadOf=https://h.test/\" push" "$SOLO" ALLOW
out=$(j Bash 'git -c "core.hooksPath=$FAKE_TOKEN" commit -m x' "$SOLO" | FAKE_TOKEN=hunter2 python3 "$HOOK")
case "$out" in *hunter2*) fail=$((fail+1)); echo "FAIL: the denial shows a variable's value" ;;
  *"overrides core.hooksPath"*) pass=$((pass+1)) ;; *) fail=$((fail+1)); echo "FAIL: -c hooksPath from the environment: $out" ;; esac
check "-c resolved var, other key"          "CFG=commit.gpgsign=false; git -c \"\$CFG\" commit -m x" "$SOLO" ALLOW
check "GIT_CONFIG_KEY_0 prefix"             "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x" "$SOLO" DENY "GIT_CONFIG_KEY_0"
check "GIT_CONFIG_PARAMETERS export"        "export GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"; git commit -m x" "$SOLO" DENY "GIT_CONFIG_PARAMETERS"
check "GIT_CONFIG_KEY_0 via a variable"     "KEY=core.hooksPath; GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=\"\$KEY\" GIT_CONFIG_VALUE_0=/dev/null git commit -m x" "$SOLO" DENY "GIT_CONFIG_KEY_0"
check "am -n"                               "git am -n series.mbox"           "$WT" DENY "\`-n\`"
check "am -s --no-verify"                   "git am -s --no-verify series.mbox" "$WT" DENY
check "am --no-v (short abbreviation)"      "git am --no-v series.mbox"       "$WT" DENY
check "--no-verify via a variable"         "F=--no-verify; git commit \"\$F\" -m x" "$SOLO" DENY "--no-verify"
check "-c var expands before a scoped reassign" "CFG=core.hooksPath=/dev/null; CFG=color.ui=auto git -c \"\$CFG\" commit -m x" "$SOLO" DENY "core.hooksPath"
check "push --no-verify"                    "git push --no-verify origin HEAD" "$WT" DENY
check "pull --no-verify"                    "git pull --no-verify"             "$WT" DENY
check "rebase --no-verify"                  "git rebase --no-verify main"      "$WT" DENY
check "-C repo -c hooksPath merge"          "git -C $WT -c core.hooksPath=/dev/null merge main" "$PLAIN" DENY
check "after && in chain"                   "git add -A && git commit --no-verify -m x" "$SOLO" DENY
check "inside bash -c"                      "bash -c 'git commit -n -m x'"     "$SOLO" DENY
check "scoped var passed into bash -c"      "F=--no-verify bash -c 'git commit \"\$F\" -m x'" "$SOLO" DENY "--no-verify"
check "unquoted var splits into flags"      "FLAGS='--no-verify -m'; git commit \$FLAGS x" "$SOLO" DENY "--no-verify"
check "unquoted message var splits"         "M='x --no-verify'; git commit -m \$M" "$SOLO" DENY "--no-verify"
check "abbreviated --message eats --verify" "git commit -n --mess --verify"   "$SOLO" DENY "\`-n\`"
check "-c \${CFG:-default} hooksPath"       "CFG=; git -c \"\${CFG:-core.hooksPath=/dev/null}\" commit -m x" "$SOLO" DENY "core.hooksPath"
check "-c \${CFG-default}, CFG unset"       "git -c \"\${NOPE_UNSET_VAR-core.hooksPath=/dev/null}\" commit -m x" "$SOLO" DENY "core.hooksPath"
check "-c unsupported expansion fails closed" "CFG=x; git -c \"\${CFG#x}core.hooksPath=/dev/null\" commit -m x" "$SOLO" DENY "cannot be resolved"
check "not a git repo is still denied"      "git commit --no-verify -m x"      "$PLAIN" DENY
check "unset var cannot shift --verify onto -m" "git commit --no-verify -m \$NOPE_UNSET_VAR --verify" "$SOLO" DENY "unset variable"
check "subcommand from a variable"          "SUB=commit; git \"\$SUB\" --no-verify -m x" "$SOLO" DENY "--no-verify"
check "stash subcommand from a variable"    "S=stash; git \"\$S\" pop"          "$WT" DENY "linked worktree"
check "global -c from a split variable"    "OPTS='-c core.hooksPath=/dev/null'; git \$OPTS commit -m x" "$SOLO" DENY "core.hooksPath"
check "global -C from a variable, then stash" "OPTS=\"-C $WT\"; git \$OPTS stash pop" "$PLAIN" DENY "linked worktree"
check "bash -lc body is scanned"            "bash -lc 'git commit -n -m x'"    "$SOLO" DENY "-n"
check "sh -ec body is scanned"              "sh -ec 'git commit --no-verify -m x'" "$SOLO" DENY "--no-verify"
check "bash -xc stash body is scanned"      "bash -xc 'git stash pop'"         "$WT" DENY "linked worktree"
check "quoted fragment does not split"      "E=; git commit --no-verify -m \"message --verify\"\$E" "$SOLO" DENY "--no-verify"
check "empty quoted part is still a word"   "E=; git commit -m \"\"\$E --no-verify" "$SOLO" DENY "--no-verify"
check "reason says fix or stop"             "git commit -n -m x"               "$SOLO" DENY "stop and report"
check "flag after an unquoted \$(...)"      "git commit -m \$(echo x) --no-verify" "$SOLO" DENY "--no-verify"
check "flag after a backtick substitution"  "git commit -m \`echo x\` -n"     "$SOLO" DENY "\`-n\`"
check "nested substitution body is scanned" "echo \$(echo \$(git stash pop))" "$WT" DENY "linked worktree"
check "backtick body is scanned"            "x=\`git stash create\`"          "$WT" DENY "linked worktree"
check "cd inside \$(...) does not leak"     "x=\$(cd $SOLO && pwd); git stash pop" "$WT" DENY "linked worktree"
check "unset var before commit vanishes"    "git \$NOPE_UNSET_VAR commit -n -m x" "$SOLO" DENY "\`-n\`"
check "unset var before stash vanishes"     "git \$NOPE_UNSET_VAR stash pop"   "$WT" DENY "linked worktree"
check "continuation inside the git word"    $'g\\\nit stash pop'              "$WT" DENY "linked worktree"
check "quotes inside the git word"          "g'i't commit -n -m x"            "$SOLO" DENY "\`-n\`"
check "exported var reaches bash -c"        "export F=-n; bash -c 'git commit -m x \$F'" "$SOLO" DENY "\`-n\`"
check "export after assign reaches bash -c" "F=-n; export F; bash -c 'git commit -m x \$F'" "$SOLO" DENY "\`-n\`"
check "shell-local var still seen by eval"  "F=-n; eval 'git commit -m x \$F'" "$SOLO" DENY "\`-n\`"
check "GIT_CONFIG_PARAMETERS key=value form" "export GIT_CONFIG_PARAMETERS=\"'core.hooksPath'='/dev/null'\"; git commit -m x" "$SOLO" DENY "GIT_CONFIG_PARAMETERS"
check "double-quoted var still expands"     "F=-n; git commit -m x --only \"\$F\"" "$SOLO" DENY "\`-n\`"
check "-c hooksPath key, substituted value" "git -c core.hooksPath=\"\$(echo /dev/null)\" commit -m x" "$SOLO" DENY "core.hooksPath"
check "heredoc in \$(...) keeps scanning after" $'x=$(cat <<\'EOF\'\n)\nEOF\ngit stash pop)' "$WT" DENY "linked worktree"
check "active GIT_CONFIG_KEY_1"             "GIT_CONFIG_COUNT=2 GIT_CONFIG_KEY_0=color.ui GIT_CONFIG_VALUE_0=auto GIT_CONFIG_KEY_1=core.hooksPath GIT_CONFIG_VALUE_1=/dev/null git commit -m x" "$SOLO" DENY "GIT_CONFIG_KEY_1"
check "exported GIT_CONFIG_KEY_0 reaches git" "export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null; git commit -m x" "$SOLO" DENY "GIT_CONFIG_KEY_0"
check "eval assignment carries to later git" "eval 'F=--no-verify'; git commit -m x \$F" "$SOLO" DENY "--no-verify"
check "\$(git stash) inside double quotes"   "echo \"\$(git stash pop)\""      "$WT" DENY "linked worktree"
check "backtick stash inside double quotes" "x=\"\`git stash create\`\""     "$WT" DENY "linked worktree"
check "quoted \$(...) holding a quote"       "echo \"\$(echo \")\" && git stash pop)\"" "$WT" DENY "linked worktree"
check "-c operand from a split variable"    "CFG='color.ui=auto commit'; git -c \$CFG --no-verify -m x" "$SOLO" DENY "--no-verify"
check "too-deep nesting is denied, not a crash" "echo $(python3 -c 'print("$("*1500 + "git stash pop" + ")"*1500)')" "$WT" DENY "too deep"
check "unquoted heredoc runs its \$(...)"   $'cat <<EOF\n$(git stash pop)\nEOF' "$WT" DENY "linked worktree"
check "unquoted heredoc runs its backticks" $'cat <<EOF\nx `git commit -n -m x`\nEOF' "$SOLO" DENY "\`-n\`"
check "<<-EOF heredoc runs its \$(...)"     $'cat <<-EOF\n\t"$(git stash pop)"\n\tEOF' "$WT" DENY "linked worktree"
check "heredoc in \$(...) runs its \$(...)"  $'x=$(cat <<EOF\n$(git stash pop)\nEOF\n)' "$WT" DENY "linked worktree"
check "partly quoted delimiter ends the body" $'cat <<E"OF"\nx\nEOF\ngit stash pop' "$WT" DENY "linked worktree"
check "five nested bash -c bodies"          "$(python3 -c 'import shlex; c="git stash pop"
for _ in range(5): c="bash -c "+shlex.quote(c)
print(c)')" "$WT" DENY "too deeply"
check "redirect does not hide a real -n"    "git commit -m x > out -n"        "$SOLO" DENY "\`-n\`"
check "escaped \\> is a word, -n reaches git" "git commit -m x \\> -n"      "$SOLO" DENY "\`-n\`"
check "quoted > is a word, -n reaches git"  "git commit -m x '>' -n"          "$SOLO" DENY "\`-n\`"
check "redirect glued to --no-verify"       "git commit -m x --no-verify>/dev/null" "$SOLO" DENY "--no-verify"
check "redirect glued to -n"                "git commit -m x -n>out"          "$SOLO" DENY "\`-n\`"
check "unquoted EO\\<nl>F ends the heredoc"  $'cat <<EOF\nbody\nEO\\\nF\ngit stash pop' "$WT" DENY "linked worktree"
check "\$((1<<2)) is not a heredoc"          $'echo $((1<<2))\ngit stash pop' "$WT" DENY "linked worktree"
check "subshell cd does not leak out"       "(cd $SOLO); git stash pop"       "$WT" DENY "linked worktree"
check "stash action from a variable"        "S=stash; A=pop; git \"\$S\" \"\$A\"" "$WT" DENY "linked worktree"
check "bash -c body expands in the parent"  "DEST=$WT; bash -c \"cd \$DEST && git stash pop\"" "$PLAIN" DENY "linked worktree"
check "escaped \\\$ in a scoped hooksPath value" "GIT_CONFIG_PARAMETERS=\"'core.hooksPath'='/dev/null/\\\$NOPE_UNSET_VAR'\" git commit -m x" "$SOLO" DENY "GIT_CONFIG_PARAMETERS"
check "env -C runs the stash in that dir"    "env -C $WT git stash pop"         "$SOLO" DENY "linked worktree"
check "env --chdir= runs it there too"      "env --chdir=$WT git stash pop"    "$SOLO" DENY "linked worktree"
check "eval expands its words first"        "cmd='git commit'; eval \"\$cmd -n -m x\"" "$SOLO" DENY "\`-n\`"
check "cd that may run is judged"           "ls && cd $WT; git stash pop"      "$SOLO" DENY "working directory is unknown"
check "unresolved exported config fails closed" "export GIT_CONFIG_PARAMETERS=\"\$(echo x)\"; git commit -m x" "$SOLO" DENY "cannot be resolved"
check "2>&1 does not hide a later -n"       "git commit -m x 2>&1 -n"          "$SOLO" DENY "\`-n\`"
check "&>out does not hide a later -n"      "git commit -m x &>/dev/null -n"   "$SOLO" DENY "\`-n\`"
check "unresolved GIT_DIR fails closed"     "GIT_DIR=\$(echo $WT/.git) git stash pop" "$SOLO" DENY "could not resolve"
check "multiline \$((1<<2 is not a heredoc" $'echo $((1<<2\n))\ngit stash pop\n2' "$WT" DENY "linked worktree"
check "leading redirect before git"         ">out git commit -n -m x"          "$SOLO" DENY "\`-n\`"
check "leading fd redirect before stash"    "2>/dev/null git stash pop"        "$WT" DENY "linked worktree"
check "\$END heredoc still runs its \$(...)"  $'cat <<$END\n$(git commit -n -m x)\n$END' "$SOLO" DENY "\`-n\`"
# --- background lists, failed cd/redirections, export -n
check "background cd leaves the shell put"  "cd $SOLO & git stash pop"         "$WT" DENY "linked worktree"
check "a background list keeps its own cd"  "cd $WT && git stash pop &"        "$SOLO" DENY "linked worktree"
check "failed cd stays in the worktree"     "cd $T/no-such-dir; git stash pop" "$WT" DENY "working directory is unknown"
check "failed redirection takes the || path" "true >$T/no-such-dir/x || cd $WT; git stash pop" "$SOLO" DENY "working directory is unknown"
check "export after export -n exports again" "export -n GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"; export GIT_CONFIG_PARAMETERS; git commit -m x" "$SOLO" DENY "GIT_CONFIG_PARAMETERS"
# --- hooks left on: allowed
check "false && skips the assignment"       "F=; false && F=-n; git commit -m x \$F" "$SOLO" ALLOW
check "env -C does not move later commands" "env -C $WT true; git stash pop"   "$SOLO" ALLOW
check "unset drops an exported override"    "export GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"; unset GIT_CONFIG_PARAMETERS; git commit -m x" "$SOLO" ALLOW
check "unset drops a shell variable"        "F=-n; unset F; git commit -m x \$F" "$SOLO" ALLOW
check "\$END heredoc body is data"           $'cat <<$END\ngit commit -n -m x\n$END' "$SOLO" ALLOW
check "unresolved GIT_DIR, stash list"      "GIT_DIR=\$(echo x) git stash list" "$SOLO" ALLOW
check "2>&1 with hooks on"                  "git commit -m x 2>&1"             "$SOLO" ALLOW
check "eval with hooks on"                  "cmd='git commit'; eval \"\$cmd -m x\"" "$SOLO" ALLOW
check "quoted > inside a message"           "git commit -m 'a>b' -m c"         "$SOLO" ALLOW
check "fd redirect stays a redirect"        "git commit -m x 2>/dev/null"     "$SOLO" ALLOW
check "digit heredoc delimiter"             $'cat > n.txt <<123\ngit stash pop\n123\nls' "$WT" ALLOW
check "quoted delimiter keeps EO\\<nl>F as data" $'cat <<\'EOF\'\nEO\\\nF\ngit stash pop\nEOF' "$WT" ALLOW
check "subshell export does not leak out"   "(export GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"); git commit -m x" "$SOLO" ALLOW
check "stash list action from a variable"   "S=stash; A=list; git \"\$S\" \"\$A\"" "$WT" ALLOW
check "escaped \\\$ in a scoped config value" "GIT_CONFIG_PARAMETERS=\"'commit.template'='/tmp/\\\$NOPE_UNSET_VAR'\" git commit -m x" "$SOLO" ALLOW
check "oversized GIT_CONFIG_KEY index"      "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=color.ui GIT_CONFIG_VALUE_0=auto GIT_CONFIG_KEY_$(python3 -c 'print("1"*5000)')=core.hooksPath git commit -m x" "$SOLO" ALLOW
check "background cd does not move the shell" "cd $WT & git stash pop"         "$SOLO" ALLOW
check "cd into a solo checkout still allows" "cd $SOLO; git stash pop"         "$WT" ALLOW
check "export -n unexports an override"     "export GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"; export -n GIT_CONFIG_PARAMETERS; git commit -m x" "$SOLO" ALLOW
check "heredoc delimiter may start with ."  $'cat <<.EOF\ngit stash pop\n.EOF' "$WT" ALLOW
check "plain commit"                        "git commit -m wip"               "$SOLO" ALLOW
check "commit -am"                          "git commit -am wip"              "$SOLO" ALLOW
check "message that is -n"                  "git commit -m -n"                "$SOLO" ALLOW
check "message that is --no-verify"         "git commit -m --no-verify"       "$SOLO" ALLOW
check "message mentions --no-verify"        "git commit -m \"never use --no-verify\"" "$SOLO" ALLOW
check "attached message with n"             "git commit -mnope"               "$SOLO" ALLOW
check "-F file then -n path"                "git commit -F -n"                "$SOLO" ALLOW
check "--verify after --no-verify wins"     "git commit --no-verify --verify -m x" "$SOLO" ALLOW
check "am -s alone"                         "git am -s series.mbox"           "$WT" ALLOW
check "am -p -n (value of -p)"              "git am -p -n"                    "$WT" ALLOW
check "message variable mentioning -n"     "M=-n; git commit -m \"\$M\""   "$SOLO" ALLOW
check "quoted message var stays one word"   "M='x --no-verify'; git commit -m \"\$M\"" "$SOLO" ALLOW
check "quoted positional var is one word"   "P='a -n'; git commit -m x \"\$P\"" "$SOLO" ALLOW
check "-n then --verify wins"               "git commit -n --verify -m x"     "$SOLO" ALLOW
check "-c \${CFG:-default}, CFG set"        "CFG=color.ui=auto; git -c \"\${CFG:-core.hooksPath=/dev/null}\" commit -m x" "$SOLO" ALLOW
check "unquoted empty var vanishes"         "E=; git commit -m \$E x"         "$SOLO" ALLOW
check "unset variable in a message"         "git commit -m \"cost \$NOPE_UNSET_VAR\"" "$SOLO" ALLOW
check "quoted unset var stays one word"     "git commit --no-verify -m \"\$NOPE_UNSET_VAR\" --verify" "$SOLO" ALLOW
check "non-hooked subcommand from a variable" "SUB=status; git \"\$SUB\" --no-verify" "$SOLO" ALLOW
check "unset var as a plain message"        "git commit -m \$NOPE_UNSET_VAR"   "$SOLO" ALLOW
check "merge -n is --no-stat"               "git merge -n main"               "$WT" ALLOW
check "push -n is --dry-run"                "git push -n origin HEAD"         "$WT" ALLOW
check "rebase -m is --merge"                "git rebase -m main"              "$WT" ALLOW
check "other -c config on commit"           "git -c commit.gpgsign=false commit -m x" "$SOLO" ALLOW
check "hooksPath on a non-hooked command"   "git -c core.hooksPath=/dev/null status" "$SOLO" ALLOW
check "harmless -c from a split variable"  "OPTS='-c color.ui=auto'; git \$OPTS commit -m x" "$SOLO" ALLOW
check "bash -lc hooked commit"              "bash -lc 'git commit -m x'"       "$SOLO" ALLOW
check "after --, -n is a path"              "git commit -m x -- -n"           "$SOLO" ALLOW
check "unquoted \$(...) as the message"     "git commit -m \$(date +%s)"      "$SOLO" ALLOW
check "quoted heredoc message"              $'git commit -m "$(cat <<\'EOF\'\nnever --no-verify, never -n\nEOF\n)"' "$SOLO" ALLOW
check "grep for --no-verify"                "grep -rn 'git commit --no-verify' ." "$SOLO" ALLOW
check "log --no-verify is not hooked"       "git log --format=%H -n 3"        "$SOLO" ALLOW
check "no git anywhere"                     "ls -la && echo done"             "$WT" ALLOW
check "shell-local var not in bash -c"      "F=-n; bash -c 'git commit -m x \$F'" "$SOLO" ALLOW
check "hooksPath only in a config value"    "export GIT_CONFIG_PARAMETERS=\"'commit.template'='/tmp/core.hooksPath'\"; git commit -m x" "$SOLO" ALLOW
check "single-quoted \$F is a literal path" "F=-n; git commit -m x --only '\$F'" "$SOLO" ALLOW
check "escaped \\\$F is a literal path"     "F=-n; git commit -m x --only \\\$F" "$SOLO" ALLOW
check "-c known key, substituted value"     "git -c user.name=\"\$(id -un)\" commit -m x" "$SOLO" ALLOW
check "heredoc ) inside \$(...) is data"    $'x=$(cat <<\'EOF\'\n)\ngit commit -n -m x\nEOF\n)\nls' "$SOLO" ALLOW
check "stale GIT_CONFIG_KEY_0, count 0"     "GIT_CONFIG_COUNT=0 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x" "$SOLO" ALLOW
check "GIT_CONFIG_KEY_0 without a count"    "GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x" "$SOLO" ALLOW
check "nbsp in an unquoted message var"     $'M=\'x --no-verify\'; git commit -m $M' "$SOLO" ALLOW
check "shell-local GIT_CONFIG_KEY_0 stays out of git" "GIT_CONFIG_COUNT=1; GIT_CONFIG_KEY_0=core.hooksPath; GIT_CONFIG_VALUE_0=/dev/null; git commit -m x" "$SOLO" ALLOW
check "stale GIT_CONFIG_KEY_0, empty count" "GIT_CONFIG_COUNT= GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x" "$SOLO" ALLOW
check "eval cd carries to a later stash"    "eval 'cd $SOLO'; git stash pop"  "$WT" ALLOW
check "eval prefix assignment does not persist" "F=--no-verify eval 'true'; git commit -m x \$F" "$SOLO" ALLOW
check "-c operand split, hooks on"          "CFG='color.ui=auto commit'; git -c \$CFG -m x" "$SOLO" ALLOW
check "quoted default stays one message"    "git commit -m \${NOPE_UNSET_VAR:-'message --no-verify'}" "$SOLO" ALLOW
check "double-quoted default stays one message" "git commit -m \${NOPE_UNSET_VAR:-\"message -n\"}" "$SOLO" ALLOW
check "quoted \$(...) message, hooks on"     "git commit -m \"\$(echo wip)\""  "$SOLO" ALLOW
check "comment ) in \$(...) closes nothing"  $'x=$(echo a # ); git commit -n -m x\n)' "$SOLO" ALLOW
check "quoted heredoc \$(...) is data"       $'cat <<\'EOF\'\n$(git stash pop)\nEOF' "$WT" ALLOW
check "backslash delimiter \$(...) is data"  $'cat <<\\EOF\n$(git stash pop)\nEOF' "$WT" ALLOW
check "partly quoted delimiter \$(...) is data" $'cat <<E"OF"\n$(git stash pop)\nEOF\nls' "$WT" ALLOW
check "unquoted heredoc plain text is data" $'cat <<EOF\ngit stash pop\nEOF' "$WT" ALLOW
check "escaped \\\$(...) in a heredoc is data" $'cat <<EOF\n\\$(git stash pop)\nEOF' "$WT" ALLOW
check "redirect to a file named -n"         "git commit -m x > -n"            "$SOLO" ALLOW
check "attached redirect to -n"             "git commit -m x 2>-n"            "$SOLO" ALLOW
check "stdin from a file named -n"          "git commit -F - < -n"            "$SOLO" ALLOW
check "leading-zero GIT_CONFIG_KEY_00 is ignored" "GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=color.ui GIT_CONFIG_VALUE_0=auto GIT_CONFIG_KEY_00=core.hooksPath GIT_CONFIG_VALUE_00=/dev/null git commit -m x" "$SOLO" ALLOW
check "eval restores an exported name's export" "export F=-n; F=\$NOPE_UNSET_VAR eval 'F=y'; bash -c 'git commit -m x \$F'" "$SOLO" DENY "\`-n\`"
check "export before assign reaches bash -c" "export F; F=-n; bash -c 'git commit -m x \$F'" "$SOLO" DENY "\`-n\`"
check "export before assign reaches git"    "export GIT_CONFIG_PARAMETERS; GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\"; git commit -m x" "$SOLO" DENY "GIT_CONFIG_PARAMETERS"
check "unset clears a pending export"       "export F; unset F; F=-n; bash -c 'git commit -m x \$F'" "$SOLO" ALLOW
check "pipeline export does not leak out"   "export GIT_CONFIG_PARAMETERS=\"'core.hooksPath=/dev/null'\" | cat; git commit -m x" "$SOLO" ALLOW
check "pipeline cd does not leak out"       "cd $SOLO | cat; git stash pop"   "$WT" DENY "linked worktree"
check "stash in a first pipeline stage"     "git stash pop | cat"             "$WT" DENY "linked worktree"
check "here-string does not hide the next line" $'cat <<< EOF\ngit stash pop'  "$WT" DENY "linked worktree"
check "here-string in \$(...) keeps scanning" $'x=$(cat <<< EOF\n)\ngit stash pop' "$WT" DENY "linked worktree"
check "eval cd that may run keeps both dirs" "eval 'ls && cd $SOLO'; git stash pop" "$WT" DENY "working directory is unknown"
check "rebase -x runs an unhooked commit"   "git rebase -x 'git commit --amend --no-edit --no-verify' main" "$SOLO" DENY "skips the repo's hooks"
check "rebase --exec= runs an unhooked commit" "git rebase --exec='git commit --amend -n --no-edit' main" "$SOLO" DENY "\`-n\`"
check "rebase -x runs a stash"              "git rebase -x 'git stash pop' main" "$WT" DENY "linked worktree"
check "rebase -x stash runs in the -C repo"  "git -C $WT rebase -x 'git stash pop' main" "$SOLO" DENY "linked worktree"
check "rebase -x stash, -C from a variable"   "OPTS='-C $WT'; git \$OPTS rebase -x 'git stash pop' main" "$SOLO" DENY "linked worktree"
check "rebase -x stash in a standalone -C repo" "git -C $SOLO rebase -x 'git stash pop' main" "$WT" ALLOW
check "rebase -x running the tests"         "git rebase -x 'make test' main"  "$SOLO" ALLOW
check "rebase -ix cluster"                  "git rebase -ix 'git commit --amend --no-edit --no-verify' main" "$SOLO" DENY "skips the repo's hooks"
check "rebase -ix with the command attached" "git rebase -ix'git commit --amend --no-edit -n' main" "$SOLO" DENY "\`-n\`"
check "rebase --ex abbreviation"            "git rebase --ex 'git commit --amend --no-edit --no-verify' main" "$SOLO" DENY "skips the repo's hooks"
check "rebase -x body from a set variable"  "X='git commit --amend --no-edit -n'; git rebase -x \"\$X\" main" "$SOLO" DENY "\`-n\`"
check "rebase -s value is not a cluster's x" "git rebase -s ort -Xours main"   "$SOLO" ALLOW
check "huge GIT_CONFIG_COUNT counts every key" "GIT_CONFIG_COUNT=$(printf '0%.0s' {1..5000})1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x" "$SOLO" DENY "core.hooksPath"
check "unresolved GIT_DIR, rebase -x unhooked commit" "GIT_DIR=\$(echo .git) git rebase -x 'git commit --amend --no-edit --no-verify' main" "$SOLO" DENY "skips the repo's hooks"
check "unresolved GIT_DIR, bash -c unhooked commit" "GIT_DIR=\$(echo .git) bash -c 'git commit --no-verify -m x'" "$SOLO" DENY "skips the repo's hooks"
check "unresolved GIT_DIR, eval unhooked commit" "GIT_DIR=\$(echo .git) eval 'git commit --no-verify -m x'" "$SOLO" DENY "skips the repo's hooks"
check "unresolved GIT_DIR, bash -c hooked commit" "GIT_DIR=\$(echo .git) bash -c 'git status && git commit -m x'" "$SOLO" ALLOW
check "unresolved GIT_DIR, bash -c other git command" "GIT_DIR=\$(echo .git) bash -c 'git co main'" "$SOLO" ALLOW
check "unresolved GIT_DIR, GIT_CONFIG_KEY_0 hooksPath" "GIT_DIR=\$(echo .git) GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.hooksPath GIT_CONFIG_VALUE_0=/dev/null git commit -m x" "$SOLO" DENY "core.hooksPath"
check "unresolved GIT_DIR, hooked commit"   "GIT_DIR=\$(echo .git) git commit -m x" "$SOLO" ALLOW

echo "pass=$pass fail=$fail"
[ "$fail" -eq 0 ]
