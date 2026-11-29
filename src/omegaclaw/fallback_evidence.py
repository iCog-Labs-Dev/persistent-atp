"""Offline reconstruction of versioned candidate decisions and all three accounts."""
import hashlib
import json
from commit_gate.canon import content_hash
from .candidate_fallback import transition,phase_counts
from .lemma_reuse import _artifact, _node
from .usage_audit import MAX_MS


def validate_v2_report(service,report):
    from persistent_atp_client.models import refinement_policy_from_dict
    from .refinement_evidence import budget_evidence
    policy=report['policy'];refinement_policy_from_dict(policy)
    if policy.get('version')!=2 or report.get('format')!='persistent-atp-bounded-refinement-v2' or report.get('workflow_version')!=2:
        raise ValueError('invalid bounded version 2 report')
    steps=report['steps'];accounting=budget_evidence(policy,steps)
    if report.get('usage')!=accounting['usage']:raise ValueError('versioned usage differs from phase accounts')
    by_name={row['step']:row for row in steps};chain=report.get('candidate_chain',[])
    if len(chain)>policy['max_candidate_ordinals']:raise ValueError('candidate ordinal allowance exceeded')
    research=by_name.get('research');generations=report.get('research_generations')
    if type(generations) is not int or not 0<=generations<=policy['max_research'] or generations>int(research is not None):
        raise ValueError('task-wide research generation count differs')
    generation=report.get('research_generation')
    if (generations==1 and (not generation or generation.get('task')!=report['task_operation_id'] or generation.get('child')!=research['child'])
            or generations==0 and generation is not None):raise ValueError('task-wide generation claim differs from original operation')
    if report.get('phase_counts')!=phase_counts(steps,chain,generations):raise ValueError('candidate and independent replay counts differ from retained dispatches')
    seen=set();response=None;prior=None
    for row in steps:
        request=row.get('request') or {}
        if (row.get('body_hash')!=content_hash(request)
                or request.get('request_id')!=content_hash(['bounded-step',report['task_operation_id'],row['step']])[7:]
                or request.get('arguments',{}).get('proof')!=report['proof_id']):
            raise ValueError('versioned dispatch identity differs from its immutable body')
    for row in steps:
        phase=row['step'].split(':')[0]
        expected_kind={'initial':'proof-cycle','research':'lemma-bridge','formalize':'hypothesis-formalize','verify':'formal-search','refine':'parent-refine'}[phase]
        if row['request']['operation']!=expected_kind:raise ValueError('candidate child operation kind differs')
        if phase not in {'initial','verify','refine'}:continue
        evidence=row.get('execution_evidence') or {}
        binding=evidence.get('binding')
        if binding is None:
            if row['search_used'] or row['replay_used']:raise ValueError('charged formal work lacks original execution evidence')
            continue
        outcome=row.get('outcome') or {};run=_node(service,outcome['run_id'],'FormalRun')
        if json.loads(_artifact(service,run.fields['provider_binding_artifact']))!=binding:
            raise ValueError('phase execution evidence differs from committed run')
        snapshot=binding['snapshot'];request=binding['request']
        if (snapshot['request_digest']!=content_hash(request) or request['run_id']!=run.node_id
                or snapshot.get('result')!=json.loads(_artifact(service,run.fields['provider_result_artifact']))):
            raise ValueError('phase request or result binding differs')
        cost=snapshot['budget'];used=cost.get('consumed_steps') if cost.get('consumed_steps_exact') is True else row['search_cap']
        if row['search_used']!=used:raise ValueError('phase charged search cost differs from native evidence')
        receipt=evidence.get('receipt')
        if receipt:
            used=receipt.get('verification_cost',{}).get('tactic_steps')
            if row['replay_used']!=(used if type(used) is int else row['replay_cap']):raise ValueError('phase replay charge differs')
            req=evidence.get('replay_request');operation=evidence.get('replay_operation')
            if not req or not operation or operation.get('receipt')!=receipt or operation.get('request')!=req or operation.get('status')!='completed':
                raise ValueError('phase replay lacks bound terminal receipt')
            if (operation.get('replay_id')!=content_hash(req) or req.get('budget')!=policy['replay']
                    or any(receipt.get(k)!=req.get(k) for k in ('run_id','certificate_hash','source_artifact_hash','input_artifact_hash','environment_hash'))):
                raise ValueError('phase replay request identity differs')
        elif row['replay_used']!=0:raise ValueError('unstarted replay cannot carry incurred cost')
    last_dispatch_index = -1
    dispatch_index = {row['step']: index for index, row in enumerate(steps)}
    for ordinal,entry in enumerate(chain,1):
        selection=entry['selection'];identity=selection['id']
        if (type(entry['ordinal']) is not int or type(selection['ordinal']) is not int
                or entry['ordinal']!=ordinal or selection['ordinal']!=ordinal or identity in seen
                or not research or not isinstance(selection.get('response_digest'),str)):
            raise ValueError('candidate ordinal or source response binding differs')
        if ordinal > 1 and prior != 'fallback':
            raise ValueError('candidate selection requires a fallback decision from its immediate predecessor')
        prior = None
        if response is None:response=selection['response_digest']
        if response!=selection['response_digest']:raise ValueError('candidate fallback changed research response')
        node=_node(service,identity,'SpeculativeHypothesis')
        if dict(node.fields)!=selection['fields'] or node.fields.get('result_artifact')!=response:
            raise ValueError('selected candidate fields differ from committed evidence')
        research_body=json.loads(_artifact(service,response))
        receipt=(research_body.get('provenance') or {}).get('response_receipt') or {}
        if (research_body.get('operation_id')!=research['child'] or receipt.get('operation_id')!=research['child']
                or research_body.get('proof_id')!=report['proof_id']):
            raise ValueError('fallback candidate belongs to another research operation')
        if generation is None or generation.get('identity_digest')!=receipt.get('identity_digest'):raise ValueError('research response differs from task-wide generation claim')
        # Use the same receipt/request-byte validator as strict live qualification.
        from .deployed_refinement import research_provenance
        research_provenance(service,research_body,node,bounded_report=report,
            workspace_id=research['request']['workspace'])
        from .research_runtime import ResearchWorkflow
        expected_order=ResearchWorkflow._hypothesis_ids(report['proof_id'],research['child'],research_body['candidates'])
        if selection.get('ordered_candidates')!=expected_order:raise ValueError('screening omitted a committed suggestion')
        rows=selection.get('eligibility') or []
        if selection.get('ordered_candidates')!=[r['id'] for r in rows] or len({r['id'] for r in rows})!=len(rows):
            raise ValueError('candidate order or eligibility screening changed')
        # Derive eligibility independently from the retained committed suggestions.
        from .candidates import formalization_spec
        statements=set();eligible=[]
        for row in rows:
            candidate=_node(service,row['id'],'SpeculativeHypothesis');fields=dict(candidate.fields)
            if fields!=row['fields'] or fields.get('result_artifact')!=response:raise ValueError('screening source differs')
            reason=None
            try:
                if formalization_spec(fields) is None:reason='procedural research move'
            except (ValueError,KeyError):reason='incomplete mathematical specification'
            statement=' '.join(fields.get('statement','').split())
            if statement in statements:reason='duplicate candidate'
            statements.add(statement)
            if row.get('eligible')!=(reason is None) or row.get('reason')!=reason:raise ValueError('eligibility verdict changed')
            if reason is None and row['id'] not in seen:eligible.append(row['id'])
        if not eligible or eligible[0]!=identity:raise ValueError('candidate order selection rule violated')
        seen.add(identity);decisions=entry['decisions'];phases=[]
        settled_phases = [row['step'].split(':')[0] for row in steps
                          if row['step'] in {f'formalize:{ordinal}', f'verify:{ordinal}'}
                          and row['status'] == 'settled']
        if [decision['phase'] for decision in decisions] != settled_phases:
            raise ValueError('settled candidate phases must match their recorded decisions')
        for decision in decisions:
            e=decision['evidence'];phase=decision['phase'];name=f'{phase}:{ordinal}';step=by_name.get(name)
            if phase not in {'formalize','verify'} or phase in phases or not step or step['status']!='settled':
                raise ValueError('candidate decision phase or settlement differs')
            if dispatch_index[name] <= last_dispatch_index:
                raise ValueError('candidate dispatches do not follow ordinal and phase order')
            last_dispatch_index = dispatch_index[name]
            phases.append(phase)
            if (e.get('child')!=step['child'] or e.get('request')!=step['request'] or e.get('body_hash')!=step['body_hash']
                    or e.get('outcome')!=step.get('outcome') or e.get('phase')!=phase):raise ValueError('candidate outcome differs from reserved child')
            stop_reason = e.get('task_stop')
            if e.get('settled') is not True:
                raise ValueError('candidate decision lacks settled phase evidence')
            if stop_reason is not None and (stop_reason not in {'TASK_CANCELLED', 'TASK_DEADLINE_REACHED'}
                    or stop_reason != report['reason'] or ordinal != len(chain) or decision is not decisions[-1]):
                raise ValueError('candidate stop differs from terminal task outcome')
            if phase=='formalize':
                if e['request']['arguments'].get('hypothesis')!=identity:raise ValueError('formalization belongs to another candidate')
                if e['outcome'].get('formalization_ready') is not True and 'intake_report' not in e and not stop_reason:
                    raise ValueError('candidate refusal has no committed review or clarification')
                if 'intake_report' in e:
                    if e['outcome'].get('report_artifact') != e['intake_report_artifact']:
                        raise ValueError('candidate review differs from its settled phase')
                    raw=bytes.fromhex(e['intake_report_hex'])
                    if ('sha256:'+hashlib.sha256(raw).hexdigest()!=e['intake_report_artifact'] or json.loads(raw)!=e['intake_report']):
                        raise ValueError('formalization review bytes differ')
                    if _artifact(service,e['intake_report_artifact'])!=raw:raise ValueError('formalization report differs from export')
                    claim=e['outcome'].get('claim_id')
                    if e['outcome'].get('error_code')=='FORMALIZATION_NEEDS_CLARIFICATION' and (e['intake_report'].get('claim_id')!=claim or e['intake_report'].get('operation_id')!=step['child']):
                        raise ValueError('candidate clarification belongs to another operation')
            elif not (stop_reason and not e['outcome'].get('run_id')):
                formalization = by_name.get(f'formalize:{ordinal}') or {}
                if e['request']['arguments'].get('claim') != (formalization.get('outcome') or {}).get('claim_id'):
                    raise ValueError('candidate search differs from the formalized claim')
                execution = step.get('execution_evidence') or {}
                if any(e.get(key) != execution.get(source) for key, source in (
                        ('replay_receipt', 'receipt'), ('replay_request', 'replay_request'),
                        ('replay_operation', 'replay_operation'))):
                    raise ValueError('decision replay evidence differs from settled execution')
                run=_node(service,e['outcome']['run_id'],'FormalRun')
                binding=json.loads(_artifact(service,run.fields['provider_binding_artifact']))
                if binding!=e.get('provider_binding') or binding['request']['claim_id']!=e['request']['arguments']['claim']:
                    raise ValueError('search outcome belongs to another candidate')
                snapshot=binding['snapshot'];result=snapshot.get('result') or {}
                if result.get('disposition') not in {'stagnated','budget-exhausted','proved-pending-replay','counterexample','cancelled','invalid-request'}:
                    raise ValueError('candidate search is nonterminal')
                disposition = e['outcome'].get('mathematical_disposition')
                if disposition != result['disposition'] and not (
                        disposition == 'lean-verified' and result['disposition'] == 'proved-pending-replay'
                        and (execution.get('receipt') or {}).get('status') == 'verified'):
                    raise ValueError('candidate disposition differs from its native result')
                if e['outcome'].get('budget')!=snapshot.get('budget'):raise ValueError('search cost report differs')
                cost=snapshot['budget'];used=cost.get('consumed_steps') if cost.get('consumed_steps_exact') is True else step['search_cap']
                if step['search_used']!=used:raise ValueError('candidate search charged cost changed')
                receipt=e.get('replay_receipt')
                if receipt:
                    req=e.get('replay_request');operation=e.get('replay_operation')
                    if not req or not operation or operation.get('status')!='completed' or operation.get('request')!=req or operation.get('receipt')!=receipt:
                        raise ValueError('candidate replay lacks original terminal operation')
                    if (req.get('run_id')!=run.node_id or operation.get('replay_id')!=content_hash(req)
                            or any(receipt.get(k)!=req.get(k) for k in ('run_id','certificate_hash','source_artifact_hash','input_artifact_hash','environment_hash'))
                            or req.get('budget')!=policy['replay']):raise ValueError('candidate replay binding or allowance changed')
                    used=receipt.get('verification_cost',{}).get('tactic_steps')
                    if step['replay_used']!=(used if type(used) is int else step['replay_cap']):raise ValueError('replay charged cost changed')
                elif step['replay_used']!=0:raise ValueError('unstarted replay has a charged cost')
            action,reason=transition(e)
            if (decision.get('decision'),decision.get('outcome_class'))!=(action,reason):raise ValueError('candidate fallback decision contradicts retained verdict')
            prefix=steps[:steps.index(step)+1]
            usage={kind:sum(r[kind+'_used'] if r['status']=='settled' else r[kind+'_cap'] for r in prefix) for kind in ('search','replay')}
            if decision.get('budget_snapshot')!=usage:raise ValueError('candidate decision budget snapshot differs')
            prior=action
        if len(phases)>1 and decisions[0]['decision']!='verify':raise ValueError('search followed a refused formalization')
        if phases and phases[0]!='formalize' or len(phases)>1 and phases!=['formalize','verify']:
            raise ValueError('candidate phase order changed')
        # Protection is checked at selection, before this ordinal performs work.
        prefix=steps[:next((i for i,r in enumerate(steps) if r['step']==f'formalize:{ordinal}'),len(steps))]
        used={k:sum(r[k+'_used'] if r['status']=='settled' else r[k+'_cap'] for r in prefix) for k in ('search','replay')}
        if (used['search']+policy['candidate']['max_steps']+policy['parent']['max_steps']>policy['total_search_steps']
                or used['replay']+2*policy['replay']['max_steps']>policy['total_replay_steps']):raise ValueError('candidate consumed protected parent allowance')
    allowed={'initial','research','refine'}|{f'{p}:{i}' for i in range(1,len(chain)+1) for p in ('formalize','verify')}
    if any(row['step'] not in allowed for row in steps):raise ValueError('dispatch has no allocated candidate ordinal')
    if chain and 'refine' not in by_name and report.get('reason') not in {'TASK_CANCELLED','TASK_DEADLINE_REACHED'}:
        if prior=='stop':
            if report['reason']!=chain[-1]['decisions'][-1]['outcome_class']:raise ValueError('terminal stop reason contradicts its verdict')
        elif prior=='fallback':
            if len(chain)>=policy['max_candidate_ordinals']:expected='CANDIDATE_ORDINAL_LIMIT_REACHED'
            else:
                remaining=[r for r in chain[-1]['selection']['eligibility'] if r['eligible'] and r['id'] not in seen]
                if not remaining:expected='NO_ELIGIBLE_CANDIDATE'
                elif (accounting['usage']['search']+policy['candidate']['max_steps']+policy['parent']['max_steps']>policy['total_search_steps']
                        or accounting['usage']['replay']+2*policy['replay']['max_steps']>policy['total_replay_steps']):expected='PROTECTED_PARENT_ALLOWANCE_REQUIRED'
                else:raise ValueError('settled candidate fallback was stopped without a limiting reason')
            if report['reason']!=expected:raise ValueError('terminal fallback limiting reason differs')
    if 'refine' in by_name and prior!='refine':raise ValueError('parent dispatch preceded verified child decision')
    audit = _validate_audit_account(service, report, by_name.get('refine'))
    return {**accounting,'selected_ordinals':len(chain),'research_generations':generations,'use_audit':audit}


