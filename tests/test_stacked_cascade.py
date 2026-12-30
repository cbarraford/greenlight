"""Stacked MR/PR cascade (stacks.py + greenlight.cascade_of / stack_step): parent-merge detection, retarget commands,
cycle safety, and the approval/thread guardrail."""
import json
from unittest import mock

import pytest

import audit
import dash
import greenlight
import lifestage
import orchestrate
import stacks
import ws_state

U = lambda n: {"username": n}  # noqa: E731


def mr(**kw):
    base = {"iid": 5, "state": "opened", "author": U("octo"), "draft": False, "has_conflicts": False,
            "assignees": [], "reviewers": [], "milestone": {"title": "R"}, "head_pipeline": {"status": "success", "web_url": "u"},
            "blocking_discussions_resolved": True, "detailed_merge_status": "mergeable", "_discussions": [], "_approved_by": [],
            "sha": "c0ffee", "target_branch": "main", "_default_branch": "main", "source_branch": "child"}
    return base | kw


def ws(forge="github", **kw):
    return {"project": "octo/app", "forge": forge, "goal": "Merge #5: child", "comment": "", "branch": "child", "path": "/w/child"} | kw


def listed(iid, source, target, project="octo/app", forge="github", sha=None):
    return {"forge": forge, "project": project, "iid": iid, "source": source, "target": target, "sha": sha or f"sha{iid}"}


def thread(who, resolved=False):
    return {"notes": [{"resolvable": True, "resolved": resolved, "author": U(who)}, {"author": U(who)}]}


@pytest.fixture()
def home(gl_home, monkeypatch):
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda project: {})
    monkeypatch.setattr(greenlight, "repo_bot", lambda project: "review-bot")
    return gl_home


def auto(monkeypatch, on=True, method="squash"):
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda project: {"auto_stack": "" if on else "false", "merge_method": method})


# --- the stack graph: parents, topological order, cycles -------------------------------------------------------------


def test_parents_and_order_give_depth_roots_first():
    rows = [listed(3, "c", "b"), listed(1, "a", "main"), listed(2, "b", "a"), listed(9, "other", "main", project="octo/lib")]
    graph = stacks.parents(rows)
    k = lambda n, p="octo/app": stacks.key("github", p, n)  # noqa: E731
    assert graph == {k(3): k(2), k(1): None, k(2): k(1), k(9, "octo/lib"): None}
    ordered, depth, cyclic = stacks.order(graph)
    assert ordered.index(k(1)) < ordered.index(k(2)) < ordered.index(k(3))
    assert depth[k(1)] == 0 and depth[k(2)] == 1 and depth[k(3)] == 2 and not cyclic


def test_a_cycle_never_loops_and_is_reported():
    rows = [listed(1, "a", "b"), listed(2, "b", "a"), listed(3, "c", "a"), listed(4, "d", "main"), listed(5, "self", "self")]
    graph = stacks.parents(rows)
    k = lambda n: stacks.key("github", "octo/app", n)  # noqa: E731
    assert graph[k(5)] is None  # an MR targeting its own source branch is no parent of itself
    ordered, _, cyclic = stacks.order(graph)
    assert cyclic == {k(1), k(2), k(3)}  # #3 hangs off the cycle: never ordered either
    assert set(ordered) == {k(4), k(5)}
    assert stacks.cycle_of(graph, k(3)) == [k(1), k(2)]  # the loop itself, bounded
    assert stacks.cycle_of(graph, k(1)) == [k(1), k(2)]


def test_resolve_target_walks_merged_ancestors_and_survives_loops():
    merged = {"b": {"state": "merged", "target": "a"}, "a": {"state": "merged", "target": "main"},
              "x": {"state": "merged", "target": "y"}, "y": {"state": "merged", "target": "x"}}
    never_open = lambda b: False  # noqa: E731
    assert stacks.resolve_target("b", "main", never_open, merged.get) == "main"  # both ancestors merged: all the way down
    assert stacks.resolve_target("b", "main", lambda b: b == "a", merged.get) == "a"  # the grandparent is still open
    assert stacks.resolve_target("x", "main", never_open, merged.get) == "main"  # a loop lands on the default branch
    assert stacks.resolve_target("gone", "main", never_open, merged.get) == "main"  # unknown ancestry: the default
    assert stacks.resolve_target("main", "main", never_open, merged.get) == "main"
    chain = {f"b{i}": {"state": "merged", "target": f"b{i + 1}"} for i in range(100)}
    assert stacks.resolve_target("b0", "main", never_open, chain.get) == "main"  # bounded by MAX_DEPTH


def test_observe_remembers_edges_keeps_cascades_and_forgets_gone_children(home):
    data = stacks.observe({"edges": {}}, [listed(1, "a", "main"), listed(2, "b", "a", sha="s2")], {"octo/app"}, now=1000)
    child = stacks.key("github", "octo/app", 2)
    assert data["edges"] == {child: {"forge": "github", "project": "octo/app", "iid": 2, "parent": 1, "parent_branch": "a",
                                     "parent_target": "main", "parent_sha": "sha1", "seen": 1000}}
    stacks.apply(data, [(child, {"parent": 1, "target": "main", "sha": None})], now=1100)
    # the parent left the listing (merged): the edge stays, with its cascade
    data = stacks.observe(data, [listed(2, "b", "a")], {"octo/app"}, now=1200)
    assert data["edges"][child]["parent"] == 1 and data["edges"][child]["cascade"]["target"] == "main"
    # re-parented onto an open grandparent: parent fields refresh, the cascade in flight survives
    data = stacks.observe(data, [listed(2, "b", "z"), listed(7, "z", "main")], {"octo/app"}, now=1300)
    assert data["edges"][child]["parent"] == 7 and data["edges"][child]["cascade"]["target"] == "main"
    # an unscanned project's edges stay; the scanned one's child merged: forgotten
    data["edges"]["github:octo/lib#3"] = {"project": "octo/lib", "parent": 1, "seen": 1300}
    data = stacks.observe(data, [], {"octo/app"}, now=1400)
    assert list(data["edges"]) == ["github:octo/lib#3"]
    assert stacks.observe(data, [], set(), now=1400 + stacks.TTL + 1)["edges"] == {}  # and nothing outlives the TTL
    stacks.apply(data, [("github:octo/app#99", None)])  # clearing an unknown key is a no-op


def test_update_persists_under_the_lock(home, capsys):
    stacks.update(lambda d: stacks.observe(d, [listed(1, "a", "main"), listed(2, "b", "a")], {"octo/app"}))
    assert json.loads((home / "stacks.json").read_text())["edges"][stacks.key("github", "octo/app", 2)]["parent"] == 1
    assert stacks.load()["edges"] and stacks.main(["forget", stacks.key("github", "octo/app", 2)]) == 0
    assert stacks.load()["edges"] == {} and stacks.main(["forget", "nope"]) == 1
    stacks.update(lambda d: stacks.apply(stacks.observe(d, [listed(1, "a", "main"), listed(2, "b", "a")], {"octo/app"}),
                                         [(stacks.key("github", "octo/app", 2), {"parent": 1, "target": "main", "sha": "x"})]))
    capsys.readouterr()
    assert stacks.main(["list"]) == 0 and "cascade: onto main (retargeted)" in capsys.readouterr().out
    assert stacks.main(["list", "--json"]) == 0 and json.loads(capsys.readouterr().out)[stacks.key("github", "octo/app", 2)]["parent"] == 1
    (home / "stacks.json").write_text("not json")
    assert stacks.load() == {"edges": {}}


def test_human_hold_counts_people_not_me_or_the_bot():
    assert stacks.human_hold(mr(_approved_by=["octo", "review-bot"]), "octo", "review-bot") is None
    assert stacks.human_hold(mr(_approved_by=["alice", "octo"]), "octo", "review-bot") == "1 approval (alice)"
    held = stacks.human_hold(mr(_discussions=[thread("bob"), thread("review-bot"), thread("carol", resolved=True)]), "octo", "review-bot")
    assert held == "1 open review thread"
    both = stacks.human_hold(mr(_approved_by=["alice", "bob"], _discussions=[thread("bob"), thread("dan")]), "octo", "review-bot")
    assert both == "2 approvals (alice, bob) and 2 open review threads"


