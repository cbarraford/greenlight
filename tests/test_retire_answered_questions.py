"""Regression tests for retiring answered questions across surfaces and deduplicating repeated chat questions.

Covers both reported scenarios:
1. One question shown on several surfaces (chat, notifications, inbox, dashboard, other windows, phone, peers)
   and answered/dismissed/cleared on one -> retired everywhere via decisions.jsonl, outbox.jsonl, and phone push.
2. A follow-up Chief reply that repeats a still-pending (or mid-turn answered) chat question -> supersedes the
   older open copy instead of leaving two open copies under different IDs, while keeping distinct questions separate.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import chat
import dash
import decisions
import greenlight
import microtick
import phone_answers
import phone_push


def _outbox(home: Path) -> list[dict]:
    p = home / "outbox.jsonl"
    if not p.exists():
        return []
    return [json.loads(ln) for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]


@pytest.fixture()
def env(tmp_path, monkeypatch):
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(decisions, "STATE", home, raising=False)
    monkeypatch.setattr(greenlight, "STATE", home, raising=False)
    monkeypatch.setattr(chat, "DIR", str(tmp_path / "chat"))
    monkeypatch.setattr(chat, "PIDFILE", str(tmp_path / "chat" / "pid"))
    monkeypatch.delenv("GREENLIGHT_ONLY", raising=False)
    return home


def test_real_verifiers_repeat_supersedes_earlier_open_question(env, monkeypatch):
    """Repeating a pending 'fix the verifiers' question supersedes the earlier open copy."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({
        "fix-pr-lookup": ("github", "acme/app", "#42", "aaa111", "Fix fork lookup", "main",
                          "id-fork", "fix-pr-lookup", "verified/me"),
    })))
    replies = iter([
        (
            "I've started a fresh agent in `fix-pr-lookup` to cut [#42](https://github.com/acme/app/pull/42) "
            "down to the basic fork lookup.\n\n"
            "That safety rule only covers this agent. Should I also dispatch a fix so every verifier gets it?\n"
            "Options: Yes, fix the verifiers | No"
        ),
        (
            "Got it, no recovery. I'd already taken that answer and started a fresh agent cutting down "
            "[#42](https://github.com/acme/app/pull/42).\n\n"
            "One thing still open: should I dispatch a fix so every verifier gets the safety rule, not only this agent?\n"
            "Options: Yes, fix the verifiers | No"
        ),
        "Dispatched the verifier safety fix.",
    ])

    def fake_run(cmd, engine, text, norm, **kw):
        norm.reply = next(replies)
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-1", None

    events: list[dict] = []
    monkeypatch.setattr(chat, "run", fake_run)
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    # First turn asks about fixing the verifiers; a separate open data-recovery question is also waiting.
    chat.turn("Cut down #42", "claude-haiku-5-5", None)
    first_id = events[-1]["question_id"]
    recovery_id = decisions.said(
        "The deleting has stopped. Do you need either of those back?\n"
        "Options: Yes, try to recover | No, I don't need them"
    )
    assert first_id and {r["id"] for r in decisions.load() if decisions.is_open(r)} == {recovery_id, first_id}

    # Answering the data-recovery question leaves first_id open; Chief's reply repeats first_id.
    chat.turn(
        f'(Replying to your chat question #1@{recovery_id}: "The deleting has stopped. Do you need either of those back?")\n'
        "No, I don't need them",
        "claude-haiku-5-5",
        None,
    )
    second_done = events[-1]
    second_id = second_done["question_id"]
    assert second_id and second_id != first_id
    assert second_done.get("superseded_question_ids") == [first_id]

    recs = {r["id"]: r for r in decisions.load()}
    assert recs[first_id]["closed"] == "superseded"
    assert recs[first_id]["superseded_by"] == second_id
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [second_id]

    # Outbox notifies every other surface/window/client that first_id was superseded.
    box = _outbox(env)
    assert any(ev.get("resolve_record") == first_id and ev.get("superseded") is True and ev.get("superseded_by") == second_id for ev in box)

    # Answering the single open question once retires everything cleanly.
    chat.turn(f'(Replying to your chat question #1@{second_id}: "{recs[second_id]["question"]}")\nYes, fix the verifiers', "claude-haiku-5-5", None)
    assert [r for r in decisions.load() if decisions.is_open(r)] == []
    box = _outbox(env)
    assert any(ev.get("resolve_record") == second_id and ev.get("answered") == "Yes, fix the verifiers" for ev in box)


def test_real_data_recovery_repeat_with_unrelated_pr_preamble(env):
    """Second reply has an unrelated PR preamble, then repeats the pending data-recovery question."""
    q1 = decisions.said(
        "The deleting has stopped. Do you need either of those back?\n"
        "Options: Yes, try to recover | No, I don't need them"
    )
    q2 = decisions.said(
        "OK, leaving `abc1234` unpushed. [#99](https://github.com/acme/app/pull/99) waits for the split to merge.\n\n"
        "**The deleted files still need your call**, and it matters more the longer `/tmp/work` keeps being written to. "
        "Do you need `archive-a` or `disk.img` recovered?\n"
        "Options: Yes, try to recover | No, I don't need them"
    )
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[q1]["closed"] == "superseded" and recs[q1]["superseded_by"] == q2
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q2]

    decisions.heard("No, I don't need them")
    assert [r for r in decisions.load() if decisions.is_open(r)] == []


