"""ping_answered: an answered agent's "waiting on you" question closes on the next stream frame, an unanswered one never does."""
from __future__ import annotations

import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import time
from types import SimpleNamespace
from unittest import mock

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


def _session(kind, home, monkeypatch, sid, *entries, ws="/w/a"):
    """One agent's session in ws, stored where its harness keeps it."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(home / "claude"))
    monkeypatch.setenv("CODEX_HOME", str(home / "codex"))
    monkeypatch.setenv("AGY_HOME", str(home / "agy"))
    if kind == "claude":
        return _write(home / "claude", ws, *entries, name=f"{sid}.jsonl")
    if kind == "codex":
        f = home / "codex" / "sessions" / time.strftime("%Y/%m/%d") / f"rollout-{sid}.jsonl"
        entries = ({"type": "session_meta", "payload": {"id": sid, "cwd": ws}}, *entries)
    else:
        f = home / "agy" / "brain" / sid / ".system_generated" / "logs" / "transcript.jsonl"
        (home / "agy").mkdir(exist_ok=True)
        with contextlib.closing(sqlite3.connect(home / "agy" / "conversation_summaries.db")) as db, db:
            db.execute("create table if not exists conversation_summaries (conversation_id text primary key, workspace_uris text)")
            db.execute("insert or replace into conversation_summaries values (?, ?)", (sid, json.dumps([f"file://{ws}"])))
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text("".join(json.dumps(e) + "\n" for e in entries))
    return f


@pytest.fixture()
def rig(gl_home, tmp_path, monkeypatch):
    """A workspace whose agent asked ASK, as the last scan saw it, with its question open and a live listing to change."""
    monkeypatch.setattr(greenlight, "_OUTBOX_CACHE", None, raising=False)
    decisions.clear_cache()
    for memo in (ping_answered._ANSWERED, ping_answered._FINISHING, ping_answered._ON_SCREEN, ping_answered._TRUST):
        memo.clear()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(ade_basement, "_agent_home", lambda session, kind: str(tmp_path / "claude"))
    drained: list[int] = []
    monkeypatch.setattr(auto, "drain_microticks", lambda *a: drained.append(1))
    ws = tmp_path / "ws-a"
    (ws / ".git").mkdir(parents=True)
    (gl_home / "automations.json").write_text(json.dumps({"greenlight": {"kind": "orchestrator", "enabled": True, "schedule": "*/30 * * * *"}}))
    agent = {"state": "waiting", "type": "claude", "pane_key": "basement:%9", "created": 1000, "said": ASK, "last": ASK,
             "asking": {"agent": "claude", "kind": "reply", "text": ASK, "cmd": "", "said_h": H}}
    row = {"id": str(ws), "name": "ws-a", "path": str(ws), "project": "acme/w", "agent": agent, "mr": {},
           "next": {"step": "ci_green", "owner": "me", "action": f"agent is waiting on you: {ASK}"}}
    ag = {"paneKey": "basement:%9", "handle": "%9", "session": "mc-a", "createdAt": 1000, "agentType": "claude", "state": "done", "said": ASK}
    w = {"worktreeId": str(ws), "path": str(ws), "agents": [ag]}
    r = SimpleNamespace(home=gl_home, claude=tmp_path / "claude", ws=ws, row=row, ag=ag, w=w, drained=drained)

    def ask(text=f"ws-a: agent is waiting on you: {ASK}", kind="agent-waiting"):
        greenlight.ping(text, str(ws), [str(ws)], kind)
        assert str(ws) in greenlight.pinged()

    def save(ts=1, alone=None, scan_id="s1"):
        r.scan = {"scan_id": scan_id, "ts": ts, "rows": json.loads(json.dumps([row])), "row_patches": [{"id": str(ws), "started_ns": alone}] if alone else []}
        (gl_home / "last.json").write_text(json.dumps(r.scan))

    def sweep():
        w.pop("answered", None)
        ping_answered.sweep(SimpleNamespace(scan=r.scan), {str(ws): (w, ag)})
        return str(ws) in greenlight.pinged()

    def resolves():
        lines = [json.loads(x) for x in (gl_home / "outbox.jsonl").read_text().splitlines()]
        return [x for x in lines if x.get("resolve") == str(ws)]

    r.ask, r.sweep, r.resolves, r.save = ask, sweep, resolves, save
    save()
    r.reasons = lambda: next((e["reasons"] for e in microtick.entries()), {})
    r.transcript = lambda *entries: _write(r.claude, ws, *entries)
    return r


@pytest.mark.parametrize(("turns", "line"), [(ade_common._claude_turns, _claude), (ade_common._codex_turns, _codex), (ade_common._agy_turns, _agy)])
def test_your_prompt_after_the_reply_is_the_proof(turns, line, tmp_path, monkeypatch):
    kind = {_claude: "claude", _codex: "codex", _agy: "agy"}[line]

    def answered(*entries):
        _session(kind, tmp_path, monkeypatch, "one", *entries)
        ade_common._TURNS.clear()
        return ade_common.agent_answered(kind, "/w/a", H)

    assert list(turns([json.dumps(line("user", "go")), json.dumps(line("assistant", ASK))])) == [None, ASK]
    assert not answered(line("user", "go"), line("assistant", ASK))
    assert answered(line("assistant", ASK), line("user", "yes"))
    assert answered(line("assistant", ASK), line("user", "yes"), line("assistant", "Running it."))
    assert not answered(line("assistant", ASK), line("assistant", "A check finished; my question stands."))
    assert not answered(line("assistant", ASK), line("user", "wait"), line("assistant", ASK))  # asked again, word for word
    assert not answered(line("assistant", "Something else."), line("user", "yes"))  # the ask isn't in what was read
    assert not ade_common.agent_answered(kind, "/w/a", "")


@pytest.mark.parametrize(("kind", "line"), [("claude", _claude), ("codex", _codex), ("agy", _agy)])
def test_another_sessions_answer_proves_nothing(kind, line, tmp_path, monkeypatch):
    """Two agents here asked the same thing. The one you answered never speaks for the other, whichever wrote last."""
    def answered(sid=None):
        return ade_common.agent_answered(kind, "/w/a", H, session_id=sid)
    asked, yes = line("assistant", ASK), line("user", "yes")
    theirs = _session(kind, tmp_path, monkeypatch, "theirs", asked, yes)
    mine = _session(kind, tmp_path, monkeypatch, "mine", asked)
    for newest in (theirs, mine):
        os.utime(newest, (time.time() + 60,) * 2)
        assert answered("theirs") and not answered("mine") and not answered("gone"), newest
        assert not answered(), newest  # it can't tell whose question this is: one of them is still open
        os.utime(newest, None)
    said = ade_common.agent_said(kind, "/w/a", session_id="mine"), ade_common.agent_said(kind, "/w/a", session_id="theirs")
    assert said == (ASK, "")
    _session(kind, tmp_path, monkeypatch, "mine", asked, yes)
    _session(kind, tmp_path, monkeypatch, "theirs", asked)
    assert answered("mine") and not answered("theirs") and not answered()
    f = _session(kind, tmp_path, monkeypatch, "theirs", line("assistant", "Something else."))
    assert not answered()  # its question may lie further back than is read
    os.utime(f, (10, 10))
    assert ade_common.agent_answered(kind, "/w/a", H, since_ms=11_000)  # from before this agent started: "mine" is alone


def test_answering_a_sibling_with_the_same_question_leaves_this_one_open(rig):
    asked, yes = _claude("assistant", ASK), _claude("user", "yes")
    sibling = {"paneKey": "basement:%8", "handle": "%8", "session": "mc-b", "createdAt": 500, "agentType": "claude", "state": "working", "sessionId": "b"}
    rig.row["agent"]["sid"] = rig.ag["sessionId"] = "a"
    rig.save()
    rig.w["agents"].append(sibling)
    a = _write(rig.claude, rig.ws, asked, name="a.jsonl")
    b = _write(rig.claude, rig.ws, asked, yes, _claude("assistant", "Running it."), name="b.jsonl")
    os.utime(b, (time.time() + 60,) * 2)
    rig.ask()
    for live in ({"said": ASK}, {"said": "Running it."}, {"state": "working"}):
        rig.ag.update(live)
        assert rig.sweep() and not rig.w.get("answered"), live
    rig.ag["sessionId"] = "b"  # its pane resumed the session where the same question was answered
    assert rig.sweep()
    rig.ag["sessionId"] = "a"
    del rig.row["agent"]["sid"]  # a scan that couldn't tell whose session it read
    rig.save()
    assert rig.sweep()
    a.unlink()
    assert rig.sweep()  # nor when only the sibling's is left to read
    rig.row["agent"]["sid"] = "a"
    rig.save()
    assert not rig.reasons() and not rig.resolves()
    _write(rig.claude, rig.ws, asked, name="b.jsonl")
    sibling.update(state="done", said=ASK)
    _write(rig.claude, rig.ws, asked, yes, name="a.jsonl")
    assert not rig.sweep() and rig.w["answered"] and len(rig.resolves()) == 1  # yours, while the sibling still asks


@pytest.mark.skipif(not shutil.which("tmux"), reason="needs tmux")
def test_real_tmux_siblings_keep_their_own_reply(rig, tmp_path, monkeypatch):
    """The live listing of two Claude tabs in one workspace: each shows its own session's reply, so the row stays yours too."""
    ab = ade_basement
    monkeypatch.setattr(ab, "TMUX_SOCKET", f"gl-pa-{os.getpid()}")
    monkeypatch.setattr(ab, "CLAUDE_SESSIONS", rig.claude / "sessions")
    monkeypatch.setitem(ab.last_agent.CMDS, "claude", {"sleep"})
    monkeypatch.setattr(ab, "state", lambda *a, **kw: "done")
    monkeypatch.setattr(ab.external, "by_worktree_safe", lambda paths: {})
    (rig.home / "imported.json").write_text("{}")
    ws = tmp_path.resolve() / "two"
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    ab.REPOS.write_text(json.dumps([str(ws)]))
    (rig.claude / "sessions").mkdir(parents=True)
    asked = _claude("assistant", ASK)
    try:
        for s, sid in (("mc-a", "sid-a"), ("mc-b", "sid-b")):
            ab.tmux("new-session", "-d", "-s", s, "-c", str(ws), "printf '\\033]2;✳ Claude Code\\007'; exec sleep 300")
            (rig.claude / "sessions" / f"{s}.json").write_text(json.dumps(
                {"sessionId": sid, "kind": "interactive", "tmux": f"{s}:@1.%1", "updatedAt": 1}))
            os.utime(_write(rig.claude, ws, asked, name=f"{sid}.jsonl"), (time.time() + 5,) * 2)

        def said(listing):
            return {a["session"]: a.get("said") for w in listing for a in w["agents"]}
        deadline = time.monotonic() + 10
        while said(ab.worktrees()) != {"mc-a": ASK, "mc-b": ASK} and time.monotonic() < deadline:
            time.sleep(0.2)
        f = _write(rig.claude, ws, asked, _claude("user", "yes"), _claude("assistant", "Running it."), name="sid-b.jsonl")
        os.utime(f, (time.time() + 60,) * 2)
        want = {"mc-a": ASK, "mc-b": "Running it."}
        assert said(ab.worktrees()) == want and said([ab.show(str(ws))]) == want

        def scanned(w):
            w = {**w, "displayName": "two", "repoId": "r"}
            return greenlight.workspace_row(w, "demo", "github", "acme/w", {})[0]["agent"].get("sid")
        listed = next(w for w in ab.worktrees() if w["path"] == str(ws))
        assert scanned(listed) == greenlight.primary_agent(listed["agents"])["sessionId"]
        for a in listed["agents"]:  # split panes of one tmux session: the listing knows the id of only one
            a.update(session="mc-a", sessionId="sid-a")
        assert scanned(listed) is None
    finally:
        subprocess.run(["tmux", "-L", ab.TMUX_SOCKET, "kill-server"], capture_output=True)