def test_needs_rebase_only_when_the_parent_commits_were_rewritten():
    assert not stacks.needs_rebase(mr(), "merge")
    assert stacks.needs_rebase(mr(), "squash") and stacks.needs_rebase(mr(), "rebase") and stacks.needs_rebase(mr(), "")
    assert stacks.needs_rebase(mr(has_conflicts=True), "merge") and stacks.needs_rebase(mr(detailed_merge_status="need_rebase"), "merge")


# --- parent-merge detection (cascade_of) ------------------------------------------------------------------------------


def ctx(edges=None, listing=(), by_branch=None):
    graph = stacks.parents(list(listing))
    _, depth, cycles = stacks.order(graph)
    return {"graph": graph, "depth": depth, "cycles": cycles, "edges": edges or {}, "changes": [],
            "open": {(m["project"], m["source"]) for m in listing}, "by_branch": by_branch or (lambda r, b: None)}


def edge(**kw):
    return {"forge": "github", "project": "octo/app", "iid": 5, "parent": 4, "parent_branch": "parent", "parent_target": "main",
            "parent_sha": "deadbeefcafe1234", "seen": 1} | kw


def row(forge="github"):
    return {"forge": forge, "project": "octo/app", "path": "/w/child", "name": "child"}


def test_merged_parent_is_detected_from_the_remembered_edge(home):
    k = stacks.key("github", "octo/app", 5)
    c, r, m = ctx({k: edge()}), row(), mr(target_branch="parent")
    with mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "deadbeefcafe1234"}) as st, \
            mock.patch.object(greenlight, "branch_exists", return_value=False):
        greenlight.cascade_of(r, m, c)
    st.assert_called_once_with("github", "octo/app", 4)
    assert m["_cascade"] == {"phase": "retarget", "parent": 4, "parent_sha": "deadbeefcafe1234", "target": "main", "sha": None,
                             "branch_alive": False}
    assert c["changes"] == [(k, {"parent": 4, "parent_sha": "deadbeefcafe1234", "target": "main", "sha": None})]
    assert r["stack"]["phase"] == "retarget"


def test_open_parent_keeps_it_a_dependency(home):
    k = stacks.key("github", "octo/app", 5)
    listing = [listed(4, "parent", "main"), listed(5, "child", "parent")]
    c, r, m = ctx({k: edge()}, listing), row(), mr(target_branch="parent", _base_mr=4)
    with mock.patch.object(greenlight, "mr_state", side_effect=AssertionError("no lookup while the parent is open")):
        greenlight.cascade_of(r, m, c)
    assert "_cascade" not in m and c["changes"] == [] and r["stack"] == {"depth": 1, "parent": "#4", "children": 0, "phase": None}


def test_closed_parent_is_an_orphan_question(home):
    k = stacks.key("gitlab", "octo/app", 5)
    c, m = ctx({k: edge(forge="gitlab")}), mr(target_branch="parent")
    with mock.patch.object(greenlight, "mr_state", return_value={"state": "closed", "target": "main"}), \
            mock.patch.object(greenlight, "branch_exists", return_value=True):
        greenlight.cascade_of(row("gitlab"), m, c)
    assert m["_cascade"]["phase"] == "orphan" and c["changes"] == []


def test_without_an_edge_only_a_deleted_branch_reveals_a_parent(home):
    """A long-lived branch someone once merged from (develop) is never taken for a stack's parent."""
    lookups = []
    c = ctx(by_branch=lambda r, b: lookups.append(b) or 4)
    with mock.patch.object(greenlight, "branch_exists", return_value=True), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main"}):
        m = mr(target_branch="develop")
        greenlight.cascade_of(row(), m, c)
    assert "_cascade" not in m and lookups == []
    with mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "p"}):
        m = mr(target_branch="gone")
        greenlight.cascade_of(row(), m, c)
    assert lookups == ["gone"] and m["_cascade"]["phase"] == "retarget" and m["_cascade"]["parent_sha"] == "p"


def test_retarget_walks_up_past_a_merged_grandparent(home):
    k = stacks.key("github", "octo/app", 5)
    states = {4: {"state": "merged", "target": "gp"}, 3: {"state": "merged", "target": "main"}}
    c = ctx({k: edge()}, by_branch=lambda r, b: {"gp": 3}.get(b))
    with mock.patch.object(greenlight, "mr_state", side_effect=lambda f, p, n: states.get(n)), \
            mock.patch.object(greenlight, "branch_exists", return_value=False):
        m = mr(target_branch="parent")
        greenlight.cascade_of(row(), m, c)
    assert m["_cascade"]["target"] == "main"
    c = ctx({k: edge()}, listing=[listed(3, "gp", "main")])  # the grandparent is still open: onto its branch
    with mock.patch.object(greenlight, "mr_state", side_effect=lambda f, p, n: states.get(n)), \
            mock.patch.object(greenlight, "branch_exists", return_value=False):
        m = mr(target_branch="parent")
        greenlight.cascade_of(row(), m, c)
    assert m["_cascade"]["target"] == "gp"


def test_after_the_retarget_the_rebase_runs_once_then_the_cascade_ends(home, monkeypatch):
    auto(monkeypatch)
    k = stacks.key("github", "octo/app", 5)
    cascade = {"parent": 4, "parent_sha": "deadbeefcafe1234", "target": "main", "sha": None, "ts": 1}
    c, m = ctx({k: edge(cascade=cascade)}), mr()
    greenlight.cascade_of(row(), m, c)
    assert m["_cascade"]["phase"] == "rebase" and c["changes"] == [(k, {**cascade, "sha": "c0ffee"})]  # pinned to the head it saw
    c, m = ctx({k: edge(cascade={**cascade, "sha": "c0ffee"})}), mr()
    greenlight.cascade_of(row(), m, c)
    assert m["_cascade"]["phase"] == "rebase" and c["changes"] == []  # same head: still to do
    c, m = ctx({k: edge(cascade={**cascade, "sha": "c0ffee"})}), mr(sha="rebased")
    greenlight.cascade_of(row(), m, c)
    assert "_cascade" not in m and c["changes"] == [(k, None)]  # pushed: done
    data = stacks.apply({"edges": {k: edge(cascade=cascade)}}, c["changes"])
    assert k not in data["edges"]  # old parent edge cleared too so the next scan cannot re-trigger rebase
    # Next scan after the rebase finished: zero forge lookups and no infinite rebase loop
    c2, m2 = ctx(data["edges"]), mr(sha="rebased")
    with mock.patch.object(greenlight, "mr_state", side_effect=AssertionError("finished cascade must not re-poll parent")):
        greenlight.cascade_of(row(), m2, c2)
    assert "_cascade" not in m2 and c2["changes"] == []
    # Re-parented onto a still-open grandparent (#3): finishing #4's cascade keeps #3's parent edge intact
    gp_edge = edge(parent=3, parent_branch="gp", cascade=cascade)
    gp_data = stacks.apply({"edges": {k: gp_edge}}, [(k, None)])
    assert gp_data["edges"][k]["parent"] == 3 and "cascade" not in gp_data["edges"][k]


def test_a_forge_side_retarget_is_still_caught_for_the_rebase(home, monkeypatch):
    """GitHub retargets a child itself when the parent's branch is deleted on merge: greenlight only sees the result."""
    auto(monkeypatch)
    k = stacks.key("github", "octo/app", 5)
    c, m = ctx({k: edge()}), mr()  # remembered on `parent`, now on main
    with mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "feedface0000"}):
        greenlight.cascade_of(row(), m, c)
    assert m["_cascade"]["phase"] == "rebase" and m["_cascade"]["parent_sha"] == "feedface0000"
    with mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "main"}):
        m = mr()
        greenlight.cascade_of(row(), m, ctx({k: edge()}))  # someone retargeted it by hand while the parent is open
    assert "_cascade" not in m


