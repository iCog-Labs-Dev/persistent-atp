#!/usr/bin/env bash
# Build real wheels and exercise the installed commands away from the checkout.
set -euo pipefail
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)
destination=${1:?usage: check-installed-package.sh NEW_OUTPUT_DIRECTORY}
mkdir -p "$destination"
destination=$(cd "$destination" && pwd)
test ! -e "$destination/environment"
uv build --wheel --project "$repo/packages/persistent-atp-client" --out-dir "$destination/wheels"
uv build --wheel --project "$repo" --out-dir "$destination/wheels"
uv export --project "$repo" --locked --extra dev --no-hashes --no-emit-project \
  --no-emit-package persistent-atp-client --output-file "$destination/dependencies.txt" > /dev/null
uv venv --python 3.13 "$destination/environment"
uv pip install --python "$destination/environment/bin/python" -r "$destination/dependencies.txt" "$destination"/wheels/*.whl
python="$destination/environment/bin/python"
env -u PYTHONPATH PYTHON_DOTENV_DISABLED=1 "$python" -m omegaclaw.deployment_manifest \
  --manifest "$repo/deploy/runtime-manifest.json" --root "$repo" \
  prepare-tokenizer --destination "$destination/tokenizer"
mkdir "$destination/elsewhere"
cd "$destination/elsewhere"
env -u PYTHONPATH PYTHON_DOTENV_DISABLED=1 TIKTOKEN_CACHE_DIR="$destination/tokenizer" \
  "$python" "$repo/scripts/installed-package-probe.py" "$repo" "$destination"
