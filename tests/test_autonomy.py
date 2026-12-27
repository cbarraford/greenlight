"""Tests for scripts/autonomy.py: confidence-gated autonomy, tiers, calibration, graduation, undo, and anti-slop gate."""
import concurrent.futures
import contextlib
import io
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

import autonomy
import decisions
import greenlight
from conftest import SCRIPTS

SCRIPT = SCRIPTS / "autonomy.py"
KD = "\nOptions: mark ready | keep draft"


class FakeDecide(types.SimpleNamespace):
    def choice(self, state, question, options, *, context=""):
        assert isinstance(state, str), f"decide.choice state must be JSON-serializable str, got {type(state)}"
        self.seen = state
        if self.boom:
            raise RuntimeError("network down")
        return {
            "choice": options[self.i],
            "index": self.i,
            "probs": {o: (self.p if j == self.i else 1 - self.p) for j, o in enumerate(options)},
            "confidence": self.p,
            "provider": self.provider,
        }

    def score(self, state, rubric, *, context=""):
        assert isinstance(state, str), f"decide.score state must be JSON-serializable str, got {type(state)}"
        self.scored_text = state
        self.scored_rubric = rubric
        return {"score": self.s, "provider": self.provider}


@pytest.fixture()
def autonomy_env(gl_home, monkeypatch):
    monkeypatch.setattr(autonomy, "decide", None)
    monkeypatch.setattr(autonomy, "MEMORY", gl_home / "MEMORY.md")
    return gl_home


def _reset(home: Path):
    for f in ("decisions.jsonl", "autonomy.jsonl", "autonomy.json", "outbox.jsonl", "pinged.json"):
        (home / f).unlink(missing_ok=True)


def _past(kind, answer, options, n, ago=3600, via="ping"):
    """Record n answered decisions of this kind, as the app would have left them."""
    now = time.time()
    with decisions.book() as recs:
        for i in range(n):
            r = decisions.record(f"{kind} question {i}?\nOptions: {' | '.join(options)}", via, kind=kind)
            r["ts"] = int(now - ago)
            r["id"] += f"-{kind}-{i}-{len(recs)}"
            decisions.settle(r, answer, "inbox")
            recs.append(r)


def _outbox(home: Path):
    f = home / "outbox.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []


def _cli(*args, stdin=""):
    return subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True, text=True, env=dict(os.environ))


def test_risk_classification():
    # risk: only inert answers are low; actions need confirmation; human gates are high
    assert [autonomy.risk(o) for o in ("keep draft", "keep workspace")] == ["low"] * 2
    assert [
        autonomy.risk(o)
        for o in ("no", "not yet", "keep holding", "mark ready", "set 3.22", "nudge it", "keep the branch and delete workspace")
    ] == ["medium"] * 7
    assert autonomy.risk("keep draft and merge") == "high"
    assert [autonomy.risk(o) for o in ("merge", "merge anyway", "deployed, sign off all", "approve")] == ["high"] * 4
    assert [autonomy.risk(o) for o in ("delete", "delete all 3", "close it")] == ["medium"] * 3


def test_propose_history_tiers_and_human_gates(autonomy_env):
    # an unknown kind, or no options: no proposal
    assert autonomy.propose("review-request", "x?" + KD) is None
    assert autonomy.propose("keep-draft", "no options") is None

    # no history, no model: a coin flip, so it's asked (tier 3)
    p = autonomy.propose("keep-draft", "feat-9 is a draft. Ready?" + KD)
    assert (p["tier"], p["prob"], p["count"], p["provider"]) == (3, 0.5, 0, "history"), p

    # one past answer: likely, preselected (tier 2) with the count the badge shows
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 1)
    p = autonomy.propose("keep-draft", "feat-9 is a draft. Ready?" + KD)
    assert (p["tier"], p["choice"], p["index"], p["count"], p["agree"]) == (2, "keep draft", 1, 1, 1), p

    # 20 the same way: 95%+ sure, but the kind isn't opted in, so still only preselected
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 19)
    p = autonomy.propose("keep-draft", "feat-9 is a draft. Ready?" + KD)
    assert p["prob"] >= 0.95 and p["tier"] == 2 and "opted in" in p["why"], p

    # opted in: answered for you (tier 1)
    autonomy.save_settings(autonomy.settings() | {"auto": ["keep-draft"]})
    assert autonomy.propose("keep-draft", "feat-9 is a draft. Ready?" + KD)["tier"] == 1

    # a past option that matches by its first word counts ("delete" ~ "delete all 3")
    _past("delete-workspace", "delete", ["delete", "keep"], 3)
    p = autonomy.propose("delete-workspace", "3 finished. Delete them?\nOptions: delete all 3 | keep")
    assert (p["choice"], p["agree"], p["count"]) == ("delete all 3", 3, 3), p

    # a human gate never goes past tier 3, however unanimous: signoff's "deployed", merge-held's "merge"
    _past("signoff", "deployed", ["deployed", "not yet"], 30)
    _past("merge-held", "merge", ["merge", "hold"], 30)
    autonomy.save_settings(autonomy.settings() | {"auto": ["keep-draft", "signoff", "merge-held"]})
    for kind, opts in (("signoff", "deployed | not yet"), ("merge-held", "merge | hold")):
        p = autonomy.propose(kind, f"x?\nOptions: {opts}")
        assert p["tier"] == 3 and p["risk"] == "high" and p["prob"] > 0.95, p

    # Even generic labels cannot preselect a human-gated action.
    _past("merge-held", "Yes", ["Yes", "Later"], 30)
    assert autonomy.propose("merge-held", "Merge this held PR?\nOptions: Yes | Later")["tier"] == 3

    # ...and a delete is never answered for you, only preselected
    _past("delete-workspace", "delete", ["delete", "keep"], 30)
    autonomy.save_settings(autonomy.settings() | {"auto": ["delete-workspace"]})
    p = autonomy.propose("delete-workspace", "done. Delete it?\nOptions: delete | keep")
    assert (p["tier"], p["risk"]) == (2, "medium"), p
    assert autonomy.propose("keep-draft", "Ready?\nOptions: mark ready | keep draft and merge")["tier"] == 3

    # signoff and merge-held can't be opted in at all
    autonomy.save_settings({"auto": [], "gate": 0.35})
    assert _cli("set", "--auto", "signoff", "on").returncode != 0 and autonomy.settings()["auto"] == []
    assert _cli("set", "--auto", "keep-draft", "on").returncode == 0 and autonomy.settings()["auto"] == ["keep-draft"]
    assert _cli("set", "--auto", "merge-held", "on").returncode != 0
    assert [k["eligible"] for k in autonomy.report()["kinds"] if k["kind"] in autonomy.GATES] == [False, False]


def test_propose_with_system_one_and_fallbacks(autonomy_env, monkeypatch):
    autonomy.MEMORY.write_text("- [Milestones](m.md) — milestone: always the next release train, never a hotfix one\n")
    _past("milestone", "3.23", ["3.23", "hotfix"], 2)
    fake = FakeDecide(i=0, p=0.99, provider="jev", boom=False, s=1.0)
    monkeypatch.setattr(autonomy, "decide", fake)
    p = autonomy.propose("milestone", "fix-1 has no milestone.\nOptions: 3.23 | hotfix")
    assert p["provider"] == "jev" and p["choice"] == "3.23" and abs(p["prob"] - (4 * 0.99 + 3) / 8) < 1e-3, p
    assert "3.23" in fake.seen and "release train" in fake.seen, fake.seen

    # the unconfigured local fallback is a guess by design: ignored. A failing decide: history alone
    for bad_fake in (FakeDecide(i=1, p=0.99, provider="local", boom=False, s=1.0), FakeDecide(i=0, p=0.99, provider="jev", boom=True, s=1.0)):
        monkeypatch.setattr(autonomy, "decide", bad_fake)
        with contextlib.redirect_stderr(io.StringIO()):
            p = autonomy.propose("milestone", "fix-1 has no milestone.\nOptions: 3.23 | hotfix")
        assert (p["provider"], p["choice"], p["prob"]) == ("history", "3.23", 0.75), p


