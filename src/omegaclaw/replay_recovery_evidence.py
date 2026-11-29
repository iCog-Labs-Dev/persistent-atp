"""Read-only release assertions for an original replay recovered after restart."""
import json
from commit_gate.canon import content_hash
from mathproof.formal_v2 import without_nulls
from .deployed_refinement import bounded_audit, bounded_operation, exported_service
from .refinement_evidence import budget_evidence, verified_claim


def assess(fault, before, after, report, *, export, operations):
    operation, request = fault['response'], fault['request']
    receipt = operation['receipt']
    if (operation.get('format') != 'maths-ai-replay-operation-v1' or operation.get('status') != 'completed'
            or operation.get('replay_id') != content_hash(without_nulls(request))
            or without_nulls(operation.get('request')) != without_nulls(request) or receipt.get('status') != 'verified'):
        raise ValueError('fault does not identify the original completed replay')
    for field in ('run_id', 'certificate_hash', 'input_artifact_hash', 'source_artifact_hash', 'environment_hash'):
        if receipt.get(field) != request.get(field): raise ValueError('recovered replay binding changed')
    for snapshot in (before, after):
        if any(len(snapshot.get(key, [])) != 1 for key in ('runs', 'attempts', 'replays', 'replay_operations')):
            raise ValueError('recovery duplicated native search or replay')
        if snapshot['runs'][0]['run_id'] != request['run_id']:
            raise ValueError('recovery replaced the original run')
        saved = snapshot['replay_operations'][0]
        if (saved['replay_id'] != operation['replay_id'] or saved['status'] != 'completed'
                or without_nulls(json.loads(saved['request_json'])) != without_nulls(request)
                or json.loads(saved['receipt_json']) != receipt
                or json.loads(snapshot['replays'][0]['attestation_json']) != receipt):
            raise ValueError('recovery receipt differs from provider durable evidence')
    for key in ('runs', 'attempts', 'replays', 'replay_operations'):
        if before[key] != after[key]:
            raise ValueError('restart changed original search or replay identity or accounting')
    final, status = report['final'], report['status']
    bundle, service = exported_service(export)
    if (final.get('proof_id') != bundle['proof_id']
            or [final.get('revision'), final.get('event_hash')] != bundle['head']):
        raise ValueError('recovery export differs from coordinator authority')
    outcome = bounded_operation(final, operations)
    audit = bounded_audit(service, bundle['proof_id'], outcome)
    steps, policy = audit.get('steps') or [], audit['policy']
    accounting = budget_evidence(policy, steps)
    parent = verified_claim(service, bundle['proof_id'], bundle['proof_id'] + '/c-1')
    replay = service.view.node(parent['replay_id'])
    if (json.loads(service.artifacts.get(parent['receipt_artifact'])) != receipt
            or replay.fields.get('run_id') != request['run_id']
            or parent['certificate_hash'] != request['certificate_hash']
            or [row['step'] for row in steps] != ['initial']
            or not accounting['all_children_settled'] or accounting['usage'] != outcome.get('bounded_usage')
            or policy['initial']['max_steps'] != before['runs'][0]['admitted_max_steps']
            or policy['replay']['max_steps'] != request['budget']['max_steps']):
        raise ValueError('recovery export does not bind the original replay and allowance')
    usage = outcome.get('bounded_usage') or {}
    search_cost = before['runs'][0].get('consumed_steps')
    replay_cost = receipt.get('verification_cost', {}).get('tactic_steps')
    if replay_cost is None:
        replay_cost = request['budget']['max_steps']
    if type(replay_cost) is not int or replay_cost < 0:
        raise ValueError('invalid original replay cost')
    wall_cost = receipt.get('verification_cost', {}).get('wall_clock_ms')
    wall_limit = request['budget'].get('wall_clock_ms')
    if (wall_cost is not None and (type(wall_cost) is not int or wall_cost < 0
            or (wall_limit is not None and wall_cost > wall_limit))):
        raise ValueError('recovered replay exceeds its original time allowance')
    if (wall_limit != policy['replay'].get('wall_clock_ms')
            or type(search_cost) is not int or search_cost < 0):
        raise ValueError('recovery changed original resource limits or accounting')
    if (report.get('passed') is not True or final.get('formal_verified') is not True
            or status.get('formal_verified') is not True or final.get('execution_settled') is not True
            or final.get('revision') != status.get('revision') or final.get('event_hash') != status.get('journal_hash')
            or outcome.get('initial_result', {}).get('run_id') != request['run_id']
            or final.get('cycles_used') != 1 or final.get('research_used') != 0
            or usage.get('search') != search_cost
            or usage.get('replay') != replay_cost
            or not 0 <= usage.get('search', -1) <= before['runs'][0]['admitted_max_steps']
            or not 0 <= usage.get('replay', -1) <= request['budget']['max_steps']):
        raise ValueError('original task did not settle with its original allowance and authority')
    return {'passed': True, 'original_run_id': request['run_id'], 'original_replay_id': operation['replay_id'],
            'provider_replays': 1, 'formal_verified': True, 'execution_settled': True,
            'automatic_replacement_replay': False, 'bounded_usage': usage}
