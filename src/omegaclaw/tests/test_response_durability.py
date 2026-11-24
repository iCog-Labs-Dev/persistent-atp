"""Receiver-owned research receipts, without optional providers or model services."""
import asyncio
from copy import deepcopy
import hashlib
import json

import pytest

from omegaclaw.contracts import ContractError
from omegaclaw.frameworks.omega import OmegaAdapter
from omegaclaw.receiver import ReferenceReceiver
from omegaclaw.research_receipts import (
    PUBLIC_FORMAT, REJECTION_CODE, ResearchResponseRejected, received_text,
    verified_local_settlement,
)
from omegaclaw.tests.test_research_recovery import research, interrupt_before_commit
from omegaclaw.tests.test_research_runtime import candidate
from persistent_atp_client import AsyncClient
from persistent_atp_client.adapters.local import LocalReceiverAdapter
from persistent_atp_client.codecs import fingerprint, request_from_json, to_dict


def invalid_reply():
    item = candidate('True')
    item['formalization_spec']['verification_policy'] = ['independent Lean replay']
    return {'candidates': [item]}


def reject(case):
    with pytest.raises(ResearchResponseRejected) as error:
        case.run()
    return error.value.outcome


@pytest.mark.parametrize('raw,stage,path', [
    ('A response without JSON.', 'json', 'JSON'),
    (json.dumps(invalid_reply()), 'schema', 'verification_policy'),
])
def test_rejected_content_is_saved_before_validation_and_reused_after_restart(research, raw, stage, path):
    research.llm.responses = [raw]
    outcome = reject(research)
    state = research.state()
    assert received_text(research.service, research.operation_id, state) == raw
    assert state['response_receipt']['raw_hash'] == 'sha256:' + hashlib.sha256(raw.encode()).hexdigest()
    assert state['response_rejection']['stage'] == stage
    assert outcome['error_code'] == REJECTION_CODE and outcome['execution_settled'] is True
    assert path in outcome['summary']
    assert not any(key in state for key in ('response', 'hypothesis_ids', 'result_artifact'))
    assert research.service.store.verify_chain('p1') == research.revision
    assert not research.service.store.active_leases('p1')
    research.restart(provider='replacement-provider')
    assert reject(research) == outcome
    assert len(research.llm.history) == 1


@pytest.mark.parametrize('valid,phase', [(True, 'response-received'), (False, 'response-received'), (False, 'response-rejected')])
def test_crashes_after_receipt_or_rejection_do_not_call_the_model_again(research, monkeypatch, valid, phase):
    research.llm.responses = [{'candidates': [candidate('True')]} if valid else invalid_reply()]
    interrupt_before_commit(research, monkeypatch, phase=phase)
    research.restart(provider='replacement-provider')
    if valid:
        assert len(research.run()['hypothesis_ids']) == 1
        assert research.service.store.verify_chain('p1') == research.revision + 1
    else:
        assert reject(research)['execution_settled'] is True
        assert research.service.store.verify_chain('p1') == research.revision
    assert len(research.llm.history) == 1


@pytest.mark.parametrize('field', ['raw_text', 'raw_hash', 'identity_digest', 'operation_id', 'request_body_hash', 'provider'])
def test_corrupt_receipt_never_authorizes_settlement_or_regeneration(research, field):
    research.llm.responses = [invalid_reply()]
    outcome = reject(research)
    state = research.state()
    state['response_receipt'][field] = 'corrupt'
    research.service.jobs.save_research(research.operation_id, state)
    assert verified_local_settlement(research.service, research.operation_id, outcome) is None
    with pytest.raises(ContractError, match='receipt differs'):
        research.run()
    assert len(research.llm.history) == 1
    assert research.service.store.verify_chain('p1') == research.revision


def test_saved_valid_candidates_must_match_the_raw_reply(research, monkeypatch):
    saved = interrupt_before_commit(research, monkeypatch, phase='candidate-saved')
    saved['response'][0]['statement'] = 'Changed after receipt'
    research.service.jobs.save_research(research.operation_id, saved)
    with pytest.raises(ContractError, match='candidates differ'):
        research.run()
    assert len(research.llm.history) == 1
    assert research.service.store.verify_chain('p1') == research.revision


@pytest.mark.parametrize('failure', ['transport', 'receipt-storage'])
def test_a_reply_not_durably_received_stays_unknown_and_is_never_requested_again(research, monkeypatch, failure):
    generate, save = research.llm.generate, research.workflow._save
    def lose(*args):
        generate(*args)
        raise OSError('lost transport response')
    def storage(operation, state):
        if state.get('phase') == 'response-received':
            raise OSError('could not persist received content')
        return save(operation, state)
    with monkeypatch.context() as patch:
        if failure == 'transport':
            patch.setattr(research.llm, 'generate', lose)
            expected = ContractError
        else:
            patch.setattr(research.workflow, '_save', storage)
            expected = OSError
        with pytest.raises(expected):
            research.run()
    assert research.state()['generation_started'] and 'response_receipt' not in research.state()
    research.restart(provider='fixture')
    with pytest.raises(ContractError, match='delivery is uncertain'):
        research.run()
    assert len(research.llm.history) == 1
    assert verified_local_settlement(research.service, research.operation_id,
        {'error_code': REJECTION_CODE, 'execution_settled': True}) is None
    assert research.service.store.verify_chain('p1') == research.revision


