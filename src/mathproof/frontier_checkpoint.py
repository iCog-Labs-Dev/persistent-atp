"""Portable constructed-best-first checkpoint contract, not a proof certificate.

This is a provider integration primitive. The deployed v2 client continues to
advertise frontier_resume=false until the native backend implements reconstruction
and continuation. Native sessions must be rebuilt from source and tactic paths;
session IDs are deliberately absent from this contract.
"""
from copy import deepcopy
import json
import sqlite3

from commit_gate.canon import canonical_json, content_hash

FORMAT = 'persistent-atp-constructed-frontier-v1'
BINDINGS = {'run_id', 'declaration_id', 'source_hash', 'environment_hash', 'model_hash', 'profile_hash'}
FIELDS = {'format', 'backend', 'bindings', 'generation', 'deadline_ms', 'root', 'nodes', 'branches',
    'frontier', 'ordering_state', 'resources'}


def _integer(value, minimum=0):
    return type(value) is int and value >= minimum


def _hash(value):
    return (isinstance(value, str) and value.startswith('sha256:') and len(value) == 71
        and all(c in '0123456789abcdef' for c in value[7:]))


def validate_checkpoint(checkpoint, *, bindings, now_ms, expected_hash, generation):
    """Validate against independently retained bindings and the latest durable address.

    Branch children repeat the complete ordered goal list from the Lean trial.
    A restorer must compare that list with newly produced Lean goals before using
    the reconstructed sessions. This structural check grants no closure authority.
    """
    c = deepcopy(checkpoint)
    if (not isinstance(c, dict) or set(c) != FIELDS or c['format'] != FORMAT
            or c['backend'] != 'constructed-best-first-v1' or c['bindings'] != bindings
            or not isinstance(bindings, dict) or set(bindings) != BINDINGS
            or any(not isinstance(bindings[k], str) or not bindings[k] for k in BINDINGS)
            or any(not _hash(bindings[k]) for k in BINDINGS - {'run_id', 'declaration_id'})
            or not _integer(c['generation']) or c['generation'] != generation
            or not _integer(now_ms) or not _integer(c['deadline_ms'], 1) or now_ms >= c['deadline_ms']
            or not _hash(expected_hash) or content_hash(c) != expected_hash):
        raise ValueError('corrupt, stale, expired or incompatible frontier checkpoint')
    nodes, branches = c['nodes'], c['branches']
    if (not isinstance(nodes, list) or not nodes or not isinstance(branches, list)
            or any(not isinstance(n, dict) or set(n) != {'id', 'goal_hash', 'path'}
                or not isinstance(n['id'], str) or not n['id'] or not _hash(n['goal_hash'])
                or not isinstance(n['path'], list) for n in nodes)):
        raise ValueError('invalid checkpoint search nodes')
    by_id = {n['id']: n for n in nodes}
    if len(by_id) != len(nodes) or c['root'] not in by_id or by_id[c['root']]['path']:
        raise ValueError('invalid root or duplicate checkpoint node')
    edges = {}
    for branch in branches:
        if (not isinstance(branch, dict) or set(branch) != {'id', 'parent', 'tactic', 'produced_goals', 'children', 'diagnostic'}
                or not isinstance(branch['id'], str) or not branch['id'] or branch['id'] in edges
                or branch['parent'] not in by_id or not isinstance(branch['tactic'], str) or not branch['tactic'].strip()
                or not isinstance(branch['produced_goals'], list) or not isinstance(branch['children'], list)
                or not isinstance(branch['diagnostic'], (str, type(None)))):
            raise ValueError('invalid checkpoint tactic branch')
        children, produced = branch['children'], branch['produced_goals']
        if (len(children) != len(produced) or any(not isinstance(child, str) for child in children)
                or len(set(children)) != len(children) or any(child not in by_id for child in children)
                or any(not _hash(goal) for goal in produced)
                or [by_id[child]['goal_hash'] for child in children] != produced
                or (branch['diagnostic'] is not None and (children or produced))):
            raise ValueError('checkpoint dropped or changed a mandatory Lean child')
        edges[branch['id']] = branch
        for index, child in enumerate(children):
            if by_id[child]['path'] != by_id[branch['parent']]['path'] + [{'branch': branch['id'], 'child_index': index}]:
                raise ValueError('mandatory child has a different reconstruction path')
    for node in nodes:
        parent = c['root']
        visited = {parent}
        for hop in node['path']:
            if (not isinstance(hop, dict) or set(hop) != {'branch', 'child_index'}
                    or hop['branch'] not in edges or not _integer(hop['child_index'])):
                raise ValueError('invalid reconstruction path')
            branch = edges[hop['branch']]
            if branch['parent'] != parent or hop['child_index'] >= len(branch['children']):
                raise ValueError('reconstruction path is disconnected')
            parent = branch['children'][hop['child_index']]
            if parent in visited:
                raise ValueError('cyclic reconstruction path')
            visited.add(parent)
        if parent != node['id']:
            raise ValueError('reconstruction path does not reach its node')
    frontier = c['frontier']
    if (not isinstance(frontier, list) or any(not isinstance(n, str) for n in frontier)
            or len(set(frontier)) != len(frontier) or any(n not in by_id for n in frontier)
            or not isinstance(c['ordering_state'], dict)):
        raise ValueError('invalid deterministic frontier ordering')
    for branch in branches:
        # Failed trials are dead edges; their parent remains an open obligation.
        if branch['diagnostic'] is not None and branch['parent'] not in frontier:
            if not any(b['parent'] == branch['parent'] and b['diagnostic'] is None for b in branches):
                raise ValueError('failed trial cannot close an open obligation')
    for node_id in by_id:
        if node_id not in frontier and not any(b['parent'] == node_id and b['diagnostic'] is None for b in branches):
            raise ValueError('checkpoint omitted an unexpanded mandatory frontier node')
    if not isinstance(c['resources'], dict) or set(c['resources']) != {'steps', 'wall_ms'}:
        raise ValueError('checkpoint requires step and time accounting')
    for resource in c['resources'].values():
        if (not isinstance(resource, dict) or set(resource) != {'limit', 'consumed', 'reserved', 'remaining'}
                or any(not _integer(v) for v in resource.values()) or resource['limit'] < 1
                or sum(resource[k] for k in ('consumed', 'reserved', 'remaining')) != resource['limit']):
            raise ValueError('invalid checkpoint resource accounting')
    return c


