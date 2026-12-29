"""Regression tests for full-send log bugs (agy 3-rule footer, double-dispatch guard,
WorkspaceNotFound stale-row loop, multi-PR resolved holds, post-merge agent stop,
ade remove error handling, and diag fallback/quota deduplication)."""

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import pytest

_TMP = tempfile.mkdtemp(prefix="gl-test-fs-bugs-")
os.environ["GREENLIGHT_HOME"] = _TMP
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import ade_basement  # noqa: E402
import ade_common  # noqa: E402
import diag  # noqa: E402
import greenlight  # noqa: E402
import guardrails  # noqa: E402
import harness_limits  # noqa: E402
import orchestrate  # noqa: E402


def test_agy_bg_tasks_three_divider_rules():
    """agy draws a third rule below its background-task strip; active tasks between rule 2 and rule 3 must count as working."""
    lines = [
        "  Running make test-py and tryout.py to finish.",
        "  " + "─" * 80,
        "  >",
        "  " + "─" * 80,
        "    ● [00:02:19] make test-py running",
        "    ● [00:02:14] uv run --no-project python scripts/tryout.py running",
        "  " + "─" * 80,
        "  [Gemini 4 Neon ⚡high] ███░░░░░░░ 38% | devbox",
    ]
    assert ade_common.agy_bg_tasks(lines, now_ms=1_000_000) is True
    assert ade_basement._state("devbox", lines, "agy") == ("working", True)


def test_agy_bg_tasks_three_divider_rules_completed():
    """Completed tasks between rule 2 and rule 3 must not report working."""
    lines = [
        "  All checks finished.",
        "  " + "─" * 80,
        "  >",
        "  " + "─" * 80,
        "    ● [00:02:19] make test-py completed",
        "  " + "─" * 80,
        "  [Gemini 4 Neon ⚡high] ███░░░░░░░ 38% | devbox",
    ]
    assert ade_common.agy_bg_tasks(lines, now_ms=1_000_000) is False


def test_agy_bg_tasks_two_divider_rules_still_works():
    """Original 2-rule layout (no divider below tasks) remains supported."""
    lines = [
        "  Waiting on tests.",
        "  " + "─" * 80,
        "  >",
        "  " + "─" * 80,
        "    ● [00:01:05] make test-py running",
        "  [Gemini 4 Neon ⚡high] ███░░░░░░░ 38% | devbox",
    ]
    assert ade_common.agy_bg_tasks(lines, now_ms=1_000_000) is True


def test_launch_refuses_second_working_agent(tmp_path, capsys):
    """greenlight ade agent launch refuses to spawn a second agent while a Greenlight pane is already working."""
    wt = tmp_path / "issue-649"
    wt.mkdir()
    working_pane = {
        "handle": "%2800",
        "session": "mc-deadbeef",
        "cwd": str(wt),
        "title": "devbox",
        "at": str(int(time.time())),
        "cmd": "agy",
        "created": str(int(time.time()) - 120),
        "pid": "1234",
    }
    with (
        mock.patch.object(greenlight, "create_refused", return_value=None),
        mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
        mock.patch.object(ade_basement, "panes", return_value=[working_pane]),
        mock.patch.object(ade_basement, "screen", return_value=["  ⣽ Running command..."]),
        pytest.raises(SystemExit) as exc,
    ):
        greenlight._run_ade_cli(["agent", "launch", "--worktree", f"id:{wt}", "--agent", "agy", "--prompt", "second"])
    assert exc.value.code == 1
    assert "already working" in json.loads(capsys.readouterr().out)["error"]


