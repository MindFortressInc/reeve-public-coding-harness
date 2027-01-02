#!/bin/bash
# Tests for bash-stdin-guard.py -- run: bash hooks/bash-stdin-guard.test.sh
HOOK="$(cd "$(dirname "$0")" && pwd)/bash-stdin-guard.py"
pass=0; fail=0

# $1 name, $2 stdin json, $3 expect: GUARD or EMPTY
check() {
  out=$(printf '%s' "$2" | python3 "$HOOK")
  case "$3" in
    EMPTY) [ -z "$out" ] && { pass=$((pass+1)); return; } ;;
    GUARD) echo "$out" | python3 -c '
import json,sys
d=json.load(sys.stdin)
c=d["hookSpecificOutput"]["updatedInput"]["command"]
assert c.startswith("exec < /dev/null\n"), c[:60]
' 2>/dev/null && { pass=$((pass+1)); return; } ;;
  esac
  fail=$((fail+1)); echo "FAIL: $1"; echo "  got: ${out:-<empty>}"
}

j() { python3 -c 'import json,sys; print(json.dumps({"tool_name":sys.argv[1],"tool_input":json.loads(sys.argv[2])}))' "$1" "$2"; }

check "heredoc gets guard"        "$(j Bash '{"command":"cat <<EOF\nhi\nEOF\njq -r ."}')"            GUARD
check "quoted heredoc delimiter"  "$(j Bash '{"command":"python3 - <<'"'"'PY'"'"'\nprint(1)\nPY"}')"  GUARD
check "dash heredoc <<-"          "$(j Bash '{"command":"cat <<-EOF\n\thi\nEOF"}')"                   GUARD
check "backslash heredoc <<\\EOF" "$(j Bash '{"command":"cat <<\\EOF\nhi\nEOF"}')"                    GUARD
check "plain command untouched"   "$(j Bash '{"command":"ls -la /tmp"}')"                             EMPTY
check "herestring <<< untouched"  "$(j Bash '{"command":"jq . <<< \"{}\""}')"                         EMPTY
check "bit shift not a heredoc"   "$(j Bash '{"command":"echo $((1 << 3))"}')"                        EMPTY
# The CLI's xSt() also returns false here, so the CLI appends `< /dev/null` itself.
check "bit shift + heredoc: CLI guards" "$(j Bash '{"command":"echo $((1 << 3))\ncat <<EOF\nhi\nEOF"}')" EMPTY
check "already guarded is no-op"  "$(j Bash '{"command":"exec < /dev/null\ncat <<EOF\nhi\nEOF"}')"    EMPTY
check "non-Bash tool ignored"     "$(j Read '{"command":"cat <<EOF\nhi\nEOF"}')"                      EMPTY

# other input keys must survive into updatedInput
out=$(j Bash '{"command":"cat <<EOF\nx\nEOF","description":"d","timeout":5000,"run_in_background":true}' | python3 "$HOOK")
if echo "$out" | python3 -c '
import json,sys
u=json.load(sys.stdin)["hookSpecificOutput"]["updatedInput"]
assert u["description"]=="d" and u["timeout"]==5000 and u["run_in_background"] is True, u
'; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: preserves sibling input keys"; fi

# ---- `$VAR:<path>` under zsh is denied with the braced command ----

# The hook checks a shell is executable, so give it ones that exist on any runner.
SHELLS=$(mktemp -d); trap 'rm -rf "$SHELLS"' EXIT
mkdir "$SHELLS/zsh-fan"
for s in zsh bash zsh-fan/bash; do printf '#!/bin/sh\n' >"$SHELLS/$s"; chmod +x "$SHELLS/$s"; done
ZSH="$SHELLS/zsh"; BASH_="$SHELLS/bash"

command_json() { python3 -c 'import json,sys; print(json.dumps({"tool_name":"Bash","tool_input":{"command":sys.argv[1]}}))' "$1"; }

# $1 name, $2 command, $3 corrected command or EMPTY when it must be allowed, $4 tool shell
check_modifier() {
  out=$(command_json "$2" | env -u CLAUDE_CODE_SHELL SHELL="${4:-$ZSH}" python3 "$HOOK" 2>&1); rc=$?
  if [ "$rc" -ne 0 ]; then
    :
  elif [ "$3" = EMPTY ]; then
    case "$out" in *permissionDecision*) ;; *) pass=$((pass+1)); return ;; esac
  elif printf '%s' "$out" | EXPECT="$3" python3 -c '
import json,os,sys
h=json.load(sys.stdin)["hookSpecificOutput"]
assert h["permissionDecision"]=="deny", h
assert h["permissionDecisionReason"].endswith("Corrected command:\n"+os.environ["EXPECT"]), h
assert "updatedInput" not in h, h
' 2>/dev/null; then pass=$((pass+1)); return; fi
  fail=$((fail+1)); echo "FAIL: $1"; echo "  rc=$rc got: ${out:-<empty>}"
}