def test_a_plain_merge_needs_no_cascade_rebase(home, monkeypatch):
    auto(monkeypatch, method="merge")
    k = stacks.key("github", "octo/app", 5)
    c, m = ctx({k: edge(cascade={"parent": 4, "target": "main", "sha": None})}), mr()
    greenlight.cascade_of(row(), m, c)
    assert "_cascade" not in m and c["changes"] == [(k, None)]


def test_a_squash_only_repository_needs_the_cascade_rebase_whatever_the_config_says(home, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "merge_method", "merge")
    k = stacks.key("github", "octo/app", 5)

    def phase(allowed):
        m = mr(_merge_methods=allowed)
        greenlight.cascade_of(row(), m, ctx({k: edge(cascade={"parent": 4, "target": "main", "sha": None})}))
        return (m.get("_cascade") or {}).get("phase")

    assert phase(["squash"]) == "rebase"  # the parent was squashed: its commits are duplicates in the child
    assert phase(["squash", "merge"]) is None
    auto(monkeypatch, method="merge")  # set for the repository itself
    assert phase(["squash"]) == "rebase"


def test_a_cycle_in_the_open_listing_is_flagged(home):
    listing = [listed(5, "child", "other"), listed(6, "other", "child")]
    c, m = ctx(listing=listing), mr(target_branch="other", _base_mr=6)
    greenlight.cascade_of(row(), m, c)
    assert m["_cascade"]["phase"] == "cycle"
    e = greenlight.evaluate(ws(), m, None)
    assert (e["step"], e["owner"], e.get("cmd")) == ("no_conflicts", "me", None) and "#5 → #6" in e["action"]


# --- the lifecycle step (stack_step via evaluate) and orchestrate ----------------------------------------------------


def casc(phase, **kw):
    return {"phase": phase, "parent": 4, "parent_sha": "deadbeefcafe1234", "target": "main", "sha": None} | kw


def test_auto_stack_retargets_with_gh_and_glab(home, monkeypatch):
    auto(monkeypatch)
    e = greenlight.evaluate(ws(), mr(target_branch="parent", _cascade=casc("retarget")), None)
    assert (e["step"], e["owner"], e["cascade"]) == ("no_conflicts", "greenlight", "retarget")
    assert e["cmd"] == ["gh", "pr", "edit", "5", "-R", "octo/app", "--base", "main"] and "#4 merged" in e["action"]
    e = greenlight.evaluate(ws("gitlab"), mr(target_branch="parent", _cascade=casc("retarget")), None)
    assert e["cmd"] == ["glab", "mr", "update", "5", "-R", "octo/app", "--target-branch", "main"] and "!4" in e["action"]
    life = lifestage.place({"next": e, "mr": {"ref": "!5", "target_branch": "parent"}})
    assert (life["by"], life["pile"], life["suggestion"]["label"]) == ("greenlight", "working", "Retarget !5")
    # the orchestrator runs it as a forge command, like any greenlight step
    r = {"id": "id-c", "name": "child", "path": "/nonexistent", "branch": "child", "project": "octo/app", "forge": "gitlab",
         "goal": "Merge !5: child", "comment": "", "agent": {"state": "none"}, "next": e,
         "mr": {"iid": 5, "ref": "!5", "sha": "c0ffee", "state": "opened", "target_branch": "parent"}}
    acts = orchestrate.plan([r], {}, judge=False)
    assert [a for a in acts if a["do"] == "cmd"] == [{"ws": "child", "id": "id-c", "do": "cmd", "cmd": e["cmd"], "action": e["action"]}]


def test_without_auto_stack_every_cascade_step_asks(home):
    e = greenlight.evaluate(ws(), mr(target_branch="parent", _cascade=casc("retarget")), None)
    assert (e["owner"], e["cmd"][:3]) == ("me", ["gh", "pr", "edit"]) and "auto_stack is off" in e["action"]
    assert greenlight.evaluate(ws(), mr(_cascade=casc("rebase")), None)["step"] == "merge"  # no rebase dispatch of its own
    orphan = greenlight.evaluate(ws(), mr(target_branch="parent", _cascade=casc("orphan")), None)
    assert orphan["owner"] == "me" and "closed without merging" in orphan["action"]


def test_a_branch_that_survived_the_merge_asks_even_with_auto_stack(home, monkeypatch):
    auto(monkeypatch)
    e = greenlight.evaluate(ws(), mr(target_branch="parent", _cascade=casc("retarget", branch_alive=True)), None)
    assert e["owner"] == "me" and "still there" in e["action"] and e["cmd"][-1] == "main"


def test_auto_stack_dispatches_the_ordered_rebase(home, monkeypatch):
    auto(monkeypatch)
    e = greenlight.evaluate(ws(), mr(_cascade=casc("rebase", sha="c0ffee")), None)
    assert (e["step"], e["owner"], e.get("cmd")) == ("no_conflicts", "agent", None)
    assert "git rebase --onto origin/main deadbeefcafe" in e["action"]
    assert orchestrate.FIX_KIND[e["step"]] == "conflicts"
    life = lifestage.place({"next": e, "mr": {"ref": "#5", "target_branch": "main"}})
    assert (life["by"], life["suggestion"]["label"]) == ("agent", "Rebase #5")
    e = greenlight.evaluate(ws(), mr(_cascade=casc("rebase", parent_sha=None)), None)
    assert "`git rebase origin/main`" in e["action"]


@pytest.mark.parametrize("extra, why", [({"_approved_by": ["alice"]}, "1 approval (alice)"),
                                        ({"_discussions": [thread("bob")]}, "1 open review thread")])
def test_human_approvals_or_threads_hold_the_rebase_for_the_user(home, monkeypatch, extra, why):
    auto(monkeypatch)
    e = greenlight.evaluate(ws(), mr(_cascade=casc("rebase"), **extra), None)
    assert (e["step"], e["owner"]) == ("no_conflicts", "me") and why in e["action"] and "Rebase it now?" in e["action"]
    assert e["cmd"] == ["gh", "pr", "update-branch", "5", "-R", "octo/app", "--rebase"]  # the card's yes runs it, never the tick
    g = greenlight.evaluate(ws("gitlab"), mr(_cascade=casc("rebase"), **extra), None)
    assert g["cmd"] == ["glab", "mr", "rebase", "5", "-R", "octo/app"]
    r = {"id": "id-c", "name": "child", "path": "/nonexistent", "branch": "child", "project": "octo/app", "forge": "github",
         "goal": "Merge #5: child", "comment": "", "agent": {"state": "none"}, "next": e,
         "mr": {"iid": 5, "ref": "#5", "sha": "c0ffee", "state": "opened", "target_branch": "main"}}
    assert not [a for a in orchestrate.plan([r], {}, judge=False) if a["do"] in ("cmd", "dispatch")]
    assert lifestage.place({"next": e, "mr": {"ref": "#5"}})["suggestion"]["label"] == "Rebase #5?"


def test_review_rows_and_merged_mrs_never_cascade(home, monkeypatch):
    auto(monkeypatch)
    assert greenlight.evaluate(ws(), mr(author=U("alice"), _cascade=casc("retarget")), None)["step"] == "review"
    assert greenlight.evaluate(ws(), mr(state="merged", _cascade=casc("retarget")), None)["step"] == "done"
    assert greenlight.evaluate(ws(goal="Merge #5: child (parked)"), mr(_cascade=casc("retarget")), None)["owner"] == "parked"


def test_repo_auto_stack_option_beats_config(home, monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "auto_stack", True)
    assert greenlight.repo_auto_stack("octo/app")
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda p: {"auto_stack": "false"})
    assert not greenlight.repo_auto_stack("octo/app")
    monkeypatch.setitem(greenlight.CONFIG, "auto_stack", False)
    monkeypatch.setattr(greenlight, "lifecycle_opts", lambda p: {"auto_stack": ""})
    assert greenlight.repo_auto_stack("octo/app")


