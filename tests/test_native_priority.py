"""Exercise the Actions dispatcher with recorded check shapes, without sleeping or calling GitHub."""
import json
import os
import subprocess
from pathlib import Path
from textwrap import dedent

WORKFLOW = (Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml").read_text()
DISPATCH, NATIVE = WORKFLOW.split("\n  native-dispatch:", 1)[1].split("\n  macos-native-ui:", 1)
SCRIPT = dedent(DISPATCH.split("run: |\n", 1)[1])


def check(status, number=2, fork=False, name="macos-swift (native-ui)"):
    return {"number": number, "isCrossRepository": fork,
            "statusCheckRollup": [{"name": name, "workflowName": "tests", "status": status}]}


def dispatch(tmp_path, *responses, slots=1):
    for i, data in enumerate(responses):
        (tmp_path / str(i)).write_text(json.dumps(data))
    # Each poll consumes the next response. A missing response models an API failure.
    stub = """
    sleep() { SECONDS=$((SECONDS + $1)); }
    timeout() { shift; "$@"; }
    gh() {
      i=$(wc -l < polls | tr -d ' ')
      echo poll >> polls
      cat "$i"
    }
    """
    polls = tmp_path / "polls"
    polls.write_text("")
    result = subprocess.run(["bash", "-ec", stub + SCRIPT], cwd=tmp_path, text=True, capture_output=True,
                            env={**os.environ, "PR": "1", "SLOTS": str(slots), "GITHUB_REPOSITORY": "test/test"},
                            check=True)
    return len(polls.read_text().splitlines()), "::warning::" in result.stdout


def test_ordinary_dispatch(tmp_path):
    idle = [check("COMPLETED"), check("IN_PROGRESS", fork=True), check("QUEUED", number=1),
            check("QUEUED", name="macos-swift (swift)")]
    assert dispatch(tmp_path, [check("QUEUED")], [check("IN_PROGRESS")], idle) == (3, False)


def test_second_mac(tmp_path):
    assert dispatch(tmp_path, [check("IN_PROGRESS")], slots=2) == (1, False)


def test_invalid_capacity_still_waits(tmp_path):
    assert dispatch(tmp_path, [check("IN_PROGRESS")], [], slots="bad") == (2, True)


def test_dispatch_api_outage(tmp_path):
    assert dispatch(tmp_path) == (3, True)


def test_priority_and_forks_bypass_wait_only():
    assert "needs.changes.outputs.native == 'true'" in DISPATCH
    assert "needs.changes.outputs.native == 'true'" in NATIVE.split("\n  ci-gate:", 1)[0]
    assert "github.event.pull_request.head.repo.full_name == github.repository" in DISPATCH
    assert "!contains(github.event.pull_request.labels.*.name, 'ci-priority')" in DISPATCH
    assert "queue: max" in DISPATCH
    assert "needs.native-dispatch.result == 'skipped'" in NATIVE
    assert "macos-latest" in NATIVE
    assert "NATIVE_UI: ${{ needs.macos-native-ui.result }}" in NATIVE


def test_native_ci_reserves_the_tryout_desktop():
    job = NATIVE.split("\n  ci-gate:", 1)[0]
    assert 'UITEST_BINARY="$RUNNER_TEMP/Greenlight-ci" exec python3 -u scripts/tryout.py _ci-ui' in job
    assert "exec python3 -u tests/test_uitest" not in job
    nightly = (Path(__file__).resolve().parents[1] / ".github/workflows/nightly.yml").read_text()
    coverage = nightly.split("\n  macos-swift-coverage:", 1)[1]
    assert int(job.split("timeout-minutes:")[1].split()[0]) >= 30 + 7 + 5 + 5 + 8
    assert int(coverage.split("timeout-minutes:")[1].split()[0]) >= 30 + 7 + 5 + 5 + 13