def test_a_sibling_reads_its_reply_from_its_own_login(tmp_path, monkeypatch):
    monkeypatch.setattr(ade_basement, "_agent_home", lambda session, kind: str(tmp_path / session))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "mc-b"))
    for home, said in (("mc-a", ASK), ("mc-b", "Another login's copy of the session.")):
        _write(tmp_path / home, "/w/a", _claude("assistant", said), name="a.jsonl")
    ags = [{"agentType": "claude", "state": "done", "session": s, "sessionId": sid, "said": "newest"} for s, sid in (("mc-a", "a"), ("mc-b", "gone"))]
    ade_basement._attach_own_said({"path": "/w/a", "agents": ags})
    assert [a.get("said") for a in ags] == [ASK, None]


def test_a_new_empty_transcript_never_brings_back_the_last_sessions_reply(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    os.utime(_write(tmp_path, "/w/a", _claude("assistant", ASK), _claude("user", "yes"), name="old.jsonl"), (10, 10))
    assert ade_common.agent_answered("claude", "/w/a", H)
    _write(tmp_path, "/w/a", name="new.jsonl")
    assert ade_common.claude_turn("/w/a") == (None, "") and not ade_common.agent_answered("claude", "/w/a", H)


def test_a_note_claude_code_writes_itself_is_not_you(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    notes = [_claude("user", NOTE), _claude("user", " \n"), _claude("user", "<command-name>/usage</command-name>"),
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
    for you in ("yes", "<command-message>go</command-message>\n<command-name>/go</command-name>", "<bash-input>gh run rerun 123</bash-input>",
                "<command-name>/goal</command-name>\n<command-args>re-run it</command-args>"):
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
    rig.save()
    rig.ask()
    rig.ag.update(state="working")
    monkeypatch.setattr(ade_basement.time, "sleep", lambda s: None)
    for shots, gone in (([menu], False), ([["", ""]], False), ([None], False), ([idle, menu], False), ([idle, None], False), ([idle, idle], True)):
        left = iter(shots)
        monkeypatch.setattr(ade_basement, "screen", lambda h, left=left: next(left))
        assert rig.sweep() is not gone, shots
    assert rig.reasons() == {"answer": 1}


def test_a_trust_prompt_asked_and_accepted_between_two_scans_closes(rig, monkeypatch):
    rig.row["next"].update(owner="greenlight", action="dispatch an agent")  # the last scan is from before the launch
    rig.save()
    rig.ag.update(state="waiting", asking={"agent": "claude", "kind": "trust", "text": "Do you trust this folder?", "cmd": ""})
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: 1 / 0)
    greenlight.ping("ws-a: its agent is on a trust prompt", f"@trust:{rig.ws}", [str(rig.ws)], "trust")
    rig.sweep()  # the frame that shows it says which pane it's on
    rig.ag.update(state="done")
    del rig.ag["asking"]
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: False)
    rig.sweep()
    assert f"@trust:{rig.ws}" in greenlight.pinged() and not rig.reasons()
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: (handle, kind) == ("%9", "claude"))
    rig.sweep()
    assert f"@trust:{rig.ws}" not in greenlight.pinged() and rig.reasons() == {"answer": 1}