def test_forge_lookups_route_through_run(home):
    with mock.patch.object(greenlight, "gh", return_value={"state": "MERGED", "baseRefName": "main", "headRefOid": "s"}) as gh:
        assert greenlight.mr_state("github", "octo/app", 4) == {"state": "merged", "target": "main", "sha": "s"}
    assert gh.call_args[0][:4] == ("pr", "view", "4", "-R")
    with mock.patch.object(greenlight, "gl", return_value={"state": "merged", "target_branch": "main", "sha": "s"}):
        assert greenlight.mr_state("gitlab", "octo/app", 4)["state"] == "merged"
    with mock.patch.object(greenlight, "gl", side_effect=RuntimeError("boom")):
        assert greenlight.mr_state("gitlab", "octo/app", 4) is None
    with mock.patch.object(greenlight, "run", return_value=""):
        assert greenlight.branch_exists("github", "octo/app", "feat/x") is True
    with mock.patch.object(greenlight, "run", side_effect=RuntimeError("gh: Branch not found (HTTP 404)")):
        assert greenlight.branch_exists("github", "octo/app", "feat/x") is False
    with mock.patch.object(greenlight, "gl", side_effect=RuntimeError("connection reset")):
        assert greenlight.branch_exists("gitlab", "octo/app", "feat/x") is None  # unknown is not deleted


# --- one scan end to end: the edge is remembered while the parent is open, the merge is caught after it left ---------


def test_scan_remembers_the_stack_then_retargets_after_the_parent_merges(home, monkeypatch):
    auto(monkeypatch)
    wts = [{"worktreeId": "c", "id": "c", "displayName": "child", "path": "/nonexistent/child", "repoId": "gh",
            "branch": "refs/heads/child", "comment": "Merge #5: child", "linkedPR": 5, "agents": []}]
    full = [{"id": "gh", "repoId": "gh", "projectId": "github:octo/app"}]
    fake_orca = lambda *a: {"worktrees": wts} if a[:2] == ("worktree", "ps") else {"worktrees": full} if a[:2] == ("worktree", "list") \
        else {"terminals": []}  # noqa: E731
    open_prs = [{"number": 4, "headRefName": "parent", "baseRefName": "main", "headRefOid": "p4"},
                {"number": 5, "headRefName": "child", "baseRefName": "parent", "headRefOid": "c0ffee"}]
    details = lambda project, n, forge="gitlab": mr(iid=n, target_branch="parent", _forge="github")  # noqa: E731
    with mock.patch.object(greenlight, "orca", side_effect=fake_orca), mock.patch.object(greenlight, "gh_open_prs", side_effect=lambda p: open_prs), \
            mock.patch.object(greenlight, "mr_details", side_effect=details), mock.patch.object(greenlight, "gh", return_value=[]), \
            mock.patch.object(greenlight, "verify_status", return_value=None), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "p4"}):
        first = greenlight.scan(save=True)
        row1 = first["rows"][0]
        assert row1["next"]["owner"] == "dependency" and row1["stack"]["parent"] == "#4"
        assert stacks.load()["edges"]["github:octo/app#5"]["parent_branch"] == "parent"
        open_prs.pop(0)  # #4 merged
        second = greenlight.scan(save=True)
    nxt = second["rows"][0]["next"]
    assert (nxt["owner"], nxt["cmd"]) == ("greenlight", ["gh", "pr", "edit", "5", "-R", "octo/app", "--base", "main"])
    assert stacks.load()["edges"]["github:octo/app#5"]["cascade"]["target"] == "main"


# --- edge cases: un-stacking, cross-forge isolation, cascade briefs --------------------------------------


def test_manual_retarget_away_from_unmerged_parent_drops_stale_edge(home):
    k = stacks.key("github", "octo/app", 5)
    for state in ("opened", "closed"):
        c, m = ctx({k: edge()}), mr()
        with mock.patch.object(greenlight, "mr_state", return_value={"state": state, "target": "main"}):
            greenlight.cascade_of(row(), m, c)
        assert "_cascade" not in m and c["changes"] == [(k, None)]
        assert k not in stacks.apply({"edges": {k: edge()}}, c["changes"])["edges"]
    # A transient lookup failure keeps the edge for retry on the next scan
    c, m = ctx({k: edge()}), mr()
    with mock.patch.object(greenlight, "mr_state", return_value=None):
        greenlight.cascade_of(row(), m, c)
    assert "_cascade" not in m and c["changes"] == []


def test_cascade_without_prior_edge_populates_metadata_and_prunes(home, capsys):
    k = stacks.key("github", "octo/app", 5)
    data = stacks.apply({"edges": {}}, [(k, {"parent": 4, "target": "main", "sha": None})], now=100)
    assert data["edges"][k]["forge"] == "github" and data["edges"][k]["project"] == "octo/app" and data["edges"][k]["iid"] == 5
    stacks.update(lambda d: d["edges"].update(data["edges"]))
    capsys.readouterr()
    assert stacks.main(["list"]) == 0
    out = capsys.readouterr().out
    assert "← #4" in out and "None" not in out and "cascade: onto main" in out
    # Once #5 leaves the scanned project's open listing, observe() prunes it instead of leaking until TTL
    assert stacks.observe(data, [], {("github", "octo/app")}, now=200)["edges"] == {}


def test_parents_and_observe_isolate_same_project_across_forges():
    rows = [listed(1, "feat", "main", forge="github"), listed(2, "child", "feat", forge="gitlab")]
    graph = stacks.parents(rows)
    assert graph == {stacks.key("github", "octo/app", 1): None, stacks.key("gitlab", "octo/app", 2): None}
    data = {"edges": {stacks.key("gitlab", "octo/app", 2): {"forge": "gitlab", "project": "octo/app", "parent": 9, "seen": 100}}}
    # Scanning github:octo/app must not prune gitlab:octo/app edges
    assert stacks.key("gitlab", "octo/app", 2) in stacks.observe(data, [], {("github", "octo/app")}, now=110)["edges"]


def test_stack_step_handles_missing_default_branch(home, monkeypatch):
    auto(monkeypatch)
    e = greenlight.evaluate(ws(), mr(target_branch="parent", _default_branch=None, _cascade=casc("orphan", target=None)), None)
    assert e["owner"] == "me" and e.get("cmd") is None and "None" not in e["action"]
    e2 = greenlight.evaluate(ws(), mr(target_branch="other", _default_branch=None, _cascade={"phase": "cycle", "members": ["github:octo/app#5"]}), None)
    assert e2["owner"] == "me" and "the default branch" in e2["action"] and "None" not in e2["action"]


def test_orchestrate_brief_preserves_cascade_onto_with_and_without_conflicts(home, monkeypatch):
    auto(monkeypatch)
    e = greenlight.evaluate(ws(), mr(has_conflicts=True, _cascade=casc("rebase", sha="c0ffee")), None)
    r = {"id": "id-c", "name": "child", "path": "/nonexistent", "branch": "child", "project": "octo/app", "forge": "github",
         "goal": "Merge #5: child", "comment": "", "agent": {"state": "none"}, "next": e,
         "mr": {"iid": 5, "ref": "#5", "web_url": "u", "title": "child", "sha": "c0ffee", "state": "opened",
                "source_branch": "child", "target_branch": "main", "conflicts": True, "role": "author"}}
    card = ws_state.load("id-c")
    with_conflicts = orchestrate.brief(r, card)
    assert "git rebase --onto origin/main deadbeefcafe" in with_conflicts and "do not merge" in with_conflicts
    r_clean = {**r, "mr": {**r["mr"], "conflicts": False}}
    without_conflicts = orchestrate.brief(r_clean, card)
    assert "git rebase --onto origin/main deadbeefcafe" in without_conflicts and "--force-with-lease" in without_conflicts


def test_dash_advice_covers_each_cascade_phase():
    assert "cycle" in dash._advice_me({"next": {"step": "no_conflicts", "cascade": "cycle", "action": ""}})
    assert "approvals" in dash._advice_me({"next": {"step": "no_conflicts", "cascade": "rebase", "action": ""}})
    assert "retarget" in dash._advice_me({"next": {"step": "no_conflicts", "cascade": "retarget", "action": ""}})


