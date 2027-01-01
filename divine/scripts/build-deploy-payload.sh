#!/usr/bin/env bash
set -euo pipefail

# Builds and validates the repository_dispatch payload that triggers
# divinevideo/divine-iac-coreconfig's image-deploy workflow for Osprey's
# allowlisted stateless production workloads (divine-iac-coreconfig#3860).
#
# Fail-closed rules:
#   - Only runs on push to refs/heads/main in divinevideo/osprey.
#   - Requires AUTO_DEPLOY_PRODUCTION=true in the environment.
#   - Includes only the three unheld stateless production images:
#       osprey-coordinator, osprey-divine-worker, osprey-nostr-bridge
#   - Explicitly excludes:
#       * osprey-ui (TODO(divinevideo/divine-iac-coreconfig#1819): HTTPRoute exposure hold)
#       * osprey-clickhouse-schema (divine-iac-coreconfig#3645: schema app, never auto-deployed)
#       * osprey-worker (upstream worker, not in coreconfig allowlist)
#       * stateful stacks (osprey-kafka, osprey-postgres, osprey-etcd)

if [[ $# -ne 6 ]]; then
  echo "usage: $0 <event-name> <ref> <sha> <repository> <ref-name> <digest-dir>" >&2
  exit 2
fi

event_name="$1"
ref="$2"
sha="$3"
repository="$4"
ref_name="$5"
digest_dir="$6"

auto_deploy_production="${AUTO_DEPLOY_PRODUCTION:-false}"
if [[ "$auto_deploy_production" != "true" ]]; then
  echo "AUTO_DEPLOY_PRODUCTION must be 'true' to build a production deploy payload (got '${auto_deploy_production}')" >&2
  exit 1
fi

if [[ "$event_name" != "push" || "$ref" != "refs/heads/main" || "$ref_name" != "main" ]]; then
  echo "Osprey production deploy dispatch requires a push to refs/heads/main (got event='${event_name}', ref='${ref}', ref_name='${ref_name}')" >&2
  exit 1
fi

if [[ "$repository" != "divinevideo/osprey" ]]; then
  echo "Unexpected source repository '${repository}'; expected 'divinevideo/osprey'" >&2
  exit 1
fi

if [[ ! "$sha" =~ ^[0-9a-f]{40}$ ]]; then
  echo "sha must be a 40-character lowercase hex commit SHA (got '${sha}')" >&2
  exit 2
fi

if [[ ! -d "$digest_dir" ]]; then
  echo "digest directory does not exist: ${digest_dir}" >&2
  exit 2
fi

short_sha="${sha:0:7}"

# Exact allowlisted stateless production workloads (excluding osprey-ui per #1819
# and osprey-clickhouse-schema per #3645).
expected_images=(
  "osprey-coordinator"
  "osprey-divine-worker"
  "osprey-nostr-bridge"
)

# Reject any unexpected files in digest_dir so held or unallowlisted images
# cannot silently slip into a dispatch directory.
shopt -s nullglob
digest_files=("$digest_dir"/*)
shopt -u nullglob

for file in "${digest_files[@]}"; do
  base="$(basename "$file")"
  allowed=false
  for image in "${expected_images[@]}"; do
    if [[ "$base" == "${image}.json" ]]; then
      allowed=true
      break
    fi
  done
  if [[ "$allowed" != "true" ]]; then
    echo "Unexpected file in digest directory: ${base}" >&2
    exit 1
  fi
done

images_json="[]"
for image in "${expected_images[@]}"; do
  digest_file="${digest_dir}/${image}.json"
  if [[ ! -f "$digest_file" ]]; then
    echo "Missing digest metadata file for allowlisted image '${image}': ${digest_file}" >&2
    exit 1
  fi

  entry_name="$(jq -er '.name' "$digest_file")"
  entry_tag="$(jq -er '.tag' "$digest_file")"
  entry_digest="$(jq -er '.digest' "$digest_file")"

  if [[ "$entry_name" != "$image" ]]; then
    echo "Digest file '${digest_file}' declared image '${entry_name}', expected '${image}'" >&2
    exit 1
  fi

  if [[ "$entry_tag" != "$short_sha" ]]; then
    echo "Image '${image}' tag '${entry_tag}' does not match expected short SHA '${short_sha}'" >&2
    exit 1
  fi

  if [[ ! "$entry_digest" =~ ^sha256:[0-9a-f]{64}$ ]]; then
    echo "Image '${image}' digest must match sha256:<64 lowercase hex> (got '${entry_digest}')" >&2
    exit 1
  fi

  images_json="$(
    jq -cn \
      --argjson acc "$images_json" \
      --arg name "$entry_name" \
      --arg tag "$entry_tag" \
      --arg digest "$entry_digest" \
      '$acc + [{name: $name, tag: $tag, digest: $digest}]'
  )"
done

payload="$(
  jq -cn \
    --argjson images "$images_json" \
    --arg repository "$repository" \
    --arg sha "$sha" \
    --arg ref_name "$ref_name" \
    '{
      event_type: "image-deploy",
      client_payload: {
        application: "osprey",
        environments: ["production"],
        auto_promote: true,
        images: $images,
        source_repo: $repository,
        source_sha: $sha,
        source_ref: $ref_name
      }
    }'
)"

# Final contract check mirroring divine-iac-coreconfig/.github/workflows/image-deploy.yaml.
if ! jq -e --arg short_sha "$short_sha" '
  .event_type == "image-deploy" and
  .client_payload.application == "osprey" and
  .client_payload.environments == ["production"] and
  .client_payload.auto_promote == true and
  (.client_payload.images | map(.name) == ["osprey-coordinator", "osprey-divine-worker", "osprey-nostr-bridge"]) and
  (.client_payload.images | any(.name == "osprey-ui" or .name == "osprey-clickhouse-schema" or .name == "osprey-worker") | not) and
  (.client_payload.images | all(
    (.tag | type == "string") and
    (.tag == $short_sha) and
    (.tag | test("\\A[0-9a-f]{7,40}\\z")) and
    (.digest | type == "string") and
    (.digest | test("\\Asha256:[0-9a-f]{64}\\z"))
  )) and
  (.client_payload.source_repo == "divinevideo/osprey") and
  (.client_payload.source_sha | test("\\A[0-9a-f]{40}\\z")) and
  (.client_payload.source_ref == "main")
' >/dev/null <<<"$payload"; then
  echo "Generated payload violated divine-iac-coreconfig osprey image-deploy contract" >&2
  exit 1
fi

printf '%s\n' "$payload"
