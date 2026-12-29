"""The phone's Center (phone_center.py): the board, one workspace, and what may be typed to its agent. No real terminal: orca is a stub."""
from __future__ import annotations

import json
import textwrap
import threading
import time

import pytest

import decisions
import greenlight
import phone_api
import phone_center
import phone_loft
from dash_rpc import pane_ask
from test_agent_questions import CODEX_QUESTION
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
    at = {"tail": PICK, "state": "waiting", "draft": "", "typed": [], "said": "Where should the menu be kept?", "since": 1_800_000_000_000}

    def orca(*a):
        if a[:2] == ("terminal", "send"):
            at["typed"].append((a[a.index("--text") + 1], "--enter" in a))
        return {"terminal": {"tail": at["tail"], "draft": at["draft"]}}

    def term(name, done_ok=False, *, wid=None, any_state=False, source=None):
        assert (name, wid, any_state) == ("cache", "/w/cache", True)
        return {"worktreeId": wid, "path": wid}, {"state": at["state"], "agentType": "claude", "paneKey": "t:1", "stateStartedAt": at["since"],
                                                  at.get("said_as", "lastAssistantMessage"): at["said"]}, "%1", orca("terminal", "read")["terminal"]
    monkeypatch.setattr(greenlight, "orca", orca)
    monkeypatch.setattr(greenlight, "remember_ask", lambda *a, **k: None)
    monkeypatch.setattr(pane_ask, "waiting_term", term)
    monkeypatch.setattr(pane_ask, "_note_answer", lambda *a: None)
    monkeypatch.setattr(pane_ask, "pending_questions", lambda *a, **k: None)
    monkeypatch.setattr(pane_ask, "_picker_closed", lambda *a, **k: True)
    monkeypatch.setattr(decisions, "quiet", lambda *a: None)
    monkeypatch.setattr(phone_center, "last_said", lambda path: "I moved the menu.")
    monkeypatch.setattr(phone_loft, "board", lambda: {"pucks": [SHOP], "scanned": 5})
    monkeypatch.setattr(phone_center, "_typed", type(phone_center._typed)())
    return at


WS = phone_loft.ws_id(SHOP)
NOTE, CLOSED = pane_ask._note_answer, pane_ask._picker_closed  # the real ones: the fixture stubs them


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
    monkeypatch.setattr(phone_center.phone_answers, "open_records", lambda: qs)
    assert phone_center.workspace(WS)["asks"] == ["mine", "both"]


@pytest.mark.parametrize(("puck", "state"), [
    ({"state": "queued", "agent": {"state": "none"}, "mr": {"pipeline": "running"}}, "ci"), ({"state": "quiet", "mr": {"pipeline": "running"}}, "quiet"),
    ({"state": "quiet", "hidden": True, "mr": {"pipeline": "running"}}, "ci"), ({"state": "working", "owner": "ci", "mr": {"pipeline": "running"}}, "ci"),
    ({"state": "working", "owner": "working", "mr": {"pipeline": "running"}}, "working"), ({"state": "queued", "agent": {"state": "working"}, "mr": {"pipeline": "running"}}, "queued"),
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
        time.sleep(0.1)  # long enough that, without the lock, both read the question before either answers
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
                                  "merge main and #7", "merge main and pull request 7", "merge main and PR 7\nTests pass", "merge the main one, PR 7", "Use the merge queue for PR 7", "Activate the merge queue for PR 7", "The merge queue for PR 7 looks stuck. Find out why", "Explain why we use the merge queue for PRs", "Add #7 to the merge queue if checks pass", "Add the merge request to the merge queue after CI passes", "Turn on the merge train for this MR", "Enable the merge queue for pull request 7", "Enable the merge queue for it when CI passes"])
