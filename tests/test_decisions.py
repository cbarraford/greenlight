"""Tests for scripts/decisions.py: decision records (decisions.jsonl), chat/ping settlement, hooks, and chat.turn integration."""
import io
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from unittest import mock

import pytest

import chat
import dash
import decisions
import greenlight

OPTS = "\nOptions: merge | hold"


def _row(name, step, owner, ref, role="author"):
    return {
        "id": name + "-id",
        "name": name,
        "project": "acme/widgets",
        "mr": ref and {"ref": ref, "role": role},
        "next": {"step": step, "owner": owner, "action": "x"},
    }


@pytest.fixture()
def decisions_env(gl_home):
    (greenlight.STATE / "last.json").write_text(
        json.dumps(
            {
                "rows": [
                    _row("fix-001", "merge", "me", "!101"),
                    _row("fix-002", "merge", "me", "!102"),
                    _row("mr-7", "review", "me", "!7", "review"),
                    _row("auto-run-1", "automation", "me", None),
                    _row("feat-9", "ready", "me", "!9"),
                ]
            }
        )
    )
    return gl_home


def test_split_options():
    assert decisions.split_options("a?\n`Options: x | y |`") == ("a?", ["x", "y"])
    assert decisions.split_options("no options here") == ("no options here", [])
    assert decisions.split_options("Deploy?\nOptions: Yes | No\n") == ("Deploy?", ["Yes", "No"])
    assert decisions.split_options("Deploy?\n   \nOptions: Yes | No\n   \n\t\n") == ("Deploy?", ["Yes", "No"])
    assert decisions.split_options("Deploy?\r\nOptions: Yes | No\r\n") == ("Deploy?", ["Yes", "No"])
    assert decisions.split_options("Deploy?\n`Options: Yes | No | `\n") == ("Deploy?", ["Yes", "No"])
    assert decisions.split_options("Deploy?\n  \n") == ("Deploy?", [])
    assert decisions.split_options("  \n\t\n ") == ("", [])


def test_ping_trailing_newline_tagged_answer_roundtrip(decisions_env):
    """A ping ending in a trailing newline or whitespace-only lines settles under strict @record matching."""
    greenlight.ping("Deploy?\nOptions: Yes | No\n", key="@test", kind="goal")
    greenlight.ping("Deploy?\nOptions: Yes | No\n   \n\t\n", key="@test-ws", kind="goal")
    recs = {r["key"]: r for r in decisions.load()}
    r1, r2 = recs["@test"], recs["@test-ws"]
    assert r1["question"] == "Deploy?" and r1["options"] == ["Yes", "No"]
    assert r2["question"] == "Deploy?" and r2["options"] == ["Yes", "No"]

    # Strict @record quote check still rejects unstripped raw outbox text or wrong ID
    assert decisions.deliver(f'(Replying to your question@{r1["id"]}: "Deploy?\nOptions: Yes | No\n")\nYes') == {
        "did": "stale",
        "why": "the question changed",
    }
    assert decisions.deliver('(Replying to your question@unknown-id: "Deploy?")\nYes') == {
        "did": "stale",
        "why": "that question is no longer open",
    }

    # Normalized quote with exact @record settles each record cleanly
    assert decisions.deliver(f'(Replying to your question@{r1["id"]}: "Deploy?")\nYes') == {"did": "chief", "id": r1["id"]}
    assert decisions.deliver(f'(Replying to your question@{r2["id"]}: "Deploy?")\nNo') == {"did": "chief", "id": r2["id"]}
    by_key = {r["key"]: r for r in decisions.load()}
    assert by_key["@test"]["answer"] == "Yes" and by_key["@test-ws"]["answer"] == "No"


def test_ping_inbox_answer_and_inferred_kinds(decisions_env):
    # a ping about one workspace: the question, the options, and that workspace's situation as of the last scan
    greenlight.ping("fix-001: mergeable, but the goal says hold. Merge !101?" + OPTS, "fix-001", kind="Merge held")
    [r] = decisions.load()
    assert (r["via"], r["key"], r["kind"], r["options"]) == ("ping", "fix-001", "merge-held", ["merge", "hold"]), r
    assert r["question"] == "fix-001: mergeable, but the goal says hold. Merge !101?"
    assert {f: r[f] for f in decisions.FIELDS} == {
        "workspace": "fix-001",
        "worktree_id": "fix-001-id",
        "repo": "acme/widgets",
        "forge": None,
        "branch": None,
        "role": "author",
        "step": "merge",
        "owner": "me",
        "mr": "!101",
        "mr_host": "",
        "_stale_forge": False,
        "goal": None,
        "sha": None,
        "target_branch": None,
    }, r
    assert r["answer"] is None and r["closed"] is None and "workspaces" not in r

    # the answer the app sends back (an inbox chip, the reply field, a banner reply) lands in that same record
    assert decisions.heard('(Replying to your question: "fix-001: mergeable, but the goal says hold. Merge !101?")\nHold') == decisions.load()[0]
    [r] = decisions.load()
    assert (r["answer"], r["choice"], r["answer_via"]) == ("Hold", 1, "inbox") and r["answered"] >= r["ts"], r

    # the kind, when it isn't given: the lifecycle step the workspace is on, else an @key's name
    greenlight.ping("mr-7: new review request\nOptions: agent review | I'll review | skip", "mr-7")
    greenlight.ping("3 runs finished. Delete them?\nOptions: delete | keep", "@ci-health-runs-20261025")
    greenlight.ping("acme/gadgets has no repo\nOptions: add the repo | ignore its MRs", "@no-repo:acme/gadgets")
    recs = decisions.load()
    assert [r["kind"] for r in recs[1:]] == ["review", "ci-health-runs", "no-repo"], recs
    assert recs[1]["role"] == "review" and recs[2]["workspace"] is None

    # typed, not picked: no choice. The question is quoted whole, so one holding quotes and newlines still matches
    q = 'feat-9: the agent asks "squash or keep the 3 commits?"\nIt is green otherwise.'
    greenlight.ping(q + "\nOptions: squash | keep", "feat-9", kind="agent-stuck")
    decisions.heard(f'(Replying to your question: "{q}")\n  keep them, but\nreword the first  ')
    [r] = [rec for rec in decisions.load() if rec["question"] == q]
    assert (r["answer"], r["choice"], r["step"]) == ("keep them, but\nreword the first", None, "ready"), r

    # a newer ping on the same key replaces the open one (as in the inbox); the answer goes to the newer
    greenlight.ping("mr-7: author replied on your threads\nOptions: agent review | I'll review", "mr-7", kind="review-request")
    old, new = [r for r in decisions.load() if r["key"] == "mr-7"]
    assert old["closed"] == "superseded" and old["answer"] is None and new["closed"] is None
    decisions.heard('(Replying to your question: "mr-7: author replied on your threads")\nagent review')
    old, new = [r for r in decisions.load() if r["key"] == "mr-7"]
    assert old["answer"] is None and (new["answer"], new["choice"]) == ("agent review", 0)

    # resolved (the question no longer applies): closed with no answer. Answered late anyway: the answer is kept
    greenlight.resolve("@ci-health-runs-20261025", "runs deleted by hand")
    [r] = [r for r in decisions.load() if r["key"] == "@ci-health-runs-20261025"]
    assert r["closed"] == "resolved: runs deleted by hand" and r["answer"] is None
    decisions.heard('(Replying to your question: "3 runs finished. Delete them?")\ndelete')
    [r] = [r for r in decisions.load() if r["key"] == "@ci-health-runs-20261025"]
    assert (r["answer"], r["choice"], r["closed"]) == ("delete", 0, None), r


