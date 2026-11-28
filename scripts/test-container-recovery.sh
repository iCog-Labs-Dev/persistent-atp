#!/usr/bin/env bash
# Post-completion recovery; this does not claim live frontier restoration.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
: "${COMPOSE_PROJECT_NAME:?set the dedicated atp-acceptance-* project}"
case "$COMPOSE_PROJECT_NAME" in atp-acceptance-*) ;; *) exit 2 ;; esac
evidence=${1:?usage: test-container-recovery.sh EVIDENCE_DIRECTORY}
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd)
export PERSISTENT_ATP_EVIDENCE="$evidence"
compose=(docker compose -f compose.full.yaml --profile live-acceptance)
"${compose[@]}" exec -T provider python /opt/atp/provider-runtime.py observe > "$evidence/provider-before-recovery.json"
"${compose[@]}" exec -T omega cat /PeTTa/repos/Omega/memory/persistent_atp/workflow.json > "$evidence/omega-before-recovery.json"
for target in receiver provider omega; do
  "${compose[@]}" restart "$target"
  deadline=$((SECONDS + 180))
  until "${compose[@]}" exec -T provider python /opt/atp/provider-runtime.py probe > /dev/null 2>&1 && \
        "${compose[@]}" exec -T receiver python -m omegaclaw.deployment probe > /dev/null 2>&1; do
    (( SECONDS < deadline ))
    sleep 1
  done
  "${compose[@]}" run --rm --no-deps --entrypoint python acceptance -c '
import json
from pathlib import Path
from omegaclaw.deployment import request
root=Path("/evidence"); path=root/"assessment-recovered.json"
if not path.exists():path=root/"report.json"
old=json.loads(path.read_text())["status"]
token=Path("/installation/receiver-token").read_text().strip()
new=request("http://receiver:8765/v2/status/reference/"+old["proof_id"],token=token)
assert new==old,(new,old)
print(json.dumps({"status_preserved":True,"proof_id":new["proof_id"],"revision":new["revision"],"formal_verified":new["formal_verified"]}))' \
    > "$evidence/recovery-$target.json"
done
"${compose[@]}" exec -T provider python /opt/atp/provider-runtime.py observe > "$evidence/provider-after-recovery.json"
"${compose[@]}" exec -T omega cat /PeTTa/repos/Omega/memory/persistent_atp/workflow.json > "$evidence/omega-after-recovery.json"
docker run --rm --entrypoint python -v "$evidence:/evidence:ro" persistent-atp/acceptance:local -c '
import json
from pathlib import Path
root=Path("/evidence")
old=json.loads((root/"provider-before-recovery.json").read_text());new=json.loads((root/"provider-after-recovery.json").read_text())
assert old==new,"completed provider work changed or repeated"
old=json.loads((root/"omega-before-recovery.json").read_text());new=json.loads((root/"omega-after-recovery.json").read_text())
for key,task in old["tasks"].items():
 current=new["tasks"][key]
 for field in ("request","created_at","deadline","proof_id","phase"):
  assert current[field]==task[field],field
for key,intent in old["intents"].items():
 current=new["intents"][key]
 for field in ("id","kind","request","fingerprint","ref"):
  assert current.get(field)==intent.get(field),field
print(json.dumps({"passed":True,"scope":"separate post-completion receiver/provider/Omega restarts","native_records_unchanged":True,"task_identity_preserved":True}))' \
  > "$evidence/completed-recovery-check.json"