def test_words_that_do_the_macs_part_arent_typed(agent, text):
    agent |= {"state": "done", "tail": ["❯ "]}
    assert say(None, text=text)["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize(("said", "text", "did"), [
    ("Tests pass.\n\nSay go and I'll merge it.", "go", "held"), ("Want me to land it?", "yes", "held"), ("Reply yes to push to main.", "yes", "held"),
    ("I resolved the merge conflicts. Tests pass.", "now update the docs", "sent"), ("I can merge it later.\n\nWhat should the title be?", "Faster menu", "held"),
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
    ("The PR can merge later. Want me to add a test for the empty menu too?", "yes", "held"),
    ("Next step: merge PR 7. Proceed? Reply yes or no.", "yes", "held"), ("Next step: merge PR 7. Proceed?\n• Yes\n• No", "yes", "held"),
    ("Next step: merge PR 7. **Proceed?**", "yes", "held"), ("Next step: merge PR 7. Proceed?\n\nAll 42 tests passed.", "yes", "held"),
    *((f"Next step: merge PR 7. {q}", "yes", "held") for q in (
        "So should I go for it?", "Do you want me to proceed?", "Would you like me to continue?", "Do you want me to start?", "Do you want me to begin now?", "Would you like me to do that?",
        "Does that look okay to you?", "So does this sound good?", "Is this all fine with you?", "Is everything all right with that?", "Are you happy with this?", "So are you ready to go?",
        "Can you confirm this?", "Should I proceed with it now?", "Tests pass, so should I carry on with that?", "Do I have your go-ahead?", "Would that work for you?", "Any objections to that plan?", "Is it a go from you?")),
    ("Should I merge the main branch PR 7?", "yes", "held"), ("Should I merge main and PR 7?", "yes", "held"), ("The PR can merge later. Can you confirm the new title?", "yes", "held"),
    *((f"The PR can merge later. {q}", "yes", "held") for q in ("Should I go ahead with the docs?", "Should I start on the docs?", "Is the new title good?")),
    *((f"Next step: merge PR 7. {q}", "yes", "held") for q in (
        "Ready to proceed now?", "Want me to go ahead with it?", "Okay to proceed with this?", "Want me to go ahead with it now?", "How does that sound?", "What do you say, should I go ahead with that plan?",
        "How does everything look?", "How does the plan sound to you?", "Let me know when you are ready?", "Here is what I'll do - is that OK?", "When CI passes should I proceed with that plan?",
        "You saw what changed so should I go ahead with that plan?", "Now that you've seen what changed is that okay with you?", "Shall I do that when you are ready?", "Is this what you want me to do now?", "When should I start?", "What do you say - is that OK?", "What do you think – should I go ahead with that plan?", "What do you say we do it now?",
        "What if we do that now?", "Why not just do it now?", "How would you like that?", "Which one do you prefer or should I go ahead with this?", "What should I do now?", "How do you want this to proceed?", "What time should I start?", "What file should I start?")),
    *((f"I can merge it later.\n\n{q}", "Faster menu", "held") for q in ("What title do you want?", "Which colour would you like?", "How do you want it to look?", "So which tests should we have?")),
    *((f"Should I merge {what}?", "yes", "held") for what in ("the main branch and PR 7", "main and the PR", "main and #7", "main, then PR 7", "main and pull request 7", "the main one, PR 7", "the main one, PR #7", "the main one PR 7")),
    *((f"CI is green. Two ways forward:\n\n1. Merge PR 7\n2. Wait for another review\n\n{q}", "1", "held") for q in (
        "Which would you like?", "Which one do you want?", "Which option do you want?", "Which option looks good?", "What would you like?", "Which way do you want to go?", "Which direction should we go?", "Which number do you want?", "What else do you want?", "Which plans do you like?")),
    ("PR 7 is green. It can merge into main or release/2.1.\n\nWhere should it go?", "main", "held"), ("Merge PR 7 with a squash or a rebase.\n\nHow do you want this to work?", "squash", "held"),
    *((f"Should I merge main and PR 7's {what}?", "yes", "held") for what in ("fix", "latest changes into release", "test fixes into release", "description update")),
    *((f"Next step: merge main and PR 7{more}", "yes", "held") for more in ("\n\nTests passed. Proceed?", "\nChecks are green.\n\nShall I proceed?")),
    ("Next step: merge PR 7. So what I proposed sounds good to you?", "yes", "held"), ("Should I merge main and PR 7's changes into release?", "yes", "held"),
    ("Should I merge from main into production?", "yes", "held"), ("Should I merge the main branch into this one?", "yes", "sent"),
    ("Say go and I'll turn on extra usage.", "go", "held"), ("Shall I merge PR 7?", "You have my permission", "held"), ("Shall I merge PR 7?", "I looked at it and you have my permission", "held"), *(("Shall I merge PR 7?", t, "held") for t in ("Permission granted, and thanks for checking", "You have permission", "You've got my permission", "I give you permission", "I grant you permission to continue", "Go right ahead", "You may continue")),
    *(("Shall I merge PR 7?", t, "sent") for t in ("update the docs first", "run the tests again", "No, you do not have my permission", "you don't have my permission", "Don't merge it until you have my approval", "Not until you have my approval", "Wait until you have my ok", "Fix the file permission bug in the uploader first")),
    *((f"Did you merge PR 7?{q}", "yes", "held") for q in ("", " Or should I do it now?", " Should I go ahead?", "\n\nProceed?", " I can do it now if you want.")),
    *((f"I can merge it later.\n\nI updated the header.\n\n{q}", "Faster menu", "sent") for q in ("What title do you want?", "Which colour would you like?", "How do you want it to look?", "So which tests should we have?")),
    ("Next step: merge PR 7. Should I execute that plan?", "yes", "held"), ("Did you merge PR 7 or should I do it now?", "yes", "held"), ("Reply yes and I won't stop. I'll allow all of them.", "yes", "held"),
    ("Fixed the menu. Let me know if you hit more merge conflicts.", "now update the docs", "sent"), ("I can add an approval step to the form later.", "now update the docs", "sent"),
    ("I'll always show the title now.", "make it bold", "sent")])
def test_a_bare_yes_is_not_the_macs_yes(agent, monkeypatch, said, text, did):
    """A finished turn has no prompt on the screen, so what it said last is what the phone's words answer. A merge in the sentence before the
    question holds a yes or a word or two, even one it only mentions: which of the two they answer can't be told."""
    monkeypatch.setattr(phone_center, "last_said", lambda path: said)
    agent |= {"state": "done", "tail": ["❯ "], "said": said}
    assert say(None, text=text)["did"] == did


@pytest.mark.parametrize("text", ["merge main and fix the conflicts", "Don't merge main and PR 7", "Merge main, then update PR 7", "merge main and pull the latest tags",
                                  "Add a test to the merge queue page",
                                  "Add logging to the merge queue", "Add a pause button to the merge queue", "Explain why we use the merge queue", "Merge main, then the PR title needs updating", "Merge main, PR 7 needs its fix", "Add PR validation to the merge queue", "Add this check to the merge queue",
                                  "Explain how to use the merge queue for this repo", "Merge main, then the PR checks should pass", "Merge main, then PR 7's tests need fixing", "Merge main, then the pull request description", "merge main and PR 7's title needs work"])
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


