"""The installable baseline must not depend on the unpublished advanced fork."""
import json
from pathlib import Path

import pytest

from omegaclaw.deployment_manifest import load_manifest

ROOT = Path(__file__).resolve().parents[3]


def test_selected_installation_uses_the_fetchable_stable_mork_source():
    manifest = load_manifest(ROOT / 'deploy/runtime-manifest.json', root=ROOT)
    assert manifest['sources']['mork'] == {'url': 'https://github.com/trueagi-io/MORK.git',
        'revision': '45bdb9ad94e4a99876d64058d2922be1566bc372'}
    assert 'c065fc42cf308465a413feee3fa3c3c9b2f5804f' not in json.dumps(manifest)


def test_unreviewed_native_source_patch_cannot_replace_checked_build_inputs(tmp_path):
    manifest = json.loads((ROOT / 'deploy/runtime-manifest.json').read_text())
    manifest['native']['cargo_lock'] = {'path': 'patches/unreviewed-advanced-native.patch', 'sha256': '0' * 64}
    path = tmp_path / 'manifest.json'; path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match='missing or changed'):
        load_manifest(path, root=ROOT)