def test_multi_workspace_ping_notification_flap_and_backfill(decisions_env):
    # one ping about several workspaces: each one's situation, and what they share
    greenlight.ping("2 held merges are mergeable. Merge them?" + OPTS, "@held-merges", ["fix-001", "fix-002"], kind="merge-held")
    r = decisions.load()[-1]
    assert [w["workspace"] for w in r["workspaces"]] == ["fix-001", "fix-002"]
    assert [w["mr"] for w in r["workspaces"]] == ["!101", "!102"]
    assert (r["workspace"], r["mr"], r["repo"], r["step"], r["owner"]) == (None, None, "acme/widgets", "merge", "me"), r

    # a banner reply to a notification that isn't in the inbox
    n = len(decisions.load())
    decisions.heard('(Replying to your notification: "auto-run-1: finished, nothing new. Delete it?")\ndelete')
    r = decisions.load()[-1]
    assert len(decisions.load()) == n + 1
    assert (r["answer"], r["answer_via"], r["workspace"], r["step"]) == ("delete", "notification", "auto-run-1", "automation"), r

    # asked again while still open: not recorded twice. A flapping @key (pinged within a day): not sent, not recorded
    n = len(decisions.load())
    greenlight.ping("fyi: nothing to do")
    greenlight.ping("fyi: nothing to do")
    greenlight.ping("2 held merges are mergeable. Merge them?" + OPTS, "@held-merges", ["fix-001", "fix-002"])
    assert len(decisions.load()) == n + 1 and decisions.load()[-1]["options"] == []

    # A failed record write must not expose a question with no durable decision.
    with (
        mock.patch.object(decisions, "book", side_effect=OSError("disk full")),
        mock.patch.object(sys, "stderr"),
        pytest.raises(OSError, match="disk full"),
    ):
        greenlight.ping("fix-002: still sent" + OPTS, "fix-002")
    assert not json.loads((greenlight.STATE / "outbox.jsonl").read_text().splitlines()[-1])["text"].startswith("fix-002: still sent")
    assert len(decisions.load()) == n + 1

    # A question asked before Greenlight generates an MR goal keeps its later answer in the handoff.
    rid = decisions.asked("Review this?\nOptions: yes | no", key="fix-002", ws=["fix-002"])
    with decisions.book() as records:
        next(r for r in records if r["id"] == rid)["goal"] = ""
    decisions.backfilled_goal("fix-002-id", "!102", "Review #102: generated")
    assert next(r for r in decisions.load() if r["id"] == rid)["goal"] == "Review #102: generated"

    other_rid = decisions.asked("Deploy this?\nOptions: yes | no", key="other-repo", ws=["fix-002"])
    with decisions.book() as records:
        target = next(r for r in records if r["id"] == other_rid)
        target.update(goal="", repo="org/a", forge="github")
    decisions.backfilled_goal("fix-002-id", "!102", "Review !102: B", "org/b", "github")
    assert next(r for r in decisions.load() if r["id"] == other_rid)["goal"] == ""
    decisions.backfilled_goal("fix-002-id", "!102", "Review !102: A", "org/a", "github")
    assert next(r for r in decisions.load() if r["id"] == other_rid)["goal"] == "Review !102: A"


