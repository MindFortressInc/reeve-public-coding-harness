#!/bin/bash
# Tests for test-admission.py -- run: bash hooks/test-admission.test.sh
HOOK="$(cd "$(dirname "$0")" && pwd)/test-admission.py"
pass=0; fail=0
T=$(mktemp -d); trap 'rm -rf "$T"' EXIT
export TEST_ADMISSION_DIR="$T/state" TEST_ADMISSION_LOG="$T/ledger.log"
export TEST_ADMISSION_PS_FILE="$T/ps.txt" TEST_MAX_WORKERS=2 TEST_MAX_FULL=1 TEST_MAX_TOTAL_WORKERS=6
unset TEST_ADMISSION_BYPASS
: > "$TEST_ADMISSION_PS_FILE"

PY=/opt/homebrew/Cellar/python@3.13/3.13.11/Frameworks/Python.framework/Versions/3.13/Resources/Python.app/Contents/MacOS/Python

j() { python3 -c 'import json,sys; print(json.dumps({"tool_name":sys.argv[1],"session_id":sys.argv[3] if len(sys.argv)>3 else "s1","cwd":"/w","tool_input":{"command":sys.argv[2]}}))' "$@"; }

# $1 name, $2 stdin json, $3 expect: ALLOW or DENY, $4 optional substring the deny reason must contain
check() {
  out=$(printf '%s' "$2" | python3 "$HOOK"); rc=$?
  if [ $rc -ne 0 ]; then fail=$((fail+1)); echo "FAIL: $1 (exit $rc)"; return; fi
  case "$3" in
    ALLOW) [ -z "$out" ] && { pass=$((pass+1)); return; } ;;
    DENY) echo "$out" | python3 -c '
import json,sys
d=json.load(sys.stdin)["hookSpecificOutput"]
assert d["hookEventName"]=="PreToolUse" and d["permissionDecision"]=="deny", d
assert sys.argv[1] in d["permissionDecisionReason"], d["permissionDecisionReason"]
' "${4:-}" 2>/dev/null && { pass=$((pass+1)); return; } ;;
  esac
  fail=$((fail+1)); echo "FAIL: $1"; echo "  got: ${out:-<empty>}"
}
ps_set() { printf '%s\n' "$@" > "$TEST_ADMISSION_PS_FILE"; }
reset() { : > "$TEST_ADMISSION_PS_FILE"; rm -rf "$TEST_ADMISSION_DIR"; }

# --- worker cap (a targeted path so the full-suite gate stays out of the way)
check "-n auto denied"             "$(j Bash 'python -m pytest tests/a/test_x.py -n auto --dist loadfile')" DENY "-n 2"
check "--numprocesses auto denied" "$(j Bash 'pytest tests/a --numprocesses auto')"                   DENY "-n 2"
check "--numprocesses=auto denied" "$(j Bash 'pytest tests/a --numprocesses=auto')"                   DENY
check "-n 6 denied"                "$(j Bash 'pytest tests/a -n 6 --dist loadfile')"                  DENY "--dist loadfile"
check "-n6 glued denied"           "$(j Bash 'pytest tests/a -n6')"                                   DENY
check "-n logical denied"          "$(j Bash 'pytest tests/a -n logical')"                            DENY
out=$(j Bash 'pytest tests/foo-name.py -n auto' | python3 "$HOOK")
echo "$out" | grep -q 'tests/foo-name.py -n 2' && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: suggestion keeps -n lookalike paths intact"; echo "  got: $out"; }
check "-n 2 allowed"            "$(j Bash 'pytest tests/a -n 2 --dist loadfile')"                  ALLOW
check "no -n allowed"              "$(j Bash '.venv/bin/python -m pytest tests/a/test_x.py -q')"      ALLOW
check "wrapped -n auto denied"     "$(j Bash 'cd /w && RDS_DATABASE_URL= timeout 590 /w/.venv/bin/python -m pytest tests/a -n auto > /tmp/o.log 2>&1')" DENY
check "second segment caught"      "$(j Bash 'git status; pytest tests/a -n 8')"                      DENY
check "multi-line caught"          "$(j Bash $'echo hi\npytest tests/a -n auto')"                     DENY
check "uv run caught"              "$(j Bash 'uv run pytest tests/a -n auto')"                        DENY
check "echo of pytest not a run"   "$(j Bash 'echo "pytest -n auto"; grep -rn pytest docs')"          ALLOW
check "non-pytest -n allowed"      "$(j Bash 'head -n 20 file.txt')"                                  ALLOW
check "non-Bash tool ignored"      "$(j Read 'pytest -n auto')"                                       ALLOW

