#!/usr/bin/env bash
# Run against a paired Mathematics-ai-atp checkout with its CPU dependencies installed.
set -euo pipefail
if [[ $# != 1 ]]; then
  echo "usage: bash scripts/test-native-tactic-construction.sh PROVIDER_CHECKOUT" >&2
  exit 2
fi
provider_dir=$(cd "$1" && pwd)
integration_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
: "${MATHS_AI_GNN_BUNDLE:?set the published accepted GNN bundle directory}"
: "${MATHS_AI_FROZEN_PANTOGRAPH:?set the pinned Pantograph checkout}"
: "${MATHS_AI_FROZEN_SOURCE_ROOT:?set the pinned Mathlib project directory}"
export MATHS_AI_CONSTRUCTION_REQUIRED=1
export MATHS_AI_FROZEN_IMPORTS=Init,Mathlib
export OMP_NUM_THREADS=1
export MKL_NUM_THREADS=1
"${PROVIDER_TEST_PYTHON:-$provider_dir/.venv/bin/python}" - \
  "$provider_dir" "$integration_dir" <<'PY'
from pathlib import Path
import hashlib, json, sys
provider, root = Path(sys.argv[1]), Path(sys.argv[2])
runtime = json.loads((root/'deploy/runtime-manifest.json').read_text())['provider']
files = json.loads((root/runtime['paired_manifest']['path']).read_text())['files']
files.update(json.loads((root/runtime['replay_manifest']['path']).read_text())['files'])
for extension in runtime.get('extensions', []):
    files.update(json.loads((root/extension['manifest']['path']).read_text())['files'])
for name, expected in files.items():
    path = provider / name
    if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
        raise SystemExit('paired provider source differs: ' + name)
print('Paired provider source matches the construction manifest.')
PY
cd "$provider_dir"
exec "${PROVIDER_TEST_PYTHON:-$provider_dir/.venv/bin/python}" -m pytest -q --tb=short \
  maths_ai/accepted_gnn/tests/test_constructed_actions.py \
  maths_ai/accepted_gnn/tests/test_local_applications.py \
  maths_ai/accepted_gnn/tests/test_progress_guard.py \
  maths_ai/formal/tests/test_progress_guard_native.py \
  maths_ai/formal/tests/test_constructed_native.py \
  maths_ai/formal/tests/test_frozen_native.py
