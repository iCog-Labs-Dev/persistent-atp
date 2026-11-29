"""Read-only refinement acceptance over a hash-checked receiver export.

This inspects retained verification evidence. It does not run Lean or grant
verification authority. Live model execution must be supplied by the deployment.
"""
import json
import hashlib
from types import SimpleNamespace

from commit_gate.apply import apply_ops
from commit_gate.ops import ops_from_dicts
from commit_gate.state import MemoryView
from .export import check_export
from .lemma_reuse import _artifact, _node, validate_export_binding
from .refinement_evidence import budget_evidence, verified_claim
from commit_gate.canon import content_hash


def research_provenance(service, research, hypothesis, *, bounded_report, workspace_id):
    """Bind captured content to the committed child request, not receipt-local hashes."""
    from alignment.llm_client import extract_json_from_text
    provenance = research.get('provenance') or {}
    context, receipt = provenance.get('context') or {}, provenance.get('response_receipt') or {}
    raw = receipt.get('raw_text')
    from .contracts import validate_request
    from .specification import parse_json
    admitted = receipt.get('admitted_request') or {}
    try:
        body = bytes.fromhex(admitted['body_hex'])
        request = validate_request(parse_json(body.decode('utf-8')))
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError('research provenance lacks its exact admitted request bytes') from error
    steps = [row for row in bounded_report.get('steps', []) if row.get('step') == 'research']
    task = bounded_report.get('task_operation_id')
    if (len(steps) != 1 or not isinstance(task, str) or not task
            or not isinstance(workspace_id, str) or not workspace_id
            or steps[0].get('status') != 'settled' or steps[0].get('child') != research['operation_id']
            or steps[0].get('body_hash') != content_hash(request)
            or request['request_id'] != content_hash(['bounded-step', task, 'research'])[7:]
            or request['workspace'] != workspace_id):
        raise ValueError('research receipt differs from its committed child request')
    if (receipt.get('format') != 'persistent-atp-research-response-v1'
            or receipt.get('operation_id') != research['operation_id']
            or receipt.get('provider') != research['provider']
            or receipt.get('identity_digest') != content_hash(context)
            or not isinstance(raw, str)
            or receipt.get('raw_hash') != 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()
            or receipt.get('request_body_hash') != 'sha256:' + hashlib.sha256(body).hexdigest()
            or admitted.get('operation_id') != research['operation_id']
            or admitted.get('request_id') != request['request_id']
            or request['operation'] != 'lemma-bridge'
            or request['arguments'] != {'proof': research['proof_id'], 'obstruction': research['obstruction_id']}
            or any(context.get(k) != research.get(k) for k in (
                'proof_id', 'claim_id', 'obstruction_id', 'formal_run_id', 'packet_artifact', 'packet_digest'))):
        raise ValueError('refinement lacks a bound captured research response')
    if extract_json_from_text(raw).get('candidates') != research.get('candidates'):
        raise ValueError('research candidates differ from the captured provider response')
    candidates = research.get('candidates') or []
    if not any(candidate.get('statement', '').strip() == hypothesis.fields.get('statement')
            and candidate.get('formalization_spec') == hypothesis.fields.get('formalization_spec') for candidate in candidates):
        raise ValueError('selected candidate differs from captured research content')
    for key in ('packet_artifact', 'manifest_artifact', 'payload_artifact'):
        _artifact(service, context.get(key))
    return {'provider': receipt['provider'], 'raw_hash': receipt['raw_hash'],
        'request_body_hash': receipt['request_body_hash'], 'context_digest': receipt['identity_digest'],
        'child_request_hash': steps[0]['body_hash'], 'request_id': request['request_id'], 'workspace_id': workspace_id}


def exported_service(raw):
    check_export(raw)
    bundle = json.loads(raw)
    view = MemoryView()
    for event in bundle['events']:
        apply_ops(view, ops_from_dicts(event['ops']))
    blobs = {key: bytes.fromhex(value) for key, value in bundle['artifacts'].items()}
    return bundle, SimpleNamespace(view=view, artifacts=SimpleNamespace(get=blobs.__getitem__))


