"""Coverage preserves every selected attempt, identities, failures and evidence."""
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from omegaclaw.coverage_probe import load_cases, run_cases, stages
from omegaclaw.tests.test_deployed_refinement import export_view, refinement_export
from omegaclaw.tests.test_lemma_reuse import verified_graph
from omegaclaw.tests.test_refinement_probe import aligned_graph

ROOT = Path(__file__).resolve().parents[3]
MANIFEST = ROOT / 'fixtures/proof_probe/cases.json'


def test_declared_suite_covers_arithmetic_reals_assumptions_and_false_control():
    cases = load_cases(MANIFEST)
    assert {'natural-add-zero', 'real-add-commutativity', 'real-cancel-nonzero', 'logarithm', 'false-control', 'natural-even-square', 'odd-natural-sum'} <= {r['id'] for r in cases}
    assert all(r['spec_sha256'].startswith('sha256:') for r in cases)


def test_all_failed_attempts_and_original_inputs_are_retained(tmp_path):
    calls = []
    def execute(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(returncode=1)
    report = run_cases(ROOT, MANIFEST, tmp_path / 'new', selected=['natural-add-zero', 'false-control'], run=execute)
    assert report['passed'] is False
    assert len(report['cases']) == 2
    assert all(r['execution_status'] == 'deployment-failed' and r['exit_code'] == 1 for r in report['cases'])
    assert all(r['stage_evidence']['stopped_stage'] == 'unobserved' for r in report['cases'])
    assert len({kwargs['env']['COMPOSE_PROJECT_NAME'] for _, kwargs in calls}) == 2
    assert report == json.loads((tmp_path / 'new/coverage.json').read_text())
    with pytest.raises(ValueError, match='empty'): run_cases(ROOT, MANIFEST, tmp_path / 'new', run=execute)


def test_report_cannot_turn_a_nonzero_process_into_success(tmp_path):
    def execute(command, **kwargs):
        directory = Path(command[2])
        (directory / 'report.json').write_text(json.dumps({'passed': True, 'final': {'execution_settled': True}}))
        return SimpleNamespace(returncode=1)
    report = run_cases(ROOT, MANIFEST, tmp_path / 'new', selected=['truth'], run=execute)
    assert report['cases'][0]['passed'] is False


def test_stage_report_retains_alignment_native_replay_and_admission(aligned_graph):
    bundle = export_view(aligned_graph)
    report = stages(json.dumps(bundle).encode(), {'execution_settled': True}, target_claim_id='p1/c-2')
    assert report['stages']['intake']['observed'] is True
    assert report['stages']['alignment']['observed'] is True
    assert report['stages']['replay']['observed'] is True
    assert report['stages']['admission']['observed'] is True
    assert report['stopped_stage'] is None


def test_unknown_case_cannot_launch_a_deployment(tmp_path):
    with pytest.raises(ValueError, match='unknown'):
        run_cases(ROOT, MANIFEST, tmp_path, selected=['misspelled'], run=lambda *a, **k: pytest.fail('unexpected deployment'))


def _retained_case(directory, spec):
    from omegaclaw.service import OperationService
    service = OperationService(directory / 'authority')
    try:
        status = service.submit({'schema_version': 1, 'request_id': 'create', 'workspace': 'reference',
            'operation': 'proof-create', 'arguments': {'spec': json.dumps(spec)}})
        export = service._export(status['proof_id'], 'default')
        (directory / 'proof-export.json').write_bytes(service.artifacts.get(export['export_artifact']))
        (directory / 'report.json').write_text(json.dumps({'passed': True, 'expectation': 'operational',
            'final': {**status, 'execution_settled': True}}))
    finally:
        service.close()


@pytest.mark.parametrize('failure', ['corrupt-export', 'missing-export', 'wrong-theorem'])
def test_evidence_processing_failure_clears_previously_passing_case(tmp_path, failure):
    def execute(command, **kwargs):
        out = Path(command[2])
        spec = json.loads((out / 'theorem-spec-input.json').read_text())
        if failure == 'wrong-theorem':
            spec['theorem'] = 'A different theorem'; spec['targets'] = [spec['theorem']]
        _retained_case(out, spec)
        if failure == 'corrupt-export': (out / 'proof-export.json').write_text('not JSON')
        if failure == 'missing-export': (out / 'proof-export.json').unlink()
        return SimpleNamespace(returncode=0)
    (tmp_path / 'truth.json').write_bytes((ROOT / 'fixtures/proof_probe/truth.json').read_bytes())
    manifest = tmp_path / 'cases.json'
    manifest.write_text(json.dumps({'format': 'persistent-atp-proof-probe-cases-v1',
        'cases': [{'id': 'truth', 'spec': 'truth.json', 'expect': 'operational'}]}))
    report = run_cases(ROOT, manifest, tmp_path / 'new', run=execute)
    assert report['passed'] is False
    assert report['cases'][0]['passed'] is False
    if failure == 'corrupt-export': assert report['cases'][0]['diagnosis'].startswith('JSONDecodeError:')


def test_container_consumes_the_exact_immutable_custom_input(tmp_path):
    from hashlib import sha256
    spec = json.loads((ROOT / 'fixtures/proof_probe/truth.json').read_text())
    spec['theorem'] = 'The proposition False holds.'; spec['targets'] = [spec['theorem']]
    raw = json.dumps(spec, indent=3).encode()
    original = tmp_path / 'truth.json'; original.write_bytes(raw)
    manifest = tmp_path / 'cases.json'
    manifest.write_text(json.dumps({'format': 'persistent-atp-proof-probe-cases-v1',
        'cases': [{'id': 'custom', 'spec': 'truth.json', 'expect': 'operational'}]}))
    def execute(command, **kwargs):
        out = Path(command[2])
        assert command[command.index('--spec') + 1] == '/evidence/theorem-spec-input.json'
        assert (out / 'theorem-spec-input.json').read_bytes() == raw
        original.write_text('{}')  # Mutation after preparation cannot change this run.
        _retained_case(out, spec)
        return SimpleNamespace(returncode=0)
    report = run_cases(ROOT, manifest, tmp_path / 'new', run=execute)
    assert report['passed'] is True
    assert report['cases'][0]['spec_sha256'] == 'sha256:' + sha256(raw).hexdigest()
    assert (tmp_path / 'new/custom/theorem-spec-input.json').read_bytes() == raw


@pytest.mark.parametrize('cleanup_failure', ['exit-code', 'os-error', 'timeout', None])
def test_next_case_requires_successful_teardown_and_retains_failure_evidence(tmp_path, cleanup_failure):
    (tmp_path / 'truth.json').write_bytes((ROOT / 'fixtures/proof_probe/truth.json').read_bytes())
    manifest = tmp_path / 'cases.json'
    manifest.write_text(json.dumps({'format': 'persistent-atp-proof-probe-cases-v1', 'cases': [
        {'id': name, 'spec': 'truth.json', 'expect': 'operational'} for name in ('first', 'second')]}))
    calls = []
    def execute(command, **kwargs):
        if command[0] == 'bash':
            out = Path(command[2])
            calls.append(('case', out.name))
            (out / 'case.override.json').write_text('{}')
            _retained_case(out, json.loads((out / 'theorem-spec-input.json').read_text()))
            return SimpleNamespace(returncode=0)
        assert command[:2] == ['docker', 'compose'] and command[-1] == 'down'
        calls.append(('cleanup', kwargs['env']['COMPOSE_PROJECT_NAME']))
        kwargs['stdout'].write('retained teardown diagnostics\n')
        if cleanup_failure == 'os-error': raise OSError('Docker unavailable during cleanup')
        if cleanup_failure == 'timeout': raise subprocess.TimeoutExpired(command, kwargs['timeout'])
        return SimpleNamespace(returncode=24 if cleanup_failure else 0)
    report = run_cases(ROOT, manifest, tmp_path / 'new', run=execute)
    if cleanup_failure:
        assert [kind for kind, _ in calls] == ['case', 'cleanup']
        assert report['execution_status'] == 'aborted' and report['passed'] is False
        assert report['reason'] == 'CONTAINER_CLEANUP_FAILED'
        assert report['not_started_cases'] == ['second']
        assert len(report['cases']) == 1 and report['cases'][0]['passed'] is False
        if cleanup_failure == 'exit-code': assert report['cases'][0]['cleanup_exit_code'] == 24
        else: assert report['cases'][0]['cleanup_error'] in {'OSError', 'TimeoutExpired'}
        assert not (tmp_path / 'new/second').exists()
    else:
        assert [kind for kind, _ in calls] == ['case', 'cleanup'] * 2
        assert report['execution_status'] == 'completed' and report['passed'] is True
    first = tmp_path / 'new/first'
    assert (first / 'report.json').is_file() and (first / 'proof-export.json').is_file()
    assert (first / 'cleanup.log').read_text() == 'retained teardown diagnostics\n'
    assert json.loads((tmp_path / 'new/coverage.json').read_text()) == report


def test_verified_candidate_and_older_parent_certificate_do_not_hide_latest_parent_failure(refinement_export):
    graph, _ = refinement_export
    graph.view.set_field('p1/c-1', 'status', 'provisional')
    graph.view.add_node('p1/fd-unproved', 'FormalDeclaration', {'claim_id': 'p1/c-1'})
    graph.view.add_node('p1/fr-latest', 'FormalRun', {'status': 'budget-exhausted'})
    graph.view.add_node('p1/al-latest', 'Alignment', {'verdict': 'aligned', 'lifecycle': 'reviewed'})
    for i, (rel, src, dst) in enumerate([
            ('SEARCHES', 'p1/fr-latest', 'p1/fd-unproved'),
            ('ALIGNS_DECLARATION', 'p1/al-latest', 'p1/fd-unproved'), ('ALIGNS_CLAIM', 'p1/al-latest', 'p1/c-1')]):
        graph.view.add_edge(rel, src, dst, 'p1/latest-' + str(i))
    report = stages(json.dumps(export_view(graph)).encode(), {'execution_settled': True, 'formal_verified': False})
    assert report['stopped_stage'] == 'native-search'
    assert report['target']['run_id'] == 'p1/fr-latest'
    candidate = next(row for row in report['claims'] if row['claim_id'] == 'p1/c-2')
    assert candidate['stopped_stage'] is None
    assert any(row['run_id'] == 'p1/fr-latest' and row['stopped_stage'] == 'native-search' for row in report['attempts'])


@pytest.mark.parametrize('verdict,expected', [('ambiguous', 'alignment'), ('aligned', 'native-search')])
def test_newest_parent_declaration_precedes_an_older_search(refinement_export, verdict, expected):
    graph, _ = refinement_export
    graph.view.set_field('p1/c-1', 'status', 'provisional')
    graph.view.add_node('p1/fr-old', 'FormalRun', {'status': 'budget-exhausted'})
    graph.view.add_edge('SEARCHES', 'p1/fr-old', 'p1/fd-parent', 'p1/old-search')
    from commit_gate.ops import UpsertNode, AddEdge
    from commit_gate.canon import chain_hash
    bundle = export_view(graph)
    event = {'proof_id': 'p1', 'ops': [
        UpsertNode('FormalDeclaration', 'p1/fd-newest', {'claim_id': 'p1/c-1'}).to_dict(),
        UpsertNode('Alignment', 'p1/al-newest', {'verdict': verdict, 'lifecycle': 'reviewed'}).to_dict(),
        AddEdge('ALIGNS_CLAIM', 'p1/al-newest', 'p1/c-1', 'p1/newest-claim').to_dict(),
        AddEdge('ALIGNS_DECLARATION', 'p1/al-newest', 'p1/fd-newest', 'p1/newest-declaration').to_dict()]}
    digest = chain_hash(bundle['head'][1], event)
    bundle['chain'].append([2, digest, bundle['head'][1]])
    bundle['events'].append(event); bundle['head'] = [2, digest]
    report = stages(json.dumps(bundle).encode(), {'execution_settled': True})
    assert report['target']['declaration_ids'] == ['p1/fd-newest']
    assert report['target']['run_id'] is None
    assert report['stopped_stage'] == expected
    old = next(row for row in report['attempts'] if row['run_id'] == 'p1/fr-old')
    assert old['declaration_ids'] == ['p1/fd-parent']


def test_manifest_policy_and_all_outcomes_are_retained(tmp_path):
    from omegaclaw.probe_inputs import DEFAULT_POLICY
    policy = tmp_path / 'policy.json'
    policy.write_text(json.dumps(DEFAULT_POLICY))
    calls = []
    def execute(command, **kwargs):
        calls.append(command)
        directory = Path(command[2])
        assert command[command.index('--policy') + 1] == '/evidence/policy-input.json'
        assert json.loads((directory / 'policy-input.json').read_text()) == DEFAULT_POLICY
        policy.write_text('{}')
        return SimpleNamespace(returncode=1)
    report = run_cases(ROOT, MANIFEST, tmp_path / 'new', selected=['natural-even-square', 'odd-natural-sum'],
        policy=str(policy), run=execute)
    assert len(calls) == 2
    assert (tmp_path / 'new/cases-input.json').read_bytes() == MANIFEST.read_bytes()
    assert report['counts'] == {'attempts': 2, 'operational_passes': 0,
        'expectation_passes': 0, 'mathematical_outcomes': {'infrastructure-failure': 2}}
    assert report['evidence_date'] and report['timeout_seconds'] == 600
