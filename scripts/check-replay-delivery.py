"""Assess an intentionally unresolved replay response without authorizing retry."""
import json
from pathlib import Path

directory = Path('/evidence')
result = {'passed': False, 'expected_outcome': 'pending-replay-reconciliation'}
try:
    fault = json.loads((directory / 'replay-delivery-fault.json').read_text())
    report = json.loads((directory / 'report.json').read_text())
    provider = json.loads((directory / 'provider-after-fault.json').read_text())
    replay = fault['response'].get('receipt', fault['response'])
    assert replay['status'] == 'verified'
    assert fault['request']['run_id'] == replay['run_id']
    assert len(provider['runs']) == len(provider['attempts']) == len(provider['replays']) == 1
    assert provider['runs'][0]['run_id'] == replay['run_id']
    assert json.loads(provider['replays'][0]['attestation_json']) == replay
    assert report['status']['formal_verified'] is False
    assert report['final']['formal_verified'] is False
    assert report['final']['execution_settled'] is not True
    assert replay['run_id'].startswith(report['final']['proof_id'] + '/')
    assert 'replay' in json.dumps(report).lower()
    from omegaclaw.export import check_export
    check_export((directory / 'proof-export.json').read_bytes())
    result.update(passed=True, original_run_id=replay['run_id'], provider_replays=1,
        formal_verified=False, automatic_replacement_replay=False)
except (AssertionError, KeyError, OSError, ValueError) as error:
    result['error'] = type(error).__name__ + ': ' + str(error)
print(json.dumps(result, sort_keys=True))
raise SystemExit(0 if result['passed'] else 1)
