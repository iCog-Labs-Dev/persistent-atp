"""Live Omega proof acceptance on an exact committed source archive.

Uses an operator-provisioned provider, PostgreSQL and native MORK. There are no
candidate, tactic, alignment-verdict or model-replacement inputs. The sole task
is supplied as a validated specification through the real WebSocket/SDK path;
all other proof access is read-only evidence collection. Run via
``python -m omegaclaw.refinement_probe``.
"""
from __future__ import annotations
import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tarfile
import threading
import time
import uuid

from commit_gate.canon import canonical_json
from persistent_atp_client.codecs import to_dict
from .export import check_export
from .playground import Docker, Session, MEMORY, free_port, provider_model
from .playground_atp import ReceiverHost
from .refinement_evidence import assess_refinement
from .service import OperationService
from .specification import validate_spec
from .probe_inputs import (EXPECTATIONS, RESTARTS, exit_code, expectation_result, final_reply,
    normalise_policy, read_json, scenario, snapshot_spec, task_request)

BASE_IMAGE='singularitynet/omega@sha256:a258d30a92b58b8b4bc104605ee57f20b2c2527b2a9ac3532186057098619f3b'


def now():return datetime.now(timezone.utc).isoformat()
def digest(raw):return 'sha256:'+hashlib.sha256(raw).hexdigest()


def source_archive(root, output):
    root=Path(root);output=Path(output)
    if subprocess.run(['git','diff','--quiet','HEAD'],cwd=root).returncode:
        raise ValueError('commit tracked changes before running a source-pinned experiment')
    commit=subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip()
    raw=subprocess.check_output(['git','archive',commit],cwd=root)
    source=output/'source';source.mkdir()
    hashes={}
    with tarfile.open(fileobj=io.BytesIO(raw)) as archive:
        for member in archive:
            name=Path(member.name)
            if name.is_absolute() or '..' in name.parts or not (member.isfile() or member.isdir()):
                raise ValueError('source archive contains an unsupported path or link')
            target=source/name
            if member.isdir():target.mkdir(parents=True,exist_ok=True);continue
            target.parent.mkdir(parents=True,exist_ok=True)
            content=archive.extractfile(member).read();target.write_bytes(content);target.chmod(member.mode)
            hashes[member.name]=digest(content)
    return {'commit':commit,'archive_hash':digest(raw),'files':hashes}


def preflight(host):
    service=host.service
    if (service.formal.config.mode!='real' or service.intake.config.imports!=('Init','Mathlib')
            or service.intake.config.lemma_reuse=='disabled'):
        raise ValueError('live probe requires real Mathlib search and enabled verified reuse')
    selected=service.formal.deployment(service.formal.client())
    profile=service.formal.reuse_profile(deployment=selected)
    if profile is None:raise ValueError('live probe requires a pinned Mathlib audit profile')
    if service.intake.config.imports!=tuple(profile['imports']):
        raise ValueError('intake imports differ from the trusted audit profile')
    # A real HTTP client is mandatory here. Normal application tests can still
    # inject controlled clients through their own fixtures, outside this runner.
    from alignment.llm_client import HTTPLLMClient
    client=service.intake.config.llm()
    if type(client) is not HTTPLLMClient:raise ValueError('live probe refuses a controlled model client')
    from urllib.parse import urlsplit
    endpoint=urlsplit(client.endpoint_url)
    if endpoint.scheme!='https' or endpoint.hostname in {'localhost','127.0.0.1','::1'}:
        raise ValueError('live model endpoint must be a non-loopback HTTPS service')
    import asyncio
    end=time.monotonic()+45
    while time.monotonic()<end:
        caps=asyncio.run(host.receiver.capabilities('2.4'))
        if {'bounded-refine','lemma-bridge'}<=caps.actions and caps.backend_mode=='real' and caps.independent_replay:
            return {'deployment':selected[2],'profile_artifact':digest(canonical_json(profile)),
                'capabilities':to_dict(caps),'worker_provider':service.intake.config.provider,
                'worker_model':client.model,'worker_endpoint_host':endpoint.hostname}
        time.sleep(.1)
    raise ValueError('receiver did not advertise ready SDK 2.4 bounded Mathlib refinement')