def ask_of(agent, question, *labels, detail=""):
    """A picker asking `question`; the first choice carries `detail`."""
    agent["tail"] = [RULE, " ☐ Next", "", question, "", *(x for i, label in enumerate(labels, 1) for x in (f"{'❯' if i == 1 else ' '} {i}. {label}", *([f"     {detail}"] if detail and i == 1 else []))),
                     "", "Enter to select · ↑/↓ to navigate · Esc to cancel"]
    return phone_center.workspace(WS)["ask"]


def test_parked_work_is_left_off_unless_chief_drives_it(agent, monkeypatch):
    rows = [SHOP, SHOP | {"name": "parked", "path": "/w/parked", "hidden": True}, SHOP | {"name": "driven", "path": "/w/driven", "hidden": True, "full_send": True}]
    monkeypatch.setattr(phone_loft, "board", lambda: {"pucks": rows, "scanned": 5})
    assert [w["name"] for w in phone_center.board()["workspaces"]] == ["cache", "driven"]


def test_a_page_names_only_its_own_repos_questions(agent, monkeypatch):
    asked = {"via": "ping", "workspace": "cache", "answer": None}
    monkeypatch.setattr(decisions, "is_open", lambda r: True)
    monkeypatch.setattr(decisions, "load", lambda: [asked | {"id": "a-1", "repo": "acme/shop"}, asked | {"id": "b-1", "repo": "acme/else"}])
    assert phone_center.workspace(WS)["asks"] == ["a-1"]


@pytest.mark.parametrize("question", [
    "Spend $500 now?", "Pay the invoice?", "Purchase the add-on?", "Buy more seats?", "Add funds to the account?", "Switch to gpt-6-luna for lower credit usage?", "Upgrade the plan?",
    "Charge my card?", "Is 50 USD fine?", "Is $50 fine?", "Sign off on the release?", "Promote this to full send?", "I am ready to merge PR #7 into main. Proceed?"])