def test_ping_tier1_auto_and_undo_atomicity(autonomy_env, monkeypatch):
    home = autonomy_env
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 25)
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        res = greenlight.ping("feat-9 (!9): still a draft. Mark it ready?" + KD, "feat-9", kind="keep-draft")
    assert res["auto"] == "keep draft" and out.getvalue().startswith("auto: keep draft") and f"autonomy.py undo {res['id']}" in out.getvalue(), out.getvalue()
    [ev] = _outbox(home)
    assert ev["auto"]["id"] == res["id"] and ev["auto"]["choice"] == "keep draft" and ev["key"] == "feat-9" and ev["text"].endswith(KD), ev
    rec = decisions.load()[-1]
    assert (rec["answer"], rec["answer_via"], rec["choice"], rec["proposal"]["tier"]) == ("keep draft", "auto", 1, 1), rec
    [a] = autonomy.audit_log()
    assert (a["act"], a["record"], a["choice"], a["kind"]) == ("auto", rec["id"], "keep draft", "keep-draft"), a
    assert "feat-9" not in greenlight.pinged()
    assert autonomy.tally("keep-draft", ["mark ready", "keep draft"], decisions.load()) == ([0, 25], 25)
    assert "keep-draft" not in decisions.calibrate()

    # repeated scans do not add auto answers, records, or notifications for the same question
    with contextlib.redirect_stdout(io.StringIO()):
        assert greenlight.ping("feat-9 (!9): still a draft. Mark it ready?" + KD, "feat-9", kind="keep-draft") is None
    assert len(_outbox(home)) == 1 and len(autonomy.audit_log()) == 1 and len(decisions.load()) == 26

    # undo: marked undone, counted a miss, and the question goes to the user again (no auto, no preselect)
    original_ping = greenlight.ping
    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "ping", lambda *a, **kw: (_ for _ in ()).throw(OSError("outbox unavailable")))
        with pytest.raises(OSError, match="outbox unavailable"):
            autonomy.undo(res["id"])
    assert not autonomy.audit_log()[0].get("undone")

    before = len(_outbox(home))
    with monkeypatch.context() as mp:
        mp.setattr(decisions, "asked", lambda *a, **kw: (_ for _ in ()).throw(OSError("decision record unavailable")))
        with pytest.raises(OSError, match="decision record unavailable"):
            autonomy.undo(res["id"])
    assert len(_outbox(home)) == before and not autonomy.audit_log()[0].get("undone")

    def ping_with_concurrent_audit(*args, **kw):
        result = original_ping(*args, **kw)
        autonomy.audit({"act": "held", "kind": "watch", "text": "another process wrote this while Undo reasked"})
        return result

    with monkeypatch.context() as mp, contextlib.redirect_stdout(io.StringIO()):
        mp.setattr(greenlight, "ping", ping_with_concurrent_audit)
        autonomy.undo(res["id"])
    assert autonomy.audit_log()[0]["undone"]
    assert autonomy.audit_log()[-1]["act"] == "held"  # Undo preserved a concurrent audit append
    assert "keep-draft" not in decisions.calibrate()
    again = _outbox(home)[-1]
    assert "auto" not in again and "suggest" not in again and again["text"].startswith("Undo: greenlight answered 'keep draft'") and again["text"].endswith(KD), again
    assert decisions.load()[-1]["answer"] is None and f"@undo:{res['id']}" in greenlight.pinged()
    assert autonomy.tally("keep-draft", ["mark ready", "keep draft"], decisions.load())[0] == [0, 25]

    question = decisions.split_options(again["text"])[0]
    decisions.heard(f'(Replying to your question: "{question}")\nkeep draft')
    assert decisions.calibrate()["keep-draft"]["bands"]["auto"] == {"n": 1, "right": 1, "acc": 1.0}
    assert decisions.calibrate()["keep-draft"]["outcome_bands"]["auto"] == {"outcome_n": 0, "outcome_good": 0, "outcome_rate": None}
    assert _cli("undo", "nope").returncode != 0

    # a grouped (@) ping answered for you asks again on undo, though its key was pinged within the flap window
    assert autonomy.propose("keep-draft", "x?" + KD)["tier"] == 1
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 20)
    with contextlib.redirect_stdout(io.StringIO()):
        res = greenlight.ping("4 drafts still drafts. Ready?" + KD, "@drafts-2", kind="keep-draft")
        assert res and res.get("auto"), res
        autonomy.undo(res["id"])
    assert _outbox(home)[-1]["key"] == f"@undo:{res['id']}" and _outbox(home)[-1]["text"].startswith("Undo:"), _outbox(home)[-1]

    # Re-asking an old auto answer must not supersede a newer question about that workspace.
    _reset(home)
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 25)
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    with contextlib.redirect_stdout(io.StringIO()):
        old_auto = greenlight.ping("Original draft question?" + KD, "feat-9", kind="keep-draft")
        greenlight.ping("A newer review question?\nOptions: review | later", "feat-9", kind="review-request")
        autonomy.undo(old_auto["id"])
    assert any(r["question"] == "A newer review question?" and decisions.is_open(r) for r in decisions.load())
    assert _outbox(home)[-1]["key"] == f"@undo:{old_auto['id']}"
    greenlight.close_stale([])
    assert f"@undo:{old_auto['id']}" not in greenlight.pinged()
    assert any(r["key"] == f"@undo:{old_auto['id']}" and r["closed"] == "resolved: workspaces no longer waiting on you" for r in decisions.load())


def test_failed_writes_race_and_commit_rollback(autonomy_env, monkeypatch):
    home = autonomy_env
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 25)
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})

    with monkeypatch.context() as mp, contextlib.redirect_stdout(io.StringIO()):
        mp.setattr(decisions, "asked", lambda *a, **kw: (_ for _ in ()).throw(OSError("decision record unavailable")))
        with pytest.raises(OSError, match="decision record unavailable"):
            greenlight.ping("write failed?" + KD, "@write-failed", kind="keep-draft")
    assert not _outbox(home) and not autonomy.audit_log()

    _reset(home)
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 25)
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    with monkeypatch.context() as mp, contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        mp.setattr(autonomy, "audit", lambda *a, **kw: (_ for _ in ()).throw(OSError("audit unavailable")))
        greenlight.ping("audit failed?" + KD, "@audit-failed", kind="keep-draft")
    assert "auto" not in _outbox(home)[-1] and decisions.load()[-1]["answer"] is None

    _reset(home)
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 25)
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    with monkeypatch.context() as mp:
        mp.setattr(greenlight, "outbox", lambda *a, **kw: (_ for _ in ()).throw(OSError("outbox unavailable")))
        with pytest.raises(OSError, match="outbox unavailable"):
            greenlight.ping("outbox failed?" + KD, "@outbox-failed", kind="keep-draft")
    saved = autonomy.audit_log()[0]
    assert decisions.load()[-1]["answer_via"] == "auto" and _outbox(home) == []
    with contextlib.redirect_stdout(io.StringIO()):
        recovered = greenlight.ping("outbox failed?" + KD, "@outbox-failed", kind="keep-draft")
    assert recovered["id"] == saved["id"] and len(autonomy.audit_log()) == 1 and len(_outbox(home)) == 1

    # Two scan processes racing for one question still make one auto decision.
    _reset(home)
    _past("keep-draft", "keep draft", ["mark ready", "keep draft"], 25)
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool, contextlib.redirect_stdout(io.StringIO()):
        results = list(pool.map(lambda _: greenlight.ping("race?" + KD, "@race", kind="keep-draft"), range(2)))
    assert sum(bool(r and r.get("auto")) for r in results) == 1 and len(autonomy.audit_log()) == 1 and len(_outbox(home)) == 1

    # A decision commit that fails after audit creation leaves no reported auto answer.
    _reset(home)
    rid = decisions.asked("Failed commit?" + KD, kind="keep-draft")
    original_book = decisions.book

    @contextlib.contextmanager
    def fail_commit():
        with original_book() as recs:
            yield recs
            raise OSError("decision commit unavailable")

    with monkeypatch.context() as mp:
        mp.setattr(decisions, "book", fail_commit)
        with pytest.raises(OSError, match="decision commit unavailable"):
            autonomy.act(rid, {"kind": "keep-draft", "choice": "keep draft", "prob": 0.99, "provider": "history"}, "Failed commit?" + KD)
    assert decisions.load()[-1]["answer"] is None and autonomy.audit_log()[-1]["cancelled"]
    assert autonomy.report()["recent"] == []


def test_ping_tier2_preselect_and_unknown_kind(autonomy_env):
    home = autonomy_env
    _past("agent-stuck", "nudge it", ["nudge it", "stop it"], 3)
    greenlight.ping("fix-2: agent idle 3h.\nOptions: nudge it | stop it", "fix-2", kind="agent-stuck")
    ev = _outbox(home)[-1]
    assert ev["suggest"] == {"choice": "nudge it", "index": 0, "prob": 0.8, "count": 3, "agree": 3}, ev
    assert decisions.load()[-1]["proposal"]["tier"] == 2 and decisions.load()[-1]["answer"] is None

    greenlight.ping("mr-7: review?\nOptions: agent review | skip", "mr-7", kind="review-request")
    assert "suggest" not in _outbox(home)[-1] and "proposal" not in decisions.load()[-1]


