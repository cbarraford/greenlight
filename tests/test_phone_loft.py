"""The phone's Loft (phone_loft.py): one host's goals, what shipped and what Chief decided."""
from __future__ import annotations

import datetime
import json
import re
import shutil
import subprocess
import threading
from pathlib import Path

import pytest

import dash
import greenlight
import phone_loft
import usage

NOW = 1_800_000_000
PAGE = (Path(__file__).resolve().parent.parent / "app/dashboard.html").read_text()


def puck(name, state="working", mr=None, **more):
    return {"name": name, "project": "acme/shop", "repo": "shop", "goal": f"Do {name}", "state": state, "step": "verified", "steps": ["a", "b", "c"],
            "step_index": 1, "agent": {"state": "none"}, "mr": {"ref": f"#{len(name)}", "iid": len(name), "state": "opened", **mr} if mr is not None else None,
            "activity": [], **more}


def loft(*pucks, questions=()):
    return phone_loft.loft({"pucks": list(pucks), "scanned": NOW - 60}, list(questions), NOW)


def test_the_most_urgent_goal_comes_first_and_says_why():
    goals = loft(puck("quiet", "quiet"), puck("track", full_send=True), puck("stopped", "crashed"), puck("move", "raised", action="merge it yourself"),
                 puck("asked"), questions=[{"id": "q1", "workspace": "asked", "repo": "acme/shop"}])["goals"]
    assert [(g["title"], g["kind"], g["say"]) for g in goals] == [
        ("Do asked", "needs", "Waiting on your answer"), ("Do stopped", "off", "Its agent stopped unexpectedly"),
        ("Do move", "move", "Merge it yourself"), ("Do track", "track", "Being tested"), ("Do quiet", "quiet", "Nobody is on it")]
    assert goals[0]["asks"] == ["q1"] and goals[1]["asks"] == []
    assert goals[3]["progress"] == {"done": 1, "of": 3, "unit": "steps"} and goals[3]["driven"] == 1


def test_a_question_belongs_only_to_its_own_repo_and_every_workspace_it_names():
    goals = loft(puck("a"), puck("bb"), questions=[
        {"id": "other", "workspace": "a", "repo": "acme/else"},
        {"id": "both", "workspace": None, "workspaces": [{"workspace": "a", "repo": "acme/shop"}, {"workspace": "bb", "repo": "acme/shop"}]}])["goals"]
    assert [g["asks"] for g in goals] == [["both"], ["both"]]


def stacked(*branches):
    """Each one's PR, on the branch before it: the first one's goes to main."""
    return [{"mr": {"source_branch": b, "target_branch": t}} for b, t in zip(branches, ("main", *branches), strict=False)]


def test_stacked_requests_are_one_goal():
    goals = loft(puck("a", mr={"source_branch": "one", "target_branch": "main"}), puck("bb", mr={"source_branch": "two", "target_branch": "one"}),
                 puck("ccc", mr={"source_branch": "x", "target_branch": "main"}), puck("dddd", "done", mr={"source_branch": "y", "target_branch": "x"}),
                 puck("eeeee", mr={"source_branch": "solo", "target_branch": "main"}))["goals"]
    assert sorted((g["title"], g["progress"]["done"], g["progress"]["of"]) for g in goals) == [("Do a", 0, 2), ("Do ccc", 1, 2), ("Do eeeee", 1, 3)]


def test_one_request_in_two_workspaces_is_one_part():
    same = {"ref": "#7", "target_branch": "main"}
    [g] = loft(puck("copy", "crashed", mr=same), puck("chiefs", mr=same, full_send=True))["goals"]
    assert (g["progress"], g["live"], g["driven"]) == ({"done": 1, "of": 3, "unit": "steps"}, 1, 1)
    assert (g["kind"], g["say"]) == ("track", "Being tested")  # the copy Chief drives stands for it
    assert [(p["title"], p["kind"]) for p in g["parts"]] == [("Do chiefs", "track")]

    asked = [{"id": "q1", "workspace": "copy", "repo": "acme/shop"}]
    [g] = loft(puck("copy", mr=same), puck("chiefs", mr=same, full_send=True), questions=asked)["goals"]
    assert (g["kind"], g["asks"], len(g["parts"])) == ("needs", ["q1"], 1)  # a question about either copy still shows
    [g] = loft(puck("copy", "crashed", mr=same), puck("chiefs", "crashed", mr=same, full_send=True))["goals"]
    assert g["kind"] == "off"
    [g] = loft(puck("copy", mr=same), puck("other", "crashed", mr=same))["goals"]  # Chief drives neither: the most urgent one counts
    assert (g["kind"], g["progress"]["unit"], g["driven"]) == ("off", "steps", 0)


