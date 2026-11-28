"""Create-once operational installation files; these are not proof mutations."""
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import secrets
import tempfile


@contextmanager
def installation_lock(directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / '.initialization.lock').open('a+b') as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield directory


def publish_once(path, content, *, mode=0o600):
    """Publish fsynced bytes without replacing an existing installation file."""
    path = Path(path)
    if path.exists():
        if path.read_bytes() != content:
            raise ValueError('installation differs from existing bytes: ' + str(path))
        return
    descriptor, temporary = tempfile.mkstemp(prefix='.pending-', dir=path.parent)
    try:
        with os.fdopen(descriptor, 'wb') as stream:
            os.fchmod(stream.fileno(), mode)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        os.unlink(temporary)


def initialize_receiver(directory, state, *, profile='reference', formal=False):
    """Repeated startup validates the token/configuration and preserves bytes."""
    with installation_lock(directory) as directory:
        token_path = directory / 'receiver-token'
        supplied = os.environ.get('PERSISTENT_ATP_OMEGA_TOKEN', '')
        if token_path.exists():
            token = token_path.read_text().strip()
            if supplied and token != supplied:
                raise ValueError('supplied receiver token differs from the persisted installation')
        else:
            token = supplied or secrets.token_urlsafe(32)
            if len(token) < 16:
                raise ValueError('receiver token must be at least 16 characters')
            publish_once(token_path, (token + '\n').encode())
        if len(token) < 16 or any(character.isspace() for character in token):
            raise ValueError('persisted receiver token is invalid')
        state = Path(state)
        state.mkdir(parents=True, exist_ok=True)
        config = {'root': str(state), 'profile': profile, 'workspace': 'reference',
            'host': '0.0.0.0', 'port': 8765, 'allow_container_bind': True,
            'token_file': str(token_path)}
        if formal:
            config['formal_provider'] = True
        publish_once(directory / 'receiver.json', (json.dumps(config, sort_keys=True) + '\n').encode())
        # Named volumes are initially root-owned. Only the dedicated installation
        # directory, its files and the state root are assigned to the runtime UID.
        if os.geteuid() == 0:
            for path in (directory, state, *directory.iterdir()):
                os.chown(path, 10001, 10001)
        return config


def initialize_binding(directory, configuration, *, deployment=None):
    """Pin a trusted environment once; startup never rebinds pending proofs."""
    from commit_gate.canon import canonical_json, content_hash
    from .reuse_environment import build_profile, load_profile, binding, validate_profile
    with installation_lock(directory) as directory:
        candidate = build_profile(**configuration)
        if deployment is not None:
            validate_profile(candidate, deployment=deployment)
        path = directory / 'reuse-environment.json'
        if path.exists():
            existing = load_profile(str(path.resolve()))
            if existing != candidate:
                raise ValueError('native environment differs from persisted binding; explicit upgrade required')
        else:
            publish_once(path, canonical_json(candidate))
        receipt = binding(candidate)
        publish_once(directory / ('binding-' + content_hash(candidate)[7:] + '.json'), canonical_json(receipt))
        if os.geteuid() == 0:
            for file in directory.iterdir():
                os.chown(file, 10001, 10001)
        return receipt
