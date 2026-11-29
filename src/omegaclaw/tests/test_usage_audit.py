import json
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
import sqlite3
import subprocess
from threading import RLock
import time
from types import SimpleNamespace

import pytest
from omegaclaw.bounded_ledger import BoundedBlocked,create_tables
from omegaclaw.usage_audit import ParentUseAudit,validate_attached_audit,MAX_MS


def fixture():
    conn=sqlite3.connect(':memory:',isolation_level=None,check_same_thread=False);conn.row_factory=sqlite3.Row;create_tables(conn)
    service=SimpleNamespace(jobs=SimpleNamespace(conn=conn),lock=RLock());executor=ParentUseAudit(service)
    request={'task':'task','parent_operation':'parent','run_id':'p/fr-1','binding':{'source_hash':'source','certificate_id':'cert'},
        'budget':{'invocations':1,'milliseconds':MAX_MS},'deadline':time.time()+60}
    return executor,request


def test_duplicate_dispatch_and_receiver_crashes_recover_exact_executor_receipt():
    executor,request=fixture();calls=[]
    def compiler(timeout):calls.append(timeout);return {'used':True,'exit_code':0}
    original=executor.run('task',request,compiler)
    with ThreadPoolExecutor(max_workers=4) as pool:
        recovered=list(pool.map(lambda _:executor.run('task',request,compiler),range(8)))
    assert all(r==original for r in recovered) and len(calls)==1
    assert 0<calls[0]<=30
    audit={**original['audit'],**request['binding'],'execution_receipt':original}
    assert validate_attached_audit(audit,task='task')==original
    assert executor.account('task')['invocations']==1
    executor.release('task')
    assert executor.run('task',request,compiler)==original
    changed={**request,'parent_operation':'replacement'}
    with pytest.raises(BoundedBlocked,match='another parent'):executor.run('task',changed,compiler)


def test_crash_after_exit_before_executor_receipt_never_relaunches(monkeypatch):
    executor,request=fixture();calls=[]
    def compiler(timeout):calls.append(1);return {'used':True,'exit_code':0}
    with monkeypatch.context() as m:
        m.setattr(executor,'_persist',lambda *args:(_ for _ in ()).throw(SystemExit('lost durable result')))
        with pytest.raises(SystemExit):executor.run('task',request,compiler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(executor.run,'task',request,compiler) for _ in range(2)]
        for f in futures:
            with pytest.raises(BoundedBlocked,match='RECONCILIATION'):f.result()
    assert len(calls)==1
    assert executor.account('task')['charged_ms']==MAX_MS
    with pytest.raises(BoundedBlocked):executor.release('task')


@pytest.mark.parametrize('kind',['timeout','rejected'])
def test_known_failure_settles_invocation_and_timing(kind):
    executor,request=fixture()
    def compiler(timeout):
        if kind=='timeout':raise subprocess.TimeoutExpired('lean',timeout)
        return {'used':False,'exit_code':1}
    receipt=executor.run('task',request,compiler)
    assert receipt['verdict']==kind
    assert receipt['invocations']==1 and 0<=receipt['charged_ms']<=MAX_MS
    assert executor.run('task',request,compiler)==receipt


def test_cancelled_before_launch_costs_zero_and_cannot_be_replaced():
    executor,request=fixture()
    with pytest.raises(BoundedBlocked,match='cancelled before launch'):
        executor.run('task',request,lambda _:pytest.fail('compiler launched'),cancelled=lambda:True)
    assert executor.account('task')['invocations']==0
    assert executor.account('task')['reserved_ms']==0
    with pytest.raises(BoundedBlocked):executor.run('task',request,lambda _:pytest.fail('compiler launched'))


def test_bound_executor_receipt_required_and_tampering_rejected():
    executor,request=fixture();r=executor.run('task',request,lambda _: {'used':True,'exit_code':0})
    audit={**r['audit'],**request['binding'],'execution_receipt':r}
    for field,value in [('request_hash','bad'),('charged_ms',MAX_MS+1),('verdict','rejected'),('task','other')]:
        changed=deepcopy(audit);changed['execution_receipt'][field]=value
        with pytest.raises(ValueError):validate_attached_audit(changed,task='task')
    with pytest.raises(ValueError):validate_attached_audit({**audit,'source_hash':'other'})


def test_controlled_native_parent_uses_child():
    from omegaclaw.lemma_reuse import audit_parent_usage
    lean=Path.home()/'.elan/toolchains/leanprover--lean4---v4.10.0-rc1/bin/lean'
    if not lean.is_file():pytest.skip('pinned Lean executable required')
    source='theorem controlled_child : True := True.intro\ntheorem controlled_parent : True := controlled_child\n'
    executor,request=fixture()
    receipt=executor.run('task',request,lambda timeout:audit_parent_usage(source,'controlled_parent','controlled_child',lean=str(lean),timeout=timeout))
    assert receipt['verdict']=='used',receipt


def test_known_execution_with_missing_timing_charges_full_reservation(monkeypatch):
    from omegaclaw import usage_audit
    executor,request=fixture()
    with monkeypatch.context() as m:
        m.setattr(usage_audit.time,'monotonic',lambda:None)
        receipt=executor.run('task',request,lambda _: {'used':True,'exit_code':0})
    assert receipt['timing_estimated'] is True and receipt['elapsed_ms'] is None
    assert receipt['charged_ms']==MAX_MS and receipt['invocations']==1
    assert executor.run('task',request,lambda _:pytest.fail('compiler relaunched'))==receipt


def test_deadline_is_rechecked_after_claim_before_compiler_launch(monkeypatch):
    from omegaclaw import usage_audit
    executor,request=fixture();request['deadline']=10.5
    times=iter([10.,11.])
    with monkeypatch.context() as m:
        m.setattr(usage_audit.time,'time',lambda:next(times))
        with pytest.raises(usage_audit.AuditNotStarted):
            executor.run('task',request,lambda _:pytest.fail('compiler launched after deadline'))
    assert executor.account('task')['invocations']==0
    assert executor.account('task')['charged_ms']==0


def test_native_auditor_rechecks_deadline_after_preparation(monkeypatch):
    from omegaclaw import lemma_reuse
    from omegaclaw.usage_audit import AuditNotStarted
    lean=Path.home()/'.elan/toolchains/leanprover--lean4---v4.10.0-rc1/bin/lean'
    if not lean.is_file():pytest.skip('pinned Lean executable required')
    with monkeypatch.context() as m:
        m.setattr(lemma_reuse.subprocess,'run',lambda *a,**kw:pytest.fail('compiler launched after deadline'))
        with pytest.raises(AuditNotStarted):
            lemma_reuse.audit_parent_usage('theorem parent : True := True.intro','parent','child',
                lean=str(lean),timeout=30,deadline=time.time()-1)
