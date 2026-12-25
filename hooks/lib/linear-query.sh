#!/bin/bash
# hooks/lib/linear-query.sh -- the ONE Linear GraphQL transport for hooks.
#
# SOURCED, never executed. It defines functions and nothing else: no globals, no
# `exit`, no `set` -- the caller's shell options and its failure policy are its
# own. This shares the TRANSPORT only: each caller decides what an empty or
# error response means (branch-name-gate fails open, collision-check reports
# DEGRADED, the startwork/reconcile writers no-op). Callers must cope with it
# being absent.
#
# Config via environment, read at CALL time. Nothing has a default team or key:
#   LINEAR_API_KEY      your Linear personal API key, OR
#   LINEAR_KEY_FILE     path to a JSON file holding .env.LINEAR_API_KEY
#   LINEAR_DEV_TEAM_ID  UUID of the team whose issues PREFIX-NNN numbers map to
#   LINEAR_API_URL      tracker GraphQL endpoint (default: Linear's)

# linear_key -- print the API key ($LINEAR_API_KEY, else .env.LINEAR_API_KEY in
# $LINEAR_KEY_FILE), or nothing.
linear_key() {
  if [ -n "${LINEAR_API_KEY:-}" ]; then
    printf '%s' "$LINEAR_API_KEY"
  elif [ -n "${LINEAR_KEY_FILE:-}" ]; then
    jq -r '.env.LINEAR_API_KEY // ""' "$LINEAR_KEY_FILE" 2>/dev/null
  fi
}

# linear_query <key> <graphql> [variables-json] -- POST one request and print the
# RAW response; parsing stays with the caller. Returns non-zero without a request
# for a key holding a quote, backslash or newline, or when the body cannot be
# built or curl fails.
#
# The key goes in via --config, NOT -H: argv is world-readable, so
# `-H "Authorization: $key"` publishes the token to any local user running
# `ps`. printf is a bash builtin and the process substitution is a fork, so the
# key never reaches another process's argv either. A shell function's
# arguments are not argv.
linear_query() {
  local body
  case $1 in *[\"\\]*|*$'\n'*) return 1 ;; esac  # would end the config line early
  body=$(jq -cn --arg q "$2" --argjson v "${3:-null}" \
    'if $v == null then {query:$q} else {query:$q,variables:$v} end') || return 1
  curl -s --max-time 8 -X POST "${LINEAR_API_URL:-https://api.linear.app/graphql}" \
    --config <(printf 'header = "Authorization: %s"\n' "$1") \
    -H "Content-Type: application/json" \
    -d "$body"
}

# linear_issue_query <key> <number> <node-selection> -- look up issue <number>
# in $LINEAR_DEV_TEAM_ID; prints the raw `{"data":{"issues":{"nodes":[...]}}}`
# response. Returns 1 without a request when the team is unset, the number is not
# digits, or the team id holds anything but letters, digits and dashes.
linear_issue_query() {
  [ -n "${LINEAR_DEV_TEAM_ID:-}" ] || return 1
  case $2 in ''|*[!0-9]*) return 1 ;; esac                        # both go into the query text
  case $LINEAR_DEV_TEAM_ID in *[!0-9A-Za-z-]*) return 1 ;; esac
  linear_query "$1" "query { issues(filter: { number: { eq: $2 }, team: { id: { eq: \"${LINEAR_DEV_TEAM_ID}\" } } }) { nodes { $3 } } }"
}
