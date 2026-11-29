"""Contract/ownership tests do not qualify deployed native frontier restoration."""
from copy import deepcopy

import pytest

from commit_gate.canon import content_hash
from mathproof.frontier_checkpoint import (
    BINDINGS, FORMAT, CheckpointStore, charge_interrupted_trial, validate_checkpoint,
)


@pytest.fixture
def checkpoint():
    bindings = {k: content_hash(k) for k in BINDINGS}
    bindings.update(run_id='p/fr-1', declaration_id='p/fd-1')
    return {'format': FORMAT, 'backend': 'constructed-best-first-v1', 'bindings': bindings,
        'generation': 0, 'deadline_ms': 1000, 'root': 'root',
        'nodes': [{'id': 'root', 'goal_hash': content_hash('A ∧ B'), 'path': []},
            *[{'id': name, 'goal_hash': content_hash(name), 'path': [{'branch': 'split', 'child_index': i}]}
                for i, name in enumerate(('left', 'right'))]],
        'branches': [{'id': 'split', 'parent': 'root', 'tactic': 'constructor',
            'produced_goals': [content_hash('left'), content_hash('right')],
            'children': ['left', 'right'], 'diagnostic': None}],
        'frontier': ['right', 'left'], 'ordering_state': {'tie_counter': 3, 'seed': 7},
        'resources': {key: {'limit': 10, 'consumed': 2, 'reserved': 3, 'remaining': 5}
            for key in ('steps', 'wall_ms')}}


def check(c, **kwargs):
    return validate_checkpoint(c, bindings=kwargs.get('bindings', c['bindings']), now_ms=kwargs.get('now_ms', 10),
        expected_hash=kwargs.get('expected_hash', content_hash(c)), generation=kwargs.get('generation', c['generation']))


def test_portable_frontier_preserves_every_child_ordering_and_accounting(checkpoint):
    c = check(checkpoint)
    assert c == checkpoint and c is not checkpoint
    assert c['frontier'] == ['right', 'left']
    assert 'session_id' not in str(c)
    assert 'verified' not in c
    charged = charge_interrupted_trial(c)
    assert charged['resources']['steps'] == {'limit': 10, 'consumed': 5, 'reserved': 0, 'remaining': 5}
    assert check(charged) == charged


@pytest.mark.parametrize('binding', sorted(BINDINGS))
def test_cross_run_source_environment_model_and_profile_are_rejected(checkpoint, binding):
    other = {**checkpoint['bindings'], binding: content_hash('changed')}
    with pytest.raises(ValueError): check(checkpoint, bindings=other)


@pytest.mark.parametrize('mutation', [
    lambda c: c['branches'][0]['children'].pop(),
    lambda c: c['frontier'].pop(),
    lambda c: c['nodes'].pop(),
    lambda c: c['nodes'][1]['path'][0].update(child_index=1),
    lambda c: c['resources']['steps'].update(remaining=10),
    lambda c: c['resources']['steps'].update(consumed=True),
    lambda c: c.update(backend='invented-mcts'),
    lambda c: c.update(session_id='stale-native-session'),
    lambda c: c['branches'][0].update(diagnostic='tactic failed'),
])
def test_invalid_frontiers_cannot_be_restored(checkpoint, mutation):
    mutation(checkpoint)
    with pytest.raises(ValueError): check(checkpoint)


@pytest.mark.parametrize('options', [dict(now_ms=1000), dict(generation=1), dict(expected_hash=content_hash('corrupt'))])
def test_expired_stale_and_corrupt_checkpoints_are_rejected(checkpoint, options):
    with pytest.raises(ValueError): check(checkpoint, **options)


def test_failure_never_becomes_a_closed_branch(checkpoint):
    c = checkpoint
    c['nodes'] = c['nodes'][:1]
    c['branches'][0].update(children=[], produced_goals=[], diagnostic='failed tactic')
    c['frontier'] = []
    with pytest.raises(ValueError): check(c)
    c['frontier'] = ['root']
    assert check(c) == c


def test_durable_checkpoint_and_exclusive_owner_survive_process_recreation(tmp_path, checkpoint):
    path = tmp_path / 'checkpoint.sqlite3'
    store = CheckpointStore(path)
    token = store.claim('p/fr-1', 'original')
    digest = store.save(checkpoint, owner='original', token=token, now_ms=10)
    store.close()
    store = CheckpointStore(path)
    try:
        restored = store.load('p/fr-1', bindings=checkpoint['bindings'], now_ms=11, expected_hash=digest, generation=0)
        assert restored == checkpoint
        with pytest.raises(ValueError, match='already has an owner'): store.claim('p/fr-1', 'competitor')
        store.release('p/fr-1', 'original', token)
        new_token = store.claim('p/fr-1', 'restorer')
        assert new_token > token
        with pytest.raises(ValueError, match='stale'): store.release('p/fr-1', 'original', token)
        restored = charge_interrupted_trial(restored)
        restored['generation'] = 1
        with pytest.raises(ValueError, match='stale'):
            store.save(restored, owner='original', token=token, now_ms=11)
        store.save(restored, owner='restorer', token=new_token, now_ms=11)
        with pytest.raises(ValueError):
            store.load('p/fr-1', bindings=checkpoint['bindings'], now_ms=11, expected_hash=digest, generation=0)
    finally:
        store.close()


@pytest.mark.parametrize('change', ['budget', 'deadline', 'source', 'generation'])
def test_next_checkpoint_cannot_refresh_original_limits(tmp_path, checkpoint, change):
    store = CheckpointStore(tmp_path / 'state.db')
    try:
        token = store.claim('p/fr-1', 'owner')
        store.save(checkpoint, owner='owner', token=token, now_ms=10)
        new = deepcopy(checkpoint); new['generation'] = 1
        if change == 'budget': new['resources']['steps'].update(limit=11, remaining=6)
        elif change == 'deadline': new['deadline_ms'] += 1
        elif change == 'source': new['bindings']['source_hash'] = content_hash('changed')
        else: new['generation'] = 2
        with pytest.raises(ValueError): store.save(new, owner='owner', token=token, now_ms=11)
    finally:
        store.close()
