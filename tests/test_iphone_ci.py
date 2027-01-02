"""Tests for scripts/iphone_ci.py: diff-to-shard selection, workflow hunk scoping, and fail-closed guards."""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import iphone_ci

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/tests.yml").read_text()


def test_widget_failures_can_retry_without_the_catch_all():
    for path in (
        "ios/GreenlightUITests/AnswersOnHome.swift",
        "ios/GreenlightUITests/RunwayOnHome.swift",
        "ios/GreenlightUITests/CenterRedraw.swift",
    ):
        assert iphone_ci.select_shards([path]) == ["widgets"], path
    assert iphone_ci.select_shards(["ios/GreenlightUITests/AnswersOnHome.swift", "ios/GreenlightTests/Widget.swift"]) == ["unit", "widgets"]
    assert iphone_ci.select_shards(["ios/Greenlight/Push.swift"]) == ["unit", "pair-and-answer", "widgets"]
    shard = iphone_ci.SHARDS["widgets"]
    expected = [
        "GreenlightUITests/AnswersOnHome",
        "GreenlightUITests/RunwayOnHome",
        "GreenlightUITests/CenterOnHome",
        "GreenlightUITests/CenterRedraw",
    ]
    assert shard["flag"] == "--only" and shard["tests"].split(",") == expected
    assert set(expected) <= set(iphone_ci.SHARDS["remaining"]["tests"].split(","))


def test_unrelated_diffs_skip_iphone_ci():
    for paths in (
        ["README.md"],
        ["docs/iphone.md"],
        ["scripts/dash.py", "tests/test_dash.py"],
        ["app/Sources/App.swift", "app/dashboard.html"],
        ["ios/README.md"],
    ):
        assert iphone_ci.select_shards(paths) == [], paths


def test_unit_only_and_scoped_diffs_select_minimal_shards():
    assert iphone_ci.select_shards(["ios/GreenlightTests/Parsing.swift"]) == ["unit"]
    assert iphone_ci.select_shards(["ios/GreenlightTests/Widget.swift", "ios/GreenlightUITests/Notifications.swift"]) == ["unit"]
    assert iphone_ci.select_shards(["scripts/phone_center.py"]) == ["remaining", "board", "live", "widgets"]
    assert iphone_ci.select_shards(["scripts/phone_chief.py", "ios/Greenlight/Chief.swift"]) == ["remaining", "board", "chief", "live", "widgets"]
    assert iphone_ci.select_shards(["scripts/phone_chief.py"]) == ["chief", "live"]
    assert iphone_ci.select_shards(["scripts/phone_live.py"]) == ["live"]
    assert iphone_ci.select_shards(["ios/Greenlight/Live.swift"]) == ["live"]
    assert iphone_ci.select_shards(["scripts/phone_runway.py", "ios/Greenlight/Runway.swift"]) == ["remaining", "widgets"]
    assert iphone_ci.select_shards(["scripts/away.py"]) == ["remaining", "widgets"]
    assert iphone_ci.select_shards(["ios/Widget/Widget.swift"]) == ["remaining", "widgets"]
    assert iphone_ci.select_shards(["ios/Greenlight/Hex.swift"]) == ["unit", "board", "widgets"]
    assert iphone_ci.select_shards(["ios/Greenlight/Push.swift"]) == ["unit", "pair-and-answer", "widgets"]
    assert iphone_ci.select_shards(["ios/GreenlightUITests/PairAndAnswer.swift"]) == ["pair-and-answer"]
    assert iphone_ci.select_shards(["tests/chief_standin.py"]) == ["chief", "live"]
    assert iphone_ci.select_shards(["tests/voice_standin.py"]) == ["live"]
    # Cross-feature Swift views cover every shard whose UI or unit tests exercise them.
    assert iphone_ci.select_shards(["ios/Greenlight/Chief.swift"]) == ["remaining", "board", "chief", "live", "widgets"]
    assert iphone_ci.select_shards(["ios/Greenlight/Goals.swift"]) == ["remaining", "pair-and-answer", "board", "live", "widgets"]
    assert iphone_ci.select_shards(["ios/Greenlight/Answer.swift"]) == ["remaining", "pair-and-answer", "board", "chief", "widgets"]
    assert iphone_ci.select_shards(["ios/Greenlight/Hosts.swift"]) == ["remaining", "pair-and-answer", "board", "widgets"]
    assert iphone_ci.select_shards(["ios/Greenlight/Pair.swift"]) == list(iphone_ci.ALL_UI_SHARDS)
    assert iphone_ci.select_shards(["ios/Greenlight/Loft.swift"]) == list(iphone_ci.ALL_UI_SHARDS)


