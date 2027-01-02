"""Per-step model routing, the fleet concurrency cap, quota-headroom throttling and the stall watchdog (guardrails.py)."""
import json
import os
import subprocess
import time
from unittest import mock

import pytest

import ade
import ade_basement
import ade_common
import greenlight
import guardrails
import harness
import orchestrate
import ws_state

ROUTING = {"steps": {"mr_open": ["claude:opus"], "ci_green": ["codex"], "no_conflicts": ["claude:sonnet", "codex"],
                     "threads": ["claude:opus"]},
           "repos": {"my-repo": {"ci_green": ["claude:sonnet"]}}}


def row(name, step="ci_green", project="octo/app", agent=None, mr=False, **kw):
    r = {"id": f"id-{name}", "name": name, "path": kw.pop("path", "/nonexistent"), "branch": name, "project": project,
         "forge": "github", "goal": f"Merge #1: {name}", "comment": "", "linked_mr": None,
         "agent": agent or {"state": "none", "type": None, "last": ""},
         "next": {"step": step, "owner": kw.pop("owner", "agent"), "action": kw.pop("action", "Fix CI"), **kw.pop("nxt", {})},
         "life": {"at": "2.1"}}
    if mr:
        r["mr"] = {"iid": 1, "ref": "#1", "web_url": "https://example.test/pr/1", "title": name, "state": "opened",
                   "sha": "abc", "source_branch": name, "target_branch": "main"}
    return r | kw


@pytest.fixture()
def cfg(signed_in_agents, gl_home, monkeypatch):
    greenlight.CONFIG["agents"] = ["claude", "codex"]
    monkeypatch.setitem(orchestrate.OPTS, "max_dispatch", 5)
    monkeypatch.setitem(orchestrate.OPTS, "max_concurrent_agents", None)
    monkeypatch.setitem(orchestrate.OPTS, "quota_throttle_pct", None)
    events = []
    monkeypatch.setattr(guardrails.diag, "event", lambda kind, **f: events.append({"kind": kind, **f}))
    monkeypatch.setattr(orchestrate.diag, "event", lambda kind, **f: events.append({"kind": kind, **f}))
    return events


# ---- routing resolution ------------------------------------------------------------------------------------------------

def test_parse_specs():
    assert guardrails.parse("codex") == ("codex", None)
    assert guardrails.parse("Claude") == ("claude", None)
    assert guardrails.parse("claude:opus") == ("claude", "opus")
    assert guardrails.parse("Claude:opus") == ("claude", "opus")
    assert guardrails.parse("antigravity:gemini-4-neon-high") == ("agy", "gemini-4-neon-high")
    assert guardrails.parse("opencode:anthropic/claude-sonnet-4") == ("opencode", "anthropic/claude-sonnet-4")
    assert guardrails.parse("claude-sonnet-5-5") == ("claude", "claude-sonnet-5-5")
    assert guardrails.parse("codex:gpt-5.5-codex") == ("codex", "gpt-5.5-codex")
    for bad in ("opus", "", "  ", "-rf", "--model=x", "nosuch:model", None, 3, "claude:opus; rm -rf",
                "claude:--dangerous", "claude:-x", "claude:", "agy:--evil"):
        assert guardrails.parse(bad) is None, bad


def test_route_resolution_order(cfg):
    greenlight.CONFIG["routing"] = ROUTING
    assert guardrails.candidates(row("a", "ci_green", project="grp/my-repo")) == ([("claude", "sonnet")], "repo")
    assert guardrails.candidates(row("b", "ci_green", project="my-repo")) == ([("claude", "sonnet")], "repo")
    assert guardrails.candidates(row("c", "ci_green")) == ([("codex", None)], "step")  # another repo: the step's list
    assert guardrails.candidates(row("d", "no_conflicts", project="grp/my-repo")) == ([("claude", "sonnet"), ("codex", None)], "step")
    assert guardrails.candidates(row("e", "merge")) == ([("claude", None), ("codex", None)], "agents")  # unrouted step
    greenlight.CONFIG["routing"] = {"steps": {"ci_green": ["nonsense", "-x"]}}
    assert guardrails.candidates(row("f", "ci_green"))[1] == "agents"  # nothing valid: the fallback, never an empty list
    greenlight.CONFIG["routing"] = "junk"
    assert guardrails.candidates(row("g", "ci_green"))[1] == "agents"


def test_route_order_lead_and_verifier(cfg):
    greenlight.CONFIG["routing"] = ROUTING
    card = ws_state.load("x")
    assert orchestrate.route_order(row("a", "no_conflicts"), card) == [("claude", "sonnet"), ("codex", None)]
    handed = row("b", "no_conflicts", nxt={"agent": "codex"})  # out of tokens: the named agent leads, the rest follow
    assert orchestrate.route_order(handed, card) == [("codex", None), ("claude", "sonnet")]
    assert orchestrate.route_order(row("c", "threads", nxt={"agent": "codex"}), card) == [("codex", None), ("claude", "opus")]
    assert orchestrate.route_order(row("d", "no_conflicts"), card, exhausted={"claude"}) == [("codex", None)]
    greenlight.CONFIG.pop("routing")
    assert orchestrate.route_order(row("e"), card) == [("claude", None), ("codex", None)]  # unrouted: as before


def test_route_order_and_dispatch_lead_with_prompt_pick(cfg, monkeypatch):
    import dash  # noqa: PLC0415
    greenlight.CONFIG["routing"] = ROUTING
    card = ws_state.load("x")
    dash.settings("prompt-agent-set", "app/conflicts", json.dumps({"model": "codex:gpt-5.5", "effort": "high"}))
    # Settings › Repositories › Prompts' pick beats routing's lead and stands in for codex's default; routing's models follow
    assert orchestrate.route_order(row("p", "no_conflicts", mr=True), card) == [("codex", "gpt-5.5"), ("claude", "sonnet")]
    handed = row("q", "no_conflicts", mr=True, nxt={"agent": "claude"})  # a handoff (out of tokens) still leads; the pick follows
    assert orchestrate.route_order(handed, card) == [("claude", "sonnet"), ("codex", "gpt-5.5")]
    assert orchestrate.route_order(row("r", "no_conflicts"), card)[0] == ("claude", "sonnet")  # no MR: no prompt kind runs
    launched = []
    _dispatch_env(monkeypatch, launched)

    def fake_launch(agent, wid, prompt, model=None, effort=None):
        launched.append((agent, model, effort))
        if agent == "codex":
            raise RuntimeError("orca agent launch: You've hit your usage limit")
    monkeypatch.setattr(orchestrate, "launch", fake_launch)
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: "same")  # the MR didn't move before the fallback
    monkeypatch.setattr(orchestrate, "scanned_mr_state", lambda r: "same")
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": []})
    r = row("ws", "no_conflicts", mr=True)
    r["card"] = "ws"
    assert orchestrate.dispatch(r, ws_state.load("ws")) == ("claude", "")
    assert launched == [("codex", "gpt-5.5", "high"), ("claude", "sonnet", None)]  # the fallback never gets the pick's effort
    assert [e.get("model") for e in cfg if e.get("guard") == "routing"] == ["sonnet"]  # the pick's launch isn't a routing one
    dash.settings("prompt-agent-set", "app/conflicts", "{}")


def test_verify_builder_fix_skips_verify_prompt_pick(cfg):
    import dash  # noqa: PLC0415
    greenlight.CONFIG["routing"] = ROUTING
    card = ws_state.load("v")
    dash.settings("prompt-agent-set", "app/verify", json.dumps({"model": "codex:gpt-5.5", "effort": "high"}))
    ver = row("v", "verified", mr=True)
    assert orchestrate.prompt_pick(ver) == ("codex", "gpt-5.5", "high")
    assert orchestrate.route_order(ver, card)[0] == ("codex", "gpt-5.5")
    fix = {**ver, "mr": {**ver["mr"], "verify": {"phase": "fix", "defects": ["failed check"]}}}
    assert orchestrate.prompt_pick(fix) is None  # builder fix must not inherit the verifier prompt's pick
    assert orchestrate.route_order(fix, card) == [("claude", None), ("codex", None)]
    dash.settings("prompt-agent-set", "app/verify", "{}")


def _dispatch_env(monkeypatch, launched, fail=(), *, live=None):
    def fake_launch(agent, wid, prompt, model=None):
        launched.append((agent, model))
        if agent in fail:
            raise RuntimeError("orca agent launch: You've hit your usage limit")
    monkeypatch.setattr(orchestrate, "launch", fake_launch)
    monkeypatch.setattr(orchestrate, "brief", lambda r, card, handoff="": "brief")
    if live is None:
        monkeypatch.setattr(orchestrate, "live_worktree", lambda r, snapshot=None: {"comment": "", "agents": []})
        monkeypatch.setattr(orchestrate, "branch_changed", lambda r, live: False)
        monkeypatch.setattr(orchestrate, "link_changed", lambda r, live: False)
    else:
        monkeypatch.setattr(orchestrate, "live_worktree", live)
    monkeypatch.setattr(orchestrate, "active_agent_blocks", lambda live, r, rl=False: False)
    monkeypatch.setattr(orchestrate, "branch_has_open_mr", lambda r: False)