# Denied, with the exact fix.
check_modifier "bare rev:path"        'git show $SHA:tests/x'           'git show ${SHA}:tests/x'
check_modifier "double quoted"        'git show "$S:api/x.py"'          'git show "${S}:api/x.py"'
check_modifier "every hit is fixed"   'diff <(git show $A:src/x) <(git show $B:tests/x)' 'diff <(git show ${A}:src/x) <(git show ${B}:tests/x)'
check_modifier "inside cmdsub"        'echo "$(git show $S:tests/x)"'   'echo "$(git show ${S}:tests/x)"'
check_modifier "positional"           'git show $1:tests/x'             'git show ${1}:tests/x'
check_modifier "not just git"         'chown $USER:staff f'             'chown ${USER}:staff f'
check_modifier "dashed path"          'git show $S:e-2/x'               'git show ${S}:e-2/x'
check_modifier "dotted path"          'git show $S:tests.py'            'git show ${S}:tests.py'
check_modifier "unquoted heredoc body expands" $'cat <<EOF\n$S:tests/x\nEOF'  $'cat <<EOF\n${S}:tests/x\nEOF'
check_modifier "code after a quoted heredoc"   $'cat <<\'EOF\'\nDon\'t\nEOF\ngit show $S:tests/x' $'cat <<\'EOF\'\nDon\'t\nEOF\ngit show ${S}:tests/x'
check_modifier "code after a commit body"      $'git commit -m "$(cat <<\'EOF\'\nDon\'t\nEOF\n)" && git show $S:hooks/y' $'git commit -m "$(cat <<\'EOF\'\nDon\'t\nEOF\n)" && git show ${S}:hooks/y'
check_modifier "code after <<- closes"         $'cat <<-EOF\n\tx\n\tEOF\ngit show $S:tests/x' $'cat <<-EOF\n\tx\n\tEOF\ngit show ${S}:tests/x'
check_modifier "code after a herestring"       $'jq . <<< "{}"\ngit show $S:tests/x' $'jq . <<< "{}"\ngit show ${S}:tests/x'
check_modifier "code after a closed quote"     'echo "a" && git show $S:tests/x'    'echo "a" && git show ${S}:tests/x'
check_modifier "code after an ansi-c escape"   "x=\$'a\\'b'; git show \$S:tests/x"  "x=\$'a\\'b'; git show \${S}:tests/x"
check_modifier "dq resumes after a cmdsub"     'echo "$(date) $S:tests/x"'          'echo "$(date) ${S}:tests/x"'
check_modifier "shift, then code"     $'echo "$((a << b))"\ngit show $S:tests/x' $'echo "$((a << b))"\ngit show ${S}:tests/x'

check_modifier "dq resumes after backticks"   'echo "`date` $S:tests/x"'           'echo "`date` ${S}:tests/x"'
check_modifier "a hash inside a word"          'echo a#b; git show $S:tests/x'      'echo a#b; git show ${S}:tests/x'
check_modifier "dollar hash is no comment"     'echo $#; git show $S:tests/x'       'echo $#; git show ${S}:tests/x'
check_modifier "code on the line after a comment" $'# note\ngit show $S:tests/x'    $'# note\ngit show ${S}:tests/x'
check_modifier "only code after a <<- body"    $'cat <<-\'EOF\'\n\t$S:tests/x\n\tEOF\ngit show $S:tests/y' $'cat <<-\'EOF\'\n\t$S:tests/x\n\tEOF\ngit show ${S}:tests/y'

