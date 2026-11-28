"""Socket-free receiver restart tests with scripted wire evidence and a real gate.

These test delivery, authority and accounting; they do not claim a native proof.
"""
from copy import deepcopy
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest

from commit_gate.canon import canonical_json, content_hash
from commit_gate.ops import AddEdge, UpsertNode
from commit_gate.proposal import Proposal
from mathproof.formal_v2 import MANIFEST_HASH, without_nulls
from mathproof.formal_v2_admission import admit_search
from mathproof.maths_ai_http import MathsAIHTTPFormalATP, MathsAIAPIError
from mathproof.tests.test_maths_ai_http import scenario, attestation
from omegaclaw.formal_runtime import FormalProviderConfig
from omegaclaw.service import OperationService


class ReceiptProvider:
    def __init__(self, path, request, snapshot, artifacts):
        self.db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self.db.execute('CREATE TABLE IF NOT EXISTS original (id TEXT PRIMARY KEY, request TEXT, receipt TEXT)')
        self.request, self.snapshot, self.artifacts = request, snapshot, artifacts
        self.crash = False
        self.lose_reply = False
        self.calls = []

    def transport(self, client, method, path, data=None, *, binary=False, **kwargs):
        self.calls.append((method, path))
        if path.startswith('/formal-search/'):
            return deepcopy(self.snapshot)
        if path.startswith('/formal-artifacts/'):
            ref = path.removeprefix('/formal-artifacts/')
            return self.artifacts.get(ref), ref
        if path.startswith('/formal-replays/'):
            identity = path.removeprefix('/formal-replays/')
            row = self.db.execute('SELECT request,receipt FROM original WHERE id=?', (identity,)).fetchone()
            if method == 'PUT' and row is None:
                assert identity == content_hash(without_nulls(data))
                receipt = attestation(self.request, self.snapshot)
                self.db.execute('INSERT INTO original VALUES (?,?,?)', (identity, json.dumps(data), json.dumps(receipt)))
                row = (json.dumps(data), json.dumps(receipt))
                if self.crash: raise SystemExit('receiver dies after provider commit and before reply delivery')
                if self.lose_reply: raise MathsAIAPIError('lost replay reply')
            return {'format': 'maths-ai-replay-operation-v1', 'replay_id': identity,
                'status': 'completed' if row else 'not-started',
                'request': json.loads(row[0]) if row else None, 'receipt': json.loads(row[1]) if row else None}
        raise AssertionError((method, path))