def test_alias_limit_and_named_model_handoff(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    launched = []
    _dispatch_env(monkeypatch, launched, fail={"antigravity"})
    r = row("ws", "no_conflicts") | {"card": "ws"}
    assert orchestrate.dispatch(r, ws_state.load("ws"), first="antigravity") == ("claude", "")
    assert harness.is_capped("agy") == "cooldown"
    assert "handed to claude:sonnet" in " ".join(ws_state.load("ws")["decisions_made"])


def test_dispatch_passes_routed_model_and_fails_over_on_rate_limit(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    launched = []
    _dispatch_env(monkeypatch, launched, fail={"claude"})
    r = row("ws", "no_conflicts")
    r["card"] = "ws"
    agent, err = orchestrate.dispatch(r, ws_state.load("ws"))
    assert (agent, err) == ("codex", "")
    assert launched == [("claude", "sonnet"), ("codex", None)]
    assert "handed to codex" in " ".join(ws_state.load("ws")["decisions_made"])
    assert any(e.get("guard") == "routing" for e in cfg) is False  # codex had no routed model: no routing event


def test_dispatch_tries_sibling_subscription_before_next_provider(cfg, gl_home, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    greenlight.CONFIG["harnesses"] = {"claude": {"subscriptions": [
        {"id": "a", "label": "Work", "config_dir": str(gl_home / "claude-a")},
        {"id": "b", "label": "Personal", "config_dir": str(gl_home / "claude-b")},
    ]}}
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    now = int(time.time())
    (gl_home / "usage.json").write_text(json.dumps({"p": {
        "claude#a": {"at": now, "windows": [{"label": "5h", "pct": 100, "resets": now + 3600}]},
        "claude#b": {"at": now, "windows": [{"label": "5h", "pct": 20, "resets": now + 3600}]},
    }}))
    launched = []
    _dispatch_env(monkeypatch, [])
    monkeypatch.setattr(orchestrate, "launch", lambda agent, wid, prompt, model=None, effort=None, subscription=None:
                        launched.append((agent, model, subscription)))
    r = row("ws", "no_conflicts") | {"card": "ws"}
    assert orchestrate.quota_hold(r, ws_state.load("ws")) is None
    assert orchestrate.dispatch(r, ws_state.load("ws")) == ("claude", "")
    assert launched == [("claude", "sonnet", "b")]
    assert orchestrate.LAST_LAUNCH["subscription"] == "b"
    assert any(e.get("sub_h") for e in cfg if e.get("guard") == "quota")

    # A runtime limit on B reaches the next provider only after both subscriptions are capped.
    harness.record_limit("claude#b", "5-hour limit reached", now=now)
    assert "claude (Work)" in orchestrate.quota_hold(row("only", "threads"), ws_state.load("ws"))
    assert orchestrate.dispatch(r, ws_state.load("ws")) == ("codex", "")
    assert launched[-1] == ("codex", None, None)


def test_legacy_unmarked_quota_screen_skips_its_configured_account(cfg, gl_home, monkeypatch):
    legacy = gl_home / "old-claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(gl_home / "scanner-claude"))
    greenlight.CONFIG["harnesses"] = {"claude": {"subscriptions": [
        {"id": "a", "label": "Old", "config_dir": str(legacy)},
        {"id": "b", "label": "New", "config_dir": str(gl_home / "new-claude")},
    ]}}
    old = {"id": "old", "agent": {"state": "done", "type": "claude"}}
    terms = {"old": [{"handle": "pre-upgrade", "agentIdentity": "claude", "tabId": "t", "leafId": "l", "session": "mc-aaaa0001"}]}
    monkeypatch.setattr(ade_basement, "tmux", lambda *args: f"CLAUDE_CONFIG_DIR={legacy}\n" if args[:1] == ("show-environment",) else "")
    with mock.patch.object(greenlight, "orca", return_value={"terminal": {"tail": "5-hour limit reached ∙ resets in 1h\n> "}}):
        assert greenlight.screen(old, terms)["state"] == "rate_limited"
    assert harness.is_capped("claude#a") == "cooldown"
    assert harness.is_capped("claude#b") is None
    assert greenlight.handoff_agent("claude") == "claude"
    launched = []
    _dispatch_env(monkeypatch, [])
    monkeypatch.setattr(orchestrate, "launch", lambda agent, wid, prompt, model=None, effort=None, subscription=None:
                        launched.append((agent, subscription)))
    r = row("legacy", "no_conflicts") | {"card": "legacy"}
    assert orchestrate.dispatch(r, ws_state.load("legacy")) == ("claude", "")
    assert launched == [("claude", "b")]
    harness.clear_limit("claude#a")
    assert harness.is_capped("claude#a") is None
    assert harness.is_capped("claude#b") is None


def test_unidentified_legacy_quota_screen_holds_both_accounts(cfg, gl_home, monkeypatch):
    greenlight.CONFIG["harnesses"] = {"claude": {"subscriptions": [
        {"id": "a", "config_dir": str(gl_home / "a")},
        {"id": "b", "config_dir": str(gl_home / "b")},
    ]}}
    monkeypatch.setattr(ade_basement, "tmux", lambda *args: (_ for _ in ()).throw(RuntimeError("session gone")))
    greenlight.note_limit("claude", ["5-hour limit reached ∙ resets in 1h"], pane="old", session="mc-aaaa0001")
    assert harness.is_capped("claude#a") == "cooldown"
    assert harness.is_capped("claude#b") == "cooldown"
    assert harness.split_capped([("claude#a", None), ("claude#b", None)])[0] == []


def test_dispatch_single_candidate_rate_limited_returns_error(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    launched = []
    _dispatch_env(monkeypatch, launched, fail={"claude"})
    r = row("ws", "threads")
    r["card"] = "ws"
    agent, err = orchestrate.dispatch(r, ws_state.load("ws"))
    assert agent is None and greenlight.LIMIT_RE.search(err.removeprefix("orca agent launch: "))
    assert launched == [("claude", "opus")]  # routing.steps.threads names only opus: no unrouted fallback


def test_dispatch_routed_launch_records_event(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    launched = []
    _dispatch_env(monkeypatch, launched)
    r = row("ws", "mr_open")
    r["card"] = "ws"
    assert orchestrate.dispatch(r, ws_state.load("ws")) == ("claude", "")
    assert launched == [("claude", "opus")]
    assert {"kind": "guard", "guard": "routing", "did": "launch", "harness": "claude", "step": "mr_open", "model": "opus"} in cfg


def test_orca_launch_argv_carries_model(cfg, monkeypatch):
    calls = []
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: calls.append(a))
    orchestrate.launch("claude", "w1", "go", model="opus")
    orchestrate.launch("codex", "w1", "go")
    orchestrate.launch("claude", "w1", "go", model="opus", effort="high")
    assert calls[0][-2:] == ("--model", "opus") and "--model" not in calls[1]
    assert calls[2][-4:] == ("--model", "opus", "--effort", "high") and "--effort" not in calls[0]


# ---- harness.interactive / ade_basement.launch ---------------------------------------------------------------------

def test_interactive_model(gl_home):
    assert harness.interactive("claude", "go", model="opus")[-4:] == ["--model", "opus", "--", "go"]
    cmd = harness.interactive("codex", "go", model="gpt-5.5-codex")
    assert cmd[cmd.index("-m") + 1] == "gpt-5.5-codex" and cmd.count("-m") == 1
    greenlight.CONFIG.setdefault("harnesses", {})["claude"] = {"model": "claude-haiku-5-5"}
    cmd = harness.interactive("claude", "go", model="opus")
    assert cmd[cmd.index("--model") + 1] == "opus" and cmd.count("--model") == 1  # the routed model wins over config
    cmd = harness.interactive("claude", "go")
    assert cmd[cmd.index("--model") + 1] == "claude-haiku-5-5"
    for bad in ("--dangerous", "-x", "a b", "", 5):
        with pytest.raises(ValueError):
            harness.interactive("claude", "go", model=bad)


def test_basement_launch_and_ade_dispatch_pass_model(gl_home, tmp_path, monkeypatch):
    seen = {}
    tmux_calls = []
    ws_dir = tmp_path / "ws"
    ws_dir.mkdir()
    monkeypatch.setattr(ade_basement, "outside", lambda path, paths=None, idle_ok=False: None)
    real = harness.interactive
    monkeypatch.setattr(ade_basement.harness, "interactive", lambda *a, **k: seen.setdefault("argv", real(*a, **k)))
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: tmux_calls.append(a) or "%1")
    ade_basement.launch(str(ws_dir), "claude", "go", model="sonnet")
    assert seen["argv"][seen["argv"].index("--model") + 1] == "sonnet"
    greenlight.CONFIG.setdefault("harnesses", {})["claude"] = {"subscriptions": [
        {"id": "a", "config_dir": str(gl_home / "claude-a")},
        {"id": "b", "config_dir": str(gl_home / "claude-b")},
    ]}
    ade_basement.launch(str(ws_dir), "claude", "go", subscription="b")
    assert any(f"CLAUDE_CONFIG_DIR={gl_home / 'claude-b'}" in args for args in tmux_calls)
    calls = []
    b = mock.Mock(launch=lambda *a, **k: calls.append((a, k)) or {})
    ade.dispatch(b, "agent", "launch", "--worktree", "id:/w", "--agent", "claude", "--prompt", "go", "--model", "opus")
    ade.dispatch(b, "agent", "launch", "--worktree", "id:/w", "--agent", "codex", "--prompt", "go")
    assert calls == [(("/w", "claude", "go"), {"model": "opus"}), (("/w", "codex", "go"), {})]
    ade.dispatch(b, "agent", "launch", "--worktree", "id:/w", "--agent", "claude", "--subscription", "b")
    assert calls == [(("/w", "claude", "go"), {"model": "opus"}), (("/w", "codex", "go"), {}),
                     (("/w", "claude", ""), {"subscription": "b"})]


# ---- quota headroom -----------------------------------------------------------------------------------------------------

def _usage(monkeypatch, table):
    now = time.time()

    def fake(agent):
        return "", [{"label": lb, "pct": p, "resets": now + 3600} for lb, p in table.get(agent, [])]
    monkeypatch.setattr(guardrails, "windows", fake)


def test_thresholds_shapes():
    assert guardrails.thresholds("claude", None) == {} and guardrails.thresholds("claude", False) == {}
    assert guardrails.thresholds("claude", 80) == {"*": 80.0}
    assert guardrails.thresholds("claude", {"5h": 80, "Weekly": 90}) == {"5h": 80.0, "week": 90.0}
    per = {"claude": {"5h": 70}, "default": 95}
    assert guardrails.thresholds("claude", per) == {"5h": 70.0}
    assert guardrails.thresholds("codex", per) == {"*": 95.0}
    assert guardrails.thresholds("codex", {"claude": 50}) == {}


def test_throttled_windows(gl_home, monkeypatch):
    _usage(monkeypatch, {"claude": [("5h", 85), ("Week", 40)], "codex": [("5h", 10), ("Week", 95)]})
    cfg = {"5h": 80, "week": 90}
    assert guardrails.throttled("claude", None, cfg) == "5h"
    assert guardrails.throttled("codex", None, cfg) == "week"
    assert guardrails.throttled("claude", None, {"5h": 90, "week": 90}) is None
    assert guardrails.throttled("claude", None, None) is None
    _usage(monkeypatch, {"claude": [("Opus", 95), ("5h", 10)]})
    assert guardrails.throttled("claude", "opus", {"week": 90}) == "opus"  # a model pool reads as a weekly window
    assert guardrails.throttled("claude", "sonnet", {"week": 90}) is None  # opus's pool doesn't cap sonnet
    now = time.time()
    monkeypatch.setattr(guardrails, "windows", lambda a: ("", [{"label": "5h", "pct": 99, "resets": now - 5}]))
    assert guardrails.throttled("claude", None, 80) is None  # reset since the reading


def _usage_json(gl_home, monkeypatch, entries):
    """Write usage.json the way usage.py does and let the guards read it (the tests' GREENLIGHT_USAGE=off reads nothing)."""
    monkeypatch.delenv("GREENLIGHT_USAGE", raising=False)
    (gl_home / "usage.json").write_text(json.dumps({"p": entries}))


def test_windows_reads_usage_cache_and_no_ops(gl_home, monkeypatch):
    fresh = {"claude": {"id": "claude", "state": "ok", "windows": ["junk", {"label": "5h", "pct": 50, "resets": None}], "at": time.time()}}
    _usage_json(gl_home, monkeypatch, fresh)
    assert guardrails.windows("claude")[1] == [{"label": "5h", "pct": 50, "resets": None}]  # a window that isn't one is dropped
    assert guardrails.windows("Claude Code")[1] == guardrails.windows("claude")[1]  # an alias reads its agent's entry
    monkeypatch.setenv("GREENLIGHT_USAGE", "off")  # the tests' switch: a fresh reading on disk, and nothing read
    assert guardrails.windows("claude") == ("", [])
    _usage_json(gl_home, monkeypatch, {"claude": {"id": "claude", "windows": [{"label": "5h", "pct": 99}], "at": 1}})
    assert guardrails.windows("claude") == ("", [])  # a day-old reading says nothing about now
    _usage_json(gl_home, monkeypatch, {"claude": {"id": "claude", "windows": "junk", "at": time.time()}})
    assert guardrails.windows("claude") == ("", [])
    (gl_home / "usage.json").write_text("{not json")
    assert guardrails.windows("claude") == ("", [])
    monkeypatch.setattr(guardrails.harness_limits, "_usage_entry", mock.Mock(side_effect=OSError("boom")))
    assert guardrails.windows("claude") == ("", [])


def test_agy_other_windows_throttle_claude_models_only(gl_home, monkeypatch):
    """agy's card keeps only Gemini in `windows`; its Claude and GPT windows sit in `other`, and still throttle those models.
    Read from the usage.json usage.py writes: usage.current()'s view (the page's) has no `other`."""
    import usage
    now = time.time()
    agy = {"id": "agy", "state": "ok", "at": now, "windows": [{"label": "Gemini", "pct": 20, "resets": now + 250_000}],
           "other": [None, {"label": "5h", "pct": 0, "resets": None, "scope": "Claude and GPT models"},
                     {"label": "Week", "pct": 95, "resets": now + 52_000, "scope": "Claude and GPT models"}]}
    _usage_json(gl_home, monkeypatch, {"agy": agy})
    assert "other" not in usage.current(["agy"], refresh_ok=False)[0]
    assert [w["label"] for w in guardrails.windows("agy")[1]] == ["Gemini", "5h", "Week"]
    assert guardrails.throttled("agy", "claude-opus-5-5-high", {"week": 90}) == "week"
    assert guardrails.throttled("agy", "gpt-6-luna", {"week": 90}) == "week"
    assert guardrails.throttled("agy", "gemini-4-pro", {"week": 90}) is None  # the Claude week doesn't hold Gemini
    _usage_json(gl_home, monkeypatch, {"agy": {**agy, "other": "junk"}})
    assert guardrails.throttled("agy", "claude-opus-5-5-high", {"week": 90}) is None
    # New agy Gemini 5h + Week shape: default model=None and Gemini models throttle on Gemini 5h/Week, never Claude+GPT
    gem_scope = "Gemini Models Models within this group: Gemini 4 Neon, Gemini 4 Carbon"
    agy_weekly = {
        "id": "agy", "state": "ok", "at": now,
        "windows": [{"label": "5h", "pct": 25, "resets": now + 10_000, "scope": gem_scope},
                    {"label": "Week", "pct": 92, "resets": now + 400_000, "scope": gem_scope}],
        "other": [{"label": "5h", "pct": 0, "resets": None, "scope": "Claude and GPT models"},
                  {"label": "Week", "pct": 10, "resets": now + 52_000, "scope": "Claude and GPT models"}],
    }
    _usage_json(gl_home, monkeypatch, {"agy": agy_weekly})
    assert guardrails.throttled("agy", None, {"5h": 80, "week": 90}) == "week"
    assert guardrails.throttled("agy", "gemini-4-neon-high", {"5h": 80, "week": 90}) == "week"
    assert guardrails.throttled("agy", "claude-opus-5-5-high", {"5h": 80, "week": 90}) is None
    # Claude+GPT Week >= 90 does not throttle default agy when Gemini is under threshold
    agy_weekly["windows"][1]["pct"] = 60
    agy_weekly["other"][1]["pct"] = 95
    _usage_json(gl_home, monkeypatch, {"agy": agy_weekly})
    assert guardrails.throttled("agy", None, {"5h": 80, "week": 90}) is None
    assert guardrails.throttled("agy", "claude-opus-5-5-high", {"5h": 80, "week": 90}) == "week"


def test_dispatch_fails_over_past_throttled_candidate(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    monkeypatch.setitem(orchestrate.OPTS, "quota_throttle_pct", {"5h": 80, "week": 90})
    _usage(monkeypatch, {"claude": [("5h", 85)]})
    launched = []
    _dispatch_env(monkeypatch, launched)
    r = row("ws", "no_conflicts")
    r["card"] = "ws"
    assert orchestrate.dispatch(r, ws_state.load("ws")) == ("codex", "")
    assert launched == [("codex", None)]  # claude never launched: its headroom is the user's
    assert any(e.get("guard") == "quota" and e.get("did") == "skip" and e.get("harness") == "claude" and e.get("reason") == "5h" for e in cfg)


def test_all_candidates_throttled_defers(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    monkeypatch.setitem(orchestrate.OPTS, "quota_throttle_pct", 80)
    _usage(monkeypatch, {"claude": [("5h", 85)]})
    r = row("ws", "threads")
    r["card"] = "ws"
    why = orchestrate.throttle_hold(r, ws_state.load("ws"))
    assert why and "claude:opus over its 5h threshold" in why
    assert any(e.get("did") == "defer" for e in cfg)
    launched = []
    _dispatch_env(monkeypatch, launched)
    agent, err = orchestrate.dispatch(r, ws_state.load("ws"))
    assert agent is None and err.startswith("rejected: quota throttle") and launched == []
    monkeypatch.setattr(orchestrate, "act_one", mock.Mock(side_effect=AssertionError("a deferred launch never runs")))
    done = orchestrate.act([r], {}, [{"ws": "ws", "id": r["id"], "do": "dispatch", "sig": "threads@x"}])
    assert done == [f"left ws: {why}"]
    monkeypatch.setitem(orchestrate.OPTS, "quota_throttle_pct", None)
    assert orchestrate.throttle_hold(r, ws_state.load("ws")) is None


# ---- fleet concurrency cap ---------------------------------------------------------------------------------------------

def _fleet(working, idle):
    rows = [row(f"busy{i}", agent={"state": "working", "type": "claude", "last": ""}, owner="working") for i in range(working)]
    rows += [row(f"idle{i}") for i in range(idle)]
    return rows


def _plan(rows):
    with mock.patch.object(orchestrate, "backfill_goal", return_value=None):
        return orchestrate.plan(rows, {}, judge=False)


def test_concurrency_cap_counts_live_fleet(cfg, monkeypatch):
    monkeypatch.setitem(orchestrate.OPTS, "max_concurrent_agents", 3)
    acts = _plan(_fleet(2, 3))
    assert [a["do"] for a in acts if a["ws"].startswith("idle")] == ["dispatch", "skip", "skip"]
    assert all(a["why"].startswith("dispatch cap: 2 live agent(s), max_concurrent_agents 3") for a in acts if a["do"] == "skip")
    assert any(e.get("guard") == "concurrency" and e.get("cap") == 3 and e.get("held") == 2 for e in cfg)
    monkeypatch.setitem(orchestrate.OPTS, "max_concurrent_agents", None)
    assert [a["do"] for a in _plan(_fleet(2, 3))] == ["dispatch"] * 3  # unset: only max_dispatch caps


def test_concurrency_cap_across_ticks(cfg, monkeypatch):
    monkeypatch.setitem(orchestrate.OPTS, "max_concurrent_agents", 2)
    rows = _fleet(1, 2)
    acts = _plan(rows)
    assert [a["do"] for a in acts if a["ws"].startswith("idle")] == ["dispatch", "skip"]
    # the next tick: idle0's launch is still settling (no working state yet), so it counts as live
    c = ws_state.load(rows[1]["card"])
    c["dispatches"] = [{"ts": int(time.time()) - 10, "agent": "codex", "step": "ci_green", "sig": "other@abc"}]
    ws_state.save(c)
    rows2 = _fleet(1, 2)
    assert guardrails.live_agents(orchestrate.keyed(rows2, migrate=False), {}) == 2
    assert all(a["do"] == "skip" and a["why"].startswith("dispatch cap: 2 live") for a in _plan(rows2) if a["ws"] == "idle1")
    # a long-settled dispatch is no longer live
    c["dispatches"][0]["ts"] = int(time.time()) - 600
    ws_state.save(c)
    assert guardrails.live_agents(orchestrate.keyed(_fleet(1, 2), migrate=False), {}) == 1


def test_act_respects_fleet_cap(cfg, monkeypatch):
    monkeypatch.setitem(orchestrate.OPTS, "max_concurrent_agents", 1)
    rows = _fleet(1, 1)
    monkeypatch.setattr(orchestrate, "act_one", mock.Mock(side_effect=AssertionError("over the fleet cap")))
    done = orchestrate.act(rows, {}, [{"ws": "idle0", "id": "id-idle0", "do": "dispatch", "sig": "s"}])
    assert done == ["left idle0: dispatch cap: 1 live agent(s), max_concurrent_agents 1"]
    assert guardrails.room(rows, {}, "junk") == (None, 1) and guardrails.room(rows, {}, 0) == (0, 1)


# ---- stall watchdog -----------------------------------------------------------------------------------------------------

class Pane:
    def __init__(self):
        self.tail = ["✶ Thinking… (3m 12s · 4.1k tokens)", "❯ "]
        self.reads = 0

    def orca(self, *args, **_):
        if args[:2] == ("terminal", "list"):
            return {"terminals": [{"handle": "%7", "tabId": "basement", "leafId": "%7", "session": "mc-0123abcd"}]}
        if args[:2] == ("terminal", "read"):
            self.reads += 1
            return {"terminal": {"tail": list(self.tail)}}
        raise AssertionError(args)


@pytest.fixture()
def watch(gl_home, monkeypatch):
    import decisions

    pane, pings, resolved, git = Pane(), [], [], {"HEAD": "a" * 40, "diff": ""}
    monkeypatch.setattr(greenlight, "orca", pane.orca)
    monkeypatch.setattr(greenlight, "ping", lambda text, key=None, ws=(), kind=None, **k: pings.append((text, key, kind)) or {"asked": key})
    monkeypatch.setattr(greenlight, "resolve", lambda key, why: resolved.append(key))
    monkeypatch.setattr(greenlight, "note", lambda *a, **k: None)
    monkeypatch.setattr(greenlight, "pinged", lambda update=None: {key: 1 for _, key, _ in pings if key not in resolved} if update is None else None)
    monkeypatch.setattr(decisions, "load", lambda: [{"key": key, "answer": None, "closed": "resolved: test" if key in resolved else None} for _, key, _ in pings])
    monkeypatch.setattr(guardrails.diag, "event", lambda *a, **k: None)
    monkeypatch.setattr(ade_common, "git", lambda path, *a: git["HEAD"] if a[0] == "rev-parse" else git["diff"] if a[0] == "diff" else "")
    return pane, pings, resolved, git


def _working(name="ws"):
    r = row(name, owner="working", path="/w/ws", agent={"state": "working", "type": "claude", "pane_key": "basement:%7", "last": ""})
    r["card"] = name
    return r


OPTS_W = {"watchdog_minutes": 30}


def test_watchdog_on_by_default_at_90_minutes(watch):
    assert orchestrate.OPTS["watchdog_minutes"] == 90 and orchestrate.OPTS["watchdog_action"] == "escalate"
    for off in ({}, {"watchdog_minutes": 0}, {"watchdog_minutes": None}):
        assert guardrails.watchdog([_working()], {}, off) == []
    assert watch[0].reads == 0


@pytest.mark.parametrize("off", [{"watchdog_minutes": 0}, {"watchdog_minutes": None}])
def test_watchdog_off_closes_only_its_own_open_questions(gl_home, off):
    import decisions
    for n, key in enumerate(("@watchdog:a", "@watchdog:b", "@watchdog:mine", "@stuck:a:1")):
        assert greenlight.ping(f"ws{n}: question {n}?", key, [f"w{n}"], "agent-stalled", ask=True, infer_ws=False) is not None
    greenlight.resolve("@watchdog:mine", "the agent made progress again")
    assert decisions.reopen_record(key="@watchdog:mine")["ok"]
    guardrails._save_watch({"w0": {"since": 0, "changed": 0, "pinged": "@watchdog:a"}})
    # a one-workspace tick closes them all: the setting is the whole host's
    assert guardrails.watchdog([], {}, off, full=False) == ["closed 2 stalled-agent questions: the watchdog is off"]
    left = {r["key"] for r in decisions.load() if decisions.is_open(r)}
    assert left == set(greenlight.pinged()) == {"@watchdog:mine", "@stuck:a:1"}
    assert guardrails._load_watch() == {}
    assert guardrails.watchdog([], {}, off) == []


def test_watchdog_escalates_a_stall_once(watch):
    pane, pings, resolved, _ = watch
    t0 = time.time()
    r = _working()
    assert guardrails.watchdog([r], {}, OPTS_W, now=t0) == []
    assert r["next"]["owner"] == "working"
    pane.tail = ["✶ Thinking… (41m 3s · 9.8k tokens)", "❯ "]  # only the timer moved: no progress
    r = _working()
    assert guardrails.watchdog([r], {}, OPTS_W, now=t0 + 31 * 60) == ["escalated stalled agent on ws"]
    assert r["next"]["owner"] == "me" and "stalled" in r["next"]["action"] and r["_watchdog"]
    assert pings == [(f"ws: {r['next']['action']}", "@watchdog:ws", "agent-stalled")]
    r = _working()
    assert guardrails.watchdog([r], {}, OPTS_W, now=t0 + 40 * 60) == []  # still stalled: no second ping
    assert r["next"]["owner"] == "me" and len(pings) == 1
    pane.tail = ["Edited scripts/x.py", "❯ "]  # progress: the question resolves, the clock restarts
    r = _working()
    assert guardrails.watchdog([r], {}, OPTS_W, now=t0 + 41 * 60) == []
    assert resolved == ["@watchdog:ws"] and r["next"]["owner"] == "working"


def test_time_the_computer_slept_is_not_a_stall(watch, monkeypatch):
    _, pings, _, _ = watch
    monkeypatch.setattr(guardrails, "_asleep", lambda: 1000)
    guardrails.watchdog([_working()], {}, OPTS_W, now=0)
    monkeypatch.setattr(guardrails, "_asleep", lambda: 1000 + 8 * 3600)
    woke = 8 * 3600 + 600  # 10 minutes awake, 8 hours asleep
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=woke) == [] and not pings
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=woke + 1260) == ["escalated stalled agent on ws"]  # 31 minutes awake


def test_partial_scans_preserve_other_stall_timers_and_open_alerts(watch):
    _, pings, resolved, _ = watch
    idle = row("other")
    guardrails.watchdog([_working(), idle], {}, OPTS_W, now=0)
    guardrails.watchdog([idle], {}, OPTS_W, now=1200, full=False)
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=1860, full=False) == ["escalated stalled agent on ws"]
    guardrails.watchdog([idle], {}, OPTS_W, now=1900, full=False)
    guardrails.watchdog([idle | {"_stale_forge": True}], {}, OPTS_W, now=1910)
    guardrails.watchdog([_working()], {}, OPTS_W, now=1920, full=False)
    assert len(pings) == 1 and not resolved
    guardrails.watchdog([row("ws")], {}, OPTS_W, now=2000, full=False)
    assert resolved == ["@watchdog:ws"]
    guardrails.watchdog([_working()], {}, OPTS_W, now=2100)
    guardrails.watchdog([idle], {}, OPTS_W, now=2200)
    assert not guardrails._load_watch()


def test_watchdog_no_false_positive_on_progress(watch):
    pane, pings, _, git = watch
    t0 = time.time()
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0)
    git["diff"] = "diff --git a/x b/x"  # the agent is editing: the diff changed
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 31 * 60) == []
    git["HEAD"] = "b" * 40  # then it committed
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 62 * 60) == []
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 80 * 60) == []  # only 18 min quiet since
    assert pings == []


def test_watchdog_needs_a_long_dispatch_and_readable_evidence(watch):
    pane, pings, _, git = watch
    t0 = time.time()
    ws_state.save(ws_state.load("ws") | {"dispatches": [{"ts": int(t0), "agent": "claude", "step": "ci_green", "sig": "s"}]})
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 5)
    git["HEAD"] = ""  # git can't be read: no evidence, no escalation
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 60 * 60) == []
    assert pings == []
    other = _working()
    other["agent"]["pane_key"] = "basement:%9"  # a pane we can't find
    git["HEAD"] = "a" * 40
    assert guardrails.watchdog([other], {}, OPTS_W, now=t0 + 90 * 60) == []
    idle = row("idle")  # not working: never watched, its old record dropped
    assert guardrails.watchdog([idle], {}, OPTS_W, now=t0 + 91 * 60) == []
    assert guardrails._load_watch() == {}