def bounded_operation(final, operations):
    """Resolve the compact coordinator cycle through its original public ref."""
    cycle = final.get('cycle') or {}
    ref = (final.get('operations') or {}).get('bounded-refinement')
    execution = (final.get('operation_execution') or {}).get('bounded-refinement') or {}
    matches = [row for row in operations if row.get('ref') == ref] if ref else []
    if len(matches) != 1:
        raise ValueError('bounded audit requires the complete original receiver operation')
    snapshot = matches[0]
    outcome = snapshot.get('result') or {}
    if (snapshot.get('lifecycle') != 'succeeded' or snapshot.get('proof_id') != final['proof_id']
            or execution.get('operation_ref') != ref or execution.get('request_id') != snapshot.get('request_id')
            or execution.get('execution_settled') is not True or outcome.get('execution_settled') is not True
            or outcome.get('proof_id') != final['proof_id']
            or outcome.get('revision') != final['revision'] or outcome.get('event_hash') != final['event_hash']
            or snapshot.get('project_revision') != final['revision'] or snapshot.get('journal_hash') != final['event_hash']):
        raise ValueError('bounded operation differs from settled coordinator authority')
    for key in ('bounded_audit_artifact', 'bounded_usage', 'cycles_used', 'research_used', 'reason'):
        if key not in cycle or cycle[key] != outcome.get(key):
            raise ValueError('compact cycle differs from complete bounded operation: ' + key)
    if ('operation_id' in cycle or 'operation_id' in outcome) and cycle.get('operation_id') != outcome.get('operation_id'):
        raise ValueError('compact cycle differs from complete bounded operation identity')
    if any(final.get(key) != outcome.get(key) for key in ('reason', 'cycles_used', 'research_used')):
        raise ValueError('bounded operation differs from coordinator attempt counts')
    return outcome


def bounded_audit(service, proof, outcome):
    ref = outcome.get('bounded_audit_artifact')
    if not ref or not any(e.dst_id == ref for e in service.view.edges_from(proof + '/c-1', 'HAS_ARTIFACT')):
        raise ValueError('refinement lacks its committed bounded audit')
    report = json.loads(_artifact(service, ref))
    if (report.get('format') != ('persistent-atp-bounded-refinement-v2' if report.get('policy',{}).get('version')==2 else 'persistent-atp-bounded-refinement-v1') or report.get('proof_id') != proof
            or not isinstance(report.get('task_operation_id'), str) or not report['task_operation_id']
            or outcome.get('operation_id', report['task_operation_id']) != report['task_operation_id']
            or report.get('reason') != outcome.get('reason') or report.get('usage') != outcome.get('bounded_usage')):
        raise ValueError('bounded audit differs from original receiver operation')
    return report


def parent_use_audit(service, proof, parent, binding_ref, audit_ref):
    """A supplied lemma is demonstrated reuse only after a bound native-use check."""
    binding = json.loads(_artifact(service, binding_ref))
    validate_export_binding(service, binding)
    candidate = verified_claim(service, proof, binding['claim_id'], declaration_id=binding['declaration_id'])
    if (candidate['certificate_id'] == parent['certificate_id']
            or candidate['native_source_hash'] != binding.get('native_replay_source_hash')
            or not any(e.dst_id == binding['claim_id'] for e in service.view.edges_from(parent['claim_id'], 'DEPENDS_ON'))):
        raise ValueError('reuse lacks its separate verified parent dependency')
    if not audit_ref or not any(e.dst_id == audit_ref for e in service.view.edges_from(parent['claim_id'], 'HAS_ARTIFACT')):
        raise ValueError('parent independent replay lacks a committed actual-use audit')
    audit = json.loads(_artifact(service, audit_ref))
    if audit.get('audit_policy') == 'durable-use-v1' or 'execution_receipt' in audit:
        from .usage_audit import validate_attached_audit
        validate_attached_audit(audit)
    expected = {'format': 'persistent-atp-lemma-use-audit-v1', 'claim_id': parent['claim_id'],
        'certificate_id': parent['certificate_id'], 'certificate_hash': parent['certificate_hash'],
        'environment_hash': parent['environment_hash'], 'source_artifact_hash': parent['source_artifact_hash'],
        'source_hash': parent['native_source_hash'], 'lemma_binding_artifact': binding_ref,
        'parent_name': parent['lean_name'], 'lemma_name': binding['lean_name']}
    if (any(audit.get(k) != v for k, v in expected.items()) or audit.get('used') is not True
            or type(audit.get('exit_code')) is not int or audit['exit_code'] != 0
            or audit.get('audit_environment') != binding.get('audit_environment')):
        raise ValueError('parent independent replay lacks a bound successful actual-use audit')
    return {'artifact': audit_ref, 'lemma_name': binding['lean_name'], 'claim_id': binding['claim_id']}


