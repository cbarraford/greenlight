"""Unit and real-code-path tests for dynamic capacity-aware macOS runner routing (scripts/ci_mac_route.py)."""
from __future__ import annotations

import http.server
import json
import re
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_mac_route  # noqa: E402
import tryout  # noqa: E402
from _gl.quick_http import QuickHTTPServer  # noqa: E402
from test_ci_parity import _fake_github_api  # noqa: E402

WORKFLOW = (ROOT / ".github/workflows/tests.yml").read_text(encoding="utf-8")
SAME_REPO_GUARD = (
    "(github.repository == 'cbarraford/greenlight' || vars.USE_SELF_HOSTED == 'true')"
    " && (github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository)"
)


def _runner(
    name: str,
    *,
    os_name: str = "macOS",
    status: str = "online",
    busy: bool = False,
    labels: tuple[str, ...] = (),
    default_labels: tuple[str, ...] | None = None,
):
    base = ("self-hosted", os_name) if default_labels is None else default_labels
    return {
        "name": name,
        "os": os_name,
        "status": status,
        "busy": busy,
        "labels": [{"name": lab} for lab in (*base, *labels)],
    }


def _parse_route_outputs(out: str):
    kv = dict(line.split("=", 1) for line in out.splitlines() if "=" in line)
    res = {"mac_routes": json.loads(kv["mac_routes"])}
    if "iphone_self_matrix" in kv:
        res["iphone_self_matrix"] = json.loads(kv["iphone_self_matrix"])
    if "iphone_hosted_matrix" in kv:
        res["iphone_hosted_matrix"] = json.loads(kv["iphone_hosted_matrix"])
    return res


def test_default_routes_are_all_hosted():
    r = ci_mac_route.default_routes()
    assert r["swift"] == "xcode-27"
    assert set(r["native"]) == {"settings", "floors", "multi"}
    assert all(v == "xcode-27" for v in r["native"].values())
    assert set(r["iphone"]) == {"remaining", "live", "board", "chief", "pair-and-answer", "unit"}
    assert all(v == "xcode-27" for v in r["iphone"].values())


def test_plan_routes_three_macs_no_double_booking():
    runners = [
        _runner("desktop-1", labels=("mac-gui",)),
        _runner("dual-1", labels=("mac-gui", "mac-headless")),
        _runner("laptop-1", labels=("mac-headless",)),
        _runner("linux-1", os_name="Linux", labels=("slot-1",)),
        _runner("busy-mac", busy=True, labels=("mac-gui", "mac-headless")),
        _runner("offline-mac", status="offline", labels=("mac-gui", "mac-headless")),
    ]
    routes, summary = ci_mac_route.plan_routes(runners, want_app=True, want_native=True, want_iphone=True)
    assert routes["build"] == "xcode-27"
    # 2 idle gui (desktop-1 + dual-1) + 1 bounded queue slot (online_gui=3 >= 2, queued_gui=0) take all 3 native shards;
    # laptop-1 takes swift without double-booking; all iphone shards overflow to xcode-27.
    assert routes["native"]["multi"] == ci_mac_route.SELF_GUI
    assert routes["native"]["floors"] == ci_mac_route.SELF_GUI
    assert routes["native"]["settings"] == ci_mac_route.SELF_GUI
    assert routes["swift"] == ci_mac_route.SELF_HEADLESS
    assert all(v == "xcode-27" for v in routes["iphone"].values())
    assert summary == {
        "idle_gui": 2,
        "idle_headless": 2,
        "queued_gui": 0,
        "queued_headless": 0,
        "native_self": 3,
        "swift_self": 1,
        "iphone_self": 0,
    }


def test_plan_routes_requires_full_label_set_case_insensitively_and_ignores_malformed():
    runners = [
        # Registered with --no-default-labels: missing "macOS" or "self-hosted" cannot match runs-on
        _runner("missing-macos", default_labels=("self-hosted",), labels=("mac-gui",)),
        _runner("missing-self-hosted", default_labels=("macOS",), labels=("mac-headless",)),
        # Mixed-case full label sets match GitHub Actions case-insensitive label matching
        _runner("mixed-gui", default_labels=("Self-Hosted", "MACOS"), labels=("Mac-GUI",)),
        _runner("mixed-headless", default_labels=("SELF-HOSTED", "macos"), labels=("MAC-HEADLESS",)),
        # Malformed entries and missing/null busy must never crash or count as idle
        None,
        42,
        {"os": 123, "status": "online", "busy": False, "labels": ["self-hosted", "macOS", "mac-gui"]},
        {"os": "macOS", "status": "online", "labels": [{"name": "self-hosted"}, {"name": "macOS"}, {"name": "mac-gui"}]},
        {"os": "macOS", "status": "online", "busy": None, "labels": ["self-hosted", "macOS", "mac-headless"]},
        {"os": "macOS", "status": "online", "busy": False, "labels": 123},
    ]
    routes, summary = ci_mac_route.plan_routes(runners, want_app=True, want_native=True, want_iphone=False)
    # Only 1 online gui Mac -> strictly idle-only, longest-first (multi takes the 1 slot).
    assert routes["native"]["multi"] == ci_mac_route.SELF_GUI
    assert routes["native"]["floors"] == "xcode-27"
    assert routes["native"]["settings"] == "xcode-27"
    assert routes["swift"] == ci_mac_route.SELF_HEADLESS
    assert summary == {
        "idle_gui": 1,
        "idle_headless": 1,
        "queued_gui": 0,
        "queued_headless": 0,
        "native_self": 1,
        "swift_self": 1,
        "iphone_self": 0,
    }


def test_plan_routes_iphone_only_uses_headless_and_dual_longest_first():
    runners = [
        _runner("desktop-1", labels=("mac-gui",)),
        _runner("dual-1", labels=("mac-gui", "mac-headless")),
        _runner("laptop-1", labels=("mac-headless",)),
    ]
    routes, summary = ci_mac_route.plan_routes(runners, want_app=False, want_native=False, want_iphone=True,
                                               selected=set(ci_mac_route.IPHONE_SHARDS))
    assert routes["swift"] == "xcode-27"
    assert all(v == "xcode-27" for v in routes["native"].values())
    assert routes["iphone"]["remaining"] == ci_mac_route.SELF_HEADLESS
    assert routes["iphone"]["live"] == ci_mac_route.SELF_HEADLESS
    assert routes["iphone"]["board"] == "xcode-27"
    assert routes["iphone"]["chief"] == "xcode-27"
    assert routes["iphone"]["pair-and-answer"] == "xcode-27"
    assert summary["iphone_self"] == 2


