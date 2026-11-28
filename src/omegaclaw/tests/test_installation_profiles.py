"""Deployment commands must not depend on the source checkout or optional stores."""
import json
from pathlib import Path
import subprocess
import sys

from omegaclaw.cli import load_config


def test_bundled_configuration_keeps_state_in_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _, root = load_config("reference")
    assert root == tmp_path / "tmp/runs/omega-reference-service"


def test_custom_configuration_resolves_its_state_from_the_configuration_directory(tmp_path, monkeypatch):
    config = tmp_path / "configuration" / "receiver.json"
    config.parent.mkdir()
    config.write_text(json.dumps({"root": "state"}))
    monkeypatch.chdir(tmp_path)
    _, root = load_config("configuration/receiver.json")
    assert root == config.parent / "state"


def test_reference_smoke_and_missing_persistence_dependency(tmp_path):
    # Fail imports even when a developer's environment happens to contain the extras.
    source = '''
import importlib.abc, runpy, sys
class Excluded(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split('.')[0] in {'neo4j', 'langgraph', 'psycopg'}:
            raise ModuleNotFoundError('excluded integration', name=fullname)
sys.meta_path.insert(0, Excluded())
sys.argv = ['persistent-atp-omega', 'smoke', '--profile', 'reference', '--output', sys.argv[1]]
try:
    runpy.run_module('omegaclaw.cli', run_name='__main__')
except SystemExit as error:
    assert error.code in (0, None)
from artifacts.errors import ArtifactStoreUnavailable
from omegaclaw.service import OperationService
try:
    OperationService(sys.argv[-1] + '/must-not-open', profile='production')
except ArtifactStoreUnavailable as error:
    assert 'persistent-atp[persistence]' in str(error)
else:
    raise AssertionError('missing persistence dependency was accepted')
'''
    result = subprocess.run([sys.executable, "-c", source, str(tmp_path)],
        capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "must-not-open").exists()
