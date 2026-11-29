"""Receiver-owned native audit environments, never model-supplied paths.

The provider's existing content identity is recomputed from its manifest. Local
compiled libraries are pinned separately: a matching provider hash alone cannot
identify the receiver's Lean process. No provider Python package is required.
"""
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import subprocess

from commit_gate.canon import canonical_json, content_hash

FORMAT = 'persistent-atp-reuse-environment-v1'
BINDING_FORMAT = 'persistent-atp-reuse-environment-binding-v1'
IMPORTS = ['Init', 'Mathlib']
TOOLCHAIN = 'leanprover/lean4:v4.10.0-rc1'
MATHLIB_REVISION = '29dcec074de168ac2bf835a77ef68bbe069194c5'
PANTOGRAPH_REVISION = '73781c2d58456e4bf369dadd4a501e1b78a0b177'
_SUFFIXES = {'.olean', '.so', '.a'}


def _path(value):
    if not isinstance(value, str) or not Path(value).is_absolute() or str(Path(value).resolve()) != value:
        raise ValueError('reuse environment paths must be canonical absolute paths')
    return Path(value)


def _asset_path(value):
    # Installed shared libraries may be file symlinks. Pin their logical name
    # and target bytes; directory aliases are refused by the inventory scan.
    if not isinstance(value,str) or not Path(value).is_absolute() or os.path.normpath(value)!=value:
        raise ValueError('reuse environment asset paths must be absolute and normalized')
    return Path(value)


def file_hash(path):
    if not Path(path).is_file():
        raise ValueError('reuse environment asset is not a regular file: ' + str(path))
    digest = hashlib.sha256()
    with Path(path).open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            digest.update(chunk)
    return 'sha256:' + digest.hexdigest()


def _inventory(profile):
    lean, project = _path(profile['lean']), _path(profile['project_root'])
    libraries = [_path(value) for value in profile['library_paths']]
    roots = list(dict.fromkeys([lean.parent.parent / 'lib', *libraries]))
    roots = [root for root in roots if not any(root != other and root.is_relative_to(other) for other in roots)]
    if (not lean.is_file() or not os.access(lean, os.X_OK) or not project.is_dir()
            or any(not root.is_dir() for root in roots) or len(set(libraries)) != len(libraries)):
        raise ValueError('reuse environment compiler, project or compiled libraries are unavailable')
    paths = {lean}
    # Pin the entire allowed compiled search path, including standard libraries.
    # Directory membership is checked too: a new shadow module changes identity.
    for root in roots:
        for directory, folders, files in os.walk(root, followlinks=False):
            if any(Path(directory,name).is_symlink() for name in folders):
                raise ValueError('reuse environment compiled asset membership changed through a symbolic link')
            paths.update(Path(directory,name) for name in files if Path(name).suffix in _SUFFIXES or '.so.' in name)
    paths.update(project/name for name in profile['provider_manifest']['library']['compiled'])
    provider, pantograph = _path(profile['provider_root']), _path(profile['pantograph_root'])
    paths.update((provider/name).resolve() for name in profile['provider_manifest']['implementation'])
    paths.add((provider/'gnn_inference/lean/GnnSearch.lean').resolve())
    paths.update((pantograph/'.lake/build/lib'/name).resolve()
        for name in profile['provider_manifest']['native']['compiled_backend_sha256'])
    for root in {project, pantograph, *(path.parents[2] for path in libraries)}:
        for name in ('lean-toolchain', 'lake-manifest.json', 'lakefile.lean', 'lakefile.toml'):
            if (root / name).is_file():paths.add((root / name).resolve())
    for name in ('lean-toolchain', 'lake-manifest.json'):
        if not (project / name).is_file():
            raise ValueError('reuse environment requires pinned project and dependency manifests')
    if not (lean.parent.parent / 'lib/lean/Init.olean').is_file():
        raise ValueError('reuse environment requires the installed Lean standard library')
    return sorted(str(path) for path in paths)


