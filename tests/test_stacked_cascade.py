"""Stacked MR/PR cascade (stacks.py + greenlight.cascade_of / stack_step) and cross-repo campaigns (campaigns.py):
parent-merge detection, retarget commands, cycle safety, the approval/thread guardrail, and campaign merge gating."""
import json
import os
from unittest import mock

import pytest

import audit
import campaigns
import cleanup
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
    assert stacks.needs_rebase(mr(), "squash") and stacks.needs_rebase(mr(), "rebase")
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


# --- campaigns -------------------------------------------------------------------------------------------------------


def test_campaign_crud_refuses_unknown_deps_self_deps_and_cycles(home):
    d = campaigns.create({"campaigns": []}, "proto-v2", "Protocol v2")
    with pytest.raises(ValueError):
        campaigns.create(d, "proto-v2", "again")
    with pytest.raises(ValueError):
        campaigns.create(d, "bad id!", "x")
    campaigns.add(d, "proto-v2", "/w/api")
    with pytest.raises(ValueError, match="add it first"):
        campaigns.add(d, "proto-v2", "/w/sdk", ["/w/nope"])
    with pytest.raises(ValueError, match="itself"):
        campaigns.add(d, "proto-v2", "/w/api", ["/w/api"])
    campaigns.add(d, "proto-v2", "/w/sdk", ["/w/api"])
    campaigns.add(d, "proto-v2", "/w/app/", ["/w/sdk"])  # normalized
    with pytest.raises(ValueError, match="cycle"):
        campaigns.add(d, "proto-v2", "/w/api", ["/w/app"])
    c = campaigns.find(d, "proto-v2")
    assert campaigns.order(c) == (["/w/api", "/w/sdk", "/w/app"], set())
    campaigns.remove(d, "proto-v2", "/w/sdk")
    assert [m["path"] for m in c["members"]] == ["/w/api", "/w/app"] and c["members"][1]["depends_on"] == []
    with pytest.raises(ValueError):
        campaigns.remove(d, "proto-v2", "/w/sdk")
    campaigns.remove(d, "proto-v2")
    assert d["campaigns"] == []
    with pytest.raises(ValueError):
        campaigns.add(d, "proto-v2", "/w/api")


def test_order_survives_a_hand_edited_cycle():
    c = {"id": "x", "members": [{"path": "/a", "depends_on": ["/b"]}, {"path": "/b", "depends_on": ["/a"]}, {"path": "/c"}]}
    assert campaigns.order(c) == (["/c"], {"/a", "/b"})
    assert campaigns.hold_of(c, "/a", {})["ask"] is True


def gate_data():
    d = campaigns.create({"campaigns": []}, "proto-v2", "Protocol v2")
    campaigns.add(d, "proto-v2", "/w/api")
    campaigns.add(d, "proto-v2", "/w/sdk", ["/w/api"])
    return d


def srow(path, name, state="opened"):
    return {"path": path, "name": name, "mr": {"state": state, "ref": "!1"}, "next": {"step": "merge", "owner": "greenlight"}}


def test_campaign_member_merge_waits_on_its_upstream(home):
    d = gate_data()
    rows = [{"path": "/w/sdk", "name": "sdk"}, {"path": "/w/api", "name": "api"}]
    campaigns.annotate(rows, d, [srow("/w/api", "api")])
    assert rows[0]["_campaign"] == {"hold": "waiting on api to merge first (campaign Protocol v2)", "ask": False, "waiting_on": ["api"]}
    assert "_campaign" not in rows[1]
    w = ws("gitlab", path="/w/sdk", _campaign=rows[0]["_campaign"])
    with mock.patch.object(audit, "merge_verdict", side_effect=AssertionError("a held merge is never audited")):
        e = greenlight.evaluate(w, mr(), None)
    assert (e["step"], e["owner"], e.get("cmd")) == ("merge", "dependency", None) and "waiting on api" in e["action"]
    assert lifestage.place({"next": e, "mr": {"ref": "!5"}})["blocker"] == "dependency"
    # an earlier step still runs: the hold is only on the merge
    assert greenlight.evaluate(w, mr(has_conflicts=True), None)["step"] == "no_conflicts"


def test_upstream_merge_releases_the_gate_and_is_remembered(home):
    d = gate_data()
    rows = [{"path": "/w/sdk", "name": "sdk"}]
    campaigns.annotate(rows, d, [srow("/w/api", "api", "merged")])
    assert "_campaign" not in rows[0]
    now = [srow("/w/api", "api", "merged"), srow("/w/sdk", "sdk")]
    newly = campaigns.rollup(now, d)
    assert newly == {"proto-v2": ["/w/api"]}
    assert now[1]["campaign"] == {"id": "proto-v2", "title": "Protocol v2", "members": 2, "merged": 1, "position": 2,
                                  "hold": None, "ask": False}
    campaigns.update(lambda x: x["campaigns"].extend(d["campaigns"]))
    campaigns.update(lambda x: campaigns.mark_merged(x, newly, now=7))
    assert campaigns.load()["campaigns"][0]["merged"] == {"/w/api": 7}
    # cleanup removed api's workspace: the remembered merge still releases sdk
    rows = [{"path": "/w/sdk", "name": "sdk"}]
    campaigns.annotate(rows, campaigns.load(), [])
    assert "_campaign" not in rows[0]
    assert campaigns.rollup([srow("/w/sdk", "sdk")], campaigns.load()) == {}


