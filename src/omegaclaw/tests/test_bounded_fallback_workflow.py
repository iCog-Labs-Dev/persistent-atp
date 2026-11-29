"""Real gate/replay fixture with controlled research and formalizer proposals."""
from copy import deepcopy
import json

import pytest
from omegaclaw.tests.test_bounded_refinement import bounded_case,run,provider
from maths_ai.formal.backends import AttemptOutcome
from omegaclaw.tests.test_research_runtime import candidate
from omegaclaw.tests.test_production_intake import CANDIDATE,REVIEW
from omegaclaw.refinement_evidence import assess_refinement
from omegaclaw.fallback_evidence import validate_v2_report
from omegaclaw.bounded_ledger import BoundedBlocked


def configure(case,monkeypatch,*,first='unresolved',second=True):
    service,proof,llm,backend,request=case
    policy=json.loads(request['arguments']['policy']);policy.update(version=2,max_candidate_ordinals=2);policy['candidate']['max_steps']=2
    request['arguments']['policy']=json.dumps(policy)
    research={'candidates':[candidate('False'),candidate('True')]}
    if not second:research['candidates'][1]={**candidate('Review imports'),'candidate_kind':'research-move','formalization_spec':None}
    draft=CANDIDATE|{'lean_name':'failed_bridge','lean_type':'False'}
    review=deepcopy(REVIEW)
    if first in {'ambiguous','mismatch','weaker','stronger'}:review['verdict']=first
    llm.responses=[CANDIDATE|{'lean_name':'initial_parent'},REVIEW,research,
        ('invalid json' if first=='formalization' else draft),review,
        CANDIDATE|{'lean_name':'bridge'},REVIEW,CANDIDATE|{'lean_name':'parent_retry'},REVIEW]
    if first=='formalization':llm.responses.pop(4)
    accepted=service.formal._accepted
    def checked(result):
        assert result.accepted,result.to_dict()
        return accepted(result)
    monkeypatch.setattr(service.formal,"_accepted",checked)
    original=backend.run
    async def search(task,**kwargs):
        if task.manifest['native_target']['declaration']=='failed_bridge':return AttemptOutcome('step-budget',steps_used=2)
        return await original(task,**kwargs)
    monkeypatch.setattr(backend,'run',search)
    return policy


@pytest.mark.parametrize('first',['unresolved','formalization','ambiguous','mismatch','weaker','stronger'])
def test_a_fails_then_b_replayed_and_used_with_one_research_generation(bounded_case,monkeypatch,first):
    policy=configure(bounded_case,monkeypatch,first=first)
    service,proof,llm,backend,request=bounded_case
    outcome=run(bounded_case)
    assert outcome['formal_verified'],outcome
    assert outcome['candidate_attempts']==2 and outcome['research_generations']==1
    assert len(outcome['candidate_chain'])==2
    assert outcome['phase_counts']['research_generations']==1
    assert max(outcome['phase_counts']['candidate_searches_started'].values())<=1
    audit=json.loads(service.artifacts.get(outcome['bounded_audit_artifact']))
    accounting=validate_v2_report(service,audit)
    assert accounting['use_audit']['invocations']==1
    assert assess_refinement(service,proof,audit['task_operation_id'],policy)['mathematical_outcome']=='verified-refinement'
    assert run(bounded_case)==outcome
    from omegaclaw.deployed_refinement import exported_service
    exported=service._export(proof,'default')
    _,offline=exported_service(service.artifacts.get(exported['export_artifact']))
    assert not hasattr(offline,'formal')
    assert validate_v2_report(offline,audit)==accounting
    if first == 'unresolved':
        for remaining in ([], audit['candidate_chain'][0]['decisions'][:1]):
            altered = deepcopy(audit)
            altered['candidate_chain'][0]['decisions'] = remaining
            with pytest.raises(ValueError, match='settled candidate phases'):
                validate_v2_report(offline, altered)
        erased = deepcopy(audit)
        erased['use_audit_account'] = dict(status='released', invocations=0, charged_ms=0, reserved_ms=0,
                                           invocation_cap=1, milliseconds_cap=30000, request_hash=None)
        erased['parent_result'].pop('lemma_use_audit_artifact')
        erased['steps'][-1]['outcome'].pop('lemma_use_audit_artifact')
        with pytest.raises(ValueError, match='committed attachment'):
            validate_v2_report(offline, erased)
    for mutate in [lambda x:x.update(research_generations=2),
            lambda x:x['candidate_chain'][0].update(ordinal=2),
            lambda x:x['candidate_chain'][0]['decisions'][0].update(decision='stop'),
            lambda x:x['steps'][0].update(search_used=0)]:
        altered=deepcopy(audit);mutate(altered)
        with pytest.raises(ValueError):validate_v2_report(service,altered)