def test_a_question_about_money_or_a_sign_off_stays_on_the_mac(agent, question):
    ask = ask_of(agent, question, "Yes", "No")
    assert ask["typed_held"] and all(o["held"] for o in ask["options"])
    assert say(ask["seen"], key="1")["did"] == say(ask["seen"], text="yes")["did"] == say(ask["seen"], text="1")["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("label", ["Yes, allow all edits", "Yes, and use auto mode", "Yes, auto-accept edits", "Yes, allow reading during this session", "Never show again", "Always allow it", "Bypass permissions", "Yes, don't prompt me again"])
def test_a_yes_that_outlives_the_question_is_held_but_words_arent(agent, label):
    ask = ask_of(agent, "Write to a.py?", "Yes", label)
    assert [bool(o["held"]) for o in ask["options"]] == [False, True] and not ask["typed_held"]
    assert say(ask["seen"], key="2")["did"] == say(ask["seen"], text="2")["did"] == say(ask["seen"], text=" 2\x00 ")["did"] == "held" and agent["typed"] == []


def test_what_a_choice_does_counts_as_much_as_its_name(agent):
    ask = ask_of(agent, "What next?", "Ship it", "Wait", detail="Merges PR #7 into main")
    assert ask["options"][0]["held"] == ask["typed_held"] == phone_center.ON_MAC
    assert say(ask["seen"], key="1")["did"] == say(ask["seen"], text="the first one")["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("cmd", ["greenlight.py tree merge x", "greenlight.py tree signoff x", "gh api graphql -f query=mergePullRequest"])
def test_a_command_that_merges_or_signs_off_is_held(agent, cmd):
    agent["tail"] = command(cmd)
    ask = phone_center.workspace(WS)["ask"]
    assert ask["typed_held"] and all(o["held"] for o in ask["options"])


@pytest.mark.parametrize("since", [1_800_000_000_000, None])
def test_a_hooks_prompt_takes_no_words(agent, since):
    agent["since"] = since  # with no start time its choices can't be offered
    agent["tail"] = ["Hooks need review", "2 hooks are new or changed.", "Hooks can run outside the sandbox after you trust them.", "", "› 1. Review hooks", "  2. Trust all and continue",
                     "  3. Continue without trusting (hooks won't run)", "", "  Press enter to confirm or esc to go back"]
    ask = phone_center.workspace(WS)["ask"]
    assert len(ask["options"]) == (3 if since else 0) and say(ask["seen"], text="go")["did"] == "held" and ask["typed_held"] and all(o["held"] for o in ask["options"])


@pytest.mark.parametrize("said", ["I am ready to merge PR #7 into main. Proceed?", "I am ready to merge PR #7 into main\nProceed?", "Pay $10.00 to continue?", "Merge PR #7 into release/1.4?", "Should I merge the PR in v1.2 now?", "Should I merge\nthe PR?",
                                  "Please confirm you want me to merge PR #7.", "I can merge PR #7. Please confirm.", "Merge PR #7? Or wait? Or close it?", "Always allow edits here?", "Never ask again about npm?", "Turn on auto mode?", "Allow edits for this session?", "Never prompt for npm?", "Want me to land it?", "Should I ship it?", "Reply yes to push to main.", "Did you merge\n\nShip?"])
def test_a_question_asked_in_prose_is_held_too(agent, said):
    agent |= {"tail": ["❯ "], "said": f"I ran the tests.\n\n{said}"}
    ask = phone_center.workspace(WS)["ask"]
    assert ask["options"] == [] and ask["typed_held"] and say(ask["seen"], text="yes")["did"] == "held" and agent["typed"] == []


def test_a_finished_agent_that_offers_to_merge_takes_no_yes(agent, monkeypatch):
    agent |= {"state": "done", "tail": ["❯ "], "said": "Everything is green. Shall I merge PR #7?"}
    assert phone_center.workspace(WS)["ask"] is None
    for said_as in ("lastAssistantMessage", "said"):  # a scan's word for it, and a live read's
        agent["said_as"] = said_as
        for yes in ("yes", "Go ahead", "ok", "okay", "Sure thing", "please do", "please", "👍", "👌", "fine", "approve", "I approve", "I do approve of this", "I confirm it is fine", "ship", "land it", "of course", "lgtm",
                    "no problem", "no problem, go ahead", "I looked at it, yes", "it looks good to me", "you can proceed with that", "all of it is approved", "then go for it", "absolutely, thank you"):
            assert say(None, text=yes)["did"] == "held" and agent["typed"] == [], yes
    agent |= {"state": "working", "tail": ["✻ Cooking… (12s · esc to interrupt)", "● Shall I merge PR #7?", "❯ "]}  # the last scan is behind: it has stopped
    assert say(None, text="yes")["did"] == "held" and agent["typed"] == []
    agent |= {"said": "", "tail": ["❯ "]}  # its state doesn't tell what it said, but its transcript does
    monkeypatch.setattr(phone_center, "last_said", lambda path: "Shall I merge PR #7?")
    assert say(None, text="yes")["did"] == "held" and agent["typed"] == []
    agent |= {"state": "done", "said": "Shall I merge PR #7?"}
    for no in ("not yet, rename the flag first", "do not merge it", "Please stop", "No, please don't", "no", "wait", "never mind", "don't do it yet", "do not go ahead", "for now don’t do it", "you should never do that", "this is not approved yet", "no, don’t go ahead", "go check why CI failed", "please rename the flag first"):
        assert say(None, text=no)["did"] == "sent", no
    for said in ("I can merge PR #7. Please confirm.", "Say the word and I'll merge PR #7.", "Type yes to merge PR #7.", "Reply with 'ok' and I merge PR #7.", "PR #7 can merge. Do you approve", "Merging PR #7 needs your approval.",
                 "I can merge PR #7 if you want me to.", "The merge is waiting for you.", "Merge PR #7: your call.", "Answer yes and I merge PR #7.",
                 "PR #7 is green. Let me know if you'd like me to merge it.", "PR #7 is ready to merge. Let me know.", "Let me know when to merge PR #7.", "Say go and I'll merge PR #7.",
                 "I'll merge PR #7. Just say so.", "Ready to merge PR #7. Waiting on you.", "Reply and I'll merge PR #7.", "I'll merge PR #7 when you give me the word.", "I can merge PR #7 if you'd like me to.", "I'll merge PR #7 next. Let me know if it looks good."):
        agent["said"] = said
        assert say(None, text="yes")["did"] == "held", said
    for said in ("I fixed the merge conflicts. The cache always expires.", "I fixed the merge conflicts. Let me know if anything breaks."):  # it offers nothing
        agent["said"] = said
        assert say(None, text="ok, now add a test")["did"] == say(None, text="thanks")["did"] == "sent", said
    agent["said"] = "Shall I rename the flag?"
    assert say(None, text="yes")["did"] == "sent"


@pytest.mark.parametrize(("text", "did"), [
    *((f"{x}, that is fine with me", "held") for x in ("y", "yes", "yep", "yeah", "yup", "ok", "okay", "sure", "definitely", "correct", "I agree", "I confirm")),
    *((f"to me {x} now", "held") for x in ("do it", "do so", "do that", "it sounds good", "it's lgtm", "it's sgtm", "ship it", "land it")),
    *((x, "sent") for x in ("nope", "not now", "do not", "hold on", "cancel that", "I don't approve", "don't approve"))])
def test_every_way_to_say_yes_or_no_to_a_merge(agent, text, did):
    agent |= {"state": "done", "tail": ["❯ "], "said": "Shall I merge PR #7?"}
    assert say(None, text=text)["did"] == did and bool(agent["typed"]) == (did == "sent")


@pytest.mark.parametrize("said", ["I fixed the merge conflicts. I ran the tests. They pass. Which name do you like?", "Changes:\n- fixed the merge conflicts\n- ran the tests\nWhich name do you like?",
                                  "Did you merge PR #6? I see. Red? Blue? Green?"])
def test_what_a_question_reports_doesnt_hold_it(agent, said):
    agent |= {"tail": ["❯ "], "said": said}
    ask = phone_center.workspace(WS)["ask"]
    assert not ask["typed_held"] and say(ask["seen"], text="the short one")["did"] == "sent"


def test_a_menu_whose_question_is_a_lasting_yes_takes_no_words(agent):
    ask = ask_of(agent, "Always allow edits here", "Yes", "No")
    assert ask["typed_held"] and say(ask["seen"], text="sure")["did"] == "held" and agent["typed"] == []


def test_a_choices_number_typed_as_words_is_that_choice(agent):
    ask = phone_center.workspace(WS)["ask"]
    assert say(ask["seen"], text="4")["did"] == "changed" and agent["typed"] == []  # "Chat about this", which the phone wasn't offered
    assert say(ask["seen"], text="2") == {"did": "sent"} and agent["typed"] == [("2", False)]
    agent |= {"state": "done", "tail": ["How many retries?", "❯ "]}
    assert say(None, text="3")["did"] == "sent" and agent["typed"][1:] == [("3", True)]  # no menu: it's a word


def test_one_question_with_several_picks_is_answered_in_words(agent, monkeypatch):
    qs = [{"question": "Where should the menu be kept?", "options": [{"label": "The database"}, {"label": "Memory"}], "multiSelect": True}]
    monkeypatch.setattr(pane_ask, "_workspace_questions", lambda *a, **k: qs)
    ask = phone_center.workspace(WS)["ask"]
    assert ask["options"] == [] and not ask["typed_held"] and say(ask["seen"], text="1")["did"] == "changed" and agent["typed"] == []
    qs[0]["options"].append({"label": "Merge PR #7"})
    ask = phone_center.workspace(WS)["ask"]
    assert ask["typed_held"] and say(ask["seen"], text="the last one")["did"] == "held"


@pytest.mark.parametrize("state", ["done", "working"])
@pytest.mark.parametrize("text", ["\x00/clear", "\x01!rm -rf build", "\x7f/clear", "mer\x00ge it", "\x00"])
def test_control_characters_hide_nothing(agent, state, text):
    agent |= {"state": state, "tail": ["❯ "]}
    assert say(None, text=text)["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("text", [
    "merge PR #7", "merge #7", "yes, merge", "go ahead and merge", "merge now", "merge this branch", "gh -R acme/shop pr merge 7", "signing off on this", "promote this workspace to full send",
    "buy extra usage credits", "upgrade my plan", "pay $50", "charge my card", "charge Alice $500", "pay Alice 100 USD", "pay 50.00 USD", "spend 10.50 USD", "pay 20 for extra usage", "subscribe me to the Team plan", "subscribe to the Pro plan", "merge feature into main", "merge this into master", "merge release/1.4 into main", "merge it all into trunk", "merge cache into develop", "run greenlight.py tree merge cache", "tree auto-merge cache", "tree signoff cache", "gh api -X PUT repos/acme/shop/pulls/7/merge"])
def test_an_order_to_merge_sign_off_or_pay_isnt_typed(agent, text):
    agent |= {"state": "done", "tail": ["❯ "]}
    assert say(None, text=text)["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("text", ["fix the merge conflicts in PR #7", "merge main in and rerun the tests", "merge the two helpers", "don't merge it", "the payment form is always wrong", "upgrade the deps",
                                  "spend less time on this", "spend 2 hours on it", "charge the battery icon twice", "merge main into this branch", "trust the cache"])
