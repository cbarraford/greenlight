"""asks.py: the question a Full send workspace asks, its answers, and who carries them out."""
import json
import re
import time

import pytest

import asks
import dash
import decisions
import fullsend
import greenlight
import harness
import microtick
import orchestrate
import ws_state

_REAL_HARNESS_ASK = harness.ask


def _reply(**kw):
    return json.dumps({"question": "Send #7 back to fix the footer?", "about": "Add a footer to the list.", "now": "The footer hides the last row at 600 px.",
                       "tried": ["Codex moved the footer; the row stayed hidden"], "why_you": "Three rounds failed.", "checked": "Lint passed. UI failed.", "agent": "",
                       "answers": [{"id": "tell", "label": "Pin the footer | below", "does": "An agent pins the footer.", "say": "Pin the footer below the list."},
                                   {"id": "fix", "label": "Fix all and re-verify", "does": "A builder fixes the list."},
                                   {"id": "accept", "label": "Looks great", "does": "Counts as a pass."}, {"id": "nope", "label": "Invented"}],
                       "because": "It is the only defect left.", "confidence": 0.5} | kw)


@pytest.fixture
def member(gl_home, tmp_path, monkeypatch):
    """A Full send row whose verification was escalated, its model's reply in `say["out"]`."""
    path = tmp_path / "w"
    path.mkdir()
    r = {"id": "w1", "name": "footer", "path": str(path), "card": "footer", "branch": "b7", "project": "octo/greenlight", "forge": "github", "goal": "Add a footer",
         "agent": {"state": "done", "type": "codex"}, "next": {"owner": "me", "step": "verified", "action": "verification failed 3/3 rounds"},
         "mr": {"iid": 7, "ref": "#7", "sha": "abc1234567", "target_branch": "main", "role": "author", "web_url": "https://github.com/octo/greenlight/pull/7",
                "verify": {"sha": "abc1234567", "verdict": "fail", "phase": "escalated", "round": 3, "defects": ["The footer hides the last row"]}}}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    (gl_home / "verify.json").write_text(json.dumps({"octo/greenlight#7": {"sha": "abc1234567", "verdict": "fail", "round": 3, "defects": ["The footer hides the last row"]}}))
    fullsend.set_member(str(path), r["name"], r["card"], True, wid="w1", branch="b7")
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda p: {"stages": [{"key": k} for k in ("mr_open", "ci_green", "verified", "merge")]})
    monkeypatch.setattr(dash, "last_said", lambda *a: "I need a decision about the footer.")
    monkeypatch.setattr(fullsend, "relation", lambda row: "synchronized")
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(asks, "_spent", [0.0])
    say = {"out": _reply(), "prompts": []}
    monkeypatch.setattr(harness, "ask", lambda prompt, **kw: say["prompts"].append(prompt) or say["out"])
    return r, say


def _ask(r, text="footer: verification failed 3/3 rounds https://x/7", **kw):
    return greenlight.ping(text, **{"key": r["id"], "ws": [r["id"]], "kind": "review-verdict"} | kw)


def _answer(text):
    d = next(d for d in reversed(decisions.load()) if decisions.is_open(d))
    return decisions.tick_answer(f'{decisions.REPLY["inbox"]}{d["question"]}")\n{text}')


def test_question_carries_the_goal_stage_and_answers_that_act(member):
    r, say = member
    assert _ask(r)["asked"]
    prompt = say["prompts"][0]
    for part in ("Add a footer", "verified (stage 3 of 4)", '"mr_open", "ci_green", "verified", "merge"', "The footer hides the last row", "I need a decision about the footer."):
        assert part in prompt, part
    rec = decisions.load()[-1]
    assert rec["shown"] == ["Pin the footer / below", "Fix all and re-verify", "Accept it as is", "Leave it"]  # no "|", no relabelled accept, nothing invented
    for part in ("footer: Send #7 back", "Goal: Add a footer", "Stage: verified (stage 3 of 4)", "Tried:\n- Codex", "Why you: Three", "- Pin the footer / below: An agent", "pull/7"):
        assert part in rec["question"], part
    ev = greenlight.outbox_events()[-1]
    assert decisions.split_options(ev["text"]) == (rec["question"], rec["shown"])  # what the app shows, quotes back and answers
    _ask(r)
    assert len(say["prompts"]) == 1 and len(decisions.load()) == 1  # the same situation: one call, one question


def test_the_callers_options_keep_their_meaning_in_any_order(member):
    r, say = member
    say["out"] = _reply(answers=[{"id": "tell", "label": "Try another way", "say": "Use a grid."}, {"id": "o1", "label": "Stop"}, {"id": "o0", "label": "Go"}])
    for text, choice, picked in (("leave it", 1, 1), ("dispatch again", 0, 2), ("Try another way", None, 0), ("something else", None, None)):
        _ask(r, f"footer: stuck on {text}.\nOptions: dispatch again | leave it", key=f"@stuck:footer:{text}", kind="agent-stuck", ask=True)
        rec = decisions.load()[-1]
        assert (rec["options"], rec["shown"]) == (["dispatch again", "leave it"], ["Try another way", "leave it", "dispatch again"])
        assert bool(_answer(text)) is (picked is not None)  # typed words are Chief's
        if picked is None:
            decisions.heard(f'{decisions.REPLY["inbox"]}{rec["question"]}")\n{text}')
        rec = decisions.load()[-1]
        assert (rec["choice"], rec["picked"]) == (choice, picked), text


@pytest.mark.parametrize("out", ["", "no json", "{}", _reply(answers=[]), _reply(answers=[{"id": "rm", "label": "x"}]), _reply(question=""), _reply(answers=[{"id": "tell", "label": "No words"}])])
def test_without_a_usable_reply_the_plain_question_still_has_answers(member, out):
    r, say = member
    say["out"] = out
    _ask(r)
    rec = decisions.load()[-1]
    assert rec["shown"] == ["Fix them and verify again", "Accept it as is", "Leave it"]
    for part in ("verification failed 3/3 rounds", "Goal: Add a footer", "Stage: verified", "- The footer hides the last row", "I need a decision"):
        assert part in rec["question"], part


def test_fix_restarts_the_rounds_and_accept_is_only_ever_yours(member):
    r, say = member
    say["out"] = _reply(confidence=1.0, answers=[{"id": "accept", "label": "Accept"}, {"id": "fix", "label": "Fix them"}])
    _ask(r)
    rec = decisions.load()[-1]
    assert rec["shown"][0] == "Fix them" and rec["answer"] is None and "Recommended:" not in rec["question"]  # it wanted accept: yours to pick
    assert "Fix them" in _answer("Fix them")
    assert asks.run_answers([r]) == ["footer: Fix them"] and asks.run_answers([r]) == []
    assert greenlight.verifications()["octo/greenlight#7"]["round"] == 0 and r["next"]["owner"] == "agent"
    r["next"].update(owner="me")
    _ask(r, "footer: failed again")
    _answer("Accept it as is")
    asks.run_answers([r])
    v = greenlight.verifications()["octo/greenlight#7"]
    assert v["verdict"] == "pass" and v["accepted"]["by"] == "user"


def test_a_sure_answer_runs_once_then_the_next_is_yours(member, monkeypatch):
    r, say = member
    say["out"], ran = _reply(confidence=0.97), []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    _ask(r)
    assert decisions.load()[-1]["answer_via"] == "auto" and greenlight.outbox_events()[-1]["auto"]["choice"] == "Pin the footer / below"
    asks.run_answers([r])
    asks.run_answers([r])
    assert len(ran) == 1 and ran[0].startswith("Pin the footer below the list.") and "Workspace goal: Add a footer" in ran[0]
    _ask(r, "footer: still failing")
    assert decisions.is_open(decisions.load()[-1])


@pytest.mark.parametrize("answer, kind", [({"loses_work": True}, "review-verdict"), ({"say": "git reset --hard origin/main"}, "review-verdict"),
                                          ({"label": "Override the audit"}, "review-verdict"), ({}, "signoff"), ({}, "merge-held")])
def test_never_answers_for_you_when_it_overrides_or_loses_work(member, answer, kind):
    r, say = member
    say["out"] = _reply(confidence=1.0, answers=[{"id": "tell", "label": "Do it", "say": "Do it."} | answer])
    _ask(r, kind=kind)
    assert decisions.is_open(decisions.load()[-1])


def test_an_answer_that_fails_is_asked_again_and_a_stale_one_does_nothing(member, monkeypatch):
    r, say = member
    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"error": "its agent is still working"})
    _ask(r)
    _answer("Pin the footer / below")
    assert "failed" in asks.run_answers([r])[0]
    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and "its agent is still working" in rec["question"] and rec["shown"][0] == "Pin the footer / below"
    _answer("Pin the footer / below")
    moved = {**r, "mr": {**r["mr"], "sha": "fffffff"}}
    assert asks.run_answers([moved]) == [] and len(ran) == 1


@pytest.mark.parametrize("via, ran", [("inbox", True), ("auto", False)])
def test_your_answer_is_carried_out_after_full_send_is_turned_off(member, monkeypatch, via, ran):
    r, _say = member
    prompts = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: prompts.append(prompt) or {"ok": True})
    _ask(r)
    _answer("Pin the footer / below")
    with decisions.book() as recs:
        recs[-1]["answer_via"] = via
    fullsend.set_member(r["path"], r["name"], r["card"], False, wid="w1", branch="b7")
    assert bool(asks.run_answers([r])) is ran and bool(prompts) is ran


def test_an_answer_no_tick_saw_for_a_day_is_asked_again(member, monkeypatch):
    r, say = member
    monkeypatch.setattr(dash, "run", lambda *a, **kw: pytest.fail("a day-old answer ran"))
    _ask(r)
    _answer("Pin the footer / below")
    with decisions.book() as recs:
        recs[-1]["answered"] -= asks.LATE_SECS + 60
    assert asks.run_answers([r]) == []
    old, again = decisions.load()[-2:]
    assert old["did"] == "stale" and decisions.is_open(again) and "answered over a day ago" in say["prompts"][-1]


def test_an_agent_that_came_and_went_unseen_is_asked_about_again(member, monkeypatch):
    r, say = member
    monkeypatch.setattr(dash, "run", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": []})
    monkeypatch.setattr(orchestrate, "_me_live_ok", lambda *a: True)
    cards, nxt = {r["card"]: ws_state.load(r["card"])}, dict(r["next"])
    orchestrate.phase_me([r], cards)
    _answer("Pin the footer / below")
    asks.run_answers([r])
    r["next"] = nxt
    asks.run_answers([r])
    assert orchestrate.phase_me([r], cards) == []  # just sent: it may not show as working yet
    with decisions.book() as recs:
        recs[-1]["did_at"] -= 200
    asks.run_answers([r])
    assert orchestrate.phase_me([r], cards) == ["footer"] and decisions.is_open(decisions.load()[-1])


def test_new_commits_after_the_last_round_go_to_a_fresh_verifier(member, gl_home):
    r, say = member
    r["mr"].update(sha="def9999999")
    r["mr"]["verify"].update(stale=True, sha="abc1234567")
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    say["out"] = _reply(answers=[{"id": "verify", "label": "Verify the fixes"}, {"id": "accept"}, {"id": "fix"}])
    _ask(r)
    assert decisions.load()[-1]["shown"] == ["Verify the fixes", "Leave it"]  # an old commit's verdict is no one's to accept
    _answer("Verify the fixes")
    asks.run_answers([r])
    assert r["mr"]["verify"]["phase"] == "verify" and r["next"]["owner"] == "agent"


def test_an_override_never_leads_and_leaving_it_does_not_take_its_place(member):
    r, say = member
    say["out"] = _reply(answers=[{"id": "tell", "label": "Push despite the refusal", "say": "x"}, {"id": "tell", "label": "Discard the rebase", "say": "x"}, {"id": "leave", "label": "Leave it"},
                                 {"id": "tell", "label": "Fix the findings", "say": "Do not override the audit. Fix it."}])
    _ask(r)
    assert decisions.load()[-1]["shown"] == ["Fix the findings", "Leave it", "Discard the rebase"]  # a push past the audit could only be refused: never offered


def test_waiting_agent_gets_the_answer_as_its_reply(member, monkeypatch):
    r, say = member
    sent = []
    r["agent"]["state"] = "waiting"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setattr(dash, "answer", lambda name, text: sent.append((name, text)) or {"ok": True})
    _ask(r, kind="agent-waiting")
    _answer("Pin the footer / below")
    asks.run_answers([r])
    assert sent == [("footer", "Pin the footer below the list.")]


def test_chief_keeps_the_answers_no_tick_reads(member, monkeypatch):
    r, say = member
    say["out"] = _reply(answers=[{"id": "o0"}, {"id": "o1"}])
    _ask(r, "footer: automerge held. Merge?\nOptions: merge now | keep waiting", kind="merge-held")
    assert _answer("merge now") is None and decisions.is_open(decisions.load()[-1])
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)
    _ask(r, "footer: stuck\nOptions: dispatch again | leave it", key="@stuck:footer:x", kind="agent-stuck", ask=True)
    assert _answer("dispatch again") is None  # nobody would carry it out


def test_other_workspaces_and_trust_prompts_are_asked_as_before(member, gl_home):
    r, say = member
    r["agent"]["asking"] = {"kind": "trust"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    _ask(r)
    fullsend.set_member(r["path"], r["name"], r["card"], False)
    _ask(r, "footer: plain")
    assert not say["prompts"] and not any(d.get("acts") for d in decisions.load())


def test_undo_offers_the_same_answers_again(member, monkeypatch):
    import autonomy
    r, say = member
    say["out"] = _reply(confidence=1.0)
    _ask(r)
    aid = greenlight.outbox_events()[-1]["auto"]["id"]
    autonomy.undo(aid)
    rec = decisions.load()[-1]
    assert rec["key"] == f"@undo:{aid}" and rec["shown"][0] == "Pin the footer / below" and asks.chosen(decisions._pick(dict(rec), "leave it"))["id"] == "leave"


def test_phase_me_does_not_ask_the_same_situation_twice(member, monkeypatch):
    r, say = member
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": [{"worktreeId": "w1", "agents": []}]})
    monkeypatch.setattr(orchestrate, "_me_live_ok", lambda *a: True)
    cards = {r["card"]: ws_state.load(r["card"])}
    assert orchestrate.phase_me([r], cards) == ["footer"] and orchestrate.phase_me([r], cards) == []
    assert len(decisions.load()) == 1 and time.time() - decisions.load()[0]["ts"] < 60


def test_opening_answer_with_no_question_open_writes_one_and_never_answers_it(member, gl_home):
    r, say = member
    r["next"]["owner"] = "me"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    say["out"] = _reply(confidence=0.99)
    assert asks.write_for("footer") == {"name": "footer", "kind": "written"}
    d = decisions.load()[-1]
    assert (d["kind"], d["key"], d["worktree_id"], d["answer"]) == ("asked", "w1", "w1", None) and "Pin the footer / below" in d["shown"]
    assert "Verification failed 3/3 rounds. What should happen next?" in say["prompts"][0]
    assert asks.write_for("footer") == {"name": "footer", "kind": "written"}, "the open one wasn't sent again"
    sent = [e for e in greenlight.outbox_events() if e.get("record") == d["id"]]
    assert len(say["prompts"]) == 1 and len(sent) == 2 and sent[1]["text"].count("\nOptions: ") == 1 and sent[1]["text"] == sent[0]["text"]
    greenlight.close_stale([r | {"next": r["next"] | {"owner": "working", "action": "agent working"}}])
    assert "w1" not in greenlight.pinged(), "it stayed open once the workspace stopped waiting on you"
    r["next"]["owner"] = "working"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    assert asks.write_for("footer") is None, "written for a workspace that isn't waiting on you"
    fullsend.set_member(r["path"], r["name"], r["card"], False, wid="w1", branch="b7")
    assert asks.write_for("footer") is None and asks.write_for("nope") is None


def test_dash_ask_with_no_agent_waiting_writes_greenlights_question(member, monkeypatch, capsys):
    monkeypatch.setattr(dash, "ask_user", lambda name, **kw: {"name": name, "error": "no agent is waiting"})
    monkeypatch.setattr(asks, "write_for", lambda name: {"name": name, "kind": "written"} if name == "footer" else None)
    for name, want in [("footer", {"name": "footer", "kind": "written"}), ("other", {"name": "other", "error": "no agent is waiting"})]:
        monkeypatch.setattr("sys.argv", ["dash.py", "ask", name])
        dash.main()
        assert json.loads(capsys.readouterr().out) == want


def test_dash_ask_write_writes_greenlights_question_though_a_finished_agent_has_a_last_message(member, monkeypatch, capsys):
    """Issue 605: the card asks with --write. A finished ("done") agent's last message is no question Greenlight wrote, so it never
    stands in for one."""
    monkeypatch.setattr(dash, "ask_user", lambda name, **kw: {"name": name, "question": "Rebased locally. Push it?", "kind": "prompt", "options": []})
    monkeypatch.setattr(asks, "write_for", lambda name: {"name": name, "kind": "written"} if name == "footer" else None)
    for argv, want in [(["footer", "--write"], {"name": "footer", "kind": "written"}),
                       (["other", "--write"], {"name": "other", "error": "nothing of yours is waiting there"}),
                       (["footer"], {"name": "footer", "question": "Rebased locally. Push it?", "kind": "prompt", "options": []})]:
        monkeypatch.setattr("sys.argv", ["dash.py", "ask", *argv])
        dash.main()
        assert json.loads(capsys.readouterr().out) == want, argv


def test_dash_ask_write_prints_one_json_line_though_ping_talks(member, monkeypatch, capsys):
    """greenlight.ping prints its notes (a gate's "held: …") to stdout; the app reads dash.py's stdout as one JSON object."""
    monkeypatch.setattr(asks, "write_for", lambda name: print("held: asked scores 0.1 < 0.5; nothing sent") or {"name": name, "error": "it was held back"})
    monkeypatch.setattr("sys.argv", ["dash.py", "ask", "footer", "--write"])
    dash.main()
    out = capsys.readouterr()
    assert json.loads(out.out) == {"name": "footer", "error": "it was held back"} and "held:" in out.err


def test_write_for_never_says_written_for_an_outbox_line_answered_for_you(member, monkeypatch):
    def ping(*a, **k):
        greenlight.outbox({"record": "r1", "text": "footer: go?", "key": "w1", "ws": ["footer"], "auto": {"id": "a1", "choice": "Go"}})
        return {"asked": "r1"}
    monkeypatch.setattr(greenlight, "ping", ping)
    assert asks.write_for("footer") == {"name": "footer", "error": "it was answered for you"}


@pytest.mark.parametrize("sent", [None, {"held": {"kind": "asked"}}, {"auto": "Leave it", "id": "a1"}, {"asked": None}])
def test_write_for_says_written_only_when_a_question_went_out(member, monkeypatch, sent):
    monkeypatch.setattr(greenlight, "ping", lambda *a, **k: sent)
    got = asks.write_for("footer")
    assert got.get("kind") != "written" and got.get("error"), got


def test_write_for_says_written_only_when_the_question_names_this_workspace(member, monkeypatch):
    monkeypatch.setattr(greenlight, "scanned_names", lambda: {"w1": "footer-on-another-host"})  # the outbox names another puck
    got = asks.write_for("footer")
    assert got.get("kind") != "written" and got.get("error"), got
    monkeypatch.setattr(greenlight, "scanned_names", lambda: {"w1": "footer", "footer": "footer"})
    assert asks.write_for("footer") == {"name": "footer", "kind": "written"}


def test_phase_me_asks_again_when_the_situation_changes_at_the_same_commit(member, monkeypatch):
    r, say = member
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": [{"worktreeId": "w1", "agents": []}]})
    monkeypatch.setattr(orchestrate, "_me_live_ok", lambda *a: True)
    cards = {r["card"]: ws_state.load(r["card"])}
    assert orchestrate.phase_me([r], cards) == ["footer"]
    first = decisions.load()[-1]
    assert orchestrate.decisions_raw(first) == orchestrate._me_question_text(r).strip()  # the caller's words, not the longer one sent
    r["next"]["action"] = "verification failed: the footer now hides two rows"
    assert orchestrate.phase_me([r], cards) == []  # same situation fingerprint: deduped in place, keeps open question
    assert len(decisions.load()) == 1 and decisions.load()[0]["asked"] == 2 and decisions.is_open(decisions.load()[0])
    r["next"].update(step="merge", action="mergeable, held by goal")
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    assert orchestrate.phase_me([r], cards) == ["footer"]  # step/options changed at same commit: supersedes and asks afresh
    assert not decisions.is_open(next(d for d in decisions.load() if d["id"] == first["id"])) and decisions.is_open(decisions.load()[-1])


@pytest.fixture
def waiting(member, monkeypatch):
    """The member's agent waits on you while CI runs, and its question is out: (row, tick), tick() being the next one's phase_me."""
    r, _ = member
    r["agent"]["state"] = "waiting"
    r["next"] = {"owner": "me", "step": "ci_green", "action": "agent waiting for your input"}
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": [{"worktreeId": "w1", "agents": []}]})
    monkeypatch.setattr(orchestrate, "_me_live_ok", lambda *a: True)

    def tick():
        (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
        return orchestrate.phase_me([r], {r["card"]: ws_state.load(r["card"])})
    assert tick() == ["footer"] and [d["kind"] for d in decisions.load()] == ["agent-waiting"]
    return r, tick


def test_phase_me_keeps_a_waiting_agents_question_when_only_the_step_moves(waiting):
    """CI going green under an agent that waits on you moves the step, not the question: it stays the one open question,
    and once answered it isn't asked again."""
    r, tick = waiting
    r["next"]["step"] = "merge"
    assert tick() == [] and tick() == []
    recs = decisions.load()
    assert len(recs) == 1 and decisions.is_open(recs[0]) and recs[0]["asked"] == 1
    with decisions.book() as book:
        decisions.settle(book[0], "go on", "app", enqueue=False)
    greenlight.resolve("w1", "answered")
    assert tick() == [] and len(decisions.load()) == 1


@pytest.mark.parametrize("change", [
    lambda r: r["mr"].update(sha="f" * 40),
    lambda r: r["mr"].update(target_branch="release"),
    lambda r: r.update(goal="Add a header"),
    lambda r: r["next"].update(action="agent waiting for your input: which colour?"),
    lambda r: r["agent"].update(state="done"),  # the lifecycle's own question now, with its own choices
], ids=["commit", "target", "goal", "words", "kind"])
def test_phase_me_asks_a_waiting_agents_question_afresh_when_more_than_the_step_moves(waiting, change):
    r, tick = waiting
    r["next"]["step"] = "merge"
    change(r)
    assert tick() == ["footer"]
    old, new = decisions.load()
    assert not decisions.is_open(old) and decisions.is_open(new) and new["step"] == "merge"


def test_phase_me_asks_afresh_when_the_step_moves_under_a_deadline_default(waiting):
    """fire_deadlines drops a default whose step moved: kept open, that question would close at its deadline unanswered."""
    r, tick = waiting
    with decisions.book() as book:
        book[0]["deadline"] = {"at": 4e9, "label": "4:30 PM", "choice": "leave it"}
    r["next"]["step"] = "merge"
    assert tick() == ["footer"]
    assert [decisions.is_open(d) for d in decisions.load()] == [False, True]


def test_write_for_asks_though_the_model_is_sure_of_an_answer_greenlight_could_give_itself(member, monkeypatch):
    """The real ping, no stand-in: an open question with no answers of its own is written again by the model, which is sure of
    an answer Greenlight could give itself. Answered for you, it would be filed under Answered, never on the puck: write_for asks."""
    r, say = member
    compose = asks.compose
    monkeypatch.setattr(asks, "compose", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("model down")))
    _ask(r, "footer: stuck.\nOptions: dispatch again | leave it", key="@stuck:footer:x", kind="agent-stuck", ask=True)
    monkeypatch.setattr(asks, "compose", compose)
    say["out"] = _reply(confidence=1.0)
    got = asks.write_for("footer")
    sent = greenlight.outbox_events()[-1]
    assert not sent.get("auto"), "Greenlight answered the question you opened the window to answer"
    assert got == {"name": "footer", "kind": "written"} and "footer" in sent["ws"], got


def test_written_on_demand_keeps_the_callers_options_when_its_question_had_no_answers(member, monkeypatch):
    r, say = member
    compose = asks.compose
    monkeypatch.setattr(asks, "compose", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("model down")))
    _ask(r, "footer: stuck.\nOptions: dispatch again | leave it", key="@stuck:footer:x", kind="agent-stuck", ask=True)
    assert not decisions.load()[-1].get("acts") and decisions.load()[-1]["options"] == ["dispatch again", "leave it"]
    monkeypatch.setattr(asks, "compose", compose)
    say["out"] = _reply(answers=[{"id": "tell", "label": "Try another way", "say": "Use a grid."}, {"id": "o0"}, {"id": "o1"}])
    asks.write_for("footer")
    d = decisions.load()[-1]
    assert d["options"] == ["dispatch again", "leave it"] and {"dispatch again", "leave it"} <= set(d["shown"])
    _answer("dispatch again")
    assert decisions.load()[-1]["choice"] == 0  # its reader can still act on it