def test_launch_refuses_during_startup_grace_window(tmp_path, capsys):
    """A freshly launched mc-* agent pane blocks a concurrent second CLI launch before its first spinner prints."""
    wt = tmp_path / "issue-647"
    wt.mkdir()
    fresh_pane = {
        "handle": "%2798",
        "session": "mc-5ba5a201",
        "cwd": str(wt),
        "title": "devbox",
        "at": str(int(time.time())),
        "cmd": "agy",
        "created": str(int(time.time()) - 5),
        "pid": "1234",
    }
    with (
        mock.patch.object(greenlight, "create_refused", return_value=None),
        mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(wt)}]),
        mock.patch.object(ade_basement, "panes", return_value=[fresh_pane]),
        mock.patch.object(ade_basement, "screen", return_value=[]),
        pytest.raises(SystemExit) as exc,
    ):
        greenlight._run_ade_cli(["agent", "launch", "--worktree", f"id:{wt}", "--agent", "agy", "--prompt", "second"])
    assert exc.value.code == 1
    assert "already working" in json.loads(capsys.readouterr().out)["error"]


def test_launch_ignores_working_agent_in_nested_worktree(tmp_path):
    """A working agent inside a nested worktree must not block launch() on the parent checkout."""
    parent = tmp_path / "repo"
    nested = parent / ".worktrees" / "child"
    nested.mkdir(parents=True)
    nested_pane = {
        "handle": "%2809",
        "session": "mc-deadbeef",
        "cwd": str(nested),
        "title": "devbox",
        "at": str(int(time.time())),
        "cmd": "agy",
        "created": str(int(time.time()) - 5),
        "pid": "1234",
    }
    with (
        mock.patch.object(ade_basement, "worktrees", return_value=[{"path": str(parent)}, {"path": str(nested)}]),
        mock.patch.object(ade_basement, "panes", return_value=[nested_pane]),
    ):
        assert ade_basement._live_working_agent(str(parent)) is None


def test_remove_guards_empty_repo_id():
    """ade_basement.remove raises a clear error instead of calling wt with an empty repoId."""
    tree = {"id": "/wt/orphan", "path": "/wt/orphan", "isMainWorktree": False, "repoId": "", "agents": []}
    with (
        mock.patch.object(ade_basement, "worktrees", return_value=[tree]),
        mock.patch.object(ade_basement, "outside", return_value=None),
        pytest.raises(RuntimeError, match="unknown repository path"),
    ):
        ade_basement.remove("/wt/orphan")


@pytest.mark.parametrize("verb", ["rm", "remove"])
def test_run_ade_cli_catches_runtime_error(verb, capsys):
    """_run_ade_cli converts RuntimeError from orca() into a JSON error and exit code 1."""
    with (
        mock.patch.object(greenlight, "create_refused", return_value=None),
        mock.patch.object(greenlight, "orca", side_effect=RuntimeError("wt remove: dirty worktree")),
        pytest.raises(SystemExit) as exc,
    ):
        greenlight._run_ade_cli(["worktree", verb, "--worktree", "id:/wt/dirty"])
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert "dirty worktree" in out["error"]


def test_drop_workspace_from_last_prunes_stale_row(tmp_path, monkeypatch):
    """When report --workspace hits WorkspaceNotFound, last.json drops that workspace so orchestrate skips cleanly."""
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    gone = str(tmp_path / "gone-ws")
    keep = str(tmp_path / "keep-ws")
    initial = {
        "scan_id": "scan-1",
        "ts": 1000,
        "rows": [
            {"id": gone, "path": gone, "name": "gone-ws"},
            {"id": keep, "path": keep, "name": "keep-ws"},
        ],
        "row_patches": [
            {"id": gone, "path": gone, "started_ns": 1, "clock": "c", "row": {"id": gone}},
            {"id": keep, "path": keep, "started_ns": 1, "clock": "c", "row": {"id": keep}},
        ],
    }
    (tmp_path / "last.json").write_text(json.dumps(initial))
    with (
        mock.patch.object(greenlight, "scan_cli", side_effect=greenlight.WorkspaceNotFound("gone")),
        mock.patch.object(greenlight, "report", return_value="<html></html>"),
    ):
        greenlight.scan_main(["report", "--workspace", gone])
    updated = json.loads((tmp_path / "last.json").read_text())
    assert [r["id"] for r in updated["rows"]] == [keep]
    assert [p["id"] for p in updated["row_patches"]] == [keep]