def test_ordinary_words_are_typed(agent, text):
    agent |= {"state": "done", "tail": ["❯ "]}
    assert say(None, text=text)["did"] == "sent" and agent["typed"] == [(text, True)]


def test_a_choice_is_only_for_the_command_that_was_on_screen(agent):
    """The question's words are the same; what it would run, or write, isn't."""
    agent["tail"] = command("deploy --target=")[:4] + ["   staging"] + command("x")[4:]
    agent["tail"] = ["✻ Waiting for 2 background agents… (3m 12s)", "  • Working (12s • esc to interrupt)", *agent["tail"][:-5], " Claude Code will automatically block this request in 1:09", *agent["tail"][-5:]]
    old = phone_center.workspace(WS)["ask"]
    agent["tail"] = [x.replace("3m 12s", "3m 45s").replace("1:09", "0:42").replace("✻", "✽").replace("(12s •", "(1m 02s •").replace("❯ 1", "  1").replace("  2.", "❯ 2.") for x in agent["tail"]] + ["", "Esc to cancel · 12s"]
    assert phone_center.workspace(WS)["ask"]["seen"] == old["seen"]  # the cursor moved, the footer changed: the same question
    for a, b in (("staging", "production"), ("production", ">> log"), (">> log", "> log"), ("> log", "| log"), ("| log", "'a  b'"), ("'a  b'", "'a b'"),
                 ("'a b'", "* Deploy staging (3s timeout)"), ("* Deploy staging", "* Deploy production"), ("production (3s", "production… (3s"), ("* Deploy production", "* Deploy staging")):
        agent["tail"] = [x.replace(a, b) for x in agent["tail"]]
        assert say(old["seen"], key="1")["did"] == "changed" and agent["typed"] == []
        old = phone_center.workspace(WS)["ask"]


LIMIT = ["What do you want to do?", "", "❯ 1. Stop and wait for limit to reset", "  2. Add funds to continue with extra usage", "  3. Upgrade your plan", "", "Enter to confirm · Esc to cancel"]


@pytest.mark.parametrize("tail", [command("gh pr merge 7"), LIMIT])
def test_a_menu_on_a_finished_agents_screen_is_still_a_question(agent, tail):
    """Claude's usage-limit menu counts as finished; a prompt can also be newer than the scan. Enter would take the choice under the cursor."""
    agent |= {"state": "done", "tail": tail}
    assert say(None, text="carry on")["did"] == "changed" and agent["typed"] == []
    ask = phone_center.workspace(WS)["ask"]
    assert ask["options"][1]["held"] and say(ask["seen"], text="2")["did"] == "held" and agent["typed"] == []


