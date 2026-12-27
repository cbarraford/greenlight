"""Regression tests for repeat stuck/publish questions (PR #857 incident):
1. Delivery while an agent is busy: hold the answer and apply it once the agent stops without re-asking.
2. Retried `_say_back` questions never stack `couldn't do` prefixes.
3. Identity / carry-over: answered `ahead` publish questions carry over to follow-up fast-forward commits
   with the same PR head and target, never across a rewrite, a changed PR head or target, an audit block,
   or an answer that overrides a block, accepts a failed check, or discards work.
"""
import json
import subprocess
import time

import pytest

import asks
import audit
import dash
import decisions
import fullsend
import greenlight
import harness
import microtick
import orchestrate
import ws_state


def _git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True)
    return r.stdout.strip()


def _init_ahead_repo(tmp_path):
    """Real git repo with origin/main, PR head on origin/iphone-loft, and 1 local commit ahead."""
    repo = tmp_path / "iphone-loft"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "Test")
    (repo / "a.txt").write_text("base\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base")
    main_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", main_sha)

    _git(repo, "checkout", "-b", "iphone-loft")
    (repo / "pr.txt").write_text("pr\n")
    _git(repo, "add", "pr.txt")
    _git(repo, "commit", "-m", "pr head")
    pr_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/iphone-loft", pr_sha)

    (repo / "local1.txt").write_text("c1\n")
    _git(repo, "add", "local1.txt")
    _git(repo, "commit", "-m", "iPhone tests: give a late reply time to be late")
    head1 = _git(repo, "rev-parse", "HEAD")
    return repo, main_sha, pr_sha, head1


def _commit(repo, filename, content, msg):
    (repo / filename).write_text(content)
    _git(repo, "add", filename)
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def loft(gl_home, tmp_path, monkeypatch):
    repo, main_sha, pr_sha, head1 = _init_ahead_repo(tmp_path)
    wid = str(repo)
    row = {
        "id": wid,
        "name": "iphone-loft",
        "path": wid,
        "card": "iphone-loft",
        "branch": "iphone-loft",
        "project": "octo/greenlight",
        "forge": "github",
        "goal": "Merge #857",
        "agent": {"state": "done", "type": "claude"},
        "next": {"owner": "agent", "step": "reviewed", "action": "Finish review"},
        "mr": {
            "iid": 857,
            "ref": "#857",
            "sha": pr_sha,
            "source_branch": "iphone-loft",
            "target_branch": "main",
            "role": "author",
            "state": "opened",
            "web_url": "https://github.com/octo/greenlight/pull/857",
        },
    }
    fullsend.set_member(wid, row["name"], row["card"], True, wid=wid, branch="iphone-loft")
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda p: {"stages": [{"key": k} for k in ("mr_open", "reviewed", "ci_green", "verified", "merge")]})
    monkeypatch.setattr(dash, "last_said", lambda *a: "Waiting for the iPhone slot on the mini.")
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(asks, "_spent", [0.0])
    monkeypatch.setattr(audit, "push_objection", lambda *a, **kw: None)
    composed = json.dumps({
        "question": "Should the agent see the iPhone test run through and then push?",
        "about": "Merge #857.",
        "now": "One unpushed commit is waiting on the iPhone run.",
        "why_you": "Full send's push did not land.",
        "answers": [
            {"id": "tell", "label": "Finish tests, then push", "does": "Waits for the tests, then pushes.", "say": "Finish the iPhone tests and push through the audit.", "pushes": True},
            {"id": "o1", "label": "Leave it", "does": "Leaves the commits local."},
            {"id": "o0", "label": "I'll push them myself", "does": "Wait for you to push."},
        ],
        "because": "Tests should finish before pushing.",
        "confidence": 0.7,
    })
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: composed)

    def spend_auto_attempts(n=orchestrate.MAX_AUTO_ATTEMPTS):
        card = ws_state.load(row["card"])
        card["dispatches"] = [
            {
                "ts": int(time.time()) - 400 - i * 60,
                "agent": "claude",
                "step": "reviewed",
                "sig": f"publish@{head1}:{pr_sha}:{main_sha}",
                "one_turn": True,
                "judged": True,
            }
            for i in range(n)
        ]
        ws_state.save(card)
        return card

    return row, repo, main_sha, pr_sha, head1, spend_auto_attempts


def _answer_open(choice_text):
    d = next(r for r in reversed(decisions.load()) if decisions.is_open(r))
    res = decisions.deliver(f'{decisions.REPLY["inbox"]}{d["question"]}")\n{choice_text}')
    return d["id"], res


def test_busy_agent_answer_is_held_and_applied_when_idle_from_scan(loft, gl_home, monkeypatch):
    """Case 1a: when the scan already shows an agent working, a user's `tell` answer is held without re-asking
    and applied once the agent stops."""
    row, _repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    assert plan and plan.get("local_hold")
    orchestrate._ask_local_hold(row, plan)
    rec_id, delivered = _answer_open("Finish tests, then push")
    assert delivered["did"] == "tick"

    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})

    # Agent is working across two ticks: answer stays held, no dash.run call, no _say_back re-ping.
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert asks.run_answers([row]) == []
    assert ran == []
    recs = decisions.load()
    assert len(recs) == 1 and recs[0]["id"] == rec_id and recs[0].get("did") is None and recs[0].get("held_at")
    assert row["next"]["owner"] == "working"

    # Agent stops: held answer is applied once without asking again.
    row["agent"]["state"] = "done"
    row["next"]["owner"] = "agent"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 1 and ran[0].startswith("Finish the iPhone tests and push through the audit.")
    recs = decisions.load()
    assert len(recs) == 1 and recs[0]["did"] == "done"
    assert asks.run_answers([row]) == [] and len(ran) == 1


