"""Unit tests for stdlib-only `scripts/chat_core/*` modules."""
from __future__ import annotations

import ast
import os
import re
import stat
import time
from pathlib import Path
from types import SimpleNamespace

from chat_core import ChatRuntime, ChatScope, approvals, context, runner, scope, store


# ---- Layering invariant ----


def test_chat_core_modules_are_stdlib_only_and_never_mutate_sys_path():
    core_dir = Path(__file__).resolve().parent.parent / "scripts" / "chat_core"
    forbidden = {"greenlight", "orchestrate", "asks", "autonomy", "fullsend", "ws_state", "decisions", "dash", "chat", "chief_perms", "attach"}
    for path in sorted(core_dir.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr == "path" and isinstance(node.value, ast.Name) and node.value.id == "sys":
                raise AssertionError(f"{path.name} must not access sys.path")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden, f"{path.name} imports {alias.name}"
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                assert node.module.split(".")[0] not in forbidden, f"{path.name} imports from {node.module}"


# ---- chat_core.scope ----


def test_chat_scope_and_runtime(tmp_path):
    chat_dir = str(tmp_path / "chat")
    sc = ChatScope(chat_dir=chat_dir, chat_name="win-1")
    rt = ChatRuntime(emit=lambda **kw: kw)
    assert rt.emit(e="ok") == {"e": "ok"}
    assert sc.pidfile == os.path.join(chat_dir, "pid")
    assert sc.bgfile == os.path.join(chat_dir, "bg.json")
    assert sc.suffix(only_env="") == ""
    assert sc.suffix(only_env="1") == scope.WINDOW_SCOPE
    assert sc.asked_path(only_env="1").endswith("asked_window")
    assert sc.approvals_path(only_env="").endswith("approvals.json")
    assert sc.continuation_path(only_env="1").endswith("continuation_window.json")
    assert sc.session_path("claude", "default", only_env="").endswith("/session")
    assert sc.session_path("codex", "work", only_env="1").endswith(f"session_codex.{b'work'.hex()}_window")
    assert scope.scope_suffix(only_env="") == ""
    assert scope.scope_suffix(only_env="repo") == "_window"

    with scope.scope_lock(chat_dir):
        gen1 = scope.generation_unlocked(chat_dir, write_private_fn=lambda p, t: store.write_private(chat_dir, p, t))
        assert scope.generation_unlocked(chat_dir, write_private_fn=lambda p, t: store.write_private(chat_dir, p, t)) == gen1
        gen2 = scope.rotate_generation_unlocked(chat_dir, write_private_fn=lambda p, t: store.write_private(chat_dir, p, t))
        assert gen2 != gen1

    assert scope.scope_current_unlocked(
        chat_dir, scope_dir=chat_dir, scope_turn_token=None, scope_expected=(gen2, None),
        generation_fn=lambda: gen2,
    )
    store.write_json_private(chat_dir, os.path.join(chat_dir, scope.ACTIVE_TURN), {"id": "tok1", "cancelled": False})
    assert scope.scope_current_unlocked(
        chat_dir, scope_dir=chat_dir, scope_turn_token="tok1", scope_expected=(gen2, None),
        generation_fn=lambda: gen2,
    )
    assert not scope.scope_current_unlocked(
        chat_dir, scope_dir=chat_dir, scope_turn_token="tok2", scope_expected=(gen2, None),
        generation_fn=lambda: gen2,
    )
    (Path(chat_dir) / scope.RESETTING).write_text("1", encoding="utf-8")
    assert not scope.scope_current_unlocked(
        chat_dir, scope_dir=chat_dir, scope_turn_token=None, scope_expected=(gen2, None),
        generation_fn=lambda: gen2,
    )


def test_pid_helpers(tmp_path):
    chat_dir = str(tmp_path / "chat")
    store.write_private(chat_dir, os.path.join(chat_dir, "pid"), "12345")
    assert scope.pid_record(os.path.join(chat_dir, "pid")) == {"pid": 12345, "birth": None}
    store.write_json_private(chat_dir, os.path.join(chat_dir, "pid"), {"pid": os.getpid(), "birth": "b1"})
    rec = scope.pid_record(os.path.join(chat_dir, "pid"))
    assert rec == {"pid": os.getpid(), "birth": "b1"}
    assert scope.pid_matches(rec, process_start_fn=lambda _: "b1", group=False)
    assert not scope.pid_matches(rec, process_start_fn=lambda _: "other", group=False)
    assert scope.pid_record(os.path.join(chat_dir, "missing")) is None
    scope.cancel_running_unlocked(os.path.join(chat_dir, "pid"), os.path.join(chat_dir, "bg.json"), process_start_fn=lambda _: "other")
    assert not os.path.exists(os.path.join(chat_dir, "pid"))


# ---- chat_core.store ----


def test_store_private_seen_owner_and_continuation(tmp_path):
    chat_dir = str(tmp_path / "chat")
    target = os.path.join(chat_dir, "secret.txt")
    store.write_private(chat_dir, target, "hello")
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert Path(target).read_text(encoding="utf-8") == "hello"

    s = store.seen_load(chat_dir, "claude:s1")
    assert s == {"key": "claude:s1", "board": None, "lines": {}, "context": {}}
    s["board"] = "d1"
    store.seen_save(chat_dir, s)
    assert store.seen_load(chat_dir, "claude:s1")["board"] == "d1"
    assert store.seen_load(chat_dir, "codex:s2")["board"] is None
    store.seen_forget(chat_dir)
    assert store.seen_load(chat_dir, "claude:s1")["board"] is None

    store.write_private(chat_dir, os.path.join(chat_dir, "session_owner_claude"), "work")
    assert store.session_owner(chat_dir, "claude", "", valid_ids={"default", "work"}) == "work"
    assert store.session_owner(chat_dir, "claude", "", valid_ids={"default"}) is None
    assert store.session_owner(chat_dir, "codex", "", valid_ids={"default"}) is None

    Path(os.path.join(chat_dir, "session_owner_claude")).write_bytes(b"\xff\xfe\x00corrupt")
    assert store.session_owner(chat_dir, "claude", "", valid_ids={"default", "work"}) is None

    cpath = os.path.join(chat_dir, "continuation.json")
    store.write_json_private(chat_dir, cpath, {"scope": "all", "turns": []})
    assert store.load_continuation(cpath, "all") == {"scope": "all", "turns": []}
    assert store.load_continuation(cpath, "other") is None
    assert store.load_continuation(os.path.join(chat_dir, "nope.json"), "all") is None


# ---- chat_core.context ----


def test_context_board_formatting_and_reconcile():
    now = time.time()
    assert context.format_scan_time(now) != ""
    assert context.format_scan_time(0) == ""
    assert context.format_scan_time(True) == ""
    assert context.format_scan_time(1000, now_localtime=time.localtime(now)).startswith("19")

    seen = {"board": None, "lines": {}, "heads": {}, "scanned": None}
    hdr = context.board_header(seen, "d1", now, "", is_initial=True, observed=now)
    assert "BOARD (greenlight's latest scan" in hdr and "sampled at" in hdr
    seen["board"] = "d1"
    seen["scanned"] = now
    assert "more lines from the same scan" in context.board_header(seen, "d1", now, "", is_initial=False)
    assert "updates from latest scan" in context.board_header(seen, "d2", now + 60, "", is_initial=False)

    allow = {"ws1": ("github", "o/r", "#1", "sha1")}
    assert context.head_notice(allow, seen) == ""
    allow2 = {"ws1": ("github", "o/r", "#1", "sha2")}
    assert "BOARD head update: ws1." in context.head_notice(allow2, seen)

    line1 = "- ws1 (#1, o/r): step 1 · on me"
    line2 = "- ws1 (#1, o/r): step 2 · on agent"
    line3 = "- ws2 (#2, o/r): gone"
    assert context.board_prefix(line1) == "- ws1 (#1, o/r)"
    prev = {line1: "h1", line3: "h3"}
    note = context.reconcile_board_lines(prev, {line2}, line2, [], digest_fn=lambda s: f"d:{len(s)}")
    assert f"BOARD update: {line2}" in note and "no longer on this board" in note

    # A PR that opens, closes or is replaced changes the row, not whether the workspace is on the board.
    for before, after in (("no MR", "[#7](https://x.test/7)"), ("#7", "no MR"), ("#7", "#8")):
        was, now_is, other = f"- ws1 ({before}, o/r): step 1", f"- ws1 ({after}, o/r): step 2", "- ws1 (#9, o/other): step 1"
        prev = {was: "h1"}
        note = context.reconcile_board_lines(prev, {now_is, other}, other, [other], digest_fn=str)
        assert note == f"BOARD update: {now_is}\n\n" and list(prev) == [now_is], note
    # Two clones share a name until one's PR opens; a third row nobody has seen isn't taken for the one that left.
    twins = {"- ws1 (no MR, o/r, /a): step 1": "h", "- ws1 (no MR, o/r, /b): step 1": "h"}
    note = context.reconcile_board_lines(dict(twins), {"- ws1 (no MR, o/r): step 1", "- ws1 (#7, o/r): step 2"}, "", [], digest_fn=str)
    assert note.count("BOARD update: ") == 2 and "no longer on this board" not in note, note
    note = context.reconcile_board_lines(dict(twins), {"- ws1 (#7, o/r): step 2"}, "", [], digest_fn=str)
    assert "no longer on this board" in note, note

    seen2 = {"board": None, "lines": {}, "heads": {}}
    full = f"{line1}\n(2 more finished)"
    ch = context.board_changes(full, line1, {}, "", seen2, digest_fn=lambda s: f"d:{len(s)}", board_name_fn=lambda ln: ln.startswith("- "))
    assert "BOARD (greenlight's latest scan" in ch and seen2["finished"] == 2

    assert context.turn_diag_kind("hi", compact=True) == "compact"
    assert context.turn_diag_kind("hi", approve_ids=["a"]) == "approval"
    assert context.turn_diag_kind("[check-in] hi", turn_markers={"[check-in]": "checkin"}) == "checkin"
    assert context.turn_diag_kind("please carry on", carry_on_marker="carry on") == "carry-on"
    assert context.turn_diag_kind("hello") == "typed"

    norm = SimpleNamespace(tin=100, tout=0, out=20, msg_out=5, cost=0.12)
    assert context.tokens_from_norm(norm) == {"in_tokens": 100, "out_tokens": 25, "cost_cents": 12.0}
    assert context.tokens_from_norm(None) == {}


# ---- chat_core.approvals ----


def test_approvals_lifecycle(tmp_path):
    bidi = re.compile(r"[\x00-\x08]")
    valid_rule = lambda r: isinstance(r, str) and bool(r)
    assert approvals.valid_record(
        {"kind": "exec", "command": "ls -la", "always": ["Bash(ls:*)"]},
        exec_max=500, ctrl_bidi_re=bidi, valid_rule_fn=valid_rule,
    )
    assert not approvals.valid_record("not-a-dict", exec_max=500, ctrl_bidi_re=bidi, valid_rule_fn=valid_rule)
    assert approvals.valid_record({"kind": "rule", "rule": "Read(*)"}, exec_max=500, ctrl_bidi_re=bidi, valid_rule_fn=valid_rule)

    assert approvals.format_merged_what("", ["only"]) == "only"
    assert approvals.format_merged_what("Read", ["a.py", "b.py"]) == "Read (a.py; b.py)"
    assert "(+1 more))" in approvals.format_merged_what("Read", ["a" * 30, "b" * 30], limit=45)
    assert "(+2 more))" in approvals.format_merged_what("Read", ["a" * 60, "b" * 60], limit=30)

    assert approvals.approval_scope(None) == ""
    s1 = approvals.approval_scope({"paths": ["/b", "/a"], "repos": ["r2", "r1"]})
    s2 = approvals.approval_scope({"paths": ["/a", "/b"], "repos": ["r1", "r2"]})
    assert s1 == s2 and len(s1) == 64

    chat_dir = str(tmp_path / "chat")
    ap = os.path.join(chat_dir, "approvals.json")
    diag_events = []
    denials = [
        {"tool_name": "Bash", "tool_input": {"command": "echo hi"}},
        {"tool_name": "Read", "tool_input": {"file": "a.py"}},
        {"tool_name": "Read", "tool_input": {"file": "b.py"}},
    ]
    def denial_item(tool, inp, _dirs):
        if tool == "Bash":
            return {"kind": "exec", "command": inp["command"], "always": ["Bash(echo:*)"], "what": inp["command"]}
        return {"kind": "rule", "rule": "Read(*)", "prefix": "Read", "what": inp["file"]}

    items = approvals.save_denials_unlocked(
        denials,
        engine="claude",
        approvals_file=ap,
        write_approvals_fn=lambda st: store.write_json_private(chat_dir, ap, st),
        profile_dirs_fn=list,
        denial_item_fn=denial_item,
        scope_fn=lambda: "sc1",
        diag_event_fn=lambda *a, **kw: diag_events.append((a, kw)),
        now=1000.0,
    )
    assert len(items) == 2 and diag_events[0][1]["exec"] == 1 and diag_events[0][1]["rule"] == 1
    loaded = approvals.load_approvals(ap)
    assert loaded is not None and approvals.any_rule_approval([items[1]["id"]], loaded)

    taken = approvals.take_approvals_unlocked(
        [items[0]["id"]],
        rules_ok=True,
        engine="claude",
        load_fn=lambda: approvals.load_approvals(ap),
        write_fn=lambda st: store.write_json_private(chat_dir, ap, st),
        valid_record_fn=lambda rec: approvals.valid_record(rec, exec_max=500, ctrl_bidi_re=bidi, valid_rule_fn=valid_rule),
        scope_fn=lambda: "sc1",
        now=1100.0,
    )
    assert len(taken) == 1 and taken[0]["command"] == "echo hi"
    # Second take of same id returns []
    assert approvals.take_approvals_unlocked(
        [items[0]["id"]],
        rules_ok=True,
        engine="claude",
        load_fn=lambda: approvals.load_approvals(ap),
        write_fn=lambda st: store.write_json_private(chat_dir, ap, st),
        valid_record_fn=lambda rec: approvals.valid_record(rec, exec_max=500, ctrl_bidi_re=bidi, valid_rule_fn=valid_rule),
        scope_fn=lambda: "sc1",
        now=1100.0,
    ) == []

    assert approvals.cap_output("short", limit=20) == "short"
    capped = approvals.cap_output("x" * 100, limit=20)
    assert "chars cut" in capped


# ---- chat_core.runner ----


def test_runner_helpers():
    assert runner.extract_sid({"session_id": "s1"}, None) == "s1"
    assert runner.extract_sid({"init": {"conversation_id": "c1"}}, None) == "c1"
    assert runner.extract_sid({"type": "session", "id": "id1"}, None) == "id1"
    assert runner.extract_sid({}, "prev") == "prev"

    assert runner.reason_text({"code": 429, "msg": "limit"}) == "429; limit"
    assert runner.said_text({"message": "rate limited", "detail": "try later"}) == "rate limited\ntry later"
    assert runner.said_text("plain") == "plain"

    norm = SimpleNamespace(image_partial="", image_refused=False, image_marker="[BAD_IMG]", stored=[], error=None)
    assert runner.image_delta(norm, "hello [BAD", image_error="ERR") == "hello "
    assert runner.image_delta(norm, "_IMG] world", image_error="ERR") == "ERR world"
    assert norm.image_refused is True

    ev = runner.clean_error_event(norm, "codex", {"type": "turn.failed", "error": {"message": "boom"}}, chat_dir="/tmp", without_paths_fn=lambda *_: "")
    assert ev["error"] == "boom" and norm.error == "boom"
    ev2 = runner.clean_error_event(norm, "agy", {"event": "error", "message": "oops"}, chat_dir="/tmp", without_paths_fn=lambda *_: "clean")
    assert ev2["message"] == "clean"
    ev3 = runner.clean_error_event(norm, "codex", {"type": "error", "message": "Reconnecting 1"}, chat_dir="/tmp", without_paths_fn=lambda *_: "Reconnecting 1")
    assert ev3["message"] == "Reconnecting 1"

    raw = [{"e": "step", "id": "1"}, {"e": "step_done", "id": "1", "out": "secret", "full": "all", "screens": [{"id": "%1", "text": "secret", "ask": ""}]}]
    priv: set[str] = set()
    runner.mask_attachment_events(
        raw, True, [], priv,
        chat_dir="/tmp", mentions_fn=lambda *_: True, hide_fn=lambda *_: None, hidden_text="[HIDDEN]",
    )
    assert raw[1]["out"] == "[HIDDEN]" and "full" not in raw[1] and "screens" not in raw[1]

    assert runner.agent_title({"prompt": "/goal <pasted_content>x</pasted_content>Fix bug\nmore"}, short_fn=lambda s, n: s[:n]) == "xFix bug"
    assert runner.event_ended('{"e": "start"}\n{"e": "done", "ok": true}\n') is True
    assert runner.event_ended('{"e": "start"}\nnot-json\n') is False
