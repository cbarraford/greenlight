import json
import subprocess
import sys

import pytest

import ci_bench as b


def at(minute):
    return f"2026-12-30T10:{minute:02}:00Z"


def job(name, i, result="success", attempt=1):
    return dict(id=i, name=name, conclusion=result, run_attempt=attempt, runner_name="mac", steps=[],
                created_at=at(0), started_at=at(1), completed_at=at(4))


def test_score():
    jobs = [job(b.SWIFT, 1), job("macos-swift (native-ui-multi)", 2, "failure"),
            job("ci-gate", 3, "failure"), job("ci-gate", 4, attempt=2),
            job("iphone (board)", 5, "cancelled"), job("iphone (live)", 6, attempt=2),
            job("iphone (chief)", 7, None) | {"runner_name": ""}]
    run = dict(number=1, id=1, jobs=jobs, paths=["app/Sources/SettingsHostPanes.swift"], event="pull_request", created_at=at(0))
    jobs[1]["steps"] = [{"name": "native tests", "conclusion": "failure"}]
    again = run | dict(id=2, jobs=[job(b.SWIFT, 8), job("ci-gate", 9)])
    run["conclusion"] = "cancelled"
    report = b.score([run, again], b.stamp(at(0)), b.stamp(at(30)))
    assert report["superseded_candidates"] == 1
    before = b.score([run, again], b.stamp(at(0)) - 60, b.stamp(at(0)))
    assert before["superseded_candidates"] == before["replay"]["runs_with_diff"] == 0
    assert report["failures"]["macos-swift (native-ui-multi) / native tests"] == 1
    assert report["distinct_green"] == 1 and report["green_per_hour"] == 2
    assert report["first_gate"] == {"failure": 1, "success": 1}
    assert report["minutes"] == {"total": 15, "cancelled": 3, "retry": 3}
    assert report["jobs"][b.SWIFT]["wait_min"] == {"n": 2, "p50": 1, "p95": 1}
    assert report["replay"]["avoidable_mac_minutes"] == 3
    assert report["replay"]["missed_failures"] == {1: ["macos-swift (native-ui-multi)"]}
    for start, end in [(0, 4), (5, 30)]:
        assert not b.score([run], b.stamp(at(start)), b.stamp(at(end)))["replay"]["missed_failures"]
    assert b.profile([jobs[0]], b.stamp(at(2)), b.stamp(at(3)))["minutes"]["total"] == 1


def test_mac_pool_utilization_and_retry_cost():
    build = job("iphone (build)", 1) | {"labels": ["xcode-27"]}
    shard = job("iphone (live)", 2, attempt=2) | {"labels": ["self-hosted", "macOS", "mac-headless"]}
    run = dict(id=7, event="push", jobs=[build, shard, job("python-and-lint", 3, attempt=2)])
    report = b.score([run], b.stamp(at(2)), b.stamp(at(12)))
    assert report["runner_minutes"] == {"hosted": 2, "self_hosted": 2}
    assert report["minutes"] == {"total": 4, "retry": 2}
    assert report["retry_minutes_by_job"] == {"iphone (live)": 2}
    assert report["five_slot_utilization"] == 0.04
    del build["labels"]
    report = b.score([run], b.stamp(at(2)), b.stamp(at(12)))
    assert report["runner_minutes"]["unknown"] == 2
    assert report["five_slot_utilization"] is None


def test_retired_shards_count_as_usage_only():
    run = dict(number=1, id=1, event="pull_request", created_at=at(0), paths=["ios/Greenlight/Answer.swift"],
               jobs=[job("iphone (rest)", 1, "failure"), job("iphone (loft-and-widgets)", 2)])
    report = b.score([run], b.stamp(at(0)), b.stamp(at(30)))
    assert report["minutes"]["total"] == 6
    assert report["replay"]["avoidable_mac_minutes"] == 0
    assert report["replay"]["omitted_first_attempt_demand_min"] == 0
    assert not report["replay"]["missed_failures"]


