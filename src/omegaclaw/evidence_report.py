"""Consistent read-only outcome reports over retained, hash-checked evidence.

Reports are derived artifacts. Original exports, provider summaries and historical
hashes are never edited. Missing technical metadata remains explicitly unknown.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess

from .deployed_refinement import (
    assess_refinement_export, bounded_audit, bounded_operation, exported_service, parent_use_audit,
)
from .refinement_evidence import verified_claim


def source_revision(root):
    try:
        return subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True,
            stderr=subprocess.DEVNULL, timeout=5).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def source_state(root):
    from .deployment_manifest import source_identity
    try:
        dirty = bool(subprocess.check_output(['git', 'status', '--porcelain', '--untracked-files=all'],
            cwd=root, text=True, stderr=subprocess.DEVNULL, timeout=5))
    except (OSError, subprocess.SubprocessError):
        dirty = None
    return {'revision': source_revision(root), 'working_tree_dirty': dirty, 'inventory': source_identity(root)}


def search_metadata(service, proof):
    rows = []
    for run in service.view.list_nodes(proof, 'FormalRun'):
        ref = run.fields.get('provider_binding_artifact')
        row = {'run_id': run.node_id, 'binding_artifact': ref, 'profile': None, 'metadata_incomplete': True}
        if ref:
            binding = json.loads(service.artifacts.get(ref))
            if 'request' in binding:
                from mathproof.search_observations import read_native_search
                row['native_search'] = read_native_search(service.view, service.artifacts, run.node_id)
            snapshot = binding['snapshot']
            resolved = snapshot['resolved']
            row.update({k: resolved.get(k) for k in ('profile', 'backend', 'profile_config_hash', 'model', 'environment_hash')})
            row['metadata_incomplete'] = any(row.get(k) is None for k in ('profile', 'profile_config_hash', 'model', 'environment_hash'))
            row['legacy_summary_profiles'] = []
            for artifact in (snapshot.get('result') or {}).get('artifacts', []):
                if artifact.get('role') != 'search-summary': continue
                summary = json.loads(service.artifacts.get(artifact['sha256']))
                executed = summary.get('report', {}).get('action_profile')
                if executed is not None and executed != row['profile']:
                    raise ValueError('executed search action profile differs from bound provider profile')
                if summary.get('profile') is not None and summary['profile'] != row['profile']:
                    row['legacy_summary_profiles'].append({'artifact': artifact['sha256'], 'profile': summary['profile']})
        rows.append(row)
    return rows


def classify_export(raw, final, *, operations=(), expected_spec=None, source=None):
    from .coverage_probe import stages
    bundle, service = exported_service(raw)
    proof = bundle['proof_id']
    if (final.get('proof_id') != proof
            or [final.get('revision'), final.get('event_hash')] != bundle['head']):
        raise ValueError('outcome report differs from retained export authority')
    stage = stages(raw, final, expected_spec=expected_spec)
    target = stage['target']
    settled = final.get('execution_settled') is True
    verified = target['stopped_stage'] in {None, 'settlement'}
    parent = None
    incomplete = []
    if source is None:
        incomplete.append('Execution source inventory and revision were not supplied.')
    classification = 'completed-unverified' if settled else 'unsettled-execution'
    refinement = None
    dependency = None
    reuse = None
    demonstrated_reuse = None
    if verified:
        if len(target['declaration_ids']) != 1:
            raise ValueError('verified outcome lacks a unique latest parent declaration')
        parent = verified_claim(service, proof, proof + '/c-1',
            declaration_id=target['declaration_ids'][0], run_id=target['run_id'])
        declaration = service.view.node(parent['declaration_id'])
        reuse = declaration.fields.get('lemma_reuse_artifact')
        if reuse:
            try:
                demonstrated_reuse = parent_use_audit(service, proof, parent, reuse,
                    (final.get('cycle') or {}).get('lemma_use_audit_artifact'))
            except (ValueError, KeyError, TypeError) as error:
                incomplete.append('Reuse is unqualified: ' + str(error))
            else:
                dependency = demonstrated_reuse['lemma_name']
        if settled:
            classification = 'controlled-reuse' if demonstrated_reuse else 'verified-proof' if reuse else 'direct-proof'
            if demonstrated_reuse and final.get('research_used') == 1 and final.get('cycles_used') == 2:
                try:
                    operation = bounded_operation(final, operations)
                    policy = bounded_audit(service, proof, operation)['policy']
                    refinement = assess_refinement_export(raw, final, policy,
                        literal_target=service.view.node(proof + '/c-1').fields['claim_text'], operations=operations)
                except (ValueError, KeyError, TypeError) as error:
                    incomplete.append('Live refinement is unqualified: ' + str(error))
                else:
                    classification = 'verified-refinement'
    if final.get('formal_verified') is True and not verified:
        raise ValueError('reported verification is not supported by the latest parent attempt')
    if final.get('formal_verified') is False and verified:
        raise ValueError('coordinator verification contradicts the retained parent evidence')
    return {'format': 'persistent-atp-evidence-report-v1', 'proof_id': proof, 'head': bundle['head'],
        'export_sha256': 'sha256:' + hashlib.sha256(raw).hexdigest(),
        'source': source, 'evidence_date': datetime.now(timezone.utc).isoformat(),
        'mathematical_outcome': classification, 'formal_verified': verified,
        'operational_passed': settled, 'execution_settled': final.get('execution_settled'),
        'live_refinement_verified': refinement is not None, 'refinement': refinement,
        'reuse_supplied': reuse is not None, 'demonstrated_reuse': demonstrated_reuse is not None,
        'reuse_evidence': demonstrated_reuse,
        'stopped_stage': target['stopped_stage'], 'target': target, 'searches': search_metadata(service, proof),
        'dependencies': {'scope': 'direct-reuse-declarations' if dependency else 'not-collected',
            'declarations': [dependency] if dependency else [], 'closure_complete': False},
        'universe_metadata': {'source': 'not-collected-from-lean', 'levels': None,
            'model_review_is_technical_metadata': False},
        'rendering_incomplete': True, 'missing_details': incomplete,
        'evidence_references': {'operations': 'operations.json', 'export': 'proof-export.json'}}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--export', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--operations', type=Path, required=True)
    parser.add_argument('--source-root', type=Path, default=Path.cwd())
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    original = json.loads(args.report.read_text())
    result = classify_export(args.export.read_bytes(), original['final'],
        operations=json.loads(args.operations.read_text()), source={**source_state(args.source_root),
            'scope': 'report-generator-checkout; execution source must be retained separately'})
    result['evidence_references'] = {'operations': str(args.operations.resolve()), 'export': str(args.export.resolve())}
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x') as stream:
        json.dump(result, stream, indent=2, sort_keys=True)
        stream.write('\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
