"""Mathlib export inspection needs retained evidence, not the deployment runtime."""
import json
import shutil
from pathlib import Path

import pytest

from commit_gate.canon import canonical_json

from omegaclaw.deployed_refinement import exported_service, assess_refinement_export
from omegaclaw.evidence_report import classify_export
from omegaclaw.probe_inputs import DEFAULT_POLICY
from omegaclaw.lemma_reuse import validate_binding, validate_export_binding, verified_lemma
from omegaclaw.tests.test_deployed_refinement import export_view, refinement_export, coordinator_report
from omegaclaw.tests.test_refinement_probe import aligned_graph
from omegaclaw.tests.test_lemma_reuse import verified_graph
from omegaclaw.tests.test_reuse_environment import pinned_environment, mathlib_graph


def test_mathlib_export_validation_does_not_require_a_live_formal_service(verified_graph, pinned_environment):
    path, profile = pinned_environment
    mathlib_graph(verified_graph, path, profile)
    saved = verified_lemma(verified_graph, 'p1', 'p1/c-2')
    _, offline = exported_service(json.dumps(export_view(verified_graph)).encode())
    assert not hasattr(offline, 'formal')
    validate_export_binding(offline, saved)


def remove_runtime(path, profile):
    path.unlink()
    for key in ('project_root', 'provider_root', 'pantograph_root'):
        shutil.rmtree(profile[key])
    shutil.rmtree(Path(profile['lean']).parent.parent)


