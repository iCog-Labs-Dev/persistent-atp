"""Exact admitted bytes remain distinct from canonical mathematical hashing."""
import hashlib
import json
from threading import RLock
from types import SimpleNamespace

import pytest

from commit_gate.canon import canonical_json, content_hash
from omegaclaw.contracts import ContractError
from omegaclaw.jobs import JobLedger
from omegaclaw.research_receipts import response_receipt, received_text


@pytest.fixture
def admitted(tmp_path):
    jobs = JobLedger(tmp_path / 'jobs.db')
    request = {'schema_version': 1, 'request_id': 'research', 'workspace': 'reference',
        'operation': 'lemma-bridge', 'arguments': {'proof': 'π', 'obstruction': 'π/obs'}}
    operation = jobs.submit(request)[0]['operation_id']
    identity = {'proof_id': 'π', 'obstruction_id': 'π/obs'}
    state = {'identity': identity, 'identity_digest': content_hash(identity), 'provider': 'fixture', 'response_receipt_version': 1}
    service = SimpleNamespace(jobs=jobs, lock=RLock(), workspace='reference')
    try:
        yield service, operation, state, request
    finally:
        jobs.conn.close()


def test_research_receipt_retains_exact_admitted_serialization_across_restart(admitted):
    service, operation, state, request = admitted
    body = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
    assert body != canonical_json(request)  # Admission escapes Unicode.
    receipt = response_receipt(service, operation, state, 'raw response')
    assert bytes.fromhex(receipt['admitted_request']['body_hex']) == body
    assert receipt['request_body_hash'] == 'sha256:' + hashlib.sha256(body).hexdigest()
    state['response_receipt'] = receipt
    assert received_text(service, operation, state) == 'raw response'
    same, created = service.jobs.submit(request)
    assert created is False and same['operation_id'] == operation
    assert response_receipt(service, operation, state, 'raw response') == receipt


@pytest.mark.parametrize('field,value', [('request_body', b'{}'), ('request_id', 'different'), ('operation', 'proof-status')])
def test_private_admission_record_must_match_receipt_binding(admitted, field, value):
    service, operation, state, _ = admitted
    service.jobs.conn.execute(f'UPDATE operations SET {field}=? WHERE operation_id=?', (value, operation))
    with pytest.raises(ContractError): response_receipt(service, operation, state, 'raw')


def test_migrated_legacy_job_does_not_invent_or_backfill_missing_request_bytes(admitted):
    service, operation, state, request = admitted
    service.jobs.conn.execute('ALTER TABLE operations DROP COLUMN request_body')
    path = service.jobs.conn.execute('PRAGMA database_list').fetchone()['file']
    service.jobs.conn.close()
    service.jobs = JobLedger(path)
    receipt = response_receipt(service, operation, state, 'legacy response')
    assert 'admitted_request' not in receipt
    assert service.jobs.submit(request)[1] is False
    state['response_receipt'] = receipt
    assert received_text(service, operation, state) == 'legacy response'
    service.jobs.conn.close()


def test_rehashed_private_admission_cannot_replace_the_reserved_child_request(admitted):
    service, _, state, request = admitted
    task = 'bounded-task'
    request['request_id'] = content_hash(['bounded-step', task, 'research'])[7:]
    operation = service.jobs.submit(request)[0]['operation_id']
    service.jobs.conn.execute('INSERT INTO bounded_steps VALUES (?,?,?,?,?,?,?, ?,NULL,NULL,NULL)',
        (task, 'research', operation, content_hash(request), canonical_json(request).decode(), 0, 0, 'reserved'))
    receipt = response_receipt(service, operation, state, 'raw')
    assert receipt['admitted_request']['request_id'] == request['request_id']
    request['request_id'] = 'substituted'
    body = json.dumps(request, sort_keys=True, separators=(',', ':')).encode()
    service.jobs.conn.execute('UPDATE operations SET request_id=?,body_hash=?,request_body=? WHERE operation_id=?',
        (request['request_id'], hashlib.sha256(body).hexdigest(), body, operation))
    with pytest.raises(ContractError, match='reserved child request'):
        response_receipt(service, operation, state, 'raw')
