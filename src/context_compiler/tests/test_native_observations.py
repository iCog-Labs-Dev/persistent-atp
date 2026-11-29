from copy import deepcopy
from dataclasses import replace

from context_compiler.obstruction import compile_obstruction
from context_compiler.contracts import TextBudget
from context_compiler.tests.test_obstruction import scenario
from mathproof.tests.test_search_observations import case as native_case
from mathproof.search_observations import read_native_search


def test_native_coverage_tracks_budget_and_keeps_legacy_shape():
    view,artifacts=native_case(); observations=read_native_search(view,artifacts,'p1/fr-1')
    observations['run_id']='p1/fr-4'
    case=scenario()
    def compile(tokens,obs):
        return compile_obstruction(replace(case.request,text_budget=TextBudget(tokens)),case.bundle,case.reader,case.task,native_search=obs)
    legacy=compile(8192,None)
    assert 'native_search' not in legacy.payload.to_dict()
    full=compile(8192,observations)
    assert full.manifest['rendering_version']=='text/2+failure-count-v1'
    assert full.payload.native_search['coverage']['included'] > 0
    assert 'Native search observations' in full.packet.content
    # Find the smallest fitting budget; aggregate evidence is mandatory,
    # while example omissions have their own manifest accounting.
    for budget in range(500,8192,100):
        try: small=compile(budget,observations);break
        except ValueError:pass
    coverage=small.payload.native_search['coverage']
    assert coverage['omitted_by_text_budget']>0
    import json
    aggregate=json.loads(small.packet.content.split('Native search observations\n',1)[1].split('\n',1)[0])
    assert aggregate['coverage']==coverage
    assert small.manifest['native_search']['coverage']==coverage
    assert small.manifest['native_search']['summary_artifact']==observations['summary_artifact']
    assert coverage==small.manifest['budgets']['native_observation_coverage']
    assert coverage['included']==len(small.payload.native_search['examples'])
    assert observations['coverage']['included']==len(observations['examples'])
    assert compile(budget,observations).packet_digest==small.packet_digest


def test_kind_explanations_never_turn_bounds_or_technical_errors_into_a_gap():
    from context_compiler.obstruction import _hypothesis_for_kind
    from shared.vocab import ObstructionKind
    for kind in ObstructionKind:
        text=_hypothesis_for_kind(kind)
        assert 'rather than an exhausted search' not in text
        assert text
    assert 'resource bound' in _hypothesis_for_kind(ObstructionKind.RESOURCE)
    assert 'technical' in _hypothesis_for_kind(ObstructionKind.ELABORATION)
    assert 'conjectured' in _hypothesis_for_kind(ObstructionKind.SEARCH_POLICY)
