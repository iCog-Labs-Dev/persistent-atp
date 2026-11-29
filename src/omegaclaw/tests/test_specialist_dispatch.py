"""Internal dispatch journal tests; no live ThreadKeeper readiness is asserted."""
from copy import deepcopy

import pytest

from commit_gate.canon import content_hash
from omegaclaw.specialist_dispatch import FORMAT, SpecialistJournal
from omegaclaw.tests.test_research_runtime import candidate


@pytest.fixture
def setup(tmp_path):
    binding = {'format': FORMAT, 'operation_id': 'original-op', 'proof_id': 'p', 'claim_id': 'p/c-1',
        'role': 'research', 'worker_id': 'research-worker', 'context_artifact': content_hash('context'),
        'evidence_ids': ['p/obs-1'], 'deadline_ms': 100, 'allowance': {'calls': 1, 'tokens': 1000},
        'base_revision': 2, 'lease_id': 'original-lease', 'fencing_token': 3}
    authority = [True]
    workers = {'research-worker': ['research'], 'review-worker': ['reviewer']}
    path = tmp_path / 'dispatch.db'
    journal = SpecialistJournal(path, workers=workers, authority=lambda b: authority[0])
    try:
        yield journal, binding, authority, workers, path
    finally:
        journal.close()


def result(digest):
    return {'intent_hash': digest, 'provider': 'scripted-test-only', 'request_id': 'provider-request',
        'output': {'candidates': [candidate()]}, 'usage': {'calls': 1, 'tokens': 50}}


def test_intent_delivery_result_and_acknowledgement_survive_restart(setup):
    journal, binding, authority, workers, path = setup
    digest = journal.prepare(binding, now_ms=1)
    assert journal.prepare(binding, now_ms=2) == digest
    assert journal.db.execute('SELECT count(*) FROM specialist_events').fetchone()[0] == 1
    journal.transition('original-op', 'delivery-unknown', now_ms=3)
    reopened = SpecialistJournal(path, workers=workers, authority=lambda b: authority[0])
    try:
        assert reopened.snapshot('original-op')['binding'] == binding
        with pytest.raises(ValueError, match='uncertain delivery'):
            reopened.transition('original-op', 'delivery-unknown', now_ms=4)
        reopened.transition('original-op', 'running', now_ms=4, worker_identity='research-worker')
        reopened.transition('original-op', 'heartbeat', now_ms=5, worker_identity='research-worker')
        output = result(digest)
        receipt = reopened.receive('original-op', output, worker_identity='research-worker', now_ms=6)
        authority[0] = False
        assert reopened.receive('original-op', output, worker_identity='research-worker', now_ms=101) == receipt
        assert reopened.snapshot('original-op')['state'] == 'completed'
        output['usage']['tokens'] = 51
        with pytest.raises(ValueError, match='conflicting'):
            reopened.receive('original-op', output, worker_identity='research-worker', now_ms=102)
    finally:
        reopened.close()


def test_distinct_specialist_roles_use_existing_typed_validators(setup):
    journal, binding, *_ = setup
    research_digest = journal.prepare(binding, now_ms=1)
    review = {**binding, 'operation_id': 'review-op', 'role': 'reviewer', 'worker_id': 'review-worker'}
    review_digest = journal.prepare(review, now_ms=1)
    for operation in ('original-op', 'review-op'):
        journal.transition(operation, 'delivery-unknown', now_ms=2)
    journal.receive('original-op', result(research_digest), worker_identity='research-worker', now_ms=3)
    output = {**result(review_digest), 'output': {'claim_id': 'p/c-1', 'verdict': 'pending',
        'explanation': 'This informal review does not establish Lean verification.', 'evidence_ids': ['p/obs-1']}}
    journal.receive('review-op', output, worker_identity='review-worker', now_ms=3)
    assert journal.snapshot('review-op')['result']['output']['verdict'] == 'pending'
    assert journal.db.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='journal'").fetchone()[0] == 0


@pytest.mark.parametrize('change', ['authority', 'worker', 'deadline', 'intent', 'allowance', 'malformed', 'verification'])
def test_untrusted_stale_late_or_malformed_results_cannot_settle(setup, change):
    journal, binding, authority, *_ = setup
    digest = journal.prepare(binding, now_ms=1)
    journal.transition('original-op', 'delivery-unknown', now_ms=2)
    output = result(digest); worker = 'research-worker'; now = 3
    if change == 'authority': authority[0] = False
    elif change == 'worker': worker = 'review-worker'
    elif change == 'deadline': now = 100
    elif change == 'intent': output['intent_hash'] = content_hash('other')
    elif change == 'allowance': output['usage']['calls'] = 2
    elif change == 'malformed': output['output'] = {'candidates': []}
    else: output['output']['formal_verified'] = True
    with pytest.raises(ValueError): journal.receive('original-op', output, worker_identity=worker, now_ms=now)
    assert journal.snapshot('original-op')['state'] == 'delivery-unknown'
    assert journal.snapshot('original-op')['result'] is None


def test_worker_asserted_role_and_changed_original_allowance_are_rejected(setup):
    journal, binding, *_ = setup
    journal.prepare(binding, now_ms=1)
    changed = deepcopy(binding); changed['allowance']['tokens'] += 1
    with pytest.raises(ValueError, match='different'): journal.prepare(changed, now_ms=2)
    changed = {**binding, 'role': 'reviewer'}
    with pytest.raises(ValueError, match='unauthorized'): journal.prepare(changed, now_ms=2)


def test_cancellation_requires_worker_acknowledgement_and_never_requeues_uncertain_work(setup):
    journal, binding, *_ = setup
    journal.prepare(binding, now_ms=1)
    journal.transition('original-op', 'delivery-unknown', now_ms=2)
    journal.transition('original-op', 'cancel-requested', now_ms=101)
    with pytest.raises(ValueError): journal.transition('original-op', 'cancelled', now_ms=102)
    with pytest.raises(ValueError):
        journal.transition('original-op', 'cancelled', now_ms=102, worker_identity='review-worker')
    journal.transition('original-op', 'cancelled', now_ms=102, worker_identity='research-worker')
    assert journal.snapshot('original-op')['state'] == 'cancelled'
    with pytest.raises(ValueError): journal.transition('original-op', 'delivery-unknown', now_ms=103)