def test_reworded_options_repeat_supersedes_by_prompt_similarity(env):
    """Even when Chief rewords the options too, high prompt similarity supersedes the earlier open copy."""
    q1 = decisions.said(
        "Should I also dispatch a fix so every Greenlight verifier gets the safety rule?\n"
        "Options: Yes, fix the verifiers | No"
    )
    q2 = decisions.said(
        "One thing still open: should I dispatch a fix so every Greenlight verifier gets the safety rule, not only this agent?\n"
        "Options: Dispatch verifier fix | Skip it"
    )
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[q1]["closed"] == "superseded" and recs[q1]["superseded_by"] == q2
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q2]


def test_mid_turn_answered_repeat_is_not_reopened(env, monkeypatch):
    """Exact mid-turn repeat is suppressed as already_answered; a reworded repeat is NOT suppressed by an earlier answer."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    q_exact = (
        "Should I also dispatch a fix so every Greenlight verifier gets it?\n"
        "Options: Yes, fix the verifiers | No"
    )
    q1 = decisions.said(q_exact)
    replies = iter([
        q_exact,
        (
            "One thing still open: should I dispatch a fix so every Greenlight verifier gets the safety rule?\n"
            "Options: Yes, fix the verifiers | No"
        ),
    ])
    answer_first = [True]

    def fake_run(cmd, engine, text, norm, **kw):
        if answer_first[0]:
            answer_first[0] = False
            decisions.heard(
                f'(Replying to your chat question #1@{q1}: "Should I also dispatch a fix so every Greenlight verifier gets it?")\n'
                "Yes, fix the verifiers"
            )
        norm.reply = next(replies)
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-2", None

    events: list[dict] = []
    monkeypatch.setattr(chat, "run", fake_run)
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    chat.turn("Other update", "claude-haiku-5-5", None)
    assert events[-1]["question_status"] == "already_answered"
    assert "question_id" not in events[-1]
    assert [r for r in decisions.load() if decisions.is_open(r)] == []

    # Reworded follow-up after an answer must NOT carry over the prior answer.
    q2 = decisions.said(q_exact)
    answer_reword = [True]

    def fake_run_reword(cmd, engine, text, norm, **kw):
        if answer_reword[0]:
            answer_reword[0] = False
            decisions.heard(
                f'(Replying to your chat question #1@{q2}: "Should I also dispatch a fix so every Greenlight verifier gets it?")\n'
                "Yes, fix the verifiers"
            )
        norm.reply = next(replies)
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-2b", None

    monkeypatch.setattr(chat, "run", fake_run_reword)
    chat.turn("Reworded follow-up", "claude-haiku-5-5", None)
    assert events[-1]["question_status"] == "saved"
    assert events[-1].get("question_id")
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [events[-1]["question_id"]]


def test_short_named_question_repeat_and_mid_turn_through_chat_turn(env, monkeypatch):
    """Word-for-word repeat of a short named-target question across unrelated lead-ins supersedes open copies and suppresses mid-turn repeats."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    q_first = "The agent finished.\n\nShould I restart staging?\nOptions: Yes | No"
    q_second = "CI is green.\n\nShould I restart staging?\nOptions: Yes | No"
    replies = iter([q_first, q_second, q_second])
    answer_mid_turn = [False]
    events: list[dict] = []

    def fake_run(cmd, engine, text, norm, **kw):
        if answer_mid_turn[0]:
            open_rec = next(r for r in decisions.load() if decisions.is_open(r))
            decisions.heard(f'(Replying to your chat question #1@{open_rec["id"]}: "{open_rec["question"]}")\nYes')
        norm.reply = next(replies)
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-short", None

    monkeypatch.setattr(chat, "run", fake_run)
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    chat.turn("Status?", "claude-haiku-5-5", None)
    first_id = events[-1]["question_id"]
    other_id = decisions.said("Ship release notes?\nOptions: Ship | Later")
    chat.turn(f'(Replying to your chat question #1@{other_id}: "Ship release notes?")\nLater', "claude-haiku-5-5", None)
    second_id = events[-1]["question_id"]
    assert events[-1].get("superseded_question_ids") == [first_id]
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [second_id]

    answer_mid_turn[0] = True
    chat.turn("(Greenlight's watch: CI finished)", "claude-haiku-5-5", None)
    assert events[-1]["question_status"] == "already_answered"
    assert "question_id" not in events[-1]
    assert [r for r in decisions.load() if decisions.is_open(r)] == []


