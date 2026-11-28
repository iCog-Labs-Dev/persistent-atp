#!/usr/bin/env bash
# A dedicated fault case; requires configured live intake credentials.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
: "${COMPOSE_PROJECT_NAME:?set a dedicated atp-acceptance-replay-* project}"
case "$COMPOSE_PROJECT_NAME" in atp-acceptance-replay-*) ;; *) exit 2 ;; esac
evidence=${1:?usage: test-container-replay-delivery.sh NEW_EVIDENCE_DIRECTORY}
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd)
test ! -e "$evidence/report.json"
export PERSISTENT_ATP_EVIDENCE="$evidence"
docker run --rm -i --user 0:0 --entrypoint python -e REPOSITORY_ROOT="$PWD" \
  -e PERSISTENT_ATP_TEST_MODEL_VOLUME -e PERSISTENT_ATP_EVIDENCE \
  -v "$evidence:/evidence" persistent-atp/receiver:local - <<'PY'
import json,os
from pathlib import Path
root=os.environ['REPOSITORY_ROOT']; out=Path('/evidence')
policy={'initial':{'max_steps':48,'wall_clock_ms':30000},'candidate':{'max_steps':48,'wall_clock_ms':30000},
 'parent':{'max_steps':48,'wall_clock_ms':30000},'replay':{'max_steps':64,'wall_clock_ms':15000},
 'total_search_steps':48,'total_replay_steps':64,'max_parent_attempts':1,'max_research':0}
(out/'one-cycle-policy.json').write_text(json.dumps(policy))
override={'services':{
 'replay-delivery-proxy':{'image':'persistent-atp/receiver:local','user':'0:0','entrypoint':['python','/proxy.py'],
  'volumes':[{'type':'bind','source':root+'/scripts/replay-delivery-proxy.py','target':'/proxy.py','read_only':True},
   {'type':'bind','source':os.environ.get('PERSISTENT_ATP_EVIDENCE',root+'/.runs/replay-fault'),'target':'/evidence'}],
  'depends_on':{'provider':{'condition':'service_healthy'}},
  'healthcheck':{'test':['CMD','python','-c','import urllib.request; urllib.request.urlopen("http://127.0.0.1:8001/proxy-health",timeout=2)'],'interval':'2s','timeout':'3s','retries':10}},
 'receiver':{'environment':{'PERSISTENT_ATP_FORMAL_URL':'http://replay-delivery-proxy:8001'},
  'depends_on':{'replay-delivery-proxy':{'condition':'service_healthy'}}},
 'acceptance':{'command':['--trusted-http-host','receiver','--policy','/evidence/one-cycle-policy.json']}}}
cache=os.environ.get('PERSISTENT_ATP_TEST_MODEL_VOLUME')
if cache:override['volumes']={'model-assets':{'external':True,'name':cache}}
(out/'fault.override.json').write_text(json.dumps(override))
PY
compose=(docker compose -f compose.full.yaml -f "$evidence/fault.override.json" --profile live-acceptance)
"${compose[@]}" up -d
client_status=0
"${compose[@]}" wait acceptance || client_status=$?
"${compose[@]}" logs --no-color > "$evidence/compose.log"
"${compose[@]}" exec -T provider python /opt/atp/provider-runtime.py observe > "$evidence/provider-after-fault.json"
docker run --rm --entrypoint python -v "$evidence:/evidence:ro" \
  -v "$PWD/scripts/check-replay-delivery.py:/check.py:ro" persistent-atp/acceptance:local /check.py \
  > "$evidence/replay-delivery-check.json"
test "$client_status" = 1