# --- full-suite admission
reset
check "first full suite admitted"  "$(j Bash 'python -m pytest -n 2 --dist loadfile -q' s1)"          ALLOW
check "fresh claim blocks other session" "$(j Bash 'pytest -n 2 --dist loadfile -q' s2)"               DENY "already running"
check "own fresh claim not self-blocking" "$(j Bash 'pytest -n 2 --dist loadfile -q' s1)"              ALLOW
reset
ps_set "4242 1 01:02:03 $PY -m pytest -n 2 --dist loadfile -q"
check "live full suite blocks"     "$(j Bash 'pytest -q' s9)"                                         DENY "4242"
check "tests/ counts as full"      "$(j Bash 'pytest tests/ -q' s9)"                                  DENY
check "targeted run still allowed" "$(j Bash 'pytest tests/sign/test_a.py -n 2' s9)"                  ALLOW
check "--collect-only exempt"      "$(j Bash 'pytest --collect-only -q' s9)"                          ALLOW
check "--co exempt"                "$(j Bash 'python -m pytest --co -q' s9)"                          ALLOW
check "--version exempt"           "$(j Bash 'pytest --version' s9)"                                  ALLOW
check "timeout -s KILL still caught" "$(j Bash 'timeout -s KILL 590 python -m pytest -q' s9)"         DENY
check "python -X dev still caught" "$(j Bash 'python -X dev -m pytest -q' s9)"                        DENY
check "bypass inline allowed"      "$(j Bash 'TEST_ADMISSION_BYPASS=1 pytest -q' s9)"                 ALLOW
out=$(j Bash 'pytest -q' s9 | TEST_ADMISSION_BYPASS=1 python3 "$HOOK")
[ -z "$out" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: bypass env allowed"; }
reset
ps_set "100 1 00:10 /bin/zsh -c source snap.sh && eval 'pytest -n 2 -q'" \
       "101 1 00:10 timeout 590 /w/.venv/bin/python -m pytest tests/a -q" \
       "102 101 00:10 $PY -m pytest tests/a -q" \
       "103 102 00:09 $PY -u -c import sys;exec(eval(sys.stdin.readline()))"
check "shell/timeout/worker/targeted not counted" "$(j Bash 'pytest -q' s9)"                          ALLOW
reset
ps_set "200 1 00:10 timeout 590 /w/.venv/bin/python -m pytest -q" "201 200 00:10 $PY -m pytest -q"
check "timeout-wrapped full counted once" "$(j Bash 'pytest -q' s9)"                                  DENY "201"
reset
ps_set "400 1 00:10 $PY /w/.venv/bin/pytest -q"
check "console-script pytest counted" "$(j Bash 'pytest -q' s9)"                                      DENY "400"
reset
mkdir -p "$TEST_ADMISSION_DIR"
python3 -c 'import json,sys,time; json.dump({"ts":time.time()-600,"session_id":"old","cwd":"/x","command":"pytest"},open(sys.argv[1],"w"))' "$TEST_ADMISSION_DIR/claim-stale.json"
check "stale claim ignored"        "$(j Bash 'pytest -q' s9)"                                         ALLOW
reset
ps_set "300 1 00:10 $PY -m pytest -q"
out=$(j Bash 'pytest -q' s9 | TEST_MAX_FULL=2 python3 "$HOOK")
[ -z "$out" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: TEST_MAX_FULL=2 admits a second"; }

# --- --timeout=0
reset
check "--timeout=0 denied"         "$(j Bash 'pytest tests/a --timeout=0')"                            DENY "--timeout=900"
check "--timeout 00 denied"        "$(j Bash 'pytest tests/a --timeout 00 -n 2')"                      DENY "pytest-timeout"
check "--timeout=0.0 denied"       "$(j Bash 'pytest tests/a --timeout=0.0')"                          DENY "pytest-timeout"
check "--timeout=-1 denied"        "$(j Bash 'pytest tests/a --timeout=-1')"                           DENY "pytest-timeout"
check "-o timeout=0 denied"        "$(j Bash 'pytest tests/a -o timeout=0')"                           DENY "pytest-timeout"
check "-o=timeout=nan denied"      "$(j Bash 'pytest tests/a -o=timeout=nan')"                         DENY "pytest-timeout"
check "empty -o timeout= denied"   "$(j Bash 'pytest tests/a -o timeout=')"                            DENY "pytest-timeout"
check "-p no:timeout denied"       "$(j Bash 'pytest tests/a -p no:timeout')"                          DENY "pytest-timeout"
check "--timeout=900 allowed"      "$(j Bash 'pytest tests/a --timeout=900')"                          ALLOW

# --- machine-wide worker total (TEST_MAX_TOTAL_WORKERS=6 here)
W="$PY -c import sys;exec(eval(sys.stdin.readline()))"
TWO=("500 1 00:10 $PY -m pytest -n 2 tests/a" "501 500 00:10 $W" "502 500 00:10 $W" \
     "510 1 00:10 $PY -m pytest -n 2 tests/b" "511 510 00:10 $W" "512 510 00:10 $W")
reset; ps_set "${TWO[@]}"
check "4 live + 2 admitted"        "$(j Bash 'pytest tests/c -n 2' s5)"                                ALLOW
reset; ps_set "${TWO[@]}" "520 1 00:10 $PY -m pytest -n 2 tests/c" "521 520 00:10 $W" "522 520 00:10 $W"
check "6 live + 2 denied"          "$(j Bash 'pytest tests/d -n 2' s5)"                                DENY "machine-wide cap of 6"
check "6 live + serial denied"     "$(j Bash 'pytest tests/d' s5)"                                     DENY "this run adds 1"
reset; ps_set "${TWO[@]}" "530 1 00:10 timeout 60 $PY -m pytest tests/s" "531 530 00:10 $PY -m pytest tests/s"
check "serial controller counts once" "$(j Bash 'pytest tests/d -n 2' s5)"                             DENY "pid 531"
reset; ps_set "${TWO[@]}" "530 1 00:10 python3 -m pytest tests/s --header Authorization: Bearer zzOTHERzzSECRETzz"
out=$(j Bash 'pytest tests/d -n 2' s5 | python3 "$HOOK")
case "$out" in *zzOTHERzz*|"") fail=$((fail+1)); echo "FAIL: deny reason redacts other runs' commands";; *) pass=$((pass+1));; esac
reset; ps_set "${TWO[@]}" "530 1 00:10 $PY -m pytest -n 0 tests/s"
check "-n 0 controller counts as serial" "$(j Bash 'pytest tests/d -n 2' s5)"                          DENY "pid 530"
reset; ps_set "${TWO[@]}"
check "own claims count: 1st"      "$(j Bash 'pytest tests/c -n 2' s1)"                                ALLOW
check "own claims count: 2nd"      "$(j Bash 'pytest tests/d -n 2' s1)"                                DENY "2 more were just admitted"
reset; ps_set "${TWO[@]}"
check "backgrounded runs add up"   "$(j Bash 'pytest tests/c -n 2 & pytest tests/d -n 2 & wait' s5)"  DENY "this run adds 4"
check "&& runs still count once"   "$(j Bash 'pytest tests/c -n 2 && pytest tests/d -n 2' s5)"        ALLOW
rm -rf "$TEST_ADMISSION_DIR"
check "pipeline members run at once" "$(j Bash 'pytest tests/c -n 2 | pytest tests/d -n 2' s5)"       DENY "this run adds 4"
check "a run nested in a pipeline member overlaps the next" "$(j Bash 'echo "$(pytest tests/c -n 2)" | pytest tests/d -n 2' s5)" DENY "this run adds 4"
rm -rf "$TEST_ADMISSION_DIR"
check "runs inside one pipeline member count once" "$(j Bash '(pytest tests/c -n 2; pytest tests/d -n 2) | tail -3' s5)" ALLOW
rm -rf "$TEST_ADMISSION_DIR"
check "pipelines in turn count once" "$(j Bash 'pytest tests/c -n 2 | tail -3; pytest tests/d -n 2 | tail -3' s5)" ALLOW
rm -rf "$TEST_ADMISSION_DIR"
check "every pipeline member adds" "$(j Bash 'pytest tests/c | pytest tests/d | pytest tests/e' s5)"   DENY "this run adds 3"
check "a backgrounded pipeline overlaps the next" "$(j Bash 'pytest tests/c -n 2 | cat & pytest tests/d -n 2 | cat' s5)" DENY "this run adds 4"
# a claim is held until its workers show up under the shell that runs its command, and not after they finish
ONE=("500 1 00:10 $PY -m pytest -n 2 tests/a" "501 500 00:10 $W" "502 500 00:10 $W")
reset; ps_set "${ONE[@]}"
check "claim: run admitted"        "$(j Bash "pytest tests/c -n 2 -k 'x y'" s1)"                       ALLOW
ps_set "${ONE[@]}" "600 1 00:01 /bin/zsh -c source snap.sh && eval 'pytest tests/c -n 2 -k '\"'\"'x y'\"'\"''" \
       "601 600 00:01 $PY -m pytest tests/c -n 2 -k x y" "602 601 00:01 $W" "603 601 00:01 $W"
