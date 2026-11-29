"""Read-only acceptance checks for a bounded refinement experiment.

These checks report evidence, never admit or promote mathematical claims.
Operational completion, mathematical verification and live invention are
separate results. A failed search is a valid unverified experiment outcome.
"""
import hashlib
import json

from commit_gate.canon import content_hash
from .bounded_ledger import BoundedLedger
from .lemma_reuse import _artifact, _node, validate_binding
from .research_receipts import REJECTION_CODE, received_text, verified_local_settlement

PHASES = {'initial': ('proof-cycle','initial'), 'research': ('lemma-bridge',None),
    'formalize': ('hypothesis-formalize',None), 'verify': ('formal-search','candidate'),
    'refine': ('parent-refine','parent'), 'report': ('proof-audit',None)}


def verified_claim(service, proof, claim_id, *, declaration_id=None, run_id=None):
    claim=_node(service,claim_id,'Claim')
    if claim.fields.get('status')!='lean-verified':raise ValueError('claim is not Lean verified')
    for edge in service.view.edges_from(claim_id,'PROVED_BY'):
        cert=_node(service,edge.dst_id,'Certificate');fields=cert.fields
        if fields.get('status')!='replay-accepted':continue
        if run_id is not None and fields.get('producer_run_id') != run_id: continue
        if (not claim_id.startswith(proof+'/') or fields.get('protocol_version')!=2
                or fields.get('input_kind')!='source'):
            raise ValueError('verified claim lacks source-backed protocol-2 evidence')
        declarations=service.view.edges_from(cert.node_id,'CERTIFIES')
        if len(declarations)!=1:raise ValueError('certificate does not identify one declaration')
        declaration=_node(service,declarations[0].dst_id,'FormalDeclaration')
        if declaration_id is not None and declaration.node_id != declaration_id: continue
        if (declaration.fields.get('lean_source_artifact')!=fields['source_artifact_hash']
                or declaration.fields.get('lean_name')!=fields['source_declaration']):
            raise ValueError('verified declaration differs from certificate source')
        _artifact(service,fields['source_artifact_hash'])
        certificate=json.loads(_artifact(service,fields['artifact_hash']))
        manifest=json.loads(_artifact(service,fields['input_artifact_hash']))
        if (manifest.get('format')!='maths-ai-formal-input-v1'
                or certificate.get('format')!='maths-ai-accepted-certificate-v1'
                or manifest.get('kind')!='source' or manifest.get('source_artifact_hash')!=fields['source_artifact_hash']
                or manifest.get('environment_hash')!=fields['environment_hash']
                or manifest.get('input')!={'kind':'source','artifact_hash':fields['source_artifact_hash'],
                    'declaration':fields['source_declaration'],'starting_state':'binders-introduced'}
                or manifest.get('statement')!=certificate.get('statement')
                or manifest.get('native_target')!=certificate.get('native_target')):
            raise ValueError('certificate and admitted source input differ')
        # Creation retains the original JSON bytes. Alignment hashes the parsed
        # spec canonically, so insignificant JSON formatting may change its hash.
        spec_hash=content_hash(json.loads(_artifact(service,claim.fields['theorem_spec_artifact'])))
        aligned=[]
        for link in service.view.edges_to(declaration.node_id,'ALIGNS_DECLARATION'):
            alignment=_node(service,link.src_id,'Alignment')
            if not any(e.dst_id==claim_id for e in service.view.edges_from(alignment.node_id,'ALIGNS_CLAIM')):continue
            report=json.loads(_artifact(service,alignment.fields['report_artifact']))
            review=report.get('review') or {};criteria=review.get('criteria') or {}
            if (alignment.fields.get('verdict')=='aligned' and alignment.fields.get('lifecycle')=='reviewed'
                    and alignment.fields.get('source_hash')==fields['source_artifact_hash']
                    and alignment.fields.get('statement_hash')==claim.fields.get('literal_target_hash')
                    and report.get('source_hash')==fields['source_artifact_hash']
                    and report.get('environment_hash')==fields['environment_hash']
                    and report.get('spec_hash')==spec_hash
                    and review.get('verdict')=='aligned' and review.get('lifecycle')=='reviewed'
                    and criteria.get('relation')=='exact' and criteria.get('selected_definitions_match') is True
                    and criteria.get('implication_to_target_explicit') is True):aligned.append(alignment.node_id)
        if not aligned:raise ValueError('verified claim has no exact source-bound alignment')
        pins=service.view.edges_from(declaration.node_id,'PINNED_ENVIRONMENT')
        if len(pins)!=1 or _node(service,pins[0].dst_id,'Environment').fields.get('environment_hash')!=fields['environment_hash']:
            raise ValueError('verified declaration environment differs')
        for link in service.view.edges_from(cert.node_id,'REPLAYED_BY'):
            replay=_node(service,link.dst_id,'LeanReplay');r=replay.fields
            receipt=json.loads(_artifact(service,r['receipt_artifact']))
            cost=receipt.get('verification_cost') or {};audit=cost.get('axiom_audit') or {}
            if (not fields.get('actor') or not r.get('actor') or r['actor']==fields['actor']
                    or r.get('status')!='verified' or r.get('protocol_version')!=2 or r.get('sorry_detected') is not False
                    or r.get('certificate_id')!=cert.node_id or r.get('artifact_hash')!=fields['artifact_hash']
                    or r.get('run_id')!=fields['producer_run_id'] or receipt.get('status')!='verified'
                    or receipt.get('protocol_version')!=2 or receipt.get('run_id')!=fields['producer_run_id']
                    or receipt.get('certificate_hash')!=fields['artifact_hash']
                    or any(r.get(k)!=fields[k] or receipt.get(k)!=fields[k]
                        for k in ('environment_hash','source_artifact_hash','input_artifact_hash'))
                    or cost.get('session')!='fresh-native-compilation' or cost.get('sorry_detected') is not False
                    or audit.get('status')!='passed' or audit.get('exit_code')!=0
                    or audit.get('forbidden_axioms')!=[] or not isinstance(audit.get('source'),str)
                    or not audit['source'].strip()):
                raise ValueError('claim replay is missing, inconsistent or not independent')
            return {'claim_id':claim_id,'certificate_id':cert.node_id,'declaration_id':declaration.node_id,
                'replay_id':replay.node_id,'receipt_artifact':r['receipt_artifact'],'alignments':aligned,
                'environment_hash':fields['environment_hash'],'source_artifact_hash':fields['source_artifact_hash'],
                'certificate_hash':fields['artifact_hash'],'lean_name':declaration.fields['lean_name'],
                'native_source_hash':'sha256:'+hashlib.sha256(audit['source'].encode()).hexdigest()}
    raise ValueError('verified claim has no bound independent replay')


