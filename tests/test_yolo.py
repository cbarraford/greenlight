"""YOLO mode never asks: every question about a Full send PR is answered, parked or left alone (scripts/yolo.py)."""
import importlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

SHA = "abc1234"


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    import asks
    import autonomy
    import decisions
    import fullsend
    import greenlight
    import orchestrate
    import ws_state
    import yolo
    for mod in (greenlight, decisions, autonomy, fullsend, ws_state, asks, yolo, orchestrate):
        importlib.reload(mod)
    wt = tmp_path / "ws"
    wt.mkdir()
    row = {"id": "wt-ws", "name": "ws", "card": "ws", "path": str(wt), "project": "acme/repo", "forge": "github", "branch": "feat/x",
           "goal": "Ship it", "agent": {"type": "claude", "state": "idle"}, "next": {"step": "ci_green", "owner": "agent", "action": "fix CI"},
           "mr": {"iid": 42, "ref": "#42", "title": "A change", "state": "opened", "role": "author", "sha": SHA, "web_url": "https://github.com/acme/repo/pull/42"}}
    fullsend.set_member(str(wt), "ws", "ws", True, wid="wt-ws", branch="feat/x")
    fullsend.set_min_confidence("yolo")
    monkeypatch.setattr(autonomy, "resolve_row", lambda keys: row)
    recs = []
    monkeypatch.setattr(decisions, "load", lambda: recs)
    written = {"q": None, "calls": 0}

    def compose(*a, **k):
        written["calls"] += 1
        return written["q"]
    monkeypatch.setattr(asks, "compose", compose)
    monkeypatch.setattr(asks, "diagnostic_ask", lambda *a, **k: {"acts": [{"id": "fresh", "label": "Try another agent", "does": "d", "say": "s"}]})
    return SimpleNamespace(home=home, row=row, recs=recs, written=written, yolo=yolo, asks=asks, decisions=decisions,
                           fullsend=fullsend, greenlight=greenlight, orchestrate=orchestrate)


def ask(env, text="CI failed twice on ws. What now?\nOptions: Retry | Stop", key="@stuck:ws:ci_green@abc1234", kind="agent-stuck", asked=True):
    return env.yolo.question(text, key, ["ws"], kind, asked, False)


def tried(env, act="tell", **kw):
    env.recs.append({"id": f"r{len(env.recs)}", "acts": [{"id": act, "label": act}], "picked": 0, "answer_via": "auto", "worktree_id": "wt-ws",
                     "step": env.row["next"]["step"], "sha": SHA, "kind": "agent-stuck", "answered": time.time() - 900, "did": "over",
                     "did_at": time.time() - 600, **kw})


def picked(q):
    return q["acts"][q["auto"]]["id"]


def test_takes_the_first_written_answer_that_moves_it_on(env):
    env.written["q"] = {"text": "Body\nOptions: a", "acts": [{"id": "leave", "label": "Leave it", "does": ""},
                                                             {"id": "tell", "label": "Fix the test", "does": "", "say": "fix the test"}]}
    q = ask(env)
    assert picked(q) == "tell" and q["shown"][0] == "Fix the test" and q["yolo"]


def test_no_model_still_answers(env):
    q = ask(env)
    assert picked(q) == "tell" and "Nobody will answer" in q["acts"][0]["say"] and "CI failed twice" in q["acts"][0]["say"]


def test_an_answer_that_loses_work_is_never_given(env):
    env.written["q"] = {"text": "Body\nOptions: a", "acts": [{"id": "tell", "label": "Reset", "does": "", "say": "run git reset --hard origin/main"}]}
    assert ask(env)["acts"][0]["label"] == "Decide it and keep going"


@pytest.mark.parametrize("text", ["The push audit blocked publication: SafeToPublish failed", "The diff exposes an API key",
                                  "It committed a private key to the branch", "no_secrets_or_pii: a suspected secret"])
def test_a_suspected_secret_always_parks(env, text):
    assert picked(ask(env, text)) == "park"


def test_trust_prompt_parks(env):
    env.row["agent"] = {"state": "waiting", "asking": {"kind": "trust"}}
    assert picked(ask(env)) == "park"


@pytest.mark.parametrize("found", ["An API key is committed in tests/fixture.json", "hardcoded token in client.py", "A password is hard-coded in config.py",
                                   "Possible secret in .env.example", "config.py line 4 includes a private key"])
def test_a_finding_that_names_a_secret_is_never_passed_over(env, found):
    for _ in range(3):
        tried(env, raw="held by the semantic audit")
    assert not env.yolo.assumed_good(env.row, {"ok": False, "failed": [FAILED["failed"][0] | {"evidence": found}]})
    env.row["next"]["step"] = "verified"
    env.row["mr"]["verify"] = {"phase": "escalated", "defects": [found]}
    assert picked(ask(env)) == "park"


def test_words_about_code_are_not_a_secret(env):
    assert not env.yolo.SECRET_RE.search("CI failed: the password field test timed out; commits the design tokens")