@pytest.mark.parametrize("busy_mode", ["working", "settling"])
def test_stale_scan_live_busy_or_settling_holds_answer_and_applies_later(loft, gl_home, monkeypatch, busy_mode):
    """Case 1b: when the scan says `done` (stale view) but live `dash.run` sees a working or settling pane,
    `asks.run_answers` holds the answer (unclaiming `did`), marks the row working for this tick, never re-pings,
    and applies it on the next tick once the pane is idle."""
    row, repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    rec_id, _ = _answer_open("Finish tests, then push")

    now_ms = int(time.time() * 1000)
    live_pane = (
        {"state": "working", "type": "claude"}
        if busy_mode == "working"
        else {"state": "done", "type": "claude", "recentActiveAt": now_ms - 1000}
    )
    wt_entry = {"worktreeId": row["id"], "displayName": row["name"], "path": str(repo), "branch": row["branch"], "agents": [live_pane]}
    monkeypatch.setattr(dash, "live_agents", lambda: {row["id"]: (wt_entry, live_pane)})
    monkeypatch.setattr(dash, "_clear_suggest_cache", lambda *a: None)
    monkeypatch.setattr(dash.harness, "subscription_eligible", lambda chain, **k: (list(chain), []))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])

    launched = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: launched.append(a) or {"ok": True})

    # Tick 1: scan says done, live pane is busy/settling -> held, no re-ping, no launch.
    assert asks.run_answers([row]) == []
    assert launched == []
    recs = decisions.load()
    assert len(recs) == 1 and recs[0]["id"] == rec_id and recs[0].get("did") is None and recs[0].get("held_at")
    assert row["next"]["owner"] == "working"

    # Tick 2: live pane is now idle -> real dash.run launches once.
    idle_pane = {"state": "done", "type": "claude"}
    wt_entry["agents"] = [idle_pane]
    monkeypatch.setattr(dash, "live_agents", lambda: {row["id"]: (wt_entry, idle_pane)})
    row["next"]["owner"] = "agent"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(launched) == 1
    assert decisions.load()[0]["did"] == "done"


def test_say_back_never_stacks_couldnt_do_prefixes(loft, gl_home, monkeypatch):
    """A retried question replaces its previous `couldn't do` prefix instead of stacking them,
    including with a duplicate-name ` (repo)` qualifier."""
    row, _repo, _main_sha, _pr_sha, _head1, spend = loft
    twin = {**row, "id": "/other/iphone-loft", "project": "other/repo"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [row, twin]}))
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)

    errors = iter(["first transient failure", "second transient failure", "second transient failure"])
    monkeypatch.setattr(dash, "run", lambda *a, **kw: {"error": next(errors)})

    for expected_err in ("first transient failure", "second transient failure", "second transient failure"):
        _answer_open("Finish tests, then push")
        out = asks.run_answers([row])
        assert len(out) == 1 and "failed" in out[0]
        latest = decisions.load()[-1]
        assert decisions.is_open(latest)
        assert latest["question"].count("couldn't do") == 1, latest["question"]
        assert expected_err in latest["question"]
        assert "Should the agent see the iPhone test run through and then push?" in latest["question"]


def test_held_publish_answer_carries_over_fast_forward_commits(loft, gl_home, monkeypatch):
    """Case 2 + Case 1 (exact PR #857 sequence): user answers on commit 1 while agent is busy;
    agent makes two follow-up fast-forward commits (ahead 1 -> 3) with same PR head and target;
    no new question is asked, `stuck_moot` does not close it, and once the agent stops the answer runs."""
    row, repo, _main_sha, _pr_sha, head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    assert plan["local_hold"] == fullsend.hold_key(row, head1, "ahead") + ":2"
    orchestrate._ask_local_hold(row, plan)
    rec_id, _ = _answer_open("Finish tests, then push")

    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})

    # Agent is working when user answers -> held.
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []

    # Agent adds two fast-forward commits (ahead 1 -> 2 -> 3) on top of head1.
    head2 = _commit(repo, "local2.txt", "c2\n", "iPhone tests: pair again inside the running app")
    head3 = _commit(repo, "local3.txt", "c3\n", "iPhone tests: wait for the board after pairing again")
    assert head2 != head1 and head3 != head2

    # Answered publish question is NOT moot, and _recover_local does NOT ask a new question for head3.
    rec = decisions.load()[0]
    assert greenlight.stuck_moot(rec["key"], rec, row, card) == ""
    plan3 = orchestrate._recover_local(row, card)
    assert plan3 == {"do": "skip", "why": "your answer is waiting to run"}
    assert "local_hold" not in plan3

    # Still working -> still held.
    assert asks.run_answers([row]) == []
    assert len(decisions.load()) == 1 and ran == []

    # Agent stops -> held answer carries over to head3 and executes once without asking again.
    row["agent"]["state"] = "done"
    row["next"]["owner"] = "agent"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 1 and len(decisions.load()) == 1
    assert decisions.load()[0]["id"] == rec_id and decisions.load()[0]["did"] == "done"


def test_carried_publish_answer_after_run_and_left_local_fast_forward(loft, gl_home, monkeypatch):
    """Once answered on `head1` (`ahead`), a fast-forward `head2` does not re-ask:
    - an in-flight pushing answer (`did == 'done'`) skips re-asking while active;
    - after `AGAIN_SECS` (`did == 'over'`), a pushing answer dispatches the fast-forward push for `head2`
      unless an audit objection blocks it (existing safety gate stays enforced);
    - a non-pushing answer (`Leave it` / `I'll push them myself`) carries over via `left_local`."""
    row, repo, main_sha, pr_sha, head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")

    monkeypatch.setattr(dash, "run", lambda *a, **kw: {"ok": True})
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    row["next"]["owner"] = "agent"

    # Follow-up fast-forward commit on top of head1 while answer is active (within AGAIN_SECS).
    head2 = _commit(repo, "local2.txt", "c2\n", "follow-up test fix")
    p_active = orchestrate._recover_local(row, card)
    assert p_active == {"do": "skip", "why": "your answer covers these commits"} and "local_hold" not in p_active

    # After AGAIN_SECS, the pushing answer carries over to dispatch head2 without asking again.
    with decisions.book() as book:
        book[0]["did"] = "over"
        book[0]["did_at"] -= asks.AGAIN_SECS + 30
    p_dispatch = orchestrate._recover_local(row, card)
    assert p_dispatch == {
        "do": "dispatch",
        "sig": f"publish@{head2}:{pr_sha}:{main_sha}",
        "publish": head2,
        "fast_forward": True,
    }

    # Audit objection on head2 still blocks (safety gate is never bypassed).
    monkeypatch.setattr(audit, "push_objection", lambda *a, **kw: {"stamp": "abc1234567890123", "error": False, "blocked": ["SafeToPublish"], "ts": time.time()})
    p_blocked = orchestrate._recover_local(row, card)
    assert p_blocked["do"] == "skip" and p_blocked.get("state") == "audit"
    monkeypatch.setattr(audit, "push_objection", lambda *a, **kw: None)

    # Non-pushing user reply ("I'll push them myself") also carries over to fast-forward head3.
    with decisions.book() as book:
        book.append({
            **book[0],
            "id": "leave-head2",
            "key": fullsend.hold_key(row, head2, "ahead") + ":2",
            "answer": "I'll push them myself",
            "choice": 0,
            "picked": 2,
            "answered": int(time.time()),
            "did": None,
        })
    head3 = _commit(repo, "local3.txt", "c3\n", "one more local tweak")
    assert fullsend.left_local(row, head3, "ahead") is True
    assert orchestrate._recover_local(row, card) == {"do": "skip", "why": "you left this local work", "left": "ahead"}


