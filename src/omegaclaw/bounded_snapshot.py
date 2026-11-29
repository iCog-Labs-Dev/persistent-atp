"""Read-only operational snapshots for unsettled v2 tasks; never qualification."""
from copy import deepcopy
import hashlib
import json
from datetime import datetime
from commit_gate.canon import content_hash
from .bounded_ledger import BoundedLedger
from .candidate_fallback import phase_counts
from .usage_audit import ParentUseAudit


def snapshot(service, task, reason):
    with service.lock:
        ledger=BoundedLedger(service.jobs);state=ledger.state(task)
        if not state or state['request']['policy'].get('version')!=2:return None
        rows=[dict(r) for r in service.jobs.conn.execute('SELECT * FROM bounded_steps WHERE task=? ORDER BY rowid',(task,)) if r['step']!='report']
        steps=[]
        for row in rows:
            data={k:row[k] for k in ('step','child','body_hash','search_cap','replay_cap','search_used','replay_used','status')}
            data.update(request=json.loads(row['request_body']),outcome=json.loads(row['outcome']) if row['outcome'] else None)
            formal=service.jobs.formal_state(row['child'])
            if formal:
                data['execution_evidence']={k:formal[k] for k in ('binding','receipt','replay_request') if k in formal}
                if formal.get('replay_operation_artifact'):
                    data['execution_evidence']['replay_operation']=json.loads(service.artifacts.get(formal['replay_operation_artifact']))
            steps.append(data)
        generation=service.jobs.conn.execute('SELECT * FROM bounded_generations WHERE task=?',(task,)).fetchone()
        report={'format':'persistent-atp-bounded-refinement-snapshot-v2','task_operation_id':task,
            'proof_id':state['proof_id'],'task_request':state['request'],'policy':state['request']['policy'],
            'execution_settled':False,'reason':reason,'phase':state['phase'],'steps':steps,
            'candidate_chain':deepcopy(state.get('candidate_chain',[])),
            'research_generation':dict(generation) if generation else None,'research_generations':int(generation is not None),
            'usage':ledger.usage(task),'use_audit_account':ParentUseAudit(service).account(task)}
        report['phase_counts']=phase_counts(steps,report['candidate_chain'],report['research_generations'])
        report['accounts']={status:{k:sum((r[k+'_used'] if status=='settled' else r[k+'_cap']) for r in rows if r['status']==status)
            for k in ('search','replay')} for status in ('settled','reserved')}
        job=service.jobs.conn.execute('SELECT request_body,body_hash FROM operations WHERE operation_id=?',(task,)).fetchone()
        if job and job['request_body'] is not None:
            report['admitted_request']={'body_hex':bytes(job['request_body']).hex(),'body_hash':'sha256:'+job['body_hash']}
        report['snapshot_digest']=content_hash(report)
        return report


