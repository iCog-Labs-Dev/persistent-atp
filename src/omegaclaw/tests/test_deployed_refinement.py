"""Deployed acceptance cannot classify direct proof as a refinement loop."""
from copy import deepcopy
import json

import pytest

from commit_gate.canon import GENESIS_HASH, chain_hash, content_hash
from omegaclaw.deployed_refinement import assess_refinement_export
from omegaclaw.probe_inputs import DEFAULT_POLICY
from omegaclaw.tests.test_lemma_reuse import verified_graph
from omegaclaw.tests.test_refinement_probe import aligned_graph


def export_view(service, proof='p1'):
    from commit_gate.ops import UpsertNode, AddEdge
    from commit_gate.canon import canonical_json
    service.artifacts.put(canonical_json('True'))
    from omegaclaw.export import referenced_artifacts
    ops = [UpsertNode(n.label, n.node_id, dict(n.fields)).to_dict() for n in service.view.list_nodes(proof)]
    ops += [AddEdge(e.rel_type, e.src_id, e.dst_id, e.edge_id, dict(e.fields)).to_dict()
            for e in service.view.list_edges(proof)]
    for edge in service.view.list_edges(proof, 'HAS_ARTIFACT'):
        if edge.dst_id.startswith('sha256:'):
            ops.append(UpsertNode('Artifact', edge.dst_id, {'artifact_hash': edge.dst_id}).to_dict())
    event = {'proof_id': proof, 'ops': ops}
    digest = chain_hash(GENESIS_HASH, event)
    refs = referenced_artifacts([event], read=service.artifacts.get)
    bundle = {'proof_id': proof, 'head': [1, digest], 'chain': [[1, digest, GENESIS_HASH]], 'events': [event],
              'artifacts': {r: service.artifacts.get(r).hex() for r in refs}}
    return bundle


def test_direct_proof_without_research_cannot_satisfy_refinement(aligned_graph):
    graph = aligned_graph
    fields = dict(graph.view.node('p1/c-2').fields); fields['claim_text'] = 'True'
    graph.view.add_node('p1/c-1', 'Claim', fields)
    bundle = export_view(graph)
    final = {'proof_id': 'p1', 'formal_verified': True, 'execution_settled': True,
             'revision': 1, 'event_hash': bundle['head'][1]}
    # A valid exported proof/status still needs its original bounded refinement audit.
    with pytest.raises(ValueError, match='parent|audit'):
        assess_refinement_export(json.dumps(bundle).encode(), final, DEFAULT_POLICY, literal_target='True')


@pytest.mark.parametrize('field,value', [('execution_settled', None), ('event_hash', 'replacement'), ('proof_id', 'other')])
def test_refinement_requires_correlated_settled_final_authority(aligned_graph, field, value):
    bundle = export_view(aligned_graph)
    final = {'proof_id': 'p1', 'formal_verified': True, 'execution_settled': True,
             'revision': 1, 'event_hash': bundle['head'][1], field: value}
    with pytest.raises(ValueError, match='authority'):
        assess_refinement_export(json.dumps(bundle).encode(), final, DEFAULT_POLICY, literal_target='True')