def test_shadow():
    names = [b.SWIFT, *(f"macos-swift (native-ui-{n})" for n in b.ci_matrix.NATIVE),
             *(f"iphone ({n})" for n in (*b.ci_matrix.PHONE, "remaining")), "ci-gate"]
    run = dict(number=None, id=4, event="pull_request", created_at=at(0), shadow="floors,swift/remaining,chief",
               jobs=[job(name, i) for i, name in enumerate(names)])
    report = b.score([run], b.stamp(at(0)), b.stamp(at(30)))
    assert report["replay"]["complete_shadow"] == {"desktop": 1, "ios": 1}
    assert report["replay"]["omitted_first_attempt_demand_min"] == 15
    assert b.score([run], b.stamp(at(4)), b.stamp(at(30)))["replay"]["complete_shadow"] == {"desktop": 1, "ios": 1}
    assert not b.score([run], b.stamp(at(0)), b.stamp(at(4)))["replay"]["complete_shadow"]
    assert b.stamp(at(4)[:-1]) == b.stamp(at(4))
    assert report["unresolved_green_runs"] == [4] and report["distinct_green"] == 0


def test_history(monkeypatch, capsys):
    pr = dict(number=15, head=dict(sha="a", ref="topic"), base=dict(sha="b"))
    run = dict(id=4, pull_requests=[], head_branch="topic", head_sha="a", run_attempt=2,
               event="pull_request", created_at=at(0))
    replies = iter([{"total_count": 2, "workflow_runs": [run, run]},
                    {"total_count": 1, "jobs": [job(b.SWIFT, 1)]},
                    {"total_count": 2, "jobs": [job("ci-gate", 2, attempt=2), job(b.SWIFT, 3, attempt=2) | {"created_at": at(5)}]},
                    [pr], {"files": [{"filename": "app/terminal.html", "previous_filename": "app/old.html"}]},
                    [{"merged_at": at(10), "created_at": at(1)}] + [{"merged_at": None, "updated_at": at(2)}] * 99])

    def gh(cmd, timeout):
        assert cmd[:2] == ["gh", "api"] and timeout > 0
        return json.dumps(next(replies))

    monkeypatch.setattr(subprocess, "check_output", gh)
    monkeypatch.setattr(sys, "argv", ["ci_bench", "--hours", "1", "--end", at(30)])
    b.main()
    result = json.loads(capsys.readouterr().out)
    assert result["merges_truncated"]
    assert result["minutes"] == {"total": 3}
    assert result["retry_minutes_by_job"] == {}
    assert result["merge_latency_min"]["p50"] == 9
    assert result["distinct_green"] == 1 and result["replay"]["runs_with_diff"] == 1
    monkeypatch.setattr(b, "api", lambda _: {"total_count": 1001})
    with pytest.raises(ValueError):
        b.runs(0, 100)
    with pytest.raises(ValueError):
        b.load(run)


@pytest.mark.parametrize("shadow", ["Shadow obsolete", "Shadow  / ", "Shadow x/y/z", "Shadow floors/rest", "Shadow old/chief"])
def test_missing_commit_and_malformed_shadow(monkeypatch, capsys, shadow):
    def api(path):
        if path.endswith("/jobs?per_page=100"):
            changes = job("changes", 2) | {"steps": [{"name": shadow, "conclusion": "success"}]}
            return {"total_count": 2, "jobs": [job(b.SWIFT, 1), changes]}
        if path.startswith("compare/"):
            raise subprocess.TimeoutExpired("gh", 45)
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(b, "api", api)
    run = b.load(dict(id=1, pull_requests=[], event="pull_request", head_sha="a", run_attempt=1))
    assert not run["shadow"] and not run["number"] and "paths" not in run
    assert not b.replay(run, {}, 0, 1)["omitted"]
    run["pull_requests"] = [dict(number=3, head=dict(sha="a"), base=dict(sha="b"))]
    assert "paths" not in b.load(run)
    assert capsys.readouterr().err.count("Replay may be incomplete") == 2