# Allowed: literal text.
check_modifier "already braced"       'git show ${SHA}:tests/x'         EMPTY
check_modifier "single quotes"        "grep '\$S:tests/x' f"            EMPTY
check_modifier "cmdsub single quotes" "echo \"\$(echo '\$S:tests/x')\"" EMPTY
check_modifier "literal after a cmdsub" "echo \"\$(date)\" '\$S:tests/x'" EMPTY
check_modifier "ansi-c quotes"        "x=\$'\$S:tests/x'"               EMPTY
check_modifier "escaped dollar"       'echo \$S:tests/x'                EMPTY
check_modifier "comment"              '# git show $S:tests/x'           EMPTY
check_modifier "trailing comment"     'ls # git show $S:tests/x'        EMPTY
check_modifier "quoted heredoc body"  $'python3 - <<\'PY\'\nprint("$S:tests/x")\nPY' EMPTY
check_modifier "dquoted delimiter"    $'cat <<"EOF"\n$S:tests/x\nEOF'   EMPTY
check_modifier "escaped delimiter"    $'cat <<\\EOF\n$S:tests/x\nEOF'   EMPTY
check_modifier "hyphenated delimiter" $'cat <<\'A-B\'\n$S:tests/x\nA-B' EMPTY
check_modifier "two heredocs"         $'cat <<\'A\' <<\'B\'\n$S:tests/x\nA\n$S:tests/y\nB' EMPTY
check_modifier "<<- quoted body"      $'cat <<-\'EOF\'\n\t$S:tests/x\n\tEOF' EMPTY
check_modifier "a tabbed line does not close <<" $'cat <<\'EOF\'\n\tEOF\n$S:tests/x\nEOF' EMPTY
check_modifier "dq shift, then quoted heredoc" $'echo "$((a << b))"\ncat <<\'EOF\'\n$S:tests/x\nEOF' EMPTY
check_modifier "backticks in double quotes"  "echo \"\`printf %s '\$S:tests/x'\`\"" EMPTY
check_modifier "comment on the heredoc line" $'cat <<\'EOF\' # note\n$S:tests/x\nEOF' EMPTY
check_modifier "escape in unquoted body" $'cat <<EOF\n\\$S:tests/x\nEOF' EMPTY
check_modifier "shift, then quoted heredoc"  $'echo $((a << b))\ncat <<\'EOF\'\n$S:tests/x\nEOF' EMPTY
check_modifier "arithmetic command shift"    $'(( c = a << b ))\necho \'$S:tests/x\'' EMPTY
check_modifier "pid then text"        'echo $$S:tests/x'                EMPTY

# Allowed: a real modifier, which bracing would change.
check_modifier "real modifier"        'echo $f:t'                       EMPTY
check_modifier "modifier chain"       'echo "$f:t:r"'                   EMPTY
check_modifier "modifier then dir"    'echo $f:h/other'                 EMPTY
check_modifier "modifier then ext"    'echo $f:r.jpg'                   EMPTY
check_modifier "substitution"         'echo $f:s/a/b/'                  EMPTY
check_modifier "global substitution"  'echo $f:gs/a/b/'                 EMPTY

# Allowed: not a modifier at all.
check_modifier "non-modifier letter"  'git show $S:docs/x'              EMPTY
check_modifier "PATH append"          'PATH=$PATH:/usr/bin ls'          EMPTY
# `:W` takes a delimiter, so `[fgw]` before it is left undetected by design.
check_modifier "f before W"           'git show $B:fWork/x'             EMPTY
check_modifier "g before W"           'git show $B:gWork/x'             EMPTY

# Which shell the CLI would pick.
check_modifier "bash tool shell"      'git show $SHA:tests/x'           EMPTY "$BASH_"
check_modifier "bash under a zsh-named dir" 'git show $SHA:tests/x'     EMPTY "$SHELLS/zsh-fan/bash"

pick() { command_json 'git show $S:tests/x' | env -u CLAUDE_CODE_SHELL "$@" python3 "$HOOK"; }
assert_pick() {
  case "$2:$(pick "${@:3}")" in
    deny:*'"deny"'*|allow:) pass=$((pass+1)) ;;
    *) fail=$((fail+1)); echo "FAIL: shell pick: $1" ;;
  esac
}
assert_pick "override beats SHELL (bash)" allow CLAUDE_CODE_SHELL="$BASH_" SHELL="$ZSH"
assert_pick "override beats SHELL (zsh)"  deny  CLAUDE_CODE_SHELL="$ZSH" SHELL="$BASH_"
assert_pick "a dead override is skipped"  allow CLAUDE_CODE_SHELL=/nonexistent/zsh SHELL="$BASH_"
assert_pick "other shells are skipped"    allow CLAUDE_CODE_SHELL=/bin/fish SHELL="$BASH_"
assert_pick "fallback finds zsh on PATH"  deny  SHELL=/bin/sh PATH="$SHELLS:$(dirname "$(command -v python3)")"
# Needs a PATH holding python3 but not zsh, which a runner with both in one directory can't give.
if [ ! -x "$(dirname "$(command -v python3)")/zsh" ]; then
  assert_pick "fallback without zsh"      allow SHELL=/bin/sh PATH="$(dirname "$(command -v python3)")"
fi

# The stdin rewrite still fires on a heredoc that the scan clears, `$` and all.
out=$(command_json $'cat <<\'EOF\'\n$S:tests/x\nEOF' | env -u CLAUDE_CODE_SHELL SHELL="$ZSH" python3 "$HOOK")
case "$out" in *'exec < /dev/null'*) pass=$((pass+1)) ;; *) fail=$((fail+1)); echo "FAIL: stdin guard lost on a clean heredoc"; echo "  got: ${out:-<empty>}" ;; esac

# A deny must not be shadowed by the stdin rewrite on a heredoc command.
check_modifier "deny beats the rewrite" $'cat <<EOF\nhi\nEOF\ngit show $S:tests/x' $'cat <<EOF\nhi\nEOF\ngit show ${S}:tests/x'