_CONSENT_PAIRS = [
    ("hedwig is at 95% disk. Want me to delete old build caches?\nOptions: Yes | No",
     "Every CI host is at 95% disk. Want me to delete old build caches?\nOptions: Yes | No"),
    ("host-a is drained. Should I force wipe old data disks?\nOptions: Yes | No",
     "host-b is drained. Should I force wipe old data disks?\nOptions: Yes | No"),
    ("fix-auth merged. Should I delete your old remote branch?\nOptions: Yes | No",
     "fix-billing merged. Should I delete your old remote branch?\nOptions: Yes | No"),
    ("Service api is wedged. Restart staging?\nOptions: Yes | No",
     "Service db is wedged. Restart staging?\nOptions: Yes | No"),
    ("Delete branch fix-auth?\nOptions: Yes | No",
     "Delete branch fix-auth*?\nOptions: Yes | No"),
    ("host-a only. Should I restart all services?\nOptions: Yes | No",
     "Reminder: Should I restart all services?\nOptions: Yes | No"),
    ("Service api is down. Should I restart its workers?\nOptions: Restart workers | No",
     "Reminder: Service db is down. Should I restart the service?\nOptions: Restart workers | No"),
    ("Service api is down. Should I bounce it?\nOptions: Restart workers | No",
     "Reminder: Service db is down. Should I restart the workers?\nOptions: Restart workers | No"),
    ("All hosts are ready. Restart staging?\nOptions: Yes | No",
     "This host is ready. Restart staging?\nOptions: Yes | No"),
    ("Staging only. Should I restart services?\nOptions: Yes | No",
     "Production too. Should I restart services?\nOptions: Yes | No"),
    ("Reminder: should I restart all services?\nOptions: Yes | No",
     "Should I restart all services, not only this host?\nOptions: Yes | No"),
    ("host-a is drained. Should I wipe the data disk?\nOptions: Yes | No",
     "host-b is drained. Should I wipe the data disk?\nOptions: Yes | No"),
    ("Staging only. Should I restart the web services?\nOptions: Yes | No",
     "Production too. Should I restart the web services?\nOptions: Yes | No"),
    ("`fix-auth` merged. Should I delete its old workspace?\nOptions: Yes | No",
     "`fix-billing` merged. Should I delete its old workspace?\nOptions: Yes | No"),
    ("auth branch stale. Should I force delete the branch?\nOptions: Yes | No",
     "billing branch stale. Should I force delete the branch?\nOptions: Yes | No"),
    ("Should I restart the services?\nOptions: Yes | No",
     "Reminder: should I restart the services, not only this host?\nOptions: Yes | No"),
    ("Staging is offline. Should I delete its old workspace?\nOptions: Yes, delete workspace | No",
     "Reminder: should I delete the old production workspace?\nOptions: Yes, delete workspace | No"),
    ("host-a is drained. Should I wipe the data-disk volume?\nOptions: Yes | No",
     "host-b is drained. Should I wipe the data-disk volume?\nOptions: Yes | No"),
    ("host-a is drained. Should I wipe the SSD-1 disk?\nOptions: Yes | No",
     "host-b is drained. Should I wipe the SSD-1 disk?\nOptions: Yes | No"),
]