def test_watchdog_kill_is_opt_in(watch, monkeypatch):
    pane, pings, resolved, _ = watch
    killed = []
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: killed.append(a) or "")
    t0 = time.time()
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0)
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 31 * 60)
    assert killed == [] and len(pings) == 1  # the default escalates only
    guardrails._save_watch({})
    pings.clear()
    opts = OPTS_W | {"watchdog_action": "kill"}
    guardrails.watchdog([_working()], {}, opts, now=t0)
    r = _working()
    assert guardrails.watchdog([r], {}, opts, now=t0 + 31 * 60) == ["killed stalled agent on ws"]
    assert killed == [("kill-session", "-t", "=mc-0123abcd")] and "ended its session" in r["next"]["action"]
    after = row("ws", owner="agent")  # the session is gone: the agent reads as done, but nothing re-dispatches yet
    assert guardrails.watchdog([after], {}, opts, now=t0 + 32 * 60) == []
    assert after["next"]["owner"] == "me" and after["_watchdog"] and "ended a stalled agent" in after["next"]["action"]
    assert "@watchdog:ws" not in resolved  # a kill's question stays open until the user looks
    resolved.append("@watchdog:ws")  # the user answered it
    after = row("ws", owner="agent")
    assert guardrails.watchdog([after], {}, opts, now=t0 + 33 * 60) == []
    assert after["next"]["owner"] == "agent" and guardrails._load_watch() == {}


@pytest.mark.parametrize("action", ["escalate", "kill"])
def test_another_agent_taking_over_closes_the_stall_question(watch, monkeypatch, action):
    pane, pings, resolved, _ = watch
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "")
    opts, t0 = OPTS_W | {"watchdog_action": action}, time.time()
    guardrails.watchdog([_working()], {}, opts, now=t0)
    guardrails.watchdog([_working()], {}, opts, now=t0 + 31 * 60)
    assert len(pings) == 1 and not resolved
    r = _working()
    r["agent"]["pane_key"] = "basement:%9"
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: (
        {"terminals": [{"handle": "%9", "tabId": "basement", "leafId": "%9"}]} if a[1] == "list" else pane.orca(*a, **k)))
    assert guardrails.watchdog([r], {}, opts, now=t0 + 32 * 60) == []
    assert resolved == ["@watchdog:ws"] and r["next"]["owner"] == "working"


@pytest.mark.parametrize("action", ["escalate", "kill"])
@pytest.mark.parametrize("fail_at", ["list", "read"])
def test_takeover_closes_stall_question_even_when_replacement_pane_is_unreadable(watch, monkeypatch, action, fail_at):
    pane, pings, resolved, _ = watch
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "")
    opts, t0 = OPTS_W | {"watchdog_action": action}, time.time()
    guardrails.watchdog([_working()], {}, opts, now=t0)
    guardrails.watchdog([_working()], {}, opts, now=t0 + 31 * 60)
    assert len(pings) == 1 and not resolved
    r = _working()
    r["agent"]["pane_key"] = "basement:%9"

    def flaky_orca(*a, **k):
        if a[1] == fail_at:
            raise RuntimeError(f"orca {fail_at} unavailable")
        if a[1] == "list":
            return {"terminals": [{"handle": "%9", "tabId": "basement", "leafId": "%9"}]}
        return pane.orca(*a, **k)

    monkeypatch.setattr(greenlight, "orca", flaky_orca)
    assert guardrails.watchdog([r], {}, opts, now=t0 + 32 * 60) == []
    assert resolved == ["@watchdog:ws"]
    assert r["next"]["owner"] == "working"
    assert guardrails._load_watch() == {}


def test_phase_me_skips_watchdog_rows(gl_home, monkeypatch):
    r = _working()
    r["next"] = {**r["next"], "owner": "me", "action": "agent stalled"}
    r["_watchdog"] = True
    monkeypatch.setattr(greenlight, "pinged", lambda: set())
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": []})
    monkeypatch.setattr(greenlight, "ping", mock.Mock(side_effect=AssertionError("watchdog asked already")))
    assert orchestrate.phase_me([r], {}) == []


def test_watchdog_keys_close_with_their_workspace():
    import inspect
    assert '"@watchdog:"' in inspect.getsource(greenlight.close_stale)


def test_dispatch_fails_over_on_auth_error(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    launched = []

    def fake_launch(agent, wid, prompt, model=None):
        launched.append((agent, model, prompt))
        if agent == "claude":
            raise RuntimeError("orca agent launch: OAuth access token has been revoked. Please run /login")

    monkeypatch.setattr(orchestrate, "launch", fake_launch)
    monkeypatch.setattr(orchestrate, "brief", lambda r, card, handoff="": handoff)
    monkeypatch.setattr(orchestrate, "live_worktree", lambda r, snapshot=None: {"comment": "", "agents": []})
    monkeypatch.setattr(orchestrate, "branch_changed", lambda r, live: False)
    monkeypatch.setattr(orchestrate, "link_changed", lambda r, live: False)
    monkeypatch.setattr(orchestrate, "active_agent_blocks", lambda live, r, rl=False: False)
    monkeypatch.setattr(orchestrate, "branch_has_open_mr", lambda r: False)
    r = row("ws", "no_conflicts")
    r["card"] = "ws"
    agent, err = orchestrate.dispatch(r, ws_state.load("ws"))
    assert (agent, err) == ("codex", "")
    assert [(a, m) for a, m, _ in launched] == [("claude", "sonnet"), ("codex", None)]
    assert "failed authentication" in launched[1][2]
    assert "hit an auth error; handed to codex" in " ".join(ws_state.load("ws")["decisions_made"])


def test_throttle_hold_no_spurious_defer_and_respects_exhausted(cfg, monkeypatch):
    greenlight.CONFIG["routing"] = ROUTING
    monkeypatch.setitem(orchestrate.OPTS, "quota_throttle_pct", {"5h": 80, "week": 90})
    _usage(monkeypatch, {"claude": [("5h", 85)]})
    r = row("ws", "no_conflicts")
    r["card"] = "ws"
    assert orchestrate.throttle_hold(r, ws_state.load("ws")) is None
    assert cfg == []  # codex is ready: never emit a false defer event
    _usage(monkeypatch, {"codex": [("Claude 5h", 85)]})
    assert guardrails.throttled("codex", None, {"5h": 80, "week": 90}) == "claude 5h"
    assert guardrails.thresholds("Claude", {"claude": float("nan")}) == {}
    # rate-limit handoff: claude is exhausted, codex is throttled -> act() defers cleanly instead of failing
    handed = row("ws2", "no_conflicts", action="claude out of tokens", nxt={"agent": "codex"},
                 agent={"state": "done", "type": "claude", "last": "usage limit"})
    handed["card"] = "ws2"
    monkeypatch.setattr(orchestrate, "act_one", mock.Mock(side_effect=AssertionError("should defer")))
    done = orchestrate.act([handed], {}, [{"ws": "ws2", "id": handed["id"], "do": "dispatch", "sig": "no_conflicts@x"}])
    assert done and "quota throttle: codex over its claude 5h threshold" in done[0]


def test_diag_events_zero_dropped_fields(gl_home, monkeypatch):
    import diag
    cleaned = []
    monkeypatch.setattr(guardrails.diag, "event", lambda kind, **f: cleaned.append(diag.clean({"kind": kind, **f})))
    monkeypatch.setattr(orchestrate.diag, "event", lambda kind, **f: cleaned.append(diag.clean({"kind": kind, **f})))
    _usage(monkeypatch, {"opencode": [("Claude 5h", 95)]})
    guardrails.split_throttled([("opencode", "anthropic/claude-sonnet-4")], {"5h": 80}, step="e2e_tests")
    assert cleaned and "dropped" not in cleaned[0]
    assert cleaned[0]["step"] == "custom" and cleaned[0]["step_h"] and cleaned[0]["model"] == "anthropic:claude-sonnet-4"
    assert cleaned[0]["reason"] == "claude_5h"


def test_concurrency_ignores_stale_interrupted_pending(cfg):
    rows = _fleet(0, 1)
    rows = orchestrate.keyed(rows, migrate=False)
    c = ws_state.load(rows[0]["card"])
    now = time.time()
    c["dispatches"] = [{"ts": int(now) - 600, "agent": "launch pending", "step": "ci_green", "sig": "s", "pending": True}]
    ws_state.save(c)
    assert guardrails.live_agents(rows, {}, now=now) == 0  # interrupted launch (>120s) doesn't permanently eat a slot
    c["dispatches"][0]["ts"] = int(now) - 30
    ws_state.save(c)
    assert guardrails.live_agents(rows, {}, now=now) == 1


def test_watchdog_edge_cases(watch, monkeypatch):
    pane, pings, resolved, git = watch
    ask_flags = []
    monkeypatch.setattr(greenlight, "ping", lambda text, key=None, ws=(), kind=None, **k: (
        pings.append((text, key, kind)), ask_flags.append(k.get("ask")), {"asked": "1"})[-1])
    t0 = time.time()
    # survives ade_common.git raising TimeoutError on one workspace without crashing
    monkeypatch.setattr(ade_common, "git", mock.Mock(side_effect=TimeoutError("git hung")))
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=t0) == []
    # restore git, trigger kill, then verify transient terminal list error still holds killed workspace
    monkeypatch.setattr(ade_common, "git", lambda path, *a: git["HEAD"] if a[0] == "rev-parse" else git["diff"] if a[0] == "diff" else "")
    monkeypatch.setattr(ade_basement, "tmux", lambda *a: "")
    opts = OPTS_W | {"watchdog_action": "kill"}
    guardrails.watchdog([_working()], {}, opts, now=t0)
    assert guardrails.watchdog([_working()], {}, opts, now=t0 + 31 * 60) == ["killed stalled agent on ws"]
    assert ask_flags == [True]  # never suppressed by 24h flap window or auto-answered
    monkeypatch.setattr(greenlight, "orca", mock.Mock(side_effect=RuntimeError("tmux hiccup")))
    after, other_busy = row("ws", owner="agent"), _working("other")
    guardrails.watchdog([other_busy, after], {}, opts, now=t0 + 32 * 60)
    assert after["next"]["owner"] == "me" and after["_watchdog"]


def test_fork_next_agent_rotates_within_routed_list(cfg, monkeypatch):
    greenlight.CONFIG["agents"] = ["claude", "codex"]
    greenlight.CONFIG["routing"] = {"steps": {"ci_green": ["codex", "agy:gemini-4-neon-high"]}}
    launched = []
    _dispatch_env(monkeypatch, launched)
    monkeypatch.setattr(orchestrate, "current_mr_state", orchestrate.scanned_mr_state)
    monkeypatch.setattr(orchestrate, "set_fork", lambda *a, **k: True)
    monkeypatch.setattr(orchestrate, "record_dispatch", lambda *a, **k: "tok")
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": []})
    monkeypatch.setattr(greenlight, "note", lambda *a, **k: None)
    monkeypatch.setattr(orchestrate, "log", lambda *a, **k: None)
    r = row("ws", "ci_green")
    r["card"] = "ws"
    ws_state.save(ws_state.load("ws") | {"dispatches": [{"ts": 1, "agent": "codex", "step": "ci_green", "sig": "ci_green@", "judged": True}]})
    verdict = {"choice": orchestrate.FORK[1], "provider": "haiku", "confidence": 0.9}
    done = orchestrate.act_one(r, "ws", {"do": "fork", "sig": "ci_green@", "why": "stuck", "verdict": verdict}, {}, peers=[r])
    assert launched == [("agy", "gemini-4-neon-high")] and done[0].startswith("dispatched agy")


def test_guardrails_cli_and_show_watchdog(cfg, monkeypatch, capsys):
    import json as _json
    greenlight.CONFIG["routing"] = ROUTING
    greenlight.CONFIG["orchestrator"] = {"quota_throttle_pct": {"5h": 80}}
    _usage(monkeypatch, {"claude": [("5h", 85)]})
    assert guardrails.main(["route", "ci_green", "grp/my-repo"]) == 0
    assert _json.loads(capsys.readouterr().out) == {"source": "repo", "candidates": ["claude:sonnet"]}
    assert guardrails.main(["headroom"]) == 0
    assert _json.loads(capsys.readouterr().out) == {"claude": "5h", "codex": None}
    assert guardrails.main([]) == 2
    capsys.readouterr()
    orchestrate.show({"owners": {"me": 1}, "phases": {"watchdog": {"ok": True, "done": ["escalated stalled agent on ws"]}}})
    assert "escalated stalled agent on ws" in capsys.readouterr().out


# ---- a fresh verifier never falls back to the builder's agent while another is left -------------------------------------

def _verify_row(name, **kw):
    return row(name, "verified", mr=True, action="Verify changes end to end (fresh verifier)", **kw)


def test_last_builder_is_the_newest_build_not_the_oldest(cfg):
    card = {"dispatches": [{"step": "verified", "agent": "agy", "sig": "verified@abc"},  # a fresh verifier: not a build
                           {"step": "verified", "agent": "codex", "sig": "verified-fix@abc"},  # the newest build (newest first)
                           {"step": "ci_green", "agent": "claude", "sig": "ci_green@abc"}]}
    assert orchestrate.last_builder(_verify_row("a"), card, ["agy", "claude", "codex"]) == "codex"
    assert orchestrate._cross_model_verifier(_verify_row("a"), card, ["agy", "claude", "codex"]) == "agy"
    # a step change clears the dispatches: the card's activity still names who built it
    moved = {"dispatches": [{"step": "verified", "agent": "agy", "sig": "verified@abc"}],
             "activity": [{"kind": "dispatch", "step": "verified", "agent": "agy"},
                          {"kind": "dispatch", "step": "ci_green", "agent": "claude"},
                          {"kind": "dispatch", "step": "mr_open", "agent": "codex"}]}
    assert orchestrate.last_builder(_verify_row("b"), moved, ["agy", "claude", "codex"]) == "claude"


def test_route_order_puts_the_builder_last_for_a_fresh_verifier(cfg):
    greenlight.CONFIG["agents"] = ["agy", "claude", "codex"]
    card = {"dispatches": [], "activity": [{"kind": "dispatch", "step": "ci_green", "agent": "claude"}]}
    tired = _verify_row("v", nxt={"agent": "claude"}, agent={"state": "done", "type": "agy", "last": ""})  # agy out of tokens
    assert orchestrate.route_order(tired, card, exhausted={"agy"}) == [("codex", None), ("claude", None)]
    assert orchestrate.route_order(tired, card, exhausted={"agy", "codex"}) == [("claude", None)]  # only one left: the builder
    fix = {**tired, "mr": {**tired["mr"], "verify": {"phase": "fix"}}}  # the builder fixing a verdict stays on its agent
    assert orchestrate.route_order(fix, card, exhausted={"agy"})[0] == ("claude", None)
    assert orchestrate.route_order(tired, card, first="claude", exhausted={"agy"})[0] == ("claude", None)  # a handoff leads


def test_scan_sends_an_out_of_tokens_verifier_to_a_non_builder(cfg):
    greenlight.CONFIG["agents"] = ["agy", "claude", "codex"]
    ws_state.record_activity("v", "Dispatched claude for ci_green", kind="dispatch", step="ci_green", agent="claude")
    note = " [agy out of tokens: dispatch with claude]"
    r = _verify_row("v", card="v", nxt={"agent": "claude"}, agent={"state": "done", "type": "agy", "last": ""})
    r["next"]["action"] += note
    other = row("w", "ci_green", card="w", nxt={"agent": "claude"}, action="Fix CI" + note)  # not a verifier: as it was
    greenlight.verifier_not_builder([r, other])
    assert r["next"]["agent"] == "codex" and r["next"]["action"].endswith(" [agy out of tokens: dispatch with codex]")
    assert other["next"]["agent"] == "claude" and other["next"]["action"].endswith(note)
    greenlight.CONFIG["agents"] = ["agy", "claude"]  # no other agent: the builder's after all
    r["next"].update(agent="claude", action="Verify" + note)
    greenlight.verifier_not_builder([r])
    assert r["next"]["agent"] == "claude"



def test_scan_keeps_an_older_builder_ahead_when_the_tired_agent_built_last(cfg):
    """agy built last and ran out of tokens: claude only built before it, so it can verify (not codex for an older build)."""
    greenlight.CONFIG["agents"] = ["agy", "claude", "codex"]
    ws_state.record_activity("o", "Dispatched claude for ci_green", kind="dispatch", step="ci_green", agent="claude", role="build", ts=1)
    ws_state.record_attempt("o", step="verified", agent="agy", kind="threads", sha="abc", mr_iid=1)
    r = _verify_row("o", card="o", nxt={"agent": "claude"}, agent={"state": "done", "type": "agy", "last": ""})
    r["next"]["action"] += " [agy out of tokens: dispatch with claude]"
    greenlight.verifier_not_builder([r])
    assert r["next"]["agent"] == "claude" and r["next"]["action"].endswith(" [agy out of tokens: dispatch with claude]")


def test_verifier_order_reads_an_aliased_out_of_tokens_note(cfg):
    """The scan's note names the agent as config spells it (antigravity); the order is canonical (agy): still last."""
    greenlight.CONFIG["agents"] = ["antigravity", "claude", "codex"]
    ws_state.record_activity("al", "Dispatched claude for ci_green", kind="dispatch", step="ci_green", agent="claude", role="build")
    r = _verify_row("al", card="al", nxt={"agent": "codex"})
    r["next"]["action"] += " [antigravity out of tokens: dispatch with codex]"
    assert orchestrate.verifier_order(r, ws_state.load("al"), greenlight.CONFIG["agents"]) == ["codex", "agy", "claude"]
    greenlight.verifier_not_builder([r])
    assert r["next"]["agent"] == "codex", r["next"]


def test_last_builder_reads_older_verify_lines_and_aliased_builds(cfg):
    agents = ["agy", "claude", "codex"]
    verify = {"activity": [{"kind": "attempt", "step": "threads", "summary": "Started verify (codex via center)"},  # before roles
                           {"kind": "dispatch", "step": "ci_green", "agent": "claude"}]}
    assert orchestrate.last_builder(_verify_row("a"), verify, agents) == "claude"  # a Verify asked for off-stage builds nothing
    aliased = {"dispatches": [{"step": "ci_green", "agent": "antigravity", "role": "build"}]}  # recorded by its config name
    assert orchestrate.last_builder(_verify_row("a"), aliased, agents) == "agy"
    assert orchestrate.last_builder(_verify_row("a"), aliased, ["antigravity", "claude"]) == "antigravity"  # as configured