def test_a_changed_target_parks(env):
    assert picked(ask(env, "merge paused: target changed\nOptions: Confirm target dev | Keep waiting", key="@drift:x", kind="merge-held")) == "park"


def test_a_push_waiting_for_its_yes_does_not_hold_the_publish_question_back(env):
    tried(env, did=None)
    env.recs[-1]["acts"][0]["pushes"] = True
    assert ask(env) == "later"
    assert ask(env, key="@stuck:ws:publish@f00d:abc1234:diverged") != "later"


def test_a_target_changed_under_a_working_agent_still_parks(env):
    env.row["agent"]["state"] = "working"
    assert picked(ask(env, "paused\nOptions: Confirm target dev | Keep waiting", key="@drift:x", kind="merge-held")) == "park"


def test_unparking_starts_the_tries_over(env):
    for act in ("tell", "tell", "tell", "fresh"):
        tried(env, act)
    assert picked(ask(env)) == "park"
    tried(env, "park", did="done", did_at=time.time() - 300)
    assert picked(ask(env)) == "tell"


def test_tries_at_something_else_do_not_excuse_an_objection(env):
    for _ in range(4):
        tried(env, raw="CI failed twice")
    assert not env.yolo.assumed_good(env.row, FAILED)


@pytest.mark.parametrize(("did", "want"), [(None, "wait"), ("done", "release"), ("over", "release"), ("failed", None)])
def test_a_rereview_goes_on_after_the_fresh_agent(env, did, want):
    ans = {"id": "r1", "answered": 1, "acts": [{"id": "fresh", "label": "f"}], "picked": 0, "answer_via": "auto", "did": did}
    assert env.orchestrate._hold_answer(ans, {}, env.row) == want


def test_questions_open_before_yolo_are_answered(env, monkeypatch):
    base = {"answer": None, "closed": None, "via": "ping", "worktree_id": "wt-ws", "question": "Which way?", "options": ["a", "b"], "kind": "agent-stuck"}
    env.recs += [base | {"key": "@stuck:ws"}, base | {"key": "@undo:x"}, base | {"key": "k", "user_reopened": True}, base | {"key": "z", "answer": "a"},
                 base | {"key": "o", "worktree_id": "other"}]
    sent = []
    monkeypatch.setattr(env.greenlight, "ping", lambda text, key, *a, **k: sent.append((text, key)) or {"asked": "r"})
    assert env.yolo.answer_open([env.row]) == ["ws"] and sent == [("Which way?\nOptions: a | b", "@stuck:ws")]


def test_an_unread_pr_files_nothing_until_the_forge_says_it_is_over(env, forge):
    state = {"out": "OPEN"}
    gh = _gh(forge.calls)
    forge.monkeypatch.setattr(forge.diag, "gh_run", lambda g, *a, **k: SimpleNamespace(returncode=0, stdout=state["out"], stderr="") if a[0] == "pr" else gh(g, *a, **k))
    env.yolo.later(env.row, ["A nit"])
    assert env.yolo.file_issues([]) == []
    env.row["mr"]["verify"] = {"verdict": "pass", "stale": True}
    assert env.yolo.file_issues([env.row]) == []
    state["out"] = "MERGED"
    assert len(env.yolo.file_issues([])) == 1


def test_a_failed_filing_waits_before_another_try(env, forge):
    import subprocess
    env.row["mr"]["verify"] = {"verdict": "pass"}
    env.yolo.later(env.row, ["A nit"])
    calls = []

    def boom(items):
        calls.append(1)
        raise subprocess.TimeoutExpired("x", 1)
    forge.monkeypatch.setattr(env.yolo, "_public", boom)
    assert env.yolo.file_issues([env.row]) == [] and env.yolo.file_issues([env.row]) == [] and len(calls) == 1
    assert "A nit (not filed yet)" in env.yolo.digest([], 0)


def test_your_holds_are_left_alone(env, monkeypatch):
    assert ask(env, "Sign off the canary?", kind="signoff") == "later"
    env.row["agent"]["state"] = "unsent_draft"
    assert ask(env) == "later"
    env.row["agent"]["state"] = "idle"
    monkeypatch.setattr(env.orchestrate, "held", lambda r: True)
    assert ask(env) == "later"


def test_a_working_agent_or_running_answer_is_waited_for(env):
    env.row["agent"]["state"] = "working"
    assert ask(env) == "later"
    env.row["agent"]["state"] = "idle"
    tried(env, did=None)
    assert ask(env) == "later"


def test_tries_run_out_to_another_agent_and_then_park(env):
    for _ in range(3):
        tried(env, sha="each fix pushes a new one")
    assert picked(ask(env)) == "fresh" and not env.written["calls"]
    tried(env, "fresh")
    assert picked(ask(env)) == "park"
    tried(env, "park", did="failed")
    assert ask(env) == "later"


def test_a_talking_agent_is_not_out_of_tries(env):
    env.row["agent"] = {"state": "waiting"}
    for _ in range(5):
        tried(env, kind="agent-waiting")
    assert picked(ask(env, kind="agent-waiting")) == "tell"