def setup(tmp_path, monkeypatch):
    config = FormalProviderConfig('http://scripted-provider', mode='real')
    service = OperationService(tmp_path / 'receiver', formal_config=config)
    request, _, snapshot, remote, _ = scenario('source', 'accepted-gnn')
    for raw in remote.blobs.values(): service.artifacts.put(raw)
    proof, run = request['proof_id'], request['run_id']
    lease = service.store.issue_lease(proof, 'seed', actor='seed', worker_class='coordinator', selected_move_id=proof+'/c-1')
    source = request['input']['artifact_hash']
    ops = [UpsertNode('Claim', proof+'/c-1', {'status':'provisional'}),
        UpsertNode('FormalDeclaration', request['formal_declaration_id'], {'status':'aligned', 'lean_name': request['input']['declaration'],
            'lean_source_artifact':source}),
        UpsertNode('Environment', proof+'/env-1', {'environment_hash':request['environment_hash']}),
        UpsertNode('FormalRun', run, {'status':'searching','actor':'omega-formal-atp','environment_hash':request['environment_hash']}),
        UpsertNode('Alignment', proof+'/al-1', {'verdict':'aligned','lifecycle':'reviewed','actor':'seed'}),
        AddEdge('SEARCHES', run, request['formal_declaration_id'], proof+'/searches'),
        AddEdge('PINNED_ENVIRONMENT',request['formal_declaration_id'],proof+'/env-1',proof+'/pin'),
        AddEdge('ALIGNS_CLAIM',proof+'/al-1',proof+'/c-1',proof+'/aligns-claim'),
        AddEdge('ALIGNS_DECLARATION',proof+'/al-1',request['formal_declaration_id'],proof+'/aligns-decl')]
    result = service.gate.commit(Proposal(proof, lease.actor, lease.worker_class, ops=tuple(ops), base_revision=lease.base_revision,
        lease_id=lease.lease_id, fencing_token=lease.fencing_token, selected_move_id=lease.selected_move_id))
    assert result.accepted, result.to_dict()
    service.catch_up(proof)
    service.store.release_lease(proof, lease.lease_id, fencing_token=lease.fencing_token)
    lease = service.store.issue_lease(proof, 'search', actor='omega-formal-atp', worker_class='formal-atp', selected_move_id=run)
    for key in ('base_revision','lease_id','fencing_token'): request[key] = getattr(lease,key)
    digest = content_hash(without_nulls(request))
    snapshot['request_digest'] = snapshot['result']['request_digest'] = digest
    snapshot['result']['coordinator_binding'].update({key: request[key] for key in ('base_revision','lease_id','fencing_token')})
    provider = ReceiptProvider(tmp_path/'provider.sqlite',request,snapshot,remote)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', lambda self,*a,**kw: provider.transport(self,*a,**kw))
    client = service.formal.client()
    client._translate(snapshot,request)
    result = admit_search(client,run,lease,service.gate,service.artifacts)
    assert result.accepted, result.to_dict()
    service.catch_up(proof)
    service.store.release_lease(proof,lease.lease_id,fencing_token=lease.fencing_token)
    job,_ = service.jobs.submit({'request_id':'original','workspace':'reference','operation':'formal-search','arguments':{'proof':proof}})
    state = {'contract_manifest':MANIFEST_HASH,'phase':'search-admitted','provider_url':config.url,'proof_id':proof,'claim_id':proof+'/c-1',
        'run_id':run,'request':request,'binding':client.binding(run),'search_lease':lease.to_dict(),
        'replay_steps':20,'replay_wall_clock_ms':5000,'deadline':time.time()+120}
    service.jobs.save_formal(job['operation_id'],state)
    return service,provider,job['operation_id'],config


@pytest.mark.parametrize('authority', ['valid', 'released', 'expired', 'wrong-token'])
def test_original_replay_recovers_after_receiver_restart_without_new_replay(tmp_path, monkeypatch, authority):
    service,provider,operation,config = setup(tmp_path,monkeypatch)
    provider.crash = True
    with pytest.raises(SystemExit): service.formal.run(operation,'example','example/c-1',{'max_steps':100,'wall_clock_ms':45000})
    saved = service.jobs.formal_state(operation)
    assert saved['phase']=='replay-started' and 'receipt' not in saved
    assert saved['replay_request']['budget']=={'max_steps':20,'wall_clock_ms':5000}
    if authority == 'released':
        lease=saved['replay_lease'];service.store.release_lease('example',lease['lease_id'],fencing_token=lease['fencing_token'])
    service.close()
    provider.db.close()
    provider = ReceiptProvider(tmp_path/'provider.sqlite',provider.request,provider.snapshot,provider.artifacts)
    monkeypatch.setattr(MathsAIHTTPFormalATP,'_transport',lambda self,*a,**kw:provider.transport(self,*a,**kw))
    service=OperationService(tmp_path/'receiver',formal_config=config)
    if authority == 'expired':
        service.store._clock_ns = lambda: time.time_ns() + 3600 * 10**9
    if authority == 'wrong-token':
        changed = service.jobs.formal_state(operation)
        changed['replay_lease']['fencing_token'] += 1
        service.jobs.save_formal(operation, changed)
    try:
        if authority == 'valid':
            result=service.formal.run(operation,'example','example/c-1',{'max_steps':100,'wall_clock_ms':45000})
            assert result['claim_status']=='lean-verified'
            assert service.jobs.formal_state(operation)['phase']=='completed'
        else:
            with pytest.raises(MathsAIAPIError,match='commit gate rejected'):
                service.formal.run(operation,'example','example/c-1',{'max_steps':100,'wall_clock_ms':45000})
            assert service.view.node('example/c-1').fields['status']=='provisional'
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0]==1
        assert all(method=='GET' for method,_ in provider.calls)
        assert service.jobs.formal_state(operation)['replay_request']==saved['replay_request']
    finally:
        service.close();provider.db.close()


