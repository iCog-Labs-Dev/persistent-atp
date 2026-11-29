"""A deployed Omega task client. It does not start a receiver or access Docker."""
import argparse
import asyncio
import json
from pathlib import Path
import queue
import time
import urllib.error

from persistent_atp_client import ActionRequest, AsyncClient, ArtifactRef, ProofExport
from persistent_atp_client.adapters.http import HTTPReceiverAdapter
from persistent_atp_client.codecs import to_dict

from .deployment import request
from .export import check_export
from .playground import Session
from .probe_inputs import final_reply, read_json, task_request


async def export_proof(endpoint, token, proof, output, *, trusted_http_hosts=()):
    async with AsyncClient(HTTPReceiverAdapter(endpoint, token, trusted_http_hosts=trusted_http_hosts)) as client:
        operation = await client.submit(ActionRequest('container-export-' + proof, 'reference', ProofExport(proof, 'default')))
        snapshot = await operation.wait(timeout=30)
        if snapshot.lifecycle != 'succeeded' or snapshot.result['audit_status'] != 'ok':
            raise ValueError('deployed proof export/audit failed')
        raw = await client.get_artifact(ArtifactRef(snapshot.result['export_artifact']), workspace_id='reference')
        check_export(raw)
        (output / 'proof-export.json').write_bytes(raw)
        return to_dict(snapshot)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--spec', default='/cases/implication.json')
    parser.add_argument('--receiver', default='http://receiver:8765')
    parser.add_argument('--token-file', default='/installation/receiver-token')
    parser.add_argument('--output', default='/evidence')
    parser.add_argument('--expect', choices=('operational', 'verified', 'verified-refinement', 'unverified'), default='verified')
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--policy', help='operator-owned bounded refinement budget JSON')
    parser.add_argument('--expect-reason', help='required terminal coordinator reason, e.g. for a budget control')
    parser.add_argument('--trusted-http-host', action='append', default=[], help='operator-approved private HTTP hostname')
    args = parser.parse_args(argv)
    output = Path(args.output)
    output.mkdir(parents=True, exist_ok=True)
    token = Path(args.token_file).read_text().strip()
    spec = read_json(args.spec)[1]
    task = task_request(spec, 'reference', args.timeout,
        policy=read_json(args.policy)[1] if args.policy else None)
    events = []
    def save(name, value):
        temporary = output / (name + '.pending')
        temporary.write_text(json.dumps(value, indent=2, sort_keys=True))
        temporary.replace(output / name)
    def event(name, **fields):
        events.append({'event': name, **fields})
        save('events.json', events)
    session = Session(8766, event, host='0.0.0.0')
    result = {'passed': False, 'expectation': args.expect}
    try:
        session.wait(180)
        session.ping()
        frame = {'type': 'user_message', 'seq': 1, 'text': spec['theorem'], 'persistent_atp_task': task}
        save('input.json', frame)
        with session.lock:
            session.sequence = 1
            session.pending = frame
            session.ws.send(json.dumps(frame))
        deadline = time.monotonic() + args.timeout + 90
        while time.monotonic() < deadline:
            try:
                operations = request(args.receiver + '/v2/operations/reference?active_only=false', token=token)
                save('operations.json', operations)
            except (OSError, urllib.error.URLError):
                # Receiver recreation is an explicitly supported observation
                # gap. The original frame and task identity remain unchanged.
                event('receiver-observation-unavailable')
            try:
                reply = session.replies.get(timeout=.5)
            except queue.Empty:
                continue
            final = final_reply(reply['text'])
            if final is not None:
                result['final'] = final
                with session.lock:
                    session.pending = None
                break
        else:
            raise TimeoutError('deployed task did not produce a correlated terminal reply')
        proof = final['proof_id']
        # The human-facing cycle is deliberately compact. Fetch the original
        # complete receiver operations after terminal delivery, including data
        # omitted by the coordinator formatter.
        operations = request(args.receiver + '/v2/operations/reference?active_only=false', token=token)
        save('operations.json', operations)
        result['operation_evidence'] = 'operations.json'
        status = request(args.receiver + '/v2/status/reference/' + proof, token=token)
        result.update(status=status, export=asyncio.run(export_proof(args.receiver, token, proof, output,
            trusted_http_hosts=args.trusted_http_host)))
        if final.get('execution_settled') is not True:
            raise ValueError('deployed task execution remains unsettled')
        if args.expect != 'operational' and status['formal_verified'] is not (args.expect != 'unverified'):
            raise ValueError('deployed mathematical outcome differs from expectation')
        if (final.get('formal_verified') != status['formal_verified']
                or final.get('revision') != status['revision'] or final.get('event_hash') != status['journal_hash']):
            raise ValueError('final coordinator report differs from receiver authority')
        if final['cycles_used'] > task['max_cycles'] or final['research_used'] > task['max_research']:
            raise ValueError('coordinator exceeded its cumulative task limits')
        if args.expect_reason and final.get('reason') != args.expect_reason:
            raise ValueError('terminal coordinator reason differs from expectation')
        if status['literal_target'] != spec['theorem']:
            raise ValueError('deployed task changed the literal theorem')
        if args.expect == 'verified-refinement':
            from .deployed_refinement import assess_refinement_export
            result['refinement'] = assess_refinement_export((output / 'proof-export.json').read_bytes(), final,
                task['refinement_budget'], literal_target=spec['theorem'], operations=operations)
        from .evidence_report import classify_export
        inventory_path = Path('/opt/atp/runtime-source.json')
        result['classification'] = classify_export((output / 'proof-export.json').read_bytes(), final,
            operations=operations, expected_spec=spec,
            source={'inventory': json.loads(inventory_path.read_bytes()) if inventory_path.is_file() else None,
                'revision': None})
        result['rendering_incomplete'] = True
        result['evidence_references'] = {'operations': 'operations.json', 'export': 'proof-export.json'}
        result['passed'] = True
        return 0
    except Exception as error:
        result['error'] = type(error).__name__ + ': ' + str(error)
        return 1
    finally:
        save('report.json', result)
        save('frames.json', session.frames)
        session.close()


if __name__ == '__main__':
    raise SystemExit(main())
