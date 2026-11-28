"""Check original provider work identities across a container interruption."""
import argparse
import json
from pathlib import Path

IDENTITY = ('request_digest', 'request_json', 'deployment_id', 'backend', 'profile',
    'profile_config_hash', 'environment_id', 'environment_hash', 'model_json',
    'input_kind', 'input_artifact_hash', 'source_artifact_hash', 'source_origin',
    'admitted_max_steps', 'admitted_wall_clock_ms')


def assess(before, after, *, signal_at=None):
    active = [row for row in before['attempts'] if row['started_at'] is not None and row['ended_at'] is None]
    if not active:
        raise ValueError('restart was not observed during a native attempt')
    previous = {row['run_id']: row for row in before['runs']}
    current = {row['run_id']: row for row in after['runs']}
    attempts = {(row['run_id'], row['attempt']): row for row in after['attempts']}
    for original in active:
        run_id = original['run_id']
        if run_id not in current or any(previous[run_id][key] != current[run_id][key] for key in IDENTITY):
            raise ValueError('restart changed an original native request or environment')
        retained = attempts.get((run_id, original['attempt']))
        if retained is None or retained['reserved_steps'] != original['reserved_steps']:
            raise ValueError('restart lost the original attempt reservation')
        if any(row['run_id'] == run_id and row['attempt'] > original['attempt'] for row in after['attempts']):
            raise ValueError('restart launched a replacement attempt for the original run')
        if current[run_id]['consumed_steps'] < previous[run_id]['consumed_steps']:
            raise ValueError('restart replenished the original search budget')
        if retained['ended_at'] is None or current[run_id]['status'] in {'admitting', 'queued', 'running', 'cancelling'}:
            raise ValueError('original native work remains unsettled')
        if signal_at is not None and retained['ended_at'] < signal_at:
            raise ValueError('native attempt finished before the restart signal')
        if not retained['used_exact'] and retained['used_steps'] != retained['reserved_steps']:
            raise ValueError('interrupted native work was not conservatively charged')
    return {'passed': True, 'original_run_ids': sorted({row['run_id'] for row in active}),
        'identity_preserved': True, 'no_replacement_attempt': True, 'budget_preserved': True}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('before', type=Path)
    parser.add_argument('after', type=Path)
    parser.add_argument('--signal', type=Path)
    args = parser.parse_args(argv)
    try:
        result = assess(json.loads(args.before.read_text()), json.loads(args.after.read_text()),
            signal_at=json.loads(args.signal.read_text())['at'] if args.signal else None)
    except ValueError as error:
        print(json.dumps({'passed': False, 'error': str(error)}))
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == '__main__':
    main()
