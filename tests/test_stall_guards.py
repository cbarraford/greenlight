"""The 2026-12-03 stall's guards: verify waivers, an agent's question kept past its session, a free-form goal an agent
found already met, Baseline-fix commits in the scope check, and briefs that carry them."""
import subprocess

import pytest

import audit
import greenlight
import orchestrate


def rec(verdict, defects=(), unproven=(), scores=None, gates=None, tier=""):
    return greenlight._build_verify_rec(verdict, {}, "abc", "", "", defects, unproven, (), scores, gates, tier, "", (), None, (), "")


GRADED = {"scores": {d: 5 for d in ("goal_fit", "surface_realism", "ergonomics", "proof_completeness")},
          "gates": [{"name": "lint", "ok": True}, {"name": "test-py", "ok": True}], "tier": "python"}


def test_verify_cli_takes_a_grade_file_whose_defects_are_objects(tmp_path, capsys):
    """A verifier's report.json lists defects as {severity, location, description, repro}: `verify --grade-file` crashed
    on them (AttributeError: 'dict' object has no attribute 'strip'). They're recorded as one line each."""
    import json
    gf = tmp_path / "report.json"
    gf.write_text(json.dumps({"scores": {"goal_fit": 5, "surface_realism": 4, "ergonomics": 4, "proof_completeness": 4},
                              "defects": [{"severity": "minor", "location": "scripts/x.py:9", "description": "a draft reads working",
                                           "repro": "type while shells run"}, {"note": "no description"},
                                          {"description": "  ", "summary": "blank description"},
                                          {"severity": "major", "summary": "stale card", "file": "app/x.js", "fix": "redraw"},
                                          {"problem": "lost turn", "location": "chat.py:5", "cause": "no lock"}, "plain string", "",
                                          {"severity": "major", "title": "wrong total", "location": "b.py", "line": 87,
                                           "expected": 10, "actual": 100, "fix": "  ", "introduced": False},
                                          {"sev": "minor", "what": "chip overlaps", "probe": "narrow window"},
                                          {"severity": "minor", "detail": "chip clips", "location": "a.js"},
                                          {}, {"description": [], "note": None, "fix": "  "}],
                              "unproven": ["Native app view", {"description": "live merge"}]}))
    greenlight.verify_cli(["acme/graded", "3", "auto", "--sha", "abc1234", "--grade-file", str(gf), "--defect", "  cli one  "])
    r = greenlight.verifications()["acme/graded#3"]
    assert r["defects"] == ["minor: a draft reads working (scripts/x.py:9) — repro: type while shells run",
                            '{"note": "no description"}', "blank description", "major: stale card (app/x.js) — fix: redraw",
                            "lost turn (chat.py:5) — cause: no lock", "plain string",
                            "major: wrong total (b.py) — line: 87 — expected: 10 — actual: 100 — introduced: false",
                            "minor: chip overlaps — probe: narrow window", 'minor: {"detail": "chip clips"} (a.js)', "cli one"]
    assert r["unproven"] == ["Native app view", "live merge"] and r["grade"]["average"] == 4.25
    assert json.loads(capsys.readouterr().out)["sha"] == "abc1234"


def test_verify_cli_records_what_it_checked_of_each_quality(capsys):
    greenlight.verify_cli(["acme/quality", "4", "uncertain", "--sha", "abc1234", "--quality", "speed=part:timed one list", "--quality", "bugs=full:ran the suite"])
    assert greenlight.verifications()["acme/quality#4"]["quality"] == {
        "speed": {"state": "part", "note": "timed one list"}, "bugs": {"state": "full", "note": "ran the suite"}}
    assert "no --quality for reliability, security, design, clean_code, ux" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        greenlight.verify_cli(["acme/quality", "4", "uncertain", "--sha", "abc1234", "--quality", "speed=part"])
    assert "--quality speed=part needs a note" in capsys.readouterr().err


