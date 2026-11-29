"""Theorem input and operator expectations for the live proof probe.

Expectations never enter the theorem specification or the model's task. They
judge collected evidence after execution and grant no verification authority.
"""
from pathlib import Path

from commit_gate.canon import canonical_json, content_hash
from persistent_atp_client.codecs import to_dict
from persistent_atp_client.models import refinement_policy_from_dict

from .specification import parse_json, validate_spec


DEFAULT_POLICY = {
    'initial': {'max_steps': 48, 'wall_clock_ms': 30000},
    'candidate': {'max_steps': 48, 'wall_clock_ms': 30000},
    'parent': {'max_steps': 48, 'wall_clock_ms': 30000},
    'replay': {'max_steps': 64, 'wall_clock_ms': 15000},
    'total_search_steps': 144, 'total_replay_steps': 128,
    'max_parent_attempts': 2, 'max_research': 1,
}
EXPECTATIONS = ('operational', 'verified', 'verified-refinement', 'unverified')
RESTARTS = ('none', 'inflight')
REPLY_PREFIX = 'LIVE_PROOF_FINAL'


def read_json(path):
    """Use the same bounded, duplicate-free JSON parser as theorem intake."""
    with Path(path).open('rb') as stream:
        raw = stream.read(65537)
    return raw, parse_json(raw.decode('utf-8'))


def normalise_policy(policy=None):
    return to_dict(refinement_policy_from_dict(DEFAULT_POLICY if policy is None else policy))


def scenario(expectation='operational', restart='none', reason=None):
    if expectation not in EXPECTATIONS or restart not in RESTARTS:
        raise ValueError('unsupported proof-probe expectation or restart scenario')
    if reason is not None and (not isinstance(reason, str) or not reason.strip() or len(reason) > 256):
        raise ValueError('expected reason must be a nonblank string of at most 256 characters')
    return {'expectation': expectation, 'restart': restart, 'reason': reason}


def task_request(spec, workspace, timeout=600, *, policy=None):
    if type(timeout) is not int or not 1 <= timeout <= 3600:
        raise ValueError('task deadline must be an integer within 1..3600 seconds')
    policy = normalise_policy(policy)
    return {
        'spec': validate_spec(spec), 'workspace': workspace,
        'max_cycles': policy['max_parent_attempts'], 'max_research': policy['max_research'],
        'timeout_seconds': timeout, 'reply_prefix': REPLY_PREFIX,
        'refinement_policy': 'bounded-v2' if policy.get('version')==2 else 'bounded-v1', 'refinement_budget': policy,
    }


def snapshot_spec(output, config):
    """Recover the supplied input bytes, never a mutable external pathname."""
    raw, value = read_json(Path(output) / 'theorem-spec-input.json')
    spec = validate_spec(value)
    from hashlib import sha256
    if ('sha256:' + sha256(raw).hexdigest() != config['spec_input']['sha256']
            or content_hash(spec) != config['spec_input']['canonical_sha256']
            or (Path(output) / 'theorem-spec.json').read_bytes() != canonical_json(spec)):
        raise ValueError('theorem input changed after the probe was prepared')
    return spec


def final_reply(text, prefix=REPLY_PREFIX):
    """Match the coordinator's exact prefix delimiter before parsing its report."""
    if not isinstance(text, str) or not text.startswith(prefix + ' — '):
        return None
    _, separator, body = text.partition('\n')
    if not separator:
        raise ValueError('correlated task reply lacks its JSON report')
    value = parse_json(body)
    if not isinstance(value, dict):
        raise ValueError('correlated task reply requires a JSON object')
    return value


def expectation_result(evidence, options):
    options = scenario(**options)
    verified = evidence.get('formal_verified')
    outcome = evidence.get('mathematical_outcome')
    settled = evidence.get('execution_settled') is True
    matches = {
        'operational': True,
        'verified': settled and verified is True and outcome in {'verified-proof', 'direct-proof', 'controlled-reuse', 'verified-refinement'},
        'verified-refinement': settled and verified is True and outcome == 'verified-refinement'
            and evidence.get('live_refinement_verified') is True,
        'unverified': settled and verified is False and outcome == 'completed-unverified',
    }
    return {
        'expected': options['expectation'], 'observed': outcome,
        'expected_reason': options['reason'], 'observed_reason': evidence.get('reason'),
        'passed': matches[options['expectation']]
            and (options['reason'] is None or options['reason'] == evidence.get('reason')),
    }


def exit_code(report):
    if report.get('error') or report.get('cleanup_errors') or not report.get('operational_passed'):
        return 1
    if report.get('execution_settled') is not True:
        return 2
    return 0 if report.get('expectation', {}).get('passed') is True else 1