def test_legacy_unknown_failure_is_not_reclassified_from_its_error_message(research, monkeypatch):
    interrupt_before_commit(research, monkeypatch, phase='response-received')
    state = research.state()
    for key in ('response_receipt', 'response_receipt_version', 'generation_started'):
        state.pop(key, None)
    research.service.jobs.save_research(research.operation_id, state)
    with pytest.raises(ContractError, match='delivery is uncertain'):
        research.run()
    assert len(research.llm.history) == 1
    assert verified_local_settlement(research.service, research.operation_id, {
        'error_code': 'ContractError', 'summary': 'verification_policy is invalid', 'execution_settled': True}) is None


def test_public_rejected_operation_is_failed_but_settled_and_survives_receiver_restart(research, tmp_path):
    research.llm.responses = [invalid_reply()]
    receiver = ReferenceReceiver(research.service)
    async def submit():
        client = AsyncClient(LocalReceiverAdapter(receiver))
        handle = await client.lemma_bridge('p1', 'p1/obs-1', workspace_id='reference', request_id='research')
        return await handle.wait(timeout=10, poll_interval=.01)
    adapter = None
    try:
        snapshot = asyncio.run(submit())
        assert snapshot.lifecycle == 'failed' and snapshot.result['execution_settled'] is True
        evidence = snapshot.result['settlement_evidence']
        request = request_from_json(receiver._db.execute('SELECT body FROM requests WHERE operation_id=?',
            (snapshot.ref.operation_id,)).fetchone()['body'])
        assert evidence['format'] == PUBLIC_FORMAT
        assert evidence['operation_ref'] == snapshot.ref.to_dict()
        assert evidence['request_id'] == 'research' and evidence['proof_id'] == 'p1'
        assert evidence['request_fingerprint'] == fingerprint(request)
        assert 'raw_text' not in json.dumps(to_dict(snapshot))
        adapter = OmegaAdapter(LocalReceiverAdapter(receiver), workspace='reference', cache_path=tmp_path/'omega.json')
        intent = {'kind': 'lemma-bridge', 'fingerprint': fingerprint(request)}
        assert adapter.tasks._settlement(snapshot, intent) is True
        for key in ('operation_ref', 'request_id', 'request_fingerprint', 'proof_id', 'service_receipt_hash'):
            corrupt = to_dict(snapshot)
            corrupt['result'] = deepcopy(corrupt['result'])
            corrupt['result']['settlement_evidence'][key] = 'incorrect'
            assert adapter.tasks._settlement(corrupt, intent) is None, key
        forged = to_dict(snapshot)
        forged['result'] = {'error_code': REJECTION_CODE, 'execution_settled': True}
        assert adapter.tasks._settlement(forged, intent) is None
        adapter.close(); adapter = None
        receiver.close()
        research.restart()
        receiver = ReferenceReceiver(research.service)
        restored = asyncio.run(submit())
        assert restored == snapshot
        assert len(research.llm.history) == 1
    finally:
        if adapter: adapter.close()
        receiver.close()


def test_receiver_does_not_trust_a_producer_supplied_settlement_flag(research, monkeypatch):
    receiver = ReferenceReceiver(research.service)
    forged = {'phase': 'failed', 'lifecycle': 'failed', 'proof_id': 'p1', 'error_code': REJECTION_CODE,
        'execution_settled': True, 'settlement_evidence': {'format': PUBLIC_FORMAT, 'execution_settled': True}}
    monkeypatch.setattr(research.service, '_execute', lambda *args: forged)
    async def submit():
        client = AsyncClient(LocalReceiverAdapter(receiver))
        handle = await client.lemma_bridge('p1', 'p1/obs-1', workspace_id='reference', request_id='research')
        return await handle.wait(timeout=10, poll_interval=.01)
    try:
        result = asyncio.run(submit()).result
        assert result['execution_settled'] is None and 'settlement_evidence' not in result
    finally: receiver.close()


@pytest.mark.parametrize('boundary', ['response-received', 'response-rejected', 'publication'])
def test_public_rejection_recovers_after_worker_loss_before_publication(research, monkeypatch, boundary):
    research.llm.responses = [invalid_reply()]
    receiver = ReferenceReceiver(research.service)
    async def interrupted():
        handle = await AsyncClient(LocalReceiverAdapter(receiver)).lemma_bridge('p1', 'p1/obs-1',
            workspace_id='reference', request_id='research')
        async with asyncio.timeout(10):
            while receiver._pending:
                await asyncio.sleep(.01)
        assert (await handle.snapshot()).lifecycle == 'running'
        return handle.ref
    save = research.workflow._save
    def crash_saved(operation, state):
        save(operation, state)
        if state.get('phase') == boundary:
            raise SystemExit('worker stopped after durable research checkpoint')
    def crash_publication(*args):
        raise SystemExit('worker stopped before publishing its known failure')
    try:
        with monkeypatch.context() as patch:
            patch.setattr(research.workflow, '_save', crash_saved)
            if boundary == 'publication':patch.setattr(receiver, '_finish', crash_publication)
            ref = asyncio.run(interrupted())
    finally:receiver.close()
    research.restart()
    receiver = ReferenceReceiver(research.service)
    async def recover():
        handle = await AsyncClient(LocalReceiverAdapter(receiver)).lemma_bridge('p1', 'p1/obs-1',
            workspace_id='reference', request_id='research')
        assert handle.ref == ref
        return await handle.wait(timeout=10, poll_interval=.01)
    try:
        snapshot = asyncio.run(recover())
        assert snapshot.lifecycle == 'failed' and snapshot.result['error_code'] == REJECTION_CODE
        assert snapshot.result['execution_settled'] is True
        assert len(research.llm.history) == 1
        assert research.service.store.verify_chain('p1') == research.revision
    finally:receiver.close()