def test_menubar_chat_questions_and_multi_window_isolation(decisions_env):
    # the menubar chat: a reply ending in an Options line is a question; the next message answers it
    assert decisions.heard("what's the status of fix-001?") is None  # plain chat with nothing open: not an answer
    decisions.said("fix-002 is green and approved. Merge it?" + OPTS)
    assert decisions.said("All 3 dispatched.") is None
    r = decisions.load()[-1]
    assert (r["via"], r["kind"], r["workspace"], r["options"]) == ("chat", "merge", "fix-002", ["merge", "hold"]), r

    decisions.said("Sorry, I meant fix-001. Merge it?" + OPTS)
    decisions.heard("merge")  # an unqualified answer goes to the latest question
    a, b = decisions.load()[-2:]
    assert a["closed"] is None and a["answer"] is None
    assert (b["answer"], b["choice"], b["answer_via"], b["workspace"]) == ("merge", 0, "chat", "fix-001")
    assert decisions.heard(f'(Replying to your chat question #1: "{a["question"]}")\nhold')["id"] == a["id"]
    assert decisions.heard("thanks") is None

    first = decisions.said("Ship fix-001?" + OPTS)
    second = decisions.said("Ship fix-002?" + OPTS)
    first_text = next(r["question"] for r in decisions.load() if r["id"] == first)
    assert decisions.heard(f'(Replying to your chat question #1: "{first_text}")\nhold')["id"] == first
    assert next(r for r in decisions.load() if r["id"] == second)["answer"] is None
    assert decisions.heard("merge")["id"] == second

    # Repeating the same chat question supersedes the earlier open copy so only one stays open.
    dup_old = decisions.said("Which run?\nOptions: first | second")
    dup_new = decisions.said("Which run?\nOptions: first | second")
    by_id = {r["id"]: r for r in decisions.load()}
    assert by_id[dup_old]["closed"] == "superseded" and by_id[dup_old]["superseded_by"] == dup_new
    assert decisions.is_open(by_id[dup_new])
    assert decisions.heard(f'(Replying to your chat question #1@{dup_new}: "Which run?")\nsecond')["id"] == dup_new

    # Legacy pre-existing duplicate records on disk still route by explicit id/ordinal and answering one retires the duplicate.
    def _seed_dup(text, id_a, id_b):
        ra, rb = decisions.record(text, "chat") | {"id": id_a}, decisions.record(text, "chat") | {"id": id_b}
        decisions._append_records([ra, rb])
        return id_a, id_b

    same_old, same_new = _seed_dup("Which run?\nOptions: first | second", "1111-1", "2222-1")
    assert decisions.chat_reply_target(f'(Replying to your chat question #2@{same_new}: "Which run?")\nsecond', decisions.load())[0]["id"] == same_new
    assert decisions.dismiss("Which run?", ping=False, decision_id=same_old)["id"] == same_old
    assert decisions.heard(f'(Replying to your chat question #2@{same_new}: "Which run?")\nsecond')["id"] == same_new
    assert next(r for r in decisions.load() if r["id"] == same_old)["closed"] == "dismissed"
    same_old, same_new = _seed_dup("Which run?\nOptions: first | second", "3333-1", "4444-1")
    assert decisions.heard('(Replying to your chat question #1@dead-beef: "Which run?")\nwrong') is None
    assert all(r["answer"] is None for r in decisions.load() if r["id"] in (same_old, same_new))
    assert decisions.heard('(Replying to your chat question #2: "Which run?")\nsecond')["id"] == same_new
    assert next(r for r in decisions.load() if r["id"] == same_old)["answer"] is None
    by_id = {r["id"]: r for r in decisions.load()}
    assert by_id[same_new]["answer"] == "second" and by_id[same_old]["closed"] == "superseded"
    # Answering same_new supersedes same_old; still verify leading focus-changed note stripping on an open chat question.
    same_old = decisions.said("Which run?\nOptions: first | second")
    assert decisions.heard('(Greenlight, not typed by the user: focus changed)\n(Replying to your chat question #1: "Which run?")\nfirst')["id"] == same_old

    spoken = decisions.said("Speak or type?\nOptions: speak | type")
    assert decisions.heard('(Voice mode: answer aloud.)\n(Replying to your chat question #1: "Speak or type?")\nspeak')["id"] == spoken

    decisions.said("Park it?\nOptions: park | keep")
    decisions.forget_chat()  # Clear in the app
    assert decisions.load()[-1]["closed"] == "resolved: chat cleared" and decisions.heard("park") is None

    # a second L1 window's Chief (chat="chat-1"): its question and the main chat's never settle, supersede or clear each other
    main, other = decisions.said("Merge fix-001?" + OPTS), decisions.said("Merge fix-002?" + OPTS, chat="chat-1")
    assert decisions.heard("hold", chat="chat-1")["id"] == other and decisions.said("Merge fix-001 now?" + OPTS, chat="chat-1")
    decisions.forget_chat(chat="chat-1")
    assert [r for r in decisions.load() if r["id"] == main][0]["closed"] is None and decisions.heard("merge")["id"] == main

    # Identical wording in two chats: the inbox's dismiss closes only the question from that window.
    same = "Which workspace next?\nOptions: first | second"
    main, other = decisions.said(same), decisions.said(same, chat="chat-1")
    assert decisions.dismiss(same, ping=False, chat=None)["id"] == main
    assert next(r for r in decisions.load() if r["id"] == other)["closed"] is None
    assert decisions.dismiss(same, ping=False, chat="chat-1")["id"] == other

    # Chief's trailing dashboard highlight tag is hidden in the app and cannot hide the Options line from the record.
    tagged = decisions.said("Work on fix-002 next?\nOptions: fix-002 | later\n[hexes: fix-002]", kind="check-in")
    assert tagged and decisions.load()[-1]["kind"] == "check-in" and decisions.load()[-1]["options"] == ["fix-002", "later"]

    # Reusing an open ping updates the proposal to the one actually acted on.
    old = {"choice": "later", "index": 1, "prob": 0.7, "tier": 2}
    new = {"choice": "fix-002", "index": 0, "prob": 0.96, "tier": 1}
    rid = decisions.asked("Work next?\nOptions: fix-002 | later", key="fix-002", kind="agent-stuck", proposal=old)
    assert decisions.asked("Work next?\nOptions: fix-002 | later", key="fix-002", kind="agent-stuck", proposal=new) == rid
    assert next(r for r in decisions.load() if r["id"] == rid)["proposal"] == new
    changed = decisions.asked("Work next?\nOptions: later | fix-002", key="fix-002", kind="agent-stuck", proposal=new | {"index": 1})
    assert changed != rid and next(r for r in decisions.load() if r["id"] == rid)["closed"] == "superseded"
    assert next(r for r in decisions.load() if r["id"] == changed)["options"] == ["later", "fix-002"]

    plain = decisions.asked("Unkeyed choice?\nOptions: old | later")
    plain_changed = decisions.asked("Unkeyed choice?\nOptions: new | later")
    assert plain_changed != plain and next(r for r in decisions.load() if r["id"] == plain)["closed"] == "superseded"


def test_dismiss_cli_targets_selected_identical_chat_card(decisions_env, monkeypatch):
    # Pre-existing legacy duplicates on disk can still be targeted individually via explicit decision_id or ordinal.
    older, newer = "a1-1", "a2-1"
    decisions._append_records([decisions.record("Which run?\nOptions: first | second", "chat") | {"id": i} for i in (older, newer)])
    payload = [{"text": "Which run?", "ping": False, "decision_id": older, "chat": ""}]
    monkeypatch.setattr(sys, "argv", ["decisions.py", "dismiss"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    decisions.main()
    by_id = {r["id"]: r for r in decisions.load()}
    assert by_id[older]["closed"] == "dismissed" and decisions.is_open(by_id[newer])
    legacy_old, legacy_new = "b1-1", "b2-1"
    decisions._append_records([decisions.record("Legacy run?\nOptions: first | second", "chat") | {"id": i} for i in (legacy_old, legacy_new)])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([{"text": "Legacy run?", "ping": False, "ordinal": 1}])))
    decisions.main()
    by_id = {r["id"]: r for r in decisions.load()}
    assert by_id[legacy_old]["closed"] == "dismissed" and decisions.is_open(by_id[legacy_new])


