#!/bin/bash
# branch-name-gate.sh — PreToolUse hook on Bash for Claude Code.
# When a branch is CREATED, require it to carry the Linear ticket's EXACT
# canonical branch name, so the PR links AND the tracker's status automation
# fires (and the paired linear-startwork.sh can take the ticket):
#   - No ticket token (e.g. `dev-NNN`) -> DENY, tell the agent to use the
#     ticket's canonical gitBranchName (catches `quickfix`, which never links).
#   - token present but != canonical name -> DENY, hand back the exact name to
#     re-run with (catches `me/dev-NNN-quickfix`: links, but off-slug).
#   - == canonical name (or API/config unavailable) -> ALLOW (fail-open).
# Fires on branch CREATION only — `checkout -b/-B`, `switch -c/-C`, bare
# `git branch <new>`, and `git worktree add ... -b/-B <branch>` — never plain
# checkout. Include LINEAR_SKIP=1 in the command to bypass for genuinely
# ticket-less branches (infra/config repos). Fail-open: any missing dep / API
# error / timeout / missing config -> exit 0 (never blocks real work).
#
# Also refuses to cut a branch from a LOCAL default branch (main/develop/...)
# that is not an ancestor of its remote: the new branch and its PR would
# silently carry the other commits (usually another PR's unmerged work).
#
# Config via environment (the gate no-ops unless LINEAR_DEV_TEAM_ID is set, and
# says so on stderr when it skips a branch create):
#   LINEAR_API_KEY        your Linear personal API key, OR
#   LINEAR_KEY_FILE      path to a JSON file holding .env.LINEAR_API_KEY
#   LINEAR_DEV_TEAM_ID   UUID of the team whose issues these branches map to
#   LINEAR_API_URL       tracker GraphQL endpoint (default: Linear's)
#   LINEAR_BRANCH_PREFIX ticket token prefix in branch names (default: dev)
# (key, team and endpoint are read by hooks/lib/linear-query.sh, the shared transport)
#
# Install in ~/.claude/settings.json:
#   "hooks": { "PreToolUse": [ { "matcher": "Bash", "hooks": [
#     { "type": "command", "command": "~/.claude/hooks/branch-name-gate.sh", "timeout": 10 }
#   ] } ] }

