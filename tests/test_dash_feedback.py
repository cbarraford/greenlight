"""The Diff's review notes (dash.py feedback) and the page's Hold toggle (dash.py tree_hold): python3 tests/test_dash_feedback.py."""
import json
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo", GREENLIGHT_TMUX_SOCKET=f"gl-test-{os.getpid()}", GREENLIGHT_USAGE="off")
import dash  # noqa: E402

NOTES = "Notes on the diff (this branch vs main):\n- a.py:2: why?\n- b.py:4-6: \x1b[31msplit this\n\n"
W = {"worktreeId": "w1", "displayName": "fix-a", "path": "/w/fix-a"}


class Fake:
    """live_agents, orca and run, recorded: which way the notes went."""

    def __init__(self, agent=None, terms=(), draft=""):
        self.agent, self.terms, self.draft, self.calls, self.runs = agent, list(terms), draft, [], []

    def install(self):
        dash.live_agents = lambda: {"w1": (W, self.agent or {}), "w2": ({**W, "worktreeId": "w2", "path": "/w/other", "displayName": "o"}, {})}
        dash.greenlight.orca = self.orca
        dash.run = lambda name, prompt, worktree_id=None, kind="", source="center": (self.runs.append((name, prompt, worktree_id, kind, source)) or {"ok": True, "agent": "claude"})
        return self

    def orca(self, *a):
        self.calls.append(a)
        if a[:2] == ("terminal", "list"):
            return {"terminals": self.terms}
        if a[:2] == ("terminal", "read"):
            return {"terminal": {"draft": self.draft, "tail": []}}
        return {}