def _structure(profile, *, resolve_paths=True):
    path_value = _path if resolve_paths else _asset_path
    fields = {'format', 'deployment_id', 'environment_id', 'provider_manifest', 'environment_hash',
        'toolchain', 'lean', 'project_root', 'library_paths', 'imports', 'provider_root', 'pantograph_root', 'files'}
    if not isinstance(profile, dict) or set(profile) != fields or profile['format'] != FORMAT:
        raise ValueError('unsupported reuse environment profile')
    if profile['imports'] != IMPORTS:
        raise ValueError('pinned Mathlib reuse requires Init,Mathlib imports')
    if (not isinstance(profile['library_paths'], list) or not profile['library_paths']
            or not isinstance(profile['files'], dict) or not profile['files']
            or any(not isinstance(profile[key], str) or not profile[key]
                for key in ('deployment_id', 'environment_id', 'toolchain'))):
        raise ValueError('reuse environment profile is incomplete')
    manifest = profile['provider_manifest']
    expected_fields = {'format', 'backend', 'native', 'library', 'imports', 'lean_sha256',
        'inference_device', 'implementation'}
    if (not isinstance(manifest, dict) or set(manifest) != expected_fields
            or manifest['format'] != 'frozen-gnn-environment-v1'
            or manifest['backend'] != 'accepted-gnn' or manifest['imports'] != IMPORTS
            or profile['environment_hash'] != content_hash({
                'environment_id': profile['environment_id'], 'manifest': manifest})):
        raise ValueError('reuse environment differs from the provider content identity')
    for value in (*profile['files'].values(), profile['environment_hash']):
        if (not isinstance(value, str) or len(value) != 71 or not value.startswith('sha256:')
                or any(char not in '0123456789abcdef' for char in value[7:])):
            raise ValueError('reuse environment requires complete SHA-256 asset pins')
    if (profile['toolchain'] != TOOLCHAIN or manifest['native']['toolchain'] != TOOLCHAIN
            or manifest['native']['revisions'] != {'source':MATHLIB_REVISION,'pantograph':PANTOGRAPH_REVISION}
            or manifest['library']['imports'] != IMPORTS):
        raise ValueError('reuse environment requires the pinned Lean/Mathlib/Pantograph revisions')
    for value in (profile['lean'], profile['project_root'], profile['provider_root'], profile['pantograph_root'],
                  *profile['library_paths']):path_value(value)
    for value in profile['files']:_asset_path(value)
    project = path_value(profile['project_root'])
    expected = {profile['lean']:manifest['lean_sha256'],
        str(project/'lake-manifest.json'):manifest['library']['lake_manifest_sha256'],
        str(project/'lean-toolchain'):manifest['library']['toolchain_sha256'],
        str(path_value(profile['provider_root'])/'gnn_inference/lean/GnnSearch.lean'):manifest['native']['native_helper_sha256']}
    for name, digest in manifest['library']['compiled'].items():
        path=project/name
        if Path(name).is_absolute() or '..' in Path(name).parts:
            raise ValueError('provider compiled library path escapes the project')
        expected[str(path)]=digest
    for name,digest in manifest['implementation'].items():
        if Path(name).is_absolute() or '..' in Path(name).parts:
            raise ValueError('provider implementation path escapes its root')
        expected[str(path_value(profile['provider_root'])/name)]=digest
    for name,digest in manifest['native']['compiled_backend_sha256'].items():
        if name not in {'Pantograph.olean','Pantograph/Serial.olean'}:
            raise ValueError('unsupported native compiled backend asset')
        expected[str(path_value(profile['pantograph_root'])/'.lake/build/lib'/name)]=digest
    if set(manifest['native']['compiled_backend_sha256']) != {'Pantograph.olean','Pantograph/Serial.olean'}:
        raise ValueError('missing native compiled backend assets')
    for path,digest in expected.items():
        if profile['files'].get(path) != 'sha256:' + str(digest):
            raise ValueError('reuse environment assets differ from provider manifest')


@lru_cache(maxsize=8)
def _check_bytes(rows):
    # Cache only after pinning inode, size, mtime AND ctime for every file.
    # Each validation rescans membership/stat metadata, including cache hits.
    for path, expected, _metadata in rows:
        if file_hash(path) != expected:
            raise ValueError('reuse environment asset content changed: ' + path)