def test_a_trust_prompt_only_the_scan_saw_closes(rig, monkeypatch):
    rig.row["agent"]["asking"] = {"agent": "claude", "kind": "trust", "text": "Do you trust this folder?", "cmd": ""}
    rig.save()
    greenlight.ping("ws-a: its agent is on a trust prompt", f"@trust:{rig.ws}", [str(rig.ws)], "trust")
    rig.ag.update(state="done")
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: True)
    rig.sweep()
    assert f"@trust:{rig.ws}" in greenlight.pinged()  # maybe asked by another launch after this frame's listing
    rig.sweep()  # accepted before this dashboard opened: no trust prompt shows in a listing taken since it was asked
    assert f"@trust:{rig.ws}" not in greenlight.pinged()


def test_an_old_pane_never_answers_a_new_launchs_trust_prompt(rig, monkeypatch):
    key, prompt = f"@trust:{rig.ws}", {"agent": "claude", "kind": "trust", "text": "Do you trust this folder?", "cmd": ""}
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: handle == "%9")

    def launch():
        greenlight.ping("ws-a: claude is waiting on a trust prompt", key, [str(rig.ws)], "trust-prompt", ask=True, dedupe=False)
        assert any(r["key"] == key and decisions.is_open(r) for r in decisions.load())
    now = greenlight.time.time()
    monkeypatch.setattr(greenlight.time, "time", lambda: now)  # both within one second
    launch()
    rig.ag.update(state="waiting", asking=prompt)
    rig.sweep()
    greenlight.resolve(key, "a scan closed it")
    rig.ag.update(state="done")
    del rig.ag["asking"]
    launch()  # another agent asks, a moment after this frame listed the panes
    rig.sweep()
    assert key in greenlight.pinged()
    new = {"paneKey": "basement:%10", "handle": "%10", "createdAt": 5, "agentType": "claude", "state": "waiting", "asking": prompt}
    rig.w["agents"].append(new)
    rig.sweep()
    new.update(state="working", asking=None)
    rig.sweep()
    assert key in greenlight.pinged()  # its own screen still shows it
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: handle == "%10")
    rig.sweep()
    assert key not in greenlight.pinged()

