"""Next-step suggestions (dash.py suggest): keyed on what the step is written from, the last one shown while a new one
is written, a prompt cut to the facts it reads, and a span that times the run's stages."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import dash  # noqa: E402
import diag  # noqa: E402
import harness  # noqa: E402


def _row(**over) -> dict:
    r = {"id": "w1", "name": "ws", "path": "/nonexistent/ws", "project": "o/r", "goal": "Fix the build",
         "next": {"step": "ci_green", "owner": "agent", "action": "pipeline failed: fix it"},
         "agent": {"state": "none", "type": None, "last": ""},
         "mr": {"iid": 7, "state": "opened", "draft": False, "pipeline": "failed", "conflicts": False, "threads": 0,
                "verify": {"verdict": "fail", "round": 1, "stale": False}},
         "life": {"at": "3.1", "by": "agent", "pile": "agents", "do": "CI failed. Start an agent to fix it."}}
    return r | over


def _cache(name="ws", **entry) -> Path:
    f = dash.DASH / "suggest" / f"{name}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps(entry))
    return f


# ---- 1. the key: only what the step is written from


def test_key_ignores_the_agent_coming_and_going(gl_home):
    k = dash.suggest_key(_row())
    for ag in ("idle", "done", "crashed", "working", "waiting"):
        assert dash.suggest_key(_row(agent={"state": ag, "last": "anything"})) == k, ag
    # lifestage.now()'s overlay for a working or waiting agent is undone (_was): the scan's move is what counts
    overlaid = _row(life={"at": "3.1", "by": "you", "pile": "yours", "do": "Your agent asked you a question",
                          "_was": {"at": "3.1", "by": "agent", "pile": "agents"}})
    assert dash.suggest_key(overlaid) == k
    # the page's sig still moves with the agent: it isn't changed
    p = {"state": "needs", "step": "ci_green", "owner": "agent", "agent": {"state": "idle"}, "mr": {"state": "opened"}}
    assert dash.sig(p) != dash.sig(p | {"agent": {"state": "done"}})


@pytest.mark.parametrize("change", [
    {"next": {"step": "threads", "owner": "agent", "action": "x"}},
    {"next": {"step": "ci_green", "owner": "me", "action": "x"}},
    {"next": {"step": "ci_green", "owner": "agent", "action": "your agent is logged out"}},
    {"goal": "Something else"},
    {"life": {"at": "4.1", "by": "agent"}},
    {"mr": {"iid": 7, "state": "merged"}},
    {"mr": {"iid": 7, "state": "opened", "pipeline": "success", "verify": {"verdict": "fail", "round": 1}}},
    {"mr": {"iid": 7, "state": "opened", "pipeline": "failed", "conflicts": True, "verify": {"verdict": "fail", "round": 1}}},
    {"mr": {"iid": 7, "state": "opened", "pipeline": "failed", "threads": 2, "verify": {"verdict": "fail", "round": 1}}},
    {"mr": {"iid": 7, "state": "opened", "pipeline": "failed", "verify": {"verdict": "fail", "round": 2}}},
    {"mr": {"iid": 7, "state": "opened", "pipeline": "failed", "verify": {"verdict": "pass", "round": 1}}},
])
def test_key_moves_with_the_step(gl_home, change):
    r = _row()
    base = dash.suggest_key(r)
    assert dash.suggest_key({**r, **change}) != base


def test_key_ignores_ci_progress_and_thread_counts(gl_home):
    mr = {"iid": 7, "state": "opened", "pipeline": "pending", "threads": 3, "threads_fingerprint": "f3", "sha": "aaa",
          "failed_jobs": [{"name": "lint", "stage": "test"}], "verify": {"verdict": "fail", "round": 1}}
    k = dash.suggest_key(_row(mr=mr))
    # jobs failing one by one in a pipeline still running, and a new head sha, write nothing new
    assert dash.suggest_key(_row(mr=mr | {"pipeline": "running", "failed_jobs": [{"name": "unit"}], "sha": "bbb"})) == k
    assert dash.suggest_key(_row(mr=mr | {"pipeline": "success", "failed_jobs": []})) == k
    assert dash.suggest_key(_row(mr=mr | {"threads": 1})) == k  # a count alone: the same open threads as far as the key knows


def test_key_moves_with_the_failing_jobs_and_the_open_threads(gl_home):
    """The prompt names the failing job and the thread: a new pipeline failing on other jobs, or other threads open, is a
    new step though step, owner, CI failed and threads-or-not all stay put (no dispatch, no attempt recorded)."""
    mr = {"iid": 7, "state": "opened", "pipeline": "failed", "threads": 2, "threads_fingerprint": "f2", "sha": "aaa",
          "failed_jobs": [{"name": "lint", "stage": "test"}], "verify": {"verdict": "fail", "round": 1}}
    k = dash.suggest_key(_row(mr=mr))
    assert dash.suggest_key(_row(mr=mr | {"failed_jobs": [{"name": "unit-tests", "stage": "test"}], "sha": "bbb"})) != k
    assert dash.suggest_key(_row(mr=mr | {"threads": 3, "threads_fingerprint": "f3"})) != k
    assert dash.suggest_key(_row(mr=mr | {"threads_fingerprint": "f2b"})) != k  # resolved ones replaced by new ones
    # the same jobs in another order, or with other urls, is the same step
    two = mr | {"failed_jobs": [{"name": "lint", "url": "u1"}, {"name": "unit", "url": "u2"}]}
    assert dash.suggest_key(_row(mr=two)) == dash.suggest_key(_row(mr=two | {"failed_jobs": [{"name": "unit", "url": "u3"}, {"name": "lint"}]}))


def test_key_moves_with_attempts_advice_and_a_block(gl_home):
    r = _row()
    base = dash.suggest_key(r)
    assert dash.suggest_key(r, {"count": 1}) != base
    assert dash.suggest_key(r, {"count": 1, "stuck": True}) != dash.suggest_key(r, {"count": 1})
    assert dash.suggest_key(r, None, None) != dash.suggest_key(r, None, "a rule")  # the reply must carry an advice line
    assert dash.suggest_key(r, None, "", {"o/r!7": {"reason": "approval"}}) != dash.suggest_key(r, None, "")


# ---- 2. the cached suggestion: fresh for this key, else shown stale


def test_fields_fresh_under_the_key_though_sig_moved(gl_home):
    key = dash.suggest_key(_row(), None, "")
    _cache(key=key, sig="older-sig", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)
    f = dash.suggestion_fields("ws", _row(agent={"state": "done"}), None, "", None, "new-sig")
    assert f == {"suggest_key": key, "suggestion": {"label": "Fix lint", "prompt": "Fix the lint job.", "advice": ""}}


def test_fields_stale_when_the_step_moved(gl_home):
    _cache(key="other", sig="s", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)
    f = dash.suggestion_fields("ws", _row(), None, "", None, "s")
    assert f["suggestion"] is None and f["suggestion_stale"] == {"label": "Fix lint", "prompt": "Fix the lint job."}


def test_fields_old_entry_without_key_matches_on_sig(gl_home):
    _cache(sig="s1", label="Mark ready", prompt="Mark !7 ready.")
    assert dash.suggestion_fields("ws", _row(), None, "", None, "s1")["suggestion"]["label"] == "Mark ready"
    f = dash.suggestion_fields("ws", _row(), None, "", None, "s2")
    assert f["suggestion"] is None and f["suggestion_stale"]["prompt"] == "Mark !7 ready."
    # the sidebar's rows have no sig: an entry with none is never fresh by a missing one
    assert dash.suggestion_fields("ws", _row(), None, "", None, None)["suggestion"] is None


def test_fields_never_show_a_cached_model_error(gl_home):
    _cache(sig="x", label="", prompt="There's an issue with the selected model (m).", advice="")
    f = dash.suggestion_fields("ws", _row(), None, "", None, "s")
    assert f["suggestion"] is None and "suggestion_stale" not in f
    assert "suggestion_stale" not in dash.suggestion_fields("nothing-cached", _row(), None, "", None, "s")


def test_dispatch_moves_the_cache_aside_and_it_still_shows(gl_home):
    key = dash.suggest_key(_row(), None, "")
    f = _cache(key=key, sig="s", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)
    dash._clear_suggest_cache("ws")
    assert not f.exists()  # invalidated: the next snapshot never carries it as current
    out = dash.suggestion_fields("ws", _row(), None, "", None, "s")
    assert out["suggestion"] is None and out["suggestion_stale"]["label"] == "Fix lint"
    dash._clear_suggest_cache("ws")  # nothing cached: a no-op
    dash._clear_suggest_cache("")


# ---- suggest(): cache hits by key, a span per call


def _events(kind):
    f = diag.path()
    return [e for e in map(json.loads, f.read_text().splitlines()) if e.get("kind") == kind] if f.exists() else []


def _puck(**over):
    p = {"name": "ws", "path": "/nonexistent/ws", "project": "o/r", "sig": "sig-now", "suggest_key": "key-now",
         "advice": "", "step": "ci_green", "owner": "agent", "agent": {"state": "done"}, "mr": None, "goal": "g"}
    return p | over


def test_suggest_hit_by_key_answers_with_the_current_sig(gl_home):
    _cache(key="key-now", sig="sig-then", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [_puck()]}), \
            mock.patch.object(dash, "ask", side_effect=AssertionError("asked the model for a step it has")):
        out = dash.suggest("ws")
    assert (out["label"], out["sig"], out["key"]) == ("Fix lint", "sig-now", "key-now")
    ev = _events("suggest")[-1]
    assert ev["op"] == "hit" and ev["ok"] is True and isinstance(ev["snap_secs"], int | float) and "ws_h" in ev
    assert "facts_secs" not in ev


def test_suggest_migrates_an_entry_from_before_the_key(gl_home):
    f = _cache(sig="sig-now", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [_puck()]}), \
            mock.patch.object(dash, "ask", side_effect=AssertionError("asked again")):
        assert dash.suggest("ws")["key"] == "key-now"
    assert json.loads(f.read_text())["key"] == "key-now"


def test_suggest_asks_writes_the_key_and_times_the_stages(gl_home):
    seen = {}

    def ask(prompt, model, effort, fallbacks=None, slot=None, timing=None):
        seen.update(prompt=prompt, slot=slot)
        timing.update(tries=1, harness="claude", wall_secs=4.0, startup_secs=1.5, model_secs=2.0, turn_secs=2.5, in_tokens=900, out_tokens=40)
        return "Fix lint job\nFix the gofmt error in x.go and push."

    with mock.patch.object(dash, "snapshot", return_value={"pucks": [_puck()]}), \
            mock.patch.object(dash, "suggest_facts", return_value={"puck": {"step": "ci_green"}}), mock.patch.object(dash, "ask", ask):
        out = dash.suggest("ws")
    assert out == {"name": "ws", "sig": "sig-now", "key": "key-now", "prompt": "Fix the gofmt error in x.go and push.",
                   "label": "Fix lint job", "advice": ""}
    assert seen["slot"] == "suggest" and seen["prompt"].endswith('Facts:\n{"puck": {"step": "ci_green"}}')
    assert json.loads((dash.DASH / "suggest" / "ws.json").read_text())["key"] == "key-now"
    ev = _events("suggest")[-1]
    assert ev["op"] == "asked" and ev["harness"] == "claude" and ev["prompt_chars"] == len(seen["prompt"])
    assert all(isinstance(ev[k], int | float) for k in ("snap_secs", "facts_secs", "ask_secs", "wall_secs", "startup_secs",
                                                            "model_secs", "turn_secs", "in_tokens", "out_tokens", "tries"))
    assert not any(isinstance(v, str) and ("gofmt" in v or v == "ws") for v in ev.values())  # no free text, no names


def test_stale_marker_prevents_snapshot_dispatch(gl_home):
    row = _row()
    _cache(key=dash.suggest_key(row), label="Fix lint", prompt="Old", advice="", ok=True, stale=True)
    assert dash.suggestion_fields("ws", row, None, None, None)["suggestion"] is None


def test_suggest_retries_incomplete_cache(gl_home):
    _cache(key="key-now", label="Fix lint", prompt="", advice="", ok=True)
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [_puck()]}), \
            mock.patch.object(dash, "suggest_facts", return_value={}), mock.patch.object(dash, "ask", return_value="Fix lint"):
        assert dash.suggest("ws")["prompt"] == "Fix lint"


def test_suggest_failed_run_is_an_error_with_the_key(gl_home):
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [_puck()]}), \
            mock.patch.object(dash, "suggest_facts", return_value={}), mock.patch.object(dash, "ask", return_value=""):
        out = dash.suggest("ws")
    assert "error" in out and out["key"] == "key-now" and not (dash.DASH / "suggest" / "ws.json").exists()
    assert _events("suggest")[-1]["op"] == "failed"
    with mock.patch.object(dash, "snapshot", return_value={"pucks": []}):
        assert "error" in dash.suggest("gone")
    assert _events("suggest")[-1]["op"] == "gone"


# ---- 3. a smaller prompt


def _big_puck():
    return {"name": "ws", "path": "/nonexistent/ws", "project": "o/r", "goal": "Fix the build", "state": "raised", "why": "CI failed",
            "step": "ci_green", "owner": "agent", "action": "pipeline failed", "advice": None, "steps": ["mr_open", "ci_green"],
            "step_index": 1, "attempts": {"count": 1, "reason": "no new commit"}, "branch": "b", "blocking": None,
            "overlaps": [{"file": f"f{i}.py", "hunk": "x" * 200} for i in range(100)], "activity": [{"t": "y" * 300}] * 40,
            "moves": [{"kind": "ci", "brief": "z" * 2000}], "suggestion": {"label": "Old", "prompt": "An older step"},
            "step_meta": {"qa": {"req": "QA sign-off"}}, "agentSessions": [1], "resume": {"x": 1},
            "life": {"stage_name": "Build", "sub_name": "CI", "holder": "an agent", "pile": "agents", "by": "agent",
                     "do": "CI failed on lint. Start an agent to fix it.", "checks": [{"x": "y" * 500}], "suggestion": {"label": "Fix CI"}},
            "agent": {"state": "done", "type": "claude", "last": "q" * 5000 + "the end", "pane_key": "k"},
            "mr": {"iid": 7, "ref": "!7", "title": "T", "state": "opened", "pipeline": "failed", "threads": 1, "web_url": "u",
                   "verify": {"verdict": "fail", "thumbs": ["data" * 50000]}}}


def test_suggest_puck_keeps_what_the_prompt_names(gl_home):
    pk = dash.suggest_puck(_big_puck())
    for k in ("overlaps", "activity", "moves", "suggestion", "agentSessions", "resume", "path", "step_meta"):
        assert k not in pk, k  # page furniture, and the last suggestion never feeds the next one
    assert pk["life"]["do"].startswith("CI failed on lint") and "checks" not in pk["life"] and "suggestion" not in pk["life"]
    assert pk["attempts"]["count"] == 1 and pk["mr"]["iid"] == 7 and "verify" not in pk["mr"] and pk["step"] == "ci_green"
    assert pk["agent"]["last"] == "q" * 5000 + "the end"  # under the 6000-char cap: whole
    assert len(dash.suggest_puck(_big_puck() | {"agent": {"last": "q" * 9000}})["agent"]["last"]) == 6000
    assert dash.suggest_puck(_big_puck() | {"step": "qa"})["step_meta"] == {"req": "QA sign-off"}


def test_suggest_extras_keep_failing_jobs_and_drop_screenshots(gl_home):
    jobs = [{"name": f"j{i}", "stage": "test", "status": "success"} for i in range(50)] + [{"name": "lint", "stage": "lint", "status": "failed"}]
    f = dash.suggest_extras([{"ts": "t", "text": "h" * 1000}] * 30, {"commits": [{"sha": "a", "ts": "t", "subject": "s"}] * 15,
                                                                   "files": [{"path": "p", "add": 1, "del": 0}] * 12},
                            [{"approach": "a"}] * 9, {"pipeline": "failed", "jobs": jobs, "unresolved": 2, "updated": "x", "labels": ["l"]},
                            {"verdict": "fail", "round": 2, "defects": ["d" * 900] * 9, "thumbs": ["img" * 10000], "screenshots": ["s"]})
    assert f["mr_live"]["jobs"] == [jobs[-1]] and f["mr_live"]["jobs_passed"] == 50 and f["mr_live"]["unresolved"] == 2
    assert len(f["history"]) == 8 and len(f["history"][0]["text"]) == 200
    assert len(f["git"]["commits"]) == 5 and len(f["git"]["files"]) == 6 and len(f["failed_approaches"]) == 5
    assert "thumbs" not in f["verify"] and "screenshots" not in f["verify"] and len(f["verify"]["defects"]) == 6
    assert len(f["verify"]["defects"][0]) == 300 and f["verify"]["round"] == 2
    assert dash.suggest_extras([], {}, None, None, None) == {"history": []}


def test_suggest_facts_is_far_smaller_than_facts(gl_home):
    big = _big_puck()
    with mock.patch.object(dash, "mr_facts", return_value={"pipeline": "failed", "jobs": [], "unresolved": 1}) as mf, \
            mock.patch.object(dash.greenlight, "verify_status", return_value={"verdict": "fail", "thumbs": ["x" * 100000]}):
        f = dash.suggest_facts(big)
    assert mf.call_args.args[:2] == ("o/r", 7)
    assert f["puck"]["step"] == "ci_green" and f["mr_live"]["pipeline"] == "failed" and f["verify"] == {"verdict": "fail"}
    assert len(json.dumps(f)) < 8000 < len(json.dumps(big))  # facts() cut this at 30 000 chars, mostly overlaps and thumbs; 5000 is the last message


def test_suggest_prompt_caps_the_facts(gl_home):
    p = dash.suggest_prompt({"advice": None, "attempts": {"count": 1}}, {"x": "y" * 50000})
    assert "Advice:" in p and "Prior attempt" in p and len(p) < dash.SUGGEST_FACTS_MAX + 4000
    assert "Advice:" not in dash.suggest_prompt({"advice": "rule"}, {})


# ---- 4. the model run's stages


def test_timed_claude_run_reports_its_stages(gl_home, monkeypatch):
    monkeypatch.setattr(harness, "binary", lambda n: n)
    seen = []
    result = {"type": "result", "is_error": False, "result": "Fix lint\nDo it.", "duration_ms": 2500, "duration_api_ms": 2000,
              "usage": {"input_tokens": 10, "cache_read_input_tokens": 800, "cache_creation_input_tokens": 90, "output_tokens": 30}}

    def run(cmd, **kw):
        seen.append(cmd)
        return harness.subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(result), stderr="")
    monkeypatch.setattr(harness.subprocess, "run", run)
    timing: dict = {}
    assert harness.ask("p", "claude-haiku-5-5", effort="low", fallbacks=[], timing=timing) == "Fix lint\nDo it."
    assert seen[-1][:4] == ["claude", "-p", "--output-format", "json"]
    assert timing["tries"] == 1 and timing["harness"] == "claude" and timing["model_secs"] == 2.0 and timing["turn_secs"] == 2.5
    assert timing["in_tokens"] == 900 and timing["out_tokens"] == 30 and timing["startup_secs"] >= 0 and timing["wall_secs"] >= 0
    # Untimed runs still decode the result so a provider error can't become a suggestion.
    assert harness.ask("p", "claude-haiku-5-5", fallbacks=[]) == "Fix lint\nDo it."
    assert seen[-1][:4] == ["claude", "-p", "--output-format", "json"]
    # an error result is no answer, even on exit 0
    result.update(is_error=True, result="There's an issue with the selected model")
    assert harness.ask("p", "claude-haiku-5-5", fallbacks=[], timing={}) == ""
    assert harness.ask("p", "claude-haiku-5-5", fallbacks=[]) == ""


def test_timing_for_other_harnesses_is_wall_time(gl_home):
    assert harness.timed_argv("codex", ["codex", "exec", "-"]) == ["codex", "exec", "-"]
    assert harness.timed_argv("claude", ["claude", "-p", "--tools", ""]) == ["claude", "-p", "--output-format", "json", "--tools", ""]
    t: dict = {}
    harness.record_timing(t, "codex", "plain text", 3.0)
    harness.record_timing(t, "claude", "not json", 1.0)
    assert t == {"tries": 2, "harness": "claude", "wall_secs": 1.0}
    assert harness.answer("claude", "plain\n", timed=True) == "plain\n"  # a reply that isn't the JSON result passes as is
    assert harness.answer("claude", json.dumps({"type": "result", "result": None}), timed=True) == ""
    # a warning line ahead of the result still finds it; JSON that isn't a result is no answer, never a prompt
    assert harness.answer("claude", 'warn: slow disk\n{"type": "result", "result": "ok"}', timed=True) == "ok"
    assert harness.answer("claude", '{"type": "system", "subtype": "init"}', timed=True) == ""
    assert harness.answer("claude", '{"result": "half', timed=True) == ""
    assert harness.answer("claude", "plain\n", timed=False) == "plain\n"


def test_timed_json_never_reads_as_a_limit(gl_home):
    """fallback_reason sees the JSON result on a failed run: its usage keys aren't a limit, a limit message still is."""
    ok = {"type": "result", "is_error": False, "result": "x", "duration_ms": 1, "duration_api_ms": 1,
          "usage": {"input_tokens": 4, "cache_creation_input_tokens": 2048, "cache_read_input_tokens": 11022, "output_tokens": 38,
                    "service_tier": "standard"}, "modelUsage": {"claude-haiku-5-5": {"inputTokens": 4, "costUSD": 0.002}}}
    assert harness.fallback_reason("\n" + json.dumps(ok)) is None
    assert harness.fallback_reason("\n" + json.dumps(ok | {"is_error": True, "result": "You've hit your 5-hour limit"})) == "rate_limit"