def test_lost_reply_is_read_back_and_settles_the_original_operation(tmp_path, monkeypatch):
    service, provider, operation, _ = setup(tmp_path, monkeypatch)
    provider.lose_reply = True
    try:
        result = service.formal.run(operation, 'example', 'example/c-1', {'max_steps':100, 'wall_clock_ms':45000})
        assert result['claim_status'] == 'lean-verified'
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 1
        assert sum(method == 'PUT' for method, _ in provider.calls) == 1
        assert service.jobs.formal_state(operation)['phase'] == 'completed'
    finally:
        service.close(); provider.db.close()


def public_request(service, monkeypatch):
    import asyncio
    from omegaclaw.receiver import ReferenceReceiver
    from persistent_atp_client import AsyncClient, FormalSearch, Budget
    from persistent_atp_client.adapters.local import LocalReceiverAdapter
    monkeypatch.setattr(ReferenceReceiver, '_formal_readiness', lambda self: True)
    monkeypatch.setattr(ReferenceReceiver, '_schedule', lambda *args: None)
    monkeypatch.setattr(ReferenceReceiver, '_schedule_replay_observation', lambda *args: None)
    receiver = ReferenceReceiver(service)
    request = AsyncClient(LocalReceiverAdapter(receiver)).prepare(FormalSearch('example', 'example/c-1', Budget(100,45000)),
        workspace_id='reference', request_id='public-recovery')
    admission = asyncio.run(receiver.submit(request))
    saved = service.jobs.conn.execute("SELECT operation_id FROM operations WHERE request_id='original'").fetchone()[0]
    job, _ = service.jobs.submit(receiver._legacy_request(request))
    service.jobs.save_formal(job['operation_id'], service.jobs.formal_state(saved))
    return receiver, request, admission, job