def _check_checkout(root, expected):
    revision=subprocess.run(['git','-C',str(root),'rev-parse','HEAD'],capture_output=True,text=True,timeout=10)
    dirty=subprocess.run(['git','-C',str(root),'status','--porcelain','--untracked-files=no'],
        capture_output=True,text=True,timeout=10)
    if revision.returncode or revision.stdout.strip()!=expected or dirty.returncode or dirty.stdout.strip():
        raise ValueError('reuse environment checkout revision or tracked source changed')


def validate_profile(profile, *, lean=None, imports=None, toolchain=None, deployment=None, verify_files=True):
    try:
        _structure(profile, resolve_paths=verify_files)
        if (lean is not None and profile['lean'] != lean
                or imports is not None and profile['imports'] != list(imports)
                or toolchain is not None and profile['toolchain'] != toolchain):
            raise ValueError('configured compiler, imports or toolchain differ from reuse environment')
        if deployment is not None:
            identity, _policy, selected = deployment
            if (identity != profile['deployment_id'] or selected['backend'] != 'accepted-gnn'
                    or selected['environment_id'] != profile['environment_id']
                    or selected['environment_hash'] != profile['environment_hash']):
                raise ValueError('configured provider deployment differs from reuse environment')
        if verify_files:
            if _inventory(profile) != sorted(profile['files']):
                raise ValueError('reuse environment compiled asset membership changed')
            rows = []
            for path, expected in sorted(profile['files'].items()):
                stat = Path(path).stat()
                rows.append((path, expected, (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)))
            _check_bytes(tuple(rows))
            if (_path(profile['project_root'])/'lean-toolchain').read_text().strip() != profile['toolchain']:
                raise ValueError('reuse environment toolchain manifest differs from configured toolchain')
            for key,expected in [('project_root',MATHLIB_REVISION),('pantograph_root',PANTOGRAPH_REVISION)]:
                _check_checkout(_path(profile[key]),expected)
    except (OSError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
        raise ValueError('reuse environment is missing or malformed') from error
    return profile


def load_profile(path, **checks):
    try:
        profile = json.loads(_path(path).read_text())
    except (OSError, ValueError) as error:
        raise ValueError('reuse environment profile is unavailable or malformed') from error
    return validate_profile(profile, **checks)


def binding(profile):
    return {'format': BINDING_FORMAT, 'profile_artifact': content_hash(profile),
        'deployment_id': profile['deployment_id'], 'environment_id': profile['environment_id'],
        'environment_hash': profile['environment_hash'], 'imports': profile['imports'],
        'lean': profile['lean'], 'lean_binary_hash': profile['files'][profile['lean']]}


def audit_environment(profile, directory):
    validate_profile(profile)
    lean = _path(profile['lean'])
    return {'PATH': str(lean.parent) + ':/usr/bin:/bin', 'HOME': str(directory), 'LANG': 'C.UTF-8',
        'LEAN_SYSROOT': str(lean.parent.parent), 'LEAN_PATH': os.pathsep.join(profile['library_paths'])}


def build_profile(*, deployment_id, environment_id, provider_manifest, toolchain, lean,
                  project_root, library_paths, provider_root, pantograph_root):
    """Provisioning helper: caller supplies trusted deployment/runtime metadata."""
    profile = {'format': FORMAT, 'deployment_id': deployment_id, 'environment_id': environment_id,
        'provider_manifest': provider_manifest,
        'environment_hash': content_hash({'environment_id': environment_id, 'manifest': provider_manifest}),
        'toolchain': toolchain, 'lean': str(Path(lean).resolve()), 'project_root': str(Path(project_root).resolve()),
        'library_paths': [str(Path(path).resolve()) for path in library_paths], 'imports': IMPORTS,
        'provider_root': str(Path(provider_root).resolve()),
        'pantograph_root': str(Path(pantograph_root).resolve()), 'files': {}}
    profile['files'] = {path:file_hash(path) for path in _inventory(profile)}
    return validate_profile(profile)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Pin a trusted local Mathlib audit environment.')
    parser.add_argument('configuration', help='JSON object with build_profile arguments; receiver/operator supplied')
    parser.add_argument('output', help='New profile JSON path')
    args = parser.parse_args()
    profile = build_profile(**json.loads(Path(args.configuration).read_text()))
    with Path(args.output).open('xb') as stream:stream.write(canonical_json(profile))
    print(json.dumps(binding(profile)))