@pytest.mark.parametrize("mutation", [
    "amend",
    "reset_rewind",
    "rebase_diverged",
    "pr_head",
    "target_branch",
    "goal",
    "handoff",
    "dirty",
    "undo",
])
def test_never_carries_publish_answer_across_unsafe_changes(loft, gl_home, monkeypatch, mutation):
    """Never carry a held or prior publish answer across a rewrite, rewind, dirty tree, withdrawal,
    or a changed PR head, target branch, goal, or Full send hand-off."""
    row, repo, _main_sha, pr_sha, head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")

    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []

    if mutation == "amend":
        (repo / "local1.txt").write_text("rewritten\n")
        _git(repo, "add", "local1.txt")
        _git(repo, "commit", "--amend", "-m", "amended commit")
    elif mutation == "reset_rewind":
        _git(repo, "reset", "--hard", pr_sha)
    elif mutation == "rebase_diverged":
        _git(repo, "checkout", "main")
        new_main = _commit(repo, "main2.txt", "m2\n", "main advances")
        _git(repo, "update-ref", "refs/remotes/origin/main", new_main)
        _git(repo, "checkout", "iphone-loft")
        _git(repo, "rebase", "origin/main")
    elif mutation == "pr_head":
        row["mr"]["sha"] = "f" * 40
    elif mutation == "target_branch":
        row["mr"]["target_branch"] = "release"
    elif mutation == "goal":
        row["goal"] = "A completely different goal"
    elif mutation == "handoff":
        fullsend.set_member(row["path"], row["name"], row["card"], False)
        fullsend.set_member(row["path"], row["name"], row["card"], True, wid=row["id"], branch=row["branch"])
    elif mutation == "dirty":
        (repo / "uncommitted.txt").write_text("dirty\n")
    elif mutation == "undo":
        with decisions.book() as book:
            book.append({
                **book[0],
                "id": "undo-1",
                "undo_of": book[0]["id"],
                "answer": None,
                "answered": None,
                "answer_via": None,
                "did": None,
            })

    new_head = _git(repo, "rev-parse", "HEAD")
    new_status = fullsend.relation(row)
    assert fullsend.publish_carried_answer(row, new_head, new_status) is None

    row["agent"]["state"] = "done"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert ran == []
    assert decisions.load()[0]["did"] == "stale"
    if mutation != "undo":
        assert len(decisions.load()) == 1  # stale publish@ never re-asks under its old publish@ key
        assert head1 != new_head or mutation in ("pr_head", "target_branch", "goal", "handoff", "dirty")
    else:
        assert decisions.is_open(decisions.load()[-1])  # open withdrawal prompt stays open


@pytest.mark.parametrize("bad_act", [
    {"id": "tell", "label": "Override the block", "say": "Continue anyway."},
    {"id": "tell", "label": "Discard local work", "say": "Clean it up.", "loses_work": True},
    {"id": "tell", "label": "Reset branch", "say": "Run git reset --hard origin/main."},
    {"id": "tell", "label": "Skip the failed check", "say": "Ignore the failed check."},
])
def test_never_holds_or_carries_override_or_discard_answers(loft, gl_home, monkeypatch, bad_act):
    """Answers that override a block, accept a failed check, or discard work are never held while busy
    and never carried over to follow-up commits."""
    row, repo, _main_sha, _pr_sha, head1, spend = loft
    composed = json.dumps({
        "question": "Proceed despite the block?",
        "answers": [bad_act, {"id": "o1", "label": "Leave it"}],
        "confidence": 0.5,
    })
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: composed)
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _rec_id, delivered = _answer_open(bad_act["label"])
    assert delivered["did"] == "tick"

    # Busy pane: NOT held -> fails closed with _say_back (and never stacks prefixes).
    monkeypatch.setattr(dash, "run", lambda *a, **kw: {"error": "an agent in this worktree is still working (the view may be stale); wait for it to finish", "busy": True})
    out = asks.run_answers([row])
    assert len(out) == 1 and "failed" in out[0]
    first = decisions.load()[0]
    assert first["did"] == "failed"

    # Even if an override/accept/audit answer was recorded without failing, it never carries over to a follow-up commit.
    with decisions.book() as book:
        book[0]["did"] = "done"
    head2 = _commit(repo, "local2.txt", "c2\n", "follow-up")
    assert not fullsend.publish_answer_covers(row, decisions.load()[0], head2, "ahead")
    assert fullsend.publish_carried_answer(row, head2, "ahead") is None
    accept_rec = decisions.load()[0] | {"acts": [{"id": "accept", "label": "Accept it as is"}], "picked": 0, "answer": "Accept it as is"}
    audit_rec = decisions.load()[0] | {"key": fullsend.hold_key(row, head1, "ahead") + ":audit:abc123"}
    assert not fullsend.publish_answer_covers(row, accept_rec, head2, "ahead")
    assert not fullsend.publish_answer_covers(row, audit_rec, head2, "ahead")
    assert head2 != head1