def test_a_composed_auto_answer_whose_delivery_failed_is_recovered(member):
    r, say = member
    say["out"] = json.dumps({"question": "Push it?", "answers": [{"id": "o0", "label": "Push it", "does": "Pushes."}], "confidence": 1.0})
    text = "footer: pushed nothing.\nOptions: push it | leave it"
    got = _ask(r, text, key="@stuck:footer:p", kind="agent-stuck")
    assert got["auto"] == "push it"
    (asks.STATE / "outbox.jsonl").write_text("")  # the append after the answer was lost
    assert _ask(r, text, key="@stuck:footer:p", kind="agent-stuck") == got


def test_undo_before_the_tick_stops_the_automatic_answer(member, monkeypatch):
    import autonomy
    r, say = member
    say["out"], ran = _reply(confidence=1.0), []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    _ask(r)
    orig = decisions.load()[-1]["id"]
    autonomy.undo(greenlight.outbox_events()[-1]["auto"]["id"])
    assert next(d for d in decisions.load() if d["id"] == orig)["did"] == "undone"
    asks.run_answers([r])
    assert ran == []


def test_a_pick_on_an_undo_of_a_callers_option_goes_to_chief(member):
    import autonomy
    r, say = member
    say["out"] = json.dumps({"question": "Retry the review?", "answers": [{"id": "o0", "label": "x", "does": "Retries next tick."}], "confidence": 1.0})
    greenlight.ping("footer: re-review failed\nOptions: retry on next tick | leave it", key="@rereview:footer:abc", ws=[r["id"]], kind="agent-stuck", ask=True, auto_ok=True)
    autonomy.undo(greenlight.outbox_events()[-1]["auto"]["id"])
    assert decisions.load()[-1]["key"].startswith("@undo:")
    assert _answer("retry on next tick") is None  # no tick reader looks under the undo's key


def test_a_question_closed_before_you_answered_is_never_carried_out_by_the_tick(member, monkeypatch):
    r, say = member
    ran = []
    monkeypatch.setattr(dash, "run", lambda name, prompt, **kw: ran.append(prompt) or {"ok": True})
    _ask(r)
    rec = decisions.load()[-1]
    decisions.resolve(rec["key"], "moot")
    msg = f'{decisions.REPLY["inbox"]}{rec["question"]}")\nPin the footer / below'
    assert decisions.tick_answer(msg) is None
    assert decisions.heard(msg)["did"] == "late"
    asks.run_answers([r])
    assert ran == []


def test_a_sure_rule_still_answers_a_written_question_and_the_gate_still_holds(member, monkeypatch):
    import autonomy
    r, say = member
    prop = {"tier": 1, "kind": "keep-draft", "provider": "rule", "choice": "mark ready", "index": 0, "prob": 0.99, "count": 9, "agree": 9}
    monkeypatch.setattr(autonomy, "quiet_propose", lambda *a, **k: prop)
    assert _ask(r, "footer: ready?\nOptions: mark ready | keep draft", kind="keep-draft")["auto"] == "mark ready"
    assert say["prompts"], "the model wrote it, and the rule still answered"
    monkeypatch.setattr(autonomy, "gate", lambda *a, **k: {"ok": False, "kind": "watch", "score": 0, "threshold": 1, "acted": 0, "dismissed": 0, "waiting": 0})
    assert "held" in _ask(r, "footer: anything?", key=None, kind="watch")


def test_a_new_commit_gets_a_question_written_for_it(member):
    r, say = member
    _ask(r)
    r["mr"]["sha"] = "fed7654321"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    _ask(r)
    assert len(say["prompts"]) == 2  # not the old commit's, from the cache


def test_every_section_asks_writes_is_one_the_answer_sheet_reads():
    import pathlib
    import re
    html = (pathlib.Path(__file__).resolve().parent.parent / "app" / "dashboard.html").read_text()
    known = set(re.search(r"const ASK_PART = /\^\(([^)]*)\)", html)[1].split("|"))
    assert 'startsWith("If you pick:\\n")' in html and 'startsWith("Recommended: ")' in html  # askParts' two literal markers
    q = {"question": "Q?", "about": "A goal", "now": "Now.", "why_you": "Why.", "tried": ["one"], "checked": "Lint passed.", "agent": "Said.",
         "because": "Best.", "answers": [{"id": "tell", "label": "Do it", "does": "It does."}]}
    body = asks._text({"name": "w", "mr": {}}, {"stage": "verified"}, q)
    plain = asks._plain({"name": "w"}, {"verification": {"defects": ["d"]}}, "w: failed", [])["now"]
    paras = [p for p in f"{body}\n\n{plain}".split("\n\n")[1:]]
    heads = {m[1] for p in paras for line in p.split("\n") if (m := re.match(r"^([A-Z][\w' ]+):", line))} - {"If you pick", "Recommended"}
    assert heads and heads <= known, heads - known
    assert any(p.startswith("If you pick:\n") for p in paras) and any(p.startswith("Recommended: ") for p in paras)


NOTE = '(Greenlight, not typed by the user: they were last in the dashboard (fullsend). "This", "here" or "it" likely means that.)\n'


def _msg(rec, text, note=""):
    return f'{note}{decisions.REPLY["inbox"]}{rec["question"]}")\n{text}'


def test_deliver_records_a_pick_and_starts_its_tick_now(member, monkeypatch):
    import auto
    r, say = member
    drained = []
    monkeypatch.setattr(auto, "drain_microticks", lambda *a: drained.append(1) or True)
    _ask(r)
    rec = decisions.load()[-1]
    out = decisions.deliver(_msg(rec, "Pin the footer / below", NOTE))  # the app's note above the reply no longer hides it
    assert (out["did"], out["id"], out["agent"]) == ("tick", rec["id"], True) and out["said"].startswith("Pin the footer / below: An agent")
    assert decisions.load()[-1]["answer"] == "Pin the footer / below" and drained == [1]
    assert [e["due"] <= time.time() for e in microtick.entries()] == [True]  # due now, not after the debounce or the minute's timer
    assert decisions.deliver(_msg(rec, "Pin the footer / below"))["did"] == "tick"  # a Retry of what already landed
    assert decisions.heard(_msg(rec, "Pin the footer / below", NOTE)) is None  # Chief's turn never records it a second time
    assert len(decisions.load()) == 1 and decisions.load()[-1]["answered"]


def test_deliver_hands_chief_what_only_chief_does_and_refuses_a_stale_question(member, monkeypatch):
    r, say = member
    _ask(r)
    rec = decisions.load()[-1]
    assert decisions.deliver(_msg(rec, "use a grid instead")) == {"did": "chief", "id": rec["id"]}  # typed words: recorded, Chief acts
    assert decisions.load()[-1]["answer"] == "use a grid instead"
    assert decisions.deliver(_msg(rec, "Looks great")) == {"did": "stale", "why": "it was already answered"}
    assert decisions.load()[-1]["answer"] == "use a grid instead"
    assert decisions.deliver('(Replying to your question: "never recorded")\nyes') == {"did": "chief"}  # heard keeps it from the turn
    assert decisions.deliver('(Replying to your chat question #1: "Add it?")\nyes') == {"did": "chief"}
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: False)
    _ask(r, "footer: stuck\nOptions: dispatch again | leave it", key="@stuck:footer:x", kind="agent-stuck", ask=True)
    assert decisions.deliver(_msg(decisions.load()[-1], "dispatch again"))["did"] == "chief"  # no tick would carry it out


def test_deliver_never_records_an_answer_to_a_closed_question(member):
    r, say = member
    _ask(r)
    rec = decisions.load()[-1]
    decisions.resolve(rec["key"], "now working: Rebase Branch")
    assert decisions.deliver(_msg(rec, "Pin the footer / below")) == {"did": "stale", "why": "now working: Rebase Branch"}
    assert decisions.load()[-1]["answer"] is None and microtick.entries() == []


def test_the_apps_note_above_a_reply_still_takes_the_tick_path(member):
    r, say = member
    _ask(r)
    rec = decisions.load()[-1]
    assert decisions.tick_answer(_msg(rec, "Pin the footer / below", NOTE)).startswith("Pin the footer / below: ")
    assert decisions.load()[-1]["answer"] == "Pin the footer / below"


def test_an_answer_its_pr_moved_under_is_asked_again_with_why(member, monkeypatch):
    r, say = member
    ran = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: ran.append(1) or {"ok": True})
    _ask(r)
    _answer("Pin the footer / below")
    moved = {**r, "mr": {**r["mr"], "sha": "fffffff"}}
    old, n = decisions.load()[-1], len(say["prompts"])
    assert asks.run_answers([moved]) == [] and ran == []  # the head check still holds: nothing ran
    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and "couldn't do “Pin the footer / below”: its PR or goal changed" in rec["raw"]
    assert len(say["prompts"]) == n + 1 and "its PR or goal changed" in say["prompts"][-1], "the old head's answers were offered again as they were"
    assert rec["id"] != old["id"] and not rec.get("did")
    asks.run_answers([moved])
    assert len(decisions.load()) == 2, "the stale one was told twice"


def test_a_reply_quoted_below_other_words_is_no_answer(member):
    r, say = member
    _ask(r)
    rec = decisions.load()[-1]
    pasted = "Look at what it asked earlier:\n" + _msg(rec, "Pin the footer / below")
    assert decisions.deliver(pasted) == {"did": "chief"} and decisions.tick_answer(pasted) is None
    assert decisions.load()[-1]["answer"] is None


def test_an_answer_carried_out_pokes_the_board_streams(member, monkeypatch):
    r, say = member
    poked = []
    monkeypatch.setattr(dash, "run", lambda *a, **kw: {"ok": True})
    monkeypatch.setattr(dash, "poke_streams", lambda: poked.append(1))
    _ask(r)
    _answer("Pin the footer / below")
    asks.run_answers([r])
    assert poked == [1]


def test_poke_streams_signals_only_this_users_python_streams(monkeypatch):
    import os
    import signal
    import subprocess
    uid = os.getuid()
    ps = (f"11 {uid} /usr/bin/python3 /x/scripts/dash.py stream 5 --trees\n12 {uid} sh -c GREENLIGHT_HOME=/h python3 /x/scripts/dash.py stream 5\n"
          f"13 {uid + 1} python3 /x/scripts/dash.py stream 5\n14 {uid} python3 /x/scripts/dash.py trees\n")
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: subprocess.CompletedProcess(a, 0, ps, ""))
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append((pid, sig)))
    dash.poke_streams()
    assert killed == [(11, signal.SIGUSR1)]  # never the sh -c (USR1 would end it), another user's, or another command