def charge_interrupted_trial(checkpoint):
    """Unknown work consumes its full durable reservation before reconstruction."""
    c = deepcopy(checkpoint)
    for resource in c['resources'].values():
        resource['consumed'] += resource['reserved']
        resource['reserved'] = 0
    return c


class CheckpointStore:
    """Append-only operational checkpoints with exclusive, fenced restore ownership.

    This table is separate from the mathematical journal. A crashed owner remains
    unresolved until externally reconciled; restarting cannot silently steal its
    reservation or launch competing native work.
    """
    def __init__(self, path):
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute('PRAGMA synchronous=FULL')
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS frontier_checkpoints (
                run TEXT NOT NULL, generation INTEGER NOT NULL, digest TEXT NOT NULL, body BLOB NOT NULL,
                PRIMARY KEY(run,generation));
            CREATE TABLE IF NOT EXISTS frontier_owners (
                run TEXT PRIMARY KEY, token INTEGER NOT NULL, owner TEXT);
        ''')

    def close(self):
        self.db.close()

    def claim(self, run, owner):
        if not isinstance(run, str) or not run or not isinstance(owner, str) or not owner:
            raise ValueError('restore requires a run and owner identity')
        self.db.execute('BEGIN IMMEDIATE')
        try:
            row = self.db.execute('SELECT * FROM frontier_owners WHERE run=?', (run,)).fetchone()
            if row and row['owner'] is not None:
                raise ValueError('run already has an owner; uncertain work requires reconciliation')
            token = row['token'] + 1 if row else 1
            self.db.execute('INSERT OR REPLACE INTO frontier_owners VALUES (?,?,?)', (run, token, owner))
            self.db.execute('COMMIT')
            return token
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def release(self, run, owner, token):
        if self.db.execute('UPDATE frontier_owners SET owner=NULL WHERE run=? AND owner=? AND token=?',
                (run, owner, token)).rowcount != 1:
            raise ValueError('stale checkpoint owner')

    def save(self, checkpoint, *, owner, token, now_ms):
        c = checkpoint
        digest = content_hash(c)
        validate_checkpoint(c, bindings=c['bindings'], now_ms=now_ms, expected_hash=digest, generation=c['generation'])
        run = c['bindings']['run_id']
        self.db.execute('BEGIN IMMEDIATE')
        try:
            authority = self.db.execute('SELECT * FROM frontier_owners WHERE run=?', (run,)).fetchone()
            if authority is None or (authority['owner'], authority['token']) != (owner, token):
                raise ValueError('stale checkpoint owner')
            previous = self.db.execute('SELECT * FROM frontier_checkpoints WHERE run=? ORDER BY generation DESC LIMIT 1', (run,)).fetchone()
            if previous:
                old = json.loads(previous['body'])
                if (c['generation'] != old['generation'] + 1 or c['bindings'] != old['bindings']
                        or c['deadline_ms'] != old['deadline_ms']):
                    raise ValueError('checkpoint generation or original bindings changed')
                for key in c['resources']:
                    before, after = old['resources'][key], c['resources'][key]
                    if (before['limit'] != after['limit'] or after['consumed'] < before['consumed']
                            or after['remaining'] > before['remaining']):
                        raise ValueError('checkpoint replenished original allowance')
            elif c['generation'] != 0:
                raise ValueError('initial checkpoint generation must be zero')
            self.db.execute('INSERT INTO frontier_checkpoints VALUES (?,?,?,?)',
                (run, c['generation'], digest, canonical_json(c)))
            self.db.execute('COMMIT')
            return digest
        except BaseException:
            self.db.execute('ROLLBACK')
            raise

    def load(self, run, *, bindings, now_ms, expected_hash, generation):
        row = self.db.execute('SELECT * FROM frontier_checkpoints WHERE run=? ORDER BY generation DESC LIMIT 1', (run,)).fetchone()
        if row is None or bindings['run_id'] != run or row['digest'] != expected_hash:
            raise ValueError('missing or cross-run checkpoint')
        return validate_checkpoint(json.loads(row['body']), bindings=bindings, now_ms=now_ms,
            expected_hash=expected_hash, generation=generation)