def test_a_child_waits_on_its_open_parent_only_at_the_merge(home):
    child = mr(target_branch="parent", _base_mr=4)
    with mock.patch.object(audit, "merge_verdict", side_effect=AssertionError("a held merge is never audited")):
        e = greenlight.evaluate(ws(), child, None)
    assert (e["step"], e["owner"], e.get("cmd")) == ("merge", "dependency", None) and "waiting on #4" in e["action"]
    assert lifestage.place({"next": e, "mr": {"ref": "#5"}})["blocker"] == "dependency"
    # an earlier step still runs: the hold is only on the merge
    assert greenlight.evaluate(ws(), child | {"has_conflicts": True}, None)["step"] == "no_conflicts"


def test_stack_context_from_listings_and_failed_projects_keep_edges(home):
    listed_ = {("octo/app", 1): {"number": 1, "headRefName": "a", "baseRefName": "main", "headRefOid": "s1"},
               ("octo/app", 2): {"number": 2, "headRefName": "b", "baseRefName": "a", "headRefOid": "s2"},
               ("grp/lib", 7): {"iid": 7, "source_branch": "x", "target_branch": "main", "sha": "s7"}}
    pairs = {("github", "octo/app"), ("gitlab", "grp/lib"), ("gitlab", "grp/down")}
    ctx = greenlight.stack_context(listed_, {("gitlab", "grp/down"): "timeout"}, pairs)
    assert ctx["graph"] == {"github:octo/app#1": None, "github:octo/app#2": "github:octo/app#1", "gitlab:grp/lib#7": None}
    assert ctx["depth"]["github:octo/app#2"] == 1 and not ctx["cycles"]
    assert ("octo/app", "a") in ctx["open"] and ("grp/lib", "x") in ctx["open"]
    assert ctx["scanned"] == {("github", "octo/app"), ("gitlab", "grp/lib")}  # a failed listing never prunes its edges
    down = {"edges": {"gitlab:grp/down#3": {"forge": "gitlab", "project": "grp/down", "iid": 3, "parent": 2, "seen": 10**10}}}
    assert "gitlab:grp/down#3" in stacks.observe(down, ctx["listing"], ctx["scanned"], now=10**10)["edges"]


def test_github_retarget_refetches_cached_details():
    base = {"updatedAt": "t", "headRefOid": "s", "isDraft": False, "baseRefName": "a"}
    assert greenlight.mr_fingerprint(base) != greenlight.mr_fingerprint(base | {"baseRefName": "main"})


# --- orchestrate preflight / guard_merge live cascade verification ----------------------------------------------------


def _live_wt(wid="c", branch="child", comment="Merge #5: child", linked=5):
    return {"worktreeId": wid, "id": wid, "displayName": "child", "path": "/nonexistent/child", "repoId": "gh",
            "branch": f"refs/heads/{branch}", "comment": comment, "linkedPR": linked, "agents": []}


def test_guard_merge_allows_live_retarget_cascade_and_rejects_stale_states(home, monkeypatch):
    auto(monkeypatch)
    wts = [_live_wt()]
    full = [{"id": "gh", "repoId": "gh", "projectId": "github:octo/app"}]
    fake_orca = lambda *a: {"worktrees": wts} if a[:2] == ("worktree", "ps") else {"worktrees": full} if a[:2] == ("worktree", "list") \
        else {"terminals": []}  # noqa: E731
    open_prs = [{"number": 4, "headRefName": "parent", "baseRefName": "main", "headRefOid": "p4"},
                {"number": 5, "headRefName": "child", "baseRefName": "parent", "headRefOid": "c0ffee"}]
    live_mr = mr(iid=5, target_branch="parent", _forge="github")
    parent_state = {"state": "merged", "target": "main", "sha": "p4"}
    branch_alive = False

    with mock.patch.object(greenlight, "orca", side_effect=fake_orca), \
            mock.patch.object(greenlight, "gh_open_prs", side_effect=lambda p: open_prs), \
            mock.patch.object(greenlight, "mr_details", side_effect=lambda *a: dict(live_mr)), \
            mock.patch.object(greenlight, "gh", return_value=[]), \
            mock.patch.object(greenlight, "verify_status", return_value=None), \
            mock.patch.object(greenlight, "branch_exists", side_effect=lambda *a: branch_alive), \
            mock.patch.object(greenlight, "mr_state", side_effect=lambda *a: parent_state):
        greenlight.scan(save=True)
        open_prs.pop(0)  # parent #4 merged
        scanned = greenlight.scan(save=True)["rows"][0]
        cmd = scanned["next"]["cmd"]
        assert cmd == ["gh", "pr", "edit", "5", "-R", "octo/app", "--base", "main"]

        # 1) Unchanged live state: guard_merge must allow the retarget command
        got_cmd, err = orchestrate.guard_merge(scanned, cmd)
        assert err is None and got_cmd == cmd

        # 2) Child was ALREADY retargeted onto main: must reject
        live_mr = mr(iid=5, target_branch="main", _forge="github")
        got_cmd, err = orchestrate.guard_merge(scanned, cmd)
        assert got_cmd is None and err == "MR head or lifecycle step changed since scan"

        # 3) Child head SHA moved since scan: must reject
        live_mr = mr(iid=5, target_branch="parent", sha="newhead", _forge="github")
        got_cmd, err = orchestrate.guard_merge(scanned, cmd)
        assert got_cmd is None and err == "MR head or lifecycle step changed since scan"

        # 4) Parent PR is NOT merged anymore (opened / closed / lookup failed): must reject
        live_mr = mr(iid=5, target_branch="parent", _forge="github")
        for bad_parent in ({"state": "opened", "target": "main"}, {"state": "closed", "target": "main"}, None):
            parent_state = bad_parent
            got_cmd, err = orchestrate.guard_merge(scanned, cmd)
            assert got_cmd is None and err == "MR head or lifecycle step changed since scan", bad_parent
        parent_state = {"state": "merged", "target": "main", "sha": "p4"}

        # 5) Parent branch exists again (or branch_exists inconclusive): must reject auto-retarget
        for bad_alive in (True, None):
            branch_alive = bad_alive
            got_cmd, err = orchestrate.guard_merge(scanned, cmd)
            assert got_cmd is None and err == "MR head or lifecycle step changed since scan", bad_alive
        branch_alive = False

        # 6) Child PR merged since scan: must reject
        live_mr = mr(iid=5, state="merged", target_branch="parent", _forge="github")
        got_cmd, err = orchestrate.guard_merge(scanned, cmd)
        assert got_cmd is None and err == "MR head or lifecycle step changed since scan"

        # 7) auto_stack turned off since scan: must reject
        live_mr = mr(iid=5, target_branch="parent", _forge="github")
        auto(monkeypatch, on=False)
        got_cmd, err = orchestrate.guard_merge(scanned, cmd)
        assert got_cmd is None and err == "MR head or lifecycle step changed since scan"
        auto(monkeypatch, on=True)

        # 8) 3-level stack (child -> parent -> gp): passes while gp has an open PR,
        # rejects if gp merged/closed (even if gp branch still exists), has no PR, or lookup fails
        k = stacks.key("github", "octo/app", 5)
        stacks.update(lambda d: d["edges"].__setitem__(
            k, edge(parent_target="gp", cascade={"parent": 4, "parent_sha": "p4", "target": "gp", "sha": None, "ts": 1}),
        ))
        gp_mr = mr(iid=5, target_branch="parent", _cascade=casc("retarget", target="gp", branch_alive=False))
        gp_next = greenlight.evaluate(ws(), gp_mr, None)
        gp_row = scanned | {"next": gp_next, "_base_next": dict(gp_next), "mr": greenlight.mr_summary(ws(), gp_mr)}
        parent_state = {"state": "merged", "target": "gp", "sha": "p4"}
        with mock.patch.object(greenlight, "branch_exists", side_effect=lambda f, p, b: b == "gp"), \
                mock.patch.object(greenlight, "branch_mr_state", return_value={"state": "opened", "target": "main", "sha": "gp3"}):
            got_cmd, err = orchestrate.guard_merge(gp_row, gp_next["cmd"])
            assert err is None and got_cmd == gp_next["cmd"]
        for bad_gp in (
            {"state": "merged", "target": "main", "sha": "gp3"},
            {"state": "closed", "target": "main", "sha": "gp3"},
            {"state": "none"},
            None,
        ):
            with mock.patch.object(greenlight, "branch_exists", side_effect=lambda f, p, b: b == "gp"), \
                    mock.patch.object(greenlight, "branch_mr_state", return_value=bad_gp):
                got_cmd, err = orchestrate.guard_merge(gp_row, gp_next["cmd"])
                assert got_cmd is None and err == "MR head or lifecycle step changed since scan", bad_gp

        # 9) 3-level stack where gp already merged into main (planned == "main"):
        # allows when gp still resolves to main, fails closed on lookup error or malformed forge response
        main_mr = mr(iid=5, target_branch="parent", _cascade=casc("retarget", target="main", branch_alive=False))
        main_next = greenlight.evaluate(ws(), main_mr, None)
        main_row = scanned | {"next": main_next, "_base_next": dict(main_next), "mr": greenlight.mr_summary(ws(), main_mr)}
        with mock.patch.object(greenlight, "branch_exists", return_value=False), \
                mock.patch.object(greenlight, "branch_mr_state", return_value={"state": "merged", "target": "main", "sha": "gp3"}):
            got_cmd, err = orchestrate.guard_merge(main_row, main_next["cmd"])
            assert err is None and got_cmd == main_next["cmd"]
        for bad_payload in (None, [{}], [{"state": "MERGED", "baseRefName": ["main"]}]):
            patcher = (mock.patch.object(greenlight, "branch_mr_state", return_value=None) if bad_payload is None
                       else mock.patch.object(greenlight, "gh", return_value=bad_payload))
            with mock.patch.object(greenlight, "branch_exists", return_value=False), patcher:
                got_cmd, err = orchestrate.guard_merge(main_row, main_next["cmd"])
                assert got_cmd is None and err == "MR head or lifecycle step changed since scan", bad_payload


