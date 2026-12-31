"""Unit tests for dynamic capacity-aware macOS runner routing (scripts/ci_mac_route.py)."""
from __future__ import annotations

import contextlib
import json
import subprocess
import sys
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import ci_mac_route  # noqa: E402
from test_ci_parity import _fake_github_api  # noqa: E402


def _runner(name: str, *, os_name: str = "macOS", status: str = "online", busy: bool = False, labels: tuple[str, ...] = ()):
    return {
        "name": name,
        "os": os_name,
        "status": status,
        "busy": busy,
        "labels": [{"name": lab} for lab in ("self-hosted", os_name, *labels)],
    }


def test_default_routes_are_all_hosted():
    r = ci_mac_route.default_routes()
    assert r["swift"] == "xcode-27"
    assert set(r["native"]) == {"settings", "floors", "multi"}
    assert all(v == "xcode-27" for v in r["native"].values())
    assert set(r["iphone"]) == {"remaining", "live", "board", "chief", "pair-and-answer"}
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
    # 2 idle gui (desktop-1 + dual-1) take settings + floors; laptop-1 takes swift; multi + all 5 iphone overflow to xcode-27
    assert routes["native"]["settings"] == ci_mac_route.SELF_GUI
    assert routes["native"]["floors"] == ci_mac_route.SELF_GUI
    assert routes["native"]["multi"] == "xcode-27"
    assert routes["swift"] == ci_mac_route.SELF_HEADLESS
    assert all(v == "xcode-27" for v in routes["iphone"].values())
    assert summary == {"idle_gui": 2, "idle_headless": 2, "native_self": 2, "swift_self": 1, "iphone_self": 0}


def test_plan_routes_iphone_only_uses_headless_and_dual_longest_first():
    runners = [
        _runner("desktop-1", labels=("mac-gui",)),
        _runner("dual-1", labels=("mac-gui", "mac-headless")),
        _runner("laptop-1", labels=("mac-headless",)),
    ]
    routes, summary = ci_mac_route.plan_routes(runners, want_app=False, want_native=False, want_iphone=True)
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
    # Only dual-1 is idle: assigned to native.settings, so swift + rest stay on xcode-27 (zero double-booking)
    routes, summary = ci_mac_route.plan_routes(runners, want_app=True, want_native=True, want_iphone=False)
    assert routes["native"]["settings"] == ci_mac_route.SELF_GUI
    assert routes["native"]["floors"] == "xcode-27"
    assert routes["native"]["multi"] == "xcode-27"
    assert routes["swift"] == "xcode-27"
    assert summary["native_self"] == 1 and summary["swift_self"] == 0


def test_cmd_route_live_http_and_fallbacks(monkeypatch, capsys):
    payload = {"runners": [_runner("m1", labels=("mac-gui",)), _runner("m2", labels=("mac-headless",))]}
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
        parsed = json.loads(out.removeprefix("mac_routes="))
        assert parsed["swift"] == ci_mac_route.SELF_HEADLESS
        assert parsed["native"]["settings"] == ci_mac_route.SELF_GUI
        assert parsed["native"]["floors"] == "xcode-27"
        assert "m1" not in err and "m2" not in err  # never leak runner names in public notice

        # Fork / missing token -> all hosted, exit 0
        monkeypatch.setenv("SAME_REPO", "false")
        assert ci_mac_route.cmd_route() == 0
        parsed_fork = json.loads(capsys.readouterr().out.removeprefix("mac_routes="))
        assert parsed_fork == ci_mac_route.default_routes()

        # API error -> all hosted, exit 0 (never fails changes job)
        monkeypatch.setenv("SAME_REPO", "true")
        monkeypatch.setenv("GITHUB_REPOSITORY", "octo/missing")
        assert ci_mac_route.cmd_route() == 0
        parsed_err = json.loads(capsys.readouterr().out.removeprefix("mac_routes="))
        assert parsed_err == ci_mac_route.default_routes()


def test_with_lock_passthrough_hosted_and_locks_self_hosted(monkeypatch):
    monkeypatch.setenv("RUNNER_ENVIRONMENT", "github-hosted")
    assert ci_mac_route.cmd_with_lock("gui", [sys.executable, "-c", "import sys; sys.exit(0)"]) == 0

    monkeypatch.setenv("RUNNER_ENVIRONMENT", "self-hosted")
    acquired: list[tuple[str, bool]] = []

    @contextlib.contextmanager
    def fake_acquire(folder, *, wait_secs, label, first=False):
        acquired.append((Path(folder).name, first))
        yield

    @contextlib.contextmanager
    def fake_heavy(folder, _reason, _wait, *, first=False, slots=1):
        acquired.append((Path(folder).name, first))
        yield

    import tryout
    with mock.patch.object(tryout, "acquire_slot", side_effect=fake_acquire), \
            mock.patch.object(tryout, "_gui_slot", side_effect=fake_heavy), \
            mock.patch.object(tryout, "host_heavy_slots", return_value=1):
        rc = ci_mac_route.cmd_with_lock("ios", [sys.executable, "-c", "import sys; sys.exit(0)"])
    assert rc == 0
    assert acquired == [("ios", True), ("heavy", True)]


def test_cli_entry_returns_nonzero_when_command_empty():
    p = subprocess.run([sys.executable, str(ROOT / "scripts/ci_mac_route.py"), "with-lock", "gui", "--"],
                       capture_output=True, text=True)
    assert p.returncode == 2