def test_calibration_band_cap_and_graduation(autonomy_env):
    home = autonomy_env
    autonomy.save_settings({"auto": ["milestone"], "gate": 0.35})
    _past("milestone", "3.23", ["3.23", "later"], 100)
    with decisions.book() as recs:
        for i in range(6):  # six 0.97-sure milestone proposals, three of them wrong
            r = decisions.record(f"old milestone {i}?\nOptions: 3.23 | later", "ping", kind="milestone")
            r["id"] += f"-m{i}"
            r["proposal"] = {"choice": "3.23", "index": 0, "prob": 0.97, "tier": 1, "provider": "history"}
            decisions.settle(r, "3.23" if i % 2 else "later", "inbox")
            recs.append(r)
    cal = decisions.calibrate()["milestone"]
    assert (cal["n"], cal["right"], cal["bands"]["auto"]["acc"]) == (6, 3, 0.5), cal
    p = autonomy.propose("milestone", "fix-3 has no milestone.\nOptions: 3.23 | later")
    assert p["tier"] == 3 and p["prob"] == 0.5 and "capped" in p["why"], p
    r = _cli("calibrate")
    assert r.returncode == 0 and "milestone" in r.stdout and "auto 3/6" in r.stdout, r
    assert "milestone" in subprocess.run([sys.executable, str(SCRIPTS / "decisions.py"), "calibrate"], capture_output=True, text=True).stdout

    # graduation: ten sure proposals, all right, for a kind not opted in
    _reset(home)
    with decisions.book() as recs:
        for i in range(10):
            r = decisions.record(f"keep it a draft {i}?" + KD, "ping", kind="keep-draft")
            r["id"] += f"-g{i}"
            r["proposal"] = {"choice": "keep draft", "index": 1, "prob": 0.96, "tier": 2, "provider": "jev"}
            decisions.settle(r, "keep draft", "inbox")
            recs.append(r)
    assert [c["kind"] for c in autonomy.candidates()] == ["keep-draft"]
    autonomy.save_settings({"auto": ["keep-draft"], "gate": 0.35})
    assert autonomy.candidates() == []
    s = json.loads(_cli("settings", "--json").stdout)
    assert s["auto"] == ["keep-draft"] and [k for k in s["kinds"] if k["kind"] == "keep-draft"][0]["acc"] == 1.0, s


def test_anti_slop_gate_and_proactive_pings(autonomy_env, monkeypatch):
    home = autonomy_env
    now = time.time()
    assert autonomy.gate("check-in", now=now)["ok"] and autonomy.gate("check-in", now=now)["score"] == 0.5
    with decisions.book() as recs:
        for i in range(3):
            r = decisions.record(f"Work on fix-{i} next?\nOptions: fix-{i} | later", "chat", kind="check-in")
            r["id"] += f"-c{i}"
            r["closed"] = "dismissed" if i else "superseded"
            recs.append(r)
    g = autonomy.gate("check-in", now=now)
    assert not g["ok"] and g["dismissed"] > 2.9 and g["score"] == 0.2, g

    with monkeypatch.context() as mp:
        mp.setattr(autonomy, "decide", FakeDecide(i=0, p=0.5, provider="haiku", boom=False, s=1.0))
        assert not autonomy.gate("check-in", "a very appealing check-in", now=now)["ok"]
    assert autonomy.gate("check-in", now=now + 28 * 86400)["ok"]  # four weeks on, three dismissals weigh 0.75
    assert autonomy.gate("watch", now=now)["ok"]  # another kind's history isn't this one's
    _past("check-in", "fix-1", ["fix-1", "later"], 3, ago=0, via="chat")
    assert autonomy.gate("check-in", now=now)["ok"]

    # one still waiting halves it; an unanswered one a day old counts as ignored
    with decisions.book() as recs:
        r = decisions.record("Work on fix-9 next?\nOptions: fix-9 | later", "chat", kind="watch")
        r["id"] += "-w"
        recs.append(r)
    assert autonomy.gate("watch", now=now)["waiting"] == 1 and autonomy.gate("watch", now=now)["score"] == 0.25
    g = autonomy.gate("watch", now=now + 2 * 86400)
    assert (g["waiting"], g["dismissed"] > 0.9) == (0, True), g

    # the model's read of the text counts half, when there's text and a real provider
    with monkeypatch.context() as mp:
        mp.setattr(autonomy, "decide", FakeDecide(i=0, p=0.5, provider="haiku", boom=False, s=0.0))
        assert autonomy.gate("watch", "status recap, nothing new", now=now)["score"] == 0.125
        mp.setattr(autonomy, "decide", FakeDecide(i=0, p=0.5, provider="local", boom=False, s=0.0))
        assert autonomy.gate("watch", "status recap", now=now)["score"] == 0.25

    # the gate's threshold is the user's: 0 lets everything through
    autonomy.save_settings({"auto": [], "gate": 0.0})
    assert autonomy.gate("check-in", now=now)["ok"]
    autonomy.save_settings({"auto": [], "gate": 0.35})
    r = _cli("gate", "--kind", "watch")
    assert r.returncode == 1 and json.loads(r.stdout)["ok"] is False, r

    # greenlight.py ping --proactive (or a check-in/watch kind): held when the gate says so, nothing sent, logged
    _reset(home)
    first = greenlight.ping("An optional idea?\nOptions: yes | no", "@generic-1", proactive=True)
    assert first and decisions.load()[-1]["kind"] == "proactive"
    decisions.dismiss("An optional idea?", "@generic-1")
    assert greenlight.ping("Another optional idea?\nOptions: yes | no", "@generic-2", proactive=True)["held"]
    events = _outbox(home)  # 1 original ping + 1 dismissed resolve_record (second proactive ping stays held)
    assert len(events) == 2 and len([e for e in events if "text" in e]) == 1 and events[1].get("dismissed") is True and events[1].get("resolve_record")

    _reset(home)
    with decisions.book() as recs:
        for i in range(4):
            r = decisions.record(f"idea {i}\nOptions: do it | no", "ping", kind="check-in")
            r["id"] += f"-p{i}"
            r["closed"] = "dismissed"
            recs.append(r)
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert greenlight.ping("You could tidy fix-1's commits.\nOptions: do it | no", "@tidy", kind="check-in")["held"]
    assert out.getvalue().startswith("held: check-in") and _outbox(home) == [] and len(decisions.load()) == 4
    assert autonomy.audit_log()[-1]["act"] == "held"
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "greenlight.py"), "ping", "--proactive", "--kind", "watch", "--key", "@idea", "Maybe look at fix-2?\nOptions: ok | no"],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and len(_outbox(home)) == 1, (r, _outbox(home))

    # a lifecycle question is never gated, however often its kind was dismissed
    with decisions.book() as recs:
        for i in range(5):
            r = decisions.record(f"merge {i}?\nOptions: merge | hold", "ping", kind="merge-held")
            r["id"] += f"-h{i}"
            r["closed"] = "dismissed"
            recs.append(r)
    greenlight.ping("fix-1: held. Merge?\nOptions: merge | hold", "fix-1", kind="merge-held")
    assert _outbox(home)[-1]["text"].startswith("fix-1: held")


def test_dismiss_turn_kind_and_clear_all(autonomy_env, monkeypatch):
    home = autonomy_env
    greenlight.ping("fix-4: draft. Ready?" + KD, "fix-4", kind="keep-draft")
    r = subprocess.run(
        [sys.executable, str(SCRIPTS / "decisions.py"), "dismiss"],
        input=json.dumps({"text": "fix-4: draft. Ready?", "key": "fix-4", "ping": True}),
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0 and decisions.load()[-1]["closed"] == "dismissed" and decisions.load()[-1]["answer"] is None, (r, decisions.load())
    assert decisions.turn_kind("(Greenlight's idle check-in, not typed by the user: …)") == "check-in"
    assert decisions.turn_kind("(Greenlight's watch, not typed by the user: these…)") == "watch"
    assert decisions.turn_kind("what's next?") is None
    decisions.said("Work on fix-5 next.\nOptions: fix-5 | later", kind="check-in")
    assert decisions.load()[-1]["kind"] == "check-in" and decisions.load()[-1]["via"] == "chat"
    assert decisions.dismiss("Work on fix-5 next.", ping=False)["closed"] == "dismissed"
    assert decisions.dismiss("nothing like it", "k") is None

    # Clear all: a list, closed as "cleared", which the gate doesn't hold against the kind
    _reset(home)
    with decisions.book() as recs:
        for i in range(4):
            r = decisions.record(f"idea {i}?\nOptions: do it | no", "ping", key=f"@c{i}", kind="check-in")
            r["id"] += f"-c{i}"
            recs.append(r)
    monkeypatch.setattr(sys, "argv", ["decisions.py", "dismiss"])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps([{"text": f"idea {i}?", "key": f"@c{i}", "reason": "cleared"} for i in range(4)])))
    decisions.main()
    assert [x["closed"] for x in decisions.load()] == ["cleared"] * 4, decisions.load()
    assert not greenlight.ping("You could tidy fix-1's commits.\nOptions: do it | no", "@tidy", kind="check-in").get("held")


