from copy import deepcopy

import pytest

from omegaclaw.restart_evidence import IDENTITY, assess


def interrupted():
    run = {name: 'fixed-' + name for name in IDENTITY}
    run.update(run_id='original/fr-1', consumed_steps=0, status='running')
    attempt = {'run_id': run['run_id'], 'attempt': 1, 'started_at': 1,
        'ended_at': None, 'reserved_steps': 48, 'used_steps': None, 'used_exact': None}
    before = {'runs': [run], 'attempts': [attempt], 'replays': []}
    after = deepcopy(before)
    after['runs'][0].update(status='interrupted', consumed_steps=48)
    after['attempts'][0].update(ended_at=3, used_steps=48, used_exact=0)
    return before, after


def test_original_attempt_and_conservative_charge_survive_interruption():
    before, after = interrupted()
    assert assess(before, after, signal_at=2)['passed']


@pytest.mark.parametrize('change', [
    lambda data: data['runs'][0].update(request_digest='replacement'),
    lambda data: data['attempts'].append({**data['attempts'][0], 'attempt': 2}),
    lambda data: data['attempts'][0].update(used_steps=0),
    lambda data: data['attempts'][0].update(ended_at=1.5),
])
def test_restart_claim_rejects_replacement_undercharging_and_missed_interruption(change):
    before, after = interrupted()
    change(after)
    with pytest.raises(ValueError):
        assess(before, after, signal_at=2)
