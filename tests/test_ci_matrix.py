import json
import subprocess

import pytest

import ci_matrix
import tryout


@pytest.mark.parametrize(("paths", "native", "ios"), [
    (["app/Sources/SettingsHostPanes.swift"], {"settings"}, None),
    (["app/terminal.html", "app/Sources/CommandPalette.swift"], {"floors", "multi"}, None),
    (["app/dashboard.html", "ios/Greenlight/Answer.swift"], {"floors", "multi"}, {"pair-and-answer"}),
    (["scripts/phone_chief.py", "ios/GreenlightUITests/CenterBoard.swift"], None, {"board", "live", "chief"}),
    (["app/Sources/App.swift", "app/terminal.html", "ios/Greenlight/API.swift"], None, None),
    (["scripts/ci_matrix.py", "app/terminal.html", "ios/Greenlight/Answer.swift"], None, None),
    ([], None, None),
])
def test_matrix(paths, native, ios):
    full = ci_matrix.matrices([], set())
    assert ci_matrix.matrices(paths, set()) == full
    active = ci_matrix.matrices(paths, {"desktop", "ios"})
    assert {r["name"] for r in active["desktop"]} == (native or set(ci_matrix.NATIVE))
    assert {r["shard"] for r in active["ios"]} == (ios or {*ci_matrix.PHONE, "remaining"})
    if ios and "remaining" not in ios:
        assert sum("GreenlightTests" in row["tests"].split(",") for row in active["ios"]) == 1
    assert ci_matrix.matrices(paths, {"desktop"})["ios"] == full["ios"]
    assert ci_matrix.matrices(paths, {"ios"})["desktop"] == full["desktop"]
    checks = {f"iphone ({r['shard']})" for r in active["ios"]}
    checks.update(f"macos-swift (native-ui-{r['name']})" for r in active["desktop"])
    assert ("test-ui" in tryout.ci_reusable_gates(checks)) == (native is None)
    assert ("test-ios-ci" in tryout.ci_reusable_gates(checks)) == (ios is None)


@pytest.mark.parametrize(("event", "rc"), [("pull_request", 0), ("pull_request", 1), ("schedule", 0), ("push", 0)])
def test_emit(tmp_path, monkeypatch, event, rc):
    dest = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(dest))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)
    monkeypatch.setenv("CI_AFFECTED", "desktop,ios")

    def diff(cmd, **kwargs):
        assert "--no-renames" in cmd and "-z" in cmd and "HEAD^1..HEAD" in cmd
        return subprocess.CompletedProcess(cmd, rc, b"app/terminal.html\0app/Sources/CommandPalette.swift\0")

    monkeypatch.setattr(subprocess, "run", diff)
    ci_matrix.emit()
    out = dict(line.split("=", 1) for line in dest.read_text().splitlines())
    assert len(json.loads(out["desktop"])["include"]) == (2 if event == "pull_request" and not rc else 3)
    assert len(json.loads(out["ios"])["include"]) == 5
    assert "/" in out["shadow"]


def test_swift_selection():
    assert not ci_matrix.needs_swift(["app/dashboard.html", "app/terminal.html"])
    assert ci_matrix.needs_swift(["app/dashboard.html", "app/Sources/CommandPalette.swift"])
    assert ci_matrix.needs_swift(["app/unknown.html"]) and ci_matrix.needs_swift([])
