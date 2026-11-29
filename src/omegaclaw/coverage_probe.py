"""Run the declared deployed proof cases once and retain stage-specific evidence."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import time
import uuid
from collections import Counter
from datetime import datetime, timezone

from .deployed_refinement import exported_service
from .deployment_manifest import source_identity
from .probe_inputs import EXPECTATIONS, read_json, normalise_policy
from .specification import validate_spec, parse_json


def write_report(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_suffix('.pending')
    pending.write_text(json.dumps(value, indent=2, sort_keys=True) + '\n')
    pending.replace(path)


def load_cases(path, *, manifest_bytes=None):
    path = Path(path).resolve()
    manifest = read_json(path)[1] if manifest_bytes is None else parse_json(manifest_bytes.decode('utf-8'))
    if manifest.get('format') != 'persistent-atp-proof-probe-cases-v1' or not manifest.get('cases'):
        raise ValueError('proof coverage requires a nonempty versioned case manifest')
    seen, cases = set(), []
    for row in manifest['cases']:
        if (set(row) != {'id', 'spec', 'expect'} or not isinstance(row['id'], str)
                or not re.fullmatch(r'[a-z0-9][a-z0-9-]*', row['id']) or row['id'] in seen
                or row['expect'] not in EXPECTATIONS):
            raise ValueError('invalid or duplicate proof-probe case')
        spec_path = (path.parent / row['spec']).resolve()
        if spec_path.parent != path.parent or spec_path.name != row['spec']:
            raise ValueError('proof-probe specification must be a file beside its manifest')
        raw, spec = read_json(spec_path)
        validate_spec(spec)
        cases.append({**row, 'spec_sha256': 'sha256:' + hashlib.sha256(raw).hexdigest(), 'spec_bytes_hex': raw.hex()})
        seen.add(row['id'])
    return cases


def stages(raw, final=None, *, target_claim_id=None, expected_spec=None):
    """Retain all evidence, but classify each claim and attempt independently."""
    bundle, service = exported_service(raw)
    proof, view = bundle['proof_id'], service.view
    target = target_claim_id or proof + '/c-1'
    if expected_spec is not None:
        claim = view.node(target)
        if claim is None or claim.fields.get('claim_text') != expected_spec['theorem']:
            raise ValueError('exported parent differs from the recorded input theorem')
        spec_ref = claim.fields.get('theorem_spec_artifact')
        if not spec_ref or validate_spec(json.loads(service.artifacts.get(spec_ref))) != expected_spec:
            raise ValueError('exported parent specification differs from the recorded input bytes')
        if final is None or final.get('proof_id') != proof or [final.get('revision'), final.get('event_hash')] != bundle['head']:
            raise ValueError('coverage final report differs from exported receiver authority')
    declarations = view.list_nodes(proof, 'FormalDeclaration')
    alignments = view.list_nodes(proof, 'Alignment')
    runs = view.list_nodes(proof, 'FormalRun')
    tactics = view.list_nodes(proof, 'TacticApplication')
    replays = view.list_nodes(proof, 'LeanReplay')
    certificates = view.list_nodes(proof, 'Certificate')
    created = {}
    for index, event in enumerate(bundle['events']):
        for position, op in enumerate(event['ops']):
            if op.get('op') == 'upsert_node':
                created.setdefault(op['id'], (index, position))
    order = lambda node: created.get(node.node_id, (-1, -1))
    fields = lambda nodes: [{'id': n.node_id, 'fields': dict(n.fields)} for n in nodes]
    declaration_claims = {n.node_id: set() for n in declarations}
    for node in declarations:
        if node.fields.get('claim_id'): declaration_claims[node.node_id].add(node.fields['claim_id'])
        for relation in ('DRAFTS_CLAIM', 'FORMALIZES'):
            declaration_claims[node.node_id].update(e.dst_id for e in view.edges_from(node.node_id, relation))
            declaration_claims[node.node_id].update(e.src_id for e in view.edges_to(node.node_id, relation))
        for link in view.edges_to(node.node_id, 'ALIGNS_DECLARATION'):
            declaration_claims[node.node_id].update(e.dst_id for e in view.edges_from(link.src_id, 'ALIGNS_CLAIM'))
    run_declarations = {n.node_id: {e.dst_id for e in view.edges_from(n.node_id, 'SEARCHES')} for n in runs}

    def classify(claim_id, run=None):
        decls = [n for n in declarations if claim_id in declaration_claims[n.node_id]]
        attempts = [n for n in runs if run_declarations[n.node_id] & {d.node_id for d in decls}]
        if run is not None:
            selected = run
            decls = [n for n in decls if n.node_id in run_declarations[selected.node_id]]
        else:
            # A newer draft may fail alignment before it has any search run.
            # Choose that declaration before looking for its latest search.
            decls = [max(decls, key=order)] if decls else []
            ids = {n.node_id for n in decls}
            attempts = [n for n in attempts if run_declarations[n.node_id] & ids]
            selected = max(attempts, key=order) if attempts else None
        ids = {n.node_id for n in decls}
        reviews = [n for n in alignments if any(e.dst_id == claim_id for e in view.edges_from(n.node_id, 'ALIGNS_CLAIM'))
            and any(e.dst_id in ids for e in view.edges_from(n.node_id, 'ALIGNS_DECLARATION'))]
        certs = [n for n in certificates if any(e.dst_id in ids for e in view.edges_from(n.node_id, 'CERTIFIES'))
            and (selected is None or n.fields.get('producer_run_id') == selected.node_id)]
        cert_ids = {n.node_id for n in certs}
        checks = [n for n in replays if n.fields.get('certificate_id') in cert_ids
            and any(e.src_id in cert_ids for e in view.edges_to(n.node_id, 'REPLAYED_BY'))]
        claim = view.node(claim_id)
        if not decls: stopped = 'intake'
        elif not any(n.fields.get('verdict') == 'aligned' and n.fields.get('lifecycle') == 'reviewed' for n in reviews): stopped = 'alignment'
        elif not certs: stopped = 'native-search'
        elif not any(n.fields.get('status') == 'verified' for n in checks): stopped = 'replay'
        elif not any(n.fields.get('status') == 'replay-accepted' for n in certs) or claim is None or claim.fields.get('status') != 'lean-verified': stopped = 'admission'
        elif (final or {}).get('execution_settled') is not True: stopped = 'settlement'
        else: stopped = None
        return {'claim_id': claim_id, 'run_id': selected.node_id if selected else None,
            'declaration_ids': sorted(ids), 'certificate_ids': sorted(cert_ids), 'replay_ids': [n.node_id for n in checks],
            'stopped_stage': stopped}

    result = {
        'intake': {'observed': bool(declarations), 'declarations': fields(declarations)},
        'alignment': {'observed': bool(alignments), 'reviews': fields(alignments)},
        'native-search': {'observed': bool(runs), 'runs': fields(runs), 'tactics': fields(tactics)},
        'replay': {'observed': bool(replays), 'receipts': fields(replays)},
        'admission': {'observed': any(n.fields.get('status') == 'replay-accepted' for n in certificates), 'certificates': fields(certificates)},
        'settlement': {'observed': final is not None, 'execution_settled': (final or {}).get('execution_settled')},
    }
    diagnostics = []
    for node in alignments:
        ref = node.fields.get('report_artifact')
        if ref:
            report = json.loads(service.artifacts.get(ref))
            diagnostics.append({'alignment': node.node_id, 'report_artifact': ref,
                'diagnostic': report.get('review', {}).get('diagnostic'), 'attempts': report.get('attempts', [])})
    result['alignment']['diagnostics'] = diagnostics
    parent = classify(target)
    return {'proof_id': proof, 'head': bundle['head'], 'stopped_stage': parent['stopped_stage'],
        'target': parent, 'stages': result,
        'claims': [classify(n.node_id) for n in view.list_nodes(proof, 'Claim')],
        'attempts': [classify(claim_id, run) for run in sorted(runs, key=order)
            for decl_id in sorted(run_declarations[run.node_id]) for claim_id in sorted(declaration_claims.get(decl_id, ()))]}


def run_cases(root, manifest, output, *, timeout=600, selected=(), policy=None, run=subprocess.run, keep_services=False):
    root, output = Path(root).resolve(), Path(output).resolve()
    manifest_bytes = read_json(manifest)[0]
    cases = load_cases(manifest, manifest_bytes=manifest_bytes)
    selected = set(selected)
    if selected - {r['id'] for r in cases}: raise ValueError('unknown selected proof case')
    cases = [r for r in cases if not selected or r['id'] in selected]
    if output.exists() and any(output.iterdir()): raise ValueError('coverage output must be a new empty evidence directory')
    output.mkdir(parents=True, exist_ok=True)
    (output / 'cases-input.json').write_bytes(manifest_bytes)
    report = {'format': 'persistent-atp-mathematical-coverage-v1', 'source': source_identity(root),
              'manifest_sha256': 'sha256:' + hashlib.sha256(manifest_bytes).hexdigest(),
              'evidence_date': datetime.now(timezone.utc).isoformat(),
              'policy': normalise_policy(read_json(policy)[1] if policy else None),
              'timeout_seconds': timeout,
              'passed': False, 'cases': [], 'execution_status': 'running'}
    from .evidence_report import source_revision
    report['source_revision'] = source_revision(root)
    report_path = output / 'coverage.json'
    write_report(report_path, report)
    for index, case in enumerate(cases):
        directory = output / case['id']
        row = {**{k: v for k, v in case.items() if k != 'spec_bytes_hex'}, 'execution_status': 'started', 'passed': False, 'evidence': str(directory)}
        report['cases'].append(row)
        write_report(report_path, report)
        project = 'atp-acceptance-coverage-' + uuid.uuid4().hex[:12]
        env = {**os.environ, 'COMPOSE_PROJECT_NAME': project}
        command = ['bash', str(root / 'scripts/test-container-case.sh'), str(directory),
            '--spec', '/evidence/theorem-spec-input.json', '--expect', case['expect'], '--timeout', str(timeout)]
        command += ['--policy', '/evidence/policy-input.json']
        started = time.monotonic()
        directory.mkdir()
        write_report(directory / 'policy-input.json', report['policy'])
        spec_bytes = bytes.fromhex(case['spec_bytes_hex'])
        (directory / 'theorem-spec-input.json').write_bytes(spec_bytes)
        spec = validate_spec(json.loads(spec_bytes))
        row['spec_input'] = 'theorem-spec-input.json'
        row['mathematical_outcome'] = 'infrastructure-failure'
        row['operational_passed'] = False
        try:
            with (directory / 'runner.log').open('w') as stream:
                completed = run(command, cwd=root, env=env, stdout=stream, stderr=subprocess.STDOUT, timeout=timeout + 360)
            row['exit_code'] = completed.returncode
            row['execution_status'] = 'executed'
            if (directory / 'report.json').is_file():
                measured = read_json(directory / 'report.json')[1]
                row['outcome'] = measured
                if measured.get('expectation') != case['expect']:
                    raise ValueError('coverage report used a different expectation from the requested case')
                row['passed'] = completed.returncode == 0 and measured.get('passed') is True
                final = measured.get('final')
            else:
                final = None
                row['execution_status'] = 'deployment-failed'
                row['diagnosis'] = 'deployment did not retain a task report; proof stages are unobserved'
            if (directory / 'proof-export.json').is_file():
                raw_export = (directory / 'proof-export.json').read_bytes()
                row['stage_evidence'] = stages(raw_export, final, expected_spec=spec)
                from .evidence_report import classify_export
                operations_path = directory / 'operations.json'
                operations = json.loads(operations_path.read_bytes()) if operations_path.is_file() else []
                row['classification'] = classify_export(raw_export, final, expected_spec=spec, operations=operations,
                    source={'revision': report['source_revision'], 'inventory': report['source']})
                row['operational_passed'] = row['classification']['operational_passed']
                row['mathematical_outcome'] = row['classification']['mathematical_outcome']
                # A mathematical expectation must be justified by the parent,
                # not merely by a successful process or an operational pass.
                if case['expect'] == 'verified' and row['stage_evidence']['stopped_stage'] is not None:
                    row['passed'] = False
                if case['expect'] == 'verified-refinement' and row['classification']['live_refinement_verified'] is not True:
                    row['passed'] = False
                if case['expect'] == 'unverified' and (not row['operational_passed']
                        or final.get('formal_verified') is not False or row['stage_evidence']['stopped_stage'] is None):
                    row['passed'] = False
            else:
                row['stage_evidence'] = {'stopped_stage': 'unobserved', 'stages': {}}
                row['passed'] = False
        except (OSError, subprocess.TimeoutExpired, ValueError, KeyError, TypeError) as error:
            row.update(execution_status='failed', diagnosis=type(error).__name__ + ': ' + str(error), passed=False,
                operational_passed=False, mathematical_outcome='infrastructure-failure')
        finally:
            row['elapsed_seconds'] = round(time.monotonic() - started, 3)
            if not keep_services and (directory / 'case.override.json').is_file():
                try:
                    with (directory / 'cleanup.log').open('w') as stream:
                        cleanup = run(['docker', 'compose', '-f', 'compose.full.yaml', '-f', str(directory / 'case.override.json'),
                            '--profile', 'live-acceptance', 'down'], cwd=root, env=env, stdout=stream,
                            stderr=subprocess.STDOUT, timeout=90)
                    row['cleanup_exit_code'] = cleanup.returncode
                    if cleanup.returncode:
                        row['passed'] = False
                        row['operational_passed'] = False
                except (OSError, subprocess.TimeoutExpired) as error:
                    row.update(cleanup_error=type(error).__name__, passed=False, operational_passed=False)
            report['counts'] = {'mathematical_outcomes': dict(Counter(r['mathematical_outcome'] for r in report['cases'])),
                'operational_passes': sum(r['operational_passed'] for r in report['cases']),
                'expectation_passes': sum(r['passed'] for r in report['cases']),
                'attempts': len(report['cases'])}
            write_report(report_path, report)
        if row.get('cleanup_error') or row.get('cleanup_exit_code', 0):
            # Another project may otherwise contend with containers whose
            # shutdown was not confirmed. Keep all evidence and name the cases
            # that were never dispatched, rather than diagnosing them as proofs.
            report.update(execution_status='aborted', reason='CONTAINER_CLEANUP_FAILED',
                not_started_cases=[remaining['id'] for remaining in cases[index + 1:]])
            write_report(report_path, report)
            return report
    report.update(execution_status='completed', passed=all(r['passed'] for r in report['cases']))
    write_report(report_path, report)
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=Path.cwd())
    parser.add_argument('--cases', type=Path, default=Path('fixtures/proof_probe/cases.json'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--case', action='append', default=[])
    parser.add_argument('--timeout', type=int, default=600)
    parser.add_argument('--policy', help='host policy JSON snapshotted before any case is dispatched')
    parser.add_argument('--keep-services', action='store_true')
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 3600: parser.error('timeout must be within 1..3600 seconds')
    report = run_cases(args.root, args.cases, args.output, selected=args.case, timeout=args.timeout,
        policy=args.policy, keep_services=args.keep_services)
    print(json.dumps({'passed': report['passed'], 'cases': len(report['cases']), 'report': str(args.output / 'coverage.json')}))
    return 0 if report['passed'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