def test_plan_routes_sleeping_laptop_and_busy_gui_falls_back_cleanly():
    runners = [
        _runner("desktop-1", busy=True, labels=("mac-gui",)),
        _runner("dual-1", labels=("mac-gui", "mac-headless")),
        _runner("laptop-1", status="offline", labels=("mac-headless",)),
    ]
    # 2 online gui Macs (1 idle dual-1 + 1 busy desktop-1, queued_gui=0): multi takes dual-1, floors queues 1 locally,
    # settings + swift spill to xcode-27 (zero double-booking of dual-1).
    routes, summary = ci_mac_route.plan_routes(runners, want_app=True, want_native=True, want_iphone=False)
    assert routes["native"]["multi"] == ci_mac_route.SELF_GUI
    assert routes["native"]["floors"] == ci_mac_route.SELF_GUI
    assert routes["native"]["settings"] == "xcode-27"
    assert routes["swift"] == "xcode-27"
    assert summary["native_self"] == 2 and summary["swift_self"] == 0


def test_busy_desktop_pools_still_use_hosted_runners():
    runners = [_runner(name, busy=True, labels=("mac-gui", "mac-headless")) for name in ("mini", "mgmt")]
    # Single busy gui Mac -> strictly hosted fallback (no queuing behind a lone Mac).
    assert ci_mac_route.plan_routes(runners[:1])[0] == ci_mac_route.default_routes()
    # Two busy gui Macs when another run already has a queued mac-gui job -> strictly hosted fallback (no pileup).
    assert ci_mac_route.plan_routes(runners, queued_gui=1)[0] == ci_mac_route.default_routes()


def test_busy_desktop_pools_queue_one_native_shard_when_queue_empty():
    runners = [_runner(name, busy=True, labels=("mac-gui", "mac-headless")) for name in ("mini", "mgmt")]
    # Two busy gui Macs and zero queued -> queue at most 1 native-ui shard (longest-first: multi), spill the rest.
    r_busy, s_busy = ci_mac_route.plan_routes(runners)
    assert r_busy["native"] == {"multi": ci_mac_route.SELF_GUI, "floors": "xcode-27", "settings": "xcode-27"}
    assert r_busy["swift"] == "xcode-27"
    assert s_busy["native_self"] == 1


def test_queued_demand_subtracts_idle_slots_without_double_booking_dual_macs():
    dual_idle = [_runner(name, labels=("mac-gui", "mac-headless")) for name in ("mini", "mgmt")]
    # One dual Mac is already spoken for by another run's queued mac-gui job:
    # native gets only the 1 remaining idle Mac (multi), and swift gets 0 (not the spoken-for dual Mac!).
    r, s = ci_mac_route.plan_routes(dual_idle, want_app=True, want_native=True, queued_gui=1)
    assert r["native"] == {"multi": ci_mac_route.SELF_GUI, "floors": "xcode-27", "settings": "xcode-27"}
    assert r["swift"] == "xcode-27"
    assert s["native_self"] == 1 and s["swift_self"] == 0 and s["queued_gui"] == 1

    # Even when want_native=False, a queued mac-gui job still reserves 1 dual Mac away from iphone/swift.
    r2, s2 = ci_mac_route.plan_routes(
        dual_idle, want_app=False, want_native=False, want_iphone=True,
        selected={"remaining", "live", "board", "chief", "pair-and-answer"}, queued_gui=1,
    )
    assert s2["iphone_self"] == 1
    assert r2["iphone"]["remaining"] == ci_mac_route.SELF_HEADLESS
    assert r2["iphone"]["live"] == "xcode-27"

    # Symmetric: 2 queued GUI jobs reserve both idle dual Macs AND suppress dedicated iPhone busy-pool queueing.
    r2b, s2b = ci_mac_route.plan_routes(
        dual_idle, want_app=False, want_native=False, want_iphone=True,
        selected={"remaining", "live"}, queued_gui=2,
    )
    assert r2b == ci_mac_route.default_routes() and s2b["iphone_self"] == 0

    # Symmetric: queued headless jobs reserve dual Macs BEFORE native routing and suppress native queue allowance.
    r_hl2, s_hl2 = ci_mac_route.plan_routes(dual_idle, want_app=True, want_native=True, queued_headless=2)
    assert r_hl2 == ci_mac_route.default_routes() and s_hl2["native_self"] == 0 and s_hl2["swift_self"] == 0

    # Single idle dual Mac with 1 queued headless job -> native must not double-book it.
    r_hl1, s_hl1 = ci_mac_route.plan_routes(dual_idle[:1], want_app=True, want_native=True, queued_headless=1)
    assert r_hl1 == ci_mac_route.default_routes() and s_hl1["native_self"] == 0

    # Two busy dual Macs with queued headless demand -> native must not queue on top; with queued gui -> iPhone must not queue.
    dual_busy = [_runner(name, busy=True, labels=("mac-gui", "mac-headless")) for name in ("mini", "mgmt")]
    assert ci_mac_route.plan_routes(dual_busy, queued_headless=1)[0] == ci_mac_route.default_routes()
    assert ci_mac_route.plan_routes(
        dual_busy, want_app=False, want_native=False, want_iphone=True, selected={"remaining", "live"}, queued_gui=1,
    )[0] == ci_mac_route.default_routes()

    # Dedicated headless_only absorbs queued_headless=1 without reducing dual-Mac native capacity.
    mixed = [*dual_idle, _runner("laptop-1", labels=("mac-headless",))]
    r_mix, s_mix = ci_mac_route.plan_routes(mixed, want_app=True, want_native=True, queued_headless=1)
    assert s_mix["native_self"] == 3 and s_mix["swift_self"] == 0

    # Queued headless demand suppresses busy-pool queueing on dedicated iPhone dispatch.
    busy_headless = [_runner(name, busy=True, labels=("mac-headless",)) for name in ("mini", "mgmt")]
    r3, s3 = ci_mac_route.plan_routes(
        busy_headless, want_app=False, want_native=False, want_iphone=True,
        selected={"remaining", "live"}, queued_headless=1,
    )
    assert r3 == ci_mac_route.default_routes() and s3["iphone_self"] == 0

    # 3 idle headless Macs + 5 selected shards -> partition puts 3 in self-hosted pool and 2 in hosted pool.
    three_headless = [_runner(name, labels=("mac-headless",)) for name in ("mini", "mgmt", "cb-mbp-m2")]
    matrix = [{"shard": s} for s in ("remaining", "pair-and-answer", "board", "chief", "live")]
    r4, s4 = ci_mac_route.plan_routes(
        three_headless, want_app=False, want_native=False, want_iphone=True,
        selected={e["shard"] for e in matrix},
    )
    assert s4["iphone_self"] == 3
    self_m, hosted_m = ci_mac_route.partition_iphone_matrix(matrix, r4)
    assert [e["shard"] for e in self_m] == ["remaining", "board", "live"]
    assert [e["shard"] for e in hosted_m] == ["pair-and-answer", "chief"]
    # Unknown shards must fail safe to hosted even under default_routes().
    self_u, hosted_u = ci_mac_route.partition_iphone_matrix(
        [{"shard": "unknown-shard"}, {"shard": "remaining"}], ci_mac_route.default_routes(),
    )
    assert self_u == [] and [e["shard"] for e in hosted_u] == ["unknown-shard", "remaining"]


