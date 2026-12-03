"""The 2026-12-03 stall's guards: verify waivers, an agent's question kept past its session, a free-form goal an agent
found already met, Baseline-fix commits in the scope check, and briefs that carry them."""
import subprocess

import audit
import greenlight
import orchestrate


def rec(verdict, defects=(), unproven=(), scores=None, gates=None):
    return greenlight._build_verify_rec(verdict, {}, "abc", "", "", defects, unproven, (), scores, gates, "", "", (), None, (), "")


def test_waivers_are_opt_in_and_only_for_uncertain_with_waived_gaps_alone(monkeypatch):
    gap = ["No macOS VM to drive the Finder drag-drop"]
    monkeypatch.setitem(greenlight.CONFIG, "verify", {})
    assert rec("uncertain", unproven=gap)["verdict"] == "uncertain"  # default: no waivers
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": ["no macos vm"]})
    r = rec("uncertain", unproven=gap)
    assert r["verdict"] == "pass" and r["waived"] == gap and r["unproven"] == gap  # the receipt keeps what was waived
    assert rec("uncertain", unproven=[*gap, "never clicked Save"])["verdict"] == "uncertain"  # one gap not waived
    assert rec("uncertain", defects=["crash"], unproven=gap)["verdict"] == "uncertain"  # a defect: never waived
    assert rec("fail", unproven=gap)["verdict"] == "fail"
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": ["("]})  # a broken regex waives nothing
    assert rec("uncertain", unproven=gap)["verdict"] == "uncertain"


def test_waiver_never_passes_a_failed_hard_gate(monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": ["no macos vm"]})
    r = rec("auto", unproven=["no macOS VM"], gates=[{"name": "tests", "ok": False}])
    assert r["verdict"] == "fail" and "waived" not in r


def test_an_agents_question_outlives_its_session_and_rides_the_next_brief(monkeypatch):
    greenlight.remember_ask("wt-1", "A or B: split the fixes into their own PR?")
    greenlight.remember_ask("wt-1", "A or B: split the fixes into their own PR?")  # unchanged: no rewrite
    assert greenlight.asked()["wt-1"]["q"].startswith("A or B")
    r = {"id": "wt-1", "name": "delete-on-rescan", "project": None, "goal": "build x",
         "next": {"step": "freeform", "owner": "agent", "action": "work toward goal: build x"}}
    monkeypatch.setattr(orchestrate.conflict_radar, "brief_warning", lambda o: "")
    monkeypatch.setattr(orchestrate.ws_state, "brief", lambda card: "")
    b = orchestrate.brief(r, {"dispatches": []})
    assert "A or B: split the fixes" in b and "ask it again" in b
    assert "Goal met:" in b and "id:wt-1" in b  # a free-form brief says how to retire a goal that's already true
    greenlight.remember_ask("wt-1", None)
    assert "wt-1" not in greenlight.asked()
    assert "ask it again" not in orchestrate.brief(r, {"dispatches": []})


def test_baseline_fix_commits_touching_only_tests_widen_the_scope_check(git_repo):
    origin, src = git_repo("origin.git", bare=True), git_repo("src")
    g = lambda *a: subprocess.run(["git", "-C", str(src), *a], check=True, capture_output=True, text=True).stdout  # noqa: E731
    g("remote", "add", "origin", str(origin))
    g("push", "-q", "origin", "main")
    g("fetch", "-q", "origin")
    (src / "tests").mkdir()
    (src / "tests" / "test_a.py").write_text("x\n")
    g("add", ".")
    g("commit", "-qm", "fix a flaky test\n\nBaseline-fix: fails on main")
    (src / "app.py").write_text("y\n")
    (src / "tests" / "test_b.py").write_text("y\n")
    g("add", ".")
    g("commit", "-qm", "feature\n\nBaseline-fix: not tests-only")  # touches app code: not a baseline fix
    (src / "tests" / "test_c.py").write_text("z\n")
    g("add", ".")
    g("commit", "-qm", "unmarked test change")
    sha = g("rev-parse", "HEAD").strip()
    assert audit.baseline_fixes(str(src), "main", sha) == ["tests/test_a.py"]
    assert "tests/test_a.py" in audit.baseline_note(str(src), "main", sha)
    assert audit.baseline_note(str(src), None, sha) == ""
