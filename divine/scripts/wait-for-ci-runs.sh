#!/usr/bin/env bash
set -euo pipefail

# Blocks until all required main push CI workflows have concluded with success
# for HEAD_SHA so production image-deploy dispatches only fire on green pushes.

repo="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
head_sha="${HEAD_SHA:?HEAD_SHA is required}"
attempts="${WAIT_ATTEMPTS:-120}"
interval="${WAIT_INTERVAL_SECONDS:-15}"
missing_limit="${MISSING_RUN_ATTEMPTS:-8}"
required_workflows_csv="${REQUIRED_WORKFLOWS:-code-quality.yml,divine-integration-tests.yml,integration-tests.yml}"

IFS=',' read -r -a workflows <<<"$required_workflows_csv"
if [[ "${#workflows[@]}" -eq 0 ]]; then
  echo "::error::REQUIRED_WORKFLOWS must list at least one workflow" >&2
  exit 2
fi

declare -A passed=()
declare -A missing_counts=()
for wf in "${workflows[@]}"; do
  passed["$wf"]=false
  missing_counts["$wf"]=0
done

for ((attempt = 1; attempt <= attempts; attempt++)); do
  all_passed=true

  for wf in "${workflows[@]}"; do
    if [[ "${passed[$wf]}" == "true" ]]; then
      continue
    fi

    if ! runs="$(
      gh run list \
        --repo "$repo" \
        --workflow "$wf" \
        --commit "$head_sha" \
        --event push \
        --json conclusion,status
    )"; then
      echo "Could not list ${wf} runs for ${head_sha} (attempt ${attempt}/${attempts}); retrying."
      all_passed=false
      continue
    fi

    conclusion="$(jq -r 'map(select(.status == "completed")) | .[0].conclusion // ""' <<<"$runs")"

    case "$conclusion" in
      success)
        echo "Workflow ${wf} passed for ${head_sha}."
        passed["$wf"]=true
        continue
        ;;
      "")
        ;;
      *)
        echo "::error::Workflow ${wf} concluded '${conclusion}' for ${head_sha}; refusing to dispatch production deploy."
        exit 1
        ;;
    esac

    all_passed=false

    if [[ "$(jq -r 'length' <<<"$runs")" -eq 0 ]]; then
      missing_counts["$wf"]=$((missing_counts["$wf"] + 1))
      if ((missing_counts["$wf"] >= missing_limit)); then
        echo "::error::No push run for ${wf} on ${head_sha} after ${missing_limit} checks; refusing to dispatch production deploy."
        exit 1
      fi
    else
      missing_counts["$wf"]=0
    fi

    echo "Waiting for ${wf} to complete for ${head_sha} (attempt ${attempt}/${attempts})."
  done

  if [[ "$all_passed" == "true" ]]; then
    echo "All required main CI workflows passed for ${head_sha}."
    exit 0
  fi

  if ((attempt < attempts)); then
    sleep "$interval"
  fi
done

echo "::error::Timed out waiting for required main CI workflows to pass for ${head_sha}; refusing to dispatch production deploy."
exit 1
