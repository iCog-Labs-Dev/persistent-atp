"""Version 2 candidate selection and evidence-driven fallback; no new research."""
from copy import deepcopy
import hashlib
import json
from commit_gate.canon import content_hash
from persistent_atp_client.codecs import to_dict
from .bounded_ledger import BoundedBlocked
from .candidates import formalization_spec


def step_name(state, phase):
    return f"{phase}:{state['selection']['ordinal']}" if state['request']['policy'].get('version')==2 and phase in {'formalize','verify'} else phase


def transition(evidence):
    """Pure transition table shared with offline reconstruction."""
    phase=evidence['phase'];outcome=evidence['outcome']
    if evidence.get('settled') is not True:return 'hold','DELIVERY_REQUIRES_RECONCILIATION'
    if evidence.get('task_stop') in {'TASK_CANCELLED', 'TASK_DEADLINE_REACHED'}:
        return 'stop', evidence['task_stop']
    if phase=='formalize':
        if outcome.get('formalization_ready') is True:return 'verify','EXACT_ALIGNMENT_ACCEPTED'
        report=evidence.get('intake_report') or {}
        review=report.get('review') or {}
        if outcome.get('error_code')=='FORMALIZATION_NEEDS_CLARIFICATION':
            return 'fallback','CANDIDATE_LOCAL_FORMALIZATION_FAILURE'
        if (outcome.get('error_code')=='EXACT_ALIGNMENT_REVIEW_REQUIRED'
                and review.get('verdict') in {'ambiguous','mismatch','weaker','stronger','aligned'}):
            return 'fallback','CANDIDATE_ALIGNMENT_NOT_EXACT'
        return 'stop','CANDIDATE_TECHNICAL_FAILURE'
    if phase!='verify':raise ValueError('unsupported candidate decision phase')
    receipt=evidence.get('replay_receipt')
    if receipt is not None:
        if receipt.get('status')=='rejected':return 'stop','CANDIDATE_REPLAY_REJECTED'
        if receipt.get('status')=='inconclusive':return 'fallback','CANDIDATE_REPLAY_INCONCLUSIVE'
        if receipt.get('status')!='verified':return 'hold','DELIVERY_REQUIRES_RECONCILIATION'
    disposition=outcome.get('mathematical_disposition')
    if disposition=='lean-verified' and receipt and receipt.get('status')=='verified':return 'refine','CANDIDATE_VERIFIED'
    if disposition in {'stagnated','budget-exhausted'} and receipt is None:return 'fallback','CANDIDATE_SEARCH_UNRESOLVED'
    if disposition=='proved-pending-replay' and receipt is None:return 'hold','DELIVERY_REQUIRES_RECONCILIATION'
    return 'stop','CANDIDATE_TECHNICAL_FAILURE'


def eligibility(service,state):
    response=state['research_result'];proof=state['proof_id'];seen=set();rows=[]
    for identity in response['hypothesis_ids']:
        node=service.view.node(identity)
        if (node is None or node.label!='SpeculativeHypothesis'
                or state['obstruction_id'] not in node.fields.get('source_ids',[])
                or proof+'/c-1' not in node.fields.get('source_ids',[])
                or node.fields.get('result_artifact')!=response.get('result_artifact')):
            raise BoundedBlocked('candidate committed source binding conflict')
        fields=deepcopy(dict(node.fields));reason=None
        try:
            if formalization_spec(fields) is None:reason='procedural research move'
        except (ValueError,KeyError):reason='incomplete mathematical specification'
        statement=' '.join(fields.get('statement','').split())
        if statement in seen:reason='duplicate candidate'
        seen.add(statement)
        rows.append({'id':identity,'eligible':reason is None,'reason':reason,'fields':fields})
    return rows


def record_decision(workflow,task,phase,outcome, *, task_stop=None):
    service=workflow.service
    with service.lock:
        state=workflow.validate_history(task);name=step_name(state,phase);row=workflow.ledger.step(task,name)
        if not row or row['status']!='settled':raise BoundedBlocked('candidate decision requires settled original child')
        e={'phase':phase,'settled':True,'child':row['child'],'request':json.loads(row['request_body']),
            'body_hash':row['body_hash'],'outcome':deepcopy(outcome)}
        if task_stop is not None:
            e['task_stop'] = task_stop
        if phase=='formalize':
            ref=outcome.get('report_artifact')
            if ref:
                raw=service.artifacts.get(ref)
                if 'sha256:'+hashlib.sha256(raw).hexdigest()!=ref:raise BoundedBlocked('candidate review artifact changed')
                e['intake_report']=json.loads(raw);e['intake_report_artifact']=ref;e['intake_report_hex']=raw.hex()
        elif not (task_stop and not outcome.get('run_id')):
            formal=service.jobs.formal_state(row['child']);binding=formal.get('binding')
            if not binding or binding.get('request',{}).get('claim_id')!=state['candidate_claim_id']:
                raise BoundedBlocked('candidate search binding conflict')
            e['provider_binding']=binding
            e['replay_receipt']=formal.get('receipt')
            if formal.get('replay_request'):
                e['replay_request']=formal['replay_request']
                ref=formal.get('replay_operation_artifact')
                if ref:e['replay_operation']=json.loads(service.artifacts.get(ref))
        action,reason=transition(e)
        if phase=='verify' and (e.get('replay_receipt') or {}).get('status') in {'rejected','inconclusive'}:
            formal['phase']='completed'
            service.jobs.save_formal(row['child'],formal)
        if action=='hold':raise BoundedBlocked(reason)
        chain=deepcopy(state['candidate_chain']);current=chain[-1]
        decision={'phase':phase,'outcome_class':reason,'decision':action,'evidence':e,
            'budget_snapshot':workflow.ledger.usage(task)}
        previous=[d for d in current['decisions'] if d['phase']==phase]
        if previous:
            if previous!=[decision]:raise BoundedBlocked('saved candidate decision changed')
        else:current['decisions'].append(decision)
        # Persist outcome and its decision before selecting another ordinal.
        patch={'candidate_chain':chain,'formalization_result' if phase=='formalize' else 'candidate_result':outcome}
        if action=='verify':patch.update(phase='verify',candidate_claim_id=outcome['claim_id'])
        elif action=='refine':patch.update(phase='refine')
        elif action=='fallback':patch.update(phase='select',fallback_reason=reason)
        else:patch.update(phase='candidate-stop',candidate_stop_reason=reason)
        workflow._checkpoint(task,**patch)
        return action,reason


