"""Controlled candidates/tactics; actual pinned Mathlib elaboration and replay.

Set OMEGA_TEST_REUSE_ENVIRONMENT to a provisioned receiver profile. This is a
focused integration check, not live model invention or an Omega channel trace.
"""
from dataclasses import replace
from datetime import datetime, timezone, timedelta
import json
import os
from pathlib import Path

import pytest

from commit_gate.canon import canonical_json
from alignment.llm_client import MockLLMClient
from omegaclaw.formal_runtime import FormalWorkflow, FormalProviderConfig
from omegaclaw.intake_runtime import IntakeConfig
from omegaclaw.reuse_environment import load_profile
from omegaclaw.service import OperationService
from omegaclaw.tests.test_bounded_refinement import run
from omegaclaw.tests.test_formal_v2_receiver import provider
from omegaclaw.tests.test_production_intake import CANDIDATE, REVIEW
from omegaclaw.tests.test_research_runtime import candidate
from persistent_atp_client import Budget, RefinementPolicy
from persistent_atp_client.codecs import to_dict
from maths_ai.formal.backends import AttemptOutcome, VerifyOutcome
from maths_ai.formal.deployments import DeploymentRegistry

LEMMA = 'Real.sin 0 = 0'
PARENT = 'Real.sin 0 + 0 = 0'


@pytest.fixture
def mathlib_case(provider, tmp_path, monkeypatch):
    path=os.environ.get('OMEGA_TEST_REUSE_ENVIRONMENT')
    if not path:
        if os.environ.get('OMEGA_MATHLIB_REQUIRED')=='1':pytest.fail('pinned Mathlib audit profile required')
        pytest.skip('set OMEGA_TEST_REUSE_ENVIRONMENT for pinned native Mathlib acceptance')
    profile=load_profile(path)
    # Import the optional native provider only in this explicitly enabled suite.
    from maths_ai.formal.frozen_runtime import FrozenRuntime
    monkeypatch.setenv('LEAN_PATH',os.pathsep.join(profile['library_paths']))
    monkeypatch.setenv('PATH',str(Path(profile['lean']).parent)+os.pathsep+os.environ['PATH'])
    runtime=FrozenRuntime.__new__(FrozenRuntime)
    runtime.paths={'source_root':Path(profile['project_root']),'pantograph_root':Path(profile['pantograph_root'])}
    runtime.imports=tuple(profile['imports']);runtime.device=profile['provider_manifest']['inference_device']
    runtime._environment=profile['provider_manifest'];runtime.policy=None
    backend=provider[1];backend.use_bridge=True
    monkeypatch.setattr(backend,'environment_manifest',lambda:profile['provider_manifest'])
    monkeypatch.setattr(backend,'imports',lambda:profile['imports'])
    async def elaborate(payload,*,timeout_s):
        return await runtime.admit_source({**payload,'timeout_s':timeout_s})
    monkeypatch.setattr(backend,'elaborate_source',elaborate)
    backend.fixture_service.registry=DeploymentRegistry.from_dict({
        'format':'maths-ai-formal-deployments-v1','deployments':{'fixture':{
            'backend':'accepted-gnn','environment_id':'fixture-lean','inputs':['source'],
            'profiles':{'bounded':{'max_steps':10,'wall_clock_ms':30000}},
            'verification':{'max_steps':20,'wall_clock_ms':30000}}}})
    async def search(task,**kwargs):
        target=task.manifest['native_target']
        if target['declaration']=='initial_parent':return AttemptOutcome('step-budget',steps_used=1)
        command=('simpa only [add_zero] using bridge' if backend.use_bridge else 'simpa using Real.sin_zero') \
            if target['declaration']=='parent_retry' else 'exact Real.sin_zero'
        trace={'goal':task.statement['expression'],'tactic':command,'arguments':[],'subgoals':[]}
        return AttemptOutcome('certified',True,1,trace,{'format':'maths-ai-accepted-certificate-v1',
            'statement':task.statement,'native_target':target,'steps':[command],'proof_trace':trace})
    async def verify(certificate,**kwargs):
        backend.replays+=1
        result=await runtime.verify({'certificate':certificate,'statement':kwargs['statement'],
            'max_steps':kwargs['max_steps'],'timeout_s':kwargs['timeout_s']})
        return VerifyOutcome(**result)
    monkeypatch.setattr(backend,'run',search);monkeypatch.setattr(backend,'verify',verify)
    suggestion=candidate(LEMMA);suggestion['formalization_spec']['allowed_background']=['Pinned Mathlib real sine theory.']
    review=REVIEW|{'domain_correspondence':'Real-valued sine and addition.',
        'reasoning':'Controlled exact translation of the explicitly specified real equality.'}
    responses=[CANDIDATE|{'lean_name':'initial_parent','lean_type':PARENT},review,
        {'candidates':[suggestion]},CANDIDATE|{'lean_name':'bridge','lean_type':LEMMA},review,
        CANDIDATE|{'lean_name':'parent_retry','lean_type':PARENT},review]
    llm=MockLLMClient(responses=responses)
    monkeypatch.setattr(IntakeConfig,'llm',lambda config:llm)
    service=OperationService(tmp_path/'receiver',formal_config=FormalProviderConfig('http://fixture',
        deployment_id='fixture',profile='bounded',mode='real',poll_seconds=.05),
        intake_config=IntakeConfig('DeepSeek',profile['toolchain']))
    spec={'theorem':PARENT,'definitions':{},'assumptions':[],'quantifier_domains':{},
        'allowed_background':['Pinned Mathlib real sine theory.'],'targets':[PARENT],
        'verification_policy':{'independent_lean_replay':True}}
    created=service.submit({'schema_version':1,'request_id':'create','workspace':'reference',
        'operation':'proof-create','arguments':{'spec':json.dumps(spec)}})
    proof=created['proof_id']
    service.formal.config=replace(service.formal.config,mode='real',reuse_lean=profile['lean'],
        reuse_environment=path,replay_wall_clock_ms=30000)
    service.intake.config=replace(service.intake.config,toolchain=profile['toolchain'],
        imports=tuple(profile['imports']),lemma_reuse='source-prefix')
    policy=to_dict(RefinementPolicy(Budget(1,30000),Budget(5,30000),Budget(5,30000),Budget(5,30000),11,10))
    request={'schema_version':1,'workspace':'reference','request_id':'mathlib-control','operation':'bounded-refine',
        'arguments':{'proof':proof,'policy':json.dumps(policy),'expected_revision':str(service.store.head(proof)[0]),
            'expected_theorem_hash':service.view.node(proof+'/proof').fields['target_artifact'],
            'deadline':(datetime.now(timezone.utc)+timedelta(seconds=300)).isoformat()}}
    try:yield service,proof,llm,backend,request
    finally:service.close()


