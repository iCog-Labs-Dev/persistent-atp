"""Generic input, scenario acceptance and SDK routing; no live model calls."""
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import queue
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from commit_gate.canon import canonical_json
from omegaclaw import refinement_probe as probe
from omegaclaw.probe_inputs import (
    DEFAULT_POLICY, REPLY_PREFIX, exit_code, expectation_result, final_reply, normalise_policy,
    read_json, scenario, snapshot_spec, task_request,
)

FIXTURES=Path(__file__).resolve().parents[3]/'fixtures/proof_probe'
CASES=read_json(FIXTURES/'cases.json')[1]['cases']


@pytest.fixture
def spec():
    return read_json(FIXTURES/'implication.json')[1]


@pytest.mark.parametrize('case',CASES,ids=lambda c:c['id'])
def test_each_benchmark_spec_is_preserved_without_case_metadata(case):
    value=read_json(FIXTURES/case['spec'])[1]
    task=task_request(value,'reference')
    assert task['spec']==value
    assert task['reply_prefix']==REPLY_PREFIX
    assert set(task)=={'spec','workspace','max_cycles','max_research','timeout_seconds',
        'reply_prefix','refinement_policy','refinement_budget'}
    assert scenario(case['expect'])['expectation']==case['expect']
    task['spec']['allowed_background'].append('mutated local copy')
    assert task['spec']!=value


def test_spec_cannot_supply_execution_or_verification_authority(spec):
    for key in ('budget','restart','expected_outcome','declaration','proof','profile'):
        with pytest.raises(ValueError,match='spec requires'):
            task_request(spec|{key:'injected'},'reference')


@pytest.mark.parametrize('raw',[b'{"theorem":"one","theorem":"two"}',b'{"value":NaN}',b' '*65537,b'\xff'])
def test_malformed_json_is_refused_before_any_runtime(tmp_path,raw):
    path=tmp_path/'bad.json';path.write_bytes(raw)
    with pytest.raises(ValueError):read_json(path)


def test_operator_policy_is_validated_and_does_not_mutate_defaults(spec):
    policy=deepcopy(DEFAULT_POLICY)
    policy.update(max_parent_attempts=1,max_research=0)
    policy['initial']['max_steps']=3
    task=task_request(spec,'reference',policy=policy)
    assert task['max_cycles']==1 and task['max_research']==0
    assert task['refinement_budget']['initial']['max_steps']==3
    task['refinement_budget']['candidate']['max_steps']=2
    assert policy['candidate']['max_steps']==DEFAULT_POLICY['candidate']['max_steps']==48
    policy['initial']['max_steps']=True
    with pytest.raises(ValueError):normalise_policy(policy)


def test_captured_spec_does_not_follow_changes_to_original_file(tmp_path,spec):
    raw=json.dumps(spec,indent=2).encode()
    original=tmp_path/'original.json';original.write_bytes(raw)
    (tmp_path/'theorem-spec-input.json').write_bytes(raw)
    (tmp_path/'theorem-spec.json').write_bytes(canonical_json(spec))
    config={'spec_input':{'path':str(original),'sha256':probe.digest(raw),
        'canonical_sha256':probe.digest(canonical_json(spec))}}
    original.write_text('{}')
    assert snapshot_spec(tmp_path,config)==spec
    (tmp_path/'theorem-spec-input.json').write_bytes(canonical_json(spec))
    with pytest.raises(ValueError,match='changed'):snapshot_spec(tmp_path,config)


@pytest.mark.parametrize('expected,outcome,verified,passed',[
    ('operational','completed-unverified',False,True),
    ('verified','completed-unverified',False,False),
    ('verified','direct-proof',True,True),
    ('verified','verified-refinement',True,True),
    ('verified-refinement','direct-proof',True,False),
    ('verified-refinement','verified-refinement',True,True),
    ('unverified','completed-unverified',False,True),
    ('unverified','direct-proof',True,False),
])
def test_case_expectations_separate_operational_and_mathematical_success(expected,outcome,verified,passed):
    evidence={'mathematical_outcome':outcome,'formal_verified':verified,'execution_settled':True,
        'live_refinement_verified':outcome=='verified-refinement'}
    result=expectation_result(evidence,scenario(expected))
    report={**evidence,'operational_passed':True,'expectation':result}
    assert result['passed'] is passed
    assert exit_code(report)==(0 if passed else 1)
    if expected!='operational':
        evidence['execution_settled']=None
        assert not expectation_result(evidence,scenario(expected))['passed']