def test_distinct_chat_questions_stay_independently_open(env):
    """Distinct questions (different runs, PRs, subjects, identical options on different topics, different windows) never supersede each other."""
    pairs = [
        ("First run?\nOptions: yes | no", "Second run?\nOptions: yes | no"),
        ("Merge #10?\nOptions: Yes, merge it | No", "Merge #11?\nOptions: Yes, merge it | No"),
        ("Should I merge the auth PR?\nOptions: Yes, merge it | No, hold off",
         "Should I merge the billing PR?\nOptions: Yes, merge it | No, hold off"),
        ("Deploy the website?\nOptions: Run now | Schedule tonight",
         "Back up the database?\nOptions: Run now | Schedule tonight"),
        ("Drop the old staging database?\nOptions: Yes, go ahead | No, leave it alone",
         "Publish the release notes?\nOptions: Yes, go ahead | No, leave it alone"),
        ("Which environment should the auth service go to?\nOptions: Staging | Production",
         "Which environment should the billing service go to?\nOptions: Staging | Production"),
        ("Who should review the parser change?\nOptions: Codex | Claude",
         "Who should write the release notes?\nOptions: Codex | Claude"),
        ("Dispatch an agent to fix the login page on Safari?\nOptions: Yes | No",
         "Dispatch an agent to fix the login page on Android?\nOptions: Yes | No"),
        ("Delete the staging database?\nOptions: Delete it | Keep a backup",
         "Delete the production database?\nOptions: Delete it | Keep a backup"),
        ("Restart the runner on host-a?\nOptions: Yes, restart it now | Leave it alone",
         "Restart the runner on host-b?\nOptions: Yes, restart it now | Leave it alone"),
        ("I rebased the auth branch. Should I push it?\nOptions: Yes | No",
         "The billing branch has a fix. Should I push it?\nOptions: Yes | No"),
        ("PR #10 is ready.\n\nShould I merge it?\nOptions: Yes | No",
         "PR #11 is ready.\n\nShould I merge it?\nOptions: Yes | No"),
        ("Which one first?\nOptions: branch-a | branch-b",
         "Which one first?\nOptions: branch-c | branch-d"),
        # Single-digit numbers must stay distinct (not stripped by token length filter).
        ("Restart runner 1 on the build host?\nOptions: Yes | No",
         "Restart runner 2 on the build host?\nOptions: Yes | No"),
        ("Restart runner 1?\nOptions: Restart it | Leave it running",
         "Restart runner 2?\nOptions: Restart it | Leave it running"),
        ("Restart worker 1?\nOptions: Yes, restart it | No",
         "Restart worker 2?\nOptions: Yes, restart it | No"),
        ("Start phase 1 of the database migration now?\nOptions: Yes | No",
         "Start phase 2 of the database migration now?\nOptions: Yes | No"),
        # Reminder cues must never bypass subject-swap or scope-widening guards.
        ("Should I delete the staging database backup tonight?\nOptions: Yes | No",
         "Still open: should I delete the production database backup tonight?\nOptions: Yes | No"),
        ("Dispatch an agent to fix the login page on Safari?\nOptions: Yes | No",
         "One thing still open: dispatch an agent to fix the login page on Android?\nOptions: Yes | No"),
        ("Delete the staging database?\nOptions: Yes, delete it | No",
         "Delete the staging database backups?\nOptions: Yes, delete it | No"),
        ("Merge #10?\nOptions: Yes | No",
         "Still open: merge #10 and deploy to production?\nOptions: Yes | No"),
        ("Should I merge the parser fix #10 now?\nOptions: Yes | No",
         "Should I merge the parser fix #10 and #11 now?\nOptions: Yes | No"),
        # Negation flip and unrelated option changes must stay distinct.
        ("Should I merge the parser fix today?\nOptions: Yes | No",
         "Should I not merge the parser fix today?\nOptions: Yes | No"),
        ("Should I merge the parser fix #10 now?\nOptions: Yes | No",
         "Should I merge the parser fix #10 now?\nOptions: Keep it | Delete it"),
        # Ordered direction, scope/quantifiers, &, and action modifiers must stay distinct.
        ("Copy staging to production?\nOptions: Yes | No",
         "Copy production to staging?\nOptions: Yes | No"),
        ("Switch from opus to sonnet?\nOptions: Yes | No",
         "Switch from sonnet to opus?\nOptions: Yes | No"),
        ("Copy the backup to staging?\nOptions: Yes | No",
         "Copy the backup from staging?\nOptions: Yes | No"),
        ("Delete the old branches?\nOptions: Yes | No",
         "Delete all the old branches?\nOptions: Yes | No"),
        ("Delete the backup?\nOptions: Yes | No",
         "Delete all the backups?\nOptions: Yes | No"),
        ("Should I merge the parser fix to main tonight?\nOptions: Yes | No",
         "Still open: should I force merge the parser fix to main tonight?\nOptions: Yes | No"),
        ("Should I delete the old runner logs on host-a tonight?\nOptions: Yes | No",
         "Still open: should I delete the old runner logs on host-a & host-b tonight?\nOptions: Yes | No"),
        # Demonstrative / subjectless / double-anaphoric prompts must respect surrounding PR & subject context.
        ("PR #10 is ready.\n\nShould I merge this now?\nOptions: Yes | No",
         "PR #11 is ready.\n\nShould I merge this now?\nOptions: Yes | No"),
        ("PR #10 is ready.\n\nShould I merge this branch?\nOptions: Yes | No",
         "PR #11 is ready.\n\nShould I merge this branch?\nOptions: Yes | No"),
        ("PR #10 is ready.\n\nShould I go ahead and merge?\nOptions: Yes | No",
         "PR #11 is ready.\n\nShould I go ahead and merge?\nOptions: Yes | No"),
        ("PR #10 is ready.\n\nShould I proceed?\nOptions: Yes | No",
         "PR #11 is ready.\n\nShould I proceed?\nOptions: Yes | No"),
        ("The staging backup is old. Should I delete it?\nOptions: Yes | No",
         "The production backup is old. Want me to delete it?\nOptions: Yes | No"),
        # 'these' demonstrative, 'when'/'where' question words, and 'not only ... but also ...' widening must stay distinct.
        ("Staging is full. Should I delete these old runner logs?\nOptions: Yes | No",
         "Production is full. Should I delete these old runner logs?\nOptions: Yes | No"),
        ("When should I deploy the parser build?\nOptions: Yes | No",
         "Where should I deploy the parser build?\nOptions: Yes | No"),
        ("Should I deploy the patch?\nOptions: Yes | No",
         "Still open: should I deploy the patch, not only to staging but also to production?\nOptions: Yes | No"),
        ("Should I delete the runner logs on host-a?\nOptions: Yes | No",
         "Still open: should I delete the runner logs on host-a, not only there but on every host?\nOptions: Yes | No"),
        ("Should I delete the old runner logs?\nOptions: Yes | No",
         "Still open: should I delete the old runner logs, not only on host-a but also on host-b?\nOptions: Yes | No"),
        # Short prompts without explicit prompt targets must not cross PR/branch/environment context or widen PR sets/plans.
        ("PR #10 is green. Should I merge the branch?\nOptions: Yes | No",
         "PR #11 is green. Should I merge the branch?\nOptions: Yes | No"),
        ("The auth branch is stale. Should I delete the branch?\nOptions: Yes | No",
         "The billing branch is stale. Should I delete the branch?\nOptions: Yes | No"),
        ("Staging is full. Should I delete the logs?\nOptions: Yes | No",
         "Production is full. Should I delete the logs?\nOptions: Yes | No"),
        ("PRs #10 and #11 are ready. Should I merge them?\nOptions: Yes | No",
         "PRs #10, #11 and #12 are ready. Should I merge them?\nOptions: Yes | No"),
        ("PR #10 is ready. Should I proceed?\nOptions: Yes | No",
         "PR #10 and PR #11 are ready. Should I proceed?\nOptions: Yes | No"),
        ("PR #10 is ready to deploy to production. Should I merge it?\nOptions: Yes | No",
         "Still open: should I merge PR #10 and deploy to production?\nOptions: Yes | No"),
        ("The staging deploy is ready. Proceed?\nOptions: Yes | No",
         "The staging deploy and production migration are ready. Proceed?\nOptions: Yes | No"),
        ("Ready for staging. Should I deploy it?\nOptions: Yes | No",
         "Ready for staging and production. Should I deploy it?\nOptions: Yes | No"),
        *_CONSENT_PAIRS,
    ]
    for q_a, q_b in pairs:
        rec_a, rec_b = decisions.record(q_a, "chat"), decisions.record(q_b, "chat")
        assert not decisions.same_chat_question(rec_a, rec_b), (q_a, q_b)
    # Same workspace with different subjects must also stay distinct.
    ws_a = decisions.record("Push the rename?\nOptions: Yes, push it | No", "chat") | {"worktree_id": "wt-1", "workspace": "ws-1"}
    ws_b = decisions.record("Push the migration?\nOptions: Yes, push it | No", "chat") | {"worktree_id": "wt-1", "workspace": "ws-1"}
    assert not decisions.same_chat_question(ws_a, ws_b)
    # Different chat windows never supersede each other even with identical wording.
    main_id = decisions.said("Merge #10?\nOptions: Yes, merge it | No")
    l1_id = decisions.said("Merge #10?\nOptions: Yes, merge it | No", chat="chat-1")
    assert {r["id"] for r in decisions.load() if decisions.is_open(r)} == {main_id, l1_id}


