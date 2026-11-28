"""Container initialization, probes and deployed reference acceptance."""
import argparse
import json
import os
from pathlib import Path
import sys
import subprocess
import time
import urllib.error
import urllib.request

from .cli import load_config, service_token
from .provisioning import initialize_receiver, initialize_binding


def request(url, *, token=None, body=None, timeout=5):
    headers = {'Authorization': 'Bearer ' + token} if token else {}
    if body is not None:
        headers['Content-Type'] = 'application/json'
    raw = json.dumps(body).encode() if body is not None else None
    with urllib.request.urlopen(urllib.request.Request(url, data=raw, headers=headers), timeout=timeout) as response:
        return json.load(response)


def wait_ready(url, *, seconds=5):
    """Observe bounded cache refresh; never reuse an expired readiness result."""
    deadline = time.monotonic() + seconds
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {'ready': False, 'status': 'refresh-timeout'}
        try:
            result = request(url, timeout=min(remaining, 2))
        except urllib.error.HTTPError as error:
            if error.code != 503:
                raise
            result = json.load(error)
        if result.get('ready') or result.get('status') != 'pending':
            return result
        time.sleep(min(.1, remaining))


def reference_acceptance(url, config_path, output):
    config, _ = load_config(str(config_path))
    token = service_token(config)
    def action(operation, identity, **arguments):
        return request(url + '/v1/operations', token=token, body={
            'schema_version': 1, 'workspace': config['workspace'], 'request_id': identity,
            'operation': operation, 'arguments': arguments})
    spec = json.dumps({'proof_id': 'containerReference', 'title': 'Container reference acceptance',
        'literal_target': 'For every n, n = n'})
    created = action('proof-create', 'container-reference-create', spec=spec)
    cycle = action('proof-cycle', 'container-reference-cycle', proof='containerReference')
    audit = action('proof-audit', 'container-reference-audit', proof='containerReference')
    assert created['phase'] == cycle['phase'] == audit['phase'] == 'finished'
    assert not cycle['formal_verified'] and audit['audit_status'] == 'ok'
    assert action('proof-create', 'container-reference-create', spec=spec) == created
    result = {'passed': True, 'mode': 'reference-scripted', 'formal_verified': False,
        'create': created, 'cycle': cycle, 'audit': audit}
    Path(output).write_text(json.dumps(result, sort_keys=True, indent=2) + '\n')
    return {'passed': True, 'formal_verified': False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest='command', required=True)
    init = sub.add_parser('init-receiver')
    init.add_argument('--installation', required=True)
    init.add_argument('--state', required=True)
    init.add_argument('--profile', choices=('reference', 'production'), default='reference')
    init.add_argument('--formal', action='store_true')
    init.add_argument('--additional-state', action='append', default=[])
    binding = sub.add_parser('init-binding')
    binding.add_argument('--installation', default='/installation')
    binding.add_argument('--configuration', required=True)
    binding.add_argument('--provider-url', default='http://provider:8000')
    sub.add_parser('serve-production')
    probe = sub.add_parser('probe')
    probe.add_argument('--url', default='http://127.0.0.1:8765/ready')
    accept = sub.add_parser('reference-acceptance')
    accept.add_argument('--url', default='http://receiver-reference:8765')
    accept.add_argument('--config', default='/installation/receiver.json')
    accept.add_argument('--output', default='/evidence/reference.json')
    args = parser.parse_args(argv)
    try:
        if args.command == 'init-receiver':
            initialize_receiver(args.installation, args.state, profile=args.profile, formal=args.formal)
            for value in args.additional_state:
                directory = Path(value)
                directory.mkdir(parents=True, exist_ok=True)
                if os.geteuid() == 0:
                    os.chown(directory, 10001, 10001)
            result = {'initialized': True, 'profile': args.profile}
        elif args.command == 'init-binding':
            from .formal_runtime import FormalProviderConfig, FormalWorkflow
            workflow = FormalWorkflow(None, FormalProviderConfig(args.provider_url,
                deployment_id='constructed', profile='constructed-best-first-v1'))
            selected = workflow.deployment(workflow.client())
            result = initialize_binding(args.installation,
                json.loads(Path(args.configuration).read_text()), deployment=selected)
        elif args.command == 'serve-production':
            flags = Path('/proc/cpuinfo').read_text().lower().split()
            if os.uname().machine != 'x86_64' or not {'aes', 'sse2'} <= set(flags):
                raise ValueError('production runtime requires Linux x86-64 with AES and SSE2')
            lean = subprocess.check_output(['elan', 'which', 'lean'],
                cwd='/opt/atp/native/mathlib', text=True).strip()
            env = {**os.environ, 'MORK_LIBRARY': '/opt/atp/native/lib/libmork_ffi.so',
                'PERSISTENT_ATP_REUSE_LEAN': lean,
                'PERSISTENT_ATP_REUSE_ENVIRONMENT': '/installation/reuse-environment.json'}
            os.execvpe('persistent-atp-with-mork', ['persistent-atp-with-mork', 'persistent-atp-omega',
                'serve', '--config', '/installation/receiver.json'], env)
        elif args.command == 'probe':
            result = wait_ready(args.url)
            if not result.get('ready'):
                return 1
        else:
            result = reference_acceptance(args.url, args.config, args.output)
        print(json.dumps(result, sort_keys=True))
        return 0
    except (OSError, ValueError, AssertionError, urllib.error.URLError) as error:
        print(json.dumps({'passed': False, 'error': type(error).__name__}), file=sys.stderr)
        return 1


if __name__ == '__main__':
    raise SystemExit(main())
