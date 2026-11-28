#!/usr/bin/env bash
# Installation tools run inside images; Git and Docker are the host prerequisites.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
docker compose --profile reference build reference-init
bash scripts/build-native-images.sh
docker build -f deploy/provider.Dockerfile -t persistent-atp/provider:local .
docker build -f deploy/receiver.Dockerfile --target production -t persistent-atp/receiver-production:local .
docker build -f deploy/receiver.Dockerfile --target acceptance -t persistent-atp/acceptance:local .
docker build -f deploy/omega.Dockerfile -t persistent-atp/omega:local .