def test_the_row_leaves_you_even_when_the_scan_could_not_name_the_prompt(rig):
    del rig.row["agent"]["asking"]  # waiting by the screen's reading alone, so nothing on the row changes when it's answered
    rig.save()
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


def test_a_newer_question_under_the_same_workspace_stays_open(rig):
    """The frame still holds the scan that read A. Its answer must not close B, which a newer scan just asked."""
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.ag.update(state="working", said="")
    stale = rig.scan
    rig.row["agent"].update(said="Delete it?", asking={"kind": "reply", "text": "Delete it?", "said_h": ade_common.said_hash("Delete it?")})
    rig.save(2)
    rig.ask("ws-a: agent is waiting on you: Delete it?")
    rig.scan = stale
    assert rig.sweep() and not rig.resolves()


def test_a_question_asked_between_the_check_and_the_close_stays_open(rig):
    rig.ask()
    old = decisions.load()[-1]
    greenlight.resolve(str(rig.ws), "superseded")
    rig.ask("ws-a: agent is waiting on you: Delete it?")
    greenlight.resolve(str(rig.ws), "its agent was answered", only=old)
    assert str(rig.ws) in greenlight.pinged() and len(rig.resolves()) == 1
    greenlight.resolve(str(rig.ws), "its agent was answered", only=decisions.load()[-1])
    assert str(rig.ws) not in greenlight.pinged()
    rig.ask()
    read = decisions.load()[-1]
    greenlight.resolve(str(rig.ws), "its agent was answered", only=read)
    assert decisions.reopen_record(read["id"])["ok"]  # you put it back within the same second
    greenlight.resolve(str(rig.ws), "its agent was answered", only=read)
    assert str(rig.ws) in greenlight.pinged()


