from copy import deepcopy
from datetime import datetime,timezone
import json

import pytest
from persistent_atp_client import RefinementPolicyV2,Budget,BoundedRefine,ActionRequest,Preconditions
from persistent_atp_client.codecs import to_dict,request_from_json,canonical_json
from persistent_atp_client.models import refinement_policy_from_dict
from omegaclaw.candidate_fallback import transition
from omegaclaw.bounded_ledger import BoundedBlocked


def test_policy_roundtrip_preserves_legacy_and_explicit_v2():
    policy=RefinementPolicyV2(Budget(144,60000),Budget(72,60000),Budget(144,60000),Budget(128,30000),432,384)
    assert refinement_policy_from_dict(to_dict(policy))==policy
    request=ActionRequest('test','reference',BoundedRefine('p1',policy),contract_version='2.4',preconditions=Preconditions(expected_revision=0,expected_theorem_hash='sha256:'+'0'*64),deadline=datetime(2027,1,1,tzinfo=timezone.utc))
    assert request_from_json(canonical_json(request))==request
    for changes in ({'version':3},{'max_candidate_ordinals':3},{'max_research':2}):
        with pytest.raises(ValueError):refinement_policy_from_dict(to_dict(policy)|changes)
    legacy=to_dict(policy);legacy.pop('version');legacy.pop('max_candidate_ordinals')
    assert 'version' not in to_dict(refinement_policy_from_dict(legacy))


@pytest.mark.parametrize('evidence,expected',[
    ({'phase':'formalize','outcome':{'formalization_ready':True}},('verify','EXACT_ALIGNMENT_ACCEPTED')),
    ({'phase':'formalize','outcome':{'error_code':'FORMALIZATION_NEEDS_CLARIFICATION'}},('fallback','CANDIDATE_LOCAL_FORMALIZATION_FAILURE')),
    *[({'phase':'formalize','outcome':{'error_code':'EXACT_ALIGNMENT_REVIEW_REQUIRED'},'intake_report':{'review':{'verdict':v}}},('fallback','CANDIDATE_ALIGNMENT_NOT_EXACT')) for v in ('ambiguous','mismatch','weaker','stronger')],
    ({'phase':'verify','outcome':{'mathematical_disposition':'budget-exhausted'}},('fallback','CANDIDATE_SEARCH_UNRESOLVED')),
    ({'phase':'verify','outcome':{},'replay_receipt':{'status':'rejected'}},('stop','CANDIDATE_REPLAY_REJECTED')),
    ({'phase':'verify','outcome':{},'replay_receipt':{'status':'inconclusive'}},('fallback','CANDIDATE_REPLAY_INCONCLUSIVE')),
    ({'phase':'verify','outcome':{'mathematical_disposition':'proved-pending-replay'}},('hold','DELIVERY_REQUIRES_RECONCILIATION')),
    ({'phase':'verify','outcome':{'mathematical_disposition':'lean-verified'},'replay_receipt':{'status':'verified'}},('refine','CANDIDATE_VERIFIED')),
    ({'phase':'formalize','outcome':{'error_code':'random-provider-error'}},('stop','CANDIDATE_TECHNICAL_FAILURE')),
])
def test_candidate_transition_table(evidence,expected):
    assert transition({'settled':True,**evidence})==expected
    assert transition({'settled':False,**evidence})[0]=='hold'


def test_atomic_ordinal_allocation_protects_parent_and_survives_restart(tmp_path):
    from omegaclaw.jobs import JobLedger
    from omegaclaw.bounded_ledger import BoundedLedger
    jobs=JobLedger(tmp_path/'jobs.sqlite3')
    job,_=jobs.submit({'request_id':'task','operation':'bounded-refine','workspace':'reference','arguments':{'proof':'p1'}})
    task=job['operation_id'];ledger=BoundedLedger(jobs)
    policy=to_dict(RefinementPolicyV2(Budget(144,60000),Budget(144,60000),Budget(144,60000),Budget(128,30000),432,384))
    ledger.start(task,{'proof_id':'p1','phase':'select','request':{'policy':policy}})
    ledger.reserve(task,'initial','initial',{},144,128);ledger.settle(task,'initial',{},144,0)
    selected={'id':'p1/hyp-a','ordinal':1}
    assert ledger.select(task,selected)['selection']==selected
    assert ledger.select(task,selected)['selection']==selected
    with pytest.raises(BoundedBlocked,match='binding changed'):ledger.select(task,{'id':'other','ordinal':1})
    ledger.reserve(task,'verify:1','a',{},144,128);ledger.settle(task,'verify:1',{},144,0)
    ledger.update(task,phase='select')
    with pytest.raises(BoundedBlocked,match='PROTECTED_PARENT'):
        ledger.select(task,{'id':'p1/hyp-b','ordinal':2})
    assert len(ledger.state(task)['candidate_chain'])==1
    # A separate connection cannot allocate a replacement ordinal or reset cost.
    other=JobLedger(tmp_path/'jobs.sqlite3');restored=BoundedLedger(other)
    assert restored.usage(task)=={'search':288,'replay':0}
    with pytest.raises(BoundedBlocked):restored.select(task,{'id':'p1/hyp-b','ordinal':2})
    other.conn.close();jobs.conn.close()


def test_generation_claim_is_task_wide_and_durable_before_model_io(tmp_path):
    from omegaclaw.jobs import JobLedger
    from omegaclaw.bounded_ledger import BoundedLedger
    jobs=JobLedger(tmp_path/'jobs.sqlite3');ledger=BoundedLedger(jobs)
    job,_=jobs.submit({'request_id':'task','operation':'bounded-refine','workspace':'reference','arguments':{'proof':'p1'}})
    task=job['operation_id']
    policy=to_dict(RefinementPolicyV2(Budget(1,1000),Budget(1,1000),Budget(1,1000),Budget(1,1000),4,4))
    ledger.start(task,{'proof_id':'p1','request':{'policy':policy}})
    ledger.reserve(task,'research','original',{},0,0)
    ledger.claim_generation(task,'original','context-A')
    other=JobLedger(tmp_path/'jobs.sqlite3');restored=BoundedLedger(other)
    for child,identity in [('original','context-A'),('replacement','context-B')]:
        with pytest.raises(BoundedBlocked):restored.claim_generation(task,child,identity)
    assert jobs.conn.execute('SELECT COUNT(*) FROM bounded_generations').fetchone()[0]==1
    other.conn.close();jobs.conn.close()
