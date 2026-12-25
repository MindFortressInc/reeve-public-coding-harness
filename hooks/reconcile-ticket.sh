#!/bin/bash
# reconcile-ticket.sh <TICKET-ID> [<TICKET-ID> ...]   (e.g. DEV-NNN, or bare numbers)
#
# For each ticket: if it has >=1 linked GitHub PR, EVERY linked PR is MERGED into its
# repo's default branch, and the ticket sits in an advance-from state (typically
# In Progress / In Review), advance it to Deployed.
#   - Advance-only: never regresses a state (this is the exact rule that prevents
#     recreating the In Review->In Progress bounce).
#   - Advances FROM an allowlist only (LINEAR_ADVANCE_FROM_STATE_IDS). "started" is
#     not the test: an Epics-style container status is often started-type too, and
#     /flushdeployed parks shipped-but-unfinished containers there -- a started-type
#     rule bounced them straight back to Deployed (we hit this: 9 of 10 within
#     minutes of one sweep). Never touches Backlog/Todo/Epics/Deployed/Done/Canceled.
#   - Skips if ANY linked PR is still open (genuinely mid-flight), or merged into a
#     non-default branch (a stacked PR whose code is still inside an open parent).
#   - Optional deploy proof (RECONCILE_DEPLOY_HEALTH): for a repo whose merge is not
#     its deploy, a merged PR must also be SERVED -- its merge commit an ancestor of
#     the git_sha the repo's /health endpoint reports. A failed deploy leaves the old
#     sha there, so the ticket stays put with a `⏸` line saying why. Repos with no
#     entry advance on merge alone.
#   - Deployed != Done: Done stays a manual, prod-verified promotion. This NEVER sets Done.
#   - Idempotent; fail-open (exit 0 on any missing dep / API error; missing config
#     is named on stderr).
#
# Why: Linear's per-PR automation thrashes on multi-PR (cross-repo) tickets — one PR
# merging while a sibling is still open bounces the issue back to In Progress and the
# later merge often never re-fires, leaving it stuck with all PRs merged.
#
# Callers (the ticket id is always known — work is ticket-driven):
#   - wrapup (Phase 1): reconcile the session's ticket(s).
#   - babysit-prs: parse ticket ids from recently-merged @me PRs and pass them in.
#
# Config via environment (the hook no-ops unless these are set):
#   LINEAR_API_KEY            your Linear personal API key, OR
#   LINEAR_KEY_FILE          path to a JSON file holding .env.LINEAR_API_KEY
#   LINEAR_DEV_TEAM_ID       UUID of the team whose issues these tickets map to
#   LINEAR_DEPLOYED_STATE_ID UUID of the "Deployed" workflow state (started-type)
#   LINEAR_ADVANCE_FROM_STATE_IDS  comma-separated state UUIDs a ticket may be
#                            advanced FROM (typically your "In Progress" and
#                            "In Review"). Required: unset -> no-op.
#   LINEAR_API_URL           tracker GraphQL endpoint (default: Linear's)
#   (key, team and endpoint are read by hooks/lib/linear-query.sh, the shared transport)
#   RECONCILE_DEPLOY_HEALTH  OPTIONAL, space-separated `owner/repo=<health url>` entries:
#                            repos whose merge is not a deploy, and where to read the
#                            served `git_sha`. Unset (the default): merge = deployed.
# (Find the UUIDs with get_team / list_issue_statuses in the Linear MCP, or GraphQL.)

set +e
DEPLOYED="${LINEAR_DEPLOYED_STATE_ID:-}"
ADVANCE_FROM="${LINEAR_ADVANCE_FROM_STATE_IDS:-}"
DEPLOY_HEALTH="${RECONCILE_DEPLOY_HEALTH:-}"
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