def test_refusal_expectation_requires_matching_reason_and_settlement():
    evidence={'mathematical_outcome':'completed-unverified','formal_verified':False,
        'execution_settled':True,'reason':'RESEARCH_RESPONSE_REJECTED'}
    options=scenario('unverified',reason='RESEARCH_RESPONSE_REJECTED')
    assert expectation_result(evidence,options)['passed']
    evidence['reason']='PROVIDER_UNAVAILABLE'
    assert not expectation_result(evidence,options)['passed']
    evidence['execution_settled']=None
    report={**evidence,'operational_passed':True,'expectation':expectation_result(evidence,options)}
    assert exit_code(report)==2
    report['cleanup_errors']=['failed cleanup']
    assert exit_code(report)==1


def test_final_reply_correlation_requires_coordinator_delimiter():
    text=REPLY_PREFIX+' — Target remains unverified.\n'+json.dumps({'formal_verified':False})
    assert final_reply(text)=={'formal_verified':False}
    assert final_reply(text.replace(REPLY_PREFIX,REPLY_PREFIX+'_OTHER')) is None
    assert final_reply('Unrelated message') is None
    with pytest.raises(ValueError):final_reply(REPLY_PREFIX+' — no JSON')
    with pytest.raises(ValueError):final_reply(REPLY_PREFIX+' — result\n[]')


@pytest.fixture
def completed(spec):
    task=task_request(spec,'reference')
    managed={'request':deepcopy(task),'phase':'done'}
    status={'proof_id':'p1','literal_target':spec['theorem'],'revision':4,'event_hash':'journal-hash'}
    snapshot={'status':status,'spec':deepcopy(spec),'spec_artifact':'spec-ref','export_artifact':'export-ref'}
    public={'operation_id':'bounded','body':{'contract_version':'2.4','action':{'kind':'bounded-refine'}},
        'result':{'execution_settled':True}}
    operations=[{'operation_id':'create','body':{'action':{'kind':'proof-create'}}},public,
        *[{'operation_id':name,'body':{'action':{'kind':'proof-'+name}},'lifecycle':'succeeded'}
          for name in ('audit','export')]]
    evidence={'formal_verified':True,'execution_settled':True,'mathematical_outcome':'direct-proof'}
    final={**status,'formal_verified':True,'literal_target_incomplete':False,
        'execution_settled':True,'execution_may_continue':False,'evidence_matches_status':True,
        'operations':{name:{'operation_id':name} for name in ('audit','export')},
        **{name:{'audit_status':'ok','revision':4,'event_hash':'journal-hash'} for name in ('audit','export')}}
    final['export']['export_artifact']='export-ref'
    return [spec,task,managed,operations,public,snapshot,evidence,final,scenario('verified'),False]


def test_direct_proof_does_not_require_refinement_or_restart(completed):
    assert all(probe.completion_checks(*completed).values())
    completed[-2]=scenario('verified',restart='inflight')
    assert not probe.completion_checks(*completed)['restart_scenario_met']
    completed[-1]=True
    assert all(probe.completion_checks(*completed).values())


@pytest.mark.parametrize('corruption',['theorem','assumptions','cached-request','final-target','audit','export'])
def test_success_cannot_hide_changed_input_or_incomplete_final_evidence(completed,corruption):
    if corruption in {'theorem','assumptions'}:completed[5]['spec'][corruption]='changed'
    elif corruption=='cached-request':completed[2]['request']['timeout_seconds']=3600
    elif corruption=='final-target':completed[7]['literal_target']='A different theorem'
    elif corruption=='audit':completed[7]['audit']['revision']=3
    else:completed[7]['export']['export_artifact']='wrong-export'
    assert not all(probe.completion_checks(*completed).values())


def test_truncated_target_requires_original_artifact_binding(completed):
    final=completed[7]
    final.update(literal_target='For every',literal_target_incomplete=True,target_artifact={'hash':'spec-ref'})
    assert all(probe.completion_checks(*completed).values())
    final['target_artifact']['hash']='wrong-spec'
    assert not probe.completion_checks(*completed)['literal_target_preserved']
    final['target_artifact']['hash']='spec-ref';del final['literal_target_incomplete']
    assert not probe.completion_checks(*completed)['literal_target_preserved']


def cli_args(tmp_path):
    return ['run','--receiver-config',str(tmp_path/'receiver.json'),'--profile',str(tmp_path/'profile.json'),
        '--omega-source',str(tmp_path/'Omega'),'--output',str(tmp_path/'runs')]