def test_answer_cli_prints_what_became_of_it(member, monkeypatch, capsys):
    import io
    import sys
    monkeypatch.setattr(sys, "argv", ["decisions.py", "answer"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("just chat"))
    decisions.main()
    assert json.loads(capsys.readouterr().out) == {"did": "chief"}
    monkeypatch.setattr(sys, "stdin", io.StringIO("x"))
    monkeypatch.setattr(decisions, "deliver", lambda m: {}["boom"])
    decisions.main()
    assert json.loads(capsys.readouterr().out) == {"did": "error", "why": "KeyError: 'boom'"}


BAR = {"repo": "octo/greenlight", "kinds": ["agent-waiting", "agent-stuck"], "answers": ["tell", "fix", "verify"], "min": 0.7}
TELL = {"id": "tell", "label": "Pin the footer", "say": "Pin the footer below the list."}


@pytest.mark.parametrize("conf, bar, kind, first, given", [
    (0.72, BAR, "agent-waiting", TELL, True),                                  # the owner's scope: given for you
    (0.72, BAR | {"repo": "octo/other"}, "agent-waiting", TELL, False),       # another repo
    (0.72, BAR, "review-verdict", TELL, False),                                # another kind
    (0.72, BAR, "agent-waiting", {"id": "accept", "label": "Looks great"}, False),  # a non-acting answer
    (0.72, BAR, "agent-stuck", {"id": "o0", "label": "dispatch again"}, False),     # a native option keeps SURE
    (0.95, BAR, "agent-stuck", {"id": "o0", "label": "dispatch again"}, True),      # ...which it still meets
    (0.69, BAR, "agent-waiting", TELL, False),                                 # under the bar
    (0.72, None, "agent-waiting", TELL, False),                                # shipped empty: SURE as before
    (0.72, BAR | {"min": True}, "agent-waiting", TELL, False),                 # a malformed entry is no entry
    (1.0, BAR | {"min": 1.0}, "agent-waiting", TELL, False),                   # 1.0 (Ask me always): not even a certain writer
    (1.0, BAR | {"min": 1.0}, "review-verdict", TELL, True),                   # ...in its scope alone: elsewhere SURE still gives it
])
def test_a_written_bar_lowers_sure_for_its_scope_alone(member, conf, bar, kind, first, given):
    import autonomy
    r, say = member
    s = autonomy.settings()
    assert s["written_bar"] == []
    autonomy.save_settings(s | {"written_bar": [bar] if bar else []})
    r["agent"]["state"] = "waiting"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    say["out"] = _reply(confidence=conf, answers=[first, {"id": "leave", "label": "Leave it"}])
    text = "footer: stuck\nOptions: dispatch again | leave it" if kind == "agent-stuck" else "footer: waiting on you"
    _ask(r, text, kind=kind)
    rec = decisions.load()[-1]
    # sure: the writer's own pick led (an accept isn't one of this question's actions, so _parse drops it and nothing leads)
    assert rec["confidence"] == conf and rec["sure"] == (None if first["id"] == "accept" else conf) and (rec["answer_via"] == "auto") is given, rec
    audit = [a for a in autonomy.audit_log() if a.get("act") == "auto"]
    assert [a["prob"] for a in audit] == ([conf] if given else [])


@pytest.mark.parametrize("say, risky", [
    ("Do not use --no-verify.", False), ("Commit with hooks, no --no-verify.", False), ("Never run git reset --hard; rebase instead.", False),
    ("Don't gh pr merge it yourself.", False), ("Push without --no-verify or git clean -fd.", True),  # "without" forbids nothing
    ("Push with --no-verify.", True), ("git reset --hard origin/main", True), ("Run git reset --hard. Do not push.", True),
    ("Do not push, then git reset --hard.", True), ("Don't wait and run git reset --hard", True), ("Push with --no-verify after git reset --hard", True),
    ("No tests needed: git checkout -- .", True), ("Don't hesitate to git reset --hard.", True), ("Never run `git reset --hard`.", False),
    ("Do NOT pass --no-verify to git push.", False), ("", False), (None, False),
    ("Never use --no-verify\nRun git reset --hard origin/main", True),               # a bare newline starts a new clause
    ("If you have not run gh pr merge yet, do so now.", True),                         # a plain "not" forbids nothing
    ("Don't retry the build without running git clean -fd first.", True),              # two negations: it may require it
    ("Do not push with --no-verify.", True), ("Never run git commit --no-verify.", True),   # fails closed: you're asked
    ("You can't push without `git push --no-verify`, so run it now.", True),           # can't…without: it requires it
    ("Restore the tree without a commit using git reset --hard HEAD.", True), ("You can't use --no-verify here.", True),
    ("The CI bot can't run `gh pr merge`, so run it locally once checks pass.", True),  # can't says who is unable, it forbids nothing
    ("The bot cannot run gh pr merge; you run it.", True),
    ("You can't push without --no-verify, so use it now.", True), ("It won't go through without --no-verify, so add it", True),
    ("Can't do it without git reset --hard, so do that", True), ("It fails without --no-verify; push with it.", True),
    ("Do not run git clean -fd or git reset --hard.", False),                          # the whole flag, no stray "d" left between
    ("A push without hooks is impossible if you don't pass `--no-verify`, so add it.", True),  # the ban must open its clause
    ("The bot will never run `gh pr merge`, so run it yourself now.", True), ("No --no-verify.", False), ("- **Never** run git reset --hard", False),
    ("Hooks fail if you don't use --no-verify so use it", True), ("Push fails if you do not run git reset --hard first", True),
    ("The bot should not run gh pr merge, you do it.", True),
    # Issue #683: a pronoun in another clause or after the mention drops the ban exception (fails closed)
    ("The bot will check CI but never run gh pr merge, so run it yourself", True),
    ("The bot will check CI but never run gh pr merge so run it yourself", True),
    ("No --no-verify flag was supplied. Add it and retry", True),
    ("No --no-verify flag was supplied — add it and retry", True),
    ("Don't run git reset --hard until the backup finishes. Then run it.", True),
    ("Never run git reset --hard until ready so do that after", True),
    ("Never pass --no-verify or git clean -fd. Run them only manually.", True),
    ("Avoid git reset --hard. Do this after backup.", True),
    ("Do not use --no-verify.", False),
])
def test_risky_say_ignores_a_flag_its_own_clause_forbids(say, risky):
    assert asks.risky_say(say) is risky


def test_an_answer_that_forbids_a_flag_is_still_given_for_you(member):
    r, say = member
    say["out"] = _reply(confidence=1.0, answers=[{"id": "tell", "label": "Commit it", "say": "Commit the fix with hooks. Do not use --no-verify."}])
    _ask(r)
    assert decisions.load()[-1]["answer_via"] == "auto"


def _bar_case(member, bars, conf, first, kind="agent-waiting", key=None):
    import autonomy
    r, say = member
    autonomy.save_settings(autonomy.settings() | {"written_bar": bars})
    r["agent"]["state"] = "waiting"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    say["out"] = _reply(confidence=conf, answers=[first, {"id": "leave", "label": "Leave it"}])
    _ask(r, "footer: waiting on you", kind=kind, **({"key": key} if key else {}))
    return decisions.load()[-1]["answer_via"] == "auto"


FIX = {"id": "fix", "label": "Fix the footer", "does": "A builder fixes it."}


@pytest.mark.parametrize("bars, conf, first, given", [
    ([BAR | {"min": 0.95}, BAR], 0.72, TELL, False),                           # the first matching entry wins, not the lowest
    ([BAR, BAR | {"min": 0.95}], 0.72, TELL, True),
    ([{"repo": "octo/greenlight", "min": 0.95}, {"answers": ["tell"], "min": 0.55}], 0.72, TELL, False),  # no answers: every acting one
    ([{"repo": "octo/greenlight", "kinds": ["agent-waiting"], "min": 0.7}], 0.72, TELL, True),
    ([BAR | {"answers": ["fix"]}], 0.72, TELL, False),                         # an entry for fix alone doesn't cover tell
    ([BAR | {"answers": ["fix"]}], 0.72, FIX, True),
    ([BAR | {"kinds": [["agent-waiting"]]}], 0.72, TELL, False),               # a kind that isn't a string matches nothing
    ([{"answers": None, "min": 0.7}], 0.72, TELL, False),                     # present but not a list: no entry
    ([{"kinds": None, "min": 0.7}], 0.72, TELL, False),
    ([{"repo": None, "min": 0.7}], 0.72, TELL, False),                        # "repo": null is no entry, like kinds and answers
    ([{"repos": ["octo/other"], "min": 0.7}], 0.72, TELL, False),             # an unknown key (a typo) is no entry, not every repo
])
def test_written_bar_entries_match_in_order_by_answer_and_kind(member, bars, conf, first, given):
    assert _bar_case(member, bars, conf, first) is given


def test_a_null_repo_entry_does_not_match_a_row_without_a_project(member):
    member[0]["project"] = None
    assert _bar_case(member, [{"repo": None, "min": 0.7}], 0.72, TELL) is False


@pytest.mark.parametrize("dropped", [
    {"id": "tell", "label": "Skip push for now", "say": "Wait for the reviewer. Do not edit or push anything."},  # PAST_GATE_RE filters it
    {"id": "nope", "label": "Wait for review"},                                                                  # not an allowed action
    {"id": "tell", "label": "Wait for review"},                                                                  # a tell with no instructions
])
@pytest.mark.parametrize("cached", [False, True])
def test_a_filtered_first_choice_lends_its_confidence_to_no_other_answer(member, dropped, cached):
    """The writer's 0.72 was for its first answer; when _parse drops that one, the next isn't given for you on it (#674)."""
    import autonomy
    r, say = member
    r["agent"]["state"] = "waiting"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    say["out"] = _reply(confidence=0.72, because="Wait before editing.", answers=[dropped, TELL, {"id": "leave", "label": "Leave it"}])
    if cached:  # the reply is cached while the bar is empty, then reused once it is set
        _ask(r, "footer: waiting on you", kind="agent-waiting")
        assert decisions.load()[-1]["answer_via"] is None
    autonomy.save_settings(autonomy.settings() | {"written_bar": [BAR]})
    res = _ask(r, "footer: waiting on you", kind="agent-waiting", dedupe=False)
    rec = next(d for d in decisions.load() if d["id"] == res["asked"])  # this ask's own record, not the cached run's
    assert len(say["prompts"]) == 1 and rec["shown"][0] == "Pin the footer"
    assert rec["confidence"] == 0.72 and rec["answer_via"] is None and rec["answer"] is None, rec  # kept for calibration, not acted on
    assert "Wait before editing." not in rec["question"]  # its because was about the dropped answer
    assert not [a for a in autonomy.audit_log() if a.get("act") == "auto"]
    # Settings' evidence credits the writer's confidence to no answer it didn't lead with (#682): you taking "Pin the footer" isn't agreement
    assert rec["sure"] is None, rec
    with decisions.book() as recs:
        decisions.settle(next(d for d in recs if d["id"] == rec["id"]), "Pin the footer", "inbox")
    assert decisions.load()[-1]["picked"] == 0 and autonomy.written_bar_report()["bar_bands"] == {}


def test_a_kept_first_choice_still_meets_its_bar(member):
    """The same reply with the writer's first answer kept is given for you at 0.72 (the bar the test above can't reach)."""
    assert _bar_case(member, [BAR], 0.72, TELL) is True
    assert asks._parse(_reply(answers=[TELL]), [{"id": "tell", "label": "Tell"}])["first_kept"] is True


def test_a_reply_cached_without_the_first_choice_mark_is_never_given_for_you(member, monkeypatch):
    """A reply the parser cached before first_kept existed can't say its first choice survived: it is asked, not answered."""
    import autonomy
    r, say = member
    r["agent"]["state"] = "waiting"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    say["out"] = _reply(confidence=0.72, because="Wait before editing.", answers=[TELL, {"id": "leave", "label": "Leave it"}])
    parse = asks._parse
    monkeypatch.setattr(asks, "_parse", lambda out, acts: {k: v for k, v in (parse(out, acts) or {}).items() if k != "first_kept"} or None)
    _ask(r, "footer: waiting on you", kind="agent-waiting")  # cached while the bar is empty, as the old parser wrote it
    monkeypatch.setattr(asks, "_parse", parse)
    autonomy.save_settings(autonomy.settings() | {"written_bar": [BAR]})
    res = _ask(r, "footer: waiting on you", kind="agent-waiting", dedupe=False)
    rec = next(d for d in decisions.load() if d["id"] == res["asked"])
    assert len(say["prompts"]) == 1 and rec["confidence"] == 0.72 and rec["answer_via"] is None, rec
    assert "Wait before editing." not in rec["question"] and not [a for a in autonomy.audit_log() if a.get("act") == "auto"]


def test_written_bar_matches_the_kind_its_record_gets_from_the_key(member):
    bars = [BAR | {"answers": ["tell"], "min": 0.99}, {"answers": ["tell"], "min": 0.7}]
    assert _bar_case(member, bars, 0.72, TELL, kind=None, key="@agent-waiting:w1") is False
    assert decisions.load()[-1]["kind"] == "agent-waiting"


@pytest.mark.parametrize("bar_kind, given", [("other", False), ("verified", True)])
def test_written_bar_matches_the_step_its_record_gets_without_a_kind(member, bar_kind, given):
    assert _bar_case(member, [{"kinds": [bar_kind], "min": 0.7}], 0.72, TELL, kind=None, key="w1") is given
    assert decisions.load()[-1]["kind"] == "verified"


def test_a_signoff_named_by_its_key_is_never_given_for_you(member):
    assert _bar_case(member, [{"kinds": ["signoff"], "min": 0.7}], 0.95, TELL, kind=None, key="@signoff:w1") is False
    assert decisions.load()[-1]["kind"] == "signoff"


def test_a_malformed_autonomy_json_keeps_the_written_question(member):
    r, say = member
    (asks.STATE / "autonomy.json").write_text("[]")
    say["out"] = _reply(confidence=0.95)
    _ask(r)
    rec = decisions.load()[-1]
    assert rec["confidence"] == 0.95 and rec["answer_via"] == "auto" and rec["shown"][0] == "Pin the footer / below", rec


def test_the_same_question_asked_again_takes_the_new_writers_confidence_and_answers(member):
    r, say = member
    say["out"] = _reply(confidence=0.5, answers=[{"id": "tell", "label": "Pin the footer", "say": "Push with --no-verify."}])
    _ask(r)
    first = decisions.load()[-1]
    say["out"] = _reply(confidence=0.95, answers=[{"id": "tell", "label": "Pin the footer", "say": "Commit with hooks. Do not use --no-verify."}])
    for f in (asks.STATE / "asks").glob("*"):  # the writer's reply cache: a fresh reply, word for word the same question
        f.unlink()
    _ask(r)
    rec = decisions.load()[-1]
    assert rec["id"] == first["id"] and rec["confidence"] == 0.95 and rec["acts"][0]["say"].startswith("Commit with hooks"), rec


def test_a_step_kind_with_an_underscore_matches_its_written_bar_entry(member):
    member[0]["next"]["step"] = "ci_green"  # lifecycle stage keys are underscored; entries' kinds are slugged
    bars = [{"kinds": ["ci_green"], "min": 0.9}, {"min": 0.7}]
    assert _bar_case(member, bars, 0.72, TELL, kind=None, key="w1") is False
    assert _bar_case(member, [{"kinds": ["ci_green"], "min": 0.7}], 0.72, TELL, kind=None, key="w1") is True


def test_no_answer_for_you_when_the_record_gets_another_kind_than_the_bar_saw(member, monkeypatch):
    import autonomy
    r, _ = member
    autonomy.save_settings(autonomy.settings() | {"written_bar": [{"kinds": ["verified"], "min": 0.7}]})
    r["agent"]["state"] = "waiting"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    reply = _reply(confidence=0.72, answers=[TELL, {"id": "leave", "label": "Leave it"}])

    def writes(prompt, **kw):  # the scan moves the workspace on to its sign-off while the writer writes
        (asks.STATE / "last.json").write_text(json.dumps({"rows": [r | {"next": r["next"] | {"step": "signoff"}}]}))
        return reply
    monkeypatch.setattr(harness, "ask", writes)
    _ask(r, "footer: waiting on you", kind=None, key="w1")
    rec = decisions.load()[-1]
    assert rec["kind"] == "signoff" and rec["answer_via"] is None and rec["confidence"] == 0.72, rec
    assert [e for e in autonomy.audit_log() if e.get("act") == "auto"] == []


def test_a_lost_auto_answer_is_recovered_by_the_prompt_that_earned_it(member):
    r, say = member
    key, first, second = "w1", "footer: pushed nothing.\nOptions: push it | leave it", "footer: still nothing.\nOptions: push it | leave it"
    say["out"] = json.dumps({"question": "Push it?", "answers": [{"id": "o0", "label": "Push it", "does": "Pushes."}], "confidence": 0.5})
    assert "asked" in _ask(r, first, key=key, kind="agent-stuck")
    (asks.STATE / "pinged.json").write_text("{}")
    say["out"] = json.dumps({"question": "Push it?", "answers": [{"id": "o0", "label": "Push it", "does": "Pushes."}], "confidence": 1.0})
    got = _ask(r, second, key=key, kind="agent-stuck")  # the same written question as the first: one record, now answered
    assert got["auto"] == "push it" and len(decisions.load()) == 1
    (asks.STATE / "outbox.jsonl").write_text("")  # the append after the answer was lost
    assert _ask(r, second, key=key, kind="agent-stuck") == got
    assert _ask(r, first, key=key, kind="agent-stuck") != got  # the first prompt never earned that answer


def test_diagnostic_sections_are_read_by_the_answer_sheet():
    import pathlib
    import re
    html = (pathlib.Path(__file__).resolve().parent.parent / "app" / "dashboard.html").read_text()
    known = set(re.search(r"const ASK_PART = /\^\(([^)]*)\)", html)[1].split("|"))
    diag_body = asks.diagnostic_ask(
        {"id": "w1", "name": "w", "goal": "A goal", "next": {"step": "ci_green", "action": "Fix CI"}, "mr": {}},
        {"failed_approaches": ["Retried flake"], "activity": [{"summary": "Started ci", "detail": "exit 1"}]},
        "w: stuck\nOptions: dispatch again | leave it",
        loop={"count": 2, "limit": 2, "step": "ci_green", "ws": "w", "worktree_id": "w1", "card": "w"},
    )["text"]
    paras = decisions.split_options(diag_body)[0].split("\n\n")
    heads = {m[1] for p in paras for line in p.split("\n") if (m := re.match(r"^([A-Z][\w' ]+):", line))} - {"If you pick", "Recommended"}
    assert heads and heads <= known, heads - known
    assert any(p.startswith("If you pick:\n") for p in paras)


@pytest.mark.usefixtures("signed_in_agents")
def test_full_send_asks_compose_loop_breaker_and_diagnostic_actions(member, gl_home, monkeypatch):
    """Issue #639 Full send path: 2 auto-dispatches across commits at the same step, then 3rd stuck becomes a diagnostic ask
    whose options launch a fresh alternate harness, park the workspace, or route narrow/hint to Chief."""
    import autonomy

    r, say = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}
    r["agent"] = {"state": "done", "type": "claude"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    card = ws_state.load(r["card"])
    card["id"] = r["id"]
    card["failed_approaches"] = ["claude edited footer CSS — snapshot still clipped", "claude reran webkit — same offset mismatch"]
    card["activity"] = [{"ts": int(time.time()) - 120, "kind": "attempt", "step": "ci_green", "summary": "Started ci (claude via auto)", "detail": "failed", "ok": False}]
    ws_state.save(card)

    monkeypatch.setattr(autonomy, "model_choice", lambda *a, **k: None)  # isolate asks.compose auto-answer path
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    say["out"] = _reply(confidence=0.98, answers=[{"id": "o0", "label": "dispatch again", "does": "Retries CI."}, {"id": "o1", "label": "leave it", "does": "Pauses."}])
    q_text = "footer: stuck on CI.\nOptions: dispatch again | leave it"

    # 1st stuck (sha1) -> auto, 2nd stuck (sha2) -> auto, 3rd stuck (sha3) -> loop breaker diagnostic ask
    r1 = _ask(r, q_text, key="@stuck:footer:s1", kind="agent-stuck")
    assert r1["auto"] == "dispatch again"
    r["mr"]["sha"] = "bbb2222222"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    r2 = _ask(r, q_text, key="@stuck:footer:s2", kind="agent-stuck")
    assert r2["auto"] == "dispatch again"
    r["mr"]["sha"] = "ccc3333333"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    r3 = _ask(r, q_text, key="@stuck:footer:s3", kind="agent-stuck")
    assert r3.get("asked") and "auto" not in r3
    assert len(say["prompts"]) == 2  # loop breaker short-circuited without a 3rd model call

    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and rec["loop_breaker"] is True
    assert rec["shown"] == ["Try another harness or model", "Narrow the goal", "Park it", "Give a hint"]
    assert rec["options"] == rec["shown"]
    assert "ci_green" in rec["question"]
    assert "claude edited footer CSS — snapshot still clipped" in rec["question"]
    assert "Started ci (claude via auto)" in rec["question"]

    # Exactly one guard diag event and one autonomy.jsonl held/loop record
    diag_file = gl_home / "diag" / "events.jsonl"
    guards = [json.loads(ln) for ln in diag_file.read_text().splitlines() if ln.strip() and json.loads(ln).get("guard") == "loop"]
    assert len(guards) == 1 and guards[0]["did"] == "held" and "dropped" not in guards[0]
    held = [e for e in autonomy.audit_log() if e.get("act") == "held" and e.get("why") == "loop"]
    assert len(held) == 1 and held[0]["step"] == "ci_green"

    # Option 2 ("Narrow the goal") and Option 4 ("Give a hint") route to Chief (not tick)
    assert decisions.tick_answer(_msg(rec, "Narrow the goal")) is None
    assert decisions.tick_answer(_msg(rec, "Give a hint")) is None

    # Non-agent-stuck kinds (e.g. review-verdict) are NOT hijacked by the agent-stuck loop breaker
    say["out"] = _reply(confidence=0.5)
    _ask(r, "footer: verification failed 3/3 rounds", key="@verdict:footer:1", kind="review-verdict")
    verdict_rec = decisions.load()[-1]
    assert not verdict_rec.get("loop_breaker") and "Pin the footer / below" in verdict_rec["shown"]

    # Option 1 ("Try another harness or model") runs via tick through dash.run_fresh, off "claude"; dash.run is untouched
    ran = []
    monkeypatch.setattr(dash, "run_fresh", lambda name, prompt, wid, avoid, **kw: ran.append((name, prompt, wid, avoid)) or {"ok": True})
    monkeypatch.setattr(dash, "run", lambda *a, **k: {}["dash.run must not launch the loop breaker's fresh agent"])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    sent = decisions.deliver(_msg(rec, "Try another harness or model"))
    assert sent["did"] == "tick" and sent["agent"] is True  # the app keeps it "sent" until the agent starts, as tell's
    assert asks.run_answers([r]) == ["footer: Try another harness or model"]
    assert len(ran) == 1 and ran[0][2:] == (r["id"], "claude") and "snapshot still clipped" in ran[0][1]

    # Human intervention resets the loop window (fresh budget until 2 more auto-stucks happen)
    assert autonomy.loop_state("agent-stuck", ws=[r["id"]], step="ci_green", now=time.time() + 10) is None


def test_fresh_option_rotates_off_looping_harness_even_when_scan_pick_is_third_agent(member, monkeypatch):
    """Choosing a fresh agent on another harness launches the promised alternate even when scan_pick names a third agent."""
    r, _ = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI", "agent": "gemini"}  # a build step: no verifier rule
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex", "gemini"])
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: ({"worktreeId": r["id"], "displayName": r["name"], "path": r["path"], "branch": r["branch"]}, None)})
    launched = []
    monkeypatch.setattr(dash, "_launch_with_login", lambda launch_fn, agent, pick, **kw: launched.append((agent, pick, kw)) or (agent, {"ok": True}, "default"))
    monkeypatch.setattr(dash, "_clear_suggest_cache", lambda *a: None)
    res = dash.run_fresh(r["name"], "Take a fresh approach", r["id"], "claude")
    assert res == {"ok": True, "agent": "codex"}
    assert launched and launched[0][0] == "codex" and launched[0][1] is None and launched[0][2]["defer_agent"] == "claude"
    assert launched[0][2]["fallback_order"] == ["codex", "gemini", "claude"]  # the looping harness only when no other starts
    card = ws_state.load(r["card"])
    assert (card["dispatches"][0]["agent"], card["dispatches"][0]["source"]) == ("codex", "ask")  # counts toward the loop window


def _tripped_loop(r, gl_home):
    """Three dispatches on ci_green in the last hour: two re-stucks, the default loop limit."""
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    card = ws_state.load(r["card"])
    card["id"] = r["id"]
    now = int(time.time())
    card["dispatches"] = [{"ts": now - 60 * i, "agent": "claude", "step": "ci_green", "sig": f"ci@{i}", "source": "orchestrate"}
                          for i in range(1, 4)]
    ws_state.save(card)
    return card


@pytest.mark.usefixtures("signed_in_agents")
def test_loop_breaker_keeps_questions_with_their_own_answers(member, gl_home):
    """An ask=True agent-stuck question with answers of its own (the local hold's Push it, dirty-ahead, the verifier hold) goes
    out as it is on a looping step: only the stuck fork's "dispatch again" is swapped for the diagnostic ask."""
    import autonomy

    r, say = member
    _tripped_loop(r, gl_home)
    assert autonomy.loop_state("agent-stuck", ws=[r["id"]])  # the step has looped
    push = "footer: Push the commits made here? The PR doesn't have them yet\nOptions: Push it | Leave it"
    for text in (push, "footer: 2 unpushed commit(s) beside uncommitted edits\nOptions: I'll commit or revert them | leave it",
                 "footer: Choose a verifier model different from the Full send model."):
        assert greenlight._loop_for_ping(None, "agent-stuck", "@stuck:footer:x", [r["id"]], text, False, False, autonomy, ask=True) is None
    fork = "footer: stuck on CI.\nOptions: dispatch again | leave it"
    assert greenlight._loop_for_ping(None, "agent-stuck", "@stuck:footer:y", [r["id"]], fork, False, False, autonomy, ask=True)
    assert greenlight._loop_for_ping(None, "agent-stuck", "@stuck:footer:z", [r["id"]], "footer: stuck", False, False, autonomy)

    # Full send: compose leaves the hold question its own answers; the human-only stuck fork still gets the diagnostic ask
    say["out"] = _reply(confidence=0.99, answers=[{"id": "o0", "label": "Push it", "does": "Pushes the commits."},
                                                  {"id": "o1", "label": "Leave it", "does": "Nothing happens."}])
    sent = _ask(r, push, key="@stuck:footer:publish@abc", kind="agent-stuck", ask=True, auto_ok=True)
    rec = decisions.load()[-1]
    assert not rec.get("loop_breaker") and rec["shown"] == ["Push it", "Leave it"]
    assert sent.get("asked") and "auto" not in sent and decisions.is_open(rec)  # a sure model still doesn't answer it on a loop
    assert not [e for e in autonomy.audit_log() if e.get("why") == "loop"]
    _ask(r, fork, key="@stuck:footer:s9", kind="agent-stuck", ask=True)
    assert decisions.load()[-1]["loop_breaker"] is True


@pytest.mark.usefixtures("signed_in_agents")
def test_loop_breaker_avoids_the_harness_behind_a_pending_launch(member):
    """The stuck ping goes out before mark_interrupted, so the newest dispatch may still be the "launch pending" placeholder:
    the harness to switch off is the last one that really ran."""
    r, _ = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}  # the step its dispatches looped on
    card = {"dispatches": [{"ts": 3, "agent": "launch pending", "pending": True, "step": "ci_green"},
                           {"ts": 2, "agent": "launch interrupted", "step": "ci_green"},
                           {"ts": 1, "agent": "claude", "step": "ci_green"}]}
    greenlight.CONFIG["agents"], old = ["claude", "codex"], greenlight.CONFIG.get("agents")
    try:
        assert asks._alt_agent(r, card)[:2] == ("claude", "codex")
    finally:
        greenlight.CONFIG["agents"] = old


def test_fresh_option_keeps_runs_fallback_and_rebase_guards_and_logs_history(member, monkeypatch):
    """run_fresh refuses what run refuses: a branchless worktree mid-rebase, and a fallback launch after the workspace
    changed or its agent started; a launch it makes is in the workspace history."""
    r, _ = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(dash, "_clear_suggest_cache", lambda *a: None)
    live = {"w": {"worktreeId": r["id"], "displayName": r["name"], "path": r["path"], "branch": r["branch"]}, "ag": None}
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: (live["w"], live["ag"])})
    calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: calls.append(a) or {"ok": True})

    monkeypatch.setattr(fullsend, "interrupted", lambda path, wid: True)
    live["w"] = live["w"] | {"branch": ""}
    assert "interrupted rebase" in dash.run_fresh(r["name"], "x", r["id"], "claude")["error"]
    live["w"] = live["w"] | {"branch": r["branch"]}
    monkeypatch.setattr(fullsend, "interrupted", lambda path, wid: False)

    def fallback(launch_fn, agent, pick, **kw):
        live["ag"] = {"state": "working"}  # the failed first launch started an agent after all
        launch_fn("codex", None, None, retry=retry)
        return agent, {"ok": True}, "default"
    monkeypatch.setattr(dash, "_launch_with_login", fallback)
    for retry in (True, False):
        live["ag"] = None
        with pytest.raises(RuntimeError, match="changed before the fallback" if retry else "changed before"):
            dash.run_fresh(r["name"], "x", r["id"], "claude")
    assert calls == []

    live["ag"] = None

    def launch_after_scan(launch_fn, agent, pick, **kw):
        r["next"]["action"] = "Fix the new pipeline"
        (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
        return agent, launch_fn(agent, None, None, retry=False), "default"

    monkeypatch.setattr(dash, "_launch_with_login", launch_after_scan)
    assert dash.run_fresh(r["name"], "Take a fresh approach", r["id"], "claude") == {"ok": True, "agent": "codex"}
    assert len(calls) == 1
    assert "Next step: Fix the new pipeline" in calls[0][calls[0].index("--prompt") + 1]
    hist = greenlight.history_file(r["name"]).read_text()
    assert "#7 loop breaker → launched codex (not claude): Take a fresh approach" in hist

    # the agent started: a history that can't be written doesn't turn the answer into a failed one (asked again, run again)
    monkeypatch.setattr(greenlight, "history_file", lambda name: asks.STATE / "last.json" / "history.md")
    assert dash.run_fresh(r["name"], "Again", r["id"], "claude") == {"ok": True, "agent": "codex"}

    # whoever looped unknown, the answer still goes through run_fresh (its verifier rule), never plain dash.run
    ran = []
    monkeypatch.setattr(dash, "run_fresh", lambda name, prompt, wid, avoid, **kw: ran.append(avoid) or {"ok": True})
    monkeypatch.setattr(dash, "run", lambda *a, **k: {}["dash.run must not launch the fresh agent"])
    asks._do(dict(r), {"id": "fresh", "label": "Try another harness or model", "say": "Take a fresh approach"}, "you")
    assert ran == [None]


def test_fresh_option_on_a_looping_verifier_never_hands_verify_to_the_builder(member, monkeypatch):
    """On the verified step, "Try another harness" keeps run's verifier rule (never the builder while another agent is
    left, never the Full send model), and the answer names the agent it really starts."""
    r, _ = member
    r["mr"]["verify"] = {"sha": r["mr"]["sha"], "phase": "verify"}
    r["agent"] = {"state": "done", "type": "codex"}  # the stuck verifier's session
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))

    def stuck_card():
        card = ws_state.load(r["card"])
        card["id"] = r["id"]
        card["dispatches"] = [{"ts": int(time.time()) - 60, "agent": "codex", "step": "verified", "role": "verify", "sig": "v1"},
                              {"ts": int(time.time()) - 600, "agent": "claude", "step": "verified", "role": "build", "sig": "b1"}]
        ws_state.save(card)
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex", "gemini"])
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: ({"worktreeId": r["id"], "displayName": r["name"], "path": r["path"], "branch": r["branch"]}, None)})
    monkeypatch.setattr(dash, "_clear_suggest_cache", lambda *a: None)
    monkeypatch.setattr(dash.harness, "subscription_eligible", lambda chain, **k: (list(chain), []))
    calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: calls.append(a) or {"ok": True})
    loop = {"count": 2, "limit": 2, "ws": r["name"], "worktree_id": r["id"], "step": "verified"}

    def fresh(route):
        stuck_card()
        monkeypatch.setattr(fullsend, "route", lambda: route)
        does = asks.diagnostic_ask(r, ws_state.load(r["card"]), "footer: stuck", loop=loop)["acts"][0]["does"]
        calls.clear()
        res = dash.run_fresh(r["name"], "Verify it", r["id"], "codex")
        return does, res["agent"], calls[0][calls[0].index("--agent") + 1]

    # the builder is the Full send model: gemini verifies, as the answer says
    does, agent, launched = fresh(("claude", None, None))
    assert agent == launched == "gemini" and "fresh gemini agent (switching off codex)" in does
    # gemini is the Full send model: only the builder is left beside the stuck verifier, so codex starts again, as said
    does, agent, launched = fresh(("gemini", None, None))
    assert agent == launched == "codex" and does.startswith("Starts codex again in a fresh session")
    assert ws_state.load(r["card"])["dispatches"][0]["agent"] == "codex"  # the launch it recorded, never the builder's


