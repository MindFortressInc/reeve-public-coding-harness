#!/bin/bash
# Tests for environ-argv-guard.py -- run: bash hooks/environ-argv-guard.test.sh
# Feeds the hook real PreToolUse payloads; nothing here runs the commands.
HOOK="$(cd "$(dirname "$0")" && pwd)/environ-argv-guard.py"
pass=0; fail=0

# $1 tool_name, $2 command -> a Claude Code PreToolUse payload
j() { python3 -c 'import json,sys; print(json.dumps({"session_id":"s1","cwd":"/tmp","hook_event_name":"PreToolUse","tool_name":sys.argv[1],"tool_input":{"command":sys.argv[2],"description":"d"}}))' "$@"; }

# $1 name, $2 command, $3 expect ALLOW|DENY, $4 optional tool name (default Bash)
check() {
  out=$(j "${4:-Bash}" "$2" | python3 "$HOOK" 2>/dev/null); rc=$?
  if [ $rc -ne 0 ]; then fail=$((fail+1)); echo "FAIL: $1 (exit $rc)"; return; fi
  case "$3" in
    ALLOW) [ -z "$out" ] && { pass=$((pass+1)); echo "ok   ALLOW  $1"; return; } ;;
    DENY) echo "$out" | python3 -c '
import json,sys
d=json.load(sys.stdin)["hookSpecificOutput"]
assert d["hookEventName"]=="PreToolUse" and d["permissionDecision"]=="deny", d
r=d["permissionDecisionReason"]
assert "system journal" in r and "EnvironmentFile=" in r, r
' 2>/dev/null && { pass=$((pass+1)); echo "ok   DENY   $1"; return; } ;;
  esac
  fail=$((fail+1)); echo "FAIL: $1 (expected $3)"; echo "  got: ${out:-<empty>}"
}

NL=$'\n'

# --- denied: a process env expanded into argv
check "the original leak shape (dump, then xargs into env -i + --preserve-env)" \
  "sudo cat /proc/12345/environ > /tmp/env_dump && sudo xargs -0 -a /tmp/env_dump env -i PATH=/usr/bin:/bin HOME=/srv sudo -u ubuntu --preserve-env .venv/bin/python -m scripts.task" DENY
check "second half alone (dump written by an earlier call)" \
  "cd ~/app && sudo xargs -0 -a /tmp/env_dump env -i sudo -u ubuntu --preserve-env .venv/bin/python -m scripts.task" DENY
check "ssh-wrapped, single quotes, process substitution" \
  "ssh prod-host 'cd ~/app && sudo xargs -0 -a <(sudo cat /proc/\$(systemctl show -p MainPID --value app)/environ) env -i .venv/bin/python -m scripts.x'" DENY
check "ssh + double quotes + sudo bash -c" \
  "ssh -i ~/.ssh/k.pem ubuntu@prod-host \"sudo bash -c 'xargs -0 -a /proc/1/environ env -i python3 x.py'\"" DENY
check "heredoc fed to ssh bash" \
  "ssh prod-host bash <<'EOF'${NL}PID=\$(systemctl show -p MainPID --value app)${NL}sudo cat /proc/\$PID/environ | xargs -0 env -i .venv/bin/python -m scripts.x${NL}EOF" DENY
check "heredoc fed to ssh, piped to tee" \
  "ssh prod-host bash <<'EOF' | tee out.log${NL}sudo cat /proc/1/environ | xargs -0 env -i python x${NL}EOF" DENY
check "env -i over a \$(cat environ) substitution" \
  "env -i \$(sudo cat /proc/\$PID/environ | tr '\\0' ' ') .venv/bin/python x.py" DENY
check "export \$(... | xargs -0)" \
  "export \$(sudo cat /proc/\${PID}/environ | xargs -0) && .venv/bin/python x.py" DENY