def test_dispatch_refresh_uses_only_selected_suites(monkeypatch, capsys):
    runners = [_runner("mini", labels=("mac-gui", "mac-headless")), _runner("mgmt", labels=("mac-headless",))]
    monkeypatch.setattr(ci_mac_route, "fetch_runners", lambda *_: runners)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    for key, value in {"SAME_REPO": "true", "RUNNERS_READ_TOKEN": "tok", "GITHUB_REPOSITORY": "octo/repo",
                       "WANT_APP": "false", "WANT_NATIVE": "false", "WANT_IPHONE": "true"}.items():
        monkeypatch.setenv(key, value)

    def route(matrix):
        monkeypatch.setenv("IPHONE_MATRIX", matrix)
        assert ci_mac_route.cmd_route() == 0
        return _parse_route_outputs(capsys.readouterr().out)["mac_routes"]

    assert route("")["build"] == ci_mac_route.SELF_HEADLESS
    # Partitioned matrix outputs split self-hosted and hosted shards so hosted strictly keeps max-parallel: 2.
    monkeypatch.setenv("IPHONE_MATRIX", json.dumps([{"shard": s} for s in ("remaining", "pair-and-answer", "board", "chief", "live")]))
    assert ci_mac_route.cmd_route() == 0
    split = _parse_route_outputs(capsys.readouterr().out)
    assert [e["shard"] for e in split["iphone_self_matrix"]] == ["remaining", "live"]
    assert [e["shard"] for e in split["iphone_hosted_matrix"]] == ["pair-and-answer", "board", "chief"]
    # All-self, all-hosted (fork/API fallback), empty [], and malformed matrix boundary cases.
    monkeypatch.setenv("IPHONE_MATRIX", json.dumps([{"shard": "remaining"}, {"shard": "live"}]))
    assert ci_mac_route.cmd_route() == 0
    all_self = _parse_route_outputs(capsys.readouterr().out)
    assert [e["shard"] for e in all_self["iphone_self_matrix"]] == ["remaining", "live"]
    assert all_self["iphone_hosted_matrix"] == []
    monkeypatch.setenv("IPHONE_MATRIX", "[]")
    assert ci_mac_route.cmd_route() == 0
    empty_m = _parse_route_outputs(capsys.readouterr().out)
    assert empty_m["iphone_self_matrix"] == [] and empty_m["iphone_hosted_matrix"] == []
    assert empty_m["mac_routes"]["build"] == "xcode-27"
    monkeypatch.setenv("SAME_REPO", "false")
    monkeypatch.setenv("IPHONE_MATRIX", json.dumps([{"shard": "remaining"}]))
    assert ci_mac_route.cmd_route() == 0
    fork_m = _parse_route_outputs(capsys.readouterr().out)
    assert fork_m["iphone_self_matrix"] == [] and fork_m["iphone_hosted_matrix"] == [{"shard": "remaining"}]
    monkeypatch.setenv("SAME_REPO", "true")
    runners[0]["busy"] = True
    chosen = route('[{"shard":"unit"},{"shard":"chief"}]')["iphone"]
    assert [name for name, labels in chosen.items() if labels != "xcode-27"] == ["chief"]
    assert route('[{"shard":"unit"}]')["iphone"]["unit"] == ci_mac_route.SELF_HEADLESS
    for malformed in ("invalid", "[{}]", "null"):
        monkeypatch.setenv("IPHONE_MATRIX", malformed)
        assert ci_mac_route.cmd_route() == 0
        bad = _parse_route_outputs(capsys.readouterr().out)
        assert bad["mac_routes"] == ci_mac_route.default_routes()
        assert "iphone_self_matrix" not in bad and "iphone_hosted_matrix" not in bad
    runners[1]["busy"] = True
    assert route('[{"shard":"board"}]')["iphone"]["board"] == ci_mac_route.SELF_HEADLESS
    runners[1]["status"] = "offline"
    assert route("") == ci_mac_route.default_routes()
    assert route('[{"shard":"chief"}]') == ci_mac_route.default_routes()


def test_cmd_route_live_http_and_fallbacks(monkeypatch, capsys):
    payload = {"runners": [_runner("m1", labels=("mac-gui",)), _runner("m2", labels=("mac-headless",))]}
    monkeypatch.delenv("GH_TOKEN", raising=False)
    with _fake_github_api({"/repos/octo/repo/actions/runners?per_page=100": (200, payload)}) as api_url:
        env = {
            "SAME_REPO": "true",
            "RUNNERS_READ_TOKEN": "tok",
            "GITHUB_REPOSITORY": "octo/repo",
            "GITHUB_API_URL": api_url,
            "WANT_APP": "true",
            "WANT_NATIVE": "true",
            "WANT_IPHONE": "false",
        }
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        assert ci_mac_route.cmd_route() == 0
        out, err = capsys.readouterr()
        assert out.startswith("mac_routes=")
        parsed = _parse_route_outputs(out)["mac_routes"]
        assert parsed["swift"] == ci_mac_route.SELF_HEADLESS
        assert parsed["native"]["multi"] == ci_mac_route.SELF_GUI
        assert parsed["native"]["floors"] == "xcode-27"
        assert parsed["native"]["settings"] == "xcode-27"
        assert "m1" not in err and "m2" not in err  # never leak runner names in public notice

        # Fork / missing token -> all hosted, exit 0
        monkeypatch.setenv("SAME_REPO", "false")
        assert ci_mac_route.cmd_route() == 0
        parsed_fork = _parse_route_outputs(capsys.readouterr().out)["mac_routes"]
        assert parsed_fork == ci_mac_route.default_routes()

        # API error -> all hosted, exit 0 (never fails changes job)
        monkeypatch.setenv("SAME_REPO", "true")
        monkeypatch.setenv("GITHUB_REPOSITORY", "octo/missing")
        assert ci_mac_route.cmd_route() == 0
        parsed_err = _parse_route_outputs(capsys.readouterr().out)["mac_routes"]
        assert parsed_err == ci_mac_route.default_routes()