# Health URL for a repo whose merge is not its deploy, or "" (merge = deployed).
health_url_for() {
  local want entry u
  want=$(tr '[:upper:]' '[:lower:]' <<<"$1")
  for entry in $DEPLOY_HEALTH; do
    # A listed repo with a blank URL ("owner/repo=") still needs proof; "-" can never prove it.
    [ "$(tr '[:upper:]' '[:lower:]' <<<"${entry%%=*}")" = "$want" ] && { u=${entry#*=}; echo "${u:--}"; return; }
  done
}

# Proof that merge commit $2 of repo $1 is SERVED at health url $3: an ancestor of
# (or equal to) the reported git_sha. Prints the reason and returns 1 when not.
# Both must be hex shas: a ref like `main` would compare `ahead` and prove nothing.
deploy_proven() {
  local served st=
  served=$(curl -s --max-time 8 "$3" </dev/null 2>/dev/null | jq -r '.git_sha // empty' 2>/dev/null)
  # Only a hex sha is ever echoed: the body is remote text an agent reads.
  [[ $served =~ ^[0-9a-f]{7,40}$ ]] || { echo "/health git_sha unreadable"; return 1; }  # whole value, not a line
  if [[ $2 =~ ^[0-9a-f]{7,40}$ ]]; then
    st=$(gh api "repos/$1/compare/$2...$served" --jq '.status' </dev/null 2>/dev/null)
    [ "$st" = "identical" ] || [ "$st" = "ahead" ] && return 0
  fi
  echo "could not confirm /health git_sha ${served:0:10} contains merge ${2:0:10}${st:+ (compare: $st)}"
  return 1
}

if [ -z "${LINEAR_DEV_TEAM_ID:-}" ] || [ -z "$DEPLOYED" ]; then
  echo "reconcile-ticket: LINEAR_DEV_TEAM_ID or LINEAR_DEPLOYED_STATE_ID unset — skipping" >&2
  exit 0
fi
command -v jq   >/dev/null 2>&1 || exit 0
command -v curl >/dev/null 2>&1 || exit 0
command -v gh   >/dev/null 2>&1 || exit 0
declare -F linear_issue_query >/dev/null 2>&1 || { echo "reconcile-ticket: hooks/lib/linear-query.sh not found — skipping" >&2; exit 0; }
ADVANCE_FROM=$(tr -d '[:space:]' <<<"$ADVANCE_FROM")   # "id1, id2" must still match id2
if [ -z "$ADVANCE_FROM" ]; then
  # Configured otherwise but missing the allowlist: say so once (stderr) rather
  # than silently doing nothing -- this variable became required.
  echo "reconcile-ticket: LINEAR_ADVANCE_FROM_STATE_IDS unset — skipping (see README, tracker hygiene)" >&2
  exit 0
fi

key=$(linear_key)
if [ -z "$key" ]; then
  echo "reconcile-ticket: no Linear key (LINEAR_API_KEY or LINEAR_KEY_FILE) — skipping" >&2
  exit 0
fi

reconcile_one() {
  local num="$1"
  [ -z "$num" ] && return 0

  local resp node
  resp=$(linear_issue_query "$key" "$num" "id identifier state { id type } attachments { nodes { url } }")
  node=$(jq -c '.data.issues.nodes[0] // empty' <<<"$resp" 2>/dev/null)
  [ -z "$node" ] && return 0

  local iid ident sid
  iid=$(jq -r '.id' <<<"$node")
  ident=$(jq -r '.identifier' <<<"$node")
  sid=$(jq -r '.state.id' <<<"$node")

  # Only from an advance-from state.
  case ",${ADVANCE_FROM}," in *",${sid},"*) ;; *) return 0 ;; esac

  # GitHub PR URLs from attachments. NOTE: we trust Linear's attachment set as the
  # COMPLETE list of the ticket's PRs — that completeness is guaranteed upstream by
  # branch-name-gate.sh (+ pr-gate.sh), which force every PR onto a ticket-token
  # branch so it auto-links. If a ticket were under-linked (a still-open PR never
  # attached), we could advance early; acceptable because Deployed != Done (a human
  # still gates Done).
  local prs
  prs=$(jq -r '.attachments.nodes[].url' <<<"$node" 2>/dev/null \
        | grep -oiE 'github\.com/[^/]+/[^/]+/pull/[0-9]+' | sort -u)
  [ -z "$prs" ] && return 0

  # Every PR must be merged INTO ITS REPO'S DEFAULT BRANCH; anything else -> bail
  # (leave the ticket alone). A stacked PR merged into its parent's branch reports
  # MERGED while its code has not reached main. One REST call per PR (the core
  # rate-limit pool, not the GraphQL one).
  local pr repo n ok url merge why need_proof=""
  while IFS= read -r pr; do
    [ -z "$pr" ] && continue
    repo=$(sed -E 's#.*github\.com/([^/]+/[^/]+)/pull/[0-9]+.*#\1#i' <<<"$pr")
    n=$(grep -oE '[0-9]+$' <<<"$pr")
    ok=$(gh api "repos/$repo/pulls/$n" \
      --jq 'if .merged and .base.ref == .base.repo.default_branch then "yes " + (.merge_commit_sha // "") else "no" end' 2>/dev/null)
    [ "${ok%% *}" != "yes" ] && return 0
    url=$(health_url_for "$repo")
    merge="${ok#yes }"
    [ -n "$url" ] && need_proof="$need_proof$repo $n ${merge:--} $url"$'\n'
  done <<<"$prs"

  # Merged is not served for a repo with a deploy. Checked only once every PR is
  # merged, so an open sibling still bails silently above.
  while read -r repo n merge url; do
    [ -z "$repo" ] && continue
    why=$(deploy_proven "$repo" "$merge" "$url") || {
      echo "⏸ ${ident}: held — ${repo#*/}#$n merged but not proven served ($why)"
      return 0
    }
  done <<<"$need_proof"

  # All linked PRs merged to their default branch -> advance to Deployed.
  local mq='mutation($id: String!, $sid: String!) { issueUpdate(id: $id, input: { stateId: $sid }) { success } }'
  local mresp
  mresp=$(linear_query "$key" "$mq" "$(jq -n --arg id "$iid" --arg sid "$DEPLOYED" '{id:$id,sid:$sid}')")
  if [ "$(jq -r '.data.issueUpdate.success // false' <<<"$mresp" 2>/dev/null)" = "true" ]; then
    echo "✅ ${ident}: all linked PRs merged → Deployed"
  fi
}

# Accept TICKET-NNN / ticket-NNN / bare number args.
for arg in "$@"; do
  reconcile_one "$(grep -oE '[0-9]+' <<<"$arg" | head -1)"
done
exit 0
