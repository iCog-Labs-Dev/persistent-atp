"""The same retained export has one classification across reporting entrypoints."""
import json
from pathlib import Path

import pytest

from commit_gate.canon import canonical_json
from omegaclaw.deployed_refinement import exported_service
from omegaclaw.evidence_report import classify_export, main, search_metadata
from omegaclaw.tests.test_deployed_refinement import (
    coordinator_report, export_view, refinement_export,
)
from omegaclaw.tests.test_refinement_probe import aligned_graph
from omegaclaw.tests.test_lemma_reuse import verified_graph


def retained(graph, outcome):
    bundle = export_view(graph)
    outcome.update(revision=bundle['head'][0], event_hash=bundle['head'][1])
    final, operations = coordinator_report(outcome)
    return json.dumps(bundle).encode(), final, operations


def test_same_export_classifies_strict_refinement_and_reports_explicit_limits(refinement_export):
    raw, final, operations = retained(*refinement_export)
    result = classify_export(raw, final, operations=operations)
    assert result['mathematical_outcome'] == 'verified-refinement'
    assert result['live_refinement_verified'] is True
    assert result['demonstrated_reuse'] is True
    assert result['dependencies']['closure_complete'] is False
    assert result['universe_metadata']['levels'] is None
    assert result['rendering_incomplete'] is True
    assert final['rendering_incomplete'] is True
    assert final['evidence_references']['operations'] == final['operations']
    assert result['evidence_references'] == {'operations': 'operations.json', 'export': 'proof-export.json'}


def test_missing_generation_details_remain_controlled_reuse_not_live_refinement(refinement_export):
    raw, final, _ = retained(*refinement_export)
    result = classify_export(raw, final)
    assert result['formal_verified'] is True
    assert result['mathematical_outcome'] == 'controlled-reuse'
    assert result['reuse_evidence']['artifact'] == final['cycle']['lemma_use_audit_artifact']
    assert result['live_refinement_verified'] is False
    assert result['missing_details']


@pytest.mark.parametrize('change', ['missing', 'unlinked', 'unused', 'failed', 'boolean-exit',
    'environment_hash', 'source_hash', 'certificate_id', 'lemma_binding_artifact', 'lemma_name', 'unverified-candidate'])
def test_verified_parent_does_not_demonstrate_reuse_without_bound_actual_use(refinement_export, change):
    from omegaclaw.deployed_refinement import assess_refinement_export
    from omegaclaw.probe_inputs import DEFAULT_POLICY, expectation_result, scenario
    graph, outcome = refinement_export
    original_ref = outcome['lemma_use_audit_artifact']
    if change == 'missing': outcome.pop('lemma_use_audit_artifact')
    elif change == 'unlinked': graph.view.remove_edge('p1/use-audit')
    elif change == 'unverified-candidate': graph.view.set_field('p1/c-2', 'status', 'provisional')
    else:
        audit = json.loads(graph.artifacts.get(original_ref))
        if change == 'unused': audit['used'] = False
        elif change == 'failed': audit['exit_code'] = 1
        elif change == 'boolean-exit': audit['exit_code'] = False
        else: audit[change] = 'changed'
        ref = graph.artifacts.put(canonical_json(audit))
        graph.view.remove_edge('p1/use-audit')
        graph.view.add_edge('HAS_ARTIFACT', 'p1/c-1', ref, 'p1/use-audit')
        outcome['lemma_use_audit_artifact'] = ref
    raw, final, operations = retained(graph, outcome)
    result = classify_export(raw, final, operations=operations)
    assert result['formal_verified'] is True
    assert result['mathematical_outcome'] == 'verified-proof'
    assert result['reuse_supplied'] is True and result['demonstrated_reuse'] is False
    assert result['live_refinement_verified'] is False
    assert result['dependencies']['declarations'] == []
    assert any('Reuse is unqualified:' in message for message in result['missing_details'])
    assert expectation_result(result, scenario('verified'))['passed'] is True
    assert expectation_result(result, scenario('verified-refinement'))['passed'] is False
    with pytest.raises(ValueError):
        assess_refinement_export(raw, final, DEFAULT_POLICY, literal_target='True', operations=operations)


def test_unsettled_execution_never_becomes_a_settled_proof_outcome(refinement_export):
    raw, final, operations = retained(*refinement_export)
    final['execution_settled'] = None
    result = classify_export(raw, final, operations=operations)
    assert result['mathematical_outcome'] == 'unsettled-execution'
    assert result['formal_verified'] is True
    assert result['operational_passed'] is False


def test_provider_profile_overrides_legacy_wrapper_without_rewriting_artifacts(aligned_graph):
    graph = aligned_graph
    put = lambda value: graph.artifacts.put(canonical_json(value))
    summary = {'profile': 'frozen-best-first', 'report': {'action_profile': 'constructed-best-first-v1'}}
    ref = put(summary)
    binding = {'snapshot': {'resolved': {'profile': 'constructed-best-first-v1', 'backend': 'accepted-gnn',
        'profile_config_hash': put('profile'), 'model': {'bundle_sha256': 'model'}, 'environment_hash': put('environment')},
        'result': {'artifacts': [{'role': 'search-summary', 'sha256': ref}]}}}
    graph.view.add_node('p1/fr-1', 'FormalRun', {'provider_binding_artifact': put(binding)})
    rows = search_metadata(graph, 'p1')
    assert rows[0]['profile'] == 'constructed-best-first-v1'
    assert rows[0]['legacy_summary_profiles'] == [{'artifact': ref, 'profile': 'frozen-best-first'}]
    assert json.loads(graph.artifacts.get(ref)) == summary
    summary['report']['action_profile'] = 'different'
    binding['snapshot']['result']['artifacts'][0]['sha256'] = put(summary)
    graph.view.set_field('p1/fr-1', 'provider_binding_artifact', put(binding))
    with pytest.raises(ValueError, match='action profile'): search_metadata(graph, 'p1')


def test_new_report_cli_preserves_inputs_and_refuses_to_overwrite_evidence(tmp_path, refinement_export):
    raw, final, operations = retained(*refinement_export)
    export = tmp_path / 'export.json'; export.write_bytes(raw)
    report = tmp_path / 'report.json'; report.write_text(json.dumps({'final': final}))
    operation_file = tmp_path / 'operations.json'; operation_file.write_text(json.dumps(operations))
    output = tmp_path / 'review.json'
    args = ['--export', str(export), '--report', str(report), '--operations', str(operation_file), '--output', str(output)]
    assert main(args) == 0
    assert json.loads(output.read_text())['mathematical_outcome'] == 'verified-refinement'
    assert export.read_bytes() == raw
    with pytest.raises(FileExistsError): main(args)