def test_a_closed_upstream_asks_the_user(home):
    d = gate_data()
    rows = [{"path": "/w/sdk", "name": "sdk"}]
    campaigns.annotate(rows, d, [srow("/w/api", "api", "closed")])
    assert rows[0]["_campaign"]["ask"] and "closed without merging" in rows[0]["_campaign"]["hold"]
    e = greenlight.evaluate(ws("gitlab", path="/w/sdk", _campaign=rows[0]["_campaign"]), mr(), None)
    assert (e["step"], e["owner"]) == ("merge", "me")


def test_orchestrate_never_runs_a_merge_a_campaign_holds(home):
    merge = ["glab", "mr", "merge", "5", "-R", "octo/app", "--yes"]
    r = {"id": "id-s", "name": "sdk", "path": "/nonexistent", "branch": "sdk", "project": "octo/app", "forge": "gitlab",
         "goal": "Merge !5: sdk", "comment": "", "agent": {"state": "none"},
         "next": {"step": "merge", "owner": "greenlight", "action": "merge", "cmd": merge},
         "mr": {"iid": 5, "ref": "!5", "sha": "c0ffee", "state": "opened", "target_branch": "main"},
         "campaign": {"id": "proto-v2", "hold": "waiting on api to merge first"}}
    acts = orchestrate.plan([r], {}, judge=False)
    assert not [a for a in acts if a["do"] == "cmd"] and any("campaign proto-v2" in a.get("why", "") for a in acts)


def test_a_campaign_command_takes_a_path_relative_to_the_shell(home, tmp_path, monkeypatch, capsys):
    for d in ("api", "web"):
        (tmp_path / d).mkdir()
    monkeypatch.chdir(tmp_path / "api")
    api, web = os.path.abspath("."), os.path.abspath("../web")
    assert campaigns.main(["create", "rel"]) == campaigns.main(["add", "rel", "."]) == 0
    assert campaigns.main(["add", "rel", "../web", "--depends-on", "."]) == 0
    assert "there is no folder" not in capsys.readouterr().err
    assert [(m["path"], m["depends_on"]) for m in campaigns.load()["campaigns"][0]["members"]] == [(api, []), (web, [api])]
    assert campaigns.main(["add", "rel", "../wbe"]) == 0 and "there is no folder" in capsys.readouterr().err
    assert campaigns.main(["remove", "rel", "../web"]) == 0 and web not in str(campaigns.load())


