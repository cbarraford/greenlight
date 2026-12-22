"""ping_answered: an answered agent's "waiting on you" question closes on the next stream frame, an unanswered one never does."""
from __future__ import annotations

import json
import os
import re
from types import SimpleNamespace

import pytest

import ade_basement
import ade_common
import auto
import dash
import dashboard_rows
import decisions
import greenlight
import microtick
import ping_answered

ASK = "One job failed. May I re-run it with `gh run rerun 123 --failed`?"
H = ade_common.said_hash(ASK)
NOTE = "<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>\n</task-notification>"


def _claude(who, text, **extra):
    content = text if who == "user" else [{"type": "text", "text": text}]
    return {"type": who, "message": {"role": who, "content": content}, **extra}


def _codex(who, text):
    return {"type": "response_item", "payload": {"type": "message", "role": who, "content": [{"type": "text", "text": text}]}}


def _agy(who, text):
    return {"type": "USER_INPUT" if who == "user" else "PLANNER_RESPONSE", "content": text}


def _write(home, ws, *entries, name="s.jsonl"):
    d = home / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(ws))
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text("".join(json.dumps(e) + "\n" for e in entries))
    return d / name


@pytest.fixture()
def rig(gl_home, tmp_path, monkeypatch):
    """A workspace whose agent asked ASK, as the last scan saw it, with its question open and a live listing to change."""
    monkeypatch.setattr(greenlight, "_OUTBOX_CACHE", None, raising=False)
    decisions.clear_cache()
    ping_answered._ANSWERED.clear()
    ping_answered._FINISHING.clear()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(ade_basement, "_agent_home", lambda session, kind: str(tmp_path / "claude"))
    drained: list[int] = []
    monkeypatch.setattr(auto, "drain_microticks", lambda *a: drained.append(1))
    ws = tmp_path / "ws-a"
    (ws / ".git").mkdir(parents=True)
    (gl_home / "automations.json").write_text(json.dumps({"greenlight": {"kind": "orchestrator", "enabled": True}}))
    agent = {"state": "waiting", "type": "claude", "pane_key": "basement:%9", "created": 1000, "said": ASK, "last": ASK,
             "asking": {"agent": "claude", "kind": "reply", "text": ASK, "cmd": "", "said_h": H}}
    row = {"id": str(ws), "name": "ws-a", "path": str(ws), "project": "acme/w", "agent": agent, "mr": {},
           "next": {"step": "ci_green", "owner": "me", "action": f"agent is waiting on you: {ASK}"}}
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    ag = {"paneKey": "basement:%9", "handle": "%9", "session": "mc-a", "createdAt": 1000, "agentType": "claude", "state": "done", "said": ASK}
    w = {"worktreeId": str(ws), "path": str(ws), "agents": [ag]}
    r = SimpleNamespace(home=gl_home, claude=tmp_path / "claude", ws=ws, row=row, ag=ag, w=w, drained=drained)

    def ask(text=f"ws-a: agent is waiting on you: {ASK}", kind="agent-waiting"):
        greenlight.ping(text, str(ws), [str(ws)], kind)
        assert str(ws) in greenlight.pinged()

    def sweep():
        w.pop("answered", None)
        ping_answered.sweep(SimpleNamespace(scan={"rows": [row]}), {str(ws): (w, ag)})
        return str(ws) in greenlight.pinged()

    def resolves():
        lines = [json.loads(x) for x in (gl_home / "outbox.jsonl").read_text().splitlines()]
        return [x for x in lines if x.get("resolve") == str(ws)]

    r.ask, r.sweep, r.resolves = ask, sweep, resolves
    r.reasons = lambda: next((e["reasons"] for e in microtick.entries()), {})
    r.transcript = lambda *entries: _write(r.claude, ws, *entries)
    return r


@pytest.mark.parametrize(("turns", "line"), [(ade_common._claude_turns, _claude), (ade_common._codex_turns, _codex), (ade_common._agy_turns, _agy)])
def test_your_prompt_after_the_reply_is_the_proof(turns, line, monkeypatch):
    kind = {_claude: "claude", _codex: "codex", _agy: "agy"}[line]

    def answered(*entries):
        def turn(*a, scan, **kw):
            return scan[1](json.dumps(e) for e in entries)
        monkeypatch.setattr(ade_common, f"{kind}_turn", turn)
        return ade_common.agent_answered(kind, "/w/a", H)

    assert list(turns([json.dumps(line("user", "go")), json.dumps(line("assistant", ASK))])) == [None, ASK]
    assert not answered(line("user", "go"), line("assistant", ASK))
    assert answered(line("assistant", ASK), line("user", "yes"))
    assert answered(line("assistant", ASK), line("user", "yes"), line("assistant", "Running it."))
    assert not answered(line("assistant", ASK), line("assistant", "A check finished; my question stands."))
    assert not answered(line("assistant", ASK), line("user", "wait"), line("assistant", ASK))  # asked again, word for word
    assert not answered(line("assistant", "Something else."), line("user", "yes"))  # the ask isn't in what was read
    assert not ade_common.agent_answered(kind, "/w/a", "")