def test_short_reminder_with_matching_target_supersedes(env):
    """Short reminders, lead-in ask phrases, status-preamble PRs, and pronoun-to-target expansions supersede cleanly."""
    cases = [
        ("Merge #10?\nOptions: Yes | No", "Still open: ready to merge #10?\nOptions: Proceed | Cancel"),
        ("Ready to merge #10?\nOptions: Yes | No", "Still open: ready to merge #10?\nOptions: Yes | No"),
        ("Should I merge #10?\nOptions: Yes | No", "Still open: want me to merge #10?\nOptions: Yes | No"),
        ("PR #10 is ready. Should I merge it?\nOptions: Yes | No", "Still open: should I merge PR #10?\nOptions: Yes | No"),
        ("Rebased #42.\n\nShould I restart the runner on host-a?\nOptions: Yes | No",
         "Still open: should I restart the runner on host-a?\nOptions: Yes | No"),
        ("Rebased #42.\n\nShould I merge #10?\nOptions: Yes | No",
         "Still open: should I merge #10?\nOptions: Yes | No"),
        ("Tests pass.\n\nDeploy the website?\nOptions: Yes | No",
         "Still open: deploy the website?\nOptions: Yes | No"),
        ("Rebased the branch.\n\nShould I restart the runner?\nOptions: Yes | No",
         "Still open: should I restart the runner?\nOptions: Yes | No"),
        ("The auth branch is rebased. Should I push it?\nOptions: Yes | No",
         "The auth branch is rebased. Still open: should I push it?\nOptions: Yes | No"),
        ("Should I restart the runner on host-a?\nOptions: Yes | No",
         "Still open: do you want me to restart the runner on host-a?\nOptions: Yes | No"),
        ("The agent finished.\n\nShould I restart staging?\nOptions: Yes | No",
         "CI is green.\n\nShould I restart staging?\nOptions: Yes | No"),
        ("The agent finished.\n\nShould I restart staging?\nOptions: Yes | No",
         "Reminder: should I restart staging?\nOptions: Yes | No"),
        ("The agent finished.\n\nShould I restart staging?\nOptions: Yes | No",
         "Still waiting on your call: should I restart staging?\nOptions: Yes | No"),
        ("The agent finished.\n\nWant me to restart staging?\nOptions: Yes | No",
         "CI is green.\n\nShould I restart staging?\nOptions: Yes | No"),
        ("One thing still open: should I dispatch a fix so every verifier gets the safety rule, not only this agent?\nOptions: Yes, fix the verifiers | No",
         "Should I dispatch a fix so every verifier gets the safety rule?\nOptions: Yes, fix the verifiers | No"),
    ]
    for first, second in cases:
        q1 = decisions.said(first)
        q2 = decisions.said(second)
        recs = {r["id"]: r for r in decisions.load()}
        assert recs[q1]["closed"] == "superseded" and recs[q1]["superseded_by"] == q2, (first, second)
        decisions.forget_chat()
    # Reported verifiers pair with fix-pr-lookup seeded in last.json (copy 1 names workspace, copy 2 names only #42).
    (env / "last.json").write_text(json.dumps({
        "rows": [{"name": "fix-pr-lookup", "id": "id-fork", "branch": "fix-pr-lookup", "project": "acme/app", "mr": {"ref": "#42"}}]
    }), encoding="utf-8")
    v1 = decisions.said(
        "Started a fresh agent in `fix-pr-lookup` for #42.\n\n"
        "That safety rule only covers this agent. Should I also dispatch a fix so every verifier gets it?\n"
        "Options: Yes, fix the verifiers | No"
    )
    v2 = decisions.said(
        "Got it, cutting down #42.\n\n"
        "One thing still open: should I dispatch a fix so every verifier gets the safety rule, not only this agent?\n"
        "Options: Yes, fix the verifiers | No"
    )
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[v1]["closed"] == "superseded" and recs[v1]["superseded_by"] == v2


def test_relabelled_options_on_identical_question_supersede_without_chaining_incompatible_queued_answer(env):
    """'Merge #10?' (Yes | No) -> 'Merge #10?' (Merge | Hold) supersedes the open card, without chaining 'Yes' or carrying over mid-turn answers."""
    q1 = decisions.said("Merge #10?\nOptions: Yes | No")
    q1_text = next(r["question"] for r in decisions.load() if r["id"] == q1)
    q2 = decisions.said("Merge #10?\nOptions: Merge | Hold")
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[q1]["closed"] == "superseded" and recs[q1]["superseded_by"] == q2
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q2]
    # A queued reply to q1 ('Yes') must NOT be chained onto q2 whose options changed to 'Merge | Hold'.
    assert decisions.chat_reply_target(f'(Replying to your chat question #1@{q1}: "{q1_text}")\nYes') is None
    # Answering q2 mid-turn suppresses only an exact repeat with identical options, not a different option set.
    started = time.time() - 1.0
    decisions.heard(f'(Replying to your chat question #1@{q2}: "{q1_text}")\nMerge')
    assert decisions.chat_already_answered("Merge #10?\nOptions: Merge | Hold", since=started) is True
    assert decisions.chat_already_answered("Merge #10?\nOptions: Yes | No", since=started) is False