@pytest.mark.parametrize('settled_phase', ['formalize', 'verify'])
def test_stop_after_settlement_keeps_the_last_phase_decision(bounded_case, monkeypatch, settled_phase):
    service, _, _, _, _ = bounded_case
    configure(bounded_case, monkeypatch)
    workflow = service.bounded
    original_execute = workflow._execute
    original_run = workflow.run
    stopped = False

    def stop_after(task, phase, *args, **kwargs):
        nonlocal stopped
        outcome = original_execute(task, phase, *args, **kwargs)
        if phase == settled_phase:
            stopped = True
        return outcome

    monkeypatch.setattr(workflow, '_execute', stop_after)
    monkeypatch.setattr(workflow, 'run', lambda *a, **kw: original_run(*a, **kw, cancelled=lambda: stopped))
    outcome = run(bounded_case)
    assert outcome['reason'] == 'TASK_CANCELLED' and outcome['candidate_attempts'] == 1
    audit = json.loads(service.artifacts.get(outcome['bounded_audit_artifact']))
    final = audit['candidate_chain'][0]['decisions'][-1]
    assert (final['phase'], final['decision'], final['outcome_class']) == (settled_phase, 'stop', 'TASK_CANCELLED')
    validate_v2_report(service, audit)


@pytest.mark.parametrize('status',['rejected','inconclusive'])
def test_bound_negative_replay_controls_fallback(bounded_case,monkeypatch,status):
    from maths_ai.formal.backends import VerifyOutcome
    configure(bounded_case,monkeypatch)
    service,proof,llm,backend,request=bounded_case
    if status=='inconclusive':
        policy=json.loads(request['arguments']['policy']);policy['total_replay_steps']=15
        request['arguments']['policy']=json.dumps(policy)
    # A deliberately invalid False witness must remain unverified; these
    # terminal native-replay verdicts determine whether B may be selected.
    search=backend.run;verify=backend.verify
    async def certified(task,**kwargs):
        if task.manifest['native_target']['declaration']!='failed_bridge':return await search(task,**kwargs)
        trace={'goal':task.statement['expression'],'tactic':'trivial','arguments':[],'subgoals':[]}
        certificate={'format':'maths-ai-accepted-certificate-v1','statement':task.statement,
            'native_target':task.manifest['native_target'],'steps':['trivial'],'proof_trace':trace}
        return AttemptOutcome('certified',True,1,trace,certificate)
    async def terminal(certificate,**kwargs):
        if certificate['native_target']['declaration']!='failed_bridge':return await verify(certificate,**kwargs)
        backend.replays+=1
        return VerifyOutcome(status,'controlled negative receipt',1,backend.environment_manifest())
    monkeypatch.setattr(backend,'run',certified);monkeypatch.setattr(backend,'verify',terminal)
    outcome=run(bounded_case)
    assert outcome['candidate_attempts']==(1 if status=='rejected' else 2),(outcome['reason'],outcome['candidate_chain'])
    assert outcome['formal_verified']==(status=='inconclusive')
    if status=='rejected':assert outcome['reason']=='CANDIDATE_REPLAY_REJECTED'
    report=json.loads(service.artifacts.get(outcome['bounded_audit_artifact']))
    validate_v2_report(service,report)