def test_fetch_queued_mac_demand_counts_other_runs_and_handles_partial_errors(monkeypatch, capsys):
    routes = {
        "/repos/octo/repo/actions/runners?per_page=100": (
            200,
            {"runners": [_runner("m1", labels=("mac-gui",)), _runner("m2", labels=("mac-headless",))]},
        ),
        "/repos/octo/repo/actions/workflows/tests.yml/runs?status=in_progress&per_page=12": (
            200,
            {"workflow_runs": [{"id": 100}, {"id": 200}, {"id": 300}]},
        ),
        "/repos/octo/repo/actions/workflows/tests.yml/runs?status=queued&per_page=12": (
            200,
            {"workflow_runs": [{"id": 200}, {"id": 400}]},
        ),
        # Run 100 is our own run (still counted so same-run queued jobs aren't double-queued).
        "/repos/octo/repo/actions/runs/100/jobs?per_page=100": (
            200,
            {"jobs": [{"status": "queued", "labels": ["self-hosted", "macOS", "mac-gui"]}]},
        ),
        # Run 200 has 1 queued mac-gui, 1 queued mac-headless, 1 in_progress mac-gui (ignored), 1 hosted (ignored).
        "/repos/octo/repo/actions/runs/200/jobs?per_page=100": (
            200,
            {
                "jobs": [
                    {"status": "queued", "labels": ["self-hosted", "macOS", "mac-gui"]},
                    {"status": "queued", "labels": ["self-hosted", "macOS", "mac-headless"]},
                    {"status": "in_progress", "labels": ["self-hosted", "macOS", "mac-gui"]},
                    {"status": "queued", "labels": ["xcode-27"]},
                    {"status": "queued", "labels": ["self-hosted", "Linux"]},
                ],
            },
        ),
        # Run 300 returns 500 -> skipped gracefully without losing run 200/400 counts.
        "/repos/octo/repo/actions/runs/300/jobs?per_page=100": (500, {"message": "boom"}),
        # Run 400 has 1 queued mac-headless job.
        "/repos/octo/repo/actions/runs/400/jobs?per_page=100": (
            200,
            {"jobs": [{"status": "queued", "labels": ["self-hosted", "macOS", "mac-headless"]}]},
        ),
    }
    with _fake_github_api(routes) as api_url:
        assert ci_mac_route.fetch_queued_mac_demand(api_url, "octo/repo", "ghtok") == (2, 2)
        for k, v in {
            "SAME_REPO": "true",
            "RUNNERS_READ_TOKEN": "tok",
            "GH_TOKEN": "ghtok",
            "GITHUB_RUN_ID": "100",
            "GITHUB_REPOSITORY": "octo/repo",
            "GITHUB_API_URL": api_url,
            "WANT_APP": "true",
            "WANT_NATIVE": "true",
            "WANT_IPHONE": "false",
        }.items():
            monkeypatch.setenv(k, v)
        assert ci_mac_route.cmd_route() == 0
        out, err = capsys.readouterr()
        parsed = _parse_route_outputs(out)["mac_routes"]
        # Run 100's own queued mac-gui job is counted alongside run 200/400 -> m1/m2 offset cleanly to hosted!
        assert parsed == ci_mac_route.default_routes()
        assert "queued_gui=2 queued_headless=2" in err

        # Missing token or bad repo returns (0, 0); unreachable/500 runs list fails open to (0, 0).
        assert ci_mac_route.fetch_queued_mac_demand(api_url, "octo/repo", "") == (0, 0)
        assert ci_mac_route.fetch_queued_mac_demand(api_url, "bad/repo?x=1", "ghtok") == (0, 0)
        assert ci_mac_route._safe_queued_demand(api_url, "octo/missing", "ghtok") == (0, 0)


def test_cmd_route_counts_same_run_queued_native_job_for_iphone_build(monkeypatch, capsys):
    # Two dual-capability Macs are busy, and the current run already queued native-ui-multi on mac-gui.
    # iphone-build-route must see that same-run queued job and keep build on hosted xcode-27;
    # without that queued job, the same two busy dual-capability Macs accept the bounded local build queue slot.
    dual_macs = [
        _runner("m1", busy=True, labels=("mac-gui", "mac-headless")),
        _runner("m2", busy=True, labels=("mac-gui", "mac-headless")),
    ]
    routes = {
        "/repos/octo/repo/actions/runners?per_page=100": (200, {"runners": dual_macs}),
        "/repos/octo/repo/actions/workflows/tests.yml/runs?status=in_progress&per_page=12": (
            200,
            {"workflow_runs": [{"id": 100}]},
        ),
        "/repos/octo/repo/actions/workflows/tests.yml/runs?status=queued&per_page=12": (
            200,
            {"workflow_runs": []},
        ),
        "/repos/octo/repo/actions/runs/100/jobs?per_page=100": (
            200,
            {"jobs": [{"status": "queued", "labels": ["self-hosted", "macOS", "mac-gui"]}]},
        ),
    }
    with _fake_github_api(routes) as api_url:
        for k, v in {
            "SAME_REPO": "true",
            "RUNNERS_READ_TOKEN": "tok",
            "GH_TOKEN": "ghtok",
            "GITHUB_RUN_ID": "100",
            "GITHUB_REPOSITORY": "octo/repo",
            "GITHUB_API_URL": api_url,
            "WANT_APP": "false",
            "WANT_NATIVE": "false",
            "WANT_IPHONE": "true",
            "IPHONE_MATRIX": "",
        }.items():
            monkeypatch.setenv(k, v)
        assert ci_mac_route.cmd_route() == 0
        out, err = capsys.readouterr()
        parsed = _parse_route_outputs(out)["mac_routes"]
        assert parsed["build"] == "xcode-27"
        assert "queued_gui=1 queued_headless=0" in err

        # Control: with no queued job on run 100, the two busy dual-capability Macs route build locally.
        routes["/repos/octo/repo/actions/runs/100/jobs?per_page=100"] = (200, {"jobs": []})
        assert ci_mac_route.cmd_route() == 0
        out2, err2 = capsys.readouterr()
        parsed2 = _parse_route_outputs(out2)["mac_routes"]
        assert parsed2["build"] == ci_mac_route.SELF_HEADLESS
        assert "queued_gui=0 queued_headless=0" in err2