def test_ask_user_question_hook_and_cli(decisions_env):
    # Seed a superseded record and an open record so CLI `list` and `list --open --json` verify both states
    decisions.asked("Initial?\nOptions: a | b", key="seed-k")
    decisions.asked("Replacement?\nOptions: a | b", key="seed-k")

    # AskUserQuestion (an on-demand run): the PostToolUse hook gets the questions and the answers at once
    ask = {
        "questions": [
            {
                "question": "feat-9 is green but its goal says stay draft. Take it out of draft?",
                "header": "Keep draft",
                "multiSelect": False,
                "options": [
                    {"label": "Keep draft", "description": "leave it"},
                    {"label": "Mark ready", "description": "greenlight marks it ready"},
                ],
            },
            {
                "question": "Which of these finished runs can I delete?",
                "header": "Delete runs",
                "multiSelect": True,
                "options": [
                    {"label": "auto-run-1", "description": "nothing new"},
                    {"label": "fix-002", "description": "merged"},
                    {"label": "mr-7", "description": "approved"},
                ],
            },
        ]
    }
    n = len(decisions.load())
    out = decisions.hook(
        {
            "hook_event_name": "PostToolUse",
            "tool_name": "AskUserQuestion",
            "tool_input": ask,
            "tool_response": ask
            | {
                "answers": {
                    ask["questions"][0]["question"]: "Mark ready",
                    ask["questions"][1]["question"]: "auto-run-1, mr-7",
                },
                "annotations": {},
            },
        }
    )
    a, b = decisions.load()[n:]
    assert len(out) == 2 and a["id"] != b["id"]
    assert (a["via"], a["kind"], a["workspace"], a["step"], a["options"], a["answer"], a["choice"], a["answer_via"]) == (
        "ask",
        "keep-draft",
        "feat-9",
        "ready",
        ["Keep draft", "Mark ready"],
        "Mark ready",
        1,
        "ask",
    ), a
    assert (b["kind"], b["answer"], b["choice"]) == ("delete-runs", "auto-run-1, mr-7", [0, 2])
    assert len(b["workspaces"]) == 3 and b["workspace"] is None, b

    # the answers as the tool's plain text, and a typed ("Other") answer
    text = 'Your questions have been answered: "Goal for fix-002?"="Merge !102, then delete". You can now continue with these answers in mind.'
    [c] = decisions.hook(
        {
            "tool_name": "AskUserQuestion",
            "tool_response": text,
            "tool_input": {
                "questions": [{"question": "Goal for fix-002?", "header": "Goal", "options": [{"label": "Merge !102"}, {"label": "Park it"}]}]
            },
        }
    )
    assert (c["answer"], c["choice"], c["workspace"], c["kind"]) == ("Merge !102, then delete", None, "fix-002", "goal"), c
    assert decisions.hook({"tool_name": "Bash", "tool_input": {"command": "ls"}}) == []

    # the hook command itself: silent and exit 0 whatever arrives, so it can never get in a session's way
    env = os.environ | {"GREENLIGHT_HOME": str(greenlight.STATE)}
    script = str(Path(decisions.__file__))
    n = len(decisions.load())
    for stdin in ("not json", "{}", json.dumps({"tool_name": "AskUserQuestion", "tool_input": {"questions": [{"nope": 1}]}})):
        p = subprocess.run([sys.executable, script, "hook"], input=stdin, capture_output=True, text=True, env=env)
        assert (p.returncode, p.stdout, p.stderr) == (0, "", ""), p

    p = subprocess.run(
        [sys.executable, script, "hook"],
        capture_output=True,
        text=True,
        env=env,
        input=json.dumps(
            {
                "tool_name": "AskUserQuestion",
                "tool_input": {
                    "questions": [{"question": "Delete auto-run-1?", "header": "Delete", "options": [{"label": "yes"}, {"label": "no"}]}]
                },
                "tool_response": {"answers": {"Delete auto-run-1?": "yes"}},
            }
        ),
    )
    assert p.returncode == 0 and len(decisions.load()) == n + 1 and decisions.load()[-1]["answer"] == "yes"

    listing = subprocess.run([sys.executable, script, "list"], capture_output=True, text=True, env=env).stdout
    assert "Delete auto-run-1? → yes" in listing and "(superseded)" in listing, listing
    opened = json.loads(subprocess.run([sys.executable, script, "list", "--open", "--json"], capture_output=True, text=True, env=env).stdout)
    assert opened and all(r["answer"] is None and not r["closed"] for r in opened)


def test_end_to_end_chat_turn_partial_line_and_head_change(decisions_env, tmp_path, monkeypatch):
    # end to end through chat.py: a ping, then the app's reply message through a real turn (a fake `claude -p`)
    fake_script = (
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "msg = sys.stdin.read()\n"
        'reply = "fix-002 is next. Merge it too?\\nOptions: merge | hold" if "ASK" in msg else "Done."\n'
        'print(json.dumps({"type": "result", "result": reply, "is_error": False, "duration_ms": 1, "session_id": "s1"}))\n'
    )
    chat_dir = tmp_path / "chat-run"
    chat_dir.mkdir()
    fake = chat_dir / "claude"
    fake.write_text(fake_script)
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)

    monkeypatch.setattr(chat.harness, "binary", lambda n: str(fake))
    monkeypatch.setattr(chat, "DIR", str(chat_dir))
    monkeypatch.setattr(chat, "PIDFILE", str(chat_dir / "pid"))
    monkeypatch.setattr(chat, "emit", lambda **e: None)

    allowed = dash.BoardAllow(
        {name: ("gitlab", "acme/widgets", ref, "", "", "", name + "-id", "") for name, ref in (("fix-001", "!101"), ("fix-002", "!102"))}
    )
    monkeypatch.setattr(dash, "board", lambda *a, **kw: ("- fix-001\n- fix-002", allowed))

    greenlight.ping("fix-001: approved and green, held by its goal. Merge !101?" + OPTS, "fix-001", kind="merge-held")
    chat.turn(
        '(Replying to your question: "fix-001: approved and green, held by its goal. Merge !101?")\nmerge ASK',
        "claude-haiku-5-5",
        None,
    )
    one, two = decisions.load()
    assert (one["via"], one["kind"], one["workspace"], one["repo"], one["role"], one["step"], one["owner"], one["options"], one["answer"], one["choice"]) == (
        "ping",
        "merge-held",
        "fix-001",
        "acme/widgets",
        "author",
        "merge",
        "me",
        ["merge", "hold"],
        "merge ASK",
        None,
    ), one
    assert (two["via"], two["workspace"], two["options"], two["answer"]) == ("chat", "fix-002", ["merge", "hold"], None), two

    chat.turn("hold", "claude-haiku-5-5", None)
    one, two = decisions.load()
    assert (two["answer"], two["choice"], two["answer_via"]) == ("hold", 1, "chat") and one["answer"] == "merge ASK"

    with mock.patch.object(sys, "argv", ["chat.py", "new"]):  # Clear: nothing open, nothing lost
        chat.main()
    assert [r["closed"] for r in decisions.load()] == [None, None]

    with (greenlight.STATE / "decisions.jsonl").open("a") as f:
        f.write("{partial record\n")
    assert len(decisions.load()) == 2
    decisions.asked("Can continue?" + OPTS, key="after-partial")
    assert len(decisions.load()) == 3  # an interrupted final line does not block a new answer

    head_row = _row("head-bound", "merge", "me", "!42")
    head_row["mr"]["sha"] = "head-a"
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [head_row]}))
    old_id = decisions.asked("Merge this?" + OPTS, key="head-bound", ws=["head-bound"])
    head_row["mr"]["sha"] = "head-b"
    (greenlight.STATE / "last.json").write_text(json.dumps({"rows": [head_row]}))
    new_id = decisions.asked("Merge this?" + OPTS, key="head-bound", ws=["head-bound"])
    assert old_id != new_id and next(r for r in decisions.load() if r["id"] == old_id)["closed"] == "superseded"


def test_decisions_book_enforces_private_permissions(gl_home, monkeypatch):
    import stat

    priv_state = gl_home / "priv-dec"
    monkeypatch.setattr(decisions, "STATE", priv_state)
    decisions.asked("Keep draft?\nOptions: keep | ready", key="ws-1")
    assert stat.S_IMODE(priv_state.stat().st_mode) == 0o700
    assert stat.S_IMODE((priv_state / "decisions.jsonl").stat().st_mode) == 0o600


