"""Unit tests for stdlib-only `scripts/orch/*` modules and `scripts/decisions.py` Tier-1 invariants."""
from __future__ import annotations

import ast
import json
import re
import stat
from pathlib import Path

import harness
from orch import briefs, context, executor, guards, phases, planner
from orch.context import TickContext


# ---- Layering invariants ----


def test_orch_modules_are_stdlib_only_and_never_mutate_sys_path():
    orch_dir = Path(__file__).resolve().parent.parent / "scripts" / "orch"
    forbidden = {"greenlight", "orchestrate", "asks", "autonomy", "fullsend", "ws_state", "decisions", "dash", "chat"}
    for path in sorted(orch_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "path" and isinstance(node.value, ast.Name) and node.value.id == "sys":
                raise AssertionError(f"{path.name} must not access sys.path")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, f"{path.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                assert node.module.split(".")[0] not in forbidden, f"{path.name} imports from {node.module}"


def test_decisions_has_no_static_cycle_imports():
    dec_path = Path(__file__).resolve().parent.parent / "scripts" / "decisions.py"
    tree = ast.parse(dec_path.read_text(encoding="utf-8"))
    cycle_mods = {"asks", "autonomy", "fullsend", "orchestrate"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name not in cycle_mods, f"decisions.py statically imports {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in cycle_mods


def test_decisions_register_hooks_wiring_override_and_fallback(monkeypatch):
    import asks
    import autonomy
    import decisions
    import fullsend

    # Tier-2 modules register their callbacks on import and share single-source constants/helpers.
    assert asks.LATE_SECS == decisions.LATE_SECS
    assert asks.TICK_KINDS == decisions.TICK_KINDS
    assert asks.OWN == decisions.TICK_OWN
    assert asks.chosen is decisions.chosen and asks.by_tick is decisions.by_tick
    for hook_name in (
        "still_current",
        "fullsend_generation",
        "promotion_said",
        "promotion_never_kind",
        "apply_promotion_choice",
        "close_open_promotions",
        "record_autonomy_outcomes",
    ):
        assert hook_name in decisions._HOOKS

    # Registered wrappers still honor monkeypatching on the owning modules.
    seen: list[str] = []
    monkeypatch.setattr(autonomy, "close_open_promotions", lambda kind, exclude_id=None: seen.append(f"{kind}:{exclude_id}"))
    decisions._hook("close_open_promotions", "autonomy", "close_open_promotions")("ci", exclude_id="d1")
    monkeypatch.setattr(fullsend, "generation", lambda row: f"gen:{row['id']}")
    assert decisions._hook("fullsend_generation", "fullsend", "generation")({"id": "w9"}) == "gen:w9"
    assert seen == ["ci:d1"]

    # Explicit override via register_hooks wins, returns previous callback, and None restores lazy lookup.
    calls: list[str] = []
    prev = decisions.register_hooks(still_current=lambda row: calls.append(row["id"]))
    try:
        assert prev["still_current"] is not None
        decisions._hook("still_current", "asks", "_still_current")({"id": "w1"})
        assert calls == ["w1"]
        decisions.register_hooks(still_current=None)
        assert "still_current" not in decisions._HOOKS
        assert decisions._hook("still_current", "asks", "_still_current") is asks._still_current
    finally:
        decisions.register_hooks(**prev)


# ---- orch.context ----


def test_tick_context_lifecycle(tmp_path):
    ctx = TickContext.from_opts({"max_dispatch": 3}, log_path=tmp_path / "log.jsonl")
    assert ctx.opts["max_dispatch"] == 3
    assert ctx.opts["watchdog_minutes"] == 90
    d1 = ctx.ensure_gate_deadline(now=100.0)
    assert d1 == 100.0 + context.TICK_GATE_BUDGET
    assert ctx.ensure_gate_deadline(now=200.0) == d1
    ctx.tick_records.append({"id": "r1"})
    ctx.replan_cap.append((1, "cap"))
    ctx.reset_tick()
    assert ctx.gate_deadline is None and ctx.tick_records == [] and ctx.replan_cap == []


def test_context_helpers(tmp_path):
    assert context.merge_ref_from_cmd("#9", []) == "#9"
    assert context.merge_ref_from_cmd("", ["py", "audit.py", "checked-merge", "github", "o/r", "#42"]) == "#42"
    assert context.merge_ref_from_cmd("", ["py", "audit.py", "checked-merge", "gitlab", "o/r", "!7"]) == "!7"
    assert context.merge_ref_from_cmd("", ["gh", "pr", "merge", "-R", "o/r", "--squash", "55"]) == "#55"
    assert context.merge_ref_from_cmd("", ["glab", "mr", "merge", "--sha", "abc", "12"]) == "!12"
    assert context.merge_ref_from_cmd("", ["gh", "pr", "merge", "notanumber"]) == ""
    assert context.merge_ref_from_cmd("", ["echo", "hi"]) == ""

    real = tmp_path / "ws"
    real.mkdir()
    link = tmp_path / "ws-link"
    link.symlink_to(real)
    assert context.same_path(real, link)
    assert not context.same_path("", real)

    assert context.scan_args("/tmp/a", scan_workspace_supported=True) == ("report", "--workspace", "/tmp/a")
    assert context.scan_args("/tmp/a", scan_workspace_supported=False) == ("report",)
    rows = [{"path": str(real)}, {"path": str(tmp_path / "other")}]
    assert len(context.target_rows(rows, str(link))) == 1
    assert len(context.target_rows(rows, None)) == 2

    assert context.flag_value(["tick", "--workspace", "/a"], "--workspace") == "/a"
    assert context.flag_value(["tick", "--workspace=/b"], "--workspace") == "/b"
    assert context.flag_value(["tick", "--workspace", "--json"], "--workspace") == ""
    assert context.flag_value(["tick"], "--workspace") is None

    log_f = tmp_path / "sub" / "log.jsonl"
    context.append_log_jsonl(log_f, {"did": "ok"}, now=1234)
    assert stat.S_IMODE(log_f.stat().st_mode) == 0o600
    assert json.loads(log_f.read_text(encoding="utf-8")) == {"ts": 1234, "did": "ok"}


# ---- orch.briefs ----


def test_briefs_rules_refs_and_prompts(tmp_path):
    doc = {
        "file": "LIFE.md",
        "follows_base": ["stages", "local_checks"],
        "base": {"file": "BASE.md"},
        "stages": [
            {"key": "threads"},
            {"key": "ci_green"},
            {"key": "ready"},
            {"key": "custom_qa", "owner": "agent"},
        ],
    }
    rules = briefs.brief_rules(doc, full_send=True)
    assert "Full send is on" in rules and "keep drafts as drafts" in rules
    assert "steps and local checks from BASE.md" in briefs.lifecycle_ref(doc)
    assert briefs.lifecycle_ref({"file": "A.md", "follows_base": ["stages"], "base": {"file": "B.md"}}).endswith(
        "steps from B.md instead: my copy follows that base there)"
    )
    assert briefs.custom_hint(doc, builtin_steps={"threads", "ci_green", "ready"}) == ", including `custom_qa`"
    assert briefs.custom_hint({"stages": []}, builtin_steps=set()) == ""

    assert "--full-send-generation g1" in briefs.pin_push("audit.py gate push --execute", "g1")
    assert briefs.pin_push("audit.py gate push --execute", "") == "audit.py gate push --execute"

    rc = briefs.conflict_prompt(
        (Path(__file__).resolve().parent.parent / "prompts" / "conflicts.md").read_text().replace("{target}", "main") + " OK to git push --force-with-lease",
        generation="g1",
        target="main",
        sha="abc123",
        fullsend_script=tmp_path / "fullsend.py",
    )
    assert "2. Run `python3 " in rc and "fullsend.py integrate --full-send-generation g1 --head abc123`" in rc
    assert "For the integration step use only" in rc and "greenlight.py scan --workspace ." in rc
    assert "Merge origin/main" not in rc and "OK to git push --force-with-lease" not in rc

    assert briefs.tryout_prebake_context({}) == ""
    pre = briefs.tryout_prebake_context({
        "mr": {"sha": "1234567890abcdef"},
        "_tryout_prebake": {
            "bundle_path": "/tmp/b.json",
            "tier": "fast",
            "runner": "mini",
            "gates": [
                {"name": "lint", "ok": True, "reused_ci": True},
                {"name": "unit", "ok": False, "cached": False, "secs": 4},
            ],
            "screenshots": ["a.png"],
            "unproven": ["dark mode"],
        },
    })
    assert "Bundle: /tmp/b.json" in pre and "lint (pass, reused CI)" in pre and "Screenshots: a.png" in pre and "dark mode" in pre

    assert briefs.verify_fix_extra({"phase": "verify"}) == ""
    vf_push = briefs.verify_fix_extra(
        {
            "phase": "fix",
            "grade": {"average": 3.2, "failed_gates": ["lint"], "below_floor": [{"dim": "tests", "score": 2}]},
            "scores": {"tests": {"note": "missing edge"}},
            "defects": ["bug 1"],
            "unproven": ["gap 1"],
            "evidence": "ev.md",
            "push": 2,
        },
        push_rule=" PUSH",
    )
    assert "3.20/5" in vf_push and "missing edge" in vf_push and "Push those commits" in vf_push
    vf_fix = briefs.verify_fix_extra({"phase": "fix", "defects": ["d1"]})
    assert "Push a fix as a new commit" in vf_fix

    pb = briefs.publish_brief(
        {"mr": {"sha": "deadbeef"}, "_publish_rebase": "cafebabe"},
        head_sha="cafebabe",
        generation="gen1",
        audit_script=tmp_path / "audit.py",
        lost_question="\nQ",
    )
    assert "--force-with-lease --recorded-rebase" in pb and "cafebabe" in pb
    # an approval may cover only that commit: it goes out before any fix, and the fixes need no force
    assert pb.index("push cafebabe in this same turn, before you add any commit") < pb.index("Once it's out, fix confirmed")
    assert "push those with only `python3 " in pb and pb.count("--force-with-lease") == 1
    fs_note = briefs.apply_fullsend_push_note(
        "audit.py gate push --execute --force-with-lease",
        fullsend_script=tmp_path / "fullsend.py",
    )
    assert "--force-with-lease --recorded-rebase" in fs_note

    out_text = briefs.format_show(
        {
            "owners": {"agent": 2, "me": 1},
            "error": "boom",
            "skipped": "locked",
            "phases": {
                "adopt": {"ok": False, "out": "- ✓ ws1\nfail"},
                "intake": {"ok": True, "out": "- ✓ t1"},
                "cleanup": {"ok": True, "out": "- ✓ old"},
                "cards": {"ok": True, "moved": ["ws1: (new) → ci", "ws2: a → b"]},
            },
        },
        state_dir=tmp_path,
        owners=["me", "agent"],
    )
    assert "ERROR: boom" in out_text and "adopted ws1" in out_text and "1 new state card(s)" in out_text


# ---- orch.guards ----


def test_guards_active_and_merge_blocks():
    live = {"agents": [{"state": "working", "paneKey": "p1", "agentType": "codex", "createdAt": 10}]}
    r = {"id": "w1", "agent": {"state": "done", "pane_key": "p1", "created": 10, "said": "push?"}}
    assert guards.active_agent_blocks(
        live, {"id": "w1", "agent": {"state": "working"}},
        terminals_fn=lambda _: [], screen_fn=lambda *_: {}, sure_threshold=0.8,
    )
    assert not guards.active_agent_blocks(
        live, r,
        terminals_fn=lambda _: [],
        screen_fn=lambda *_: {"prob": 0.9, "state": "finished", "idle_prompt": True},
        sure_threshold=0.8,
    )
    waiting_live = {"agents": [{"state": "waiting", "paneKey": "p1", "agentType": "codex", "createdAt": 10}]}
    assert not guards.active_agent_blocks(
        waiting_live, r | {"_publish_reply": True},
        terminals_fn=lambda _: [],
        screen_fn=lambda *_: {"prob": 0.9, "state": "waiting_for_user", "idle_prompt": True, "reply": "push?"},
        sure_threshold=0.8,
    )
    assert guards.active_agent_blocks(
        live, r | {"_publish_reply": True},
        terminals_fn=lambda _: (_ for _ in ()).throw(OSError("boom")),
        screen_fn=lambda *_: {},
        sure_threshold=0.8,
    )
    assert not guards.merge_agent_blocks(
        {"agents": []}, r,
        terminals_fn=lambda _: [], screen_fn=lambda *_: {}, pass_verdict_fn=lambda _: False, sure_threshold=0.8,
    )
    assert guards.merge_agent_blocks(
        {"agents": [{"state": "waiting", "paneKey": "p1"}]}, r,
        terminals_fn=lambda _: [], screen_fn=lambda *_: {}, pass_verdict_fn=lambda _: False, sure_threshold=0.8,
    )
    assert not guards.merge_agent_blocks(
        live, r, allow_verified_ready=True,
        terminals_fn=lambda _: [],
        screen_fn=lambda *_: {"prob": 0.9, "state": "finished", "idle_prompt": True},
        pass_verdict_fn=lambda _: True,
        sure_threshold=0.8,
    )


def test_guards_drift_rereview_peers_and_quota():
    r = {"id": "w1", "branch": "feat", "forge": "github", "linked_mr": 7, "comment": "goal"}
    assert not guards.workspace_changed(r, {"branch": "refs/heads/feat", "linkedPR": 7, "comment": "goal"}, linked_number_fn=lambda x: x)
    assert guards.workspace_changed(r, {"branch": "other", "linkedPR": 7, "comment": "goal"}, linked_number_fn=lambda x: x)

    assert guards.drift_confirmed_in_inbox({"ping_key": "k1", "ts": 10}, [{"key": "k1", "answered": 20, "choice": 0}])
    assert not guards.drift_confirmed_in_inbox(None, [])

    assert guards.steward_drift_action({}, "a", "main", None, is_stale_confirmed=True)["do"] == "skip"
    assert guards.steward_drift_action({"steward": True, "steward_target": "main"}, "a", "dev", None)["kind"] == "target_changed"
    assert guards.steward_drift_action(
        {"steward": True, "steward_target": "main"}, "a", "dev", {"kind": "target_changed", "target": "dev"}
    )["do"] == "skip"
    assert guards.steward_drift_action({"steward": True, "steward_head": "a"}, "b", "main", None)["kind"] == "head_changed"
    assert guards.steward_drift_action(
        {"steward": True, "steward_head": "a"}, "b", "main", {"kind": "head_changed", "sha": "b"}
    )["do"] == "skip"
    assert guards.steward_drift_action({}, "a", "main", {"kind": "other"})["do"] == "skip"

    assert guards.review_paused({"next": {"owner": "parked"}})
    assert not guards.review_paused({"next": {"owner": "agent", "step": "ci_green"}})

    card = {
        "dispatches": [{"sig": "rereview@abc", "agent": "launch interrupted"}],
        "forks": {"s1": {"done": True, "choice": context.FORK[-1]}},
    }
    assert guards.interrupted_rereview_guard(r, card, "abc", "main", [], sig_val="s1", fork_answer_fn=lambda *_: None)["do"] == "skip"
    assert guards.interrupted_rereview_guard(r, card, "abc", "main", [], sig_val="s1", fork_answer_fn=lambda *_: {"choice": 1})["do"] == "skip"
    assert guards.interrupted_rereview_guard(r, card, "abc", "main", [], sig_val="s1", fork_answer_fn=lambda *_: {"choice": 0})["do"] == "rereview"

    assert guards.is_merge_command(["py", "/a/audit.py", "checked-merge"], audit_script="/a/audit.py") == (True, True, False)
    assert guards.is_merge_command(["gh", "pr", "ready", "1"], audit_script="/a/audit.py") == (False, False, True)

    err = guards.check_matching_peers(
        [{"id": "p1"}], {"p1": {"comment": "hold"}},
        merging=True, readying=False, goal_msg="changed", check_holds=True,
        workspace_changed_fn=lambda *_: False, merge_agent_blocks_fn=lambda *_, **__: False,
        held_fn=lambda *_: True, stay_draft_fn=lambda *_: False,
    )
    assert err == "a linked workspace says hold now"

    woken = []
    qh = guards.quota_hold(
        {"next": {"step": "ci_green"}}, [("claude", None)],
        split_capped_fn=lambda o: ([], [("claude", None, 200)]),
        emit_quota_fn=lambda *_, **__: None,
        wake_fn=lambda row, at: woken.append(at),
        label_fn=lambda p: p[0],
        until_text_fn=lambda u: f"until {u}",
        now=100,
    )
    assert qh and "out of quota" in qh and woken == [201]
    th = guards.throttle_hold(
        {"next": {"step": "ci_green"}}, [("claude", None)],
        quota_throttle_pct=80,
        split_throttled_fn=lambda *_, **__: ([], [("claude", None, "5h")]),
        emit_quota_fn=lambda *_, **__: None,
        label_fn=lambda p: p[0],
    )
    assert th and "quota throttle" in th


# ---- orch.planner ----


def test_planner_pure_logic():
    r = {"id": "w1", "card": "c1", "next": {"step": "verified", "owner": "agent", "agent": "codex", "action": "Verify"}, "mr": {"sha": "abcdef123456"}}
    assert planner.fresh_verifier(r)
    assert planner.dispatch_role(r) == "verify"
    pt = planner.as_push_turn(r, 2)
    assert planner.dispatch_role(pt) == "push" and "agent" not in pt["next"]
    bf = planner.as_builder_fix(r, {"failed": {"name": "lint"}}, failure_text="lint failed")
    assert not planner.fresh_verifier(bf) and planner.dispatch_role(bf) == "build"
    assert planner.fresh_verifier(planner.as_fresh_verifier(bf))

    tbf, names = planner.as_tryout_builder_fix(r, {"gates": [{"name": "test-py", "ok": False, "detail": "boom"}]})
    assert names == ["test-py"] and "test-py" in tbf["next"]["action"]

    assert planner.verifier_entry({"role": "verify"})
    assert planner.build_entry({"role": "build"})
    assert not planner.verifier_entry({"step": "verified", "sig": "verified-fix@abc"})

    canon = lambda a: {"antigravity": "agy"}.get(a, a)
    assert planner.as_listed("agy", ["antigravity", "claude"], canonical_fn=canon) == "antigravity"
    agent, ts = planner.commit_builder_from_trailers(
        (500, ["Claude Opus <c@x>"]), ["claude", "codex"], configured_agents=["claude"], canonical_fn=canon,
    )
    assert (agent, ts) == ("claude", 500)

    card = {"dispatches": [{"agent": "claude", "ts": 100, "role": "build"}], "activity": []}
    assert planner.last_builder(r, card, ["claude", "codex"], canonical_fn=canon, commit_builder_fn=lambda *_: (None, 0)) == "claude"
    assert planner.builder_last(r, card, ["claude", "codex"], canonical_fn=canon, last_builder_fn=lambda *_: "claude") == ["codex", "claude"]

    assert planner.rate_limit_handoff({"next": {"agent": "codex", "action": "claude out of tokens"}}) == "codex"
    assert planner.fullsend_route_seq(r, [("codex", None)], None, fs_pair=("claude", "opus"), canonical_fn=canon)[0] == ("claude", "opus")
    assert planner.fullsend_route_seq(
        {"next": {"agent": "claude", "action": "out of tokens"}},
        [("claude", None), ("codex", None)],
        None,
        fs_pair=("claude", "opus"),
        canonical_fn=canon,
    )[0] == ("claude", "opus")

    cap, why = planner.dispatch_cap([], {}, opts={"max_dispatch": 5, "max_concurrent_agents": 2}, room_fn=lambda *_: (1, 1))
    assert cap == 1 and "max_concurrent_agents" in why
    assert planner.plan_pending_interrupted({}, {"ts": 100, "sig": "s"}, sig_val="s", now=150)["do"] == "skip"
    assert planner.plan_pending_interrupted({}, {"ts": 100, "sig": "s"}, sig_val="s", now=300)["do"] == "fork"

    assert planner.wait_state({"next": {"owner": "parked", "step": "p", "action": ""}}, {}) == ("parked", "")
    assert planner.wait_state({"next": {"owner": "agent", "step": "ci", "action": ""}, "_deferred": "deferred: busy"}, {"why": "deferred: busy"})[0] == "sibling"
    assert planner.wait_state({"next": {"owner": "ci", "step": "ci_green", "action": "wait"}}, {})[0] == "ci"
    assert planner.wait_state({"next": {"owner": "agent", "step": "no_conflicts", "action": "fix"}, "mr": {"conflicts": True}}, {})[0] == "conflicts"
    assert planner.wait_state({"next": {"owner": "agent", "step": "verified", "action": "v"}}, {})[0] == "verify"
    assert planner.stuck_key(r, "sig1") == "@stuck:c1:sig1"


# ---- orch.executor ----


def test_executor_helpers():
    assert executor.launch_rejected("rejected: could not prepare the brief (x)", fallback_reason_fn=lambda _: None)
    assert executor.launch_rejected("already working on it", fallback_reason_fn=lambda _: None)
    assert not executor.launch_rejected("connection timed out", fallback_reason_fn=lambda _: None)
    assert executor.launch_rejected("invalid agent foo", fallback_reason_fn=lambda _: None)

    cands, err = executor.dispatch_candidates(
        {"next": {"step": "ci_green"}},
        [("claude", None)],
        is_local=True,
        quota_throttle_pct=None,
        split_capped_fn=lambda o: (o, []),
        emit_quota_fn=lambda *_: None,
        eligible_fn=lambda o, **_: (o, []),
        split_throttled_fn=lambda o, *_: (o, []),
        label_fn=lambda p: p[0],
        sub_label_fn=lambda a: a,
        until_text_fn=lambda u: str(u),
        none_ready_fn=harness.none_ready,
    )
    assert cands == [("claude", None)] and err == ""
    assert executor.dispatch_candidates(
        {"next": {"step": "ci_green"}}, [],
        is_local=True, quota_throttle_pct=None,
        split_capped_fn=lambda o: (o, []), emit_quota_fn=lambda *_: None,
        eligible_fn=lambda o, **_: (o, []), split_throttled_fn=lambda o, *_: (o, []),
        label_fn=lambda p: p[0], sub_label_fn=lambda a: a, until_text_fn=lambda u: str(u),
        none_ready_fn=harness.none_ready,
    )[1].startswith("rejected:")
    assert executor.dispatch_candidates(
        {"next": {"step": "ci_green"}}, [("claude", None)],
        is_local=True, quota_throttle_pct=None,
        split_capped_fn=lambda o: (o, []), emit_quota_fn=lambda *_: None,
        eligible_fn=lambda o, **_: ([], ["claude (auth)", "agy (missing)"]), split_throttled_fn=lambda o, *_: (o, []),
        label_fn=lambda p: p[0], sub_label_fn=lambda a: a, until_text_fn=lambda u: str(u),
        none_ready_fn=harness.none_ready,
    )[1].startswith("rejected: No agent can start. claude: not signed in")

    order = [("claude", None), ("codex", None)]
    card, msg = executor.handoff_after_failure(
        {"card": "c1"}, order, 0, "tok", "rate limit", False,
        split_sub_fn=lambda k: (k, "default"),
        sub_key_fn=lambda a, s: a,
        sub_label_fn=lambda a: a,
        canonical_fn=lambda a: a,
        fallback_reason_fn=lambda _: "rate_limit",
        record_limit_fn=lambda *_, **__: None,
        split_capped_fn=lambda o: (o, []),
        emit_fallback_fn=lambda *_: None,
        ws_update_fn=lambda c, **_: {"card": c},
        label_fn=lambda p: p[0],
    )
    assert card == {"card": "c1"} and "take over from claude" in msg

    sent_keys = []
    def fake_tmux(*args):
        if args[0] == "display-message":
            return "gl-agent-1\t0"
        sent_keys.append(args)
        return ""
    stopped = executor.stop_merged_agents(
        [{"name": "ws1", "mr": {"state": "merged", "merged_at": 200, "ref": "#1"},
          "agent": {"state": "working", "type": "agy", "pane_key": "basement:%1", "created": 100}}],
        is_local_fn=lambda _: True,
        ms_fn=lambda x: x,
        tmux_fn=fake_tmux,
        launched_session_re=re.compile(r"gl-agent-\d+"),
        log_fn=lambda _: None,
    )
    assert stopped == ["ws1"] and len(sent_keys) == 2


# ---- orch.phases ----


def test_phases_helpers(tmp_path):
    assert not phases.cleanup_ran_lately(tmp_path)
    lock = tmp_path / "cleanup.lock"
    lock.write_text("", encoding="utf-8")
    assert phases.cleanup_ran_lately(tmp_path, secs=60)

    lk = tmp_path / "orchestrate.lock"
    with open(lk, "w", encoding="utf-8") as fh:
        assert not phases.take_tick_lock(
            fh, "/ws",
            scheduled_waiting_fn=lambda: True,
            want_path=tmp_path / "want",
            lock_wait=1.0,
            skill_version_fn=lambda: "v1",
            started_as="v1",
            diag_event_fn=lambda *_, **__: None,
        )
        assert phases.take_tick_lock(
            fh, None,
            scheduled_waiting_fn=lambda: False,
            want_path=tmp_path / "want",
            lock_wait=1.0,
            skill_version_fn=lambda: "v1",
            started_as="v1",
            diag_event_fn=lambda *_, **__: None,
        )

    pinged_calls = []
    resolved = []
    res = phases.phase_auth(
        1000,
        auth_outage_fn=lambda _: {"since": 100, "last": 1000, "provider": "jev"},
        auth_key="@auth-outage",
        pinged_fn=lambda: {"@auth-outage:50": 1},
        resolve_fn=lambda k, why: resolved.append(k),
        ping_fn=lambda text, **kw: pinged_calls.append((text, kw)) or {"asked": "1"},
        hostname_fn=lambda: "box",
    )
    assert res == "pinged" and resolved == ["@auth-outage:50"] and len(pinged_calls) == 1

    assert phases.summarize_tick_error(adopt_failed=False, card_failures=[], failures=[], cleanup_code=0, me_ok=True) is None
    err = phases.summarize_tick_error(adopt_failed=True, card_failures=[1], failures=["f1"], cleanup_code=1, me_ok=False)
    assert err and "adopt failed" in err and "cleanup failed" in err
    assert phases.count_owners([{"next": {"owner": "agent"}}, {"next": {"owner": "agent"}}, {"next": {"owner": "me"}}]) == {
        "agent": 2,
        "me": 1,
    }


def test_phases_lock_contention_and_auth_resolved(tmp_path, monkeypatch):
    import fcntl

    events: list[tuple] = []
    lk = tmp_path / "orchestrate.lock"
    want = tmp_path / "want"

    # 1. Workspace micro-tick returns False immediately on BlockingIOError
    monkeypatch.setattr(fcntl, "flock", lambda *a: (_ for _ in ()).throw(BlockingIOError()))
    with open(lk, "w", encoding="utf-8") as fh:
        assert not phases.take_tick_lock(
            fh, "/ws",
            scheduled_waiting_fn=lambda: False,
            want_path=want, lock_wait=1.0,
            skill_version_fn=lambda: "v1", started_as="v1",
            diag_event_fn=lambda *a, **kw: events.append((a, kw)),
        )

    # 2. Scheduled tick waits and acquires on 2nd try, then rejects on deployed version change
    calls = {"n": 0}
    def flock_acquire_second(fd, op):
        if op == fcntl.LOCK_UN:
            return
        calls["n"] += 1
        if calls["n"] == 1:
            raise BlockingIOError()

    t = {"v": 0.0}
    def fake_time():
        t["v"] += 0.2
        return t["v"]

    monkeypatch.setattr(fcntl, "flock", flock_acquire_second)
    with open(lk, "w", encoding="utf-8") as fh:
        assert phases.take_tick_lock(
            fh, None,
            scheduled_waiting_fn=lambda: False,
            want_path=want, lock_wait=2.0,
            skill_version_fn=lambda: "v1", started_as="v1",
            diag_event_fn=lambda *a, **kw: events.append((a, kw)),
            sleep_fn=lambda _: None, time_fn=fake_time,
        )

    calls["n"] = 0
    with open(lk, "w", encoding="utf-8") as fh:
        assert not phases.take_tick_lock(
            fh, None,
            scheduled_waiting_fn=lambda: False,
            want_path=want, lock_wait=2.0,
            skill_version_fn=lambda: "v2", started_as="v1",
            diag_event_fn=lambda *a, **kw: events.append((a, kw)),
            sleep_fn=lambda _: None, time_fn=fake_time,
        )
    assert any(kw.get("status") == "deployed" for _, kw in events)

    # 3. Scheduled tick times out
    monkeypatch.setattr(fcntl, "flock", lambda *a: (_ for _ in ()).throw(BlockingIOError()))
    t2 = {"v": 0.0}
    def tick_time():
        t2["v"] += 1.0
        return t2["v"]

    with open(lk, "w", encoding="utf-8") as fh:
        assert not phases.take_tick_lock(
            fh, None,
            scheduled_waiting_fn=lambda: False,
            want_path=want, lock_wait=1.5,
            skill_version_fn=lambda: "v1", started_as="v1",
            diag_event_fn=lambda *a, **kw: events.append((a, kw)),
            sleep_fn=lambda _: None, time_fn=tick_time,
        )

    # 4. phase_auth resolves gone outage keys when outage cleared
    resolved = []
    assert phases.phase_auth(
        1000,
        auth_outage_fn=lambda _: None,
        auth_key="@auth-outage",
        pinged_fn=lambda: {"@auth-outage:50": 1},
        resolve_fn=lambda k, why: resolved.append(k),
        ping_fn=lambda *a, **kw: None,
    ) == "resolved"
    assert resolved == ["@auth-outage:50"]