# What the session reads: one deny per variable shape, each fix named once.
reason() { command_json "$1" | env -u CLAUDE_CODE_SHELL SHELL="$ZSH" python3 "$HOOK" | python3 -c 'import json,sys; print(json.load(sys.stdin)["hookSpecificOutput"]["permissionDecisionReason"])'; }
r=$(reason 'git show $A:src/x; git show $A:src/x; git show $B:tests/y')
if [ "$(printf '%s\n' "$r" | head -1 | grep -o '${A}:src/x' | wc -l | tr -d ' ')" = 1 ] && printf '%s' "$r" | grep -qF '${B}:tests/y' && printf '%s' "$r" | grep -qF '`${A:h}`'; then
  pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: deny wording"; echo "  got: $r"; fi

r=$(reason 'git show $S:te-st.py')
if printf '%s' "$r" | grep -qF 'Brace it: ${S}:te-st.py.'; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: fix names the whole path"; echo "  got: $r"; fi

# A long command drops the full echo but still names every fix.
r=$(reason "$(python3 -c 'print("git show $A:src/x; git show $B:tests/y; echo " + "z" * 2100)')")
if printf '%s' "$r" | grep -qF '${A}:src/x' && printf '%s' "$r" | grep -qF '${B}:tests/y' && ! printf '%s' "$r" | grep -q 'Corrected command'; then
  pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: long command fixes"; fi

