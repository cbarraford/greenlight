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
    """Real Chief example #1: repeating the 'fix the verifiers' question supersedes the earlier open copy."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({
        "fork-pr-lookup": ("github", "cbarraford/greenlight", "#1133", "aaa111", "Fix fork lookup", "main",
                           "id-fork", "fork-pr-lookup", "verified/me"),
    })))
    replies = iter([
        (
            "I've started a fresh `agy` agent in `fork-pr-lookup` to cut [#1133](https://github.com/cbarraford/greenlight/pull/1133) "
            "down to the basic fork lookup.\n\n"
            "That safety rule only covers this agent. Should I also dispatch a fix so every Greenlight verifier gets it?\n"
            "Options: Yes, fix the verifiers | No"
        ),
        (
            "Got it, no recovery. I'd already taken that answer and started a fresh agent cutting down "
            "[#1133](https://github.com/cbarraford/greenlight/pull/1133).\n\n"
            "One thing still open: should I dispatch a fix so every Greenlight verifier gets the `rm -rf` safety rule, not only this agent?\n"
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
    chat.turn("Cut down #1133", "claude-haiku-5-5", None)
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
    """Real Chief example #2: second reply has an unrelated #1145 preamble, then repeats the data-recovery question."""
    q1 = decisions.said(
        "The deleting has stopped. Do you need either of those back?\n"
        "Options: Yes, try to recover | No, I don't need them"
    )
    q2 = decisions.said(
        "OK, leaving `86518e789` unpushed. [#1145](https://github.com/cbarraford/greenlight/pull/1145) waits for the split to merge.\n\n"
        "**The deleted files still need your call**, and it matters more the longer `/srv/data` keeps being written to. "
        "Do you need `rdata-compression` or `root.img` recovered?\n"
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
    """If the user answers a chat question while another turn is in flight, a reply repeating it does not reopen it."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    q1 = decisions.said(
        "Should I also dispatch a fix so every Greenlight verifier gets it?\n"
        "Options: Yes, fix the verifiers | No"
    )

    def fake_run(cmd, engine, text, norm, **kw):
        # User answered q1 on another surface while this turn was running.
        decisions.heard(f'(Replying to your chat question #1@{q1}: "Should I also dispatch a fix so every Greenlight verifier gets it?")\nYes, fix the verifiers')
        norm.reply = (
            "One thing still open: should I dispatch a fix so every Greenlight verifier gets the safety rule?\n"
            "Options: Yes, fix the verifiers | No"
        )
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-2", None

    events: list[dict] = []
    monkeypatch.setattr(chat, "run", fake_run)
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    chat.turn("Other update", "claude-haiku-5-5", None)
    assert events[-1]["question_status"] == "already_answered"
    assert "question_id" not in events[-1]
    assert [r for r in decisions.load() if decisions.is_open(r)] == []


def test_distinct_chat_questions_stay_independently_open(env):
    """Distinct questions (different runs, different PRs, different topics, different windows) never supersede each other."""
    a = decisions.said("First run?\nOptions: yes | no")
    b = decisions.said("Second run?\nOptions: yes | no")
    c = decisions.said("Merge #10?\nOptions: Yes, merge it | No")
    d = decisions.said("Merge #11?\nOptions: Yes, merge it | No")
    e = decisions.said("Should I merge the auth PR?\nOptions: Yes, merge it | No")
    f = decisions.said("Should I merge the billing PR?\nOptions: Yes, merge it | No")
    g = decisions.said("Merge #10?\nOptions: Yes, merge it | No", chat="chat-1")
    open_ids = {r["id"] for r in decisions.load() if decisions.is_open(r)}
    assert open_ids == {a, b, c, d, e, f, g}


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