def tick(workflow,task,policy,stopped,cancelled):
    service=workflow.service
    with service.lock:state=workflow.validate_history(task)
    phase=state['phase'];proof=state['proof_id'];replay=to_dict(policy.replay)
    if phase=='candidate-stop':return workflow._finish(task,state['candidate_stop_reason'])
    if phase=='select':
        if stopped():return workflow._finish(task,'TASK_CANCELLED' if cancelled() else 'TASK_DEADLINE_REACHED')
        if len(state.get('candidate_chain',[]))>=policy.max_candidate_ordinals:
            return workflow._finish(task,'CANDIDATE_ORDINAL_LIMIT_REACHED')
        with service.lock:
            rows=eligibility(service,state)
            used={entry['selection']['id'] for entry in state.get('candidate_chain',[])}
            eligible=[row for row in rows if row['eligible'] and row['id'] not in used]
            if not eligible:return workflow._finish(task,'NO_ELIGIBLE_CANDIDATE')
            chosen=eligible[0]
            selection={'id':chosen['id'],'fields':chosen['fields'],'ordinal':len(used)+1,
                'reason':'first unused eligible candidate in committed response order',
                'ordered_candidates':[r['id'] for r in rows],'eligibility':rows,
                'response_digest':state['research_result']['result_artifact'],'revision':state['last_revision']}
            workflow.validate_history(task)
            workflow.ledger.select(task,selection)
        return None
    selected=state['selection'];node=service.view.node(selected['id'])
    if node is None or dict(node.fields)!=selected['fields']:raise BoundedBlocked('selected candidate changed')
    if phase=='formalize':
        outcome=workflow._execute(task,phase,'hypothesis-formalize',{'proof':proof,'hypothesis':selected['id'],
            'expected_revision':str(selected['revision'])},0,0,
            lambda child,s:service._formalize_hypothesis(proof,selected['id'],child,
                expected_revision=str(s['last_revision']),cancelled=stopped))
    elif phase=='verify':
        budget=to_dict(policy.candidate);claim=state['candidate_claim_id']
        outcome=workflow._execute(task,phase,'formal-search',{'proof':proof,'claim':claim,'budget':json.dumps(budget)},
            budget['max_steps'],replay['max_steps'],lambda child,s:service.formal.run(child,proof,claim,budget,
                expected_revision=s['last_revision'],replay_budget=replay,cancelled=stopped))
    else:raise BoundedBlocked('unsupported versioned candidate phase')
    if stopped():
        reason = 'TASK_CANCELLED' if cancelled() else 'TASK_DEADLINE_REACHED'
        record_decision(workflow, task, phase, outcome, task_stop=reason)
        return workflow._finish(task, reason)
    record_decision(workflow,task,phase,outcome)
    return None


def phase_counts(steps, chain, generations):
    """Count provider attempts separately from selected ordinals and replay ops."""
    by_name={row['step']:row for row in steps}
    searches={};replays={}
    for entry in chain:
        ordinal=str(entry['ordinal']);row=by_name.get('verify:'+ordinal) or {}
        evidence=row.get('execution_evidence') or {}
        attempts=evidence.get('binding',{}).get('snapshot',{}).get('attempts',0)
        if type(attempts) is not int or not 0<=attempts<=1:
            raise ValueError('candidate ordinal exceeds its one-search allowance')
        searches[ordinal]=attempts
        replays[ordinal]=int(evidence.get('replay_request') is not None)
    return {'selected_candidate_ordinals':len(chain),'research_generations':generations,
        'candidate_searches_started':searches,'candidate_replays_started':replays,
        'independent_replays_started':sum(int((r.get('execution_evidence') or {}).get('replay_request') is not None) for r in steps),
        'counting_basis':'provider search attempts and original independent replay operations'}
