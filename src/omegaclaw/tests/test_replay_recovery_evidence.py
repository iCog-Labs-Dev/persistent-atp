"""Release assessment uses the real compact coordinator format and full export."""
from copy import deepcopy
import json

import pytest

from commit_gate.canon import canonical_json, content_hash
from omegaclaw.replay_recovery_evidence import assess
from omegaclaw.probe_inputs import DEFAULT_POLICY
from omegaclaw.tests.test_deployed_refinement import (
    coordinator_report, export_view, refinement_export,
)
from omegaclaw.tests.test_refinement_probe import aligned_graph
from omegaclaw.tests.test_lemma_reuse import verified_graph


@pytest.fixture
def evidence(refinement_export):
    graph, outcome = refinement_export
    replay = graph.view.node('p1/replay-parent')
    receipt = json.loads(graph.artifacts.get(replay.fields['receipt_artifact']))
    receipt['verification_cost']['tactic_steps'] = 2
    receipt_ref = graph.artifacts.put(canonical_json(receipt))
    graph.view.set_field(replay.node_id, 'receipt_artifact', receipt_ref)
    request = {key: receipt[key] for key in (
        'run_id', 'certificate_hash', 'input_artifact_hash', 'source_artifact_hash', 'environment_hash')}
    request['budget'] = {'max_steps': 20, 'wall_clock_ms': DEFAULT_POLICY['replay']['wall_clock_ms']}
    operation = {'format': 'maths-ai-replay-operation-v1', 'replay_id': content_hash(request),
        'status': 'completed', 'request': request, 'receipt': receipt}
    provider = {'runs': [{'run_id': request['run_id'], 'admitted_max_steps': 40, 'consumed_steps': 3}],
        'attempts': [{'run_id': request['run_id'], 'attempt': 1}],
        'replays': [{'attestation_json': json.dumps(receipt)}],
        'replay_operations': [{'replay_id': operation['replay_id'], 'status': 'completed',
            'request_json': json.dumps(request), 'receipt_json': json.dumps(receipt)}]}
    policy = deepcopy(DEFAULT_POLICY)
    policy['initial']['max_steps'] = policy['total_search_steps'] = 40
    policy['replay']['max_steps'] = policy['total_replay_steps'] = 20
    policy.update(max_parent_attempts=1, max_research=0)
    usage = {'search': 3, 'replay': 2}
    audit = {'format': 'persistent-atp-bounded-refinement-v1', 'proof_id': 'p1',
        'task_operation_id': 'internal-bounded', 'policy': policy, 'reason': 'TARGET_VERIFIED', 'usage': usage,
        'steps': [{'step': 'initial', 'child': 'initial-child', 'status': 'settled',
            'search_cap': 40, 'replay_cap': 20, 'search_used': 3, 'replay_used': 2}]}
    audit_ref = graph.artifacts.put(canonical_json(audit))
    graph.view.add_node(audit_ref, 'Artifact', {'artifact_hash': audit_ref})
    graph.view.add_edge('HAS_ARTIFACT', 'p1/c-1', audit_ref, 'p1/recovery-audit')
    outcome.update(bounded_audit_artifact=audit_ref, bounded_usage=usage, cycles_used=1, research_used=0,
        initial_result={'run_id': request['run_id']})
    bundle = export_view(graph)
    outcome.update(revision=1, event_hash=bundle['head'][1])
    final, operations = coordinator_report(outcome)
    report = {'passed': True, 'status': {'formal_verified': True, 'revision': 1, 'journal_hash': bundle['head'][1]},
        'final': final, 'operation_evidence': 'operations.json'}
    return {'request': request, 'response': operation}, provider, deepcopy(provider), report, json.dumps(bundle).encode(), operations


def check(values):
    return assess(*values[:4], export=values[4], operations=values[5])


def test_original_receipt_can_settle_after_provider_and_receiver_restart(evidence):
    assert 'initial_result' not in evidence[3]['final']['cycle']
    assert 'bounded_usage' not in evidence[3]['final']
    assert check(evidence)['passed'] is True


@pytest.mark.parametrize('mutation', [
    lambda f, b, a, r, ops: a['replays'].append(a['replays'][0]),
    lambda f, b, a, r, ops: a['attempts'].append(a['attempts'][0]),
    lambda f, b, a, r, ops: a['runs'][0].update(consumed_steps=0),
    lambda f, b, a, r, ops: a['replay_operations'][0].update(updated_at='changed-after-restart'),
    lambda f, b, a, r, ops: a['replays'][0].update(cost=0),
    lambda f, b, a, r, ops: r['final'].update(execution_settled=None),
    lambda f, b, a, r, ops: r['final']['cycle']['bounded_usage'].update(replay=21),
    lambda f, b, a, r, ops: r['final']['cycle']['bounded_usage'].update(search=0),
    lambda f, b, a, r, ops: r['final']['cycle']['bounded_usage'].update(replay=0),
    lambda f, b, a, r, ops: f['request']['budget'].update(max_steps=21),
    lambda f, b, a, r, ops: ops[0]['result']['initial_result'].update(run_id='replacement'),
    lambda f, b, a, r, ops: ops.clear(),
    lambda f, b, a, r, ops: ops[0].update(request_id='replacement'),
])
def test_invalid_recovery_cannot_pass_release_gate(evidence, mutation):
    mutation(*evidence[:4], evidence[5])
    with pytest.raises(ValueError): check(evidence)


def test_recovery_requires_an_export_at_the_reported_head(evidence):
    values = list(evidence)
    bundle = json.loads(values[4]); bundle['head'][1] = 'sha256:' + '0'*64
    values[4] = json.dumps(bundle).encode()
    with pytest.raises(ValueError): check(values)


@pytest.mark.parametrize('field', ['source_artifact_hash', 'environment_hash', 'input_artifact_hash'])
def test_changed_original_binding_is_rejected(evidence, field):
    evidence[0]['request'][field] = 'sha256:' + '0' * 64
    with pytest.raises(ValueError):
        check(evidence)