def test_the_same_open_ping_asked_again_takes_its_new_answers_but_keeps_its_first_raw(decisions_env):
    rid = decisions.asked("Fix it?" + OPTS, key="fix-002", kind="agent-waiting",
                          extra={"raw": "fix-002: stuck", "acts": [{"id": "tell", "say": "Push with --no-verify."}], "confidence": 0.5})
    again = decisions.asked("Fix it?" + OPTS, key="fix-002", kind="agent-waiting",
                            extra={"raw": "Fix it? (written)", "acts": [{"id": "tell", "say": "Push."}], "confidence": 0.95})
    rec = next(r for r in decisions.load() if r["id"] == rid)
    assert again == rid and rec["acts"] == [{"id": "tell", "say": "Push."}] and rec["confidence"] == 0.95
    assert rec["raw"] == "fix-002: stuck"  # orchestrate._open_question_matches compares the first caller's text


def test_ping_dedupes_stuck_situation_across_shas_and_card_generations(gl_home):
    """Issue #638 Done-when: same stuck situation at three different shas yields one record with asked=3 and one banner."""
    row = _row("stuck-ws", "ci_green", "agent", "!77")
    row["mr"]["sha"] = "aaa111111111"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))

    # First ping at sha1
    first = greenlight.ping(
        "stuck-ws: CI still failing at aaa111.\nOptions: dispatch again | leave it",
        key="@stuck:card-gen1:aaa111",
        ws=["stuck-ws-id"],
        kind="agent-stuck",
    )
    assert first and first.get("asked")

    # Second ping at sha2 (different key/card generation, option casing/whitespace differs, old key resolved in between)
    greenlight.resolve("@stuck:card-gen1:aaa111", "situation changed: new head bbb222222222")
    row["mr"]["sha"] = "bbb222222222"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    second = greenlight.ping(
        "stuck-ws: CI still failing at bbb222.\nOptions:  Dispatch   Again | LEAVE IT ",
        key="@stuck:card-gen2:bbb222",
        ws=["stuck-ws-id"],
        kind="agent-stuck",
    )
    assert second == {"deduped": first["asked"], "count": 2, "open": True, "key": "@stuck:card-gen2:bbb222"}
    reopens = [e for e in greenlight.outbox_events() if e.get("reopen") == "@stuck:card-gen1:aaa111"]
    assert len(reopens) == 1 and reopens[0]["key"] == "@stuck:card-gen2:bbb222" and "text" not in reopens[0]
    # the app rebuilds a reopened item it no longer holds with the ping's own delivery policy (#636)
    assert reopens[0]["delivery"] == greenlight.delivery_policy("agent-stuck") and reopens[0]["ping_kind"] == "agent-stuck"

    # Third ping at sha3 (still open from re-open at sha2; refreshes sha so close_stale keeps it open)
    row["mr"]["sha"] = "ccc333333333"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    third = greenlight.ping(
        "stuck-ws: CI still failing at ccc333.\nOptions: dispatch again | leave it",
        key="@stuck:card-gen3:ccc333",
        ws=["stuck-ws-id"],
        kind="agent-stuck",
    )
    assert third == {"deduped": first["asked"], "count": 3, "open": True, "key": "@stuck:card-gen2:bbb222"}
    greenlight.close_stale([row])
    assert "@stuck:card-gen2:bbb222" in greenlight.pinged()

    recs = decisions.load()
    banners = [e for e in greenlight.outbox_events() if "text" in e]
    assert len(recs) == 1 and recs[0]["asked"] == 3 and recs[0]["repeat"] == 0 and recs[0]["sha"] == "ccc333333333"
    assert recs[0]["last_ts"] >= recs[0]["ts"] and recs[0]["situation"]
    assert len(banners) == 1


def test_ping_reasks_on_fingerprint_change_or_after_user_answer_and_counts_repeats(gl_home):
    row = _row("loop-ws", "ci_green", "agent", "!88")
    row["mr"]["sha"] = "sha-1"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))

    # 1. Initial ask
    r1 = greenlight.ping("loop-ws: stuck.\nOptions: dispatch again | leave it", key="@stuck:loop:1", ws=["loop-ws-id"], kind="agent-stuck")
    assert r1 and r1.get("asked")

    # 2. User answers -> same situation coming back re-asks and increments repeat (loop signal)
    decisions.heard('(Replying to your question: "loop-ws: stuck.")\ndispatch again')
    row["mr"]["sha"] = "sha-2"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    r2 = greenlight.ping("loop-ws: stuck again.\nOptions: dispatch again | leave it", key="@stuck:loop:2", ws=["loop-ws-id"], kind="agent-stuck")
    assert r2 and r2.get("asked") and r2["asked"] != r1["asked"]
    assert decisions.load()[-1]["repeat"] == 1 and decisions.load()[-1]["asked"] == 1

    # Unanswered repeat on r2 dedupes into r2 without changing repeat count
    r2_dup = greenlight.ping("loop-ws: stuck again.\nOptions: dispatch again | leave it", key="@stuck:loop:3", ws=["loop-ws-id"], kind="agent-stuck")
    assert r2_dup == {"deduped": r2["asked"], "count": 2, "open": True, "key": "@stuck:loop:2"}
    assert decisions.load()[-1]["repeat"] == 1 and decisions.load()[-1]["asked"] == 2

    # Second user answer -> comes back a second time -> repeat == 2
    decisions.heard('(Replying to your question: "loop-ws: stuck again.")\ndispatch again')
    r3 = greenlight.ping("loop-ws: stuck third time.\nOptions: dispatch again | leave it", key="@stuck:loop:4", ws=["loop-ws-id"], kind="agent-stuck")
    assert r3 and r3.get("asked") and decisions.load()[-1]["repeat"] == 2

    # 3. Fingerprint changes (step, kind, options, or workspace) -> fresh record with repeat == 0
    row["next"]["step"] = "threads"
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))
    r_step = greenlight.ping("loop-ws: stuck on threads.\nOptions: dispatch again | leave it", key="@stuck:loop:5", ws=["loop-ws-id"], kind="agent-stuck")
    assert r_step and r_step.get("asked") and decisions.load()[-1]["repeat"] == 0

    r_opts = greenlight.ping("loop-ws: paused.\nOptions: continue | leave it", key="@stuck:loop:6", ws=["loop-ws-id"], kind="agent-stuck")
    assert r_opts and r_opts.get("asked") and decisions.load()[-1]["repeat"] == 0

    r_kind = greenlight.ping("loop-ws: hold.\nOptions: continue | leave it", key="@stuck:loop:7", ws=["loop-ws-id"], kind="merge-held")
    assert r_kind and r_kind.get("asked") and decisions.load()[-1]["repeat"] == 0