def test_fetch_queued_mac_demand_preserves_in_progress_and_stops_on_rate_limit(monkeypatch):
    seen_paths: list[str] = []
    mode = {"queued_status": 500}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen_paths.append(self.path)
            if "status=in_progress" in self.path:
                status, payload = 200, {"workflow_runs": [{"id": 201}, {"id": 202}, {"id": 203}]}
            elif "status=queued" in self.path:
                status, payload = mode["queued_status"], {"message": "transient"}
            elif "/runs/201/jobs" in self.path:
                status, payload = 200, {"jobs": [{"status": "queued", "labels": ["self-hosted", "macOS", "mac-gui"]}]}
            elif "/runs/202/jobs" in self.path:
                status, payload = 429, {"message": "rate limited"}
            else:
                status, payload = 200, {"jobs": [{"status": "queued", "labels": ["self-hosted", "macOS", "mac-gui"]}]}
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            pass

    srv = QuickHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        api_url = f"http://127.0.0.1:{srv.server_port}"
        # queued=500 does not discard in_progress runs; 429 on run 202 stops immediately without querying run 203.
        assert ci_mac_route.fetch_queued_mac_demand(api_url, "octo/repo", "ghtok") == (1, 0)
        assert not any("/runs/203/jobs" in p for p in seen_paths)

        # 401/403/429 on status=queued stops immediately without querying any /jobs endpoint.
        for code in (401, 403, 429):
            seen_paths.clear()
            mode["queued_status"] = code
            assert ci_mac_route.fetch_queued_mac_demand(api_url, "octo/repo", "ghtok") == (0, 0)
            assert not any("/jobs" in p for p in seen_paths)

        # Reaching max_runs stops discovery early (no status=queued call) and still counts queued demand.
        seen_paths.clear()
        mode["queued_status"] = 500
        assert ci_mac_route.fetch_queued_mac_demand(api_url, "octo/repo", "ghtok", max_runs=1) == (1, 0)
        assert not any("status=queued" in p for p in seen_paths)

        # Exhausted total_timeout during discovery stops before status=queued and skips /jobs.
        seen_paths.clear()
        ticks = iter([0.0, 0.1, 5.0])
        monkeypatch.setattr(ci_mac_route.time, "monotonic", lambda: next(ticks, 5.0))
        assert ci_mac_route.fetch_queued_mac_demand(api_url, "octo/repo", "ghtok", total_timeout=1.0) == (0, 0)
        assert not any("status=queued" in p or "/jobs" in p for p in seen_paths)
    finally:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)