# Keep the table honest: the verdict must match what real zsh does to the value,
# and the corrected form must be what restores it.  No `:W` token whose expansion
# varies between runs belongs here: real zsh printed either the literal or stray
# bytes for `$B:wWeb/x`, and `$B:Web/x` is stray bytes nearly every run.
# `$B:fWork/x` and `$B:gWork/x` are the same class: `W` takes `o` as
# its delimiter, finds no closing one and reads past the string, so the result
# follows the process's memory layout.  The environment shapes that layout, which
# is why one SHA failed these rows on hosted macOS push runs and passed on its PR run.
# Their hook verdict is pinned below without asking zsh.
if command -v zsh >/dev/null 2>&1; then
  for path in tests/x src/x api/x hooks/x lib/x e2e/x run/x util/x cmd/x query/x AGENTS.md Pods/x Queries/x \
              frontend/x features/x web/x \
              docs/x packages/x bin/x github/x workflows/x jobs/x models/x .github/x README.md; do
    if [ "$(zsh -f -c "B=abc; print -r -- \"\$B:$path\"" 2>/dev/null)" = "abc:$path" ]; then want=EMPTY; else want="git show \${B}:$path"; fi
    check_modifier "matches zsh: $path" "git show \$B:$path" "$want"
    got=$(zsh -f -c "B=abc; print -r -- \"\${B}:$path\"")
    if [ "$got" = "abc:$path" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: braced $path got $got"; fi
  done
  # Bracing still restores the delimiter-taking shapes; only the unbraced expansion varies.
  for path in fWork/x gWork/x; do
    got=$(zsh -f -c "B=abc; print -r -- \"\${B}:$path\"")
    if [ "$got" = "abc:$path" ]; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: braced $path got $got"; fi
  done
else
  echo "note: zsh not installed, the table check did not run"
fi

# ---- an unquoted `=word` under zsh is denied with the escaped command ----

# Denied, with the exact fix.
check_modifier "divider"                'echo ===== hi; echo next'           'echo \===== hi; echo next'
check_modifier "every divider"          'echo ===; echo ==== x'              'echo \===; echo \==== x'
check_modifier "word after the first"   'echo -- ===CR'                      'echo -- \===CR'
check_modifier "unknown command name"   'printf "%s\n" =nosuchcmd17518'      'printf "%s\n" \=nosuchcmd17518'
check_modifier "single-bracket test"    '[ "$a" == b ] && echo y'            '[ "$a" \== b ] && echo y'
check_modifier "assignment value"       'SEP=====; echo "$SEP"'              'SEP=\====; echo "$SEP"'
check_modifier "after a pipe"           'echo a|==b'                         'echo a|\==b'
check_modifier "inside a cmdsub"        'echo "$(echo ====)"'                'echo "$(echo \====)"'
check_modifier "inside backticks"       'echo `echo ====`'                   'echo `echo \====`'
check_modifier "case pattern"           'case $x in =*) echo m;; esac'       'case $x in \=*) echo m;; esac'
check_modifier "after a quoted heredoc" $'cat <<\'EOF\'\n=====\nEOF\necho ====' $'cat <<\'EOF\'\n=====\nEOF\necho \\===='
check_modifier "both rules in one"      'git show $S:tests/x; echo ===='     'git show ${S}:tests/x; echo \===='

# Allowed: quoted, mid-word, an operator, or a real command lookup.
check_modifier "double quoted"          'echo "=====" hi'                    EMPTY
check_modifier "single quoted"          "echo '=====' hi"                    EMPTY
check_modifier "escaped"                'echo \===== hi'                     EMPTY
check_modifier "dq after a cmdsub"      'echo "$(date) ====="'               EMPTY
check_modifier "quote then equals"      "echo 'a'==b"                        EMPTY
check_modifier "mid-word"               'echo a=b --x==y'                    EMPTY
check_modifier "pin is not an assignment" 'pip install pytest==9.2.0 x==1'   EMPTY
check_modifier "divider in a loop body" 'for p in 1; do echo ======; done'   'for p in 1; do echo \======; done'
check_modifier "assignment after a separator" 'cd /; SEP=====; echo "$SEP"' 'cd /; SEP=\====; echo "$SEP"'
check_modifier "assignment after do"    'for r in a; do SEP=====; done'      'for r in a; do SEP=\====; done'
# a keyword that is itself an argument does not start a command.
check_modifier "keyword as an argument" 'echo do X==y; echo ! then K==v'     EMPTY
check_modifier "negated assignment"     'true && ! X==y'                     'true && ! X=\=y'
# an assignment after an assignment is still one.
check_modifier "assignment after an assignment" 'A=1 B="x" SEP=====; echo "$SEP"' 'A=1 B="x" SEP=\====; echo "$SEP"'
check_modifier "pin after an assignment-shaped arg" 'pip install A=1 x==1' EMPTY
check_modifier "bare equals"            'test a = b; echo = x'               EMPTY
check_modifier "double-bracket test"    '[[ $a == b ]] && echo y'            EMPTY
check_modifier "regex match"            '[[ $a =~ ^x ]] && echo y'           EMPTY
check_modifier "arithmetic"             'echo $(( a == 1 )); (( b == 2 ))'   EMPTY
check_modifier "char class in a test"   '[[ $x == [[:digit:]] || $x == y ]] && echo y' EMPTY
check_modifier "nested arithmetic"      '(( $((1)) == 1 )) && echo y'        EMPTY
check_modifier "test in backticks"      'echo `[[ a == a ]] && echo y`'      EMPTY
check_modifier "escaped break"          'echo a\ ==b \(==c'                  EMPTY
check_modifier "divider after a test"   '[[ -n $x ]] && echo ===='           '[[ -n $x ]] && echo \===='
check_modifier "unclosed test, then divider" '[[ -n $x; echo ===='          '[[ -n $x; echo \===='
check_modifier "comment"                'ls # ====='                         EMPTY
check_modifier "unquoted heredoc body"  $'cat <<EOF\n=====\nEOF'             EMPTY
check_modifier "quoted heredoc body"    $'cat <<\'EOF\'\n=====\nEOF'         EMPTY
check_modifier "real command lookup"    'echo =python3'                      EMPTY
check_modifier "bash tool shell"        'echo ===== hi'                      EMPTY "$BASH_"

r=$(reason 'echo ===== hi')
if printf '%s' "$r" | grep -qF '`==== not found`' && printf '%s' "$r" | grep -qF '`\=====`'; then
  pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: equals deny wording"; echo "  got: $r"; fi

# A version pin's `>=`: `\=` would redirect into a file named `=1.0`, so no corrected
# command is offered; the fix is quoting the whole argument.
# a redirection touching the word: escaped, the command would write a file it never wrote in zsh.
for c in 'echo a >==x' 'pip install foo >=1.0' 'for f in a b; do echo ==> $f; done' 'if [ 3 >=5 ]; then echo y; fi'; do
  r=$(reason "$c")
  case "$r" in *"Corrected command"*) fail=$((fail+1)); echo "FAIL: corrected into a redirection: $c" ;;
    *"still redirects"*) pass=$((pass+1)) ;; *) fail=$((fail+1)); echo "FAIL: not denied: $c" ;; esac
done
r=$(reason 'pip install foo>=1.0; echo ===== hi')
if printf '%s' "$r" | grep -qF "\`'foo>=1.0'\`" && printf '%s' "$r" | grep -qF '`\=====`' && ! printf '%s' "$r" | grep -q 'Corrected command'; then
  pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: redirect before an equals word"; echo "  got: $r"; fi

# Keep the rule honest against real zsh: each denied command aborts, each fix runs.
if command -v zsh >/dev/null 2>&1; then
  for c in 'echo ===== hi' 'echo -- ===CR' '[ a == a ]' 'SEP=====' 'A=1 SEP=====' 'echo a >"$SHELLS/out" ==x'; do
    fixed=$(command_json "$c" | env -u CLAUDE_CODE_SHELL SHELL="$ZSH" python3 "$HOOK" | python3 -c 'import json,sys; print(json.load(sys.stdin)["hookSpecificOutput"]["permissionDecisionReason"].split("Corrected command:\n")[1])')
    if ! SHELLS="$SHELLS" zsh -f -c "$c" >/dev/null 2>&1 && SHELLS="$SHELLS" zsh -f -c "$fixed" >/dev/null 2>&1; then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: real zsh: $c -> $fixed"; fi
  done