def test_preflight_dispatch_allows_live_rebase_cascade_and_rejects_stale_states(home, monkeypatch):
    auto(monkeypatch)
    k = stacks.key("github", "octo/app", 5)
    stacks.update(lambda d: d["edges"].__setitem__(
        k, edge(cascade={"parent": 4, "parent_sha": "deadbeefcafe1234", "target": "main", "sha": "c0ffee", "ts": 1}),
    ))
    live_mr = mr(iid=5, target_branch="main", sha="c0ffee", _forge="github")
    e = greenlight.evaluate(ws(), live_mr | {"_cascade": casc("rebase", sha="c0ffee")}, None)
    r = {"id": "c", "name": "child", "path": "/nonexistent/child", "branch": "child", "project": "octo/app", "forge": "github",
         "goal": "Merge #5: child", "comment": "Merge #5: child", "linked_mr": 5, "agent": {"state": "none"},
         "next": e, "_base_next": dict(e), "mr": greenlight.mr_summary(ws(), live_mr | {"_cascade": casc("rebase", sha="c0ffee")})}
    wt = _live_wt()

    with mock.patch.object(orchestrate, "live_worktree", return_value=wt), \
            mock.patch.object(orchestrate, "active_agent_blocks", return_value=False), \
            mock.patch.object(greenlight, "mr_details", side_effect=lambda *a: dict(live_mr)):
        # 1) Unchanged live state: preflight allows rebase dispatch
        live, current, err = orchestrate._preflight_dispatch(r, "child", None, None, False)
        assert err is None and live == wt and current == orchestrate.scanned_mr_state(r)

        # 2) Head SHA moved (already rebased/pushed): must reject
        live_mr = mr(iid=5, target_branch="main", sha="rebased99", _forge="github")
        _, _, err = orchestrate._preflight_dispatch(r, "child", None, None, False)
        assert err and "MR head or lifecycle step changed since scan" in err[0]

        # 3) Human approved between scan and dispatch: human_hold flips owner to "me", must reject
        live_mr = mr(iid=5, target_branch="main", sha="c0ffee", _approved_by=["alice"], _forge="github")
        _, _, err = orchestrate._preflight_dispatch(r, "child", None, None, False)
        assert err and "MR head or lifecycle step changed since scan" in err[0]

        # 4) Target branch retargeted away from main: must reject
        live_mr = mr(iid=5, target_branch="release", sha="c0ffee", _forge="github")
        _, _, err = orchestrate._preflight_dispatch(r, "child", None, None, False)
        assert err and "MR head or lifecycle step changed since scan" in err[0]

        # 5) Plain-merge method without conflicts: needs_rebase is False, so rebase cascade clears and rejects
        live_mr = mr(iid=5, target_branch="main", sha="c0ffee", _forge="github")
        auto(monkeypatch, method="merge")
        _, _, err = orchestrate._preflight_dispatch(r, "child", None, None, False)
        assert err and "MR head or lifecycle step changed since scan" in err[0]
        auto(monkeypatch)

        # 6) Non-persisted rebase cascade (empty stacks.json): verifies parent merged, fails closed on non-merged/missing parent
        stacks.update(lambda d: d["edges"].clear())
        with mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "p4"}):
            live, current, err = orchestrate._preflight_dispatch(r, "child", None, None, False)
            assert err is None and live == wt and current == orchestrate.scanned_mr_state(r)
        for bad_parent in ({"state": "opened", "target": "main"}, {"state": "closed", "target": "main"}, None):
            with mock.patch.object(greenlight, "mr_state", return_value=bad_parent):
                _, _, err = orchestrate._preflight_dispatch(r, "child", None, None, False)
                assert err and "MR head or lifecycle step changed since scan" in err[0], bad_parent
        no_parent_row = r | {"mr": r["mr"] | {"cascade": {**r["mr"]["cascade"], "parent": None}}}
        with mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "p4"}):
            _, _, err = orchestrate._preflight_dispatch(no_parent_row, "child", None, None, False)
            assert err and "MR head or lifecycle step changed since scan" in err[0]


