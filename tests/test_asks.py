"""asks.py: the question a Full send workspace asks, its answers, and who carries them out."""
import json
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
    assert orchestrate.phase_me([r], cards) == ["footer"]
    assert not decisions.is_open(next(d for d in decisions.load() if d["id"] == first["id"])) and decisions.is_open(decisions.load()[-1])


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
    res = _ask(r, "footer: waiting on you", kind="agent-waiting")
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
    res = _ask(r, "footer: waiting on you", kind="agent-waiting")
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