check "dump then sudo --preserve-env" \
  "sudo cat /proc/\$PID/environ > /tmp/e; sudo -u ubuntu --preserve-env .venv/bin/python x.py" DENY
check "sudo -E after an environ read" \
  "sudo cat /proc/\$PID/environ > /tmp/e && sudo -u ubuntu -E python x.py" DENY
check "backtick substitution into argv" \
  'python3 x.py `cat /proc/self/environ`' DENY
check "xargs --null --arg-file into /usr/bin/env" \
  "xargs --null --arg-file=/tmp/snap /usr/bin/env -i python3 x.py" DENY
check "ssh, double quotes, escaped \\\$(...) in the environ path" \
  'ssh prod-host "sudo cat /proc/\$(pgrep -f gunicorn | head -1)/environ | xargs -0 sudo env -i python x"' DENY
check "sudo env \$(...) without -i after an environ dump" \
  "sudo cat /proc/1234/environ > /tmp/e; sudo env \$(tr '\\0' ' ' < /tmp/e) python x" DENY
check "dump piped into xargs -0 env (no -a)" \
  "cat /tmp/e | sudo xargs -0 env -i python x" DENY
check "dump redirected into xargs -0 env" \
  "sudo xargs -0 env -i python x < /tmp/e" DENY
check "combined -0a flags" \
  "sudo xargs -0a /tmp/e env python x" DENY
check ".env loaded into sudo env's argv" \
  "sudo -u ubuntu env \$(grep -v '^#' .env | xargs) python x" DENY
check "bash -c with an option before the script" \
  "bash -c -e 'sudo xargs -0 -a /tmp/snap env -i sudo -u app python3 task.py'" DENY
check "bash -o pipefail -c payload" \
  "bash -o pipefail -c 'sudo cat /proc/123/environ | xargs -0 env -i python x'" DENY
check "quoted substitution of an env file into sudo env" \
  'sudo env "$(cat /etc/app/secrets.env)" python3 probe.py' DENY
check "xargs -- terminator before env" \
  "sudo xargs -0 -a /tmp/snap -- env -i sudo -u ubuntu --preserve-env python3 task.py" DENY
check "sudo cluster ending in -u before env" \
  "sudo xargs -0 -a /tmp/snap sudo -Hu ubuntu env -i python x" DENY
check "sudo --user with a separate value, then --, before env" \
  "sudo xargs -0 -a /tmp/snap sudo --user app -- env -i python x" DENY
check "timeout and nice wrap env" \
  "sudo xargs -0 -a /tmp/snap timeout 60 nice -n 5 env -i python x" DENY
check "sudo, then timeout -s KILL, before env" \
  "sudo xargs -0 -a /tmp/snap sudo -u app timeout -s KILL 60 env -i python x" DENY
check "path-qualified timeout and ionice before env" \
  "sudo xargs -0 -a /tmp/snap /usr/bin/timeout 60 ionice -c3 env -i python x" DENY
check "timeout and ionice long options before env" \
  "sudo xargs -0 -a /tmp/snap timeout --signal KILL 60 ionice --class 3 env -i python x" DENY
check "ionice class name before env" \
  "sudo xargs -0 -a /tmp/snap ionice -c idle env -i python x" DENY
check "doas before env" \
  "sudo xargs -0 -a /tmp/snap doas -u app env -i python x" DENY
check "a .env substitution as an assignment's value" \
  'sudo -u app env API_KEY=$(grep API_KEY /srv/app/.env | cut -d= -f2) python3 x.py' DENY
check "a .env substitution as systemd-run's Environment value" \
  'sudo systemd-run --uid=app -p Environment="$(cat /srv/app/.env | xargs)" /srv/app/.venv/bin/python -m app' DENY
check "--preserve-env given a .env substitution" \
  'sudo -u app env --preserve-env=$(cat .env) x' DENY
check "sudo grep with a .env substitution argument" \
  'sudo grep -F "$(cat .env)" /dev/null' DENY
