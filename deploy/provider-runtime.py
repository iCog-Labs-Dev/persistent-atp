#!/usr/bin/env python3
"""Provider image jobs, using its locked CPU Python environment."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import urllib.request

MANIFEST = Path('/opt/atp/config/runtime-manifest.json')


def publish_once(path, raw):
    if path.exists():
        if path.read_bytes() != raw:
            raise ValueError('existing asset marker differs')
        return
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix='.pending-marker-')
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o644)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        os.unlink(temporary)


def validate_bundle(root, manifest):
    from maths_ai.gnn_inference.atp_lean_gnn.joint_bundle import load_joint_source_bundle
    if hashlib.sha256((root / 'bundle.json').read_bytes()).hexdigest() != manifest['bundle_sha256']:
        raise ValueError('model descriptor checksum differs from runtime manifest')
    load_joint_source_bundle(root, expected_revision=manifest['revision'])


def prepare_assets(manifest):
    from huggingface_hub import snapshot_download
    destination = Path('/assets/gnn')
    destination.mkdir(parents=True, exist_ok=True)
    with (destination / '.initialization.lock').open('a+b') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        model = manifest['assets']['gnn']
        final = destination / model['revision']
        if final.exists():
            validate_bundle(final, model)
        else:
            staging = destination / ('.pending-' + model['revision'])
            seed = os.environ.get('PERSISTENT_ATP_MODEL_SEED')
            if seed:
                validate_bundle(Path(seed), model)
                shutil.copytree(seed, staging, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns('.cache', '*.pending'))
            else:
                snapshot_download(repo_id=model['repo_id'], revision=model['revision'],
                    local_dir=staging, token=os.environ.get('HF_TOKEN') or False)
            publish_once(staging / '.snapshot_revision', (model['revision'] + '\n').encode())
            validate_bundle(staging, model)
            # A partially downloaded cache is never mounted at the final name.
            staging.rename(final)
        publish_once(destination / (model['revision'] + '.verified.json'),
            (json.dumps(model, sort_keys=True) + '\n').encode())
    return {'assets_verified': True, 'revision': model['revision']}


def binding_configuration(manifest):
    from maths_ai.api.config import ServiceConfig
    from maths_ai.formal.frozen_runtime import FrozenRuntime
    from maths_ai.gnn_inference.atp_lean_gnn.native_session import lean_environment
    runtime = FrozenRuntime(ServiceConfig.from_json(Path('/opt/atp/config/frozen-service.json')))
    provider_manifest = runtime.environment()
    native = Path(manifest['paths']['native'])
    lean, env = lean_environment(str(native / 'mathlib'), str(native / 'pantograph'))
    configuration = {'deployment_id': manifest['provider']['deployment'],
        'environment_id': 'mathlib-4.10-rc1-constructed-v1', 'provider_manifest': provider_manifest,
        'toolchain': manifest['native']['lean_toolchain'], 'lean': lean,
        'project_root': str(native / 'mathlib'), 'library_paths': env['LEAN_PATH'].split(os.pathsep),
        'provider_root': manifest['paths']['provider'] + '/maths_ai',
        'pantograph_root': str(native / 'pantograph')}
    path = Path('/tmp/binding-configuration.json')
    path.write_text(json.dumps(configuration))
    subprocess.run(['/opt/atp/admin/bin/python', '-m', 'omegaclaw.deployment', 'init-binding',
        '--configuration', str(path)], check=True)
    return {'binding_verified': True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('assets', 'binding', 'start', 'probe', 'native-test', 'observe'))
    args = parser.parse_args()
    manifest = json.loads(MANIFEST.read_text())
    if args.command == 'observe':
        with sqlite3.connect('file:/var/lib/atp/provider/formal/formal_runs.sqlite3?mode=ro', uri=True) as database:
            database.row_factory = sqlite3.Row
            database.execute('PRAGMA query_only=1')
            print(json.dumps({name: [dict(row) for row in database.execute('SELECT * FROM ' + name)]
                for name in ('runs', 'attempts', 'replays', 'replay_operations')}, sort_keys=True))
        return
    if args.command == 'probe':
        with urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=5) as response:
            if not json.load(response)['ready']:
                raise SystemExit(1)
        return
    if args.command == 'native-test':
        env = {**os.environ, 'PYTHONPATH': '/opt/atp/provider:/opt/atp/admin/lib/python3.11/site-packages',
            'MATHS_AI_GNN_BUNDLE': '/assets/gnn/' + manifest['assets']['gnn']['revision'],
            'MATHS_AI_FROZEN_SOURCE_ROOT': '/opt/atp/native/mathlib',
            'MATHS_AI_FROZEN_PANTOGRAPH': '/opt/atp/native/pantograph',
            'MATHS_AI_FROZEN_IMPORTS': 'Init,Mathlib', 'MATHS_AI_CONSTRUCTION_REQUIRED': '1'}
        scopes = ['maths_ai/accepted_gnn/tests/test_local_applications.py', 'maths_ai/accepted_gnn/tests/test_progress_guard.py', 'maths_ai/formal/tests/test_progress_guard_native.py', 'maths_ai/accepted_gnn/tests/test_constructed_actions.py',
            'maths_ai/formal/tests/test_constructed_native.py', 'maths_ai/formal/tests/test_frozen_native.py',
            'maths_ai/formal/tests/test_replay_receipts.py']
        command = [sys.executable, '/opt/atp/required-tests.py']
        for scope in scopes:
            minimum = 6 if scope.endswith('test_replay_receipts.py') else 2
            command.extend(['--require', scope, '--minimum', scope + '=' + str(minimum)])
        command.extend(['--report', '/evidence/native-provider-coverage.json', '--', '-q', '--tb=short', '-p', 'no:cacheprovider', *scopes])
        os.chdir('/opt/atp/provider')
        os.execvpe(sys.executable, command, env)
    if args.command == 'assets':
        result = prepare_assets(manifest)
    elif args.command == 'binding':
        result = binding_configuration(manifest)
    else:
        validate_bundle(Path('/assets/gnn') / manifest['assets']['gnn']['revision'], manifest['assets']['gnn'])
        env = dict(os.environ)
        for name in ('MATHS_AI_ACCEPTED_GNN', 'MATHS_AI_SERVICE_CONFIG', 'LD_PRELOAD', 'MORK_LIBRARY'):
            env.pop(name, None)
        env.update(MATHS_AI_FROZEN_CONFIG='/opt/atp/config/frozen-service.json',
            MATHS_AI_FORMAL_DEPLOYMENTS='/opt/atp/config/constructed-deployments.json',
            MATHS_AI_FORMAL_STATE_DIR='/var/lib/atp/provider/formal')
        os.execvpe(sys.executable, [sys.executable, '-m', 'uvicorn', 'maths_ai.api.app:create_app',
            '--factory', '--host', '0.0.0.0', '--port', '8000', '--timeout-graceful-shutdown', '25'], env)
    print(json.dumps(result, sort_keys=True), flush=True)


if __name__ == '__main__':
    main()