def test_last_builder_reads_each_dispatch_role(cfg):
    agents = ["agy", "claude", "codex"]
    gate_fix = {"dispatches": [{"step": "verified", "agent": "codex", "sig": "verified@abc", "role": "build"},  # a failed gate's fix
                               {"step": "ci_green", "agent": "claude", "sig": "ci_green@abc", "role": "build"}]}
    assert orchestrate.last_builder(_verify_row("a"), gate_fix, agents) == "codex"
    moved = {"activity": [{"kind": "dispatch", "step": "verified", "agent": "agy", "role": "verify"},
                          {"kind": "dispatch", "step": "verified", "agent": "codex", "role": "build"},  # a verdict fix
                          {"kind": "dispatch", "step": "ci_green", "agent": "claude", "role": "build"}]}
    assert orchestrate.last_builder(_verify_row("b"), moved, agents) == "codex"
    dash_run = {"activity": [{"kind": "attempt", "step": "ci_green", "agent": "claude",  # a dashboard launch
                             "summary": "Started ci green (claude via center)"},
                             {"kind": "dispatch", "step": "mr_open", "agent": "codex"}]}
    assert orchestrate.last_builder(_verify_row("c"), dash_run, agents) == "claude"
    rereview = {"activity": [{"kind": "rereview", "step": "verified", "agent": "agy", "role": "build"}]}
    assert orchestrate.last_builder(_verify_row("d"), rereview, agents) == "agy"
    mine = _verify_row("e", agent={"state": "done", "type": "claude", "last": ""})
    legacy = {"activity": [{"kind": "attempt", "step": "ci_green", "summary": "Started ci green (codex via center)"},
                           {"kind": "dispatch", "step": "mr_open", "agent": "claude"}]}  # its agent only in its summary
    assert orchestrate.last_builder(mine, legacy, agents) == "codex"
    for who in (None, "agent"):  # a dashboard launch that doesn't name its agent: who built it is unknown, so the row's
        old = {"activity": [{"kind": "attempt", "step": "ci_green", "summary": "Started ci green (agent via basement)", "agent": who},
                            {"kind": "dispatch", "step": "mr_open", "agent": "codex"}]}
        assert orchestrate.last_builder(mine, old, agents) == "claude"
    ws_state.record_attempt("bb", step="ci_green", agent="codex", source="basement")
    ws_state.record_attempt("bb", step="ci_green", source="basement")  # Basement didn't say which agent: "agent"
    assert orchestrate.last_builder(mine, ws_state.load("bb"), agents) == "claude"
    held = {"activity": [{"kind": "rereview", "step": "verified", "summary": "Diff re-review held at abc (fail-closed)"},
                         {"kind": "attempt", "step": "", "summary": "Reset stage attempts"},  # neither is a launch
                         {"kind": "dispatch", "step": "ci_green", "agent": "codex"}]}
    assert orchestrate.last_builder(mine, held, agents) == "codex"


def test_record_attempt_stamps_a_verifier_launch(cfg):
    ws_state.record_attempt("ra", step="verified", agent="agy", kind="verify", sha="abc")
    ws_state.record_attempt("ra", step="verified", agent="codex", sig="verified-fix@abc", sha="abc")  # a console fix of a verdict
    ws_state.record_attempt("ra", step="verified", agent="claude", sha="abc")  # unsaid: as before roles
    c = ws_state.load("ra")
    assert [(d["agent"], d.get("role")) for d in c["dispatches"]] == [("claude", None), ("codex", "build"), ("agy", "verify")]
    assert [(e.get("agent"), e.get("role")) for e in c["activity"][:3]] == [("claude", None), ("codex", "build"), ("agy", "verify")]
    assert orchestrate.last_builder(_verify_row("ra"), {"activity": c["activity"]}, ["agy", "claude", "codex"]) == "codex"


def test_stalled_fresh_verifier_hands_off_past_the_builder(cfg):
    greenlight.CONFIG["agents"] = ["agy", "claude", "codex"]
    card = {"dispatches": [{"agent": "agy", "step": "verified", "sig": "verified@abc", "role": "verify"}],
            "activity": [{"kind": "dispatch", "step": "ci_green", "agent": "claude"}]}
    verdict = {"choice": orchestrate.FORK[1]}
    assert orchestrate._dispatch_handoff(_verify_row("v"), {"why": "stuck"}, card, verdict)[0] == "codex"
    codex_stalled = {**card, "dispatches": [{"agent": "codex", "step": "verified", "sig": "verified@abc", "role": "verify"}]}
    assert orchestrate._dispatch_handoff(_verify_row("v"), {"why": "stuck"}, codex_stalled, verdict)[0] == "agy"  # not round to claude
    ci = row("c", "ci_green")  # any other step: the next agent in turn, as before
    assert orchestrate._dispatch_handoff(ci, {"why": "stuck"}, card, verdict)[0] == "claude"
    alone = {**codex_stalled, "activity": [{"kind": "dispatch", "step": "ci_green", "agent": "agy"}]}  # agy built it
    greenlight.CONFIG["agents"] = ["agy", "codex"]
    assert orchestrate._dispatch_handoff(_verify_row("v"), {"why": "stuck"}, alone, verdict)[0] == "agy"  # none other left


def test_orchestrators_verifier_skips_a_basement_build_under_a_config_alias(cfg):
    """Config says antigravity, the Basement records its build as agy: one agent, so the fresh verifier isn't it."""
    ws_state.record_attempt("al", step="threads", agent="agy", kind="threads", source="basement")
    card, verdict = ws_state.load("al"), {"choice": orchestrate.FORK[1]}
    r = _verify_row("al", card="al", agent={"state": "done", "type": "codex", "last": ""})
    for agents in (["antigravity", "codex", "claude"], ["codex", "antigravity", "claude"]):
        greenlight.CONFIG["agents"] = agents
        assert orchestrate.last_builder(r, card, agents) == "antigravity", agents
        assert orchestrate._cross_model_verifier(r, card, agents) == "codex", agents
        assert [a for a, _ in orchestrate.route_order(r, card)] == ["codex", "claude", "antigravity"], agents
    stalled = {**card, "dispatches": [{"agent": "codex", "step": "verified", "role": "verify"}, *card["dispatches"]]}
    assert orchestrate._dispatch_handoff(r, {"why": "x"}, stalled, verdict)[0] == "claude"  # not round to the builder
    greenlight.CONFIG["agents"] = ["antigravity", "codex", "claude"]  # the builder's own verifier stalled: the next in turn,
    mine = {**card, "dispatches": [{"agent": "agy", "step": "verified", "role": "verify"}, *card["dispatches"]]}
    assert orchestrate._dispatch_handoff(r, {"why": "x"}, mine, verdict)[0] == "codex"  # not the row's agent demoted for it
    tired = row("t", "ci_green", agent={"state": "done", "type": "agy", "last": ""})  # the row's agy is out of tokens
    assert [a for a, _ in orchestrate.route_order(tired, {}, exhausted={"agy"})] == ["codex", "claude"]
    both = ["antigravity", "agy", "claude"]  # one harness listed under both names: neither verifies its build
    assert orchestrate._cross_model_verifier(r, card, both) == "claude"


def _commit(repo, msg, when):
    """A commit on repo's current branch at unix time `when` (author and committer); its sha."""
    env = {**os.environ, "GIT_AUTHOR_DATE": f"@{when} +0000", "GIT_COMMITTER_DATE": f"@{when} +0000"}
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", msg], check=True, env=env)
    return subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()


def test_verifier_skips_the_trailer_builder_over_a_launch_that_pushed_nothing(cfg, git_repo):
    """#505's own card: agy's ci launch hit its quota and pushed nothing, then claude pushed every commit from a session the
    card never recorded (each with a Claude trailer). The fresh verifier goes to codex, not claude, while codex is left."""
    repo, now = git_repo("wt"), int(time.time())
    old = _commit(repo, "first fix\n\nCo-Authored-By: Claude Opus 5.5", now - 1000)
    ws_state.record_attempt("own", step="ci_green", agent="agy", kind="ci", source="autorun", sha=old)  # quota-dead
    head = _commit(repo, "review fixes\n\nCo-Authored-By: Claude Opus 5.5", now + 100)  # from an unrecorded session
    card, agents = ws_state.load("own"), ["claude", "codex", "agy"]
    greenlight.CONFIG["agents"] = agents
    nxt = {"agent": "claude", "action": "Re-verify after fixes (round 2/3) [agy out of tokens: dispatch with claude]"}
    r = _verify_row("own", card="own", path=str(repo), nxt=nxt, agent={"state": "done", "type": "agy", "last": ""})
    r["mr"]["sha"] = head
    assert orchestrate.last_builder(r, card, agents) == "claude"
    assert orchestrate.verifier_order(r, card, agents) == ["codex", "agy", "claude"]
    greenlight.verifier_not_builder([r])  # the scan's pick and its note
    assert r["next"]["agent"] == "codex" and "[agy out of tokens: dispatch with codex]" in r["next"]["action"]
    assert [a for a, _ in orchestrate.route_order(r, card, exhausted={"agy"})][0] == "codex"
    gone = {**r, "path": str(repo.parent / "missing")}  # no checkout (or the sha not fetched): the card, as before
    assert orchestrate.last_builder(gone, card, agents) == "agy"


def test_a_build_newer_than_the_head_commit_keeps_its_builder(cfg, git_repo):
    """A build still running, or one recorded over a stale scan row (it pushed Y, the row still says X): no commit is newer
    than its launch, so the card's builder stands over the older commit's trailer. A merge of main isn't the PR's work."""
    repo, now, agents = git_repo("wt"), int(time.time()), ["claude", "codex", "agy"]
    greenlight.CONFIG["agents"] = agents
    x = _commit(repo, "claude's fix\n\nCo-Authored-By: Claude Opus 5.5", now - 1000)
    ws_state.record_attempt("run", step="threads", agent="codex", kind="threads", source="basement", sha=x)
    r = _verify_row("run", card="run", path=str(repo))
    r["mr"]["sha"] = x
    assert orchestrate.last_builder(r, ws_state.load("run"), agents) == "codex"
    assert orchestrate.verifier_order(r, ws_state.load("run"), agents)[0] != "codex"
    # main merged in with an agy commit on it: the branch's own newest commit (claude's, after the launch) decides
    branch = subprocess.run(["git", "-C", str(repo), "branch", "--show-current"], capture_output=True, text=True).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", "-b", "side"], check=True)
    _commit(repo, "main's work\n\nCo-authored-by: Antigravity", now + 200)
    subprocess.run(["git", "-C", str(repo), "checkout", "-q", branch], check=True)
    _commit(repo, "more\n\nCo-Authored-By: Claude Opus 5.5", now + 100)
    subprocess.run(["git", "-C", str(repo), "merge", "-q", "--no-edit", "side"], check=True,
                   env={**os.environ, "GIT_COMMITTER_DATE": f"@{now + 300} +0000"})
    r["mr"]["sha"] = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
    assert orchestrate.last_builder(r, ws_state.load("run"), agents) == "claude"


def test_commit_builder_reads_each_agents_trailer(cfg, git_repo):
    repo, now = git_repo("wt"), int(time.time())
    for i, (msg, agents, want) in enumerate((("Co-Authored-By: Codex", ["claude", "codex"], "codex"),
                                             ("Co-authored-by: Gemini 4", ["claude", "antigravity"], "antigravity"),
                                             ("Co-authored-by: Gemini 4", ["gemini", "agy"], "gemini"),
                                             ("Co-Authored-By: Claude Fable 5.2", ["codex", "agy"], None),  # not listed
                                             ("Co-authored-by: ci", ["claude", "codex"], None))):
        greenlight.CONFIG["agents"] = agents
        r = _verify_row("t", path=str(repo))
        r["mr"]["sha"] = _commit(repo, f"x{i}\n\n{msg}", now + i)
        assert orchestrate.commit_builder(r, agents)[0] == want, msg
    # the orchestrator reads it over every harness (gemini among them): config's antigravity is still the builder
    greenlight.CONFIG["agents"] = ["antigravity", "claude"]
    r = _verify_row("g", path=str(repo))
    r["mr"]["sha"] = _commit(repo, "g\n\nCo-authored-by: Gemini 4", now + 50)
    assert [a for a, _ in orchestrate.route_order(r, {})] == ["claude", "antigravity"]


def test_builder_turns_drop_the_verifiers_agent(cfg):
    tired = _verify_row("v", nxt={"agent": "codex"})  # the scan's out-of-tokens verifier pick: not the builder's work
    assert "agent" not in orchestrate.as_push_turn(tired, 1)["next"]
    assert "agent" not in orchestrate.as_tryout_builder_fix(tired, {"gates": [{"name": "lint", "ok": False}]})[0]["next"]
    res = {"failed": {"name": "lint", "result": "fail", "rc": 1}}
    assert "agent" not in orchestrate.as_builder_fix(tired, res)["next"]


def _recorded_env(monkeypatch):
    monkeypatch.setattr(greenlight, "note", lambda *a, **k: None)
    logged = []
    monkeypatch.setattr(orchestrate, "log", lambda e, row=None: logged.append({**e, "row": row}))
    monkeypatch.setattr(orchestrate, "LAST_LAUNCH", {"model": "opus", "effort": "high"})
    return logged


def test_dispatch_records_its_model_and_role(cfg, monkeypatch):
    logged = _recorded_env(monkeypatch)
    for name, r in (("b", row("b", "ci_green", mr=True)), ("v", _verify_row("v"))):
        r["card"] = name
        assignment = orchestrate.record_dispatch(r, "s@abc")
        orchestrate._record_dispatch_success(r, name, {"sig": "s@abc"}, name, "#1", "claude", None, assignment, None, [], [])
    assert [(e["did"], e["model"]) for e in logged] == [("dispatched claude", "opus")] * 2
    for name, role in (("b", "build"), ("v", "verify")):
        c = ws_state.load(name)
        assert (c["dispatches"][0]["agent"], c["dispatches"][0]["role"]) == ("claude", role)
        assert (c["activity"][0]["model"], c["activity"][0]["role"]) == ("opus", role)
    monkeypatch.setattr(orchestrate, "LAST_LAUNCH", {})
    assert orchestrate.launched_model("claude") == "default"  # the harness's own default: said so, not left blank


def test_rereview_fix_records_its_builder_and_model(cfg, monkeypatch):
    logged = _recorded_env(monkeypatch)
    monkeypatch.setattr(orchestrate, "_rereview_live_ready", lambda r, peers: None)
    monkeypatch.setattr(orchestrate, "dispatch", lambda *a, **k: ("codex", ""))
    r = _verify_row("rr")
    r["card"] = "rr"
    assert orchestrate._rereview_dispatch_fix(r, "rr", "abc", "main", "a contract broke", [])[0].startswith("dispatched codex")
    assert logged[-1]["did"] == "dispatched codex (rereview)" and logged[-1]["model"] == "opus"
    assert logged[-1]["row"] is r  # log() takes the repo from it
    c = ws_state.load("rr")
    assert c["dispatches"][0]["role"] == "build" and c["activity"][0]["agent"] == "codex"
    assert orchestrate.last_builder(r, {"activity": c["activity"]}, ["claude", "codex"]) == "codex"


def _built_by(name, agent):
    ws_state.record_activity(name, f"Dispatched {agent} for ci_green", kind="dispatch", step="ci_green", agent=agent, role="build")


def _builder_now_and_after_a_step_change(r, name, agents=("claude", "codex")):
    card = ws_state.load(name)
    return orchestrate.last_builder(r, card, list(agents)), orchestrate.last_builder(r, {"activity": card["activity"]}, list(agents))


def test_a_push_turn_is_no_build(cfg):
    _built_by("p", "codex")
    r = _verify_row("p", card="p")
    push = orchestrate.as_push_turn(r, 2)  # claude routed to push codex's unpushed commits: codex still built it
    assignment = orchestrate.record_dispatch(push, orchestrate.sig(r))  # as _launch_and_record_dispatch, on the converted row
    orchestrate._record_dispatch_success(push, "p", {"sig": orchestrate.sig(r)}, "p", "#1", "claude", None, assignment, None, [], [])
    card = ws_state.load("p")
    assert card["dispatches"][0]["role"] == card["activity"][0]["role"] == "push", card
    assert _builder_now_and_after_a_step_change(r, "p") == ("codex", "codex")
    gate = orchestrate.as_builder_fix(r, {"failed": {"name": "lint", "result": "fail", "rc": 1}})  # a failed gate's fix is one
    assignment = orchestrate.record_dispatch(gate, orchestrate.sig(r))
    orchestrate._record_dispatch_success(gate, "p", {"sig": orchestrate.sig(r)}, "p", "#1", "claude", None, assignment,
                                         {"failed": {"name": "lint"}}, [], [])
    assert _builder_now_and_after_a_step_change(r, "p") == ("claude", "claude")


@pytest.mark.parametrize("kind", ["threads", "ci", "conflicts"])
def test_a_fix_beside_verify_is_a_build(cfg, kind):
    _built_by("t", "codex")
    ws_state.record_attempt("t", step="verified", agent="claude", kind=kind, sha="abc", mr_iid=1)
    assert _builder_now_and_after_a_step_change(_verify_row("t", card="t"), "t") == ("claude", "claude")


@pytest.mark.parametrize("kind", ["suggest", "review", "verify", ""])
def test_the_verify_and_a_review_beside_it_are_no_builds(cfg, kind):
    _built_by("s", "claude")
    ws_state.record_attempt("s", step="verified", agent="codex", kind=kind, sha="abc", mr_iid=1)
    assert _builder_now_and_after_a_step_change(_verify_row("s", card="s"), "s") == ("claude", "claude")


def test_your_diff_notes_agent_builds(cfg):
    _built_by("n", "claude")
    ws_state.record_attempt("n", step="verified", agent="codex", kind="review", source="notes", sha="abc", mr_iid=1)
    assert _builder_now_and_after_a_step_change(_verify_row("n", card="n"), "n") == ("codex", "codex")


def test_last_builder_is_the_newest_across_dispatches_and_activity(cfg):
    agents = ["agy", "claude", "codex"]
    card = {"dispatches": [{"step": "verified", "agent": "agy", "role": "verify", "ts": 100},
                           {"step": "verified", "agent": "codex", "role": "build", "ts": 50}],
            "activity": [{"kind": "attempt", "step": "verified", "agent": "claude", "role": "build", "ts": 200,  # dash.run's
                          "summary": "Started threads (claude via center)"}]}                                    # saved fix
    assert orchestrate.last_builder(_verify_row("a"), card, agents) == "claude"
    card["activity"][0]["ts"] = 40  # older than codex's fix: codex
    assert orchestrate.last_builder(_verify_row("a"), card, agents) == "codex"
    card["dispatches"].insert(0, {"step": "verified", "agent": "agent", "ts": 300})  # an unnamed launch, newest: the row's agent
    assert orchestrate.last_builder(_verify_row("a", agent={"state": "done", "type": "agy", "last": ""}), card, agents) == "agy"


def test_a_handoffs_fallback_keeps_the_builder_last(cfg):
    greenlight.CONFIG["agents"] = ["claude", "agy", "codex", "opencode"]
    card = {"dispatches": [{"step": "verified", "agent": "agy", "sig": "verified@abc", "role": "verify"}],
            "activity": [{"kind": "dispatch", "step": "ci_green", "agent": "claude", "role": "build"}]}
    order = [a for a, _ in orchestrate.route_order(_verify_row("h"), card, first="codex")]
    assert order[0] == "codex" and order[-1] == "claude", order  # the handoff leads; out of tokens, never the builder next
    order = [a for a, _ in orchestrate.route_order(row("h", "ci_green"), card, first="codex")]
    assert order[:2] == ["codex", "claude"], order  # a builder's turn: as given