def test_ambiguous_workspace_does_not_drop_live_rows(tmp_path, monkeypatch):
    """Ambiguous WorkspaceNotFound must leave matching live rows in last.json untouched."""
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    initial = {
        "scan_id": "scan-1",
        "ts": 1000,
        "rows": [
            {"id": "/a/dup", "path": "/a/dup", "name": "dup"},
            {"id": "/b/dup", "path": "/b/dup", "name": "dup"},
        ],
        "row_patches": [],
    }
    (tmp_path / "last.json").write_text(json.dumps(initial))
    with (
        mock.patch.object(greenlight, "scan_cli", side_effect=greenlight.WorkspaceNotFound("ambiguous", ambiguous=True)),
        mock.patch.object(greenlight, "report", return_value="<html></html>"),
    ):
        greenlight.scan_main(["report", "--workspace", "dup"])
    updated = json.loads((tmp_path / "last.json").read_text())
    assert [r["id"] for r in updated["rows"]] == ["/a/dup", "/b/dup"]


def test_strip_resolved_builds_on_multi_ref():
    """Resolved 'Builds on #644 and #641: wait for both PRs to merge, then rebase onto main' is stripped."""
    ws = {"forge": "github", "project": "cbarraford/greenlight"}
    goal = (
        "Merge one PR for GitHub issue #645: Chief's morning brief. "
        "Builds on #644 and #641: wait for both PRs to merge, then rebase onto main"
    )
    with mock.patch.object(greenlight, "_ref_resolved", side_effect=lambda f, p, sig, n: (sig, n) in (("#", 644), ("#", 641))):
        cleaned = greenlight._strip_resolved_builds_on(ws, None, goal)
    assert "wait for both" not in cleaned.lower()
    assert "issue #645" in cleaned

    # If one dependency is still open, keep the clause intact (fail closed).
    with mock.patch.object(greenlight, "_ref_resolved", side_effect=lambda f, p, sig, n: n == 644):
        kept = greenlight._strip_resolved_builds_on(ws, None, goal)
    assert "wait for both" in kept.lower()

    # On GitLab, #N is an issue, never an MR !N.
    gl_ws = {"forge": "gitlab", "project": "group/proj"}
    with (
        mock.patch.object(greenlight, "mr_state", return_value={"state": "merged"}) as m_mr,
        mock.patch.object(greenlight, "gl", return_value={"state": "opened"}),
    ):
        gl_kept = greenlight._strip_resolved_builds_on(gl_ws, None, "Builds on #12: wait for #12 to merge")
    assert "wait for #12" in gl_kept.lower()
    m_mr.assert_not_called()


def test_stop_merged_agents_handles_agy_working_and_waiting():
    """_stop_merged_agents sends Escape+C-c to working agy and Escape to waiting pre-merge detached sessions."""
    sent = []

    def fake_tmux(*args):
        if args[0] == "display-message":
            return "mc-1234abcd\t0"
        sent.append(args)
        return ""

    rows = [
        {
            "name": "ws-working-agy",
            "mr": {"state": "merged", "ref": "#721", "merged_at": "2026-12-16T21:40:00Z"},
            "agent": {"state": "working", "type": "agy", "pane_key": "basement:%10", "created": 1_000_000},
        },
        {
            "name": "ws-waiting",
            "mr": {"state": "merged", "ref": "#725", "merged_at": "2026-12-16T21:40:00Z"},
            "agent": {"state": "waiting", "type": "agy", "pane_key": "basement:%11", "created": 1_000_000},
        },
    ]
    with (
        mock.patch.object(greenlight, "is_local", return_value=True),
        mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux),
        mock.patch.object(orchestrate, "log"),
    ):
        stopped = orchestrate._stop_merged_agents(rows)
    assert stopped == ["ws-working-agy", "ws-waiting"]
    assert ("send-keys", "-t", "%10", "Escape") in sent
    assert ("send-keys", "-t", "%10", "C-c") in sent
    assert ("send-keys", "-t", "%11", "Escape") in sent
    assert ("send-keys", "-t", "%11", "C-c") not in sent