def test_both_unresolved_release_unused_audit_protection(bounded_case,monkeypatch):
    configure(bounded_case,monkeypatch)
    service,proof,llm,backend,request=bounded_case;search=backend.run
    async def unresolved(task,**kwargs):
        if task.manifest['native_target']['declaration']=='bridge':return AttemptOutcome('step-budget',steps_used=2)
        return await search(task,**kwargs)
    monkeypatch.setattr(backend,'run',unresolved)
    outcome=run(bounded_case)
    assert outcome['reason']=='CANDIDATE_ORDINAL_LIMIT_REACHED' and not outcome['formal_verified']
    assert outcome['use_audit_account']['invocations']==0
    assert outcome['use_audit_account']['reserved_ms']==0
    validate_v2_report(service,json.loads(service.artifacts.get(outcome['bounded_audit_artifact'])))


@pytest.mark.parametrize('boundary',['selection','reservation','decision','receipt'])
def test_restart_preserves_v2_coordinates_and_original_research(bounded_case,monkeypatch,boundary):
    from omegaclaw.bounded_ledger import BoundedLedger
    from omegaclaw.service import OperationService
    configure(bounded_case,monkeypatch)
    service,proof,llm,backend,request=bounded_case
    select=BoundedLedger.select;reserve=BoundedLedger.reserve;update=BoundedLedger.update;save=service.formal._save
    fired=[]
    def stop():
        if not fired:fired.append(True);raise SystemExit(boundary)
    def selected(ledger,task,data):
        result=select(ledger,task,data)
        if boundary=='selection':stop()
        return result
    def reserved(ledger,task,name,*args):
        result=reserve(ledger,task,name,*args)
        if boundary=='reservation' and name=='verify:1':stop()
        return result
    def decision(ledger,task,**patch):
        result=update(ledger,task,**patch)
        if boundary=='decision' and patch.get('phase')=='select' and patch.get('candidate_chain'):stop()
        return result
    def receipt(operation,state):
        result=save(operation,state)
        if boundary=='receipt' and state.get('receipt') and state['receipt']['status']=='verified':stop()
        return result
    with monkeypatch.context() as m:
        m.setattr(BoundedLedger,'select',selected);m.setattr(BoundedLedger,'reserve',reserved)
        m.setattr(BoundedLedger,'update',decision);m.setattr(service.formal,'_save',receipt)
        with pytest.raises(SystemExit):run(bounded_case)
    assert fired
    config,intake,root=service.formal.config,service.intake.config,service.root
    service.close();restored=OperationService(root,formal_config=config,intake_config=intake)
    try:
        outcome=run((restored,proof,llm,backend,request))
        assert outcome['formal_verified'] and outcome['research_generations']==1
        assert outcome['candidate_attempts']==2 and backend.replays==2
        report=json.loads(restored.artifacts.get(outcome['bounded_audit_artifact']))
        validate_v2_report(restored,report)
        assert run((restored,proof,llm,backend,request))==outcome
    finally:restored.close()


def test_duplicate_v2_resumes_share_one_selection_and_each_original_child(bounded_case,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from omegaclaw.bounded_ledger import BoundedLedger
    configure(bounded_case,monkeypatch);service,proof,llm,backend,request=bounded_case
    select=BoundedLedger.select
    def interrupted(ledger,task,data):
        select(ledger,task,data);raise SystemExit('selected before dispatch')
    with monkeypatch.context() as m:
        m.setattr(BoundedLedger,'select',interrupted)
        with pytest.raises(SystemExit):run(bounded_case)
    with service.lock:job,_=service.jobs.submit(request)
    args=request['arguments']
    from datetime import datetime
    def resume(_):
        return service.bounded.run(job['operation_id'],proof,json.loads(args['policy']),
            expected_revision=int(args['expected_revision']),theorem_hash=args['expected_theorem_hash'],
            deadline=datetime.fromisoformat(args['deadline']).timestamp())
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(resume,range(2)))
    assert results[0]==results[1] and results[0]['formal_verified']
    assert results[0]['research_generations']==1 and backend.replays==2


