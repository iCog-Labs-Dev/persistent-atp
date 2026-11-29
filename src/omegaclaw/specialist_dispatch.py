"""Receiver-owned specialist delivery journal; no ThreadKeeper transport is assumed.

Only a future authenticated adapter may supply worker_identity. This module does
not register an external receiver operation, authenticate a remote worker, build
graph proposals, or advertise live dispatch readiness. Outputs still require the
existing trusted proposal builders and CommitGate (including fresh authority).
"""
import json
import sqlite3

from commit_gate.canon import canonical_json, content_hash
from mathproof.critic import validate_critic_result
from .research_runtime import ResearchWorkflow

FORMAT = 'persistent-atp-specialist-intent-v1'
FIELDS = {'format', 'operation_id', 'proof_id', 'claim_id', 'role', 'worker_id', 'context_artifact',
    'evidence_ids', 'deadline_ms', 'allowance', 'base_revision', 'lease_id', 'fencing_token'}


class SpecialistJournal:
    def __init__(self, path, *, workers, authority):
        """workers/authority are trusted receiver configuration, never worker payloads."""
        self.workers = {worker: frozenset(roles) for worker, roles in workers.items()}
        self.authority = authority
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS specialist_intents (
                operation TEXT PRIMARY KEY, digest TEXT NOT NULL, binding BLOB NOT NULL,
                state TEXT NOT NULL, result BLOB, result_hash TEXT);
            CREATE TABLE IF NOT EXISTS specialist_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT, operation TEXT NOT NULL,
                kind TEXT NOT NULL, at_ms INTEGER NOT NULL, payload BLOB NOT NULL);
        ''')

    def close(self):
        self.db.close()

    def _event(self, operation, kind, at_ms, payload):
        self.db.execute('INSERT INTO specialist_events(operation,kind,at_ms,payload) VALUES (?,?,?,?)',
            (operation, kind, at_ms, canonical_json(payload)))

    def _scope(self, binding, now_ms, worker_identity=None):
        if type(now_ms) is not int or now_ms < 0 or now_ms >= binding['deadline_ms']:
            raise ValueError('specialist deadline elapsed; execution remains subject to reconciliation')
        worker = binding['worker_id']
        if binding['role'] not in self.workers.get(worker, ()) or (worker_identity is not None and worker != worker_identity):
            raise ValueError('unauthorized specialist worker or role')
        if self.authority(binding) is not True:
            raise ValueError('stale specialist lease, fencing token or revision')

    def prepare(self, binding, *, now_ms):
        b = json.loads(canonical_json(binding))
        if (set(b) != FIELDS or b['format'] != FORMAT or b['role'] not in {'research', 'reviewer'}
                or any(not isinstance(b[k], str) or not b[k] for k in (
                    'operation_id', 'proof_id', 'claim_id', 'worker_id', 'context_artifact', 'lease_id'))
                or not b['claim_id'].startswith(b['proof_id'] + '/')
                or not isinstance(b['evidence_ids'], list)
                or any(not isinstance(v, str) or not v for v in b['evidence_ids'])
                or any(type(b[k]) is not int or b[k] < 0 for k in ('base_revision', 'deadline_ms', 'fencing_token'))
                or not isinstance(b['allowance'], dict) or set(b['allowance']) != {'calls', 'tokens'}
                or any(type(v) is not int or v < 1 for v in b['allowance'].values())):
            raise ValueError('invalid bounded specialist intent')
        self._scope(b, now_ms)
        digest = content_hash(b)
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.db.execute('SELECT * FROM specialist_intents WHERE operation=?', (b['operation_id'],)).fetchone()
            if row:
                if row['digest'] != digest:
                    raise ValueError('operation already binds a different specialist intent')
            else:
                self.db.execute('INSERT INTO specialist_intents VALUES (?,?,?,?,NULL,NULL)',
                    (b['operation_id'], digest, canonical_json(b), 'prepared'))
                self._event(b['operation_id'], 'prepared', now_ms, {'intent_hash': digest})
            self.db.execute('COMMIT')
            return digest
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def snapshot(self, operation):
        row = self.db.execute('SELECT * FROM specialist_intents WHERE operation=?', (operation,)).fetchone()
        if row is None:
            raise ValueError('unknown specialist operation')
        return {**dict(row), 'binding': json.loads(row['binding']),
            'result': json.loads(row['result']) if row['result'] is not None else None}

    def transition(self, operation, kind, *, now_ms, worker_identity=None):
        """Persist delivery uncertainty BEFORE I/O. Timeout never implies cancellation."""
        allowed = {
            'delivery-unknown': {'prepared'}, 'running': {'delivery-unknown', 'running'},
            'heartbeat': {'running', 'cancel-requested'},
            'cancel-requested': {'prepared', 'delivery-unknown', 'running', 'cancel-requested'},
            'cancelled': {'cancel-requested'},
        }
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.snapshot(operation)
            if kind not in allowed or row['state'] not in allowed[kind]:
                raise ValueError('invalid specialist lifecycle transition; uncertain delivery cannot be repeated')
            # Cancellation may be requested after a deadline, but only an
            # authenticated worker acknowledgement can settle delivered work.
            if kind != 'cancel-requested':
                if worker_identity is None and kind != 'delivery-unknown':
                    raise ValueError('worker observation requires authenticated transport identity')
                if kind != 'cancelled':
                    self._scope(row['binding'], now_ms, worker_identity)
                elif worker_identity != row['binding']['worker_id']:
                    raise ValueError('unauthorized cancellation acknowledgement')
            self._event(operation, kind, now_ms, {'worker_identity': worker_identity})
            if kind != 'heartbeat':
                self.db.execute('UPDATE specialist_intents SET state=? WHERE operation=?', (kind, operation))
            self.db.execute('COMMIT')
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def receive(self, operation, result, *, worker_identity, now_ms):
        """Retain typed output idempotently; this never mutates mathematical state."""
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.snapshot(operation)
            binding = row['binding']
            if worker_identity != binding['worker_id']:
                raise ValueError('unauthorized result identity')
            digest = content_hash(result)
            if row['result_hash']:
                if row['result_hash'] != digest:
                    raise ValueError('conflicting duplicate specialist result')
                self.db.execute('COMMIT')
                return digest
            self._scope(binding, now_ms, worker_identity)
            if row['state'] not in {'delivery-unknown', 'running', 'cancel-requested'}:
                raise ValueError('specialist result has no outstanding delivery')
            if (not isinstance(result, dict) or set(result) != {'intent_hash', 'provider', 'request_id', 'output', 'usage'}
                    or result['intent_hash'] != row['digest']
                    or any(not isinstance(result[k], str) or not result[k] for k in ('provider', 'request_id'))
                    or not isinstance(result['usage'], dict) or set(result['usage']) != set(binding['allowance'])
                    or any(type(v) is not int or not 0 <= v <= binding['allowance'][k] for k, v in result['usage'].items())):
                raise ValueError('specialist result changed its intent or exceeded allowance')
            if binding['role'] == 'research':
                ResearchWorkflow._validate_response(result['output'])
            else:
                validate_critic_result(result['output'], claim_id=binding['claim_id'],
                    evidence_ids=set(binding['evidence_ids']), require_provenance=False)
            self.db.execute('UPDATE specialist_intents SET state=?,result=?,result_hash=? WHERE operation=?',
                ('completed', canonical_json(result), digest, operation))
            self._event(operation, 'result-received', now_ms, {'result_hash': digest, 'worker_identity': worker_identity})
            self.db.execute('COMMIT')
            return digest
        except BaseException:
            self.db.execute('ROLLBACK')
            raise
