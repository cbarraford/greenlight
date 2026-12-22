"""parking.py: a parked workspace that needs you comes back to the floor and stays there; one you parked with its need stays parked."""
import contextlib
import io
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.setdefault("GREENLIGHT_HOME", tempfile.mkdtemp())
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pytest  # noqa: E402

import ade_common  # noqa: E402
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
        return parking.run([row], {}, [row], time.time_ns())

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
    assert ws.on_floor(), "a new question stays hidden till a tick"
    assert ws.tick() == ["ws"] and ws.goal == "Ship it" and ws.on_floor()
    dash.park("ws", True)  # parked again
    assert ws.tick() == [] and not ws.on_floor()


def test_the_same_question_after_a_quiet_spell_is_a_new_need(ws):
    ws.asks()
    dash.park("ws", True)
    assert ws.tick() == []
    ws.agent = {}
    assert ws.tick() == [] and parking.records()["w1"]["held"] == []
    ws.asks()
    assert ws.on_floor() and ws.tick() == ["ws"]


def test_parking_one_that_came_back_before_its_tick_holds(ws, monkeypatch):
    ws.asks()
    row = ws.scan()
    assert ws.on_floor()
    dash.park("ws", True)  # its goal said (parked) all along
    assert not ws.on_floor()
    ws.goal = "Ship it (parked)"
    assert parking.run([row], {}, [row], 0) == [] and ws.goal == "Ship it (parked)", "parked after the tick read its rows"

    def fetched(refresh=False):  # parked again, with the same need, while the tick waits on the peers
        dash.park("ws", True)
        return {}
    ws.asks("And this?")
    row = ws.scan()
    monkeypatch.setattr(peers, "boards", fetched)
    assert parking.run([row], {}, [row], time.time_ns()) == [] and ws.goal == "Ship it (parked)"


def test_a_question_asked_after_the_park_is_new_even_before_a_tick(ws):
    ws.goal = "Ship it"
    ws.agent = {"state": "working", "agentType": "claude"}
    ws.scan()
    dash.park("ws", True)
    assert not ws.on_floor()
    ws.asks()  # its first tick sees the park and the question together
    assert ws.on_floor() and ws.tick() == ["ws"]


def test_one_need_never_hides_another(ws, monkeypatch):
    opened = []
    monkeypatch.setattr("decisions.load", lambda: opened)
    ws.asks()
    ws.scan()
    dash.park("ws", True)
    opened.append({"id": "d1", "key": "w1", "worktree_id": "w1", "answer": None, "closed": None})  # greenlight asks about that same wait
    assert not ws.on_floor() and ws.tick() == []
    ws.agent = {"state": "done", "agentType": "claude"}  # the wait timed out; its question is still open
    assert ws.tick() == [] and not ws.on_floor()
    ws.asks()
    ws.scan()
    dash.park("ws", True)
    opened.append({"id": "d2", "key": "@budget:1", "worktree_id": "w1", "answer": None, "closed": None})  # another matter
    assert ws.on_floor() and ws.tick() == ["ws"]


def test_a_park_or_unpark_that_fails_leaves_the_record_as_it_was(ws, monkeypatch):
    ws.asks()
    ws.scan()
    dash.park("ws", True)
    before = parking.records()

    def broken(*a):
        if a[:2] == ("worktree", "set"):
            raise RuntimeError("orca: not running")
        return {"worktrees": [ws.tree()]}
    monkeypatch.setattr(greenlight, "orca", broken)
    for on in (True, False):
        with pytest.raises(RuntimeError):
            dash.park("ws", on)
        assert parking.records() == before
    r = dwim.apply({"actions": [{"verb": "unpark", "ws": "ws", "expected_goal": ws.goal}], "text": "unpark ws"})
    assert r["errors"] and parking.records() == before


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
    assert parking.run([row], cards, [row], time.time_ns()) == ["ws"] and ws.goal == "Ship it"


def test_left_alone_merged_other_hosts_and_answered_questions(ws, monkeypatch):
    ws.asks()
    row = ws.scan()
    assert parking.run([{**row, "hostId": "other"}], {}, [row], time.time_ns()) == []
    assert parking.run([{**row, "mr": {**row["mr"], "state": "merged"}}], {}, [row], time.time_ns()) == []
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