fi

# ---- an unquoted `$var` as a loop list or `set --` argument under zsh ----

# Denied, with each expansion rewritten to zsh's explicit split.
check_modifier "for over a bare var"    'list="a b"; for r in $list; do echo $r; done'     'list="a b"; for r in ${=list}; do echo $r; done'
check_modifier "for over a braced var"  'for r in ${list}; do echo "$r"; done'               'for r in ${=list}; do echo "$r"; done'
check_modifier "set -- a bare var"      'r="rs 1"; set -- $r; echo "$1"'                     'r="rs 1"; set -- ${=r}; echo "$1"'
check_modifier "every word, multi-line" $'for r in a $xs ${ys}\ndo\n  set -- $r x\ndone'  $'for r in a ${=xs} ${=ys}\ndo\n  set -- ${=r} x\ndone'
check_modifier "set -- inside a loop"   'for r in a b; do set -- $r; echo $1; done'          'for r in a b; do set -- ${=r}; echo $1; done'
check_modifier "with the modifier rule" 'for r in $list; do git show $S:tests/x; done'       'for r in ${=list}; do git show ${S}:tests/x; done'

# Allowed: quoted, already split, an array, a command substitution, special, or not a list.
check_modifier "quoted loop list"       'for r in "$list"; do echo "$r"; done'               EMPTY
check_modifier "quoted set -- arg"      'set -- "$r"; echo "$1"'                             EMPTY
check_modifier "already split"          'for r in ${=list}; do set -- ${=r}; done'           EMPTY
check_modifier "command substitution"   'for f in $(ls); do echo "$f"; done'                 EMPTY
check_modifier "backtick substitution"  'for f in `ls`; do echo "$f"; done'                  EMPTY
check_modifier "argument inside a cmdsub" 'for j in $(gh run view 1 -R $R --json jobs); do :; done' EMPTY
check_modifier "argument inside backticks" 'for j in `gh pr list -R $R`; do :; done'         EMPTY
check_modifier "cmdsub next to a list"  'for j in $(echo $(id $u)) $list; do :; done'        'for j in $(echo $(id $u)) ${=list}; do :; done'
check_modifier "array assignment"       'list=(a b); for r in $list; do echo $r; done'       EMPTY
check_modifier "typeset -a"             'typeset -a list; list+=x; for r in $list; do :; done' EMPTY
check_modifier "local -a among flags"   'local -ra list=(a); set -- $list'                   EMPTY
check_modifier "read -A"                'read -rA list <<< "a b"; for r in $list; do :; done' EMPTY
check_modifier "subscript assignment"   'arr[1]="a b"; arr[2]=c; for r in $arr; do :; done'  EMPTY
check_modifier "scalar beside an array" 'xs=(a); s="a b"; for r in $xs $s; do :; done'       'xs=(a); s="a b"; for r in $xs ${=s}; do :; done'
# an array declared AFTER the loop does not make its list split.
check_modifier "array declared later"   'list="a b"; for r in $list; do echo "$r"; done; list=(c d)' 'list="a b"; for r in ${=list}; do echo "$r"; done; list=(c d)'
# A function body can run after a later declaration, so a command that defines one keeps
# counting every declaration (the narrow side: a miss costs nothing a deny would not).
check_modifier "later array, func body" 'f() { for r in $list; do :; done; }; list=(c d); f' EMPTY
check_modifier "later array, function kw" 'function f { set -- $list; }; typeset -a list; f' EMPTY
# a function-local array leaves the top-level name a scalar.
check_modifier "local array, top-level scalar" 'f() { local -a L=(x); }; L="a b"; for r in $L; do :; done' 'f() { local -a L=(x); }; L="a b"; for r in ${=L}; do :; done'
check_modifier "typeset in a body"      'function f() { typeset -a L; }; set -- $L'          'function f() { typeset -a L; }; set -- ${=L}'
check_modifier "local array, same body" 'f() { local -a L=(x); for r in $L; do :; done; }'   EMPTY
check_modifier "typeset -g is global"   'f() { typeset -ga L; }; set -- $L'                  EMPTY
check_modifier "plain array in a body"  'f() { L=(x); }; set -- $L'                          EMPTY
# a caller's local array is visible in the function it calls.
check_modifier "caller's local array"   'f() { local -a L=(x y); g; }; g() { for r in $L; do :; done; }; f' EMPTY
# `unset` drops an array, so a later scalar splits again.
check_modifier "unset array"            'a=(x); unset a; a="p q"; for r in $a; do :; done'  'a=(x); unset a; a="p q"; for r in ${=a}; do :; done'
check_modifier "unset -v array"         'a=(x); unset -v b a; set -- $a'                     'a=(x); unset -v b a; set -- ${=a}'
check_modifier "array again after unset" 'a=(x); unset a; a=(y); set -- $a'                  EMPTY
check_modifier "unset -f is a function" 'a=(x); unset -f a; set -- $a'                       EMPTY
check_modifier "unset as an argument"   'a=(x); echo unset a; set -- $a'                     EMPTY
# a quoted or escaped word still occupies command position.
check_modifier "quoted command word"    "'printf' set -- \$x; \$'echo' for r in \$l; do :; done" EMPTY
check_modifier "quoted word, equals"    "'echo' X==y"                                        EMPTY
check_modifier "continued line"         $'echo \\\nset -- $x'                                EMPTY
check_modifier "set -- after a heredoc" $'cat <<\'EOF\'\nbody\nEOF\nset -- $r'              $'cat <<\'EOF\'\nbody\nEOF\nset -- ${=r}'
check_modifier "keyword arg before set" 'printf %s then set -- $x; echo ! for r in $l; do :; done' EMPTY
# a substitution does not end the `set --` words.
check_modifier "scalar after a cmdsub"  'r="a b"; set -- $(printf p) `id` <(ls) $r'         'r="a b"; set -- $(printf p) `id` <(ls) ${=r}'
check_modifier "set -- in a cmdsub"     'echo $(set -- $r) $l; (set -- $x) $y'              'echo $(set -- ${=r}) $l; (set -- ${=x}) $y'
# `if`/`elif`/`while`/`until` start a command list.
check_modifier "conditional lists"      'if set -- $a; then :; elif set -- $b; then :; fi; while set -- $c; do :; done; until set -- $d; do :; done' 'if set -- ${=a}; then :; elif set -- ${=b}; then :; fi; while set -- ${=c}; do :; done; until set -- ${=d}; do :; done'
check_modifier "conditional kw as arg"  'echo if set -- $x; echo while for r in $l; do :; done' EMPTY
# a declaration passed as an argument declares nothing.
check_modifier "typeset as an argument" 'printf "%s\n" typeset -a xs; xs="a b"; for x in $xs; do :; done' 'printf "%s\n" typeset -a xs; xs="a b"; for x in ${=xs}; do :; done'
check_modifier "read -A, set -A as args" 'echo read -A l set -A m; set -- $l $m'            'echo read -A l set -A m; set -- ${=l} ${=m}'
check_modifier "typeset after then"     'if :; then typeset -a xs; fi; set -- $xs'            EMPTY
# `builtin` runs the declaration it names.
check_modifier "declaration after builtin" 'builtin typeset -a xs; builtin read -A ys; builtin set -A zs a; set -- $xs $ys $zs' EMPTY
check_modifier "builtin as an argument" 'echo builtin typeset -a xs; set -- $xs'               'echo builtin typeset -a xs; set -- ${=xs}'
check_modifier "unset after builtin"    'builtin typeset -a xs; builtin unset xs; xs="a b"; set -- $xs' 'builtin typeset -a xs; builtin unset xs; xs="a b"; set -- ${=xs}'
check_modifier "positional params"      'for a in $@; do :; done; set -- $1 $*'              EMPTY
check_modifier "zsh special array"      'for p in $path; do :; done'                         EMPTY
check_modifier "operator expansion"     'set -- ${r%%:*} ${r##*:} ${#r} ${r:-x}'             EMPTY
check_modifier "glued to text"          'for r in x$list $list/y; do :; done'                EMPTY
check_modifier "glued by an escaped space" 'set -- pre\ $list; for r in a\ $x; do :; done'   EMPTY
check_modifier "redirect target"        "log='a b'; set -- > \$log; set -- \$r >\$log"       "log='a b'; set -- > \$log; set -- \${=r} >\$log"
check_modifier "process substitution"   'for f in <(cat $x) =(ls $d); do :; done'           EMPTY
# a redirect can come before an argument, which still splits.
check_modifier "redirect before an argument" 'r="a b"; set -- >/dev/null $r; set -- 2>&1 $r &>/dev/null $r' 'r="a b"; set -- >/dev/null ${=r}; set -- 2>&1 ${=r} &>/dev/null ${=r}'
check_modifier "quoted redirect target" 'set -- > "$log" $r; set -- >| $log $r' 'set -- > "$log" ${=r}; set -- >| $log ${=r}'
# a whole operator, so the `|` of `&>|` is no pipe.
check_modifier "clobbering redirects"   'set -- &>|/dev/null $r; set -- >&| x $r >>&x $s &>>|y $t' 'set -- &>|/dev/null ${=r}; set -- >&| x ${=r} >>&x ${=s} &>>|y ${=t}'
# zsh drops a `\` continuation, so the target is the next word.
check_modifier "redirect target after a continuation" $'log="report one"; r="1 2"; set -- > \\\n  $log $r' $'log="report one"; r="1 2"; set -- > \\\n  $log ${=r}'
check_modifier "command after a continuation" $'a; \\\nset -- $r' $'a; \\\nset -- ${=r}'
# a substitution in a redirect target is part of that target.
check_modifier "substitution in a redirect target" 'set -- >$(echo a; b) $r; set -- >"$(id a b)" $s 2>x`id -u`.log $t' 'set -- >$(echo a; b) ${=r}; set -- >"$(id a b)" ${=s} 2>x`id -u`.log ${=t}'
check_modifier "glued to a quote"     "for r in 'pre'\$list \$list'post' \"x\"\$list; do :; done" EMPTY
check_modifier "inside bash -c"         "bash -c 'for r in \$list; do set -- \$r; done'"     EMPTY
check_modifier "escaped dollar"         'for r in \$list; do :; done'                        EMPTY
check_modifier "not a for keyword"      'echo for r in $list; do :; done'                    EMPTY
check_modifier "not set --"             'echo set -- $r; set -e $r'                          EMPTY
check_modifier "plain argument"         'echo $list; ls $dir; git log $range'                EMPTY
check_modifier "bash tool shell"        'for r in $list; do set -- $r; done'                 EMPTY "$BASH_"