@pytest.fixture
def refinement_export(aligned_graph):
    """Synthetic retained evidence exercises acceptance; it does not claim live invention."""
    from commit_gate.canon import canonical_json
    from omegaclaw.lemma_reuse import verified_lemma
    graph = aligned_graph
    view, artifacts = graph.view, graph.artifacts
    put = lambda value: artifacts.put(canonical_json(value))
    binding = verified_lemma(graph, 'p1', 'p1/c-2')
    binding_ref = put(binding)
    # Create a separate parent verification chain with the same checked fields.
    substitutions = {'p1/c-2': 'p1/c-1', 'p1/cert-1': 'p1/cert-parent', 'p1/fd-2': 'p1/fd-parent',
                     'p1/replay-1': 'p1/replay-parent', 'p1/al-2': 'p1/al-parent'}
    cert = dict(view.node('p1/cert-1').fields)
    parent_source = artifacts.put(b'import Init\ntheorem parent : True := by exact bridge\n')
    parent_cert = json.loads(artifacts.get(cert['artifact_hash']))
    parent_cert['native_target'] = {'declaration': 'parent', 'header': 'theorem parent : True', 'prefix': ''}
    parent_cert_hash = put(parent_cert)
    parent_input = json.loads(artifacts.get(cert['input_artifact_hash']))
    parent_input.update(source_artifact_hash=parent_source, native_target=parent_cert['native_target'],
        input={'kind': 'source', 'artifact_hash': parent_source, 'declaration': 'parent', 'starting_state': 'binders-introduced'})
    parent_input_hash = put(parent_input)
    parent_receipt = json.loads(artifacts.get(view.node('p1/replay-1').fields['receipt_artifact']))
    parent_receipt.update(run_id='p1/fr-parent', certificate_hash=parent_cert_hash,
        input_artifact_hash=parent_input_hash, source_artifact_hash=parent_source)
    parent_receipt['verification_cost']['axiom_audit']['source'] = 'theorem parent : True := by exact bridge'
    parent_receipt_hash = put(parent_receipt)
    report = json.loads(artifacts.get(view.node('p1/al-2').fields['report_artifact']))
    report['source_hash'] = parent_source
    changes = {'artifact_hash': parent_cert_hash, 'source_artifact_hash': parent_source,
        'input_artifact_hash': parent_input_hash, 'lean_source_artifact': parent_source,
        'producer_run_id': 'p1/fr-parent', 'run_id': 'p1/fr-parent', 'source_declaration': 'parent',
        'lean_name': 'parent', 'source_hash': parent_source, 'receipt_artifact': parent_receipt_hash,
        'report_artifact': put(report)}
    for old, new in substitutions.items():
        node = view.node(old)
        fields = {k: changes.get(k, substitutions.get(v, v) if isinstance(v, str) else v) for k, v in node.fields.items()}
        if node.label == 'FormalDeclaration': fields['lemma_reuse_artifact'] = binding_ref
        if node.label == 'Claim': fields['claim_text'] = 'True'
        view.add_node(new, node.label, fields)
    for i, edge in enumerate(list(view.list_edges('p1'))):
        if edge.src_id in substitutions:
            view.add_edge(edge.rel_type, substitutions[edge.src_id], substitutions.get(edge.dst_id, edge.dst_id), 'p1/parent-edge-' + str(i))
    view.add_node('p1/obs', 'Obstruction', {'kind': 'search-policy', 'formal_run_id': 'p1/fr-initial'})
    view.add_node('p1/fr-initial', 'FormalRun', {'status': 'stagnated'})
    research = {'format': 'omega-lemma-bridge-result-v1', 'proof_id': 'p1', 'claim_id': 'p1/c-1',
        'obstruction_id': 'p1/obs', 'formal_run_id': 'p1/fr-initial', 'operation_id': 'research-child', 'provider': 'DeepSeek'}
    from omegaclaw.tests.test_research_runtime import candidate
    import hashlib
    generated = candidate('True')
    context = {key: research[key] for key in ('proof_id', 'claim_id', 'obstruction_id', 'formal_run_id')}
    context.update(packet_artifact=put('packet'), manifest_artifact=put({'manifest': True}),
        payload_artifact=put({'payload': True}), packet_digest=content_hash('packet'))
    raw = json.dumps({'candidates': [generated]})
    request = {'schema_version': 1, 'request_id': content_hash(['bounded-step', 'internal-bounded', 'research'])[7:], 'workspace': 'reference',
        'operation': 'lemma-bridge', 'arguments': {'proof': 'p1', 'obstruction': 'p1/obs'}}
    request_bytes = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
    receipt = {'format': 'persistent-atp-research-response-v1', 'operation_id': 'research-child',
        'provider': 'DeepSeek', 'identity_digest': content_hash(context),
        'request_body_hash': 'sha256:' + hashlib.sha256(request_bytes).hexdigest(),
        'admitted_request': {'operation_id': 'research-child', 'request_id': request['request_id'], 'body_hex': request_bytes.hex()},
        'raw_text': raw, 'raw_hash': 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()}
    research.update(packet_artifact=context['packet_artifact'], packet_digest=context['packet_digest'],
        candidates=[generated], provenance={'context': context, 'response_receipt': receipt})
    for key in ('packet_artifact', 'manifest_artifact', 'payload_artifact'):
        view.add_edge('HAS_ARTIFACT', 'p1/obs', context[key], 'p1/research-' + key)
    fields = {'candidate_kind': 'mathematical-claim', 'statement': 'True',
        'formalization_spec': generated['formalization_spec'],
        'source_ids': ['p1/obs', 'p1/c-1'], 'result_artifact': put(research)}
    view.add_node('p1/hypothesis', 'SpeculativeHypothesis', fields)
    view.add_edge('PROMOTED_TO', 'p1/hypothesis', 'p1/c-2', 'p1/promoted')
    view.add_edge('DEPENDS_ON', 'p1/c-1', 'p1/c-2', 'p1/depends')
    from omegaclaw.refinement_evidence import verified_claim
    parent = verified_claim(graph, 'p1', 'p1/c-1')
    audit = {'format': 'persistent-atp-lemma-use-audit-v1', 'claim_id': 'p1/c-1',
        'certificate_id': parent['certificate_id'], 'certificate_hash': parent['certificate_hash'],
        'environment_hash': parent['environment_hash'], 'source_artifact_hash': parent['source_artifact_hash'],
        'source_hash': parent['native_source_hash'], 'lemma_binding_artifact': binding_ref,
        'parent_name': 'parent', 'lemma_name': 'bridge', 'used': True, 'exit_code': 0}
    audit_ref = put(audit)
    view.add_edge('HAS_ARTIFACT', 'p1/c-1', audit_ref, 'p1/use-audit')
    steps = []
    for name, phase in [('initial', 'initial'), ('research', None), ('formalize', None), ('verify', 'candidate'), ('refine', 'parent')]:
        steps.append({'step': name, 'child': name + '-child', 'status': 'settled',
            'search_cap': DEFAULT_POLICY[phase]['max_steps'] if phase else 0,
            'replay_cap': DEFAULT_POLICY['replay']['max_steps'] if phase else 0,
            'search_used': 1 if phase else 0, 'replay_used': 1 if phase else 0})
    steps[1]['body_hash'] = content_hash(request)
    report = {'format': 'persistent-atp-bounded-refinement-v1', 'proof_id': 'p1', 'policy': DEFAULT_POLICY,
        'task_operation_id': 'internal-bounded', 'reason': 'TARGET_VERIFIED', 'steps': steps, 'usage': {'search': 3, 'replay': 3},
        'selection': {'id': 'p1/hypothesis', 'fields': fields}}
    report_ref = put(report)
    view.add_edge('HAS_ARTIFACT', 'p1/c-1', report_ref, 'p1/bounded-audit')
    final = {'proof_id': 'p1', 'formal_verified': True, 'execution_settled': True, 'reason': 'TARGET_VERIFIED',
        'bounded_audit_artifact': report_ref, 'lemma_use_audit_artifact': audit_ref, 'bounded_usage': report['usage'],
        'cycles_used': 2, 'research_used': 1,
        'initial_result': {'run_id': 'p1/fr-initial', 'mathematical_disposition': 'stagnated', 'obstruction_contexts': [{'obstruction_id': 'p1/obs'}]}}
    return graph, final