def test_a_goal_lists_its_parts_the_most_urgent_first():
    one, two, three = stacked("one", "two", "three")
    [g] = loft(puck("a", "done", **one), puck("bb", full_send=True, **two), puck("ccc", "crashed", **three))["goals"]
    assert g["title"] == "Do a" and g["project"] == "acme/shop" and g["progress"] == {"done": 1, "of": 3, "unit": "parts"} and g["live"] == 2 and g["parts"] == [
        {"id": "acme/shop #3", "title": "Do ccc", "project": "acme/shop", "kind": "off", "say": "Its agent stopped unexpectedly", "workspace": phone_loft.ws_id({"name": "ccc"}), "driven": False},
        {"id": "acme/shop #2", "title": "Do bb", "project": "acme/shop", "kind": "track", "say": "Being tested", "workspace": phone_loft.ws_id({"name": "bb"}), "driven": True},
        {"id": "acme/shop #1", "title": "Do a", "project": "acme/shop", "kind": "done", "say": "Done", "workspace": phone_loft.ws_id({"name": "a"}), "driven": False}]


def test_a_part_opens_the_workspace_its_state_came_from():
    same = {"ref": "#7", "target_branch": "main"}
    ps = [puck("copy", mr=same), puck("chiefs", mr=same, full_send=True)]
    copy, chiefs = map(phone_loft.ws_id, ps)

    def opens(*ps, **more):
        return [p["workspace"] for p in loft(*ps, **more)["goals"][0]["parts"]]
    assert opens(*ps) == [chiefs]
    assert opens(*ps, questions=[{"id": "q1", "workspace": "copy", "repo": "acme/shop"}]) == [copy]
    assert opens(*ps, questions=[{"id": "q1", "workspaces": [{"workspace": w, "repo": "acme/shop"} for w in ("copy", "chiefs")]}]) == [chiefs]


def test_a_goal_opens_its_workspaces_the_most_urgent_first_and_the_finished_last():
    names = (("quiet", "quiet"), ("over", "done"), ("stopped", "crashed"), ("needs you", "needs"))
    ps = [puck(name, state, **on) for (name, state), on in zip(names, stacked("one", "two", "three", "four"), strict=True)]
    assert [p["workspace"] for p in loft(*ps)["goals"][0]["parts"]] == [phone_loft.ws_id(ps[i]) for i in (3, 2, 0, 1)]


def test_what_isnt_a_goal_of_yours_stays_out():
    out = loft(puck("parked", hidden=True), puck("review", mr={"role": "review"}), puck("closed", mr={"state": "closed"}), puck("none", goal=""),
               puck("kept", hidden=True, full_send=True))
    assert [(g["title"], g["kind"], g["say"]) for g in out["goals"]] == [
        ("Do kept", "needs", "Parked. Nothing happens until you unpark it")]


def test_parked_and_waiting_wording_matches_mac():
    same = {"ref": "#19", "iid": 19, "target_branch": "main"}
    hand_parked = puck("pk", "quiet", hidden=True, full_send=True, mr=same)
    auto_wait = puck("aw", "queued", hidden=True, auto_parked=True, full_send=True, owner="dependency", action="parked until #12 merges", mr=same)
    [g] = loft(hand_parked, auto_wait)["goals"]
    assert (g["kind"], g["say"]) == ("track", "Waiting on #12 to merge")

    # A real open question on another copy beats a hand-parked Chief copy, regardless of puck order
    asked_copy = puck("asked", "needs", full_send=False, mr=same)
    qs = [{"id": "q-park", "workspace": "asked", "repo": "acme/shop"}]
    for ps in ((hand_parked, asked_copy), (asked_copy, hand_parked)):
        [g2] = loft(*ps, questions=qs)["goals"]
        assert (g2["kind"], g2["say"], g2["parts"][0]["workspace"]) == ("needs", "Waiting on your answer", phone_loft.ws_id(asked_copy))

    # A non-parked undriven "raised" copy surfaces as "move" beside a driven working copy; a hidden auto-parked one does not
    driven = puck("driven", "working", full_send=True, mr=same)
    raised = puck("raised", "raised", full_send=False, action="Merge it", mr=same)
    [g3] = loft(driven, raised)["goals"]
    assert (g3["kind"], g3["say"], g3["parts"][0]["workspace"]) == ("move", "Merge it", phone_loft.ws_id(raised))
    hidden_raised = puck("h_raised", "raised", full_send=True, hidden=True, auto_parked=True, action="Merge it", mr=same)
    [g4] = loft(driven, hidden_raised)["goals"]
    assert (g4["kind"], g4["parts"][0]["workspace"]) == ("track", phone_loft.ws_id(driven))

    sib = puck("sib", full_send=True, full_send_status="Waiting on sibling · stacked on base (#12), which an agent is still changing")
    dec = puck("dec", "queued", full_send=True, deciding=True)
    again = puck("again", "raised", full_send=True, action="same situation as last run")
    by_title = {g["title"]: (g["kind"], g["say"]) for g in loft(sib, dec, again)["goals"]}
    assert by_title == {
        "Do sib": ("track", "Waiting on #12, which an agent is still changing"),
        "Do dec": ("track", "Chief is deciding"),
        "Do again": ("move", "An agent already tried this once. Try again?"),
    }


