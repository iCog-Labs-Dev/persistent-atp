#!/usr/bin/env bash
# Preserve successful stages; a small MORK test failure must not cancel Mathlib.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
for stage in mork lean-dependencies provider-packages; do
  docker build -f deploy/native.Dockerfile --target "$stage" -t "persistent-atp/native-$stage:local" .
done
docker build -f deploy/native.Dockerfile --target assets -t persistent-atp/native-assets:local .
