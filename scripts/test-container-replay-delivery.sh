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
  -e PERSISTENT_ATP_TEST_MODEL_VOLUME -e PERSISTENT_ATP_EVIDENCE -e PERSISTENT_ATP_REPLAY_RECOVERY \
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
  'environment':{'REPLAY_FAULT_HOLD_SECONDS':'15' if os.environ.get('PERSISTENT_ATP_REPLAY_RECOVERY')=='1' else '0',
   'REPLAY_LEGACY_CONTROL':'0' if os.environ.get('PERSISTENT_ATP_REPLAY_RECOVERY')=='1' else '1'},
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
if [[ "${PERSISTENT_ATP_REPLAY_RECOVERY:-0}" == 1 ]]; then
  deadline=$((SECONDS + 600))
  while [[ ! -f "$evidence/replay-delivery-fault.json" ]] && (( SECONDS < deadline )); do sleep 1; done
  test -f "$evidence/replay-delivery-fault.json"
  "${compose[@]}" exec -T provider python /opt/atp/provider-runtime.py observe > "$evidence/provider-before-restart.json"
  "${compose[@]}" kill -s KILL receiver provider
  "${compose[@]}" up -d --force-recreate provider receiver
fi
client_status=0
"${compose[@]}" wait acceptance || client_status=$?
client_status=$("${compose[@]}" ps -a --format '{{.ExitCode}}' acceptance)
[[ "$client_status" =~ ^[0-9]+$ ]]
"${compose[@]}" logs --no-color > "$evidence/compose.log"
"${compose[@]}" exec -T provider python /opt/atp/provider-runtime.py observe > "$evidence/provider-after-fault.json"
if [[ "${PERSISTENT_ATP_REPLAY_RECOVERY:-0}" == 1 ]]; then
  docker run --rm --entrypoint python -v "$evidence:/evidence:ro" persistent-atp/acceptance:local -c '
import json
from pathlib import Path
from omegaclaw.replay_recovery_evidence import assess
p=Path("/evidence")
read=lambda n:json.loads((p/n).read_text())
result=assess(read("replay-delivery-fault.json"),read("provider-before-restart.json"),
 read("provider-after-fault.json"),read("report.json"),export=(p/"proof-export.json").read_bytes(),operations=read("operations.json"))
print(json.dumps(result,sort_keys=True))' > "$evidence/replay-recovery-check.json"
  test "$client_status" = 0
  exit
fi
docker run --rm --entrypoint python -v "$evidence:/evidence:ro" \
  -v "$PWD/scripts/check-replay-delivery.py:/check.py:ro" persistent-atp/acceptance:local /check.py \
  > "$evidence/replay-delivery-check.json"
test "$client_status" = 1
