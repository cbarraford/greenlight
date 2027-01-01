"""Verify macos-native-ui routes dynamically (with xcode-27 fallback) and nightly reserves mac-gui."""
from pathlib import Path

import tryout

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/tests.yml").read_text()
NATIVE = WORKFLOW.split("\n  macos-native-ui:", 1)[1]


def test_native_ui_uses_dynamic_mac_routes_with_lock():
    job = NATIVE.split("\n  ci-gate:", 1)[0]
    assert "needs.changes.outputs.native == 'true'" in job
    runs_on = next(line for line in job.splitlines() if line.strip().startswith("runs-on:"))
    assert "github.event.pull_request.head.repo.full_name == github.repository" in runs_on
    assert "fromJSON(needs.changes.outputs.mac_routes).native[matrix.name]" in runs_on
    assert "|| 'xcode-27'" in runs_on
    assert "*mac-xcode" in job
    assert "ci_mac_route.py with-lock gui" in job
    assert "tests/test_uitest.py" in job
    assert "tests/test_uitest_l1.py" in job
    assert "tests/test_uitest_palette.py" in job
    assert "matrix.name" in job
    assert "NATIVE_UI: ${{ needs.macos-native-ui.result }}" in NATIVE


def test_nightly_coverage_reserves_tryout_desktop():
    nightly = (ROOT / ".github/workflows/nightly.yml").read_text()
    coverage = nightly.split("\n  macos-swift-coverage:", 1)[1]
    assert "runs-on: [self-hosted, macOS, mac-gui]" in coverage
    assert int(coverage.split("timeout-minutes:")[1].split()[0]) >= (tryout.GUI_WAIT_SECS + sum(tryout.CI_UI_SECS.values())) / 60 + 25