def test_widened_followup_never_supersedes_or_consumes_queued_narrow_answer(env):
    """A follow-up widening scope ('and deploy', '#10 and #11', or 'not only ... but also ...') stays separate and never absorbs a queued narrow 'Yes'."""
    q1 = decisions.said("Merge #10?\nOptions: Yes | No")
    q1_text = next(r["question"] for r in decisions.load() if r["id"] == q1)
    q2 = decisions.said("Still open: merge #10 and deploy to production?\nOptions: Yes | No")
    assert {r["id"] for r in decisions.load() if decisions.is_open(r)} == {q1, q2}
    settled = decisions.heard(f'(Replying to your chat question #1@{q1}: "{q1_text}")\nYes')
    assert settled is not None and settled["id"] == q1
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q2]
    decisions.forget_chat()
    q3 = decisions.said("Should I delete the old runner logs?\nOptions: Yes | No")
    q3_text = next(r["question"] for r in decisions.load() if r["id"] == q3)
    q4 = decisions.said("Still open: should I delete the old runner logs, not only on host-a but also on host-b?\nOptions: Yes | No")
    assert {r["id"] for r in decisions.load() if decisions.is_open(r)} == {q3, q4}
    settled2 = decisions.heard(f'(Replying to your chat question #1@{q3}: "{q3_text}")\nYes')
    assert settled2 is not None and settled2["id"] == q3
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q4]
    decisions.forget_chat()
    q5 = decisions.said("PR #10 is ready to deploy to production. Should I merge it?\nOptions: Yes | No")
    q5_text = next(r["question"] for r in decisions.load() if r["id"] == q5)
    q6 = decisions.said("Still open: should I merge PR #10 and deploy to production?\nOptions: Yes | No")
    assert {r["id"] for r in decisions.load() if decisions.is_open(r)} == {q5, q6}
    settled3 = decisions.heard(f'(Replying to your chat question #1@{q5}: "{q5_text}")\nYes')
    assert settled3 is not None and settled3["id"] == q5
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q6]
    for first_q, wider_q in _CONSENT_PAIRS:
        decisions.forget_chat()
        qa_id = decisions.said(first_q)
        qa_text = next(r["question"] for r in decisions.load() if r["id"] == qa_id)
        qb_id = decisions.said(wider_q)
        assert {r["id"] for r in decisions.load() if decisions.is_open(r)} == {qa_id, qb_id}
        started = time.time() - 1.0
        ans = decisions.heard(f'(Replying to your chat question #1@{qa_id}: "{qa_text}")\nYes')
        assert ans is not None and ans["id"] == qa_id
        assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [qb_id]
        # Answering first_q mid-turn must never suppress wider_q as already_answered.
        assert decisions.chat_already_answered(wider_q, since=started) is False
    # Even when earlier paragraphs differ across a blank line, a queued or mid-turn answer never carries over.
    decisions.forget_chat()
    q_s1 = decisions.said("Staging only.\n\nShould I restart services?\nOptions: Yes | No")
    q_s1_text = next(r["question"] for r in decisions.load() if r["id"] == q_s1)
    q_s2 = decisions.said("Production too.\n\nShould I restart services?\nOptions: Yes | No")
    assert decisions.chat_reply_target(f'(Replying to your chat question #1@{q_s1}: "{q_s1_text}")\nYes') is None
    assert decisions.heard(f'(Replying to your chat question #1@{q_s1}: "{q_s1_text}")\nYes') is None
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q_s2]
    decisions.forget_chat()
    q_m1 = decisions.said("Staging only.\n\nShould I restart services?\nOptions: Yes | No")
    q_m1_text = next(r["question"] for r in decisions.load() if r["id"] == q_m1)
    started_m = time.time() - 1.0
    decisions.heard(f'(Replying to your chat question #1@{q_m1}: "{q_m1_text}")\nYes')
    assert decisions.chat_already_answered("Production too.\n\nShould I restart services?\nOptions: Yes | No", since=started_m) is False


def test_queued_answer_follows_superseded_by_chain_to_open_successor(env):
    """Queued answers follow superseded_by ONLY to an exact repeat (same text, asking paragraph, and options); reworded matches only dedupe open cards."""
    q_exact = "hedwig is at 95% disk. Want me to delete old build caches?\nOptions: Yes | No"
    q1 = decisions.said(q_exact)
    q1_text = next(r["question"] for r in decisions.load() if r["id"] == q1)
    q2 = decisions.said(q_exact)
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[q1]["closed"] == "superseded" and recs[q1]["superseded_by"] == q2
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q2]
    # Queued reply for q1 settles its exact repeat q2.
    settled = decisions.heard(f'(Replying to your chat question #1@{q1}: "{q1_text}")\nYes')
    assert settled is not None and settled["id"] == q2 and settled["answer"] == "Yes"
    assert [r for r in decisions.load() if decisions.is_open(r)] == []
    assert any(ev.get("resolve_record") == q2 and ev.get("answered") == "Yes" for ev in _outbox(env))

    # Reworded repeat supersedes the older open card, but a queued answer to the older card NEVER settles the reworded successor.
    decisions.forget_chat()
    qr1 = decisions.said(
        "That safety rule only covers this agent. Should I also dispatch a fix so every Greenlight verifier gets it?\n"
        "Options: Yes, fix the verifiers | No"
    )
    qr1_text = next(r["question"] for r in decisions.load() if r["id"] == qr1)
    qr2 = decisions.said(
        "One thing still open: should I dispatch a fix so every Greenlight verifier gets the safety rule, not only this agent?\n"
        "Options: Yes, fix the verifiers | No"
    )
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [qr2]
    assert decisions.chat_reply_target(f'(Replying to your chat question #1@{qr1}: "{qr1_text}")\nYes, fix the verifiers') is None
    assert decisions.heard(f'(Replying to your chat question #1@{qr1}: "{qr1_text}")\nYes, fix the verifiers') is None
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [qr2]


