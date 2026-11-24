"""Acceptance evidence must fail closed without native services or model calls."""
from copy import deepcopy
import io
import json
import tarfile
from types import SimpleNamespace

import pytest

from commit_gate.canon import canonical_json, content_hash
from omegaclaw.bounded_ledger import BoundedLedger
from omegaclaw.jobs import JobLedger
from omegaclaw.refinement_evidence import assess_refinement, budget_evidence, verified_claim
from omegaclaw.probe_inputs import DEFAULT_POLICY as POLICY
from omegaclaw.refinement_probe import preflight, restart_binding, source_archive, task_request
from omegaclaw.tests.test_lemma_reuse import verified_graph

SPEC={'theorem':'For every proposition P, P implies P.','definitions':{},'assumptions':[],
    'quantifier_domains':{'P':'Prop'},'allowed_background':['Lean logic.'],
    'targets':['For every proposition P, P implies P.'],'verification_policy':{'independent_lean_replay':True}}


@pytest.fixture
def aligned_graph(verified_graph):
    service=verified_graph
    cert=service.view.node('p1/cert-1').fields
    # The stored input may preserve whitespace while alignment hashes its
    # canonical parsed form.
    spec=service.artifacts.put(b'{ "theorem" : "True" }')
    statement=content_hash('True')
    report=service.artifacts.put(canonical_json({'source_hash':cert['source_artifact_hash'],
        'environment_hash':cert['environment_hash'],'spec_hash':content_hash({'theorem':'True'}),
        'review':{'verdict':'aligned','lifecycle':'reviewed','criteria':{'relation':'exact',
            'selected_definitions_match':True,'implication_to_target_explicit':True}}}))
    for node,field,value in [('p1/c-2','theorem_spec_artifact',spec),
            ('p1/c-2','literal_target_hash',statement),('p1/al-2','statement_hash',statement),
            ('p1/al-2','report_artifact',report)]:service.view.set_field(node,field,value)
    return service


def test_live_request_has_explicit_limits_and_no_prepared_proof():
    task=task_request(SPEC,'reference')
    assert task['spec']==SPEC
    assert task['refinement_budget']==POLICY
    assert task['refinement_policy']=='bounded-v1'
    assert task['max_cycles']==2 and task['max_research']==1
    assert 'declaration' not in task and 'review' not in task and 'candidate' not in task
    task['refinement_budget']['initial']['max_steps']=1
    assert task_request(SPEC,'reference')['refinement_budget']['initial']['max_steps']==48


@pytest.mark.parametrize('timeout',[True,0,3601,600.5])
def test_invalid_task_deadlines_fail_before_runtime_start(timeout):
    with pytest.raises(ValueError,match='deadline'):task_request(SPEC,'reference',timeout)


@pytest.fixture
def workflow():
    return {'tasks':{'task':{'request':task_request(SPEC,'reference'),'created_at':100,'deadline':700,
        'proof_id':'p1','phase':'bounded'}},'intents':{'original':{'id':'original','kind':'bounded-refine',
        'request':{'request_id':'immutable'},'fingerprint':'digest','ref':{'operation_id':'op1'}}}}


def test_restart_allows_observation_progress_without_replacing_original_work(workflow):
    after=deepcopy(workflow);after['tasks']['task']['phase']='reporting'
    after['intents']['original']['observation_version']=4
    after['intents']['next']={'kind':'proof-status','ref':None}
    assert restart_binding(workflow,after)['request_and_deadline_preserved']


@pytest.mark.parametrize('field',['deadline','proof_id','request'])
def test_restart_cannot_extend_deadline_or_change_target_identity(workflow,field):
    after=deepcopy(workflow);after['tasks']['task'][field]='changed'
    with pytest.raises(ValueError,match='identity'):restart_binding(workflow,after)


def test_restart_cannot_replace_admitted_operation(workflow):
    after=deepcopy(workflow);after['intents']['original']['ref']['operation_id']='replacement'
    with pytest.raises(ValueError,match='operation'):restart_binding(workflow,after)


def step(name,*,search=0,replay=0,status='settled'):
    phase={'initial':'initial','verify':'candidate','refine':'parent'}.get(name)
    return {'step':name,'child':'child-'+name,'search_cap':POLICY[phase]['max_steps'] if phase else 0,
        'replay_cap':POLICY['replay']['max_steps'] if phase else 0,'status':status,
        'search_used':search,'replay_used':replay}