def test_autonomy_cli_corrupt_log_and_key_flag(autonomy_env, monkeypatch, capsys):
    from unittest import mock

    def run(*args):
        monkeypatch.setattr(sys, "argv", ["autonomy.py", *args])
        autonomy.main()
        return capsys.readouterr().out

    # settings (text + json)
    assert "auto answers:" in run("settings")
    s_json = json.loads(run("settings", "--json"))
    assert "auto" in s_json and "gate" in s_json

    # set --auto + --gate + human gate rejection
    set_out = json.loads(run("set", "--auto", "delete-workspace", "on", "--gate", "0.8"))
    assert "delete-workspace" in set_out["auto"] and set_out["gate"] == 0.8
    set_off = json.loads(run("set", "--auto", "delete-workspace", "off"))
    assert "delete-workspace" not in set_off["auto"]
    with pytest.raises(SystemExit):
        run("set", "--auto", "signoff", "on")

    # propose & gate (including --key flag consumed without corrupting prompt text)
    seen_texts = []
    def fake_propose(kind, text):
        seen_texts.append((kind, text))
        return {"choice": "keep", "prob": 0.9}

    with mock.patch.object(autonomy, "propose", side_effect=fake_propose):
        assert json.loads(run("propose", "--kind", "delete-workspace", "--key", "ws-1", "Delete?"))["choice"] == "keep"
    assert seen_texts == [("delete-workspace", "Delete?")]
    with mock.patch.object(autonomy, "gate", return_value={"ok": True, "score": 0.9}):
        with pytest.raises(SystemExit) as ex:
            run("gate", "--kind", "watch", "Ask?")
        assert ex.value.code == 0

    # calibrate (text + json)
    cal = {"delete-workspace": {"n": 10, "right": 9, "acc": 0.9, "bands": {"0.9+": {"n": 10, "right": 9}}}}
    with (
        mock.patch.object(autonomy, "calibrate", return_value=cal),
        mock.patch.object(autonomy, "candidates", return_value=[{"kind": "delete-workspace", "right": 9, "n": 10}]),
    ):
        assert "graduate? delete-workspace" in run("calibrate")
        assert json.loads(run("calibrate", "--json"))["kinds"]["delete-workspace"]["right"] == 9

    # BUG-CORE-8: audit_log tolerates blank and corrupt JSON lines
    (autonomy_env / "autonomy.jsonl").write_text(
        "\n"
        + json.dumps({"id": "a1", "ts": 1700000000, "act": "auto", "kind": "delete-workspace", "choice": "keep", "prob": 0.92, "text": "Keep?"}) + "\n"
        + "{corrupt json line\n"
        + "   \n"
        + json.dumps({"id": "a2", "ts": 1700000001, "act": "held", "kind": "watch", "score": 0.3, "threshold": 0.7, "text": "Held?"}) + "\n"
    )
    log_txt = run("log")
    assert "auto delete-workspace: keep" in log_txt and "held watch: score 0.3" in log_txt
    assert len(json.loads(run("log", "--json"))) == 2

    with mock.patch.object(autonomy, "undo", return_value={"ok": True, "id": "a1"}):
        assert json.loads(run("undo", "a1"))["ok"] is True
    with pytest.raises(SystemExit):
        run("undo")


def _bar_set(*args):
    r = _cli("set", "--written-bar", *args)
    return r.returncode, (json.loads(r.stdout)["written_bar"] if r.returncode == 0 else r.stderr)


def test_set_written_bar_adds_replaces_and_removes_entries(autonomy_env):
    assert autonomy.settings()["written_bar"] == []
    assert _bar_set("0.8") == (0, [{"min": 0.8}])
    # a narrower scope goes before the entry that covers it, so asks.bar (first match) can reach it; kinds are slugged and sorted
    rc, bars = _bar_set("0.7", "--repo", "octo/app", "--kinds", "ci_green,agent-waiting", "--answers", "verify,tell")
    assert rc == 0 and bars == [{"repo": "octo/app", "kinds": ["agent-waiting", "ci-green"], "answers": ["tell", "verify"], "min": 0.7}, {"min": 0.8}]
    # the same scope written another way replaces it in place
    rc, bars = _bar_set("0.75", "--repo", "octo/app", "--kinds", "agent-waiting, ci-green", "--answers", "tell,verify")
    assert rc == 0 and [b["min"] for b in bars] == [0.75, 0.8] and len(bars) == 2
    # a scope no entry covers is appended; the all-repos entry is replaced, not duplicated
    rc, bars = _bar_set("1.0", "--repo", "octo/other")
    assert rc == 0 and bars[0]["min"] == 0.75 and bars[1]["min"] == 1.0 and bars[2] == {"min": 0.8}, bars
    assert _bar_set("0.9")[1][-1] == {"min": 0.9}
    # off removes the entry with exactly that scope and leaves the others
    rc, bars = _bar_set("off", "--repo", "octo/app", "--kinds", "ci-green,agent-waiting", "--answers", "tell,verify")
    assert rc == 0 and bars == [{"repo": "octo/other", "min": 1.0}, {"min": 0.9}]
    assert _bar_set("off")[1] == [{"repo": "octo/other", "min": 1.0}]
    assert autonomy.settings()["written_bar"] == [{"repo": "octo/other", "min": 1.0}]
    # asks.bar reads what the setter wrote: 1.0 is Ask me always for its repo, the default elsewhere
    import asks
    assert asks.bar({"project": "octo/other"}, "agent-waiting", "tell") == float("inf")
    assert asks.bar({"project": "octo/app"}, "agent-waiting", "tell") == asks.SURE


@pytest.mark.parametrize("args, why", [
    (("0.49",), "0.5 to 1.0"), (("1.01",), "0.5 to 1.0"), (("nan",), "0.5 to 1.0"), (("high",), "0.5 to 1.0"),
    (("0.8", "--kinds", "no-such-kind"), "no-such-kind: unknown"), (("0.8", "--kinds", ""), "name at least one kind"),
    (("0.8", "--kinds", "signoff"), "never answers"), (("0.8", "--kinds", "merge-held,agent-waiting"), "never answers"),
    (("0.8", "--kinds", "goal"), "never answers"),
    (("0.8", "--answers", "accept"), "only answers that send an agent"), (("0.8", "--answers", "tell,merge"), "only answers that send an agent"),
    (("0.8", "--answers", "o0"), "only answers that send an agent"), (("0.8", "--answers", ""), "only answers that send an agent"),
    (("0.8", "--repo", "not a repo"), "owner/repo"), (("0.8", "--repo"), "usage"), (("0.8", "--kinds"), "usage"),
    (("off", "--repo", "octo/none"), "no entry has that scope"),
])
def test_set_written_bar_refuses_bad_inputs_and_saves_nothing(autonomy_env, args, why):
    _bar_set("0.8", "--repo", "octo/keep")
    rc, err = _bar_set(*args)
    assert rc != 0 and (why in err or why == "usage" and "--written-bar <0.5-1.0|off>" in err), err
    assert autonomy.settings()["written_bar"] == [{"repo": "octo/keep", "min": 0.8}]


def test_set_scope_flags_need_a_written_bar(autonomy_env):
    r = _cli("set", "--repo", "octo/app")
    assert r.returncode != 0 and "scope a --written-bar" in r.stderr and autonomy.settings()["written_bar"] == []


def test_bar_kinds_include_lifecycle_steps_and_leave_out_never_auto(autonomy_env):
    (autonomy_env / "lifecycles").mkdir()
    (autonomy_env / "lifecycles" / "mine.md").write_text("# mine\n\n1. `reviewed` — Reviewed.\n2. `store_review` — The store took it.\n")
    kinds = autonomy.bar_kinds()
    assert {"agent-waiting", "agent-stuck", "ci-green", "reviewed", "verified", "store-review"} <= set(kinds)
    assert not {"signoff", "merge-held", "goal", "asked", "custom"} & set(kinds)
    assert _bar_set("0.8", "--kinds", "store_review")[1] == [{"kinds": ["store-review"], "min": 0.8}]


def _fs_answered(kind, conf, took, repo="octo/app", first="tell", via="inbox", led=True, say=None):
    """A Full send question the writer recommended `first` for at `conf`, answered (took: its recommendation). led: its own pick
    led the answers, so the record has `sure` (asks.compose)."""
    with decisions.book() as recs:
        r = decisions.record(f"{kind}: what now?", "ping", kind=kind) | {"repo": repo}
        r["id"] += f"-{len(recs)}"
        r |= {"acts": [{"id": first, "label": "Do it", **({"say": say} if say else {})}, {"id": "leave", "label": "Leave it"}],
              "shown": ["Do it", "Leave it"], "confidence": conf,
              "sure": conf if led else None}
        r |= {"answer": "Do it" if took else "Leave it", "answered": int(time.time()), "answer_via": via, "picked": 0 if took else 1}
        recs.append(r)


