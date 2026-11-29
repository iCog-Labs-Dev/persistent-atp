"""Deterministic, observation-only access to an admitted native search summary."""
from collections import Counter
from copy import deepcopy
import hashlib
import json

from commit_gate.canon import content_hash
from .formal_v2 import without_nulls

FORMAT = 'persistent-atp-native-observations-v1'


def read_native_search(view, artifacts, run_id, *, max_examples=6):
    if type(max_examples) is not int or not 0 <= max_examples <= 16:
        raise ValueError('native example limit must be within 0..16')
    def read(ref):
        raw = artifacts.get(ref)
        if len(raw) > 32 * 1024 * 1024 or 'sha256:' + hashlib.sha256(raw).hexdigest() != ref:
            raise ValueError('native search artifact bytes differ from their bound digest')
        return json.loads(raw)
    run = view.node(run_id)
    if run is None or run.label != 'FormalRun': raise ValueError('native observations require a committed run')
    unavailable = {'format': FORMAT, 'run_id': run_id, 'available': False, 'examples': [],
        'coverage': {'included': 0, 'total': None, 'reason': 'summary-unavailable'}}
    binding_ref = run.fields.get('provider_binding_artifact')
    if not binding_ref: return unavailable
    binding = read(binding_ref)
    request, snapshot = binding['request'], binding['snapshot']
    result = snapshot.get('result')
    if result is None: return unavailable
    if (request['run_id'] != run_id or snapshot['run_id'] != run_id or result['run_id'] != run_id
            or content_hash(without_nulls(request)) != snapshot['request_digest']
            or result['request_digest'] != snapshot['request_digest']
            or result['attempts'] != snapshot['attempts']
            or run.fields.get('provider_attempt') != snapshot['attempts']
            or {e.dst_id for e in view.edges_from(run_id, 'SEARCHES')} != {request['formal_declaration_id']}):
        raise ValueError('native summary request, attempt or declaration binding differs')
    for key in ('input_artifact_hash', 'source_artifact_hash'):
        if snapshot[key] != result[key] or run.fields.get(key) != result[key]:
            raise ValueError('native summary input/source binding differs')
    if (snapshot['resolved']['environment_hash'] != request['environment_hash']
            or request['environment_hash'] != run.fields.get('environment_hash')):
        raise ValueError('native summary environment binding differs')
    if read(run.fields['provider_result_artifact']) != result:
        raise ValueError('native summary result differs from committed result')
    matches = [a for a in result.get('artifacts', []) if a.get('role') == 'search-summary']
    if not matches: return unavailable
    if len(matches) != 1: raise ValueError('ambiguous native search summary')
    summary_ref = matches[0]['sha256']; summary = read(summary_ref)
    report = summary['report']
    for owner in (summary, report):
        for field, value in [('run_id',run_id), ('attempt',snapshot['attempts']), ('attempts',snapshot['attempts'])]:
            if field in owner and owner[field] != value: raise ValueError('native summary redundant identity differs')
    profile = snapshot['resolved']['profile']
    if report.get('action_profile', profile) != profile: raise ValueError('native summary executed profile differs')
    trials, nodes = report.get('trials'), report.get('nodes')
    if not isinstance(trials, list) or not isinstance(nodes, list):
        raise ValueError('native summary lacks complete trial and node arrays')
    if report.get('tactic_trials') != len(trials): raise ValueError('native trial aggregate differs from its observations')
    by_id = {n['id']: n for n in nodes}
    if len(by_id) != len(nodes): raise ValueError('duplicate native occurrence identity')
    examples, families = [], set()
    # Prefer a contextual occurrence and representative errors, then trial order.
    def rank(pair):
        i, row = pair
        if row['parent'] not in by_id: raise ValueError('native trial references an unknown occurrence')
        goals = by_id[row['parent']].get('goals') or []
        exposed = bool(goals and goals[0].get('vars'))
        return (not exposed, row.get('status') != 'lean_error', i)
    for index, trial in sorted(enumerate(trials), key=rank):
        family = str(trial.get('code','')).split(' ',1)[0]
        if family in families: continue
        families.add(family)
        if len(examples) >= max_examples: break
        goals = by_id[trial['parent']].get('goals') or []
        focused = goals[0] if goals else {}
        locals = focused.get('vars') or []
        examples.append({'trial': index, 'occurrence': trial['parent'], 'command': str(trial.get('executed_code',trial.get('code','')))[:512],
            'proposed_command': str(trial.get('code',''))[:512],
            'outcome': trial.get('status'), 'diagnostic': str(trial.get('error',''))[:512],
            'target': str(focused.get('target',{}).get('pp',''))[:2048],
            'locals': [{'index': v.get('contextIndex'), 'name': v.get('userName'),
                'type': str(v.get('type',{}).get('pp',''))[:1024]} for v in locals[:8]],
            'locals_omitted': max(0,len(locals)-8), 'open_goals': trial.get('pending_goals')})
    commands = Counter(tuple(str(c.get('code')) for c in e.get('candidates',[])) for e in report.get('expansions',[]))
    return {'format': FORMAT, 'available': True, 'run_id': run_id, 'attempt': snapshot['attempts'],
        'declaration_id': request['formal_declaration_id'], 'binding_artifact': binding_ref,
        'result_artifact': run.fields['provider_result_artifact'], 'summary_artifact': summary_ref,
        'input_artifact_hash': result['input_artifact_hash'], 'source_artifact_hash': result['source_artifact_hash'],
        'environment_hash': request['environment_hash'], 'profile': profile,
        'legacy_profile': summary.get('profile') if summary.get('profile') != profile else None,
        'outcome': {'disposition': result['disposition'], 'termination': result['termination'],
            'budget': deepcopy(snapshot['budget']), 'trials': len(trials),
            'executed_transitions': sum(t.get('status')=='executed' for t in trials),
            'lean_errors': sum(t.get('status')=='lean_error' for t in trials),
            'trial_outcomes': dict(sorted(Counter(str(t.get('status','unknown')) for t in trials).items())),
            'native_nodes': len(nodes), 'model_calls': report.get('model_calls'),
            'witness_present': bool(report.get('accepted_path'))},
        'examples': examples, 'repeated_command_sets': [{'commands': list(k), 'count': v}
            for k,v in sorted(commands.items(), key=lambda item: (-item[1], item[0])) if v>1][:4],
        'coverage': {'total': len(trials), 'included': len(examples), 'omitted': len(trials)-len(examples),
            'selection': 'contextual occurrence, distinct tactic families, stable trial order',
            'reason': 'bounded-examples; excerpts may be clipped'}}
