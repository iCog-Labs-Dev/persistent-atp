"""Checks run only in an isolated, non-editable wheel installation."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import omegaclaw
import persistent_atp_client
from context_compiler.budgeting import CanonicalTokenCounter
from mathproof.schemas import load_schema
from mathproof.formal_v2 import MANIFEST_HASH
from omegaclaw.cli import load_config

repo, output = map(Path, sys.argv[1:])
for module, source in [(omegaclaw, repo / "src"),
                       (persistent_atp_client, repo / "packages/persistent-atp-client/src")]:
    assert not Path(module.__file__).resolve().is_relative_to(source.resolve())
for name in ("psycopg", "neo4j", "langgraph"):
    assert importlib.util.find_spec(name) is None, name
assert load_schema("formal-state")["type"] == "object"
assert MANIFEST_HASH.startswith("sha256:")
package = Path(omegaclaw.__file__).parent
for name in ("config/reference.yaml", "config/omega.Dockerfile", "config/deployment-manifest.schema.json",
             "omega_plugin/persistent_atp.metta", "omega_plugin/persistent_atp_channel.py"):
    assert (package / name).is_file(), name
_, state = load_config("reference")
assert state.is_relative_to(Path.cwd()) and not state.is_relative_to(Path(sys.prefix) / "lib")
with patch("requests.get", side_effect=AssertionError("unexpected tokenizer network access")):
    counter = CanonicalTokenCounter()
    assert counter.count("A complete mathematical argument.") > 0
command = Path(sys.executable).parent / "persistent-atp-omega"
result = subprocess.run([str(command), "smoke", "--profile", "reference", "--output", str(output / "smoke")],
    capture_output=True, text=True, timeout=30, check=True)
smoke = json.loads(result.stdout)
assert smoke["audit"]["audit_status"] == "ok" and smoke["audit"]["formal_verified"] is False
launcher = Path(sys.executable).parent / "persistent-atp-with-mork"
missing_env = dict(os.environ)
missing_env.pop("MORK_LIBRARY", None)
missing = subprocess.run([str(launcher), sys.executable, "-c", "pass"],
    capture_output=True, text=True, env=missing_env, timeout=10)
assert missing.returncode != 0 and "MORK_LIBRARY" in missing.stderr
report = {"installed_wheels": True, "excluded_drivers_absent": True,
    "packaged_assets": True, "offline_tokenizer": True, "reference_smoke": True,
    "installed_launcher": True, "formal_verified": False}
(output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
print(json.dumps(report, sort_keys=True))