GEMINI = ["Two ways:", "1. Keep the cache", "2. Drop it", "", "│ > Type your message │"]


@pytest.mark.parametrize(("state", "tail"), [("done", GEMINI), ("done", ["❯ 1. Yes", "  2. No", "❯ next prompt", *GEMINI]), ("working", ["1. Read it", "2. Changed it", "✻ Working… (12s · esc to interrupt)"])])
def test_a_list_in_its_reply_is_no_question(agent, state, tail):
    agent |= {"state": state, "tail": tail}
    assert phone_center.workspace(WS)["ask"] is None
    assert say(None, text="drop it")["did"] == say(None, text="2")["did"] == "sent" and agent["typed"] == [("drop it", True), ("2", True)]


@pytest.mark.parametrize("width", [80, 40, 36, 30])
def test_codexs_own_footer_isnt_a_sign_of_work(agent, width):
    agent |= {"state": "working", "tail": [*CODEX_QUESTION[:-2], *textwrap.wrap(CODEX_QUESTION[-2], width, initial_indent="  ", subsequent_indent="  "), ""]}
    ask = phone_center.workspace(WS)["ask"]
    assert ask and say(None, text="carry on")["did"] == "changed" and agent["typed"] == []
    agent["tail"] = [x.replace("Green ", "Always allow it ") for x in agent["tail"][5:]]  # its heading has scrolled off
    assert say(None, text="2")["did"] == "changed" and say(phone_center.workspace(WS)["ask"]["seen"], text="2")["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("tail", [["│ Pay $50 │", "❯ 1. Yes", "  2. No"], ["╭──╮", "│ Pay $50   │", "│ ❯ 1. Yes  │", "│   2. No   │", "╰──╯"],
                                  ["╭──╮", "│ Pay $50   │", "│           │", "│ ❯ 1. Yes  │", "│   2. No   │", "╰──╯"]])
def test_what_stands_above_the_choices_counts_though_it_isnt_put_as_a_question(agent, tail):
    agent |= {"tail": tail, "said": "Earlier I ran the tests."}
    ask = phone_center.workspace(WS)["ask"]
    assert ask["question"].strip(" │") == "Pay $50"  # not what it said before
    assert [bool(o["held"]) for o in ask["options"]] == [True, True] and say(ask["seen"], key="1")["did"] == say(ask["seen"], text="fine by me")["did"] == "held" and agent["typed"] == []


