"""Remote CI, live execution and distinct-host input bindings are all mandatory."""
from copy import deepcopy
import json
import hashlib
from pathlib import Path

import pytest

from omegaclaw.release_qualification import CORE_JOBS, collect_ci, qualify, reproduce
from omegaclaw.deployment_manifest import IMAGE_TAGS


def reports():
    files = {'src/test.py': '1' * 64}
    source = {'format': 'persistent-atp-image-source-v1', 'scope': 'build-and-release-inputs-v1', 'files': files,
        'sha256': hashlib.sha256(json.dumps(files, sort_keys=True, separators=(',', ':')).encode()).hexdigest()}
    images = {'format': 'persistent-atp-built-image-sources-v1', 'passed': True, 'source': source,
        'images': {role: {'tag': tag, 'image_id': 'sha256:' + f'{i:064x}', 'source': source}
            for i, (role, tag) in enumerate(IMAGE_TAGS.items(), 1)}}
    baseline = {'format': 'persistent-atp-installation-reproduction-v1', 'commit': 'a' * 40,
        'source': source, 'image_sources': deepcopy(images), 'manifest_sha256': 'manifest', 'execution_status': 'passed',
        'host': {'fingerprint': 'host-one', 'os': 'Linux', 'architecture': 'x86_64'},
        'cache_provenance': {'mathlib': 'pinned-cache'}, 'measurements': {'elapsed_seconds': 1}}
    other = deepcopy(baseline); other['host']['fingerprint'] = 'host-two'
    def remote(workflow, jobs):
        return {'format': 'persistent-atp-remote-ci-v1', 'repository': 'owner/repo',
            'run': {'id': 42, 'head_sha': 'a' * 40, 'path': workflow, 'status': 'completed', 'conclusion': 'success',
                'repository': {'full_name': 'owner/repo'}, 'html_url': 'https://github.com/owner/repo/actions/runs/42'},
            'jobs': [{'name': n, 'status': 'completed', 'conclusion': 'success'} for n in jobs]}
    ci = remote('.github/workflows/ci.yml', CORE_JOBS)
    release = remote('.github/workflows/release-acceptance.yml', {'storage', 'native-and-live'})
    release['release_evidence'] = {'source': baseline['source'], 'live_status': {'execution_status': 'passed'}, 'image_sources': deepcopy(images)}
    return baseline, other, ci, release


def test_matching_source_remote_ci_and_distinct_machine_can_be_assessed():
    assert qualify(*reports())['qualified'] is True


@pytest.mark.parametrize('mutation', [
    lambda b, r, c, l: r['host'].update(fingerprint='host-one'),
    lambda b, r, c, l: r.update(source={'sha256': 'changed'}),
    lambda b, r, c, l: r.update(execution_status='failed'),
    lambda b, r, c, l: c['run'].update(head_sha='different'),
    lambda b, r, c, l: c['jobs'].pop(),
    lambda b, r, c, l: c['jobs'][0].update(conclusion='skipped'),
    lambda b, r, c, l: l['release_evidence']['live_status'].update(execution_status='not-requested'),
    lambda b, r, c, l: l['release_evidence'].update(source={'sha256': 'changed'}),
    lambda b, r, c, l: r.update(measurements={}),
    lambda b, r, c, l: r.pop('image_sources'),
    lambda b, r, c, l: l['release_evidence'].pop('image_sources'),
    lambda b, r, c, l: r['image_sources']['images']['provider'].update(source={'sha256': 'stale'}),
    lambda b, r, c, l: l['release_evidence']['image_sources']['images'].pop('omega'),
])
def test_incomplete_release_evidence_cannot_qualify(mutation):
    values = reports(); mutation(*values)
    with pytest.raises(ValueError): qualify(*values)


def test_collect_ci_preserves_read_only_remote_job_evidence():
    baseline, _, ci, _ = reports()
    calls = []
    def api(command, **kwargs):
        calls.append(command)
        return json.dumps({'jobs': ci['jobs'], 'total_count': len(ci['jobs'])} if '/jobs?' in command[-1] else ci['run']).encode()
    result = collect_ci('owner/repo', 42, execute=api)
    assert result['run']['head_sha'] == baseline['commit']
    assert all(command[:4] == ['gh', 'api', '--hostname', 'github.com'] for command in calls)
    assert not any('POST' in command for command in calls)


def test_failed_installation_writes_an_explicit_evidence_record(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[3]
    monkeypatch.setattr('omegaclaw.release_qualification.subprocess.check_output',
        lambda command, **kwargs: ' M tracked.py\n' if 'status' in command else 'a' * 40)
    report = reproduce(root, tmp_path / 'reproduction', run=lambda *a, **k: pytest.fail('dirty checkout cannot build'))
    assert report['execution_status'] == 'failed'
    assert report['measurements']['elapsed_seconds'] >= 0
    assert report['cache_provenance']
    assert json.loads((tmp_path / 'reproduction/reproduction.json').read_text()) == report


def test_release_ci_collection_retains_actual_built_image_inventories():
    import hashlib
    import io
    import zipfile
    _, _, _, release = reports()
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, value in [('source.json', release['release_evidence']['source']),
                ('live-status.json', release['release_evidence']['live_status']),
                ('native/image-sources.json', release['release_evidence']['image_sources'])]:
            archive.writestr(name, json.dumps(value))
    raw = stream.getvalue()
    def api(command, **kwargs):
        endpoint = command[-1]
        if endpoint.endswith('/zip'): return raw
        if '/jobs?' in endpoint: value = {'jobs': release['jobs'], 'total_count': len(release['jobs'])}
        elif '/artifacts?' in endpoint:
            value = {'artifacts': [{'name': 'release-native-' + 'a'*40, 'id': 9,
                'digest': 'sha256:' + hashlib.sha256(raw).hexdigest()}]}
        else: value = release['run']
        return json.dumps(value).encode()
    result = collect_ci('owner/repo', 42, execute=api)
    assert result['release_evidence']['image_sources'] == release['release_evidence']['image_sources']


@pytest.mark.parametrize('stale_image', [False, True])
def test_reproduction_checks_built_images_before_marking_installation_passed(tmp_path, monkeypatch, stale_image):
    from types import SimpleNamespace
    from omegaclaw.deployment_manifest import source_identity
    root = Path(__file__).resolve().parents[3]
    monkeypatch.setattr('omegaclaw.release_qualification.subprocess.check_output',
        lambda command, **kwargs: '' if 'status' in command else 'a' * 40)
    def run(command, **kwargs):
        output = Path(command[-1]); output.mkdir(parents=True)
        for name in ('native/native-provider-coverage.json', 'controlled-reuse/controlled-reuse-coverage.json'):
            path = output / name; path.parent.mkdir()
            path.write_text(json.dumps({'passed': True, 'skipped': 0}))
        source = source_identity(root)
        images = {'format': 'persistent-atp-built-image-sources-v1', 'passed': True, 'source': source,
            'images': {role: {'tag': tag, 'image_id': 'sha256:' + f'{i:064x}', 'source': source}
                for i, (role, tag) in enumerate(IMAGE_TAGS.items(), 1)}}
        if stale_image: images['images']['provider']['source'] = {'sha256': 'old'}
        (output / 'image-sources.json').write_text(json.dumps(images))
        (output / 'lean-build.json').write_text(json.dumps({'cache': 'scripted-evidence'}))
        return SimpleNamespace(returncode=0)
    result = reproduce(root, tmp_path / 'reproduction', run=run)
    assert result['execution_status'] == ('failed' if stale_image else 'passed')