check "claim: a run now live is not counted twice" "$(j Bash 'pytest tests/d -n 2' s2)"                ALLOW
ps_set "${ONE[@]}"
check "claim: a finished run holds nothing" "$(j Bash 'pytest tests/e -n 2' s3)"                       ALLOW
check "claim: runs not seen yet still count" "$(j Bash 'pytest tests/f -n 2' s4)"                      DENY "4 more were just admitted"
reset; ps_set "${ONE[@]}" "600 1 00:10 /bin/zsh -c source snap.sh && eval 'pytest tests/c -n 2'" \
              "601 600 00:10 $PY -m pytest tests/c -n 2" "602 601 00:10 $W" "603 601 00:10 $W"
check "claim: the same command again admitted" "$(j Bash 'pytest tests/c -n 2' s1)"                    ALLOW
check "claim: an older shell with its command is not its run" "$(j Bash 'pytest tests/d -n 2' s2)"     DENY "2 more were just admitted"

# --- wrapper scripts and inline shells
reset
D="$T/scripts"; mkdir -p "$D"
printf '#!/bin/bash\ncd $2 && python -m pytest -q -n 2 --dist loadfile --timeout=0 $(cat list.txt) | tail -3\n' > "$D/cap.sh"
check "script with --timeout=0 denied" "$(j Bash "$D/cap.sh before2 /w/rs")"                          DENY "cap.sh:2"
printf '#!/bin/zsh\npytest tests/a -n auto\n' > "$D/auto.sh"
check "script -n auto denied"      "$(j Bash "cd $D && ./auto.sh")"                                    DENY "-n 2"
printf 'pytest tests/a -n auto\n' > "$D/noshebang.sh"
check "explicit sh needs no shebang" "$(j Bash "sh $D/noshebang.sh")"                                  DENY
printf '#!/usr/bin/env python3\nprint("pytest -n auto")\n' > "$D/tool.py"
check "non-shell script not scanned" "$(j Bash "$D/tool.py")"                                          ALLOW
check "bash -o pipefail -c caught" "$(j Bash 'bash -o pipefail -c "pytest tests/a -n auto"')"         DENY "-n 2"
printf '#!/bin/bash\npytest tests/a -n 2\npytest tests/b -n 2\npytest tests/c -n 2\n' > "$D/seq.sh"
printf '#!/bin/bash\npytest tests/a -n 2 &\npytest tests/b -n 2 &\nwait\n' > "$D/bg.sh"
reset; ps_set "${TWO[@]}"
check "sequential script lines count once" "$(j Bash "$D/seq.sh" s5)"                                ALLOW
reset; ps_set "${TWO[@]}"
check "backgrounded script lines add up" "$(j Bash "$D/bg.sh" s5)"                                     DENY "this run adds 4"