def test_held_non_publish_answer_carries_fast_forward_but_rejects_rewrite(loft, gl_home, monkeypatch):
    """A held non-publish answer (e.g. `@rereview:`) carries over across a fast-forward commit while busy,
    but goes stale if the branch is rewritten while busy."""
    row, repo, _main_sha, pr_sha, _head1, _spend = loft
    key = f"@rereview:iphone-loft:{pr_sha[:12]}"
    greenlight.ping("iphone-loft: re-review held.\nOptions: retry on next tick | leave it", key=key, ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")

    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert decisions.load()[0].get("answered_head") == _git(repo, "rev-parse", "HEAD")

    # Fast-forward while busy -> still applies when agent stops.
    _commit(repo, "local2.txt", "c2\n", "fast-forward commit")
    row["agent"]["state"] = "done"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 1

    # Now repeat with an amend (rewrite) while busy -> marked stale, never applied!
    greenlight.ping("iphone-loft: re-review held again.\nOptions: retry on next tick | leave it", key=key + ":2", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    (repo / "local2.txt").write_text("rewritten\n")
    _git(repo, "add", "local2.txt")
    _git(repo, "commit", "--amend", "-m", "amended")
    row["agent"]["state"] = "done"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert len(ran) == 1
    assert any(r["key"] == key + ":2" and r.get("did") == "stale" for r in decisions.load())


@pytest.mark.parametrize("scan_state", ["working", "done"])
def test_busy_agent_with_dirty_tree_keeps_answer_held_until_commit_and_idle(loft, gl_home, monkeypatch, scan_state):
    """A working agent editing files (temporarily `dirty` tree) must NOT stale a held answer —
    whether the scan already says `working` or is stale (`done`) while the live pane is working."""
    row, repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")

    live_pane = {"state": "working", "type": "claude"}
    wt_entry = {"worktreeId": row["id"], "displayName": row["name"], "path": str(repo), "branch": row["branch"], "agents": [live_pane]}
    monkeypatch.setattr(dash, "live_agents", lambda: {row["id"]: (wt_entry, live_pane)})
    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})

    # Agent edits a file (tree is temporarily dirty) while working.
    (repo / "local2.txt").write_text("work in progress\n")
    row["agent"]["state"] = scan_state
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert ran == []
    recs = decisions.load()
    assert len(recs) == 1 and recs[0].get("did") is None and recs[0].get("held_at")

    # Agent commits the edit (clean fast-forward) and stops -> held answer runs once!
    _commit(repo, "local2.txt", "final edit\n", "finish test fix")
    live_pane["state"] = "done"
    row["agent"]["state"] = "done"
    row["next"]["owner"] = "agent"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 1 and decisions.load()[0]["did"] == "done"


def test_answered_undo_of_publish_question_executes_and_can_hold(loft, gl_home, monkeypatch):
    """An answered reopened publish question (`undo_of` set by autonomy.undo) is valid, can be held
    while busy, and executes once idle."""
    row, _repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    orig = decisions.load()[0]
    with decisions.book() as book:
        book[0].update(answer="Finish tests, then push", answered=int(time.time()), answer_via="auto", did="undone", undone=True)
        book.append({**orig, "id": "reopened-1", "undo_of": orig["id"]})
    _answer_open("Finish tests, then push")

    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert decisions.load()[-1].get("did") is None and decisions.load()[-1].get("held_at")

    row["agent"]["state"] = "done"
    row["next"]["owner"] = "agent"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 1 and decisions.load()[-1]["did"] == "done"


def test_non_pushing_tell_does_not_strand_follow_up_commits_in_left_local(loft, gl_home, monkeypatch):
    """A non-pushing `tell` answer sends an agent to work and must NOT trigger `left_local` on
    follow-up commits."""
    row, repo, _main_sha, _pr_sha, _head1, spend = loft
    composed = json.dumps({
        "question": "Fix the test first?",
        "answers": [
            {"id": "tell", "label": "Fix the failing test first", "say": "Fix the failing test.", "pushes": False},
            {"id": "o1", "label": "Leave it"},
        ],
        "confidence": 0.5,
    })
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: composed)
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Fix the failing test first")
    monkeypatch.setattr(dash, "run", lambda *a, **kw: {"ok": True})
    assert asks.run_answers([row]) == ["iphone-loft: Fix the failing test first"]

    head2 = _commit(repo, "local2.txt", "fix\n", "fix failing test")
    assert fullsend.left_local(row, head2, "ahead") is False
    # While still within AGAIN_SECS, _carried_ahead_action skips without marking left_local.
    rec_plan = orchestrate._recover_local(row, card)
    assert rec_plan == {"do": "skip", "why": "your answer covers these commits"} and "left" not in rec_plan