def test_four_verification_pairs_mid_turn_through_chat_turn(env, monkeypatch):
    """In real chat.turn() runs, answering any of the 4 verification first questions mid-turn never suppresses the second."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    for first_q, second_q in _CONSENT_PAIRS[:7]:
        decisions.forget_chat()
        q1 = decisions.said(first_q)
        q1_text = next(r["question"] for r in decisions.load() if r["id"] == q1)
        events: list[dict] = []

        def fake_run(cmd, engine, text, norm, *, _q1=q1, _q1_text=q1_text, _second=second_q, **kw):
            decisions.heard(f'(Replying to your chat question #1@{_q1}: "{_q1_text}")\nYes')
            norm.reply = _second
            norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
            return "sid-pair", None

        monkeypatch.setattr(chat, "run", fake_run)
        monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))
        chat.turn("Next check", "claude-haiku-5-5", None)
        assert events[-1]["question_status"] == "saved", (first_q, second_q)
        q2 = events[-1]["question_id"]
        assert q2 and q2 != q1
        assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q2]


def test_markdown_link_regex_is_linear_on_unmatched_brackets():
    """Malformed input with thousands of unmatched '[', unclosed '[a](', or spaces must normalize in linear time without backtracking stalls."""
    t0 = time.monotonic()
    assert not decisions.same_chat_question({"question": "[" * 8000, "options": []}, {"question": "abc", "options": []})
    assert not decisions.same_chat_question({"question": "[a](" * 4000, "options": []}, {"question": "abc", "options": []})
    assert not decisions.same_chat_question({"question": "Merge" + " " * 16000 + "now?", "options": []}, {"question": "abc", "options": []})
    assert time.monotonic() - t0 < 0.2


def test_delivered_ping_emits_resolve_record_once_and_retries_after_outbox_error(env, monkeypatch):
    """retire_delivered_ping + heard() emits resolve_record exactly once (even concurrently) and retries after an outbox error."""
    import concurrent.futures

    rid = decisions.asked("ws-once: keep or drop?\nOptions: Keep | Drop", via="ping", key="ws-once", kind="other")
    msg = '(Replying to your question: "ws-once: keep or drop?")\nKeep'
    assert decisions.deliver(msg) == {"did": "chief", "id": rid}

    # Transient outbox failure during retire_delivered_ping must NOT persist retired=True.
    real_emit = decisions._emit_outbox
    monkeypatch.setattr(decisions, "_emit_outbox", lambda ev: False)
    assert decisions.retire_delivered_ping(msg) is None
    assert not any(ev.get("resolve_record") == rid for ev in _outbox(env))

    # Concurrent callers under recovery must still emit resolve_record exactly once.
    monkeypatch.setattr(decisions, "_emit_outbox", real_emit)
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(decisions.retire_delivered_ping, [msg, msg]))
    assert sorted(r for r in results if r is not None) == [rid]
    before_count = len(decisions.load())
    assert decisions.heard(msg) is None
    assert len(decisions.load()) == before_count
    assert len([ev for ev in _outbox(env) if ev.get("resolve_record") == rid]) == 1


def test_chief_handled_ping_retires_on_failed_turn_too(env, monkeypatch):
    """Once chat.py receives a deliver()-recorded ping answer, outbox retires it even if Chief's turn fails."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    rid = decisions.asked("ws-fail: keep or drop?\nOptions: Keep | Drop", via="ping", key="ws-fail", kind="other")
    msg = '(Replying to your question: "ws-fail: keep or drop?")\nKeep'
    assert decisions.deliver(msg) == {"did": "chief", "id": rid}
    assert not any(ev.get("resolve_record") == rid for ev in _outbox(env))

    def fail_run(cmd, engine, text, norm, **kw):
        return None, "model failed"

    monkeypatch.setattr(chat, "run", fail_run)
    monkeypatch.setattr(chat, "emit", lambda **e: None)
    chat.turn(msg, "claude-haiku-5-5", None)
    assert any(ev.get("resolve_record") == rid and ev.get("answered") == "Keep" for ev in _outbox(env))


