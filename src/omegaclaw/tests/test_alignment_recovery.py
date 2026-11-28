"""Durable bounded review recovery against the actual operational SQLite ledger."""
from copy import deepcopy
from dataclasses import replace
import threading
from types import SimpleNamespace

import pytest

from alignment.llm_client import MockLLMClient
from alignment.tests.test_failure_diagnostics import REQUEST, REVIEW
from omegaclaw.bounded_ledger import BoundedBlocked
from omegaclaw.intake_runtime import IntakeConfig, IntakeWorkflow
from omegaclaw.jobs import JobLedger


def workflow(tmp_path, monkeypatch, replies, *, attempts=2):
    jobs = JobLedger(tmp_path / 'jobs.sqlite3')
    job, _ = jobs.submit({'request_id': 'review', 'workspace': 'reference', 'operation': 'proof-cycle', 'arguments': {'proof': 'p'}})
    service = SimpleNamespace(jobs=jobs, lock=threading.RLock())
    llm = MockLLMClient(responses=deepcopy(replies))
    monkeypatch.setattr(IntakeConfig, 'llm', lambda self: llm)
    flow = IntakeWorkflow(service, IntakeConfig('DeepSeek', 'pinned-lean', review_attempts=attempts))
    state = {'spec': {'theorem': 'True'}, 'source_hash': 'source', 'environment_hash': 'env',
             'declaration_id': 'p/fd-1', 'claim_id': 'p/c-1', 'review_lease': {'actor': 'reviewer'}}
    return flow, job['operation_id'], state, llm


@pytest.mark.parametrize('reply,category', [('garbled', 'invalid-json'), ({'verdict': 'aligned'}, 'incomplete-criteria')])
def test_received_failures_are_saved_before_bounded_recovery(tmp_path, monkeypatch, reply, category):
    flow, operation, state, llm = workflow(tmp_path, monkeypatch, [reply, REVIEW])
    flow._review(operation, state, REQUEST)
    saved = flow.service.jobs.intake_state(operation)
    assert saved['review']['verdict'] == 'aligned'
    assert len(saved['review_attempt_receipts']) == len(llm.history) == 2
    assert saved['review_attempt_receipts'][0]['review']['diagnostic']['category'] == category
    assert len({r['identity'] for r in saved['review_attempt_receipts']}) == 1
    flow.service.jobs.conn.close()


def test_restart_after_saved_failed_response_preserves_deadline_and_attempt_limit(tmp_path, monkeypatch):
    flow, operation, state, llm = workflow(tmp_path, monkeypatch, ['garbled', REVIEW])
    save = flow._save
    def crash_after_receipt(op, value):
        save(op, value)
        if value.get('review_attempt_receipts') and value['review_attempt_receipts'][-1]['status'] == 'received':
            raise SystemExit('injected restart')
    monkeypatch.setattr(flow, '_save', crash_after_receipt)
    with pytest.raises(SystemExit): flow._review(operation, state, REQUEST)
    saved = flow.service.jobs.intake_state(operation)
    deadline = saved['review_deadline']
    flow.service.jobs.conn.close()
    jobs = JobLedger(tmp_path / 'jobs.sqlite3')
    resumed = IntakeWorkflow(SimpleNamespace(jobs=jobs, lock=threading.RLock()), flow.config)
    resumed._review(operation, saved, REQUEST)
    assert saved['review_deadline'] == deadline
    assert saved['review']['verdict'] == 'aligned'
    assert len(llm.history) == 2
    jobs.conn.close()


def test_uncertain_delivery_does_not_retry_or_become_exact_alignment(tmp_path, monkeypatch):
    flow, operation, state, llm = workflow(tmp_path, monkeypatch, [])
    def unavailable(*args, **kwargs): raise TimeoutError('sensitive transport text')
    monkeypatch.setattr(llm, 'generate_json', unavailable)
    with pytest.raises(BoundedBlocked, match='uncertain'): flow._review(operation, state, REQUEST)
    assert len(state['review_attempt_receipts']) == 1
    assert 'review' not in state
    assert state['review_attempt_receipts'][0]['review']['diagnostic']['delivery'] == 'uncertain'
    assert 'sensitive' not in str(state)
    flow.service.jobs.conn.close()


def test_restart_without_response_never_reissues_call(tmp_path, monkeypatch):
    flow, operation, state, llm = workflow(tmp_path, monkeypatch, [])
    monkeypatch.setattr(llm, 'generate_json', lambda **kwargs: (_ for _ in ()).throw(SystemExit()))
    with pytest.raises(SystemExit): flow._review(operation, state, REQUEST)
    saved = flow.service.jobs.intake_state(operation)
    with pytest.raises(BoundedBlocked, match='uncertain'): flow._review(operation, saved, REQUEST)
    assert len(saved['review_attempt_receipts']) == 1
    flow.service.jobs.conn.close()


