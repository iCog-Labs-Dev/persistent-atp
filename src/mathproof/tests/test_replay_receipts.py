"""Original receipt identity, retrieval and conservative recovery without sockets."""
from copy import deepcopy
from unittest.mock import patch

import pytest

from commit_gate.canon import content_hash
from mathproof.formal_v2 import without_nulls
from mathproof.maths_ai_http import MathsAIAPIError, MathsAIHTTPFormalATP
from mathproof.tests.test_maths_ai_http import proved, attestation


def prepared():
    client, request, result, run, _ = proved('source')
    payload = client.prepare_replay(result['certificate'], request['environment_hash'], max_steps=20, wall_clock_ms=5000)
    receipt = attestation(request, run)
    envelope = {'format': 'maths-ai-replay-operation-v1', 'replay_id': content_hash(without_nulls(payload)),
                'status': 'completed', 'request': payload, 'receipt': receipt}
    return client, result, payload, envelope


def test_restart_reads_original_full_receipt_without_another_native_replay():
    client, result, payload, envelope = prepared()
    restarted = MathsAIHTTPFormalATP(client.base_url, artifacts=client.artifacts)
    assert restarted.prepare_replay(result['certificate'], payload['environment_hash'], max_steps=20, wall_clock_ms=5000) == payload
    with patch.object(restarted, '_call', return_value=envelope) as call:
        assert restarted.replay_operation(payload) == envelope
    assert call.call_args.args == ('GET', '/formal-replays/' + envelope['replay_id'], None)
    assert restarted.artifacts.exists(restarted._replays[(payload['run_id'], payload['certificate_hash'])]['attestation_artifact_hash'])


@pytest.mark.parametrize('mutation', [
    lambda e: e.update(replay_id='sha256:' + '0' * 64),
    lambda e: e['request']['budget'].update(max_steps=21),
    lambda e: e['receipt'].update(certificate_hash='sha256:' + '0' * 64),
    lambda e: e['receipt'].update(run_id='other/run'),
    lambda e: e['receipt'].update(source_artifact_hash='sha256:' + '0' * 64),
    lambda e: e['receipt'].update(input_artifact_hash='sha256:' + '0' * 64),
    lambda e: e['receipt'].update(environment_hash='other'),
    lambda e: e['receipt']['verification_cost'].update(tactic_steps=21),
    lambda e: e['receipt']['verification_cost'].update(allowance_max_steps=21),
    lambda e: e.update(status='running'),
])
def test_mismatched_or_unsettled_evidence_never_supplies_a_verdict(mutation):
    client, _, payload, envelope = prepared()
    envelope = deepcopy(envelope)
    mutation(envelope)
    with patch.object(client, '_call', return_value=envelope), pytest.raises(MathsAIAPIError):
        client.replay_operation(payload)
    assert not client._replays


@pytest.mark.parametrize('status', ['not-started', 'preparing', 'running', 'unknown'])
def test_absent_running_and_unknown_remain_distinct_without_replay(status):
    client, _, payload, envelope = prepared()
    envelope.update(status=status, receipt=None)
    if status == 'not-started': envelope['request'] = None
    with patch.object(client, '_call', return_value=envelope) as call:
        assert client.replay_operation(payload)['status'] == status
    assert call.call_args.args[0] == 'GET'
    assert not client._replays
