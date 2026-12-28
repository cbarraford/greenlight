"""Tests for scripts/tasks.py: Chief's private task ledger, marker parsing, CLI round trip, privacy, and chat.py integration."""
import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import chat  # noqa: E402
import chief_perms  # noqa: E402
import diag  # noqa: E402
import tasks  # noqa: E402


def _run_cli(home: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ, GREENLIGHT_HOME=str(home))
    env.pop("GREENLIGHT_RUN", None)
    return subprocess.run(
        [sys.executable, str(SCRIPTS / "tasks.py"), *args],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def _diag_events(home: Path) -> list[dict]:
    p = home / "diag" / "events.jsonl"
    if not p.exists():
        return []
    return [json.loads(line) for line in p.read_text().splitlines() if line.strip()]


def test_done_when_validation():
    for ok in (
        "mr_merged",
        "MR_MERGED",
        "ci_green",
        "step_reached:verified",
        "step_reached:ci_green",
        "workspace_removed",
        "issue_closed",
        "answer_given",
        "manual",
    ):
        assert tasks.validate_done_when(ok) == ok.strip().lower()
    for ok_time in ("time:2026-12-18", "time:2026-12-18T09:00:00Z", "time:2026-12-18T09:00:00-05:00"):
        assert tasks.validate_done_when(ok_time) == ok_time

    for bad in ("", "   ", "whenever", "step_reached:", "step_reached:has space", "time:", "time:friday", "time:2026-99-99"):
        with pytest.raises(ValueError):
            tasks.validate_done_when(bad)


def test_parse_markers_multiple_and_links(gl_home):
    (gl_home / "last.json").write_text(json.dumps({
        "rows": [{"name": "api-v2", "project": "acme/api", "mr": {"ref": "#77"}}],
    }))
    reply = "\n".join([
        "On it — I'll get the flaky test merged, watch CI, and remind you Friday.",
        "[task: Fix flaky test and merge | done when: mr_merged | links: fix-flaky, !42, issue:#640]",
        "[task: Check back after CI | done_when: ci_green | links: api-v2, [#77](https://github.com/acme/api/pull/77) | source: promise]",
        "[task: Remind about Friday release | done when: time:2026-12-18T09:00:00Z | status: waiting]",
        "[task: Track board PR | done when: manual | links: #77, #999, none]",
        "[task: Follow up on docs | links: docs-ws] [hexes: fix-flaky, api-v2]",
    ])
    specs = tasks.parse_markers(reply)
    assert len(specs) == 5

    assert specs[0]["text"] == "Fix flaky test and merge"
    assert specs[0]["done_when"] == "mr_merged"
    assert specs[0]["links"] == {"workspaces": ["fix-flaky"], "mr": "!42", "issue": "#640", "chat": None}
    assert specs[0]["source"] is None

    assert specs[1]["source"] == "promise"
    assert specs[1]["done_when"] == "ci_green"
    assert specs[1]["links"] == {"workspaces": ["api-v2"], "mr": "acme/api#77", "issue": None, "chat": None}

    assert specs[2]["done_when"] == "time:2026-12-18T09:00:00Z"
    assert specs[2]["status"] == "waiting"

    # #77 matches last.json MR ref -> mr; #999 does not -> issue; "none" ignored.
    assert specs[3]["links"] == {"workspaces": [], "mr": "#77", "issue": "#999", "chat": None}

    # Omitted done_when defaults to manual; trailing [hexes: ...] on same line allowed.
    assert specs[4]["text"] == "Follow up on docs"
    assert specs[4]["done_when"] == "manual"
    assert specs[4]["links"]["workspaces"] == ["docs-ws"]


def test_parse_markers_ignores_malformed_fences_and_prose():
    reply = "\n".join([
        "Here is how markers look in prose: [task: Prose task | done when: manual] is not captured.",
        "Also inline `[task: Backtick task | done when: manual]` is ignored.",
        "```",
        "[task: Fenced task | done when: mr_merged | links: ws1]",
        "```",
        "~~~markdown",
        "[task: Tilde fenced | done when: ci_green]",
        "~~~",
        "[task:]",
        "[task:   ]",
        "[task: | done when: ci_green]",
        "[task: Unclosed marker | done when: ci_green",
        "[task: Bad condition | done when: whenever]",
        "[task: Bad time | done when: time:not-a-date]",
        "[task: Empty step | done when: step_reached:]",
        "[task: Unknown key | priority: high]",
        "[task: Missing colon | ci_green]",
        "[task: Duplicate key | done when: ci_green | done_when: manual]",
        "[task: Bad source | done when: manual | source: telepathy]",
        "[task: Bad status | done when: manual | status: done]",
        "[task: Bad due | done when: manual | due: next-friday]",
        "[task: Valid task survives | done when: step_reached:verified | links: good-ws | due: 2026-12-20]",
        "[hexes: good-ws]",
    ])
    specs = tasks.parse_markers(reply)
    assert len(specs) == 1
    assert specs[0]["text"] == "Valid task survives"
    assert specs[0]["done_when"] == "step_reached:verified"
    assert specs[0]["links"]["workspaces"] == ["good-ws"]
    assert specs[0]["due"] == "2026-12-20"


def test_storage_permissions_schema_and_corrupt_tolerance(gl_home):
    t = tasks.add(
        "Fix flaky test",
        source="chat",
        done_when="time:2026-12-18T12:00:00Z",
        workspaces=["fix-flaky"],
        mr="!42",
        issue="#640",
        chat="main",
        now=1700000000,
    )
    path = gl_home / "tasks.json"
    assert path.exists()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(gl_home.stat().st_mode) == 0o700

    assert set(t.keys()) == {
        "id", "ts", "source", "text", "status", "links",
        "done_when", "next_check", "due", "evidence", "history",
    }
    assert t["id"].startswith("t-")
    assert t["ts"] == 1700000000
    assert t["due"] == "2026-12-18T12:00:00Z"
    assert t["next_check"] == tasks.parse_iso("2026-12-18T12:00:00Z")[1]
    assert t["evidence"] is None
    assert t["history"] == [{"ts": 1700000000, "note": "created"}]
    assert t["links"] == {"workspaces": ["fix-flaky"], "mr": "!42", "issue": "#640", "chat": "main"}

    # Corrupt file is tolerated on load, and writes refuse to overwrite it.
    corrupt = "{not valid json"
    path.write_text(corrupt)
    assert tasks.load() == []
    with pytest.raises(ValueError):
        tasks.add("Should not clobber corrupt ledger")
    assert path.read_text() == corrupt


def test_cli_round_trip(gl_home):
    # Empty list
    r = _run_cli(gl_home, "list")
    assert r.returncode == 0 and "(no tasks)" in r.stdout

    # Add
    r = _run_cli(
        gl_home, "add", "Get flaky test fixed and merged",
        "--done-when", "mr_merged",
        "--source", "chat",
        "--ws", "fix-flaky",
        "--mr", "!42",
        "--issue", "#640",
        "--due", "2026-12-20",
        "--json",
    )
    assert r.returncode == 0, r.stderr
    created = json.loads(r.stdout)
    tid = created["id"]
    assert created["status"] == "open"
    assert created["done_when"] == "mr_merged"
    assert created["links"]["workspaces"] == ["fix-flaky"]
    assert created["links"]["mr"] == "!42"
    assert created["links"]["issue"] == "#640"

    # List active
    r = _run_cli(gl_home, "list", "--ws", "fix-flaky", "--json")
    assert r.returncode == 0
    assert [x["id"] for x in json.loads(r.stdout)] == [tid]

    # Show by prefix (human & JSON)
    r = _run_cli(gl_home, "show", tid[:6], "--json")
    assert r.returncode == 0 and json.loads(r.stdout)["id"] == tid
    r = _run_cli(gl_home, "show", tid)
    assert r.returncode == 0 and "mr_merged" in r.stdout and "fix-flaky" in r.stdout

    # Note (with status transition to waiting)
    r = _run_cli(gl_home, "note", tid, "Dispatched codex builder", "--status", "waiting", "--json")
    assert r.returncode == 0, r.stderr
    noted = json.loads(r.stdout)
    assert noted["status"] == "waiting"
    assert noted["history"][-1]["note"] == "Dispatched codex builder"

    # Close with evidence
    r = _run_cli(gl_home, "close", tid, "--evidence", "MR !42 merged at abc1234", "--json")
    assert r.returncode == 0, r.stderr
    closed = json.loads(r.stdout)
    assert closed["status"] == "done"
    assert closed["evidence"] == "MR !42 merged at abc1234"
    assert closed["next_check"] is None

    # Default list hides done tasks; --all and --status done show it
    assert json.loads(_run_cli(gl_home, "list", "--json").stdout) == []
    assert [x["id"] for x in json.loads(_run_cli(gl_home, "list", "--all", "--json").stdout)] == [tid]
    assert [x["id"] for x in json.loads(_run_cli(gl_home, "list", "--status", "done", "--json").stdout)] == [tid]

    # Reopen clears evidence and restores next_check
    r = _run_cli(gl_home, "reopen", tid, "--note", "Flake returned on main", "--json")
    assert r.returncode == 0, r.stderr
    reopened = json.loads(r.stdout)
    assert reopened["status"] == "open"
    assert reopened["evidence"] is None
    assert isinstance(reopened["next_check"], int)
    assert reopened["history"][-1]["note"] == "reopened: Flake returned on main"

    # Drop
    r = _run_cli(gl_home, "drop", tid, "--reason", "Superseded by rewrite", "--json")
    assert r.returncode == 0, r.stderr
    dropped = json.loads(r.stdout)
    assert dropped["status"] == "dropped"
    assert dropped["next_check"] is None
    assert dropped["history"][-1]["note"] == "dropped: Superseded by rewrite"

    # Invalid done_when and missing id fail cleanly
    assert _run_cli(gl_home, "add", "Bad", "--done-when", "bogus").returncode == 1
    assert _run_cli(gl_home, "show", "t-doesnotexist").returncode == 1


def test_privacy_diag_events_and_bundle_contain_no_task_text(gl_home):
    secrets_in_task = [
        "SECRET_TASK_TITLE_ALPHA",
        "secret-workspace-omega",
        "SECRET_EVIDENCE_GAMMA",
        "SECRET_NOTE_DELTA",
        "SECRET_DROP_REASON_EPSILON",
    ]
    t = tasks.add(
        secrets_in_task[0],
        source="promise",
        done_when="mr_merged",
        workspaces=[secrets_in_task[1]],
        mr="!999",
    )
    tasks.add_note(t["id"], secrets_in_task[3], status="waiting")
    tasks.close(t["id"], evidence=secrets_in_task[2])
    tasks.reopen(t["id"], note="SECRET_REOPEN_ZETA")
    tasks.drop(t["id"], reason=secrets_in_task[4])

    raw_diag = (gl_home / "diag" / "events.jsonl").read_text()
    for secret in (*secrets_in_task, "SECRET_REOPEN_ZETA", t["id"], "!999"):
        assert secret not in raw_diag

    task_events = [e for e in _diag_events(gl_home) if e.get("kind") == "task"]
    assert [(e["op"], e["source"], e["status"]) for e in task_events] == [
        ("add", "promise", "open"),
        ("close", "promise", "done"),
        ("reopen", "promise", "open"),
        ("drop", "promise", "dropped"),
    ]
    for ev in task_events:
        assert "dropped" not in ev
        assert set(ev.keys()) <= {"ts", "v", "comp", "run", "pid", "kind", "op", "source", "status"}

    # diag.bundle() never includes tasks.json or any private task string.
    bundle_text = json.dumps(diag.bundle(after=0))
    for secret in (*secrets_in_task, "SECRET_REOPEN_ZETA", t["id"]):
        assert secret not in bundle_text


def _stub_chat_turn(gl_home: Path, monkeypatch: pytest.MonkeyPatch, reply_text: str) -> list[dict]:
    """Run chat.turn() end-to-end with a stubbed provider reply, exercising real _commit_turn / _record_reply_unlocked."""
    chat_dir = gl_home / "chat"
    chat_dir.mkdir(exist_ok=True)
    emitted: list[dict] = []
    monkeypatch.setattr(chat, "DIR", str(chat_dir))
    monkeypatch.setattr(chat, "PIDFILE", str(chat_dir / "pid"))
    monkeypatch.setattr(chat, "CHAT", None)
    monkeypatch.setattr(chat, "emit", lambda **ev: emitted.append(ev))
    monkeypatch.setattr(chat, "_chat_candidates", lambda model, effort, compact=False: ([("claude", "claude-haiku-5-5", None)], False))
    monkeypatch.setattr(chat, "_turn_board", lambda engine, compact, reservation: ("", {}))
    monkeypatch.setattr(chat, "_prepare_answer", lambda snapshot, text, kind, stale_note: (snapshot, stale_note))

    def fake_run(ordered, proactive, request):
        norm = chat.Norm()
        norm.reply = reply_text
        norm.pending_done = {"e": "done", "ok": True, "text": reply_text, "context": 100, "window": 200000}
        return chat._ChatAttempt(engine="claude", norm=norm, seen={}, new_sid="sid-1", err=None)

    monkeypatch.setattr(chat, "_run_chat_candidates", fake_run)
    return emitted


def test_chat_turn_captures_chat_voice_reply_and_skips_plain_answers(gl_home, monkeypatch):
    # 1. Plain question/answer turn writes zero tasks and does not even create tasks.json.
    emitted = _stub_chat_turn(gl_home, monkeypatch, "CI on fix-flaky is currently running.\n[hexes: fix-flaky]")
    chat.turn("What's the status of fix-flaky?", "claude-haiku-5-5", None)
    assert any(e.get("e") == "done" and e.get("ok") is True for e in emitted)
    assert not (gl_home / "tasks.json").exists()
    assert tasks.load() == []

    # 2. Chat turn accepting a request writes one task with links & done_when.
    emitted = _stub_chat_turn(
        gl_home,
        monkeypatch,
        "Dispatched a builder to fix the flaky test and merge.\n"
        "[task: Fix flaky test and merge | done when: mr_merged | links: fix-flaky, !42]\n"
        "[hexes: fix-flaky]",
    )
    chat.turn("Get the flaky test fixed and merged", "claude-haiku-5-5", None)
    assert any(e.get("e") == "done" and e.get("ok") is True for e in emitted)
    recs = tasks.load()
    assert len(recs) == 1
    assert recs[0]["source"] == "chat"
    assert recs[0]["text"] == "Fix flaky test and merge"
    assert recs[0]["done_when"] == "mr_merged"
    assert recs[0]["links"] == {"workspaces": ["fix-flaky"], "mr": "!42", "issue": None, "chat": "main"}

    # 3. Voice turn (ask_chief -> voiceNote prefix) captures with source="voice" (and explicit source: promise wins).
    _stub_chat_turn(
        gl_home,
        monkeypatch,
        "I'll remind you Friday and check back after CI.\n[screen]\nTracking release reminder and CI.\n"
        "[task: Remind about release | done when: time:2026-12-18T09:00:00-05:00]\n"
        "[task: Check back after CI | done when: ci_green | links: api-v2 | source: promise]\n"
        "[hexes: api-v2]",
    )
    voice_msg = "(Voice mode: the user is talking to you out loud. First the spoken part.)\nRemind me Friday about the release"
    chat.turn(voice_msg, "claude-haiku-5-5", None)
    recs = tasks.load()
    assert len(recs) == 3
    assert recs[1]["source"] == "voice"
    assert recs[1]["done_when"] == "time:2026-12-18T09:00:00-05:00"
    assert recs[1]["due"] == "2026-12-18T09:00:00-05:00"
    assert recs[2]["source"] == "promise"
    assert recs[2]["done_when"] == "ci_green"

    # 4. Banner / notification reply captures with source="reply".
    _stub_chat_turn(
        gl_home,
        monkeypatch,
        "Kicking off a CI fix now.\n[task: Fix CI on auth-fix | done when: ci_green | links: auth-fix]\n[hexes: auth-fix]",
    )
    banner_msg = '(Replying to your notification: "CI failed on auth-fix")\nFix it and let me know when green'
    chat.turn(banner_msg, "claude-haiku-5-5", None)
    recs = tasks.load()
    assert len(recs) == 4
    assert recs[3]["source"] == "reply"
    assert recs[3]["links"]["workspaces"] == ["auth-fix"]

    # 5. Inbox reply with focus + voice preamble still classifies as source="reply".
    assert chat.turn_source(
        '(Greenlight, not typed by the user: they were last in auth-fix.)\n'
        '(Voice mode: the user is talking to you out loud.)\n'
        '(Replying to your question: "Merge #42?")\nYes, merge it'
    ) == "reply"
    assert chat.turn_source(
        '(Greenlight, not typed by the user: they were last in auth-fix.)\n'
        '(Replying to your chat question #1@a1-b2: "Which repo?")\nGreenlight'
    ) == "reply"


def test_task_markers_do_not_break_questions_prompt_or_perms(gl_home):
    reply = (
        "Want me to merge it once CI is green?\n"
        "Options: yes | hold\n"
        "[Task: Watch CI on PR | done when: ci_green | links: fix-ci, [#42](https://github.com/acme/repo/pull/42)]\n"
        "[hexes: fix-ci]"
    )
    q = chat.asked_question(reply)
    assert q == "Want me to merge it once CI is green?\nOptions: yes | hold"

    for needle in ("[task:", "mr_merged", "ci_green", "step_reached:<step>", "workspace_removed",
                   "issue_closed", "answer_given", "time:<iso>", "manual", "tasks.py"):
        assert needle in chat.PROMPT

    allow = chief_perms.profile(wts=[])["permissions"]["allow"]
    assert any("tasks.py list" in rule for rule in allow)
    assert any("tasks.py show" in rule for rule in allow)


def test_edge_cases_links_ambiguous_prefix_quiet_and_human_cli(gl_home, monkeypatch):
    # GitHub/GitLab URLs, explicit prefixes, and dict/list inputs to parse_links
    links = tasks.parse_links(
        "ws:a, workspace:b, pr:#10, issue:https://gitlab.com/org/proj/-/issues/5, chat:chat-2",
        done_when="manual",
    )
    assert links == {"workspaces": ["a", "b"], "mr": "#10", "issue": "https://gitlab.com/org/proj/-/issues/5", "chat": "chat-2"}
    assert tasks.parse_links(["https://gitlab.com/org/proj/-/merge_requests/9", "https://github.com/o/r/issues/3"]) == {
        "workspaces": [], "mr": "org/proj!9", "issue": "o/r#3", "chat": None,
    }
    assert tasks.parse_links({"workspaces": ["w1", "w1"], "mr": "!1", "issue": "#2", "chat": "main"}) == {
        "workspaces": ["w1"], "mr": "!1", "issue": "#2", "chat": "main",
    }
    assert tasks.parse_links("#55", done_when="issue_closed")["issue"] == "#55"
    assert tasks.parse_links("#55", done_when="mr_merged")["mr"] == "#55"

    # parse_when variants
    assert tasks.parse_when(None) is None
    assert tasks.parse_when("") is None
    assert tasks.parse_when("1700000000") == 1700000000
    assert tasks.parse_when(1700000000.5) == 1700000000
    assert isinstance(tasks.parse_when("2026-12-18T10:00:00Z"), int)
    with pytest.raises(ValueError):
        tasks.parse_when(True)

    # Human CLI output across add, list, note, close, reopen, drop
    r_add = _run_cli(gl_home, "add", "Human output test", "--done-when", "ci_green", "--links", "ws1, !7", "--due", "2026-12-20")
    assert r_add.returncode == 0 and "added t-" in r_add.stdout
    tid = r_add.stdout.split()[1]
    assert "t-" in _run_cli(gl_home, "list", "--source", "chat").stdout
    assert "noted t-" in _run_cli(gl_home, "note", tid, "Checking CI", "--next-check", "2026-12-19").stdout
    assert "closed t-" in _run_cli(gl_home, "close", tid, "--evidence", "CI passed").stdout
    assert "reopened t-" in _run_cli(gl_home, "reopen", tid, "--status", "waiting", "--next-check", "1700000500").stdout
    assert "dropped t-" in _run_cli(gl_home, "drop", tid, "--reason", "No longer needed").stdout

    # Short prefix (< 4 hex chars after 't-') is rejected; ambiguous 4-char prefix fails with ValueError.
    t1 = tasks.add("First", now=100)
    with pytest.raises(KeyError, match="at least 4 hex chars"):
        tasks.show("t")
    with pytest.raises(KeyError, match="at least 4 hex chars"):
        tasks.show("t-")
    with pytest.raises(KeyError, match="at least 4 hex chars"):
        tasks.show(t1["id"][:5])
    assert tasks._find_index([{"id": "t-abcd1111"}, {"id": "t-abcd2222"}], "t-abcd1111") == 0
    with pytest.raises(ValueError, match="ambiguous"):
        tasks._find_index([{"id": "t-abcd1111"}, {"id": "t-abcd2222"}], "t-abcd")

    # Validation errors on add / reopen / add_note / list_tasks
    with pytest.raises(ValueError):
        tasks.add("   ")
    with pytest.raises(ValueError):
        tasks.add("x", source="nope")
    with pytest.raises(ValueError):
        tasks.add("x", status="nope")
    with pytest.raises(ValueError):
        tasks.reopen(t1["id"], status="done")
    with pytest.raises(ValueError):
        tasks.add_note(t1["id"], "   ")
    with pytest.raises(ValueError):
        tasks.add_note(t1["id"], "ok", status="done")
    with pytest.raises(ValueError):
        tasks.list_tasks(status="nope")
    with pytest.raises(ValueError):
        tasks.list_tasks(source="nope")

    # tasks.quiet suppresses errors and logs dash_error without raising
    monkeypatch.setattr(tasks, "capture_reply", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    assert tasks.quiet("capture_reply", "[task: x | done when: manual]") is None
    assert any(e.get("kind") == "dash_error" and e.get("comp") == "tasks" for e in _diag_events(gl_home))

    # Silent watch turn does not capture tasks
    _stub_chat_turn(gl_home, monkeypatch, "(nothing)\n[task: Should not record | done when: manual]\n[hexes:]")
    before = len(tasks.load())
    chat.turn("(Greenlight's watch: anything need the user?)", "claude-haiku-5-5", None)
    assert len(tasks.load()) == before

    # Dragged hexes preamble still classifies chat vs voice cleanly
    assert chat.turn_source(
        "The user dragged these workspaces from the dashboard into the chat; this message is about them:\n- fix-ci\n\nFix it"
    ) == "chat"
    assert chat.turn_source(
        "The user dragged these workspaces from the dashboard into the chat; this message is about them:\n- fix-ci\n\n"
        "(Voice mode: the user is talking to you out loud.)\nFix it"
    ) == "voice"


def test_main_in_process_coverage_and_errors(gl_home, capsys):
    assert tasks.main(["list"]) == 0
    assert "(no tasks)" in capsys.readouterr().out

    assert tasks.main([
        "add", "Check release", "--done-when", "time:2026-12-18T09:00:00Z",
        "--ws", "rel-ws", "--mr", "!11", "--issue", "#22", "--chat", "main", "--json",
    ]) == 0
    tid = json.loads(capsys.readouterr().out)["id"]

    assert tasks.main(["list", "--ws", "rel-ws"]) == 0
    assert tid in capsys.readouterr().out

    assert tasks.main(["show", tid]) == 0
    detail = capsys.readouterr().out
    assert "done_when:" in detail and "history:" in detail and "links:" in detail

    assert tasks.main(["note", tid, "Waiting on freeze", "--status", "blocked"]) == 0
    assert "noted " in capsys.readouterr().out

    assert tasks.main(["close", tid, "--evidence", "Released v2.0"]) == 0
    assert "closed " in capsys.readouterr().out

    assert tasks.main(["show", tid]) == 0
    assert "evidence:" in capsys.readouterr().out

    assert tasks.main(["reopen", tid, "--note", "Hotfix needed"]) == 0
    assert "reopened " in capsys.readouterr().out

    assert tasks.main(["drop", tid, "--reason", "Moved to v2.1"]) == 0
    assert "dropped " in capsys.readouterr().out

    assert tasks.main(["show", "t-missing"]) == 1
    err_out = capsys.readouterr().err
    assert err_out.startswith("error: task not found:") and not err_out.startswith('error: "')

    # Non-list / malformed tasks.json shapes are handled safely on load and blocked on write
    (gl_home / "tasks.json").write_text(json.dumps({"tasks": "bad"}))
    assert tasks.load() == []
    assert tasks.main(["add", "Will not overwrite"]) == 1
    assert "corrupt task ledger" in capsys.readouterr().err
    assert tasks.parse_markers("") == []
    assert tasks.parse_markers(None) == []
    assert tasks.capture_reply("No markers here.") == []
    with pytest.raises(ValueError):
        tasks.parse_iso(123)  # type: ignore[arg-type]
    with pytest.raises(KeyError):
        tasks.show("")


def test_review_regressions_dedupe_markdown_links_proactive_and_transitions(gl_home, monkeypatch, capsys):
    # 1. Markdown links with commas and [PR](#77) board disambiguation
    (gl_home / "last.json").write_text(json.dumps({
        "rows": [{"name": "api-v2", "project": "acme/api", "mr": {"ref": "#77"}}],
    }))
    links = tasks.parse_links(
        "fix-ci, [PR #42, auth fix](https://github.com/acme/api/pull/42)",
        done_when="manual",
    )
    assert links == {"workspaces": ["fix-ci"], "mr": "acme/api#42", "issue": None, "chat": None}
    board_md = tasks.parse_links("[PR](#77)", done_when="manual")
    assert board_md["mr"] == "#77" and board_md["issue"] is None

    # 2. capture_reply dedupes repeated markers against active tasks (both within one reply and across turns)
    reply = (
        "On it.\n"
        "[task: Fix flaky test | done when: mr_merged | links: fix-flaky, !42]\n"
        "[task: fix flaky test | done when: mr_merged | links: fix-flaky, !42]\n"
        "[hexes: fix-flaky]"
    )
    first = tasks.capture_reply(reply, default_source="chat", chat="main")
    second = tasks.capture_reply(reply, default_source="chat", chat="main")
    assert len(first) == 1 and second == []
    assert len(tasks.load()) == 1
    # Once closed, a new capture of the same marker creates a fresh task.
    tasks.close(first[0]["id"], evidence="merged")
    third = tasks.capture_reply(reply, default_source="chat", chat="main")
    assert len(third) == 1 and third[0]["id"] != first[0]["id"]

    # 3. Idempotent close/reopen/drop do not emit duplicate diag lifecycle events
    tid = third[0]["id"]
    before_ev = len([e for e in _diag_events(gl_home) if e.get("kind") == "task"])
    tasks.close(tid, evidence="done once")
    tasks.close(tid)
    tasks.reopen(tid)
    tasks.reopen(tid)
    tasks.drop(tid, reason="not needed")
    tasks.drop(tid)
    after_ev = [e for e in _diag_events(gl_home) if e.get("kind") == "task"][before_ev:]
    assert [(e["op"], e["status"]) for e in after_ev] == [
        ("close", "done"),
        ("reopen", "open"),
        ("drop", "dropped"),
    ]

    # 4. Proactive watch/check-in turns default source to 'promise'
    _stub_chat_turn(
        gl_home,
        monkeypatch,
        "I'll check back after CI.\n[task: Watch CI proactively | done when: ci_green | links: api-v2]\n[hexes: api-v2]",
    )
    chat.turn("(Greenlight's watch: anything need the user?)", "claude-haiku-5-5", None)
    assert tasks.load()[-1]["source"] == "promise"

    # 5. asked_question preserves capitalized prose tags like [Note: ...] while stripping [Task: ...]
    assert chat.asked_question("Proceed?\n[Note: see PR 42]") is None
    assert chat.asked_question("Proceed?\n[Task: Track PR | done when: mr_merged]\n[hexes: ws]") == "Proceed?"

    # 6. CLI catches OSError cleanly with exit 1
    monkeypatch.setattr(tasks, "add", lambda *a, **kw: (_ for _ in ()).throw(PermissionError("read-only")))
    assert tasks.main(["add", "Blocked write"]) == 1
    assert "read-only" in capsys.readouterr().err


def test_a_damaged_ledger_is_named(gl_home, capsys):
    (gl_home / "tasks.json").write_text('{"tasks": [}')
    assert tasks.main(["add", "x"]) == 1
    err = capsys.readouterr().err
    assert f"{gl_home / 'tasks.json'} is damaged" in err and "line 1" in err
