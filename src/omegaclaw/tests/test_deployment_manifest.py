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
