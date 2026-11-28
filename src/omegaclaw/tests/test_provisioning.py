import json
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor

import pytest

from omegaclaw.provisioning import initialize_receiver, initialize_binding, publish_once


def test_repeated_and_concurrent_initialization_preserves_identity(tmp_path):
    directory, state = tmp_path / 'installation', tmp_path / 'state'
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(lambda _: initialize_receiver(directory, state), range(8)))
    before = {path.name: path.read_bytes() for path in directory.iterdir()}
    initialize_receiver(directory, state)
    assert before == {path.name: path.read_bytes() for path in directory.iterdir()}
    with pytest.raises(ValueError, match='differs'):
        initialize_receiver(directory, state, profile='production')
    assert before == {path.name: path.read_bytes() for path in directory.iterdir()}


def test_partial_initialization_and_token_drift(tmp_path, monkeypatch):
    directory = tmp_path / 'installation'
    directory.mkdir()
    (directory / '.pending-interrupted').write_bytes(b'incomplete')
    initialize_receiver(directory, tmp_path / 'state')
    token = (directory / 'receiver-token').read_bytes()
    monkeypatch.setenv('PERSISTENT_ATP_OMEGA_TOKEN', 'different-supplied-token-value')
    with pytest.raises(ValueError, match='differs'):
        initialize_receiver(directory, tmp_path / 'state')
    assert (directory / 'receiver-token').read_bytes() == token


def test_publish_never_overwrites_corrupt_or_mismatching_existing_bytes(tmp_path):
    path = tmp_path / 'record'
    publish_once(path, b'original')
    publish_once(path, b'original')
    with pytest.raises(ValueError, match='differs'):
        publish_once(path, b'replacement')
    assert path.read_bytes() == b'original'


def test_binding_validates_existing_files_and_preserves_original_on_drift(tmp_path, monkeypatch):
    # Exercise publication and restart policy; actual native inventory validation
    # is covered by test_reuse_environment and the deployed native acceptance.
    import omegaclaw.reuse_environment as native
    candidate = {'environment': 'original'}
    monkeypatch.setattr(native, 'build_profile', lambda **_: dict(candidate))
    monkeypatch.setattr(native, 'load_profile', lambda path: json.loads(Path(path).read_bytes()))
    monkeypatch.setattr(native, 'binding', lambda profile: {'binding': profile})
    initialize_binding(tmp_path, {})
    original = (tmp_path / 'reuse-environment.json').read_bytes()
    initialize_binding(tmp_path, {})
    candidate['environment'] = 'changed'
    with pytest.raises(ValueError, match='explicit upgrade'):
        initialize_binding(tmp_path, {})
    assert (tmp_path / 'reuse-environment.json').read_bytes() == original