def test_unknown_work_keeps_its_full_reservation():
    evidence=budget_evidence(POLICY,[step('initial',search=48),step('verify',status='reserved')])
    assert evidence['usage']=={'search':96,'replay':64}
    assert not evidence['all_children_settled']


@pytest.mark.parametrize('rows',[
    [step('initial'),step('initial')],
    [step('initial',search=49)],
    [step('initial',search=True)],
    [step('initial',replay=64),step('verify',replay=64),step('refine',status='reserved')],
    [step('initial')|{'search_cap':99}],
])
def test_duplicate_children_or_inconsistent_allowances_cannot_pass(rows):
    with pytest.raises(ValueError):budget_evidence(POLICY,rows)


def test_verified_claim_requires_its_own_exact_alignment_and_replay(aligned_graph):
    evidence=verified_claim(aligned_graph,'p1','p1/c-2')
    assert evidence['replay_id']=='p1/replay-1'
    assert evidence['alignments']==['p1/al-2']
    aligned_graph.view.add_node('p1/orphan','Claim',{'status':'lean-verified'})
    with pytest.raises(ValueError,match='replay'):verified_claim(aligned_graph,'p1','p1/orphan')


@pytest.mark.parametrize('node,field,value',[
    ('p1/al-2','statement_hash','wrong-target'),
    ('p1/al-2','report_artifact',None),
    ('p1/c-2','theorem_spec_artifact','wrong-spec'),
    ('p1/replay-1','actor','producer'),
    ('p1/replay-1','input_artifact_hash','wrong-input'),
    ('p1/env-1','environment_hash','wrong-environment'),
])
def test_verified_status_cannot_mask_broken_evidence(aligned_graph,node,field,value):
    if field=='theorem_spec_artifact':value=aligned_graph.artifacts.put(b'{}')
    if field=='report_artifact':
        report=json.loads(aligned_graph.artifacts.get(aligned_graph.view.node(node).fields[field]))
        report['review']['criteria']['relation']='implies'
        value=aligned_graph.artifacts.put(canonical_json(report))
    aligned_graph.view.set_field(node,field,value)
    with pytest.raises(ValueError):verified_claim(aligned_graph,'p1','p1/c-2')


@pytest.fixture
def completed_run(aligned_graph,tmp_path):
    service=aligned_graph;service.workspace='reference';service.jobs=JobLedger(tmp_path/'jobs.sqlite3')
    service._status=lambda proof:{'formal_verified':False}
    ledger=BoundedLedger(service.jobs)
    job,_=service.jobs.submit({'request_id':'root','workspace':'reference','operation':'bounded-refine',
        'arguments':{'proof':'p1'}})
    task=job['operation_id']
    ledger.start(task,{'proof_id':'p1','phase':'initial','request':{'policy':POLICY}})
    for name,kind in [('initial','proof-cycle'),('report','proof-audit')]:
        request={'schema_version':1,'workspace':'reference','operation':kind,
            'request_id':content_hash(['bounded-step',task,name])[7:],'arguments':{'proof':'p1'}}
        child,_=service.jobs.submit(request);limits=step(name)
        ledger.reserve(task,name,child['operation_id'],request,limits['search_cap'],limits['replay_cap'])
        ledger.settle(task,name,{},0,0)
    rows=[dict(row) for row in service.jobs.conn.execute('SELECT * FROM bounded_steps ORDER BY rowid')]
    keys=('step','child','body_hash','search_cap','replay_cap','search_used','replay_used','status')
    audit={'format':'persistent-atp-bounded-refinement-v1','task_operation_id':task,'proof_id':'p1',
        'policy':POLICY,'reason':'unverified','usage':{'search':0,'replay':0},'selection':None,
        'steps':[{key:row[key] for key in keys} for row in rows if row['step']!='report']}
    ref=service.artifacts.put(canonical_json(audit))
    service.view.add_node('p1/c-1','Claim',{'status':'provisional'})
    service.view.add_edge('HAS_ARTIFACT','p1/c-1',ref,'p1/audit-edge')
    ledger.finish(task,{'reason':'unverified','bounded_audit_artifact':ref,'bounded_usage':audit['usage'],
        'cycles_used':1,'research_used':0})
    try:yield service,task
    finally:service.jobs.conn.close()


def test_unverified_completion_can_pass_operational_checks_without_inventing_success(completed_run):
    service,task=completed_run
    evidence=assess_refinement(service,'p1',task,POLICY,live_generation=True)
    assert evidence['mathematical_outcome']=='completed-unverified'
    assert evidence['execution_settled'] is True
    assert not evidence['live_refinement_verified'] and not evidence['formal_verified']
    assert set(evidence['verified_claims'])=={'p1/c-2'}