def test_ping_dismissed_stays_muted_for_24h_then_expires_without_sliding_window(gl_home):
    row = _row("quiet-ws", "ci_green", "agent", "!99")
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))

    r1 = greenlight.ping("quiet-ws: stuck.\nOptions: dispatch again | leave it", key="@stuck:q:1", ws=["quiet-ws-id"], kind="agent-stuck")
    assert r1 and r1.get("asked")
    decisions.dismiss("quiet-ws: stuck.", key="@stuck:q:1")
    assert decisions.load()[0]["closed"] == "dismissed"

    # Within 24h: dedupes and stays dismissed (not re-opened, no new banner)
    d2 = greenlight.ping("quiet-ws: stuck.\nOptions: dispatch again | leave it", key="@stuck:q:2", ws=["quiet-ws-id"], kind="agent-stuck")
    assert d2 == {"deduped": r1["asked"], "count": 2, "open": False, "key": "@stuck:q:1"}
    rec = decisions.load()[0]
    assert rec["closed"] == "dismissed" and rec["asked"] == 2 and "@stuck:q:2" not in greenlight.pinged()

    # After 24h since closed_ts (even though last_ts was updated later): expires and re-asks
    with decisions.book() as recs:
        recs[0]["closed_ts"] = recs[0]["ts"] - greenlight.FLAP - 60
        recs[0]["ts"] = recs[0]["closed_ts"] - 60
    r2 = greenlight.ping("quiet-ws: stuck.\nOptions: dispatch again | leave it", key="@stuck:q:3", ws=["quiet-ws-id"], kind="agent-stuck")
    assert r2 and r2.get("asked") and r2["asked"] != r1["asked"]
    assert len(decisions.load()) == 2 and decisions.is_open(decisions.load()[-1]) and decisions.load()[-1]["repeat"] == 0


def test_ping_superseded_does_not_mute_and_expired_after_dismiss_resets_repeat_streak(gl_home, monkeypatch):
    import autonomy
    import orchestrate

    row = _row("flip-ws", "merge", "me", "!10")
    (gl_home / "last.json").write_text(json.dumps({"rows": [row]}))

    # A -> B (supersedes A on same key) -> A must re-ask A, never mute it
    a1 = greenlight.ping("flip-ws: merge?\nOptions: merge | hold", key="flip-ws-id", ws=["flip-ws-id"], kind="merge-held")
    b1 = greenlight.ping("flip-ws: stuck?\nOptions: dispatch again | leave it", key="flip-ws-id", ws=["flip-ws-id"], kind="agent-stuck")
    assert decisions.load()[0]["closed"] == "superseded" and b1.get("asked")
    a2 = greenlight.ping("flip-ws: merge?\nOptions: merge | hold", key="flip-ws-id", ws=["flip-ws-id"], kind="merge-held")
    assert a2 and a2.get("asked") and a2["asked"] != a1["asked"] and decisions.is_open(decisions.load()[-1])

    # Trailing streak: answered -> re-asked & dismissed -> expired (>24h) -> next ask has repeat == 0
    decisions.heard('(Replying to your question: "flip-ws: merge?")\nhold')
    a3 = greenlight.ping("flip-ws: merge again?\nOptions: merge | hold", key="flip-ws-id", ws=["flip-ws-id"], kind="merge-held")
    assert decisions.load()[-1]["repeat"] == 1
    decisions.dismiss("flip-ws: merge again?", key="flip-ws-id")
    with decisions.book() as recs:
        recs[-1]["closed_ts"] = recs[-1]["ts"] - greenlight.FLAP - 60
        recs[-1]["ts"] = recs[-1]["closed_ts"] - 60
    a4 = greenlight.ping("flip-ws: merge later?\nOptions: merge | hold", key="flip-ws-id", ws=["flip-ws-id"], kind="merge-held")
    assert a4 and a4.get("asked") and a4["asked"] != a3["asked"] and decisions.load()[-1]["repeat"] == 0

    # Proactive gate runs before dedupe so a resolved proactive ping never bypasses the gate
    p1 = greenlight.ping("Check in?\nOptions: yes | no", key="@ci-gate", kind="check-in")
    greenlight.resolve("@ci-gate", "moot")
    monkeypatch.setattr(autonomy, "gate", lambda *a, **k: {"ok": False, "kind": "check-in", "score": 0.1, "threshold": 0.5, "acted": 0, "dismissed": 3, "waiting": 0})
    held = greenlight.ping("Check in?\nOptions: yes | no", key="@ci-gate", kind="check-in")
    assert held and held.get("held") and next(r for r in decisions.load() if r["id"] == p1["asked"])["asked"] == 1

    # phase_me on a dismissed (muted) ping must not write marker_file or suppress stale-repo siblings, and must re-ask after 24h
    s1 = {"id": "s1-id", "name": "s1", "card": "s1", "project": "acme/down", "forge": "gitlab", "mr": None,
          "next": {"step": "error", "owner": "me", "action": "repo listing failed"}, "_stale_forge": True, "_stale_repo": True, "_stale_lasting": True}
    s2 = s1 | {"id": "s2-id", "name": "s2", "card": "s2"}
    (gl_home / "last.json").write_text(json.dumps({"rows": [s1, s2]}))
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": []})
    monkeypatch.setattr(orchestrate, "_me_live_ok", lambda *a: True)
    assert orchestrate.phase_me([s1, s2], {}) == ["s1"]
    s1_rec = next(r for r in reversed(decisions.load()) if r.get("worktree_id") == "s1-id")
    decisions.dismiss(s1_rec["question"], key="s1-id")
    greenlight.pinged({k: v for k, v in greenlight.pinged().items() if k != "s1-id"})
    s1["next"]["action"] = "repo listing still failing"
    # s1 dedupes into its dismissed record (muted), so it must not claim asked_repos and suppress sibling s2
    assert orchestrate.phase_me([s1, s2], {}) == ["s2"]
    with decisions.book() as recs:
        target = next(r for r in recs if r["id"] == s1_rec["id"])
        target["closed_ts"] = target["ts"] - greenlight.FLAP - 60
        target["ts"] = target["closed_ts"] - 60
    assert orchestrate.phase_me([s1], {}) == ["s1"]