def test_cmd_route_skips_api_when_no_mac_jobs_wanted(monkeypatch, capsys):
    calls: list[str] = []

    class _CountingHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            calls.append(self.path)
            self.send_response(500)
            self.end_headers()

        def log_message(self, *_args):
            pass

    srv = QuickHTTPServer(("127.0.0.1", 0), _CountingHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        for k, v in {
            "SAME_REPO": "true",
            "RUNNERS_READ_TOKEN": "tok",
            "GITHUB_REPOSITORY": "octo/repo",
            "GITHUB_API_URL": f"http://127.0.0.1:{srv.server_port}",
            "WANT_APP": "false",
            "WANT_NATIVE": "false",
            "WANT_IPHONE": "false",
        }.items():
            monkeypatch.setenv(k, v)
        assert ci_mac_route.cmd_route() == 0
        out, err = capsys.readouterr()
        assert _parse_route_outputs(out)["mac_routes"] == ci_mac_route.default_routes()
        assert "no mac jobs" in err
        assert calls == []
    finally:
        srv.shutdown()
        srv.server_close()


def test_cmd_route_handles_incomplete_read_and_pagination(monkeypatch, capsys):
    mode = {"kind": "truncated"}
    port_box: dict[str, int] = {}
    requests_seen: list[str] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            requests_seen.append(self.path)
            if mode["kind"] == "truncated":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", "500")
                self.end_headers()
                self.wfile.write(b'{"runners":[')
                self.wfile.flush()
                return
            if self.path.endswith("page=2"):
                body = json.dumps({"runners": [{**_runner("mac-p2", labels=("mac-headless",)), "id": 7}]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                # Cyclic same-origin Link pointing back to page 1 must stop, and cross-origin Link is ignored
                if mode["kind"] == "cyclic":
                    p1 = f"http://127.0.0.1:{port_box['port']}/repos/octo/repo/actions/runners?per_page=100"
                    self.send_header("Link", f'<{p1}>; rel="next"')
                else:
                    self.send_header("Link", '<https://evil.example/next>; rel="next"')
                self.end_headers()
                self.wfile.write(body)
                return
            p1_runners = [_runner("linux-p1", os_name="Linux", labels=("slot-1",))]
            if mode["kind"] == "cyclic":
                p1_runners.append({**_runner("mac-p2", labels=("mac-headless",)), "id": 7})
            body = json.dumps({"runners": p1_runners}).encode()
            next_u = f"http://127.0.0.1:{port_box['port']}/repos/octo/repo/actions/runners?per_page=100&page=2"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Link", f'<{next_u}>; rel="next"')
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    srv = QuickHTTPServer(("127.0.0.1", 0), _Handler)
    port_box["port"] = srv.server_port
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        for k, v in {
            "SAME_REPO": "true",
            "RUNNERS_READ_TOKEN": "tok",
            "GITHUB_REPOSITORY": "octo/repo",
            "GITHUB_API_URL": f"http://127.0.0.1:{srv.server_port}",
            "WANT_APP": "true",
            "WANT_NATIVE": "false",
            "WANT_IPHONE": "false",
        }.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        # Truncated HTTP response raises IncompleteRead -> caught and falls back cleanly
        assert ci_mac_route.cmd_route() == 0
        out, err = capsys.readouterr()
        assert _parse_route_outputs(out)["mac_routes"] == ci_mac_route.default_routes()
        assert "fallback (IncompleteRead)" in err

        # Multi-page response discovers idle Mac on page 2 and ignores cross-origin Link
        mode["kind"] = "paged"
        assert ci_mac_route.cmd_route() == 0
        out2, err2 = capsys.readouterr()
        parsed = _parse_route_outputs(out2)["mac_routes"]
        assert parsed["swift"] == ci_mac_route.SELF_HEADLESS
        assert "mac-p2" not in err2

        # Cyclic Link + duplicate runner id across pages must stop after one visit per page and not double-count
        mode["kind"] = "cyclic"
        requests_seen.clear()
        monkeypatch.setenv("WANT_IPHONE", "true")
        assert ci_mac_route.cmd_route() == 0
        out3, err3 = capsys.readouterr()
        parsed3 = _parse_route_outputs(out3)["mac_routes"]
        assert parsed3["swift"] == ci_mac_route.SELF_HEADLESS
        assert all(v == "xcode-27" for v in parsed3["iphone"].values())
        assert "idle_headless=1" in err3
        assert len(requests_seen) == 2 and requests_seen[0] != requests_seen[1]
    finally:
        srv.shutdown()
        srv.server_close()


def test_fetch_runners_blocks_redirects_without_forwarding_token(monkeypatch, capsys):
    leaked_headers: list[str | None] = []

    class _TargetHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            leaked_headers.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"runners":[]}')

        def log_message(self, *_args):
            pass

    target_srv = QuickHTTPServer(("127.0.0.1", 0), _TargetHandler)
    target_port = target_srv.server_port

    class _RedirectHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://localhost:{target_port}/steal")
            self.end_headers()

        def log_message(self, *_args):
            pass

    redir_srv = QuickHTTPServer(("127.0.0.1", 0), _RedirectHandler)
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (target_srv, redir_srv)]
    for t in threads:
        t.start()
    try:
        for k, v in {
            "SAME_REPO": "true",
            "RUNNERS_READ_TOKEN": "secret-token-value",
            "GITHUB_REPOSITORY": "octo/repo",
            "GITHUB_API_URL": f"http://127.0.0.1:{redir_srv.server_port}",
            "WANT_APP": "true",
            "WANT_NATIVE": "false",
            "WANT_IPHONE": "false",
        }.items():
            monkeypatch.setenv(k, v)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        assert ci_mac_route.cmd_route() == 0
        out, err = capsys.readouterr()
        assert _parse_route_outputs(out)["mac_routes"] == ci_mac_route.default_routes()
        assert "fallback (HTTPError)" in err
        assert leaked_headers == []
    finally:
        for s in (redir_srv, target_srv):
            s.shutdown()
            s.server_close()


def test_fetch_runners_rejects_plaintext_remote_url_and_bad_repo():
    with pytest.raises(ValueError, match="scheme or host"):
        ci_mac_route.fetch_runners("http://api.github.com", "octo/repo", "tok")
    with pytest.raises(ValueError, match="repository"):
        ci_mac_route.fetch_runners("https://api.github.com", "octo/repo?extra=1", "tok")


def _setup_real_lock_env(monkeypatch, tmp_path: Path) -> Path:
    gl_home = tmp_path / "gl_home"
    gl_home.mkdir()
    (gl_home / "config.json").write_text(json.dumps({"tryout": {"heavy_slots": {"local": 1}}}), encoding="utf-8")
    monkeypatch.setenv("GREENLIGHT_HOME", str(gl_home))
    lock_root = tmp_path / "locks"
    monkeypatch.setattr(tryout, "REMOTE_GUI_DIR", str(lock_root / "gui"))
    monkeypatch.setattr(tryout, "GUI_WAIT_SECS", 10)
    monkeypatch.setattr(tryout, "IOS_WAIT_SECS", 10)
    return lock_root


def test_with_lock_hosted_passthrough_and_real_gui_lock(monkeypatch, tmp_path: Path, capsys):
    lock_root = _setup_real_lock_env(monkeypatch, tmp_path)

    # github-hosted: passes straight through, propagates nonzero exit, creates no locks
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    assert ci_mac_route.cmd_with_lock("gui", [sys.executable, "-c", "import sys; sys.exit(7)"]) == 7
    assert not lock_root.exists()

    # self-hosted gui: acquires real gui + heavy locks, propagates nonzero exit, releases both, hides path in stderr
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    probe = tmp_path / "gui_seen.json"
    child = (
        "import json, pathlib, sys; "
        f"root = pathlib.Path({str(lock_root)!r}); "
        f"pathlib.Path({str(probe)!r}).write_text(json.dumps({{"
        "'gui': (root / 'gui' / 'slot-1.lock').is_dir(), "
        "'heavy': (root / 'heavy' / 'slot-1.lock').is_dir()"
        "})); sys.exit(5)"
    )
    rc = ci_mac_route.cmd_with_lock("gui", [sys.executable, "-c", child])
    err = capsys.readouterr().err
    assert rc == 5
    assert json.loads(probe.read_text(encoding="utf-8")) == {"gui": True, "heavy": True}
    assert not (lock_root / "gui" / "slot-1.lock").exists()
    assert not (lock_root / "heavy" / "slot-1.lock").exists()
    assert str(tmp_path) not in err and "Waiting for self-hosted gui lock..." in err


def test_with_lock_real_ios_acquires_heavy_before_ios_and_waits_on_contention(monkeypatch, tmp_path: Path, capsys):
    lock_root = _setup_real_lock_env(monkeypatch, tmp_path)
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")

    # Hold heavy first: while cmd_with_lock("ios") waits for heavy, it must NOT hold ios (deadlock-free heavy < ios DAG).
    heavy_held = threading.Event()
    release_heavy = threading.Event()
    holder_err: list[BaseException] = []

    def hold_heavy():
        try:
            with tryout._gui_slot(lock_root / "heavy", "tryout-holder", 10, slots=1):
                heavy_held.set()
                release_heavy.wait(timeout=5)
        except BaseException as exc:  # noqa: BLE001
            holder_err.append(exc)

    holder = threading.Thread(target=hold_heavy, daemon=True)
    holder.start()
    assert heavy_held.wait(timeout=5)

    probe = tmp_path / "ios_seen.json"
    child = (
        "import json, pathlib, sys; "
        f"root = pathlib.Path({str(lock_root)!r}); "
        f"pathlib.Path({str(probe)!r}).write_text(json.dumps({{"
        "'ios': (root / 'ios' / 'slot-1.lock').is_dir(), "
        "'heavy': (root / 'heavy' / 'slot-1.lock').is_dir()"
        "})); sys.exit(3)"
    )
    rc_box: list[int] = []
    worker = threading.Thread(target=lambda: rc_box.append(ci_mac_route.cmd_with_lock("ios", [sys.executable, "-c", child])))
    worker.start()

    # Wait until cmd_with_lock("ios") is queued on heavy; confirm it is NOT holding ios while blocked on heavy.
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline and not list((lock_root / "heavy").glob("wait-*.json")):
        time.sleep(0.02)
    assert list((lock_root / "heavy").glob("wait-*.json"))
    assert not (lock_root / "ios" / "slot-1.lock").exists()

    release_heavy.set()
    holder.join(timeout=5)
    worker.join(timeout=10)
    assert not holder_err
    assert rc_box == [3]
    assert json.loads(probe.read_text(encoding="utf-8")) == {"ios": True, "heavy": True}
    assert not (lock_root / "ios" / "slot-1.lock").exists()
    assert not (lock_root / "heavy" / "slot-1.lock").exists()
    err = capsys.readouterr().err
    assert str(tmp_path) not in err and "Waiting for self-hosted ios lock..." in err


def test_workflow_fork_isolation_and_shard_parity():
    # 1. `changes` route step must not run on fork PRs
    route_step = WORKFLOW.split("      - id: route\n", 1)[1].split("\n  python-and-lint:", 1)[0]
    assert f"if: {SAME_REPO_GUARD}" in route_step

    # 2. Dynamic macOS jobs must enforce the same-repo guard directly in YAML runs-on with xcode-27 fallback
    for job_name, expr in (
        ("iphone-build", "fromJSON(needs.iphone-build-route.outputs.mac_routes).build"),
        ("macos-swift", "fromJSON(needs.changes.outputs.mac_routes).swift"),
        ("macos-native-ui", "fromJSON(needs.changes.outputs.mac_routes).native[matrix.name]"),
    ):
        section = WORKFLOW.split(f"\n  {job_name}:\n", 1)[1].split("    steps:\n", 1)[0]
        runs_on = next(line for line in section.splitlines() if line.strip().startswith("runs-on:"))
        source = "iphone-build-route" if job_name == "iphone-build" else "changes"
        expected = f"runs-on: ${{{{ {SAME_REPO_GUARD} && needs.{source}.outputs.mac_routes != '' && {expr} || 'xcode-27' }}}}"
        assert runs_on.strip() == expected, (job_name, runs_on)

    # Hosted iphone stays strictly on xcode-27 with max-parallel: 2; iphone-self guards both if and runs-on.
    iphone_section = WORKFLOW.split("\n  iphone:\n", 1)[1].split("    steps: &iphone-test-steps\n", 1)[0]
    assert "max-parallel: 2" in iphone_section
    assert "runs-on: xcode-27" in iphone_section
    iphone_self_section = WORKFLOW.split("\n  iphone-self:\n", 1)[1].split("\n\n", 1)[0]
    assert "fail-fast: false" in iphone_self_section
    assert f"if: {SAME_REPO_GUARD} && " in iphone_self_section
    self_runs_on = next(line for line in iphone_self_section.splitlines() if line.strip().startswith("runs-on:"))
    assert self_runs_on.strip() == f"runs-on: ${{{{ {SAME_REPO_GUARD} && fromJSON('[\"self-hosted\", \"macOS\", \"mac-headless\"]') || 'xcode-27' }}}}"
    assert "steps: *iphone-test-steps" in iphone_self_section

    route_steps = WORKFLOW.split("steps: &iphone-routing", 1)[1].split("\n  iphone-build:", 1)[0]
    assert route_steps.count(f"if: {SAME_REPO_GUARD}") == 2  # both checkout and route skip on forks
    assert "GH_TOKEN: ${{ github.token }}" in route_steps
    assert "GH_TOKEN: ${{ github.token }}" in route_step
    assert "github.job == 'iphone-test-route' && needs.changes.outputs.iphone_matrix" in route_steps
    assert "iphone-build-route:\n    needs: [changes, python-and-lint]" in WORKFLOW
    assert "iphone-test-route:\n    needs: [changes, iphone-build]" in WORKFLOW
    for name in ("iphone-build-route", "iphone-test-route"):
        section = WORKFLOW.split(f"\n  {name}:\n", 1)[1].split("\n\n", 1)[0]
        assert "actions: read" in section
        assert "runs-on: ${{ " + SAME_REPO_GUARD + " && " in section
        assert "|| 'ubuntu-latest' }}" in section
        if name == "iphone-build-route":
            assert "iphone_self_matrix" not in section and "iphone_hosted_matrix" not in section
        else:
            assert "iphone_self_matrix: ${{ steps.route.outputs.iphone_self_matrix || '[]' }}" in section
            assert "iphone_hosted_matrix: ${{ steps.route.outputs.iphone_hosted_matrix || needs.changes.outputs.iphone_matrix }}" in section
            assert "steps: *iphone-routing" in section
    assert "needs: [changes, iphone-build, iphone-test-route]" in WORKFLOW
    assert "needs: [changes, python-and-lint, iphone-build-route]" in WORKFLOW

    # 3. Shard names in ci_mac_route.py must stay in lockstep with iphone_ci.py and tests.yml matrices
    import iphone_ci  # noqa: PLC0415

    assert set(iphone_ci.SHARDS) == set(ci_mac_route.IPHONE_SHARDS)

    native_section = WORKFLOW.split("\n  macos-native-ui:\n", 1)[1].split("    concurrency:", 1)[0]
    workflow_native = re.findall(r"^\s+-\s+name:\s+(\S+)\n\s+suites:", native_section, re.M)
    assert set(workflow_native) == set(ci_mac_route.NATIVE_SHARDS)

    # 4. Editing scripts/ci_mac_route.py must trigger both Mac app/native and iPhone CI jobs
    app_paths_block = WORKFLOW.split("app_paths=(", 1)[1].split(")", 1)[0]
    assert "scripts/ci_mac_route.py" in app_paths_block.split()
    assert iphone_ci.select_shards(["scripts/ci_mac_route.py"]) == list(iphone_ci.ALL_UI_SHARDS)


def test_workflow_xcode_selection_branches(tmp_path: Path):
    # Extract the real Xcode selection branch from &mac-xcode and test both environments + missing dir
    xcode_step = WORKFLOW.split("      - &mac-xcode\n", 1)[1].split("      - &mac-tmux-cache\n", 1)[0]
    m = re.search(r'(if \[ "\$\{RUNNER_ENVIRONMENT:-github-hosted\}".*?test -d "\$developer")', xcode_step, re.S)
    assert m
    snippet = m.group(1).replace("/Applications", str(tmp_path)) + '\necho "$developer"'

    self_dir = tmp_path / "Xcode.app" / "Contents" / "Developer"
    hosted_dir = tmp_path / "Xcode_27.2.app" / "Contents" / "Developer"
    self_dir.mkdir(parents=True)
    hosted_dir.mkdir(parents=True)

    p_self = subprocess.run(["bash", "-euo", "pipefail", "-c", snippet], env={"RUNNER_ENVIRONMENT": "self-hosted"},
                            capture_output=True, text=True, check=False)
    assert p_self.returncode == 0 and p_self.stdout.strip() == str(self_dir)

    p_hosted = subprocess.run(["bash", "-euo", "pipefail", "-c", snippet], env={}, capture_output=True, text=True, check=False)
    assert p_hosted.returncode == 0 and p_hosted.stdout.strip() == str(hosted_dir)

    hosted_dir.rmdir()
    p_missing = subprocess.run(["bash", "-euo", "pipefail", "-c", snippet], env={"RUNNER_ENVIRONMENT": "github-hosted"},
                               capture_output=True, text=True, check=False)
    assert p_missing.returncode != 0


def test_workflow_iphone_xcode_alignment_and_mismatch_warning(tmp_path: Path):
    # Extract the real Select Xcode script from `iphone` and verify BUILD_XCODE preference, regex guard, and mismatch warning.
    iphone_xcode = WORKFLOW.split("\n  iphone:\n", 1)[1].split("- name: Select Xcode\n", 1)[1].split("- name: Download built", 1)[0]
    script = iphone_xcode.split("        run: |\n", 1)[1]
    script = "\n".join(line[10:] if line.startswith("          ") else line for line in script.splitlines())
    script = script.replace("/Applications", str(tmp_path))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_xcodebuild = bin_dir / "xcodebuild"
    fake_xcodebuild.write_text('#!/bin/sh\nprintf "Xcode %s\\nBuild version 27C\\n" "${FAKE_XCODE_VER:-27.2}"\n', encoding="utf-8")
    fake_xcodebuild.chmod(0o755)

    (tmp_path / "Xcode_27.2.app" / "Contents" / "Developer").mkdir(parents=True)
    (tmp_path / "Xcode.app" / "Contents" / "Developer").mkdir(parents=True)
    gh_env = tmp_path / "gh_env"

    def run_select(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        gh_env.write_text("", encoding="utf-8")
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GITHUB_ENV": str(gh_env),
            **extra_env,
        }
        return subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True, check=False)

    # 1. Self-hosted runner with matching Xcode_27.2.app selects it when BUILD_XCODE=27.2 (no warning).
    p_match = run_select({"RUNNER_ENVIRONMENT": "self-hosted", "BUILD_XCODE": "27.2", "FAKE_XCODE_VER": "27.2"})
    assert p_match.returncode == 0
    assert f"DEVELOPER_DIR={tmp_path}/Xcode_27.2.app/Contents/Developer" in gh_env.read_text(encoding="utf-8")
    assert "::warning::" not in p_match.stdout

    # 2. When BUILD_XCODE=27.3 is absent on hosted, falls back to Xcode_27.2.app and emits a cross-Xcode warning.
    p_drift = run_select({"RUNNER_ENVIRONMENT": "github-hosted", "BUILD_XCODE": "27.3", "FAKE_XCODE_VER": "27.2"})
    assert p_drift.returncode == 0
    assert f"DEVELOPER_DIR={tmp_path}/Xcode_27.2.app/Contents/Developer" in gh_env.read_text(encoding="utf-8")
    assert "::warning::Cross-Xcode iPhone test run: built with Xcode 27.3, running on Xcode 27.2" in p_drift.stdout

    # 3. Major-only BUILD_XCODE (e.g. 27) is accepted and selects Xcode_27.app when present.
    (tmp_path / "Xcode_27.app" / "Contents" / "Developer").mkdir(parents=True)
    p_major = run_select({"RUNNER_ENVIRONMENT": "self-hosted", "BUILD_XCODE": "27", "FAKE_XCODE_VER": "27"})
    assert p_major.returncode == 0
    assert f"DEVELOPER_DIR={tmp_path}/Xcode_27.app/Contents/Developer" in gh_env.read_text(encoding="utf-8")
    assert "::warning::" not in p_major.stdout

    # 4. Malformed BUILD_XCODE (e.g. path traversal) is rejected by regex and falls back safely.
    p_bad = run_select({"RUNNER_ENVIRONMENT": "self-hosted", "BUILD_XCODE": "../27.2", "FAKE_XCODE_VER": "27.3"})
    assert p_bad.returncode == 0
    assert f"DEVELOPER_DIR={tmp_path}/Xcode.app/Contents/Developer" in gh_env.read_text(encoding="utf-8")