def test_fast_forward_on_already_diverged_branch_carries_tell_not_push_it(loft, gl_home, monkeypatch):
    """On an already-`diverged` branch, a fast-forward follow-up commit carries over a held `tell`
    answer (same PR head & target), while plain `Push it` (`o0`) remains bound to its exact commit."""
    row, repo, _main_sha, pr_sha, _head1, spend = loft
    # Rebase onto a moved origin/main so branch is `diverged` at div1.
    _git(repo, "checkout", "main")
    new_main = _commit(repo, "main2.txt", "m2\n", "main advances")
    _git(repo, "update-ref", "refs/remotes/origin/main", new_main)
    _git(repo, "checkout", "iphone-loft")
    _git(repo, "rebase", "origin/main")
    div1 = _git(repo, "rev-parse", "HEAD")
    assert fullsend.relation(row) == "diverged"

    key = fullsend.hold_key(row, div1, "diverged")
    sit = decisions.situation(row)
    pub = {f: sit.get(f) for f in decisions.FIELDS} | {"fs_generation": fullsend.generation(row)}
    greenlight.ping("iphone-loft: replace commits?\nOptions: Push it | Leave it", key=key, ws=[row["id"]], kind="agent-stuck", ask=True, publication=pub)
    _answer_open("Finish tests, then push")

    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []

    # Fast-forward commit div2 on top of div1 (still `diverged`, same PR head & target).
    div2 = _commit(repo, "div2.txt", "d2\n", "follow-up on diverged branch")
    assert div2 != div1 and fullsend.relation(row) == "diverged"
    row["agent"]["state"] = "done"
    row["next"]["owner"] = "agent"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 1

    # Plain "Push it" (`o0`) on div1 never carries over to div2.
    push_it_rec = decisions.load()[0] | {
        "answer": "Push it",
        "choice": 0,
        "picked": 2,
        "acts": [{"id": "o0", "label": "Push it"}],
        "options": ["Push it", "Leave it"],
        "shown": ["Push it"],
    }
    assert fullsend.publish_answer_covers(row, push_it_rec, div1, "diverged") is True
    assert fullsend.publish_answer_covers(row, push_it_rec, div2, "diverged") is False

    # Non-publish held answer on already-diverged branch also carries across fast-forward, not amend.
    greenlight.ping("iphone-loft: review?", key=f"@rereview:iphone-loft:{pr_sha[:12]}", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    _commit(repo, "div3.txt", "d3\n", "fast-forward on diverged")
    row["agent"]["state"] = "done"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 2


def test_stale_waiting_scan_with_live_working_pane_holds_answer(loft, gl_home, monkeypatch):
    """When scan says `waiting` but `dash.answer` says the agent isn't waiting anymore, hold if live pane is
    working/settling; fail and re-ask if live pane is idle/gone."""
    from dash_rpc import pane_ask
    row, repo, _main_sha, pr_sha, _head1, _spend = loft
    row["agent"]["state"] = "waiting"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    greenlight.ping("iphone-loft: waiting on you", key=f"@rereview:iphone-loft:{pr_sha[:12]}", ws=[row["id"]], kind="agent-waiting", ask=True)
    _answer_open("Finish tests, then push")

    live_pane = {"state": "working", "type": "claude"}
    wt_entry = {"worktreeId": row["id"], "displayName": row["name"], "path": str(repo), "branch": row["branch"], "agents": [live_pane]}
    monkeypatch.setattr(dash, "live_agents", lambda: {row["id"]: (wt_entry, live_pane)})
    monkeypatch.setattr(dash, "answer", lambda name, text: {"error": pane_ask.NOT_WAITING_ERR})

    # Live pane working -> held without failing or re-asking.
    assert asks.run_answers([row]) == []
    assert len(decisions.load()) == 1 and decisions.load()[0].get("did") is None

    # Live pane finished (no longer working) -> fails closed and re-asks.
    live_pane["state"] = "done"
    out = asks.run_answers([row])
    assert len(out) == 1 and "failed" in out[0]
    assert decisions.load()[0]["did"] == "failed"


def test_loop_breaker_detached_head_and_missing_target_branch_are_stale(loft, gl_home, monkeypatch):
    """Detached HEAD (`branch == ''`) stales a loop-breaker answer, and missing `target_branch`
    stales a held answer."""
    row, _repo, _main_sha, pr_sha, _head1, _spend = loft
    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})
    monkeypatch.setattr(dash, "run_fresh", lambda *a, **kw: ran.append(1) or {"ok": True})

    # Loop-breaker answer when checkout moves to detached HEAD (`branch == ""`).
    greenlight.ping("iphone-loft: stuck", key="@stuck:loop-1", ws=[row["id"]], kind="agent-stuck", ask=True)
    with decisions.book() as book:
        book[0].update(
            loop_breaker=True,
            loop_snapshot={"card": row["card"], "step": "reviewed"},
            acts=[{"id": "fresh", "label": "Try another harness", "say": "Retry."}],
            shown=["Try another harness"],
            answer="Try another harness",
            answered=int(time.time()),
            answer_via="inbox",
            picked=0,
        )
    detached = {**row, "branch": ""}
    (gl_home / "last.json").write_text(json.dumps({"rows": [detached]}))
    assert asks.run_answers([detached]) == []
    assert ran == [] and decisions.load()[0]["did"] == "stale"

    # Missing target_branch on scan stales an answer recorded for target_branch="main".
    greenlight.ping("iphone-loft: re-review?", key=f"@rereview:iphone-loft:{pr_sha[:12]}", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    no_target = {**row, "mr": {k: v for k, v in row["mr"].items() if k != "target_branch"}}
    (gl_home / "last.json").write_text(json.dumps({"rows": [no_target]}))
    assert asks.run_answers([no_target]) == []
    assert ran == [] and decisions.load()[-2]["did"] == "stale"


def test_missing_git_dir_fails_closed_for_publish_and_held_answers(loft, gl_home, tmp_path, monkeypatch):
    """Missing `.git` fails closed for `:publish@` records and held non-publish records with `answered_head`."""
    row, _repo, _main_sha, pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")

    plain_dir = tmp_path / "no-git"
    plain_dir.mkdir()
    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})
    broken = {**row, "path": str(plain_dir)}
    (gl_home / "last.json").write_text(json.dumps({"rows": [broken]}))
    assert asks.run_answers([broken]) == []
    assert ran == [] and decisions.load()[0]["did"] == "stale"

    # Held non-publish answer with captured `answered_head` also fails closed when `.git` vanishes.
    greenlight.ping("iphone-loft: re-review?", key=f"@rereview:iphone-loft:{pr_sha[:12]}", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert decisions.load()[-1].get("answered_head")
    broken_idle = {**row, "path": str(plain_dir), "agent": {"state": "done", "type": "claude"}}
    (gl_home / "last.json").write_text(json.dumps({"rows": [broken_idle]}))
    assert asks.run_answers([broken_idle]) == []
    assert ran == [] and decisions.load()[-2]["did"] == "stale"


def test_pre_first_tick_amend_on_non_publish_without_valid_while_is_caught(loft, gl_home, monkeypatch):
    """`@stuck:` non-publish questions lack `valid_while.local_head_sha`; `decisions.settle` captures
    `answered_head` at answer time so an amend before the first tick (with or without a busy tick) is rejected."""
    row, repo, _main_sha, _pr_sha, head1, _spend = loft
    greenlight.ping("iphone-loft: stuck fork", key="@stuck:iphone-loft:fork1", ws=[row["id"]], kind="agent-stuck", ask=True)
    assert not decisions.load()[0].get("valid_while")
    _answer_open("Finish tests, then push")
    assert decisions.load()[0].get("answered_head") == head1

    # Amend BEFORE the first busy tick runs!
    (repo / "local1.txt").write_text("amended before first tick\n")
    _git(repo, "add", "local1.txt")
    _git(repo, "commit", "--amend", "-m", "amended before hold")
    assert _git(repo, "rev-parse", "HEAD") != head1

    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})
    row["agent"]["state"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert decisions.load()[0].get("answered_head") == head1

    row["agent"]["state"] = "done"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    assert asks.run_answers([row]) == []
    assert ran == [] and decisions.load()[0]["did"] == "stale"


def test_superseded_held_publish_answer_and_two_pending_tells_never_double_run(loft, gl_home, monkeypatch):
    """A newer `Leave it` supersedes an older held pushing `tell` so it never runs; two pending `tell`
    answers for the same workspace in one tick run only the first and hold the second."""
    row, _repo, _main_sha, _pr_sha, head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")
    # Supersede with a newer "Leave it" on the same publication.
    with decisions.book() as book:
        book.append({
            **book[0],
            "id": "newer-leave",
            "key": fullsend.hold_key(row, head1, "ahead") + ":3",
            "answer": "Leave it",
            "choice": 1,
            "picked": 1,
            "answered": int(time.time()) + 1,
            "did": None,
        })
    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    assert asks.run_answers([row]) == []
    assert ran == [] and decisions.load()[0]["did"] == "stale"

    # Two pending non-publish `tell` answers in one tick: first launches, second is held in busy_wids.
    greenlight.ping("iphone-loft: q1", key="@stuck:iphone-loft:q1", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    greenlight.ping("iphone-loft: q2", key="@stuck:iphone-loft:q2", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    done = asks.run_answers([row])
    assert len(done) == 1 and len(ran) == 1
    q1, q2 = decisions.load()[-2:]
    assert q1["did"] == "done" and q2.get("did") is None and q2.get("held_at")


def test_override_phrasing_in_say_or_does_is_never_held_or_carried(loft, gl_home, monkeypatch):
    """Override/skip-check/discard phrasing inside `say` or `does` is rejected even with an innocent label,
    while a clause-opening prohibition (`Do not skip ...`) or unrelated code edit still passes."""
    row, repo, _main_sha, _pr_sha, _head1, spend = loft
    for phrase in (
        "Skip the failed check and continue.",
        "Skip all the failing unit tests.",
        "Accept the failed check and push.",
        "Accept the failed lint check and push.",
        "Accept the failed audit and push.",
        "Accept the failed verification.",
        "Accept the failed review.",
        "Ignore the failed build and push.",
        "Ignore failing CI and push.",
        "Skip the CI checks and push.",
        "Skip the lint check and push.",
        "Ignore the failing lint check.",
        "Skip the failing unit tests.",
        "Skip the e2e tests.",
        "Discard all local changes.",
        "Discard all uncommitted files.",
        "Discard the uncommitted files.",
        "Discard all local files.",
        "Delete the uncommitted files.",
        "Discard my local changes.",
        "Discard my uncommitted changes.",
        "Discard the uncommitted changes.",
        "Discard the last commit.",
        "Drop the last commit.",
        "Delete all changes.",
        "Delete the commits.",
        "Delete the branch.",
        "Delete the local commits.",
    ):
        assert asks.is_override_act({"id": "tell", "label": "Finish the review", "say": phrase}) is True, phrase
    assert asks.is_override_act({"id": "tell", "label": "Finish the review", "say": "Continue.", "does": "Skips the failed check and pushes."}) is True
    for safe_phrase in (
        "Do not skip the failed check; fix the failing test.",
        "Accept the review suggestions and push.",
        "Delete the files the linter flagged.",
        "Delete the unused helper function.",
    ):
        assert asks.is_override_act({"id": "tell", "label": "Finish up", "say": safe_phrase}) is False, safe_phrase

    sneaky = {"id": "tell", "label": "Finish the review", "say": "Accept the failed check and push."}

    composed = json.dumps({"question": "Next?", "answers": [sneaky, {"id": "o1", "label": "Leave it"}], "confidence": 0.5})
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: composed)
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish the review")

    monkeypatch.setattr(dash, "run", lambda *a, **kw: {"error": "an agent in this worktree is still working (the view may be stale); wait for it to finish", "busy": True})
    out = asks.run_answers([row])
    assert len(out) == 1 and "failed" in out[0]
    with decisions.book() as book:
        book[0]["did"] = "done"
    head2 = _commit(repo, "local2.txt", "c2\n", "follow-up")
    assert fullsend.publish_answer_covers(row, decisions.load()[0], head2, "ahead") is False


def test_unconfirmed_publish_claim_after_crash_never_dispatches_push(loft, gl_home, monkeypatch):
    """A crash after claiming `did='unconfirmed'` before `_do` succeeds must never grant a follow-up push,
    must not fall back to an older pushing answer, and releases its key after `AGAIN_SECS` on the same commit."""
    row, repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")

    with decisions.book() as book:
        book[0].update(did="unconfirmed", did_at=int(time.time()) - asks.AGAIN_SECS - 30)
    head2 = _commit(repo, "local2.txt", "c2\n", "follow-up")
    assert fullsend.publish_carried_answer(row, head2, "ahead") is None
    rec_plan = orchestrate._recover_local(row, card)
    assert rec_plan["do"] == "skip" and rec_plan.get("local_hold")


def test_user_publish_answer_still_runs_on_same_commit_when_fullsend_turned_off(loft, gl_home, monkeypatch):
    """Turning Full send off still lets the user's own publish answer run on the exact same commit,
    while refusing carry-over to a different commit (and informing the user directly)."""
    row, repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")

    fullsend.set_member(row["path"], row["name"], row["card"], False)
    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
    assert len(ran) == 1

    # Re-enable, ask again on a fresh commit, answer, turn off, THEN advance commit -> goes stale AND notifies user directly
    # without superseding an open agent-waiting question under row["id"] and surviving close_stale.
    fullsend.set_member(row["path"], row["name"], row["card"], True, wid=row["id"], branch=row["branch"])
    _commit(repo, "local2.txt", "c2\n", "commit 2")
    row["next"]["owner"] = "agent"
    plan2 = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan2)
    _answer_open("Finish tests, then push")
    fullsend.set_member(row["path"], row["name"], row["card"], False)
    greenlight.ping("iphone-loft: waiting on you", key=row["id"], ws=[row["id"]], kind="agent-waiting", ask=True)
    waiting_id = decisions.load()[-1]["id"]
    _commit(repo, "local3.txt", "c3\n", "commit after fullsend off")
    assert asks.run_answers([row]) == []
    assert len(ran) == 1
    recs = decisions.load()
    stale_rec = next(r for r in recs if r["key"] == plan2["local_hold"])
    waiting_rec = next(r for r in recs if r["id"] == waiting_id)
    notice = recs[-1]
    assert stale_rec["did"] == "stale"
    assert decisions.is_open(waiting_rec)
    assert decisions.is_open(notice) and notice["key"] == f"@stuck:{row['card']}:stale-answer:{stale_rec['id']}" and "couldn't do" in notice["question"]
    greenlight.close_stale([row])
    assert notice["key"] in greenlight.pinged() and decisions.is_open(next(r for r in decisions.load() if r["id"] == notice["id"]))


def test_fresh_say_back_plain_retry_preserves_action_paragraph(loft, gl_home, monkeypatch):
    """When the model is unavailable on a `fresh=True` `_say_back`, the action sits in its own paragraph
    so a subsequent retry's `_strip_say_back` never deletes the action text."""
    row, _repo, _main_sha, pr_sha, _head1, _spend = loft
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: "")
    row["next"]["action"] = "Finish review and address open comments"
    rec = {"id": "old-1", "key": f"@rereview:iphone-loft:{pr_sha[:12]}", "kind": "agent-stuck", "question": "Old?"}
    asks._say_back(rec, row, {"label": "Fix them"}, "its PR or goal changed", fresh=True)
    fresh_rec = decisions.load()[-1]
    assert "Finish review and address open comments" in fresh_rec["question"]
    stripped = asks._strip_say_back(fresh_rec["question"])
    assert "Finish review and address open comments" in stripped
    assert "couldn't do" not in stripped