@pytest.mark.parametrize("cap", ["5-hour limit reached \u2219 resets 3am", "Weekly limit reached \u2219 resets Mon",
                                 "Usage limit reached for Opus"])
def test_timed_claude_at_its_cap_falls_back_and_records_it(gl_home, monkeypatch, cap):
    """A timed claude run prints its limit inside its JSON result (exit 1, one line): the anchored limit patterns must
    still read it, so the next harness answers and claude's cooldown is recorded."""
    monkeypatch.setattr(harness, "binary", lambda n: n)
    monkeypatch.setattr(harness, "installed", lambda n: n in ("claude", "codex"))
    monkeypatch.setattr(harness, "_takes_flag", lambda *a, **kw: False)
    monkeypatch.setenv("CODEX_HOME", str(gl_home / "codex"))
    seen = []
    capped = {"type": "result", "subtype": "success", "is_error": True, "result": cap, "duration_ms": 300, "duration_api_ms": 0,
              "usage": {"input_tokens": 0, "output_tokens": 0}}

    def run(cmd, **kw):
        seen.append(cmd[0])
        if cmd[0] == "claude":
            return harness.subprocess.CompletedProcess(cmd, 1, stdout=json.dumps(capped) + "\n", stderr="")
        events = [{"type": "item.completed", "item": {"type": "agent_message", "text": "Fix lint\nDo it.\n"}}, {"type": "turn.completed"}]
        return harness.subprocess.CompletedProcess(cmd, 0, stdout="".join(json.dumps(e) + "\n" for e in events), stderr="")  # codex exec --json
    monkeypatch.setattr(harness.subprocess, "run", run)
    timing: dict = {}
    assert harness.ask("p", "claude-haiku-5-5", effort="low", fallbacks=["gpt-6.2-sol@low"], timing=timing) == "Fix lint\nDo it.\n"
    assert [c for c in seen if c != "git"] == ["claude", "codex"] and timing["tries"] == 2 and harness.is_capped("claude") == "cooldown"