def test_mathlib_candidate_and_parent_pass_native_replay_and_gate_admission(mathlib_case):
    service,proof,llm,backend,_=mathlib_case
    outcome=run(mathlib_case)
    assert outcome['formal_verified'],outcome
    assert outcome['bounded_usage']=={'search':3,'replay':2} and backend.replays==2
    assert outcome['cycles_used']==2 and outcome['research_used']==1
    audit=json.loads(service.artifacts.get(outcome['lemma_use_audit_artifact']))
    assert audit['used'] and audit['audit_environment']['imports']==['Init','Mathlib']
    bindings=[json.loads(service.artifacts.get(node.fields['lemma_reuse_artifact']))
        for node in service.view.list_nodes(proof,'FormalDeclaration') if node.fields.get('lemma_reuse_artifact')]
    assert len(bindings)==1 and bindings[0]['format']=='persistent-atp-verified-lemma-v2'
    assert 'import Mathlib' in bindings[0]['source'] and LEMMA in bindings[0]['source']
    assert service.store.verify_chain(proof)==service.store.head(proof)[0]
    assert service.bounded.ledger.owner(proof) is None
    assert bindings[0]['audit_environment']['profile_artifact'] in service._artifact_pointers(proof)
    assert service._export(proof,'default')['audit_status']=='ok'


def test_mathlib_parent_without_actual_lemma_use_is_not_promoted(mathlib_case):
    service,proof,llm,backend,_=mathlib_case;backend.use_bridge=False
    outcome=run(mathlib_case)
    assert not outcome['formal_verified'] and outcome['reason']=='VERIFIED_LEMMA_NOT_USED'
    assert backend.replays==2
    audit=json.loads(service.artifacts.get(outcome['lemma_use_audit_artifact']))
    assert audit['used'] is False and audit['audit_environment']['imports']==['Init','Mathlib']
    assert service.bounded.ledger.owner(proof) is None


def test_mathlib_restart_reuses_the_saved_usage_audit_and_original_work(mathlib_case,monkeypatch):
    service,proof,llm,backend,request=mathlib_case
    save=FormalWorkflow._save
    def crash(workflow,operation,state):
        save(workflow,operation,state)
        if state.get('lemma_use_audit_artifact'):raise SystemExit('after durable Mathlib usage audit')
    with monkeypatch.context() as patch:
        patch.setattr(FormalWorkflow,'_save',crash)
        with pytest.raises(SystemExit):run(mathlib_case)
    assert backend.replays==2
    calls=len(llm.history);root=service.root;formal,intake=service.formal.config,service.intake.config
    service.close();restored=OperationService(root,formal_config=formal,intake_config=intake)
    def repeated(*args,**kwargs):raise AssertionError('durable audit must not repeat')
    monkeypatch.setattr('omegaclaw.lemma_reuse.audit_parent_usage',repeated)
    try:
        outcome=run((restored,proof,llm,backend,request))
        assert outcome['formal_verified'] and backend.replays==2 and len(llm.history)==calls
        assert restored.bounded.ledger.owner(proof) is None
        assert restored.store.verify_chain(proof)==restored.store.head(proof)[0]
    finally:restored.close()


def test_incompatible_mathlib_profile_fails_before_a_model_call(mathlib_case,tmp_path):
    service,proof,llm,backend,_=mathlib_case
    profile=json.loads(Path(service.formal.config.reuse_environment).read_text())
    profile['imports']=['Init']
    changed=tmp_path/'incompatible.json';changed.write_bytes(canonical_json(profile))
    service.formal.config=replace(service.formal.config,reuse_environment=str(changed))
    with pytest.raises(ValueError):run(mathlib_case)
    assert not llm.history and backend.replays==0
    assert service.bounded.ledger.owner(proof) is None


def test_false_mathlib_candidate_is_not_verified_or_reused(mathlib_case):
    service,proof,llm,backend,_=mathlib_case
    wrong=candidate('Real.sin 0 = 1')
    llm.responses[2]={'candidates':[wrong]}
    llm.responses[3]={**llm.responses[3],'lean_type':'Real.sin 0 = 1'}
    outcome=run(mathlib_case)
    assert not outcome['formal_verified'] and outcome['reason']=='CANDIDATE_NOT_VERIFIED'
    assert backend.replays==1 and len(llm.history)==5
    assert all(node.fields['status']!='lean-verified' for node in service.view.list_nodes(proof,'Claim'))
    assert service.bounded.ledger.owner(proof) is None