def proof_snapshot(service, proof, output):
    with service.lock:
        service.catch_up(proof)
        nodes=[{'id':n.node_id,'label':n.label,'fields':dict(n.fields)} for n in service.view.list_nodes(proof)]
        refs=service._artifact_pointers(proof);directory=output/'artifacts';directory.mkdir(exist_ok=True)
        for ref in refs:
            raw=service.artifacts.get(ref)
            if digest(raw)!=ref:raise ValueError('evidence artifact content address changed')
            (directory/ref[7:]).write_bytes(raw)
        audit=service._audit(proof)
        if audit['audit_status']!='ok':raise ValueError('proof journal/artifact audit failed')
        exported=service._export(proof,'default');raw=service.artifacts.get(exported['export_artifact'])
        (output/'proof-export.json').write_bytes(raw);check_export(raw)
        jobs=[]
        for row in service.jobs.conn.execute('SELECT * FROM operations'):
            value=dict(row)
            for key in value:
                if key.endswith('_json') and value[key]:value[key]=json.loads(value[key])
            jobs.append(value)
        return {'status':service._status(proof),'nodes':nodes,'workers':jobs,
            'spec':json.loads(service.artifacts.get(service.view.node(proof+'/c-1').fields['theorem_spec_artifact'])),
            'spec_artifact':service.view.node(proof+'/c-1').fields['theorem_spec_artifact'],
            'journal':service.store.read_events(proof),'chain':service.store.read_chain(proof),
            'artifact_pointers':refs,'export_artifact':exported['export_artifact'],
            'lease_events':service.store.read_lease_events(proof)}


def cache(runner):return json.loads(runner.read(MEMORY+'/persistent_atp/workflow.json') or '{}')


def original_task(data):
    tasks=data.get('tasks',{})
    if len(tasks)!=1:raise ValueError('experiment must contain exactly one managed task')
    return next(iter(tasks.items()))


def restart_binding(before, after):
    identity,old=original_task(before);other,new=original_task(after)
    if identity!=other or any(old.get(key)!=new.get(key) for key in ('request','created_at','deadline','proof_id')):
        raise ValueError('coordinator restart changed the task identity, limits or deadline')
    for key,intent in before.get('intents',{}).items():
        current=after.get('intents',{}).get(key)
        if (current is None or any(intent.get(k)!=current.get(k) for k in ('id','kind','request','fingerprint'))
                or intent.get('ref') is not None and intent['ref']!=current.get('ref')):
            raise ValueError('coordinator restart replaced an original request or operation')
    return {'task_id':identity,'request_and_deadline_preserved':True,'original_operation_refs_preserved':True}


def completion_checks(spec,task,managed,operations,public,snapshot,evidence,final,options,restarted):
    """Compare the delivered result with the supplied theorem and owned evidence."""
    status=snapshot['status'];proof=status['proof_id']
    preview=final.get('literal_target')
    if final.get('literal_target_incomplete') is False:
        target_matches=preview==spec['theorem']
    elif final.get('literal_target_incomplete') is True:
        target_matches=(isinstance(preview,str) and bool(preview) and spec['theorem'].startswith(preview)
            and (final.get('target_artifact') or {}).get('hash')==snapshot['spec_artifact'])
    else:target_matches=False
    audits=[]
    for name,kind in (('audit','proof-audit'),('export','proof-export')):
        rows=[row for row in operations if row['body']['action']['kind']==kind]
        rendered=final.get(name) or {};ref=(final.get('operations') or {}).get(name) or {}
        audits.append(len(rows)==1 and rows[0]['lifecycle']=='succeeded'
            and ref.get('operation_id')==rows[0]['operation_id']
            and rendered.get('audit_status')=='ok' and rendered.get('revision')==status['revision']
            and rendered.get('event_hash')==status['event_hash'])
    return {
        'one_proof_creation':sum(row['body']['action']['kind']=='proof-create' for row in operations)==1,
        'bounded_contract_24':public['body']['contract_version']=='2.4',
        'request_preserved':managed.get('request')==task,
        'theorem_spec_preserved':snapshot['spec']==spec,
        'literal_target_preserved':status['literal_target']==spec['theorem'] and target_matches,
        'terminal_task_acknowledged':managed['phase']=='done',
        'restart_scenario_met':options['restart']=='none' or restarted,
        'final_status_matches':final.get('proof_id')==proof and final.get('formal_verified') is evidence['formal_verified'],
        'coordinator_audit_and_export_match':all(audits)
            and (final.get('export') or {}).get('export_artifact')==snapshot['export_artifact']
            and final.get('evidence_matches_status') is True,
        'settlement_matches':(public.get('result') or {}).get('execution_settled') is evidence['execution_settled']
            and final.get('execution_settled') is evidence['execution_settled']
            and final.get('execution_may_continue') is (evidence['execution_settled'] is not True),
    }