def test_a_question_published_after_its_answer_closes_on_every_open_stream(rig):
    """The tick asks seconds after its scan. Streams that saw the answer in between must still close it, with no new scan."""
    memos = (ping_answered._ANSWERED, ping_answered._FINISHING, ping_answered._ON_SCREEN)
    streams = [[{} for _ in memos] for _ in range(2)]

    def frame(stream):
        for memo, own in zip(memos, stream):
            memo.clear()
            memo.update(own)
        still_open = rig.sweep()
        for memo, own in zip(memos, stream):
            own.clear()
            own.update(memo)
        return still_open

    answer = [_claude("assistant", ASK), _claude("user", "no")]
    rig.transcript(*answer)
    rig.ag.update(state="done", said="Left it.")
    for s in streams * 2:
        assert not frame(s) and rig.w["answered"]  # both know the answer, and nothing has been asked yet
    rig.transcript(*answer, _claude("assistant", ASK))  # the agent asks the same thing anew before the question goes out
    rig.ask()
    for s in streams:
        assert frame(s) and not rig.w.get("answered")
    rig.transcript(*answer, _claude("assistant", ASK), _claude("user", "still no"))
    assert not frame(streams[0])
    assert decisions.reopen_record(decisions.load()[-1]["id"])["ok"]
    assert frame(streams[0]) and frame(streams[1])  # you put it back yourself
    greenlight.resolve(str(rig.ws), "test")
    for s in streams:
        n = len(rig.resolves())
        assert not frame(s)
        rig.ask()
        assert not frame(s) and len(rig.resolves()) == n + 1
    rig.ask("ws-a: everything is green. Mark it ready?", "keep-draft")
    assert frame(streams[0]) and frame(streams[1])  # another question under its id


