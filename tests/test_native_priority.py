"""Verify macos-native-ui runs on hosted xcode-27 and nightly coverage reserves the self-hosted desktop."""
from pathlib import Path

import ci_matrix
import tryout

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/tests.yml").read_text()
NATIVE = WORKFLOW.split("\n  macos-native-ui:", 1)[1]


def test_native_ui_runs_on_hosted_xcode27():
    job = NATIVE.split("\n  ci-gate:", 1)[0]
    assert "needs.changes.outputs.native == 'true'" in job
    assert "runs-on: xcode-27" in job
    assert "*mac-xcode" in job
    assert "matrix: ${{ fromJSON(needs.changes.outputs.desktop) }}" in job
    assert "SUITES: ${{ matrix.suites }}" in job
    suites = {item.split(":")[0] for row in ci_matrix.matrices([], set())["desktop"] for item in row["suites"].split()}
    assert "tests/test_uitest.py" in suites
    assert "tests/test_uitest_l1.py" in suites
    assert "tests/test_uitest_palette.py" in suites
    assert "matrix.name" in job
    assert "NATIVE_UI: ${{ needs.macos-native-ui.result }}" in NATIVE


def test_nightly_coverage_reserves_tryout_desktop():
    nightly = (ROOT / ".github/workflows/nightly.yml").read_text()
    coverage = nightly.split("\n  macos-swift-coverage:", 1)[1]
    assert int(coverage.split("timeout-minutes:")[1].split()[0]) >= (tryout.GUI_WAIT_SECS + sum(tryout.CI_UI_SECS.values())) / 60 + 25