def _outdated_row(**over):
    """A working agy verifier (launched 11 s after its dispatch) on a head that conflicts with main, and its card."""
    sent = 1_798_473_890
    r = {
        "id": "id-ws", "name": "ws", "card": "ws", "path": "/w/ws", "project": "octo/app", "forge": "github", "branch": "ws",
        "goal": "Merge #1170: ws", "comment": "", "linked_mr": None, "life": {"at": "3.3"},
        "mr": {"iid": 1170, "state": "opened", "ref": "#1170", "sha": "9c7985b8", "conflicts": True, "title": "ws",
               "web_url": "https://example.test/pr/1170", "source_branch": "ws", "target_branch": "main"},
        "agent": {"state": "working", "type": "antigravity", "pane_key": "basement:%4166", "created": (sent + 11) * 1000, "last": ""},
        "next": {"step": "no_conflicts", "owner": "working", "action": "Rebase Branch (merge conflicts)"},
    }
    dispatch = {"ts": sent, "agent": "agy", "step": "verified", "role": "verify", "source": "orchestrate", "sha": "9c7985b8"}
    for k, v in over.items():
        if k == "dispatch":
            dispatch |= v
        elif isinstance(v, dict):
            r[k] = r[k] | v
        else:
            r[k] = v
    return r, {"ws": {"dispatches": [dispatch]}}


def _stop_outdated(r, cards, info="mc-1234abcd\t0"):
    sent = []

    def fake_tmux(*args):
        if args[0] == "display-message":
            return info
        sent.append(args)
        return ""

    with mock.patch.object(ade_basement, "tmux", side_effect=fake_tmux), mock.patch.object(orchestrate, "log"):
        return orchestrate._stop_outdated_verifiers([r], cards), sent


@pytest.mark.parametrize("owner", ["working", "me"])  # `me`: the watchdog called it stalled first
def test_conflict_ends_the_verifier_of_the_old_head(owner):
    """The session is ended, not sent keys: agy ignores Escape and C-c while it waits on a background command."""
    r, cards = _outdated_row(next={"owner": owner})
    assert _stop_outdated(r, cards) == (["ws"], [("kill-session", "-t", "=mc-1234abcd")])


@pytest.mark.parametrize("over", [
    {"dispatch": {"role": "build"}},  # may hold unpushed work
    {"dispatch": {"role": "push"}},
    {"dispatch": {"sha": "a42749eb"}},  # sent to another head
    {"dispatch": {"pending": True}},
    {"dispatch": {"source": "center"}},  # the user started it
    {"agent": {"type": "claude"}},  # another agent than the one dispatched
    {"agent": {"created": (1_798_473_890 + 9847) * 1000}},  # a later session of the same agent
    {"agent": {"created": None}},
    {"agent": {"state": "waiting"}},
    {"agent": {"state": "done"}},
    {"agent": {"pane_key": None}},
    {"mr": {"conflicts": False}},
    {"mr": {"conflicts": None}},  # GitHub hasn't said yet
    {"mr": {"sha": ""}, "dispatch": {"sha": ""}},
    {"next": {"step": "verified"}},
    {"_mr_inconclusive": True},
    {"_stale_forge": True},
    {"hostId": "remote-peer"},
], ids=str)
def test_conflict_leaves_every_other_agent_alone(over):
    r, cards = _outdated_row(**over)
    assert _stop_outdated(r, cards) == ([], [])