def test_campaign_cli_round_trip(home, capsys):
    assert campaigns.main(["create", "proto-v2", "--title", "Protocol v2"]) == 0
    assert campaigns.main(["add", "proto-v2", "/w/api"]) == 0
    assert campaigns.main(["add", "proto-v2", "/w/sdk", "--depends-on", "/w/api"]) == 0
    assert campaigns.main(["add", "proto-v2", "/w/x", "--depends-on", "/w/nope"]) == 2
    (home / "last.json").write_text(json.dumps({"rows": [srow("/w/api", "api"), srow("/w/sdk", "sdk")]}))
    capsys.readouterr()
    assert campaigns.main(["status", "proto-v2", "--json"]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st[0]["merged"] == 0 and st[0]["total"] == 2
    assert [(m["name"], m["depends_on"], bool(m["hold"])) for m in st[0]["members"]] == [("api", [], False), ("sdk", ["api"], True)]
    assert campaigns.main(["status"]) == 0 and "holding: waiting on api" in capsys.readouterr().out
    assert campaigns.main(["list", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == [{"id": "proto-v2", "title": "Protocol v2", "merged": 0, "total": 2}]
    assert campaigns.main(["status", "nope"]) == 2
    assert campaigns.main(["remove", "proto-v2", "/w/sdk"]) == 0 and campaigns.main(["remove", "proto-v2"]) == 0
    assert campaigns.load() == {"campaigns": []}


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


# --- edge cases: un-stacking, cross-forge isolation, cascade briefs, campaign persistence & live merge guards --------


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


def test_campaigns_duplicate_dangling_and_unnormalized_edge_cases(home):
    dup = {"id": "c1", "title": "C1", "members": [{"path": "/w/a"}, {"path": "/w/b", "depends_on": ["/w/a", "/w/a"]}],
           "merged": {"/w/a/": 1}}
    assert campaigns.order(dup) == (["/w/a", "/w/b"], set())
    assert campaigns.merged_of(dup, {}) == {"/w/a"}
    assert campaigns.hold_of(dup, "/w/b", {}) is None
    dangling = {"id": "c2", "title": "C2", "members": [{"path": "/w/b", "depends_on": ["/w/ghost"]}], "merged": {}}
    h = campaigns.hold_of(dangling, "/w/b", {})
    assert h and h["ask"] is True and "isn't in campaign" in h["hold"]


def test_campaigns_multi_campaign_rollup_prefers_holding_campaign(home):
    d = campaigns.create({"campaigns": []}, "camp-hold", "Holding")
    campaigns.add(d, "camp-hold", "/w/api")
    campaigns.add(d, "camp-hold", "/w/sdk", ["/w/api"])
    campaigns.create(d, "camp-free", "Free")
    campaigns.add(d, "camp-free", "/w/sdk")
    rows = [{"path": "/w/sdk", "name": "sdk", "mr": {"state": "opened"}}, {"path": "", "name": "empty"}]
    prev = [srow("/w/api", "api", "opened"), srow("/w/sdk", "sdk", "opened")]
    campaigns.annotate(rows, d, prev)
    campaigns.rollup(rows, d, prev)
    assert rows[0]["campaign"]["id"] == "camp-hold" and rows[0]["campaign"]["hold"]
    assert "campaign" not in rows[1]


def test_campaigns_remember_merged_and_closed_across_cleanup(home):
    d = gate_data()
    campaigns.update(lambda x: x["campaigns"].extend(d["campaigns"]))
    # If api was merged in prev_rows and cleanup removed it before the next scan, rollup still records it
    newly = campaigns.rollup([srow("/w/sdk", "sdk")], campaigns.load(), [srow("/w/api", "api", "merged"), srow("/w/sdk", "sdk")])
    assert newly == {"proto-v2": ["/w/api"]}
    # Closed upstream remembered across cleanup, and cleared if reopened
    d2 = gate_data()
    campaigns.sync_closed(d2, [srow("/w/api", "api", "closed"), srow("/w/sdk", "sdk")], now=10)
    assert d2["campaigns"][0]["closed"] == {"/w/api": 10}
    h = campaigns.hold_of(d2["campaigns"][0], "/w/sdk", {})  # api workspace gone after cleanup
    assert h and h["ask"] is True and "closed without merging" in h["hold"]
    st = campaigns.status(d2, [srow("/w/sdk", "sdk")], "proto-v2")[0]
    assert st["members"][0]["state"] == "closed"
    campaigns.sync_closed(d2, [srow("/w/api", "api", "opened"), srow("/w/sdk", "sdk")], now=20)
    assert d2["campaigns"][0]["closed"] == {}
    # cleanup helper persists merged / closed state directly
    cleanup._record_campaign_cleanup({"path": "/w/api", "reason": "MR !1 closed"})
    assert "/w/api" in campaigns.load()["campaigns"][0]["closed"]
    cleanup._record_campaign_cleanup({"path": "/w/api", "reason": "MR !1 merged"})
    loaded = campaigns.load()["campaigns"][0]
    assert "/w/api" in loaded["merged"] and "/w/api" not in loaded.get("closed", {})


def test_live_campaign_hold_blocks_guard_merge_and_dash_auto_merge(home):
    d = gate_data()
    campaigns.update(lambda x: x["campaigns"].extend(d["campaigns"]))
    merge = ["glab", "mr", "merge", "5", "-R", "octo/app", "--yes"]
    r = {"id": "id-s", "name": "sdk", "path": "/w/sdk", "branch": "sdk", "project": "octo/app", "forge": "gitlab",
         "goal": "Merge !5: sdk", "comment": "", "mr": {"iid": 5, "sha": "c0ffee", "state": "opened", "target_branch": "main"},
         "next": {"step": "merge", "owner": "greenlight", "action": "merge", "cmd": merge}}
    cmd, why = orchestrate.guard_merge(r, merge, peers=[srow("/w/api", "api", "opened"), r])
    assert cmd is None and "campaign hold" in why
    (home / "last.json").write_text(json.dumps({"rows": [srow("/w/api", "api", "opened"), r]}))
    with mock.patch.object(dash, "moves", return_value=[{"kind": "merge", "auto": True}]), \
            mock.patch.object(dash, "_live_goal_guard", return_value=None):
        res = dash.tree_merge("/w/sdk", automatic=True)
    assert "campaign hold" in res.get("error", "")
    # dash._advice_me handles cascade phases deterministically
    assert "cycle" in dash._advice_me({"next": {"step": "no_conflicts", "cascade": "cycle", "action": ""}})
    assert "approvals" in dash._advice_me({"next": {"step": "no_conflicts", "cascade": "rebase", "action": ""}})
    assert "retarget" in dash._advice_me({"next": {"step": "no_conflicts", "cascade": "retarget", "action": ""}})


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