def forbid_runtime(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('offline validation must not consult native paths or the live deployment')
    for name in ('_inventory', '_check_checkout', 'file_hash', '_path'):
        monkeypatch.setattr('omegaclaw.reuse_environment.' + name, forbidden)
    monkeypatch.setattr(Path, 'resolve', forbidden)


def test_offline_evidence_survives_removal_of_runtime_and_live_admission_still_refuses(
        verified_graph, pinned_environment, monkeypatch):
    path, profile = pinned_environment
    mathlib_graph(verified_graph, path, profile)
    saved = verified_lemma(verified_graph, 'p1', 'p1/c-2')
    _, offline = exported_service(json.dumps(export_view(verified_graph)).encode())
    remove_runtime(path, profile)
    with pytest.raises(ValueError): validate_binding(verified_graph, saved)
    with monkeypatch.context() as patch:
        forbid_runtime(patch)
        validate_export_binding(offline, saved)


def test_live_binding_validation_does_not_fall_back_to_export_validation(verified_graph, pinned_environment):
    path, profile = pinned_environment
    mathlib_graph(verified_graph, path, profile)
    saved = verified_lemma(verified_graph, 'p1', 'p1/c-2')
    verified_graph.formal.reuse_profile = lambda: None
    with pytest.raises(ValueError, match='configured profile'):
        validate_binding(verified_graph, saved)
    validate_export_binding(verified_graph, saved)


@pytest.mark.parametrize('field,value', [('imports', ['Init']), ('environment_hash', 'sha256:' + '0' * 64),
    ('toolchain', 'changed'), ('lean', '/other/lean')])
def test_offline_validation_rejects_changed_profile_pins(verified_graph, pinned_environment, field, value):
    path, profile = pinned_environment
    mathlib_graph(verified_graph, path, profile)
    saved = verified_lemma(verified_graph, 'p1', 'p1/c-2')
    profile[field] = value
    ref = verified_graph.artifacts.put(canonical_json(profile))
    verified_graph.view.set_field('p1/env-1', 'audit_environment_artifact', ref)
    _, offline = exported_service(json.dumps(export_view(verified_graph)).encode())
    with pytest.raises(ValueError): validate_export_binding(offline, saved)


@pytest.mark.parametrize('field,value', [('status', 'inconclusive'), ('sorry_detected', True), ('actor', 'producer')])
def test_offline_validation_still_requires_independent_successful_replay(verified_graph, pinned_environment, field, value):
    path, profile = pinned_environment
    mathlib_graph(verified_graph, path, profile)
    saved = verified_lemma(verified_graph, 'p1', 'p1/c-2')
    verified_graph.view.set_field('p1/replay-1', field, value)
    _, offline = exported_service(json.dumps(export_view(verified_graph)).encode())
    with pytest.raises(ValueError): validate_export_binding(offline, saved)


def mathlib_refinement(graph, outcome, path, profile):
    """Build source-bound v2 evidence from the synthetic refinement fixture."""
    from omegaclaw.reuse_environment import binding as environment_binding
    from omegaclaw.refinement_evidence import verified_claim
    mathlib_graph(graph, path, profile)
    put = lambda value: graph.artifacts.put(canonical_json(value))
    # Update the retained parent source and independent replay consistently.
    cert = graph.view.node('p1/cert-parent')
    original_source = graph.artifacts.get(cert.fields['source_artifact_hash'])
    source = graph.artifacts.put(original_source.replace(b'import Init\n', b'import Init\nimport Mathlib\n'))
    manifest = json.loads(graph.artifacts.get(cert.fields['input_artifact_hash']))
    manifest.update(source_artifact_hash=source, environment_hash=profile['environment_hash'])
    manifest['input']['artifact_hash'] = source
    input_ref = put(manifest)
    replay = graph.view.node('p1/replay-parent')
    receipt = json.loads(graph.artifacts.get(replay.fields['receipt_artifact']))
    receipt.update(source_artifact_hash=source, input_artifact_hash=input_ref, environment_hash=profile['environment_hash'])
    receipt['verification_cost']['axiom_audit']['source'] = receipt['verification_cost']['axiom_audit']['source'].replace(
        'import Init\n', 'import Init\nimport Mathlib\n')
    for node in ('p1/cert-parent', 'p1/replay-parent'):
        for key, value in dict(source_artifact_hash=source, input_artifact_hash=input_ref,
                environment_hash=profile['environment_hash']).items():
            graph.view.set_field(node, key, value)
    graph.view.set_field('p1/replay-parent', 'receipt_artifact', put(receipt))
    graph.view.set_field('p1/fd-parent', 'lean_source_artifact', source)
    for alignment_id, declaration_id in [('p1/al-2', 'p1/fd-2'), ('p1/al-parent', 'p1/fd-parent')]:
        source_hash = graph.view.node(declaration_id).fields['lean_source_artifact']
        alignment = graph.view.node(alignment_id)
        report = json.loads(graph.artifacts.get(alignment.fields['report_artifact']))
        report.update(source_hash=source_hash, environment_hash=profile['environment_hash'])
        graph.view.set_field(alignment_id, 'source_hash', source_hash)
        graph.view.set_field(alignment_id, 'report_artifact', put(report))
    binding_ref = put(verified_lemma(graph, 'p1', 'p1/c-2'))
    graph.view.set_field('p1/fd-parent', 'lemma_reuse_artifact', binding_ref)
    parent = verified_claim(graph, 'p1', 'p1/c-1')
    audit = json.loads(graph.artifacts.get(outcome['lemma_use_audit_artifact']))
    audit.update(environment_hash=profile['environment_hash'], source_artifact_hash=source,
        source_hash=parent['native_source_hash'], lemma_binding_artifact=binding_ref,
        audit_environment=environment_binding(profile))
    audit_ref = put(audit)
    graph.view.remove_edge('p1/use-audit')
    graph.view.add_edge('HAS_ARTIFACT', 'p1/c-1', audit_ref, 'p1/use-audit')
    outcome['lemma_use_audit_artifact'] = audit_ref


def test_strict_mathlib_refinement_and_reporting_are_offline(refinement_export, pinned_environment, monkeypatch):
    graph, outcome = refinement_export
    path, profile = pinned_environment
    mathlib_refinement(graph, outcome, path, profile)
    raw = json.dumps(export_view(graph)).encode()
    bundle = json.loads(raw)
    outcome.update(revision=bundle['head'][0], event_hash=bundle['head'][1])
    final, operations = coordinator_report(outcome)
    remove_runtime(path, profile)
    forbid_runtime(monkeypatch)
    result = assess_refinement_export(raw, final, DEFAULT_POLICY,
        literal_target='True', operations=operations)
    assert result['mathematical_outcome'] == 'verified-refinement'
    report = classify_export(raw, final, operations=operations)
    assert report['formal_verified'] is True and report['demonstrated_reuse'] is True
    assert report['mathematical_outcome'] == 'verified-refinement'
