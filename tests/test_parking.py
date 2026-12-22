"""parking.py: a parked workspace that needs you comes back to the floor and stays there; one you parked with its need stays parked."""
import io
import json
import os
import sys
import tempfile
from pathlib import Path

os.environ.setdefault("GREENLIGHT_HOME", tempfile.mkdtemp())
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pytest  # noqa: E402

import dash  # noqa: E402
import dwim  # noqa: E402
import greenlight  # noqa: E402
import microtick  # noqa: E402
import orchestrate  # noqa: E402
import parking  # noqa: E402
import peers  # noqa: E402

QUIET = {"state": "none", "type": None, "last": ""}


class Host:
    """One host with one workspace: its live goal and agent, and what a scan of them saves."""

    def __init__(self, monkeypatch, tmp_path):
        self.goal, self.agent, self.mr, self.queued, self.sent = "Ship it (parked)", {}, {"iid": 7, "ref": "#7", "forge": "github", "state": "opened", "role": "author"}, [], []
        monkeypatch.setattr(greenlight, "STATE", tmp_path)
        monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
        monkeypatch.setattr(dash, "DASH", tmp_path / "dash", raising=False)
        monkeypatch.setattr(dash, "live_agents", lambda *a, **k: {"w1": (self.tree(), self.agent)})
        monkeypatch.setattr(greenlight, "orca", self.orca)
        monkeypatch.setattr(microtick, "orchestrator_enabled", lambda *a, **k: True)
        monkeypatch.setattr(microtick, "enqueue", lambda path, reason="", **k: self.queued.append((path, reason)))

    def tree(self):
        return {"displayName": "ws", "worktreeId": "w1", "path": "/w/ws", "branch": "refs/heads/ws", "repo": "app", "comment": self.goal,
                "agents": [self.agent] if self.agent else []}

    def orca(self, *a):
        if a[:2] == ("worktree", "set"):
            assert a[3] == "id:w1", a
            self.goal = a[-1]
        return {"worktrees": [self.tree()]}

    def scan(self):
        parked, ask = parking.says_parked(self.goal), self.agent.get("lastAssistantMessage") or ""
        waits = self.agent.get("state") == "waiting"
        row = {"id": "w1", "name": "ws", "path": "/w/ws", "branch": "ws", "project": "acme/app", "forge": "github", "goal": self.goal, "comment": self.goal, "mr": self.mr,
               "agent": {**QUIET, **({"state": self.agent["state"], "type": "claude", "last": ask} if self.agent else {})},
               "next": {"step": "parked" if parked else "ci_green", "owner": "me" if waits else "parked" if parked else "ci",
                        "action": f"agent is waiting on you: {ask}" if waits else ""}}
        (greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
        return row

    def tick(self):
        row = self.scan()
        return parking.run([row], {}, [row])

    def asks(self, text="Which one?"):
        self.agent = {"state": "waiting", "agentType": "claude", "lastAssistantMessage": text}

    def on_floor(self):
        p, = dash.snapshot()["pucks"]
        return not p["hidden"]


@pytest.fixture
def ws(monkeypatch, tmp_path):
    h = Host(monkeypatch, tmp_path)
    h.scan()
    return h


def test_parked_by_hand_that_needs_you_is_on_the_floor_at_once_and_unparked_for_good(ws):
    assert ws.tick() == [] and not ws.on_floor()
    ws.asks()
    assert ws.on_floor(), "its agent waits, and the snapshot still hides it"
    assert ws.tick() == ["ws"] and ws.goal == "Ship it" and ws.queued == [("/w/ws", "recheck")]
    ws.agent = {}  # answered: it doesn't go back to the rail
    assert ws.tick() == [] and ws.on_floor()
    assert "unparked as it needs you" in greenlight.history_file("ws").read_text()


def test_a_park_holds_against_the_need_it_was_parked_with_and_not_the_next_one(ws):
    ws.goal = "Ship it"
    ws.asks()
    ws.scan()
    dash.park("ws", True)
    assert not ws.on_floor(), "it jumped back before the tick saw the park"
    assert ws.tick() == [] and ws.tick() == [] and not ws.on_floor()
    ws.asks("Something else?")  # no quiet tick between the two
    assert ws.tick() == ["ws"] and ws.goal == "Ship it" and ws.on_floor()
    dash.park("ws", True)  # parked again
    assert ws.tick() == [] and not ws.on_floor()


def test_the_same_question_after_a_quiet_spell_is_a_new_need(ws):
    ws.asks()
    dash.park("ws", True)
    assert ws.tick() == []
    ws.agent = {}
    assert ws.tick() == [] and parking.holds() == {}
    ws.asks()
    assert ws.on_floor() and ws.tick() == ["ws"]


def test_parking_one_that_came_back_before_its_tick_holds(ws, monkeypatch):
    ws.asks()
    row = ws.scan()
    assert ws.on_floor()
    dash.park("ws", True)  # its goal said (parked) all along
    assert not ws.on_floor()
    held = parking.holds()
    reads = iter([{}, held])  # parked while the tick was already running
    monkeypatch.setattr(parking, "holds", lambda: next(reads, held))
    assert parking.run([row], {}, [row]) == [] and ws.goal == "Ship it (parked)"


@pytest.mark.parametrize("why", ["block", "error", "drift", "question"])
def test_every_need_the_floor_shows_unparks(ws, monkeypatch, why):
    row, cards = ws.scan(), {}
    if why == "block":
        monkeypatch.setattr("lifestage.blocks", lambda: {"acme/app!7": {"reason": "discussion", "why": "3 threads are waiting on you"}})
    elif why == "error":
        row["next"] = {"step": "error", "owner": "me", "action": "greenlight couldn't evaluate"}
    elif why == "drift":
        row["card"], cards = "ws", {"ws": {"steward_drift": {"kind": "head_changed"}}}
    else:
        monkeypatch.setattr("decisions.load", lambda: [{"id": "d1", "worktree_id": "w1", "answer": None, "closed": None}])
    assert parking.run([row], cards, [row]) == ["ws"] and ws.goal == "Ship it"


def test_left_alone_merged_other_hosts_and_answered_questions(ws, monkeypatch):
    ws.asks()
    row = ws.scan()
    assert parking.run([{**row, "hostId": "other"}], {}, [row]) == []
    assert parking.run([{**row, "mr": {**row["mr"], "state": "merged"}}], {}, [row]) == []
    monkeypatch.setattr("decisions.load", lambda: [{"id": "d1", "worktree_id": "w1", "answer": "yes", "closed": None}])
    ws.agent = {}
    assert ws.tick() == [] and ws.goal == "Ship it (parked)"


@pytest.mark.parametrize("theirs,unparks", [
    ({"name": "other", "project": "acme/app", "ref": "#7", "step": "verified"}, False),  # the same PR, under another name
    ({"name": "ws", "project": "acme/app", "ref": "", "step": "freeform"}, False),
    ({"name": "ws", "project": "acme/app", "ref": "#7", "step": "parked"}, True),
    ({"name": "ws", "project": "acme/other", "ref": "#7", "step": "verified"}, True)])
def test_a_copy_another_host_works_on_keeps_this_one_parked(ws, monkeypatch, theirs, unparks):
    monkeypatch.setattr(peers, "boards", lambda refresh=False: {"box": {"rows": [theirs]}, "down": {"err": "unreachable"}})
    ws.asks()
    assert ws.tick() == (["ws"] if unparks else []) and parking.says_parked(ws.goal) != unparks
    assert ws.on_floor(), "it needs you either way"


def test_an_answer_unparks_before_any_tick(ws, monkeypatch, capsys):
    monkeypatch.setattr(dash, "answer", lambda name, text, chat=False, pick=False: ws.sent.append(text) or {"ok": True})
    monkeypatch.setattr("sys.stdin", io.StringIO("the first"))
    ws.asks()
    dash.main(["answer", "ws"])
    assert ws.sent == ["the first"] and ws.goal == "Ship it" and json.loads(capsys.readouterr().out)["ok"]
    dash.park("ws", True)  # parked with that question: answering it doesn't unpark
    monkeypatch.setattr("sys.stdin", io.StringIO("the second"))
    ws.scan()
    dash.main(["answer", "ws"])
    assert ws.goal == "Ship it (parked)"


def test_goals_you_type_and_board_commands_hold_too(ws, monkeypatch):
    ws.goal = "Ship it"
    ws.asks()
    ws.scan()
    monkeypatch.setattr(dash, "tree", lambda path: (greenlight.orca, ws.tree()))
    dash.tree_goal("/w/ws", "Ship it (parked)")
    assert not ws.on_floor() and ws.tick() == []
    dash.tree_goal("/w/ws", "Ship it")
    assert parking.holds() == {} and ws.on_floor()
    r = dwim.apply({"actions": [{"verb": "park", "ws": "ws"}], "text": "park ws"})
    assert r["done"] == ["ws"] and not ws.on_floor() and ws.tick() == []
    dwim.undo(r["undo"])
    assert ws.goal == "Ship it" and ws.on_floor()


def test_waiting_on_another_mr_stays_parked_unless_someone_is_blocked_on_you(ws, monkeypatch):
    ws.goal = "Ship it"
    row = ws.scan()
    row["next"] = {"step": "merge", "owner": "dependency", "action": "waiting on #3 to merge first"}
    (greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    p, = dash.snapshot()["pucks"]
    assert p["hidden"] and p["auto_parked"]
    monkeypatch.setattr("blocking.cached", lambda: {"acme/app!7": {"reason": "discussion", "why": "3 threads are waiting on you"}})
    p, = dash.snapshot()["pucks"]
    assert not p["hidden"] and "auto_parked" not in p


def test_holds_of_removed_workspaces_go_and_a_fresh_one_stays(ws):
    for wid, v in (("gone", "n1"), ("new", parking.FRESH)):
        parking._set(wid, v)
    ws.tick()
    assert parking.holds() == {"new": parking.FRESH}


def test_the_tick_unparks_before_it_asks(ws, monkeypatch):
    ws.asks()
    row, asked = ws.scan(), []
    monkeypatch.setattr(orchestrate, "_scan_tick", lambda out, w, g: ([row], [row]))
    monkeypatch.setattr(orchestrate, "phase_cards", lambda rows: ({}, []))
    monkeypatch.setattr(orchestrate, "phase_me", lambda rows, cards: asked.extend(r["name"] for r in rows) or [])
    monkeypatch.setattr(orchestrate, "script", lambda *a: (0, ""))
    monkeypatch.setattr(orchestrate, "phase_ci", lambda *a, **k: {"ok": True, "done": []})
    monkeypatch.setattr(orchestrate, "phase_tasks", lambda *a, **k: {"ok": True, "done": []})
    monkeypatch.setattr(orchestrate, "_phase_promotions", list)
    monkeypatch.setattr(orchestrate, "act", lambda *a: [])
    out = orchestrate.tick()
    assert out["phases"]["unpark"] == {"ok": True, "done": ["ws"]} and ws.goal == "Ship it"
    assert asked == [], "asked about a step it's leaving: its next scan has the real one"
