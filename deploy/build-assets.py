#!/usr/bin/env python3
"""Build pinned sources inside the shared Debian runtime ABI."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import time
import urllib.request

from omegaclaw.deployment_manifest import load_manifest

ROOT = Path('/build')
MANIFEST = ROOT / 'deploy/runtime-manifest.json'


def run(*command, cwd=None):
    print(json.dumps({'running': list(command), 'cwd': str(cwd or ROOT)}), flush=True)
    subprocess.run(command, cwd=cwd or ROOT, check=True)


def download(record, destination):
    with urllib.request.urlopen(record['url'], timeout=60) as source, destination.open('wb') as output:
        digest = hashlib.sha256()
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
            output.write(chunk)
    if digest.hexdigest() != record['sha256']:
        raise ValueError('bootstrap download checksum mismatch')


def checkout(source, destination):
    destination.mkdir(parents=True)
    run('git', 'init', '--quiet', str(destination))
    run('git', '-C', str(destination), 'fetch', '--depth=1', source['url'], source['revision'])
    run('git', '-C', str(destination), 'checkout', '--quiet', '--detach', 'FETCH_HEAD')
    actual = subprocess.check_output(['git', '-C', str(destination), 'rev-parse', 'HEAD'], text=True).strip()
    if actual != source['revision']:
        raise ValueError('source revision mismatch')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('component', choices=('mork', 'lean', 'provider'))
    args = parser.parse_args()
    manifest = load_manifest(MANIFEST, root=ROOT, require_build_inputs=True)
    if args.component == 'mork':
        installer = Path('/tmp/rustup-init')
        download(manifest['bootstrap']['rustup'], installer)
        installer.chmod(0o700)
        run(str(installer), '-y', '--no-modify-path', '--profile', 'minimal',
            '--default-toolchain', manifest['native']['rust_toolchain'])
        run(sys.executable, str(ROOT / 'scripts/build-native-runtime.py'), '--root', str(ROOT),
            '--manifest', str(MANIFEST), '--destination', '/opt/atp/native/mork-build')
        destination = Path('/opt/atp/native/lib')
        destination.mkdir()
        (destination / 'libmork_ffi.so').write_bytes(
            Path('/opt/atp/native/mork-build/target/release/libmork_ffi.so').read_bytes())
    elif args.component == 'lean':
        build_started = time.monotonic()
        archive = Path('/tmp/elan.tar.gz')
        download(manifest['bootstrap']['elan'], archive)
        with tarfile.open(archive) as package:
            member = package.getmember('elan-init')
            package.extract(member, '/tmp', filter='data')
        run('/tmp/elan-init', '-y', '--no-modify-path', '--default-toolchain', 'none')
        run('elan', 'toolchain', 'install', manifest['native']['lean_toolchain'])
        native = Path(manifest['paths']['native'])
        for name in ('mathlib', 'pantograph'):
            checkout(manifest['sources'][name], native / name)
        # Cache failure is not a different environment. A source build uses the
        # exact same reviewed project and dependency manifest.
        cached = subprocess.run(['lake', 'exe', 'cache', 'get'], cwd=native / 'mathlib')
        if cached.returncode:
            run('lake', 'build', 'Mathlib', cwd=native / 'mathlib')
        run('lake', 'build', 'Pantograph', cwd=native / 'pantograph')
        for name in ('mathlib', 'pantograph'):
            run('lake', 'env', 'printenv', 'LEAN_PATH', cwd=native / name)
            run('git', 'status', '--porcelain', '--untracked-files=no', cwd=native / name)
        evidence = native / 'evidence'
        evidence.mkdir(exist_ok=True)
        (evidence / 'lean-build.json').write_text(json.dumps({
            'format': 'persistent-atp-native-build-v1', 'toolchain': manifest['native']['lean_toolchain'],
            'mathlib': {'revision': manifest['sources']['mathlib']['revision'],
                'mode': 'source-build' if cached.returncode else 'pinned-binary-cache'},
            'pantograph': {'revision': manifest['sources']['pantograph']['revision'], 'mode': 'source-build'},
            'elapsed_seconds': round(time.monotonic() - build_started, 3)}, sort_keys=True))
    else:
        provider = Path(manifest['paths']['provider'])
        checkout(manifest['provider']['source'], provider)
        run('git', 'apply', str(ROOT / manifest['provider']['patch']['path']), cwd=provider)
        paired = json.loads((ROOT / manifest['provider']['paired_manifest']['path']).read_text())
        for name, expected in paired['files'].items():
            if hashlib.sha256((provider / name).read_bytes()).hexdigest() != expected:
                raise ValueError('paired provider source mismatch: ' + name)
        receipts = json.loads((ROOT / manifest['provider']['replay_manifest']['path']).read_text())
        for name, expected in receipts['base_files'].items():
            if hashlib.sha256((provider / name).read_bytes()).hexdigest() != expected:
                raise ValueError('replay extension base source mismatch: ' + name)
        run('git', 'apply', str(ROOT / manifest['provider']['replay_patch']['path']), cwd=provider)
        for name, expected in receipts['files'].items():
            if hashlib.sha256((provider / name).read_bytes()).hexdigest() != expected:
                raise ValueError('replay extension source mismatch: ' + name)
        for extension in manifest['provider'].get('extensions', []):
            metadata = json.loads((ROOT / extension['manifest']['path']).read_text())
            for name, expected in metadata['base_files'].items():
                if hashlib.sha256((provider / name).read_bytes()).hexdigest() != expected:
                    raise ValueError('provider extension base mismatch: ' + name)
            run('git', 'apply', str(ROOT / extension['patch']['path']), cwd=provider)
            for name, expected in metadata['files'].items():
                if hashlib.sha256((provider / name).read_bytes()).hexdigest() != expected:
                    raise ValueError('provider extension source mismatch: ' + name)
        run('uv', 'sync', '--locked', '--extra', 'cpu', '--project', str(provider), '--python', sys.executable)


if __name__ == '__main__':
    main()