def test_cli_has_no_implicit_theorem_and_does_not_start_runtime(tmp_path,monkeypatch):
    monkeypatch.setattr(probe,'source_archive',lambda *a:pytest.fail('input must be checked before archiving'))
    with pytest.raises(SystemExit) as missing:probe.main(cli_args(tmp_path))
    assert missing.value.code==2
    invalid=tmp_path/'invalid.json';invalid.write_text('{}')
    with pytest.raises(SystemExit) as malformed:probe.main(cli_args(tmp_path)+['--spec',str(invalid)])
    assert malformed.value.code==2
    assert not (tmp_path/'runs').exists()


def test_cli_snapshots_input_and_keeps_case_options_out_of_theorem(tmp_path,monkeypatch,spec):
    original=tmp_path/'input.json';raw=json.dumps(spec,indent=4).encode();original.write_bytes(raw)
    monkeypatch.setattr(probe,'source_archive',lambda *a:{'commit':'a'*40,'files':{}})
    calls=[]
    monkeypatch.setattr(probe.subprocess,'call',lambda command,**kwargs:calls.append((command,kwargs)) or 0)
    assert probe.main(cli_args(tmp_path)+['--spec',str(original),'--expect','verified','--restart','none'])==0
    output=next((tmp_path/'runs').iterdir());config=json.loads((output/'probe-config.json').read_text())
    assert snapshot_spec(output,config)==spec
    assert (output/'theorem-spec-input.json').read_bytes()==raw
    assert config['scenario']==scenario('verified')
    assert len(calls)==1 and calls[0][0][-2:]==['execute',str(output)]
    assert 'expected' not in json.dumps(json.loads((output/'theorem-spec.json').read_text()))


@pytest.mark.parametrize('case,verified,expected,restart,code',[
    ('truth.json',True,'verified','none',0),
    ('natural_add_zero.json',False,'verified','none',1),
    ('false_control.json',False,'unverified','none',0),
    ('implication.json',True,'verified-refinement','none',1),
    ('truth.json',True,'verified','inflight',1),
])
def test_probe_driver_uses_input_and_enforces_selected_scenario(
        tmp_path,monkeypatch,completed,case,verified,expected,restart,code):
    """Scripted infrastructure/evidence only; no mathematical acceptance claim."""
    spec=read_json(FIXTURES/case)[1];task=task_request(spec,'reference')
    _,_,managed,operations,public,snapshot,evidence,final,_,_=completed
    managed['request']=task;snapshot.update(spec=spec)
    snapshot['status'].update(literal_target=spec['theorem'],formal_verified=verified)
    snapshot['nodes']=[{'id':'p1/c-1','label':'Claim','fields':{'status':'lean-verified' if verified else 'provisional'}}]
    snapshot['artifact_pointers']=[]
    final.update(literal_target=spec['theorem'],formal_verified=verified)
    evidence.update(formal_verified=verified,mathematical_outcome='direct-proof' if verified else 'completed-unverified',
        reason='TARGET_VERIFIED' if verified else 'CANDIDATE_NOT_VERIFIED',live_refinement_verified=False)
    for row in operations:
        row.update(request_id='request-'+row['operation_id'],lifecycle='succeeded',observation_version=2)
    public['body']['action']['proof_id']='p1'
    output=tmp_path/'run';output.mkdir();source=output/'source'
    raw=canonical_json(spec)
    (output/'theorem-spec-input.json').write_bytes(raw);(output/'theorem-spec.json').write_bytes(raw)
    config={'profile':str(tmp_path/'profile.json'),'receiver_config':str(tmp_path/'receiver.json'),
        'provider':'DeepSeek','omega_source':str(tmp_path/'Omega'),'timeout':600,'policy':normalise_policy(),
        'scenario':scenario(expected,restart),'spec_input':{'path':'original.json','sha256':probe.digest(raw),
            'canonical_sha256':probe.digest(raw)}}
    (output/'probe-config.json').write_bytes(canonical_json(config))
    (output/'provenance.json').write_bytes(canonical_json({'commit':'a'*40,'files':{}}))
    monkeypatch.setattr(probe,'__file__',str(source/'src/omegaclaw/refinement_probe.py'))
    monkeypatch.setattr('omegaclaw.reuse_environment.load_profile',lambda path:{'lean':'/fixture/lean','imports':['Init','Mathlib']})
    for name in ('PERSISTENT_ATP_REUSE_ENVIRONMENT','PERSISTENT_ATP_REUSE_LEAN','PERSISTENT_ATP_INTAKE_IMPORTS'):
        monkeypatch.setenv(name,'before-test')
    monkeypatch.setenv('PERSISTENT_ATP_INTAKE_LEMMA_REUSE','simp-prefix')
    conn=sqlite3.connect(':memory:');conn.row_factory=sqlite3.Row
    conn.execute('CREATE TABLE operations(operation_id TEXT,request_id TEXT,workspace TEXT)')
    conn.execute('INSERT INTO operations VALUES (?,?,?)',('private-bounded',public['request_id'],'reference'))
    closed=[];sent=[]
    class Host:
        workspace='reference';token='unused-fixture-token';root=tmp_path/'receiver';environment={}
        service=SimpleNamespace(store=SimpleNamespace(proof_ids=lambda:()),lock=threading.RLock(),
            jobs=SimpleNamespace(conn=conn))
        def __init__(self,*a,**k):self.calls=0
        def operations(self):
            self.calls+=1
            return [] if self.calls==1 else operations
        def close(self):closed.append('receiver')
    class Docker:
        image='fixture-image';name='fixture-container';volume='fixture-volume';ws_port=9000;owned=False
        def __init__(self,*a,**k):pass
        def build(self,*a):pass
        def start(self):self.owned=True
        def read(self,path):return json.dumps({'tasks':{'original':managed},'intents':{}}) if path.endswith('workflow.json') else None
        def logs(self):return ''
        def remove(self):self.owned=False;closed.append('container')
    class Session:
        connections=1;frames=[]
        def __init__(self,*a):
            self.lock=threading.RLock();self.ws=SimpleNamespace(send=lambda raw:sent.append(json.loads(raw)))
            self.replies=queue.Queue();self.replies.put({'client_seq':'final-id',
                'text':REPLY_PREFIX+' — Target status.\n'+json.dumps(final)})
        def wait(self,*a,**k):pass
        def ping(self):pass
        def close(self):closed.append('session')
    def recovery(*a,**k):
        (output/'fresh-receiver-recovery.json').write_text('{"revision_unchanged":true}')
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(probe,'ReceiverHost',Host);monkeypatch.setattr(probe,'Docker',Docker)
    monkeypatch.setattr(probe,'Session',Session);monkeypatch.setattr(probe,'free_port',lambda:9000)
    monkeypatch.setattr(probe,'preflight',lambda host:{})
    monkeypatch.setattr(probe,'assess_refinement',lambda *a,**k:evidence)
    monkeypatch.setattr(probe,'proof_snapshot',lambda *a:snapshot)
    monkeypatch.setattr(probe.subprocess,'run',recovery)
    try:
        assert probe.execute(output)==code
        report=json.loads((output/'report.json').read_text())
        assert report['target']==spec['theorem']
        assert sent==[{'type':'user_message','seq':1,'text':spec['theorem'],'persistent_atp_task':task}]
        assert report['acceptance_passed'] is (code==0)
        assert report['operational_passed'] is (restart=='none')
        assert report['scenario']==scenario(expected,restart)
        assert set(closed)=={'receiver','container','session'}
    finally:conn.close()