set +e
PREFIX="${LINEAR_BRANCH_PREFIX:-dev}"
# Shared Linear transport, sourced from this script's REAL location: the test
# harness symlinks single hooks into a throwaway HOME, so a path built from $0
# would miss hooks/lib.
_lq_self="${BASH_SOURCE[0]}"
while [ -L "$_lq_self" ]; do
  _lq_link=$(readlink "$_lq_self")
  case "$_lq_link" in /*) _lq_self=$_lq_link ;; *) _lq_self="$(dirname "$_lq_self")/$_lq_link" ;; esac
done
_lq_lib="$(CDPATH='' cd -- "$(dirname "$_lq_self")" && pwd)/lib/linear-query.sh"
# shellcheck source=hooks/lib/linear-query.sh
[ -r "$_lq_lib" ] && . "$_lq_lib"

input=$(cat)
command -v jq >/dev/null 2>&1 || exit 0
cmd=$(jq -r '.tool_input.command // ""' <<<"$input" 2>/dev/null)
[ -z "$cmd" ] && exit 0

# Detect on the command STRUCTURE, not string data: commit messages
# (`-m "…"`, `-F - <<EOF …`) and echoed text routinely contain literal
# "git checkout -b …" that must NOT be read as a real branch creation. Drop the
# spans bash treats as DATA — heredoc BODIES, here-strings, quoted spans,
# comments — and scan only what is left.
#
# This used to be `scan="${cmd%%<<*}"`, which truncated the command at the FIRST
# `<<`, so a branch create that FOLLOWED a heredoc was invisible here and the
# gate failed OPEN. The shared walk (shell-code-only.sh) holds both directions:
# code after a heredoc is scanned, a create-looking string inside the body is not.
lib="$(dirname "$0")/shell-code-only.sh"
# shellcheck source=hooks/shell-code-only.sh
[ -r "$lib" ] && . "$lib"
# Helper absent (a partial vendor of this hooks dir): fall back to the old
# stripper rather than scanning nothing, which would silently disable the gate.
declare -F shell_code_only >/dev/null 2>&1 \
  || shell_code_only() { printf '%s\n' "${1%%<<*}"; }
# Same story for the operand recovery — identity, not nothing.
declare -F unquote_plain_operands >/dev/null 2>&1 \
  || unquote_plain_operands() { printf '%s\n' "$1"; }
# Un-quote the create-flag operand FIRST. Both strippers drop a quoted span
# whole, so a quoted branch name never survived to the extraction below:
# `-b "me/dev-1-x" origin/main` arrived as `-b  origin/main` (denied, blaming the
# start point) and a trailing `-b "me/dev-1-x"` arrived as `-b ` (no operand —
# no create found, anything allowed). $cmd itself is left untouched; only what
# we SCAN is normalised.
scan=$(shell_code_only "$(unquote_plain_operands "$cmd")")
# A no-op on the walk's output (it already drops quoted spans); this is the line
# that strips them on the fallback path above.
scan=$(printf '%s' "$scan" | sed -E "s/\"[^\"]*\"//g; s/'[^']*'//g")

# Only act on branch CREATION verbs (same detection as linear-startwork.sh).
newbranch=$(grep -oiE '(checkout +-[bB]|switch +-[cC]) +[^ ;&|]+' <<<"$scan" | head -1 | awk '{print $NF}')
# `git worktree add ... -b/-B <branch>` — worktree workflow's create verb.
if [ -z "$newbranch" ] && grep -qiE 'worktree +add' <<<"$scan"; then
  newbranch=$(grep -oiE ' -[bB] +[^ ;&|]+' <<<"$scan" | head -1 | awk '{print $NF}')
fi
if [ -z "$newbranch" ]; then
  newbranch=$(grep -oiE 'git +branch +[^-][^ ;&|]*' <<<"$scan" | head -1 | awk '{print $NF}')
fi
[ -z "$newbranch" ] && exit 0
if [ -z "${LINEAR_DEV_TEAM_ID:-}" ]; then   # unconfigured -> no-op (don't gate)
  echo "branch-name-gate: LINEAR_DEV_TEAM_ID unset — skipped the branch-name and diverged-base checks for '$newbranch'" >&2
  exit 0
fi

deny() {
  jq -n --arg r "$1" '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:$r}}'
  exit 0
}

# Refuse to cut a branch from a LOCAL default branch (main/develop/...) that is
# not an ancestor of its remote. A local `main` once sat on an open PR's head,
# 23 commits ahead of origin/main; every branch cut from it silently carried
# three unmerged PRs (a one-line fix became a 17-file diff). Runs before the
# LINEAR_SKIP hatch: contamination has nothing to do with the branch NAME. Only
# the default branch is checked -- stacking on a local feature branch is
# legitimate; an explicit remote start point (origin/main) never is local.
# Fail-open on anything it cannot resolve. Same verb precedence as above.
create_seg=$(grep -oiE '(checkout +-[bB]|switch +-[cC]) +[^;&|]*' <<<"$scan" | head -1)
[ -z "$create_seg" ] && create_seg=$(grep -oiE 'worktree +add +[^;&|]*' <<<"$scan" | head -1)
[ -z "$create_seg" ] && create_seg=$(grep -oiE 'git +branch +[^-][^;&|]*' <<<"$scan" | head -1)
read -ra seg_words <<<"$create_seg"
verb=$(tr 'A-Z' 'a-z' <<<"${seg_words[0]}")
pos=(); i=1; start_unknown=
[ "$verb" = "worktree" ] || [ "$verb" = "git" ] && i=2
while [ "$i" -lt "${#seg_words[@]}" ]; do
  w=${seg_words[$i]}; w=${w#(}; w=${w%%)*}
  # Redirections are not operands: `2>&1`, `>/dev/null`, or `>` + its target.
  if [[ "$w" =~ ^[0-9]*[\<\>] ]]; then
    [[ "$w" =~ ^[0-9]*[\<\>]+$ ]] && i=$((i+2)) || i=$((i+1)); continue
  fi
  case "$w" in
    '') i=$((i+1)); continue ;;
    -b|-B|-c|-C|--reason) i=$((i+2)); continue ;;
    --orphan|--orphan=*|--) pos=(); start_unknown=1; break ;;
    -*) i=$((i+1)); continue ;;
  esac
  pos+=("$w"); i=$((i+1))
done
# checkout/switch: [NEW] already consumed by -b/-c, pos[0]=start.
# branch: pos[0]=NEW, pos[1]=start.  worktree add: pos[0]=path, pos[1]=start.
case "$verb" in
  checkout|switch) start=${pos[0]} ;;
  *) start=${pos[1]} ;;
esac
# A quoted word in the create segment is dropped from $scan (only the branch
# operand itself is un-quoted above), which shifts the positional parse:
# `-b x "origin/main"` would read as an implicit-HEAD cut. Can't parse it
# faithfully -> fail open rather than deny the very remedy this check suggests.
grep -qE "(checkout +-[bB]|switch +-[cC]|worktree +add|git +branch)[^;&|]*[\"']" \
  <<<"$(unquote_plain_operands "$cmd")" && start_unknown=1
# Repo the create runs in: the session cwd, then every `cd` BEFORE the create
# (a `cd` into the new worktree afterwards is irrelevant), then the create's
# OWN `git -C` -- each relative one resolved against the previous, as bash would.
resolve_dir() {  # $1 = path, $2 = base
  local d=${1/#\~/$HOME}
  case "$d" in /*) printf '%s' "$d" ;; *) printf '%s/%s' "$2" "$d" ;; esac
}
repo_dir=$(jq -r '.cwd // ""' <<<"$input" 2>/dev/null)
[ -z "$repo_dir" ] && repo_dir=$PWD
prefix=${scan%%"$create_seg"*}
while read -r d; do
  [ -n "$d" ] && repo_dir=$(resolve_dir "$d" "$repo_dir")
done < <(grep -oE '(^|[;&|(] *)cd +[^ ;&|)]+' <<<"$prefix" | awk '{print $NF}')
# The create's own git invocation: text after the last `git ` with no command
# separator in between (`git -C X worktree add`, `git -C X checkout -b`).
# (Last command of the prefix, then after its FIRST `git ` -- a longest match
# on `*git ` would eat a `-C .../legit` path.)
inv=${prefix##*[;&|$'\n']}
case "$inv" in *git\ *) inv=${inv#*git } ;; *) inv= ;; esac
c_dir=$(grep -oE '(^| )-C +[^ ]+' <<<" $inv" | tail -1 | awk '{print $NF}')
[ -n "$c_dir" ] && repo_dir=$(resolve_dir "$c_dir" "$repo_dir")
if [ -z "$start_unknown" ] && [ -d "$repo_dir" ] && command -v git >/dev/null 2>&1; then
  g() { git -C "$repo_dir" "$@" 2>/dev/null; }
  # `main`, `@`, implicit HEAD all resolve to refs/heads/<b>; a SHA, `main~0`
  # or a remote ref does not, and is never checked (an explicit SHA is the
  # deliberate way to keep local commits on a new branch).
  ref=$(g rev-parse --symbolic-full-name "${start:-HEAD}") || ref=
  b=
  case "$ref" in refs/heads/*) b=${ref#refs/heads/} ;; esac
  if [ -n "$b" ]; then
    is_default=
    case "$b" in main|master|develop|trunk) is_default=1 ;; esac
    g for-each-ref --format='%(symref:lstrip=3)' 'refs/remotes/*/HEAD' | grep -qxF "$b" && is_default=1
    # rev-parse prints `X@{upstream}` even when it FAILS (upstream gone), so
    # the exit code, not the output, decides.
    up=$(g rev-parse --symbolic-full-name "refs/heads/$b@{upstream}") || up=
    [ -z "$up" ] && g show-ref --verify -q "refs/remotes/origin/$b" && up="refs/remotes/origin/$b"
    if [ -n "$is_default" ] && [ -n "$up" ]; then
      g merge-base --is-ancestor "refs/heads/$b" "$up"
      # Exactly 1 = "not an ancestor". Any other failure is git erroring -> fail open.
      if [ $? -eq 1 ]; then
        upn=${up#refs/remotes/}
        ahead=$(g rev-list --count "$up..refs/heads/$b")
        deny "Refusing to cut '$newbranch' from local '$b' in $repo_dir: it is NOT an ancestor of '$upn' ($ahead commit(s) on '$b' that '$upn' lacks — usually another PR's unmerged work). The new branch and its PR would inherit them. Cut from the remote ref instead (git fetch, then e.g. git worktree add -b $newbranch <path> $upn), and repair the local branch with: git branch -f $b $upn (only after confirming those commits live on a pushed branch). To deliberately keep those commits on the new branch, start it from an explicit SHA (git checkout -b $newbranch <sha>)."
      fi
    fi
  fi
fi

# Escape hatch (owner-authorized): ticket-less branches. Read from $scan, not the
# raw command: a heredoc body or commit message that MENTIONS the hatch is prose,
# not a use of it, and must not disarm the gate.
[[ "$scan" == *"LINEAR_SKIP=1"* ]] && exit 0

# Hard floor: the branch MUST carry a ticket token or the tracker can't link the PR.
num=$(grep -oiE "${PREFIX}-[0-9]+" <<<"$newbranch" | head -1 | grep -oE '[0-9]+')
if [ -z "$num" ]; then
  deny "Branch '$newbranch' has no ${PREFIX}-NNN token, so Linear can't link the PR to a ticket. Look up the ticket's exact branch name — get_issue(<ID>) → gitBranchName — and create from that (e.g. git checkout -b me/${PREFIX}-<n>-<slug>). Use LINEAR_SKIP=1 for genuinely ticket-less branches."
fi

# Need curl + the shared transport + key to verify the canonical name; if any
# is unavailable, fail-open (the token floor already passed).
command -v curl >/dev/null 2>&1 || exit 0
declare -F linear_issue_query >/dev/null 2>&1 || exit 0
key=$(linear_key)
[ -z "$key" ] && exit 0

resp=$(linear_issue_query "$key" "$num" "identifier branchName")
canonical=$(jq -r '.data.issues.nodes[0].branchName // ""' <<<"$resp" 2>/dev/null)

# API error / ticket not found -> fail-open (the token floor is enough to link).
[ -z "$canonical" ] && exit 0

if [ "$newbranch" != "$canonical" ]; then
  deny "Use Linear's exact branch name for this ticket: '$canonical' (you proposed '$newbranch'). Re-run: git checkout -b $canonical"
fi

exit 0