def test_center_and_basement_compute_the_same_key(gl_home):
    """The Basement card takes an answer as current only under its row's suggest_key: it must be the snapshot puck's."""
    row = _row(id="w1", card="ws", mr={"iid": 7, "state": "opened", "pipeline": "failed", "threads": 1, "verify": {"verdict": "fail", "round": 1}})
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    w = {"worktreeId": "w1", "displayName": "ws", "path": row["path"], "repo": "o/r", "branch": "refs/heads/b", "comment": row["goal"],
         "agents": [{"state": "done", "updatedAt": 1}]}
    pk = dash.snapshot(live={"w1": (w, {"state": "done"})})["pucks"][0]
    tr = next(t for t in dash.trees(listings={"native": [w]}) if t.get("puck") == "ws")
    assert pk["suggest_key"] == tr["suggest_key"] and len(pk["suggest_key"]) == 12
    _cache(key="older", sig="x", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)
    pk = dash.snapshot(live={"w1": (w, {"state": "done"})})["pucks"][0]
    tr = next(t for t in dash.trees(listings={"native": [w]}) if t.get("puck") == "ws")
    assert pk["suggestion"] is None and pk["suggestion_stale"] == tr["suggestion_stale"] == {"label": "Fix lint", "prompt": "Fix the lint job."}
    _cache(key=pk["suggest_key"], sig="x", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)
    assert dash.snapshot(live={"w1": (w, {"state": "done"})})["pucks"][0]["suggestion"]["label"] == "Fix lint"
    tr = next(t for t in dash.trees(listings={"native": [w]}) if t.get("puck") == "ws")
    assert "suggestion" not in tr and "suggestion_stale" not in tr  # current: the card asks dash.py suggest, a cache hit