def test_ineligible_b_is_screened_without_consuming_an_ordinal(bounded_case,monkeypatch):
    configure(bounded_case,monkeypatch,second=False)
    service,proof,llm,backend,request=bounded_case
    outcome=run(bounded_case)
    assert outcome['reason']=='NO_ELIGIBLE_CANDIDATE' and outcome['candidate_attempts']==1
    assert outcome['use_audit_account']['invocations']==0
    validate_v2_report(service,json.loads(service.artifacts.get(outcome['bounded_audit_artifact'])))


def test_missing_original_replay_receipt_holds_b_and_its_reservation(bounded_case,monkeypatch):
    from maths_ai.formal.backends import VerifyOutcome
    from mathproof.maths_ai_http import MathsAIHTTPFormalATP,MathsAIAPIError
    configure(bounded_case,monkeypatch);service,proof,llm,backend,request=bounded_case
    search=backend.run;verify=backend.verify
    async def certified(task,**kwargs):
        if task.manifest['native_target']['declaration']!='failed_bridge':return await search(task,**kwargs)
        trace={'goal':task.statement['expression'],'tactic':'trivial','arguments':[],'subgoals':[]}
        cert={'format':'maths-ai-accepted-certificate-v1','statement':task.statement,
            'native_target':task.manifest['native_target'],'steps':['trivial'],'proof_trace':trace}
        return AttemptOutcome('certified',True,1,trace,cert)
    async def inconclusive(certificate,**kwargs):
        if certificate['native_target']['declaration']!='failed_bridge':return await verify(certificate,**kwargs)
        backend.replays+=1
        return VerifyOutcome('inconclusive','controlled original receipt',1,backend.environment_manifest())
    monkeypatch.setattr(backend,'run',certified);monkeypatch.setattr(backend,'verify',inconclusive)
    saved=service.formal._save
    def interrupted(operation,state):
        if state.get('receipt'):raise SystemExit('receipt delivery interrupted before receiver persistence')
        return saved(operation,state)
    with monkeypatch.context() as m:
        m.setattr(service.formal,'_save',interrupted)
        with pytest.raises(SystemExit):run(bounded_case)
    native_calls=backend.replays
    original=MathsAIHTTPFormalATP._call
    def missing(client,method,path,*args,**kwargs):
        if path.startswith('/formal-replay'):raise MathsAIAPIError('original receipt unavailable')
        return original(client,method,path,*args,**kwargs)
    with monkeypatch.context() as m:
        m.setattr(MathsAIHTTPFormalATP,'_call',missing)
        for _ in range(2):
            with pytest.raises(MathsAIAPIError):run(bounded_case)
    with service.lock:
        job,_=service.jobs.submit(request);state=service.bounded.ledger.state(job['operation_id'])
        assert len(state['candidate_chain'])==1
        assert service.bounded.ledger.step(job['operation_id'],'verify:1')['status']=='reserved'
        assert service.bounded.ledger.step(job['operation_id'],'formalize:2') is None
    assert backend.replays==native_calls==1
    from omegaclaw.bounded_snapshot import snapshot,validate_snapshot
    from omegaclaw.deployed_refinement import exported_service
    retained=snapshot(service,job['operation_id'],'FORMAL_REPLAY_RECONCILIATION_REQUIRED')
    exported=service._export(proof,'default')
    _,offline=exported_service(service.artifacts.get(exported['export_artifact']))
    reconstructed=validate_snapshot(offline,retained,expected_digest=retained['snapshot_digest'])
    assert reconstructed['next_action']=='reconcile-original-operation'
    assert reconstructed['accounts']['reserved']=={'search':2,'replay':5}
    assert reconstructed['phase_counts']['research_generations']==1
    corrupted=deepcopy(retained);corrupted['accounts']['reserved']['search']=0
    with pytest.raises(ValueError):validate_snapshot(offline,corrupted,expected_digest=retained['snapshot_digest'])


