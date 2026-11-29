"""Receiver-owned, at-most-once native usage audit, outside the proof journal."""
from copy import deepcopy
import json
import math
import subprocess
import time

from commit_gate.canon import canonical_json, content_hash
from .bounded_ledger import BoundedLedger, BoundedBlocked

FORMAT = 'persistent-atp-use-audit-execution-v1'
MAX_MS = 30_000


class AuditNotStarted(BoundedBlocked):
    code = 'PARENT_USE_AUDIT_NOT_STARTED'


def create_table(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS parent_use_operations (
        task TEXT PRIMARY KEY, status TEXT NOT NULL, request TEXT, request_hash TEXT,
        receipt TEXT, invocation_cap INTEGER NOT NULL, milliseconds_cap INTEGER NOT NULL)''')


class ParentUseAudit:
    def __init__(self, service):
        self.service=service
        self.ledger=BoundedLedger(service.jobs)
        with service.lock:create_table(service.jobs.conn)

    def row(self, task):
        row=self.ledger.conn.execute('SELECT * FROM parent_use_operations WHERE task=?',(task,)).fetchone()
        return dict(row) if row else None

    def protect(self, task):
        # Caller may use this inside its admission/selection transaction.
        self.ledger.conn.execute("INSERT OR IGNORE INTO parent_use_operations VALUES (?,'protected',NULL,NULL,NULL,1,?)",(task,MAX_MS))
        row=self.row(task)
        if (row['invocation_cap'],row['milliseconds_cap'])!=(1,MAX_MS):
            raise BoundedBlocked('parent usage audit protection changed')

    def _persist(self, task, receipt):
        with self.service.lock,self.ledger.transaction():
            row=self.row(task)
            validate_receipt(receipt,json.loads(row['request']))
            if row['status']!='started':raise BoundedBlocked('audit executor lost its claimed invocation')
            self.ledger.conn.execute("UPDATE parent_use_operations SET status='completed',receipt=? WHERE task=?",
                (canonical_json(receipt).decode(),task))
            self.ledger.audit(task,'use-audit-completed',{'receipt_hash':content_hash(receipt)})

    def _cancel_before_launch(self,task,digest):
        with self.service.lock,self.ledger.transaction():
            row=self.row(task)
            if row['status']!='started' or row['request_hash']!=digest:
                raise BoundedBlocked('pre-launch cancellation lost its original audit claim')
            self.ledger.conn.execute("UPDATE parent_use_operations SET status='released' WHERE task=?",(task,))
            self.ledger.audit(task,'use-audit-cancelled-before-launch',{'request_hash':digest})

    def run(self, task, request, execute, *, cancelled=lambda:False):
        request=deepcopy(request)
        if (request.get('task')!=task or request.get('budget')!={'invocations':1,'milliseconds':MAX_MS}
                or any(type(request['budget'][key]) is not int for key in ('invocations','milliseconds'))):
            raise BoundedBlocked('audit request differs from the protected allowance')
        digest=content_hash(request)
        with self.service.lock,self.ledger.transaction():
            self.protect(task);row=self.row(task)
            if row['request_hash'] and (row['request_hash']!=digest or json.loads(row['request'])!=request):
                raise BoundedBlocked('task audit already belongs to another parent attempt')
            if row['status']=='completed':
                receipt=json.loads(row['receipt']);validate_receipt(receipt,request);return receipt
            if row['status']=='started':
                raise BoundedBlocked('USE_AUDIT_RECONCILIATION_REQUIRED: original Lean invocation has no durable terminal receipt')
            if row['status']=='released':raise AuditNotStarted('parent audit was cancelled before launch')
            remaining=min(MAX_MS/1000,request['deadline']-time.time())
            if cancelled() or remaining<=0:
                self.ledger.conn.execute("UPDATE parent_use_operations SET status='released',request=?,request_hash=? WHERE task=?",
                    (canonical_json(request).decode(),digest,task))
                raise_after=True
            else:
                # Claim and charge the invocation before leaving the transaction.
                self.ledger.conn.execute("UPDATE parent_use_operations SET status='started',request=?,request_hash=? WHERE task=?",
                    (canonical_json(request).decode(),digest,task))
                self.ledger.audit(task,'use-audit-started',{'request_hash':digest,'timeout_ms':math.floor(remaining*1000)})
                raise_after=False
        if raise_after:raise AuditNotStarted('parent audit cancelled before launch')
        remaining=min(MAX_MS/1000,request['deadline']-time.time())
        if cancelled() or remaining<=0:
            self._cancel_before_launch(task,digest)
            raise AuditNotStarted('parent audit cancelled before launch')
        try: before=time.monotonic()
        except (OSError,RuntimeError,ValueError): before=None
        try:
            audit=execute(remaining)
            verdict='used' if audit.get('used') is True and audit.get('exit_code')==0 else 'rejected'
        except AuditNotStarted:
            self._cancel_before_launch(task,digest)
            raise
        except subprocess.TimeoutExpired:
            audit={'used':False,'exit_code':None,'diagnostics':'parent usage compiler timed out'}
            verdict='timeout'
        # A crash/unknown exception here leaves 'started'. Never relaunch.
        try: after=time.monotonic()
        except (OSError,RuntimeError,ValueError): after=None
        estimated=not (type(before) in {int,float} and type(after) in {int,float}
            and math.isfinite(before) and math.isfinite(after) and after>=before)
        elapsed=None if estimated else max(0,math.ceil((after-before)*1000))
        receipt={'format':FORMAT,'request':request,'request_hash':digest,'task':task,
            'verdict':verdict,'audit':audit,'invocations':1,'elapsed_ms':elapsed,
            'charged_ms':MAX_MS if estimated else min(MAX_MS,elapsed),'timing_estimated':estimated,
            'deadline_overrun_ms':max(0,math.ceil((time.time()-request['deadline'])*1000))}
        self._persist(task,receipt)
        return receipt

    def account(self, task):
        row=self.row(task)
        if not row:return None
        result={'status':row['status'],'invocation_cap':row['invocation_cap'],'milliseconds_cap':row['milliseconds_cap'],
            'invocations':int(row['status'] in {'started','completed'}),
            'reserved_ms':MAX_MS if row['status'] in {'protected','started'} else 0,'charged_ms':0,
            'request_hash':row['request_hash']}
        if row['status']=='started':result.update(charged_ms=MAX_MS,timing_estimated=True)
        if row['status']=='completed':
            receipt=json.loads(row['receipt']);validate_receipt(receipt,json.loads(row['request']))
            result.update(charged_ms=receipt['charged_ms'],elapsed_ms=receipt['elapsed_ms'],
                timing_estimated=receipt['timing_estimated'],deadline_overrun_ms=receipt['deadline_overrun_ms'],
                receipt=receipt)
        return result

    def release(self,task):
        row=self.row(task)
        if row and row['status']=='started':raise BoundedBlocked('unknown usage audit retains its reservation')
        if row and row['status']=='protected':
            self.ledger.conn.execute("UPDATE parent_use_operations SET status='released' WHERE task=?",(task,))


def validate_receipt(receipt,request):
    if (receipt.get('format')!=FORMAT or receipt.get('request')!=request
            or receipt.get('request_hash')!=content_hash(request) or receipt.get('task')!=request.get('task')
            or request.get('budget')!={'invocations':1,'milliseconds':MAX_MS}
            or type(receipt.get('invocations')) is not int or receipt.get('invocations')!=1
            or any(type(request.get('budget',{}).get(key)) is not int for key in ('invocations','milliseconds'))
            or receipt.get('verdict') not in {'used','rejected','timeout'}
            or type(receipt.get('charged_ms')) is not int or not 0<=receipt['charged_ms']<=MAX_MS
            or type(receipt.get('timing_estimated')) is not bool
            or type(receipt.get('deadline_overrun_ms')) is not int or receipt['deadline_overrun_ms']<0):
        raise ValueError('invalid bound parent-use executor receipt')
    if receipt['timing_estimated']:
        if receipt.get('elapsed_ms') is not None or receipt['charged_ms']!=MAX_MS:raise ValueError('unknown audit timing must charge its complete reservation')
    elif (type(receipt.get('elapsed_ms')) is not int or receipt['elapsed_ms']<0
            or receipt['charged_ms']!=min(MAX_MS,receipt['elapsed_ms'])):
        raise ValueError('known audit timing differs from its charged allowance')
    audit=receipt.get('audit') or {}
    if (receipt['verdict']=='used') != (audit.get('used') is True and type(audit.get('exit_code')) is int and audit['exit_code']==0):
        raise ValueError('parent use verdict contradicts native audit')
    if receipt['verdict'] == 'timeout' and (audit.get('used') is not False or audit.get('exit_code') is not None):
        raise ValueError('timeout receipt contains a conclusive compiler result')
    return receipt


def validate_attached_audit(audit, *, task=None):
    receipt=audit.get('execution_receipt')
    if not isinstance(receipt,dict):raise ValueError('versioned parent use audit lacks its executor receipt')
    request=receipt.get('request') or {};validate_receipt(receipt,request)
    if task is not None and request.get('task')!=task:raise ValueError('audit belongs to another bounded task')
    if any(request.get('binding',{}).get(k)!=v for k,v in audit.items() if k in request.get('binding',{})):
        raise ValueError('audit receipt differs from attached mathematical binding')
    if any(audit.get(k)!=v for k,v in receipt['audit'].items()):
        raise ValueError('audit result differs from executor receipt')
    return receipt
