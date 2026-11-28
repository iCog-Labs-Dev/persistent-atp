#!/usr/bin/env bash
# Run one isolated deployed case with the existing acceptance-client arguments.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
: "${COMPOSE_PROJECT_NAME:?set a dedicated atp-acceptance-* project}"
case "$COMPOSE_PROJECT_NAME" in atp-acceptance-*) ;; *) exit 2 ;; esac
evidence=${1:?usage: test-container-case.sh EVIDENCE_DIRECTORY [CLIENT_ARGUMENTS]}
shift
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd)
test ! -e "$evidence/report.json"
export PERSISTENT_ATP_EVIDENCE="$evidence"
docker run --rm -i --user 0:0 --entrypoint python -e PERSISTENT_ATP_TEST_MODEL_VOLUME \
  -v "$evidence:/evidence" persistent-atp/receiver:local - "$@" <<'PY'
import json,os,sys
from pathlib import Path
override={'services':{'acceptance':{'command':['--trusted-http-host','receiver',*sys.argv[1:]]}}}
cache=os.environ.get('PERSISTENT_ATP_TEST_MODEL_VOLUME')
if cache:override['volumes']={'model-assets':{'external':True,'name':cache}}
Path('/evidence/case.override.json').write_text(json.dumps(override))
PY
compose=(docker compose -f compose.full.yaml -f "$evidence/case.override.json" --profile live-acceptance)
"${compose[@]}" up -d
"${compose[@]}" wait acceptance || true
# Some Compose versions omit an already-exited client from `wait`.
client_status=$("${compose[@]}" ps -a --format '{{.ExitCode}}' acceptance)
[[ "$client_status" =~ ^[0-9]+$ ]]
"${compose[@]}" logs --no-color > "$evidence/compose.log"
"${compose[@]}" exec -T provider python /opt/atp/provider-runtime.py observe > "$evidence/provider-after-case.json"
exit "$client_status"
