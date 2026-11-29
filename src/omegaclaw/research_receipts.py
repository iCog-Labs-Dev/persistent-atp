"""Operational research receipts; none of these records establish proof truth."""
from copy import deepcopy
import hashlib
import json

from commit_gate.canon import content_hash

from .contracts import ContractError, validate_request
from .frameworks.settlement import PUBLIC_FORMAT, REJECTION_CODE

STALE_CODE = 'RESEARCH_STALE_AUTHORITY'
SETTLEMENT_CODES = {REJECTION_CODE, STALE_CODE}

RESPONSE_FORMAT = 'persistent-atp-research-response-v1'
LOCAL_FORMAT = 'persistent-atp-research-rejection-v1'
BOUNDED_FORMAT = 'persistent-atp-bounded-local-settlement-v1'


class ResearchResponseRejected(ContractError):
    code = REJECTION_CODE

    def __init__(self, outcome):
        self.code = outcome.get('error_code', REJECTION_CODE)
        self.outcome = deepcopy(outcome)
        self.public_summary = outcome['summary']
        super().__init__(self.public_summary)


def _job(service, operation):
    with service.lock:
        row = service.jobs.conn.execute('SELECT * FROM operations WHERE operation_id=?', (operation,)).fetchone()
    if row is None or row['workspace'] != service.workspace:
        raise ContractError('research receipt has no scoped admitted operation')
    return row


def response_receipt(service, operation, state, raw):
    if (not isinstance(raw, str) or not isinstance(state.get('provider'), str)
            or not isinstance(state.get('identity_digest'), str)):
        raise ContractError('research receipt requires raw model text and its saved provider/context binding')
    job = _job(service, operation)
    if job['operation'] != 'lemma-bridge':
        raise ContractError('research receipt belongs to another operation kind')
    receipt = {'format': RESPONSE_FORMAT, 'operation_id': operation,
        'request_body_hash': 'sha256:' + job['body_hash'],
        'identity_digest': state['identity_digest'], 'provider': state['provider'],
        'raw_text': raw, 'raw_hash': 'sha256:' + hashlib.sha256(raw.encode('utf-8')).hexdigest()}
    # Migrated legacy jobs retain NULL: do not reconstruct bytes that were
    # never stored or change their historical receipt shape during recovery.
    if job['request_body'] is not None:
        body = bytes(job['request_body'])
        request = validate_request(json.loads(body))
        identity = state.get('identity') or {}
        if (hashlib.sha256(body).hexdigest() != job['body_hash']
                or request['request_id'] != job['request_id'] or request['workspace'] != job['workspace']
                or request['operation'] != job['operation']
                or request['arguments'] != {'proof': identity.get('proof_id'), 'obstruction': identity.get('obstruction_id')}):
            raise ContractError('retained research request differs from its admitted operation')
        step = service.jobs.conn.execute('SELECT * FROM bounded_steps WHERE child=?', (operation,)).fetchone()
        if step is not None and (step['step'] != 'research' or step['body_hash'] != content_hash(request)
                or json.loads(step['request_body']) != request
                or request['request_id'] != content_hash(['bounded-step', step['task'], 'research'])[7:]):
            raise ContractError('research receipt differs from its reserved child request')
        receipt['admitted_request'] = {'operation_id': operation, 'request_id': job['request_id'], 'body_hex': body.hex()}
    return receipt


def received_text(service, operation, state):
    receipt = state.get('response_receipt')
    if (state.get('response_receipt_version') != 1
            or not isinstance(receipt, dict) or not isinstance(receipt.get('raw_text'), str)
            or state.get('identity_digest') != content_hash(state.get('identity'))
            or receipt != response_receipt(service, operation, state, receipt['raw_text'])):
        raise ContractError('saved research response receipt differs from its admitted binding')
    return receipt['raw_text']


def rejection_outcome(service, operation):
    """Validate private durable evidence before calling a refusal settled."""
    state = service.jobs.research_state(operation)
    received_text(service, operation, state)
    rejection = state.get('response_rejection')
    if (state.get('phase') != 'response-rejected' or any(key in state for key in ('response', 'result_artifact', 'hypothesis_ids'))
            or not isinstance(rejection, dict) or set(rejection) != {'code', 'stage', 'diagnostics', 'receipt_hash'}
            or rejection['code'] != REJECTION_CODE or rejection['stage'] not in {'json', 'schema'}
            or not isinstance(rejection['diagnostics'], list) or not rejection['diagnostics']
            or any(not isinstance(item, str) or not item for item in rejection['diagnostics'])
            or rejection['receipt_hash'] != content_hash(state['response_receipt'])):
        raise ContractError('saved research rejection has no bound received response')
    job = _job(service, operation)
    evidence = {'format': LOCAL_FORMAT, 'service_operation_id': operation,
        'workspace_id': service.workspace, 'proof_id': state['identity']['proof_id'],
        'request_body_hash': 'sha256:' + job['body_hash'], 'context_digest': state['identity_digest'],
        'response_receipt_hash': content_hash(state['response_receipt']),
        'rejection_hash': content_hash(rejection), 'execution_settled': True}
    return {'proof_id': state['identity']['proof_id'], 'obstruction_id': state['identity']['obstruction_id'],
        'phase': 'failed', 'lifecycle': 'failed', 'error_code': REJECTION_CODE, 'reason': REJECTION_CODE,
        'summary': ('Research response rejected during ' + rejection['stage'] + ' validation: '
            + '; '.join(rejection['diagnostics']))[:1024],
        'validation_errors': rejection['diagnostics'], 'execution_settled': True,
        'settlement_evidence': evidence, 'component_mode': 'llm-research'}