def test_ping_dedupes_legacy_record_and_order_independent_multi_workspace(decisions_env):
    # Legacy record written before situation/asked/repeat fields existed
    legacy = {
        "id": "legacy-1",
        "ts": int(time.time()) - 10,
        "via": "ping",
        "key": "@stuck:legacy:old",
        "kind": "agent-stuck",
        "question": "fix-001: old stuck",
        "options": ["dispatch again", "leave it"],
        "workspace": "fix-001",
        "worktree_id": "fix-001-id",
        "step": "merge",
        "answer": None,
        "answered": None,
        "answer_via": None,
        "choice": None,
        "closed": None,
    }
    with decisions.book() as recs:
        recs.append(legacy)
    dup = greenlight.ping("fix-001: new stuck\nOptions: Dispatch Again | Leave It", key="@stuck:legacy:new", ws=["fix-001"], kind="agent-stuck")
    assert dup == {"deduped": "legacy-1", "count": 2, "open": True, "key": "@stuck:legacy:old"}
    assert decisions.load()[0]["asked"] == 2 and decisions.load()[0]["situation"]

    # Multi-workspace ping dedupes regardless of workspace list ordering
    g1 = greenlight.ping("Merge these?\nOptions: merge | hold", key="@grp-1", ws=["fix-001", "fix-002"], kind="merge-held")
    g2 = greenlight.ping("Merge these?\nOptions: merge | hold", key="@grp-2", ws=["fix-002", "fix-001"], kind="merge-held")
    assert g2 == {"deduped": g1["asked"], "count": 2, "open": True, "key": "@grp-1"}
    # Adding a workspace changes the fingerprint -> new record
    g3 = greenlight.ping("Merge these?\nOptions: merge | hold", key="@grp-3", ws=["fix-001", "fix-002", "feat-9"], kind="merge-held")
    assert g3 and g3.get("asked") and g3["asked"] != g1["asked"]


def test_publish_key_isolated_from_generic_retry_and_bound_to_assignment(decisions_env):
    import fullsend
    row = {"id": "pub-1", "name": "pub-ws", "card": "pub-ws", "path": str(decisions_env / "pub-ws"),
           "forge": "github", "project": "o/r", "branch": "feat", "goal": "Fix builds",
           "next": {"step": "ci_green", "owner": "agent"}, "mr": {"ref": "#17", "iid": 17, "sha": "aaa111", "target_branch": "main"}}
    (decisions_env / "last.json").write_text(json.dumps({"rows": [row]}))
    # A generic retry with the same Push it | Leave it options must not absorb a commit-specific publish key.
    generic = greenlight.ping("pub-ws: retry?\nOptions: Push it | Leave it", key="@stuck:pub-ws:retry", ws=["pub-1"], kind="agent-stuck")
    key = fullsend.hold_key(row, "9944", "diverged")
    pub = greenlight.ping("pub-ws: push?\nOptions: Push it | Leave it", key=key, ws=["pub-1"], kind="agent-stuck")
    assert pub.get("asked") and pub["asked"] != generic["asked"]
    # Same publish key across a lifecycle step change dedupes cleanly; changed head or goal creates a fresh record.
    row["next"]["step"] = "no_conflicts"
    (decisions_env / "last.json").write_text(json.dumps({"rows": [row]}))
    greenlight.pinged({})
    same = greenlight.ping("pub-ws: push?\nOptions: Push it | Leave it", key=key, ws=["pub-1"], kind="agent-stuck")
    assert same.get("deduped") == pub["asked"]
    row["goal"] = "Fix tests"
    (decisions_env / "last.json").write_text(json.dumps({"rows": [row]}))
    greenlight.pinged({})
    fresh = greenlight.ping("pub-ws: push?\nOptions: Push it | Leave it", key=key, ws=["pub-1"], kind="agent-stuck")
    assert fresh.get("asked") and fresh["asked"] != pub["asked"]


def test_decisions_append_only_fast_path_and_atomic_update(decisions_env, monkeypatch):
    """Simple appends (chat ask, new ping, workspace_answers, hook, append-only book) append in place
    without rewriting decisions.jsonl, while in-place updates still rewrite atomically."""
    f = decisions.file()
    rid1 = decisions.asked("Initial ping?\nOptions: Yes | No", via="ping", key="k-init")
    assert f.exists()
    ino_before = f.stat().st_ino

    replaces = []
    orig_replace = decisions.os.replace

    def track_replace(src, dst):
        replaces.append((str(src), str(dst)))
        return orig_replace(src, dst)

    monkeypatch.setattr(decisions.os, "replace", track_replace)

    # 1. Chat ask, new distinct ping, workspace_answers, and append-only book() all append without os.replace
    rid2 = decisions.asked("Chat question?\nOptions: A | B", via="chat")
    rid3 = decisions.asked("Second ping?\nOptions: Yes | No", via="ping", key="k-second")
    decisions.workspace_answers("fix-001", [("Ship?", ["Yes", "No"], "Yes")])
    with decisions.book() as recs:
        recs.append(decisions.record("Manual append?", "chat"))
    # No-op book() does not rewrite either
    with decisions.book():
        pass
    assert replaces == [], f"append-only and no-op writes must not rewrite decisions.jsonl: {replaces}"
    assert f.stat().st_ino == ino_before
    loaded = decisions.load()
    assert len(loaded) == 5 and {rid1, rid2, rid3} <= {r["id"] for r in loaded}

    # 2. Appending when the file lacks a trailing newline still writes valid JSONL
    raw = f.read_bytes().rstrip(b"\n")
    f.write_bytes(raw)
    rid4 = decisions.asked("After missing newline?\nOptions: A | B", via="chat")
    assert replaces == []
    assert any(r["id"] == rid4 for r in decisions.load()) and len(decisions.load()) == 6

    # 3. In-place mutation (dismiss) DOES trigger atomic tmp + os.replace rewrite
    decisions.dismiss("Initial ping?\nOptions: Yes | No", key="k-init", ping=True)
    assert len(replaces) == 1
    assert next(r for r in decisions.load() if r["id"] == rid1)["closed"] == "dismissed"


def test_decisions_malformed_utf8_resilience(decisions_env):
    """Truncated or invalid UTF-8 bytes in decisions.jsonl must not crash load, calibrate, ping, or dismiss."""
    f = decisions.file()
    rid = decisions.asked("fix-001: mergeable. Merge !101?\nOptions: merge | hold", via="ping", key="fix-001")
    valid_bytes = f.read_bytes()

    # Append a truncated multi-byte UTF-8 sequence (e.g. interrupted append mid-emoji) and invalid bytes
    f.write_bytes(valid_bytes + b'{"id":"d2","question":"mid-emoji\xf0\x9f\xff\xfe')
    decisions.clear_cache()

    loaded = decisions.load()
    assert [r["id"] for r in loaded] == [rid]

    # calibrate() and greenlight.ping() succeed despite the malformed trailing bytes
    cal = decisions.calibrate()
    assert isinstance(cal, dict)
    greenlight.ping("fix-002: mergeable. Merge !102?" + OPTS, "fix-002", kind="Merge held")
    assert len(decisions.load()) == 2

    # dismiss() updates the valid record and rewrites decisions.jsonl as clean UTF-8
    decisions.dismiss("fix-001: mergeable. Merge !101?", key="fix-001", ping=True)
    after = decisions.load()
    assert next(r for r in after if r["id"] == rid)["closed"] == "dismissed"
    f.read_text(encoding="utf-8")  # rewritten cleanly without invalid UTF-8 bytes

    # A file containing only invalid UTF-8 bytes loads as empty rather than crashing
    f.write_bytes(b"\xff\xfe\x80\x81")
    decisions.clear_cache()
    assert decisions.load() == []


