from copy import deepcopy
import json
from pathlib import Path

import pytest
from artifacts.hashing import hash_content
from commit_gate.canon import canonical_json, content_hash
from commit_gate.state import MemoryView
from commit_gate.ops import UpsertNode, AddEdge
from mathproof.search_observations import read_native_search


class Artifacts(dict):
    def put(self, obj):
        raw=canonical_json(obj); ref=hash_content(raw); self[ref]=raw; return ref
    def get(self, ref): return self[ref]


def case(change=None):
    a=Artifacts(); view=MemoryView()
    summary=json.loads((Path(__file__).resolve().parents[3]/'fixtures/native-parent-observations.json').read_bytes())
    request={'run_id':'p1/fr-1','formal_declaration_id':'p1/fd-1','environment_hash':hash_content(b'env')}
    digest=content_hash(request)
    result={'run_id':'p1/fr-1','request_digest':digest,'attempts':1,
        'input_artifact_hash':hash_content(b'input'),'source_artifact_hash':hash_content(b'source'),
        'disposition':'budget-exhausted','termination':{'kind':'step-limit'},
        'artifacts':[{'role':'search-summary','sha256':a.put(summary)}]}
    snapshot={**result,'result':result,'budget':{'admitted_max_steps':144},
        'resolved':{'profile':'constructed-best-first-v1','environment_hash':request['environment_hash']}}
    binding={'request':request,'snapshot':snapshot}
    fields={k:result[k] for k in ('input_artifact_hash','source_artifact_hash')}
    fields.update(environment_hash=request['environment_hash'],provider_attempt=1)
    if change: change(binding,summary,fields)
    # Rebind edited summary for adversarial semantic rather than digest tests.
    result['artifacts'][0]['sha256']=a.put(summary)
    fields.update(provider_result_artifact=a.put(result),provider_binding_artifact=a.put(binding))
    view.add_node('p1/fr-1','FormalRun',fields)
    view.add_edge('SEARCHES','p1/fr-1','p1/fd-1','p1/e-1')
    return view,a


def test_retained_parent_counts_and_context_are_observations():
    v,a=case(); o=read_native_search(v,a,'p1/fr-1')
    assert (o['outcome']['trials'],o['outcome']['executed_transitions'],o['outcome']['lean_errors'],o['outcome']['native_nodes']) == (144,58,86,59)
    assert not o['outcome']['witness_present']
    assert any(e['locals'] for e in o['examples'])
    assert any(s['count'] > 1 and s['commands'] for s in o['repeated_command_sets'])
    assert read_native_search(v,a,'p1/fr-1') == o
    assert o['coverage']['omitted'] > 0


@pytest.mark.parametrize('change',[
    lambda b,s,f:b['request'].update(run_id='other/fr-1'),
    lambda b,s,f:f.update(provider_attempt=2),
    lambda b,s,f:s['report'].update(action_profile='other'),
    lambda b,s,f:s['report'].update(tactic_trials=143),
    lambda b,s,f:s['report']['trials'][0].update(parent=999),
    lambda b,s,f:f.update(source_artifact_hash=hash_content(b'other')),
])
def test_conflicting_bound_observations_fail_closed(change):
    v,a=case(change)
    with pytest.raises(ValueError):read_native_search(v,a,'p1/fr-1')