_real = (dash.live_agents, dash.greenlight.orca, dash.run)
try:
    # an agent at its prompt: the notes go into its pane as one line, Enter sends them; no new agent
    f = Fake({"state": "done", "paneKey": "t1:l1"}, [{"worktreeId": "w1", "tabId": "t1", "leafId": "l1", "handle": "h1"},
                                                     {"worktreeId": "w2", "tabId": "t1", "leafId": "l1", "handle": "nope"}]).install()
    r = dash.feedback("/w/fix-a", NOTES)
    assert r == {"ok": True, "via": "pane", "queued": False, "notes": 2}, r
    sent = [c for c in f.calls if c[:2] == ("terminal", "send")]
    assert sent == [("terminal", "send", "--terminal", "h1", "--text",
                     "Notes on the diff (this branch vs main): - a.py:2: why? - b.py:4-6: split this", "--enter")], sent
    assert not f.runs
    assert "2 review notes from the Diff" in dash.greenlight.history_file("fix-a").read_text()  # the journal says how many, not what

    # on the verified step, the agent the notes went to edits: a build on the card, so the next fresh verifier is another agent
    _row = {"name": "fix-a", "card": "fix-a", "next": {"step": "verified"}, "mr": {"sha": "abc"}}
    _scanned = dash._scanned_row_for
    try:
        for step, built in (("verified", True), ("threads", False)):
            dash._scanned_row_for = lambda **kw: {**_row, "card": f"fix-a-{step}", "next": {"step": step}}  # noqa: B023
            f = Fake({"state": "done", "paneKey": "t1:l1", "agentType": "codex"},
                     [{"worktreeId": "w1", "tabId": "t1", "leafId": "l1", "handle": "h1"}]).install()
            assert dash.feedback("/w/fix-a", NOTES)["via"] == "pane"
            line = next((e for e in dash.ws_state.load(f"fix-a-{step}").get("activity") or [] if e.get("role") == "build"), None)
            assert bool(line) == built and (not line or (line["agent"], line["step"]) == ("codex", "verified")), (step, line)
            import orchestrate
            assert not built or orchestrate.last_builder({"next": {"step": "verified"}}, dash.ws_state.load(f"fix-a-{step}"), ["claude", "codex"]) == "codex"
    finally:
        dash._scanned_row_for = _scanned

    # a working agent: queued behind its turn, by its newest agent terminal when it names no pane
    f = Fake({"state": "working"}, [{"worktreeId": "w1", "agentIdentity": "claude", "handle": "old", "lastOutputAt": 1},
                                    {"worktreeId": "w1", "agentIdentity": "claude", "handle": "new", "lastOutputAt": 9},
                                    {"worktreeId": "w1", "handle": "shell", "lastOutputAt": 99}]).install()
    r = dash.feedback("/w/fix-a", NOTES)
    assert r["via"] == "pane" and r["queued"] is True, r
    assert [c[3] for c in f.calls if c[:2] == ("terminal", "send")] == ["new"]

    # no agent live (idle workspace): a new agent is launched with the notes, newlines kept, as a review run
    f = Fake({}).install()
    r = dash.feedback("/w/fix-a", NOTES)
    assert r == {"ok": True, "agent": "claude", "via": "launch", "notes": 2}, r
    assert f.runs == [("fix-a", "Notes on the diff (this branch vs main):\n- a.py:2: why?\n- b.py:4-6: split this", "w1", "review", "notes")], f.runs  # source notes: its agent edits (a build)
    assert not [c for c in f.calls if c[:2] == ("terminal", "send")]

    # a "done" agent whose terminal is gone, or an agent outside Greenlight: launch, never type into a pane we don't own
    f = Fake({"state": "done", "paneKey": "t9:l9"}, [{"worktreeId": "w1", "tabId": "t1", "leafId": "l1", "handle": "h1"}]).install()
    assert dash.feedback("/w/fix-a", NOTES)["via"] == "launch" and f.runs
    f = Fake({"state": "done", "external": True}, [{"worktreeId": "w1", "agentIdentity": "claude", "handle": "h1"}]).install()
    assert dash.feedback("/w/fix-a", NOTES)["via"] == "launch" and not [c for c in f.calls if c[:2] == ("terminal", "list")]

    # refusals: a question on screen, unsent text in its box, no notes, an unknown path; a failed launch says why
    f = Fake({"state": "waiting"}).install()
    assert "waiting on an answer" in dash.feedback("/w/fix-a", NOTES)["error"] and not f.runs
    f = Fake({"state": "done", "paneKey": "t1:l1"}, [{"worktreeId": "w1", "tabId": "t1", "leafId": "l1", "handle": "h1"}], draft="half typed").install()
    assert "unsent text" in dash.feedback("/w/fix-a", NOTES)["error"] and not [c for c in f.calls if c[:2] == ("terminal", "send")]
    Fake({}).install()
    assert dash.feedback("/w/fix-a", " \n\x1b[0m\n")["error"] == "no notes to send"
    assert dash.feedback("/w/none", NOTES)["error"] == "no workspace at /w/none"
    dash.run = lambda *a, **k: {"error": "its agent is still working; wait for it to finish"}
    assert dash.feedback("/w/fix-a", NOTES) == {"error": "its agent is still working; wait for it to finish"}
    # a long note is cut to FEEDBACK_MAX
    f = Fake({}).install()
    dash.feedback("/w/fix-a", "- a.py:1: " + "x" * 20000)
    assert len(f.runs[0][1]) == dash.FEEDBACK_MAX
finally:
    dash.live_agents, dash.greenlight.orca, dash.run = _real

# Hold: "(hold)" joins the goal once; off takes every hold out (and the empty brackets it leaves)
_tree, _goal, _set = dash.tree, dash.tree_goal, []
try:
    _cur = {"comment": ""}
    dash.tree = lambda path: (None, _cur)
    dash.tree_goal = lambda path, goal: (_set.append(goal), _cur.update(comment=goal)) and {"ok": True}
    assert dash.tree_hold("/w/fix-a", True) == {"ok": True, "goal": "(hold)", "hold": True}
    _cur["comment"] = "Ship the login fix"
    assert dash.tree_hold("/w/fix-a", True)["goal"] == "Ship the login fix (hold)"
    assert dash.tree_hold("/w/fix-a", True)["goal"] == "Ship the login fix (hold)"  # already held: unchanged
    assert dash.tree_hold("/w/fix-a", False) == {"ok": True, "goal": "Ship the login fix", "hold": False}
    _cur["comment"] = "Ship it, hold until Friday (parked)"
    assert dash.tree_hold("/w/fix-a", False)["goal"] == "Ship it, until Friday (parked)"  # park stays: a separate toggle
    _cur["comment"] = "security-hold rollout"  # a name, not an instruction: Hold adds one
    assert dash.tree_hold("/w/fix-a", True)["goal"] == "security-hold rollout (hold)"
    _cur["comment"] = "g" * 500  # at the 500-char cap: "(hold)" still fits and isn't cut off
    res = dash.tree_hold("/w/fix-a", True)
    assert res["hold"] is True and res["goal"].endswith("(hold)") and len(res["goal"]) <= 500, res