def test_a_row_with_no_next_step_is_no_verifiers_turn(cfg):
    assert not orchestrate.fresh_verifier({"next": None, "mr": None})
def test_last_builder_reads_a_roleless_fix_at_verified_as_a_build(cfg):
    """A card from before roles: a threads fix started at `verified` pushed code, so it's the newest build, not a verifier."""
    agents = ["codex", "claude", "agy"]
    card = {"dispatches": [{"step": "verified", "agent": "claude", "kind": "threads", "sig": "verified@abc"},
                           {"step": "verified", "agent": "codex", "sig": "verified-fix@abc"}]}
    assert orchestrate.last_builder(_verify_row("a"), card, agents) == "claude"
    moved = {"activity": [{"kind": "attempt", "step": "verified", "summary": "Started threads (claude via basement)"},
                          {"kind": "dispatch", "step": "ci_green", "agent": "codex"}]}
    assert orchestrate.last_builder(_verify_row("a"), moved, agents) == "claude"
    verifier = {"activity": [{"kind": "attempt", "step": "verified", "summary": "Started verify (agy via basement)"},
                             {"kind": "dispatch", "step": "ci_green", "agent": "codex"}]}
    assert orchestrate.last_builder(_verify_row("a"), verifier, agents) == "codex"  # a verifier's launch still isn't one


@pytest.mark.parametrize("fails_on", [1, 2])
def test_full_send_lookup_failure_rejects_launch_without_trying_another_route(cfg, monkeypatch, fails_on):
    launched = []
    _dispatch_env(monkeypatch, launched)
    r = row("failed-lookup", card="failed-lookup")
    member = mock.Mock(side_effect=[False] * (fails_on - 1) + [OSError("membership unavailable")])
    monkeypatch.setattr(orchestrate.fullsend, "is_member", member)
    agent, reason = orchestrate.dispatch(r, ws_state.load(r["card"]))
    assert agent is None and "membership unavailable" in reason
    assert member.call_count == fails_on
    assert not launched


def test_dispatch_uses_one_prompt_pick_for_order_and_effort(cfg, monkeypatch):
    r = row("picked", card="picked")
    picked = mock.Mock(return_value=("codex", "gpt-5.5", "high"))
    monkeypatch.setattr(orchestrate, "prompt_pick", picked)
    monkeypatch.setattr(orchestrate, "brief", lambda *a: "brief")
    launch = mock.Mock()
    monkeypatch.setattr(orchestrate, "launch", launch)
    assert orchestrate.dispatch(r, ws_state.load("picked")) == ("codex", "")
    launch.assert_called_once_with("codex", r["id"], "brief", model="gpt-5.5", effort="high")
    picked.assert_called_once_with(r)


@pytest.mark.parametrize("change", ["generation", "review", "read_timeout"])
def test_quota_fallback_rechecks_authorization_after_preparing_its_brief(cfg, monkeypatch, change):
    launched = []
    _dispatch_env(monkeypatch, launched, fail=["claude"])
    r = row("guard", card="guard", _fs_generation="original", _review_assignment="initial", _workspace_tick=True)
    prepared = []

    def prepare_brief(r, card, handoff):
        prepared.append(handoff)
        return "brief"

    def generation(_):
        if len(prepared) == 2:
            if change == "read_timeout":
                raise TimeoutError("private-read-path")
            if change == "generation":
                return "replacement"
        return "original"

    wake = mock.Mock()
    monkeypatch.setattr(orchestrate, "brief", prepare_brief)
    monkeypatch.setattr(orchestrate.fullsend, "generation", generation)
    monkeypatch.setattr(orchestrate.fullsend, "wake", wake)
    monkeypatch.setattr(orchestrate, "_review_current", lambda *_: change != "review" or len(prepared) < 2)
    agent, reason = orchestrate.dispatch(r, ws_state.load("guard"))
    assert agent is None and orchestrate._launch_rejected(reason)
    assert len(prepared) == 2 and prepared[1] and launched == [("claude", None)]
    assert "private-read-path" not in reason
    if change == "read_timeout":
        assert r["_preflight_deferred"]
        wake.assert_called_once()
    else:
        wake.assert_not_called()


@pytest.mark.parametrize("change", ["unchanged", "goal", "head", "peer", "assignment"])
def test_quota_fallback_rechecks_live_state_after_preparing_its_brief(cfg, monkeypatch, change):
    launched = []
    target, peer = (row(name, mr=True, card=name) for name in ("target", "peer"))
    rows = {r["id"]: {"branch": r["branch"], "comment": "", "agents": []} for r in (target, peer)}
    _dispatch_env(monkeypatch, launched, fail=["claude"], live=lambda r: rows[r["id"]])
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"worktrees": []})
    monkeypatch.setattr(orchestrate, "scanned_mr_state", lambda r: "initial")
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: "initial")

    def prepare_brief(r, card, handoff):
        if handoff:
            if change == "goal":
                rows[target["id"]]["comment"] = "hold"
            elif change == "head":
                monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: "new head")
            elif change == "peer":
                rows[peer["id"]]["agents"] = [{"state": "working"}]
            elif change == "assignment":
                ws_state.save(card | {"branch": "changed"})
        return "brief"

    brief = mock.Mock(side_effect=prepare_brief)
    monkeypatch.setattr(orchestrate, "brief", brief)
    card = ws_state.load(target["card"])
    agent, reason = orchestrate.dispatch(target, card, peers=[peer], assignment=ws_state.situation_token(card))
    assert brief.call_count == 2 and brief.call_args.args[2]
    if change == "unchanged":
        assert (agent, reason) == ("codex", "")
        assert launched == [("claude", None), ("codex", None)]
        return
    why = "linked workspace active or pending" if change == "peer" else "workspace or request changed"
    assert agent is None and reason == f"rejected: {why} before quota fallback"
    assert launched == [("claude", None)]


def test_ambiguous_quota_fallback_never_tries_a_third_agent(cfg, monkeypatch):
    _dispatch_env(monkeypatch, [])
    greenlight.CONFIG["agents"] = ["claude", "codex", "agy"]
    launch = mock.Mock(side_effect=[RuntimeError("usage limit reached"), TimeoutError("timeout after login expired: private")])
    monkeypatch.setattr(orchestrate, "launch", launch)
    r = row("uncertain", card="uncertain")
    agent, reason = orchestrate.dispatch(r, ws_state.load("uncertain"))
    assert agent is None and not orchestrate._launch_rejected(reason)
    assert "unconfirmed" in reason and "private" not in reason
    assert [call.args[0] for call in launch.call_args_list] == ["claude", "codex"]


def test_quota_fallback_checks_new_links_even_without_a_source_branch(cfg, monkeypatch):
    launched = []
    _dispatch_env(monkeypatch, launched, fail=["claude"])
    r = row("branch", mr=True, card="branch")
    r["mr"].pop("source_branch")
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: "same")
    monkeypatch.setattr(orchestrate, "scanned_mr_state", lambda r: "same")
    peer = {"worktreeId": "new", "branch": "refs/heads/branch", "agents": [{"state": "working"}]}
    monkeypatch.setattr(greenlight, "orca", lambda *a, **kw: {"worktrees": [peer]})
    agent, reason = orchestrate.dispatch(r, ws_state.load(r["card"]))
    assert not agent and "newly linked workspace active" in reason
    assert launched == [("claude", None)]


@pytest.mark.parametrize("change", ["goal", "branch", "link", "listing", "lookup"])
def test_quota_fallback_rechecks_the_scanned_peer_before_launch(cfg, monkeypatch, change):
    launched = []
    target, peer = (row(name, mr=True, card=name) for name in ("target", "peer"))
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: "same")
    monkeypatch.setattr(orchestrate, "scanned_mr_state", lambda r: "same")

    def live(r):
        fresh = {"worktreeId": r["id"], "branch": r["branch"], "comment": "", "agents": []}
        if r["id"] == peer["id"]:
            if change == "lookup":
                raise OSError("unavailable")
            fresh.update({"goal": {"comment": "hold"}, "branch": {"branch": "new"}, "link": {"linkedPR": 42}}.get(change, {}))
        return fresh

    _dispatch_env(monkeypatch, launched, fail=["claude"], live=live)
    listing = mock.Mock(side_effect=OSError("unavailable")) if change == "listing" else mock.Mock(return_value={"worktrees": []})
    monkeypatch.setattr(greenlight, "orca", listing)
    agent, reason = orchestrate.dispatch(target, ws_state.load("target"), peers=[peer])
    assert not agent and "quota fallback" in reason
    assert launched == [("claude", None)]


@pytest.mark.parametrize(("change", "reason"), [
    ("gone", "workspace changed"),
    ("branch", "workspace changed"),
    ("link", "workspace changed"),
    ("goal", "goal changed"),
    ("listing", "couldn't recheck linked workspaces"),
])
def test_merge_stops_before_forge_read_when_linked_peer_changes(cfg, monkeypatch, change, reason):
    target, peer = (row(name, step="merge", mr=True, card=name) for name in ("target", "peer"))

    def live(r, snapshot):
        fresh = {"worktreeId": r["id"], "branch": r["branch"], "comment": "", "agents": []}
        if r["id"] == peer["id"]:
            if change == "gone":
                return None
            fresh.update({"goal": {"comment": "revised"}, "branch": {"branch": "other"}, "link": {"linkedPR": 42}}.get(change, {}))
        return fresh

    listing = mock.Mock(side_effect=OSError("unavailable"))
    forge = mock.Mock()
    monkeypatch.setattr(orchestrate, "live_worktree", live)
    monkeypatch.setattr(greenlight, "orca", listing)
    monkeypatch.setattr(orchestrate, "current_mr_state", forge)
    command, error = orchestrate.guard_merge(target, ["gh", "pr", "merge", "1"], peers=[peer])
    assert command is None and reason in error
    assert listing.call_count == int(change == "listing")
    forge.assert_not_called()


def test_fallback_cannot_use_a_model_that_became_the_full_send_builder(cfg, monkeypatch):
    launched = []
    _dispatch_env(monkeypatch, launched, fail=["claude"])
    r = row("verify", step="verified", mr=True, card="verify")
    monkeypatch.setattr(orchestrate, "current_mr_state", lambda r: "same")
    monkeypatch.setattr(orchestrate, "scanned_mr_state", lambda r: "same")
    monkeypatch.setattr(greenlight, "orca", lambda *args: {"worktrees": []})
    monkeypatch.setattr(orchestrate, "prompt_pick", lambda _: None)
    monkeypatch.setattr(guardrails, "candidates", lambda _: ([("claude", None), ("codex", "gpt-5.5")], "agents"))
    monkeypatch.setattr(orchestrate.fullsend, "is_member", lambda _: bool(launched))
    monkeypatch.setattr(orchestrate.fullsend, "route", lambda: ("codex", "gpt-5.5", None))
    agent, reason = orchestrate.dispatch(r, ws_state.load("verify"))
    assert not agent and "verifier" in reason.lower()
    assert launched == [("claude", None)]


@pytest.fixture()
def stock_agents(gl_home, monkeypatch):
    """Real executable lookup and local sign-in files, independent of this host."""
    monkeypatch.setenv("HOME", str(gl_home))
    monkeypatch.setenv("CODEX_HOME", str(gl_home / ".codex"))
    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fixture")
    for name in greenlight.DEFAULT_AGENTS:
        exe = gl_home / name
        exe.write_text("#!/bin/sh\necho done\n")
        exe.chmod(0o700)
        greenlight.CONFIG["harnesses"][name] = {"bin": str(exe)}
    token = gl_home / ".gemini/antigravity-cli/antigravity-oauth-token"
    token.parent.mkdir(parents=True)
    token.write_text(json.dumps({"token": {"access_token": "fixture"}}))
    (gl_home / ".codex").mkdir()
    (gl_home / ".codex/auth.json").write_text('{"tokens":{"access_token":"fixture"}}')
    return gl_home


@pytest.mark.parametrize(("builder", "reviewer"), [("claude", "agy"), ("agy", "codex"), ("codex", "claude")])
def test_builder_and_independent_reviewer(stock_agents, builder, reviewer, monkeypatch, capsys):
    import bughunt_quality
    agents = [builder, reviewer, *(a for a in greenlight.DEFAULT_AGENTS if a not in (builder, reviewer))]
    greenlight.CONFIG["agents"] = agents
    launched = []
    _dispatch_env(monkeypatch, launched)
    assert orchestrate.dispatch(row("ws"), ws_state.load("ws")) == (builder, "")
    assert launched == [(builder, None)]
    assert bughunt_quality.main(["pick-reviewer", builder, "--all"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["harness"] == reviewer
    assert bughunt_quality.pick_cross_model_reviewer(builder) == ("claude", builder != "claude")


def test_missing_and_signed_out_fallback_across_workflows(stock_agents, monkeypatch, capsys):
    import auto
    import bughunt_quality
    import dash
    assert greenlight.config()["agents"] == ["claude", "codex", "agy"]
    (stock_agents / "claude").unlink()
    (stock_agents / ".codex/auth.json").unlink()
    launched = []
    _dispatch_env(monkeypatch, launched)
    assert orchestrate.dispatch(row("ws"), ws_state.load("ws")) == ("agy", "")
    assert launched == [("agy", None)]
    assert dash._launch_available(lambda *a, **kw: "started", "claude") == ("agy", "started")
    assert dash._launch_with_login(lambda *a, **kw: "started", "claude") == ("agy", "started", "default")
    # Another host's workspace: this machine's missing binary and logins don't speak for that host.
    assert dash._launch_available(lambda *a, **kw: "started", "claude", local=False) == ("claude", "started")
    assert dash._launch_with_login(lambda *a, **kw: "started", "claude", local=False) == ("claude", "started", "default")
    launched.clear()
    assert orchestrate.dispatch(row("remote", hostId="paired-host"), ws_state.load("remote")) == ("claude", "")
    assert launched == [("claude", None)]
    auto.save({"job": {"schedule": "* * * * *", "prompt": "check"}})
    auto.execute("job")
    rec = json.loads((auto.DIR / "runs.jsonl").read_text())
    assert rec["engine"] == "agy" and rec["status"] == "ok"
    with open(rec["log"]) as f:
        log = f.read()
    assert "claude (missing)" in log and "codex (auth)" in log
    assert bughunt_quality.main(["pick-reviewer", "codex", "--all"]) == 0
    assert [e["harness"] for e in json.loads(capsys.readouterr().out)] == ["agy"]
    (stock_agents / ".gemini/antigravity-cli/antigravity-oauth-token").write_text("{}")
    assert bughunt_quality.pick_cross_model_reviewer("codex") == ("none", False)
    assert orchestrate.dispatch(row("ws"), ws_state.load("ws"))[1] == (
        "rejected: No agent can start. codex, agy: not signed in (run it once in a terminal on that machine)")


def test_explicit_config_and_scoped_review_quota(stock_agents, capsys):
    import auto
    import bughunt
    import bughunt_quality
    config = {"agents": ["antigravity", "claude"], "harnesses": greenlight.CONFIG["harnesses"],
              "routing": {"steps": {"ci_green": ["claude:opus"]}},
              "model_fallbacks": {"review": ["agy:gemini-test"], "auto": ["claude:sonnet"]}}
    config["harnesses"]["agy"].update(model="claude-test", effort="high")
    (stock_agents / "config.json").write_text(json.dumps(config))
    greenlight.CONFIG.update(greenlight.config())
    assert greenlight.CONFIG["agents"] == ["antigravity", "claude"]
    assert orchestrate.route_order(row("ws"), {}) == [("claude", "opus")]
    assert auto._auto_chain({})[:2] == [("agy", None, None), ("claude", "sonnet", None)]
    assert bughunt_quality.main(["pick-reviewer", "claude", "--all"]) == 0
    assert json.loads(capsys.readouterr().out)[0] == {"harness": "agy", "model": "claude-test", "effort": "high"}
    harness.record_limit("agy", "You have exhausted your daily quota on this model.", model="claude-test")
    assert bughunt_quality._review_candidates("claude", None, lifecycle=True)[0] == [
        ("agy", "gemini-test", None), ("claude", None, None)]
    assert "agy:claude-test (cooldown)" in capsys.readouterr().err
    assert bughunt._probe_agent_auth("agy") == (False, "capped (cooldown)")
    greenlight.CONFIG["model_fallbacks"]["bughunt"] = ["agy:gemini-test"]
    assert bughunt._probe_agent_auth("antigravity") == (True, "fallback model available")


def test_doctor_reports_missing_cli_even_during_cooldown(stock_agents):
    import bughunt

    harness.record_limit("codex", "You've hit your weekly usage limit")
    assert harness.is_capped("codex") == "cooldown"
    (stock_agents / "codex").unlink()
    assert bughunt._probe_agent_auth("codex") == (False, "not installed")


def test_excluded_author_and_broken_auth_probe(stock_agents, monkeypatch):
    import bughunt_quality
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    (stock_agents / "claude").write_bytes(b"#!/bin/sh\necho \xff\nexit 1\n")
    assert harness.unavailable("claude") == "auth"
    assert bughunt_quality.pick_cross_model_reviewer("codex", ["claude"]) == ("none", False)
    agents = ["claude", "agy"]
    assert bughunt_quality.pick_cross_model_reviewer("codex", agents) == ("none", False)
    assert bughunt_quality._review_candidates("codex", agents, lifecycle=True) == ([("agy", None, None)], "codex")


def test_local_login_status_and_blank_environment(stock_agents, monkeypatch):
    for key in ("CODEX_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        monkeypatch.setenv(key, "   ")
    (stock_agents / "claude").write_text("""#!/bin/sh
echo '{"loggedIn":false}'
""")
    (stock_agents / ".codex/auth.json").unlink()
    assert harness.unavailable("claude") == "auth"
    assert harness.unavailable("codex") == "auth"
    (stock_agents / "codex").write_text("""#!/bin/sh
[ "$*" = "login status" ] || exit 1
echo "Warning: update available" >&2
echo "Logged in using ChatGPT" >&2
""")
    assert harness.unavailable("codex") is None


def test_codex_api_key_allows_headless_but_not_interactive_launches(stock_agents, synthetic_controls, monkeypatch):
    import auto
    import bughunt
    import bughunt_quality

    (stock_agents / "claude").unlink()
    (stock_agents / ".codex/auth.json").unlink()
    (stock_agents / "codex").write_text("""#!/bin/sh
[ "$*" = "login status" ] && exit 1
echo "codex exec ok"
""")
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-headless")
    # Headless callers (auto, bughunt, review) accept CODEX_API_KEY without auth.json
    assert bughunt._probe_agent_auth("codex") == (True, "installed+auth")
    assert bughunt.agent_candidates(["codex"], "bughunt") == [("codex", None, None)]
    assert bughunt_quality.pick_cross_model_reviewer("claude", ["codex"]) == ("codex", True)
    auto.save({"job": {"schedule": "* * * * *", "prompt": "check", "provider": "codex"}})
    auto.execute("job")
    rec = json.loads((auto.DIR / "runs.jsonl").read_text())
    assert (rec["engine"], rec["status"]) == ("codex", "ok")
    # Interactive callers (orchestrate dispatch, lifecycle pick-reviewer) still require auth.json or keyring login
    assert bughunt.agent_candidates(["codex"], "lifecycle") == []
    launched = []
    _dispatch_env(monkeypatch, launched)
    assert orchestrate.dispatch(row("ws"), ws_state.load("ws")) == ("agy", "")
    assert launched == [("agy", None)]


def test_nightly_reviewer_allows_slow_claude_login(stock_agents, monkeypatch):
    import bughunt_quality

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    (stock_agents / "claude").write_text("""#!/bin/sh
[ "$*" = "auth status" ] || exit 1
sleep 2.1
echo '{"loggedIn":true}'
""")
    assert bughunt_quality.pick_cross_model_reviewer("codex") == ("claude", True)


def test_fullsend_stall_retries_once_then_asks_in_yolo(watch, cfg, monkeypatch):
    import auto
    import external
    import fullsend
    import yolo

    monkeypatch.setattr(yolo, "on", lambda *_: True)
    pane = watch[0]
    r = _working() | {"_base_next": {"owner": "agent"}}
    idle = row("ws", path=r["path"]) | {"card": "ws"}
    gen = fullsend.set_member(r["path"], "ws", "ws", True, wid=r["id"], branch="ws")[0]["generation"]
    term = pane.orca("terminal", "list")["terminals"][0] | {"worktreeId": r["id"]}
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"terminals": [term]} if a[1] == "list" else pane.orca(*a))
    monkeypatch.setattr(ade_basement, "tmux", lambda *_: term["session"] + " 0 1 1 1234")
    monkeypatch.setattr(ade_basement, "_session_launched", lambda *_: True)
    monkeypatch.setattr(ade_basement, "_runs_harness", lambda *_: True)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    tools = ["5678 1234 0:01.23 claude", "6700 5678 0:09.33 python scripts/tryout.py"]
    monkeypatch.setattr(external, "_ps", lambda *_: tools)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_k: "")
    killed, queued, prompts = [], [], []
    monkeypatch.setattr(auto, "kill_process_tree", killed.append)
    monkeypatch.setattr(fullsend, "wake", lambda r, **kw: queued.append(r | kw))
    monkeypatch.setattr(orchestrate, "head", lambda _: "abc")
    monkeypatch.setattr(orchestrate, "LAST_LAUNCH", {"session": term["session"], "handle": term["handle"]})
    monkeypatch.setattr(orchestrate, "brief", lambda *_: "brief")
    monkeypatch.setattr(orchestrate, "launch", lambda _agent, _id, prompt, **kw: prompts.append(prompt) or {"terminal": term})
    import decisions

    ping = mock.Mock(return_value={"asked": "1"})
    monkeypatch.setattr(greenlight, "ping", ping)
    monkeypatch.setattr(greenlight, "pinged", lambda update=None: {"@watchdog:ws": 1} if (update is None and ping.called) else {})
    monkeypatch.setattr(decisions, "load", lambda: [{"key": "@watchdog:ws", "answer": None, "closed": None}] if ping.called else [])
    start = int(time.time()) - 20000
    sig = orchestrate.sig(idle)
    assignment = orchestrate.record_dispatch(idle, sig)
    assert orchestrate.record_dispatch(idle, sig, "claude", expected=assignment)
    def tick(t):
        return guardrails.watchdog([r.copy()], {}, OPTS_W, now=start + t)

    assert not tick(0) and not tick(2000)  # still waiting for test capacity
    tools[1] = "6701 5678 0:01.00 python test.py"
    assert not tick(2100) and not tick(2160) and not queued
    tools[1] = "6701 5678 2:31.00 python test.py"
    assert not tick(4200)  # work without output
    assert not killed and not ping.called
    tools[0] = "5678 1234 4:50.00 claude"
    tools.pop()  # the test exited, leaving only the stalled harness
    assert tick(6300) and killed == [1234] and queued[-1]["_fs_generation"] == gen
    assert not tick(6301) and not ping.called
    assert not guardrails.watchdog([idle], {}, OPTS_W, now=start + 6320)
    card = ws_state.load("ws")
    assert orchestrate._plan_agent(idle, card, idle["next"], 0, 1, "", False, [], gen)[0]["do"] == "dispatch"
    card["handoff_epoch"] = "step detour"
    ws_state.save(card)
    token = orchestrate.record_dispatch(idle, sig)
    assert token != assignment and not orchestrate.record_dispatch(idle, sig)
    agent, err = orchestrate.dispatch(idle, card, first="claude", assignment=token)
    assert not err and prompts and "Preserve uncommitted work" in prompts[0]
    assert orchestrate.record_dispatch(idle, sig, agent, expected=token)
    assert not tick(6400)
    for n in range(30):
        tick(8500 + n)
    assert killed == [1234] and len(prompts) == 1
    ping.assert_called_once()
    assert ping.call_args.kwargs["never_auto"] and ping.call_args.kwargs["verbatim"]