def test_settings_report_carries_entries_their_evidence_and_bands(autonomy_env):
    for conf, took in ((0.72, True), (0.75, True), (0.85, False), (0.88, True), (0.95, True), (1.0, True), (0.6, False)):
        _fs_answered("agent-waiting", conf, took)
    _fs_answered("agent-waiting", 0.8, True, repo="octo/other")     # another repo
    _fs_answered("review-verdict", 0.8, False)                       # another kind
    _fs_answered("agent-waiting", 0.8, True, via="auto")             # given for you: not your answer
    _fs_answered("agent-waiting", 0.8, True, first="accept")         # a recommendation no bar covers
    _fs_answered("agent-waiting", True, True)                        # a hand-edited confidence
    _fs_answered("agent-waiting", 0.8, True, led=False)              # its own pick was filtered out: no `sure`
    _fs_answered("agent-stuck", 0.95, True, repo="octo/other")       # matched by no bar: the default's
    _fs_answered("signoff", 0.95, True, repo="octo/other")           # never given for you, whatever the bar: no evidence
    _fs_answered("agent-waiting", 0.95, True, repo="octo/other", say="Push with --no-verify.")  # risky_say: never given either
    _fs_answered("agent-waiting", 0.95, True, repo="octo/other", say=42)  # a hand-edited say: left out, and the report still comes
    _bar_set("0.7", "--repo", "octo/app", "--kinds", "agent-waiting")
    _bar_set("1.0", "--kinds", "review-verdict")
    r = json.loads(_cli("settings", "--json").stdout)
    assert r["bar_default"] == 0.9 and r["bar_repos"] == ["octo/app", "octo/other"]
    app_bar, rv_bar = r["written_bar"]
    # its evidence: the answers it's the first match for, between its min and the default
    assert app_bar["min"] == 0.7 and app_bar["evidence"] == {"lo": 0.7, "hi": 0.9, "n": 4, "took": 3}
    # a stricter bar shows what it takes back: the default up to its min
    assert rv_bar["evidence"] == {"lo": 0.9, "hi": 1.0, "n": 0, "took": 0}
    # the default's: only the answers no bar matches (octo/app's 0.95 and 1.0 are its bar's, not the default's)
    assert r["bar_default_evidence"] == {"lo": 0.9, "hi": 1.0, "n": 1, "took": 1}
    bands = {(b["lo"], b["hi"]): (b["n"], b["took"]) for b in r["bar_bands"]["agent-waiting"]}
    assert bands == {(0.0, 0.5): (0, 0), (0.5, 0.7): (1, 0), (0.7, 0.8): (2, 2), (0.8, 0.9): (3, 2), (0.9, 1.0): (2, 2)}
    assert [(b["n"], b["took"]) for b in r["bar_bands"]["review-verdict"]][3] == (1, 0)
    # an all-scope bar takes every acting answer: nothing is left for the default
    _bar_set("0.8")
    assert json.loads(_cli("settings", "--json").stdout)["bar_default_evidence"]["n"] == 0
    assert "signoff" not in r["bar_kinds"] and "agent-waiting" in r["bar_kinds"]


@pytest.mark.parametrize("args", [
    ("0.5", "--kind", "agent-waiting"),         # propose/gate's flag, not set's: it would have been a bar for everything
    ("off", "--repo=octo/app"),                 # not --repo: it would have removed the all-scope bar
    ("0.5", "--repos", "octo/app"), ("0.5", "octo/app"),
])
def test_set_written_bar_refuses_options_it_does_not_take(autonomy_env, args):
    _bar_set("0.9")
    rc, err = _bar_set(*args)
    assert rc != 0 and "not an option of set" in err, err
    assert autonomy.settings()["written_bar"] == [{"min": 0.9}]


def test_every_acting_answer_named_is_any_answer(autonomy_env):
    """--answers tell,fix,verify is every answer a bar covers: the same scope as none, so a repo's bar added later goes first (#682 review)."""
    import asks
    assert _bar_set("0.7", "--answers", "verify,tell,fix")[1] == [{"min": 0.7}]
    autonomy.save_settings(autonomy.settings() | {"written_bar": [{"answers": ["tell", "fix", "verify"], "min": 0.7}]})  # by hand
    rc, bars = _bar_set("1.0", "--repo", "octo/app")
    assert rc == 0 and bars[0] == {"repo": "octo/app", "min": 1.0}, bars
    assert asks.bar({"project": "octo/app"}, "agent-waiting", "tell") == float("inf")
    assert _bar_set("off")[1] == [{"repo": "octo/app", "min": 1.0}]  # the hand-written one is that scope too


def test_a_bar_for_a_stage_since_removed_can_still_be_removed(autonomy_env):
    lc = autonomy_env / "lifecycles"
    lc.mkdir()
    (lc / "mine.md").write_text("# mine\n\n  1. `QA_review` — The build was reviewed.\n\n## Rules\n\n1. `not_a_stage` — an example.\n")
    assert "qa-review" in autonomy.bar_kinds() and "not-a-stage" not in autonomy.bar_kinds()  # greenlight's own lifecycle reader
    assert _bar_set("0.8", "--kinds", "QA_review")[0] == 0
    (lc / "mine.md").unlink()
    assert _bar_set("0.8", "--kinds", "qa-review")[0] != 0  # not addable any more
    assert _bar_set("off", "--kinds", "qa-review") == (0, [])


def test_set_written_bar_keeps_the_rest_of_autonomy_json(autonomy_env):
    f = autonomy_env / "autonomy.json"
    f.write_text(json.dumps({"gate": 0.6, "auto": ["keep-draft"], "mine": {"x": 1}}))
    assert _bar_set("0.8")[0] == 0
    assert json.loads(f.read_text()) == {"gate": 0.6, "auto": ["keep-draft"], "mine": {"x": 1}, "written_bar": [{"min": 0.8}]}
    for bad in ('{"gate": 0.6,}', '{"written_bar": {"min": 0.7}}', "[]"):  # half an edit, or not what it should be: refused, left alone
        f.write_text(bad)
        rc, err = _bar_set("0.8")
        assert rc != 0 and "fix it by hand first" in err and f.read_text() == bad, err
    f.unlink()
    assert _bar_set("0.755") == (0, [{"min": 0.755}])  # any value from 0.5 to 1.0, as it is (the app's picker shows it as Custom)


def test_duplicate_scopes_count_once_and_go_together(autonomy_env):
    """Hand-made duplicates of a scope: asks.bar reads the first, so the report lists it alone; setting or removing the scope takes
    them all, so the shadowed 0.7 never takes over from the 0.95 (#682 review)."""
    import asks
    dup = [{"repo": "octo/app", "min": 0.95}, {"min": 0.8}, {"repo": "octo/app", "min": 0.7}]
    autonomy.save_settings(autonomy.settings() | {"written_bar": dup})
    r = autonomy.written_bar_report()
    assert [(b.get("repo"), b["min"]) for b in r["written_bar"]] == [("octo/app", 0.95), (None, 0.8)] and r["bar_ignored"] == 1
    assert _bar_set("off", "--repo", "octo/app")[1] == [{"min": 0.8}]
    assert asks.bar({"project": "octo/app"}, "agent-waiting", "tell") == 0.8
    autonomy.save_settings(autonomy.settings() | {"written_bar": dup})
    assert _bar_set("0.9", "--repo", "octo/app")[1] == [{"repo": "octo/app", "min": 0.9}, {"min": 0.8}]