def test_shared_mac_sources_and_unknown_ios_files_are_covered():
    assert iphone_ci.select_shards(["app/Sources/LiveWebSocket.swift"]) == ["unit", "live"]
    assert iphone_ci.select_shards(["app/Sources/GeminiLive.swift"]) == ["unit", "live"]
    assert iphone_ci.select_shards(["app/Sources/Tokens.swift"]) == list(iphone_ci.ALL_UI_SHARDS)
    # Unknown files under ios/ or scripts/phone_*.py fail closed to the full matrix.
    assert iphone_ci.select_shards(["ios/Greenlight/BrandNewView.swift"]) == list(iphone_ci.ALL_UI_SHARDS)
    assert iphone_ci.select_shards(["scripts/phone_future.py"]) == list(iphone_ci.ALL_UI_SHARDS)
    assert iphone_ci.select_shards(["ios/Greenlight/API.swift"]) == list(iphone_ci.ALL_UI_SHARDS)
    assert iphone_ci.select_shards(["scripts/ci_mac_route.py"]) == list(iphone_ci.ALL_UI_SHARDS)
    # When `remaining` is selected, standalone `unit` is subsumed because `remaining` runs GreenlightTests too.
    assert iphone_ci.select_shards(["ios/GreenlightTests/Parsing.swift", "ios/Greenlight/Runway.swift"]) == ["remaining", "widgets"]


def test_workflow_diff_only_triggers_iphone_when_iphone_or_header_blocks_change():
    sample = "\n".join([
        "name: tests",
        "on: [pull_request]",
        "jobs:",
        "  changes:",
        "    runs-on: ubuntu-latest",
        "  python-and-lint:",
        "    runs-on: ubuntu-latest",
        "    timeout-minutes: 25",
        "  iphone-build:",
        "    runs-on: xcode-27",
        "  iphone:",
        "    runs-on: xcode-27",
        "  macos-swift:",
        "    runs-on: xcode-27",
        "  ci-gate:",
        "    runs-on: ubuntu-latest",
        "  iphone-build-route:",
        "    runs-on: ubuntu-latest",
        "  iphone-test-route:",
        "    runs-on: ubuntu-latest",
        "  iphone-self:",
        "    runs-on: xcode-27",
    ]) + "\n"
    # Editing python-and-lint (line 8) or macos-swift (line 14) does NOT affect iPhone.
    assert iphone_ci.workflow_diff_affects_iphone(sample, sample, "@@ -8,1 +8,1 @@\n") is False
    assert iphone_ci.workflow_diff_affects_iphone(sample, sample, "@@ -14,1 +14,1 @@\n") is False
    # Editing header (line 2), changes (line 5), iphone-build (line 10), iphone (line 12), or ci-gate (line 16) DOES affect iPhone.
    for line in (2, 5, 10, 12, 16, 18, 20):
        assert iphone_ci.workflow_diff_affects_iphone(sample, sample, f"@@ -{line},1 +{line},1 @@\n") is True
    # Missing expected job blocks fails closed.
    assert iphone_ci.workflow_diff_affects_iphone("jobs:\n  other:\n    runs-on: x\n", sample, "@@ -1,1 +1,1 @@\n") is True
    # Unparseable non-empty diff fails closed.
    assert iphone_ci.workflow_diff_affects_iphone(sample, sample, "Binary files differ\n") is True
    # Pure insertion immediately after `iphone` (old_cnt=0 at line 12, new lines inside a new unrelated job) does NOT affect iPhone.
    after_iphone = sample.replace("  macos-swift:\n", "  extra-linux:\n    runs-on: ubuntu-latest\n  macos-swift:\n")
    assert iphone_ci.workflow_diff_affects_iphone(sample, after_iphone, "@@ -12,0 +13,2 @@\n") is False
    # Pure insertion inside `iphone` DOES affect iPhone.
    in_iphone = sample.replace("    runs-on: xcode-27\n  macos-swift:", "    runs-on: xcode-27\n    timeout-minutes: 45\n  macos-swift:")
    assert iphone_ci.workflow_diff_affects_iphone(sample, in_iphone, "@@ -12,0 +13,1 @@\n") is True
    # Pure deletion inside `iphone` (new_cnt=0) DOES affect iPhone.
    assert iphone_ci.workflow_diff_affects_iphone(in_iphone, sample, "@@ -13,1 +12,0 @@\n") is True