def test_public_operation_survives_lost_reply_lookup_outage_and_restart(tmp_path, monkeypatch):
    import asyncio
    from omegaclaw.receiver import ReferenceReceiver
    service, provider, _, config = setup(tmp_path, monkeypatch)
    receiver, request, admission, job = public_request(service, monkeypatch)
    provider.lose_reply = True
    observe = provider.transport
    unavailable = [True]
    def transport(self, method, path, *args, **kwargs):
        if unavailable[0] and method == 'GET' and path.startswith('/formal-replays/') and provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0]:
            raise MathsAIAPIError('temporary receipt lookup failure', status_code=503)
        return observe(self, method, path, *args, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    receiver._execute(admission.operation_ref.operation_id)
    pending = asyncio.run(receiver.get_operation(admission.operation_ref))
    assert pending.lifecycle == 'running' and pending.result['execution_settled'] is False
    saved = service.jobs.formal_state(job['operation_id'])
    assert service.jobs.get(job['operation_id'], 'reference')['phase'] == 'replay-observation'
    assert receiver._db.execute('SELECT replay_observations FROM requests').fetchone()[0] == 1
    receiver.close(); service.close()
    unavailable[0] = False
    service = OperationService(tmp_path/'receiver', formal_config=config)
    scheduled = []
    monkeypatch.setattr(ReferenceReceiver, '_schedule', lambda self, op: scheduled.append(op))
    receiver = ReferenceReceiver(service)
    try:
        assert scheduled == [admission.operation_ref.operation_id]
        retried = asyncio.run(receiver.submit(request))
        assert retried.operation_ref == admission.operation_ref
        receiver._execute(retried.operation_ref.operation_id)
        final = asyncio.run(receiver.get_operation(admission.operation_ref))
        assert final.lifecycle == 'succeeded' and final.result['execution_settled'] is True
        assert final.result['claim_status'] == 'lean-verified'
        assert service.jobs.formal_state(job['operation_id'])['replay_request'] == saved['replay_request']
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 1
        assert sum(method == 'PUT' for method, _ in provider.calls) == 1
    finally:
        receiver.close(); service.close(); provider.db.close()


def test_public_preflight_refusal_retries_same_allowance_without_a_replacement_replay(tmp_path, monkeypatch):
    import asyncio
    service, provider, _, _ = setup(tmp_path, monkeypatch)
    receiver, request, admission, job = public_request(service, monkeypatch)
    observe = provider.transport
    refuse = [True]
    def transport(self, method, path, *args, **kwargs):
        if refuse[0] and method == 'PUT' and path.startswith('/formal-replays/'):
            raise MathsAIAPIError('preflight unavailable', status_code=503)
        return observe(self, method, path, *args, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    try:
        receiver._execute(admission.operation_ref.operation_id)
        assert asyncio.run(receiver.get_operation(admission.operation_ref)).lifecycle == 'running'
        before = service.jobs.formal_state(job['operation_id'])
        refuse[0] = False
        receiver._execute(admission.operation_ref.operation_id)
        assert asyncio.run(receiver.get_operation(admission.operation_ref)).lifecycle == 'succeeded'
        after = service.jobs.formal_state(job['operation_id'])
        assert before['replay_request'] == after['replay_request']
        assert before['replay_lease'] == after['replay_lease']
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 1
    finally:
        receiver.close(); service.close(); provider.db.close()


@pytest.mark.parametrize('lookup', ['initial', 'after-replay'])
def test_public_receipt_observation_attempts_are_bounded(tmp_path, monkeypatch, lookup):
    import asyncio
    import omegaclaw.receiver as module
    service, provider, _, _ = setup(tmp_path, monkeypatch)
    receiver, request, admission, job = public_request(service, monkeypatch)
    monkeypatch.setattr(module, 'MAX_REPLAY_OBSERVATIONS', 2)
    observe = provider.transport
    provider.lose_reply = True
    def transport(self, method, path, *args, **kwargs):
        if method == 'GET' and path.startswith('/formal-replays/') and (
                lookup == 'initial' or provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0]):
            raise MathsAIAPIError('lookup unavailable', status_code=503)
        return observe(self, method, path, *args, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    try:
        for _ in range(3): receiver._execute(admission.operation_ref.operation_id)
        final = asyncio.run(receiver.get_operation(admission.operation_ref))
        assert final.lifecycle == 'failed'
        assert final.result['error_code'] == 'FORMAL_REPLAY_RECONCILIATION_REQUIRED'
        assert final.result['execution_settled'] is None
        assert receiver._db.execute('SELECT replay_observations FROM requests').fetchone()[0] == 2
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == (0 if lookup == 'initial' else 1)
    finally:
        receiver.close(); service.close(); provider.db.close()


def test_saved_full_receipt_can_settle_while_provider_is_offline(tmp_path, monkeypatch):
    import omegaclaw.formal_runtime as module
    service, provider, operation, _ = setup(tmp_path, monkeypatch)
    original = module.admit_replay
    def crash_before_gate(*args, **kwargs): raise SystemExit('receipt saved; gate not called yet')
    monkeypatch.setattr(module, 'admit_replay', crash_before_gate)
    try:
        with pytest.raises(SystemExit): service.formal.run(operation, 'example', 'example/c-1', {'max_steps':100,'wall_clock_ms':45000})
        assert 'replay_operation_artifact' in service.jobs.formal_state(operation)
        monkeypatch.setattr(module, 'admit_replay', original)
        def offline(*args, **kwargs): pytest.fail('saved complete evidence must not require provider I/O')
        monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', offline)
        assert service.formal.run(operation, 'example', 'example/c-1', {'max_steps':100,'wall_clock_ms':45000})['claim_status'] == 'lean-verified'
    finally:
        service.close(); provider.db.close()


@pytest.mark.parametrize('lookup', ['initial', 'after-replay'])
def test_public_pending_observation_resumes_automatically_without_resubmission(tmp_path, monkeypatch, lookup):
    import asyncio
    from omegaclaw.receiver import ReferenceReceiver
    import omegaclaw.receiver as module
    schedule = ReferenceReceiver._schedule
    retry = ReferenceReceiver._schedule_replay_observation
    service, provider, _, _ = setup(tmp_path, monkeypatch)
    receiver, request, admission, job = public_request(service, monkeypatch)
    monkeypatch.setattr(ReferenceReceiver, '_schedule', schedule)
    monkeypatch.setattr(ReferenceReceiver, '_schedule_replay_observation', retry)
    monkeypatch.setattr(module, 'REPLAY_OBSERVATION_RETRY_SECONDS', .05)
    provider.lose_reply = True
    observe = provider.transport
    failures = [1]
    def transport(self, method, path, *args, **kwargs):
        if failures[0] and method == 'GET' and path.startswith('/formal-replays/') and (
                lookup == 'initial' or provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0]):
            failures[0] -= 1
            raise MathsAIAPIError('temporary receipt lookup failure', status_code=503)
        return observe(self, method, path, *args, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    try:
        receiver._execute(admission.operation_ref.operation_id)
        assert asyncio.run(receiver.get_operation(admission.operation_ref)).lifecycle == 'running'
        end = time.monotonic() + 3
        while time.monotonic() < end:
            final = asyncio.run(receiver.get_operation(admission.operation_ref))
            if final.lifecycle == 'succeeded': break
            time.sleep(.01)
        assert final.lifecycle == 'succeeded'
        assert final.result['execution_settled'] is True
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 1
        assert sum(method == 'PUT' for method, _ in provider.calls) == 1
    finally:
        receiver.close(); service.close(); provider.db.close()


@pytest.mark.parametrize('failure', ['http-503', 'timeout', 'socket', 'process-interruption'])
def test_initial_replay_probe_recovers_with_original_identity_after_restart(tmp_path, monkeypatch, failure):
    import asyncio
    from omegaclaw.receiver import ReferenceReceiver
    service, provider, _, config = setup(tmp_path, monkeypatch)
    receiver, request, admission, job = public_request(service, monkeypatch)
    observe = provider.transport
    failures = [1]
    def transport(self, method, path, *args, **kwargs):
        if failures[0] and method == 'GET' and path.startswith('/formal-replays/'):
            failures[0] -= 1
            if failure == 'process-interruption':
                raise SystemExit('receiver dies during the first read-only replay probe')
            if failure == 'http-503':
                raise MathsAIAPIError('temporary first probe failure', status_code=503)
            if failure == 'timeout':
                raise MathsAIAPIError('temporary first probe timeout', code='FORMAL_TRANSPORT_TIMEOUT')
            raise OSError('temporary first probe connection failure')
        return observe(self, method, path, *args, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    try:
        if failure == 'process-interruption':
            with pytest.raises(SystemExit): receiver._execute(admission.operation_ref.operation_id)
        else:
            receiver._execute(admission.operation_ref.operation_id)
        pending = asyncio.run(receiver.get_operation(admission.operation_ref))
        assert pending.lifecycle == 'running'
        saved = service.jobs.formal_state(job['operation_id'])
        assert saved['replay_probe_pending'] is True
        assert saved['replay_request']['budget'] == {'max_steps': 20, 'wall_clock_ms': 5000}
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 0
        assert not any(method in {'PUT', 'POST'} for method, _ in provider.calls)
    finally:
        receiver.close(); service.close()
    service = OperationService(tmp_path/'receiver', formal_config=config)
    receiver = ReferenceReceiver(service)
    try:
        assert asyncio.run(receiver.submit(request)).operation_ref == admission.operation_ref
        receiver._execute(admission.operation_ref.operation_id)
        final = asyncio.run(receiver.get_operation(admission.operation_ref))
        assert final.lifecycle == 'succeeded' and final.result['execution_settled'] is True
        assert final.result['claim_status'] == 'lean-verified'
        resumed = service.jobs.formal_state(job['operation_id'])
        for field in ('replay_request', 'replay_lease', 'deadline'):
            assert resumed[field] == saved[field]
        assert resumed['replay_probe_pending'] is False
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 1
        assert sum(method == 'PUT' for method, _ in provider.calls) == 1
    finally:
        receiver.close(); service.close(); provider.db.close()


@pytest.mark.parametrize('lost_reply', [False, True])
def test_initial_probe_404_preserves_legacy_replay_and_uncertain_delivery_barrier(tmp_path, monkeypatch, lost_reply):
    from omegaclaw.formal_runtime import ReplayReconciliationRequired
    service, provider, operation, _ = setup(tmp_path, monkeypatch)
    observe = provider.transport
    posts = []
    def transport(self, method, path, data=None, **kwargs):
        if method == 'GET' and path.startswith('/formal-replays/'):
            raise MathsAIAPIError('provider lacks replay-operation endpoint', status_code=404)
        if method == 'POST' and path == '/formal-replay':
            posts.append(deepcopy(data))
            if lost_reply:
                raise MathsAIAPIError('legacy replay ran but its response was lost')
            return attestation(provider.request, provider.snapshot)
        return observe(self, method, path, data, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    try:
        if lost_reply:
            for _ in range(2):
                with pytest.raises(ReplayReconciliationRequired):
                    service.formal.run(operation, 'example', 'example/c-1', {'max_steps':100, 'wall_clock_ms':45000})
            assert service.view.node('example/c-1').fields['status'] == 'provisional'
        else:
            result = service.formal.run(operation, 'example', 'example/c-1', {'max_steps':100, 'wall_clock_ms':45000})
            assert result['claim_status'] == 'lean-verified'
        assert len(posts) == 1
        assert posts[0]['budget'] == {'max_steps':20, 'wall_clock_ms':5000}
    finally:
        service.close(); provider.db.close()


@pytest.mark.parametrize('legacy', [False, True])
def test_cancellation_during_initial_probe_releases_lease_without_dispatch(tmp_path, monkeypatch, legacy):
    service, provider, operation, _ = setup(tmp_path, monkeypatch)
    observe = provider.transport
    stopped = [False]
    def transport(self, method, path, data=None, **kwargs):
        if path.startswith('/formal-replays/'):
            assert method == 'GET', 'Cancellation must not dispatch a replay'
            stopped[0] = True
            if legacy:
                raise MathsAIAPIError('provider lacks replay-operation endpoint', status_code=404)
        assert path != '/formal-replay', 'Cancellation must not dispatch a legacy replay'
        return observe(self, method, path, data, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    try:
        outcome = service.formal.run(operation, 'example', 'example/c-1', {'max_steps':100, 'wall_clock_ms':45000},
            cancelled=lambda: stopped[0])
        assert outcome['lifecycle'] == 'cancelled'
        assert service.jobs.formal_state(operation)['phase'] == 'replay-not-started'
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 0
        assert not service.store.active_leases('example')
        assert service.view.node('example/c-1').fields['status'] == 'provisional'
    finally:
        service.close(); provider.db.close()


@pytest.mark.parametrize('boundary', ['released-lease', 'observation-deadline'])
def test_known_not_started_replay_never_restarts_after_original_boundary(tmp_path, monkeypatch, boundary):
    import asyncio
    service, provider, _, _ = setup(tmp_path, monkeypatch)
    receiver, _, admission, job = public_request(service, monkeypatch)
    observe = provider.transport
    refuse = [True]
    def transport(self, method, path, *args, **kwargs):
        if refuse[0] and method == 'PUT' and path.startswith('/formal-replays/'):
            raise MathsAIAPIError('preflight unavailable', status_code=503)
        return observe(self, method, path, *args, **kwargs)
    monkeypatch.setattr(MathsAIHTTPFormalATP, '_transport', transport)
    try:
        receiver._execute(admission.operation_ref.operation_id)
        assert asyncio.run(receiver.get_operation(admission.operation_ref)).lifecycle == 'running'
        state = service.jobs.formal_state(job['operation_id'])
        if boundary == 'released-lease':
            lease = state['replay_lease']
            service.store.release_lease('example', lease['lease_id'], fencing_token=lease['fencing_token'])
        else:
            state['replay_observation_deadline'] = time.time() - 1
            service.jobs.save_formal(job['operation_id'], state)
        refuse[0] = False
        receiver._execute(admission.operation_ref.operation_id)
        final = asyncio.run(receiver.get_operation(admission.operation_ref))
        assert final.lifecycle == 'failed'
        assert provider.db.execute('SELECT COUNT(*) FROM original').fetchone()[0] == 0
        assert not any(method == 'PUT' for method, _ in provider.calls)
        assert service.view.node('example/c-1').fields['status'] == 'provisional'
    finally:
        receiver.close(); service.close(); provider.db.close()