finally:
    dash.tree, dash.tree_goal = _tree, _goal

import subprocess as _sp  # noqa: E402

# a repo with no commit yet: its files show as added, not git's "ambiguous argument 'HEAD'"
with tempfile.TemporaryDirectory() as d:
    _sp.run(["git", "init", "-q", d], check=True)
    for name in ("staged.txt", "loose.txt"):
        with open(os.path.join(d, name), "w") as fh:
            fh.write("hi\n")
    _sp.run(["git", "-C", d, "add", "staged.txt"], check=True)
    out = dash.tree_diff(d, "head")
    assert (out.get("files"), out.get("status"), out.get("head")) == ([["staged.txt", "1", "0"], ["loose.txt", "1", "0"]], ["A", "U"], ""), out
    assert "+hi" in out["patch"] and not dash.review_feedback(d, NOTES, out["comparison"]).get("stale"), out

# the Diff carries HEAD: the page keeps viewed files per workspace and commit
with tempfile.TemporaryDirectory() as d:
    g = lambda *a: _sp.run(["git", "-C", d, *a], capture_output=True, check=True, text=True)  # noqa: E731
    g("init", "-q"); g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x")
    with open(os.path.join(d, "f.txt"), "w") as fh:
        fh.write("hi\n")
    out = dash.tree_diff(d, "head")
    assert out["head"] == g("rev-parse", "HEAD").stdout.strip() and len(out["head"]) == 40, out

    # A real worktree edit of the same size must fail closed before agent discovery.
    with open(os.path.join(d, "f.txt"), "w") as fh:
        fh.write("ho\n")
    assert dash.review_feedback(d, NOTES, out["comparison"])["stale"]
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    g("add", "f.txt")
    g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "add")
    branch = dash.tree_diff(d, "branch")
    assert branch["comparison"] != dash.tree_diff(d, "head")["comparison"]
    g("update-ref", "refs/remotes/origin/main", "HEAD")
    assert dash.review_feedback(d, NOTES, branch["comparison"])["stale"]
    # a stacked MR is compared with the branch it targets, not with main plus everything its parent changed
    with open(os.path.join(d, "parent.txt"), "w") as fh:
        fh.write("parent\n")
    g("add", "parent.txt")
    g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "parent")
    g("update-ref", "refs/remotes/origin/feat/parent", "HEAD")
    with open(os.path.join(d, "child.txt"), "w") as fh:
        fh.write("child\n")
    g("add", "child.txt")
    g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-qm", "child")
    names = lambda o: (o["base"], [f for f, _, _ in o["files"]])  # noqa: E731
    assert names(dash.tree_diff(d, "branch")) == ("main", ["child.txt", "parent.txt"])
    last = dash.greenlight.STATE / "last.json"
    row = {"id": "w1", "name": "child", "path": d, "project": "acme/app", "mr": {"iid": 2, "target_branch": "feat/parent"}}
    last.write_text(json.dumps({"rows": [row]}))
    assert names(dash.tree_diff(d, "branch")) == ("feat/parent", ["child.txt"])
    row["mr"]["target_branch"] = "gone"  # merged and deleted, or never fetched
    last.write_text(json.dumps({"rows": [row]}))
    assert names(dash.tree_diff(d, "branch")) == ("main", ["child.txt", "parent.txt"])
    last.unlink()
    head = dash.tree_diff(d, "head")
    g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "--allow-empty", "-qm", "move")
    assert dash.review_feedback(d, NOTES, head["comparison"])["stale"]
    assert dash.review_feedback(d, "", dash.tree_diff(d, "head")["comparison"]) == {"error": "no notes to send"}
print("ok")