def test_waivers_are_opt_in_and_only_for_uncertain_with_waived_gaps_alone(monkeypatch):
    gap = ["No macOS VM to drive the Finder drag-drop"]
    monkeypatch.setitem(greenlight.CONFIG, "verify", {})
    assert rec("uncertain", unproven=gap, **GRADED)["verdict"] == "uncertain"  # default: no waivers
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": ["no macos vm"]})
    r = rec("uncertain", unproven=gap, **GRADED)
    assert r["verdict"] == "pass" and r["waived"] == gap and r["unproven"] == gap  # the receipt keeps what was waived
    # an ungraded uncertain stays uncertain: a waiver lifts gaps off a graded pass, it never stands in for the grade
    assert rec("uncertain", unproven=gap)["verdict"] == "uncertain" and "waived" not in rec("uncertain", unproven=gap)
    assert rec("uncertain", unproven=[*gap, "never clicked Save"], **GRADED)["verdict"] == "uncertain"  # one gap not waived
    assert rec("uncertain", defects=["crash"], unproven=gap, **GRADED)["verdict"] == "fail"  # a defect: never waived
    assert rec("fail", unproven=gap, **GRADED)["verdict"] == "fail"
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": ["("]})  # a broken regex waives nothing
    assert rec("uncertain", unproven=gap, **GRADED)["verdict"] == "uncertain"
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": "no macos vm"})  # a bare string: never char by char
    assert rec("uncertain", unproven=["Never exercised the merge path"])["verdict"] == "uncertain"


def test_a_graded_waived_pass_says_why(monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "verify", {"waivers": ["no macos vm"]})
    r = rec("auto", unproven=["no macOS VM"], **GRADED)
    assert r["verdict"] == "pass" and "waiver" in r["grade"]["reason"] and "blocks" not in r["grade"]["reason"]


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
    assert "A or B: split the fixes" in b and "ask it again with the AskUserQuestion tool" in b and "ending your last message on the question" in b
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


def test_a_question_is_forgotten_once_its_agent_works_again_or_finishes_a_turn(monkeypatch):
    greenlight.remember_ask("wt-2", "which port?")
    monkeypatch.setattr(greenlight, "screen", lambda ws, terminals: {"state": "working", "prob": 0.9})
    ws = {"id": "wt-2", "next": {"step": "freeform", "owner": "agent", "action": "x"},
          "agent": {"state": "working", "type": "claude", "terminal": "%1", "last": ""}}
    greenlight.agent_overlay(ws, {})
    assert "wt-2" not in greenlight.asked()
    greenlight.remember_ask("wt-2", "which port?")  # answered, worked and done between two ticks; the step moved on
    monkeypatch.setattr(greenlight, "screen", lambda ws, terminals: None)
    greenlight.agent_overlay(ws | {"next": {"step": "verified", "owner": "greenlight", "action": "x"},
                                   "agent": {"state": "done", "type": "claude", "terminal": "%1", "last": ""}}, {})
    assert "wt-2" not in greenlight.asked()


def test_a_question_is_forgotten_once_its_agent_sits_idle_and_only_rides_a_brief_with_no_agent(monkeypatch):
    greenlight.remember_ask("wt-3", "which port?")
    monkeypatch.setattr(greenlight, "screen", lambda ws, terminals: {"state": "finished", "prob": 0.9, "idle_prompt": True})
    ws = {"id": "wt-3", "next": {"step": "freeform", "owner": "agent", "action": "x"},
          "agent": {"state": "waiting", "type": "claude", "terminal": "%1", "last": ""}}
    greenlight.agent_overlay(ws, {})
    assert "wt-3" not in greenlight.asked()  # answered: the agent went back to its idle prompt
    greenlight.remember_ask("wt-4", "which port?")
    r = {"id": "wt-4", "name": "w", "project": None, "goal": "g", "agent": {"state": "done"},
         "next": {"step": "freeform", "owner": "agent", "action": "x"}}
    monkeypatch.setattr(orchestrate.conflict_radar, "brief_warning", lambda o: "")
    monkeypatch.setattr(orchestrate.ws_state, "brief", lambda card: "")
    assert "which port?" not in orchestrate.brief(r, {"dispatches": []})  # its session lives: it asks there itself
    assert "which port?" in orchestrate.brief(r | {"agent": {"state": "none"}}, {"dispatches": []})


def test_a_question_is_forgotten_when_a_waiting_agent_is_seen_working(monkeypatch):
    greenlight.remember_ask("wt-5", "which port?")
    monkeypatch.setattr(greenlight, "screen", lambda ws, terminals: {"state": "working", "prob": 0.9})
    ws = {"id": "wt-5", "next": {"step": "freeform", "owner": "me", "action": "x"},
          "agent": {"state": "waiting", "type": "claude", "terminal": "%1", "last": ""}}
    greenlight.agent_overlay(ws, {})
    assert ws["agent"]["state"] == "working" and "wt-5" not in greenlight.asked()


def test_an_agents_last_reply_is_never_remembered_as_its_question(monkeypatch):
    monkeypatch.setattr(greenlight, "screen", lambda ws, terminals: None)
    ws = {"id": "wt-6", "next": {"step": "freeform", "owner": "agent", "action": "x"},
          "agent": {"state": "waiting", "type": "claude", "terminal": "%1", "last": "All done: tests pass."}}
    greenlight.agent_overlay(ws, {})
    assert ws["next"]["owner"] == "me" and "wt-6" not in greenlight.asked()


def test_orcas_working_flag_alone_never_forgets_a_question(monkeypatch):
    greenlight.remember_ask("wt-7", "which port?")
    monkeypatch.setattr(greenlight, "screen", lambda ws, terminals: {"state": "waiting_for_user", "prob": 0.9})
    ws = {"id": "wt-7", "next": {"step": "freeform", "owner": "me", "action": "x"},
          "agent": {"state": "working", "type": "claude", "terminal": "%1", "last": ""}}
    greenlight.agent_overlay(ws, {})
    assert greenlight.asked()["wt-7"]["q"]
