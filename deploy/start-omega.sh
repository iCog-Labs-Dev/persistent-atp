#!/usr/bin/env bash
set -euo pipefail
export PERSISTENT_ATP_OMEGA_TOKEN
PERSISTENT_ATP_OMEGA_TOKEN=$(cat /installation/receiver-token)
export OMEGA_persistentAtpEnabled=enabled IMPORT_KB_ON_START=0
exec /bin/bash /PeTTa/repos/Omega/entrypoint.sh \
  commchannel=websocket "WS_URL=${OMEGA_WS_URL:-ws://acceptance:8766}" \
  "provider=${PERSISTENT_ATP_OMEGA_PROVIDER:-DeepSeek}" \
  "model=${PERSISTENT_ATP_OMEGA_MODEL:-deepseek-flash}" \
  embeddingprovider=Local GATEWAY_URL=http://localhost:8080 \
  persistentAtpEnabled=enabled persistentAtpWorkspace=reference \
  showStartupVersion=false maxNewInputLoops=24 maxOutputToken=3000 \
  sleepInterval=1 wakeupInterval=3600 maxWakeLoops=0