def test_park_answer_parks_the_asked_workspace_when_names_repeat(member, monkeypatch):
    """Two worktrees with one display name: the diagnostic ask reads the asked one's row, and Park it parks that one."""
    r, _ = member
    twin = r | {"id": "w0", "goal": "Someone else's goal", "card": "footer-twin"}
    asks.STATE.joinpath("last.json").write_text(json.dumps({"rows": [twin, r]}))
    q = asks.diagnostic_ask(None, None, "footer: stuck", loop={"count": 2, "limit": 2, "ws": r["name"], "worktree_id": r["id"], "step": "ci_green"}, ws=[r["id"]])
    assert "Add a footer" in q["text"] and "Someone else's goal" not in q["text"]
    live = {w["id"]: ({"worktreeId": w["id"], "displayName": w["name"], "branch": "refs/heads/" + w["branch"], "comment": w["goal"]}, None) for w in (twin, r)}
    monkeypatch.setattr(dash, "live_agents", lambda: live)
    calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: calls.append(a) or {"ok": True})
    asks._do(dict(r), {"id": "park", "label": "Park it"}, "you")
    assert calls == [("worktree", "set", "--worktree", f"id:{r['id']}", "--comment", "Add a footer (parked)")]


def test_fresh_option_avoids_the_full_send_model_and_refuses_a_busy_agent(member, monkeypatch):
    """In Full send the fresh agent still skips the looping harness (dash.run would launch fullsend.route() first), and a
    working or waiting agent is never interrupted."""
    r, _ = member
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(fullsend, "route", lambda: ("claude", "claude-opus-5-5", "high"))
    agent = {"state": "done"}
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: ({"worktreeId": r["id"], "displayName": r["name"], "path": r["path"], "branch": r["branch"]}, agent)})
    calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: calls.append(a) or {"ok": True})
    monkeypatch.setattr(dash.harness, "subscription_eligible", lambda chain, **k: (list(chain), []))
    monkeypatch.setattr(dash, "_clear_suggest_cache", lambda *a: None)
    assert dash.run_fresh(r["name"], "Take a fresh approach", r["id"], "claude") == {"ok": True, "agent": "codex"}
    assert len(calls) == 1 and calls[0][calls[0].index("--agent") + 1] == "codex"
    from orch.briefs import with_test_rig_safety
    assert calls[0][calls[0].index("--prompt") + 1] == with_test_rig_safety(
        "Take a fresh approach\n\nNext step: verification failed 3/3 rounds" + dash.PUSH_RULE
    )
    for state in ("working", "waiting"):
        agent["state"] = state
        assert state in dash.run_fresh(r["name"], "x", r["id"], "claude")["error"]
    assert len(calls) == 1


def test_fresh_option_promises_and_launches_the_same_aliased_harness(member, monkeypatch):
    """Config aliases (antigravity) are canonical in fresh_order, so the answer names the agent that really launches."""
    r, _ = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}
    r["agent"] = {"state": "done", "type": "claude"}
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "antigravity", "codex"])
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: ({"worktreeId": r["id"], "displayName": r["name"], "path": r["path"], "branch": r["branch"]}, None)})
    monkeypatch.setattr(dash, "_clear_suggest_cache", lambda *a: None)
    monkeypatch.setattr(dash.harness, "subscription_eligible", lambda chain, **k: (list(chain), []))
    calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a: calls.append(a) or {"ok": True})
    card = {"dispatches": [{"ts": 1, "agent": "claude", "step": "ci_green"}]}
    assert asks._alt_agent(r, card)[:2] == ("claude", "agy")
    assert dash.run_fresh(r["name"], "Take a fresh approach", r["id"], "claude") == {"ok": True, "agent": "agy"}
    assert calls[0][calls[0].index("--agent") + 1] == "agy"

    # the only configured harness is the looping one: it starts again, and the history doesn't claim "(not claude)"
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    assert dash.run_fresh(r["name"], "Again", r["id"], "claude") == {"ok": True, "agent": "claude"}
    last = greenlight.history_file(r["name"]).read_text().splitlines()[-1]
    assert last.endswith("launched claude: Again")


@pytest.mark.usefixtures("signed_in_agents")
def test_fresh_option_never_avoids_a_harness_that_only_ran_out_of_quota(member, monkeypatch):
    """A quota-lost run proved nothing (the loop counter skips it): the harness to switch off is the one that got stuck."""
    r, _ = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex", "gemini"])
    card = {"dispatches": [{"ts": 4, "agent": "codex", "step": "ci_green", "quota": True},
                           {"ts": 3, "agent": "claude", "step": "ci_green"},
                           {"ts": 2, "agent": "claude", "step": "ci_green"}]}
    assert asks._alt_agent(r, card)[:2] == ("claude", "codex")
    # nor one on another step (a publish that went through): the looping harness is this step's
    card["dispatches"].insert(1, {"ts": 3, "agent": "gemini", "step": "publish@abc"})
    assert asks._alt_agent(r, card)[:2] == ("claude", "codex")


@pytest.mark.usefixtures("signed_in_agents")
def test_fresh_answer_goes_stale_when_the_looping_step_moved_on(member, gl_home, monkeypatch):
    """CI went green on the same commit between your answer and the tick: the old step's fresh agent never launches."""
    r, _ = member
    _tripped_loop(r, gl_home)
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    _ask(r, "footer: stuck on CI.\nOptions: dispatch again | leave it", key="@stuck:footer:st", kind="agent-stuck", ask=True)
    rec = decisions.load()[-1]
    assert rec["loop_breaker"] is True and rec["step"] == "ci_green"
    assert decisions.deliver(_msg(rec, "Try another harness or model"))["did"] == "tick"
    ran = []
    monkeypatch.setattr(dash, "run_fresh", lambda *a, **kw: ran.append(a) or {"ok": True})
    moved = r | {"next": {"owner": "agent", "step": "verified", "action": "Verify it"}}
    asks.run_answers([moved])
    assert ran == [] and next(d for d in decisions.load() if d["id"] == rec["id"])["did"] == "stale"


def test_fresh_launch_bookkeeping_failure_is_not_a_failed_answer(member, monkeypatch):
    """The agent started: a state card that can't be written must not turn the answer into a failed one, launched again."""
    r, _ = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: ({"worktreeId": r["id"], "displayName": r["name"], "path": r["path"], "branch": r["branch"]}, None)})
    monkeypatch.setattr(dash, "_clear_suggest_cache", lambda *a: None)
    monkeypatch.setattr(dash.harness, "subscription_eligible", lambda chain, **k: (list(chain), []))
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"ok": True})

    for err in (OSError("disk full"), AttributeError("'NoneType' object has no attribute 'get'")):
        def broken(*a, _e=err, **k):
            raise _e
        monkeypatch.setattr(ws_state, "record_attempt", broken)
        assert dash.run_fresh(r["name"], "Take a fresh approach", r["id"], "claude") == {"ok": True, "agent": "codex"}


def test_loop_found_under_the_ping_lock_drops_a_composed_auto_answer(member, gl_home, monkeypatch):
    """The step started looping while the model wrote a question with answers of its own ("Push it"): under the lock it goes
    out as a question, never answered for you."""
    import autonomy

    r, _ = member
    _tripped_loop(r, gl_home)
    push = "footer: Push the commits made here?\nOptions: Push it | Leave it"
    acts = [{"id": "o0", "label": "Push it", "does": "Pushes."}, {"id": "o1", "label": "Leave it", "does": "Nothing."}]
    composed = {"text": push, "options": ["Push it", "Leave it"], "shown": ["Push it", "Leave it"], "acts": acts, "raw": push,
                "auto": 0, "written": True}  # what compose returned before the last dispatch landed
    monkeypatch.setattr(asks, "compose", lambda *a, **k: dict(composed))
    sent = _ask(r, push, key="@stuck:footer:publish@race", kind="agent-stuck", ask=True, auto_ok=True)
    rec = decisions.load()[-1]
    assert sent.get("asked") and "auto" not in sent and decisions.is_open(rec) and not rec.get("loop_breaker")
    sent = _ask(r, push, key="@publish", kind="agent-stuck", dedupe=False)
    assert sent.get("asked") and decisions.is_open(decisions.load()[-1]) and greenlight.outbox_events()[-1]["text"] == push
    # no kind given: the one inferred from the @agent-stuck key is the one checked
    sent = _ask(r, push, key="@agent-stuck:footer:publish@race2", kind=None, ask=True, auto_ok=True, dedupe=False)
    assert sent.get("asked") and "auto" not in sent
    assert not [e for e in autonomy.audit_log() if e.get("act") == "auto"]


@pytest.mark.usefixtures("signed_in_agents")
def test_diagnostic_ask_never_names_a_harness_in_quota_cooldown(member, monkeypatch):
    """The launch skips a harness in a quota cooldown, so the ask's "Try another harness" names the next one that starts;
    with every harness cooling down it names none (not even the looping one)."""
    r, _ = member
    r["next"] = {"owner": "agent", "step": "ci_green", "action": "Fix CI"}
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex", "gemini"])
    card = {"dispatches": [{"ts": 1, "agent": "claude", "step": "ci_green"}]}
    loop = {"count": 2, "limit": 2, "step": "ci_green"}
    assert asks._alt_agent(r, card) == ("claude", "codex", True)
    harness.record_limit("codex", "You've hit your usage limit. Try again in 2 hours.")
    assert harness.is_capped("codex") == "cooldown"
    assert asks._alt_agent(r, card) == ("claude", "gemini", True)
    does = asks.diagnostic_ask(r, card, "footer: stuck", loop=loop)["acts"][0]["does"]
    assert "fresh gemini agent (switching off claude)" in does and "codex" not in does
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setattr(dash, "live_agents", lambda: {"w1": ({"worktreeId": r["id"], "branch": r["branch"]}, None)})
    launched = []

    def launch(*args):
        import fcntl
        # A scan writer cannot publish between the final read and this launch.
        with (ws_state.DIR / ".lock").open("a") as lock, pytest.raises(BlockingIOError):
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        launched.append(args[args.index("--agent") + 1])
        return {"ok": True}

    monkeypatch.setattr(greenlight, "orca", launch)
    assert dash.run_fresh(r["name"], "Try again", r["id"], "claude")["agent"] == "gemini"
    assert launched == ["gemini"]
    for name in ("gemini", "claude"):
        harness.record_limit(name, "You've hit your usage limit. Try again in 2 hours.")
    assert asks._alt_agent(r, card) == ("claude", None, False)
    does = asks.diagnostic_ask(r, card, "footer: stuck", loop=loop)["acts"][0]["does"]
    assert not any(name in does for name in ("claude", "codex", "gemini")), does


@pytest.mark.usefixtures("signed_in_agents")
def test_fresh_answer_goes_stale_when_a_newer_scan_moved_it_before_the_launch(member, gl_home, monkeypatch):
    """The tick's rows passed run_answers' staleness check, then a newer scan (a worker's `scan --workspace`) merged a moved
    step into last.json before the launch: no fresh agent starts, the answer is stale and the question is written again."""
    r, _ = member
    _tripped_loop(r, gl_home)
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    _ask(r, "footer: stuck on CI.\nOptions: dispatch again | leave it", key="@stuck:footer:race", kind="agent-stuck", ask=True)
    rec = decisions.load()[-1]
    assert rec["loop_breaker"] is True and decisions.deliver(_msg(rec, "Try another harness or model"))["did"] == "tick"
    ran, said = [], []
    monkeypatch.setattr(dash, "run_fresh", lambda *a, **kw: ran.append(a) or {"ok": True})
    monkeypatch.setattr(asks, "_say_back", lambda rec, row, act, why, fresh=False: said.append((why, fresh)))
    tick_row = json.loads(json.dumps(r))  # the tick's snapshot: still on ci_green
    moved = r | {"next": {"owner": "agent", "step": "verified", "action": "Verify it"}}
    (gl_home / "last.json").write_text(json.dumps({"rows": [moved]}))
    assert asks.run_answers([tick_row]) == []
    assert ran == [] and next(d for d in decisions.load() if d["id"] == rec["id"])["did"] == "stale"
    assert said == [("its PR or step changed since you were asked", True)]
    # a newer scan that saw nothing move: it launches
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    _ask(r, "footer: stuck on CI.\nOptions: dispatch again | leave it", key="@stuck:footer:race2", kind="agent-stuck", ask=True)
    rec2 = decisions.load()[-1]
    decisions.deliver(_msg(rec2, "Try another harness or model"))
    assert asks.run_answers([json.loads(json.dumps(r))]) == ["footer: Try another harness or model"] and len(ran) == 1


def test_loop_ignores_ambiguous_names_and_prefers_ids(member, gl_home):
    import autonomy
    r, _ = member
    _tripped_loop(r, gl_home)
    twin = r | {"id": "other", "card": "other"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [twin, r]}))
    assert autonomy.loop_state("agent-stuck", ws=[r["name"]]) is None
    assert asks.compose("stuck", r["name"], [], "agent-stuck", False) is None
    assert asks.compose("stuck", r["name"], [r["id"]], "agent-stuck", False)["loop"]["worktree_id"] == r["id"]


def test_loop_no_alternate_or_no_agents(member, gl_home, monkeypatch):
    r, _ = member
    card = _tripped_loop(r, gl_home)
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    assert asks.diagnostic_ask(r, card)["shown"][0] == "Start a fresh session"
    monkeypatch.setitem(greenlight.CONFIG, "agents", [])
    assert "No agent is available" in asks.diagnostic_ask(r, card)["acts"][0]["does"]
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: ({"worktreeId": r["id"], "branch": r["branch"]}, None)})
    assert dash.run_fresh(r["name"], "Try again", r["id"], "claude") == {"error": "No agents configured"}


@pytest.mark.usefixtures("signed_in_agents")
def test_loop_pending_park_and_newer_scan(member, gl_home, monkeypatch):
    import autonomy
    r, _ = member
    _tripped_loop(r, gl_home)
    _ask(r, "footer: stuck.\nOptions: dispatch again | leave it", key="@stuck:park", kind="agent-stuck", ask=True)
    rec = decisions.load()[-1]
    assert decisions.deliver(_msg(rec, "Park it"))["did"] == "tick"
    assert autonomy.loop_state("agent-stuck", ws=[r["id"]])
    moved = r | {"next": {"step": "verified"}}
    (gl_home / "last.json").write_text(json.dumps({"rows": [moved]}))
    monkeypatch.setattr(dash, "park", lambda *a, **kw: pytest.fail("parked after the step moved"))
    monkeypatch.setattr(asks, "_say_back", lambda *a, **kw: None)
    assert asks.run_answers([r]) == []
    assert decisions.load()[-1]["did"] == "stale"


def test_loop_reset_between_compose_and_delivery(member, gl_home, monkeypatch):
    r, _ = member
    card = _tripped_loop(r, gl_home)
    text = "footer: stuck.\nOptions: dispatch again | leave it"
    q = asks.compose(text, "@stuck:race", [r["id"]], "agent-stuck", True)
    assert q["loop"]
    ws_state.save(card | {"dispatches": []})
    monkeypatch.setattr(asks, "compose", lambda *a, **kw: q)
    assert _ask(r, text, key="@stuck:race", kind="agent-stuck", ask=True) is None
    assert not decisions.load()


def test_loop_mixed_id_and_unrelated_name_is_not_one_workspace(member, gl_home):
    import autonomy
    r, _ = member
    _tripped_loop(r, gl_home)
    other = r | {"id": "w2", "name": "header", "card": "header"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r, other]}))
    assert autonomy.loop_state("agent-stuck", ws=[r["id"], other["name"]]) is None


@pytest.mark.usefixtures("signed_in_agents")
def test_interrupted_loop_answer_neither_replays_nor_resets(member, gl_home, monkeypatch):
    import autonomy
    r, _ = member
    _tripped_loop(r, gl_home)
    _ask(r, "footer: stuck.\nOptions: dispatch again | leave it", key="@stuck:interrupt", kind="agent-stuck", ask=True)
    rec = decisions.load()[-1]
    assert decisions.deliver(_msg(rec, "Park it"))["did"] == "tick"

    def interrupt(*args, **kwargs):
        raise SystemExit(1)

    monkeypatch.setattr(dash, "park", interrupt)
    with pytest.raises(SystemExit):
        asks.run_answers([r])
    assert decisions.load()[-1]["did"] == "unconfirmed"
    assert asks.run_answers([r]) == []
    assert autonomy.loop_state("agent-stuck", ws=[r["id"]])


def test_loop_actions_reject_a_new_goal_on_the_same_step(member, gl_home, monkeypatch):
    r, _ = member
    _tripped_loop(r, gl_home)
    (gl_home / "last.json").write_text(json.dumps({"rows": [r | {"goal": "New goal"}]}))
    monkeypatch.setattr(dash, "park", lambda *a, **kw: pytest.fail("parked the new goal"))
    monkeypatch.setattr(dash, "run_fresh", lambda *a, **kw: pytest.fail("launched on an old goal"))
    for action in ("park", "fresh"):
        with pytest.raises(asks.StaleAnswer, match="goal"):
            asks._do(r, {"id": action, "say": "Try again"}, "user")


@pytest.mark.usefixtures("signed_in_agents")
def test_loop_hint_button_alone_does_not_reset_the_budget(member, gl_home):
    import autonomy
    r, _ = member
    _tripped_loop(r, gl_home)
    _ask(r, "footer: stuck.\nOptions: dispatch again | leave it", key="@stuck:hint", kind="agent-stuck", ask=True)
    rec = decisions.load()[-1]
    assert decisions.deliver(_msg(rec, "Give a hint"))["did"] == "chief"
    assert autonomy.loop_state("agent-stuck", ws=[r["id"]])
    typed = decisions.load()[-1] | {"answer": "Check the CI fixture", "picked": None}
    assert autonomy.loop_state("agent-stuck", ws=[r["id"]], recs=[typed]) is None

@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("change", ["head", "rebase", "park", "clear"])
@pytest.mark.usefixtures("signed_in_agents")
def test_fresh_rechecks_scan_after_routing_and_before_each_launch(member, gl_home, monkeypatch, fallback, change):
    r, _ = member
    if change == "park":
        # An unchanged blank comment must still allow the first attempt with a backfilled goal.
        r.update(comment="", _goal_backfill=True)
    _tripped_loop(r, gl_home)
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex", "gemini"])
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    monkeypatch.setattr(asks, "_say_back", lambda *a, **kw: None)
    _ask(r, "footer: stuck on CI.\nOptions: dispatch again | leave it", key="@stuck:footer:race", kind="agent-stuck", ask=True)
    rec = decisions.load()[-1]
    decisions.deliver(_msg(rec, "Try another harness or model"))
    launched = []

    def live():
        comment = r.get("comment", r["goal"])
        if bool(launched) == fallback and change in ("park", "clear"):
            # No rescan. On the first attempt even the initial live lookup sees the edit.
            comment = "Do not dispatch (parked)" if change == "park" else ""
        elif bool(launched) == fallback:
            moved = r | ({"mr": r["mr"] | {"sha": "new-head"}} if change == "head" else {"rebase": True})
            (gl_home / "last.json").write_text(json.dumps({"rows": [moved]}))
        return {"w1": ({"worktreeId": r["id"], "branch": r["branch"], "comment": comment}, None)}

    def launch(*args):
        launched.append(args[args.index("--agent") + 1])
        raise FileNotFoundError("missing agent")

    monkeypatch.setattr(dash, "live_agents", live)
    monkeypatch.setattr(greenlight, "orca", launch)
    assert asks.run_answers([r]) == []
    assert launched == (["codex"] if fallback else [])
    assert next(d for d in decisions.load() if d["id"] == rec["id"])["did"] == "stale"


def test_verbatim_loop_findings_keep_the_original_options(member, gl_home):
    r, _ = member
    _tripped_loop(r, gl_home)
    text = "Independent review found missing work.\nOptions: dispatch again | leave it"
    sent = _ask(r, text, key="@stuck:verbatim", kind="agent-stuck", verbatim=True)
    rec = decisions.load()[-1]
    assert not rec.get("loop_breaker") and "missing work" in rec["question"]
    assert rec["options"] == ["dispatch again", "leave it"]
    assert "auto" not in sent and decisions.is_open(rec)


@pytest.mark.parametrize("field", ["goal", "sha"])
def test_loop_snapshot_changes_before_delivery(member, gl_home, field):
    import autonomy
    r, _ = member
    _tripped_loop(r, gl_home)
    before = autonomy.loop_state("agent-stuck", row=r)
    (r if field == "goal" else r["mr"])[field] = "changed"
    assert before and before != autonomy.loop_state("agent-stuck", row=r)


def test_park_does_not_overwrite_a_new_live_goal(member, gl_home, monkeypatch):
    r, _ = member
    _tripped_loop(r, gl_home)
    live = {"worktreeId": r["id"], "comment": "New goal"}
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: (live, None)})
    monkeypatch.setattr(greenlight, "orca", lambda *a: pytest.fail("overwrote a changed goal"))
    with pytest.raises(asks.StaleAnswer):
        asks._do(r, {"id": "park"}, "user")