def stale_outcome(service, operation):
    state = service.jobs.research_state(operation)
    identity = state.get('identity') or {}
    if (not state.get('stale_authority') or state.get('identity_digest') != content_hash(identity)
            or state['stale_authority']['revision'] <= identity['revision']):
        raise ContractError('stale authority has no original admitted context')
    for key in ('packet_artifact','manifest_artifact','payload_artifact'):
        from artifacts.hashing import hash_content
        if hash_content(service.artifacts.get(identity[key])) != identity[key]:
            raise ContractError('original stale research context is corrupt')
    received = 'response_receipt' in state
    if received: received_text(service, operation, state)
    started = bool(state.get('generation_started') or state.get('bounded_generation_started'))
    settled = received or not started
    evidence = {'format':'persistent-atp-research-stale-authority-v1',
        'service_operation_id':operation,'workspace_id':service.workspace,
        'proof_id':identity['proof_id'],'request_body_hash':'sha256:'+_job(service,operation)['body_hash'],
        'context_digest':state['identity_digest'],'stale_authority':state['stale_authority'],
        'generation_count':int(started or received),'execution_settled':settled,
        'error_code':STALE_CODE,
        'response_receipt_hash':content_hash(state['response_receipt']) if received else None}
    return {'proof_id':identity['proof_id'],'obstruction_id':identity['obstruction_id'],
        'phase':'failed','lifecycle':'failed','reason':STALE_CODE,'error_code':STALE_CODE,
        'summary':'research inputs changed; the original operation has stale authority. No saved suggestion was rebased.',
        'execution_settled':settled,'settlement_pending':not settled,
        'settlement_evidence':evidence,'component_mode':'llm-research'}


def local_research_outcome(service, operation):
    state=service.jobs.research_state(operation)
    return stale_outcome(service,operation) if state.get('stale_authority') else rejection_outcome(service,operation)


def bounded_evidence(service, operation):
    from .bounded_ledger import BoundedLedger
    ledger = BoundedLedger(service.jobs)
    state = ledger.state(operation)
    step = ledger.step(operation, 'research')
    if not state or not step or _job(service, operation)['operation'] != 'bounded-refine':
        raise ContractError('bounded settlement has no research child')
    rejection = local_research_outcome(service, step['child'])
    if rejection.get('execution_settled') is not True: raise ContractError('research receipt reconciliation remains pending')
    steps = [dict(row) for row in service.jobs.conn.execute(
        'SELECT * FROM bounded_steps WHERE task=? ORDER BY step', (operation,))]
    if (any(row['status'] != 'settled' for row in steps)
            or json.loads(step['outcome'] or '{}').get('settlement_evidence') != rejection['settlement_evidence']
            or (state.get('research_result') or {}).get('settlement_evidence') != rejection['settlement_evidence']):
        raise ContractError('bounded task still has unsettled or mismatched work')
    return {'format': BOUNDED_FORMAT, 'service_operation_id': operation,
        'workspace_id': service.workspace, 'proof_id': state['proof_id'],
        'request_body_hash': 'sha256:' + _job(service, operation)['body_hash'],
        'rejection_operation_id': step['child'], 'child_settlement_hash': content_hash(rejection['settlement_evidence']),
        'steps_digest': content_hash(steps), 'execution_settled': True,
        **({'error_code': STALE_CODE} if rejection.get('error_code') == STALE_CODE else {})}


def verified_local_settlement(service, operation, outcome):
    """Only receiver-owned records, not exception names/model flags, qualify."""
    if not isinstance(outcome, dict) or outcome.get('error_code') not in SETTLEMENT_CODES:
        return None
    try:
        job = _job(service, operation)
        if job['operation'] == 'lemma-bridge':
            evidence = local_research_outcome(service, operation)['settlement_evidence']
            if evidence.get('execution_settled') is not True: return None
        elif job['operation'] == 'bounded-refine':
            from .bounded_ledger import BoundedLedger
            state = BoundedLedger(service.jobs).state(operation)
            if state.get('phase') != 'completed' or state.get('outcome') != outcome:
                # Cached service responses contain transport wrapper fields.
                if state.get('phase') != 'completed' or any(state.get('outcome', {}).get(key) != outcome.get(key)
                        for key in ('error_code', 'proof_id', 'settlement_evidence')):
                    return None
            evidence = bounded_evidence(service, operation)
        else:
            return None
        if outcome.get('settlement_evidence') == evidence and outcome.get('proof_id') == evidence['proof_id']:
            return evidence
    except (ContractError, KeyError, ValueError, TypeError):
        pass
    return None


def public_settlement(request, ref, evidence):
    from persistent_atp_client.codecs import fingerprint
    return {'format': PUBLIC_FORMAT, 'error_code': evidence.get('error_code', REJECTION_CODE),
        'operation_ref': ref.to_dict(), 'request_id': request.request_id,
        'request_fingerprint': fingerprint(request), 'proof_id': evidence['proof_id'],
        'service_receipt_hash': content_hash(evidence), 'execution_settled': True}