@pytest.mark.parametrize("live", [
    {"state": "done", "said": "SAID"},                      # sits on the question it asked: held as waiting in both
    {"state": "done", "said": "it said more since"},        # moved on: no hold in either
    {"state": "working", "shells": 1, "said": "SAID"},      # only its background shells run: still on its question
    {"state": "working", "said": "SAID"},                   # a new turn
    {"state": "idle", "said": "SAID"},
])
def test_center_and_basement_keys_agree_on_a_reply_ask_with_a_dispatch(gl_home, live):
    """snapshot() holds a reply ask over the live agent (hold_reply) before counting attempts, and a waiting agent's newest
    dispatch is in progress: trees() must count the same, or the Basement card never takes the answer as current."""
    import ade_common
    import ws_state
    said = "I drafted it. Should I use the cache, A or B?"
    live = {k: (said if v == "SAID" else v) for k, v in live.items()}
    row = _row(id="w1", card="ws", mr=None, next={"step": "code", "owner": "me", "action": "review it"}, life=None,
               agent={"state": "waiting", "type": "claude", "last": said,
                      "asking": {"kind": "reply", "text": "A or B?", "said_h": ade_common.said_hash(said)}})
    (gl_home / "last.json").write_text(json.dumps({"ts": 1, "rows": [row]}))
    ws_state.record_attempt("ws", step="code", sig="code@abc", agent="claude", source="center")
    w = {"worktreeId": "w1", "displayName": "ws", "path": row["path"], "repo": "o/r", "branch": "refs/heads/b", "comment": row["goal"],
         "agents": [{**live, "updatedAt": 1}]}
    pk = dash.snapshot(live={"w1": (w, live)})["pucks"][0]
    tr = next(t for t in dash.trees(listings={"native": [w]}) if t.get("puck") == "ws")
    assert pk["suggest_key"] == tr["suggest_key"], (pk["agent"]["state"], pk.get("attempts"), tr["agent"], tr.get("attempts"))
    count = lambda x: ((x.get("attempts") or {}).get("count"), bool((x.get("attempts") or {}).get("stuck")))  # noqa: E731
    assert count(pk) == count(tr) and pk["advice"] == tr["advice"]  # the key's inputs (the attempt's summary is the agent's text)