# The hook runs on every Bash call under a 10s timeout: long inputs must stay linear.
# Each of these took 7-22s before the scans were bounded.
if HOOK="$HOOK" python3 - <<'PY'
import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("g", os.environ["HOOK"]); g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)
cases = ["cat <<EOF\nx\nEOF\n" + "do set -- $x\n" * 10000, "cat <<EOF\nx\nEOF\n" + "then A==b\n" * 15000,
         "local -" + "a" * 50000, "read -" + "A" * 50000, "for a in " * 22000,
         "f() { local -a L; set -- $L; }; " * 3000, "do " * 50000 + "X==y",
         "A==1 " * 20000, "set -- " + ">x " * 20000 + "$r", "set -- " + ">$( " * 20000]
for c in cases:
    t = time.time(); g.split_words(c); g.escape_equals(c)
    if time.time() - t > 3:
        sys.exit(f"slow: {c[:40]!r} took {time.time() - t:.1f}s")
PY
then pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: long inputs stay linear"; fi

r=$(reason 'for r in $list; do :; done')
if printf '%s' "$r" | grep -qF 'come out wrong' && printf '%s' "$r" | grep -qF '`${=list}`'; then
  pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: split deny wording"; echo "  got: $r"; fi

# Run a two-PR ledger loop under real zsh: the unrewritten command must emit rejected
# rows (the bug the test exists to catch) and the hook's rewrite must emit only good ones.
if [ -x /bin/zsh ]; then
  LEDGER="$SHELLS/fake-ledger"; ROWS="$SHELLS/rows"
  cat >"$LEDGER" <<'EOF'