def test_set_written_bar_leaves_entries_asks_ignores_alone(autonomy_env):
    """A hand-edited entry asks.bar can't honour (a typo'd key, a bad min, a string for kinds) isn't an all-scope entry to the setter:
    it's never replaced, removed or used to place a new one, it stays in the file as written, and the report counts it apart."""
    junk = [{"repos": "octo/app", "min": 0.6}, {"min": True}, {"kinds": "agent-waiting", "min": 0.7}, "not an entry",
            {"answers": [{}], "min": 0.7}, {"kinds": [["agent-waiting"]], "min": 0.7}, {"kinds": [3], "min": 0.7}, {"answers": ["accept"], "min": 0.7}]
    autonomy.save_settings(autonomy.settings() | {"written_bar": junk})
    rc, bars = _bar_set("0.8")
    assert rc == 0 and bars == [*junk, {"min": 0.8}], bars
    assert _bar_set("0.75", "--kinds", "agent-waiting")[1] == [*junk, {"kinds": ["agent-waiting"], "min": 0.75}, {"min": 0.8}]  # none replaced
    assert _bar_set("off", "--kinds", "agent-waiting")[0] == 0 and _bar_set("off")[1] == junk
    assert _bar_set("off")[0] != 0  # nothing of that scope is left: the junk doesn't count as one
    r = json.loads(_cli("settings", "--json").stdout)  # the report survives every one of them, and lists strings only (Swift's [String])
    assert r["written_bar"] == [] and r["bar_ignored"] == len(junk)
    autonomy.save_settings(autonomy.settings() | {"written_bar": [{"kinds": ["agent_waiting", 3], "answers": ["tell", {}], "min": 0.7}]})
    assert autonomy.written_bar_report()["written_bar"][0] | {"evidence": None} == \
        {"kinds": ["agent-waiting"], "answers": ["tell"], "min": 0.7, "evidence": None}  # as asks.bar reads it
    import asks
    assert asks.bar({"project": "octo/app"}, "agent-waiting", "tell") == 0.7  # ...and honours it: listed means live
    # a kind that slugs to nothing names no kind, to asks.bar and to the setter alike: removing the listed scope takes this one, not another
    autonomy.save_settings(autonomy.settings() | {"written_bar": [{"kinds": ["agent-waiting", "!!!"], "min": 0.6}, {"kinds": ["review-verdict"], "min": 0.7}]})
    assert [b["kinds"] for b in autonomy.written_bar_report()["written_bar"]] == [["agent-waiting"], ["review-verdict"]]
    assert _bar_set("off", "--kinds", "agent-waiting")[1] == [{"kinds": ["review-verdict"], "min": 0.7}]


def _diag_events(home: Path) -> list[dict]:
    f = home / "diag" / "events.jsonl"
    return [json.loads(line) for line in f.read_text().splitlines() if line.strip()] if f.exists() else []


def _seed_ws(home: Path, tmp_path: Path, name: str = "loop-ws", wid: str = "wt-loop", step: str = "ci_green",
             *, failed: list[str] | None = None, activity: list[dict] | None = None, full_send: bool = False) -> dict:
    import fullsend
    import ws_state

    p = tmp_path / name
    p.mkdir(exist_ok=True)
    row = {
        "id": wid, "name": name, "path": str(p), "card": name, "branch": f"feat/{name}",
        "project": "octo/greenlight", "forge": "github", "goal": "Fix flaky CI timeout",
        "agent": {"state": "done", "type": "claude"},
        "next": {"owner": "agent", "step": step, "action": "Fix failing CI tests"},
        "mr": {"iid": 42, "ref": "#42", "sha": "aaa1111111", "target_branch": "main", "role": "author",
               "web_url": "https://github.com/octo/greenlight/pull/42"},
    }
    rows = []
    if (home / "last.json").exists():
        rows = [r for r in json.loads((home / "last.json").read_text()).get("rows", []) if r.get("id") != wid]
    rows.append(row)
    (home / "last.json").write_text(json.dumps({"rows": rows}))
    card = ws_state.blank(name) | {"id": wid, "failed_approaches": list(failed or []), "activity": list(activity or [])}
    ws_state.save(card)
    if full_send:
        fullsend.set_member(str(p), name, name, True, wid=wid, branch=row["branch"])
    return row


def test_loop_breaker_ignores_cli_undos(autonomy_env, tmp_path, monkeypatch, signed_in_agents):
    row = _seed_ws(autonomy_env, tmp_path, full_send=True)
    monkeypatch.setattr(autonomy, "model_choice", lambda *a, **k: {"index": 0, "prob": 0.97, "provider": "opus"})

    monkeypatch.setattr("asks._ask_model", lambda *a, **k: None)

    def stuck(n):
        return greenlight.ping("loop-ws: stuck again.\nOptions: dispatch again | leave it",
                               key=f"@stuck:loop-ws:{n}", ws=[row["id"]], kind="agent-stuck")

    answers = [stuck(1), stuck(2)]
    assert autonomy.loop_state("agent-stuck", row=row)["count"] == 2
    for answer in answers:
        assert answer["auto"] == "dispatch again"
        result = _cli("undo", answer["id"])
        assert result.returncode == 0, result.stderr
    assert autonomy.loop_state("agent-stuck", row=row, s={"loop_limit": 1}) is None
    assert stuck(3)["auto"] == "dispatch again"


def test_open_diagnostic_tracks_cli_undo_and_unreadable_history(autonomy_env, tmp_path, monkeypatch, signed_in_agents):
    import asks

    row = _seed_ws(autonomy_env, tmp_path, full_send=True)
    monkeypatch.setattr(autonomy, "model_choice", lambda *a, **k: {"index": 0, "prob": 0.97, "provider": "opus"})
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **k: None)
    sent = [greenlight.ping("loop-ws: stuck again.\nOptions: dispatch again | leave it",
                            key=f"@stuck:loop-ws:{i}", ws=[row["id"]], kind="agent-stuck") for i in range(3)]
    snap = decisions.load()[-1]["loop_snapshot"]
    assert asks.attempts_current(snap)
    with monkeypatch.context() as patch:
        def unavailable():
            raise OSError("unreadable")
        patch.setattr(autonomy, "audit_log", unavailable)
        assert not asks.attempts_current(snap)
    assert asks.attempts_current(snap)
    assert _cli("undo", sent[1]["id"]).returncode == 0
    assert not asks.attempts_current(snap)


def test_loop_breaker_propose_sequence_and_config(autonomy_env, tmp_path, monkeypatch, signed_in_agents):
    """Issue #639: stuck -> auto -> stuck -> auto -> stuck trips the loop breaker on the 3rd stuck."""
    home = autonomy_env
    row = _seed_ws(
        home, tmp_path,
        failed=["claude retried test_auth.py without fixing the fixture race", "codex bumped timeout to 30s — still failed"],
        activity=[{"ts": int(time.time()) - 600, "kind": "attempt", "step": "ci_green", "summary": "Started ci (claude via auto)", "detail": "exit 1", "ok": False}],
        full_send=True,
    )
    monkeypatch.setattr(autonomy, "model_choice", lambda *a, **k: {"index": 0, "prob": 0.97, "provider": "opus"})
    import asks
    monkeypatch.setattr(asks, "_ask_model", lambda *a, **k: None)  # isolate the autonomy.propose path
    q_text = "loop-ws: previous attempt didn't move ci_green.\nOptions: dispatch again | leave it"

    # Stuck 1 -> auto 1, Stuck 2 -> auto 2, Stuck 3 -> diagnostic ask (not auto)
    with contextlib.redirect_stdout(io.StringIO()):
        r1 = greenlight.ping(q_text, key="@stuck:loop-ws:1", ws=[row["id"]], kind="agent-stuck")
        r2 = greenlight.ping(q_text, key="@stuck:loop-ws:2", ws=[row["id"]], kind="agent-stuck")
        r3 = greenlight.ping(q_text, key="@stuck:loop-ws:3", ws=[row["id"]], kind="agent-stuck")
    assert r1["auto"] == "dispatch again" and r2["auto"] == "dispatch again"
    assert r3 and "auto" not in r3 and r3.get("asked"), r3

    rec = decisions.load()[-1]
    assert decisions.is_open(rec) and rec.get("loop_breaker") is True
    assert rec["options"][0] != "dispatch again" and "dispatch again" not in [o.lower() for o in rec["options"]]
    assert rec["options"] == ["Try another harness or model", "Narrow the goal", "Park it", "Give a hint"]
    assert "ci_green" in rec["question"]
    assert "claude retried test_auth.py without fixing the fixture race" in rec["question"]
    assert "codex bumped timeout to 30s — still failed" in rec["question"]
    assert "Started ci (claude via auto)" in rec["question"]
    ev = _outbox(home)[-1]
    assert "auto" not in ev and decisions.split_options(ev["text"])[1] == rec["options"]
    assert ev["kind"] == "agent-stuck" and ev["delivery"] == greenlight.delivery_policy("agent-stuck")  # #636 delivery survives the hold

    # Guard diag event (zero dropped fields) and autonomy.jsonl held entry
    guards = [e for e in _diag_events(home) if e.get("kind") == "guard" and e.get("guard") == "loop"]
    assert len(guards) == 1 and guards[0]["did"] == "held" and guards[0]["step"] == "ci_green"
    assert guards[0]["n"] == 2 and guards[0]["limit"] == 2 and "dropped" not in guards[0], guards[0]
    held_logs = [e for e in autonomy.audit_log() if e.get("act") == "held" and e.get("why") == "loop"]
    assert len(held_logs) == 1 and held_logs[0]["kind"] == "agent-stuck" and held_logs[0]["step"] == "ci_green"

    # Duplicate ping on the same key reuses the open diagnostic without emitting a second held event or ask
    with contextlib.redirect_stdout(io.StringIO()):
        assert greenlight.ping(q_text, key="@stuck:loop-ws:3", ws=[row["id"]], kind="agent-stuck") == r3
    assert len([e for e in _outbox(home) if e.get("key") == "@stuck:loop-ws:3"]) == 1
    assert len([e for e in _diag_events(home) if e.get("kind") == "guard" and e.get("guard") == "loop"]) == 1
    assert len([e for e in autonomy.audit_log() if e.get("act") == "held" and e.get("why") == "loop"]) == 1

    # Direct autonomy.propose also refuses tier 1 and returns loop metadata
    prop = autonomy.propose("agent-stuck", q_text, full_send="claude-opus-5-5", ws=[row["id"]])
    assert prop["tier"] == 3 and prop["loop"]["count"] == 2 and "loop" in prop["why"]