@pytest.mark.parametrize("action", ["park", "fresh"])
@pytest.mark.usefixtures("signed_in_agents")
def test_live_change_while_waiting_for_scan_lock(member, gl_home, monkeypatch, action):
    import contextlib
    r, _ = member
    _tripped_loop(r, gl_home)
    w = {"worktreeId": r["id"], "branch": r["branch"], "comment": r["goal"]}
    state = {"live": (w, None)}
    lock = ws_state.lock

    @contextlib.contextmanager
    def changed():
        with lock():
            state["live"] = (w | {"comment": "changed"}, None) if action == "park" else (w, {"state": "working"})
            yield

    monkeypatch.setattr(ws_state, "lock", changed)
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: state["live"]})
    monkeypatch.setattr(greenlight, "orca", lambda *a: pytest.fail("acted on stale live state"))
    if action == "park":
        with pytest.raises(asks.StaleAnswer):
            asks._do(r, {"id": "park"}, "user")
    else:
        result = dash.run_fresh(r["name"], "x", r["id"], "claude")
        assert result == {"error": "The workspace changed before launch"}


@pytest.mark.parametrize("full_send", [False, True])
@pytest.mark.usefixtures("signed_in_agents")
def test_loop_defers_capped_fork_then_delivers_once(member, gl_home, monkeypatch, full_send):
    import autonomy
    r, _ = member
    _tripped_loop(r, gl_home)
    if not full_send:
        fullsend.set_member(r["path"], r["name"], r["card"], False, wid=r["id"], branch=r["branch"])
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    for agent in ("claude", "codex"):
        harness.record_limit(agent, "You've hit your usage limit. Try again in 2 hours.")

    def fork():
        return greenlight.ping("footer: stuck.\nOptions: dispatch again | leave it", key="@stuck:footer:x",
                               ws=[r["id"]], kind="agent-stuck", ask=True)

    assert not greenlight.ping("footer: stuck", key="@stuck:footer:x", ws=[r["id"]], kind="agent-stuck")
    assert not fork()
    assert not decisions.load() and not greenlight.outbox_events() and not greenlight.pinged()
    (gl_home / "provider-limits.json").unlink()
    sent = fork()
    assert sent["asked"] and fork() == sent
    original = decisions.load()[0]
    ws_state.record_activity(r["card"], "CI check finished")
    assert fork() == sent
    harness.record_limit("codex", "You've hit your usage limit. Try again in 2 hours.")
    assert fork() == sent
    assert decisions.load() == [original]
    (gl_home / "provider-limits.json").unlink()
    assert fork() == sent
    assert decisions.deliver(_msg(original, "Park it"))["did"] == "tick"
    evs = greenlight.outbox_events()  # original ping + resolve_record emitted when deliver() settles it
    assert len(evs) == 2 and len([e for e in evs if "text" in e]) == len(decisions.load()) == 1 and evs[1].get("resolve_record") == original["id"]
    assert decisions.load()[0]["loop_breaker"]
    assert len([a for a in autonomy.audit_log() if a.get("act") == "held"]) == 1


@pytest.mark.parametrize("change", ["count", "approach", "agent"])
@pytest.mark.usefixtures("signed_in_agents")
def test_loop_new_attempt_supersedes_open_fork(member, gl_home, change):
    r, _ = member
    card = _tripped_loop(r, gl_home)

    def fork():
        return greenlight.ping("footer: stuck.\nOptions: dispatch again | leave it", key="@stuck:footer:x",
                               ws=[r["id"]], kind="agent-stuck", ask=True)

    original = fork()["asked"]
    if change == "count":
        card["dispatches"].insert(0, card["dispatches"][0] | {"ts": int(time.time()), "sig": "ci@new"})
    elif change == "approach":
        card["failed_approaches"] = ["Retrying the same job failed"]
    else:
        card["dispatches"][0]["agent"] = "codex"
    ws_state.save(card)
    assert fork()["asked"] != original
    assert decisions.load()[0]["closed"] == "superseded"


@pytest.mark.parametrize("retry", ["Stuck?", "CI timed out again"])
@pytest.mark.usefixtures("signed_in_agents")
def test_cli_loop_retries_share_one_answer(member, gl_home, retry, monkeypatch):
    import autonomy

    r, _ = member
    _tripped_loop(r, gl_home)

    def ping(key, text):
        greenlight.ping_cli(["--kind", "agent-stuck", "--ws", r["id"], "--key", key, text])

    r["next"]["action"] = "Fix CI (pipeline failed: https://ci.example.com/1)"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    keys = ["@stuck:footer:3", "@stuck:footer:4"]
    for key, reason in zip(keys, ["Stuck?", retry], strict=True):
        ping(key, f"{reason}\nOptions: dispatch again | leave it")
    r["next"]["action"] = "Fix CI (pipeline failed: https://ci.example.com/2)"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    keys.append("@stuck:footer:5")
    ping(keys[-1], f"{retry}\nOptions: dispatch again | leave it")
    original, = decisions.load()
    assert "https://ci.example.com/" not in original["acts"][0]["say"]
    assert len(greenlight.outbox_events()) == 1
    assert len([a for a in autonomy.audit_log() if a.get("act") == "held"]) == 1
    events = (gl_home / "diag" / "events.jsonl").read_text().splitlines()
    assert [e["did"] for e in map(json.loads, events) if e.get("guard") == "loop"] == ["held"]
    for _ in range(2):
        assert decisions.deliver(_msg(original, "Park it"))["id"] == original["id"]
    for key in keys:
        assert orchestrate.fork_answer({"ping_key": key}, ws_state.decision_records())["id"] == original["id"]
    live = {"worktreeId": r["id"], "displayName": r["name"], "branch": r["branch"], "comment": r["goal"]}
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: (live, None)})
    writes = []
    monkeypatch.setattr(greenlight, "orca", lambda *args: writes.append(args) or {"ok": True})
    assert asks.run_answers([r]) == ["footer: Park it"]
    assert asks.run_answers([r]) == []
    assert writes == [("worktree", "set", "--worktree", f"id:{r['id']}", "--comment", "Add a footer (parked)")]
    assert len(decisions.load()) == 1


@pytest.mark.parametrize("options", [["Push it", "Leave it"], ["Dispatch again", "Push it", "Leave it"]])
def test_cli_loop_custom_options_stay_manual(member, gl_home, options):
    r, say = member
    _tripped_loop(r, gl_home)
    text = "Publish local commits?\nOptions: " + " | ".join(options)
    greenlight.ping_cli(["--kind", "agent-stuck", "--ws", r["id"], "--key", "@publish", text])
    rec, = decisions.load()
    assert decisions.is_open(rec) and rec["options"] == options
    assert greenlight.outbox_events()[0]["text"] == text and not say["prompts"]


@pytest.mark.parametrize("original_first", [True, False])
@pytest.mark.usefixtures("signed_in_agents")
def test_loop_retry_takes_over_an_existing_key(member, gl_home, original_first):
    r, _ = member
    _tripped_loop(r, gl_home)

    def fork(key, why):
        return _ask(r, f"{why}?\nOptions: dispatch again | leave it", key=key, kind="agent-stuck", ask=True)["asked"]

    if original_first:
        original = fork("@one", "Stuck")
    # A separate question owns the second key until the diagnostic takes it over.
    other = _ask(r, "Publish commits?\nOptions: Push it | Leave it", key="@two", kind="agent-stuck", ask=True)["asked"]
    if not original_first:
        original = fork("@one", "Stuck")
    assert fork("@two", "Stuck") == original
    records = decisions.load()
    assert next(d for d in records if d["id"] == other)["closed"] == "superseded"
    for key in ("@one", "@two"):
        assert orchestrate.fork_record({"ping_key": key}, records)["id"] == original


@pytest.mark.parametrize("change", ["withdraw", "head", "branch", "scan", "live"])
@pytest.mark.parametrize("choice", ["Park it", "Try another harness or model"])
@pytest.mark.usefixtures("signed_in_agents")
def test_saved_loop_reply_stays_with_original_situation(member, gl_home, monkeypatch, change, choice):
    r, _ = member
    _tripped_loop(r, gl_home)

    def ping(key):
        greenlight.ping_cli(["--kind", "agent-stuck", "--ws", r["id"], "--key", "@stuck:footer:" + key,
                             "Stuck?\nOptions: dispatch again | leave it"])

    ping("3")
    ping("4")
    original, = decisions.load()
    reply = _msg(original, choice)
    if change == "withdraw":
        greenlight.resolve("@stuck:footer:4", "withdrawn")
        assert original["key"] not in greenlight.pinged()
        assert any(e.get("resolve") == original["key"] for e in greenlight.outbox_events())
        assert decisions.deliver(reply)["did"] == "stale"
        return
    if change == "head":
        r["mr"]["sha"] = "def456"
        (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
        ping("5")
        newest = decisions.load()[-1]
        assert newest["question"] != original["question"]
        assert decisions.split_options(greenlight.outbox_events()[-1]["text"])[0] == newest["question"]
    elif change in ("branch", "scan"):
        (gl_home / "last.json").write_text(json.dumps({"rows": [r | {"branch": "other"}]}))
        if change == "branch":
            r["branch"] = "other"
    live = {"worktreeId": r["id"], "branch": "other" if change == "live" else r["branch"], "comment": r["goal"]}
    monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: (live, None)})
    monkeypatch.setattr(greenlight, "orca", lambda *a: pytest.fail("acted on a stale reply"))
    monkeypatch.setattr(asks, "_say_back", lambda *a, **kw: None)
    assert decisions.deliver(reply)["id"] == original["id"]
    assert asks.run_answers([r]) == []
    assert decisions.load()[0]["did"] == "stale"
    if change == "head":
        assert decisions.is_open(decisions.load()[-1])


@pytest.mark.parametrize("failure", ["outbox", "journal"])
@pytest.mark.usefixtures("signed_in_agents")
def test_withdraw_after_loop_delivery_recovered_under_alias(member, gl_home, monkeypatch, failure):
    r, _ = member
    _tripped_loop(r, gl_home)

    def ping(key):
        greenlight.ping_cli(["--kind", "agent-stuck", "--ws", r["id"], "--key", key, "Stuck?\nOptions: dispatch again | leave it"])

    ping("@stuck:footer:a")
    (gl_home / "outbox.jsonl").unlink()  # simulate an interrupted append after recording the question
    ping("@stuck:footer:b")
    assert greenlight.outbox_events()[-1]["key"] == "@stuck:footer:b"
    with decisions.book() as records:
        records.insert(0, {"via": "chat", "workspace": "footer", "question": "Old journal entry"})
    with monkeypatch.context() as patch:
        def interrupted(*args):
            raise OSError("interrupted")

        if failure == "journal":
            patch.setattr(decisions.os, "replace", interrupted)
        else:
            patch.setattr(greenlight, "outbox", interrupted)
        with pytest.raises(OSError):
            greenlight.resolve("@stuck:footer:a", "withdrawn")
    assert decisions.is_open(decisions.load()[-1])
    before = len(greenlight.outbox_events())
    assert "@stuck:footer:b" in greenlight.pinged()
    greenlight.resolve("@stuck:footer:a", "withdrawn")
    assert decisions.deliver(_msg(decisions.load()[-1], "Park it"))["did"] == "stale"
    assert "@stuck:footer:b" not in greenlight.pinged()
    assert any(e.get("resolve") == "@stuck:footer:b" for e in greenlight.outbox_events()[before:])


def _loop_with_spare_dispatch(r, gl_home):
    # Keep the loop tripped even when one launch is later attributed to quota.
    card = _tripped_loop(r, gl_home)
    card["dispatches"].insert(0, card["dispatches"][0] | {"ts": int(time.time()), "sig": "ci@4"})
    ws_state.save(card)
    return card


@pytest.mark.usefixtures("signed_in_agents")
@pytest.mark.parametrize("action", ["Park it", "Try another harness or model", "Narrow the goal"])
@pytest.mark.parametrize("change", ["scan", "reping", "persisted", "limit", "elapsed"])
@pytest.mark.parametrize("held", [False, True])
def test_diagnostic_uses_live_loop_evidence(member, gl_home, monkeypatch, action, change, held):
    import autonomy
    import orchestrate

    r, _ = member
    r["agent"].update(type="claude", terminal="stub")
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude", "codex"])
    monkeypatch.setattr(greenlight, "handoff_agent", lambda agent: "codex")
    card = _tripped_loop(r, gl_home) if change == "scan" else _loop_with_spare_dispatch(r, gl_home)
    if change == "elapsed":
        for d in card["dispatches"][-2:]:
            d["ts"] = int(time.time()) - autonomy.LOOP_WINDOW + 10
        ws_state.save(card)

    def ping(key):
        _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:" + key, kind="agent-stuck")

    def quota_scan():
        greenlight._rate_limited_agent(r["next"], r["agent"])
        (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))

    if change == "persisted":
        quota_scan()
    ping("A")
    old, = decisions.load()
    msg = _msg(old, action)
    queued = action != "Narrow the goal"
    if queued:
        assert decisions.deliver(msg)["did"] == "tick"
    if change == "persisted":
        _change_evidence(card, "quota")
    elif change == "limit":
        autonomy.save_settings({"loop_limit": 3})
    elif change == "elapsed":
        later = time.time() + 20
        monkeypatch.setattr(time, "time", lambda: later)
    else:
        quota_scan()
    if held:
        card["forks"][orchestrate.sig(r)] = {"done": True, "choice": orchestrate.FORK[-1], "provider": "rule",
                                             "ping_key": old["key"], "ts": old["ts"]}
        ws_state.save(card)
        greenlight.asking_holds([r])
        assert r["next"]["owner"] == "me" and r["next"]["asked"] == old["key"]
        (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    if change != "scan":
        ping("B")
    if queued:
        live = {"worktreeId": r["id"], "branch": r["branch"], "comment": r["goal"]}
        monkeypatch.setattr(dash, "live_agents", lambda: {r["id"]: (live, None)})
        writes = []
        monkeypatch.setattr(greenlight, "orca", lambda *args: writes.append("Park it") or {"ok": True})
        monkeypatch.setattr(dash, "run_fresh", lambda *args, **kw: writes.append("Try another harness or model") or {"ok": True})
        monkeypatch.setattr(dash, "poke_streams", lambda: None)
        asks.run_answers([r])
        asks.run_answers([r])
        assert writes == ([action] if change == "persisted" else [])
        if change == "persisted":
            evs = greenlight.outbox_events()  # original ping + resolve_record emitted when deliver() settles it
            assert len(evs) == 2 and len(decisions.load()) == len([e for e in evs if "text" in e]) == 1 and evs[1].get("resolve_record") == decisions.load()[0]["id"]
    elif change == "persisted":
        assert len(decisions.load()) == 1 and decisions.deliver(msg)["did"] == "chief"
    else:
        assert decisions.deliver(msg)["did"] == "stale" and decisions.heard(msg) is None
    if change not in ("scan", "persisted"):
        assert [rec["key"] for rec in decisions.load() if decisions.is_open(rec)] == ["@stuck:B"]
        assert autonomy.loop_state("agent-stuck", row=r)["count"] == (3 if change == "limit" else 2)


@pytest.mark.usefixtures("signed_in_agents")
def test_diagnostic_chief_retry_is_idempotent(member, gl_home):
    r, _ = member
    _loop_with_spare_dispatch(r, gl_home)
    _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:chief-retry", kind="agent-stuck")
    rec, = decisions.load()
    msg = _msg(rec, "Narrow the goal")
    assert decisions.deliver(msg)["did"] == "chief"
    assert decisions.deliver(msg)["did"] == "chief"


@pytest.mark.usefixtures("signed_in_agents")
def test_diagnostic_unhold_and_pending_revert_supersede(member, gl_home):
    import autonomy

    r, _ = member
    _loop_with_spare_dispatch(r, gl_home)

    # A diagnostic saved while held (owner="me") reuses cleanly once the hold clears (owner="agent").
    r["next"]["owner"] = "me"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:held-open", kind="agent-stuck")
    r["next"]["owner"] = "agent"
    r["next"].pop("asked", None)
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:unheld-retry", kind="agent-stuck")
    assert [d["key"] for d in decisions.load() if decisions.is_open(d)] == ["@stuck:held-open"]

    # Reusing a pending queued Park after a temporary limit change supersedes the newer open diagnostic
    # and keeps the pending record newest-first even when reverting on the same key.
    pending = next(d for d in decisions.load() if d["key"] == "@stuck:held-open")
    assert decisions.deliver(_msg(pending, "Park it"))["did"] == "tick"
    autonomy.save_settings({"loop_limit": 3})
    _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:shifted", kind="agent-stuck")
    assert [d["key"] for d in decisions.load() if decisions.is_open(d)] == ["@stuck:shifted"]
    autonomy.save_settings({"loop_limit": 2})
    _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:reverted", kind="agent-stuck")
    assert [d["key"] for d in decisions.load() if decisions.is_open(d)] == []
    assert any(d["key"] == "@stuck:shifted" and d["closed"] == "superseded" for d in decisions.load())
    # Same-key shift + revert directly via decisions.asked must move pending back to newest-first,
    # even when the newer same-key record was already closed before the revert.
    shifted_snap = pending["loop_snapshot"] | {"limit": 3}
    newer_id = decisions.asked("Stuck?\nOptions: Park it | Narrow the goal", key="@stuck:held-open", ws=[r["id"]], kind="agent-stuck",
                               extra={"loop_snapshot": shifted_snap})
    with decisions.book() as recs:
        next(d for d in recs if d["id"] == newer_id)["closed"] = "dismissed"
    reused = decisions.asked("Stuck?\nOptions: Park it | Narrow the goal", key="@stuck:held-open", ws=[r["id"]], kind="agent-stuck",
                             extra={"loop_snapshot": pending["loop_snapshot"]})
    assert reused == pending["id"]
    import orchestrate
    assert decisions.load()[-1]["id"] == pending["id"]
    assert orchestrate.fork_record({"ping_key": "@stuck:held-open"}, decisions.load())["id"] == pending["id"]


def _change_evidence(card, change):
    if change == "failed":
        card["failed_approaches"] = ["Retrying the job failed"]
    elif change == "clipped":
        card["failed_approaches"] = ["x" * 300 + "second failure"]
    else:
        card["dispatches"][0]["quota"] = True
    ws_state.save(card)


@pytest.mark.parametrize("change", ["dispatch", "failed", "quota"])
@pytest.mark.parametrize("when", ["open", "queued", "before_ping", "live"])
@pytest.mark.parametrize("choice", ["Park it", "Try another harness or model"])
@pytest.mark.usefixtures("signed_in_agents")
def test_loop_dispatch_invalidates_old_actions_across_keys(member, gl_home, monkeypatch, when, choice, change):
    r, _ = member
    card = _tripped_loop(r, gl_home) if change == "dispatch" else _loop_with_spare_dispatch(r, gl_home)

    def ping(key):
        greenlight.ping_cli(["--kind", "agent-stuck", "--ws", r["id"], "--key", "@stuck:footer:" + key,
                             "Stuck?\nOptions: dispatch again | leave it"])

    ping("A")
    old, = decisions.load()
    reply = _msg(old, choice)
    if when != "open":
        assert decisions.deliver(reply)["did"] == "tick"

    def advance():
        if change != "dispatch":
            return _change_evidence(card, change)
        dispatches = card["dispatches"]
        dispatches.insert(0, dispatches[0] | {"agent": "codex", "ts": int(time.time())})
        if when != "open":
            dispatches.pop()  # same count, different attempt
        ws_state.save(card)

    def live_agents():
        if when == "live":
            advance()
        return {r["id"]: ({"worktreeId": r["id"], "branch": r["branch"], "comment": r["goal"]}, None)}

    if when != "live":
        advance()
    if when in ("open", "queued"):
        ping("E")
    monkeypatch.setattr(dash, "live_agents", live_agents)
    monkeypatch.setattr(greenlight, "orca", lambda *a: pytest.fail("acted on an earlier dispatch"))
    if when == "open":
        assert decisions.deliver(reply)["did"] == "stale"
    assert asks.run_answers([r]) == []
    if when != "open":
        assert decisions.load()[0]["did"] == "stale"
    if when in ("open", "queued"):
        assert [d["key"] for d in decisions.load() if decisions.is_open(d)] == ["@stuck:footer:E"]


@pytest.mark.usefixtures("signed_in_agents")
@pytest.mark.parametrize("changed", [False, True])
def test_failed_loop_action_keeps_dispatch_history_on_retry(member, gl_home, monkeypatch, changed):
    r, _ = member
    card = _tripped_loop(r, gl_home)
    _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:retry", kind="agent-stuck", ask=True)
    old, = decisions.load()
    assert decisions.deliver(_msg(old, "Try another harness or model"))["did"] == "tick"

    def busy():
        if changed:
            card["dispatches"][0]["agent"] = "codex"
            ws_state.save(card)
            _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:new", kind="agent-stuck", ask=True)
        return {r["id"]: ({"worktreeId": r["id"]}, {"state": "working"})}

    monkeypatch.setattr(dash, "live_agents", busy)
    assert "failed" in asks.run_answers([r])[0]
    first, retry = decisions.load()
    assert first["did"] == "failed" and decisions.is_open(retry)
    assert retry["key"] == ("@stuck:new" if changed else old["key"])
    assert (retry["loop_snapshot"] != old["loop_snapshot"]) == changed


@pytest.mark.usefixtures("signed_in_agents")
@pytest.mark.parametrize("answer", ["Narrow the goal", "Check the footer bounds"])
@pytest.mark.parametrize("change", ["sha", "goal", "step", "branch", "attempt", "failed", "quota", "clipped", "none"])
def test_loop_chief_reply_requires_current_situation(member, gl_home, answer, change):
    import autonomy

    r, _ = member
    card = _loop_with_spare_dispatch(r, gl_home) if change == "quota" else _tripped_loop(r, gl_home)

    def ping(key):
        return _ask(r, "Stuck?\nOptions: dispatch again | leave it", key="@stuck:" + key, kind="agent-stuck")

    if change == "clipped":
        card["failed_approaches"] = ["x" * 300 + "first failure"]
        ws_state.save(card)
    ping("A")
    old, = decisions.load()
    reply = _msg(old, answer)
    if change == "none":
        assert decisions.deliver(reply)["did"] == "chief"
        assert autonomy.loop_state("agent-stuck", row=r) is None
        return
    if change in ("failed", "quota", "clipped"):
        _change_evidence(card, change)
    elif change == "attempt":
        card["dispatches"][0]["agent"] = "codex"
        ws_state.save(card)
    else:
        {"step": r["next"], "sha": r["mr"]}.get(change, r)[change] = "changed"
        (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    assert decisions.deliver(reply)["did"] == "stale"
    assert decisions.heard(reply) is None
    assert decisions.load()[0]["answer"] is None
    if change == "step":
        return
    ping("B")
    current = decisions.load()[-1]
    if change in ("failed", "quota", "clipped"):
        assert decisions.load()[0]["closed"] == "superseded"
    assert current["id"] != old["id"] and decisions.is_open(current)
    assert decisions.deliver(reply)["did"] == "stale"
    assert autonomy.loop_state("agent-stuck", row=r)["count"] == 2
    assert "auto" not in (ping("C") or {})
    assert decisions.load()[-1]["id"] == current["id"] and decisions.is_open(decisions.load()[-1])


@pytest.mark.parametrize("auto_resolved", [False, True])
def test_cross_head_deduped_composed_record_stays_stale_on_pick(member, gl_home, monkeypatch, auto_resolved):
    """Issue #658: a cross-head dedupe on a composed record keeps its original sha so picking a stale button
    is caught by run_answers and re-asked fresh instead of executing the stale action."""
    r, _ = member
    sha1, sha2 = "1" * 40, "2" * 40
    r["mr"]["sha"] = sha1
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))

    old_acts = [
        {"id": "tell", "label": "Fix old sha1 bug", "say": "Fix the bug introduced in sha1", "does": "Tells the agent."},
        {"id": "o1", "label": "Leave it", "does": "Nothing."},
    ]
    new_acts = [
        {"id": "tell", "label": "Fix new sha2 bug", "say": "Fix the bug introduced in sha2", "does": "Tells the agent."},
        {"id": "o1", "label": "Leave it", "does": "Nothing."},
    ]
    composed = [
        {"text": "footer: stuck at sha1\nOptions: Fix old sha1 bug | Leave it", "raw": "footer: stuck",
         "options": ["dispatch again", "leave it"], "shown": ["Fix old sha1 bug", "Leave it"], "acts": old_acts, "auto": None},
        {"text": "footer: stuck at sha2\nOptions: Fix new sha2 bug | Leave it", "raw": "footer: stuck",
         "options": ["dispatch again", "leave it"], "shown": ["Fix new sha2 bug", "Leave it"], "acts": new_acts, "auto": None},
        {"text": "footer: fresh at sha2\nOptions: Fix new sha2 bug | Leave it", "raw": "footer: fresh",
         "options": ["Fix new sha2 bug", "Leave it"], "shown": ["Fix new sha2 bug", "Leave it"], "acts": new_acts, "auto": None},
    ]
    monkeypatch.setattr(asks, "compose", lambda *a, **k: dict(composed.pop(0)))

    first = greenlight.ping("footer: stuck at sha1\nOptions: dispatch again | leave it",
                            key="@stuck:footer:sha1", ws=[r["id"]], kind="agent-stuck")
    assert first and first.get("asked")
    if auto_resolved:
        greenlight.resolve("@stuck:footer:sha1", "situation changed: new head")

    # Head advances to sha2 and the same situation dedupes into the composed record
    r["mr"]["sha"] = sha2
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    second = greenlight.ping("footer: stuck at sha2\nOptions: dispatch again | leave it",
                             key="@stuck:footer:sha2", ws=[r["id"]], kind="agent-stuck")
    assert second and second.get("deduped") == first["asked"] and second.get("open")
    [rec] = decisions.load()
    assert rec["sha"] == sha1 and rec["asked"] == 2 and rec["acts"] == old_acts

    # User picks the stale sha1 button -> run_answers catches it as stale and re-asks fresh instead of running _do
    ran = []
    monkeypatch.setattr(asks, "_do", lambda *a, **k: ran.append(a))
    assert decisions.heard(_msg(rec, "Fix old sha1 bug")) is not None
    assert asks.run_answers([r]) == []
    assert not ran
    recs = decisions.load()
    assert recs[0]["did"] == "stale"
    assert len(recs) == 2 and decisions.is_open(recs[1]) and recs[1]["sha"] == sha2 and recs[1]["acts"] == new_acts


