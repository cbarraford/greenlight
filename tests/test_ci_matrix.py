import re
from pathlib import Path
import subprocess

import pytest

import ci_matrix
import tryout


@pytest.mark.parametrize(("paths", "native", "ios"), [
    (["app/Sources/SettingsHostPanes.swift"], {"settings"}, None),
    (["app/terminal.html", "app/Sources/CommandPalette.swift"], {"floors", "multi"}, None),
    (["app/dashboard.html", "ios/Greenlight/Answer.swift"], {"floors", "multi"}, {"pair-and-answer"}),
    (["scripts/phone_chief.py", "ios/GreenlightUITests/CenterBoard.swift"], None, {"board", "live", "chief"}),
    (["ios/GreenlightUITests/AnswersOnHome.swift"], None, {"widgets"}),
    (["app/Sources/App.swift", "app/terminal.html", "ios/Greenlight/API.swift"], None, None),
    (["scripts/ci_matrix.py", "app/terminal.html", "ios/Greenlight/Answer.swift"], None, None),
    ([], None, None),
])
def test_matrix(paths, native, ios):
    desktop, phone = ci_matrix.affected(paths)
    assert desktop == (native or ci_matrix.NATIVE)
    assert phone == (ios or {*ci_matrix.PHONE, "remaining"})
    checks = {f"iphone ({name})" for name in phone}
    checks.update(f"macos-swift (native-ui-{name})" for name in desktop)
    assert ("test-ui" in tryout.ci_reusable_gates(checks)) == (native is None)
    assert ("test-ios-ci" in tryout.ci_reusable_gates(checks)) == (ios is None)


@pytest.mark.parametrize(("event", "rc"), [("pull_request", 0), ("pull_request", 1), ("schedule", 0), ("push", 0)])
def test_emit(tmp_path, monkeypatch, event, rc):
    dest = tmp_path / "out"
    monkeypatch.setenv("GITHUB_OUTPUT", str(dest))
    monkeypatch.setenv("GITHUB_EVENT_NAME", event)

    def diff(cmd, **kwargs):
        assert "--no-renames" in cmd and "-z" in cmd and "HEAD^1..HEAD" in cmd
        return subprocess.CompletedProcess(cmd, rc, b"app/terminal.html\0app/Sources/CommandPalette.swift\0")

    monkeypatch.setattr(subprocess, "run", diff)
    ci_matrix.emit()
    out = dict(line.split("=", 1) for line in dest.read_text().splitlines())
    desktop, phone = out["shadow"].split("/")
    assert desktop == ("floors,multi,swift" if event == "pull_request" and not rc else "floors,multi,settings,swift")
    assert phone == "board,chief,live,pair-and-answer,remaining,widgets"


def test_shadow_names_match_workflow():
    import iphone_ci

    workflow = (Path(__file__).resolve().parents[1] / ".github/workflows/tests.yml").read_text()
    assert "python3 scripts/iphone_ci.py" in workflow
    assert set(iphone_ci.ALL_UI_SHARDS) == {*ci_matrix.PHONE, "remaining"}
    assert set(re.findall(r"- name: (\w+)\n +suites:", workflow)) == ci_matrix.NATIVE


def test_swift_selection():
    assert not ci_matrix.needs_swift(["app/dashboard.html", "app/terminal.html"])
    assert ci_matrix.needs_swift(["app/dashboard.html", "app/Sources/CommandPalette.swift"])
    assert ci_matrix.needs_swift(["app/unknown.html"]) and ci_matrix.needs_swift([])