def test_workflow_iphone_build_xcode_selection(tmp_path: Path):
    # Extract the real Select Xcode script from `iphone-build` and verify self-hosted Xcode_27.2 preference, fallback, and outputs.
    build_xcode = WORKFLOW.split("\n  iphone-build:\n", 1)[1].split("- name: Select Xcode\n", 1)[1].split("- name: Restore built", 1)[0]
    script = build_xcode.split("        run: |\n", 1)[1]
    script = "\n".join(line[10:] if line.startswith("          ") else line for line in script.splitlines())
    script = script.replace("/Applications", str(tmp_path))

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_xcodebuild = bin_dir / "xcodebuild"
    fake_xcodebuild.write_text('#!/bin/sh\nprintf "Xcode %s\\nBuild version 27C\\n" "${FAKE_XCODE_VER:-27.2}"\n', encoding="utf-8")
    fake_xcodebuild.chmod(0o755)

    (tmp_path / "Xcode_27.2.app" / "Contents" / "Developer").mkdir(parents=True)
    (tmp_path / "Xcode.app" / "Contents" / "Developer").mkdir(parents=True)
    gh_env = tmp_path / "gh_env"
    gh_out = tmp_path / "gh_out"

    def run_build_select(extra_env: dict[str, str]) -> subprocess.CompletedProcess[str]:
        gh_env.write_text("", encoding="utf-8")
        gh_out.write_text("", encoding="utf-8")
        env = {
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "GITHUB_ENV": str(gh_env),
            "GITHUB_OUTPUT": str(gh_out),
            "GITHUB_RUN_ID": "42",
            "GITHUB_RUN_ATTEMPT": "1",
            "ImageVersion": "macos-27",
            **extra_env,
        }
        return subprocess.run(["bash", "-euo", "pipefail", "-c", script], env=env, capture_output=True, text=True, check=False)

    # 1. Self-hosted with Xcode_27.2.app prefers it and exports xcode_ver=27.2.
    p_pref = run_build_select({"RUNNER_ENVIRONMENT": "self-hosted", "FAKE_XCODE_VER": "27.2"})
    assert p_pref.returncode == 0
    assert f"DEVELOPER_DIR={tmp_path}/Xcode_27.2.app/Contents/Developer" in gh_env.read_text(encoding="utf-8")
    out_pref = dict(line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines())
    assert out_pref == {"artifact": "ios-products-42-1", "xcode_ver": "27.2"}

    # 2. GitHub-hosted selects Xcode_27.2.app and exports xcode_ver=27.2.
    p_hosted = run_build_select({"RUNNER_ENVIRONMENT": "github-hosted", "FAKE_XCODE_VER": "27.2"})
    assert p_hosted.returncode == 0
    assert f"DEVELOPER_DIR={tmp_path}/Xcode_27.2.app/Contents/Developer" in gh_env.read_text(encoding="utf-8")

    # 3. Self-hosted without Xcode_27.2.app falls back cleanly to Xcode.app and exports its version.
    (tmp_path / "Xcode_27.2.app" / "Contents" / "Developer").rmdir()
    p_fb = run_build_select({"RUNNER_ENVIRONMENT": "self-hosted", "FAKE_XCODE_VER": "27.3"})
    assert p_fb.returncode == 0
    assert f"DEVELOPER_DIR={tmp_path}/Xcode.app/Contents/Developer" in gh_env.read_text(encoding="utf-8")
    assert "xcode_ver=27.3" in gh_out.read_text(encoding="utf-8")


def test_cli_entry_returns_nonzero_when_command_empty():
    p = subprocess.run([sys.executable, str(ROOT / "scripts/ci_mac_route.py"), "with-lock", "gui", "--"],
                       capture_output=True, text=True, check=False)
    assert p.returncode == 2