def _validate_audit_account(service, report, parent_step):
    from .usage_audit import validate_attached_audit

    account = report.get('use_audit_account') or {}
    counts = ('invocation_cap', 'milliseconds_cap', 'invocations', 'reserved_ms', 'charged_ms')
    if (any(type(account.get(key)) is not int for key in counts)
            or account['invocation_cap'] != 1 or account['milliseconds_cap'] != MAX_MS
            or account['reserved_ms'] != 0):
        raise ValueError('invalid settled parent audit allowance')

    parent = (parent_step or {}).get('outcome') or {}
    audit_ref = parent.get('lemma_use_audit_artifact')
    if audit_ref != (report.get('parent_result') or {}).get('lemma_use_audit_artifact'):
        raise ValueError('parent actual-use attachment differs from its settled phase')

    proof = report['proof_id']
    task = report['task_operation_id']
    edge_ids = {f'{proof}/bounded-lemma-audit-{content_hash(task)[7:]}'}
    if parent_step:
        edge_ids.add(f"{proof}/lemma-use-{parent_step['child']}")
    committed = {edge.dst_id for edge in service.view.edges_from(proof + '/c-1', 'HAS_ARTIFACT')
                 if edge.edge_id in edge_ids}
    if committed != ({audit_ref} if audit_ref else set()):
        raise ValueError('settled parent audit differs from its committed attachment')

    timing = ('elapsed_ms', 'timing_estimated', 'deadline_overrun_ms')
    if account.get('status') == 'released':
        if (audit_ref or 'receipt' in account or any(key in account for key in timing)
                or account['invocations'] or account['charged_ms']):
            raise ValueError('released parent audit account carries execution evidence or cost')
        return account
    if account.get('status') != 'completed' or not audit_ref:
        raise ValueError('completed parent audit requires its executor attachment')
    attached = json.loads(_artifact(service, audit_ref))
    receipt = validate_attached_audit(attached, task=report['task_operation_id'])
    if (receipt != account.get('receipt') or account['invocations'] != 1
            or receipt['request'].get('parent_operation') != parent_step['child']
            or receipt['request'].get('run_id') != parent.get('run_id')
            or any(key not in account or type(account[key]) is not type(receipt[key])
                   or account[key] != receipt[key] for key in (*timing, 'charged_ms', 'request_hash'))):
        raise ValueError('parent audit account differs from its attached executor receipt')
    if receipt['verdict'] == 'timeout' and (
            parent.get('reason') != 'PARENT_USE_AUDIT_TIMEOUT'
            or report['reason'] not in {'PARENT_USE_AUDIT_TIMEOUT', 'TASK_CANCELLED', 'TASK_DEADLINE_REACHED'}):
        raise ValueError('parent use outcome contradicts its timeout receipt')
    return account