def test_stall_ping_cannot_be_auto_answered_in_yolo(gl_home, monkeypatch):
    import yolo
    monkeypatch.setattr(greenlight, "_full_send_of", lambda *_: True)
    monkeypatch.setattr(yolo, "on", lambda *_: True)
    automatic = mock.Mock(return_value="later")
    monkeypatch.setattr(yolo, "question", automatic)
    key = "@watchdog:test"
    greenlight.ping("Agent stalled", key, ["ws"], "agent-stalled", ask=True, never_auto=True, verbatim=True)
    assert not automatic.called and key in greenlight.pinged()


def test_watchdog_retries_untracked_yolo_stall_when_ping_returns_none_and_marks_waiting(watch, monkeypatch):
    import dashboard_rows
    from orch import planner
    import fullsend

    pane, _, _, _ = watch
    t0 = time.time()
    r = _working()
    gen = fullsend.set_member(r["path"], "ws", "ws", True, wid=r["id"], branch="ws")[0]["generation"]
    attempts = []
    open_keys: set[str] = set()

    def fake_ping(text, key=None, ws=(), kind=None, **kw):
        attempts.append((key, kind, kw))
        return None

    import decisions

    monkeypatch.setattr(greenlight, "ping", fake_ping)
    monkeypatch.setattr(greenlight, "pinged", lambda update=None: {k: 1 for k in open_keys} if update is None else None)
    monkeypatch.setattr(decisions, "load", lambda: [{"key": k, "answer": None, "closed": None} for k in open_keys])

    assert guardrails.watchdog([r], {}, OPTS_W, now=t0) == []
    r1 = _working()
    assert guardrails.watchdog([r1], {}, OPTS_W, now=t0 + 31 * 60) == ["escalated stalled agent on ws"]
    assert len(attempts) == 1 and attempts[0][2]["never_auto"] and attempts[0][2]["verbatim"]
    assert not guardrails._load_watch()[r1["id"]].get("pinged")
    assert r1["next"]["owner"] == "me" and r1["_watchdog"]
    # While unresolved, the PR counts as waiting/human, not working.
    assert planner.wait_state(r1, {"do": "skip"}, publication_wait=None, agent_waits=False)[0] == "human"
    assert dashboard_rows.state_of(r1)[0] == "raised"
    card = ws_state.load("ws")
    ws_state.record_flow(card, {**r1, "_fs_generation": gen}, "human", int(t0 + 31 * 60))
    assert card["flow"]["state"] == "human"
    from dash_rpc import snapshot
    wait_card = {"full_send_wait": {"sha": "", "step": r1["next"]["step"], "why": "Decision required · agent stalled", "state": "human"}}
    assert snapshot._full_send_status(r1 | {"mr": {"sha": ""}}, wait_card, r1["agent"]) == "Decision required · agent stalled"
    # Next watchdog pass must ask again because no question is open, without reporting the same stall twice.
    r2 = _working()
    assert guardrails.watchdog([r2], {}, OPTS_W, now=t0 + 40 * 60) == [] and r2["_watchdog"]
    assert len(attempts) == 2
    # Once a question actually opens, further passes stay quiet.
    def open_ping(text, key=None, ws=(), kind=None, **kw):
        attempts.append((key, kind, kw))
        open_keys.add(key)
        return {"asked": "q1"}

    monkeypatch.setattr(greenlight, "ping", open_ping)
    r3 = _working()
    assert guardrails.watchdog([r3], {}, OPTS_W, now=t0 + 50 * 60) == []
    assert guardrails._load_watch()[r3["id"]].get("pinged") == "@watchdog:ws"
    r4 = _working()
    assert guardrails.watchdog([r4], {}, OPTS_W, now=t0 + 60 * 60) == []
    assert len(attempts) == 3


@pytest.mark.parametrize("how", ["resolved", "answered", "dismissed"])
def test_watchdog_asks_again_only_when_nobody_answered(gl_home, monkeypatch, how):
    """The real question, closed while the agent is still stalled."""
    import decisions

    pane, notes, t0 = Pane(), [], time.time()
    monkeypatch.setattr(greenlight, "orca", pane.orca)
    monkeypatch.setattr(greenlight, "note", lambda *a, **k: notes.append(a))
    monkeypatch.setattr(ade_common, "git", lambda path, *a: "a" * 40 if a[0] == "rev-parse" else "")
    key = "@watchdog:ws"

    killed = []
    monkeypatch.setattr(guardrails, "_kill", lambda term: killed.append(term) or True)

    def look(mins, opts=OPTS_W):
        r = _working()
        said = guardrails.watchdog([r], {}, opts, now=t0 + mins * 60)
        assert bool(guardrails.stalls()) == bool(r.get("_watchdog"))  # what every other view reads
        return said, bool(r.get("_watchdog")), sum(decisions.is_open(d) for d in decisions.load() if d.get("key") == key)

    assert look(0) == ([], False, 0)
    assert look(31) == (["escalated stalled agent on ws"], True, 1)
    if how == "resolved":
        greenlight.resolve(key, "head moved")
        assert look(32) == ([], True, 1) and len(notes) == 1  # asked again at once, reported once
        greenlight.resolve(key, "head moved")
        assert look(33, OPTS_W | {"watchdog_action": "kill"})[0] == ["killed stalled agent on ws"] and len(killed) == 1  # nobody answered it
        return
    question = decisions.load()[-1]["question"]
    if how == "answered":
        with decisions.book() as recs:
            decisions.settle(recs[-1], "leave it", "inbox", enqueue=False)
    else:
        decisions.dismiss(question, key)
    assert look(32) == look(60) == ([], False, 0)  # you saw it: quiet for another full stall
    rec = guardrails._load_watch()[_working()["id"]]
    assert not guardrails._restart(_working(), rec | {"job": {"root": 1, "waits": [], "cpu": {}}, "root": 1}, {}, {})
    said, stalled, n = look(63, OPTS_W | {"watchdog_action": "kill"})  # turned on since: you've seen this one, so it isn't ended
    assert not killed
    assert (said, stalled, n) == (["escalated stalled agent on ws"], True, how == "answered")
    assert look(64) == look(70) == ([], True, n) and len(notes) == 2  # a dismissed question stays muted, and unreported


def test_watchdog_asks_when_the_question_it_recorded_never_opened(gl_home, monkeypatch):
    """What an older greenlight left for an untracked Full send stall: `pinged`, and no question anywhere."""
    import decisions

    t0 = time.time()
    monkeypatch.setattr(greenlight, "orca", Pane().orca)
    monkeypatch.setattr(ade_common, "git", lambda path, *a: "a" * 40 if a[0] == "rev-parse" else "")
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0)
    state = guardrails._load_watch()
    state[_working()["id"]]["pinged"] = "@watchdog:ws"
    guardrails._save_watch(state)
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 31 * 60)
    assert [d["key"] for d in decisions.load() if decisions.is_open(d)] == ["@watchdog:ws"]


def test_an_unreadable_question_never_ends_the_session(gl_home, monkeypatch):
    """You answered, then one read of the decisions fails: the watchdog asks again, and must not take that for nobody answering."""
    import decisions

    t0, kill = time.time(), OPTS_W | {"watchdog_action": "kill"}
    monkeypatch.setattr(greenlight, "orca", Pane().orca)
    monkeypatch.setattr(ade_common, "git", lambda path, *a: "a" * 40 if a[0] == "rev-parse" else "")
    killed = []
    monkeypatch.setattr(guardrails, "_kill", lambda term: killed.append(term) or True)
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0)
    guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 31 * 60)
    with decisions.book() as recs:
        decisions.settle(recs[-1], "leave it", "inbox", enqueue=False)
    greenlight.release_closed_key("@watchdog:ws")  # as every way of answering does
    with monkeypatch.context() as m:
        m.setattr(decisions, "load", list)  # what it returns when the file can't be read
        guardrails.watchdog([_working()], {}, kill, now=t0 + 32 * 60)
    for mins in (33, 34):
        guardrails.watchdog([_working()], {}, kill, now=t0 + mins * 60)
    assert killed == []


def test_watchdog_reconciles_orphan_pinged_marker_without_killing_session(gl_home, monkeypatch):
    """Losing the decisions.jsonl record while pinged.json and watchdog.json keep the key must ask a replacement and never kill."""
    import decisions

    t0, key = time.time(), "@watchdog:ws"
    killed = []
    monkeypatch.setattr(greenlight, "orca", Pane().orca)
    monkeypatch.setattr(ade_common, "git", lambda path, *a: "a" * 40 if a[0] == "rev-parse" else "")
    monkeypatch.setattr(guardrails, "_kill", lambda term: killed.append(term) or True)
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=t0) == []
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 31 * 60) == ["escalated stalled agent on ws"]
    assert key in greenlight.pinged() and guardrails._load_watch()[_working()["id"]].get("pinged") == key
    assert [d["key"] for d in decisions.load() if decisions.is_open(d)] == [key]

    # Lose decisions.jsonl while keeping pinged.json and watchdog.json, then run close_stale and watchdog 3 times.
    (gl_home / "decisions.jsonl").unlink()
    assert decisions.load() == [] and key in greenlight.pinged()
    for step in range(1, 4):
        r = _working()
        greenlight.close_stale([r])
        guardrails.watchdog([r], {}, OPTS_W | {"watchdog_action": "kill"}, now=t0 + (31 + step) * 60)
        assert r["_watchdog"] and r["next"]["owner"] == "me"
    open_decs = [d for d in decisions.load() if decisions.is_open(d) and d.get("key") == key]
    assert len(open_decs) == 1 and key in greenlight.pinged()
    assert guardrails._load_watch()[_working()["id"]].get("pinged") == key
    assert killed == []

    # If the replacement ping fails to open a decision, the orphan marker is cleared from both pinged.json and watchdog.json.
    (gl_home / "decisions.jsonl").unlink()
    with monkeypatch.context() as m:
        m.setattr(greenlight, "ping", lambda *_a, **_kw: None)
        guardrails.watchdog([_working()], {}, OPTS_W, now=t0 + 35 * 60)
    assert key not in greenlight.pinged()
    assert not guardrails._load_watch()[_working()["id"]].get("pinged")

    # _hold_killed keeps a killed workspace held when decisions.jsonl loses its record, returns [], or raises OSError.
    greenlight.pinged({key: int(t0)})
    guardrails._save_watch({_working()["id"]: {"since": t0, "changed": t0, "killed": True, "pinged": key}})
    (gl_home / "decisions.jsonl").unlink(missing_ok=True)
    after = row("ws", owner="agent")
    guardrails.watchdog([after], {}, OPTS_W, now=t0 + 36 * 60)
    assert after["next"]["owner"] == "me" and after["_watchdog"]
    assert len([d for d in decisions.load() if decisions.is_open(d) and d.get("key") == key]) == 1
    assert guardrails._load_watch()[_working()["id"]].get("killed") is True

    # Transient load() returning [] or raising OSError keeps the hold and watch record intact.
    for fake_load in (list, mock.Mock(side_effect=OSError("io blip"))):
        after = row("ws", owner="agent")
        with monkeypatch.context() as m:
            m.setattr(decisions, "load", fake_load)
            guardrails.watchdog([after], {}, OPTS_W, now=t0 + 37 * 60)
        assert after["next"]["owner"] == "me" and after["_watchdog"]
        assert guardrails._load_watch()[_working()["id"]].get("killed") is True

    # Once the store is healthy and the question is answered, the hold releases cleanly (unless a concurrent question reopened).
    with decisions.book() as recs:
        for rec in recs:
            if rec.get("key") == key and decisions.is_open(rec):
                decisions.settle(rec, "looked", "inbox", enqueue=False)
    after = row("ws", owner="agent")
    with monkeypatch.context() as m:
        m.setattr(greenlight, "release_closed_key", lambda _k: False)
        guardrails.watchdog([after], {}, OPTS_W, now=t0 + 38 * 60)
    assert after["next"]["owner"] == "me" and after["_watchdog"]
    after = row("ws", owner="agent")
    guardrails.watchdog([after], {}, OPTS_W, now=t0 + 39 * 60)
    assert after["next"]["owner"] == "agent" and key not in greenlight.pinged() and guardrails._load_watch() == {}

    # If the initial kill succeeds but opening its question fails, _hold_killed still holds and retries asking.
    (gl_home / "decisions.jsonl").unlink(missing_ok=True)
    guardrails._save_watch({_working()["id"]: {"since": t0, "changed": t0, "killed": True}})
    after = row("ws", owner="agent") | {"card": "ws"}
    guardrails.watchdog([after], {}, OPTS_W, now=t0 + 40 * 60)
    assert after["next"]["owner"] == "me" and after["_watchdog"]
    assert guardrails._load_watch()[_working()["id"]].get("pinged") == key
    assert len([d for d in decisions.load() if decisions.is_open(d) and d.get("key") == key]) == 1


@pytest.mark.parametrize(("step", "cmd", "kind"), [("legal", ["greenlight.py", "signoff", "you/x", "7", "legal"], "signoff"), ("review", [], "review")])
def test_a_stall_offers_no_signoff_or_review_that_isnt_yours_yet(gl_home, monkeypatch, step, cmd, kind):
    import prompt_store

    doc = greenlight.lifecycle_doc("you/x") | {"stages": [{"key": "legal", "done": "signoff", "run": ""}]}
    monkeypatch.setattr(greenlight, "lifecycle_doc", lambda _repo: doc)
    r = _working() | {"project": "you/x", "mr": {"iid": 7, "sha": "a" * 40, "role": "author", "state": "opened"}}
    r["next"] = {"step": step, "owner": "me", "action": "your turn", "cmd": cmd}
    assert [m["kind"] for m in prompt_store.moves(r, {})] == [kind]
    r["next"]["owner"] = "working"  # the scan's own: an agent is still on it
    guardrails.mark_stalled(r, {r["id"]: {"pane": r["agent"]["pane_key"], "stalled": "agent stalled"}})
    assert r["next"]["owner"] == "me" and prompt_store.moves(r, {}) == []


