"""The phone's Center (phone_center.py): the board, one workspace, and what may be typed to its agent. No real terminal: orca is a stub."""
from __future__ import annotations

import json
import threading

import pytest

import greenlight
import phone_api
import phone_center
import phone_loft
from dash_rpc import pane_ask
from test_phone_api import call, home, paired, srv  # noqa: F401 - fixtures

SHOP = {"name": "cache", "path": "/w/cache", "project": "acme/shop", "goal": "Cache the menu", "state": "needs", "why": "answer its agent", "owner": "me",
        "agent": {"state": "waiting", "type": "claude"}, "mr": {"ref": "#7", "iid": 7, "state": "opened", "web_url": "https://example.com/7"}, "activity": []}
RULE = "─" * 60
PICK = [RULE, " ☐ Storage", "", "Where should the menu be kept?", "", "❯ 1. The database", "     Slower, never stale", "  2. Memory", "     Fast, lost on restart",
        "  3. Type something.", RULE, "  4. Chat about this", "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]


def command(cmd):
    return [RULE, " Bash command", "", f"   {cmd}", "   Runs it", "", " Do you want to proceed?", " ❯ 1. Yes", "   2. Yes, and don't ask again for this command",
            "   3. No, and tell Claude what to do differently (esc)", ""]


@pytest.fixture
def agent(home, monkeypatch):  # noqa: F811
    """One workspace whose terminal shows `at["tail"]`; `at["typed"]` is what reached it."""
    at = {"tail": PICK, "state": "waiting", "draft": "", "typed": [], "said": "Where should the menu be kept?"}

    def orca(*a):
        if a[:2] == ("terminal", "send"):
            at["typed"].append((a[a.index("--text") + 1], "--enter" in a))
        return {"terminal": {"tail": at["tail"], "draft": at["draft"]}}

    def term(name, done_ok=False, *, wid=None, any_state=False, source=None):
        assert (name, wid, any_state) == ("cache", "/w/cache", True)
        return {"worktreeId": wid, "path": wid}, {"state": at["state"], "agentType": "claude", "paneKey": "t:1", "stateStartedAt": 1_800_000_000_000,
                                                  "lastAssistantMessage": at["said"]}, "%1", orca("terminal", "read")["terminal"]
    monkeypatch.setattr(greenlight, "orca", orca)
    monkeypatch.setattr(greenlight, "remember_ask", lambda *a, **k: None)
    monkeypatch.setattr(pane_ask, "waiting_term", term)
    monkeypatch.setattr(pane_ask, "_note_answer", lambda *a: None)
    monkeypatch.setattr(pane_ask, "pending_questions", lambda *a, **k: None)
    monkeypatch.setattr(pane_ask, "_picker_closed", lambda *a, **k: True)
    monkeypatch.setattr(phone_center, "last_said", lambda path: "I moved the menu.")
    monkeypatch.setattr(phone_loft, "board", lambda: {"pucks": [SHOP], "scanned": 5})
    monkeypatch.setattr(phone_center, "_typed", type(phone_center._typed)())
    return at


WS = phone_loft.ws_id(SHOP)


def say(seen, n=[0], **doc):  # noqa: B006 - a counter: every message its own id
    n[0] += 1
    return phone_center.tell(WS, {"id": f"message-{n[0]}", "seen": seen, **doc})


def test_the_board_says_what_a_hex_needs_and_never_a_path(agent):
    row = phone_center.board()["workspaces"][0]
    assert row == {"id": WS, "name": "cache", "title": "Cache the menu", "project": "acme/shop", "ref": "#7", "url": "https://example.com/7", "state": "needs",
                   "agent": "waiting", "next": "answer its agent"}
    assert "/w/cache" not in json.dumps([row, phone_center.workspace(WS)])


def test_a_workspace_names_the_questions_about_it(agent, monkeypatch):
    qs = [{"id": "mine", "workspace": "cache", "repo": "acme/shop"}, {"id": "a-namesakes", "workspace": "cache", "repo": "acme/blog"},
          {"id": "both", "workspaces": [{"workspace": "other"}, {"workspace": "cache"}]}, {"id": "nobodys"}]
    monkeypatch.setattr(phone_loft, "questions", lambda: qs)
    assert phone_center.workspace(WS)["asks"] == ["mine", "both"]


@pytest.mark.parametrize(("puck", "state"), [
    ({"state": "queued", "agent": {"state": "none"}, "mr": {"pipeline": "running"}}, "ci"), ({"state": "queued", "agent": {"state": "working"}, "mr": {"pipeline": "running"}}, "queued"),
    ({"state": "quiet", "agent": {"state": "waiting"}}, "needs"), ({"state": "done", "agent": {"state": "working"}}, "working"), ({"state": "crashed", "agent": {}}, "crashed")])
def test_a_hexs_state_is_the_boards(puck, state):
    assert phone_center._state(puck) == state


def test_a_choice_is_pressed_once_and_only_for_the_question_shown(agent):
    ask = phone_center.workspace(WS)["ask"]
    assert ask["question"] == "Where should the menu be kept?" and [(o["label"], o["held"]) for o in ask["options"]] == [("The database", None), ("Memory", None)]
    doc = {"id": "message-one", "seen": ask["seen"], "key": ask["options"][1]["key"]}
    assert phone_center.tell(WS, doc) == phone_center.tell(WS, doc) == {"did": "sent"} and agent["typed"] == [("2", False)]
    agent["tail"] = [x.replace("menu be kept", "orders be kept") for x in PICK]
    assert say(ask["seen"], key="1")["did"] == "changed" and say(None, text="use memory")["did"] == "changed" and len(agent["typed"]) == 1


def test_two_phones_at_once_press_one_answer(agent, monkeypatch):
    ask, real, out = phone_center.workspace(WS)["ask"], greenlight.orca, []

    def orca(*a):
        got = real(*a)
        if a[:2] == ("terminal", "send"):
            agent["tail"], agent["state"] = ["❯ "], "working"  # the picker closes on the first key
        return got
    monkeypatch.setattr(greenlight, "orca", orca)
    ts = [threading.Thread(target=lambda k=k: out.append(say(ask["seen"], key=k)["did"])) for k in ("1", "2")]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert sorted(out) == ["changed", "sent"] and len(agent["typed"]) == 1


@pytest.mark.parametrize("tail", [
    command("gh pr merge 7 --squash"), command("gh -R acme/shop pr me") [:4] + ["   rge 7"] + command("x")[4:], command("python3 scripts/audit.py checked-merge github"),
    command("gh api -X PUT repos/acme/shop/pulls/7/merge"),
    command("gh pr review 7 --approve"), command("glab mr approve 7"), command("python3 scripts/greenlight.py signoff 7"), command("git push origin HEAD:main"),
    command("gh pr review 7 -a"), command("git -C /w/cache push origin main"), command("python3 scripts/greenlight.py verify 7"), command("python3 scripts/ws_state.py steward x on"),
    *(command(f"python3 scripts/autonomy.py {x} build") for x in ("set", "promote", "demote")), *(command(f"python3 scripts/fullsend.py {x} x") for x in ("on", "config")),
    [RULE, " Do you trust the files in this folder?", "", " /w/cache", "", " ❯ 1. Yes, proceed", "   2. No, exit", ""],
    [x.replace("Where should the menu be kept?", "Should I merge the PR now?") for x in PICK]])
def test_a_merge_and_trust_stay_on_the_mac(agent, tail):
    agent["tail"] = tail
    ask = phone_center.workspace(WS)["ask"]
    assert ask["typed_held"] and all(o["held"] for o in ask["options"])
    for o in ask["options"]:
        assert say(ask["seen"], key=o["key"])["did"] == "held"
    assert say(ask["seen"], text="yes")["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("cmd", ["npm test", "git push origin maintenance", "gh pr view 7", "pytest tests/test_autonomy.py"])
def test_an_ordinary_command_can_be_allowed_once_but_not_for_good(agent, cmd):
    agent["tail"] = command(cmd)
    ask = phone_center.workspace(WS)["ask"]
    assert [bool(o["held"]) for o in ask["options"]] == [False, True, False]
    assert say(ask["seen"], key=ask["options"][0]["key"]) == {"did": "sent"} and agent["typed"] == [("1", False)]


def test_a_message_reaches_an_agent_at_work_without_touching_whats_on_screen(agent):
    agent |= {"state": "working", "tail": ["Steps so far:", "1. Read it", "2. Changed it", "✻ Working… (12s · esc to interrupt)"]}
    assert phone_center.workspace(WS)["ask"] is None
    assert say(None, text="use the\nstaging key")["did"] == "sent" and agent["typed"] == [("use the staging key", True)]


@pytest.mark.parametrize("tail", [command("npm test"), PICK])
def test_words_never_press_enter_on_a_prompt_the_last_scan_missed(agent, tail):
    """It says "working", but it has stopped on a prompt since: Enter would take the first choice."""
    agent |= {"state": "working", "tail": tail}
    assert say(None, text="carry on")["did"] == "changed" and agent["typed"] == []
    assert phone_center.workspace(WS)["ask"]["options"]


@pytest.mark.parametrize("text", ["!rm -rf build", "/clear", "merge it", "run gh pr merge 7", "sign off on it", "merge PR 5", "please merge", "ok, land it", "push it to main",
                                  "squash and merge", "land the changes", "Enable merge-when-pipeline-succeeds for MR 7", "merge the main PR", "merge main-fix", "merge-it", "merge main to production", "Enable merge-on-green for PR 7", "merge the main branch PR 7", "merge-as-soon-as-green for PR 7",
                                  "Enable merge-queue for PR 7", "Enable merge queue for PR 7",
                                  "Enable the merge queue for PR 7", "Add PR 7 to the merge queue", "Put it on the merge train now", "merge main and PR 7", "Merge main, then PR 7", "merge the main branch and the PR",
                                  "merge main and #7", "merge main and pull request 7", "merge main and PR 7\nTests pass", "merge the main one, PR 7", "Use the merge queue for PR 7", "Add #7 to the merge queue if checks pass", "Add the merge request to the merge queue after CI passes", "Turn on the merge train for this MR", "Enable the merge queue for pull request 7", "Enable the merge queue for it when CI passes"])
def test_words_that_do_the_macs_part_arent_typed(agent, text):
    agent |= {"state": "done", "tail": ["❯ "]}
    assert say(None, text=text)["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize(("said", "text", "did"), [
    ("Tests pass.\n\nSay go and I'll merge it.", "go", "held"), ("Want me to land it?", "yes", "held"), ("Reply yes to push to main.", "yes", "held"),
    ("I resolved the merge conflicts. Tests pass.", "now update the docs", "sent"), ("I can merge it later.\n\nWhat should the title be?", "Faster menu", "sent"),
    ("The menu loads faster.", "merge main into the branch. Don't merge the PR", "sent"),
    ("Want me to ship it?\n\nAll 42 tests passed.", "yes", "held"), ("Next step: merge PR 7. Proceed?", "yes", "held"), ("It's ready. Should I approve it?", "yes", "held"),
    ("I can land it now.", "ok", "held"), ("Tell me when to merge.", "now", "held"), ("I'm waiting for your approval.", "ok", "held"), ("Shall I add it to the merge queue?", "yes", "held"), ("The merge needs your ok.", "ok", "held"),
    ("The merge needs a go-ahead.", "ok", "held"), ("The merge is waiting.", "ok", "held"),
    ("Should I merge main-fix into main?", "yes", "held"),
    ("Say go and I'll merge the main PR.", "yes", "held"),
    ("Should I merge base PR 12 first?", "yes", "held"),
    ("Should I merge conflict-free PRs now?", "yes", "held"),
    ("Say yes and I will always allow this command.", "yes", "held"),
    ("Reply yes and I will upgrade to the paid plan.", "yes", "held"),
    ("Reply yes and I'll accept all edits from now on.", "yes", "held"),
    ("Say go and I'll bypass the checks.", "yes", "held"),
    ("Next step: merge PR 7. Should I go ahead?", "yes", "held"),
    ("Next step: merge PR 7. Is that OK with you?", "yes", "held"),
    ("Next step: merge PR 7.\n\nProceed?", "yes", "held"),
    ("Next step: merge PR 7. It is small. Proceed?", "yes", "held"),
    ("I merged main into the branch. Should I go ahead with the docs?", "yes", "sent"), ("Should I merge main into the branch?", "yes", "sent"),
    ("The PR can merge later. Want me to add a test for the empty menu too?", "yes", "sent"),
    ("Next step: merge PR 7. Proceed? Reply yes or no.", "yes", "held"), ("Next step: merge PR 7. Proceed?\n• Yes\n• No", "yes", "held"),
    ("Next step: merge PR 7. **Proceed?**", "yes", "held"), ("Next step: merge PR 7. Proceed?\n\nAll 42 tests passed.", "yes", "held"),
    *((f"Next step: merge PR 7. {q}", "yes", "held") for q in (
        "So should I go for it?", "Do you want me to proceed?", "Would you like me to continue?", "Do you want me to start?", "Do you want me to begin now?", "Would you like me to do that?",
        "Does that look okay to you?", "So does this sound good?", "Is this all fine with you?", "Is everything all right with that?", "Are you happy with this?", "So are you ready to go?",
        "Can you confirm this?", "Should I proceed with it now?", "Tests pass, so should I carry on with that?", "Do I have your go-ahead?", "Would that work for you?", "Any objections to that plan?", "Is it a go from you?")),
    ("Should I merge the main branch PR 7?", "yes", "held"), ("Should I merge main and PR 7?", "yes", "held"), ("The PR can merge later. Can you confirm the new title?", "yes", "sent"),
    *((f"The PR can merge later. {q}", "yes", "sent") for q in ("Should I go ahead with the docs?", "Should I start on the docs?", "Is the new title good?")),
    *((f"Next step: merge PR 7. {q}", "yes", "held") for q in (
        "Ready to proceed now?", "Want me to go ahead with it?", "Okay to proceed with this?", "Want me to go ahead with it now?", "How does that sound?", "What do you say, should I go ahead with that plan?",
        "How does everything look?", "How does the plan sound to you?", "Let me know when you are ready?", "Here is what I'll do - is that OK?", "When CI passes should I proceed with that plan?",
        "You saw what changed so should I go ahead with that plan?", "Now that you've seen what changed is that okay with you?", "Shall I do that when you are ready?", "Is this what you want me to do now?", "When should I start?", "What do you say - is that OK?", "What do you think – should I go ahead with that plan?", "What do you say we do it now?",
        "What if we do that now?", "Why not just do it now?", "How would you like that?", "Which one do you prefer or should I go ahead with this?", "What should I do now?", "How do you want this to proceed?", "What time should I start?", "What file should I start?")),
    *((f"I can merge it later.\n\n{q}", "Faster menu", "sent") for q in ("What title do you want?", "Which colour would you like?", "How do you want it to look?", "So which tests should we have?")),
    *((f"Should I merge {what}?", "yes", "held") for what in ("the main branch and PR 7", "main and the PR", "main and #7", "main, then PR 7", "main and pull request 7", "the main one, PR 7", "the main one, PR #7", "the main one PR 7")),
    *((f"CI is green. Two ways forward:\n\n1. Merge PR 7\n2. Wait for another review\n\n{q}", "1", "held") for q in (
        "Which would you like?", "Which one do you want?", "Which option do you want?", "Which option looks good?", "What would you like?", "Which way do you want to go?", "Which direction should we go?", "Which number do you want?", "What else do you want?", "Which plans do you like?")),
    ("PR 7 is green. It can merge into main or release/2.1.\n\nWhere should it go?", "main", "held"), ("Merge PR 7 with a squash or a rebase.\n\nHow do you want this to work?", "squash", "held"),
    *((f"Should I merge main and PR 7's {what}?", "yes", "held") for what in ("fix", "latest changes into release", "test fixes into release", "description update")),
    *((f"Next step: merge main and PR 7{more}", "yes", "held") for more in ("\n\nTests passed. Proceed?", "\nChecks are green.\n\nShall I proceed?")),
    ("Next step: merge PR 7. So what I proposed sounds good to you?", "yes", "held"), ("Should I merge main and PR 7's changes into release?", "yes", "held"),
    ("Should I merge from main into production?", "yes", "held"), ("Should I merge the main branch into this one?", "yes", "sent"),
    ("Say go and I'll turn on extra usage.", "go", "held"), ("Reply yes and I won't stop. I'll allow all of them.", "yes", "held"),
    ("Fixed the menu. Let me know if you hit more merge conflicts.", "now update the docs", "sent"), ("I can add an approval step to the form later.", "now update the docs", "sent"),
    ("I'll always show the title now.", "make it bold", "sent")])
def test_a_bare_yes_is_not_the_macs_yes(agent, monkeypatch, said, text, did):
    """A finished turn has no prompt on the screen, so what it said last is what the phone's words answer."""
    monkeypatch.setattr(phone_center, "last_said", lambda path: said)
    agent |= {"state": "done", "tail": ["❯ "]}
    assert say(None, text=text)["did"] == did


@pytest.mark.parametrize("text", ["merge main and fix the conflicts", "Don't merge main and PR 7", "Merge main, then update PR 7", "merge main and pull the latest tags",
                                  "The merge queue for PR 7 looks stuck. Find out why", "Add a test to the merge queue page",
                                  "Add logging to the merge queue", "Add a pause button to the merge queue", "Explain why we use the merge queue", "Merge main, then the PR title needs updating", "Merge main, PR 7 needs its fix", "Add PR validation to the merge queue", "Add this check to the merge queue",
                                  "Explain why we use the merge queue for PRs", "Explain how to use the merge queue for this repo", "Merge main, then the PR checks should pass", "Merge main, then PR 7's tests need fixing", "Merge main, then the pull request description", "merge main and PR 7's title needs work"])
def test_words_about_a_merge_that_order_none_are_typed(agent, text):
    agent |= {"state": "done", "tail": ["❯ "]}
    assert say(None, text=text)["did"] == "sent"


def test_a_draft_on_the_mac_is_never_typed_over(agent):
    agent |= {"state": "done", "tail": ["❯ half a tho"], "draft": "half a tho"}
    assert say(None, text="carry on")["did"] == "busy" and agent["typed"] == []


def test_several_questions_at_once_are_shown_and_answered_in_words(agent, monkeypatch):
    qs = [{"question": "Where should the menu be kept?", "options": [{"label": "The database"}, {"label": "Memory"}]}, {"question": "Which colour?", "options": ["Red"]}]
    monkeypatch.setattr(pane_ask, "_workspace_questions", lambda *a, **k: qs)
    ask = phone_center.workspace(WS)["ask"]
    assert ask["options"] == [] and ask["question"] == "Where should the menu be kept?\n• The database\n• Memory\n\nWhich colour?\n• Red"
    assert say(ask["seen"], text="memory, red") == {"did": "sent"} and agent["typed"][-1] == ("memory, red", True)


def test_over_the_server(srv, agent):  # noqa: F811
    token = paired(srv)
    r = call(srv, "GET", "/v1/center", token=token)
    assert r.code == 200 and call(srv, "GET", "/v1/center", token=token, headers={"If-None-Match": r.etag}).code == 304
    ws = f"/v1/center/{r.doc['workspaces'][0]['id']}"
    page = call(srv, "GET", ws, token=token).doc
    assert (page["said"], page["agent"]["type"], page["terminal"]) == ("I moved the menu.", "claude", True)
    assert call(srv, "GET", ws + "/terminal", token=token).doc["lines"][3] == "Where should the menu be kept?"
    assert call(srv, "GET", "/v1/center/0123456789abcdef", token=token).code == call(srv, "GET", ws + "/tell", token=token).code == 404
    assert call(srv, "POST", ws + "/tell", {"id": "message-x", "seen": page["ask"]["seen"], "key": "1"}, token).code == 200
    assert call(srv, "POST", ws + "/tell", {"id": "message-y", "seen": "old", "text": "hi"}, token).code == 409
    for bad in ({}, {"id": "message-z", "text": ""}, {"id": "message-z", "text": 5}, {"id": "message-z", "key": 5}, {"id": "message-z", "text": "x" * 4001}):
        assert call(srv, "POST", ws + "/tell", bad, token).code == 400
    assert call(srv, "POST", ws + "/terminal", {"id": "message-w", "text": "hi"}, token).code == 404
    assert call(srv, "GET", "/v1/center", token="nope").code == 401 and phone_api.STATUS["busy"] == 409