check "unquoted heredoc to cat still runs its substitution" \
  "cat <<EOF${NL}\$(sudo env \$(cat .env) true)${NL}EOF" DENY
check "git alias with a ! shell command" \
  "git -c alias.probe='!sudo xargs -0 -a /tmp/snap env -i sudo -u ubuntu python3 probe.py' probe" DENY
check "xargs --arg-file with a separate value" \
  "sudo xargs -0 --arg-file /tmp/snap env -i sudo -u ubuntu python3 probe.py" DENY
check "substitution inside a printf argument" \
  "printf '%s' \"\$(sudo cat /proc/123/environ)\" | xargs -0 sudo env -i python x" DENY

check "here-string, then the leak on the next line" \
  "cat <<< \"ready\"${NL}sudo xargs -0 -a /tmp/snap env -i sudo -u ubuntu python3 probe.py" DENY
check "leak inside an input process substitution of a data command" \
  "grep . <(sudo xargs -0 -a /tmp/snap env -i sudo -u ubuntu python3 probe.py)" DENY
check "leak inside an output process substitution of a data command" \
  "echo hi > >(sudo xargs -0 -a /tmp/snap env -i sudo -u ubuntu python3 probe.py)" DENY
check "quoted env executable after xargs" \
  "sudo xargs -0 -a /tmp/snap \"env\" -i sudo -u ubuntu python3 probe.py" DENY
check "partly quoted env executable after xargs" \
  "sudo xargs -0 -a /tmp/snap sudo -u 'ubuntu' e'nv' -i python3 probe.py" DENY
check "backslashed env executable after xargs" \
  "xargs -0 -a /tmp/snap \\env -i python3 probe.py" DENY
check "heredoc closed inside \$(...), then the leak on a later line" \
  "MSG=\$(cat <<'EOF'${NL}note${NL}EOF${NL})${NL}sudo xargs -0 -a /tmp/snap env -i python3 probe.py" DENY
check "heredoc delimiter and ) on one line, then the leak" \
  "echo \$(cat <<'EOF'${NL}note${NL}EOF)${NL}sudo xargs -0 -a /tmp/snap env -i python3 probe.py" DENY
check "escaped single quote does not hide a later substitution" \
  "echo don\\'t \$(sudo env \$(cat .env) true)" DENY
check "escaped backslash, then a quoted word, then the substitution" \
  "echo \\\\'a' \$(sudo env \$(cat .env) true)" DENY
check "quoted heredoc piped into ssh" \
  "cat <<'EOF' | ssh prod-host bash${NL}sudo cat /proc/1/environ | xargs -0 env -i python x${NL}EOF" DENY
check "quoted heredoc piped through tee into a shell on the next line" \
  "cat <<'EOF' | tee run.log |${NL}sudo cat /proc/1/environ | xargs -0 env -i python x${NL}EOF${NL}sudo bash -s" DENY
check "env file read by a process substitution inside \$(...)" \
  "sudo env \$(cat <(grep -v '^#' .env)) python3 x.py" DENY
check "environ read into an array by a process substitution, then sudo env" \
  "mapfile -d '' -t E < <(sudo cat /proc/1/environ); sudo env \"\${E[@]}\" python3 x.py" DENY

# --- allowed
check "docker --env-file from a process substitution is a path" \
  "docker run --env-file <(grep -v '^#' .env) img" ALLOW
check "environ key names only, through a process substitution" \
  "sort <(tr '\\0' '\\n' < /proc/1/environ | cut -d= -f1)" ALLOW
check "quoted heredoc piped into a command that is not a shell" \
  "cat <<'EOF' | tee notes.md || bash${NL}sudo cat /proc/1/environ | xargs -0 env -i python x${NL}EOF" ALLOW