def test_me_live_ok_verifies_orphan_and_cycle_cascades_and_non_persisted_retarget(home, monkeypatch):
    auto(monkeypatch)
    wt = _live_wt()

    # Orphan (no stacks.json edge, detected via deleted branch): valid only while branch stays deleted and parent closed
    orphan_mr = mr(iid=5, target_branch="parent", _cascade={"phase": "orphan", "parent": 4, "target": "main"})
    orphan_next = greenlight.evaluate(ws(), orphan_mr, None)
    orphan_row = {"id": "c", "name": "child", "path": "/nonexistent/child", "branch": "child", "project": "octo/app", "forge": "github",
                  "goal": "Merge #5: child", "comment": "Merge #5: child", "linked_mr": 5, "agent": {"state": "none"},
                  "next": orphan_next, "_base_next": dict(orphan_next), "mr": greenlight.mr_summary(ws(), orphan_mr)}
    live_mr = mr(iid=5, target_branch="parent")
    with mock.patch.object(orchestrate, "live_worktree", return_value=wt), \
            mock.patch.object(greenlight, "mr_details", side_effect=lambda *a: dict(live_mr)), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "closed", "target": "main"}):
        assert orchestrate._me_live_ok(orphan_row, None) is True
    for bad_alive in (True, None):
        with mock.patch.object(orchestrate, "live_worktree", return_value=wt), \
                mock.patch.object(greenlight, "mr_details", side_effect=lambda *a: dict(live_mr)), \
                mock.patch.object(greenlight, "branch_exists", return_value=bad_alive), \
                mock.patch.object(greenlight, "mr_state", return_value={"state": "closed", "target": "main"}):
            assert orchestrate._me_live_ok(orphan_row, None) is False, bad_alive
    with mock.patch.object(orchestrate, "live_worktree", return_value=wt), \
            mock.patch.object(greenlight, "mr_details", side_effect=lambda *a: dict(live_mr)), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "main"}):
        assert orchestrate._me_live_ok(orphan_row, None) is False

    # Cycle: valid while both PRs remain open targeting each other, rejected when peer closes, retargets, or edge is gone
    k5, k6 = stacks.key("github", "octo/app", 5), stacks.key("github", "octo/app", 6)
    stacks.update(lambda d: d["edges"].update({
        k5: edge(iid=5, parent=6, parent_branch="other"),
        k6: edge(iid=6, parent=5, parent_branch="child"),
    }))
    cycle_mr = mr(iid=5, target_branch="other", _cascade={"phase": "cycle", "members": [k5, k6]})
    cycle_next = greenlight.evaluate(ws(), cycle_mr, None)
    cycle_row = orphan_row | {"next": cycle_next, "_base_next": dict(cycle_next), "mr": greenlight.mr_summary(ws(), cycle_mr)}
    with mock.patch.object(orchestrate, "live_worktree", return_value=wt), \
            mock.patch.object(greenlight, "mr_details", return_value=mr(iid=5, target_branch="other")), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "child"}):
        assert orchestrate._me_live_ok(cycle_row, None) is True
    with mock.patch.object(orchestrate, "live_worktree", return_value=wt), \
            mock.patch.object(greenlight, "mr_details", return_value=mr(iid=5, target_branch="other")), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "main"}):
        assert orchestrate._me_live_ok(cycle_row, None) is False
    # Missing peer edge (e.g. concurrent scan or save=False) must fail closed even if peer stays open
    stacks.update(lambda d: d["edges"].pop(k6, None))
    with mock.patch.object(orchestrate, "live_worktree", return_value=wt), \
            mock.patch.object(greenlight, "mr_details", return_value=mr(iid=5, target_branch="other")), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "main"}):
        assert orchestrate._me_live_ok(cycle_row, None) is False

    # Cycle descendant (#7 -> #8 -> #5 <-> #6): members excludes #7 and #8; valid while chain & loop stay intact, rejected on break
    k7, k8 = stacks.key("github", "octo/app", 7), stacks.key("github", "octo/app", 8)
    stacks.update(lambda d: d["edges"].update({
        k5: edge(iid=5, parent=6, parent_branch="other"),
        k6: edge(iid=6, parent=5, parent_branch="child"),
        k8: edge(iid=8, parent=5, parent_branch="child"),
        k7: edge(iid=7, parent=8, parent_branch="mid"),
    }))
    desc_mr = mr(iid=7, target_branch="mid", _cascade={"phase": "cycle", "members": [k5, k6]})
    desc_next = greenlight.evaluate(ws(), desc_mr, None)
    desc_row = orphan_row | {"linked_mr": 7, "next": desc_next, "_base_next": dict(desc_next), "mr": greenlight.mr_summary(ws(), desc_mr)}
    desc_wt = _live_wt(linked=7)
    peer_states = {5: {"state": "opened", "target": "other"}, 6: {"state": "opened", "target": "child"},
                   8: {"state": "opened", "target": "child"}}
    with mock.patch.object(orchestrate, "live_worktree", return_value=desc_wt), \
            mock.patch.object(greenlight, "mr_details", return_value=mr(iid=7, target_branch="mid")), \
            mock.patch.object(greenlight, "mr_state", side_effect=lambda f, p, n: peer_states.get(n)):
        assert orchestrate._me_live_ok(desc_row, None) is True
    peer_states[8] = {"state": "opened", "target": "main"}  # intervening edge retargeted out of cycle
    with mock.patch.object(orchestrate, "live_worktree", return_value=desc_wt), \
            mock.patch.object(greenlight, "mr_details", return_value=mr(iid=7, target_branch="mid")), \
            mock.patch.object(greenlight, "mr_state", side_effect=lambda f, p, n: peer_states.get(n)):
        assert orchestrate._me_live_ok(desc_row, None) is False

    # Retarget without stacks.json (e.g. save=False / mr_summary row): still verifies live parent state
    stacks.update(lambda d: d["edges"].clear())
    ret_mr = mr(iid=5, target_branch="parent", _cascade=casc("retarget", branch_alive=False))
    ret_next = greenlight.evaluate(ws(), ret_mr, None)
    ret_row = orphan_row | {"next": ret_next, "_base_next": dict(ret_next), "mr": greenlight.mr_summary(ws(), ret_mr)}
    with mock.patch.object(greenlight, "mr_details", return_value=mr(iid=5, target_branch="parent")), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "p4"}):
        assert orchestrate.current_mr_state(ret_row) == orchestrate.scanned_mr_state(ret_row)
    with mock.patch.object(greenlight, "mr_details", return_value=mr(iid=5, target_branch="parent")), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "main"}):
        assert orchestrate.current_mr_state(ret_row) != orchestrate.scanned_mr_state(ret_row)


def test_current_mr_state_catches_parent_merge_during_non_cascade_stacked_step(home, monkeypatch):
    auto(monkeypatch)
    k = stacks.key("github", "octo/app", 5)
    stacks.update(lambda d: d["edges"].__setitem__(k, edge()))
    failing = mr(iid=5, target_branch="parent", _base_mr=4, head_pipeline={"status": "failed", "web_url": "u"})
    nxt = greenlight.evaluate(ws(), failing, None)
    assert nxt["step"] == "ci_green"
    r = {"id": "c", "name": "child", "path": "/nonexistent/child", "branch": "child", "project": "octo/app", "forge": "github",
         "goal": "Merge #5: child", "comment": "", "linked_mr": 5, "agent": {"state": "none"},
         "next": nxt, "_base_next": dict(nxt), "mr": greenlight.mr_summary(ws(), failing)}
    live_ci = mr(iid=5, target_branch="parent", head_pipeline={"status": "failed", "web_url": "u"})
    with mock.patch.object(greenlight, "mr_details", return_value=live_ci), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "main"}):
        assert orchestrate.current_mr_state(r) == orchestrate.scanned_mr_state(r)
    with mock.patch.object(greenlight, "mr_details", return_value=live_ci), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "p4"}):
        assert orchestrate.current_mr_state(r) != orchestrate.scanned_mr_state(r)


def test_current_mr_state_preserves_base_mr_at_merge_step(home, monkeypatch):
    auto(monkeypatch)
    k = stacks.key("github", "octo/app", 5)
    stacks.update(lambda d: d["edges"].__setitem__(k, edge()))
    mergeable = mr(iid=5, target_branch="parent", _base_mr=4)
    nxt = greenlight.evaluate(ws(), mergeable, None)
    assert nxt["step"] == "merge" and nxt["owner"] == "dependency" and "waiting on #4" in nxt["action"]
    r = {"id": "c", "name": "child", "path": "/nonexistent/child", "branch": "child", "project": "octo/app", "forge": "github",
         "goal": "Merge #5: child", "comment": "", "linked_mr": 5, "agent": {"state": "none"},
         "next": nxt, "_base_next": dict(nxt), "mr": greenlight.mr_summary(ws(), mergeable)}
    live_mergeable = mr(iid=5, target_branch="parent")  # raw mr_details omits _base_mr
    with mock.patch.object(greenlight, "mr_details", return_value=live_mergeable), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "opened", "target": "main"}):
        assert orchestrate.current_mr_state(r) == orchestrate.scanned_mr_state(r)
    with mock.patch.object(greenlight, "mr_details", return_value=live_mergeable), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "merged", "target": "main", "sha": "p4"}):
        assert orchestrate.current_mr_state(r) != orchestrate.scanned_mr_state(r)
    with mock.patch.object(greenlight, "mr_details", return_value=live_mergeable), \
            mock.patch.object(greenlight, "branch_exists", return_value=False), \
            mock.patch.object(greenlight, "mr_state", return_value={"state": "closed", "target": "main"}):
        assert orchestrate.current_mr_state(r) != orchestrate.scanned_mr_state(r)