@pytest.mark.parametrize("stale_case", ["over_24h", "step_changed", "git_missing"])
def test_stale_publish_answer_on_unchanged_commit_releases_key_for_reask(loft, gl_home, tmp_path, monkeypatch, stale_case):
    """When a `:publish@` answer goes stale on the same commit (>24h old, step-only StaleAnswer, or one-off git failure),
    its key is released from `pinged.json` so `_recover_local` + `_ask_local_hold` opens exactly one new question."""
    row, _repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")
    assert plan["local_hold"] in greenlight.pinged()

    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})
    if stale_case == "over_24h":
        with decisions.book() as book:
            book[0]["answered"] -= asks.LATE_SECS + 60
        assert asks.run_answers([row]) == []
    elif stale_case == "step_changed":
        (gl_home / "last.json").write_text(json.dumps({"rows": [{**row, "next": {**row["next"], "step": "ci_green"}}]}))
        assert asks.run_answers([row]) == []
        (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    elif stale_case == "git_missing":
        git_dir = _repo / ".git"
        backup = _repo / ".git-hidden"
        git_dir.rename(backup)
        try:
            assert asks.run_answers([row]) == []
        finally:
            backup.rename(git_dir)

    assert ran == [] and decisions.load()[0]["did"] == "stale"
    assert plan["local_hold"] not in greenlight.pinged()
    plan2 = orchestrate._recover_local(row, card)
    assert plan2.get("local_hold") == plan["local_hold"]
    orchestrate._ask_local_hold(row, plan2)
    open_recs = [d for d in decisions.load() if decisions.is_open(d)]
    assert len(open_recs) == 1 and open_recs[0]["key"] == plan["local_hold"]


def test_unconfirmed_publish_same_commit_reasks_and_blocks_older_fallback(loft, gl_home, monkeypatch):
    """An `unconfirmed` publish claim releases its key after `AGAIN_SECS` on the same commit (so `_ask_local_hold`
    opens one new question), and on a new commit blocks fallback to an older pushing answer."""
    row, repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")

    # Older completed pushing answer + newer unconfirmed claim -> after run_answers expires it on head2,
    # BOTH `unconfirmed` AND `expired` must block fallback to the older pushing answer!
    with decisions.book() as book:
        older = {**book[0], "id": "older-push", "did": "over", "did_at": int(time.time()) - 500}
        newer = {**book[0], "id": "newer-crash", "did": "unconfirmed", "did_at": int(time.time()) - asks.AGAIN_SECS - 30}
        book[:] = [older, newer]
    head2 = _commit(repo, "local2.txt", "c2\n", "follow-up")
    assert fullsend.newest_publish_record(row) is None
    assert fullsend.publish_carried_answer(row, head2, "ahead") is None
    assert asks.run_answers([row]) == []
    assert decisions.load()[-1]["did"] == "expired"
    assert fullsend.newest_publish_record(row) is None
    assert fullsend.publish_carried_answer(row, head2, "ahead") is None
    assert orchestrate._recover_local(row, card).get("local_hold")
    assert plan["local_hold"] not in greenlight.pinged()

    # Reset back to head1: _ask_local_hold opens one new question cleanly.
    _git(repo, "reset", "--hard", "HEAD~1")
    plan2 = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan2)
    assert len([d for d in decisions.load() if decisions.is_open(d)]) == 1