def coordinator_report(outcome):
    """Use production formatting so compact reports cannot drift from tests."""
    from omegaclaw.frameworks.tasks import TaskWorkflow
    from omegaclaw.probe_inputs import final_reply
    ref = {'workspace_id': 'reference', 'operation_id': 'public-bounded'}
    request_id = 'original-bounded-request'
    task = {'id': 'task', 'proof_id': outcome['proof_id'],
        'request': {'spec': {'theorem': 'True'}, 'reply_prefix': 'PERSISTENT_ATP_FINAL'},
        'reason': outcome['reason'], 'cycles': outcome['cycles_used'], 'research': outcome['research_used'],
        'errors': [], 'steps': {'bounded-refinement': request_id},
        'operations': {'bounded-refinement': ref}, 'cycle_result': outcome,
        'operation_execution': {'bounded-refinement': {'operation_ref': ref, 'request_id': request_id,
            'lifecycle': 'succeeded', 'execution_settled': True}}}
    status = {key: outcome[key] for key in ('proof_id', 'revision', 'event_hash', 'formal_verified')}
    status.update(literal_target='True', target_artifact={'hash': 'sha256:' + '1'*64})
    final = final_reply(TaskWorkflow._report(task, status), prefix='PERSISTENT_ATP_FINAL')
    operations = [{'ref': ref, 'request_id': request_id, 'lifecycle': 'succeeded',
        'proof_id': outcome['proof_id'], 'result': deepcopy(outcome),
        'project_revision': outcome['revision'], 'journal_hash': outcome['event_hash']}]
    return final, operations