#!/bin/bash
# A ledger row is exactly <repo> <pr>: a lowercase repo slug and a PR number.
if [ "$#" -eq 2 ] && [[ "$1" =~ ^[a-z][a-z-]*$ ]] && [[ "$2" =~ ^[0-9]+$ ]]; then echo accepted; else echo rejected; fi >>"$ROWS"
EOF
  chmod +x "$LEDGER"
  for loop in 'list="rs:1 rs:2"; for r in $list; do set -- ${r%:*} ${r#*:}; "$LEDGER" "$1" "$2"; done' \
              'list="rs:1 rs:2"; for r in $list; do p=${r/:/ }; set -- $p; "$LEDGER" "$@"; done'; do
    fixed=$(command_json "$loop" | env -u CLAUDE_CODE_SHELL SHELL="$ZSH" python3 "$HOOK" | python3 -c 'import json,sys; print(json.load(sys.stdin)["hookSpecificOutput"]["permissionDecisionReason"].split("Corrected command:\n")[1])' 2>/dev/null)
    : >"$ROWS"; LEDGER="$LEDGER" ROWS="$ROWS" /bin/zsh -f -c "$loop" 2>/dev/null
    before_bad=$(grep -c rejected "$ROWS")
    : >"$ROWS"; LEDGER="$LEDGER" ROWS="$ROWS" /bin/zsh -f -c "$fixed" 2>/dev/null
    after_ok=$(grep -c accepted "$ROWS"); after_bad=$(grep -c rejected "$ROWS")
    echo "zsh ledger loop: before rejected=$before_bad; after accepted=$after_ok rejected=$after_bad"
    if [ -n "$fixed" ] && [ "$before_bad" -gt 0 ] && [ "$after_ok" = 2 ] && [ "$after_bad" = 0 ]; then
      pass=$((pass+1)); else fail=$((fail+1)); echo "FAIL: real zsh ledger loop: $loop -> ${fixed:-<no rewrite>}"; fi
  done
else
  echo "note: /bin/zsh not installed, the ledger loop check did not run"
fi

echo "pass=$pass fail=$fail"
[ "$fail" -eq 0 ]