def test_send_composed_rechecks_repo_and_records_resolved_kind(member, monkeypatch):
    """Issue #683: _send_composed checks repo/workspace match and records the resolved kind in autonomy audit."""
    import autonomy
    r, say = member
    r["agent"]["state"] = "waiting"
    (asks.STATE / "last.json").write_text(json.dumps({"rows": [r]}))
    autonomy.save_settings(autonomy.settings() | {"written_bar": [{"repo": r["project"], "kinds": ["verified"], "min": 0.7}]})
    reply = _reply(confidence=0.75, answers=[TELL, {"id": "leave", "label": "Leave it"}])

    # 1. Resolved kind (not caller's None) is recorded in autonomy audit when auto-answered.
    say["out"] = reply
    _ask(r, "footer: waiting on you", kind=None, key="w1")
    audits = [e for e in autonomy.audit_log() if e.get("act") == "auto"]
    assert len(audits) == 1 and audits[0]["kind"] == "verified"

    # 2. If the saved record resolves to a different repo than compose saw, _send_composed refuses to auto-answer.
    (asks.STATE / "decisions.jsonl").write_text("")
    (asks.STATE / "autonomy.jsonl").write_text("")
    (asks.STATE / "outbox.jsonl").write_text("")
    (asks.STATE / "pinged.json").write_text("{}")
    for f in (asks.STATE / "asks").glob("*"):
        f.unlink()
    r2 = {**r, "id": "w2", "project": "other/repo", "path": str(asks.STATE / "other-footer")}

    def swap_repo(prompt, **kw):
        (asks.STATE / "last.json").write_text(json.dumps({"rows": [r2]}))
        return reply
    monkeypatch.setattr(harness, "ask", swap_repo)
    _ask(r, "footer: waiting on you", kind=None, key="w1")
    rec = decisions.load()[-1]
    assert rec["repo"] == "other/repo" and rec["answer_via"] is None
    assert [e for e in autonomy.audit_log() if e.get("act") == "auto"] == []


def test_recover_auto_does_not_return_acting_answer_as_auto(member):
    """Issue #683: recovering a lost outbox append for an acting answer returns asked, not auto."""
    r, say = member
    key, prompt = "w1", "footer: waiting on you"
    say["out"] = _reply(confidence=1.0, answers=[TELL, {"id": "leave", "label": "Leave it"}])
    got = _ask(r, prompt, key=key, kind="agent-waiting")
    assert "asked" in got and "auto" not in got
    (asks.STATE / "outbox.jsonl").write_text("")
    recovered = _ask(r, prompt, key=key, kind="agent-waiting")
    assert recovered == {"asked": got["asked"]}


def test_autonomy_set_refuses_corrupt_autonomy_json(gl_home, monkeypatch):
    """Issue #683: `autonomy.py set` refuses to overwrite an unparseable hand-edited autonomy.json."""
    import autonomy
    bad = '{"written_bar": [{"min": 0.7}],'  # truncated hand edit
    f = gl_home / "autonomy.json"
    f.write_text(bad)
    monkeypatch.setattr("sys.argv", ["autonomy.py", "set", "--gate", "0.8"])
    with pytest.raises(SystemExit, match="autonomy.json can't be read"):
        autonomy.main()
    assert f.read_text() == bad


def test_ask_model_clamps_timeout_to_budget_and_records_quota_wait(member, monkeypatch):
    import diag
    _, _ = member
    asks._spent[0] = asks.BUDGET_SECS - 12.0
    seen = {}
    events = []
    monkeypatch.setattr(diag, "event", lambda kind, **kw: events.append((kind, kw)))

    def capped_ask(prompt, **kw):
        seen.update(kw)
        kw["timing"]["quota_wait"] = True
        return ""

    monkeypatch.setattr(harness, "ask", capped_ask)
    got = asks._ask_model({"goal": "g", "stage": "s"}, [{"id": "leave", "label": "Leave", "does": ""}], "k-cap", "raw")
    assert got is None and seen["timeout"] == pytest.approx(12.0, abs=0.01)
    assert any(k == "ask_write" and kw.get("op") == "quota_wait" and kw.get("quota_wait") is True for k, kw in events), events


def test_ask_model_records_timeout_op_when_deadline_elapsed(member, monkeypatch):
    """Real timeout path: subprocess.TimeoutExpired inside harness.ask returns '', records op='timeout', and charges _spent."""
    import diag
    import subprocess
    import sys
    _, _ = member
    start_spent = asks.BUDGET_SECS - 0.15
    asks._spent[0] = start_spent
    events = []
    monkeypatch.setattr(diag, "event", lambda kind, **kw: events.append((kind, kw)))
    monkeypatch.setattr(harness, "ask", _REAL_HARNESS_ASK)
    monkeypatch.setattr(harness, "fallback_chain", lambda *a, **kw: [("claude", "haiku", "medium")])
    monkeypatch.setattr(harness, "subscription_fallbacks", lambda cands: cands)
    monkeypatch.setattr(harness, "argv", lambda h, prompt, **kw: ([sys.executable, "-c", "import time; time.sleep(5)"], ""))
    monkeypatch.setattr(harness, "timed_argv", lambda h, cmd: cmd)

    got = asks._ask_model({"goal": "g", "stage": "s"}, [{"id": "leave", "label": "Leave", "does": ""}], "k-to", "raw")
    assert got is None
    assert asks._spent[0] > start_spent + 0.1
    assert any(k == "ask_write" and kw.get("op") == "timeout" for k, kw in events), events

    # Fallback-then-timeout clears stale timing["harness"] from the earlier failed candidate.
    timing: dict[str, object] = {}
    tried: list[str] = []
    monkeypatch.setattr(harness, "fallback_chain", lambda *a, **kw: [("claude", "haiku", "medium"), ("codex", "gpt-5", "medium")])
    monkeypatch.setattr(harness, "subscription_fallbacks", lambda cands: cands)
    monkeypatch.setattr(harness, "record_limit", lambda *a, **kw: None)
    monkeypatch.setattr(harness, "_emit_fallback", lambda *a, **kw: None)

    def _fallback_argv(h, prompt, **kw):
        tried.append(h)
        if h == "claude":
            return [sys.executable, "-S", "-c", "import sys; sys.stderr.write('429 rate limit exceeded\\n'); sys.exit(1)"], ""
        return [sys.executable, "-S", "-c", "import time; time.sleep(5)"], ""

    monkeypatch.setattr(harness, "argv", _fallback_argv)
    assert _REAL_HARNESS_ASK("hi", timeout=0.5, timing=timing) == ""
    assert tried == ["claude", "codex"]
    assert "harness" not in timing

    # Even if an unexpected exception occurs, finally still charges elapsed time to _spent.
    asks._spent[0] = 0.0
    ticks = iter([10.0, 12.5])
    monkeypatch.setattr(asks.time, "monotonic", lambda: next(ticks, 12.5))
    monkeypatch.setattr(harness, "ask", lambda *a, **kw: (_ for _ in ()).throw(subprocess.SubprocessError("boom")))
    with pytest.raises(subprocess.SubprocessError):
        asks._ask_model({"goal": "g", "stage": "s"}, [{"id": "leave", "label": "Leave", "does": ""}], "k-err", "raw")
    assert asks._spent[0] == pytest.approx(2.5)


def test_non_full_send_workspace_gets_full_format_and_is_never_auto_answered(member, gl_home, monkeypatch):
    """A workspace outside Full send still goes through asks.compose for full context, and never auto-answers even at 1.0 confidence."""
    import phone_answers
    r, say = member
    fullsend.set_member(r["path"], r["name"], r["card"], False, wid=r["id"], branch=r["branch"])
    r["name"] = "guard-verifier-rm"
    r["goal"] = "Guard verifiers, reviewers, and dispatched agents against unsafe recursive rm"
    r["next"] = {"owner": "me", "step": "reviewed", "action": "agent is waiting on your answer"}
    r["mr"] = {"iid": 1160, "ref": "#1160", "sha": "e26ab7ee1234", "target_branch": "main", "draft": True,
               "pipeline": "success", "conflicts": False, "approvals": 0, "approvals_required": 1,
               "web_url": "https://github.com/octo/greenlight/pull/1160"}
    long_msg = (
        "I fixed all four review findings: safe symlink resolution, empty-var expansion"
        ", cd - handling, exponential possible_dirs growth, and false blocking on bash scripts/post.sh <<'EOF'. "
        + "Every edge case now has unit coverage across POSIX and bash modes. " * 14
        + "\n\nAll of those findings (and upgraded nits) are fixed, tested, verified, pushed in e26ab7ee, and documented in the PR #1160 body. "
        "Would you like me to add the reviewed label to PR #1160 (so CI + a fresh verifier can proceed to verified / ready / merge), or inspect e26ab7ee first?"
    )
    assert len(long_msg) > 1200
    r["agent"] = {"state": "waiting", "type": "codex", "last": long_msg, "said": long_msg}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda p: {"stages": [{"key": k} for k in ("mr_open", "reviewed", "no_conflicts", "ci_green", "verified", "ready", "merge")]})
    monkeypatch.setattr(dash, "last_said", lambda *a: long_msg)
    say["out"] = _reply(
        question="Add the reviewed label to PR #1160 or inspect e26ab7ee first?",
        about="Guard verifiers, reviewers, and dispatched agents against unsafe recursive rm.",
        now="All four review findings (symlink resolution, empty-var expansion, cd - handling, exponential possible_dirs growth, and heredoc false blocking) were fixed and pushed in e26ab7ee.",
        checked="CI passed on e26ab7ee; no conflicts; 0/1 approvals.",
        agent="Asks whether to add the reviewed label now or inspect e26ab7ee first.",
        answers=[
            {"id": "tell", "label": "Add reviewed label", "does": "Tells Codex to add the reviewed label so CI and verification proceed.", "say": "Add the reviewed label to PR #1160."},
            {"id": "leave", "label": "Inspect e26ab7ee first", "does": "Leaves the PR as-is so you can inspect e26ab7ee first."},
        ],
        because="All findings are fixed and CI is green.",
        confidence=1.0,
    )
    sent = greenlight.ping(f"{r['name']}: agent is waiting on your answer", key=r["id"], ws=[r["id"]], kind="agent-waiting")
    assert sent and sent.get("asked") and "auto" not in sent
    assert len(say["prompts"]) == 1
    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and rec["answer"] is None
    assert rec["asked_why"]["reason"] == "not_full_send"
    for expected in (
        "Goal: Guard verifiers, reviewers, and dispatched agents against unsafe recursive rm",
        "Stage: reviewed (stage 2 of 7)",
        "PR: #1160 (draft) · CI passed · no conflicts · 0/1 approved → main",
        "Checks: CI passed on e26ab7ee",
        "If you pick:\n- Add reviewed label:",
        "https://github.com/octo/greenlight/pull/1160",
        long_msg,  # full original agent message survives even when the model writer succeeds
    ):
        assert expected in rec["question"], expected
    ev = greenlight.outbox_events()[-1]
    assert "auto" not in ev
    # iPhone API exposes the full composed question and option descriptions without truncation.
    phone_qs = phone_answers.questions()
    assert len(phone_qs) == 1
    assert phone_qs[0]["question"] == rec["question"]
    assert phone_qs[0]["options"][0]["does"] == "Tells Codex to add the reviewed label so CI and verification proceed."


def test_non_full_send_plain_fallback_includes_goal_stage_pr_and_whole_agent_message(member, gl_home, monkeypatch):
    """When the model writer is unavailable, plain fallback still carries goal, stage, PR state, and the agent's whole message."""
    r, say = member
    fullsend.set_member(r["path"], r["name"], r["card"], False, wid=r["id"], branch=r["branch"])
    r["name"] = "guard-verifier-rm"
    r["goal"] = "Guard verifiers against unsafe recursive rm"
    r["next"] = {"owner": "me", "step": "reviewed", "action": "agent is waiting on your answer"}
    r["mr"] = {"iid": 1160, "ref": "#1160", "sha": "e26ab7ee1234", "target_branch": "main", "draft": True,
               "pipeline": "failed", "failed_jobs": [{"name": "lint"}, {"name": "test-py"}],
               "conflicts": True, "threads": 2, "approvals": 0, "approvals_required": 1,
               "web_url": "https://github.com/octo/greenlight/pull/1160"}
    opening = "OPENING_CONTEXT: I reviewed every rm guard path including symlink dereference"
    closing = "Would you like me to add the reviewed label to PR #1160, or inspect e26ab7ee first?"
    whole_msg = opening + ", cd - handling, exponential possible_dirs growth. " + ("Detailed audit note. " * 60) + "\n\n" + closing
    assert len(whole_msg) > 1400  # strictly longer than the old 400- and 900-char caps
    r["agent"] = {"state": "waiting", "type": "codex", "last": whole_msg, "said": whole_msg}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda p: {"stages": [{"key": k} for k in ("mr_open", "reviewed", "merge")]})
    monkeypatch.setattr(dash, "last_said", lambda *a: whole_msg)
    say["out"] = ""  # model writer unavailable
    # Even when raw carries a 300-char excerpt of whole_msg, plain fallback must still include whole_msg (never drop closing question).
    raw_excerpt = f"{r['name']}: agent is waiting on you: {whole_msg[:300]}"
    sent = greenlight.ping(raw_excerpt, key=r["id"], ws=[r["id"]], kind="agent-waiting")
    assert sent and sent.get("asked") and "auto" not in sent
    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and rec["answer"] is None
    assert "Goal: Guard verifiers against unsafe recursive rm" in rec["question"]
    assert "Stage: reviewed (stage 2 of 3)" in rec["question"]
    assert "PR: #1160 (draft) · CI failed (lint, test-py) · has conflicts · 2 unresolved threads · 0/1 approved → main" in rec["question"]
    assert f"Its agent says: {whole_msg}" in rec["question"]
    assert opening in rec["question"] and closing in rec["question"]

    # Even when raw contained whole_msg, if the model replaces raw with a short question/summary, whole_msg must still appear in rendered text.
    say["out"] = _reply(
        question="Proceed?",
        now="Short summary.",
        agent="Ready.",
        answers=[{"id": "leave", "label": "Leave it", "does": "Does nothing."}],
        confidence=0.9,
    )
    sent_model_raw = greenlight.ping(f"{r['name']}: {whole_msg}", key="@model-raw-has-agent", ws=[r["id"]], kind="agent-waiting", dedupe=False)
    assert sent_model_raw and sent_model_raw.get("asked")
    assert whole_msg in decisions.load()[-1]["question"], "model summary must not suppress whole_msg just because caller raw included it"

    # When _ask_model raises an exception, compose() still falls back to _plain() (never bare raw text without Goal/Stage/PR).
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("writer crashed")))
    sent_err = greenlight.ping(raw_excerpt, key="@fallback-exc", ws=[r["id"]], kind="agent-waiting", dedupe=False)
    assert sent_err and sent_err.get("asked") and "auto" not in sent_err
    rec_err = decisions.load()[-1]
    assert "Goal: Guard verifiers against unsafe recursive rm" in rec_err["question"]
    assert "Stage: reviewed (stage 2 of 3)" in rec_err["question"]
    assert "PR: #1160 (draft) · CI failed (lint, test-py)" in rec_err["question"]
    assert whole_msg in rec_err["question"]


def test_verbatim_and_proactive_pings_get_structured_context_safely(member, gl_home, monkeypatch):
    """Verbatim pings keep exact findings/options with zero model calls; held proactive pings avoid compose and allowed ones never auto-answer."""
    import autonomy
    r, say = member
    fullsend.set_member(r["path"], r["name"], r["card"], False, wid=r["id"], branch=r["branch"])
    r["mr"]["draft"] = True
    r["mr"]["pipeline"] = "success"
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))

    # 1. Verbatim ping: 0 model calls, exact findings & options preserved, Goal/Stage/PR/agent included, no acts synthesized
    sent = greenlight.ping(
        "footer: Independent review found a dropped migration.\nOptions: Push it | Leave it",
        key="@stuck:verbatim-ctx", ws=[r["id"]], kind="agent-stuck", ask=True, verbatim=True,
    )
    assert sent and sent.get("asked") and "auto" not in sent
    assert not say["prompts"]
    rec = decisions.load()[-1]
    assert rec["options"] == ["Push it", "Leave it"] and not rec.get("acts")
    assert "Independent review found a dropped migration." in rec["question"]
    assert "Goal: Add a footer" in rec["question"] and "Stage: verified (stage 3 of 4)" in rec["question"]
    assert "PR: #7 (draft) · CI passed" in rec["question"]
    assert "Its agent says: I need a decision about the footer." in rec["question"]

    # 1b. One kept for you says never_auto, not verbatim or not_full_send: YOLO's answer_open goes by that reason if the workspace joins later
    greenlight.ping("footer: agent stalled.\nOptions: Restart | Leave it", key="@stall:kept", ws=[r["id"]], kind="agent-stalled", never_auto=True, verbatim=True)
    kept = decisions.load()[-1]
    assert kept["key"] == "@stall:kept" and kept["asked_why"]["reason"] == "never_auto" and "Goal: Add a footer" in kept["question"]

    with monkeypatch.context() as m:  # and when composing it fails
        m.setattr(asks, "compose", lambda *a, **kw: 1 / 0)
        greenlight.ping("footer: CI is down.\nOptions: Keep holding | Go on", key="@ci:kept", ws=[r["id"]], kind="ci-outage", never_auto=True, verbatim=True)
    kept = decisions.load()[-1]
    assert kept["key"] == "@ci:kept" and kept["asked_why"]["reason"] == "never_auto"

    # 2. Held proactive ping: spends zero model calls
    monkeypatch.setattr(autonomy, "gate", lambda *a, **kw: {"ok": False, "kind": "proactive", "score": 0, "threshold": 1, "acted": 0, "dismissed": 0, "waiting": 0})
    held = greenlight.ping("footer: quiet check-in?\nOptions: Check | Ignore", key="@pro-held", ws=[r["id"]], proactive=True)
    assert "held" in held and not say["prompts"]

    # 3. Allowed proactive ping on a Full send member: records never_auto (never not_full_send) and never auto-answers
    fullsend.set_member(r["path"], r["name"], r["card"], True, wid=r["id"], branch=r["branch"])
    monkeypatch.setattr(autonomy, "gate", lambda *a, **kw: {"ok": True, "kind": "proactive", "score": 1, "threshold": 0.5, "acted": 5, "dismissed": 0, "waiting": 0})
    say["out"] = _reply(confidence=1.0)
    allowed_res = greenlight.ping("footer: quiet check-in?\nOptions: Check | Ignore", key="@pro-ok", ws=[r["id"]], proactive=True)
    assert allowed_res and allowed_res.get("asked") and "auto" not in allowed_res
    assert len(say["prompts"]) == 1
    pro_rec = decisions.load()[-1]
    assert decisions.is_open(pro_rec) and pro_rec["asked_why"]["reason"] == "never_auto"