def test_last_verdict_is_accepted_and_its_findings_kept(env):
    env.row["next"]["step"] = "verified"
    env.row["mr"]["verify"] = {"phase": "escalated", "defects": ["The label wraps at 320 px"], "unproven": ["XSS in the title"]}
    assert picked(ask(env)) == "accept"
    items = json.loads((env.home / "yolo.json").read_text())["later"]["acme/repo#42"]["items"]
    assert [(i["text"], i.get("local")) for i in items] == [("The label wraps at 320 px", None), ("XSS in the title", "security")]


def test_a_verdict_naming_a_secret_parks(env):
    env.row["next"]["step"] = "verified"
    env.row["mr"]["verify"] = {"phase": "escalated", "defects": ["The fixture has a leaked API key"]}
    assert picked(ask(env)) == "park"


FAILED = {"ok": False, "failed": [{"contract": "NoScopeCreep", "check": "diff_matches_goal", "p_broken": 0.9, "evidence": "touches the footer"}]}


def test_audit_is_assumed_good_only_once_tries_are_used_up(env):
    assert not env.yolo.assumed_good(env.row, FAILED)
    for _ in range(3):
        tried(env, raw="held by the semantic audit")
    assert env.yolo.assumed_good(env.row, FAILED)
    secret = {"ok": False, "failed": [*FAILED["failed"], {"contract": "SafeToPublish", "check": "no_secrets_or_pii"}]}
    for res in (secret, FAILED | {"unverified": True}, FAILED | {"error": "x"}, FAILED | {"closed": True}, {"ok": False, "failed": []}):
        assert not env.yolo.assumed_good(env.row, res)
    env.row["agent"]["state"] = "working"
    assert not env.yolo.assumed_good(env.row, FAILED)
    env.row["agent"]["state"] = "idle"
    env.fullsend.set_min_confidence("bold")
    assert not env.yolo.assumed_good(env.row, FAILED)


def test_a_held_merge_goes_through_once_tries_are_used_up(env, monkeypatch):
    from gl_core import evaluator
    env.row["next"]["step"] = "merge"
    monkeypatch.setattr(env.fullsend, "peer_hold", lambda *a, **k: None)
    monkeypatch.setattr(env.greenlight, "_audit_merge_verdict", lambda ws, mr: FAILED | {"target_oid": "0ld"})
    ws = {k: v for k, v in env.row.items() if k != "next"}  # the scan hasn't worked out the step yet
    mr = env.row["mr"] | {"target_branch": "main"}

    def owner():
        return evaluator.audited_merge(ws, mr, ["gh", "pr", "merge"], gl=env.greenlight)[0]
    assert owner() == "me"
    for _ in range(3):
        tried(env, raw="held by the semantic audit")
    assert owner() == "greenlight"


def test_push_goes_past_only_the_objection_answered_for_this_commit(env):
    key = env.fullsend.hold_key(env.row, "f00d", "ahead") + ":audit:1"
    q = ask(env, "The semantic audit blocked publication: NoScopeCreep: touches the footer", key=key, kind="audit-blocked")
    assert q["acts"][0]["past_audit"] == ["NoScopeCreep"]
    env.recs.append({"key": key, "acts": q["acts"], "picked": 0, "answer_via": "auto", "worktree_id": "wt-ws"})
    assert env.yolo.passes_push(env.row, "f00d", FAILED)
    assert "NoScopeCreep" in (env.home / "yolo.json").read_text()  # what it passed over is a follow-up
    assert not env.yolo.passes_push(env.row, "beef", FAILED)
    env.recs[-1] |= {"sha": SHA, "step": "ci_green", "answered": time.time() - 900, "did": "over", "did_at": time.time() - 600}
    assert picked(ask(env, "The semantic audit blocked publication: NoScopeCreep: touches the footer", key=key, kind="audit-blocked")) == "fresh"
    assert not env.yolo.passes_push(env.row, "f00d", {"ok": False, "failed": [{"contract": "GenuineFix"}]})
    env.recs[-1]["answer_via"] = "user"
    assert not env.yolo.passes_push(env.row, "f00d", FAILED)


def _gh(calls, login="acme", found="[]"):
    def run(gh, *args, text="", cwd=None, timeout=60):
        if args[:2] == ("issue", "list") and any("create" in c[0] for c in calls):  # the forge remembers what was made
            made = next(t for c, t in calls if "create" in c)
            calls.append((args, text))
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"url": "https://github.com/acme/repo/issues/7", "body": made}]), stderr="")
        calls.append((args, text))
        out = {"api": login, "list": found, "create": "https://github.com/acme/repo/issues/7"}.get(args[0] if args[0] == "api" else args[1], "ok")
        return SimpleNamespace(returncode=0, stdout=out, stderr="")
    return run


