#!/usr/bin/env bash
# Disposable Compose acceptance. Requires Git/Docker, no host Python environment.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
evidence=${1:-.runs/container-reference}
mkdir -p "$evidence"
export PERSISTENT_ATP_EVIDENCE
PERSISTENT_ATP_EVIDENCE=$(cd "$evidence" && pwd)
export PERSISTENT_ATP_REFERENCE_PORT=0
project="atp-reference-test-$(date +%s)-$$"
compose=(docker compose -p "$project" --profile reference --profile acceptance)
cleanup() {
  "${compose[@]}" logs --no-color > "$PERSISTENT_ATP_EVIDENCE/compose.log" 2>&1 || true
  "${compose[@]}" down --volumes --remove-orphans > /dev/null
}
trap cleanup EXIT
"${compose[@]}" build reference-init
"${compose[@]}" up -d --wait --wait-timeout 180 receiver-reference
"${compose[@]}" run --rm reference-acceptance reference-acceptance --output /evidence/before.json
"${compose[@]}" stop receiver-reference
container=$("${compose[@]}" ps -aq receiver-reference)
test "$(docker inspect --format '{{.State.ExitCode}}' "$container")" = 0
"${compose[@]}" up -d --force-recreate --wait --wait-timeout 180 receiver-reference
"${compose[@]}" run --rm reference-acceptance reference-acceptance --output /evidence/after.json
cmp "$PERSISTENT_ATP_EVIDENCE/before.json" "$PERSISTENT_ATP_EVIDENCE/after.json"
echo "Reference container acceptance passed, including recreation and stable request replay."