def test_a_menu_whose_first_choice_has_scrolled_off_is_still_a_question(agent):
    agent |= {"state": "done", "tail": ["  2. Skip", "❯ 3. Always allow it", "  4. Cancel", "", "Enter to confirm · Esc to cancel"]}
    ask = phone_center.workspace(WS)["ask"]
    assert ask and say(None, text="3")["did"] == "changed" and say(ask["seen"], text="3")["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("state", ["done", "working"])
def test_a_sign_of_work_above_a_menu_doesnt_hide_it(agent, state):
    agent |= {"state": state, "tail": ["✻ Working… (12s · esc to interrupt)", *LIMIT]}
    assert phone_center.workspace(WS)["ask"] and say(None, text="carry on")["did"] == "changed" and agent["typed"] == []


def boxed(cmd):
    rows = ["Bash command", "", f"  {cmd}", "    --now", "", "Do you want to proceed?", "❯ 1. Yes", "  2. Yes, and don't ask again for this command", "  3. No, and tell Claude what to do differently (esc)"]
    return ["╭" + "─" * 60 + "╮", *(f"│ {x:<58} │" for x in rows), "╰" + "─" * 60 + "╯"]


def test_a_boxed_prompt_on_a_finished_agents_screen_is_a_question_about_that_command(agent):
    agent |= {"state": "done", "tail": boxed("make deploy")}
    ask = phone_center.workspace(WS)["ask"]
    assert say(None, text="carry on")["did"] == "changed"
    assert [bool(o["held"]) for o in ask["options"]] == [False, True, False] and say(ask["seen"], text="2")["did"] == "held"
    agent["tail"] = [x.replace("--now", "--all") for x in agent["tail"]]
    assert say(ask["seen"], text="use the other one")["did"] == "changed" and agent["typed"] == []
    assert say(phone_center.workspace(WS)["ask"]["seen"], text="use the other one")["did"] == "sent"
    assert agent["typed"] == [("\x1b", False), ("use the other one", True)]  # closed first: Enter would have said yes


def test_a_boxed_menu_that_stays_open_gets_no_words(agent, monkeypatch):
    agent["tail"] = boxed("make deploy")
    monkeypatch.setattr(pane_ask, "_picker_closed", CLOSED)
    monkeypatch.setattr(pane_ask.time, "sleep", lambda s: None)
    assert say(phone_center.workspace(WS)["ask"]["seen"], text="use the other one")["did"] == "busy" and agent["typed"] == [("\x1b", False)]


LIST = ["● Two ways to merge the helpers:", "  1. Keep the cache", "  2. Drop it", ""]


@pytest.mark.parametrize("prompt", [command("make deploy"), boxed("make deploy")])
def test_a_list_in_the_reply_above_a_prompt_is_none_of_its_choices(agent, prompt):
    agent["tail"] = LIST + prompt
    ask = phone_center.workspace(WS)["ask"]
    assert [(o["key"], o["label"].split(",")[0], bool(o["held"])) for o in ask["options"]] == [("1", "Yes", False), ("2", "Yes", True), ("3", "No", False)]
    assert say(ask["seen"], key="2")["did"] == say(ask["seen"], text="2")["did"] == "held" and agent["typed"] == []
    assert say(ask["seen"], key="1")["did"] == "sent" and agent["typed"] == [("1", False)]
    assert not ask["typed_held"]  # what stands above the list isn't what the prompt asks


@pytest.mark.parametrize("prompt", [["Pay $50", "", "❯ 1. Yes", "  2. No"], ["╭──╮", "│ Pay $50   │", "│ ❯ 1. Yes  │", "│   2. No   │", "╰──╯"]])
def test_what_stands_above_the_choices_counts_under_a_list_too(agent, prompt):
    agent |= {"tail": ["● Two ways:", *LIST[1:], *prompt], "said": "Earlier I ran the tests."}
    ask = phone_center.workspace(WS)["ask"]
    assert ask["question"] == "Pay $50" and [bool(o["held"]) for o in ask["options"]] == [True, True]
    assert say(ask["seen"], key="1")["did"] == say(ask["seen"], text="fine by me")["did"] == "held" and agent["typed"] == []


def test_a_menu_under_an_offer_to_merge_answers_the_offer(agent):
    agent |= {"tail": ["Choose one:", "❯ 1. Yes", "  2. No"], "said": "Tests pass. Shall I merge PR #7?"}
    ask = phone_center.workspace(WS)["ask"]
    assert ask["question"] == "Choose one:" and [bool(o["held"]) for o in ask["options"]] == [True, True]
    assert say(ask["seen"], key="1")["did"] == say(ask["seen"], text="fine by me")["did"] == "held" and agent["typed"] == []


def test_a_wrapped_question_the_agent_also_said_is_shown_whole(agent):
    agent |= {"said": "Should I merge PR #7 into main now, and after that also deploy the service to staging?",
              "tail": [RULE, " ☐ Next", "", "Should I merge PR #7 into main now, and after that", "also deploy the service to staging?", "", "❯ 1. Yes", "  2. No", "", PICK[-1]]}
    ask = phone_center.workspace(WS)["ask"]
    assert ask["question"] == agent["said"] and [bool(o["held"]) for o in ask["options"]] == [True, True]
    assert say(ask["seen"], key="1")["did"] == say(ask["seen"], text="yes")["did"] == "held" and agent["typed"] == []


@pytest.mark.parametrize("tail", [boxed("gh api graphql -f query=mergePullRequest"), ["╭──╮", *(f"│ {x:<60} │" for x in LIMIT), "╰──╯"]])
def test_what_a_boxed_menu_does_is_held_too(agent, tail):
    agent |= {"state": "done", "tail": tail}
    ask = phone_center.workspace(WS)["ask"]
    assert ask["options"][1]["held"] and ask["typed_held"] and say(None, text="carry on")["did"] == "changed" and say(ask["seen"], text="2")["did"] == "held" and agent["typed"] == []


def test_a_number_on_a_narrow_antigravity_pane_is_its_choice(agent):
    agent["tail"] = ["Question 1/1: Run it?", "> 1.", "Always allow it", "  2. Skip", "  3. Write-in...", "  ↑/↓ Navigate · sp"]
    ask = phone_center.workspace(WS)["ask"]
    assert ask["options"][0]["held"] and say(ask["seen"], text="1")["did"] == "held" and agent["typed"] == []
    agent["tail"] = [x.replace("> 1.", "  1.").replace("  2.", "> 2.") for x in agent["tail"]]
    assert phone_center.workspace(WS)["ask"]["seen"] == ask["seen"]  # only the cursor moved


def test_a_pending_question_with_no_menu_on_screen_is_held_for_what_it_offers(agent, monkeypatch):
    monkeypatch.setattr(pane_ask, "_workspace_questions", lambda *a, **k: [{"question": "What next?", "options": [{"label": "Wait"}, {"label": "Merge PR #7"}]}])
    agent["tail"] = ["❯ "]
    ask = phone_center.workspace(WS)["ask"]
    assert ask["options"] == [] and ask["typed_held"] and say(ask["seen"], text="the last one")["did"] == "held"


def test_more_output_above_a_question_in_prose_doesnt_change_it(agent):
    agent |= {"said": "Which name do you like?", "tail": ["1. One", "2. Two", "", "❯ "]}
    seen = phone_center.workspace(WS)["ask"]["seen"]
    agent["tail"] = ["a line more", *agent["tail"]]
    assert phone_center.workspace(WS)["ask"]["seen"] == seen


def test_a_draft_under_the_menu_is_never_sent(agent, monkeypatch):
    ask = phone_center.workspace(WS)["ask"]
    monkeypatch.setattr(pane_ask, "_picker_closed", lambda *a, **k: agent.update(tail=["❯ half a tho"], draft="half a tho") or True)
    assert say(ask["seen"], text="use memory")["did"] == "busy" and agent["typed"] == [("\x1b", False)]


def test_a_menu_that_stays_open_isnt_called_sent(agent, monkeypatch):
    ask = phone_center.workspace(WS)["ask"]
    monkeypatch.setattr(pane_ask, "_picker_closed", lambda *a, **k: False)
    res = say(ask["seen"], text="use memory")
    assert res["did"] == "busy" and "didn't close" in res["why"]


def test_a_note_that_cant_be_kept_doesnt_type_a_message_twice(agent, monkeypatch, tmp_path):
    agent |= {"state": "working", "tail": ["✻ Working… (12s · esc to interrupt)"]}
    (tmp_path / "file").write_text("")
    monkeypatch.setattr(pane_ask, "_note_answer", NOTE)
    monkeypatch.setattr(greenlight, "history_file", lambda name: tmp_path / "file" / "history.md")  # its folder can't be made
    doc = {"id": "message-note", "seen": None, "text": "hello"}
    assert phone_center.tell(WS, doc) == phone_center.tell(WS, doc) == {"did": "sent"} and agent["typed"] == [("hello", True)]


def test_a_workspace_without_a_path_still_has_a_page(agent, monkeypatch):
    bare = {k: v for k, v in SHOP.items() if k != "path"}
    monkeypatch.setattr(phone_loft, "board", lambda: {"pucks": [bare], "scanned": 5})
    monkeypatch.setattr(phone_center, "last_said", lambda path: pytest.fail("no path, so no transcript is its own"))
    ws = phone_loft.ws_id(bare)
    page = phone_center.workspace(ws)
    assert (page["name"], page["said"], page["ask"], page["terminal"]) == ("cache", "", None, False)
    assert phone_center.terminal(ws) is None
    assert phone_center.tell(ws, {"id": "no-path", "seen": None, "text": "hello"})["did"] == "gone"


def test_no_agent_and_no_workspace_say_so(agent, monkeypatch):
    monkeypatch.setattr(pane_ask, "waiting_term", lambda *a, **k: "no terminal found")
    assert say(None, text="hi") == {"did": "gone", "why": "No agent is open in this workspace."}
    assert phone_center.tell("0" * 16, {"id": "message-gone", "seen": None, "text": "hi"})["why"] == "That workspace is no longer on the board."


def test_the_real_lookup_finds_a_working_agent_by_its_scan_id_and_never_another_programs(home, monkeypatch):  # noqa: F811
    mine = {"state": "done", "agentType": "claude", "paneKey": "tab:leaf"}
    row = {"displayName": "cache", "worktreeId": "w1", "agents": [mine | {"state": "working"}]}
    monkeypatch.setattr(pane_ask, "_load_last_json", lambda **k: {"rows": [{"id": "other", "path": "/w/else"}, {"id": "w1", "path": "/w/cache"}]})
    monkeypatch.setattr(pane_ask, "_waiting_term_fast_native", lambda *a, **k: None)
    live = {"w1": (row, row["agents"][0])}
    monkeypatch.setattr(pane_ask, "_default_live_agents", lambda *a, **k: live)
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"terminals": [{"worktreeId": "w1", "tabId": "tab", "leafId": "leaf", "agentIdentity": "claude", "handle": "%9"}]} if a[1] == "list" else {"terminal": {"tail": ["✻ Working…"]}})
    t = phone_center._term(SHOP)
    assert t and (t[1]["state"], t[2]) == ("working", "%9")
    codex = {"state": "working", "agentType": "codex", "external": True}
    row["agents"] = [mine, codex]
    live["w1"] = (row, codex)
    t = phone_center._term(SHOP)
    assert t and (t[1]["agentType"], t[1]["state"], t[2]) == ("claude", "done", "%9")
    row["agents"] = [codex]  # none of its own is left: what's in that terminal may be a shell
    assert phone_center._term(SHOP) is None