@pytest.mark.parametrize("field", ["sha", "target_branch", "approvals_required", "approvals"])
def test_failed_ci_key_binds_fix_to_target(gl_home, field):
    row = _row()
    assert dash.suggest_key(row) != dash.suggest_key(row | {"mr": row["mr"] | {field: "changed"}})


def test_suggest_fast_cache_path_skips_live_snapshot(gl_home, tmp_path):
    """Warm suggest cache hit validates directly against last.json without calling snapshot(full=True)."""
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    row = _row(path=str(ws_dir))
    (gl_home / "last.json").write_text(json.dumps({"ts": 100, "rows": [row]}))
    dash.clear_caches()
    adv = dash.advice(row)
    key = dash.suggest_key(row, None, adv, None)
    _cache(key=key, sig="old-sig", label="Fix lint", prompt="Fix the lint job.", advice="", ok=True)

    with mock.patch.object(dash, "snapshot", side_effect=AssertionError("live snapshot should not run on fast cache hit")), \
            mock.patch.object(dash, "ask", side_effect=AssertionError("model should not run on cache hit")):
        out = dash.suggest("ws")
    assert out["label"] == "Fix lint" and out["prompt"] == "Fix the lint job." and out["key"] == key
    ev = _events("suggest")[-1]
    assert ev["op"] == "hit" and "facts_secs" not in ev


