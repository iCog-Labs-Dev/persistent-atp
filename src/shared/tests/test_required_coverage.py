"""A green optional suite cannot conceal missing required integration coverage."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

RUNNER = Path(__file__).resolve().parents[3] / "scripts/required-tests.py"


@pytest.mark.parametrize("source,required,expected", [
    ("def test_work(): pass", "test_required.py", True),
    ("import pytest\n@pytest.mark.skip(reason='missing service')\ndef test_work(): pass", "test_required.py", False),
    ("import pytest\npytest.skip('missing driver', allow_module_level=True)", "test_required.py", False),
    ("def test_work(): pass", "missing.py", False),
])
def test_required_execution_gate(tmp_path, source, required, expected):
    (tmp_path / "test_required.py").write_text(source)
    report = tmp_path / "coverage.json"
    result = subprocess.run([sys.executable, str(RUNNER), "--require", required,
        "--report", str(report), "--", "-q", "test_required.py"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert (result.returncode == 0) is expected, result.stdout + result.stderr
    assert json.loads(report.read_text())["passed"] is expected


def test_optional_skips_do_not_disable_required_coverage(tmp_path):
    (tmp_path / "test_required.py").write_text("def test_work(): pass")
    (tmp_path / "test_optional.py").write_text("import pytest\npytest.skip('optional', allow_module_level=True)")
    result = subprocess.run([sys.executable, str(RUNNER), "--require", "test_required.py",
        "--report", str(tmp_path / "coverage.json"), "--", "-q"],
        cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize('minimum,expected', [(1, True), (2, False)])
def test_required_minimum_rejects_accidentally_narrow_selection(tmp_path, minimum, expected):
    (tmp_path / 'test_required.py').write_text('def test_first(): pass\ndef test_second(): pass\n')
    report = tmp_path / 'coverage.json'
    result = subprocess.run([sys.executable, str(RUNNER), '--require', 'test_required.py',
        '--minimum', 'test_required.py=' + str(minimum), '--report', str(report), '--', '-q', '-k', 'first'],
        cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert (result.returncode == 0) is expected
    data = json.loads(report.read_text())
    assert data['minimums']['test_required.py'] == minimum
    assert data['executed']['test_required.py'] == 1


def test_expected_failure_is_not_required_execution(tmp_path):
    (tmp_path / 'test_required.py').write_text('import pytest\n@pytest.mark.xfail\ndef test_x(): assert False\n')
    result = subprocess.run([sys.executable, str(RUNNER), '--require', 'test_required.py',
        '--report', str(tmp_path / 'coverage.json'), '--', '-q'],
        cwd=tmp_path, capture_output=True, text=True, timeout=15)
    assert result.returncode != 0