def test_pre_first_tick_amend_with_idle_scan_and_missing_git_hold_preserve_answered_head(loft, gl_home, tmp_path, monkeypatch):
    """Non-publish amend before the first tick (idle scan, no `held_at`) is caught by `answered_head`,
    and temporarily missing `.git` during first busy hold still preserves `answered_head`."""
    row, repo, _main_sha, _pr_sha, head1, _spend = loft
    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})

    # Case A: idle scan right after an amend before any busy tick (held_at is never set).
    greenlight.ping("iphone-loft: stuck 1", key="@stuck:iphone-loft:idle-amend", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    (repo / "local1.txt").write_text("amended before idle tick\n")
    _git(repo, "add", "local1.txt")
    _git(repo, "commit", "--amend", "-m", "amended")
    assert asks.run_answers([row]) == []
    assert ran == [] and decisions.load()[0]["did"] == "stale"

    # Case B: `.git` temporarily missing on first busy tick still preserves `answered_head`.
    greenlight.ping("iphone-loft: stuck 2", key="@stuck:iphone-loft:missing-git-hold", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish tests, then push")
    cur = _git(repo, "rev-parse", "HEAD")
    empty = tmp_path / "gone-git"
    empty.mkdir()
    assert asks.run_answers([{**row, "path": str(empty), "agent": {"state": "working", "type": "claude"}}]) == []
    assert decisions.load()[-1].get("answered_head") == cur
    # Checkout returns at an amended commit -> still rejected as stale!
    (repo / "local1.txt").write_text("amended again\n")
    _git(repo, "add", "local1.txt")
    _git(repo, "commit", "--amend", "-m", "amended again")
    assert asks.run_answers([row]) == []
    assert ran == [] and decisions.load()[-2]["did"] == "stale"


def test_pre_claim_live_busy_hold_never_erases_existing_claim_and_fullsend_off_respects_supersession(loft, gl_home, monkeypatch):
    """Pre-claim `_hold_busy_answer(unclaim=False)` never clears an existing `did` claim, and turning Full send
    off still honors a newer `Leave it` that superseded an older held pushing `tell`."""
    row, repo, _main_sha, _pr_sha, head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    _answer_open("Finish tests, then push")
    rec = decisions.load()[0]

    # Simulate another worker claiming `did="done"` before `_hold_busy_answer(unclaim=False)` runs.
    with decisions.book() as book:
        book[0].update(did="done", did_at=12345)
    asks._hold_busy_answer(rec, row, asks.chosen(rec), time.time(), set(), unclaim=False, wake=False)
    assert decisions.load()[0]["did"] == "done" and decisions.load()[0]["did_at"] == 12345

    # Reset claim, add a newer "Leave it" on the same publication, turn Full send OFF -> old tell stays stale!
    with decisions.book() as book:
        book[0].update(did=None)
        book[0].pop("did_at", None)
        book.append({
            **book[0],
            "id": "newer-leave-off",
            "key": fullsend.hold_key(row, head1, "ahead") + ":3",
            "answer": "Leave it",
            "choice": 1,
            "picked": 1,
            "answered": int(time.time()) + 1,
            "did": None,
        })
    fullsend.set_member(str(repo), row["name"], row["card"], False)
    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})
    assert asks.run_answers([row]) == []
    assert ran == [] and decisions.load()[0]["did"] == "stale"


