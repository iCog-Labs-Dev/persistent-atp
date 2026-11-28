"""Validate installation inputs without granting proof or readiness authority."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import urllib.request

from jsonschema import Draft202012Validator

SCHEMA = Path(__file__).parent / "config/deployment-manifest.schema.json"


def sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def source_identity(root):
    """Identify image input bytes without reading credentials or Git metadata."""
    root = Path(root).resolve()
    directories = ('src', 'mork', 'neo4j_adapter', 'schemas', 'deploy',
        'packages/persistent-atp-client', 'patches/mathematics-ai-atp',
        'examples/formal_v2', 'fixtures/proof_probe')
    names = ('README.md', 'pyproject.toml', 'uv.lock', '.dockerignore', 'compose.yaml',
        'compose.full.yaml', 'scripts/build-native-runtime.py', 'scripts/required-tests.py')
    candidates = [root / name for name in names]
    candidates.extend(path for name in directories for path in (root / name).rglob('*'))
    files = {}
    for path in candidates:
        relative = path.relative_to(root)
        if (not path.is_file() or path.suffix == '.pyc'
                or any(part in {'.git', '.env', '.venv', '__pycache__', '.pytest_cache', 'build', 'dist'}
                    or part.endswith('.egg-info') for part in relative.parts)):
            continue
        files[str(relative)] = sha256(path)
    raw = json.dumps(files, sort_keys=True, separators=(',', ':')).encode()
    return {'format': 'persistent-atp-image-source-v1',
        'sha256': hashlib.sha256(raw).hexdigest(), 'files': files}


def checked_file(root, record):
    root = Path(root).resolve()
    path = (root / record["path"]).resolve()
    if Path(record["path"]).is_absolute() or not path.is_relative_to(root):
        raise ValueError("manifest input escapes the installation source root")
    if not path.is_file() or sha256(path) != record["sha256"]:
        raise ValueError("manifest input is missing or changed: " + record["path"])
    return path


def load_manifest(path, *, root, require_build_inputs=False):
    value = json.loads(Path(path).read_text())
    errors = sorted(Draft202012Validator(json.loads(SCHEMA.read_text())).iter_errors(value), key=lambda e: str(e.path))
    if errors:
        raise ValueError("invalid runtime manifest: " + errors[0].message)
    if any("native" in flag for flag in value["native"]["rustflags"]):
        raise ValueError("runtime manifest must declare an explicit portable CPU target")
    records = [*value["inputs"], value["native"]["cargo_lock"],
        value["provider"]["patch"], value["provider"]["paired_manifest"],
        value["provider"]["replay_patch"], value["provider"]["replay_manifest"]]
    for record in records:
        checked_file(root, record)
    paired = json.loads(checked_file(root, value["provider"]["paired_manifest"]).read_text())
    if paired["patch_sha256"] != value["provider"]["patch"]["sha256"] or paired["action_profile"] != value["provider"]["profile"]:
        raise ValueError("provider patch/profile differs from its paired source manifest")
    receipts = json.loads(checked_file(root, value['provider']['replay_manifest']).read_text())
    if receipts['patch_sha256'] != value['provider']['replay_patch']['sha256']:
        raise ValueError('provider replay patch differs from its source manifest')
    if require_build_inputs and any(image is None for image in value["images"].values()):
        raise ValueError("base image digests are unresolved; native/application image promotion is blocked")
    return value


def prepare_tokenizer(manifest, destination):
    """Publish the exact encoding cache key; existing corrupt bytes fail closed."""
    encoding = manifest["assets"]["context_encoding"]
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    cache = destination / hashlib.sha1(encoding["url"].encode()).hexdigest()
    if cache.exists():
        if sha256(cache) != encoding["sha256"]:
            raise ValueError("installed tokenizer cache differs from the runtime manifest")
        return cache
    with urllib.request.urlopen(encoding["url"], timeout=60) as response:
        raw = response.read(16 * 1024 * 1024 + 1)
    if len(raw) > 16 * 1024 * 1024 or hashlib.sha256(raw).hexdigest() != encoding["sha256"]:
        raise ValueError("downloaded tokenizer vocabulary differs from the runtime manifest")
    import tempfile
    fd, staging = tempfile.mkstemp(prefix=".encoding-", dir=destination)
    try:
        with os.fdopen(fd, "wb") as stream:
            # This pinned vocabulary is public runtime data, baked by root and
            # consumed by the unprivileged receiver on a read-only filesystem.
            os.fchmod(stream.fileno(), 0o644)
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(staging, cache)  # Another initializer cannot be overwritten.
        except FileExistsError:
            if sha256(cache) != encoding["sha256"]:
                raise ValueError("concurrent tokenizer initialization published incompatible bytes") from None
        directory = os.open(destination, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        Path(staging).unlink(missing_ok=True)
    return cache


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--root", type=Path, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("check")
    check.add_argument("--require-build-inputs", action="store_true")
    tokenizer = sub.add_parser("prepare-tokenizer")
    tokenizer.add_argument("--destination", type=Path, required=True)
    identity = sub.add_parser('source-identity')
    identity.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        manifest = load_manifest(args.manifest, root=args.root,
            require_build_inputs=getattr(args, "require_build_inputs", False))
        if args.command == "prepare-tokenizer":
            result = {"tokenizer_cache": str(prepare_tokenizer(manifest, args.destination))}
        elif args.command == 'source-identity':
            result = source_identity(args.root)
            args.output.write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
            result = {'source_sha256': result['sha256']}
        else:
            result = {"inputs_valid": True, "build_inputs_resolved": all(manifest["images"].values())}
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, KeyError) as exc:
        print(str(exc), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