def budget_evidence(policy, steps):
    names=set();children=set();usage={'search':0,'replay':0}
    for row in steps:
        name=row['step']
        phase_name=name.split(':')[0] if policy.get('version')==2 else name
        if phase_name not in PHASES or name in names or row['child'] in children:
            raise ValueError('duplicate or unsupported bounded child')
        names.add(name);children.add(row['child']);phase=PHASES[phase_name][1]
        expected_search=policy[phase]['max_steps'] if phase else 0
        expected_replay=policy['replay']['max_steps'] if phase else 0
        if (row['search_cap'],row['replay_cap'])!=(expected_search,expected_replay):
            raise ValueError('bounded reservation differs from declared phase limits')
        if row['status'] not in {'reserved','settled'}:raise ValueError('unknown bounded reservation status')
        for kind in usage:
            used=row[kind+'_used'] if row['status']=='settled' else row[kind+'_cap']
            if type(used) is not int or not 0<=used<=row[kind+'_cap']:
                raise ValueError('invalid bounded resource accounting')
            usage[kind]+=used
    if (usage['search']>policy['total_search_steps'] or usage['replay']>policy['total_replay_steps']
            or len(names & {'initial','refine'})>policy['max_parent_attempts']
            or int('research' in names)>policy['max_research']):
        raise ValueError('cumulative refinement allowance exceeded')
    return {'usage':usage,'parent_attempts':len(names & {'initial','refine'}),
        'research_attempts':int('research' in names),'all_children_settled':all(r['status']=='settled' for r in steps)}