def test_iphone_ci_is_stateless_in_diag():
    import diag

    assert "iphone_ci" in diag.STATELESS


def test_real_workflow_has_all_expected_job_blocks():
    ranges = iphone_ci._job_ranges(WORKFLOW)
    assert set(ranges) >= iphone_ci.WORKFLOW_IPHONE_JOBS
    assert "iphone-self" in iphone_ci.WORKFLOW_IPHONE_JOBS
    assert "python-and-lint" in ranges and "macos-swift" in ranges
    # An edit confined to `iphone-self` must trigger iPhone CI.
    start, _ = ranges["iphone-self"]
    assert iphone_ci.workflow_diff_affects_iphone(WORKFLOW, WORKFLOW, f"@@ -{start + 1},1 +{start + 1},1 @@\n") is True


def test_cli_git_repo_and_github_output(tmp_path, capsys):
    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
            cwd=tmp_path, check=True, capture_output=True,
        )

    git("init", "-q")
    wf = tmp_path / ".github/workflows/tests.yml"
    wf.parent.mkdir(parents=True)
    wf.write_text(WORKFLOW)
    git("add", ".")
    git("commit", "-qm", "base")

    # 1. Edit only python-and-lint timeout in tests.yml -> skips iPhone.
    wf.write_text(WORKFLOW.replace("timeout-minutes: 25", "timeout-minutes: 26", 1))
    git("add", ".")
    git("commit", "-qm", "py timeout")
    out_file = tmp_path / "gh_out"
    assert iphone_ci.main(["--cwd", str(tmp_path), "--repo", "cbarraford/greenlight", "--event", "pull_request", "--github-output", str(out_file)]) == 0
    assert out_file.read_text() == "iphone=false\niphone_matrix=[]\n"

    # 2. Edit iphone-build timeout in tests.yml -> runs full matrix.
    wf.write_text(wf.read_text().replace("timeout-minutes: 25", "timeout-minutes: 26", 1))
    git("add", ".")
    git("commit", "-qm", "iphone build timeout")
    out_file.write_text("")
    assert iphone_ci.main(["--cwd", str(tmp_path), "--repo", "cbarraford/greenlight", "--event", "pull_request", "--github-output", str(out_file)]) == 0
    lines = dict(line.split("=", 1) for line in out_file.read_text().splitlines())
    assert lines["iphone"] == "true"
    assert [m["shard"] for m in json.loads(lines["iphone_matrix"])] == list(iphone_ci.ALL_UI_SHARDS)

    # 3. Scoped phone_center.py change -> remaining + board + live + widgets; non-PR event skips.
    pc = tmp_path / "scripts/phone_center.py"
    pc.parent.mkdir(parents=True, exist_ok=True)
    pc.write_text("# center\n")
    git("add", ".")
    git("commit", "-qm", "phone center")
    assert iphone_ci.main(["--cwd", str(tmp_path), "--repo", "cbarraford/greenlight", "--event", "pull_request", "--github-output", ""]) == 0
    got = json.loads(capsys.readouterr().out)
    assert got["iphone"] is True and got["shards"] == ["remaining", "board", "live", "widgets"]

    assert iphone_ci.main(["--cwd", str(tmp_path), "--repo", "cbarraford/greenlight", "--event", "push", "--github-output", ""]) == 0
    assert json.loads(capsys.readouterr().out)["iphone"] is False

    # 3b. Daily 05:17 UTC schedule runs all 5 UI shards; other schedules skip iPhone.
    assert iphone_ci.main(["--cwd", str(tmp_path), "--repo", "cbarraford/greenlight", "--event", "schedule", "--cron", "17 5 * * *", "--github-output", ""]) == 0
    assert json.loads(capsys.readouterr().out)["shards"] == list(iphone_ci.ALL_UI_SHARDS)
    assert iphone_ci.main(["--cwd", str(tmp_path), "--repo", "cbarraford/greenlight", "--event", "schedule", "--cron", "17 2,8,11,14,17,20,23 * * *", "--github-output", ""]) == 0
    assert json.loads(capsys.readouterr().out)["iphone"] is False

    # 4. Bad git ref fails closed to full matrix on PR.
    assert iphone_ci.main(["--cwd", str(tmp_path), "--base", "does-not-exist", "--repo", "cbarraford/greenlight", "--event", "pull_request", "--github-output", ""]) == 0
    assert json.loads(capsys.readouterr().out)["shards"] == list(iphone_ci.ALL_UI_SHARDS)