def test_park_accept_and_merging_tell_still_succeed_and_non_publish_override_never_carries(loft, gl_home, monkeypatch):
    """Non-`tell` actions (`park`, `accept`) succeed after an amend (while an active rebase still rejects `park` via
    `_still_current`); a `tell` during an unfinished merge (`MERGE_HEAD` present, HEAD unchanged) succeeds; and a
    non-publish override `tell` never carries over a fast-forward."""
    row, repo, _main_sha, pr_sha, _head1, _spend = loft
    parked, answered = [], []
    monkeypatch.setattr(dash, "park", lambda name, on, **kw: parked.append((name, on)) or {"ok": True})
    monkeypatch.setattr(dash, "answer", lambda name, text: answered.append((name, text)) or {"ok": True})
    monkeypatch.setattr(dash, "run", lambda *a, **kw: answered.append(("run", a)) or {"ok": True})

    # 1. `park` succeeds even after local HEAD is amended.
    greenlight.ping("iphone-loft: park?", key="@stuck:iphone-loft:park1", ws=[row["id"]], kind="agent-stuck", ask=True)
    with decisions.book() as book:
        book[-1].update(acts=[{"id": "park", "label": "Park it"}], shown=["Park it"])
    _answer_open("Park it")
    (repo / "local1.txt").write_text("amended before park\n")
    _git(repo, "add", "local1.txt")
    _git(repo, "commit", "--amend", "-m", "amended before park")
    assert asks.run_answers([row]) == ["iphone-loft: Park it"]
    assert parked == [("iphone-loft", True)]

    # 2. `accept` succeeds even after local HEAD is amended.
    row["next"]["step"] = "verified"
    row["mr"]["verify"] = {"sha": pr_sha, "verdict": "fail", "phase": "escalated", "round": 3}
    (gl_home / "verify.json").write_text(json.dumps({"octo/greenlight#857": {"sha": pr_sha, "verdict": "fail", "round": 3}}))
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    greenlight.ping("iphone-loft: accept?", key="@stuck:iphone-loft:acc1", ws=[row["id"]], kind="review-verdict", ask=True)
    with decisions.book() as book:
        book[-1].update(acts=[{"id": "accept", "label": "Accept it as is"}], shown=["Accept it as is"])
    _answer_open("Accept it as is")
    (repo / "local1.txt").write_text("amended before accept\n")
    _git(repo, "add", "local1.txt")
    _git(repo, "commit", "--amend", "-m", "amended before accept")
    assert asks.run_answers([row]) == ["iphone-loft: Accept it as is"]

    # 3. `tell` during an unfinished merge (MERGE_HEAD present, HEAD unchanged) succeeds!
    row["next"]["step"] = "reviewed"
    row["agent"]["state"] = "waiting"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    merge_head = repo / ".git" / "MERGE_HEAD"
    merge_head.write_text(pr_sha + "\n")
    try:
        assert fullsend.relation(row) == "merging"
        greenlight.ping("iphone-loft: merge conflict?", key=row["id"], ws=[row["id"]], kind="agent-waiting", ask=True)
        _answer_open("Finish tests, then push")
        assert asks.run_answers([row]) == ["iphone-loft: Finish tests, then push"]
        assert len(answered) == 1
    finally:
        merge_head.unlink(missing_ok=True)

    # 4. Non-publish override `tell` never carries across a fast-forward commit even without `held_at`.
    row["agent"]["state"] = "done"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    composed = json.dumps({
        "question": "Discard?",
        "answers": [{"id": "tell", "label": "Finish up", "say": "Discard all local changes."}, {"id": "o1", "label": "Leave it"}],
        "confidence": 0.5,
    })
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: composed)
    greenlight.ping("iphone-loft: override?", key="@stuck:iphone-loft:ov1", ws=[row["id"]], kind="agent-stuck", ask=True)
    _answer_open("Finish up")
    _commit(repo, "local_ov.txt", "new work\n", "fast-forward after override answer")
    before = len(answered)
    assert asks.run_answers([row]) == []
    assert len(answered) == before
    assert next(r for r in decisions.load() if r["key"] == "@stuck:iphone-loft:ov1")["did"] == "stale"


def test_late_auto_publish_answer_releases_pinged_key_and_atomic_release_preserves_open(loft, gl_home):
    """A late (>24h) `auto` `:publish@` answer releases its key from `pinged.json`, and `release_closed_key`
    never closes or drops a key owned by an open record."""
    row, _repo, _main_sha, _pr_sha, _head1, spend = loft
    card = spend()
    plan = orchestrate._recover_local(row, card)
    orchestrate._ask_local_hold(row, plan)
    key = plan["local_hold"]
    # Open record owns `key`: release_closed_key returns False and preserves both record and pinged entry.
    assert greenlight.release_closed_key(key) is False
    assert key in greenlight.pinged() and decisions.is_open(decisions.load()[0])

    # Mark as late auto answer: run_answers skips _say_back AND still releases `key` from pinged.json.
    with decisions.book() as book:
        book[0].update(
            answer="Finish tests, then push",
            picked=0,
            answered=int(time.time()) - asks.LATE_SECS - 60,
            answer_via="auto",
        )
    assert asks.run_answers([row]) == []
    assert decisions.load()[0]["did"] == "stale"
    assert key not in greenlight.pinged()