# --- vitest: capped by env prefix (or --maxWorkers on vitest 4+), live workers share the budget
reset
unset VITEST_MAX_WORKERS VITEST_MAX_THREADS VITEST_MAX_FORKS
jc() { python3 -c 'import json,sys; print(json.dumps({"tool_name":"Bash","session_id":sys.argv[3] if len(sys.argv)>3 else "s1","cwd":sys.argv[1],"tool_input":{"command":sys.argv[2]}}))' "$@"; }
vc() { rm -rf "$TEST_ADMISSION_DIR"; check "$@"; }
VP="VITEST_MAX_WORKERS=2 VITEST_MAX_THREADS=2 VITEST_MAX_FORKS=2 VITEST_MIN_THREADS=1 VITEST_MIN_FORKS=1"
mkdir -p "$T/w/node_modules/vitest"
echo '{"name": "vitest", "version": "4.0.18"}' > "$T/w/node_modules/vitest/package.json"
vc "npx vitest run denied"      "$(j Bash 'npx vitest run')"                                        DENY "Re-run as: $VP npx vitest run"
vc "node vitest.mjs denied"     "$(j Bash 'node node_modules/vitest/vitest.mjs run')"               DENY "$VP node"
vc "env prefix allowed"         "$(j Bash "$VP npx vitest run")"                                    ALLOW
vc "exported env allowed"       "$(j Bash "export $VP; npx vitest run")"                            ALLOW
vc "partial env not enough"     "$(j Bash 'VITEST_MAX_WORKERS=2 npx vitest run')"                   DENY "$VP"
vc "--maxWorkers=2 on vitest 4 allowed" "$(jc "$T/w" 'npx vitest run --maxWorkers=2')"              ALLOW
vc "--maxWorkers=8 denied"      "$(jc "$T/w" 'npx vitest run --maxWorkers=8')"                      DENY "$VP"
vc "--maxWorkers before vitest 4 is no cap" "$(j Bash 'npx vitest run --maxWorkers=2')"             DENY "$VP"
vc "vitest --version exempt"    "$(j Bash 'npx vitest --version')"                                  ALLOW
vc "grep vitest not a run"      "$(j Bash 'grep -rn vitest package.json; echo "npx vitest run"')"   ALLOW
FE="$T/fe"; mkdir -p "$FE/src"
cat > "$FE/package.json" <<'JSON'
{"scripts": {"test": "vitest", "test:run": "vitest run", "test:ci": "npm run lint && npm run test:run",
 "lint": "eslint .", "test:capped": "VITEST_MAX_WORKERS=2 VITEST_MAX_THREADS=2 VITEST_MAX_FORKS=2 vitest run"}}