def test_shipped_and_decided_hold_only_whats_recent():
    said = [{"kind": "decided", "ts": NOW - 60, "summary": "Chief chose: Use the database", "detail": "Two agents need it."},
            {"kind": "decided", "ts": NOW - 90000, "summary": "Chief chose: too old"}, {"kind": "decided", "ts": NOW - 5, "summary": "You chose: Retry it"},
            {"kind": "decided", "ts": NOW - 5, "summary": "Deadline default: Leave it"}, {"kind": "decided", "ts": NOW - 5, "summary": "Chief chose: failed", "ok": False}]
    out = loft(puck("merged", "done", mr={"state": "merged", "title": "feat(cart): keep the cart (#7)"}, activity=[{"kind": "merge", "ts": NOW - 3600}]),
               puck("ages", "done", mr={"state": "merged", "merged_at": "2020-01-01T00:00:00Z"}), puck("live", activity=said))
    assert [(s["title"], s["at"]) for s in out["shipped"]] == [("Keep the cart", NOW - 3600)]
    assert [(d["what"], d["why"], d["goal"]) for d in out["decided"]] == [("Chose: Use the database", "Two agents need it.", "Do live")]


def test_a_goal_keeps_its_id_when_another_part_becomes_the_urgent_one():
    """The board's order follows what's urgent, and an open page finds its goal by the id."""
    def ids(*ps):
        return [g["id"] for g in loft(*ps)["goals"]]
    a, b = puck("a", mr={"source_branch": "one", "target_branch": "main"}), puck("bb", mr={"source_branch": "two", "target_branch": "one"})
    c = puck("ccc", mr={"source_branch": "one", "target_branch": "main"})
    assert ids(a, b) == ids(b, a) == ids(b, c, a) == ["acme/shop #1"]
    a, b = puck("a", mr={"source_branch": "three", "target_branch": "two"}), puck("bb", mr={"source_branch": "two", "target_branch": "one"})
    assert ids(a, b) == ids(b, a) == ["acme/shop #2"]  # the one on main is on another host: the lowest here leads, not the lowest number


def test_a_week_of_merges_and_none_that_failed():
    def merged(name, **more):
        return puck(name, "done", mr={"state": "merged", **more.pop("mr", {})}, **more)

    def iso(at):
        return datetime.datetime.fromtimestamp(at, datetime.UTC).isoformat().replace("+00:00", "Z")
    out = loft(merged("a", mr={"merged_at": iso(NOW - 6 * 86400)}), merged("bb", activity=[{"kind": "merge", "ts": NOW - 8 * 86400}]),
               merged("ccc", activity=[{"kind": "merge", "ts": NOW - 60, "ok": False}]), merged("dddd", activity=[{"kind": "merge", "ts": NOW - 60}]),
               merged("eeeee", mr={"merged_at": iso(NOW - 300), "ref": "", "iid": 55}, activity=[{"kind": "merge", "ts": NOW - 10}]),
               merged("ffffff", activity=[{"kind": "merge", "ts": "bad"}, {"kind": "merge", "ts": float("inf")}]))
    assert [(s["id"], s["title"], s["at"]) for s in out["shipped"]] == [
        ("acme/shop #4", "Do dddd", NOW - 60),
        ("acme/shop !55", "Do eeeee", NOW - 300),  # mr.merged_at wins over merge activity, matching Mac mergedTs
        ("acme/shop #1", "Do a", NOW - 6 * 86400),
    ]


