#!/usr/bin/env bash
# Use the dispatch response as the only source of the child run ID.
set -euo pipefail

workflow=$1
branch=$2
wait_seconds=$3
expected_sha=${4:-}
api_version='X-GitHub-Api-Version: 2026-03-10'
runs="repos/${GITHUB_REPOSITORY}/actions/runs"
summary=${GITHUB_STEP_SUMMARY:?Missing GitHub step summary}

unavailable() {
  echo "::error::Workflow verification unavailable for ${branch}: $1" >&2
  printf 'Workflow verification unavailable for %s: %s\n' "$branch" "$1" >>"$summary"
  exit 2
}

# Never retry a dispatch automatically. A lost response can still have created a run.
if ! run_id="$(timeout 30s gh api -X POST -H "$api_version" \
    "repos/${GITHUB_REPOSITORY}/actions/workflows/${workflow}/dispatches" \
    -f "ref=${branch}" --jq '.workflow_run_id // empty')"; then
  unavailable "dispatch request failed"
fi
if [[ ! "$run_id" =~ ^[1-9][0-9]*$ ]]; then
  unavailable "dispatch did not return a valid run ID"
fi

url="https://github.com/${GITHUB_REPOSITORY}/actions/runs/${run_id}"
printf 'Branch checks for %s: %s\n' "$branch" "$url" >>"$summary"
echo "Watching ${url}" >&2

deadline=$((SECONDS + wait_seconds))
failures=0
while (( SECONDS < deadline )); do
  if response="$(timeout 30s gh api -H "$api_version" "$runs/$run_id" \
      --jq '[.id, .head_branch, .head_sha, .event, .status, (.conclusion // "-")] | @tsv' 2>&1)"; then
    failures=0
    IFS=$'\t' read -r current_id current_branch current_sha event status conclusion <<<"$response" ||
      unavailable "status response could not be read ($url)"
    if [[ "$current_id" != "$run_id" || "$current_branch" != "$branch" || "$event" != workflow_dispatch ||
          -z "$status" || ( -n "$expected_sha" && "$current_sha" != "$expected_sha" ) ]]; then
      unavailable "run identity did not match the requested branch or commit ($url)"
    fi
    if [[ "$status" == completed ]]; then
      printf 'Branch checks for %s completed with %s: %s\n' "$branch" "$conclusion" "$url" >>"$summary"
      if [[ "$conclusion" == success ]]; then
        echo "${run_id}"
        exit 0
      fi
      echo "::error::Child workflow finished with ${conclusion}: ${url}" >&2
      exit 1
    fi
  else
    result=$?
    if [[ "$result" == 124 || "$response" =~ HTTP[[:space:]](404|408|429|5[0-9][0-9]) ||
          "$response" =~ [Rr]ate[[:space:]]limit ]] ||
       [[ "$response" =~ (timeout|timed[[:space:]]out|EOF|could[[:space:]]not[[:space:]]resolve|connection[[:space:]]reset) ]]; then
      failures=$((failures + 1))
      echo "::warning::Temporary error reading run ${run_id} (attempt ${failures}/8)" >&2
      if (( failures >= 8 )); then
        unavailable "repeated temporary errors reading the child status ($url)"
      fi
    else
      unavailable "status request failed ($url)"
    fi
  fi
  sleep 20
done
unavailable "timed out waiting for the child workflow ($url)"