def assess_fixture(graph, outcome):
    bundle = export_view(graph)
    outcome.update(revision=1, event_hash=bundle['head'][1])
    final, operations = coordinator_report(outcome)
    assert 'initial_result' not in final['cycle']
    assert 'bounded_audit_artifact' not in final
    return assess_refinement_export(json.dumps(bundle).encode(), final, DEFAULT_POLICY,
        literal_target='True', operations=operations)


@pytest.mark.parametrize('include_internal_id', [False, True])
def test_complete_retained_candidate_and_parent_evidence_is_required(refinement_export, include_internal_id):
    graph, final = refinement_export
    if include_internal_id: final['operation_id'] = 'internal-bounded'
    result = assess_fixture(graph, final)
    assert result['mathematical_outcome'] == 'verified-refinement'
    assert result['candidate']['certificate_id'] != result['parent']['certificate_id']


@pytest.mark.parametrize('field,value', [('status', 'replay-pending'), ('actor', 'producer'), ('sorry_detected', True)])
def test_failed_or_nonindependent_candidate_never_satisfies_refinement(refinement_export, field, value):
    graph, final = refinement_export
    node = 'p1/cert-1' if field == 'status' else 'p1/replay-1'
    graph.view.set_field(node, field, value)
    with pytest.raises(ValueError): assess_fixture(graph, final)


def test_missing_actual_use_audit_is_rejected(refinement_export):
    graph, final = refinement_export
    final['lemma_use_audit_artifact'] = final['bounded_audit_artifact']
    with pytest.raises(ValueError, match='actual-use'): assess_fixture(graph, final)


@pytest.mark.parametrize('change', ['missing-operation', 'wrong-ref', 'different-cycle', 'wrong-request'])
def test_compact_coordinator_report_requires_the_original_complete_operation(refinement_export, change):
    graph, outcome = refinement_export
    bundle = export_view(graph)
    outcome.update(revision=1, event_hash=bundle['head'][1])
    final, operations = coordinator_report(outcome)
    if change == 'missing-operation': operations = []
    elif change == 'wrong-ref': operations[0]['ref'] = {'workspace_id': 'reference', 'operation_id': 'other'}
    elif change == 'different-cycle': final['cycle']['bounded_usage']['replay'] += 1
    else: operations[0]['request_id'] = 'replacement'
    with pytest.raises(ValueError, match='operation|cycle'):
        assess_refinement_export(json.dumps(bundle).encode(), final, DEFAULT_POLICY,
            literal_target='True', operations=operations)