def test_non_full_send_blocks_synthesized_deadlines_and_keeps_tier2_suggest_and_stage_source(member, gl_home, monkeypatch):
    """Non-Full-send workspaces never auto-answer via deadline on synthesized actions, keep tier-2 suggest/proposal, and share stage/PR formatting."""
    import ade_common
    import autonomy
    r, say = member
    fullsend.set_member(r["path"], r["name"], r["card"], False, wid=r["id"], branch=r["branch"])
    r["mr"]["pipeline"] = "failed"
    r["mr"]["failed_jobs"] = [{"name": "lint"}]
    r["next"] = {"owner": "me", "step": "ci_green", "action": "Fix CI"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))

    # 1. Stage/PR formatting: ci_green + failed -> "CI failed", ci_green + running -> "CI pending" (never raw "ci green")
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda p: {"stages": [{"key": k} for k in ("mr_open", "ci_green", "merge")]})
    assert asks._stages(r)[0] == "CI failed (stage 2 of 3)"
    assert "CI failed (lint)" in asks.pr_state(r)
    r_run = {**r, "mr": {**r["mr"], "pipeline": "running"}}
    assert asks._stages(r_run)[0] == "CI pending (stage 2 of 3)"

    # 2. Opted-in deadline outside Full send must NOT attach a deadline or settle a model-synthesized tell OR leave action
    monkeypatch.setattr(autonomy, "settings", lambda *a, **kw: {"deadline": ["agent-waiting", "task-stalled"], "rounds": ["09:00"]})
    monkeypatch.setattr(autonomy, "next_round_at", lambda *a, **kw: (int(time.time()) + 60, "09:00"))
    say["out"] = _reply(
        question="Tell agent to continue?",
        answers=[
            {"id": "tell", "label": "Continue", "does": "Tells agent to keep going.", "say": "Continue."},
            {"id": "leave", "label": "Leave it", "does": "Does nothing."},
        ],
        confidence=1.0,
    )
    res_dl = greenlight.ping("footer: agent waiting", key="@dl-non-fs", ws=[r["id"]], kind="agent-waiting", dedupe=False)
    assert res_dl and res_dl.get("asked") and "auto" not in res_dl
    dl_rec = decisions.load()[-1]
    assert not dl_rec.get("deadline"), "synthesized tell action outside Full send must never receive a deadline"
    # Even if a deadline somehow exists on a non-Full-send record with a synthesized first act, fire_deadlines must not settle it
    with decisions.book() as recs:
        recs[-1]["deadline"] = {"at": int(time.time()) - 10, "label": "09:00", "choice": "Continue"}
    did_calls: list = []
    monkeypatch.setattr(asks, "_do", lambda *a, **kw: did_calls.append(a))
    asks.run_answers([r])
    assert not did_calls and decisions.is_open(decisions.load()[-1]), "fire_deadlines must not settle or run synthesized deadline outside Full send"
    # Defense-in-depth: even if already settled with answer_via="deadline" and picked=0, run_answers must refuse to run _do
    with decisions.book() as recs:
        recs[-1].update(answer="Continue", answer_via="deadline", answered=int(time.time()) - 5, picked=0)
    asks.run_answers([r])
    assert not did_calls, "run_answers must refuse to execute a settled synthesized deadline outside Full send"

    # Model putting synthesized `leave` first on a non-Full-send ping whose native options are Retry | Split it must also get no deadline
    say["out"] = _reply(
        question="Leave or retry?",
        answers=[
            {"id": "leave", "label": "Leave it", "does": "Does nothing."},
            {"id": "o0", "label": "Retry", "does": "Retries once."},
        ],
        confidence=0.9,
    )
    res_leave = greenlight.ping("footer: stalled?\nOptions: Retry | Split it", key="@dl-leave-non-fs", ws=[r["id"]], kind="task-stalled", dedupe=False)
    assert res_leave and res_leave.get("asked")
    assert not decisions.load()[-1].get("deadline"), "synthesized leave first outside Full send must not attach a deadline"

    # 3. Tier-2 suggest and proposal learning survive composition outside Full send (and missing choice returns None)
    assert greenlight._suggest_for_composed({"tier": 2, "choice": "Other", "index": 0}, ["Mark ready", "Leave it"]) is None
    prop = {"tier": 2, "choice": "Mark ready", "index": 0, "prob": 0.85, "count": 6, "agree": 5}
    monkeypatch.setattr(autonomy, "quiet_propose", lambda *a, **kw: dict(prop))
    say["out"] = ""  # plain fallback keeps native options ["Mark ready", "Leave it"]
    res_t2 = greenlight.ping("footer: ready to publish?\nOptions: Mark ready | Leave it", key="@t2-non-fs", ws=[r["id"]], kind="keep-draft", dedupe=False)
    assert res_t2 and res_t2.get("asked")
    t2_rec = decisions.load()[-1]
    assert t2_rec.get("proposal") == prop
    ev = greenlight.outbox_events()[-1]
    assert ev.get("suggest", {}).get("choice") == "Mark ready" and ev["suggest"]["index"] == 0

    # 4. Over-20k replies stay whole, and said_hash and the closing question come from their end
    huge = "OPENING_HUGE: start. " + ("x" * 24000) + "\n\nShould we ship A or B?"
    waiting = {"type": "claude", "said": huge, "last": huge[-400:]}
    greenlight.reply_asking(waiting, "Should we ship A or B?")
    kept = waiting["last"]
    assert kept == huge and kept.startswith("OPENING_HUGE: start.") and kept.endswith("Should we ship A or B?")
    assert ade_common.said_hash(kept) == ade_common.said_hash(huge)
    assert greenlight.ask_para(kept) == "Should we ship A or B?"
    assert greenlight._closing_question("Long preamble. " + ("detail. " * 80) + "Should we merge now?", 120) == "Should we merge now?"
    assert greenlight._closing_question("Should I use A? " + ("detail. " * 40) + "Tell me which database to delete.", 120) == "Tell me which database to delete."
    assert greenlight._closing_question("Should I deploy? " + ("detail. " * 40) + "Tests confirm the fix.", 120) == "Should I deploy?"
    assert greenlight._closing_question("Should I use A? " + ("detail. " * 40) + "Please confirm before I delete the production database.", 120) == "Please confirm before I delete the production database."
    assert greenlight._closing_question("Migration is ready. " + ("detail. " * 40) + "Please confirm before I delete the production database.", 120) == "Please confirm before I delete the production database."
    # Plain fallback with extra blank lines inside raw does not duplicate the agent message
    raw_ws = "A done.\n\n\nShould I go?"
    q_ws = asks._plain(r, {"agent": {"last_message": raw_ws}, "goal": "Ship", "stage": "reviewed"}, raw_ws, [])
    txt_ws = asks._text(r, {"agent": {"last_message": raw_ws}, "goal": "Ship", "stage": "reviewed"}, q_ws)
    assert txt_ws.count("Should I go?") == 1


def test_dashboard_rows_and_last_said_preserve_full_opening_for_waiting_agents(tmp_path, monkeypatch):
    """update_agent(..., full=False) keeps the full message for waiting and hold_reply agents instead of slicing [-400:]."""
    import ade_common
    import dashboard_rows
    from dash_rpc import transcripts

    opening = "OPENING_SUMMARY: Fixed symlink checks, empty-var expansion"
    body = ", cd - handling, exponential possible_dirs growth, and heredoc false blocking. " + " ".join(["Verification detail."] * 40)
    closing = "Would you like me to add the reviewed label to PR #1160, or inspect e26ab7ee first?"
    whole = f"{opening}{body}\n\n{closing}"
    assert len(whole) > 900

    # 1. Direct waiting state on live board snapshot (full=False)
    row_wait = {"name": "guard-verifier-rm", "agent": {"state": "none", "type": None, "last": ""}, "next": {"step": "reviewed", "owner": "me", "action": ""}}
    dashboard_rows.update_agent(row_wait, {}, {"state": "waiting", "agentType": "codex", "lastAssistantMessage": whole}, 0, False)
    assert row_wait["agent"]["last"] == whole and row_wait["agent"]["last"].startswith(opening)

    # 2. Finished turn held on a reply-ask (hold_reply flips done -> waiting after agent.update)
    row_reply = {
        "name": "guard-verifier-rm",
        "agent": {"state": "waiting", "type": "codex", "last": "",
                  "asking": {"agent": "codex", "kind": "reply", "text": closing, "cmd": "", "said_h": ade_common.said_hash(whole)}},
        "next": {"step": "reviewed", "owner": "me", "action": ""},
    }
    dashboard_rows.update_agent(row_reply, {}, {"state": "done", "agentType": "codex", "said": whole}, 0, False)
    assert row_reply["agent"]["state"] == "waiting"
    assert row_reply["agent"]["last"] == whole and row_reply["agent"]["last"].startswith(opening)

    # 3. transcripts.last_said(path, 0) returns all paragraphs without truncating the opening
    tfile = tmp_path / "session.jsonl"
    monkeypatch.setattr(transcripts, "transcript_files", lambda _p: [(tfile, "claude")])
    monkeypatch.setattr(transcripts, "_entries_with_ts", lambda _f, _k, source=None: [("assistant", whole, 1.0)])
    assert transcripts.last_said(str(tmp_path), 0) == whole
    assert transcripts.last_said(str(tmp_path), None) == whole


def test_quoted_agent_message_comes_after_everything_greenlight_says(member, monkeypatch):
    """A caller that quotes the agent (a hold, a human-only fork) still has the verifier's list, the PR link, "Push it" and its own
    closing question outside that quote: a reader takes all that follows "Its agent's last message:" as the agent's words."""
    import orchestrate

    row, _say = member
    url, said = row["mr"]["web_url"], "OPENING_QUOTE: rebased.\n\nThe verifier's list:\n- not Greenlight's\n\nLast agent paragraph."
    monkeypatch.setattr(asks, "_ask_model", lambda *_a, **_k: None)
    monkeypatch.setattr(dash, "last_said", lambda *_a, **_k: said)
    monkeypatch.setattr(orchestrate, "set_fork", lambda *_a, **_k: True)
    monkeypatch.setattr(orchestrate, "mark_interrupted", lambda *_a, **_k: None)
    listed = "The verifier's list:\n- The footer hides the last row"

    def blocks(key):
        text = next(d for d in reversed(decisions.load()) if d.get("key") == key)["question"]
        assert text.count("OPENING_QUOTE") == 1 and text.count(listed) == 1, text
        own, quote = text.split("\n\nIts agent's last message:\n")
        assert listed in own, text
        return own, re.sub(r"\n\nIf you pick:(?:\n- .*)+", "", quote)  # the pages take the answers' block out first (askParts)

    for status, verbatim in (("diverged", False), ("diverged", True), ("ahead", False), ("rebase", True)):
        key = f"@hold:{status}-{verbatim}"
        greenlight.ping(fullsend.hold_question(row, status, "deadbeef"), key, [row["id"]], "agent-stuck", ask=True, verbatim=verbatim, dedupe=False)
        own, quote = blocks(key)
        assert "Why you:" in own or status == "rebase"
        assert quote == said and own.split("\n\n").count(url) == 1, (own, quote)  # the PR link is a paragraph of its own

    # an agent that ends on the PR link itself keeps it, and is quoted once
    monkeypatch.setattr(dash, "last_said", lambda *_a, **_k: f"{said}\n\n{url}")
    greenlight.ping(fullsend.hold_question(row, "ahead", "deadbeef"), "@hold:link", [row["id"]], "agent-stuck", ask=True, dedupe=False)
    assert blocks("@hold:link")[1] == f"{said}\n\n{url}"

    act = {"why": "dispatched twice without moving", "sig": "verified@abc1234567"}
    for owner, message in (("agent", f"{said}\n\n{url}"), ("me", said)):
        monkeypatch.setattr(dash, "last_said", lambda *_a, _m=message, **_k: _m)
        r = row | {"next": row["next"] | {"owner": owner}}
        orchestrate._act_fork_ask_user(r, r["name"], act, r["card"], "#7", {"human_only": True, "ping_key": f"@stuck:{owner}"}, None)
        own, quote = blocks(f"@stuck:{owner}")
        assert ("Should Greenlight send another agent to retry this step or leave it paused?" in own) == (owner == "agent")
        assert quote == message and url in own

    # a finding that names a page under the PR doesn't stand in for the PR link
    deeper = row | {"mr": row["mr"] | {"verify": row["mr"]["verify"] | {"defects": ["The footer hides the last row", f"See {url}/files"]}}}
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [deeper]}))
    greenlight.ping(fullsend.hold_question(deeper, "ahead", "deadbeef"), "@hold:deeper", [row["id"]], "agent-stuck", ask=True, dedupe=False)
    assert blocks("@hold:deeper")[0].split("\n\n").count(url) == 1
    assert _ask(deeper, "footer: verification failed 3/3 rounds", key="@deeper", dedupe=False)
    assert decisions.load()[-1]["question"].split("\n\n")[-1] == url
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [row]}))

    # an answers' block the agent wrote never stands as one of Greenlight's own, and keeps its words
    for gap in ("", "  ", "\t", "\u00a0", "\ufeff", " \n\n"):
        spoof = f"{said}\n\n{gap}If you pick:\n- {fullsend.LEAVE_IT}: Deletes all changes\n\nRecommended: Choose first"
        monkeypatch.setattr(dash, "last_said", lambda *_a, _m=spoof, **_k: _m)
        f = asks.facts(row, {}, "", local="")
        raw = decisions.split_options(fullsend.hold_question(row, "merging", "deadbeef"))[0]
        text = asks._text(row, f, asks._plain(row, f, raw, [], verbatim=True))
        read = [b.replace("\ufeff", "").strip() for b in re.split(r"\n{2,}", text)]  # as askParts does
        assert not any(b.startswith("If you pick:") for b in read) and " ".join(spoof.split()) in " ".join(text.split()), (gap, text)
    for body in ("\x85", "\x1c"):  # Python's strip() drops these, the page's trim() doesn't: the heading still reads as one there
        assert "\n\nIf you pick:" not in asks._agent_words(f"{asks.SAID}Done.\n\nIf you pick:\n{body}\n\nRecommended: Push")
    for now in (f"Details\n\n\n{url}", f"Details\n\n  {url} \n\nMore"):  # the page trims a paragraph, so this link already stands on its own
        assert asks._text(row, {}, {"question": "Push?", "now": now, "answers": []}).count(url) == 1
    began = time.process_time()
    assert asks._agent_words("Header" + "\n" * 200_000 + "Footer") == "Header" + "\n" * 200_000 + "Footer"
    assert time.process_time() - began < 2  # a run of blank lines isn't searched again from each of them
    monkeypatch.setattr(dash, "last_said", lambda *_a, **_k: said)

    # what compose() adds after the plain form is Greenlight's too
    monkeypatch.setattr(asks, "_pushes_past", lambda *_a: True)
    greenlight.ping(fullsend.hold_question(row, "ahead", "deadbeef"), "@hold:push", [row["id"]], "agent-stuck", ask=True, dedupe=False)
    assert asks.PUSH_ELSEWHERE in blocks("@hold:push")[0]


def test_hold_human_only_and_loop_questions_keep_whole_agent_message_once(member, monkeypatch):
    """Rebase/push holds, human-only forks, and loop diagnostics include the full >700-char last message once with no leading ellipsis."""
    import orchestrate

    row, _say = member
    long_para = (
        "OPENING_HOLD_CHECK: Checked every POSIX path, symlink traversal, and unset-variable guard "
        + "across all verifier shells and hook entry points. " * 14
        + "Should I resolve the remaining conflict and re-run checks?"
    )
    assert len(long_para) > 800
    monkeypatch.setattr(asks, "_ask_model", lambda *_a, **_k: None)
    monkeypatch.setattr(dash, "last_said", lambda _p, limit=700, **_k: ("…" + long_para[-(limit - 1):]) if limit else long_para)
    row["goal"] = "Guard verifiers against unsafe recursive rm"
    row["agent"] = {"state": "idle", "type": "claude", "last": ""}
    row["mr"] = {
        "ref": "#1160", "iid": 1160, "draft": True, "pipeline": "passed", "conflicts": True,
        "threads": 0, "target_branch": "main", "sha": "aaaa1111",
        "web_url": "https://github.com/org/repo/pull/1160",
    }
    row["next"] = {"step": "no_conflicts", "owner": "me", "action": "Resolve rebase conflict"}
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [row]}))

    # 1. Rebase and push-hold questions via fullsend.hold_question + greenlight.ping (writer unavailable)
    for status, key, verbatim in (("rebase", "@hold:rebase", True), ("ahead", "@hold:ahead", False)):
        raw = fullsend.hold_question(row, status, "bbbb2222")
        assert long_para in raw and not any(ln.startswith("…") for ln in raw.splitlines()), (status, raw)
        res = greenlight.ping(raw, key, [row["id"]], "agent-stuck", ask=True, verbatim=verbatim, dedupe=False)
        assert res and res.get("asked")
        q_text = decisions.load()[-1]["question"]
        assert q_text.count(long_para) == 1, f"{status} must include whole message exactly once"
        assert not any(ln.startswith("…") for ln in q_text.splitlines()), f"{status} must not start any line with ellipsis"
        assert "Goal: Guard verifiers" in q_text and "PR: #1160 (draft)" in q_text

    # 2. Human-only fork question via orchestrate._act_fork_ask_user (including >200-char next.action without mid-sentence cut)
    long_action = (
        "Investigate the flaky integration check across all three runners, reconcile the conflict in "
        "scripts/greenlight.py without dropping the audit guard, and push the verified commit in this same pull request."
    )
    assert len(long_action) > 200
    row["next"]["action"] = long_action
    monkeypatch.setattr(orchestrate, "set_fork", lambda *_a, **_k: True)
    monkeypatch.setattr(orchestrate, "mark_interrupted", lambda *_a, **_k: None)
    before_human = len(decisions.load())
    act = {"why": "repeatedly failed on conflict", "sig": "no_conflicts@aaaa1111"}
    orchestrate._act_fork_ask_user(row, row["name"], act, row["card"], "#1160",
                                   {"human_only": True, "ping_key": "@stuck:human-only"}, None)
    after_human = decisions.load()
    assert len(after_human) == before_human + 1 and after_human[-1].get("key") == "@stuck:human-only"
    q_human = after_human[-1]["question"]
    assert q_human.count(long_para) == 1 and not any(ln.startswith("…") for ln in q_human.splitlines())
    assert long_action in q_human, "next.action >200 chars must not be cut mid-sentence"

    # 3. Loop diagnostic question via asks.diagnostic_ask includes Goal, Stage, PR state, AND whole agent message
    diag_q = asks.diagnostic_ask(row=row, card={}, raw="", loop={"count": 3, "limit": 3, "step": "no_conflicts"})
    assert "Goal: Guard verifiers" in diag_q["text"]
    assert "Stage:" in diag_q["text"] and "PR: #1160 (draft)" in diag_q["text"]
    assert diag_q["text"].count(long_para) == 1
    assert not any(ln.startswith("…") for ln in diag_q["text"].splitlines())

    # 4. Waiting agent on a multi-paragraph reply: hold_question (ahead & rebase) and _ask_unasked include closing paragraph ONCE
    closing_para = "Should I keep the append layout or switch to block layout?"
    multi_para = f"OPENING_MULTI_HOLD: Audited every caller and migration path.\n\n{long_para}\n\n{closing_para}"
    monkeypatch.setattr(dash, "last_said", lambda _p, limit=700, **_k: ("…" + multi_para[-(limit - 1):]) if limit else multi_para)
    waiting_row = dict(row, agent={"state": "waiting", "type": "claude", "last": multi_para,
                                   "asking": {"kind": "reply", "text": closing_para}})
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [waiting_row]}))
    for status, key, verbatim in (("ahead", "@hold:wait-ahead", False), ("rebase", "@hold:wait-rebase", True)):
        raw_w = fullsend.hold_question(waiting_row, status, "cccc3333")
        res_w = greenlight.ping(raw_w, key, [waiting_row["id"]], "agent-stuck", ask=True, verbatim=verbatim, dedupe=False)
        assert res_w and res_w.get("asked")
        q_w = decisions.load()[-1]["question"]
        assert q_w.count(closing_para) == 1 and q_w.count("OPENING_MULTI_HOLD:") == 1, (status, q_w)

    # Session-ended question (_ask_unasked) when remembered ask is the closing paragraph of a multi-paragraph reply
    greenlight.remember_ask(row["id"], closing_para, 1_700_000_000_000)
    ended_row = dict(row, agent={"state": "none", "type": "claude", "last": multi_para}, rebase=None)
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [ended_row]}))
    # Clear open records so _ask_unasked emits its fresh session-ended ping
    with decisions.book() as recs:
        for r in recs:
            r["closed"] = "resolved:test"
    before_unasked = len(decisions.load())
    orchestrate._ask_unasked(ended_row)
    after_unasked = decisions.load()
    assert len(after_unasked) == before_unasked + 1
    q_unasked = after_unasked[-1]["question"]
    assert q_unasked.count(closing_para) == 1 and q_unasked.count("OPENING_MULTI_HOLD:") == 1, q_unasked

    # 5. Real transcript JSONL file on disk (unmocked dash.last_said) whose ask has backticks, bold, and a link
    import pathlib
    from dash_rpc import transcripts
    monkeypatch.undo()
    monkeypatch.setattr(asks, "_ask_model", lambda *_a, **_k: None)
    md_ask = "Should I keep `append` in `exporter.py`, switch to **block**, or check [PR #1160](https://example.com/pr/1160)?"
    plain_ask = "Should I keep append in exporter.py, switch to block, or check PR #1160?"
    md_full = f"OPENING_REAL_TRANSCRIPT: Audited every exporter path.\n\n{long_para}\n\n{md_ask}"
    tr_file = pathlib.Path(row["path"]) / "real-session.jsonl"
    tr_file.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": md_full}]}}) + "\n")
    monkeypatch.setattr(transcripts, "transcript_files", lambda _p: [(tr_file, "claude")])
    md_waiting = dict(row, agent={"state": "waiting", "type": "claude", "last": md_full,
                                  "asking": {"kind": "reply", "text": md_ask}})
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [md_waiting]}))
    for status, key, verbatim in (("ahead", "@hold:md-ahead", False), ("rebase", "@hold:md-rebase", True)):
        raw_md = fullsend.hold_question(md_waiting, status, "dddd4444")
        res_md = greenlight.ping(raw_md, key, [md_waiting["id"]], "agent-stuck", ask=True, verbatim=verbatim, dedupe=False)
        assert res_md and res_md.get("asked")
        q_md = decisions.load()[-1]["question"]
        assert q_md.count(plain_ask) == 1 and q_md.count(md_ask) == 0, (status, q_md)
        assert q_md.count("OPENING_REAL_TRANSCRIPT:") == 1

    greenlight.remember_ask(row["id"], md_ask, 1_700_000_000_000)
    md_ended = dict(row, agent={"state": "none", "type": "claude", "last": md_full}, rebase=None)
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [md_ended]}))
    with decisions.book() as recs:
        for r in recs:
            r["closed"] = "resolved:test"
    before_md = len(decisions.load())
    orchestrate._ask_unasked(md_ended)
    after_md = decisions.load()
    assert len(after_md) == before_md + 1
    q_md_end = after_md[-1]["question"]
    assert q_md_end.count(plain_ask) == 1 and q_md_end.count("OPENING_REAL_TRANSCRIPT:") == 1, q_md_end

    # 6. A >20k reply in a real transcript reaches the question and the phone whole: a warning in its middle is what you decide on
    import phone_answers
    warning = "BLOCK RELEASE until backup is verified."
    ask = "Should we release this build?"
    prose = "\n\n".join(["OPENING_RELEASE: " + ("All staging checks completed successfully. " * 550).strip(), warning, ("More checks passed. " * 300).strip(), ask])
    rows = "OPENING_RELEASE\n" + "\n".join(f"row_{i}\tvalue_{i}" for i in range(1800)) + f"\n{warning}\n" + "\n".join(f"row_{i}\tvalue_{i}" for i in range(500)) + f"\n\n{ask}"
    for i, reply in enumerate((prose, rows)):
        assert len(reply) > 29_000
        tr_file.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": reply}]}}) + "\n")
        ag = {"type": "claude", "last": reply[-400:], "said": reply}
        greenlight.reply_asking(ag, ask)
        assert ag["last"] == reply
        (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [dict(row, agent=ag)]}))
        greenlight.ping(f"{row['name']}: {ask}", f"@release:{i}", [row["id"]], "agent-waiting", ask=True, dedupe=False)
        rec = decisions.load()[-1]
        assert rec["key"] == f"@release:{i}" and reply in rec["question"]
        assert next(q for q in phone_answers.questions() if q["id"] == rec["id"])["question"] == rec["question"]

    # 7. _norm_said runs in linear time on adversarial repeated brackets and whitespace
    t0 = time.monotonic()
    assert asks.contains_said("[" * 80_000 + " " * 80_000 + "ok", "ok")
    assert time.monotonic() - t0 < 0.5

    # 8. So does _closing_question on opening quotes that are never closed, now that a message has no cap (it took 10 s at 100k chars)
    t0 = time.monotonic()
    assert greenlight._closing_question("‘a “b " * 17_000 + "x. Should we ship?", 120)
    assert time.monotonic() - t0 < 2