def test_a_note_claude_code_writes_itself_is_not_you(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    notes = [_claude("user", NOTE), _claude("user", "<command-name>/usage</command-name>"),
             _claude("user", "<local-command-stdout>5%</local-command-stdout>"),
             _claude("user", "a reminder", isMeta=True), _claude("user", "This session is continued", isCompactSummary=True)]
    for note in notes:
        _write(tmp_path, "/w/a", _claude("assistant", ASK), note)
        assert ade_common.claude_turn("/w/a")[1] == ASK, note  # the board keeps the question it still asks
        assert not ade_common.agent_answered("claude", "/w/a", H), note
        ade_common._TURNS.clear()
    _write(tmp_path, "/w/a", _claude("assistant", ASK), _claude("user", NOTE), _claude("user", "[Request interrupted by user]"))
    assert not ade_common.agent_answered("claude", "/w/a", H)  # Esc on the woken turn answers nothing
    ade_common._TURNS.clear()
    for you in ("yes", "<command-message>go</command-message>\n<command-name>/go</command-name>", "<bash-input>gh run rerun 123</bash-input>"):
        f = _write(tmp_path, "/w/a", _claude("assistant", ASK), _claude("user", NOTE), _claude("assistant", "Still waiting."), _claude("user", you))
        assert ade_common.agent_answered("claude", "/w/a", H), you
        assert ade_common.claude_turn("/w/a")[1] == ""
        ade_common._TURNS.clear()
    os.utime(f, (10, 10))
    assert not ade_common.agent_answered("claude", "/w/a", H, since_ms=11_000)  # an earlier session's transcript


def test_answering_closes_the_question_at_once_and_rescans_that_workspace(rig):
    rig.ask()
    marker = rig.home / "me-pings" / greenlight._mod("ws_state").safe(str(rig.ws))
    marker.parent.mkdir()
    marker.write_text("me-ping:x\n")
    rig.transcript(_claude("assistant", ASK))
    assert rig.sweep() and not rig.w.get("answered") and not rig.reasons()
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes, re-run it"))
    rig.ag.update(state="working", said="")
    del rig.ag["said"]
    assert not rig.sweep()
    assert [x["why"] for x in rig.resolves()] == ["its agent was answered"]
    assert rig.w["answered"] and not marker.exists()
    assert rig.reasons() == {"answer": 1} and rig.drained == [1]
    assert not rig.sweep() and rig.w["answered"]  # until that scan lands the row stays off you, with no second rescan
    assert rig.reasons() == {"answer": 1} and len(rig.resolves()) == 1
    rig.ag.update(state="done", said="The job is running again.")
    rig.sweep()  # its turn ended: whose move it is now needs one more look, and a short turn is over before the minute poll
    assert rig.reasons() == {"answer": 1, "agent_done": 1} and rig.drained == [1, 1]
    ping_answered._ANSWERED.clear()  # another dashboard's stream on this host, a moment later
    rig.sweep()
    assert len(rig.resolves()) == 1


def test_an_unanswered_question_stays_open(rig):
    rig.ask()
    rig.transcript(_claude("assistant", ASK), _claude("user", NOTE))
    for live in ({"state": "working"}, {"state": "done", "said": ""}, {"state": "done", "said": "A check passed."}):
        rig.ag.update(live)  # a background task woke it: it works for a moment, or says more, and your answer is still due
        assert rig.sweep() and not rig.w.get("answered"), live
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.w["agents"].append({"paneKey": "basement:%10", "state": "waiting", "agentType": "claude"})
    assert rig.sweep()  # another agent here waits on you
    rig.w["agents"].pop()
    for other in ({"paneKey": "basement:%8"}, {"createdAt": 2000}):
        was = {k: rig.ag[k] for k in other}
        rig.ag.update(other)
        assert rig.sweep(), other  # another pane, or a new session in the same one, says nothing about who asked
        rig.ag.update(was)
    assert not rig.reasons() and not rig.resolves()
    assert not rig.sweep()  # and the answer still counts once it is that agent's


def test_only_the_agents_own_question_closes(rig):
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.ag.update(state="working", said="")
    rig.ask("ws-a: everything is green. Mark it ready?", "keep-draft")
    assert rig.sweep() and rig.w["answered"] and not rig.resolves()  # another question under its id; the row still moves on
    greenlight.resolve(str(rig.ws), "test")
    ping_answered._ANSWERED.clear()
    rig.ask()
    with decisions.book() as recs:
        next(r for r in recs if decisions.is_open(r))["user_reopened"] = True
    assert rig.sweep()  # you put it back yourself


def test_a_prompt_counts_as_answered_only_once_it_left_the_screen(rig, monkeypatch):
    menu = ["⏺ I need to run this.", "", "Do you want to proceed?", "❯ 1. Yes", "  2. No"]
    idle = ["⏺ Done.", "", "─" * 40, "❯ ", "─" * 40, "  ? for shortcuts"]
    rig.row["agent"]["asking"] = {"agent": "claude", "kind": "permission", "text": "Do you want to proceed?", "cmd": "gh run rerun 123"}
    rig.ask()
    rig.ag.update(state="working")
    monkeypatch.setattr(ade_basement.time, "sleep", lambda s: None)
    for shots, gone in (([menu], False), ([["", ""]], False), ([None], False), ([idle, menu], False), ([idle, None], False), ([idle, idle], True)):
        left = iter(shots)
        monkeypatch.setattr(ade_basement, "screen", lambda h, left=left: next(left))
        assert rig.sweep() is not gone, shots
    assert rig.reasons() == {"answer": 1}


def test_a_trust_prompt_you_accepted_closes_its_own_question_too(rig, monkeypatch):
    rig.row["agent"]["asking"] = {"agent": "claude", "kind": "trust", "text": "Do you trust the files in this folder?", "cmd": ""}
    greenlight.ping("ws-a: its agent is on a trust prompt", f"@trust:{rig.ws}", [str(rig.ws)], "trust")
    rig.ag.update(state="done")
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: False)
    rig.sweep()
    assert f"@trust:{rig.ws}" in greenlight.pinged()
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: (handle, kind) == ("%9", "claude"))
    rig.sweep()
    assert f"@trust:{rig.ws}" not in greenlight.pinged()


