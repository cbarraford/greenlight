"""Regression tests for retiring answered questions across surfaces and deduplicating exact-repeat chat questions.

Covers both reported scenarios:
1. One question shown on several surfaces (chat, notifications, inbox, dashboard, other windows, phone, peers)
   and answered/dismissed/cleared on one -> retired everywhere via decisions.jsonl, outbox.jsonl, and phone push.
2. A follow-up Chief reply that repeats a still-pending (or mid-turn answered) chat question verbatim (same prompt,
   asking paragraph, and options after collapsing whitespace) -> supersedes the older open copy instead of leaving
   two open copies under different IDs, while keeping distinct, symbol-differing, and reworded questions separate.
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


_SEPARATE_PAIRS = [
    # Required verification & symbol-preserving regression pairs
    ("fix-auth is stuck. Should I nudge it?\nOptions: Restart agent | No",
     "Still open: fix-billing is stuck. Should I restart the agent?\nOptions: Restart agent | No"),
    ("hedwig and harry are full. Should I clean them?\nOptions: Yes | No",
     "Should I clean hedwig?\nOptions: Yes | No"),
    ("Staging is up but production is down. Should I restart it?\nOptions: Yes | No",
     "Should I restart staging?\nOptions: Yes | No"),
    ("Delete branch fix-auth?\nOptions: Yes | No",
     "Delete branch fix-auth*?\nOptions: Yes | No"),
    ("Delete ~/tmp?\nOptions: Yes | No",
     "Delete /tmp?\nOptions: Yes | No"),
    ("Set timeout to -1?\nOptions: Yes | No",
     "Set timeout to 1?\nOptions: Yes | No"),
    ("Fix the C++ parser?\nOptions: Yes | No",
     "Fix the C parser?\nOptions: Yes | No"),
    # Round-3 verification target-widening & target-swap pairs
    ("hedwig is at 95% disk. Want me to delete old build caches?\nOptions: Yes | No",
     "Every CI host is at 95% disk. Want me to delete old build caches?\nOptions: Yes | No"),
    ("host-a is drained. Should I force wipe old data disks?\nOptions: Yes | No",
     "host-b is drained. Should I force wipe old data disks?\nOptions: Yes | No"),
    ("fix-auth merged. Should I delete your old remote branch?\nOptions: Yes | No",
     "fix-billing merged. Should I delete your old remote branch?\nOptions: Yes | No"),
    ("Service api is wedged. Restart staging?\nOptions: Yes | No",
     "Service db is wedged. Restart staging?\nOptions: Yes | No"),
    # Paragraph-boundary, options-change, and reworded pairs must also stay separate
    ("Staging only. Should I restart?\nOptions: Yes | No",
     "Staging only.\n\nShould I restart?\nOptions: Yes | No"),
    ("Staging only.\n\nShould I restart services?\nOptions: Yes | No",
     "Production too.\n\nShould I restart services?\nOptions: Yes | No"),
    ("Merge #10?\nOptions: Yes | No",
     "Merge #10?\nOptions: Merge | Hold"),
    ("Merge #10?\nOptions: Yes | No",
     "Merge #11?\nOptions: Yes | No"),
    ("First run?\nOptions: yes | no",
     "Second run?\nOptions: yes | no"),
    ("host-a only. Should I restart all services?\nOptions: Yes | No",
     "Reminder: Should I restart all services?\nOptions: Yes | No"),
    ("Should I restart staging?\nOptions: Yes | No",
     "Still open: should I restart staging?\nOptions: Yes | No"),
    ("That safety rule only covers this agent. Should I also dispatch a fix so every verifier gets it?\nOptions: Yes, fix the verifiers | No",
     "One thing still open: should I dispatch a fix so every verifier gets the safety rule, not only this agent?\nOptions: Yes, fix the verifiers | No"),
]


def test_exact_repeat_supersedes_earlier_open_question(env, monkeypatch):
    """Repeating an open chat question verbatim (ignoring whitespace) supersedes the earlier open copy."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    q_text = (
        "Started a fresh agent in `fix-pr-lookup`.\n\n"
        "Should I dispatch a fix so every verifier gets the safety rule?\n"
        "Options: Yes, fix the verifiers | No"
    )
    q_text_spaces = (
        "Started a fresh agent in `fix-pr-lookup`.\n\n"
        "Should I dispatch a fix so every verifier gets  the safety rule?\n"
        "Options: Yes, fix the verifiers | No"
    )
    replies = iter([q_text, q_text_spaces, "Dispatched the verifier safety fix."])

    def fake_run(cmd, engine, text, norm, **kw):
        norm.reply = next(replies)
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-1", None

    events: list[dict] = []
    monkeypatch.setattr(chat, "run", fake_run)
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))

    chat.turn("Cut down #42", "claude-haiku-5-5", None)
    first_id = events[-1]["question_id"]
    other_id = decisions.said("Do you need backup.tar recovered?\nOptions: Yes | No")
    assert first_id and {r["id"] for r in decisions.load() if decisions.is_open(r)} == {other_id, first_id}

    # Answering the other question leaves first_id open; Chief's exact repeat supersedes first_id.
    chat.turn(
        f'(Replying to your chat question #1@{other_id}: "Do you need backup.tar recovered?")\nNo',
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


def test_mid_turn_answered_exact_repeat_is_suppressed_and_reworded_stays_open(env, monkeypatch):
    """Exact mid-turn repeat is suppressed as already_answered; a reworded repeat stays open."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    q_exact = "Should I dispatch a fix so every verifier gets the safety rule?\nOptions: Yes, fix the verifiers | No"
    q_reword = "Reminder: should I dispatch a fix so every verifier gets the safety rule?\nOptions: Yes, fix the verifiers | No"
    q1 = decisions.said(q_exact)
    events: list[dict] = []

    def fake_run_exact(cmd, engine, text, norm, **kw):
        decisions.heard(
            f'(Replying to your chat question #1@{q1}: "Should I dispatch a fix so every verifier gets the safety rule?")\n'
            "Yes, fix the verifiers"
        )
        norm.reply = q_exact
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-2", None

    monkeypatch.setattr(chat, "run", fake_run_exact)
    monkeypatch.setattr(chat, "emit", lambda **e: events.append(e))
    chat.turn("Other update", "claude-haiku-5-5", None)
    assert events[-1]["question_status"] == "already_answered"
    assert "question_id" not in events[-1]
    assert [r for r in decisions.load() if decisions.is_open(r)] == []

    # Reworded follow-up after an answer must stay open and never carry over the prior answer.
    q2 = decisions.said(q_exact)

    def fake_run_reword(cmd, engine, text, norm, **kw):
        decisions.heard(
            f'(Replying to your chat question #1@{q2}: "Should I dispatch a fix so every verifier gets the safety rule?")\n'
            "Yes, fix the verifiers"
        )
        norm.reply = q_reword
        norm.pending_done = {"e": "done", "ok": True, "text": norm.reply}
        return "sid-2b", None

    monkeypatch.setattr(chat, "run", fake_run_reword)
    chat.turn("Reworded follow-up", "claude-haiku-5-5", None)
    assert events[-1]["question_status"] == "saved"
    assert events[-1].get("question_id")
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [events[-1]["question_id"]]


def test_distinct_symbol_and_reworded_pairs_stay_independently_open(env, monkeypatch):
    """Every distinct, target-widening, symbol-differing, and reworded pair stays open and never carries over a queued or mid-turn Yes."""
    monkeypatch.setattr(dash, "board", lambda **kw: ("", dash.BoardAllow({})))
    for first_q, second_q in _SEPARATE_PAIRS:
        rec_a, rec_b = decisions.record(first_q, "chat"), decisions.record(second_q, "chat")
        assert not decisions.same_chat_question(rec_a, rec_b), (first_q, second_q)
        assert not decisions.same_chat_question(rec_b, rec_a), (second_q, first_q)

        # Pending + queued Yes to first_q settles only first_q and leaves second_q open.
        decisions.forget_chat()
        qa_id = decisions.said(first_q)
        qa_text = next(r["question"] for r in decisions.load() if r["id"] == qa_id)
        qb_id = decisions.said(second_q)
        assert {r["id"] for r in decisions.load() if decisions.is_open(r)} == {qa_id, qb_id}, (first_q, second_q)
        started = time.time() - 1.0
        ans = decisions.heard(f'(Replying to your chat question #1@{qa_id}: "{qa_text}")\nYes')
        assert ans is not None and ans["id"] == qa_id
        assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [qb_id]
        # Mid-turn check never suppresses second_q.
        assert decisions.chat_already_answered(second_q, since=started) is False

    # End-to-end chat.turn() mid-turn check on the 11 core verification & symbol pairs.
    for first_q, second_q in _SEPARATE_PAIRS[:11]:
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

    # Different chat windows never supersede each other even with verbatim identical wording.
    decisions.forget_chat()
    main_id = decisions.said("Merge #10?\nOptions: Yes, merge it | No")
    l1_id = decisions.said("Merge #10?\nOptions: Yes, merge it | No", chat="chat-1")
    assert {r["id"] for r in decisions.load() if decisions.is_open(r)} == {main_id, l1_id}


def test_queued_answer_follows_superseded_by_chain_for_exact_repeat_only(env):
    """Queued answer follows superseded_by onto an exact repeat; reworded or option-changed copies stay separate."""
    q_exact = "hedwig is at 95% disk. Want me to delete old build caches?\nOptions: Yes | No"
    q1 = decisions.said(q_exact)
    q1_text = next(r["question"] for r in decisions.load() if r["id"] == q1)
    q2 = decisions.said(q_exact)
    recs = {r["id"]: r for r in decisions.load()}
    assert recs[q1]["closed"] == "superseded" and recs[q1]["superseded_by"] == q2
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [q2]
    settled = decisions.heard(f'(Replying to your chat question #1@{q1}: "{q1_text}")\nYes')
    assert settled is not None and settled["id"] == q2 and settled["answer"] == "Yes"
    assert [r for r in decisions.load() if decisions.is_open(r)] == []
    assert any(ev.get("resolve_record") == q2 and ev.get("answered") == "Yes" for ev in _outbox(env))


def test_same_chat_question_is_linear_on_large_malformed_inputs():
    """Malformed inputs with thousands of brackets, unclosed links, or spaces compare in linear time."""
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
        (beta.state / "automations.json").write_text(json.dumps({"orch": {"enabled": True, "kind": "orchestrator", "schedule": "* * * * *"}}))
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


# (Chief's reply, the question's text as the app keeps and quotes it: StageProtocol.swift's takeCount and body(count:))
_COUNTED = [
    ("[count: 12 open PRs]\nOptions: Review them | Later\n[hexes:]", "12 open PRs"),
    ("Options: Review them | Later\n[count: 12 open PRs]\n[hexes:]", "12 open PRs"),
    ("[count: 1,204 tests]\nOptions: Run | Skip", "1,204 tests"),
    ("[count: 3 spaces need you]\nWant me to open the first?\nOptions: Yes | Later\n[hexes: a]", "Want me to open the first?"),
    ("Run it?\n```\n[count: 3 left]\n```\nOptions: Yes | No", "Run it?\n```\n[count: 3 left]\n```"),
    ("[count: 12 open PRs]\nOptions: Review | Later\n[screen]\nTwo are red.", "Two are red."),
    ("Which one?\n[screen]\n[count: 2 red]\nBoth on CI.\nOptions: a | b", "2 red\nBoth on CI.\n\nWhich one?"),
    ("[count: 12 open PRs]\n[screen]\nOptions: Review | Later", "12 open PRs"),
    ("[count: 1,204 tests]\nOptions: Run | Skip\n[screen]\nTwo failed.\n```stage\n{}\n```", "Two failed."),
    ("[count: 1,204 tests]\nOptions: Run | Skip\n[screen]\nTwo failed.\n```stage\n{", "1,204 tests\n\nTwo failed."),
    ("Run it?\nOptions: Yes | No\n[count: 12", "Run it?"),
    ("Run it?\nOptions: Yes | No\n[hexes: a]\n[count: 3 left]\n[chat: reset]", "Run it?"),
]


@pytest.mark.parametrize(("reply", "shown"), _COUNTED)
def test_a_counted_question_is_recorded_as_the_app_quotes_it(env, reply, shown):
    """The count's marker isn't in the text the app quotes back, so it can't be in the record: the answer must settle and retire it."""
    first = decisions.asked(chat.asked_question(reply), via="chat", infer_ws=False)
    rid = decisions.asked(chat.asked_question(reply), via="chat", infer_ws=False)
    assert [r["id"] for r in decisions.load() if decisions.is_open(r)] == [rid], "the repeat supersedes the first"
    heard = decisions.heard(f'(Replying to your chat question #1@{rid}: "{shown}")\nGo on')
    assert heard and heard["id"] == rid and heard["answer"] == "Go on"
    assert first != rid and any(e.get("resolve_record") == rid and e.get("answered") == "Go on" for e in _outbox(env))


def test_a_reply_that_is_only_a_count_asks_nothing():
    assert chat.asked_question("[count: 12 open PRs]\n[hexes:]") is None


@pytest.mark.parametrize("after", ["\n", "\n[hexes: a]", "\n[screen]\nTwo are red."])
def test_a_cut_count_with_a_line_after_it_hides_the_options_as_in_the_app(after):
    assert decisions.split_options(chat.asked_question("Run it.\nOptions: Yes | No\n[count: 12" + after) or "")[1] == []


@pytest.mark.parametrize("tail", [" " * 50_000 + "[hexes:]", " " * 50_000 + "[count: 2]", "```stage\n" + "stage " * 20_000, "[open: x]\n" * 200 + "[count: 2]"])
def test_a_counted_reply_with_a_long_run_at_its_end_is_read_quickly(tail):
    started = time.perf_counter()
    assert chat.asked_question("[count: 2]\nReview?\nOptions: Yes | No\n" + tail) == "Review?\nOptions: Yes | No"
    assert chat.asked_question("[open: x]\n" * 200 + "Go?") is not None
    assert time.perf_counter() - started < 5