check "systemd-run with EnvironmentFile paths" \
  "sudo systemd-run --quiet --uid=ubuntu --pipe --wait --collect -p WorkingDirectory=/srv/app -p EnvironmentFile=/srv/app/.env -p EnvironmentFile=-/run/app-secrets/app.env /srv/app/.venv/bin/python -m scripts.x" ALLOW
check "systemd-run over ssh" \
  "ssh prod-host 'sudo systemd-run --pipe --wait --collect -p EnvironmentFile=/srv/app/.env /srv/app/.venv/bin/python -m scripts.x'" ALLOW
check "systemctl show -p EnvironmentFiles" \
  "systemctl show -p EnvironmentFiles -p WorkingDirectory -p User app" ALLOW
check "grep -c on the journal over ssh" \
  "ssh prod-host 'sudo journalctl --since 2026-11-01 | grep -c \"command continued\"'" ALLOW
check "grep -c for the leak shape itself" \
  "ssh prod-host \"sudo journalctl _COMM=sudo | grep -c 'xargs -0 -a /tmp/env_dump env -i python'\"" ALLOW
check "environ key names only" \
  "sudo cat /proc/\$(systemctl show -p MainPID --value app)/environ | tr '\\0' '\\n' | cut -d= -f1 | sort" ALLOW
check "find -print0 | xargs -0 rm" \
  "find . -name '*.pyc' -print0 | xargs -0 rm -f" ALLOW
check "commit message describing the shape" \
  "git commit -m 'fix: deny sudo xargs -0 -a FILE env -i over /proc/PID/environ'" ALLOW
check "xargs -0 grep env (env is grep's pattern)" \
  "git ls-files -z | xargs -0 grep -l env" ALLOW
check "PR body heredoc inside \$(cat <<EOF) describing the shape" \
  "gh pr create --title t --body \"\$(cat <<'EOF'${NL}Denies sudo xargs -0 -a /tmp/f env -i python over /proc/PID/environ${NL}EOF${NL})\"" ALLOW
check "PR body with leak-shaped code spans in a quoted heredoc" \
  "gh pr create --title t --body \"\$(cat <<'EOF'${NL}Denies \`sudo xargs -0 -a /tmp/f env -i python\` and \`sudo env \$(cat .env) x\` (see (nested) notes)${NL}EOF${NL})\"" ALLOW
check "live substitution in a gh argument still scanned" \
  'gh pr comment 1 --body "$(sudo env $(cat .env) true)"' DENY
check "long /proc word with no environ (no regex blow-up)" \
  "ls /proc/$(printf 'a%.0s' $(seq 1 5000)) environ" ALLOW
check "many \${x} groups after /proc/ (no regex blow-up)" \
  "ls /proc/$(printf '${x}%.0s' $(seq 1 60)) environ" ALLOW
check "many xargs -n1 options (no regex blow-up)" \
  "xargs $(printf -- '-n1 %.0s' $(seq 1 60))echo" ALLOW
check "many attached sudo options before a non-env command (no regex blow-up)" \
  "xargs sudo $(printf -- '-uroot %.0s' $(seq 1 40))true" ALLOW
check "here-string to a data command is not a heredoc" \
  "grep -c x <<< \"EOF\"${NL}echo done" ALLOW
check "quoted heredoc to cat is inert" \
  "cat > notes.md <<'EOF'${NL}\$(sudo env \$(cat .env) true)${NL}EOF" ALLOW
check "single-quoted substitution in a commit message is literal" \
  "git commit -m 'Document \$(sudo env \$(cat .env) true)'" ALLOW
check "heredoc written to a file, not run" \
  "cat > notes.md <<'EOF'${NL}sudo cat /proc/1/environ | xargs -0 env -i python x${NL}EOF" ALLOW
check "non-Bash tool ignored" \
  "sudo xargs -0 -a /tmp/env_dump env -i python x" ALLOW Read

echo "environ-argv-guard: $pass passed, $fail failed"
[ $fail -eq 0 ]