@pytest.mark.parametrize('case',CASES,ids=lambda c:c['id'])
def test_varied_specs_reach_managed_sdk_dispatch_without_rewriting(case,tmp_path):
    """Scripted routing acceptance only; these tests do not prove the fixtures."""
    from omegaclaw.frameworks.omega import OmegaAdapter
    from omegaclaw.tests.test_task_workflow import TaskPort,finish
    verified=case['expect']=='verified'
    class Port(TaskPort):
        def complete(self,ref,kind):
            if kind!='bounded-refine':return super().complete(ref,kind)
            previous=self._operations[ref];proof=previous.proof_id
            self.proofs[proof].update(verified=verified,revision=2)
            self._operations[ref]=replace(previous,lifecycle='succeeded',observation_version=1,
                result={'formal_verified':verified,'reason':'TARGET_VERIFIED' if verified else 'CANDIDATE_NOT_VERIFIED',
                    'cycles_used':1,'research_used':0,'execution_settled':True,'bounded_usage':{'search':1,'replay':int(verified)}})
            self._event(ref,'succeeded',1)
    spec=read_json(FIXTURES/case['spec'])[1];port=Port()
    adapter=OmegaAdapter(port,workspace='reference',cache_path=tmp_path/'task.json')
    try:
        task=task_request(spec,'reference');identity=adapter.tasks.accept('fixture-channel',case['id'],task)
        delivered=finish(adapter,identity);final=final_reply(delivered['delivery']['text'])
        assert [r.action.kind for r in port.requests]==['proof-create','bounded-refine','proof-audit','proof-export']
        create=port.requests[0]
        assert json.loads(port._artifacts[('reference',create.action.spec_artifact.hash)])==spec
        assert final['literal_target']==spec['theorem'] and final['formal_verified'] is verified
        assert not final['execution_may_continue']
        assert delivered['request']['spec']==spec
    finally:adapter.close()
