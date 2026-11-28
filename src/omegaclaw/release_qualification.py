"""Retain installation evidence and assess remote CI plus another host.

Assessment validates supplied evidence; collection uses authenticated read-only
GitHub APIs through gh. It never pushes, dispatches CI, or publishes images.
"""
import argparse
import io
import zipfile
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import resource
import subprocess
import time
import sys

from .coverage_probe import write_report
from .deployment_manifest import load_manifest, source_identity, require_image_sources

CORE_JOBS = {'container-reference', 'core', 'coordinator-runtime', 'installed-package', 'mork-native', 'test (3.11)', 'test (3.13)'}


def host_identity():
    # Retain a fingerprint, never the raw installation's machine identifier.
    path = Path('/etc/machine-id')
    identity = path.read_bytes() if path.is_file() else platform.node().encode()
    return {'fingerprint': 'sha256:' + hashlib.sha256(identity).hexdigest(),
        'os': platform.system(), 'architecture': platform.machine(), 'python': platform.python_version(),
        'cpu_count': os.cpu_count(), 'memory_bytes': os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES')}


def collect_ci(repository, run_id, *, execute=subprocess.check_output):
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repository) or type(run_id) is not int or run_id <= 0:
        raise ValueError('a repository owner/name and positive run ID are required')
    base = f'repos/{repository}/actions/runs/{run_id}'
    def read(path): return json.loads(execute(['gh', 'api', '--hostname', 'github.com', path], timeout=30))
    run = read(base)
    jobs = []
    page = 1
    while True:
        response = read(base + f'/jobs?per_page=100&page={page}')
        jobs.extend(response['jobs'])
        if len(jobs) >= response['total_count']: break
        if not response['jobs']: raise ValueError('remote job pagination ended prematurely')
        page += 1
    result = {'format': 'persistent-atp-remote-ci-v1', 'repository': repository, 'run': run, 'jobs': jobs}
    if run.get('path') == '.github/workflows/release-acceptance.yml':
        artifacts = read(base + '/artifacts?per_page=100')['artifacts']
        matches = [r for r in artifacts if r['name'] == 'release-native-' + run['head_sha'] and not r.get('expired')]
        if len(matches) != 1: raise ValueError('release run lacks a unique retained native evidence artifact')
        artifact = matches[0]
        raw = execute(['gh', 'api', '--hostname', 'github.com',
            f"repos/{repository}/actions/artifacts/{artifact['id']}/zip"], timeout=60)
        digest = 'sha256:' + hashlib.sha256(raw).hexdigest()
        if artifact.get('digest') and artifact['digest'] != digest:
            raise ValueError('downloaded CI evidence artifact checksum differs')
        with zipfile.ZipFile(io.BytesIO(raw)) as archive:
            result['release_evidence'] = {'artifact_id': artifact['id'], 'archive_hash': digest,
                'live_status': json.loads(archive.read('live-status.json')),
                'source': json.loads(archive.read('source.json')),
                'image_sources': json.loads(archive.read('native/image-sources.json'))}
    return result


def require_remote(record, commit, workflow, jobs):
    run = record['run']
    if (record.get('format') != 'persistent-atp-remote-ci-v1' or run.get('head_sha') != commit
            or run.get('path') != workflow or run.get('status') != 'completed' or run.get('conclusion') != 'success'
            or run.get('repository', {}).get('full_name') != record.get('repository')
            or run.get('html_url') != f"https://github.com/{record['repository']}/actions/runs/{run['id']}"):
        raise ValueError('remote CI does not establish success for the selected source and workflow')
    completed = {row['name'] for row in record['jobs'] if row.get('status') == 'completed' and row.get('conclusion') == 'success'}
    if not jobs <= completed: raise ValueError('required remote CI jobs did not execute successfully')
    if any(row.get('conclusion') != 'success' for row in record['jobs']):
        raise ValueError('remote checks include failed or skipped work')
    return {'run_id': run['id'], 'url': run['html_url'], 'jobs': sorted(completed)}


