#!/usr/bin/env bash
# Required asset/native/reuse gates on a provisioned Linux amd64 Docker host.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
evidence=${1:?usage: release-native-acceptance.sh NEW_EVIDENCE_DIRECTORY}
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd)
test ! -e "$evidence/native/native-provider-coverage.json"
: "${COMPOSE_PROJECT_NAME:?use a dedicated atp-acceptance-release-* project}"
case "$COMPOSE_PROJECT_NAME" in atp-acceptance-release-*) ;; *) exit 2 ;; esac
: "${PERSISTENT_ATP_DB_PASSWORD:?set an isolated deployment password}"
compose=(docker compose -f compose.full.yaml)
cleanup() {
  "${compose[@]}" logs --no-color > "$evidence/compose.log" 2>&1 || true
  "${compose[@]}" down > "$evidence/cleanup.log" 2>&1 || true
}
trap cleanup EXIT
bash scripts/build-containers.sh > "$evidence/build.log" 2>&1
# Compare checkout bytes with inventories extracted by immutable built image ID.
docker run --rm --network none --read-only --entrypoint cat persistent-atp/receiver:local /opt/atp/runtime-source.json > "$evidence/source.json"
"${PERSISTENT_ATP_PYTHON:-python}" -m omegaclaw.deployment_manifest --manifest deploy/runtime-manifest.json --root . \
  verify-image-sources --output "$evidence/image-sources.json"
"${compose[@]}" up -d --wait provider
"${compose[@]}" run --rm binding-init
"${compose[@]}" exec -T provider cat /opt/atp/native/evidence/lean-build.json > "$evidence/lean-build.json"
docker stats --no-stream --format '{{json .}}' > "$evidence/container-stats.jsonl"
mkdir -p "$evidence/native"
"${compose[@]}" run --rm --no-deps --user 0:0 -v "$evidence/native:/evidence" provider native-test
bash scripts/test-container-mathlib-reuse.sh "$evidence/controlled-reuse"
docker image inspect persistent-atp/native-assets:local persistent-atp/provider:local \
  persistent-atp/receiver-production:local persistent-atp/acceptance:local > "$evidence/images.json"