def test_suggest_facts_gathers_sources_in_parallel(gl_home):
    """On cache miss, suggest_facts runs history, git_facts, mr_facts, and verify_status concurrently."""
    import threading

    barrier = threading.Barrier(4, timeout=3.0)

    def _wait(ret):
        barrier.wait()
        return ret

    puck = _big_puck()
    with mock.patch.object(dash, "history", side_effect=lambda _n: _wait([])), \
            mock.patch.object(dash, "git_facts", side_effect=lambda _p: _wait({"commits": [], "files": []})), \
            mock.patch.object(dash, "mr_facts", side_effect=lambda *a: _wait({"pipeline": "failed", "jobs": [], "unresolved": 1})), \
            mock.patch.object(dash.greenlight, "verify_status", side_effect=lambda *a: _wait({"verdict": "fail"})):
        out = dash.suggest_facts(puck)
    assert out["mr_live"]["pipeline"] == "failed" and out["verify"]["verdict"] == "fail"


def test_suggest_key_and_cache_isolate_same_name_across_repos(gl_home, tmp_path):
    """Two repos sharing a workspace name produce distinct suggest_keys and never bleed cached or stale prompts."""
    dir_a, dir_b = tmp_path / "first" / "fix-ci", tmp_path / "second" / "fix-ci"
    dir_a.mkdir(parents=True)
    dir_b.mkdir(parents=True)
    row_a = _row(id="wa", name="fix-ci", project="org/first", path=str(dir_a))
    row_b = _row(id="wb", name="fix-ci", project="org/second", path=str(dir_b))
    key_a = dash.suggest_key(row_a, None, "", None)
    key_b = dash.suggest_key(row_b, None, "", None)
    assert key_a != key_b

    puck_a = _puck(name="fix-ci", project="org/first", path=str(dir_a), sig="same-sig", suggest_key=key_a)
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [puck_a]}), \
            mock.patch.object(dash, "suggest_facts", return_value={}), \
            mock.patch.object(dash, "ask", return_value="Run FIRST\nPrompt for first only"):
        out_a = dash.suggest("fix-ci")
    assert out_a["key"] == key_a and out_a["prompt"] == "Prompt for first only"
    cached = json.loads((dash.DASH / "suggest" / "fix-ci.json").read_text())
    assert cached["path"] == str(dir_a) and cached["project"] == "org/first"

    # After A is removed and B is scanned (even with an identical sig), B gets neither suggestion nor suggestion_stale from A.
    fields_b = dash.suggestion_fields("fix-ci", row_b, None, "", None, "same-sig")
    assert fields_b == {"suggest_key": key_b, "suggestion": None}

    # Moving A's cache to prev/ still must not surface A's prompt as suggestion_stale on B.
    dash._clear_suggest_cache("fix-ci")
    assert "suggestion_stale" not in dash.suggestion_fields("fix-ci", row_b, None, "", None, "same-sig")

    # Even if an old/tampered cache shares B's key while tagged with A's path, fast cache and direct suggest reject it.
    (gl_home / "last.json").write_text(json.dumps({"ts": 100, "rows": [row_b]}))
    dash.clear_caches()
    _cache("fix-ci", key=key_b, sig="same-sig", path=str(dir_a), project="org/first",
           label="Run FIRST", prompt="Prompt for first only", advice="", ok=True)
    puck_b = _puck(name="fix-ci", project="org/second", path=str(dir_b), sig="same-sig", suggest_key=key_b)
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [puck_b]}), \
            mock.patch.object(dash, "suggest_facts", return_value={}), \
            mock.patch.object(dash, "ask", return_value="Run SECOND\nPrompt for second only"):
        out_b = dash.suggest("fix-ci")
    assert out_b["label"] == "Run SECOND" and out_b["prompt"] == "Prompt for second only"

    # Keyless legacy migration writes only the key and subsequent cache hits never stamp unverified path/project.
    (gl_home / "last.json").unlink()
    dash.clear_caches()
    legacy = _cache("fix-ci", sig="same-sig", label="Legacy", prompt="Legacy prompt", advice="", ok=True)
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [puck_b]}), \
            mock.patch.object(dash, "ask", side_effect=AssertionError("should migrate keyless cache")):
        dash.suggest("fix-ci")
    migrated = json.loads(legacy.read_text())
    assert migrated["key"] == key_b and "path" not in migrated and "project" not in migrated
    with mock.patch.object(dash, "snapshot", return_value={"pucks": [puck_b]}), \
            mock.patch.object(dash, "ask", side_effect=AssertionError("should hit keyed cache")):
        dash.suggest("fix-ci")
    after_hit = json.loads(legacy.read_text())
    assert after_hit["key"] == key_b and "path" not in after_hit and "project" not in after_hit