@pytest.mark.parametrize("info", ["mc-1234abcd\t1", "mc-mxuser123456\t0", ""])  # attached, the user's own tab, gone
def test_conflict_never_ends_a_session_in_use_or_not_ours(info):
    r, cards = _outdated_row()
    assert _stop_outdated(r, cards, info) == ([], [])


def test_conflict_fix_is_dispatched_once_the_verifier_is_gone(monkeypatch):
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["claude"])
    monkeypatch.setattr(orchestrate, "backfill_goal", lambda *a, **k: None)
    r, _ = _outdated_row()
    assert not [a for a in orchestrate.plan([r], {}, judge=False) if a["do"] == "dispatch"]
    r, _ = _outdated_row(agent={"state": "done"}, next={"owner": "agent"})
    acts = orchestrate.plan([r], {}, judge=False)
    assert [(a["do"], a.get("step") or r["next"]["step"]) for a in acts] == [("dispatch", "no_conflicts")], acts


def test_emit_fallback_and_emit_quota_dedupe(monkeypatch):
    """Rapid duplicate model_fallback and same-provider emit_quota events are collapsed."""
    events = []
    monkeypatch.setattr(diag, "event", lambda kind, **kw: events.append((kind, kw)))
    harness_limits._FALLBACK_SEEN.clear()

    harness_limits.emit_fallback("claude", "agy", "gemini-4-neon-high", "usage_cap")
    harness_limits.emit_fallback("claude", "agy", "gemini-4-neon-high", "usage_cap")
    harness_limits.emit_fallback("claude", "agy", "gemini-4-neon-high", "usage_cap")
    assert len([e for e in events if e[0] == "model_fallback"]) == 1

    guardrails.emit_quota(
        [("claude", "claude-opus-5-5", "cap"), ("claude", None, "cap"), ("codex", None, "cap")],
        step="freeform",
    )
    quota_events = [e[1] for e in events if e[0] == "guard"]
    assert len(quota_events) == 2
    assert [e["harness"] for e in quota_events] == ["claude", "codex"]
    assert quota_events[0]["model"] == "claude-opus-5-5"


@pytest.mark.parametrize("args", [
    [], ["--help"], ["help"], ["worktree", "create", "--help"], ["agent", "launch", "-h"],
    ["worktree", "rm", "--help", "--worktree", "id:/wt/x", "--force"],
    ["worktree", "rm", "--worktree", "id:/wt/x", "--help", "--force"],
])
def test_run_ade_cli_help_prints_usage_and_does_nothing(args, capsys):
    with mock.patch.object(greenlight, "orca") as call:
        greenlight._run_ade_cli(args)
    call.assert_not_called()
    assert "worktree create --repo" in capsys.readouterr().out


@pytest.mark.parametrize("args", [
    ["terminal", "send", "--terminal", "%1", "--text", "-h"],
    ["worktree", "set", "--worktree", "id:/wt/x", "--comment", "--help"],
])
def test_run_ade_cli_flag_value_looking_like_help_still_dispatches(args, capsys):
    with mock.patch.object(greenlight, "orca", return_value={"ok": True}) as call:
        greenlight._run_ade_cli(args)
    call.assert_called_once_with(*args)
    assert json.loads(capsys.readouterr().out) == {"ok": True}


def test_run_ade_cli_missing_verb_is_one_line(capsys):
    with pytest.raises(SystemExit) as exc:
        greenlight._run_ade_cli(["worktree"])
    err = capsys.readouterr().err
    assert exc.value.code == 2 and "ade --help" in err and err.count("\n") == 1


def test_run_ade_cli_unknown_verb_is_a_json_error_naming_help(capsys):
    with pytest.raises(SystemExit) as exc:
        greenlight._run_ade_cli(["worktree", "delete"])
    out = capsys.readouterr()
    error = json.loads(out.out)["error"]
    assert exc.value.code == 1 and not out.err
    assert "worktree delete has no" in error and "ade --help" in error and "\n" not in error
