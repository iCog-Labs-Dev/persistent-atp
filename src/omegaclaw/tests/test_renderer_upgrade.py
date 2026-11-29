import json
from concurrent.futures import ThreadPoolExecutor

import pytest
from commit_gate.canon import canonical_json
from commit_gate.ops import UpsertNode, AddEdge
from commit_gate.store import LeaseCandidate
from context_compiler.obstruction_runtime import ObstructionLeaseCompiler, ObstructionRuntimeConfig
from omegaclaw.research_receipts import ResearchResponseRejected, STALE_CODE, response_receipt, verified_local_settlement
from omegaclaw.tests.test_research_recovery import research, commit, interrupt_before_commit


def publish_b(case):
    s=case.service
    lease=s.store.claim_next('p1',[LeaseCandidate('p1/obs-1',{})],actor='publisher',worker_class='coordinator',base_revision=s.store.head('p1')[0],ttl_seconds=120)
    try:
        d=ObstructionLeaseCompiler(s.view,s.store,s.artifacts,ObstructionRuntimeConfig(max_tokens=8192,native_search_observations=True)).compile(lease)
    finally:s.store.release_lease('p1',lease.lease_id,fencing_token=lease.fencing_token)
    refs=[s.artifacts.put(x) for x in (d.packet.content.encode(),canonical_json(d.manifest),canonical_json(d.worker_input))]
    commit(s,[UpsertNode('Artifact',refs[0],{'artifact_hash':refs[0],'report_artifact':refs[1],'result_artifact':refs[2],'media_type':'text/plain; charset=utf-8'}),AddEdge('HAS_ARTIFACT','p1/obs-1',refs[0],'p1/e-upgraded')])
    return refs


def resume(case):
    with pytest.raises(ResearchResponseRejected) as error:case.run()
    return error.value.outcome


@pytest.mark.parametrize('interruption',['proposal','unstarted','unknown','committed'])
def test_upgrade_does_not_rebase_or_redispatch(research,monkeypatch,interruption):
    if interruption=='proposal':interrupt_before_commit(research,monkeypatch)
    elif interruption=='unstarted':research.workflow.run('p1','p1/obs-1',research.operation_id,cancelled=lambda:True)
    elif interruption=='unknown':
        def lost(*args):raise RuntimeError('lost response')
        with monkeypatch.context() as m:
            m.setattr(research.llm,'generate',lost)
            with pytest.raises(ValueError):research.run()
    else:
        save=research.service.jobs.save_research
        def interrupted(operation,state):
            if state.get('phase')=='committed':raise SystemExit('settlement interrupted after journal append')
            return save(operation,state)
        with monkeypatch.context() as m:
            m.setattr(research.service.jobs,'save_research',interrupted)
            with pytest.raises(SystemExit):research.run()
        original=research.workflow._outcome('p1','p1/obs-1',research.state()['hypothesis_ids'],research.state())
    state=research.state(); old=json.loads(json.dumps(state)); calls=len(research.llm.history)
    refs=publish_b(research);head=research.service.store.head('p1')
    assert refs[0]!=old['identity']['packet_artifact']
    if interruption=='committed':assert research.run()==original
    else:
        with ThreadPoolExecutor(max_workers=2) as pool:outcomes=list(pool.map(lambda _:resume(research),range(2)))
        assert outcomes[0]==outcomes[1]
        outcome=outcomes[0]
        assert outcome['error_code']==STALE_CODE
        assert outcome['execution_settled']==(interruption!='unknown')
        assert bool(verified_local_settlement(research.service,research.operation_id,outcome))==(interruption!='unknown')
        if interruption=='unknown':
            state=research.state();state['response_receipt']=response_receipt(research.service,research.operation_id,state,json.dumps({'candidates':[]}))
            research.service.jobs.save_research(research.operation_id,state)
            assert resume(research)['execution_settled'] is True
    assert research.service.store.head('p1')==head
    assert research.state()['identity']==old['identity']
    assert len(research.llm.history)==calls
    assert not research.service.store.active_leases('p1')
    assert research.workflow._context('p1','p1/obs-1')['packet_artifact']==refs[0]


def test_withdrawn_current_claim_does_not_prevent_original_cost_settlement(research,monkeypatch):
    from commit_gate.ops import SetField
    interrupt_before_commit(research,monkeypatch)
    original=research.state()['identity']
    publish_b(research)
    commit(research.service,[SetField('Claim','p1/c-1','status','retracted',prior='provisional')],selected='p1/c-1')
    head=research.service.store.head('p1')
    outcome=resume(research)
    assert outcome['error_code']==STALE_CODE and outcome['execution_settled'] is True
    assert research.state()['identity']==original and len(research.llm.history)==1
    assert research.service.store.head('p1')==head


@pytest.mark.parametrize('artifact', ['packet_artifact', 'manifest_artifact', 'payload_artifact'])
@pytest.mark.parametrize('fault', ['missing', 'corrupt'])
def test_committed_recovery_requires_original_artifact(research, monkeypatch, artifact, fault):
    from omegaclaw.contracts import ContractError

    service = research.service
    save = service.jobs.save_research

    def interrupt(operation, state):
        if state.get('phase') == 'committed':
            raise SystemExit('interrupted after journal append')
        return save(operation, state)

    with monkeypatch.context() as patch:
        patch.setattr(service.jobs, 'save_research', interrupt)
        with pytest.raises(SystemExit):
            research.run()
    original = research.state()
    publish_b(research)
    head = service.store.head('p1')
    read = service.artifacts.get

    def unavailable(ref):
        if ref == original['identity'][artifact]:
            if fault == 'missing':
                raise KeyError(ref)
            return b'corrupt original'
        return read(ref)

    with monkeypatch.context() as patch:
        patch.setattr(service.artifacts, 'get', unavailable)
        with pytest.raises(ContractError, match='compiled obstruction packet'):
            research.run()
    assert research.state() == original
    assert all(service.view.node(node_id) for node_id in original['hypothesis_ids'])
    research.run()
    assert research.state()['phase'] == 'committed'
    assert service.store.head('p1') == head
    assert len(research.llm.history) == 1