def test_answering_ping_retires_across_outbox_and_phone_push(env, monkeypatch):
    """Answering a ping on Mac (tick or Chief) retires it on outbox.jsonl, /v1/questions, and silent phone push."""
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    monkeypatch.setattr(microtick, "enqueue", lambda *a, **kw: False)

    rid = decisions.asked(
        "ws-ci: CI failed on #42. Retry?\nOptions: Retry CI | Leave it",
        via="ping",
        key="@stuck:ws-ci:1",
        kind="agent-stuck",
        extra={
            "shown": ["Retry CI", "Leave it"],
            "acts": [{"id": "fix", "label": "Retry CI", "does": "retrying CI"}, {"id": "leave", "label": "Leave it", "does": "leaving it"}],
        },
    )
    assert [q["id"] for q in phone_answers.questions()] == [rid]

    res = decisions.deliver('(Replying to your question: "ws-ci: CI failed on #42. Retry?")\nRetry CI')
    assert res["did"] == "tick" and res["id"] == rid

    # Outbox carries resolve_record with the actual answer so peer Macs / other windows retire it immediately.
    box = _outbox(env)
    assert any(ev.get("resolve_record") == rid and ev.get("answered") == "Retry CI" for ev in box)

    # Phone API immediately stops listing the answered question.
    assert phone_answers.questions() == []

    # Phone push tick sends a silent "closed" push so paired iPhones retract their delivered notifications.
    sent: list[dict] = []
    devices_doc = {"devices": [{"id": "phone-1", "push": {"token": "a" * 64, "topic": "app.greenlight", "sandbox": True, "told": [rid]}}]}

    class _Ctx:
        def __init__(self, write: bool = False):
            self.write = write
        def __enter__(self):
            return devices_doc
        def __exit__(self, *a):
            return False

    monkeypatch.setattr(phone_push, "settings", lambda: {"key": "/tmp/k", "key_id": "AAAAAAAAAA", "team_id": "BBBBBBBBBB"})
    monkeypatch.setattr(phone_push, "send", lambda cfg, to, payload, collapse, now=None: sent.append(payload))
    phone_push.tick(lambda write=False: _Ctx(write), now=time.time())
    assert len(sent) == 1 and sent[0]["closed"] == [rid]
    assert devices_doc["devices"][0]["push"]["told"] == []


def test_chief_handled_ping_emits_outbox_after_chief_turn_not_before(env, monkeypatch):
    """A ping handled by Chief waits for Chief's turn (heard) before emitting outbox resolve_record so retries still work."""
    rid = decisions.asked("ws-custom: keep or drop?\nOptions: Keep | Drop", via="ping", key="ws-custom", kind="other")
    res = decisions.deliver('(Replying to your question: "ws-custom: keep or drop?")\nKeep')
    assert res == {"did": "chief", "id": rid}
    # Not yet emitted before Chief runs (preserves lose-reply retry).
    assert not any(ev.get("resolve_record") == rid for ev in _outbox(env))
    # Once Chief's turn finishes and calls heard(), outbox broadcasts the retirement.
    assert decisions.heard('(Replying to your question: "ws-custom: keep or drop?")\nKeep') is None
    assert any(ev.get("resolve_record") == rid and ev.get("answered") == "Keep" for ev in _outbox(env))


def test_dismiss_and_forget_chat_broadcast_resolve_record(env):
    """Dismissing a question or clearing chat emits resolve_record on outbox.jsonl so every client retires it."""
    ping_id = decisions.asked("ws-dis: pause?\nOptions: Yes | No", via="ping", key="ws-dis")
    decisions.dismiss("ws-dis: pause?", key="ws-dis", ping=True)
    chat_id = decisions.said("Clear me?\nOptions: Yes | No", chat="chat-2")
    decisions.forget_chat(chat="chat-2")
    box = _outbox(env)
    assert any(ev.get("resolve_record") == ping_id and ev.get("dismissed") is True for ev in box)
    assert any(ev.get("resolve_record") == chat_id and ev.get("chat") == "chat-2" for ev in box)


def test_peer_host_answer_over_ssh_loopback_broadcasts_outbox(git_repo):
    """Answering a question hosted on a peer over real SSH writes resolve_record to the peer's outbox.jsonl."""
    import ssh_loopback

    assert ssh_loopback.sshd_bin(), "needs sshd (openssh-server)"
    with ssh_loopback.Net("alpha", "beta") as net:
        beta = net["beta"]
        beta.config(peers=["alpha"])
        rid = beta.py(
            "import decisions; print(decisions.asked("
            "'ws-peer: retry build?\\nOptions: Retry | Leave it', via='ping', key='@stuck:ws-peer:1', kind='agent-stuck', "
            "extra={'shown': ['Retry', 'Leave it'], 'acts': [{'id': 'fix', 'label': 'Retry', 'does': 'retrying'}, "
            "{'id': 'park', 'label': 'Leave it', 'does': 'parking'}]}))"
        )
        # Enable orchestrator on beta so land() takes the tick path.
        (beta.state / "automations.json").write_text(json.dumps({"orch": {"enabled": True, "kind": "orchestrator", "every": 60}}))
        cmd = (
            'GREENLIGHT_HOME="$HOME"/.greenlight python3 "$HOME"/.claude/skills/greenlight/scripts/decisions.py answer'
        )
        import subprocess
        msg = '(Replying to your question: "ws-peer: retry build?")\nLeave it'
        p = subprocess.run([str(net.ssh), "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", "beta", cmd],
                           input=msg, capture_output=True, text=True, timeout=30, check=True)
        reply = json.loads(p.stdout)
        assert reply["did"] == "tick" and reply["id"] == rid
        peer_outbox = [json.loads(ln) for ln in (beta.state / "outbox.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        assert any(ev.get("resolve_record") == rid and ev.get("answered") == "Leave it" for ev in peer_outbox)
        # Peer's phone API also stops listing it immediately.
        assert json.loads(beta.py("import json, phone_answers; print(json.dumps(phone_answers.questions()))")) == []