def assess_refinement(service, proof, operation, policy, *, live_generation=False):
    ledger=BoundedLedger(service.jobs);state=ledger.state(operation)
    if policy.get('version')==2:
        return assess_refinement_v2(service,proof,operation,policy,live_generation=live_generation)
    if not state or state['proof_id']!=proof or state['request']['policy']!=policy:
        raise ValueError('bounded run differs from experiment request')
    rows=[dict(row) for row in service.jobs.conn.execute('SELECT * FROM bounded_steps WHERE task=? ORDER BY rowid',(operation,))]
    accounting=budget_evidence(policy,rows)
    for row in rows:
        request=json.loads(row['request_body'])
        child=service.jobs.conn.execute('SELECT * FROM operations WHERE operation_id=?',(row['child'],)).fetchone()
        if (row['body_hash']!=content_hash(request) or request['operation']!=PHASES[row['step']][0]
                or request['request_id']!=content_hash(['bounded-step',operation,row['step']])[7:]
                or request['arguments'].get('proof')!=proof or request['workspace']!=service.workspace
                or child is None or child['request_id']!=request['request_id']
                or child['operation']!=request['operation'] or child['workspace']!=request['workspace']
                or child['body_hash']!=hashlib.sha256(json.dumps(request,sort_keys=True,separators=(',',':')).encode()).hexdigest()):
            raise ValueError('bounded child request or identity changed')
    verified={n.node_id:verified_claim(service,proof,n.node_id)
        for n in service.view.list_nodes(proof,'Claim') if n.fields.get('status')=='lean-verified'}
    outcome=state.get('outcome') or {};status=service._status(proof)
    if outcome.get('bounded_usage') is not None and outcome['bounded_usage']!=accounting['usage']:
        raise ValueError('final report differs from cumulative ledger accounting')
    settled=state['phase']=='completed' and accounting['all_children_settled'] and ledger.owner(proof) is None
    audit_ref=outcome.get('bounded_audit_artifact')
    if state['phase']=='completed':
        if not audit_ref or not ledger.step(operation,'report'):
            raise ValueError('completed bounded run lacks its committed audit report')
        audit=json.loads(_artifact(service,audit_ref))
        fields=('step','child','body_hash','search_cap','replay_cap','search_used','replay_used','status')
        expected_steps=[{key:row[key] for key in fields} for row in rows if row['step']!='report']
        if (audit.get('format')!='persistent-atp-bounded-refinement-v1'
                or audit.get('task_operation_id')!=operation or audit.get('proof_id')!=proof
                or audit.get('policy')!=policy or audit.get('usage')!=accounting['usage']
                or audit.get('steps')!=expected_steps or audit.get('selection')!=state.get('selection')
                or audit.get('reason')!=outcome.get('reason')
                or not any(e.dst_id==audit_ref for e in service.view.edges_from(proof+'/c-1','HAS_ARTIFACT'))):
            raise ValueError('committed bounded audit differs from its ledger')
        if (outcome.get('cycles_used')!=accounting['parent_attempts']
                or outcome.get('research_used')!=accounting['research_attempts']):
            raise ValueError('bounded attempt counts differ from the ledger')
    research=ledger.step(operation,'research')
    if research:
        research_state=service.jobs.research_state(research['child'])
        if 'response_receipt' in research_state:received_text(service,research['child'],research_state)
    if outcome.get('error_code')==REJECTION_CODE and not verified_local_settlement(service,operation,outcome):
        raise ValueError('local research refusal lacks receiver-owned settlement evidence')
    classification='completed-unverified';reuse=None
    if status['formal_verified']:
        parent=verified.get(proof+'/c-1')
        if parent is None:raise ValueError('verified target lacks its own replay chain')
        if ledger.step(operation,'refine'):
            selected=state.get('selection') or {};candidate=state['candidate_claim_id']
            if (candidate not in verified or not research
                    or selected.get('id') not in state['research_result']['hypothesis_ids']
                    or not any(e.dst_id==candidate for e in service.view.edges_from(selected['id'],'PROMOTED_TO'))
                    or not any(e.dst_id==candidate for e in service.view.edges_from(proof+'/c-1','DEPENDS_ON'))):
                raise ValueError('parent refinement lacks the selected verified mathematical candidate')
            hypothesis=_node(service,selected['id'],'SpeculativeHypothesis')
            if hypothesis.fields.get('candidate_kind')!='mathematical-claim':raise ValueError('procedural move was reused as a lemma')
            declaration=_node(service,parent['declaration_id'],'FormalDeclaration')
            ref=declaration.fields['lemma_reuse_artifact'];binding=json.loads(_artifact(service,ref))
            validate_binding(service,binding)
            audit_ref=outcome['lemma_use_audit_artifact'];audit=json.loads(_artifact(service,audit_ref))
            expected={'claim_id':proof+'/c-1','certificate_id':parent['certificate_id'],
                'certificate_hash':parent['certificate_hash'],'environment_hash':parent['environment_hash'],
                'source_artifact_hash':parent['source_artifact_hash'],'source_hash':parent['native_source_hash'],
                'lemma_binding_artifact':ref,'parent_name':parent['lean_name'],'lemma_name':binding['lean_name']}
            if (binding['claim_id']!=candidate or audit.get('used') is not True or audit.get('exit_code')!=0
                    or any(audit.get(k)!=v for k,v in expected.items())
                    or audit.get('audit_environment')!=binding.get('audit_environment')):
                raise ValueError('parent usage audit does not establish actual selected lemma use')
            reuse={'candidate_claim_id':candidate,'hypothesis_id':selected['id'],'binding_artifact':ref,
                'usage_audit_artifact':audit_ref};classification='verified-refinement'
        else:
            if any(row['step'] in {'research','formalize','verify'} for row in rows):
                raise ValueError('direct proof classification conflicts with refinement work')
            classification='direct-proof'
    return {'mathematical_outcome':classification,'formal_verified':status['formal_verified'],
        'live_refinement_verified':classification=='verified-refinement' and live_generation,
        'execution_settled':True if settled else None,'accounting':accounting,'verified_claims':verified,
        'reuse':reuse,'phase':state['phase'],'reason':outcome.get('reason')}