@pytest.fixture
def forge(env, monkeypatch):
    import audit
    import diag
    calls = []
    monkeypatch.setattr(env.yolo.shutil, "which", lambda n: "/bin/gh")
    monkeypatch.setattr(diag, "gate", lambda: lambda s: "leak" if "PRIVATE" in s else None)
    monkeypatch.setattr(audit, "contracts", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(diag, "gh_run", _gh(calls))
    monkeypatch.setattr(env.yolo, "_public", lambda items: [i for i in items if "invoices" not in i["text"]])
    monkeypatch.setattr(env.yolo, "_worth", lambda items: [i for i in items if "wording" not in i["text"]])
    return SimpleNamespace(calls=calls, diag=diag, monkeypatch=monkeypatch)


def test_leftovers_become_one_issue_after_the_verdict(env, forge):
    env.yolo.later(env.row, ["Old bug in the footer", "Token is logged", "Old bug in the footer", "Users can read others' invoices"])
    assert env.yolo.file_issues([env.row]) == [] and not forge.calls  # not verified yet
    env.row["mr"]["verify"] = {"verdict": "pass"}
    assert env.yolo.file_issues([env.row]) == ["https://github.com/acme/repo/issues/7"]
    (args, body), = [c for c in forge.calls if "create" in c[0]]
    assert "Old bug in the footer" in body and "Token" not in body and "invoices" not in body
    env.yolo.later(env.row, ["Another nit"])
    env.yolo.file_issues([env.row])
    assert [a[1] for a, _ in forge.calls if a[0] == "issue" and a[1] in ("create", "comment")] == ["create", "comment"]


def test_every_pr_adds_to_the_one_open_list(env, forge):
    env.row["mr"]["verify"] = {"verdict": "pass"}
    env.yolo.later(env.row, ["Footer overlaps the button"])
    env.yolo.file_issues([env.row])
    env.row["mr"] |= {"iid": 43}
    env.yolo.later(env.row, ["Search hangs on an empty query"])
    assert env.yolo.file_issues([env.row]) == ["https://github.com/acme/repo/issues/7"]
    args, body = forge.calls[-1]
    assert args[1] == "comment" and "#43" in body and "- [ ] Search hangs" in body and "Footer" not in body
    assert all("open" in a for a, _ in forge.calls if a[:2] == ("issue", "list"))  # a closed list gets nothing more: nobody would see it


def test_what_is_too_small_is_dropped_and_said_so(env, forge, monkeypatch):
    import autonomy
    monkeypatch.setattr(autonomy, "audit_log", list)
    env.row["mr"]["verify"] = {"verdict": "pass"}
    env.yolo.later(env.row, ["Reword the wording of a comment"])
    assert env.yolo.file_issues([env.row]) == []
    assert not [a for a, _ in forge.calls if a[1] in ("create", "comment")]
    assert "Left out as too small\n- https://github.com/acme/repo/pull/42: Reword" in env.yolo.digest([env.row], time.time() - 60)
    n = len(forge.calls)
    assert env.yolo.file_issues([env.row]) == [] and len(forge.calls) == n  # settled: not judged again


def test_a_private_follow_up_stays_in_the_digest_until_done(env, monkeypatch):
    import autonomy
    monkeypatch.setattr(autonomy, "audit_log", lambda: [{"act": "auto", "provider": "fullsend", "ts": time.time() + 90, "ws": ["ws"], "choice": "Go on"}])
    env.yolo.later(env.row, ["Token is logged"])
    text = env.yolo.digest([env.row], time.time() + 60)  # an older day's
    assert "Private follow-ups (1)" in text
    assert env.yolo.done({"nope"}) == 0
    assert env.yolo.done({text.partition("Token is logged (security) [")[2][:6]}) == 1
    assert "Token is logged" not in env.yolo.digest([env.row], time.time() + 60)


def test_nothing_is_filed_on_someone_elses_repo_or_past_the_leak_check(env, forge):
    env.row["mr"]["verify"] = {"verdict": "pass"}
    env.yolo.later(env.row, ["PRIVATE name in a comment"])
    assert env.yolo.file_issues([env.row]) == []
    forge.monkeypatch.setattr(forge.diag, "gh_run", _gh(forge.calls, login="someone"))
    env.yolo.later(env.row, ["A nit"])
    assert env.yolo.file_issues([env.row]) == []
    assert not [a for a, _ in forge.calls if a[1] in ("create", "comment")]
    kept = json.loads((env.home / "yolo.json").read_text())["later"]["acme/repo#42"]["items"]
    assert [i["local"] for i in kept] == ["blocked", "not yours"]


def test_only_what_a_model_clears_goes_public(env, monkeypatch):
    import harness
    items = [{"text": "a nit"}, {"text": "a hole"}]
    monkeypatch.setattr(harness, "ask", lambda *a, **k: "[0]")
    assert env.yolo._public(items) == items[:1]
    monkeypatch.setattr(harness, "ask", lambda *a, **k: "")
    with pytest.raises(OSError):
        env.yolo._public(items)
    with pytest.raises(OSError):
        env.yolo._worth(items)


def test_ping_routes_to_yolo_and_the_dial_turns_it_off(env, monkeypatch):
    seen = []
    monkeypatch.setattr(env.yolo, "question", lambda *a: seen.append(a) or "later")
    assert env.greenlight.ping("CI is stuck\nOptions: a | b", key="@stuck:ws:x", ws=["ws"], kind="agent-stuck", ask=True) is None
    assert len(seen) == 1
    env.fullsend.set_min_confidence("balanced")
    assert env.greenlight._yolo_question("t", "@stuck:ws:x", ["ws"], "agent-stuck", True, False, False) is None


def test_ping_records_the_answer_without_asking(env, monkeypatch):
    monkeypatch.undo()
    monkeypatch.setenv("GREENLIGHT_HOME", str(env.home))
    (env.home / "last.json").write_text(json.dumps({"rows": [env.row]}))
    monkeypatch.setattr(env.asks, "compose", lambda *a, **k: None)
    env.greenlight.ping("CI is stuck\nOptions: a | b", key="@stuck:ws:ci_green@abc1234", ws=["ws"], kind="agent-stuck", ask=True)
    rec = env.decisions.load()[-1]
    assert rec["answer_via"] == "auto" and env.decisions.chosen(rec)["id"] == "tell"
    sent = [e for e in env.greenlight.outbox_events() if e.get("record") == rec["id"]]
    assert len(sent) == 1 and sent[0]["auto"] and sent[0]["delivery"] == "board"


def test_a_hung_agent_is_reported_once(env):
    import guardrails
    rec, term = {}, {"handle": "t1"}
    env.row["agent"] = {"state": "working"}
    assert guardrails._escalate(env.row, rec, term, {}, 30) and rec["pinged"]
    assert guardrails._escalate(env.row, rec, term, {}, 30) == []
    assert env.row["next"]["owner"] == "me" and not env.decisions.load()


def test_digest_lists_the_day(env, monkeypatch):
    import autonomy
    monkeypatch.setattr(autonomy, "audit_log", lambda: [{"act": "auto", "provider": "fullsend", "ts": time.time(), "ws": ["ws"], "choice": "Fix the test"}])
    env.yolo.later(env.row, ["Token is logged"])
    env.row["next"] |= {"owner": "me", "action": "unpark it"}
    text = env.yolo.digest([env.row], time.time() - 60)
    assert "ws: Fix the test" in text and "Token is logged (security)" in text and "ws: unpark it" in text
    monkeypatch.setattr(autonomy, "audit_log", list)
    assert "unpark it" in env.yolo.digest([env.row], time.time() + 60)  # still parked on a day with nothing else
    env.row["next"]["owner"] = "agent"
    assert env.yolo.digest([env.row], time.time() + 60) == ""


def test_briefs_tell_agents_nobody_answers(env):
    from orch import briefs
    assert briefs.YOLO_RULE in briefs.brief_rules({"rules": ""}, full_send=True, yolo=True)
    assert briefs.FULL_SEND_RULE in briefs.brief_rules({"rules": ""}, full_send=True)


# ---- a push the gate refused, told in a waiting agent's own words

@pytest.fixture
def refused(env, monkeypatch):
    """env's agent waits, over a commit the push gate recorded as refused for `names`."""
    import audit
    import local_gates
    env.row["agent"] = {"state": "waiting", "since": time.time() * 1000}
    env.names, env.head = ["GenuineFix"], "f00d" * 10
    monkeypatch.setattr(local_gates, "head_sha", lambda path: env.head)
    monkeypatch.setattr(local_gates, "_git", lambda path, *a: "ba5e\n")
    monkeypatch.setattr(audit, "push_objection", lambda row, sha, target: env.names and {"blocked": env.names})

    def go(text="The push was refused again and I can't get it through. How should I go on?"):
        q = ask(env, text, key="wt-ws", kind="agent-waiting")
        env.recs.append({"id": f"r{len(env.recs)}", "key": "wt-ws", "acts": q["acts"], "picked": q["auto"], "answer_via": "auto", "worktree_id": "wt-ws",
                         "answer": q["acts"][0]["label"], "closed": None,
                         "step": env.row["next"]["step"], "sha": SHA, "kind": "agent-waiting", "answered": time.time() - 900, "did": "over",
                         "did_at": time.time() - 600})
        return q["acts"][0]
    env.go = go
    return env


def test_a_weakened_test_the_gate_refused_is_tried_three_times_and_then_parked(refused):
    acts = [refused.go() for _ in range(4)]
    assert [a["id"] for a in acts] == ["tell", "tell", "tell", "park"]
    assert "GenuineFix" in acts[0]["say"] and "Never delete, skip or loosen a test" in acts[0]["say"]
    assert not any(a.get("pushes") for a in acts) and not refused.written["calls"]


def test_an_objection_the_gate_may_pass_goes_through_once_for_that_commit(refused):
    refused.names = ["NoScopeCreep"]
    acts = [refused.go() for _ in range(4)]
    assert [a["label"] for a in acts[2:]] == ["Fix what the gate refused", "Push it as it is"]
    assert refused.yolo.passes_push(refused.row, refused.head, FAILED)
    assert not refused.yolo.passes_push(refused.row, "beef", FAILED)
    assert not refused.yolo.passes_push(refused.row, refused.head, {"ok": False, "failed": [{"contract": "GenuineFix"}]})
    assert refused.go()["id"] == "park"  # it went past the gate once and still isn't out


def test_a_push_that_went_out_starts_the_tries_over(refused):
    for _ in range(3):
        refused.go()
    refused.row["mr"]["sha"] = "def5678"
    assert refused.go()["id"] == "tell"


def test_an_unproven_rewrite_parks_instead_of_going_past_the_gate(refused, monkeypatch):
    refused.names, proven = ["NoScopeCreep"], []
    monkeypatch.setattr(refused.fullsend, "relation", lambda row: "diverged")
    monkeypatch.setattr(refused.fullsend, "rebase_matches", lambda *a: bool(proven))
    for _ in range(3):
        refused.go()
    assert refused.go()["id"] == "park"
    refused.recs.pop()
    proven.append(1)
    assert refused.go()["label"] == "Push it as it is"


@pytest.mark.parametrize("tries", [0, 3])
def test_a_rewritten_branchs_agent_gets_the_answer(refused, monkeypatch, tries):
    """asks.run_answers holds back a push of a rewritten branch until you say yes to it: neither answer may wait for that."""
    refused.names = ["NoScopeCreep"]
    monkeypatch.setattr(refused.fullsend, "relation", lambda row: "diverged")
    monkeypatch.setattr(refused.fullsend, "rebase_matches", lambda *a: True)
    for _ in range(tries):
        refused.go()
    act = refused.go()
    refused.recs[-1] |= {"did": None, "did_at": None, "answered": time.time(), "goal": "Ship it"}
    monkeypatch.setattr(refused.fullsend, "push_approval", lambda *a: None)
    sent = []
    monkeypatch.setattr(refused.asks, "_run_one_answer", lambda rec, row, act, *a: sent.append(act["label"]) or "sent")
    refused.asks.run_answers([refused.row])
    assert sent == [act["label"]]


@pytest.mark.parametrize("names", [["Local checks"], ["Audit unavailable"], ["NoScopeCreep", "GenuineFix"]])
def test_a_failed_gate_is_never_pushed_past(refused, names):
    refused.names = names
    assert [refused.go()["id"] for _ in range(4)] == ["tell", "tell", "tell", "park"]


def test_a_secret_the_gate_found_parks_at_once(refused):
    refused.names = ["SafeToPublish"]
    assert refused.go()["id"] == "park"


def test_only_a_question_about_the_refused_push_is_answered_from_the_gate(refused):
    refused.names = []
    assert refused.go()["label"] == "Decide it and keep going"
    refused.names = ["GenuineFix"]
    assert refused.go("Blue or green for the button?")["label"] == "Decide it and keep going"


def test_the_gates_own_question_about_a_weakened_test_parks(env):
    key = env.fullsend.hold_key(env.row, "f00d", "ahead") + ":audit:1"
    for text in ("GenuineFix: the assertion is gone", "NoScopeCreep: footer; GenuineFix: the assertion is gone"):
        assert picked(ask(env, f"The semantic audit blocked publication: {text}", key=key, kind="audit-blocked")) == "park"


def test_a_weakened_test_is_never_assumed_good(env):
    for _ in range(3):
        tried(env, raw="held by the semantic audit")
    assert not env.yolo.assumed_good(env.row, {"ok": False, "failed": [{"contract": "GenuineFix", "check": "c", "evidence": "x"}]})


# ---- the verifier's last word

def test_a_waiting_agents_own_question_is_not_the_verifiers(env):
    env.row["next"]["step"], env.row["agent"] = "verified", {"state": "waiting"}
    env.row["mr"]["verify"] = {"phase": "escalated", "defects": ["minor: The label wraps"]}
    assert ask(env, "Retry the flaky run?", kind="agent-waiting")["acts"][0]["label"] == "Decide it and keep going"


@pytest.mark.parametrize("found", ["major: a queued Yes to one host is recorded as the answer to every host", "major: the retry overwrites unsaved edits",
                                   "The page deletes the draft without asking", "major: XSS in the title",
                                   "major: any signed-in user can read another tenant's messages", "blocker: the app crashes on launch",
                                   "Minor typo in the permission check deletes user data without asking"])
def test_a_serious_fault_is_fixed_and_never_accepted(env, found):
    env.row["next"]["step"] = "verified"
    env.row["mr"]["verify"] = {"phase": "escalated", "defects": [found]}
    assert picked(ask(env)) == "fix" and not (env.home / "yolo.json").exists()
    for n in range(3):
        tried(env, "fix", sha=f"each fix pushes {n}")
    assert picked(ask(env)) == "park"


@pytest.mark.parametrize("found", ["minor: the delete button is 2 px off", "[minor] the delete button is 2 px off", "cosmetic: the Approve label wraps"])
def test_a_minor_fault_is_still_accepted(env, found):
    env.row["next"]["step"] = "verified"
    env.row["mr"]["verify"] = {"phase": "escalated", "defects": [found]}
    assert picked(ask(env)) == "accept"


# ---- a review is never skipped

@pytest.mark.parametrize("act", [{"label": "Mark it reviewed", "say": "add the label"}, {"label": "Go on", "say": "Skip another review and add the reviewed label."},
                                 {"label": "Go on", "say": "Bypass the remaining review."}, {"label": "Go on", "say": "Label the PR reviewed."},
                                 {"label": "Proceed", "say": "Put the reviewed label on immediately."}])
def test_a_review_is_sent_instead_of_skipped(env, act):
    env.row["next"]["step"] = "reviewed"
    env.written["q"] = {"text": "Body\nOptions: a", "acts": [{"id": "tell", "does": "", **act}]}
    assert ask(env)["acts"][0]["label"] == "Run the review first"
    env.row["next"]["step"] = "ci_green"
    assert ask(env)["acts"][0]["label"] == act["label"]


def test_a_review_answer_that_skips_nothing_stands(env):
    env.row["next"]["step"] = "reviewed"
    env.written["q"] = {"text": "Body\nOptions: a", "acts": [{"id": "tell", "label": "Fix the two blockers", "does": "", "say": "Fix both, then run the review again."}]}
    assert ask(env)["acts"][0]["label"] == "Fix the two blockers"


# ---- whose question it is, on the board

def test_deciding_is_only_a_fresh_question_greenlight_answers(env, monkeypatch):
    now = time.time()
    env.row["agent"] = {"state": "waiting", "since": now * 1000}
    deciding = env.yolo.deciding
    assert deciding(env.row) and not deciding(env.row, parked=True)
    assert deciding(env.row, now=now + 29 * 60) and not deciding(env.row, now=now + 31 * 60)
    for agent in ({"state": "idle"}, {"state": "unsent_draft"}, {"state": "waiting"}, {"asking": {"kind": "trust"}}):
        assert not deciding(env.row | {"agent": env.row["agent"] | {"since": None if agent == {"state": "waiting"} else now * 1000} | agent}), agent
    assert not deciding(env.row | {"next": {"step": "signoff"}}) and not deciding(env.row | {"rebase": {"files": []}})
    with monkeypatch.context() as m:
        m.setattr(env.orchestrate, "held", lambda r: True)
        assert not deciding(env.row)
    env.fullsend.set_min_confidence("bold")
    assert not deciding(env.row)
    env.fullsend.set_min_confidence("yolo")
    env.fullsend.set_member(env.row["path"], "ws", "ws", False, wid="wt-ws")
    assert not deciding(env.row)


def test_the_board_never_waits_on_a_model_or_a_forge(env, monkeypatch):
    """A row the scan didn't judge (live-only, or its forge read failed) has no `_intents`: its goal's words decide."""
    import decide
    monkeypatch.setattr(decide, "configured", lambda: "claude")
    monkeypatch.setattr(decide, "batch", lambda *a, **k: pytest.fail("asked a model"))
    monkeypatch.setattr(env.greenlight, "mr_state", lambda *a, **k: pytest.fail("asked the forge"))
    env.row["agent"] = {"state": "waiting", "since": time.time() * 1000}
    assert env.yolo.deciding(env.row | {"goal": "Pause until #9 merges"})
    assert not env.yolo.deciding(env.row | {"goal": "Ship it (hold)"}) and "_intents" not in env.row


def test_the_board_says_chief_is_deciding(env, monkeypatch):
    import dash
    now = int(time.time())
    agent = {"state": "waiting", "type": "claude", "last": "Blue or green?", "since": now * 1000}
    (env.greenlight.STATE / "last.json").write_text(json.dumps({"ts": now, "rows": [env.row | {"agent": agent}]}))
    comment = ["Ship it"]
    monkeypatch.setattr(dash, "live_agents", lambda *a, **k: {"wt-ws": ({"displayName": "ws", "worktreeId": "wt-ws", "path": env.row["path"],
                                                                         "comment": comment[0], "branch": "refs/heads/feat/x"},
                                                                        {"state": "waiting", "agentType": "claude", "stateStartedAt": now * 1000})})
    p = dash.snapshot()["pucks"][0]
    assert (p["deciding"], p["state"], p["why"], p["full_send_status"]) == (True, "queued", "Chief is deciding", "Chief is deciding")
    comment[0] = "Ship it (parked)"
    p = dash.snapshot()["pucks"][0]
    assert "deciding" not in p and p["state"] == "needs"


def test_ci_green_agent_stuck_defers_while_in_progress_or_base_broken(env):
    """Never burn tries or auto-park on ci_green agent-stuck while a workflow is still in progress (unclassified/infra/flake)
    or every failed signal job is a known outage / red on target; real PR-specific test failures still escalate normally."""
    env.row["next"]["step"] = "ci_green"
    env.row["forge"] = "github"
    for _ in range(3):
        tried(env, "tell", step="ci_green")
    tried(env, "fresh", step="ci_green")  # next non-deferred ask would park

    # 1. In-progress workflow with unclassified or infra failure -> defer ("later"), never park
    env.row["mr"]["ci_phase"] = "ci_running"
    env.row["_ci"] = {"jobs": [{"name": "js-playwright (webkit)", "stage": "tests"}]}
    assert env.yolo.question("ws: a agy dispatch didn't move it", "@stuck:ws:1", ["wt-ws"], "agent-stuck") == "later"
    env.row["_ci"] = {"jobs": [{"name": "macos-swift (swift)", "sig": "s1", "kind": "infra", "infra": "runner"}]}
    assert env.yolo.question("ws: a agy dispatch didn't move it", "@stuck:ws:1", ["wt-ws"], "agent-stuck") == "later"

    # 2. Completed workflow where every signal job is red on main or in an outage -> defer ("later"), never park
    env.row["mr"]["ci_phase"] = None
    env.row["_ci"] = {"jobs": [{"name": "js-playwright (webkit)", "sig": "s2", "kind": "test", "red_on": "main"},
                               {"name": "ci-gate", "sig": "s3", "kind": "unknown"}]}
    assert env.yolo.question("ws: a agy dispatch didn't move it", "@stuck:ws:1", ["wt-ws"], "agent-stuck") == "later"

    env.row["mr"]["ci_phase"] = "ci_running"
    env.row["_ci"]["jobs"].append({"name": "swift", "sig": "s1", "kind": "infra", "infra": "runner"})
    assert env.yolo.question("ws: a agy dispatch didn't move it", "@stuck:ws:1", ["wt-ws"], "agent-stuck") == "later"
    env.row["mr"]["ci_phase"] = None

    # 3. PR-specific test failure (not outage, not red_on, not verified flake) -> still parks once tries + fresh are spent
    env.row["_ci"] = {"jobs": [{"name": "python-and-lint", "sig": "s4", "kind": "test"}]}
    q = env.yolo.question("ws: a agy dispatch didn't move it", "@stuck:ws:1", ["wt-ws"], "agent-stuck")
    assert isinstance(q, dict) and picked(q) == "park"

    # 4. Protected verify/audit job (including an aggregate-named job in a protected stage) -> never deferred while in progress
    env.row["mr"]["ci_phase"] = "ci_running"
    env.row["_ci"] = {"jobs": [{"name": "verify", "stage": "verify", "sig": "s5", "kind": "infra", "infra": "runner"}]}
    q2 = env.yolo.question("ws: a agy dispatch didn't move it", "@stuck:ws:1", ["wt-ws"], "agent-stuck")
    assert isinstance(q2, dict) and picked(q2) == "park"
    env.row["_ci"] = {"jobs": [{"name": "ci-gate", "stage": "verify", "sig": "s5", "kind": "infra", "infra": "runner"},
                               {"name": "macos-swift (swift)", "stage": "CI", "sig": "s1", "kind": "infra", "infra": "runner"}]}
    q3 = env.yolo.question("ws: a agy dispatch didn't move it", "@stuck:ws:1", ["wt-ws"], "agent-stuck")
    assert isinstance(q3, dict) and picked(q3) == "park"

    # 5. Local publication, audit, rebase, dirty-ahead, and rereview holds on ci_green are NEVER deferred,
    #    while answer_open() replays (ask=True) and a workspace named "audit" still defer dispatch-stuck keys.
    env.row["_ci"] = {"jobs": [{"name": "macos-swift (swift)", "sig": "s1", "kind": "infra", "infra": "runner"}]}
    for non_dispatch_key in ("@stuck:ws:publish@abc1234:diverged", "@stuck:ws:publish@abc1234:diverged:audit:deadbeef",
                             "@stuck:ws:dirty-ahead", "@rereview:ws:1"):
        q_hold = env.yolo.question("ws: NoScopeCreep blocked publication of abc1234.", non_dispatch_key, ["wt-ws"], "agent-stuck")
        assert isinstance(q_hold, dict), (non_dispatch_key, q_hold)
    # An interrupted rebase is human-owned via _yours(), and _ci_wait_defer never suppresses its rebase@ key
    assert not env.yolo._ci_wait_defer(env.row, "agent-stuck", "@stuck:ws:rebase@abc1234")
    env.row["rebase"] = {"branch": "feat/x"}
    assert env.yolo.question("ws: rebase paused on conflicts.\nOptions: I'll finish it | Abort", "@stuck:ws:rebase@abc1234", ["wt-ws"], "agent-stuck") == "later"
    env.row.pop("rebase", None)
    saved_recs = list(env.recs)
    env.recs[:] = [*(r | {"answer": r.get("answer", "tell"), "closed": r.get("closed")} for r in saved_recs),
                   {"id": "open-stuck", "key": "@stuck:ws:open1234", "worktree_id": "wt-ws", "via": "ping", "kind": "agent-stuck",
                    "question": "ws: a agy dispatch didn't move it", "options": ["dispatch again", "leave it"],
                    "answer": None, "closed": None, "ts": time.time() - 60}]
    assert env.yolo.answer_open([env.row]) == []
    env.recs[:] = saved_recs
    env.row["card"] = "audit"
    assert env.yolo.question("audit: a agy dispatch didn't move it", "@stuck:audit:123456abcdef", ["wt-ws"], "agent-stuck") == "later"
    assert isinstance(env.yolo.question("audit: publish hold", "@stuck:audit:publish@abc1234:diverged", ["wt-ws"], "agent-stuck"), dict)
    env.row["card"] = "ws"