@pytest.mark.parametrize("host,theirs,unparks", [("aaa", True, False), ("aaa", False, True), ("zzz", True, True)])
@pytest.mark.parametrize("need", ["waiting", "question", "back", "both"])
def test_of_two_parked_copies_that_need_you_one_host_brings_its_own_back(ws, monkeypatch, host, theirs, unparks, need):
    board = {"host": host, "rows": [{"name": "ws", "project": "acme/app", "ref": "#7", "step": "parked", "agent": "waiting", "wakes": theirs}]}
    monkeypatch.setattr(peers, "here", lambda: "mmm")
    monkeypatch.setattr(peers, "boards", lambda refresh=False: {"box": {**board, "rows": peers._rows(board)}})
    if need in ("waiting", "both"):
        ws.asks()
    if need in ("question", "both"):
        monkeypatch.setattr("decisions.load", lambda: [{"id": "d1", "key": "@budget:1", "worktree_id": "w1", "answer": None, "closed": None}])
    if need == "back":
        parking._set("w1", {"back": True})
    assert ws.tick() == (["ws"] if unparks else [])


def test_a_board_says_which_parked_rows_its_host_brings_back(ws, monkeypatch):
    def wakes():
        ws.scan()
        return [bool(r.get("wakes")) for r in dash.board_json()["rows"]]
    assert wakes() == [False]
    ws.asks()
    assert wakes() == [True]
    dash.park("ws", True)  # parked with that question: another host with a new one doesn't wait for this
    assert wakes() == [False]
    ws.asks("And this?")
    assert wakes() == [True]
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)  # no tick here to bring it back
    assert wakes() == [False]


