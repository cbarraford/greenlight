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

    if mutation != "undo":
        row["agent"]["state"] = "done"
        (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
        assert asks.run_answers([row]) == []
        assert ran == []
        assert decisions.load()[0]["did"] == "stale"
        assert head1 != new_head or mutation in ("pr_head", "target_branch", "goal", "handoff", "dirty")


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
    assert decisions.load()[0].get("held_head") == _git(repo, "rev-parse", "HEAD")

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