def test_reviews_and_automations_are_no_goals_and_a_step_that_runs_itself_needs_nobody():
    goals = loft(puck("a", step="review"), puck("bb", step="automation"), puck("ccc", "ci", step="ci_green"))["goals"]
    assert [(g["title"], g["kind"], g["say"]) for g in goals] == [("Do ccc", "quiet", "Waiting on checks")]


def test_a_decision_carried_out_is_one_decision_and_undoing_it_is_no_reason():
    def decided(*log):
        return [(d["what"], d["why"]) for d in loft(puck("live", activity=[{"kind": "decided", "ts": NOW - at, "summary": s, "detail": d} for at, s, d in log]))["decided"]]
    answered = (90, "Chief answered for you: Retry it", "undo: autonomy.py undo 1a")
    chose = (60, "Chief chose: Retry it", "Runs it again")
    assert decided(chose, answered) == decided(answered, chose) == [("Chose: Retry it", "Runs it again")]
    assert decided(answered) == [("Answered for you: Retry it", "")]  # an option with nothing to carry out is logged once
    assert decided((90, "Chief answered for you: Leave it", "undo: x"), chose) == [("Chose: Retry it", "Runs it again"), ("Answered for you: Leave it", "")]
    assert len(decided((30, "Chief answered for you: Retry it", "undo: x"), chose)) == 2  # asked again since
    assert decided((80000, "Chief answered for you: Retry it", "undo: x"), chose) == [("Chose: Retry it", "Runs it again")]  # a host that slept
    assert decided((900, "Chief answered for you: Retry it", "undo: x"), answered, chose) == [
        ("Chose: Retry it", "Runs it again"), ("Answered for you: Retry it", "")]  # the first went stale: a decision of its own
    assert decided((5, "Merged #7 (ann via chat)", "")) == []
    judged = [{"kind": "decided", "ts": NOW - 60, "summary": "Chief chose: Retry it", "detail": "The checks failed on a new commit", "model": "fable"}]
    judged += [{"kind": "decided", "ts": NOW - 9000, "summary": "Chief answered for you: Retry it", "detail": "undo: x"}]
    assert len(loft(puck("live", activity=judged))["decided"]) == 2, "the same words about something new"


def test_every_decision_of_the_day_is_listed():
    log = [{"kind": "decided", "ts": NOW - i, "summary": f"Chief chose: {i}"} for i in range(40)]
    assert [d["what"] for d in loft(puck("live", activity=log))["decided"]] == [f"Chose: {i}" for i in range(40)]


def test_the_board_is_read_once_for_requests_close_together(monkeypatch):
    reads = []
    monkeypatch.setattr(phone_loft, "_last", (0, {}))
    monkeypatch.setattr(phone_loft, "snapshot", lambda: reads.append(1) or {"pucks": []})
    assert phone_loft.board() is phone_loft.board() and len(reads) == 1
    monkeypatch.setattr(phone_loft, "FRESH_SECS", -1)
    phone_loft.board()
    assert len(reads) == 2


def test_a_host_never_scanned_shows_its_workspaces(monkeypatch, tmp_path):
    """The real snapshot, with no last.json: what's open is there already."""
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    ws = {"worktreeId": str(tmp_path), "displayName": "ws-new", "path": str(tmp_path), "branch": "refs/heads/b", "comment": "Fix it"}
    for live, goals in ({}, []), ({str(tmp_path): (ws, None)}, ["Fix it"]):
        monkeypatch.setattr(dash, "live_agents", lambda live=live, **_: live)
        monkeypatch.setattr(phone_loft, "_last", (0, {}))
        page = phone_loft.loft(phone_loft.board(), [])
        assert [g["title"] for g in page["goals"]] == goals

    def missing():
        raise FileNotFoundError("ws-new")
    monkeypatch.setattr(phone_loft, "_last", (0, {}))
    monkeypatch.setattr(phone_loft, "snapshot", missing)
    with pytest.raises(FileNotFoundError):  # something else is missing: still a fault
        phone_loft.board()


def test_the_board_never_waits_for_an_agents_usage(monkeypatch):
    waits = []
    monkeypatch.setattr(phone_loft, "_last", (0, {}))
    monkeypatch.setattr(phone_loft, "snapshot", lambda: waits.append(not usage._NONBLOCKING.get()) or {"pucks": []})
    phone_loft.board()
    assert waits == [False]