@pytest.mark.parametrize('boundary',['executor-receipt','receiver-attachment'])
def test_parent_audit_receipt_recovery_does_not_launch_lean_twice(bounded_case,monkeypatch,boundary):
    from omegaclaw.usage_audit import ParentUseAudit
    from omegaclaw import lemma_reuse
    configure(bounded_case,monkeypatch);service,proof,llm,backend,request=bounded_case
    compiler=lemma_reuse.audit_parent_usage;calls=[]
    def counted(*args,**kwargs):calls.append(1);return compiler(*args,**kwargs)
    monkeypatch.setattr(lemma_reuse,'audit_parent_usage',counted)
    persist=ParentUseAudit._persist;save=service.formal._save
    def executor_receipt(executor,task,receipt):
        persist(executor,task,receipt)
        if boundary=='executor-receipt':raise SystemExit('executor persisted before receiver attachment')
    def receiver_attachment(operation,state):
        save(operation,state)
        if boundary=='receiver-attachment' and state.get('lemma_use_audit_artifact'):
            raise SystemExit('receiver saved before promotion and settlement')
    with monkeypatch.context() as m:
        m.setattr(ParentUseAudit,'_persist',executor_receipt);m.setattr(service.formal,'_save',receiver_attachment)
        with pytest.raises(SystemExit):run(bounded_case)
    assert len(calls)==1
    outcome=run(bounded_case)
    assert outcome['formal_verified'] and outcome['use_audit_account']['invocations']==1
    assert len(calls)==1
    report=json.loads(service.artifacts.get(outcome['bounded_audit_artifact']))
    validate_v2_report(service,report)
    assert run(bounded_case)==outcome and len(calls)==1


def test_offline_qualification_rejects_released_account_for_executed_audit(bounded_case, monkeypatch):
    from omegaclaw.deployed_refinement import assess_refinement_export
    from omegaclaw.tests.test_deployed_refinement import coordinator_report
    from omegaclaw.usage_audit import ParentUseAudit

    service, proof, _, _, _ = bounded_case
    policy = configure(bounded_case, monkeypatch)
    original_account = ParentUseAudit.account

    def misreport(executor, task):
        account = original_account(executor, task)
        assert account['receipt']['verdict'] == 'used'
        return {**account, 'status': 'released', 'invocations': 0, 'charged_ms': 0}

    monkeypatch.setattr(ParentUseAudit, 'account', misreport)
    outcome = run(bounded_case)
    assert outcome['formal_verified']
    raw = service.artifacts.get(service._export(proof, 'default')['export_artifact'])
    final, operations = coordinator_report({**outcome, 'execution_settled': True})
    target = service.view.node(proof + '/c-1').fields['claim_text']
    with pytest.raises(ValueError, match='released parent audit account'):
        assess_refinement_export(raw, final, policy, literal_target=target, operations=operations)


def test_parent_audit_timeout_reports_inconclusive_use_and_settles_once(bounded_case, monkeypatch):
    import subprocess
    from omegaclaw import lemma_reuse

    service, proof, _, _, _ = bounded_case
    configure(bounded_case, monkeypatch)
    calls = []

    def timed_out(*args, timeout, **kwargs):
        calls.append(timeout)
        raise subprocess.TimeoutExpired('lean', timeout)

    monkeypatch.setattr(lemma_reuse, 'audit_parent_usage', timed_out)
    outcome = run(bounded_case)
    assert outcome['reason'] == outcome['parent_result']['reason'] == 'PARENT_USE_AUDIT_TIMEOUT'
    assert not outcome['formal_verified']
    assert run(bounded_case) == outcome and len(calls) == 1
    account = outcome['use_audit_account']
    assert account['status'] == 'completed' and account['invocations'] == 1
    assert account['charged_ms'] == account['receipt']['charged_ms']
    assert account['receipt']['verdict'] == 'timeout'
    attached = json.loads(service.artifacts.get(outcome['lemma_use_audit_artifact']))
    assert attached['execution_receipt'] == account['receipt']
    audit = json.loads(service.artifacts.get(outcome['bounded_audit_artifact']))
    assert validate_v2_report(service, audit)['use_audit'] == account
    audit['reason'] = 'VERIFIED_LEMMA_NOT_USED'
    with pytest.raises(ValueError, match='timeout receipt'):
        validate_v2_report(service, audit)