@pytest.mark.parametrize('complete_operation', [True, False])
def test_deployed_client_refreshes_complete_operations_after_compact_final(tmp_path, monkeypatch, refinement_export, complete_operation):
    import queue
    import threading
    from types import SimpleNamespace
    import omegaclaw.container_acceptance as client
    from omegaclaw.probe_inputs import REPLY_PREFIX
    graph, outcome = refinement_export
    # The deployed client checks the complete source specification, rather than
    # the deliberately abbreviated historical spec used by the shared fixture.
    from commit_gate.canon import canonical_json
    spec = {'theorem': 'True', 'definitions': {}, 'assumptions': [], 'quantifier_domains': {},
        'allowed_background': [], 'targets': ['True'], 'verification_policy': {'independent_lean_replay': True}}
    graph.view.set_field('p1/c-1', 'theorem_spec_artifact', graph.artifacts.put(canonical_json(spec)))
    alignment = graph.view.node('p1/al-parent')
    review = json.loads(graph.artifacts.get(alignment.fields['report_artifact']))
    review['spec_hash'] = content_hash(spec)
    graph.view.set_field('p1/al-parent', 'report_artifact', graph.artifacts.put(canonical_json(review)))
    bundle = export_view(graph); raw = json.dumps(bundle).encode()
    outcome.update(revision=1, event_hash=bundle['head'][1])
    final, operations = coordinator_report(outcome)
    calls = []
    def request(url, **kwargs):
        calls.append(url)
        if '/operations/' in url:
            # The poll immediately before final delivery is stale. Collection
            # after delivery must refresh it, rather than reuse that poll.
            return operations if complete_operation and len(calls) > 1 else []
        return {'formal_verified': True, 'literal_target': 'True', 'revision': 1, 'journal_hash': bundle['head'][1]}
    class Session:
        def __init__(self, *args, **kwargs):
            self.lock = threading.Lock(); self.ws = SimpleNamespace(send=lambda value: None)
            self.replies = queue.Queue(); self.frames = []
            self.replies.put({'text': REPLY_PREFIX + ' — result\n' + json.dumps(final)})
        def wait(self, *args): pass
        def ping(self): pass
        def close(self): pass
    async def export(*args, **kwargs):
        (tmp_path / 'proof-export.json').write_bytes(raw)
        return {'lifecycle': 'succeeded'}
    spec = {'theorem': 'True', 'definitions': {}, 'assumptions': [], 'quantifier_domains': {},
        'allowed_background': [], 'targets': ['True'], 'verification_policy': {'independent_lean_replay': True}}
    (tmp_path / 'spec.json').write_text(json.dumps(spec)); (tmp_path / 'token').write_text('test-only')
    monkeypatch.setattr(client, 'request', request); monkeypatch.setattr(client, 'Session', Session)
    monkeypatch.setattr(client, 'export_proof', export)
    result = client.main(['--spec', str(tmp_path / 'spec.json'), '--token-file', str(tmp_path / 'token'),
        '--output', str(tmp_path), '--expect', 'verified-refinement'])
    saved = json.loads((tmp_path / 'report.json').read_text())
    assert result == (0 if complete_operation else 1), saved
    assert saved['passed'] is complete_operation
    if complete_operation:
        assert saved['refinement']['mathematical_outcome'] == 'verified-refinement'
        assert saved['operation_evidence'] == 'operations.json'
        assert operations[0]['result']['initial_result']['run_id'] == 'p1/fr-initial'
        assert json.loads((tmp_path / 'operations.json').read_text()) == operations


@pytest.mark.parametrize('change', ['missing', 'provider', 'raw', 'context', 'candidate'])
def test_live_refinement_requires_captured_research_provenance(refinement_export, change):
    from omegaclaw.deployed_refinement import research_provenance
    graph, outcome = refinement_export
    hypothesis = graph.view.node('p1/hypothesis')
    research = json.loads(graph.artifacts.get(hypothesis.fields['result_artifact']))
    if change == 'missing': research.pop('provenance')
    elif change == 'provider': research['provenance']['response_receipt']['provider'] = 'other'
    elif change == 'raw': research['provenance']['response_receipt']['raw_text'] = '{}'
    elif change == 'context': research['provenance']['context']['formal_run_id'] = 'other'
    else: research['candidates'][0]['statement'] = 'Different candidate'
    with pytest.raises(ValueError):
        research_provenance(graph, research, hypothesis,
            bounded_report=json.loads(graph.artifacts.get(outcome['bounded_audit_artifact'])), workspace_id='reference')


@pytest.mark.parametrize('change', ['empty-hash', 'wrong-hash', 'missing-request', 'request-bytes',
    'operation-id', 'request-id', 'proof', 'obstruction', 'operation-kind', 'duplicate-field'])