def assess_refinement_export(raw, final, policy, *, literal_target, operations=()):
    bundle, service = exported_service(raw)
    proof = bundle['proof_id']
    if (final.get('proof_id') != proof or final.get('formal_verified') is not True
            or final.get('execution_settled') is not True
            or [final.get('revision'), final.get('event_hash')] != bundle['head']):
        raise ValueError('refinement final report differs from settled receiver authority')
    parent_claim = _node(service, proof + '/c-1', 'Claim')
    if parent_claim.fields.get('claim_text') != literal_target:
        raise ValueError('refinement changed the literal parent theorem')
    outcome = bounded_operation(final, operations)
    report = bounded_audit(service, proof, outcome)
    if report.get('policy') != policy:
        raise ValueError('refinement audit differs from original task limits')
    steps = report.get('steps') or []
    if policy.get('version')==2:
        from .fallback_evidence import validate_v2_report
        validate_v2_report(service,report)
        valid=([r['step'] for r in steps[:2]]==['initial','research'] and steps[-1]['step']=='refine')
    else:valid=[row['step'] for row in steps]==['initial', 'research', 'formalize', 'verify', 'refine']
    if not valid:
        raise ValueError('verified refinement requires research, candidate verification and a subsequent parent attempt')
    accounting = budget_evidence(policy, steps)
    if (not accounting['all_children_settled'] or report.get('usage') != accounting['usage']
            or outcome.get('bounded_usage') != accounting['usage']
            or final.get('cycles_used') != 2 or final.get('research_used') != 1):
        raise ValueError('refinement accounting or attempt counts differ')
    selected = report.get('selection') or {}
    hypothesis = _node(service, selected.get('id'), 'SpeculativeHypothesis')
    if hypothesis.fields.get('candidate_kind') != 'mathematical-claim' or selected.get('fields') != dict(hypothesis.fields):
        raise ValueError('refinement did not select the original mathematical candidate')
    research = json.loads(_artifact(service, hypothesis.fields['result_artifact']))
    initial = outcome.get('initial_result') or {}
    obstructions = {r['obstruction_id'] for r in initial.get('obstruction_contexts', [])}
    obstruction = _node(service, research.get('obstruction_id'), 'Obstruction')
    if (initial.get('mathematical_disposition') not in {'stagnated', 'budget-exhausted'}
            or obstruction.fields.get('kind') not in {'search-policy', 'resource'}
            or obstruction.fields.get('formal_run_id') != initial.get('run_id')
            or research.get('formal_run_id') != initial.get('run_id')
            or _node(service, initial.get('run_id'), 'FormalRun').fields.get('status') not in {'stagnated', 'budget-exhausted'}
            or obstruction.node_id not in obstructions
            or obstruction.node_id not in hypothesis.fields.get('source_ids', [])
            or parent_claim.node_id not in hypothesis.fields.get('source_ids', [])
            or research.get('format') != 'omega-lemma-bridge-result-v1'
            or research.get('proof_id') != proof or research.get('claim_id') != parent_claim.node_id
            or research.get('operation_id') != steps[1]['child']
            or research.get('provider') not in {'DeepSeek', 'ASIOne'}):
        raise ValueError('refinement lacks obstruction-bound research execution')
    provenance = research_provenance(service, research, hypothesis, bounded_report=report,
        workspace_id=(final['operations']['bounded-refinement']).get('workspace_id'))
    candidates = {e.dst_id for e in service.view.edges_from(hypothesis.node_id, 'PROMOTED_TO')}
    dependencies = {e.dst_id for e in service.view.edges_from(parent_claim.node_id, 'DEPENDS_ON')}
    if len(candidates) != 1 or not candidates <= dependencies:
        raise ValueError('selected candidate was not admitted as the parent dependency')
    candidate_id = next(iter(candidates))
    candidate = verified_claim(service, proof, candidate_id)
    parent = verified_claim(service, proof, parent_claim.node_id)
    if candidate['certificate_id'] == parent['certificate_id']:
        raise ValueError('candidate and parent require separate independent replay')
    declaration = _node(service, parent['declaration_id'], 'FormalDeclaration')
    binding_ref = declaration.fields['lemma_reuse_artifact']
    binding = json.loads(_artifact(service, binding_ref))
    if any(binding.get(k) != v for k, v in candidate.items() if k in {
            'claim_id', 'certificate_id', 'declaration_id', 'replay_id', 'environment_hash', 'lean_name'}):
        raise ValueError('parent input does not bind the selected verified candidate')
    if binding.get('native_replay_source_hash') != candidate['native_source_hash']:
        raise ValueError('reused candidate replay source changed')
    for record in binding.get('records', []):
        node = _node(service, record['id'], record['label'])
        if dict(node.fields) != record['fields']:
            raise ValueError('reused candidate record changed')
    audit_ref = outcome.get('lemma_use_audit_artifact')
    parent_use_audit(service, proof, parent, binding_ref, audit_ref)
    if policy.get('version')==2:
        attached=json.loads(_artifact(service,audit_ref))
        account = report['use_audit_account']
        if (account['status'] != 'completed' or account['invocations'] != 1
                or account['receipt']['verdict'] != 'used'
                or attached.get('execution_receipt') != account['receipt']):
            raise ValueError('actual-use receipt differs from bounded audit resource account')
    return {'mathematical_outcome': 'verified-refinement', 'formal_verified': True,
        'execution_settled': True, 'candidate': candidate, 'parent': parent,
        'research_provider': research['provider'], 'research_receipt': provenance, 'accounting': accounting,
        'usage_audit_artifact': audit_ref, 'live_model_execution': 'requires deployment provenance'}