def validate_snapshot(service, report, *, expected_digest):
    """Reconstruct held resources from a retained trusted operation response.

    The digest must come from that original response. This is operational
    evidence only: an unsettled snapshot cannot qualify a mathematical release.
    """
    from persistent_atp_client.models import refinement_policy_from_dict
    from .refinement_evidence import budget_evidence
    from .lemma_reuse import _artifact, _node
    from .deployed_refinement import research_provenance
    value=deepcopy(report);digest=value.pop('snapshot_digest',None)
    if (digest!=expected_digest or content_hash(value)!=digest
            or value.get('format')!='persistent-atp-bounded-refinement-snapshot-v2'
            or value.get('execution_settled') is not False):raise ValueError('unsettled snapshot differs from retained operation response')
    policy=value['policy'];refinement_policy_from_dict(policy)
    if policy.get('version')!=2 or value['task_request']['policy']!=policy:raise ValueError('snapshot policy binding differs')
    from .contracts import validate_request
    admitted=value['admitted_request'];raw=bytes.fromhex(admitted['body_hex']);request=validate_request(json.loads(raw))
    if ('sha256:'+hashlib.sha256(raw).hexdigest()!=admitted['body_hash'] or request['operation']!='bounded-refine'
            or request['arguments']['proof']!=value['proof_id'] or json.loads(request['arguments']['policy'])!=policy):
        raise ValueError('snapshot differs from admitted task request')
    args=request['arguments']
    logical={'proof_id':args['proof'],'policy':policy,'expected_revision':int(args['expected_revision']),
        'theorem_hash':args['expected_theorem_hash'],'deadline':datetime.fromisoformat(args['deadline'].replace('Z','+00:00')).timestamp()}
    if value['task_request']!=logical:raise ValueError('snapshot changed original deadline or theorem authority')
    steps=value['steps'];accounting=budget_evidence(policy,steps);chain=value['candidate_chain']
    if value['usage']!=accounting['usage'] or len(chain)>policy['max_candidate_ordinals']:
        raise ValueError('snapshot allowance or usage differs')
    if value['phase_counts']!=phase_counts(steps,chain,value['research_generations']):raise ValueError('snapshot phase counts differ')
    generation=value.get('research_generation')
    if type(value['research_generations']) is not int or value['research_generations'] not in {0,1} or value['research_generations']>policy['max_research']:
        raise ValueError('snapshot exceeds task-wide research allowance')
    research=next((r for r in steps if r['step']=='research'),None)
    if generation and (generation['task']!=value['task_operation_id'] or not research or generation['child']!=research['child']):
        raise ValueError('snapshot research claim differs')
    for ordinal,entry in enumerate(chain,1):
        selected=entry['selection']
        if type(entry['ordinal']) is not int or entry['ordinal']!=ordinal or selected['ordinal']!=ordinal:
            raise ValueError('snapshot selected ordinal differs')
        node=_node(service,selected['id'],'SpeculativeHypothesis')
        if dict(node.fields)!=selected['fields'] or node.fields.get('result_artifact')!=selected['response_digest']:
            raise ValueError('snapshot selected candidate source differs')
        response=json.loads(_artifact(service,selected['response_digest']))
        research_provenance(service,response,node,bounded_report=value,workspace_id=request['workspace'])
        if not generation or generation['identity_digest']!=response['provenance']['response_receipt']['identity_digest']:
            raise ValueError('snapshot candidate came from another generation')
    for row in steps:
        child_request=row['request'];name=row['step'];base=name.split(':')[0]
        kinds={'initial':'proof-cycle','research':'lemma-bridge','formalize':'hypothesis-formalize','verify':'formal-search','refine':'parent-refine'}
        if (base not in kinds or child_request['operation']!=kinds[base] or row['body_hash']!=content_hash(child_request)
                or child_request['request_id']!=content_hash(['bounded-step',value['task_operation_id'],name])[7:]
                or child_request['arguments'].get('proof')!=value['proof_id'] or child_request['workspace']!=request['workspace']):
            raise ValueError('snapshot child request differs')
        if base in {'formalize','verify'}:
            ordinal=int(name.split(':')[1])
            if not 1<=ordinal<=len(chain):raise ValueError('snapshot dispatch lacks selected ordinal')
        if row['status']=='reserved' and any(row[k] is not None for k in ('search_used','replay_used','outcome')):
            raise ValueError('unsettled child contains a settled charge')
        binding=(row.get('execution_evidence') or {}).get('binding')
        if binding:
            run=service.view.node(binding['request']['run_id'])
            if run and run.fields.get('provider_binding_artifact'):
                if json.loads(_artifact(service,run.fields['provider_binding_artifact']))!=binding:
                    raise ValueError('snapshot search evidence conflicts with committed run')
    expected_accounts={status:{k:sum((r[k+'_used'] if status=='settled' else r[k+'_cap']) for r in steps if r['status']==status)
        for k in ('search','replay')} for status in ('settled','reserved')}
    if expected_accounts!=value['accounts']:raise ValueError('snapshot held or settled resource accounts differ')
    from .usage_audit import MAX_MS,validate_receipt
    audit=value['use_audit_account']
    if audit.get('invocation_cap')!=1 or audit.get('milliseconds_cap')!=MAX_MS:raise ValueError('snapshot audit allowance changed')
    status=audit.get('status')
    if status=='protected':expected=(0,MAX_MS,0)
    elif status=='started':expected=(1,MAX_MS,MAX_MS)
    elif status=='released':expected=(0,0,0)
    elif status=='completed':
        receipt=audit['receipt'];validate_receipt(receipt,receipt['request'])
        if receipt['task']!=value['task_operation_id']:raise ValueError('snapshot audit belongs to another task')
        expected=(1,0,receipt['charged_ms'])
    else:raise ValueError('unknown snapshot audit state')
    if (audit.get('invocations'),audit.get('reserved_ms'),audit.get('charged_ms'))!=expected:raise ValueError('snapshot audit reservation differs')
    protected=bool(chain) and not any(r['step']=='refine' for r in steps)
    protection={'search':policy['parent']['max_steps'] if protected else 0,'replay':policy['replay']['max_steps'] if protected else 0}
    return {'execution_settled':False,'protected_parent':protection,'next_action':'reconcile-original-operation','phase':value['phase'],
        'accounts':expected_accounts,'phase_counts':value['phase_counts'],'use_audit_account':value['use_audit_account']}