JSON
vc "nested npm run denied"      "$(jc "$FE" 'npm run test:ci')"                                     DENY "$VP npm run test:ci"
vc "package.json found upward"  "$(jc "$FE/src" 'pnpm test')"                                       DENY "$VP pnpm test"
vc "script with own cap allowed" "$(jc "$FE" 'npm run test:capped')"                                ALLOW
vc "lint script allowed"        "$(jc "$FE" 'npm run lint')"                                        ALLOW
# a heredoc written to a file is text; running that file in the same command is a run
DOC=$'<<\'EOF\'\nnpm test\nnpx vitest run\nEOF'; NL=$'\n'
vc "doc naming a test command allowed" "$(jc "$FE" "cat >> README.md $DOC")"                        ALLOW
vc "doc through tee allowed"    "$(jc "$FE" "tee -a README.md $DOC")"                               ALLOW
vc "written script run here denied" "$(jc "$FE" "cat > r.sh $DOC${NL}bash r.sh")"                   DENY "$VP"
vc "tee'd script run here denied" "$(jc "$FE" "tee r.sh $DOC${NL}bash r.sh")"                       DENY "$VP"
MORE=$'cat >> r.sh <<\'EOF\'\necho done\nEOF'
vc "script written in two parts denied" "$(jc "$FE" "cat > r.sh $DOC${NL}$MORE${NL}bash r.sh")"     DENY "$VP"
vc "script written in an if/else denied" "$(jc "$FE" "if true; then cat > r.sh $DOC${NL}else $MORE${NL}fi; bash r.sh")" DENY "$VP"
vc "script in a variable run after a cd denied" "$(jc "$FE" "F=\$(mktemp); cat > \"\$F\" $DOC${NL}cd src && bash \"\$F\"")" DENY "$VP"
vc "heredoc piped to a shell denied" "$(jc "$FE" $'cat <<\'EOF\' | bash\nnpx vitest run\nEOF')"     DENY "$VP"
# a PR text kept in a variable is text too; what a variable's `$( )` runs is a run
PR="gh pr create --body \"\$BODY\""
vc "PR text in a variable allowed" "$(jc "$FE" "BODY=\"\$(cat $DOC${NL})\"${NL}$PR")"                ALLOW
vc "PR text in an unquoted variable allowed" "$(jc "$FE" "BODY=\$(cat $DOC${NL})${NL}$PR")"          ALLOW
vc "PR text through read allowed" "$(jc "$FE" "read -r -d '' BODY $DOC${NL}$PR")"                   ALLOW
vc "a run kept in a variable denied" "$(jc "$FE" 'OUT="$(npm test)"; echo "$OUT"')"                 DENY "$VP"
vc "a shell's heredoc in a variable denied" "$(jc "$FE" "OUT=\$(bash $DOC${NL})")"                  DENY "$VP"
python3 - "$HOOK" <<'PY' && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: deep nesting hangs the hook"; }
import json, subprocess, sys
command = "pytest -n 8"
for _ in range(100):
    command = 'echo "$(%s)"' % command
