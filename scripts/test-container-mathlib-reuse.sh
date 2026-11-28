#!/usr/bin/env bash
# Controlled candidates/tactics, actual pinned Lean elaboration and replay.
# This does not claim live lemma invention or trained proposal selection.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
evidence=${1:?usage: test-container-mathlib-reuse.sh EVIDENCE_DIRECTORY}
mkdir -p "$evidence"
evidence=$(cd "$evidence" && pwd)
compose=(docker compose -f compose.full.yaml)
"${compose[@]}" run --rm --no-deps --user 0:0 --entrypoint python \
  -v "$evidence:/evidence" provider -c 'import os; os.chown("/evidence",10001,10001)'
"${compose[@]}" run --rm --no-deps --entrypoint python --workdir /workspace \
  -v "$PWD/src:/workspace/src:ro" \
  -v "$PWD/mork:/workspace/mork:ro" \
  -v "$PWD/packages/persistent-atp-client/src:/workspace/sdk:ro" \
  -v "$PWD/schemas:/workspace/schemas:ro" \
  -v "$PWD/fixtures:/workspace/fixtures:ro" \
  -v "$PWD/scripts/required-tests.py:/workspace/required-tests.py:ro" \
  -v "$evidence:/evidence" -v "${COMPOSE_PROJECT_NAME:-persistent-atp-full}_installation:/installation:ro" \
  -e PYTHONPATH=/workspace/src:/workspace/sdk:/workspace:/opt/atp/provider:/opt/atp/admin/lib/python3.11/site-packages \
  -e OMEGA_MATHLIB_REQUIRED=1 -e OMEGA_TEST_REUSE_ENVIRONMENT=/evidence/controlled-reuse-profile.json \
  provider -c '
import json,os,subprocess,sys
from pathlib import Path
from commit_gate.canon import canonical_json,content_hash
from omegaclaw.reuse_environment import load_profile,validate_profile
p=load_profile("/installation/reuse-environment.json")
# The existing controlled fixture uses its own deployment labels. Preserve all
# native asset pins and validate again; never alter the installation binding.
p.update(deployment_id="fixture",environment_id="fixture-lean")
p["environment_hash"]=content_hash({"environment_id":p["environment_id"],"manifest":p["provider_manifest"]})
validate_profile(p)
Path(os.environ["OMEGA_TEST_REUSE_ENVIRONMENT"]).write_bytes(canonical_json(p))
scope="src/omegaclaw/tests/test_mathlib_reuse_integration.py"
raise SystemExit(subprocess.call([sys.executable,"/workspace/required-tests.py","--require",scope,"--minimum",scope+"=5",
 "--report","/evidence/controlled-reuse-coverage.json","--","-q","--tb=short","-p","no:cacheprovider",scope]))'