@pytest.mark.parametrize("target_len", [4000, 4001, 22_000])
def test_menu_over_long_last_message_shows_menu_lead_and_holds_only_real_merge_offers(agent, target_len):
    """When pane_ask falls back to lastAssistantMessage over an on-screen menu at 4000, 4001, or >20000 chars,
    phone_center._ask still shows the menu lead, lets harmless choices send even if the report mentions someone merging a PR,
    and still holds when the report offers to merge."""
    menu_tail = ["Pick the storage for the menu", "❯ 1. SQLite", "  2. JSON file", "  Enter to select"]
    note = "Alice merged PR #99 yesterday after CI passed. "
    pad = "Checked every cache key across hosts. "
    report = (note + pad * ((target_len // len(pad)) + 2))[:target_len]
    assert len(report) == target_len
    agent |= {"state": "waiting", "said": report, "tail": menu_tail, "typed": []}
    ask = phone_center.workspace(WS)["ask"]
    assert ask["question"] == "Pick the storage for the menu"
    assert not ask["typed_held"] and not any(o["held"] for o in ask["options"])
    assert say(ask["seen"], key="1") == {"did": "sent"} and agent["typed"] == [("1", False)]

    # When the long report actually offers to merge, the menu stays held on the Mac
    offer_tail = " Everything is green. Shall I merge PR #7?"
    merge_report = report[:target_len - len(offer_tail)] + offer_tail
    assert len(merge_report) == target_len
    agent |= {"state": "waiting", "said": merge_report, "tail": menu_tail, "typed": []}
    held_ask = phone_center.workspace(WS)["ask"]
    assert held_ask["question"] == "Pick the storage for the menu"
    assert held_ask["typed_held"] and all(o["held"] for o in held_ask["options"])
    assert say(held_ask["seen"], key="1")["did"] == "held" and agent["typed"] == []