event = {"tool_name": "Bash", "session_id": "s1", "cwd": "/w", "tool_input": {"command": command}}
subprocess.run([sys.executable, sys.argv[1]], input=json.dumps(event), text=True, check=True,
               capture_output=True, timeout=10)
PY
# the script that runs: looked up where the command runs it, and a sourced file changes this shell
mkdir -p "$D/sub"; printf 'pytest tests/a -n auto\n' > "$D/sub/deep.sh"
vc "env -C script found in its directory" "$(jc "$D" 'env -C sub bash deep.sh')"                    DENY "sub/deep.sh:1"
printf '#!/bin/bash\npytest tests/a -n auto\n' > "$D/both.sh"
printf '#!/bin/bash\npytest tests/a -n 2\n' > "$D/sub/both.sh"; chmod +x "$D/both.sh" "$D/sub/both.sh"
vc "a cd that may not run: both scripts read" "$(jc "$D" 'false && cd sub; ./both.sh')"             DENY "scripts/both.sh:2"
CAPS="VITEST_MAX_WORKERS=2 VITEST_MAX_THREADS=2 VITEST_MAX_FORKS=2"
echo "unset VITEST_MAX_WORKERS VITEST_MAX_THREADS VITEST_MAX_FORKS" > "$D/uncap.sh"; echo "export $CAPS" > "$D/caps.sh"
vc "a sourced file's unset reaches the next run" "$(jc "$D" "export $CAPS; source ./uncap.sh; npx vitest run")" DENY "$VP"
vc "an executed script's unset does not" "$(jc "$D" "export $CAPS; bash ./uncap.sh; npx vitest run")" ALLOW
vc "a sourced file's caps count" "$(jc "$D" '. ./caps.sh; npx vitest run')"                         ALLOW
vc "caps sourced only maybe do not" "$(jc "$D" 'false && . ./caps.sh; npx vitest run')"             DENY "$VP"
mkdir -p "$T/ff/node_modules/vitest"; mkfifo "$T/ff/node_modules/vitest/package.json"
python3 -c 'import subprocess,sys; subprocess.run([sys.executable, sys.argv[1]], input=sys.argv[2], text=True, capture_output=True, timeout=10)' \
  "$HOOK" "$(jc "$T/ff" 'npx vitest run --maxWorkers=2 src/a.test.ts')" 2>/dev/null \
  && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: a FIFO package.json does not hang the hook"; }