def qualify(baseline, reproduction, core_ci, release_ci):
    commit = baseline['commit']
    if (baseline.get('format') != 'persistent-atp-installation-reproduction-v1'
            or reproduction.get('format') != baseline['format'] or reproduction.get('commit') != commit
            or reproduction.get('source') != baseline.get('source')
            or reproduction.get('manifest_sha256') != baseline.get('manifest_sha256')
            or baseline.get('execution_status') != 'passed' or reproduction.get('execution_status') != 'passed'):
        raise ValueError('installation reports lack passing evidence for identical declared source inputs')
    if baseline['host']['fingerprint'] == reproduction['host']['fingerprint']:
        raise ValueError('same-host reproduction does not satisfy the separate-machine release gate')
    for record in (baseline, reproduction):
        if record['host']['os'] != 'Linux' or record['host']['architecture'] not in {'x86_64', 'amd64'}:
            raise ValueError('installation was not reproduced on the declared supported platform')
        if not record.get('cache_provenance') or not record.get('measurements'):
            raise ValueError('installation cache provenance or cost measurements are absent')
        require_image_sources(record.get('image_sources') or {}, record['source'])
    release_evidence = release_ci.get('release_evidence') or {}
    if (release_evidence.get('live_status', {}).get('execution_status') != 'passed'
            or release_evidence.get('source') != baseline['source']):
        raise ValueError('release CI lacks passed live checks and matching retained source identities')
    require_image_sources(release_evidence.get('image_sources') or {}, baseline['source'])
    return {'format': 'persistent-atp-release-qualification-v1', 'qualified': True, 'commit': commit,
        'core_ci': require_remote(core_ci, commit, '.github/workflows/ci.yml', CORE_JOBS),
        'release_ci': require_remote(release_ci, commit, '.github/workflows/release-acceptance.yml', {'storage', 'native-and-live'}),
        'distinct_hosts': [baseline['host']['fingerprint'], reproduction['host']['fingerprint']],
        'limitation': 'Assessment checks retained records; host provenance and CI records must be collected on the declared systems.'}


def reproduce(root, output, *, run=subprocess.run):
    root, output = Path(root).resolve(), Path(output).resolve()
    if output.exists() and any(output.iterdir()): raise ValueError('reproduction requires a new empty evidence directory')
    output.mkdir(parents=True, exist_ok=True)
    report = {'format': 'persistent-atp-installation-reproduction-v1', 'execution_status': 'started',
        'host': host_identity(), 'source': source_identity(root), 'cache_provenance': {
            'docker_cache': 'permitted; exact source identities and assets are validated',
            'mathlib': 'pinned binary cache with source fallback; see retained lean-build.json',
            'model_assets': 'pinned revision validated before use'}, 'measurements': {}}
    path = root / 'deploy/runtime-manifest.json'
    report['manifest_sha256'] = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()
    write_report(output / 'reproduction.json', report)
    started = time.monotonic()
    try:
        load_manifest(path, root=root, require_build_inputs=True)
        report['commit'] = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
        if subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=no'], cwd=root, text=True):
            raise ValueError('installation reproduction requires a clean committed checkout')
        env = {**os.environ, 'PERSISTENT_ATP_PYTHON': sys.executable, 'COMPOSE_PROJECT_NAME': 'atp-acceptance-release-reproduction-' + str(os.getpid())}
        with (output / 'installation.log').open('w') as stream:
            result = run(['bash', str(root / 'scripts/release-native-acceptance.sh'), str(output / 'installation')],
                cwd=root, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=10800)
        if result.returncode: raise ValueError('installation or native acceptance failed; retained installation.log')
        for name in ('native/native-provider-coverage.json', 'controlled-reuse/controlled-reuse-coverage.json'):
            evidence = json.loads((output / 'installation' / name).read_text())
            if evidence.get('passed') is not True or evidence.get('skipped'):
                raise ValueError('required native acceptance lacks passing execution evidence')
        report['image_sources'] = json.loads((output / 'installation/image-sources.json').read_text())
        require_image_sources(report['image_sources'], report['source'])
        report['cache_provenance']['native_build'] = json.loads((output / 'installation/lean-build.json').read_text())
        report['execution_status'] = 'passed'
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        report.update(execution_status='failed', error=type(error).__name__ + ': ' + str(error))
    finally:
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
        report['measurements'] = {'elapsed_seconds': round(time.monotonic() - started, 3),
            'launcher_children_max_rss_kib': usage.ru_maxrss,
            'container_memory': 'see installation/container-stats.jsonl; snapshot, not peak'}
        write_report(output / 'reproduction.json', report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    collect = sub.add_parser('collect-ci')
    collect.add_argument('--repository', required=True)
    collect.add_argument('--run-id', type=int, required=True)
    collect.add_argument('--output', type=Path, required=True)
    install = sub.add_parser('reproduce')
    install.add_argument('--root', type=Path, default=Path.cwd())
    install.add_argument('--output', type=Path, required=True)
    assess = sub.add_parser('assess')
    for name in ('baseline', 'reproduction', 'core-ci', 'release-ci', 'output'):
        assess.add_argument('--' + name, type=Path, required=True)
    args = parser.parse_args(argv)
    if args.command == 'collect-ci': result = collect_ci(args.repository, args.run_id)
    elif args.command == 'reproduce': result = reproduce(args.root, args.output)
    else:
        read = lambda path: json.loads(path.read_text())
        result = qualify(read(args.baseline), read(args.reproduction), read(args.core_ci), read(args.release_ci))
    write_report(args.output if args.command != 'reproduce' else args.output / 'reproduction.json', result)
    print(json.dumps({'execution_status': result.get('execution_status'), 'qualified': result.get('qualified', False)}))
    return 1 if result.get('execution_status') == 'failed' else 0


if __name__ == '__main__': raise SystemExit(main())