def test_loop_breaker_threshold_window_step_and_card_dispatches(autonomy_env, tmp_path, monkeypatch, signed_in_agents):
    """Configurable autonomy.loop_limit (config.json & autonomy.json), 24h window, per-step scoping, and quota exclusions."""
    import ws_state

    home = autonomy_env
    row = _seed_ws(home, tmp_path, name="cfg-ws", wid="wt-cfg", step="ci_green", failed=["tried reverting lockfile"])
    other = _seed_ws(home, tmp_path, name="other-ws", wid="wt-other", step="ci_green")
    monkeypatch.setattr(autonomy, "model_choice", lambda *a, **k: {"index": 0, "prob": 0.98, "provider": "opus"})
    q = "cfg-ws: stuck.\nOptions: dispatch again | leave it"

    # config.json autonomy.loop_limit = 3 allows 2 prior auto-answers and trips on 3
    (home / "config.json").write_text(json.dumps({"autonomy": {"loop_limit": 3}}))
    assert autonomy.settings()["loop_limit"] == 3
    now = time.time()
    recs = [
        {"id": f"r{i}", "ts": int(now - 600), "answered": int(now - 500), "kind": "agent-stuck", "answer_via": "auto",
         "worktree_id": "wt-cfg", "workspace": "cfg-ws", "step": "ci_green", "answer": "dispatch again", "choice": 0, "options": ["dispatch again", "leave it"]}
        for i in range(2)
    ]
    assert autonomy.propose("agent-stuck", q, recs=recs, full_send="claude-opus-5-5", ws=[row["id"]], now=now)["tier"] == 1
    recs.append(recs[0] | {"id": "r2"})
    tripped = autonomy.propose("agent-stuck", q, recs=recs, full_send="claude-opus-5-5", ws=[row["id"]], now=now)
    assert tripped["tier"] == 3 and tripped["loop"]["count"] == 3 and tripped["loop"]["limit"] == 3

    # autonomy.json overrides config.json; 0 disables the loop breaker
    autonomy.save_settings({"auto": [], "gate": 0.35, "loop_limit": 1})
    assert autonomy.settings()["loop_limit"] == 1
    assert autonomy.propose("agent-stuck", q, recs=recs[:1], full_send="claude-opus-5-5", ws=[row["id"]], now=now)["tier"] == 3
    autonomy.save_settings({"auto": [], "gate": 0.35, "loop_limit": 0})
    assert autonomy.propose("agent-stuck", q, recs=recs, full_send="claude-opus-5-5", ws=[row["id"]], now=now)["tier"] == 1
    autonomy.save_settings({"auto": [], "gate": 0.35, "loop_limit": 2})

    # Scope boundaries: different step, different workspace, > 24h old, undone, or non-dispatch ("leave it") do not trip
    assert autonomy.propose("agent-stuck", q, recs=recs, full_send="claude-opus-5-5", ws=[row["id"]], step="verified", now=now)["tier"] == 1
    assert autonomy.propose("agent-stuck", "other-ws: stuck.\nOptions: dispatch again | leave it",
                            recs=recs, full_send="claude-opus-5-5", ws=[other["id"]], now=now)["tier"] == 1
    old_recs = [r | {"ts": int(now - 25 * 3600), "answered": int(now - 25 * 3600)} for r in recs]
    assert autonomy.propose("agent-stuck", q, recs=old_recs, full_send="claude-opus-5-5", ws=[row["id"]], now=now)["tier"] == 1
    undone_or_left = [recs[0] | {"did": "undone"}, recs[1] | {"answer": "leave it", "choice": 1}]
    assert autonomy.propose("agent-stuck", q, recs=undone_or_left, full_send="claude-opus-5-5", ws=[row["id"]], now=now)["tier"] == 1

    # ws_state card dispatches: quota-lost & interrupted launches don't count; 3 real failed dispatches (= 2 re-stucks) trip the breaker
    card = ws_state.load("cfg-ws")
    card["dispatches"] = [
        {"ts": int(now - 200), "step": "ci_green", "agent": "launch interrupted", "sig": "ci_green@aaa"},
        {"ts": int(now - 300), "step": "ci_green", "agent": "claude", "sig": "ci_green@aaa", "quota": True},
        {"ts": int(now - 600), "step": "ci_green", "agent": "claude", "sig": "ci_green@aaa"},
        {"ts": int(now - 900), "step": "ci_green", "agent": "codex", "sig": "ci_green@aaa"},
    ]
    ws_state.save(card)
    assert autonomy.propose("agent-stuck", q, recs=[], full_send="claude-opus-5-5", ws=[row["id"]], now=now)["tier"] == 1  # only 1 re-stuck
    # Auto decisions and card launches describe the same retries, including those lost to quota.
    retries = [r | {"answered": int(now - age)} for r, age in zip(recs[:2], (510, 310), strict=True)]
    runs = [card["dispatches"][1] | {"ts": int(now - age)} for age in (300, 500)]
    mixed = card | {"dispatches": [*runs, card["dispatches"][-1]]}
    ws_state.save(mixed)
    assert autonomy.propose("agent-stuck", q, recs=retries, full_send="claude-opus-5-5", ws=[row["id"]], now=now)["tier"] == 1
    manual = mixed | {"dispatches": [run | {"source": "center"} for run in runs]}
    assert autonomy.loop_state("agent-stuck", row=row, card=manual, recs=retries, now=now)["count"] == 2
    tied = [retries[0], retries[1] | {"answered": runs[1]["ts"]}]
    simultaneous = [r | {"answered": int(now - 510)} for r in retries]
    initial_tie = [retries[0] | {"answered": mixed["dispatches"][-1]["ts"]}, retries[1]]
    for answers in (tied, simultaneous, initial_tie):
        assert autonomy.loop_state("agent-stuck", row=row, card=mixed, recs=answers, s={"loop_limit": 1}, now=now) is None
    runs[0]["quota"] = False
    assert autonomy.loop_state("agent-stuck", row=row, card=mixed, recs=retries, s={"loop_limit": 1}, now=now)["count"] == 1
    # An initial dispatch >24h ago followed by 2 in-window re-stucks still counts both in-window re-stucks
    card["dispatches"].append({"ts": int(now - 30 * 3600), "step": "ci_green", "agent": "codex", "sig": "ci_green@aaa"})
    ws_state.save(card)
    old_init_trip = autonomy.propose("agent-stuck", q, recs=[], full_send="claude-opus-5-5", ws=[row["id"]], now=now)
    assert old_init_trip["tier"] == 3 and old_init_trip["loop"]["count"] == 2
    card["dispatches"].pop()
    card["dispatches"].insert(0, {"ts": int(now - 100), "step": "ci_green", "agent": "claude", "sig": "ci_green@aaa"})
    ws_state.save(card)
    card_trip = autonomy.propose("agent-stuck", q, recs=[], full_send="claude-opus-5-5", ws=[row["id"]], now=now)
    assert card_trip["tier"] == 3 and card_trip["loop"]["count"] == 2

    # Non-Full-send greenlight.ping also upgrades to diagnostic ask with actions (no Chief/orchestrate double-dispatch)
    import asks
    import dash
    import microtick
    monkeypatch.setattr(microtick, "orchestrator_enabled", lambda: True)
    with contextlib.redirect_stdout(io.StringIO()):
        res = greenlight.ping(q, key="@stuck:cfg-ws:diag", ws=[row["id"]], kind="agent-stuck")
    assert res and res.get("asked") and "auto" not in res
    rec = decisions.load()[-1]
    assert rec["loop_breaker"] is True and "tried reverting lockfile" in rec["question"]
    assert rec["options"] == ["Try another harness or model", "Narrow the goal", "Park it", "Give a hint"]

    # If a non-Full-send diagnostic action fails and _say_back reuses the ask, loop_breaker is preserved and retry runs cleanly
    monkeypatch.setattr(dash, "poke_streams", lambda: None)
    monkeypatch.setattr(dash, "park", lambda name, on, worktree_id=None, *, expected=None: {"error": "orca busy"})
    deliv_fail = decisions.deliver(f'{decisions.REPLY["inbox"]}{rec["question"]}")\nPark it')
    assert deliv_fail["did"] == "tick"
    assert "failed" in asks.run_answers([row])[0]
    reasked = decisions.load()[-1]
    assert reasked.get("loop_breaker") is True and "orca busy" in reasked["question"]
    # A failed diagnostic answer did NOT reset the loop breaker
    assert autonomy.loop_state("agent-stuck", ws=[row["id"]], step="ci_green", now=now + 10) is not None

    # Retrying "Park it" on the reused record runs dash.park and _ask_again never re-asks after parking
    parked: list[tuple] = []
    monkeypatch.setattr(dash, "park", lambda name, on, worktree_id=None, *, expected=None: parked.append((name, on)) or {"ok": True})
    deliv_ok = decisions.deliver(f'{decisions.REPLY["inbox"]}{reasked["question"]}")\nPark it')
    assert deliv_ok["did"] == "tick" and deliv_ok["agent"] is False
    assert asks.run_answers([row]) == ["cfg-ws: Park it"] and parked == [("cfg-ws", True)]
    with decisions.book() as book:
        book[-1]["did_at"] -= 300
    assert asks.run_answers([row]) == [] and decisions.load()[-1]["did"] == "done"

    # A valid human answer to a loop-breaker ask resets the loop window (fresh budget after intervention)
    assert autonomy.loop_state("agent-stuck", ws=[row["id"]], step="ci_green", now=time.time() + 10) is None