VC="/opt/homebrew/bin/node /w/fe/node_modules/vitest/vitest.mjs run"
VW="/opt/homebrew/bin/node --require /w/fe/node_modules/vitest/suppress-warnings.cjs /w/fe/node_modules/vitest/dist/workers/forks.js"
ll() { python3 -c 'import importlib.util,sys; s=importlib.util.spec_from_file_location("ta",sys.argv[1]); m=importlib.util.module_from_spec(s); s.loader.exec_module(m); print(len(m.live_load(m.agent_rows())[0]))' "$HOOK"; }
llcheck() { got=$(ll); [ "$got" = "$2" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: $1 (live_load $got, want $2)"; }; }
ps_set "700 1 00:10 $VC" "701 700 00:10 $VW" "702 700 00:10 $VW" "703 700 00:10 $VW"
llcheck "fork workers counted" 3
ps_set "700 1 00:10 $VC"
llcheck "threads pool: controller counts as TEST_MAX_WORKERS" 2
ps_set "810 1 00:10 node (vitest)    " "811 810 00:10 node (vitest 1)    " "812 810 00:10 node (vitest 2)    "
llcheck "vitest 2 retitled workers counted" 2
reset
ps_set "700 1 00:10 $VC" "701 700 00:10 $VW" "702 700 00:10 $VW" "703 700 00:10 $VW" "704 700 00:10 $VW" \
       "500 1 00:10 $PY -m pytest -n 2 tests/a" "501 500 00:10 $W" "502 500 00:10 $W"
check "vitest workers fill the budget" "$(j Bash 'pytest tests/c -n 2' s5)"                            DENY "pid 700"

# --- jobs of the machine's own CI runners are not agent load
RW="/opt/actions-runner-1/bin.2.338.2/Runner.Worker spawnclient 159 162"
RSTEP="/bin/bash -e /opt/actions-runner-1/_work/_temp/0daefd40.sh"
reset
ps_set "90 1 21-04:36:50 /opt/actions-runner-1/bin/Runner.Listener run --startuptype service" \
       "91 90 18:41 $RW" "92 91 18:34 $RSTEP" "93 92 18:34 bash run-tests.sh" \
       "95 93 00:10 $PY -m pytest -n 2 tests/b" "96 95 00:10 $W" "97 95 00:10 $W" \
       "700 92 00:10 $VC" "701 700 00:10 $VW" "702 700 00:10 $VW"
llcheck "a CI job's pytest, xdist and vitest are not counted" 0
ps_set "91 1 18:41 $RW" "500 1 00:10 $PY -m pytest -n 2 tests/a" "501 500 00:10 $W" "502 500 00:10 $W"
llcheck "agents' runs beside a CI job still count" 2
ps_set "94 1 00:10 $PY -m pytest tests/Runner.Worker -q"
llcheck "only a Runner.Worker process exempts its children" 1
reset; ps_set "91 1 18:41 $RW" "92 91 18:34 $RSTEP" "94 92 18:30 $PY -m pytest -q"
check "a CI job's full suite does not block an agent's" "$(j Bash 'pytest -q' s9)"                    ALLOW

# --- a refused whole-suite run is sent to CI, a refused small run is told to wait
CI="The full suite runs in CI on the pull request"; WAIT="Wait for a run to finish"
reset; ps_set "${TWO[@]}" "520 1 00:10 $PY -m pytest -n 2 tests/c" "521 520 00:10 $W" "522 520 00:10 $W"
check "refused full pytest goes to CI"   "$(j Bash 'pytest -q' s5)"                                    DENY "$CI"
check "refused full vitest goes to CI"   "$(j Bash "$VP npx vitest run" s5)"                           DENY "$CI"
check "refused pytest file waits"        "$(j Bash 'pytest tests/a/test_x.py' s5)"                     DENY "$WAIT"
check "refused vitest file waits"        "$(j Bash "$VP npx vitest run src/a.test.ts" s5)"             DENY "$WAIT"
reset; ps_set "4242 1 01:02:03 $PY -m pytest -n 2 --dist loadfile -q"
check "a second full suite goes to CI"   "$(j Bash 'pytest -q' s9)"                                    DENY "$CI"

# --- robustness + ledger
reset
out=$(printf 'not json' | python3 "$HOOK"); rc=$?
[ $rc -eq 0 ] && [ -z "$out" ] && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: malformed input fails open"; }
check "unbalanced quote still parsed" "$(j Bash 'pytest tests/a -n auto -k "foo')"                    DENY
grep -q '"decision": "deny"' "$TEST_ADMISSION_LOG" && grep -q '"decision": "bypass"' "$TEST_ADMISSION_LOG" \
  && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: ledger records deny + bypass"; }

# --- coverage flags take a value; an inline token never reaches the ledger
reset
ps_set "500 1 00:10 $PY -m pytest -q"
check "--cov <pkg> is still a full suite" "$(j Bash 'pytest --cov app -q' s9)"                   DENY
reset
: > "$TEST_ADMISSION_LOG"
check "deny with inline token"     "$(j Bash 'GH_TOKEN=ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA pytest tests/a -n 8')" DENY
if grep -q 'ghp_AAAA' "$TEST_ADMISSION_LOG"; then fail=$((fail+1)); echo "FAIL: ledger stores raw token"
else grep -q 'REDACTED' "$TEST_ADMISSION_LOG" && pass=$((pass+1)) || { fail=$((fail+1)); echo "FAIL: ledger row not redacted"; }; fi

echo "test-admission: $pass passed, $fail failed"
[ $fail -eq 0 ]