@pytest.mark.parametrize(("state", "says"), [("working", "stop it or tell it"), ("none", "Greenlight ended the stalled agent")])
def test_a_stall_on_the_ready_step_offers_no_mark_ready(gl_home, state, says):
    import dashboard_rows
    import prompt_store

    r = _working() | {"project": "you/x", "mr": {"iid": 7, "sha": "a" * 40, "role": "author", "state": "opened"}}
    r["agent"] = r["agent"] | {"state": state}
    r["next"] = {"step": "ready", "owner": "me", "action": "mark it ready", "cmd": ["gh", "pr", "ready", "7"]}
    assert [m["kind"] for m in prompt_store.moves(r, {})] == ["ready"]
    r["next"]["owner"] = "working"  # the scan's own: an agent is still on it
    guardrails.mark_stalled(r, {r["id"]: {"pane": r["agent"].get("pane_key"), "stalled": "agent stalled", "killed": state == "none"}})
    assert r["next"]["owner"] == "me" and says in dashboard_rows.advice(r)
    assert prompt_store.moves(r, {}) == []


def test_a_stalled_agent_reads_the_same_in_every_view(gl_home, monkeypatch):
    import dashboard_rows
    import parking
    from dash_rpc import snapshot, trees

    pane = "basement:%7"
    saved = _working() | {"repo": "x", "branch": "ws", "goal": "g"}
    saved["next"] = {"step": "freeform", "owner": "agent", "action": "fix CI"}
    saved["life"] = {"at": "2.1", "pile": "agents", "by": "agent", "holder": "agent", "sub": "build", "why": "", "do": ""}
    (gl_home / "last.json").write_text(json.dumps({"ts": time.time(), "rows": [saved]}))
    guardrails._save_watch({saved["id"]: {"pane": pane, "since": 0, "changed": 0, "stalled": "agent stalled in %7"}})

    def views(state="working", at=pane):
        ag = {"state": state, "agentType": "claude", "paneKey": at}
        w = {"id": saved["id"], "displayName": "ws", "path": saved["path"], "repo": "x", "branch": "ws", "comment": "g", "agents": [ag]}
        live = {saved["id"]: (w, ag)}
        monkeypatch.setattr(snapshot, "live_agents", lambda *_a, **_k: live)
        rows = snapshot._read_board_rows()[0]
        board = snapshot.board_json()["rows"][0]
        puck = snapshot.snapshot(live=live)["pucks"][0]
        item = {"name": "ws", "agent": state, "path": saved["path"]}
        trees._apply_sidebar_scan(item, json.loads(json.dumps(saved)), w, ag, snapshot.DisplayFrame(), {})
        text = snapshot.board()
        assert ("stalled" in text) == (board["state"] == "raised"), text
        for life in (puck["life"], item["life"]):  # Chief's idle board and "what needs me" go by the pile
            assert (life["pile"], life["by"]) == ("yours", "you") if puck["state"] == "raised" else life["pile"] != "yours", life
        return rows[0], [(board["state"], board["owner"], board["detail"]), (puck["state"], puck["owner"], puck["why"]),
                         (item["state"], item["owner"], item["why"])]

    r, got = views()
    assert got == [("raised", owner, "agent stalled in %7") for owner in ("agent", "me", "me")]  # the board sends other hosts the scan's owner
    assert dashboard_rows.advice(r).startswith("Look at the agent")
    assert parking.needs(r, {}, {}, {}) == {}  # its question is the need: a stall doesn't bring back what you parked
    for other in (views(at="basement:%9"), views(state="done")):  # another agent took over, or it stopped by itself
        assert all(st != "raised" for st, *_ in other[1])
    guardrails._save_watch({saved["id"]: {"pane": pane, "stalled": "agent stalled in %7", "killed": True}})
    assert views(state="done")[1][1][0] == "raised"  # greenlight ended it: yours until you look


@pytest.mark.parametrize("reason", ["held", "peer", "question", "rebase", "attached", "generation", "head", "diff", "vanished",
                                    "unknown job", "wedged simulator", "split", "none"])
def test_recovery_requires_a_proven_stall(watch, monkeypatch, reason):
    import auto
    import fullsend
    pane, _, _, git = watch
    r = _working() | {"_base_next": {"owner": "agent"}}
    gen = fullsend.set_member(r["path"], "ws", "ws", True, wid=r["id"], branch="ws")[0]["generation"]
    term = pane.orca("terminal", "list")["terminals"][0] | {"worktreeId": r["id"]}
    dispatch = {"source": "orchestrate", "agent": "claude", "role": "build", "generation": gen, "step": "ci_green",
                "sig": "ci_green@", "session": term["session"], "handle": term["handle"], "sha": ""}
    card = ws_state.load("ws")
    dispatch["assignment"] = ws_state.situation_token(card)
    card["dispatches"] = [dispatch]
    ws_state.save(card)
    monkeypatch.setattr(ade_basement, "_session_launched", lambda *_: True)
    monkeypatch.setattr(ade_basement, "_runs_harness", lambda *_: True)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_k: "busy" if reason == "peer" else "")
    monkeypatch.setattr(greenlight, "asked", lambda: {r["id"]: {}} if reason != "question" else {r["id"]: {"q": "stop"}})
    monkeypatch.setattr(ade_basement, "tmux", lambda *_: "mc-0123abcd 0 1 1 1234")
    kill = mock.Mock()
    monkeypatch.setattr(auto, "kill_process_tree", kill)
    kids = {1234: [(12, "0:01.00", "claude")]}
    if reason == "unknown job":
        kids[12] = [(13, "0:00.01", "ssh build")]
    elif reason == "wedged simulator":
        kids[12] = [(13, "0:00.01", "xcodebuild test")]
        kids[13] = [(14, "0:00.01", "simctl list")]
    monkeypatch.setattr(guardrails, "_jobs", lambda: kids)
    job = guardrails._read_job(r, card, term, {})
    assert job and job["waits"] == ([13] if reason == "wedged simulator" else [])
    rec = {"fp": guardrails.fingerprint(r, term), "job": job, "root": job["root"]}
    if reason == "held":
        r.update(goal="Hold", comment="Hold")
    if reason == "rebase":
        r.update(rebase=True)
    if reason == "head":
        r["mr"] = {"sha": "new"}
    if reason == "generation":
        fullsend.set_member(r["path"], "ws", "ws", False)
    if reason == "diff":
        git["diff"] = "now editing"
    if reason in ("attached", "split", "vanished"):
        stamp = "1 1 1" if reason == "attached" else "0 1 2"
        monkeypatch.setattr(ade_basement, "tmux", mock.Mock(return_value=f"mc-0123abcd {stamp} 1234",
                                                         side_effect=RuntimeError if reason == "vanished" else None))
    if reason == "none":
        assert guardrails._restart(r, rec, term, card) and kill.called
        return
    assert not guardrails._restart(r, rec, term, card)
    assert not kill.called and not ws_state.load("ws").get("stall_retries")


def test_job_detection_tracks_only_outer_infrastructure_tools():
    kids = {1: [(2, "0:01", "git diff scripts/tryout.py"), (3, "0:20", "/Python.app/Contents/MacOS/Python -u -W ignore scripts/ios.py"),
                (4, "0:01", "xcrun simctl list"), (5, "1:00", "node mcp-server")],
            3: [(6, "0:05", "xcodebuild test")]}
    assert guardrails._job_progress(1, "claude", kids) == {"waits": [3, 4], "cpu": {"2": 1, "3": 20, "4": 1, "6": 5}}


def test_silent_simulator_gets_time_to_work_but_a_wedged_job_still_asks(watch, monkeypatch):
    job = {"generation": "test", "root": 1, "waits": [2], "cpu": {"2": 0}}
    monkeypatch.setattr(guardrails, "_read_job", lambda *_: job)
    assert not guardrails.watchdog([_working()], {}, OPTS_W, now=0)
    job["cpu"]["2"] = 300
    assert not guardrails.watchdog([_working()], {}, OPTS_W, now=3700)
    job["cpu"]["2"] += 1
    assert not guardrails.watchdog([_working()], {}, OPTS_W, now=5600)
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=7400) == ["escalated stalled agent on ws"]


def test_fast_samples_accumulate_cpu_without_counting_sleep(watch, monkeypatch):
    job = {"generation": "test", "root": 1, "waits": [2], "cpu": {"2": 0}}
    monkeypatch.setattr(guardrails, "_read_job", lambda *_: job)
    for t, cpu, slept in ((0, 0, 0), (1, 1, 0), (1002, 2, 1000)):
        monkeypatch.setattr(guardrails, "_asleep", lambda s=slept: s)
        job["cpu"]["2"] = cpu
        assert not guardrails.watchdog([_working()], {}, OPTS_W, now=t)
    assert guardrails._load_watch()["id-ws"]["changed"] == 1002


def test_job_progress_ignores_launch_shell_wrappers_only():
    # Single-child bare-shell wrapper between pane root and harness is ignored
    kids = {10: [(11, "0:00.05", "/bin/bash -lic cd -- /wt || exit 1; claude --go")],
            11: [(12, "0:02.00", "claude --go")]}
    assert guardrails._job_progress(10, "claude", kids) == {"cpu": {}, "waits": []}
    # A subshell spawned under the harness is still counted as a running job
    kids[12] = [(13, "0:00.10", "/bin/bash -c sleep 60")]
    assert guardrails._job_progress(10, "claude", kids) == {"cpu": {"13": 0.1}, "waits": []}
    # A wrapper shell with a sibling child alongside the harness fails closed (not ignored)
    sibling = {10: [(11, "0:00.05", "/bin/zsh -lic cd -- /wt; claude")],
               11: [(12, "0:02.00", "claude"), (13, "0:00.01", "sleep 60")]}
    assert "11" in guardrails._job_progress(10, "claude", sibling)["cpu"]
    # A wrapper shell that does not reach the expected harness is not ignored
    no_agent = {10: [(11, "0:00.05", "/bin/bash -lic sleep 60")], 11: [(12, "0:00.01", "sleep 60")]}
    assert guardrails._job_progress(10, "claude", no_agent) == {"cpu": {"11": 0.05, "12": 0.01}, "waits": []}


_WRAPPER_SHELLS = [
    *[c for c in (("/bin/bash", ".bashrc", ""), ("/bin/zsh", ".zshrc", "trap ':' EXIT\n")) if os.path.exists(c[0])],
    ("", ".profile", ""),  # empty SHELL exercises ade_basement._spawn's `/bin/sh -lc` runner
]