@pytest.mark.parametrize("newer", [{"alone": 7}, {"scan_id": "s2"}])
def test_a_late_question_a_newer_scan_asked_in_the_same_words_stays_open(rig, newer):
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.ag.update(state="working", said="")
    assert not rig.sweep()
    stale = rig.scan
    rig.save(1, **newer)  # a one-workspace scan, or a full one in the same second, read the same words after this frame did
    rig.ask()
    rig.scan = stale
    assert rig.sweep() and not rig.resolves()


def test_the_same_prompt_again_is_a_new_question(rig, monkeypatch):
    rig.row["agent"]["asking"] = {"agent": "claude", "kind": "permission", "text": "Do you want to proceed?", "cmd": "make"}
    rig.save()
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, kind: True)
    for ts in (1, 2, 3):  # each time a scan reads it, the tick asks and you pick Yes, with or without a frame in between
        rig.save(1, alone=ts)  # a one-workspace scan, which keeps the full scan's ts
        rig.ask()
        if ts == 2:
            rig.ag.update(state="waiting")
            assert rig.sweep() and not rig.w.get("answered")
        rig.ag.update(state="working")
        assert not rig.sweep(), ts
        assert len(rig.resolves()) == ts and rig.reasons()["answer"] == ts
    rig.save(4)
    rig.sweep()  # one more scan that still lags, with nothing asked: it must not start a scan of its own each time
    assert rig.reasons()["answer"] == 3 and rig.w["answered"]


@pytest.mark.parametrize(("kind", "said", "closes"), [("claude", ASK, True), ("codex", "", True), ("codex", ASK, False)])
def test_a_prompt_only_the_screen_showed_closes_once_it_was_seen_and_left(rig, monkeypatch, kind, said, closes):
    del rig.row["agent"]["asking"]
    rig.row["agent"].update(said=said)
    rig.save()
    rig.ask()
    rig.transcript(_claude("assistant", ASK))
    monkeypatch.setattr(ade_basement, "prompt_gone", lambda handle, k: True)
    rig.ag.update(state="working", said="", agentType=kind)
    assert rig.sweep()  # its screen never showed this stream a prompt, so nothing has been seen to leave
    rig.ag.update(state="waiting")
    assert rig.sweep()
    rig.ag.update(state="working")
    assert rig.sweep() is not closes  # Codex asked in a reply: only its transcript can say it was answered


def test_an_unreadable_scan_never_stops_the_frame(rig):
    rig.ask()
    rig.scan["row_patches"] = [None]
    assert rig.sweep()
    assert "AttributeError" in (rig.home / "diag" / "events.jsonl").read_text()


def test_a_close_that_failed_is_tried_again(rig, monkeypatch):
    rig.ask()
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes"))
    rig.ag.update(state="working", said="")
    real = greenlight.resolve
    monkeypatch.setattr(greenlight, "resolve", mock.Mock(side_effect=OSError("disk")))
    assert rig.sweep() and not rig.w.get("answered")
    monkeypatch.setattr(greenlight, "resolve", real)
    assert not rig.sweep() and rig.w["answered"]


def test_an_answered_turn_that_already_read_a_large_file_still_counts(rig):
    rig.ask()
    big = {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t", "content": "x" * (3 * ade_common.TURN_TAIL)}]}}
    rig.transcript(_claude("assistant", ASK), _claude("user", "yes, look at the screenshot"), big)
    rig.ag.update(state="working", said="")
    assert not rig.sweep()


def test_no_scan_yet_is_not_a_failure(gl_home, monkeypatch):
    """Every stream frame of a new install sweeps before its first scan: thousands of these filled the trail in one night."""
    import diag

    class Frame:
        @property
        def scan(self):
            raise FileNotFoundError("last.json")

    logged = []
    monkeypatch.setattr(diag, "event", lambda kind, **kw: logged.append(kind))
    ping_answered.sweep(Frame(), {})
    assert not logged