def recover(output):
    expected=json.loads((output/'recovery-input.json').read_text())
    service=OperationService(expected['root'],workspace=expected['workspace'],profile='production')
    try:
        proof=expected['proof_id'];status=service._status(proof)
        claims={n.node_id:dict(n.fields) for n in service.view.list_nodes(proof,'Claim')}
        checks={'revision_unchanged':status['revision']==expected['revision'],
            'claims_unchanged':claims==expected['claims'],'journal_valid':service.store.verify_chain(proof)==expected['revision'],
            'projection_caught_up':status['projection_lag']==0,
            'artifacts_valid':all(digest(service.artifacts.get(ref))==ref for ref in expected['artifacts'])}
        (output/'fresh-receiver-recovery.json').write_bytes(canonical_json(checks))
        return 0 if all(checks.values()) else 1
    finally:service.close()


def execute(output):
    config=json.loads((output/'probe-config.json').read_text())
    provenance=json.loads((output/'provenance.json').read_text())
    source=output/'source'
    if Path(__file__).resolve()!=source/'src/omegaclaw/refinement_probe.py':
        raise ValueError('probe execution escaped its committed source archive')
    spec=snapshot_spec(output,config);options=scenario(**config['scenario'])
    task_request(spec,'reference',config['timeout'],policy=config['policy'])
    report={'started_at':now(),'source':provenance,'target':spec['theorem'],
        'spec_input':config['spec_input'],'scenario':options,'research_mode':'unassisted-live-models',
        'events':[],'reply':None,'restart':{'requested':options['restart'],'exercised':False,
            'scope':'Omega coordinator only; receiver/provider continue original work'},
        'mathematical_outcome':None,'operational_passed':False}
    host=runner=session=None;error=None;guard=threading.RLock()
    secrets=[os.environ.get(key,'') for key in ('DEEPSEEK_API_KEY','ASIONE_API_KEY','OPENAI_API_KEY',
        'PERSISTENT_ATP_OMEGA_TOKEN','PERSISTENT_ATP_FORMAL_TOKEN')]
    def save(name,value):
        text=json.dumps(value,indent=2,ensure_ascii=False,default=str)
        for secret in secrets:
            if secret:text=text.replace(secret,'[REDACTED]')
        path=output/name;temporary=path.with_name(path.name+'.tmp');temporary.write_text(text);temporary.replace(path)
    def event(name,**fields):
        with guard:
            item={'at':now(),'event':name,**fields};report['events'].append(item)
            print(json.dumps(item),flush=True);save('report.json',report)
    try:
        for name,expected in provenance['files'].items():
            if digest((source/name).read_bytes())!=expected:raise ValueError('archived source changed before execution')
        os.environ['PERSISTENT_ATP_REUSE_ENVIRONMENT']=config['profile']
        from .reuse_environment import load_profile
        profile=load_profile(config['profile']);os.environ['PERSISTENT_ATP_REUSE_LEAN']=profile['lean']
        os.environ['PERSISTENT_ATP_INTAKE_IMPORTS']=','.join(profile['imports'])
        os.environ.setdefault('PERSISTENT_ATP_INTAKE_LEMMA_REUSE','simp-prefix')
        host=ReceiverHost(config['receiver_config'],output,{'spec':{}},intake=True);secrets.append(host.token)
        if host.service.store.proof_ids() or host.operations():raise ValueError('live probe requires an empty isolated receiver root')
        report['preflight']=preflight(host);event('bounded_mathlib_ready')
        run_id=output.name.lower();runner=Docker('persistent-atp-omega:'+run_id,config['provider'],
            provider_model(config['provider']),output,run_id,free_port(),atp=host.environment)
        runner.build(config['omega_source'],BASE_IMAGE);report.update(image=runner.image,base_image=BASE_IMAGE,
            container=runner.name,volume=runner.volume)
        session=Session(runner.ws_port,event);runner.start();session.wait(180);session.ping()
        task=task_request(spec,host.workspace,config['timeout'],policy=config['policy']);report['task_request']=task
        frame={'type':'user_message','seq':1,'text':spec['theorem'],'persistent_atp_task':task};save('input-frame.json',frame)
        with session.lock:
            session.sequence=1;session.pending=frame;session.ws.send(json.dumps(frame))
        event('task_submitted');end=time.monotonic()+config['timeout']+90;restarted=False;observed={}
        while time.monotonic()<end:
            operations=host.operations()
            for row in operations:
                value=(row['lifecycle'],row['observation_version'])
                if observed.get(row['operation_id'])!=value:
                    observed[row['operation_id']]=value
                    event('operation_observed',kind=row['body']['action']['kind'],operation_id=row['operation_id'],
                        request_id=row['request_id'],lifecycle=row['lifecycle'])
            active=[r for r in operations if r['body']['action']['kind']=='bounded-refine' and r['lifecycle']=='running']
            if options['restart']=='inflight' and active and not restarted:
                before=cache(runner)
                if len(before.get('tasks',{}))==1 and any((i.get('ref') or {}).get('operation_id')==active[0]['operation_id']
                        for i in before.get('intents',{}).values()):
                    connection=session.connections;event('coordinator_restart_started',operation_id=active[0]['operation_id'])
                    runner.call('restart',runner.name,timeout=60);session.wait(120,after=connection);session.ping()
                    after=cache(runner);save('workflow-before-restart.json',before);save('workflow-after-restart.json',after)
                    report['restart'].update(restart_binding(before,after),reconnected=True,exercised=True,
                        bounded_operation_id=active[0]['operation_id'],observed_inflight=True)
                    restarted=True;event('coordinator_reconnected')
            try:reply=session.replies.get(timeout=.5)
            except queue.Empty:continue
            final=final_reply(reply['text'],task['reply_prefix'])
            if final is not None:
                report['reply']=reply
                with session.lock:session.pending=None
                break
        if report['reply'] is None:raise ValueError('no correlated terminal reply within the fixed observation window')
        event('final_reply_observed',client_seq=report['reply']['client_seq'])
        for _ in range(30):
            state=cache(runner)
            if original_task(state)[1]['phase']=='done':break
            time.sleep(.2)
        save('workflow-cache.json',state);save('frames.json',session.frames)
        identity,managed=original_task(state);operations=host.operations();save('public-operations.json',operations)
        roots=[row for row in operations if row['body']['action']['kind']=='bounded-refine']
        if len(roots)!=1:raise ValueError('live task must retain exactly one public bounded operation')
        public=roots[0]
        with host.service.lock:
            job=host.service.jobs.conn.execute('SELECT * FROM operations WHERE request_id=? AND workspace=?',
                (public['request_id'],host.workspace)).fetchone()
            if job is None:raise ValueError('public bounded operation has no matching private admission')
            proof=public['body']['action']['proof_id']
            evidence=assess_refinement(host.service,proof,job['operation_id'],task['refinement_budget'],live_generation=True)
        snapshot=proof_snapshot(host.service,proof,output);save('proof-evidence.json',snapshot)
        checks=completion_checks(spec,task,managed,operations,public,snapshot,evidence,final,options,restarted)
        expected={'root':str(host.root),'workspace':host.workspace,'proof_id':proof,'revision':snapshot['status']['revision'],
            'claims':{n['id']:n['fields'] for n in snapshot['nodes'] if n['label']=='Claim'},'artifacts':snapshot['artifact_pointers']}
        save('recovery-input.json',expected);report.update(evidence,checks=checks,
            expectation=expectation_result(evidence,options),final_report=final)
        save('container-log.json',{'text':runner.logs()})
        save('history.json',{'text':runner.read(MEMORY+'/history.metta')})
        runner.remove();host.close();host=None
        result=subprocess.run([sys.executable,'-m','omegaclaw.refinement_probe','recover',str(output)],
            capture_output=True,text=True,timeout=90)
        if result.returncode:raise ValueError('fresh receiver process failed recovery checks')
        report['fresh_receiver_recovery']=json.loads((output/'fresh-receiver-recovery.json').read_text())
        report['operational_passed']=all(checks.values()) and all(report['fresh_receiver_recovery'].values())
        event('evidence_collected',outcome=evidence['mathematical_outcome'],settled=evidence['execution_settled'])
    except Exception as exc:
        error=type(exc).__name__+': '+str(exc);report['error']=error;event('probe_failed',detail=error)
    finally:
        cleanup=[]
        if runner and runner.owned:
            try:
                save('container-log.json',{'text':runner.logs()})
                save('workflow-cleanup.json',cache(runner))
            except Exception as exc:cleanup.append('collection: '+str(exc))
            try:runner.remove()
            except Exception as exc:cleanup.append('container: '+str(exc))
        if session:
            try:save('frames.json',session.frames);session.close()
            except Exception as exc:cleanup.append('session: '+str(exc))
        if host:
            try:host.close()
            except Exception as exc:cleanup.append('receiver: '+str(exc))
        report['cleanup_errors']=cleanup
        if cleanup:report['operational_passed']=False
        report['acceptance_passed']=exit_code(report)==0
        report['finished_at']=now();save('report.json',report)
    return exit_code(report)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest='mode',required=True)
    run=sub.add_parser('run');run.add_argument('--receiver-config',required=True);run.add_argument('--profile',required=True)
    run.add_argument('--spec',required=True,type=Path,help='JSON theorem specification; no implicit theorem')
    run.add_argument('--expect',choices=EXPECTATIONS,default='operational',help='evidence required for exit status 0')
    run.add_argument('--expect-reason',help='optional exact terminal reason required by the case')
    run.add_argument('--restart',choices=RESTARTS,default='none',help='optional coordinator recovery scenario')
    run.add_argument('--budget',type=Path,help='operator-supplied bounded-v1 policy JSON')
    run.add_argument('--output',default='.runs/omega-live-mathlib');run.add_argument('--omega-source',required=True)
    run.add_argument('--provider',choices=('DeepSeek','ASIOne'),default='DeepSeek');run.add_argument('--timeout',type=int,default=600)
    for name in ('execute','recover'):sub.add_parser(name).add_argument('output',type=Path)
    args=parser.parse_args(argv)
    if args.mode=='execute':return execute(args.output.resolve())
    if args.mode=='recover':return recover(args.output.resolve())
    # Validate all input before creating directories, snapshots or runtime resources.
    try:
        raw_spec,value=read_json(args.spec);spec=validate_spec(value)
        policy=normalise_policy(read_json(args.budget)[1] if args.budget else None)
        options=scenario(args.expect,args.restart,args.expect_reason)
        task_request(spec,'reference',args.timeout,policy=policy)
    except (OSError,ValueError,TypeError) as exc:parser.error(str(exc))
    root=Path(__file__).resolve().parents[2]
    output=Path(args.output).resolve()/(datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')+'-'+uuid.uuid4().hex[:6])
    output.mkdir(parents=True)
    config={'receiver_config':str(Path(args.receiver_config).resolve()),'profile':str(Path(args.profile).resolve()),
        'omega_source':str(Path(args.omega_source).resolve()),'provider':args.provider,'timeout':args.timeout,
        'policy':policy,'scenario':options,'spec_input':{'path':str(args.spec.resolve()),
            'sha256':digest(raw_spec),'canonical_sha256':digest(canonical_json(spec))}}
    (output/'theorem-spec-input.json').write_bytes(raw_spec)
    (output/'theorem-spec.json').write_bytes(canonical_json(spec))
    (output/'probe-config.json').write_bytes(canonical_json(config))
    (output/'provenance.json').write_bytes(canonical_json(source_archive(root,output)))
    env=os.environ.copy();source=output/'source'
    env['PYTHONPATH']=os.pathsep.join([str(source/'src'),str(source),str(source/'packages/persistent-atp-client/src')])
    if env.get('MORK_LIBRARY'):env['LD_PRELOAD']=env['MORK_LIBRARY']
    print(json.dumps({'output':str(output)}),flush=True)
    return subprocess.call([sys.executable,'-m','omegaclaw.refinement_probe','execute',str(output)],cwd=source,env=env)


if __name__=='__main__':raise SystemExit(main())