@pytest.mark.parametrize(("shell", "rc_name", "rc_body"), _WRAPPER_SHELLS)
def test_real_launch_stall_retries_with_wrapper_shell(gl_home, tmp_path, monkeypatch, shell, rc_name, rc_body):
    import secrets
    import shutil
    import fullsend
    import yolo

    sleep_bin = shutil.which("sleep")
    assert shutil.which("tmux") and sleep_bin, "requires tmux and sleep"
    sock = f"gl-test-wd-{os.getpid()}-{secrets.token_hex(3)}"
    home = tmp_path / "home"
    home.mkdir()
    (home / rc_name).write_text(rc_body)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_claude = bindir / "claude"
    if shell == "/bin/bash":
        # Exercise a real child process without running a daemon or touching the machine's power settings.
        import sys
        fake_claude.write_text(
            "import subprocess, time\n"
            "idle = subprocess.Popen(['caffeinate -i -t 300'], executable='/bin/cat', stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)\n"
            "from pathlib import Path\n"
            "ready = Path(__file__).with_name('test-helper-ready')\n"
            "pending = ready.with_suffix('.pending')\n"
            "pending.write_text(str(idle.pid))\n"
            "pending.replace(ready)\n"
            "time.sleep(300)\n"
        )
        launch = [sys.executable, str(fake_claude)]
    else:
        fake_claude.symlink_to(sleep_bin)
        launch = [str(fake_claude), "300"]
    wt = tmp_path / "wt"
    subprocess.run(["git", "init", "-q", "-b", "ws", str(wt)], check=True)
    (wt / "a").write_text("1\n")
    subprocess.run(["git", "-C", str(wt), "add", "."], check=True)
    subprocess.run(["git", "-C", str(wt), "-c", "user.name=t", "-c", "user.email=t", "commit", "-qm", "init"], check=True)
    (wt / "a").write_text("uncommitted\n")
    (wt / "new").write_text("untracked\n")
    for k, v in {"HOME": str(home), "ZDOTDIR": str(home), "SHELL": shell,
                 "PATH": f"{bindir}:{os.environ.get('PATH', '')}"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setattr(ade_basement, "outside", lambda _path: None)
    monkeypatch.setattr(ade_basement, "_wait_trust_prompt", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement.last_agent, "note", lambda *_a, **_kw: None)
    monkeypatch.setattr(ade_basement.harness, "interactive", lambda *_a, **_kw: launch)
    monkeypatch.setattr(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude"], "ade": "basement"})
    monkeypatch.setattr(yolo, "on", lambda *_: True)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_kw: "")
    try:
        term = ade_basement.launch(str(wt), "claude", "do it")["terminal"]
        wid = next(t["worktreeId"] for t in greenlight.orca("terminal", "list", "--limit", "100")["terminals"]
                   if t.get("handle") == term["handle"])
        r = row("ws", path=str(wt)) | {"id": wid, "card": "ws"}
        fullsend.set_member(str(wt), "ws", "ws", True, wid=wid, branch="ws")
        sig = orchestrate.sig(r)
        assignment = orchestrate.record_dispatch(r, sig)
        monkeypatch.setattr(orchestrate, "LAST_LAUNCH", dict(term))
        assert orchestrate.record_dispatch(r, sig, "claude", expected=assignment)
        w = {**r, "agent": {"state": "working", "type": "claude", "pane_key": term["handle"], "last": ""},
             "next": {**r["next"], "owner": "working"}, "_base_next": {"owner": "agent"}}
        deadline = time.monotonic() + 10
        card = ws_state.load("ws")
        job = None
        while time.monotonic() < deadline:
            if shell == "/bin/bash" and not (bindir / "test-helper-ready").exists():
                time.sleep(0.1)
                continue
            job = guardrails._read_job(w, card, term | {"worktreeId": wid}, {})
            if job and ade_basement._runs_harness(job["root"], "claude"):
                job = guardrails._read_job(w, card, term | {"worktreeId": wid}, {})
                break
            time.sleep(0.1)
        assert job and ade_basement._runs_harness(job["root"], "claude")
        if shell == "/bin/bash":
            assert (bindir / "test-helper-ready").exists()
            helper = int((bindir / "test-helper-ready").read_text())
            assert any(pid == helper and cmd == "caffeinate -i -t 300"
                       for children in guardrails._jobs().values() for pid, _, cmd in children)
        if rc_body:
            assert guardrails._launch_wrappers(job["root"], "claude", guardrails._jobs())
        assert job["cpu"] == {} and job["waits"] == [], job
        t0 = time.time()
        out = [guardrails.watchdog([dict(w)], {}, {"watchdog_minutes": 90}, now=t0 + dt) for dt in (0, 60, 5600, 5660)]
        assert out[2] == ["ended stalled agent on ws for one retry"], out
        assert len(ws_state.load("ws").get("stall_retries", [])) == 1
        assert not greenlight.pinged()
        assert (wt / "a").read_text() == "uncommitted\n" and (wt / "new").read_text() == "untracked\n"
    finally:
        subprocess.run([ade_basement.tmux_bin(), "-L", sock, "kill-server"], capture_output=True)


def _init_author_pr_repo(tmp_path):
    """Create a real bare remote and worktree with an initial commit pushed to origin/feat and origin/main."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "ws"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "init", "-b", "main", str(repo)], check=True, capture_output=True)
    for k, v in (("user.name", "Test"), ("user.email", "t@example.com")):
        subprocess.run(["git", "-C", str(repo), "config", k, v], check=True, capture_output=True)
    (repo / "app.py").write_text("x = 1\n")
    subprocess.run(["git", "-C", str(repo), "add", "app.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "checkout", "-b", "feat"], check=True, capture_output=True)
    (repo / "app.py").write_text("x = 2\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-am", "feat"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "feat"], check=True, capture_output=True)
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    return repo, sha


def test_dirty_worktree_stall_retries_and_preserves_instruction_across_quota_failover(cfg, tmp_path, monkeypatch):
    import ci_intel
    import fullsend

    repo, sha = _init_author_pr_repo(tmp_path)
    gen = fullsend.set_member(str(repo), "ws", "ws", True, wid=str(repo), branch="feat")[0]["generation"]
    mr = {"iid": 11, "role": "author", "sha": sha, "target_branch": "main", "state": "opened", "conflicts": False}
    idle = {
        "id": str(repo), "name": "ws", "path": str(repo), "branch": "feat", "card": "ws", "mr": mr,
        "agent": {"state": "done", "type": "claude", "last": ""},
        "next": {"owner": "agent", "step": "ci_green", "action": "Fix CI"},
    }
    sig = orchestrate.sig(idle)
    tok = orchestrate.record_dispatch(idle, sig)
    assert orchestrate.record_dispatch(idle, sig, "claude", expected=tok)
    card = ws_state.load("ws")
    card["dispatches"][0].update(stalled=True, judged=True)
    ws_state.save(card)
    (repo / "app.py").write_text("x = 99\n")
    (repo / "wip.txt").write_text("untracked\n")
    assert fullsend.relation(idle) == "dirty"
    act, consumed, _ = orchestrate._plan_agent(idle, card, idle["next"], 0, 2, "", False, [], gen)
    assert act == {"do": "dispatch", "sig": sig} and consumed is True
    monkeypatch.setattr(ci_intel, "gate", lambda *a, **k: {"do": "ci_retry", "sha": sha, "why": "flake", "jobs": []})
    ci_act, ci_consumed, _ = orchestrate._plan_agent(idle, card, idle["next"], 0, 2, "", False, [], gen)
    assert ci_act == {"do": "dispatch", "sig": sig} and ci_consumed is True
    monkeypatch.setattr(ci_intel, "gate", lambda *a, **k: None)
    non_stalled = {**card, "dispatches": [{**card["dispatches"][0], "stalled": False}]}
    hold_act, hold_consumed, _ = orchestrate._plan_agent(idle, non_stalled, idle["next"], 0, 2, "", False, [], gen)
    assert hold_act["do"] == "skip" and hold_act["hold"]["status"] == "dirty" and hold_consumed is False
    verify_idle = {**idle, "next": {"owner": "agent", "step": "verified", "action": "Verify end to end"}}
    verify_sig = orchestrate.sig(verify_idle)
    verify_card = {
        **card,
        "dispatches": [{**card["dispatches"][0], "step": "verified", "sig": verify_sig, "role": "verify"}],
    }
    verify_card["dispatches"][0]["assignment"] = ws_state.situation_token(verify_card)
    assert orchestrate.can_restart_stall(verify_idle, verify_card, gen) is False
    v_act, v_consumed, _ = orchestrate._plan_agent(verify_idle, verify_card, verify_idle["next"], 0, 2, "", False, [], gen)
    assert v_act["do"] == "skip" and v_act["hold"]["status"] == "dirty" and v_consumed is False
    greenlight.CONFIG["agents"] = ["claude", "codex"]
    greenlight.CONFIG["routing"] = {}
    launched = []

    def fake_launch(agent, wid, prompt, **kw):
        launched.append((agent, prompt))
        if agent == "claude":
            raise RuntimeError("orca agent launch: You have hit your usage limit")
        return {"terminal": {"handle": "%2", "session": "mc-deadbeef"}}

    monkeypatch.setattr(orchestrate, "launch", fake_launch)
    monkeypatch.setattr(orchestrate, "brief", lambda r, c, handoff="": handoff or "brief")
    monkeypatch.setattr(orchestrate, "live_worktree", lambda r, snapshot=None: {"comment": "", "agents": []})
    monkeypatch.setattr(orchestrate, "branch_changed", lambda r, live: False)
    monkeypatch.setattr(orchestrate, "link_changed", lambda r, live: False)
    monkeypatch.setattr(orchestrate, "active_agent_blocks", lambda live, r, rl=False: False)
    monkeypatch.setattr(orchestrate, "current_mr_state", orchestrate.scanned_mr_state)
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"worktrees": []})
    pending_tok = orchestrate.record_dispatch(idle, sig, expected=ws_state.situation_token(card))
    assert pending_tok
    assert ws_state.load("ws")["dispatches"][0]["pending"] is True
    agent, err = orchestrate.dispatch(idle, card, assignment=pending_tok)
    assert (agent, err) == ("codex", "")
    assert [a for a, _ in launched] == ["claude", "codex"]
    assert "Preserve uncommitted work, including untracked files" in launched[0][1]
    assert "Preserve uncommitted work, including untracked files" in launched[1][1]


def test_watchdog_attach_and_ps_hiccup_preserve_clock_ping_and_simulator_bound(watch, monkeypatch):
    import auto
    import fullsend

    pane, pings, resolved, _ = watch
    monkeypatch.setattr(guardrails, "_asleep", lambda: 0)
    job_val = {"generation": "g1", "root": 1234, "waits": [], "cpu": {}, "path": "/w/ws"}
    current_job = [job_val]
    monkeypatch.setattr(guardrails, "_read_job", lambda *_: current_job[0])
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=0) == []
    current_job[0] = None
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=1000) == []
    rec = guardrails._load_watch()["id-ws"]
    assert rec["changed"] == 0 and rec["sampled"] == 1000 and rec["root"] == 1234
    assert "root" not in rec["fp"] and "progress" not in rec["fp"]
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=1900) == ["escalated stalled agent on ws"]
    assert len(pings) == 1 and not resolved
    current_job[0] = job_val
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=2000) == []
    assert not resolved
    current_job[0] = None
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=2100) == []
    assert not resolved and guardrails._load_watch()["id-ws"]["changed"] == 0
    current_job[0] = {**job_val, "root": 5678}
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=2200) == []
    assert resolved == ["@watchdog:ws"] and guardrails._load_watch()["id-ws"]["changed"] == 2200
    guardrails._save_watch({})
    pings.clear()
    resolved.clear()
    r = _working() | {"_base_next": {"owner": "agent"}}
    gen = fullsend.set_member(r["path"], "ws", "ws", True, wid=r["id"], branch="ws")[0]["generation"]
    term = pane.orca("terminal", "list")["terminals"][0] | {"worktreeId": r["id"]}
    card = ws_state.load("ws")
    card["dispatches"] = [{
        "ts": 0, "source": "orchestrate", "agent": "claude", "role": "build", "generation": gen,
        "step": "ci_green", "sig": "ci_green@", "session": term["session"], "handle": term["handle"],
        "sha": "", "assignment": ws_state.situation_token(card),
    }]
    ws_state.save(card)
    kill = mock.Mock()
    monkeypatch.setattr(auto, "kill_process_tree", kill)
    monkeypatch.setattr(ade_basement, "_session_launched", lambda *_: True)
    monkeypatch.setattr(ade_basement, "_runs_harness", lambda *_: True)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_k: "")
    monkeypatch.setattr(greenlight, "asked", dict)
    current_job[0] = None
    assert guardrails.watchdog([r.copy()], {}, OPTS_W, now=0) == []
    current_job[0] = {"generation": gen, "root": 4321, "waits": [], "cpu": {}, "path": r["path"]}
    assert guardrails.watchdog([r.copy()], {}, OPTS_W, now=1900) == ["escalated stalled agent on ws"]
    assert not kill.called and guardrails._load_watch()["id-ws"]["root"] == 4321
    guardrails._save_watch({})
    pings.clear()
    resolved.clear()
    sim_job = {"generation": "g1", "root": 9000, "waits": [9001], "cpu": {"9001": 0}, "path": "/w/ws"}
    current_job[0] = sim_job
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=0) == []
    current_job[0] = None
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=1900) == []
    rec = guardrails._load_watch()["id-ws"]
    assert rec["changed"] == 0 and rec["sampled"] == 1900 and rec["job"] == sim_job and not pings
    assert guardrails.watchdog([_working()], {}, OPTS_W, now=3700) == ["escalated stalled agent on ws"]


@pytest.mark.parametrize(
    "gate",
    ["conflict_turn", "max_attempts", "cached_fork", "parked_rereview", "sig_mismatch",
     "steward_drift", "local_ahead", "local_diverged", "under_lock_race"],
)
def test_restart_respects_plan_agent_retry_gates(watch, tmp_path, monkeypatch, gate):
    import auto
    import fullsend

    pane = watch[0]
    step = "no_conflicts" if gate == "conflict_turn" else "ci_green"
    path, sha = "/w/ws", "abc123"
    if gate in ("local_ahead", "local_diverged"):
        repo, sha = _init_author_pr_repo(tmp_path)
        path = str(repo)
        if gate == "local_ahead":
            (repo / "app.py").write_text("x = 3\n")
            subprocess.run(["git", "-C", path, "commit", "-am", "local ahead"], check=True, capture_output=True)
        else:
            subprocess.run(["git", "-C", path, "commit", "--amend", "-m", "rewritten"], check=True, capture_output=True)
    mr = {"iid": 9, "role": "author", "sha": sha, "target_branch": "main", "state": "opened",
          "conflicts": gate == "conflict_turn"}
    r = _working() | {
        "path": path, "mr": mr,
        "next": {"owner": "working", "step": step, "action": "Working"},
        "_base_next": {"owner": "agent", "step": step, "action": "Fix"},
    }
    idle = {**r, "agent": {"state": "done", "type": "claude", "last": ""}, "next": r["_base_next"]}
    gen = fullsend.set_member(r["path"], "ws", "ws", True, wid=r["id"], branch="ws")[0]["generation"]
    term = pane.orca("terminal", "list")["terminals"][0] | {"worktreeId": r["id"]}
    sig = f"{step}@{sha}"
    card = ws_state.load("ws")
    dispatch_sig = "verified-fix@" + sha if gate == "sig_mismatch" else sig
    card["dispatches"] = [{
        "ts": int(time.time()) - 7200, "source": "orchestrate", "agent": "claude", "role": "build",
        "generation": gen, "step": step, "sig": dispatch_sig,
        "session": term["session"], "handle": term["handle"], "sha": sha, "mr_iid": 9,
        "assignment": ws_state.situation_token(card),
    }]
    if gate == "max_attempts":
        key = orchestrate._attempt_key(idle, sig, card["dispatches"][0]["assignment"], gen)
        card["fs_recovery"] = {"key": key, "step": step, "attempts": orchestrate.MAX_AUTO_ATTEMPTS}
    elif gate == "cached_fork":
        card["forks"][sig] = {"choice": orchestrate.FORK[-1], "provider": "rule", "done": True, "ts": int(time.time())}
    elif gate == "parked_rereview":
        card["rereview_hold"] = {"sha": sha, "target": "main", "why": "held"}
        monkeypatch.setattr(orchestrate, "_review_plan", lambda *a, **k: {"do": "skip", "why": "held"})
    elif gate == "steward_drift":
        card["steward_drift"] = {"kind": "target_changed", "old_value": "main", "new_value": "release", "sha": sha, "target": "main"}
    ws_state.save(card)
    monkeypatch.setattr(ade_basement, "_session_launched", lambda *_: True)
    monkeypatch.setattr(ade_basement, "_runs_harness", lambda *_: True)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_k: "")
    monkeypatch.setattr(greenlight, "asked", dict)
    monkeypatch.setattr(ade_basement, "tmux", lambda *_: "mc-0123abcd 0 1 1 1234")
    monkeypatch.setattr(guardrails, "_jobs", lambda: {1234: [(12, "0:01.00", "claude")]})
    kill = mock.Mock()
    monkeypatch.setattr(auto, "kill_process_tree", kill)
    job = guardrails._read_job(r, card, term, {})
    assert job
    if gate == "under_lock_race":
        orig_read = guardrails._read_job

        def mutate_before_lock(*a, **k):
            fresh = ws_state.load("ws")
            fresh["forks"][sig] = {"choice": orchestrate.FORK[-1], "provider": "rule", "done": True, "ts": int(time.time())}
            ws_state.save(fresh)
            return orig_read(*a, **k)

        monkeypatch.setattr(guardrails, "_read_job", mutate_before_lock)
    rec = {"fp": guardrails.fingerprint(r, term), "job": job, "root": job["root"], "sampled": time.time()}
    assert guardrails._restart(r, rec, term, card) is False
    assert not kill.called and not ws_state.load("ws").get("stall_retries")
    if gate not in ("sig_mismatch", "under_lock_race", "steward_drift", "local_ahead"):
        stalled_card = {**card, "dispatches": [{**card["dispatches"][0], "stalled": True, "judged": True}]}
        act, _, _ = orchestrate._plan_agent(idle, stalled_card, idle["next"], 0, 2, "", False, [], gen)
        assert act["do"] != "dispatch"


def test_claude_helpers_do_not_hide_tools():
    git = "/usr/bin/git -c core.fsmonitor= fsmonitor--daemon run"
    shell = ('/bin/sh -c exec 3<&0; "$@" & watcher=$!; (read -r _ <&3; kill 0) & '
             'stopper=$!; wait $watcher; kill $stopper sh ' + git)
    children = [(3, "0:00", shell), (4, "0:00", "caffeinate -i -t 300")]
    jobs = {1: [(2, "0:00", "claude")], 2: children, 3: [(5, "0:00", git), (6, "0:00", shell)]}
    assert guardrails._job_progress(1, "claude", jobs) == {"cpu": {}, "waits": []}
    children[1] = (4, "0:00", "/usr/bin/caffeinate -i -t 300")
    wrapped = {**jobs, 13: [(1, "0:00", "/bin/bash -lic claude")]}
    assert guardrails._job_progress(13, "claude", wrapped) == {"cpu": {}, "waits": []}
    wrapped[6] = [(16, "0:00", "build")]
    assert guardrails._job_progress(13, "claude", wrapped)["cpu"] == {"16": 0}
    jobs[3][0] = (5, "0:00", "/Library/Developer/CommandLineTools" + git)
    assert guardrails._job_progress(1, "claude", jobs)["cpu"] == {}
    children.extend([(7, "0:00", git), (8, "0:00", "caffeinate -i -t 600")])
    jobs[5] = [(9, "0:00", "build")]
    jobs[3].append((14, "0:00", "build"))
    jobs[4] = [(15, "0:00", "build")]
    assert set(guardrails._job_progress(1, "claude", jobs)["cpu"]) == {"7", "8", "9", "14", "15"}
    children.extend([(10, "0:00", shell.replace("/usr/bin/git", "/usr/bin/job")), (11, "0:00", "claude")])
    jobs[11] = [(12, "0:00", "caffeinate -i -t 300")]
    assert {"10", "12"} <= guardrails._job_progress(1, "claude", jobs)["cpu"].keys()
    jobs[1] = [(2, "0:00", "codex")]
    assert "3" in guardrails._job_progress(1, "codex", jobs)["cpu"]


def test_restart_allows_idle_leftover_children_with_zero_cpu_growth(watch, tmp_path, monkeypatch):
    import auto
    import fullsend

    pane = watch[0]
    repo, sha = _init_author_pr_repo(tmp_path)
    r = _working() | {
        "path": str(repo),
        "mr": {"iid": 9, "role": "author", "sha": sha, "target_branch": "main", "state": "opened"},
        "next": {"owner": "working", "step": "ci_green", "action": "Working"},
        "_base_next": {"owner": "agent", "step": "ci_green", "action": "Fix"},
    }
    gen = fullsend.set_member(r["path"], "ws", "ws", True, wid=r["id"], branch="ws")[0]["generation"]
    term = pane.orca("terminal", "list")["terminals"][0] | {"worktreeId": r["id"]}
    card = ws_state.observe(r)[0]
    card["dispatches"] = [{
        "ts": 100, "agent": "codex", "step": "ci_green", "sig": f"ci_green@{sha}", "source": "orchestrate",
        "sha": sha, "mr_iid": 9, "assignment": ws_state.situation_token(card), "pending": False, "role": "build",
        "generation": gen, "session": term["session"], "handle": term["handle"],
    }]
    ws_state.save(card)
    r["agent"] = {**r["agent"], "type": "codex"}
    monkeypatch.setattr(ade_basement, "_session_launched", lambda *_: True)
    monkeypatch.setattr(ade_basement, "_runs_harness", lambda *_: True)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_k: "")
    monkeypatch.setattr(greenlight, "asked", dict)
    monkeypatch.setattr(ade_basement, "tmux", lambda *_: "mc-0123abcd 0 1 1 1234")
    kill = mock.Mock()
    monkeypatch.setattr(auto, "kill_process_tree", kill)

    # A leftover child process whose CPU grew between readings still blocks restart
    kids = {1234: [(12, "0:01.00", "codex")], 12: [(55, "0:05.00", "node worker.js")]}
    monkeypatch.setattr(guardrails, "_jobs", lambda: kids)
    job = guardrails._read_job(r, card, term, {})
    assert job and job["cpu"] == {"55": 5}
    fp = guardrails.fingerprint(r, term)
    assert guardrails._restart(
        r, {"fp": fp, "job": job, "root": job["root"], "sampled": 100, "cpu_sample": {"ts": 50, "cpu": {"55": 4}}}, term, card,
    ) is False
    assert not kill.called
    # Missing cpu_sample or too-recent sample fails closed
    assert guardrails._restart(r, {"fp": fp, "job": job, "root": job["root"], "sampled": 100, "cpu_base": {"55": 5}}, term, card) is False
    assert guardrails._restart(
        r, {"fp": fp, "job": job, "root": job["root"], "sampled": 70, "cpu_sample": {"ts": 50, "cpu": {"55": 5}}}, term, card,
    ) is False

    # Zero CPU growth between readings lets _restart proceed (once per situation) and keeps commits intact
    head_before = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    rec = {"fp": fp, "job": job, "root": job["root"], "sampled": 100, "cpu_sample": {"ts": 50, "cpu": {"55": 5}}}
    assert guardrails._restart(r, rec, term, card) is True
    assert kill.called
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip() == head_before
    # One restart per situation still holds
    assert guardrails._restart(r, rec, term, ws_state.load("ws")) is False

    # Unpushed commits in the worktree are never discarded (restart is refused while ahead)
    (repo / "app.py").write_text("x = 99\n")
    subprocess.run(["git", "-C", str(repo), "commit", "-am", "unpushed work"], check=True, capture_output=True)
    unpushed_head = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip()
    card2 = ws_state.load("ws")
    card2["stall_retries"] = []
    card2["dispatches"][0].pop("stalled", None)
    ws_state.save(card2)
    kill.reset_mock()
    rec2 = {"fp": guardrails.fingerprint(r, term), "job": job, "root": job["root"], "sampled": 100, "cpu_sample": {"ts": 50, "cpu": {"55": 5}}}
    assert guardrails._restart(r, rec2, term, card2) is False
    assert not kill.called
    assert subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"], check=True, capture_output=True, text=True).stdout.strip() == unpushed_head


def test_watchdog_multi_tick_restarts_idle_leftover_child_and_respects_fractional_cpu_and_span(watch, tmp_path, monkeypatch):
    import auto
    import fullsend

    pane = watch[0]
    repo, sha = _init_author_pr_repo(tmp_path)
    r = _working() | {
        "path": str(repo),
        "mr": {"iid": 9, "role": "author", "sha": sha, "target_branch": "main", "state": "opened"},
        "next": {"owner": "working", "step": "ci_green", "action": "Working"},
        "_base_next": {"owner": "agent", "step": "ci_green", "action": "Fix"},
    }
    gen = fullsend.set_member(r["path"], "ws", "ws", True, wid=r["id"], branch="ws")[0]["generation"]
    term = pane.orca("terminal", "list")["terminals"][0] | {"worktreeId": r["id"]}
    card = ws_state.observe(r)[0]
    card["dispatches"] = [{
        "ts": 100, "agent": "codex", "step": "ci_green", "sig": f"ci_green@{sha}", "source": "orchestrate",
        "sha": sha, "mr_iid": 9, "assignment": ws_state.situation_token(card), "pending": False, "role": "build",
        "generation": gen, "session": term["session"], "handle": term["handle"],
    }]
    ws_state.save(card)
    r["agent"] = {**r["agent"], "type": "codex"}
    orig_orca = greenlight.orca
    monkeypatch.setattr(
        greenlight, "orca",
        lambda *a, **k: {"terminals": [term]} if a[:2] == ("terminal", "list") else orig_orca(*a, **k),
    )
    monkeypatch.setattr(guardrails, "_asleep", lambda: 0)
    monkeypatch.setattr(ade_basement, "_session_launched", lambda *_: True)
    monkeypatch.setattr(ade_basement, "_runs_harness", lambda *_: True)
    monkeypatch.setattr(os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_k: "")
    monkeypatch.setattr(greenlight, "asked", dict)
    monkeypatch.setattr(ade_basement, "tmux", lambda *_: "mc-0123abcd 0 1 1 1234")
    kill = mock.Mock()
    monkeypatch.setattr(auto, "kill_process_tree", kill)

    cpu_str = ["0:05.10"]
    monkeypatch.setattr(guardrails, "_jobs", lambda: {1234: [(12, "0:01.00", "codex")], 12: [(55, cpu_str[0], "node worker.js")]})

    # Tick 0: initial observation (records cpu_sample at t=0)
    assert guardrails.watchdog([r.copy()], {}, OPTS_W, now=0) == []
    assert not kill.called

    # Tick 1 (t=1800, first stalled tick): child grew sub-second from 0:05.10 -> 0:05.90,
    # defers without pinging and resets cpu_sample.ts to 1800
    cpu_str[0] = "0:05.90"
    assert guardrails.watchdog([r.copy()], {}, OPTS_W, now=1800) == []
    assert not kill.called and not guardrails._load_watch()[r["id"]].get("pinged")

    # Tick 2 (t=1815, only 15s since cpu_sample changed at 1800 < MIN_CHILD_CPU_SPAN): still defers without pinging or killing
    assert guardrails.watchdog([r.copy()], {}, OPTS_W, now=1815) == []
    assert not kill.called and not guardrails._load_watch()[r["id"]].get("pinged")

    # Tick 3 (t=1840, 40s >= MIN_CHILD_CPU_SPAN with zero CPU growth): restarts once automatically (no manual state edits)
    out = guardrails.watchdog([r.copy()], {}, OPTS_W, now=1840)
    assert out == ["ended stalled agent on ws for one retry"] and kill.call_count == 1