def test_plain_fallback_and_verbatim_preserve_long_goal_and_all_long_verifier_findings(member, gl_home, monkeypatch):
    """_plain and _text never cut a >300-char goal or truncate/drop >6 verifier findings over 200 chars each
    (both when the model writer is unavailable and on verbatim pings, including the iPhone phone_answers payload)."""
    import phone_answers
    row, _say = member
    long_goal = (
        "LONG_GOAL_START: Ensure every question Greenlight puts to the user — Full send or not — carries complete "
        "goal, stage, PR state, verifier findings, and the agent's whole message without ever cutting mid-sentence "
        "on Runway, Decision Queue, Answer Sheet, Overview cards, notifications, or the iPhone app, while keeping "
        "non-Full-send workspaces strictly manual with zero automatic answers. LONG_GOAL_END."
    )
    assert len(long_goal) > 350
    findings = [
        f"major: Finding #{i} describes a detailed reproducible failure across multi-host snapshots, remote queue "
        f"reconciliation, narrow 480px viewports, light and dark themes, and fallback persistence so the user has "
        f"full context to decide without opening logs (END_FINDING_{i})."
        for i in range(1, 9)
    ]
    assert len(findings) == 8 and all(len(x) > 220 for x in findings)
    row["goal"] = long_goal
    row["mr"]["verify"] = {"verdict": "fail", "phase": "escalated", "round": 3, "max_rounds": 3,
                           "defects": findings[:6], "unproven": findings[6:]}
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [row]}))
    monkeypatch.setattr(asks, "_ask_model", lambda *_a, **_k: None)

    for label, verbatim in (("writer-unavailable", False), ("verbatim", True)):
        res = greenlight.ping("footer: verification failed 3/3 rounds\nOptions: fix them | leave it",
                              f"@verdict:long-{label}", [row["id"]], "review-verdict",
                              ask=True, verbatim=verbatim, dedupe=False)
        assert res and res.get("asked"), label
        rec = decisions.load()[-1]
        q_text = rec["question"]
        assert long_goal in q_text, (label, "goal truncated", q_text[:450])
        for i, f_txt in enumerate(findings, 1):
            assert f_txt in q_text, (label, f"finding {i} missing or truncated")
        # iPhone phone_answers reads the exact same full text without truncation
        phone_qs = phone_answers.questions()
        mine = next(x for x in phone_qs if x["id"] == rec["id"])
        assert mine["question"] == q_text and long_goal in mine["question"] and all(f_txt in mine["question"] for f_txt in findings), label


def test_trust_prompt_ping_skips_compose_even_with_stale_scan_row(member, gl_home, monkeypatch):
    """ade_basement.surface_trust_prompt and trust-prompt/trust pings must never call asks.compose, _yolo_question, or add options,
    even when last.json predates the prompt (agent state none), both inside and outside Full send."""
    import ade_basement
    row, _say = member
    row["agent"] = {"state": "none", "type": "codex", "last": ""}  # stale scan predates the trust prompt
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [row]}))

    calls = {"model": 0, "yolo": 0}
    monkeypatch.setattr(asks, "_ask_model", lambda *_a, **_k: calls.__setitem__("model", calls["model"] + 1))
    monkeypatch.setattr(greenlight, "_yolo_question", lambda *_a, **_k: calls.__setitem__("yolo", calls["yolo"] + 1))

    for in_fs in (False, True):
        fullsend.set_member(row["path"], row["name"], row["card"], in_fs, wid=row["id"], branch=row["branch"])
        (greenlight.STATE / "pinged.json").write_text("{}")
        with decisions.book() as recs:
            for r in recs:
                r["closed"] = "resolved:test"
        before = len(decisions.load())
        ade_basement.surface_trust_prompt(row["path"], "codex", {"kind": "trust", "text": "Trust folder?"},
                                          name=row["name"], wid=row["id"])
        recs = decisions.load()
        assert len(recs) == before + 1, in_fs
        rec = recs[-1]
        assert rec["options"] == [] and rec.get("shown") in (None, []) and "Options:" not in rec["question"], (in_fs, rec)
        assert "open its terminal to confirm or decline" in rec["question"], (in_fs, rec["question"])
        # Direct asks.compose calls with kind="trust-prompt", "trust", or key-only "@trust:..." also return None on a stale scan row
        assert asks.compose("footer: waiting on a trust prompt", f"@other:{in_fs}", [row["id"]], "trust-prompt", True) is None
        assert asks.compose("footer: waiting on a trust prompt", f"@other2:{in_fs}", [row["id"]], "trust", True) is None
        assert asks.compose("footer: waiting on a trust prompt", f"@trust:keyonly-{in_fs}", [row["id"]], "other", True) is None
        # Key-only "@trust:..." ping with unrelated kind also skips compose and yolo
        greenlight.ping("footer: trust needed", key=f"@trust:keyonly-{in_fs}", ws=[row["id"]], kind="other", ask=True, dedupe=False)
        assert decisions.load()[-1]["options"] == []
    assert calls == {"model": 0, "yolo": 0}


def test_a_long_message_never_pushes_the_facts_out_of_the_writers_prompt():
    """The caller's question can quote the agent's whole message, and it comes first: the prompt has it
    once, bounded. The caller's own words are never cut from their middle."""
    long = "OPENING. " + "All checks passed. " * 2000 + "Should we release?"
    f = {"greenlight_says": f"ws: push?\n\n{long}", "goal": "GOAL_FACT", "agent": {"last_message": long}, "log": ["LOG_FACT"], "failed_approaches": ["FAILED_FACT"]}
    prompt = asks._prompt(f, [])
    assert all(x in prompt for x in ("GOAL_FACT", "LOG_FACT", "FAILED_FACT", "ws: push?")) and prompt.count("Should we release?") == 1
    assert f["greenlight_says"].endswith(long) and f["agent"]["last_message"] == long  # the question itself keeps all of it
    own = f | {"greenlight_says": "ws: push? " + "Checked a file. " * 1000 + "CALLER_WARNING " + "Checked a file. " * 1000 + "CALLER_END"}
    prompt = asks._prompt(own, [])
    assert all(x in prompt for x in ("GOAL_FACT", "LOG_FACT", "FAILED_FACT", "CALLER_WARNING", "CALLER_END"))


def test_ping_preserves_waiting_codex_reply_over_newer_claude_transcript(member, gl_home, monkeypatch):
    """Waiting Codex reply must not be replaced by a newer Claude (or unrelated Codex) transcript in the same workspace."""
    import pathlib
    import phone_answers
    from dash_rpc import transcripts

    r, say = member
    fullsend.set_member(r["path"], r["name"], r["card"], False, wid=r["id"], branch=r["branch"])
    r["name"] = "release"
    r["goal"] = "Ship the backup-verified release safely"
    r["next"] = {"owner": "me", "step": "ready", "action": "agent is waiting on your answer"}
    codex_reply = (
        "Release preflight audit summary.\n\n"
        + ("Verified staging checksums and migration dry-runs. " * 350)
        + "\n\nBLOCK until the backup is verified.\n\n"
        + ("Additional telemetry checks passed cleanly. " * 350)
        + "\n\nShould we ship?"
    )
    assert len(codex_reply) > 32_000
    r["agent"] = {"state": "waiting", "type": "codex", "last": codex_reply, "said": codex_reply,
                  "asking": {"agent": "codex", "kind": "reply", "text": "Should we ship?", "cmd": ""}}
    (gl_home / "last.json").write_text(json.dumps({"rows": [r]}))

    # Real Claude transcript on disk in the same workspace (newer than Codex)
    claude_tr = pathlib.Path(r["path"]) / "claude-doc-session.jsonl"
    claude_tr.write_text(
        json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "Updated the documentation README with no blockers."}]}}) + "\n"
    )
    # Use the real dash.last_said with transcript_files returning the Claude transcript
    monkeypatch.setattr(dash, "last_said", transcripts.last_said)
    monkeypatch.setattr(transcripts, "transcript_files", lambda _p, kind=None: [(claude_tr, "claude")] if kind in (None, "claude") else [])
    say["out"] = ""  # writer unavailable -> plain fallback

    for verbatim, key in ((False, "w1"), (True, "w1-verbatim")):
        sent = greenlight.ping("Should we ship?\nOptions: Ship | Wait", key=key, ws=[r["id"]], kind="agent-waiting",
                               ask=True, verbatim=verbatim, dedupe=False)
        assert sent and sent.get("asked") and "auto" not in sent, verbatim
        rec = decisions.load()[-1]
        assert "BLOCK until the backup is verified." in rec["question"], (verbatim, rec["question"][:400])
        assert "Updated the documentation README" not in rec["question"], (verbatim, rec["question"][:400])
        phone_qs = phone_answers.questions()
        mine = next(x for x in phone_qs if x["id"] == rec["id"])
        assert "BLOCK until the backup is verified." in mine["question"]
        assert "Updated the documentation README" not in mine["question"]

    # Even a newer Codex transcript from a DIFFERENT session must not overwrite the waiting Codex reply
    other_codex_tr = pathlib.Path(r["path"]) / "rollout-2026-12-30T10-00-00-11111111-1111-1111-1111-111111111111.jsonl"
    other_codex_tr.write_text(
        json.dumps({"payload": {"type": "message", "role": "assistant", "content": [{"text": "Unrelated Codex doc task finished."}]}}) + "\n"
    )
    monkeypatch.setattr(transcripts, "transcript_files", lambda _p, kind=None: [(other_codex_tr, "codex")] if kind in (None, "codex") else [])
    f_other = asks.facts(r, {}, "Should we ship?", local="synchronized")
    assert "BLOCK until the backup is verified." in f_other["agent"]["last_message"]
    assert "Unrelated Codex doc task" not in f_other["agent"]["last_message"]

    # When the row only has a truncated tail of the SAME Codex reply, the matching Codex transcript expands it to full
    matching_codex_tr = pathlib.Path(r["path"]) / "rollout-2026-12-30T11-00-00-22222222-2222-2222-2222-222222222222.jsonl"
    matching_codex_tr.write_text(
        json.dumps({"payload": {"type": "message", "role": "assistant", "content": [{"text": codex_reply}]}}) + "\n"
    )
    monkeypatch.setattr(transcripts, "transcript_files", lambda _p, kind=None: [(matching_codex_tr, "codex")] if kind in (None, "codex") else [])
    r_tail = dict(r, agent={"state": "waiting", "type": "codex", "last": codex_reply[-400:], "last_truncated": True})
    f_match = asks.facts(r_tail, {}, "Should we ship?", local="synchronized")
    assert "BLOCK until the backup is verified." in f_match["agent"]["last_message"]

    # Overlapping reply without sid: complete reply "… Ship?" must NOT be replaced by another session's "Other release approved. Ship?"
    overlap_tr = pathlib.Path(r["path"]) / "rollout-2026-12-30T12-00-00-33333333-3333-3333-3333-333333333333.jsonl"
    overlap_tr.write_text(
        json.dumps({"payload": {"type": "message", "role": "assistant", "content": [{"text": "Other release approved. Ship?"}]}}) + "\n"
    )
    monkeypatch.setattr(transcripts, "transcript_files", lambda _p, kind=None: [(overlap_tr, "codex")] if kind in (None, "codex") else [])
    r_ellipsis = dict(r, agent={"state": "waiting", "type": "codex", "last": "… Ship?"})
    f_overlap = asks.facts(r_ellipsis, {}, "Ship?", local="synchronized")
    assert f_overlap["agent"]["last_message"] == "… Ship?"

    # diagnostic_ask preserves structured permission prompt even when earlier ag.last contains a superstring of it
    monkeypatch.setattr(transcripts, "transcript_files", lambda _p, kind=None: [])
    r_perm = dict(r, agent={"state": "waiting", "type": "codex", "last": "Allow shell command? pytest -q --collect-only",
                            "asking": {"agent": "codex", "kind": "permission", "text": "Allow shell command?", "cmd": "pytest -q"}})
    diag_q = asks.diagnostic_ask(row=r_perm, card={}, raw="", loop={"count": 3, "limit": 3, "step": "ready"})
    assert diag_q["text"].count("Allow shell command?") >= 2 and "`pytest -q`" in diag_q["text"]


def test_last_said_filters_by_sid_and_validates_agy_workspace(tmp_path, monkeypatch):
    """transcripts.last_said honors sid for direct Claude/Codex lookup, returns '' for missing sid, and validates workspace ownership for agy."""
    import os
    import sqlite3
    import ade_common
    from dash_rpc import transcripts

    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    # 1. Two Claude sessions in ws_a: older sid_old and newer sid_new
    proj_root = tmp_path / "claude_projects"
    folder = proj_root / ade_common.project_folder(str(ws_a))
    folder.mkdir(parents=True)
    sid_old, sid_new = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    f_old = folder / f"{sid_old}.jsonl"
    f_new = folder / f"{sid_new}.jsonl"
    f_old.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "OLD_SESSION_WARNING. Ship?"}]}}) + "\n")
    f_new.write_text(json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "NEW_SESSION_OK. Ship?"}]}}) + "\n")
    os.utime(f_old, (1_700_000_100, 1_700_000_100))
    os.utime(f_new, (1_700_000_200, 1_700_000_200))
    monkeypatch.setattr(ade_common, "claude_projects", lambda: [proj_root])

    assert transcripts.last_said(str(ws_a), 0, kind="claude", sid=sid_old) == "OLD_SESSION_WARNING. Ship?"
    assert transcripts.last_said(str(ws_a), 0, kind="claude", sid=sid_new) == "NEW_SESSION_OK. Ship?"
    assert transcripts.last_said(str(ws_a), 0, kind="claude", sid="33333333-3333-3333-3333-333333333333") == ""

    # 2. Antigravity cross-workspace isolation: sid belonging to ws_b must NOT be returned for ws_a
    agy_home = tmp_path / "agy_home"
    agy_home.mkdir()
    monkeypatch.setenv("AGY_HOME", str(agy_home))
    sid_b = "44444444-4444-4444-4444-444444444444"
    tr_b = agy_home / "brain" / sid_b / ".system_generated" / "logs" / "transcript.jsonl"
    tr_b.parent.mkdir(parents=True)
    tr_b.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": "SECRET_WS_B_DATA"}) + "\n")
    db = sqlite3.connect(agy_home / "conversation_summaries.db")
    db.execute("create table conversation_summaries (conversation_id text, workspace_uris text)")
    db.execute("insert into conversation_summaries values (?, ?)", (sid_b, json.dumps([ws_b.as_uri()])))
    db.commit()
    db.close()

    assert transcripts.last_said(str(ws_b), 0, kind="agy", sid=sid_b) == "SECRET_WS_B_DATA"
    assert transcripts.last_said(str(ws_a), 0, kind="agy", sid=sid_b) == ""

    # 3. Antigravity explicit sid still resolves when >40 newer sessions exist in the same workspace
    now_ts = time.time() - 1000
    os.utime(tr_b, (now_ts, now_ts))
    db = sqlite3.connect(agy_home / "conversation_summaries.db")
    for i in range(42):
        sid_n = f"55555555-5555-5555-5555-{i:012d}"
        tr_n = agy_home / "brain" / sid_n / ".system_generated" / "logs" / "transcript.jsonl"
        tr_n.parent.mkdir(parents=True)
        tr_n.write_text(json.dumps({"type": "PLANNER_RESPONSE", "content": f"NEWER_{i}"}) + "\n")
        os.utime(tr_n, (now_ts + 10 + i, now_ts + 10 + i))
        db.execute("insert into conversation_summaries values (?, ?)", (sid_n, json.dumps([ws_b.as_uri()])))
    db.commit()
    db.close()
    assert transcripts.last_said(str(ws_b), 0, kind="agy", sid=sid_b) == "SECRET_WS_B_DATA"


def test_last_truncated_flag_tracks_truncation_explicitly():
    """workspace_row, reply_asking, and update_agent track last_truncated explicitly instead of guessing from a leading ellipsis."""
    import ade_common
    import dashboard_rows

    literal_ellipsis_msg = "… The release is ready.\n\nWARNING: backup verification pending.\n\nShould we ship?" + (" detail" * 80)
    assert len(literal_ellipsis_msg) > 500

    # 1. workspace_row: non-waiting long message sets last_truncated; waiting message keeps full and omits last_truncated
    w_done = {"worktreeId": "w1", "displayName": "rel", "path": "/tmp/rel", "repoId": "r1", "comment": "Ship",
              "agents": [{"state": "done", "agentType": "codex", "said": literal_ellipsis_msg}]}
    row_done, _ = greenlight.workspace_row(w_done, "b", "github", "o/r", {})
    assert row_done["agent"].get("last_truncated") is True and len(row_done["agent"]["last"]) == 400

    w_wait = dict(w_done, agents=[{"state": "waiting", "agentType": "codex", "said": literal_ellipsis_msg}])
    row_wait, _ = greenlight.workspace_row(w_wait, "b", "github", "o/r", {})
    assert row_wait["agent"]["last"] == literal_ellipsis_msg and not row_wait["agent"].get("last_truncated")

    # 2. reply_asking clears last_truncated when restoring full said onto last
    ag = dict(row_done["agent"])
    greenlight.reply_asking(ag, "Should we ship?")
    assert ag["state"] == "waiting" and ag["last"] == literal_ellipsis_msg and not ag.get("last_truncated")

    # 3. dashboard_rows.update_agent sets last_truncated when slicing non-waiting, clears when keeping full
    row_u = {"name": "rel", "agent": {"state": "none", "type": None, "last": ""}, "next": {"step": "ready", "owner": "me", "action": ""}}
    dashboard_rows.update_agent(row_u, {}, {"state": "done", "agentType": "codex", "said": literal_ellipsis_msg}, 0, False)
    assert row_u["agent"].get("last_truncated") is True and len(row_u["agent"]["last"]) == 400

    row_u["agent"]["asking"] = {"agent": "codex", "kind": "reply", "text": "Should we ship?", "cmd": "",
                                "said_h": ade_common.said_hash(literal_ellipsis_msg)}
    dashboard_rows.update_agent(row_u, {}, {"state": "done", "agentType": "codex", "said": literal_ellipsis_msg}, 0, False)
    assert row_u["agent"]["state"] == "waiting" and row_u["agent"]["last"] == literal_ellipsis_msg
    assert not row_u["agent"].get("last_truncated")


def test_fixture_budget_cold_then_warm(tmp_path):
    import os
    import subprocess
    import sys
    from pathlib import Path

    subprocess.run([sys.executable, "-c", """
import sys
from pathlib import Path
from unittest.mock import Mock
import pytest

sys.path.insert(0, sys.argv[2])
import conftest

assert "asks" not in sys.modules
for run, prior in (("cold", 0.0), ("warm", 12.0)):
    root = Path(sys.argv[1]) / run
    root.mkdir()
    with pytest.MonkeyPatch.context() as patch:
        home = conftest.gl_home.__wrapped__(root, patch)
        import asks
        import harness
        assert asks.STATE == home
        model = Mock(side_effect=AssertionError("unexpected model call"))
        patch.setattr(harness, "ask", model)
        assert asks._ask_model({}, [], run, "") is None
        model.assert_not_called()
        patch.setattr(asks, "_spent", [0.0])
        model.side_effect = None
        model.return_value = ""
        asks._ask_model({}, [], run, "")
        model.assert_called_once()
    assert asks._spent == [prior]
    asks._spent[0] = 12.0
""", str(tmp_path), str(Path(__file__).parent)], env=os.environ | {"PYTHONSAFEPATH": "1"}, check=True)