def test_deliver_ping_record_id_both_orders_and_stale_replay(decisions_env):
    """Identical blocking pings across two workspaces settle only the targeted record in both orders,
    and stale/unknown/mismatched record IDs reject without falling back to another open workspace."""
    import chat

    def by_id():
        return {r["id"]: r for r in decisions.load()}

    # Order 1: older (ws1) answered first, then newer (ws2); chat follow-up must not touch ws2.
    r1 = decisions.asked("Deploy now?\nOptions: Yes | No", via="ping", key="ws1", ws=["ws1"], kind="goal")
    r2 = decisions.asked("Deploy now?\nOptions: Yes | No", via="ping", key="ws2", ws=["ws2"], kind="goal")
    msg1 = f'(Replying to your question@{r1}: "Deploy now?")\nYes'
    msg2 = f'(Replying to your question@{r2}: "Deploy now?")\nNo'

    assert chat.turn_source(msg1) == "reply"
    assert chat.new_instruction(msg1) is False
    assert decisions.deliver(msg1) == {"did": "chief", "id": r1}
    recs = by_id()
    assert recs[r1]["answer"] == "Yes" and recs[r2]["answer"] is None

    # Chief's follow-up turn runs tick_answer, retire_delivered_ping, and heard on msg1: ws2 must stay open.
    assert decisions.tick_answer(msg1) is None
    assert decisions.retire_delivered_ping(msg1) == r1
    assert decisions.retire_delivered_ping(msg1) is None
    assert decisions.heard(msg1) is None
    recs = by_id()
    assert recs[r1]["answer"] == "Yes" and recs[r1].get("retired") is True
    assert recs[r2]["answer"] is None and not recs[r2].get("retired")

    # Answering ws2 settles ws2 without altering ws1.
    assert decisions.deliver(msg2) == {"did": "chief", "id": r2}
    recs = by_id()
    assert recs[r1]["answer"] == "Yes" and recs[r2]["answer"] == "No"

    # Order 2: newer (ws4) answered first, then older (ws3).
    r3 = decisions.asked("Deploy now?\nOptions: Yes | No", via="ping", key="ws3", ws=["ws3"], kind="goal")
    r4 = decisions.asked("Deploy now?\nOptions: Yes | No", via="ping", key="ws4", ws=["ws4"], kind="goal")
    msg3 = f'(Replying to your question@{r3}: "Deploy now?")\nYes'
    msg4 = f'(Replying to your question@{r4}: "Deploy now?")\nNo'

    assert decisions.deliver(msg4) == {"did": "chief", "id": r4}
    recs = by_id()
    assert recs[r4]["answer"] == "No" and recs[r3]["answer"] is None
    assert decisions.deliver(msg3) == {"did": "chief", "id": r3}
    recs = by_id()
    assert recs[r3]["answer"] == "Yes" and recs[r4]["answer"] == "No"

    # Stale, unknown, mismatched, and closed IDs reject cleanly and never fall back to another open ping.
    r5 = decisions.asked("Deploy now?\nOptions: Yes | No", via="ping", key="ws5", ws=["ws5"], kind="goal")
    r6 = decisions.asked("Deploy now?\nOptions: Yes | No", via="ping", key="ws6", ws=["ws6"], kind="goal")
    unknown = '(Replying to your question@deadbeef-0000: "Deploy now?")\nYes'
    assert decisions.deliver(unknown)["did"] == "stale"
    assert decisions.heard(unknown) is None
    wrong_text = f'(Replying to your question@{r5}: "Different question?")\nYes'
    assert decisions.deliver(wrong_text)["did"] == "stale"
    recs = by_id()
    assert recs[r5]["answer"] is None and recs[r6]["answer"] is None
    assert len(recs) == 6  # unknown ID did not synthesize a new record

    # Replay of already-answered r5 with a different answer rejects without touching open r6.
    assert decisions.deliver(f'(Replying to your question@{r5}: "Deploy now?")\nYes') == {"did": "chief", "id": r5}
    assert decisions.deliver(f'(Replying to your question@{r5}: "Deploy now?")\nNo') == {
        "did": "stale",
        "why": "it was already answered",
    }
    assert by_id()[r6]["answer"] is None

    # Closed record replay rejects in BOTH deliver() and heard(), even while a newer identical ping (r7) is open.
    decisions.dismiss("Deploy now?\nOptions: Yes | No", key="ws6", ping=True)
    r7 = decisions.asked("Deploy now?\nOptions: Yes | No", via="ping", key="ws7", ws=["ws7"], kind="goal")
    closed_msg = f'(Replying to your question@{r6}: "Deploy now?")\nYes'
    assert decisions.deliver(closed_msg)["did"] == "stale"
    assert decisions.heard(closed_msg) is None
    assert by_id()[r6]["answer"] is None and by_id()[r6]["closed"] == "dismissed"
    assert by_id()[r7]["answer"] is None

    # Empty answer on a tagged ping rejects cleanly as stale.
    assert decisions.deliver(f'(Replying to your question@{r7}: "Deploy now?")\n   ') == {
        "did": "stale",
        "why": "empty answer",
    }
    assert by_id()[r7]["answer"] is None

    # Notification prefix with @record settles r7 with answer_via == "notification".
    assert decisions.deliver(f'(Replying to your notification@{r7}: "Deploy now?")\nYes') == {"did": "chief", "id": r7}
    assert by_id()[r7]["answer"] == "Yes" and by_id()[r7]["answer_via"] == "notification"

    # Tick-eligible identical pings: tick_answer() with @record settles only the targeted older record.
    import microtick

    orig_enabled = microtick.orchestrator_enabled
    microtick.orchestrator_enabled = lambda: True
    try:
        acts = [{"id": "park", "label": "Park it", "does": "Parked."}, {"id": "o1", "label": "Leave it", "does": "Left."}]
        t1 = decisions.asked("Stuck now?\nOptions: Park it | Leave it", via="ping", key="tw1", ws=["tw1"], kind="agent-stuck",
                             extra={"acts": acts, "shown": ["Park it", "Leave it"]})
        t2 = decisions.asked("Stuck now?\nOptions: Park it | Leave it", via="ping", key="tw2", ws=["tw2"], kind="agent-stuck",
                             extra={"acts": acts, "shown": ["Park it", "Leave it"]})
        said = decisions.tick_answer(f'(Replying to your question@{t1}: "Stuck now?")\nPark it')
        assert said == "Park it: Parked."
        recs = by_id()
        assert recs[t1]["answer"] == "Park it" and recs[t2]["answer"] is None
    finally:
        microtick.orchestrator_enabled = orig_enabled
