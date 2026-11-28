"""Provisioning rejects drift and incomplete inputs before image promotion."""
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path

import pytest

from omegaclaw.deployment_manifest import load_manifest, prepare_tokenizer, source_identity

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / "deploy/runtime-manifest.json"


def test_checked_manifest_and_unresolved_images():
    manifest = load_manifest(MANIFEST, root=ROOT)
    assert manifest["provider"]["profile"] == "constructed-best-first-v1"
    if any(image is None for image in manifest["images"].values()):
        with pytest.raises(ValueError, match="digests are unresolved"):
            load_manifest(MANIFEST, root=ROOT, require_build_inputs=True)
    else:
        load_manifest(MANIFEST, root=ROOT, require_build_inputs=True)


@pytest.mark.parametrize("change,message", [
    (lambda v: v["native"].update(rustflags=["-C", "target-cpu=native"]), "portable CPU"),
    (lambda v: v["native"]["cargo_lock"].update(path="../outside"), "escapes"),
    (lambda v: v["inputs"][0].update(sha256="0" * 64), "missing or changed"),
    (lambda v: v["provider"].update(profile="frozen-best-first"), "invalid runtime manifest"),
])
def test_drift_is_rejected(tmp_path, change, message):
    value = json.loads(MANIFEST.read_text())
    change(value)
    path = tmp_path / "changed.json"
    path.write_text(json.dumps(value))
    with pytest.raises(ValueError, match=message):
        load_manifest(path, root=ROOT)


def test_tokenizer_initialization_is_idempotent_and_rejects_corruption(tmp_path, monkeypatch):
    manifest = deepcopy(json.loads(MANIFEST.read_text()))
    raw = b"reviewed-vocabulary"
    manifest["assets"]["context_encoding"]["sha256"] = hashlib.sha256(raw).hexdigest()
    calls = []
    def download(*args, **kwargs):
        calls.append(args[0])
        return io.BytesIO(raw)
    monkeypatch.setattr("urllib.request.urlopen", download)
    cache = prepare_tokenizer(manifest, tmp_path)
    assert cache.read_bytes() == raw
    assert cache.stat().st_mode & 0o777 == 0o644
    assert prepare_tokenizer(manifest, tmp_path) == cache
    assert len(calls) == 1
    cache.write_bytes(b"corruption")
    with pytest.raises(ValueError, match="installed tokenizer cache differs"):
        prepare_tokenizer(manifest, tmp_path)
    assert cache.read_bytes() == b"corruption"
    assert len(calls) == 1


def test_untrusted_download_never_publishes_a_cache_file(tmp_path, monkeypatch):
    manifest = json.loads(MANIFEST.read_text())
    monkeypatch.setattr("urllib.request.urlopen", lambda *args, **kwargs: io.BytesIO(b"wrong-vocabulary"))
    with pytest.raises(ValueError, match="downloaded tokenizer vocabulary differs"):
        prepare_tokenizer(manifest, tmp_path)
    assert not list(tmp_path.iterdir())


def test_image_identity_tracks_runtime_changes_without_secrets(tmp_path):
    source = tmp_path / 'src/module.py'
    source.parent.mkdir()
    source.write_text('VERSION = 1\n')
    original = source_identity(tmp_path)
    (tmp_path / '.env').write_text('API_KEY=secret')
    docs = tmp_path / 'docs'
    docs.mkdir()
    (docs / 'notes.md').write_text('operator notes')
    assert source_identity(tmp_path) == original
    source.write_text('VERSION = 2\n')
    assert source_identity(tmp_path)['sha256'] != original['sha256']


def test_source_scope_includes_release_scripts_workflows_and_native_fixtures(tmp_path):
    # These paths previously differed between COPY . and checkout inventories.
    paths = ['scripts/release-live-acceptance.sh', '.github/workflows/release-acceptance.yml',
             'fixtures/formal_v2/native.json', 'fixtures/proof_probe/false.json', 'src/module.py']
    context = tmp_path / 'context'; checkout = tmp_path / 'checkout'
    for name in paths:
        for root in (context, checkout):
            (root / name).parent.mkdir(parents=True, exist_ok=True)
            (root / name).write_text('declared input: ' + name)
    for name in ['.env', 'src/__pycache__/module.pyc', 'scripts/.runs/output.json', 'src/build/temp.py']:
        path = checkout / name; path.parent.mkdir(parents=True, exist_ok=True); path.write_text('excluded')
    assert source_identity(checkout) == source_identity(context)
    assert set(source_identity(checkout)['files']) == set(paths)
    ignore = (ROOT / '.dockerignore').read_text().splitlines()
    assert '!scripts/**' in ignore and '!.github/workflows/**' in ignore
    assert '!fixtures/formal_v2/**' in ignore


@pytest.mark.parametrize('failure', [None, 'stale-image', 'missing-inventory', 'invalid-id'])
def test_built_images_are_compared_by_immutable_id_and_full_source(tmp_path, failure):
    from omegaclaw.deployment_manifest import IMAGE_TAGS, verify_image_sources
    (tmp_path / 'src').mkdir(); (tmp_path / 'src/a.py').write_text('current')
    expected = source_identity(tmp_path)
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        if command[:3] == ['docker', 'image', 'inspect']:
            return json.dumps([{'Id': 'invalid' if failure == 'invalid-id' else 'sha256:'+'a'*64}]).encode()
        assert command[:9] == ['docker', 'run', '--rm', '--network', 'none', '--read-only', '--entrypoint', 'cat', 'sha256:'+'a'*64]
        if failure == 'missing-inventory': raise ValueError('missing inventory')
        value = deepcopy(expected)
        if failure == 'stale-image': value['files']['src/a.py'] = 'b'*64
        return json.dumps(value).encode()
    if failure:
        with pytest.raises(ValueError): verify_image_sources(tmp_path, execute=execute)
    else:
        result = verify_image_sources(tmp_path, execute=execute)
        assert result['passed'] is True
        assert set(result['images']) == set(IMAGE_TAGS)
        assert len(calls) == 2 * len(IMAGE_TAGS)