def test_research_provenance_binds_exact_admitted_request_and_operation(refinement_export, change):
    from omegaclaw.deployed_refinement import research_provenance
    import hashlib
    graph, outcome = refinement_export
    hypothesis = graph.view.node('p1/hypothesis')
    research = json.loads(graph.artifacts.get(hypothesis.fields['result_artifact']))
    receipt = research['provenance']['response_receipt']; admitted = receipt['admitted_request']
    if change == 'empty-hash': receipt['request_body_hash'] = ''
    elif change == 'wrong-hash': receipt['request_body_hash'] = content_hash('unrelated')
    elif change == 'missing-request': receipt.pop('admitted_request')
    elif change == 'request-bytes': admitted['body_hex'] += '20'
    elif change == 'operation-id': admitted['operation_id'] = 'other-operation'
    elif change == 'request-id': admitted['request_id'] = 'other-request'
    else:
        request = json.loads(bytes.fromhex(admitted['body_hex']))
        if change in {'proof', 'obstruction'}: request['arguments'][change] = 'other'
        elif change == 'operation-kind': request['operation'] = 'proof-status'; request['arguments'] = {'proof': 'p1'}
        body = json.dumps(request).encode()
        if change == 'duplicate-field': body = b'{"request_id":"duplicate",' + body[1:]
        admitted['body_hex'] = body.hex()
        receipt['request_body_hash'] = 'sha256:' + hashlib.sha256(body).hexdigest()
    with pytest.raises(ValueError):
        research_provenance(graph, research, hypothesis,
            bounded_report=json.loads(graph.artifacts.get(outcome['bounded_audit_artifact'])), workspace_id='reference')


@pytest.mark.parametrize('field', ['request_id', 'workspace'])
@pytest.mark.parametrize('rebind_child_hash', [False, True])
def test_rehashed_research_request_cannot_replace_the_committed_child_request(refinement_export, field, rebind_child_hash):
    from commit_gate.canon import canonical_json
    import hashlib
    graph, outcome = refinement_export
    hypothesis = graph.view.node('p1/hypothesis')
    research = json.loads(graph.artifacts.get(hypothesis.fields['result_artifact']))
    receipt = research['provenance']['response_receipt']
    admitted = receipt['admitted_request']
    request = json.loads(bytes.fromhex(admitted['body_hex']))
    request[field] = 'substituted'
    body = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
    admitted.update(body_hex=body.hex(), request_id=request['request_id'])
    receipt['request_body_hash'] = 'sha256:' + hashlib.sha256(body).hexdigest()
    fields = dict(hypothesis.fields)
    fields['result_artifact'] = graph.artifacts.put(canonical_json(research))
    graph.view.set_field(hypothesis.node_id, 'result_artifact', fields['result_artifact'])
    audit = json.loads(graph.artifacts.get(outcome['bounded_audit_artifact']))
    audit['selection']['fields'] = fields
    # Keep the committed research step's original request hash. Updating all
    # receipt-local hashes and selection pointers must not bypass that anchor.
    # Even a resealed child hash cannot change task-derived IDs or the receiver
    # workspace carried by the correlated bounded operation.
    if rebind_child_hash:
        audit['steps'][1]['body_hash'] = content_hash(request)
    ref = graph.artifacts.put(canonical_json(audit))
    graph.view.remove_edge('p1/bounded-audit')
    graph.view.add_edge('HAS_ARTIFACT', 'p1/c-1', ref, 'p1/bounded-audit')
    outcome['bounded_audit_artifact'] = ref
    with pytest.raises(ValueError, match='child request'):
        assess_fixture(graph, outcome)


@pytest.mark.parametrize('change', ['missing-hash', 'wrong-hash', 'wrong-child', 'wrong-task'])
def test_research_provenance_requires_the_committed_child_binding(refinement_export, change):
    from omegaclaw.deployed_refinement import research_provenance
    graph, outcome = refinement_export
    hypothesis = graph.view.node('p1/hypothesis')
    research = json.loads(graph.artifacts.get(hypothesis.fields['result_artifact']))
    report = json.loads(graph.artifacts.get(outcome['bounded_audit_artifact']))
    if change == 'missing-hash': report['steps'][1].pop('body_hash')
    elif change == 'wrong-hash': report['steps'][1]['body_hash'] = content_hash('different request')
    elif change == 'wrong-child': report['steps'][1]['child'] = 'different-operation'
    else: report['task_operation_id'] = 'different-task'
    with pytest.raises(ValueError, match='child request'):
        research_provenance(graph, research, hypothesis, bounded_report=report, workspace_id='reference')