def test_a_slow_read_of_the_board_holds_up_only_the_first(monkeypatch):
    old, go, began = {"pucks": [], "scanned": 1}, threading.Event(), threading.Event()
    monkeypatch.setattr(phone_loft, "_last", (0, old))

    def slow():
        began.set()
        assert go.wait(10)
        return {"pucks": [], "scanned": 2}
    monkeypatch.setattr(phone_loft, "snapshot", slow)
    t = threading.Thread(target=phone_loft.board)
    t.start()
    assert began.wait(10) and phone_loft.board() == old
    go.set()
    t.join()
    assert phone_loft.board()["scanned"] == 2


@pytest.mark.skipif(not shutil.which("node"), reason="needs node")
def test_titles_and_groups_match_the_macs():
    """The page's own functions, run on the same workspaces."""
    pucks = [puck("a", mr={"title": "Draft: feat(x)!: add y (#7)", "source_branch": "one", "target_branch": "main"}),
             puck("bb", mr={"title": "Merge PR #12: fix: the thing (parked: later)", "source_branch": "two", "target_branch": "one"}),
             puck("ccc", mr={"title": "WIP: draft: api, docs: tidy up", "source_branch": "main", "target_branch": "one"}), puck("dddd", goal="note: call Ada\nmore"),
             puck("eeeee", mr={"title": "Note 4: keep this", "source_branch": "solo", "target_branch": "main"}),
             puck("g" * 7, mr={"source_branch": "x", "target_branch": "solo"}),
             *(puck(c * n, mr={"source_branch": s, "target_branch": "release-1"}) for c, n, s in (("h", 8, "main"), ("i", 9, "nine"), ("j", 10, "ten")))]  # main into a release is no stack
    def source(start):
        i = PAGE.index(start)
        return PAGE[i:i + re.search(r"^\}", PAGE[i:], re.M).end()]
    js = "\n".join(["const cap = s => s.charAt(0).toUpperCase() + s.slice(1), mrRef = m => m.ref;", re.search(r"^const mrKey = .*$", PAGE, re.M)[0],
                    re.search(r"^const TRUNK = .*$", PAGE, re.M)[0], re.search(r"^const goalTitle = .*?^\};", PAGE, re.M | re.S)[0], source("function goalSets("),
                    f"const ps = {json.dumps(pucks)};",
                    "console.log(JSON.stringify([ps.map(goalTitle), goalSets(ps).map(g => g.map(p => p.name).sort()).sort()]))"])
    p = subprocess.run(["node", "-e", js], capture_output=True, text=True, timeout=20, check=False)
    assert p.returncode == 0, p.stderr[-600:]
    assert json.loads(p.stdout) == [[phone_loft.title(x) for x in pucks], sorted(sorted(p["name"] for p in g) for g in phone_loft._groups(pucks))]


def test_loft_items_carry_project_name_with_repo_fallback():
    said = [{"kind": "decided", "ts": NOW - 60, "summary": "Chief chose: Keep it", "detail": "Safer."}]
    out = loft(
        puck("a", project="acme/billing", repo="billing", activity=said),
        puck("b", project="", repo="fallback-repo"),
        puck("c", project="", repo=""),
        puck("shipped", "done", project="acme/docs", mr={"state": "merged", "ref": "#9"}, activity=[{"kind": "merge", "ts": NOW - 300}]),
    )
    by_title = {g["title"]: g for g in out["goals"]}
    assert by_title["Do a"]["project"] == "acme/billing"
    assert [p["project"] for p in by_title["Do a"]["parts"]] == ["acme/billing"]
    assert by_title["Do b"]["project"] == "fallback-repo"
    assert by_title["Do c"]["project"] == ""
    assert [s["project"] for s in out["shipped"]] == ["acme/docs"]
    assert [d["project"] for d in out["decided"]] == ["acme/billing"]


def test_loft_includes_desktop_project_groups_and_dir_fallback(tmp_path, monkeypatch):
    import projects  # noqa: PLC0415

    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    monkeypatch.setattr(projects, "_CACHE", (None, []))
    projects.save([{"id": "p1", "name": "Commerce", "repos": ["shop", "billing"], "dirs": ["/srv/commerce"]}])
    out = loft(
        puck("a", project="acme/shop", repo="shop"),
        puck("b", project="", repo="", path="/srv/commerce/scratch"),
    )
    assert out["projects"] == [{"id": "p1", "name": "Commerce", "repos": ["acme/shop", "billing", "shop"]}]
    by_title = {g["title"]: g for g in out["goals"]}
    assert by_title["Do a"]["project"] == "acme/shop"
    assert by_title["Do b"]["project"] == "Commerce"