@pytest.mark.parametrize('corruption',['claim-without-replay','child-body','published-audit'])
def test_completed_report_does_not_hide_corrupted_child_or_claim(completed_run,corruption):
    service,task=completed_run
    if corruption=='claim-without-replay':
        service.view.add_node('p1/orphan','Claim',{'status':'lean-verified'})
    elif corruption=='child-body':
        service.jobs.conn.execute("UPDATE bounded_steps SET body_hash='changed' WHERE step='initial'")
    else:
        ledger=BoundedLedger(service.jobs);state=ledger.state(task)
        ref=service.artifacts.put(b'{}');state['outcome']['bounded_audit_artifact']=ref
        ledger.update(task,outcome=state['outcome'])
    with pytest.raises(ValueError):assess_refinement(service,'p1',task,POLICY)


def test_direct_proof_is_reported_without_claiming_live_refinement(completed_run):
    service,task=completed_run
    for field,value in service.view.node('p1/c-2').fields.items():
        service.view.set_field('p1/c-1',field,value)
    service.view.add_edge('PROVED_BY','p1/c-1','p1/cert-1','p1/parent-cert')
    service.view.add_edge('ALIGNS_CLAIM','p1/al-2','p1/c-1','p1/parent-alignment')
    service._status=lambda proof:{'formal_verified':True}
    evidence=assess_refinement(service,'p1',task,POLICY,live_generation=True)
    assert evidence['mathematical_outcome']=='direct-proof'
    assert evidence['formal_verified'] and not evidence['live_refinement_verified']


def test_live_preflight_requires_real_profile_bound_mathlib_and_http_models():
    from alignment.llm_client import HTTPLLMClient, MockLLMClient
    from persistent_atp_client import CapabilitySet
    client=HTTPLLMClient(endpoint_url='https://example.invalid/v1/chat/completions',api_key='unused')
    config=SimpleNamespace(imports=('Init','Mathlib'),lemma_reuse='simp-prefix',provider='DeepSeek',llm=lambda:client)
    formal=SimpleNamespace(config=SimpleNamespace(mode='real'),client=lambda:None,
        deployment=lambda client:('frozen','frozen-best-first',{'environment_id':'mathlib'}),
        reuse_profile=lambda **kwargs:{'environment_id':'mathlib','imports':['Init','Mathlib']})
    class Receiver:
        async def capabilities(self,version):
            return CapabilitySet(version,frozenset({'bounded-refine','lemma-bridge'}),
                backend_mode='real',independent_replay=True)
    host=SimpleNamespace(service=SimpleNamespace(formal=formal,intake=SimpleNamespace(config=config)),receiver=Receiver())
    assert preflight(host)['worker_endpoint_host']=='example.invalid'
    formal.reuse_profile=lambda **kwargs:None
    with pytest.raises(ValueError,match='profile'):preflight(host)
    formal.reuse_profile=lambda **kwargs:{'imports':['Init','Mathlib']}
    config.llm=lambda:MockLLMClient()
    with pytest.raises(ValueError,match='controlled'):preflight(host)
    config.llm=lambda:client;config.lemma_reuse='disabled'
    with pytest.raises(ValueError,match='enabled'):preflight(host)


def test_source_archive_excludes_untracked_files_and_rejects_links(tmp_path,monkeypatch):
    from omegaclaw import refinement_probe as module
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w') as archive:
        file=tarfile.TarInfo('tracked.py');file.size=4;file.mode=0o755
        archive.addfile(file,io.BytesIO(b'pass'))
    monkeypatch.setattr(module.subprocess,'run',lambda *a,**k:SimpleNamespace(returncode=0))
    monkeypatch.setattr(module.subprocess,'check_output',lambda command,**k:
        'a'*40 if command[1]=='rev-parse' else stream.getvalue())
    (tmp_path/'.env').write_text('private untracked content')
    result=source_archive(tmp_path,tmp_path)
    assert set(result['files'])=={'tracked.py'}
    assert (tmp_path/'source/tracked.py').read_bytes()==b'pass'
    assert not (tmp_path/'source/.env').exists()
    stream=io.BytesIO()
    with tarfile.open(fileobj=stream,mode='w') as archive:
        link=tarfile.TarInfo('escape');link.type=tarfile.SYMTYPE;link.linkname='/outside'
        archive.addfile(link)
    other=tmp_path/'other';other.mkdir()
    with pytest.raises(ValueError,match='unsupported'):source_archive(tmp_path,other)