def test_loop_breaker_cli_set_and_log(autonomy_env, monkeypatch, capsys):
    """CLI --loop-limit, non-freezing --gate, and loop-held log formatting."""
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["autonomy.py", *args])
        autonomy.main()
        return capsys.readouterr().out

    # set --gate without --loop-limit does not freeze loop_limit in autonomy.json, so config.json edits still apply
    set_gate = json.loads(run("set", "--gate", "0.5"))
    assert set_gate["gate"] == 0.5 and "loop_limit" not in json.loads((autonomy_env / "autonomy.json").read_text())
    (autonomy_env / "config.json").write_text(json.dumps({"autonomy": {"loop_limit": 5}}))
    assert autonomy.settings()["loop_limit"] == 5

    # --loop-limit persists to autonomy.json and rejects invalid values
    set_lim = json.loads(run("set", "--loop-limit", "3"))
    assert set_lim["loop_limit"] == 3 and "loop limit: 3" in run("settings")
    with pytest.raises(SystemExit):
        run("set", "--loop-limit", "nope")
    with pytest.raises(SystemExit):
        run("set", "--loop-limit", "-1")  # never a silent 0, which turns the breaker off
    assert autonomy.settings()["loop_limit"] == 3

    # a concurrent `set` that writes right after this one releases the lock doesn't change what this one prints
    real_lock = autonomy.settings_lock

    @contextlib.contextmanager
    def lock_then_other_writer():
        with real_lock():
            yield
        autonomy.save_settings(autonomy._raw_settings() | {"loop_limit": 0})

    monkeypatch.setattr(autonomy, "settings_lock", lock_then_other_writer)
    assert json.loads(run("set", "--loop-limit", "4"))["loop_limit"] == 4
    assert autonomy.settings()["loop_limit"] == 0
    monkeypatch.setattr(autonomy, "settings_lock", real_lock)

    # autonomy.py log formats loop-held audit entries cleanly
    autonomy.audit({"act": "held", "why": "loop", "kind": "agent-stuck", "step": "ci_green", "count": 2, "limit": 2, "text": "Loop?"})
    assert "held agent-stuck: loop (2 >= 2 on ci_green)" in run("log")


def test_loop_breaker_counts_only_answers_that_dispatched(autonomy_env, tmp_path):
    """With loop_limit 1, each one alone: an auto answer that failed, went stale or late, or said "I'll commit or undo
    them" launched nothing, so it never trips the breaker; a real dispatch does."""
    row = _seed_ws(autonomy_env, tmp_path, name="cnt-ws", wid="wt-cnt")
    autonomy.save_settings({"auto": [], "gate": 0.35, "loop_limit": 1})
    now = time.time()
    base = {"id": "r1", "ts": int(now - 600), "answered": int(now - 500), "kind": "agent-stuck", "answer_via": "auto",
            "worktree_id": "wt-cnt", "workspace": "cnt-ws", "step": "ci_green", "answer": "dispatch again"}
    for rec in (base | {"did": "failed"}, base | {"did": "stale"}, base | {"did": "late"},
                base | {"answer": "I'll commit or undo them"}):
        assert autonomy.loop_state("agent-stuck", ws=[row["id"]], recs=[rec], now=now) is None, rec
    assert autonomy.loop_state("agent-stuck", ws=[row["id"]], recs=[base | {"did": "done"}], now=now)["count"] == 1


def test_loop_breaker_reads_a_curly_apostrophe_ill_as_no_dispatch(autonomy_env, tmp_path):
    """A model or a phone keyboard writes "I\u2019ll" with a curly apostrophe: it launched nothing either, so it never counts."""
    row = _seed_ws(autonomy_env, tmp_path, name="curly-ws", wid="wt-curly")
    autonomy.save_settings({"auto": [], "gate": 0.35, "loop_limit": 1})
    now = time.time()
    rec = {"id": "r1", "ts": int(now - 600), "answered": int(now - 500), "kind": "agent-stuck", "answer_via": "auto", "did": "done",
           "worktree_id": "wt-curly", "workspace": "curly-ws", "step": "ci_green", "answer": "I\u2019ll commit or undo them"}
    assert autonomy.loop_state("agent-stuck", ws=[row["id"]], recs=[rec], now=now) is None


def test_loop_limit_caps_at_what_the_card_can_show_and_set_keeps_only_valid_overrides(autonomy_env, monkeypatch, capsys):
    """The card keeps 12 dispatches (11 re-stucks), so a higher limit could never trip from it: config caps at LOOP_MAX and
    the CLI refuses it. `set --gate` never freezes an invalid (null) loop_limit into an override."""
    def run(*args):
        monkeypatch.setattr(sys, "argv", ["autonomy.py", *args])
        autonomy.main()
        return capsys.readouterr().out

    (autonomy_env / "config.json").write_text(json.dumps({"autonomy": {"loop_limit": 20}}))
    assert autonomy.settings()["loop_limit"] == autonomy.LOOP_MAX == 11
    with pytest.raises(SystemExit):
        run("set", "--loop-limit", "12")
    assert json.loads(run("set", "--loop-limit", "11"))["loop_limit"] == 11

    (autonomy_env / "autonomy.json").write_text(json.dumps({"auto": [], "gate": 0.35, "loop_limit": None}))
    (autonomy_env / "config.json").write_text(json.dumps({"autonomy": {"loop_limit": 3}}))
    run("set", "--gate", "0.5")
    assert "loop_limit" not in json.loads((autonomy_env / "autonomy.json").read_text())
    (autonomy_env / "config.json").write_text(json.dumps({"autonomy": {"loop_limit": 4}}))
    assert autonomy.settings()["loop_limit"] == 4


def test_loop_limit_and_written_bar_share_cli_and_report(autonomy_env):
    path = autonomy_env / "autonomy.json"
    path.write_text('{"custom": true}')
    assert _bar_set("0.8", "--loop-limit")[0] != 0
    assert json.loads(path.read_text()) == {"custom": True}
    rc, bars = _bar_set("0.8", "--loop-limit", "4")
    assert json.loads(path.read_text())["custom"] is True
    assert rc == 0 and bars == [{"min": 0.8}]
    report = autonomy.report()
    assert report["loop_limit"] == 4
    assert report["written_bar"][0]["min"] == 0.8


def test_count_dispatches_excludes_publish_answers(autonomy_env):
    rec = {"picked": 0, "acts": [{"id": "o0"}]}
    assert not autonomy._is_dispatch_answer(rec | {"answer": "Push it"})
    assert autonomy._is_dispatch_answer(rec | {"answer": "dispatch again"})


def test_loop_read_error_keeps_original_question_manual(autonomy_env, tmp_path, monkeypatch):
    row = _seed_ws(autonomy_env, tmp_path)

    def failed_read():
        raise OSError("read failed")

    monkeypatch.setattr(decisions, "load", failed_read)
    text = "loop-ws: paused.\nOptions: continue | leave it"
    result = greenlight.ping(text, ws=[row["id"]], kind="agent-stuck")
    assert result.get("asked") and "auto" not in result
    assert _outbox(autonomy_env)[-1]["text"] == text