def test_the_row_leaves_you_even_when_the_scan_could_not_name_the_prompt(rig):
    del rig.row["agent"]["asking"]  # waiting by the screen's reading alone, so nothing on the row changes when it's answered
    rig.ask()
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.ag.update(state="done", said="Running it.")
    assert not rig.sweep()
    row = json.loads(json.dumps(rig.row))
    dashboard_rows.update_agent(row, rig.w, rig.ag, 0, False)
    assert (row["next"]["owner"], row["next"]["action"]) == ("greenlight", dashboard_rows.NEXT_SCAN)
    assert dashboard_rows.state_of(row)[0] == "queued"
    rig.w.pop("answered")
    row = json.loads(json.dumps(rig.row))
    dashboard_rows.update_agent(row, rig.w, rig.ag, 0, False)
    assert row["next"]["owner"] == "me"  # without the proof it's still yours


def test_the_stream_frame_that_moves_the_row_has_already_closed_the_question(rig, monkeypatch):
    """What any dashboard reads, on this machine or over ssh: the outbox line is written before the frame goes out."""
    rig.ask()
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.ag.update(state="working", said="")
    seen = {}

    def snapshot(live=None, frame=None):
        seen.update(answered=live[str(rig.ws)][0].get("answered"), resolved=len(rig.resolves()))
        return {"ts": 1, "pucks": []}
    monkeypatch.setattr(dash, "live_agents", lambda frame=None: {str(rig.ws): (rig.w, rig.ag)})
    monkeypatch.setattr(dash, "snapshot", snapshot)
    monkeypatch.setattr(dash, "trees_payload", lambda *a, **k: {})
    assert dash._frame(True)["ts"] == 1
    assert seen == {"answered": True, "resolved": 1}


def test_no_rescan_where_no_scheduled_tick_runs_and_a_failure_never_stops_the_frame(rig, monkeypatch):
    (rig.home / "automations.json").write_text("{}")
    rig.ask()
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.ag.update(state="working", said="")
    monkeypatch.setattr(ade_common, "agent_answered", lambda *a, **k: 1 / 0)
    assert rig.sweep()
    monkeypatch.undo()
    trail = (rig.home / "diag" / "events.jsonl").read_text()
    assert "ZeroDivisionError" in trail and str(rig.ws) not in trail