def assess_refinement_v2(service,proof,operation,policy,*,live_generation=False):
    from .fallback_evidence import validate_v2_report
    from .deployed_refinement import parent_use_audit
    ledger=BoundedLedger(service.jobs);state=ledger.state(operation);outcome=state.get('outcome') or {}
    if state.get('proof_id')!=proof or state['request']['policy']!=policy or state['phase']!='completed':
        raise ValueError('versioned refinement has not settled its original request')
    report=json.loads(_artifact(service,outcome['bounded_audit_artifact']))
    accounting=validate_v2_report(service,report)
    if (outcome.get('bounded_usage')!=accounting['usage'] or ledger.owner(proof) is not None
            or not any(e.dst_id==outcome['bounded_audit_artifact'] for e in service.view.edges_from(proof+'/c-1','HAS_ARTIFACT'))):
        raise ValueError('versioned settlement differs from retained authority')
    verified={n.node_id:verified_claim(service,proof,n.node_id) for n in service.view.list_nodes(proof,'Claim') if n.fields.get('status')=='lean-verified'}
    classification='completed-unverified';reuse=None
    if proof+'/c-1' in verified:
        parent=verified[proof+'/c-1'];declaration=_node(service,parent['declaration_id'],'FormalDeclaration')
        binding=declaration.fields.get('lemma_reuse_artifact')
        if binding:
            reuse=parent_use_audit(service,proof,parent,binding,outcome.get('lemma_use_audit_artifact'))
            attached=json.loads(_artifact(service,outcome['lemma_use_audit_artifact']))
            if attached.get('execution_receipt')!=accounting['use_audit'].get('receipt'):raise ValueError('parent audit differs from the task audit account')
            if accounting['use_audit'].get('receipt',{}).get('verdict')!='used':raise ValueError('versioned reuse lacks its positive executor receipt')
            classification='verified-refinement'
        else:classification='direct-proof'
    return {'mathematical_outcome':classification,'formal_verified':proof+'/c-1' in verified,
        'live_refinement_verified':classification=='verified-refinement' and live_generation,
        'execution_settled':True,'accounting':accounting,'verified_claims':verified,'reuse':reuse,'phase':state['phase'],'reason':outcome.get('reason')}