@pytest.mark.parametrize("why", ["paused", "another host's"])
def test_a_board_never_promises_to_bring_back_a_row_its_tick_leaves_alone(ws, monkeypatch, why):
    if why == "paused":  # parked by greenlight: no "(parked)" to take out of its goal
        ws.goal = "Ship it. Pause until #5 merges"
    ws.asks()
    row = ws.scan()
    row["next"]["step"] = "parked"
    if why != "paused":
        row["hostId"] = "ssh:box"
    (greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    assert [(r["step"], bool(r.get("wakes"))) for r in dash.board_json()["rows"]] == [("parked", False)]
    assert parking.run([row], {}, [row], time.time_ns()) == []


def test_a_board_reads_a_reply_that_ends_in_a_question_as_the_floor_does(ws):
    said = "Done. Shall I merge?"
    ws.agent = {"state": "done", "agentType": "claude", "lastAssistantMessage": said, "said": said}

    def scan():
        row = ws.scan()
        row["agent"].update(state="waiting", asking={"kind": "reply", "text": said, "said_h": ade_common.said_hash(said)})
        row["next"].update(owner="me", action=f"agent is waiting on you: {said}")
        (greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
        return row, [bool(r.get("wakes")) for r in dash.board_json()["rows"]]
    assert scan()[1] == [True] and ws.on_floor()
    dash.park("ws", True)  # parked with it: the tick leaves it, so the board mustn't say otherwise
    row, wakes = scan()
    assert parking.run([row], {}, [row], time.time_ns()) == [] and wakes == [False] and not ws.on_floor()


@pytest.mark.parametrize("theirs", ["aaa", "zzz"])
def test_one_brought_back_keeps_the_other_hosts_copy_parked_before_its_next_scan(ws, monkeypatch, theirs):
    ws.asks()
    assert ws.tick() == ["ws"]
    board = {**dash.board_json(), "host": theirs}  # last.json still says parked
    ws.goal = "Ship it (parked)"  # from here on, the other host: its copy needs you too
    monkeypatch.setattr(peers, "here", lambda: "mmm")
    monkeypatch.setattr(peers, "boards", lambda refresh=False: {theirs: {"host": theirs, "rows": peers._rows(board)}})
    assert ws.tick() == [] and ws.goal == "Ship it (parked)"
    assert [(r["step"], r["owner"]) for r in board["rows"]] == [("freeform", "greenlight")]


@pytest.mark.parametrize("ticks", [True, False])
@pytest.mark.parametrize("theirs,live", [("aaa", True), ("zzz", True), ("zzz", False)])
def test_an_answer_leaves_the_choice_between_hosts_to_the_tick(ws, monkeypatch, theirs, live, ticks):
    """The saved board of the other host says parked, also after it brought its own copy back."""
    def board(step):
        return {"other": {"host": theirs, "rows": [{"name": "ws", "project": "acme/app", "ref": "#7", "step": step}]}}
    monkeypatch.setattr(dash, "answer", lambda name, text, chat=False, pick=False: {"ok": True})
    monkeypatch.setattr("sys.stdin", io.StringIO("the first"))
    monkeypatch.setattr(peers, "peers", lambda: ["other"])
    monkeypatch.setattr(peers, "here", lambda: "mmm")
    monkeypatch.setattr(peers, "read_cache", lambda: {"peers": board("parked")})
    monkeypatch.setattr(peers, "boards", lambda refresh=False: board("verified" if live and refresh else "parked"))
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: ticks)
    ws.asks()
    ws.scan()
    dash.main(["answer", "ws"])
    assert ws.goal == "Ship it (parked)" and ws.queued == ([("/w/ws", "recheck")] if ticks else [])
    ws.agent = {}
    ws.scan()
    assert ws.on_floor(), "answered, and back in the rail"
    assert ws.tick() == ([] if live else ["ws"]) and parking.says_parked(ws.goal) == live


@pytest.mark.parametrize("theirs,asks,unparks", [("aaa", True, False), ("zzz", True, True), ("aaa", False, True)])
def test_two_parked_copies_of_a_workspace_with_no_forge_dont_wait_for_each_other(ws, monkeypatch, theirs, asks, unparks):
    """A scan gives it the step freeform, parked or not (workbench.local_step)."""
    scan = ws.scan

    def local():
        row = {**scan(), "forge": None, "mr": None, "project": "app", "local": {"state": "waiting" if ws.agent else "idle"}}
        row["next"]["step"] = "freeform"
        (greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
        return row
    monkeypatch.setattr(ws, "scan", local)
    if asks:
        ws.asks()
    ws.scan()
    board = {**dash.board_json(), "host": theirs}
    assert [r["step"] for r in board["rows"]] == ["freeform"]
    monkeypatch.setattr(peers, "here", lambda: "mmm")
    monkeypatch.setattr(peers, "boards", lambda refresh=False: {theirs: {"host": theirs, "rows": peers._rows(board)}})
    ws.asks()
    assert ws.tick() == (["ws"] if unparks else [])
    ws.goal = "Ship it"  # brought back there: this one stays parked
    ws.scan()
    board = {**dash.board_json(), "host": theirs}
    ws.goal = "Ship it (parked)"
    assert ws.tick() == []


@pytest.mark.parametrize("listing", ["fails", "misses it"])
@pytest.mark.parametrize("how", ["the rail", "a goal you type"])
def test_a_park_holds_when_the_workspaces_cant_be_listed_again(ws, monkeypatch, listing, how):
    ws.goal = "Ship it"
    ws.asks()
    ws.scan()
    live, listed = dash.live_agents, []

    def once():
        listed.append(1)
        if how == "the rail" and len(listed) == 1:
            return live()
        if listing == "fails":
            raise RuntimeError("tmux: timed out")
        return {}
    with monkeypatch.context() as m:
        m.setattr(dash, "live_agents", once)
        if how == "the rail":
            assert dash.park("ws", True)["ok"]
        else:
            m.setattr(dash, "tree", lambda path: (greenlight.orca, ws.tree()))
            dash.tree_goal("/w/ws", "Ship it (parked)")
    assert not ws.on_floor() and ws.tick() == [] and ws.goal == "Ship it (parked)"


def test_a_board_leaves_greenlights_own_park_and_a_merged_one_as_scanned(ws):
    row = ws.scan()
    ws.goal = "Ship it. Pause until #5 merges"
    for nxt in ({"step": "parked", "owner": "parked", "action": "parked until #5 merges", "auto": True}, {"step": "merge", "owner": "me", "action": "Merge it"}):
        (greenlight.STATE / "last.json").write_text(json.dumps({"ts": 1, "rows": [{**row, "next": nxt}]}))
        assert dash._board_rows()[0][0]["next"] == nxt


def test_a_board_lists_the_live_workspaces_once(ws, monkeypatch):
    listed, live = [], dash.live_agents

    def once():
        listed.append(1)
        if len(listed) > 1:
            raise RuntimeError("tmux: timed out")
        return live()
    ws.asks()
    ws.scan()
    monkeypatch.setattr(dash, "live_agents", once)
    assert [bool(r.get("wakes")) for r in dash.board_json()["rows"]] == [True] and len(listed) == 1
    listed.append(1)  # and when that one listing fails, it says what the scan saw, as the tick does
    assert [bool(r.get("wakes")) for r in dash.board_json()["rows"]] == [True]


def test_a_failed_change_never_undoes_a_park_made_meanwhile(ws):
    ws.asks()
    ws.scan()
    for at, after in enumerate(("Ship it (parked)", "Ship it"), 5):
        with contextlib.suppress(RuntimeError), parking.changing("w1", ws.goal, after, again=True):
            parking._set("w1", {"held": ["theirs"], "at": at})
            if says := parking.says_parked(after):
                raise RuntimeError(says)
        assert parking.records() == {"w1": {"held": ["theirs"], "at": at}}, after


@pytest.mark.parametrize("how", ["agent", "question"])
def test_answering_the_question_you_parked_it_with_doesnt_unpark(ws, monkeypatch, how):
    monkeypatch.setattr(dash, "answer", lambda name, text, chat=False, pick=False: {"ok": True})
    monkeypatch.setattr("sys.stdin", io.StringIO("the first"))
    ws.asks()
    ws.scan()
    dash.park("ws", True)
    rec = {"id": "d1", "key": "w1", "worktree_id": "w1", "question": "Which one?", "options": ["a"], "answer": None, "closed": None, "via": "ping"}
    monkeypatch.setattr(greenlight.decisions, "load", lambda: [rec])  # greenlight asks about it too
    if how == "agent":
        dash.main(["answer", "ws"])
        rec["closed"] = "resolved: answered in its terminal"  # as the scan does
    else:
        greenlight.decisions.settle(rec, "a", "ping")
    ws.agent = {}
    assert ws.tick() == [] and ws.goal == "Ship it (parked)" and not ws.on_floor()


@pytest.mark.parametrize("how", ["agent", "question"])
def test_an_answer_before_the_park_is_scanned_still_unparks(ws, monkeypatch, how):
    ws.goal = "Ship it"
    ws.scan()
    dash.park("ws", True)
    if how == "agent":
        monkeypatch.setattr(dash, "answer", lambda name, text, chat=False, pick=False: {"ok": True})
        monkeypatch.setattr("sys.stdin", io.StringIO("the first"))
        ws.asks()
        assert ws.on_floor()
        dash.main(["answer", "ws"])
        ws.agent = {}
    else:
        rec = {"id": "d1", "key": "@budget:1", "worktree_id": "w1", "question": "Go on?", "options": ["yes"], "answer": None, "closed": None, "via": "ping"}
        monkeypatch.setattr(greenlight.decisions, "load", lambda: [rec])
        assert ws.on_floor()
        greenlight.decisions.settle(rec, "yes", "ping")
    assert ws.on_floor(), "answered, and back in the rail"
    if how == "question":  # a tick that read its rows before the park and the answer
        old = {**ws.scan(), "comment": "Ship it", "next": {"step": "ci_green", "owner": "ci", "action": ""}}
        assert parking.run([old], {}, [old], 1) == [] and ws.on_floor()
    ws.tick()
    assert ws.goal == "Ship it"


@pytest.mark.parametrize("how", ["answer sheet", "Chief asks whether to leave it parked"])
def test_an_answer_recorded_with_its_question_doesnt_unpark(ws, how):
    """Both record the question only once you've answered: it wasn't what brought the workspace back."""
    decisions = greenlight.decisions
    ws.asks()
    ws.scan()
    dash.park("ws", True)
    ws.scan()
    if how == "answer sheet":
        decisions.workspace_answers("ws", [("Which one?", ["a", "b"], "a")])
    else:
        f = greenlight.STATE / "last.json"
        f.write_text(f.read_text().replace('"name": "ws"', '"name": "the-ws"'))  # a question names no workspace shorter than 4 letters
        ask = {"question": "Leave the-ws parked?", "header": "ws", "options": [{"label": "Yes"}, {"label": "No"}]}
        decisions.hook({"tool_name": "AskUserQuestion", "tool_input": {"questions": [ask]}, "tool_response": {"answers": {ask["question"]: "Yes"}}})
    rec, = decisions.load()
    assert rec["answer"] and parking._names(rec) == {"w1"}
    ws.agent = {}
    assert ws.tick() == [] and ws.goal == "Ship it (parked)" and not ws.on_floor()


@pytest.mark.parametrize("own", [False, True])
@pytest.mark.parametrize("listing", ["fails", "misses it"])
def test_an_answer_counts_when_the_live_listing_fails(ws, monkeypatch, own, listing):
    """Through the real journal: asked, then answered while tmux or git doesn't answer."""
    decisions = greenlight.decisions
    ws.scan()
    dash.park("ws", True)
    ws.scan()
    with decisions.book() as recs:
        recs.append({**decisions.record("Go on with ws?", "ping", key="w1" if own else "@budget:1", ws=["ws"], infer_ws=False), "options": ["yes"]})
    assert ws.on_floor()

    def broken():
        if listing == "fails":
            raise RuntimeError("tmux: timed out")
        return {}
    with monkeypatch.context() as m:
        m.setattr(dash, "live_agents", broken)
        with decisions.book() as recs:
            decisions.settle(recs[0], "yes", "ping")
    assert ws.on_floor(), "answered, and back in the rail"
    assert ws.tick() == ["ws"] and ws.goal == "Ship it"


@pytest.mark.parametrize("how", ["another question", "another prompt"])
def test_answering_greenlights_next_question_unparks_it(ws, monkeypatch, how):
    """Its key is the workspace in both, but it's not what you parked it with."""
    def question(i):
        return {"id": i, "key": "w1", "worktree_id": "w1", "question": "Go on?", "options": ["yes"], "answer": None, "closed": None, "via": "ping"}
    asked = [question("d1")]
    monkeypatch.setattr(greenlight.decisions, "load", lambda: asked)
    if how == "another prompt":
        ws.asks()
    ws.scan()
    dash.park("ws", True)
    assert not ws.on_floor()
    asked[:] = [question("d2")]
    if how == "another prompt":
        ws.asks("And this?")
        ws.scan()
    assert ws.on_floor()
    greenlight.decisions.settle(asked[0], "yes", "ping")
    ws.agent = {}
    assert ws.on_floor(), "answered, and back in the rail"
    assert ws.tick() == ["ws"] and ws.goal == "Ship it"


def test_an_answer_whose_unpark_fails_is_still_owed_it(ws, monkeypatch):
    monkeypatch.setattr(dash, "answer", lambda name, text, chat=False, pick=False: {"ok": True})
    monkeypatch.setattr("sys.stdin", io.StringIO("the first"))
    ws.asks()
    ws.scan()
    park = dash.park
    monkeypatch.setattr(dash, "park", lambda *a, **k: {"error": "orca: not running"})
    dash.main(["answer", "ws"])
    assert ws.goal == "Ship it (parked)"
    ws.agent = {}  # the agent moved on
    assert ws.on_floor(), "back in the rail once answered"
    monkeypatch.setattr(dash, "park", park)
    assert ws.tick() == ["ws"] and ws.goal == "Ship it" and parking.records() == {}


def test_parking_it_again_while_the_answer_is_sent_holds(ws, monkeypatch):
    monkeypatch.setattr(dash, "answer", lambda name, text, chat=False, pick=False: dash.park("ws", True))
    monkeypatch.setattr("sys.stdin", io.StringIO("the first"))
    ws.asks()
    ws.scan()
    dash.main(["answer", "ws"])
    assert ws.goal == "Ship it (parked)" and not ws.on_floor() and ws.tick() == []


def test_answering_greenlights_question_before_the_tick_keeps_it_back(ws, monkeypatch):
    decisions = greenlight.decisions
    rec = {"id": "d1", "key": "@budget:1", "worktree_id": "w1", "question": "Go on?", "options": ["yes", "no"], "answer": None, "closed": None, "via": "ping"}
    monkeypatch.setattr(decisions, "load", lambda: [rec])
    monkeypatch.setattr(decisions, "rows", lambda: json.loads((greenlight.STATE / "last.json").read_text())["rows"])
    ws.scan()
    assert ws.on_floor()
    decisions.settle(rec, "yes", "ping")
    assert ws.on_floor() and ws.tick() == ["ws"] and ws.goal == "Ship it"
    rec.update(answer=None)
    dash.park("ws", True)  # parked with that question open: answering it doesn't bring it back
    decisions.settle(rec, "yes", "ping")
    assert not ws.on_floor() and ws.tick() == []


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
    assert parking.records() == {} and ws.on_floor()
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
    new = {"held": [], "at": time.time_ns() + 60 * 10**9}  # parked after the scan's rows were read
    for wid, v in (("gone", {"held": ["n1"], "at": 1}), ("new", new)):
        parking._set(wid, v)
    ws.tick()
    assert parking.records() == {"new": new}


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