@pytest.mark.parametrize('reply', ['garbled', REVIEW | {'verdict': 'ambiguous'}])
def test_attempt_cap_and_semantic_concerns_never_auto_accept(tmp_path, monkeypatch, reply):
    flow, operation, state, llm = workflow(tmp_path, monkeypatch, [reply, reply, REVIEW])
    flow._review(operation, state, REQUEST)
    assert state['review']['verdict'] == 'ambiguous'
    assert len(llm.history) <= 2
    assert len(llm.history) == (1 if isinstance(reply, dict) else 2)
    flow.service.jobs.conn.close()


def test_recovery_refuses_changed_source_and_elapsed_original_deadline(tmp_path, monkeypatch):
    flow, operation, state, llm = workflow(tmp_path, monkeypatch, ['garbled', REVIEW])
    save = flow._save
    def stop_after_receipt(op, value):
        save(op, value)
        if value.get('review_attempt_receipts') and value['review_attempt_receipts'][-1]['status'] == 'received': raise SystemExit()
    monkeypatch.setattr(flow, '_save', stop_after_receipt)
    with pytest.raises(SystemExit): flow._review(operation, state, REQUEST)
    monkeypatch.setattr(flow, '_save', save)
    changed = deepcopy(state); changed['source_hash'] = 'changed'
    with pytest.raises(ValueError, match='source'): flow._review(operation, changed, REQUEST)
    monkeypatch.setattr('omegaclaw.intake_runtime.time.time', lambda: state['review_deadline'] + 1)
    flow._review(operation, state, REQUEST)
    assert state['review']['verdict'] == 'ambiguous'
    assert len(llm.history) == 1
    flow.service.jobs.conn.close()


def test_legacy_bounded_checkpoint_migrates_without_changing_original_limits(tmp_path, monkeypatch):
    import time
    from omegaclaw.bounded_ledger import BoundedLedger
    from omegaclaw.bounded_runtime import BoundedRefinementWorkflow
    from omegaclaw.formal_runtime import FormalProviderConfig
    from omegaclaw.probe_inputs import DEFAULT_POLICY
    flow, child, child_state, llm = workflow(tmp_path, monkeypatch, [{'verdict': 'aligned'}, REVIEW])
    service = flow.service
    service.intake = flow
    formal = FormalProviderConfig('http://fixture')
    service.formal = SimpleNamespace(config=formal, reuse_profile=lambda: None)
    job, _ = service.jobs.submit({'request_id': 'old-task', 'workspace': 'reference', 'operation': 'bounded-refine', 'arguments': {'proof': 'p'}})
    task = job['operation_id']; ledger = BoundedLedger(service.jobs)
    deadline = time.time() + 60
    request = {'proof_id': 'p', 'policy': DEFAULT_POLICY, 'expected_revision': 0, 'theorem_hash': 'original', 'deadline': deadline}
    original_hash = flow.config.bounded_checkpoint_hash(formal.checkpoint_values(), legacy=True)
    ledger.start(task, {'proof_id': 'p', 'request': request, 'config_hash': original_hash, 'phase': 'initial', 'outcome': {'saved': True}})
    bounded = BoundedRefinementWorkflow(service)
    assert bounded.run(task, 'p', DEFAULT_POLICY, expected_revision=0, theorem_hash='original', deadline=deadline) == {'saved': True}
    migrated = ledger.state(task)
    assert migrated['request'] == request and migrated['config_hash'] == original_hash
    assert migrated['config_migration']['review_attempt_limit'] == 1
    ledger.reserve(task, 'initial', child, {}, 0, 0)
    flow._review(child, child_state, REQUEST)
    assert child_state['review_attempt_limit'] == 1
    assert child_state['review']['verdict'] == 'ambiguous'
    assert len(llm.history) == 1
    assert child_state['review_deadline'] <= deadline
    service.jobs.conn.close()


def test_checkpoint_compatibility_does_not_accept_changed_existing_configuration():
    config = IntakeConfig('DeepSeek', 'original-toolchain')
    legacy = config.checkpoint_hash(legacy=True)
    assert config.matches_checkpoint(legacy)
    assert not replace(config, toolchain='changed-toolchain').matches_checkpoint(legacy)
    assert not replace(config, timeout=30).matches_checkpoint(legacy)
    assert not replace(config, imports=('Init', 'Mathlib')).matches_checkpoint(legacy)
    # A task already admitted with an explicit retry budget cannot gain calls.
    assert not replace(config, review_attempts=3).matches_checkpoint(config.checkpoint_hash())