def test_current_mr_state_matches_scan_on_gitlab_without_default_branch(home, monkeypatch):
    auto(monkeypatch)
    k = stacks.key("gitlab", "grp/app", 5)
    stacks.update(lambda d: d["edges"].__setitem__(k, edge(forge="gitlab", project="grp/app")))
    gl_ws = ws(forge="gitlab", project="grp/app") | {"_base_branch": "main"}
    # Realistic GitLab mr_details has no _default_branch, so scan's cascade_of skips stranded cascades
    gl_mr = {k_: v_ for k_, v_ in mr(iid=5, target_branch="parent", head_pipeline={"status": "failed", "web_url": "u"}).items()
             if k_ != "_default_branch"}
    nxt = greenlight.evaluate(gl_ws, gl_mr, None)
    assert nxt["step"] == "ci_green"
    r = gl_ws | {"id": "c", "name": "child", "path": "/nonexistent/child", "branch": "child",
                 "goal": "Merge !5: child", "comment": "", "linked_mr": 5, "agent": {"state": "none"},
                 "next": nxt, "_base_next": dict(nxt), "mr": greenlight.mr_summary(gl_ws, gl_mr)}
    for parent_st in ({"state": "opened", "target": "main"}, {"state": "merged", "target": "main", "sha": "p4"}):
        with mock.patch.object(greenlight, "mr_details", return_value=dict(gl_mr)), \
                mock.patch.object(greenlight, "branch_exists", return_value=False), \
                mock.patch.object(greenlight, "mr_state", return_value=parent_st):
            assert orchestrate.current_mr_state(r) == orchestrate.scanned_mr_state(r), parent_st


def test_branch_mr_state_queries_open_first_and_validates_payloads():
    # Open query succeeds in 1 call (never truncated by newer closed/merged PRs on the same branch)
    seen_gh: list[tuple] = []
    with mock.patch.object(greenlight, "gh", side_effect=lambda *a: seen_gh.append(a) or [
        {"state": "OPEN", "baseRefName": "main", "headRefOid": "cur"},
    ]):
        assert greenlight.branch_mr_state("github", "octo/app", "gp") == {"state": "opened", "target": "main", "sha": "cur"}
    assert len(seen_gh) == 1 and "--state" in seen_gh[0] and "open" in seen_gh[0]

    # Empty open query falls back to state=all for merged/closed ancestor
    gh_calls: list[tuple] = []
    gh_replies = iter([[], [{"state": "MERGED", "baseRefName": "main", "headRefOid": "m1"}]])
    with mock.patch.object(greenlight, "gh", side_effect=lambda *a: gh_calls.append(a) or next(gh_replies)):
        assert greenlight.branch_mr_state("github", "octo/app", "gp") == {"state": "merged", "target": "main", "sha": "m1"}
    assert len(gh_calls) == 2 and "open" in gh_calls[0] and "all" in gh_calls[1]
    with mock.patch.object(greenlight, "gh", side_effect=[[], []]):
        assert greenlight.branch_mr_state("github", "octo/app", "gp") == {"state": "none"}
    with mock.patch.object(greenlight, "gh", side_effect=RuntimeError("boom")):
        assert greenlight.branch_mr_state("github", "octo/app", "gp") is None
    # Malformed payloads fail closed (return None, never collide with "none" or raise TypeError)
    for bad in (
        [{}],
        [{"state": ["OPEN"]}],
        [{"state": "MERGED", "baseRefName": ["main"]}],
        [{"state": "MERGED", "baseRefName": ""}],
        [{"state": "OPEN", "baseRefName": "main", "headRefOid": 123}],
        "not-a-list",
    ):
        with mock.patch.object(greenlight, "gh", return_value=bad):
            assert greenlight.branch_mr_state("github", "octo/app", "gp") is None, bad

    # GitLab: open-first, merged fallback, empty, malformed, and error
    gl_calls: list[str] = []
    with mock.patch.object(greenlight, "gl", side_effect=lambda u: gl_calls.append(u) or [
        {"state": "opened", "target_branch": "main", "sha": "o1"},
    ]):
        assert greenlight.branch_mr_state("gitlab", "grp/app", "gp") == {"state": "opened", "target": "main", "sha": "o1"}
    assert len(gl_calls) == 1 and "state=opened" in gl_calls[0] and "per_page=1" in gl_calls[0]
    gl_calls.clear()
    gl_replies = iter([[], [{"state": "merged", "target_branch": "develop", "sha": "g1"}]])
    with mock.patch.object(greenlight, "gl", side_effect=lambda u: gl_calls.append(u) or next(gl_replies)):
        assert greenlight.branch_mr_state("gitlab", "grp/app", "gp") == {"state": "merged", "target": "develop", "sha": "g1"}
    assert len(gl_calls) == 2 and "state=opened" in gl_calls[0] and "state=all" in gl_calls[1] and "order_by=created_at" in gl_calls[1]
    with mock.patch.object(greenlight, "gl", side_effect=[[], []]):
        assert greenlight.branch_mr_state("gitlab", "grp/app", "gp") == {"state": "none"}
    with mock.patch.object(greenlight, "gl", return_value=[{"state": "locked", "target_branch": "main", "sha": "x"}]):
        assert greenlight.branch_mr_state("gitlab", "grp/app", "gp") is None
    with mock.patch.object(greenlight, "gl", side_effect=RuntimeError("boom")):
        assert greenlight.branch_mr_state("gitlab", "grp/app", "gp") is None


def test_stacks_parse_key_and_verify_cycle_fail_closed():
    assert stacks.parse_key("github:octo/app#5") == ("github", "octo/app", 5)
    assert stacks.parse_key("github:octo/app#²") is None
    assert stacks.parse_key("x#:y") is None
    assert stacks.parse_key("github:octo/app#" + "9" * 5000) is None
    assert stacks.parse_key("bad") is None
    k5, k6 = stacks.key("github", "octo/app", 5), stacks.key("github", "octo/app", 6)
    other = stacks.key("github", "other/app", 6)
    edges = {k5: edge(iid=5, parent=6, parent_branch="other"), k6: edge(iid=6, parent=5, parent_branch="child")}
    ok_lookup = lambda n: {"state": "opened", "target": "child" if n == 6 else "other"}  # noqa: E731
    assert stacks.verify_cycle(k5, "other", "main", edges, [k5, k6], ok_lookup) == {"phase": "cycle", "members": [k5, k6]}
    assert stacks.verify_cycle(k5, "other", "main", edges, [k6, k5], ok_lookup) == {"phase": "cycle", "members": [k6, k5]}
    # Fail closed on unhashable members, 1-node list, cross-project member, broken loop edges, or target == default
    assert stacks.verify_cycle(k5, "other", "main", edges, [{}, {}], ok_lookup) is None
    assert stacks.verify_cycle(k5, "other", "main", edges, [k5], ok_lookup) is None
    assert stacks.verify_cycle(k5, "other", "main", edges | {other: edge(iid=6, parent=5, parent_branch="child")}, [k5, other], ok_lookup) is None
    assert stacks.verify_cycle(k5, "other", "main", edges | {k6: edge(iid=6, parent=9, parent_branch="child")}, [k5, k6], ok_lookup) is None
    assert stacks.verify_cycle(k5, "main", "main", edges, [k5, k6], ok_lookup) is None
    # Parity with cycle_of() beyond 32 combined nodes: 33-node cycle and 31-node chain into a 2-node cycle
    big_loop = [stacks.key("github", "octo/app", i) for i in range(1, 34)]
    big_edges = {big_loop[i]: edge(iid=i + 1, parent=(i + 1) % 33 + 1, parent_branch=f"b{(i + 1) % 33 + 1}") for i in range(33)}
    assert stacks.verify_cycle(
        big_loop[0], "b2", "main", big_edges, big_loop, lambda n: {"state": "opened", "target": f"b{n % 33 + 1}"},
    ) == {"phase": "cycle", "members": big_loop}
    tail_edges = {
        **{stacks.key("github", "octo/app", i): edge(iid=i, parent=i + 1, parent_branch=f"b{i + 1}") for i in range(1, 33)},
        stacks.key("github", "octo/app", 33): edge(iid=33, parent=32, parent_branch="b32"),
    }
    tail_members = [stacks.key("github", "octo/app", 32), stacks.key("github", "octo/app", 33)]
    assert stacks.verify_cycle(
        stacks.key("github", "octo/app", 1), "b2", "main", tail_edges, tail_members,
        lambda n: {"state": "opened", "target": "b32" if n == 33 else f"b{n + 1}"},
    ) == {"phase": "cycle", "members": tail_members}

