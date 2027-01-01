"""Unit tests for scripts/dash_rpc/ lazy dispatch, DashDataSource seam, and domain modules."""

from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

# Isolate GREENLIGHT_HOME before importing dash / dash_rpc
_ORIG_HOME = os.environ.get("GREENLIGHT_HOME")
os.environ.setdefault("GREENLIGHT_HOME", tempfile.mkdtemp(prefix="gl-dash-rpc-test-"))

import dash  # noqa: E402
import dash_rpc  # noqa: E402
from dash_rpc import DashDataSource, current_source, default_source, resolve, use_source  # noqa: E402


def test_dash_rpc_package_hygiene_no_sys_path_mutation():
    """Every scripts/dash_rpc/*.py file must be a clean package module and never mutate sys.path."""
    pkg = SCRIPTS / "dash_rpc"
    assert (pkg / "__init__.py").is_file()
    py_files = sorted(pkg.glob("*.py"))
    assert len(py_files) >= 9
    for f in py_files:
        src = f.read_text()
        tree = ast.parse(src, filename=str(f))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Attribute)
                and node.attr == "path"
                and isinstance(node.value, ast.Name)
                and node.value.id == "sys"
            ):
                raise AssertionError(f"{f.name}:{node.lineno} must not reference or mutate sys.path")
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                length = (node.end_lineno or node.lineno) - node.lineno + 1
                assert length <= 100, f"{f.name}:{node.name} is {length} lines (> 100)"


def test_dash_import_is_lazy():
    """Importing `dash` in a fresh interpreter does not eagerly load heavy domain modules or greenlight."""
    code = (
        "import json, sys; sys.path.insert(0, 'scripts'); import dash; "
        "loaded = sorted(m for m in sys.modules if m.startswith('dash_rpc.') or m == 'greenlight'); "
        "print(json.dumps(loaded))"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, check=True)
    loaded = json.loads(proc.stdout.strip())
    assert loaded == ["dash_rpc.source"], f"unexpected eager imports: {loaded}"


def test_cli_turn_fast_path_stays_lazy(tmp_path):
    """Running `dash.py turn mc-test` via subprocess never imports greenlight or unrelated dash_rpc modules."""
    code = (
        "import json, sys; sys.path.insert(0, 'scripts'); "
        "import dash_rpc.turn as t; "
        "from dash_rpc.source import DashDataSource; "
        "src = DashDataSource(tmux=lambda *a: ''); "
        "res = t.turn('mc-lazy', source=src); "
        "loaded = sorted(m for m in sys.modules if m.startswith('dash_rpc.')); "
        "print(json.dumps({'res': res, 'loaded': loaded}))"
    )
    env = {**os.environ, "GREENLIGHT_HOME": str(tmp_path)}
    proc = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, check=True)
    out = json.loads(proc.stdout.strip())
    assert out["res"] == {"state": "gone", "prob": 1.0}
    assert set(out["loaded"]) == {"dash_rpc.source", "dash_rpc.turn"}


def test_dash_data_source_precedence_and_helpers(tmp_path, monkeypatch):
    """DashDataSource precedence: explicit source > use_source > dash.__dict__ > fallback."""
    assert isinstance(default_source(), DashDataSource)
    assert current_source() is None

    base = DashDataSource(alpha=1, beta=None)
    assert base.get("alpha") == 1
    assert base.get("beta", "missing") == "missing"
    merged = base.with_overrides(beta=2, alpha=10)
    assert merged.get("alpha") == 10 and merged.get("beta") == 2

    monkeypatch.setattr(dash, "_test_hook_xyz", "from_dash", raising=False)
    assert resolve("_test_hook_xyz", "fallback") == "from_dash"
    with use_source(DashDataSource(_test_hook_xyz="from_ctx")):
        assert current_source() is not None
        assert resolve("_test_hook_xyz", "fallback") == "from_ctx"
        assert resolve("_test_hook_xyz", "fallback", source=DashDataSource(_test_hook_xyz="from_explicit")) == "from_explicit"
    assert current_source() is None
    assert resolve("_nonexistent_hook_xyz", "fallback") == "fallback"

    # dash_dir respects DashDataSource DASH override
    d = dash_rpc.source.dash_dir(source=DashDataSource(DASH=tmp_path / "custom-dash"))
    assert d == tmp_path / "custom-dash"
    assert dash_rpc.source.safe("a/b c@1") == "a_b_c@1"


def test_source_cache_helpers(gl_home):
    """Stat-cached JSON readers and cache clearing in dash_rpc.source."""
    tmp_path = gl_home
    dash_rpc.source.clear_caches()

    # _read_cached_json_file: missing, invalid, non-dict, symlink, max_bytes, valid
    assert dash_rpc.source._read_cached_json_file(tmp_path / "missing.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{broken")
    assert dash_rpc.source._read_cached_json_file(bad) is None
    arr = tmp_path / "arr.json"
    arr.write_text("[1, 2]")
    assert dash_rpc.source._read_cached_json_file(arr) is None
    good = tmp_path / "good.json"
    good.write_text('{"k": 1}')
    assert dash_rpc.source._read_cached_json_file(good, max_bytes=2) is None
    assert dash_rpc.source._read_cached_json_file(good) == {"k": 1}
    assert dash_rpc.source._read_cached_json_file(good) == {"k": 1}  # cache hit
    link = tmp_path / "link.json"
    link.symlink_to(good)
    assert dash_rpc.source._read_cached_json_file(link, no_symlink=True) is None

    # _load_last_json + _clone_last_json + _scanned_row_for
    last = tmp_path / "last.json"
    last.write_text(json.dumps({"ts": 100, "rows": [{"id": "w1", "name": "ws1", "path": "/tmp/ws1", "agent": {"state": "done"}, "next": {"step": "ci"}}]}))
    c1 = dash_rpc.source._load_last_json()
    c1["rows"][0]["agent"]["state"] = "mutated"
    c2 = dash_rpc.source._load_last_json()
    assert c2["rows"][0]["agent"]["state"] == "done"
    assert dash_rpc.source._scanned_row_for(worktree_id="w1")["name"] == "ws1"
    assert dash_rpc.source._scanned_row_for(path="/tmp/ws1")["id"] == "w1"
    assert dash_rpc.source._scanned_row_for() == {}


def test_turn_module_with_source(capsys):
    """dash_rpc.turn.turn and fast_cli_turn work cleanly with DashDataSource."""
    from dash_rpc import turn as turn_mod

    def fake_tmux(*args):
        if args[0] == "capture-pane":
            return "All tests pass.\n❯ "
        return "codex\tcodex"

    src = DashDataSource(
        tmux=fake_tmux,
        agent_state=lambda lines, label: {"provider": "local", "state": "done", "prob": 0.95},
    )
    out = turn_mod.turn("mc-abc", source=src)
    assert out == {"state": "done", "prob": 0.95}

    assert turn_mod.fast_cli_turn(["not-turn"]) is False
    assert turn_mod.fast_cli_turn(["turn", "mc-abc"], source=DashDataSource(turn=lambda s: {"state": "working", "prob": 0.9})) is True
    printed = json.loads(capsys.readouterr().out.strip())
    assert printed == {"session": "mc-abc", "state": "working", "prob": 0.9}


def test_transcripts_module_with_source(tmp_path):
    """dash_rpc.transcripts parses Claude/Codex/Agy logs and respects DashDataSource."""
    from dash_rpc import transcripts

    cf = tmp_path / "sess1.jsonl"
    cf.write_text(
        json.dumps({"type": "user", "timestamp": "2026-01-01T00:00:00Z", "message": {"content": "Fix bug"}}) + "\n"
        + json.dumps({"type": "assistant", "timestamp": "2026-01-01T00:00:05Z", "message": {"content": [
            {"type": "text", "text": "Fixed it."},
            {"type": "tool_use", "name": "Bash", "input": {"command": "pytest"}},
        ]}}) + "\n"
    )
    c_entries = transcripts._claude_entries(cf)
    assert c_entries[0] == ("user", "Fix bug")
    assert c_entries[1] == ("assistant", "Fixed it.")
    assert c_entries[2][0] == "tool"

    af = tmp_path / "agy.jsonl"
    af.write_text(
        json.dumps({"type": "USER_INPUT", "content": "Check diff"}) + "\n"
        + json.dumps({"type": "PLANNER_RESPONSE", "content": "Done.", "tool_calls": [{"name": "run_command", "args": {"CommandLine": "ls"}}]}) + "\n"
    )
    a_entries = transcripts._agy_entries(af)
    assert a_entries[0] == ("user", "Check diff")
    assert a_entries[1] == ("assistant", "Done.")
    assert a_entries[2] == ("tool", "run_command ls")

    src = DashDataSource(
        live_agents=lambda: {"w1": ({"worktreeId": "w1", "displayName": "ws1", "path": str(tmp_path)}, {})},
        transcript_files=lambda p: [(cf, "claude")],
        tree_diff=lambda p, m: {"files": [["a.py", "1", "0"]], "mode": m},
    )
    assert transcripts.last_said(str(tmp_path), source=src) == "Fixed it."
    tr = transcripts.transcript("ws1", source=src)
    assert tr["source"] == "transcript"
    assert any(e["text"] == "Fixed it." for e in tr["entries"])
    assert transcripts.transcript("missing", source=src)["error"] == "no workspace missing"
    ex = transcripts.log_extras("ws1", source=src)
    assert ex["files"]["mode"] == "branch"


def test_admin_module_with_source(tmp_path, monkeypatch):
    """dash_rpc.admin handlers work with DashDataSource injection."""
    from dash_rpc import admin

    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    assert admin._lifecycle_key("org/repo") == "org__repo"
    assert admin._lifecycle_key("../bad") is None
    assert admin._parse_remove_request("org/repo", '{"path":"org/repo"}') == ("org__repo", "org/repo", "")
    assert isinstance(admin._parse_remove_request("org/repo", "{bad"), str)

    src = DashDataSource(repos=lambda: [{"id": "/r", "name": "repo", "host": "github", "path": "org/repo"}])
    with mock.patch("ade_basement.saved", return_value=[]):
        res = admin.task("repos", "-", "", source=src)
    assert res["repos"] == [{"name": "repo", "host": "github", "path": "org/repo", "checkout": "/r"}]

    with mock.patch("usage.reset_subscription", return_value={"ok": True}) as rst:
        assert admin.usage_reset("claude", "default", '{"credit_id":"c1"}') == {"ok": True}
        rst.assert_called_once_with("claude", sub_id="default", credit_id="c1", idempotency_key=None)


def test_page_design_module_with_source(tmp_path):
    """dash_rpc.page_design validates layouts, caches suggestions/pages, and respects DashDataSource."""
    from dash_rpc import page_design

    assert page_design.split_advice("Advice: Check CI.\nRun pytest.") == ("Check CI.", "Run pytest.")
    assert page_design.split_label("Fix lint\nRun ruff check.") == ("Fix lint", "Run ruff check.")
    assert page_design.split_label("Single line prompt") == ("", "Single line prompt")

    v = page_design.validate({
        "puck": {"widget": "stat", "props": {"value": "3", "label": "jobs"}},
        "tiles": [{"widget": "bar", "title": "CI", "props": {"done": 2, "total": 3}}, {"widget": "bogus", "props": {}}],
        "wide": {"widget": "files", "title": "Diff", "props": {"files": []}},
    })
    assert v["puck"]["widget"] == "stat"
    assert len(v["tiles"]) == 1
    assert v["wide"]["widget"] == "files"

    puck = {
        "name": "ws1", "path": str(tmp_path), "project": "org/repo", "state": "quiet",
        "step": "ci", "owner": "me", "agent": {"state": "done", "last": "ok"}, "mr": None,
        "sig": "abc123", "suggest_key": "k1", "advice": "Do X", "action": "Wait",
    }
    src = DashDataSource(
        DASH=tmp_path / "dash",
        snapshot=lambda **kw: {"pucks": [puck]},
        history=lambda n: [],
        git_facts=lambda p: {},
        design=lambda f, **kw: v,
        ask=lambda *a, **kw: "Fix CI\nRun pytest now.",
    )
    page_design.record([puck], source=src)
    pg = page_design.page("ws1", source=src)
    assert pg["layout"] == v
    pg2 = page_design.page("ws1", quick=True, source=src)
    assert "stale" not in pg2

    sg = page_design.suggest("ws1", source=src)
    assert sg["label"] == "Fix CI" and sg["prompt"] == "Run pytest now."
    sg_hit = page_design.suggest("ws1", source=src)
    assert sg_hit["prompt"] == "Run pytest now."


def test_pane_ask_and_run_ops_with_source(tmp_path):
    """dash_rpc.pane_ask and dash_rpc.run_ops honor DashDataSource without monkeypatching dash."""
    from dash_rpc import pane_ask, run_ops

    assert pane_ask.menu(["1. Approve", "2. Deny"]) == [("1", "Approve"), ("2", "Deny")]
    assert pane_ask.clean_batch([{"header": "Q1", "question": "Pick?", "keys": ["1"], "labels": ["Yes"], "text": ""}]) is not None
    assert pane_ask.clean_batch([]) is None
    assert "Q1: Yes." in pane_ask.batch_text([{"header": "Q1", "question": "Pick?", "labels": ["Yes"], "text": ""}])

    src = DashDataSource(waiting_term=lambda name, done_ok=False: "its agent isn't waiting on you any more")
    assert pane_ask.ask_user("ws1", source=src)["error"] == "its agent isn't waiting on you any more"
    assert pane_ask.answer("ws1", "yes", source=src)["error"] == "its agent isn't waiting on you any more"
    assert pane_ask.answer_batch("ws1", [{"header": "Q", "labels": ["A"]}], source=src)["error"] == "its agent isn't waiting on you any more"

    empty_src = DashDataSource(live_agents=dict, _scanned_row_for=lambda **kw: {})
    assert "no workspace" in run_ops.park("missing", True, source=empty_src)["error"]
    assert "no workspace" in run_ops.run("missing", "do it", data_source=empty_src)["error"]
    assert "no workspace" in run_ops.run_fresh("missing", "do it", "wid1", "claude", source=empty_src)["error"]
    assert run_ops.tree_attempt("/tmp/nope", source=empty_src)["ok"] is False

    # Same-host twins: --path disambiguates run() so /b/twin launches in /b/twin, not /a/twin (#1126, #1128)
    twins_src = DashDataSource(
        live_agents=lambda: {
            "wt-a": ({"worktreeId": "wt-a", "displayName": "twin", "path": "/a/twin", "branch": "a"}, {}),
            "wt-b": ({"worktreeId": "wt-b", "displayName": "twin", "path": "/b/twin", "branch": "b"}, {}),
        },
        _active_pane_error=lambda w, ag: w["worktreeId"],
        _scanned_row_for=lambda **kw: {},
    )
    assert run_ops.run("twin", "Fix CI", kind="ci", path="/b/twin", data_source=twins_src)["error"] == "wt-b"
    assert "no workspace" in run_ops.run("twin", "Fix CI", kind="ci", path="/c/twin", data_source=twins_src)["error"]

    with (
        mock.patch.object(dash, "run", return_value={"ok": True}) as run_mock,
        mock.patch.object(dash.sys, "stdin", io.StringIO("Fix CI")),
    ):
        dash._cli_run(["run", "twin", "--path", "/w/o'brien/twin", "--kind", "ci"])
    run_mock.assert_called_once_with("twin", "Fix CI", kind="ci", saved=False, unattended=False, path="/w/o'brien/twin")
    for bad_argv in (["run", "twin", "--path"], ["run", "twin", "--path", ""]):
        with pytest.raises(SystemExit, match="bad --path"):
            dash._cli_run(bad_argv)


def test_trees_snapshot_stream_with_source(tmp_path, monkeypatch):
    """dash_rpc.trees, snapshot, and stream work with DashDataSource injection."""
    from dash_rpc import snapshot as snap_mod, stream as stream_mod, trees as trees_mod

    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    assert trees_mod.listeners("p123\ncnode\nn*:3000\n") == {123: ("node", {3000})}
    assert trees_mod.under([(2, 1), (3, 2), (4, 9)], [1]) == {1, 2, 3}

    # review_feedback stale diff check
    stale_src = DashDataSource(tree_diff=lambda p, m: {"comparison": "head:other"})
    assert trees_mod.review_feedback("/tmp/ws", "note", "head:old", source=stale_src)["stale"] is True

    # snapshot & stream helpers
    item = snap_mod.gl_item({"iid": 1, "source_branch": "feat", "draft": True, "references": {"full": "g/r!1"}, "title": "T", "web_url": "u"}, "mine")
    assert item["ref"] == "g/r!1" and "draft" in item["status"]
    gh = snap_mod.gh_item({"number": 2, "isDraft": False, "repository": {"nameWithOwner": "o/r"}, "title": "P", "url": "u"}, "mine")
    assert gh["ref"] == "o/r#2"
    assert "o/r#2" in snap_mod.forge_line(gh, {"o/r#2": "ws2"}, time.time())

    stripped = stream_mod._stream_snapshot({"pucks": [{"name": "a", "overlaps": [1], "overlap_counts": {"file": 1}}]})
    assert "overlaps" not in stripped["pucks"][0]

    pending: dict = {}
    stream_mod._queue_relay_events(pending, [{"session": "s1", "event": "stop", "ws": "/w"}])
    assert ("s1", "stop") in pending


def test_dash_main_lazy_cli_dispatch(capsys, monkeypatch):
    """dash.main(argv) lazily dispatches CLI commands and respects monkeypatched handlers."""
    monkeypatch.setattr(dash, "snapshot", lambda: {"ts": 1, "pucks": []})
    dash.main(["snapshot"])
    assert json.loads(capsys.readouterr().out) == {"ts": 1, "pucks": []}

    monkeypatch.setattr(dash, "trees_payload", lambda: {"trees": [], "listOk": True})
    dash.main(["trees"])
    assert json.loads(capsys.readouterr().out)["listOk"] is True

    monkeypatch.setattr(dash, "board_json", lambda: {"host": "local", "rows": [], "done": 0})
    dash.main(["board", "--all", "--json"])
    assert json.loads(capsys.readouterr().out)["host"] == "local"

    monkeypatch.setattr(dash, "stats", lambda w: {"window": w, "ok": True})
    dash.main(["stats", "--since", "30d"])
    assert json.loads(capsys.readouterr().out) == {"window": "30d", "ok": True}

    monkeypatch.setattr(dash, "turn", lambda s: {"state": "done", "prob": 1.0})
    dash.main(["turn", "mc-123"])
    assert json.loads(capsys.readouterr().out) == {"session": "mc-123", "state": "done", "prob": 1.0}

    monkeypatch.setattr(dash, "park", lambda n, on: {"ok": True, "goal": "g (parked)"})
    dash.main(["park", "ws1", "on"])
    assert json.loads(capsys.readouterr().out)["ok"] is True

    monkeypatch.setattr(dash, "page", lambda n, fresh, quick, **kw: {"layout": None})
    dash.main(["page", "ws1", "--quick"])
    assert json.loads(capsys.readouterr().out) == {"name": "ws1", "layout": None}

    monkeypatch.setattr(dash, "transcript", lambda n, b: {"entries": [], "more": None})
    dash.main(["transcript", "ws1"])
    assert json.loads(capsys.readouterr().out)["entries"] == []

    monkeypatch.setattr(sys, "stdin", io.StringIO("do stuff"))
    monkeypatch.setattr(dash, "run", lambda n, p, **kw: {"ok": True, "agent": "claude"})
    dash.main(["run", "ws1"])
    assert json.loads(capsys.readouterr().out) == {"name": "ws1", "ok": True, "agent": "claude"}

    monkeypatch.setattr(dash, "suggest", lambda n, **kw: {"label": "Fix", "prompt": "Do it"})
    dash.main(["suggest", "ws1", "--model", "claude-sonnet", "--effort", "low"])
    assert json.loads(capsys.readouterr().out)["label"] == "Fix"

    monkeypatch.setattr(dash, "board", lambda only=None, **kw: "BOARD")
    dash.main(["board"])
    assert capsys.readouterr().out.strip() == "BOARD"

    monkeypatch.setattr(dash, "forge", lambda *a, **kw: "FORGE")
    dash.main(["forge", "--all"])
    assert capsys.readouterr().out.strip() == "FORGE"
    dash.main(["forge", "org/repo"])
    assert capsys.readouterr().out.strip() == "FORGE"

    monkeypatch.setattr(dash, "ask_user", lambda n, **kw: {"name": n, "kind": "prompt", "question": "Q?", "options": []})
    dash.main(["ask", "ws1"])
    assert json.loads(capsys.readouterr().out)["question"] == "Q?"

    monkeypatch.setattr(sys, "stdin", io.StringIO("yes"))
    monkeypatch.setattr(dash, "answer", lambda n, t, **kw: {"ok": True, "via": "text"})
    dash.main(["answer", "ws1"])
    assert json.loads(capsys.readouterr().out)["ok"] is True

    monkeypatch.setattr(dash, "log_extras", lambda n: {"usage": {}, "files": {}})
    dash.main(["logextras", "ws1"])
    assert "usage" in json.loads(capsys.readouterr().out)

    monkeypatch.setattr(sys, "stdin", io.StringIO("hello secret"))
    monkeypatch.setattr(dash, "_ws_path", lambda n: "/tmp/ws1")
    with mock.patch("log_view.redact", return_value=("hello [redacted]", 1)):
        dash.main(["logshare", "ws1", "--req", "7"])
    out = json.loads(capsys.readouterr().out)
    assert out["req"] == 7 and out["removed"] == 1

    monkeypatch.setattr(dash, "steward_op", lambda op, arg: {"ok": True, "steward": True})
    dash.main(["steward", "on", "ws1"])
    assert json.loads(capsys.readouterr().out)["steward"] is True

    monkeypatch.setattr(dash, "fullsend_op", lambda op, arg: {"ok": True, "full_send": True})
    dash.main(["fullsend", "on", "ws1"])
    assert json.loads(capsys.readouterr().out)["full_send"] is True

    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(dash, "usage_reset", lambda p, s, b: {"ok": True})
    dash.main(["usage-reset", "claude", "default"])
    assert json.loads(capsys.readouterr().out)["ok"] is True

    monkeypatch.setattr(dash, "task", lambda op, arg, s: {"ok": True})
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    dash.main(["task", "repos", "-"])
    assert json.loads(capsys.readouterr().out)["ok"] is True

    monkeypatch.setattr(dash, "tree_info", lambda p: {"dirty": 0})
    monkeypatch.setattr(dash, "tree_session", lambda p: {})
    dash.main(["tree", "info", "/tmp/ws1"])
    assert json.loads(capsys.readouterr().out)["dirty"] == 0

    monkeypatch.setattr(sys, "stdin", io.StringIO("on"))
    monkeypatch.setattr(dash, "tree_hold", lambda p, on: {"ok": True, "hold": on})
    dash.main(["tree", "hold", "/tmp/ws1"])
    assert json.loads(capsys.readouterr().out)["hold"] is True

    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))
    monkeypatch.setattr(dash, "tree_cfg", lambda p, body: {"ok": True, "cfg": body})
    dash.main(["tree", "cfg", "/tmp/ws1"])
    assert json.loads(capsys.readouterr().out)["cfg"] == "{}"

    with pytest.raises(SystemExit):
        dash.main(["chief-task", "close", "t-abcd"])
    with pytest.raises(SystemExit):
        dash.main(["unknown-subcommand"])


def test_admin_stats_and_repos_coverage(gl_home):
    """Cover admin.repos, preflight/paused, _repo_main_paths, _repo_names, and stats."""
    import greenlight
    from dash_rpc import admin

    tmp_path = gl_home
    (tmp_path / "last.json").write_text(json.dumps({"rows": [{"project": "org/repo"}]}))
    (tmp_path / "repos.json").write_text(json.dumps([]))
    (tmp_path / "automations.json").write_text(json.dumps({}))
    names = admin._repo_names()
    assert "org/repo" in names.values()

    fake_bench = {
        "spend": {"rows": [{"repo_h": next(iter(names))}]},
        "steps": [{"repo_h": next(iter(names))}],
        "dwell": {"by_repo": [{"repo_h": next(iter(names))}]},
        "hotspots": [{"repo_h": None}],
    }
    with mock.patch("bench.compute", return_value=fake_bench):
        st = admin.stats("7d")
    assert st["window"] == "7d" and st["spend"]["rows"][0]["repo"] == "org/repo"

    assert admin.paused({"questions": ["Q?"], "p_ambiguous": 0.9, "clarity": "low", "provider": "p", "why": "w"})["paused"] is True
    with mock.patch("lifestage.preflight", return_value={"pause": False}) as pf:
        assert admin.preflight("goal", "", {"force": True}) == {"pause": False}
        pf.assert_called_once_with("goal", "", None, True)

    fake_repos = {"repos": [{"id": "/r1", "displayName": "repo", "path": "/r1", "gitRemoteIdentity": {"canonicalKey": "github.com/org/repo"}}]}
    with mock.patch.object(greenlight, "orca", return_value=fake_repos):
        assert admin.repos() == [{"id": "/r1", "name": "repo", "host": "github", "path": "org/repo"}]
        paths = admin._repo_main_paths()
        assert paths["org/repo"] == "/r1" and paths["repo"] == "/r1"


def test_run_ops_fresh_and_attempts_coverage(gl_home):
    """Cover run_ops.run_fresh, _record_fresh_launch, tree_attempt, tree_reset_attempts, _run_trust_result."""
    import greenlight
    from dash_rpc import run_ops

    tmp_path = gl_home
    w = {"worktreeId": "w1", "displayName": "ws1", "path": str(tmp_path), "branch": "feat", "comment": "goal"}
    row = {"id": "w1", "name": "ws1", "card": "ws1", "path": str(tmp_path), "project": "org/repo",
           "next": {"step": "ci", "action": "Fix CI"}, "mr": {"iid": 7, "ref": "!7", "sha": "abc123", "state": "opened"}}
    src = DashDataSource(
        DASH=tmp_path / "dash",
        live_agents=lambda: {"w1": (w, {"state": "done"})},
        _scanned_row_for=lambda **kw: row,
        _active_pane_error=lambda *a, **kw: "",
        _launch_with_login=lambda launch, *a, **kw: ("codex", {"ok": True}, "default"),
    )
    with mock.patch.object(greenlight, "history_file", return_value=tmp_path / "hist.md"), \
            mock.patch.object(greenlight, "is_local", return_value=True):
        out = run_ops.run_fresh("ws1", "Fix it", "w1", "claude", source=src)
    assert out == {"ok": True, "agent": "codex"}

    att = run_ops.tree_attempt(str(tmp_path), json.dumps({"agent": "codex", "source": "basement"}), source=src)
    assert att["ok"] is True
    assert run_ops.tree_reset_attempts(str(tmp_path), source=src) == {"ok": True}

    with mock.patch.object(greenlight, "pinged", return_value=set()), \
            mock.patch("ade_basement.surface_trust_prompt") as surf:
        tr = run_ops._run_trust_result(w, "ws1", "claude", {"waiting": "trust", "asking": {"kind": "trust"}, "terminal": {"session": "mc-1"}})
    assert tr["waiting"] == "trust" and tr["ok"] is False
    surf.assert_called_once()


def test_trees_diff_and_new_coverage(tmp_path, monkeypatch):
    """Cover trees.tree_diff, _untracked_diff, _git_refs_stamp, tree_new, tree_hold."""
    import greenlight
    from dash_rpc import trees as trees_mod

    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "t@t.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "T"], cwd=repo, check=True)
    (repo / "a.txt").write_text("hello\n")
    subprocess.run(["git", "add", "a.txt"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    (repo / "new.txt").write_text("line1\nline2\n")
    (repo / "bin.dat").write_bytes(b"\x00\x01\x02")
    (repo / "empty.txt").write_text("")
    (repo / "link.txt").symlink_to("a.txt")

    d = trees_mod.tree_diff(str(repo), "head")
    assert d["mode"] == "head" and "new.txt" in [f[0] for f in d["files"]]
    assert trees_mod._git_refs_stamp(str(repo)) != ()

    # tree_new validation + paused preflight + happy path
    assert "error" in trees_mod.tree_new(str(repo), {"name": "../bad"})
    paused_src = DashDataSource(preflight=lambda g, c, o: {"pause": True, "questions": ["Which?"]})
    assert trees_mod.tree_new(str(repo), {"name": "feat", "goal": "do x", "agent": True}, source=paused_src)["paused"] is True

    calls = []
    def fake_call(*args):
        calls.append(args)
        if args[:2] == ("worktree", "create"):
            return {"worktree": {"path": str(tmp_path / "wt-feat"), "worktreeId": "w-new"}}
        return {"worktrees": []}

    new_src = DashDataSource(
        tree=lambda p, every=False: (fake_call, {"repoId": str(repo), "path": str(repo)}, [{"repoId": str(repo), "path": str(repo)}]) if every else (fake_call, {"repoId": str(repo), "path": str(repo)}),
        main_of=lambda p: str(repo),
        repo_cfg=lambda p: {},
        preflight=lambda g, c, o: {"pause": False, "brief": "", "record": {}},
        _launch_with_login=lambda launch, *a, **kw: ("claude", {"terminal": {"session": "mc-new"}}, "default"),
    )
    with mock.patch("lifestage.save"), mock.patch.object(greenlight, "is_local", return_value=True):
        res = trees_mod.tree_new(str(repo), {"name": "feat", "goal": "ship it", "agent": True}, source=new_src)
    assert res["ok"] is True and res["session"] == "mc-new"

    hold_src = DashDataSource(
        tree=lambda p: (fake_call, {"comment": "ship it"}),
        tree_goal=lambda p, g: {"ok": True},
    )
    assert trees_mod.tree_hold(str(repo), True, source=hold_src)["hold"] is True
    assert trees_mod.tree_hold(str(repo), False, source=DashDataSource(tree=lambda p: (fake_call, {"comment": "ship it (hold)"}), tree_goal=lambda p, g: {"ok": True}))["hold"] is False


def test_trees_payload_honors_source_and_dash_monkeypatch(monkeypatch):
    """trees_payload propagates explicit DashDataSource (including worker threads) and honors dash monkeypatches."""
    from dash_rpc import snapshot as snap_mod, trees as trees_mod

    called = {"repo_hosts": 0, "scan_facts": 0, "load_last": 0}

    def fake_rh(ts):
        called["repo_hosts"] += 1
        return {"/tmp/repo": "github.com"}

    def fake_sf():
        called["scan_facts"] += 1
        return {"ts": 123, "scanned": 120}

    src = DashDataSource(
        trees=lambda failed, listings=None, **kw: [{"path": "/tmp/w1", "agent": "idle"}],
        add_resume=lambda ts, ags, **kw: True,
        basement_panes=lambda *a: {},
        pane_events=list,
        usage_now=list,
        host_metrics_now=lambda: None,
        repo_hosts=fake_rh,
        scan_facts=fake_sf,
    )
    # 1. board=None branch (ThreadPoolExecutor workers + scan_facts)
    out = trees_mod.trees_payload(source=src)
    assert out["repoHosts"] == {"/tmp/repo": "github.com"}
    assert out["scanned"] == 120
    assert called["repo_hosts"] == 1 and called["scan_facts"] == 1

    # 2. board+frame branch
    frame = snap_mod.DisplayFrame(source=src)
    frame.pane_states = {}
    out2 = trees_mod.trees_payload(frame=frame, board={"usage": [], "ts": 200, "scanned": 199}, source=src)
    assert out2["repoHosts"] == {"/tmp/repo": "github.com"}
    assert out2["scanned"] == 199
    assert called["repo_hosts"] == 2

    # 3. Worker-thread ContextVar propagation when repo_hosts/scan_facts are NOT overridden directly
    import threading

    from dash_rpc import source as src_mod

    main_tid = threading.get_ident()
    worker_seen: dict[str, object] = {}

    def fake_load_last(copy_data=True):
        called["load_last"] += 1
        return {"ts": 777, "rows": []}

    def fake_repo_paths(rows=None):
        worker_seen["tid"] = threading.get_ident()
        worker_seen["src"] = src_mod.current_source()
        return {"org/ctx-only": "/tmp/ctx"}

    nested_src = DashDataSource(
        trees=lambda failed, listings=None, **kw: [],
        add_resume=lambda ts, ags, **kw: True,
        basement_panes=lambda *a: {},
        pane_events=list,
        usage_now=list,
        host_metrics_now=lambda: None,
        _load_last_json=fake_load_last,
        _repo_main_paths=fake_repo_paths,
        scan_error=lambda scanned, started=None: None,
    )
    out3 = trees_mod.trees_payload(source=nested_src)
    assert out3["scanned"] == 777 and called["load_last"] >= 1
    assert "org/ctx-only" in out3["repoHosts"]
    assert worker_seen["tid"] != main_tid
    assert worker_seen["src"] is nested_src

    # 4. Legacy monkeypatch.setattr(dash, "repo_hosts" / "scan_facts", ...)
    monkeypatch.setattr(dash, "repo_hosts", lambda ts: {"legacy": "ok"})
    monkeypatch.setattr(dash, "scan_facts", lambda: {"ts": 50, "scanned": 42})
    base_src = DashDataSource(
        trees=lambda failed, listings=None, **kw: [],
        add_resume=lambda ts, ags, **kw: True,
        basement_panes=lambda *a: {},
        pane_events=list,
        usage_now=list,
        host_metrics_now=lambda: None,
    )
    out4 = trees_mod.trees_payload(source=base_src)
    assert out4["repoHosts"] == {"legacy": "ok"} and out4["scanned"] == 42


def test_trees_mark_worktrees_no_scan_can_track():
    """No GitHub or GitLab remote and no goal: the board says so instead of only being empty."""
    from dash_rpc import trees as trees_mod

    w = {"repoId": "r", "branch": "refs/heads/feat", "comment": "", "projectId": None}
    bases = {"r": "main"}
    assert trees_mod._unscannable(w, bases)
    for kept in ({"comment": "fix it"}, {"projectId": "github:o/r"}, {"branch": "refs/heads/main"}, {"branch": ""}, {"isMainWorktree": True}):
        assert not trees_mod._unscannable({**w, **kept}, bases), kept


def test_sidebar_project_probes_leave_scan_routing_alone(monkeypatch, gl_home):
    import greenlight
    from dash_rpc import trees as trees_mod

    monkeypatch.setattr(greenlight, "PROJECT_HOST", {"o/r": "first.test"})
    monkeypatch.setattr(greenlight, "CONFIG", {"forges": {"second.test": "gitlab"}})
    monkeypatch.setattr(greenlight.ade_common, "SSH_HOST_ALIASES", {"alias": "second.test"})
    row = {"repoId": "r", "branch": "refs/heads/feat", "path": "/work/feat", "displayName": "feat", "repo": "r"}
    source = DashDataSource(_load_last_json=lambda **kw: {"rows": []}, mark_external=lambda rows: None)
    for project in ("github:o/r", "git:github.com/o/r", "git:second.test/o/r", "git:ALIAS/o/r", "git:unknown.test/o/r"):
        item, = trees_mod.trees(listings={"native": [row | {"projectId": project}]}, source=source)
        assert item.get("noforge") is (True if project == "git:unknown.test/o/r" else None)
        assert greenlight.PROJECT_HOST == {"o/r": "first.test"}

    assert greenlight.forge_project("git:ALIAS/o/r") == ("gitlab", "o/r")
    assert greenlight.PROJECT_HOST == {"o/r": "second.test"}
    assert greenlight.forge_project("github:o/r") == ("github", "o/r")
    assert greenlight.PROJECT_HOST == {"o/r": ""}


def test_stream_and_trees_propagate_explicit_source(capsys):
    """_stream/_stream_tick/_frame and trees() propagate explicit DashDataSource without live state fallback."""
    from dash_rpc import source as src_mod, stream as stream_mod, trees as trees_mod

    # 1. trees() builds DisplayFrame with explicit source
    load_hits = []
    trees_src = DashDataSource(
        _load_last_json=lambda copy_data=True: (load_hits.append(1) or {"ts": 1, "rows": []}),
        autorun=dict,
        workspace_chain=lambda: [("claude", None, None)],
        mark_external=lambda out: None,
    )
    assert trees_mod.trees([], {"native": []}, source=trees_src) == []
    assert load_hits == [1]

    # 2. _stream_tick and _stream propagate explicit source to default _frame
    snap_hits = []
    rec_hits = []
    st = stream_mod._stream_state()
    stream_src = DashDataSource(
        snapshot=lambda **kw: (snap_hits.append(1) or {"ts": 10, "pucks": [{"name": "w1"}]}),
        record=lambda pucks: rec_hits.append(pucks),
    )
    assert stream_mod._stream_tick(False, False, st, {}, {}, source=stream_src) is True
    assert snap_hits == [1] and rec_hits == [[{"name": "w1"}]]
    emitted = json.loads(capsys.readouterr().out.strip())
    assert emitted["ts"] == 10 and emitted["pucks"] == [{"name": "w1"}]

    # 3. _stream calls _stream_tick and _nap with bound source and clears dash.__dict__ via sync_dash_attr
    nap_calls = []

    def stop_nap(_every):
        nap_calls.append(src_mod.current_source())
        raise KeyboardInterrupt

    full_stream_src = stream_src.with_overrides(_nap=stop_nap)
    with pytest.raises(KeyboardInterrupt):
        stream_mod._stream(1.0, with_trees=False, source=full_stream_src)
    assert snap_hits == [1, 1] and nap_calls == [full_stream_src]
    assert "_POKE_FD" not in dash.__dict__ and "_RELAY_SOCK" not in dash.__dict__

    # 4. _frame(with_trees=True) propagates explicit source to live_agents, snapshot, and trees_payload
    tree_frame_src = DashDataSource(
        live_agents=lambda **kw: {"wt1": ({"path": "/tmp/w1"}, {"state": "idle"})},
        snapshot=lambda **kw: {"ts": 20, "pucks": [], "usage": []},
        trees_payload=lambda listings, at, **kw: {"trees": listings["native"], "listedAt": at},
    )
    with_trees_out = stream_mod._frame(True, source=tree_frame_src)
    assert with_trees_out["basement"]["trees"] == [{"path": "/tmp/w1"}]

    # 5. bind_source merges over an outer use_source instead of hiding its hooks
    outer = DashDataSource(snapshot=lambda **kw: {"ts": 30, "pucks": []})
    inner = DashDataSource(oops=lambda *_a: None)
    with src_mod.use_source(outer):
        assert stream_mod._frame(False, source=inner)["ts"] == 30


def test_trees_payload_shares_single_display_frame_and_pane_states(monkeypatch):
    """trees_payload() creates ONE DisplayFrame and reuses frame.pane_states across trees(), add_resume(), and panes."""
    from dash_rpc import trees as trees_mod

    frames_created = []

    class FakeFrame:
        def __init__(self, *, source=None):
            self.scan = {"ts": 1, "rows": []}
            self.cards = mock.Mock(keyed=lambda rows: rows)
            self.checklists: dict = {}
            self.remotes: dict = {}
            self.blocks = None
            self.auto: dict = {}
            self.bases = None
            self.listed_panes = [{"handle": "%1", "session": "mc-1", "cwd": "/w/a", "title": "✳ Done", "cmd": "claude"}]
            self.pane_states = {"mc-1": {"state": "done", "title": "✳ Done"}}
            self.tmux = (self.listed_panes, lambda _t: "done", True)
            self.cleanup_skipped: dict = {}
            self.local_work: dict = {}
            self.suggestions: dict = {}
            self.previous: dict = {}
            self.has_suggestions = False
            frames_created.append(self)

    monkeypatch.setattr(trees_mod, "_default_display_frame", lambda source=None: FakeFrame(source=source))
    monkeypatch.setattr(trees_mod, "_native_worktrees", lambda failed=None, frame=None: [])
    import importlib

    ab = importlib.import_module("ade_basement")
    monkeypatch.setattr(ab, "pane_states", lambda *a: (_ for _ in ()).throw(AssertionError("should reuse frame.pane_states")))

    src = DashDataSource(
        repo_hosts=lambda _ts: {},
        usage_now=list,
        host_metrics_now=lambda: None,
        scan_facts=lambda: {"ts": 10, "scanned": 9},
        pane_events=list,
        workspace_chain=lambda: [("claude", None, None)],
        mark_external=lambda _out: None,
    )
    out = trees_mod.trees_payload(source=src)
    assert len(frames_created) == 1, "trees_payload must instantiate exactly one DisplayFrame"
    assert out["panes"] == {"mc-1": {"state": "done", "title": "✳ Done"}}


def test_tree_info_parallel_git_status_and_shared_ps_tmux_snapshot(tmp_path, monkeypatch):
    """tree_info() shares one ps+tmux snapshot between ports() and outside_agent() inside snapshot_scope()."""
    import external
    import subprocess
    from dash_rpc import trees as trees_mod

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@e.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "a.txt").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    (repo / "dirty.txt").write_text("x\n")

    ps_reads = []
    tmux_reads = []
    monkeypatch.setattr(external, "_read_ps_snapshot", lambda mac: ps_reads.append(1) or {"at": 1.0, "procs": {}, "kids": {}, "pairs": [(100, 1)]})
    monkeypatch.setattr(external, "_tmux_roots", lambda: tmux_reads.append(1) or {100: str(repo)})
    monkeypatch.setattr(external, "_cwds_mac", lambda pids: {})
    external.clear_ps_cache()

    orig_run = subprocess.run

    def fake_run(cmd, *a, **kw):
        if cmd and cmd[0] == "lsof":
            return subprocess.CompletedProcess(cmd, 0, stdout="p100\ncnode\nn*:5173\n", stderr="")
        return orig_run(cmd, *a, **kw)

    monkeypatch.setattr(trees_mod.subprocess, "run", fake_run)
    info = trees_mod.tree_info(str(repo))
    assert info["dirty"] == 1 and info["ports"] == [5173] and info["outside"] is None
    assert len(tmux_reads) == 1 and len(ps_reads) == 1, f"expected 1 shared snapshot, got tmux={len(tmux_reads)} ps={len(ps_reads)}"


def test_turn_normalizes_volatile_terminal_noise_for_decide_cache(tmp_path, monkeypatch):
    """normalize_turn_lines collapses spinner/timer/token noise for decide-cache.json without collapsing state transitions."""
    import ade_common
    import decide
    import term_bridge
    from dash_rpc import turn as turn_mod

    s1 = [
        "● Done fixing the build.",
        "✻ Churned for 12s · done 12:52 PM · 1,234 tokens · ↑ 1.2k ↓ 450 · $0.042",
        "─" * 40,
        "❯ \x1b[2mtype a follow-up\x1b[0m",
        "─" * 40,
        "  [Opus 5.5] 42.1k/200k · 136.3 tok/s",
    ]
    s2 = [
        "● Done fixing the build.",
        "✻ Churned for 1m 23s · done 12:53 PM · 1.8k tokens · ↑ 1.9k ↓ 920 · $0.089",
        "─" * 40,
        "❯ \x1b[2mtype a follow-up\x1b[0m",
        "─" * 40,
        "  [Opus 5.5] 58.0k/200k · 142.0 tok/s",
    ]
    n1 = turn_mod.normalize_turn_lines(s1)
    n2 = turn_mod.normalize_turn_lines(s2)
    assert n1 == n2, (n1, n2)
    assert "\x1b[2m" in n1[3], "ANSI dim codes must stay intact for ghost-text stripping"

    # Meaningful state transitions are preserved: working, waiting_for_user, rate_limited, logged_out
    assert ade_common.screen_state(turn_mod.normalize_turn_lines(["⠹ Working… (14s • esc to interrupt)", "❯ "]))["state"] == "working"
    assert ade_common.screen_state(turn_mod.normalize_turn_lines(["Pick one:", "❯ 1. Yes", "  2. No"]))["state"] == "waiting_for_user"
    assert ade_common.screen_state(turn_mod.normalize_turn_lines(["⚠ 5h limit: 0% left", "❯ "]))["state"] == "rate_limited"
    assert ade_common.screen_state(turn_mod.normalize_turn_lines(["API Error: 401 OAuth access token has been revoked", "❯ "]))["state"] == "logged_out"

    # End-to-end decide-cache.json hit across volatile variations
    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    decide_calls = []

    def fake_choice(state, question, options, context=""):
        k = decide._cache_key("haiku", {"haiku_model": "m", "anthropic_url": "u"}, state, [question])
        hit = decide._cache_get(k)
        if hit is not None:
            return hit
        decide_calls.append(state)
        ans = {"choice": "finished", "confidence": 0.95, "probs": {"finished": 0.95}, "provider": "haiku"}
        decide._cache_put(k, ans)
        return ans

    monkeypatch.setattr(decide, "choice", fake_choice)
    screens = iter(["\n".join(s1), "\n".join(s2)])
    src = DashDataSource(
        tmux=lambda *a: next(screens) if a[0] == "capture-pane" else "✳ Done\tclaude",
    )
    r1 = turn_mod.turn("mc-abc", source=src)
    r2 = turn_mod.turn("mc-abc", source=src)
    assert r1["state"] == "finished" and r2["state"] == "finished"
    assert len(decide_calls) == 1, "second screen with only timer/token drift must hit decide-cache.json"

    # TermBridge._run_turn delegates directly without requiring dash when not loaded
    with mock.patch.object(turn_mod, "turn", return_value={"state": "finished", "prob": 0.9}):
        saved_dash = sys.modules.pop("dash", None)
        try:
            res = term_bridge.TermBridge._run_turn("mc-abc")
            assert res == {"session": "mc-abc", "state": "finished", "prob": 0.9}
            assert "dash" not in sys.modules
        finally:
            if saved_dash is not None:
                sys.modules["dash"] = saved_dash


def test_folder_with_spaces_reaches_the_tree_commands(monkeypatch, capsys):
    for good in ("/v/My Projects/cool app.feat-a", "/v/Dropbox (Personal)/com~apple~CloudDocs/a, b", "/w/app.fix-#123-a=b-50%"):
        assert dash.TREE_PATH_RE.match(good) and dash.NAME_RE.match(Path(good).name)
    for bad in ('"', "$", "`", ";", "|", "\\", "\t", "\n", "*", "<"):
        assert not dash.TREE_PATH_RE.match(f"/w/a{bad}b") and not dash.NAME_RE.match(f"a{bad}b"), bad
        assert not dash.TREE_PATH_RE.match(f"/w/a{bad}") and not dash.NAME_RE.match(f"a{bad}"), bad
    for ws_bad in ("'", "&"):
        assert not dash.NAME_RE.match(f"a{ws_bad}b") and not dash.NAME_RE.match(f"a{ws_bad}"), ws_bad
    monkeypatch.setattr(dash, "tree_info", lambda p: {"asked": p})
    monkeypatch.setattr(dash, "tree_session", lambda p: {})
    dash.main(["tree", "info", "/w/my folder/app"])
    assert json.loads(capsys.readouterr().out)["asked"] == "/w/my folder/app"


def test_tree_path_accepts_nfd_accents_and_posix_specials_and_rejects_traversal(monkeypatch, capsys):
    monkeypatch.setattr(dash, "tree_info", lambda p: {"asked": p})
    monkeypatch.setattr(dash, "tree_session", lambda p: {})
    good_paths = (
        "/srv/gl/cafe\u0301/repo",           # macOS NFD combining acute accent (Mn)
        "/srv/gl/dev\u093e/repo",            # non-Latin combining mark (Mc)
        "/srv/gl/Alice's Projects/repo",     # apostrophe
        "/srv/gl/R&D/repo",                  # ampersand
        "/srv/gl/[team]/repo",               # brackets
        "/srv/gl/v1..v2/repo",               # double-dot inside segment
        "/srv/gl/..hidden/repo",             # leading double-dot inside segment
        "/x&\u0301/repo",                    # combining mark after punctuation
        "/x/\u0301abc",                      # combining mark after slash
        "/R&D\u00b2/app",                    # Unicode No (superscript 2)
        "/R&D\u203flab/app",                 # Unicode Pc (undertie connector)
    )
    for p in good_paths:
        dash.main(["tree", "info", p])
        assert json.loads(capsys.readouterr().out)["asked"] == p, p

    bad_paths = (
        "/tmp/../etc",
        "/tmp/../\u0301etc",
        "../foo",
        "/tmp/..",
        "/..",
        "..",
        "-foo",
        "--help",
        "",
        "/",
        "relative/path",
        "/tmp/a\x00b",
        "/tmp/a\nb",
        "/tmp/a\rb",
        "/tmp/a\x1fb",
        "/tmp/a\x7fb",
        "/tmp/a\tb",
        "/tmp/a;b",
        "/tmp/a$b",
        "/tmp/a`b",
        "/tmp/a|b",
        '/tmp/a"b',
        "/tmp/a\\b",
        "/tmp/a*b",
        "/tmp/a<b",
        "/" + "a" * 301,
    )
    for p in bad_paths:
        with pytest.raises(SystemExit):
            dash.main(["tree", "info", p])


@pytest.mark.parametrize("text", ['{"ts": 1, ', "null", "[1]", '"x"', "{}", "\x00\x00"])
def test_a_damaged_last_scan_reads_as_no_scan_yet(text, tmp_path, monkeypatch):
    import ade_basement
    import greenlight
    from dash_rpc import source

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    (tmp_path / "last.json").write_text(text)
    with pytest.raises(FileNotFoundError):  # snapshot's "a new install" path, not a traceback until the next scan
        source._load_last_json()

    (tmp_path / "repos.json").write_text(text)
    monkeypatch.setattr(ade_basement, "_repos", lambda: tmp_path / "repos.json")
    assert ade_basement.saved() == []


def test_tree_new_replies_name_their_branch(monkeypatch, capsys):
    """Two New workspace requests for one repo can be on their way at once: each reply, an error too, says which it is."""
    def new(path, o):
        if o["name"] == "bad":
            raise ValueError("no room")
        return {"paused": True, "questions": []}

    monkeypatch.setattr(dash, "tree_new", new, raising=False)
    for name in ("feat", "bad"):
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"name": name})))
        dash._cli_tree(["tree", "new", "/v/widgets"])
        out = json.loads(capsys.readouterr().out)
        assert (out["op"], out["path"], out["name"]) == ("new", "/v/widgets", name)
    assert out["error"] == "no room"


def test_a_failed_usage_read_keeps_the_last_meters(monkeypatch):
    import usage
    from dash_rpc import snapshot as snap_mod

    monkeypatch.setattr(snap_mod, "_last_usage", [])
    monkeypatch.setattr(usage, "current", lambda since=0: [{"id": "claude"}])
    src = DashDataSource(oops=lambda *a: None)
    assert snap_mod.usage_now(source=src) == [{"id": "claude"}]

    def broken(since=0):
        raise OSError("no")

    monkeypatch.setattr(usage, "current", broken)
    assert snap_mod.usage_now(source=src) == [{"id": "claude"}]


def test_usage_now_runs_nonblocking(monkeypatch):
    import usage
    from dash_rpc import snapshot as snap_mod

    seen: list[object] = []

    def fake_current(since=0):
        seen.append(usage._NONBLOCKING.get())
        return [{"id": "claude"}]

    monkeypatch.setattr(snap_mod, "_last_usage", [])
    monkeypatch.setattr(usage, "current", fake_current)
    src = DashDataSource(oops=lambda *a: None)
    assert snap_mod.usage_now(source=src) == [{"id": "claude"}]
    assert seen and bool(seen[0]), f"usage_now should call usage.current inside usage.nonblocking(), got {seen!r}"


def test_cli_snapshot_and_trees_use_detached_nonblocking(monkeypatch, capsys):
    import usage

    seen: dict[str, object] = {}

    def fake_snapshot():
        seen["snapshot"] = usage._NONBLOCKING.get()
        return {"ts": 1, "pucks": [], "trees": [], "usage": []}

    def fake_trees():
        seen["trees"] = usage._NONBLOCKING.get()
        return {"trees": [], "usage": []}

    monkeypatch.setattr(dash, "snapshot", fake_snapshot)
    monkeypatch.setattr(dash, "trees_payload", fake_trees)
    assert dash._cli_core(["snapshot"]) is True
    assert json.loads(capsys.readouterr().out)["ts"] == 1
    assert dash._cli_core(["trees"]) is True
    assert json.loads(capsys.readouterr().out)["trees"] == []
    assert seen == {"snapshot": "detached", "trees": "detached"}


def test_tree_diff_names_non_ascii_files_as_they_are(tmp_path):
    from dash_rpc import trees as trees_mod

    git = lambda *a: subprocess.run(["git", "-C", str(tmp_path), *a], capture_output=True, check=True)
    git("init", "-q")
    git("-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "--allow-empty", "-m", "x")
    (tmp_path / "café.txt").write_text("hi\n")
    git("add", ".")
    d = trees_mod.tree_diff(str(tmp_path), "head")
    assert d["files"] == [["café.txt", "1", "0"]] and "b/café.txt" in d["patch"]


def _git_run(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True).stdout.strip()


def _init_committed_repo(path: Path, branch: str = "main") -> None:
    path.mkdir(parents=True, exist_ok=True)
    _git_run(path, "init", "-q", "-b", branch)
    (path / "base.txt").write_text("base\n")
    _git_run(path, "add", "base.txt")
    _git_run(path, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "init")


def test_tree_diff_branch_local_bare_and_non_origin_remotes(tmp_path):
    """board-6: tree_diff(mode='branch') resolves local main, bare-clone worktrees, and non-origin remotes."""
    from dash_rpc import trees as trees_mod

    # 1. Local-only repo (no remote): feature branch off main works; sitting on main itself still errors.
    local = tmp_path / "local"
    _init_committed_repo(local, "main")
    assert "error" in trees_mod.tree_diff(str(local), "branch")
    _git_run(local, "checkout", "-q", "-b", "feat-local")
    (local / "local.txt").write_text("hello\n")
    _git_run(local, "add", "local.txt")
    _git_run(local, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "feat")
    d_local = trees_mod.tree_diff(str(local), "branch")
    assert "error" not in d_local, d_local
    assert d_local["base"] == "main"
    assert d_local["files"] == [["local.txt", "1", "0"]]

    # 2. Bare clone + linked worktree off main: worktree diffs against main; bare clone reports bare error.
    src = tmp_path / "src"
    _init_committed_repo(src, "main")
    bare = tmp_path / "myrepo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True, capture_output=True)
    wt = tmp_path / "feat-bare"
    _git_run(bare, "worktree", "add", "-q", "-b", "feat-bare", str(wt), "main")
    (wt / "bare.txt").write_text("work\n")
    _git_run(wt, "add", "bare.txt")
    _git_run(wt, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "bare feat")
    d_wt = trees_mod.tree_diff(str(wt), "branch")
    assert "error" not in d_wt, d_wt
    assert d_wt["base"] == "main"
    assert d_wt["files"] == [["bare.txt", "1", "0"]]
    d_bare = trees_mod.tree_diff(str(bare), "branch")
    assert "open one of its worktrees" in d_bare.get("error", ""), d_bare

    # 3. Non-origin remote (`git clone -o upstream` and custom remote `corp`): branch diff resolves remote default.
    for remote_name in ("upstream", "corp"):
        clone = tmp_path / f"clone-{remote_name}"
        subprocess.run(["git", "clone", "-q", "-o", remote_name, str(src), str(clone)], check=True, capture_output=True)
        _git_run(clone, "checkout", "-q", "-b", f"feat-{remote_name}")
        (clone / f"{remote_name}.txt").write_text("remote\n")
        _git_run(clone, "add", f"{remote_name}.txt")
        _git_run(clone, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "remote feat")
        d_rem = trees_mod.tree_diff(str(clone), "branch")
        assert "error" not in d_rem, d_rem
        assert d_rem["base"] == "main"
        assert d_rem["files"] == [[f"{remote_name}.txt", "1", "0"]]


def test_tree_info_and_tree_cfg_handle_bare_clone(tmp_path):
    """board-8: bare clones return structured info in tree_info and refuse writes in tree_cfg."""
    from dash_rpc import trees as trees_mod

    src = tmp_path / "src"
    _init_committed_repo(src, "main")
    bare = tmp_path / "myrepo.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(src), str(bare)], check=True, capture_output=True)

    src_hooks = DashDataSource(
        tree=lambda _p: (None, {"isMainWorktree": True}),
        outside_agent=lambda _p: None,
        repo_cfg=lambda _p: None,
        main_of=lambda _p: None,
    )
    info = trees_mod.tree_info(str(bare), source=src_hooks)
    assert "error" not in info, info
    assert info["bare"] is True
    assert info["dirty"] == 0 and info["unpushed"] == 0 and info["untracked"] == 0
    assert info["files"] == [] and info["commits"] == []
    assert info["added"] == 0 and info["removed"] == 0
    assert isinstance(info["commit"], int) and info["commit"] > 0

    cfg_res = trees_mod.tree_cfg(str(bare), json.dumps({"auto_merge": True}), source=src_hooks)
    assert "error" in cfg_res and "bare" in cfg_res["error"].lower(), cfg_res
    assert not (bare / ".greenlight.json").exists()
    assert not (bare / ".greenlight").exists()


def test_damaged_last_json_rows_and_shapes_do_not_crash_snapshot_or_board(tmp_path, monkeypatch):
    """board-11: damaged last.json rows (non-dict, partial dict) and bad top-level shapes never raise TypeError."""
    import greenlight
    from dash_rpc import snapshot as snap_mod
    from dash_rpc import source as src_mod
    from dash_rpc import trees as trees_mod

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    src_mod.clear_caches()

    valid_row = {
        "id": "w-good",
        "name": "good",
        "path": "/srv/w/good",
        "project": "acme/widgets",
        "goal": "ship",
        "mr": None,
        "next": {"step": "freeform", "owner": "me", "action": "keep going"},
        "agent": {"state": "idle", "type": None, "last": ""},
    }
    live_good = (
        {"worktreeId": "w-good", "displayName": "good", "path": "/srv/w/good", "repo": "widgets", "branch": "feat"},
        {"state": "idle"},
    )
    live_partial = (
        {"worktreeId": "w-partial", "displayName": "partial", "path": "/srv/w/partial", "repo": "widgets", "branch": "feat2"},
        {"state": "idle"},
    )
    live_bad_card = (
        {"worktreeId": "w-bad-card", "displayName": "bad-card", "path": "/srv/w/bad-card", "repo": "widgets", "branch": "feat3"},
        {"state": "idle"},
    )

    last_file = tmp_path / "last.json"
    last_file.write_text(json.dumps({
        "ts": 1700,
        "rows": [
            123,
            None,
            {"id": 5, "name": None},
            {"id": 5, "name": "int-id"},
            {"id": ["bad"], "name": "list-id"},
            {"id": True, "name": "bool-id"},
            {"id": "w-bad-card", "name": "bad-card", "card": ["bad"]},
            {"id": "w-partial", "name": None},
            valid_row,
        ],
    }))
    src_mod.clear_caches()

    hooks = DashDataSource(
        live_agents=lambda **kw: {"w-good": live_good, "w-partial": live_partial, "w-bad-card": live_bad_card},
        usage_now=lambda since=0: [],
        host_metrics_now=lambda: None,
        add_resume=lambda *a, **kw: True,
        add_sessions=lambda *a, **kw: None,
        scan_error=lambda *a, **kw: None,
    )
    snap = snap_mod.snapshot(source=hooks)
    assert sorted(p["name"] for p in snap["pucks"]) == ["bad-card", "good", "partial"]
    live_board_rows = snap_mod._read_board_rows(source=hooks)[0]
    assert {r["name"]: isinstance(r.get("card"), str) and bool(r["card"]) for r in live_board_rows} == {
        "bad-card": True, "good": True, "partial": True,
    }

    empty_hooks = hooks.with_overrides(live_agents=lambda **kw: {})
    snap_empty = snap_mod.snapshot(source=empty_hooks)
    assert snap_empty["pucks"] == []

    # board() with live listing and with scan-only fallback (live_agents raising)
    board_live = snap_mod.board(source=hooks)
    assert "good" in board_live and "partial" in board_live and "bad-card" in board_live
    scan_only_hooks = hooks.with_overrides(live_agents=lambda **kw: (_ for _ in ()).throw(RuntimeError("no ADE")))
    board_scan = snap_mod.board(source=scan_only_hooks)
    assert "good" in board_scan

    bj = snap_mod.board_json(source=scan_only_hooks)
    assert [r["name"] for r in bj["rows"]] == ["good"]

    # Other last.json readers in dash_rpc tolerate damaged rows
    assert src_mod._scanned_row_for(path="/srv/w/good")["name"] == "good"
    assert snap_mod.window_scope_projects({"paths": ["/srv/w/good"], "repos": []}) is not None
    assert "error" in trees_mod.tree_ready("/srv/w/missing")

    # Missing or non-numeric scan timestamps fall back to 0 in snapshot()
    for ts_payload in ({}, {"ts": "bad"}, {"ts": True}):
        last_file.write_text(json.dumps({**ts_payload, "rows": []}))
        src_mod.clear_caches()
        assert snap_mod.snapshot(source=empty_hooks)["scanned"] == 0

    # Bad top-level shapes: '[]' and '{"ts": 1700, "rows": null}'
    for bad_payload in ("[]", '{"ts": 1700, "rows": null}'):
        last_file.write_text(bad_payload)
        src_mod.clear_caches()
        assert snap_mod.snapshot(source=empty_hooks)["pucks"] == []
        assert snap_mod.board_json(source=scan_only_hooks)["rows"] == []
        assert src_mod._scanned_row_for(path="/srv/w/good") == {}
        assert snap_mod.window_scope_projects({"paths": ["/srv/w/good"], "repos": []}) is not None
        with pytest.raises(FileNotFoundError):
            snap_mod.board(source=empty_hooks)
        monkeypatch.setattr(dash, "board", lambda **kw: snap_mod.board(source=empty_hooks, **kw))
        with pytest.raises(SystemExit) as exc:
            dash._cli_board_or_forge(["board"])
        assert "no scan yet" in str(exc.value)


def test_branch_base_prefers_non_origin_target_and_ignores_non_string_target(tmp_path, monkeypatch):
    """MR target on a non-origin remote beats origin/main; non-string target_branch in last.json does not crash."""
    import greenlight
    from dash_rpc import source as src_mod
    from dash_rpc import trees as trees_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(greenlight, "STATE", state_dir)
    src_mod.clear_caches()

    # Repo with origin/main, corp/release (sorts before upstream), and upstream/release; MR targets release.
    origin_src = tmp_path / "origin-src"
    _init_committed_repo(origin_src, "main")
    corp_src = tmp_path / "corp-src"
    subprocess.run(["git", "clone", "-q", str(origin_src), str(corp_src)], check=True, capture_output=True)
    _git_run(corp_src, "checkout", "-q", "-b", "release")
    (corp_src / "corp-only.txt").write_text("corp\n")
    _git_run(corp_src, "add", "corp-only.txt")
    _git_run(corp_src, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "corp rel")

    upstream_src = tmp_path / "upstream-src"
    subprocess.run(["git", "clone", "-q", str(origin_src), str(upstream_src)], check=True, capture_output=True)
    _git_run(upstream_src, "checkout", "-q", "-b", "release")
    (upstream_src / "rel.txt").write_text("release\n")
    _git_run(upstream_src, "add", "rel.txt")
    _git_run(upstream_src, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "rel")

    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(origin_src), str(work)], check=True, capture_output=True)
    _git_run(work, "remote", "add", "corp", str(corp_src))
    _git_run(work, "remote", "add", "upstream", str(upstream_src))
    _git_run(work, "fetch", "-q", "corp")
    _git_run(work, "fetch", "-q", "upstream")
    _git_run(work, "checkout", "-q", "-b", "feat-rel", "upstream/release")
    (work / "feat.txt").write_text("feat\n")
    _git_run(work, "add", "feat.txt")
    _git_run(work, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "feat")

    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [{"id": "w-rel", "name": "work", "path": str(work), "mr": {"target_branch": "release"}}],
    }))
    d_rel = trees_mod.tree_diff(str(work), "branch")
    assert "error" not in d_rel, d_rel
    assert d_rel["base"] == "release"
    assert d_rel["files"] == [["feat.txt", "1", "0"]]

    # Local-only repo with non-string target_branch (list/int) in last.json falls back cleanly to local main.
    local = tmp_path / "local-bad-target"
    _init_committed_repo(local, "main")
    _git_run(local, "checkout", "-q", "-b", "feat-bad-target")
    (local / "local.txt").write_text("ok\n")
    _git_run(local, "add", "local.txt")
    _git_run(local, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "feat")
    for bad_target in (["main"], 123):
        (state_dir / "last.json").write_text(json.dumps({
            "ts": 1700,
            "rows": [{"id": "w-loc", "name": "local", "path": str(local), "mr": {"target_branch": bad_target}}],
        }))
        d_loc = trees_mod.tree_diff(str(local), "branch")
        assert "error" not in d_loc, d_loc
        assert d_loc["base"] == "main"
        assert d_loc["files"] == [["local.txt", "1", "0"]]


def test_saved_fix_and_merge_snapshot_tolerate_damaged_peer_rows(tmp_path, monkeypatch):
    """Damaged peer rows fail closed in _check_saved_fix and never block _record_merged_snapshot persistence."""
    import fullsend
    import greenlight
    import orchestrate
    import ws_state
    from dash_rpc import run_ops
    from dash_rpc import trees as trees_mod

    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    monkeypatch.setattr(ws_state, "STATE", tmp_path)
    monkeypatch.setattr(orchestrate, "current_mr_state", orchestrate.scanned_mr_state)
    monkeypatch.setattr(fullsend, "relation", lambda _r: "clean")

    row = {
        "id": "w-1",
        "name": "feat",
        "path": str(tmp_path / "feat"),
        "forge": "github",
        "project": "acme/widgets",
        "branch": "feat",
        "comment": "ship",
        "mr": {"iid": 7, "sha": "abc123", "role": "author", "state": "open", "ref": "#7"},
        "next": {"step": "merge", "owner": "me", "action": "merge"},
    }
    live = {"branch": "feat", "comment": "ship"}
    last_file = tmp_path / "last.json"

    peer_card = ws_state.load("peer-ws")
    peer_card["forks"] = {"k": {"answer": "Leave it"}}
    ws_state.save(peer_card)
    broken_next_peer = {
        "id": "w-2",
        "card": "peer-ws",
        "forge": "github",
        "project": "acme/widgets",
        "mr": {"iid": 7, "sha": "abc123", "state": "open"},
        "next": "broken",
    }
    broken_verify_peer = {
        **broken_next_peer,
        "mr": {"iid": 7, "sha": "abc123", "state": "open", "verify": "broken"},
        "next": {"step": "verified"},
    }
    for bad_rows in ([{}], [{"id": "w-2", "mr": "broken"}], [123], [row, broken_next_peer], [row, broken_verify_peer]):
        last_file.write_text(json.dumps({"ts": 1700, "rows": bad_rows}))
        err = run_ops._check_saved_fix(row, live)
        assert "Refresh before starting a fix." in err, (bad_rows, err)

    last_file.write_text(json.dumps({"ts": 1700, "rows": [row, {"id": "w-2", "mr": None}]}))
    assert run_ops._check_saved_fix(row, live) == ""

    # _record_merged_snapshot skips damaged peer MR values and persists merged row + scan_id marker.
    last_file.write_text(json.dumps({
        "ts": 1700,
        "scan_id": "old-scan",
        "rows": [row, {"id": "w-broken-mr", "forge": "github", "project": "acme/widgets", "mr": "broken"}, 99],
        "row_patches": [{"row": {"id": "w-patch-bad", "mr": "broken"}}],
    }))
    trees_mod._record_merged_snapshot(
        {**row, "mr": dict(row["mr"])},
        ("w-1", "github", "acme/widgets", 7, "abc123"),
    )
    saved = json.loads(last_file.read_text())
    assert saved["scan_id"] != "old-scan"
    assert saved["rows"][0]["mr"]["state"] == "merged"
    assert (tmp_path / "scan_id").read_text().startswith(saved["scan_id"] + " ")


def test_branch_base_qualifies_remote_refs_slash_remotes_and_nul_target(tmp_path, monkeypatch):
    """Remote refs stay unambiguous when shadowed locally, slash remotes strip cleanly, and NUL targets fall back."""
    import greenlight
    from dash_rpc import source as src_mod
    from dash_rpc import trees as trees_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(greenlight, "STATE", state_dir)
    src_mod.clear_caches()

    src = tmp_path / "src"
    _init_committed_repo(src, "main")
    (src / "base2.txt").write_text("base2\n")
    _git_run(src, "add", "base2.txt")
    _git_run(src, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "base2")

    # 1. Ambiguous remote ref: upstream without HEAD + local branch `upstream/main` at HEAD must still diff against refs/remotes/upstream/main.
    clone = tmp_path / "upstream-shadow"
    subprocess.run(["git", "clone", "-q", "-o", "upstream", str(src), str(clone)], check=True, capture_output=True)
    _git_run(clone, "checkout", "-q", "-b", "feat")
    (clone / "feature.txt").write_text("feature\n")
    _git_run(clone, "add", "feature.txt")
    _git_run(clone, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "feature")
    _git_run(clone, "remote", "set-head", "upstream", "-d")
    _git_run(clone, "branch", "upstream/main", "HEAD")

    d_shadow = trees_mod.tree_diff(str(clone), "branch")
    assert "error" not in d_shadow, d_shadow
    assert d_shadow["base"] == "main"
    assert d_shadow["files"] == [["feature.txt", "1", "0"]]
    assert "+feature" in d_shadow["patch"]

    # 2. Malformed saved mr.target_branch (NUL, lone surrogate, revision expressions like main~1) falls back cleanly.
    src_hooks = DashDataSource(outside_agent=lambda _p: None, repo_cfg=lambda _p: None, main_of=lambda _p: None)
    for raw_target_json in (r'"main\u0000evil"', r'"main\ud800"', r'"main~1"', r'"main^"'):
        (state_dir / "last.json").write_text(
            f'{{"ts": 1700, "rows": [{{"id": {json.dumps(str(clone))}, "name": "upstream-shadow", '
            f'"path": {json.dumps(str(clone))}, "mr": {{"target_branch": {raw_target_json}}}}}]}}'
        )
        d_bad = trees_mod.tree_diff(str(clone), "branch")
        assert "error" not in d_bad, (raw_target_json, d_bad)
        assert d_bad["base"] == "main", (raw_target_json, d_bad)
        assert d_bad["files"] == [["feature.txt", "1", "0"]], (raw_target_json, d_bad)
        info_bad = trees_mod.tree_info(str(clone), source=src_hooks)
        assert "error" not in info_bad, (raw_target_json, info_bad)
        assert info_bad["added"] == 1, (raw_target_json, info_bad)
    assert trees_mod._valid_branch_name("@") == "@"

    # 3. Shadowed MR target branch on upstream still resolves refs/remotes/upstream/release.
    _git_run(src, "checkout", "-q", "-b", "release")
    (src / "rel.txt").write_text("rel\n")
    _git_run(src, "add", "rel.txt")
    _git_run(src, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "rel")
    _git_run(clone, "fetch", "-q", "upstream")
    _git_run(clone, "checkout", "-q", "-b", "feat-rel", "refs/remotes/upstream/release")
    (clone / "rel-feat.txt").write_text("rf\n")
    _git_run(clone, "add", "rel-feat.txt")
    _git_run(clone, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "rf")
    _git_run(clone, "branch", "upstream/release", "HEAD")
    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [{"id": str(clone), "name": "upstream-shadow", "path": str(clone), "mr": {"target_branch": "release"}}],
    }))
    d_rel_shadow = trees_mod.tree_diff(str(clone), "branch")
    assert "error" not in d_rel_shadow, d_rel_shadow
    assert d_rel_shadow["base"] == "release"
    assert d_rel_shadow["files"] == [["rel-feat.txt", "1", "0"]]

    # 4. Slash-containing remote `team/core` labels base `main` (not `core/main`), with and without remote HEAD, and with slash branch.
    _git_run(src, "checkout", "-q", "main")
    slash_clone = tmp_path / "slash-remote"
    subprocess.run(["git", "clone", "-q", "-o", "team/core", str(src), str(slash_clone)], check=True, capture_output=True)
    _git_run(slash_clone, "checkout", "-q", "-b", "feat-slash")
    (slash_clone / "slash.txt").write_text("slash\n")
    _git_run(slash_clone, "add", "slash.txt")
    _git_run(slash_clone, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "slash")
    d_slash_head = trees_mod.tree_diff(str(slash_clone), "branch")
    assert "error" not in d_slash_head, d_slash_head
    assert d_slash_head["base"] == "main"
    assert d_slash_head["files"] == [["slash.txt", "1", "0"]]

    _git_run(slash_clone, "remote", "set-head", "team/core", "-d")
    d_slash_no_head = trees_mod.tree_diff(str(slash_clone), "branch")
    assert "error" not in d_slash_no_head, d_slash_no_head
    assert d_slash_no_head["base"] == "main"
    assert d_slash_no_head["files"] == [["slash.txt", "1", "0"]]

    # Slash remote + slash default branch (`rel/v2`) strips only `team/core/`.
    _git_run(src, "checkout", "-q", "-b", "rel/v2")
    _git_run(slash_clone, "fetch", "-q", "team/core")
    _git_run(slash_clone, "remote", "set-head", "team/core", "rel/v2")
    d_slash_branch = trees_mod.tree_diff(str(slash_clone), "branch")
    assert "error" not in d_slash_branch, d_slash_branch
    assert d_slash_branch["base"] == "rel/v2"

    # 5. Remote named `refs/heads` with `gh-resolved = base` must still qualify as `refs/remotes/refs/heads/main`,
    #    not resolve the divergent local `refs/heads/main` branch.
    _git_run(src, "checkout", "-q", "main")
    refs_clone = tmp_path / "refs-heads-remote"
    subprocess.run(["git", "clone", "-q", "-o", "refs/heads", str(src), str(refs_clone)], check=True, capture_output=True)
    _git_run(refs_clone, "config", "remote.refs/heads.gh-resolved", "base")
    _git_run(refs_clone, "remote", "set-head", "refs/heads", "-d")
    _git_run(refs_clone, "checkout", "-q", "-b", "feat-refs")
    (refs_clone / "refs-feat.txt").write_text("remote-diff\n")
    _git_run(refs_clone, "add", "refs-feat.txt")
    _git_run(refs_clone, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "feat")
    _git_run(refs_clone, "branch", "-f", "main", "HEAD")  # local `refs/heads/main` now matches HEAD
    d_refs = trees_mod.tree_diff(str(refs_clone), "branch")
    assert "error" not in d_refs, d_refs
    assert d_refs["base"] == "main"
    assert d_refs["files"] == [["refs-feat.txt", "1", "0"]]


def test_damaged_mr_string_on_live_row_does_not_crash_board_snapshot_or_trees(tmp_path, monkeypatch):
    """A live feature worktree row with non-dict mr/life/rebase/local in last.json renders cleanly across board/snapshot/trees."""
    import fullsend
    import greenlight
    import lifestage
    import ws_state
    from dash_rpc import snapshot as snap_mod
    from dash_rpc import source as src_mod
    from dash_rpc import trees as trees_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(greenlight, "STATE", state_dir)
    monkeypatch.setattr(ws_state, "STATE", state_dir)
    src_mod.clear_caches()

    wt_path = str(tmp_path / "wt")
    (tmp_path / "wt").mkdir()
    live_wt = (
        {"worktreeId": wt_path, "displayName": "wt", "path": wt_path, "repo": "widgets", "branch": "feat", "comment": "ship"},
        {"state": "idle"},
    )
    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [
            {"id": wt_path, "path": wt_path, "name": "wt", "mr": "broken"},
        ],
    }))
    src_mod.clear_caches()

    hooks = DashDataSource(
        live_agents=lambda **kw: {wt_path: live_wt},
        usage_now=lambda since=0: [],
        host_metrics_now=lambda: None,
        add_resume=lambda *a, **kw: True,
        add_sessions=lambda *a, **kw: None,
        scan_error=lambda *a, **kw: None,
    )
    assert lifestage.block_of({"project": "acme/widgets", "mr": "broken"}, {"acme/widgets!1": {"reason": "approval", "why": "wait"}}) is None

    board_txt = snap_mod.board(source=hooks)
    assert "wt" in board_txt and "no MR" in board_txt

    snap = snap_mod.snapshot(source=hooks)
    assert [p["name"] for p in snap["pucks"]] == ["wt"]
    assert not snap["pucks"][0]["mr"]

    # Enrolling the damaged-MR row in Full send must keep full_send_incomplete True (via _mr_inconclusive).
    monkeypatch.setattr(
        fullsend,
        "members",
        lambda strict=False: {wt_path: {"path": wt_path, "card": "wt", "id": wt_path, "since": 1000, "local": True}},
    )
    bj = snap_mod.board_json(source=hooks)
    assert [r["name"] for r in bj["rows"]] == ["wt"]
    assert bj["rows"][0]["ref"] is None
    assert bj["full_send_incomplete"] is True

    # Scan-only fallback also handles mr="broken" plus non-dict life/rebase/local.
    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [
            {"id": wt_path, "path": wt_path, "name": "wt", "mr": "broken", "life": "broken", "rebase": "broken", "local": "broken"},
        ],
    }))
    src_mod.clear_caches()
    scan_only_hooks = hooks.with_overrides(live_agents=lambda **kw: (_ for _ in ()).throw(RuntimeError("no ADE")))
    assert "wt" in snap_mod.board(source=scan_only_hooks)
    assert [p["name"] for p in snap_mod.snapshot(source=hooks)["pucks"]] == ["wt"]

    # Sidebar trees and tree_merge/ready/signoff tolerate damaged mr/card rows without AttributeError/TypeError.
    frame = snap_mod.DisplayFrame(source=hooks)
    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [
            {"id": wt_path, "path": wt_path, "name": "wt", "mr": "broken", "card": ["bad"]},
        ],
    }))
    src_mod.clear_caches()
    scan_map, _ = trees_mod._sidebar_scan(frame)
    assert wt_path in scan_map
    assert "error" in trees_mod.tree_merge(wt_path)
    assert "error" in trees_mod.tree_ready(wt_path)
    assert "error" in trees_mod.tree_signoff(wt_path)

    # Damaged MR must never authorize an actionable signoff command even when `next` carries a signoff step.
    import prompt_store

    ran_cmd = []
    monkeypatch.setattr(greenlight, "run", lambda *a, **kw: ran_cmd.append(a))
    monkeypatch.setattr(
        greenlight,
        "lifecycle_doc",
        lambda _proj: {"stages": [{"key": "deploy", "done": "signoff", "run": "echo should-not-run"}], "options": {}},
    )
    signoff_row = {
        "id": wt_path,
        "path": wt_path,
        "name": "wt",
        "project": "acme/widgets",
        "mr": "broken",
        "next": {"step": "deploy", "owner": "me", "action": "Sign it off?", "cmd": ["greenlight.py", "signoff", "deploy"]},
    }
    (state_dir / "last.json").write_text(json.dumps({"ts": 1700, "rows": [signoff_row]}))
    src_mod.clear_caches()
    res_signoff = trees_mod.tree_signoff(wt_path)
    assert "error" in res_signoff and not ran_cmd
    assert prompt_store.moves(trees_mod._last_row_at(wt_path)) == []
    # Even with an injected moves hook returning a signoff move, tree_signoff refuses `_mr_inconclusive` rows.
    fake_signoff_hooks = DashDataSource(moves=lambda _r: [{"kind": "signoff", "step": "deploy", "run": "echo boom"}])
    res_forced = trees_mod.tree_signoff(wt_path, source=fake_signoff_hooks)
    assert "error" in res_forced and not ran_cmd

    # Duplicate workspace names where one has a malformed card: quick_puck_snapshot keeps ambiguity & page_id separation.
    wt_a = tmp_path / "repo-a" / "wt"
    wt_b = tmp_path / "repo-b" / "wt"
    wt_a.mkdir(parents=True)
    wt_b.mkdir(parents=True)
    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [
            {"id": str(wt_a), "path": str(wt_a), "name": "wt", "project": "acme/a", "card": ["bad"], "mr": "broken"},
            {"id": str(wt_b), "path": str(wt_b), "name": "wt", "project": "acme/b", "mr": None},
        ],
    }))
    src_mod.clear_caches()
    quick_hooks = DashDataSource(usage_now=lambda since=0: [], host_metrics_now=lambda: None, scan_error=lambda *a, **kw: None)
    assert snap_mod.quick_puck_snapshot("wt", source=quick_hooks) is None
    q_b = snap_mod.quick_puck_snapshot("wt", path=str(wt_b), source=quick_hooks)
    assert q_b is not None and q_b["pucks"][0]["path"] == str(wt_b)
    assert q_b["pucks"][0].get("page_id", "").startswith("wt@")
    q_a = snap_mod.quick_puck_snapshot("wt", path=str(wt_a), source=quick_hooks)
    assert q_a is not None and q_a["pucks"][0]["path"] == str(wt_a)
    assert q_a["pucks"][0].get("page_id", "").startswith("wt@")


def test_row_fast_path_and_cold_repair_match_on_edge_shapes(tmp_path):
    """Fast-path guards in _normalize_row, live_rows, _is_keyable_row, and block_of preserve damaged-row safety."""
    import dash_rpc.source as src_mod
    import dashboard_rows as dr
    import lifestage

    healthy = {
        "id": "w1",
        "name": "wt",
        "project": "acme/widgets",
        "path": str(tmp_path),
        "goal": "ship it",
        "card": "wt",
        "mr": {"iid": 7, "state": "opened"},
        "life": {"pile": "active", "by": "agent"},
        "rebase": None,
        "local": None,
        "agent": {"state": "working", "type": "codex", "last": "ok"},
        "next": {"step": "ready", "owner": "greenlight", "action": "mark ready"},
    }
    assert dr._normalize_row(dict(healthy)) == healthy

    # Each damaged field triggers _repair_row and is normalized cleanly.
    for field, bad, check in (
        ("project", 123, lambda r: r["project"] == ""),
        ("path", None, lambda r: r["path"] == ""),
        ("goal", ["x"], lambda r: r["goal"] == ""),
        ("card", 99, lambda r: "card" not in r),
        ("mr", "broken", lambda r: r["mr"] is None and r.get("_mr_inconclusive") is True),
        ("life", "broken", lambda r: "life" not in r),
        ("rebase", 7, lambda r: "rebase" not in r),
        ("local", [], lambda r: "local" not in r),
        ("agent", "broken", lambda r: r["agent"] == {"state": "none", "type": None, "last": ""}),
        ("agent", {"state": "", "type": "codex", "last": "ok"}, lambda r: r["agent"]["state"] == "none"),
        ("agent", {"state": "working", "last": "ok"}, lambda r: "type" in r["agent"] and r["agent"]["type"] is None),
        ("agent", {"state": "working", "type": "codex", "last": 42}, lambda r: r["agent"]["last"] == ""),
        ("agent", {"state": "working", "type": "codex", "last": "ok", "screen": "bad"}, lambda r: "screen" not in r["agent"]),
        ("next", "broken", lambda r: r["next"] == {"step": "freeform", "owner": "parked", "action": ""}),
        ("next", {"step": "", "owner": "greenlight", "action": "ok"}, lambda r: r["next"]["step"] == "freeform"),
        ("next", {"step": "ready", "owner": "", "action": "ok"}, lambda r: r["next"]["owner"] == "parked"),
        ("next", {"step": "ready", "owner": "greenlight", "action": 9}, lambda r: r["next"]["action"] == ""),
        ("next", {"step": "deploy", "owner": "me", "action": "confirm", "cmd": 1}, lambda r: "cmd" not in r["next"]),
        ("next", {"step": "deploy", "owner": "me", "action": "confirm", "cmd": "signoff"}, lambda r: "cmd" not in r["next"]),
        ("next", {"step": "deploy", "owner": "me", "action": "confirm", "cmd": ["gh", 1]}, lambda r: "cmd" not in r["next"]),
        ("mr", {"iid": 9, "state": "opened", "verify": "broken"}, lambda r: isinstance(r["mr"], dict) and "verify" not in r["mr"]),
        ("mr", {"iid": 9, "state": "opened", "failed_jobs": 123, "todo_threads": 456}, lambda r: "failed_jobs" not in r["mr"] and "todo_threads" not in r["mr"]),
        ("life", {"pile": "active", "by": "agent", "_was": "broken"}, lambda r: isinstance(r["life"], dict) and "_was" not in r["life"]),
    ):
        row = {**healthy, "agent": dict(healthy["agent"]), "next": dict(healthy["next"]), field: bad}
        assert check(dr._normalize_row(row)), f"failed repair for {field}={bad!r}: {row}"

    # live_rows rejects bool (even when int key 1 exists) and unhashable ids, repairs damaged fields, and keeps healthy rows.
    live = {
        1: ({"worktreeId": 1, "displayName": "int-wt", "path": str(tmp_path / "int"), "repo": "widgets", "branch": "refs/heads/f1", "comment": "live goal", "agents": []}, {}),
        "w2": ({"worktreeId": "w2", "displayName": "ok-wt", "path": str(tmp_path / "ok"), "repo": "widgets", "branch": "refs/heads/f2", "comment": "ok", "agents": []}, {}),
    }
    joined = dr.live_rows(
        [
            {"id": True, "name": "bool-id", "path": str(tmp_path / "b")},
            {"id": ["unhashable"], "name": "list-id", "path": str(tmp_path / "l")},
            {"id": 1, "name": "", "path": "", "goal": 123, "card": ["bad"]},
            {"id": "w2", "name": "ok-wt", "path": str(tmp_path / "ok"), "goal": "ok", "card": "w2"},
        ],
        live,
        bases={},
    )
    assert len(joined) == 2 and all(not isinstance(r["id"], bool) for r in joined)
    by_id = {r["id"]: r for r in joined}
    assert set(by_id) == {1, "w2"}
    assert by_id[1]["name"] == "int-wt" and by_id[1]["path"] == str(tmp_path / "int")
    assert by_id[1]["goal"] == "live goal" and "card" not in by_id[1]
    assert by_id["w2"]["card"] == "w2"
    # Even without a scanned int-1 row, id=True must not be accepted as int key 1.
    bool_only = dr.live_rows([{"id": True, "name": "bool-id", "path": str(tmp_path / "b")}], {1: live[1]}, bases={})
    assert len(bool_only) == 1 and type(bool_only[0]["id"]) is int and bool_only[0]["name"] == "int-wt"

    # _is_keyable_row accepts str id/name with optional str card and rejects non-str/empty/bad card.
    assert src_mod._is_keyable_row({"id": "w1", "name": "wt"}) is True
    assert src_mod._is_keyable_row({"id": "w1", "name": "wt", "card": "c1"}) is True
    assert src_mod._is_keyable_row({"id": "w1", "name": "wt", "card": 123}) is False
    assert src_mod._is_keyable_row({"id": "", "name": "wt"}) is False
    assert src_mod._is_keyable_row({"id": "w1", "name": ""}) is False
    assert src_mod._is_keyable_row("not-a-dict") is False

    # lifestage.block_of handles empty/None roster, non-dict mr, closed mr, and matching open mr.
    roster = {"acme/widgets!7": {"reason": "review", "why": "requested"}}
    assert lifestage.block_of(healthy, None) is None
    assert lifestage.block_of(healthy, {}) is None
    assert lifestage.block_of({"project": "acme/widgets", "mr": "broken"}, roster) is None
    assert lifestage.block_of({"project": "acme/widgets", "mr": {"iid": 7, "state": "merged"}}, roster) is None
    assert lifestage.block_of(healthy, roster) == {"reason": "review", "why": "requested"}


def test_damaged_id_verify_and_cmd_on_live_row_do_not_crash_views(tmp_path, monkeypatch):
    """List id, string mr.verify, numeric/bad next.cmd, and nested damaged fields never crash board/snapshot/trees."""
    import conflict_radar
    import dashboard_rows as dr
    import fullsend
    import greenlight
    import guardrails
    import lifestage
    import parking
    import prompt_store
    import ws_state
    from dash_rpc import page_design as pd_mod
    from dash_rpc import snapshot as snap_mod
    from dash_rpc import source as src_mod
    from dash_rpc import trees as trees_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(greenlight, "STATE", state_dir)
    monkeypatch.setattr(ws_state, "STATE", state_dir)
    src_mod.clear_caches()

    wt_path = str(tmp_path / "feat")
    (tmp_path / "feat").mkdir()
    live_w = {
        "worktreeId": wt_path,
        "displayName": "feat",
        "path": wt_path,
        "repo": "widgets",
        "branch": "refs/heads/feat",
        "comment": "ship it",
        "agents": [],
    }
    hooks = DashDataSource(
        live_agents=lambda **kw: {wt_path: (live_w, {"state": "done"})},
        usage_now=lambda since=0: [],
        host_metrics_now=lambda: None,
        add_resume=lambda *a, **kw: True,
        add_sessions=lambda *a, **kw: None,
        scan_error=lambda *a, **kw: None,
        mark_external=lambda rows: None,
    )
    listings = {"native": [live_w]}

    # 1. Valid live path with unhashable list id in last.json: trees(), snapshot(), board() skip/recover cleanly.
    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [{"id": ["bad"], "path": wt_path, "name": "feat", "project": "acme/widgets"}],
    }))
    src_mod.clear_caches()
    tree_rows = trees_mod.trees(listings=listings, source=hooks)
    assert [t["path"] for t in tree_rows] == [wt_path]
    assert [p["path"] for p in snap_mod.snapshot(source=hooks)["pucks"]] == [wt_path]
    assert "feat" in snap_mod.board(source=hooks)
    # mark_stalled itself tolerates an unhashable id even with active stalls.
    guardrails.mark_stalled({"id": ["bad"], "agent": {}, "next": {}}, {"w1": {"stalled": "stuck", "killed": True}})

    # 2. Live feature row with mr.verify="broken" (plus bad life._was, failed_jobs, todo_threads, ref/sha, overlaps, comment).
    verify_row = {
        "id": wt_path,
        "path": wt_path,
        "name": "feat",
        "project": "acme/widgets",
        "forge": "github",
        "comment": 123,
        "overlaps": 123,
        "rebase": {"branch": "feat"},
        "life": {"pile": "active", "by": "agent", "_was": "broken", "at": 42},
        "agent": {"state": "done", "type": "codex", "last": "", "screen": "broken"},
        "mr": {
            "state": "opened",
            "iid": 9,
            "ref": "#9",
            "sha": "abc123",
            "verify": "broken",
            "pipeline": "failed",
            "failed_jobs": 123,
            "todo_threads": 456,
        },
        "next": {"step": "verified", "owner": "agent", "action": "verify"},
    }
    (state_dir / "last.json").write_text(json.dumps({"ts": 1700, "rows": [verify_row]}))
    src_mod.clear_caches()
    snap = snap_mod.snapshot(source=hooks)
    assert [p["name"] for p in snap["pucks"]] == ["feat"]
    assert snap["pucks"][0]["mr"]["verify"] is None
    tree_rows = trees_mod.trees(listings=listings, source=hooks)
    assert [t["path"] for t in tree_rows] == [wt_path]
    assert "feat" in snap_mod.board(source=hooks)
    assert [r["name"] for r in snap_mod.board_json(source=hooks)["rows"]] == ["feat"]
    # Direct calls without _normalize_row also handle non-dict mr.verify and nested damaged fields.
    assert pd_mod.suggest_key(verify_row, None, None, None)
    assert len(pd_mod.sig_parts({"state": "queued", "step": "verified", "owner": "agent", "agent": {"state": "done"}, "mr": verify_row["mr"]})) == 10
    assert ws_state.attempt_sig(verify_row) == "verified@abc123"
    assert ws_state.stage_of(verify_row) == "42 verified/agent"
    assert lifestage.failed_job_names(verify_row["mr"]) == []
    assert lifestage.now({"pile": "active", "by": "agent", "_was": "broken"}, "done")["pile"] == "active"
    assert conflict_radar.short(123) == ""
    assert parking.says_parked(123) is False
    assert fullsend._branch({"branch": 123, "mr": {"source_branch": 456}}) == ""
    # Unhashable mr.ref in board() does not crash identity_counts.
    (state_dir / "last.json").write_text(json.dumps({
        "ts": 1700,
        "rows": [{**verify_row, "mr": {"state": "opened", "iid": 9, "ref": ["bad"]}}],
    }))
    src_mod.clear_caches()
    assert "feat" in snap_mod.board(source=hooks)

    # 3. Live feature row with non-list next.cmd (int 1, string "signoff", mixed list ["gh", 1]): never crashes and fails closed.
    ran_cmd = []
    monkeypatch.setattr(greenlight, "run", lambda *a, **kw: ran_cmd.append(a))
    monkeypatch.setattr(
        greenlight,
        "lifecycle_doc",
        lambda _proj: {"file": "default.md", "stages": [{"key": "deploy", "done": "signoff", "run": "echo nope"}], "options": {}},
    )
    for bad_cmd in (1, "signoff", ["greenlight.py", 1]):
        cmd_row = {
            "id": wt_path,
            "path": wt_path,
            "name": "feat",
            "project": "acme/widgets",
            "forge": "github",
            "mr": {"state": "opened", "iid": 9, "ref": "#9", "sha": "abc123", "target_branch": "main"},
            "next": {"step": "deploy", "owner": "me", "action": "confirm", "cmd": bad_cmd},
        }
        (state_dir / "last.json").write_text(json.dumps({"ts": 1700, "rows": [cmd_row]}))
        src_mod.clear_caches()
        assert "feat" in snap_mod.board(source=hooks)
        assert [p["name"] for p in snap_mod.snapshot(source=hooks)["pucks"]] == ["feat"]
        assert [t["path"] for t in trees_mod.trees(listings=listings, source=hooks)] == [wt_path]
        # Fail closed on direct calls without _normalize_row too.
        assert dr.advice(cmd_row) is None
        assert prompt_store.moves(cmd_row) == []
        assert "error" in trees_mod.tree_signoff(wt_path)
        assert "error" in trees_mod.tree_ready(wt_path)
        assert "error" in trees_mod.tree_merge(wt_path)
        assert not ran_cmd
    # Injected moves hook still cannot bypass command validation in tree_signoff / tree_ready / tree_merge.
    fake_signoff = DashDataSource(moves=lambda _r: [{"kind": "signoff", "step": "deploy", "run": "echo boom"}])
    fake_ready = DashDataSource(moves=lambda _r: [{"kind": "ready"}])
    fake_merge = DashDataSource(moves=lambda _r: [{"kind": "merge", "how": "Squash", "target": "main"}])
    assert "error" in trees_mod.tree_signoff(wt_path, source=fake_signoff)
    assert "error" in trees_mod.tree_ready(wt_path, source=fake_ready)
    assert "error" in trees_mod.tree_merge(wt_path, source=fake_merge)
    assert not ran_cmd


def test_review_fail_closed_invariants_for_damaged_rows(tmp_path, monkeypatch):
    """Damaged todo_threads, non-dict mr, bad _intents, NUL/empty argv, and non-str failed_jobs fail closed."""
    import dashboard_rows as dr
    import greenlight
    import lifestage
    import prompt_store
    import ws_state
    from dash_rpc import snapshot as snap_mod
    from dash_rpc import source as src_mod
    from dash_rpc import trees as trees_mod

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    monkeypatch.setattr(greenlight, "STATE", state_dir)
    monkeypatch.setattr(ws_state, "STATE", state_dir)
    src_mod.clear_caches()

    wt_path = str(tmp_path / "feat")
    (tmp_path / "feat").mkdir()
    marker = tmp_path / "hook-ran"
    monkeypatch.setattr(
        greenlight,
        "lifecycle_doc",
        lambda _proj: {
            "file": "default.md",
            "rules": "",
            "checklist": "",
            "stages": [{"key": "deploy", "done": "signoff", "run": f"touch {marker}"}],
            "options": {},
        },
    )

    # 1. Direct moves() on unnormalized mr="broken" with valid sign-off cmd fails closed.
    broken_mr_row = {
        "id": wt_path,
        "path": wt_path,
        "name": "feat",
        "project": "acme/widgets",
        "mr": "broken",
        "next": {"step": "deploy", "owner": "me", "action": "confirm", "cmd": ["greenlight.py", "signoff", "deploy"]},
    }
    assert prompt_store.moves(broken_mr_row) == []

    # 2. Malformed todo_threads (int or explicit null) suppresses merge & Auto-run and sets _mr_inconclusive.
    for bad_threads in (456, None):
        bad_threads_row = {
            "id": wt_path,
            "path": wt_path,
            "name": "feat",
            "project": "acme/widgets",
            "forge": "github",
            "mr": {"state": "opened", "role": "author", "iid": 9, "ref": "#9", "sha": "abc123", "target_branch": "main", "todo_threads": bad_threads},
            "next": {"step": "merge", "owner": "me", "action": "merge", "cmd": ["gh", "pr", "merge", "9", "--squash"]},
        }
        assert prompt_store.moves(bad_threads_row, autorun_config={"widgets": {"merge": 0}}) == []
        norm_threads = dr._normalize_row(dict(bad_threads_row))
        assert norm_threads.get("_mr_inconclusive") is True and "todo_threads" not in norm_threads["mr"]
        assert prompt_store.moves(norm_threads, autorun_config={"widgets": {"merge": 0}}) == []
        (state_dir / "last.json").write_text(json.dumps({"ts": 1700, "rows": [bad_threads_row]}))
        src_mod.clear_caches()
        assert "error" in trees_mod.tree_merge(wt_path)

    # 3. Malformed _intents (string or explicit null) fails closed in _auto_gates (no Auto-run authorized).
    for bad_intents in ("broken", None):
        bad_intents_row = {
            "id": wt_path,
            "path": wt_path,
            "name": "feat",
            "project": "acme/widgets",
            "forge": "github",
            "_intents": bad_intents,
            "mr": {"state": "opened", "role": "author", "iid": 9, "ref": "#9", "sha": "abc123", "target_branch": "main", "pipeline": "failed"},
            "next": {"step": "ci_green", "owner": "agent", "action": "fix ci"},
        }
        assert prompt_store._auto_gates(bad_intents_row, bad_intents_row["next"], "widgets", {"ci": True}, False, {"widgets": {"ci": 0}}) == {}

    # 3b. Malformed mr.verify suppresses verify & Auto-run on both raw and normalized rows, while verify=None still verifies.
    from orch import planner as planner_mod

    bad_verify_row = {
        "id": wt_path,
        "path": wt_path,
        "name": "feat",
        "project": "acme/widgets",
        "forge": "github",
        "mr": {"state": "opened", "role": "author", "iid": 9, "ref": "#9", "sha": "abc123", "target_branch": "main", "verify": "broken"},
        "next": {"step": "verified", "owner": "agent", "action": "verify"},
    }
    assert prompt_store.moves(bad_verify_row, autorun_config={"widgets": {"verify": 1}}) == []
    norm_verify = dr._normalize_row(dict(bad_verify_row))
    assert norm_verify.get("_bad_verify") is True and "verify" not in norm_verify["mr"]
    assert prompt_store.moves(norm_verify, autorun_config={"widgets": {"verify": 1}}) == []
    assert planner_mod.as_fresh_verifier(bad_verify_row)["mr"]["verify"] == {"phase": "verify"}
    legit_none_verify = {**bad_verify_row, "mr": {**bad_verify_row["mr"], "verify": None}}
    monkeypatch.setattr(prompt_store, "move_launch", lambda *_a, **_kw: ("codex", [], True))
    assert [m["kind"] for m in prompt_store.moves(dr._normalize_row(dict(legit_none_verify)))] == ["verify"]

    # 4. NUL byte or empty program in next.cmd is rejected before tree_signoff executes m["run"]; empty [] allowed on row.
    assert dr.valid_cmd([], allow_empty=True) is True and dr.valid_cmd([]) is False
    for bad_argv in (["greenlight.py", "signoff", "bad\x00arg"], ["", "signoff"]):
        assert dr.valid_cmd(bad_argv, allow_empty=True) is False
        nul_row = {
            "id": wt_path,
            "path": wt_path,
            "name": "feat",
            "project": "acme/widgets",
            "mr": None,
            "next": {"step": "deploy", "owner": "me", "action": "confirm", "cmd": bad_argv},
        }
        (state_dir / "last.json").write_text(json.dumps({"ts": 1700, "rows": [nul_row]}))
        src_mod.clear_caches()
        assert prompt_store.moves(nul_row) == []
        res = trees_mod.tree_signoff(wt_path, source=DashDataSource(moves=lambda _r: [{"kind": "signoff", "step": "deploy", "run": f"touch {marker}"}]))
        assert "error" in res and not marker.exists()

    # 5. Non-string failed_jobs names are filtered out so lifestage.place() and snapshot() never raise TypeError.
    assert lifestage.failed_job_names({"failed_jobs": [{"name": 42}, {"name": ""}, {"name": "lint"}]}) == ["lint"]
    ci_row = {
        "id": wt_path,
        "path": wt_path,
        "name": "feat",
        "project": "acme/widgets",
        "forge": "github",
        "life": {"at": "3.1"},  # incomplete life triggers lifestage.place(r) fallback in snapshot()
        "mr": {"state": "opened", "iid": 9, "ref": "#9", "pipeline": "failed", "failed_jobs": [{"name": 42}]},
        "next": {"step": "ci_green", "owner": "agent", "action": "fix ci"},
    }
    assert lifestage.place(ci_row)["stage"] == "verify"
    (state_dir / "last.json").write_text(json.dumps({"ts": 1700, "rows": [ci_row]}))
    src_mod.clear_caches()
    live_w = {"worktreeId": wt_path, "displayName": "feat", "path": wt_path, "repo": "widgets", "branch": "refs/heads/feat", "comment": "ship", "agents": []}
    hooks = DashDataSource(
        live_agents=lambda **kw: {wt_path: (live_w, {"state": "done"})},
        usage_now=lambda since=0: [],
        host_metrics_now=lambda: None,
        add_resume=lambda *a, **kw: True,
        add_sessions=lambda *a, **kw: None,
        scan_error=lambda *a, **kw: None,
    )
    assert [p["name"] for p in snap_mod.snapshot(source=hooks)["pucks"]] == ["feat"]


def test_tree_info_bounded_subprocesses_and_scoped_lsof(tmp_path, monkeypatch):
    """tree_info() bounds git subprocesses, scopes lsof to pane PIDs, skips lsof with no panes, and avoids ps on macOS."""
    import external
    from dash_rpc import trees as trees_mod

    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    wt = tmp_path / "wt"
    local_only = tmp_path / "local_only"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git = lambda d, *a: subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True)
    git(repo, "config", "user.email", "test")
    git(repo, "config", "user.name", "T")
    git(repo, "remote", "add", "origin", str(origin))
    (repo / "a.txt").write_text("hello\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "push", "-q", "-u", "origin", "HEAD:main")
    git(repo, "remote", "set-head", "origin", "main")
    (repo / ".greenlight.json").write_text('{"teardown": "echo bye"}\n')
    git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
    (wt / "a.txt").write_text("hello\nworld\n")
    (wt / "b.txt").write_text("new\n")

    subprocess.run(["git", "init", "-q", str(local_only)], check=True)
    git(local_only, "config", "user.email", "test")
    git(local_only, "config", "user.name", "T")
    (local_only / "x.txt").write_text("1\n")
    git(local_only, "add", "x.txt")
    git(local_only, "commit", "-q", "-m", "local")

    wt_real = os.path.realpath(str(wt))
    me_pid = os.getpid()
    calls: list[list[str]] = []
    orig_run = subprocess.run

    def traced_run(cmd, *a, **kw):
        argv = list(cmd) if isinstance(cmd, list | tuple) else [str(cmd)]
        calls.append(argv)
        if argv and os.path.basename(argv[0]) == "lsof" and "-iTCP" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=f"p{me_pid}\ncnode\nn*:5173\n", stderr="")
        return orig_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", traced_run)
    monkeypatch.setattr(external, "_tmux_roots", lambda: {me_pid: wt_real})
    external.clear_ps_cache()

    # 1) Worktree at HEAD == origin/HEAD with a live tmux pane
    info = trees_mod.tree_info(wt_real)
    assert info["dirty"] == 2 and info["untracked"] == 1 and info["unpushed"] == 0
    assert info["added"] == 1 and info["removed"] == 0
    assert info["ports"] == [5173] and info["procs"] == {"5173": "node"}
    assert info["teardown"] == "echo bye" and info["outside"] is None
    assert info["files"] == [["M", "a.txt"], ["??", "b.txt"]]

    git_calls = [c for c in calls if os.path.basename(c[0]) == "git"]
    lsof_listen = [c for c in calls if os.path.basename(c[0]) == "lsof" and "-iTCP" in c]
    ps_calls = [c for c in calls if os.path.basename(c[0]) == "ps"]
    assert len(git_calls) <= 4, f"expected <=4 git calls when HEAD==origin/HEAD, got {len(git_calls)}: {git_calls}"
    assert len(lsof_listen) == 1 and "-a" in lsof_listen[0] and "-p" in lsof_listen[0], f"lsof must be scoped with -a -p: {lsof_listen}"
    if sys.platform == "darwin":
        assert ps_calls == [], f"macOS tree_info should use native libproc/sysctl, not ps: {ps_calls}"

    # 2) Worktree with an unpushed commit ahead of origin/HEAD and NO tmux pane -> lsof skipped, <=5 git calls
    (wt / "c.txt").write_text("c1\nc2\n")
    git(wt, "add", "c.txt")
    git(wt, "commit", "-q", "-m", "feat commit")
    calls.clear()
    monkeypatch.setattr(external, "_tmux_roots", dict)
    external.clear_ps_cache()
    info2 = trees_mod.tree_info(wt_real)
    assert info2["unpushed"] == 1 and info2["commits"][0].endswith(" feat commit")
    assert info2["added"] == 3 and info2["ports"] == []
    git_calls2 = [c for c in calls if os.path.basename(c[0]) == "git"]
    lsof_listen2 = [c for c in calls if os.path.basename(c[0]) == "lsof" and "-iTCP" in c]
    assert len(git_calls2) <= 5, f"expected <=5 git calls on feature branch, got {len(git_calls2)}: {git_calls2}"
    assert lsof_listen2 == [], f"lsof must be skipped when no tmux pane in worktree: {lsof_listen2}"

    # 3) Local-only repo (no remotes) -> <=4 git calls (no 4x failed merge-base or remote get-url calls)
    calls.clear()
    external.clear_ps_cache()
    info3 = trees_mod.tree_info(os.path.realpath(str(local_only)))
    assert info3["unpushed"] == 1 and info3["dirty"] == 0
    git_calls3 = [c for c in calls if os.path.basename(c[0]) == "git"]
    assert len(git_calls3) <= 4, f"expected <=4 git calls on local-only repo, got {len(git_calls3)}: {git_calls3}"


def test_main_of_avoids_git_subprocesses_for_checkout_and_worktree(tmp_path, monkeypatch):
    """main_of() resolves main checkout and linked worktree via .git without spawning git, and falls back for subdirs."""
    from dash_rpc import trees as trees_mod

    repo = tmp_path / "repo"
    wt = tmp_path / "wt"
    sub = repo / "nested" / "dir"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "--allow-empty", "-m", "init"], check=True)
    subprocess.run(["git", "-C", str(repo), "worktree", "add", "-q", "-b", "feat", str(wt)], check=True)
    sub.mkdir(parents=True)

    calls: list[list[str]] = []
    orig_run = subprocess.run

    def traced_run(cmd, *a, **kw):
        calls.append(list(cmd))
        return orig_run(cmd, *a, **kw)

    monkeypatch.setattr(subprocess, "run", traced_run)
    expected = os.path.realpath(str(repo))
    assert trees_mod.main_of(str(repo)) == expected
    assert trees_mod.main_of(str(wt)) == expected
    assert calls == [], f"expected 0 git subprocesses for main/wt, got {calls}"
    assert trees_mod.main_of(str(sub)) == expected
    assert len(calls) == 1, f"expected 1 git fallback for subdir, got {calls}"


def test_outside_agent_skips_cleanup_import_when_no_agent_near(tmp_path, monkeypatch):
    """outside_agent() does not import cleanup when no agent runs near the worktree."""
    import external
    from dash_rpc import trees as trees_mod

    monkeypatch.setattr(external, "agents", lambda fresh=False, strict=False: [])
    saved_cleanup = sys.modules.pop("cleanup", None)
    try:
        assert trees_mod.outside_agent(str(tmp_path)) is None
        assert "cleanup" not in sys.modules, "outside_agent must not import cleanup when no agent is near"
    finally:
        if saved_cleanup is not None:
            sys.modules["cleanup"] = saved_cleanup


def test_branch_base_packed_refs_and_fallbacks(tmp_path, monkeypatch):
    """_branch_base_fast resolves packed-refs lazily, reloads after git pack-refs, and falls back on OSError/reftable."""
    from dash_rpc import trees as trees_mod

    origin = tmp_path / "origin.git"
    repo = tmp_path / "repo"
    wt = tmp_path / "wt"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git = lambda d, *a: subprocess.run(["git", "-C", str(d), *a], check=True, capture_output=True, text=True)
    git(repo, "config", "user.email", "test")
    git(repo, "config", "user.name", "T")
    git(repo, "remote", "add", "origin", str(origin))
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "a.txt")
    git(repo, "commit", "-q", "-m", "init")
    git(repo, "push", "-q", "-u", "origin", "HEAD:main")
    git(repo, "remote", "set-head", "origin", "main")
    git(repo, "tag", "-a", "v1.0", "-m", "tag")
    git(repo, "worktree", "add", "-q", "-b", "feat", str(wt))
    git(repo, "pack-refs", "--all")
    assert not (repo / ".git" / "refs" / "remotes" / "origin" / "main").exists()

    wt_real = os.path.realpath(str(wt))
    head_sha = git(wt, "rev-parse", "HEAD").stdout.strip()
    git_calls: list[tuple[str, ...]] = []

    def fake_git(*a: str) -> subprocess.CompletedProcess[str]:
        git_calls.append(a)
        return subprocess.run(["git", "-C", wt_real, *a], capture_output=True, text=True)

    # Packed ref matches HEAD -> resolved with 0 merge-base subprocesses
    base, ref, remote = trees_mod._branch_base(wt_real, fake_git)
    assert (base, ref, remote) == (head_sha, "refs/remotes/origin/HEAD", "origin")
    assert git_calls == []

    # Feature commit ahead of packed origin/main -> 1 merge-base call
    (wt / "b.txt").write_text("two\n")
    git(wt, "add", "b.txt")
    git(wt, "commit", "-q", "-m", "feat")
    base2, ref2, remote2 = trees_mod._branch_base(wt_real, fake_git)
    assert (base2, ref2, remote2) == (head_sha, "refs/remotes/origin/HEAD", "origin")
    assert len(git_calls) == 1 and git_calls[0][0] == "merge-base"

    # Loose-only lookup never opens packed-refs
    loose_repo = tmp_path / "loose_repo"
    subprocess.run(["git", "init", "-q", str(loose_repo)], check=True)
    git(loose_repo, "config", "user.email", "test")
    git(loose_repo, "config", "user.name", "T")
    git(loose_repo, "remote", "add", "origin", str(origin))
    git(loose_repo, "fetch", "-q", "origin")
    git(loose_repo, "remote", "set-head", "origin", "main")
    git(loose_repo, "checkout", "-q", "-B", "main", "origin/main")
    orig_read_packed = trees_mod._read_packed_refs
    monkeypatch.setattr(trees_mod, "_read_packed_refs", lambda _c: (_ for _ in ()).throw(AssertionError("should not read packed-refs")))
    assert trees_mod._branch_base_fast(
        os.path.realpath(str(loose_repo)), (("refs/remotes/origin/HEAD", "origin"),), fake_git,
    ) == (head_sha, "refs/remotes/origin/HEAD", "origin")
    monkeypatch.setattr(trees_mod, "_read_packed_refs", orig_read_packed)

    # Reusing one cache across a real ref update + git pack-refs --all invalidates by stamp and returns the new OID
    shared_cache: list = []
    common_dir = repo / ".git"
    assert trees_mod._lookup_packed_ref(common_dir, "refs/remotes/origin/main", shared_cache) == head_sha
    (repo / "c.txt").write_text("three\n")
    git(repo, "add", "c.txt")
    git(repo, "commit", "-q", "-m", "second")
    git(repo, "push", "-q", "origin", "HEAD:main")
    new_sha = git(repo, "rev-parse", "HEAD").stdout.strip()
    git(repo, "pack-refs", "--all")
    assert trees_mod._lookup_packed_ref(common_dir, "refs/remotes/origin/main", shared_cache) == new_sha

    # Unreadable packed-refs -> _branch_base_fast returns None so _branch_base falls back to git merge-base
    monkeypatch.setattr(trees_mod, "_read_packed_refs", lambda _common: None)
    git_calls.clear()
    assert trees_mod._branch_base_fast(wt_real, (("refs/remotes/origin/HEAD", "origin"),), fake_git) is None
    base3, ref3, remote3 = trees_mod._branch_base(wt_real, fake_git)
    assert (base3, ref3, remote3) == (head_sha, "refs/remotes/origin/HEAD", "origin") and len(git_calls) >= 1

    # Non-regular packed-refs (FIFO and symlink) fall back immediately without blocking or following symlinks
    monkeypatch.setattr(trees_mod, "_read_packed_refs", orig_read_packed)
    pf = common_dir / "packed-refs"
    pf.unlink()
    os.mkfifo(pf)
    assert trees_mod._read_packed_refs(common_dir) is None
    assert trees_mod._lookup_packed_ref(common_dir, "refs/remotes/origin/main", []) is trees_mod._REF_FALLBACK
    pf.unlink()
    pf.symlink_to("/dev/null")
    assert trees_mod._read_packed_refs(common_dir) is None
    assert trees_mod._lookup_packed_ref(common_dir, "refs/remotes/origin/main", []) is trees_mod._REF_FALLBACK

    # reftable directory -> _branch_base_fast returns None
    (repo / ".git" / "reftable").mkdir()
    assert trees_mod._branch_base_fast(wt_real, (("refs/remotes/origin/HEAD", "origin"),), fake_git) is None


def test_resolve_git_ref_rejects_traversal_and_symlinks(tmp_path):
    """_resolve_git_ref rejects path traversal, absolute symrefs, symlinks, and oversized loose refs."""
    from dash_rpc import trees as trees_mod

    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git_dir = repo / ".git"
    outside = tmp_path / "outside"
    outside.write_text("a" * 40 + "\n")

    cache: list = []
    assert trees_mod._resolve_git_ref(git_dir, git_dir, "refs/remotes/../../outside", cache) is trees_mod._REF_FALLBACK
    assert trees_mod._resolve_git_ref(git_dir, git_dir, str(outside), cache) is trees_mod._REF_FALLBACK
    assert trees_mod._resolve_git_ref(git_dir, git_dir, "refs/heads/bad\x00name", cache) is trees_mod._REF_FALLBACK

    rem = git_dir / "refs" / "remotes" / "origin"
    rem.mkdir(parents=True, exist_ok=True)
    (rem / "abs_sym").write_text(f"ref: {outside}\n")
    assert trees_mod._resolve_git_ref(git_dir, git_dir, "refs/remotes/origin/abs_sym", cache) is trees_mod._REF_FALLBACK

    (rem / "link_ref").symlink_to(outside)
    assert trees_mod._resolve_git_ref(git_dir, git_dir, "refs/remotes/origin/link_ref", cache) is trees_mod._REF_FALLBACK

    # Oversized symbolic ref (>4096 bytes) falls back instead of silently truncating
    (rem / "huge_sym").write_text("ref: refs/remotes/origin/" + "a" * 4100 + "\n")
    assert trees_mod._resolve_git_ref(git_dir, git_dir, "refs/remotes/origin/huge_sym", cache) is trees_mod._REF_FALLBACK


def test_git_dirs_rejects_malformed_checkouts_and_env_overrides(tmp_path, monkeypatch):
    """ade_common.git_dirs rejects fake .git/HEAD dirs and bogus commondir targets, and respects GIT_* env overrides."""
    import ade_common

    fake_dir = tmp_path / "fake_dir"
    (fake_dir / ".git").mkdir(parents=True)
    (fake_dir / ".git" / "HEAD").write_text("")
    assert ade_common.git_dirs(str(fake_dir)) is None
    assert ade_common.git_roots(str(fake_dir)) == ("", "")

    # Valid objects/refs but corrupt HEAD content
    (fake_dir / ".git" / "objects").mkdir()
    (fake_dir / ".git" / "refs").mkdir()
    (fake_dir / ".git" / "HEAD").write_text("not-a-ref-or-oid\n")
    assert ade_common.git_dirs(str(fake_dir)) is None

    # Linked .git file pointing at a bogus commondir (not a git repo)
    bogus_common = tmp_path / "bogus_common"
    bogus_common.mkdir()
    fake_wt_gd = tmp_path / "fake_wt_gd"
    fake_wt_gd.mkdir()
    (fake_wt_gd / "HEAD").write_text("ref: refs/heads/main\n")
    (fake_wt_gd / "commondir").write_text(str(bogus_common) + "\n")
    fake_wt = tmp_path / "fake_wt"
    fake_wt.mkdir()
    (fake_wt / ".git").write_text(f"gitdir: {fake_wt_gd}\n")
    assert ade_common.git_dirs(str(fake_wt)) is None
    assert ade_common.git_roots(str(fake_wt)) == ("", "")

    # Valid repo defers to git when GIT_WORK_TREE or GIT_OBJECT_DIRECTORY is set
    real_repo = tmp_path / "real_repo"
    subprocess.run(["git", "init", "-q", str(real_repo)], check=True)
    assert ade_common.git_dirs(str(real_repo)) is not None
    monkeypatch.setenv("GIT_WORK_TREE", str(real_repo))
    assert ade_common.git_dirs(str(real_repo)) is None


def test_ports_batches_over_256_pids(monkeypatch):
    """ports() splits >256 descendant PIDs into 256-PID lsof batches and merges sorted results."""
    import external
    from dash_rpc import trees as trees_mod

    root_pid = 1000
    pairs = [(root_pid + i, root_pid) for i in range(1, 300)]
    monkeypatch.setattr(external, "tmux_roots", lambda: {root_pid: "/srv/wt"})
    monkeypatch.setattr(external, "ps_pairs", lambda: pairs)
    batches: list[list[str]] = []

    def fake_run(cmd, *a, **kw):
        p_idx = cmd.index("-p")
        pids = cmd[p_idx + 1].split(",")
        batches.append(pids)
        if str(root_pid + 5) in pids:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"p{root_pid + 5}\ncnode\nn*:8080\n", stderr="")
        if str(root_pid + 290) in pids:
            return subprocess.CompletedProcess(cmd, 0, stdout=f"p{root_pid + 290}\ncpython\nn*:3000\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    res = trees_mod.ports("/srv/wt")
    assert len(batches) == 2 and len(batches[0]) == 256 and len(batches[1]) == 44
    assert res == [(3000, "python"), (8080, "node")]


def _make_two_commit_dirty_repo(repo):
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True)
    git("config", "user.email", "test")
    git("config", "user.name", "T")
    (repo / "a.txt").write_text("base\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "c1")
    prev_sha = git("rev-parse", "HEAD").stdout.strip()
    (repo / "a.txt").write_text("base\ncommit2\n")
    git("add", "a.txt")
    git("commit", "-q", "-m", "c2")
    head_sha = git("rev-parse", "HEAD").stdout.strip()
    (repo / "a.txt").write_text("base\ncommit2\ndirty\n")
    return git, prev_sha, head_sha


def test_branch_base_packed_refs_unicode_and_raw_bytes(tmp_path, monkeypatch):
    """packed-refs and loose symrefs preserve raw byte identity and split only at LF."""
    from dash_rpc import trees as trees_mod

    repo = tmp_path / "repo"
    git, prev_sha, head_sha = _make_two_commit_dirty_repo(repo)

    # 1) Packed ref with U+2028 LINE SEPARATOR must not be split by splitlines()
    git("update-ref", "refs/remotes/origin/main", prev_sha)
    git("update-ref", "refs/remotes/origin/release\u2028next", head_sha)
    git("pack-refs", "--all")
    assert not (repo / ".git" / "refs" / "remotes" / "origin" / "release\u2028next").exists()

    repo_real = os.path.realpath(str(repo))
    monkeypatch.setattr(trees_mod, "_scanned_row_for", lambda path="": {"mr": {"target_branch": "release\u2028next"}})
    info = trees_mod.tree_info(repo_real)
    diff = trees_mod.tree_diff(repo_real, "branch")
    assert info["added"] == 1
    assert diff["base"] == "release\u2028next"

    # 2) Packed U+FFFD ref must not collide with raw non-UTF-8 \xfe / \xff refs
    head_ref = git("symbolic-ref", "HEAD").stdout.strip().encode()
    pf = repo / ".git" / "packed-refs"
    pf.write_bytes(
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + head_sha.encode() + b" " + head_ref + b"\n"
        + head_sha.encode() + b" refs/remotes/origin/main\n"
        + prev_sha.encode() + b" refs/remotes/origin/release\xef\xbf\xbd\n"
        + head_sha.encode() + b" refs/remotes/origin/release\xfe\n"
        + head_sha.encode() + b" refs/remotes/origin/release\xff\n"
    )
    monkeypatch.setattr(trees_mod, "_scanned_row_for", lambda path="": {"mr": {"target_branch": "release\ufffd"}})
    assert trees_mod.tree_info(repo_real)["added"] == 2
    assert trees_mod.tree_diff(repo_real, "branch")["base"] == "release\ufffd"

    # 3) Loose symref preserves trailing U+2028 and raw \xff bytes without replacement or Unicode whitespace stripping
    monkeypatch.setattr(trees_mod, "_scanned_row_for", lambda path="": {})
    rem = repo / ".git" / "refs" / "remotes" / "origin"
    rem.mkdir(parents=True, exist_ok=True)
    pf.write_bytes(
        b"# pack-refs with: peeled fully-peeled sorted \n"
        + head_sha.encode() + b" " + head_ref + b"\n"
        + head_sha.encode() + b" refs/remotes/origin/foo\n"
        + prev_sha.encode() + b" refs/remotes/origin/foo\xe2\x80\xa8\n"
        + head_sha.encode() + b" refs/remotes/origin/raw\xef\xbf\xbd\n"
        + prev_sha.encode() + b" refs/remotes/origin/raw\xff\n"
    )
    (rem / "HEAD").write_bytes(b"ref: refs/remotes/origin/foo\xe2\x80\xa8\n")
    assert trees_mod.tree_info(repo_real)["added"] == 2
    (rem / "HEAD").write_bytes(b"ref: refs/remotes/origin/raw\xff\n")
    assert trees_mod.tree_info(repo_real)["added"] == 2


def test_branch_base_qualified_refs_and_per_worktree_routing(tmp_path):
    """_branch_base resolves qualified refs/remotes/* without local-branch/tag shadowing and routes per-worktree refs."""
    from dash_rpc import trees as trees_mod

    repo = tmp_path / "repo"
    git, prev_sha, head_sha = _make_two_commit_dirty_repo(repo)
    repo_real = os.path.realpath(str(repo))
    gd = repo / ".git"

    def assert_matches_qualified(path_str: str, expected_added: int, expected_oid: str) -> None:
        git_mb = subprocess.run(
            ["git", "-C", path_str, "merge-base", "HEAD", "refs/remotes/origin/main"],
            capture_output=True, text=True,
        ).stdout.strip()
        assert git_mb == expected_oid
        assert trees_mod._resolve_git_ref(gd, gd, "refs/remotes/origin/main", []) == expected_oid
        calls: list[tuple[str, ...]] = []

        def traced_git(*a: str) -> subprocess.CompletedProcess[str]:
            calls.append(a)
            return subprocess.run(["git", "-C", path_str, *a], capture_output=True, text=True)

        base, ref, remote = trees_mod._branch_base(path_str, traced_git)
        assert (base, ref, remote) == (git_mb, "refs/remotes/origin/main", "origin")
        if expected_oid == head_sha:
            assert calls == []
        assert trees_mod.tree_info(path_str)["added"] == expected_added

    # 1) Conflicting local branch, tag, refs/origin/main, and $GIT_DIR/origin/main never shadow refs/remotes/origin/main
    git("update-ref", "refs/remotes/origin/main", prev_sha)
    git("branch", "origin/main", head_sha)
    git("pack-refs", "--all")
    git("update-ref", "refs/tags/origin/main", head_sha)
    (gd / "refs" / "origin").mkdir(parents=True, exist_ok=True)
    (gd / "refs" / "origin" / "main").write_text(head_sha + "\n")
    (gd / "origin").mkdir(parents=True, exist_ok=True)
    (gd / "origin" / "main").write_text(head_sha + "\n")
    assert_matches_qualified(repo_real, 2, prev_sha)
    diff = trees_mod.tree_diff(repo_real, "branch")
    assert "error" not in diff and diff["base"] == "main"

    # Updating refs/remotes/origin/main to head_sha short-circuits with 0 git calls
    git("update-ref", "refs/remotes/origin/main", head_sha)
    assert_matches_qualified(repo_real, 1, head_sha)

    # 2) Linked worktree routes per-worktree refs/worktree/* to git_dir over conflicting common_dir
    wt = tmp_path / "wt"
    git("worktree", "add", "-q", "-b", "wt-branch", str(wt))
    (wt / "a.txt").write_text("base\ncommit2\ndirty\n")
    wt_real = os.path.realpath(str(wt))
    wt_gd = Path(subprocess.run(["git", "-C", wt_real, "rev-parse", "--path-format=absolute", "--git-dir"],
                                check=True, capture_output=True, text=True).stdout.strip())
    (gd / "refs" / "worktree").mkdir(parents=True, exist_ok=True)
    (gd / "refs" / "worktree" / "target").write_text(head_sha + "\n")
    (wt_gd / "refs" / "worktree").mkdir(parents=True, exist_ok=True)
    (wt_gd / "refs" / "worktree" / "target").write_text(prev_sha + "\n")
    (gd / "refs" / "remotes" / "origin" / "HEAD").write_text("ref: refs/worktree/target\n")
    wt_mb = subprocess.run(["git", "-C", wt_real, "merge-base", "HEAD", "refs/remotes/origin/HEAD"], capture_output=True, text=True).stdout.strip()
    assert wt_mb == prev_sha
    wt_base, wt_ref, wt_remote = trees_mod._branch_base(
        wt_real, lambda *a: subprocess.run(["git", "-C", wt_real, *a], capture_output=True, text=True),
    )
    assert (wt_base, wt_ref, wt_remote) == (prev_sha, "refs/remotes/origin/HEAD", "origin")
    assert trees_mod.tree_info(wt_real)["added"] == 2
    assert trees_mod.tree_info(repo_real)["added"] == 1
    # 3) Local-only feature branch resolves refs/heads/main via fast path without calling git remote or symbolic-ref
    local = tmp_path / "local_feat"
    _init_committed_repo(local, "main")
    _git_run(local, "checkout", "-q", "-b", "feat-fast")
    local_real = os.path.realpath(str(local))
    local_head = _git_run(local, "rev-parse", "HEAD")
    local_calls: list[tuple[str, ...]] = []
    lb, lr, lrem = trees_mod._branch_base(
        local_real,
        lambda *a: (local_calls.append(a), subprocess.run(["git", "-C", local_real, *a], capture_output=True, text=True))[1],
    )
    assert (lb, lr, lrem) == (local_head, "refs/heads/main", "")
    assert local_calls == []

    # 4) Chained symbolic HEAD -> refs/heads/alias -> refs/heads/main resolves terminal branch `main` (not `alias`)
    chained = tmp_path / "chained_head"
    _init_committed_repo(chained, "main")
    base_sha = _git_run(chained, "rev-parse", "HEAD")
    (chained / "next.txt").write_text("two\n")
    _git_run(chained, "add", "next.txt")
    _git_run(chained, "-c", "user.name=a", "-c", "user.email=a", "commit", "-q", "-m", "second")
    _git_run(chained, "symbolic-ref", "refs/heads/alias", "refs/heads/main")
    _git_run(chained, "symbolic-ref", "HEAD", "refs/heads/alias")
    chained_real = os.path.realpath(str(chained))
    chained_calls: list[tuple[str, ...]] = []
    assert trees_mod._branch_base(
        chained_real,
        lambda *a: (chained_calls.append(a), subprocess.run(["git", "-C", chained_real, *a], capture_output=True, text=True))[1],
    ) == ("", "", "")
    assert chained_calls == []
    # With an earlier `master`, chained HEAD -> alias -> main compares against `master` (never against `main` itself)
    _git_run(chained, "branch", "master", base_sha)
    cb, cr, crem = trees_mod._branch_base(
        chained_real,
        lambda *a: subprocess.run(["git", "-C", chained_real, *a], capture_output=True, text=True),
    )
    assert (cb, cr, crem) == (base_sha, "refs/heads/master", "")
    # Symref cycle falls back cleanly to git without infinite loop or misidentifying a branch
    (chained / ".git" / "refs" / "heads" / "cyc1").write_text("ref: refs/heads/cyc2\n")
    (chained / ".git" / "refs" / "heads" / "cyc2").write_text("ref: refs/heads/cyc1\n")
    (chained / ".git" / "HEAD").write_text("ref: refs/heads/cyc1\n")
    assert trees_mod._head_branch_fast(chained / ".git", chained / ".git") is None


def test_steward_confirm_cleared_drift_is_idempotent_via_cli(monkeypatch, tmp_path, capsys):
    import greenlight
    import ws_state

    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "ws")
    ws_path = tmp_path / "repoA" / "fix-ci"
    ws_path.mkdir(parents=True)
    (home / "last.json").write_text(json.dumps({
        "ts": 1,
        "rows": [{"id": "wt-a", "name": "fix-ci", "card": "repoA:fix-ci", "path": str(ws_path), "mr": {"iid": 1, "state": "opened", "sha": "aaa", "target_branch": "main"}}],
    }))
    ws_state.set_steward("repoA:fix-ci", True)
    errors: list[Exception] = []
    monkeypatch.setattr(dash, "oops", lambda _a, e: errors.append(e))

    dash.main(["steward", "confirm", "fix-ci", "--path", str(ws_path)])
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert "error" not in out
    assert out["steward"] is True
    assert out["steward_drift"] is None
    assert out["path"] == str(ws_path)
    assert errors == []


def test_duplicate_name_cli_routes_by_path_across_park_fullsend_steward_and_logs(monkeypatch, tmp_path, capsys):
    import fullsend
    import greenlight
    import io
    import ws_state
    from dash_rpc import page_design, run_ops, transcripts

    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "ws")
    monkeypatch.setattr(fullsend, "FILE", home / "fullsend.json", raising=False)
    p_a = tmp_path / "repoA" / "fix-ci"
    p_b = tmp_path / "repoB" / "fix-ci"
    p_a.mkdir(parents=True)
    p_b.mkdir(parents=True)
    rows = [
        {"id": "wt-a", "name": "fix-ci", "card": "repoA:fix-ci", "path": str(p_a), "goal": "goal A", "branch": "fix-ci",
         "mr": {"iid": 1, "state": "opened", "sha": "aaa", "target_branch": "main"}, "next": {"step": "ci_green", "owner": "agent"}},
        {"id": "wt-b", "name": "fix-ci", "card": "repoB:fix-ci", "path": str(p_b), "goal": "goal B", "branch": "fix-ci",
         "mr": {"iid": 2, "state": "opened", "sha": "bbb", "target_branch": "main"}, "next": {"step": "ci_green", "owner": "agent"}},
    ]
    (home / "last.json").write_text(json.dumps({"ts": 1, "rows": rows}))

    live = {
        "wt-a": ({"worktreeId": "wt-a", "displayName": "fix-ci", "path": str(p_a), "comment": "goal A"}, {}),
        "wt-b": ({"worktreeId": "wt-b", "displayName": "fix-ci", "path": str(p_b), "comment": "goal B"}, {}),
    }
    orca_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(dash, "live_agents", lambda: live)
    monkeypatch.setattr(greenlight, "orca", lambda *args: orca_calls.append(args))
    monkeypatch.setattr(fullsend, "wake", lambda *_a, **_kw: None)
    monkeypatch.setattr(fullsend, "peer_hold", lambda *_a, **_kw: None)

    # 1. park without --path refuses ambiguity instead of silently parking Repo A
    ambig = run_ops.park("fix-ci", True)
    assert "ambiguous" in (ambig.get("error") or "")
    assert orca_calls == []

    # 2. park with --path targets Repo B only
    dash.main(["park", "fix-ci", "on", "--path", str(p_b)])
    park_out = json.loads(capsys.readouterr().out)
    assert park_out["ok"] is True
    assert park_out["goal"] == "goal B (parked)"
    assert park_out["path"] == str(p_b)
    assert orca_calls == [("worktree", "set", "--worktree", "id:wt-b", "--comment", "goal B (parked)")]

    # 3. fullsend with --path and with exact colon card key targets Repo B
    dash.main(["fullsend", "on", "fix-ci", "--path", str(p_b)])
    fs_out = json.loads(capsys.readouterr().out)
    assert fs_out["ok"] is True and fs_out["card"] == "repoB:fix-ci" and fs_out["full_send"] is True
    assert fs_out["path"] == str(p_b)
    dash.main(["fullsend", "off", "repoB:fix-ci"])
    fs_off = json.loads(capsys.readouterr().out)
    assert fs_off["ok"] is True and fs_off["card"] == "repoB:fix-ci" and fs_off["full_send"] is False

    # 4. steward with --path and with exact colon card key targets Repo B
    dash.main(["steward", "on", "fix-ci", "--path", str(p_b)])
    st_on = json.loads(capsys.readouterr().out)
    assert st_on["ok"] is True and st_on["card"] == "repoB:fix-ci" and st_on["steward"] is True
    assert st_on["path"] == str(p_b)
    assert ws_state.load("repoA:fix-ci")["steward"] is False
    dash.main(["steward", "off", "repoB:fix-ci"])
    st_off = json.loads(capsys.readouterr().out)
    assert st_off["ok"] is True and st_off["card"] == "repoB:fix-ci" and st_off["steward"] is False

    # 5. transcript, logextras, logshare, and suggest accept --path and resolve Repo B
    seen_paths: list[str] = []
    monkeypatch.setattr(transcripts, "_pane_transcript", lambda path, **_kw: seen_paths.append(path) or {"entries": [], "source": "pane"})
    dash.main(["transcript", "fix-ci", "--path", str(p_b)])
    tr_out = json.loads(capsys.readouterr().out)
    assert tr_out["path"] == str(p_b) and seen_paths == [str(p_b)]

    monkeypatch.setattr(dash, "transcript_files", lambda path: [])
    monkeypatch.setattr(dash, "tree_diff", lambda path, mode: {"files": [[f"from:{Path(path).parent.name}", "1", "0"]], "mode": mode})
    dash.main(["logextras", "fix-ci", "--path", str(p_b), "--req", "7"])
    ex_out = json.loads(capsys.readouterr().out)
    assert ex_out["req"] == 7 and ex_out["path"] == str(p_b)
    assert ex_out["files"]["files"][0][0] == "from:repoB"

    monkeypatch.setattr("sys.stdin", io.StringIO(f"at {p_b} and {p_a}\n"))
    dash.main(["logshare", "fix-ci", "--path", str(p_b), "--req", "9"])
    sh_out = json.loads(capsys.readouterr().out)
    assert sh_out["req"] == 9 and sh_out["path"] == str(p_b)
    assert str(p_b) not in sh_out["text"]

    snap_pucks = [
        {"name": "fix-ci", "path": str(p_a), "sig": "sigA", "suggest_key": "keyA", "advice": ""},
        {"name": "fix-ci", "path": str(p_b), "sig": "sigB", "suggest_key": "keyB", "advice": ""},
    ]
    monkeypatch.setattr(dash, "snapshot", lambda full=True, only_name=None: {"pucks": snap_pucks})
    monkeypatch.setattr(dash, "suggest_facts", lambda p, _d: {"path": p["path"]})
    monkeypatch.setattr(dash, "ask", lambda prompt, *_a, **_kw: f"Fix {Path(json.loads(prompt.split('Facts:\n', 1)[1])['path']).parent.name}\nWork on {json.loads(prompt.split('Facts:\n', 1)[1])['path']}")
    monkeypatch.setattr(dash, "DASH", home / "dash")
    # Ambiguous without --path on transcript, logextras, logshare, and suggest
    assert "ambiguous" in (transcripts.transcript("fix-ci").get("error") or "")
    assert "ambiguous" in (transcripts.log_extras("fix-ci").get("error") or "")
    assert "ambiguous" in (page_design.suggest("fix-ci").get("error") or "")
    monkeypatch.setattr("sys.stdin", io.StringIO("log line\n"))
    dash.main(["logshare", "fix-ci", "--req", "10"])
    assert "ambiguous" in (json.loads(capsys.readouterr().out).get("error") or "")

    dash.main(["suggest", "fix-ci", "--path", str(p_b)])
    sg_out = json.loads(capsys.readouterr().out)
    assert sg_out["sig"] == "sigB" and sg_out["key"] == "keyB" and sg_out["path"] == str(p_b)


def test_suggest_cache_isolates_duplicate_names_with_identical_key(monkeypatch, tmp_path):
    import blocking
    import greenlight
    import ws_state
    from dash_rpc import page_design

    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "ws")
    monkeypatch.setattr(dash, "DASH", home / "dash")
    monkeypatch.setattr(blocking, "cached", dict)
    p_a = tmp_path / "repoA" / "fix-ci"
    p_b = tmp_path / "repoB" / "fix-ci"
    p_a.mkdir(parents=True)
    p_b.mkdir(parents=True)
    common = {"name": "fix-ci", "goal": "Fix tests", "branch": "fix-ci", "mr": None, "next": {"step": "mr_open", "owner": "agent", "action": "open PR"}}
    rows = [
        {**common, "id": "wt-a", "card": "repoA:fix-ci", "path": str(p_a)},
        {**common, "id": "wt-b", "card": "repoB:fix-ci", "path": str(p_b)},
    ]
    (home / "last.json").write_text(json.dumps({"ts": 1, "rows": rows}))

    key_a = page_design.suggest_key(rows[0], {}, None, {})
    key_b = page_design.suggest_key(rows[1], {}, None, {})
    assert key_a != key_b
    pucks = [
        {"name": "fix-ci", "path": str(p_a), "page_id": f"fix-ci@{ws_state.digest(str(p_a))}", "sig": "sA", "suggest_key": key_a, "advice": ""},
        {"name": "fix-ci", "path": str(p_b), "page_id": f"fix-ci@{ws_state.digest(str(p_b))}", "sig": "sB", "suggest_key": key_b, "advice": ""},
    ]
    asked: list[str] = []
    monkeypatch.setattr(dash, "snapshot", lambda full=True, only_name=None: {"pucks": pucks})
    monkeypatch.setattr(dash, "suggest_facts", lambda p, _d: {"path": p["path"]})
    monkeypatch.setattr(
        dash,
        "ask",
        lambda prompt, *_a, **_kw: (
            asked.append(prompt),
            f"Run {Path(json.loads(prompt.split('Facts:\n', 1)[1])['path']).parent.name}\nDo work in {json.loads(prompt.split('Facts:\n', 1)[1])['path']}",
        )[1],
    )

    out_a = page_design.suggest("fix-ci", path=str(p_a))
    assert str(p_a) in out_a["prompt"] and len(asked) == 1
    # Repo B has identical suggest_key but MUST NOT receive Repo A's cached prompt via _fast_cached_suggest or usable_suggest
    out_b = page_design.suggest("fix-ci", path=str(p_b))
    assert str(p_b) in out_b["prompt"] and str(p_a) not in out_b["prompt"] and len(asked) == 2
    # Subsequent call for Repo A hits the real on-disk _fast_cached_suggest without calling snapshot or ask
    monkeypatch.setattr(dash, "snapshot", lambda **_kw: (_ for _ in ()).throw(AssertionError("should hit fast cache")))
    fast_a = page_design.suggest("fix-ci", path=str(p_a))
    fast_b = page_design.suggest("fix-ci", path=str(p_b))
    assert str(p_a) in fast_a["prompt"] and str(p_b) in fast_b["prompt"] and len(asked) == 2

    # Clearing Repo A's suggest cache via run_ops entry points leaves Repo B's cache intact
    from dash_rpc import run_ops

    run_ops.tree_reset_attempts(str(p_a))
    assert page_design._fast_cached_suggest("fix-ci", None, path=str(p_a)) is None
    still_b = page_design._fast_cached_suggest("fix-ci", None, path=str(p_b))
    assert still_b is not None and str(p_b) in still_b["prompt"]

    # Verify tree_attempt, _record_run_launch, and _record_fresh_launch each clear Repo A's real cache while leaving Repo B intact
    real_clear = page_design._clear_suggest_cache
    cleared_calls: list[tuple[object, ...]] = []

    def spy_clear(*a):
        cleared_calls.append(a)
        real_clear(*a)

    monkeypatch.setattr(dash, "_clear_suggest_cache", spy_clear)
    monkeypatch.setattr(greenlight, "history_file", lambda _n: home / "hist.md")
    for op_call in (
        lambda: run_ops.tree_attempt(str(p_a), json.dumps({"step": "mr_open", "kind": "suggest"})),
        lambda: run_ops._record_run_launch(
            {"path": str(p_a), "worktreeId": "wt-a"}, rows[0], "fix-ci", "do it", "suggest", "board", False, "repoA:fix-ci", "codex", {"ok": True}, None
        ),
        lambda: run_ops._record_fresh_launch(
            {"path": str(p_a), "worktreeId": "wt-a"}, rows[0], "fix-ci", "do it", None, "codex", {"ok": True}, None
        ),
    ):
        cleared_calls.clear()
        op_call()
        assert cleared_calls == [("fix-ci", str(p_a))]
        still_b = page_design._fast_cached_suggest("fix-ci", None, path=str(p_b))
        assert still_b is not None and str(p_b) in still_b["prompt"]


def test_steward_confirm_ping_isolation_and_concurrent_race(monkeypatch, tmp_path):
    import decisions
    import fullsend
    import greenlight
    import orchestrate
    import time
    import ws_state
    from dash_rpc import admin

    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "ws")
    now_int = 1_700_000_000
    monkeypatch.setattr(time, "time", lambda: float(now_int) + 0.75)
    p_repo = tmp_path / "repo"
    p_sub = tmp_path / "repo-sub"
    p_repo.mkdir()
    p_sub.mkdir()
    rows = [
        {"id": "wt-1", "name": "repo", "card": "repo", "path": str(p_repo)},
        {"id": "wt-2", "name": "fix-ci", "card": "repo:fix-ci", "path": str(p_sub)},
    ]
    (home / "last.json").write_text(json.dumps({"ts": 1, "rows": rows}))

    ws_state.set_steward("repo", True)
    old_rec = {"id": "d-old", "key": "@drift:repo:old111", "ts": 100, "last_ts": 100, "asked": 1, "open": True}
    open_pings = {
        "@drift:repo:old111": 100,
        "@drift:repo:fix-ci:other222": 100,
        "@drift:repo:same_sec": now_int,  # same integer second as confirm started (concurrent _act_drift race)
    }
    open_records: list[dict[str, object]] = [old_rec]
    resolved: list[tuple[str, object]] = []
    released: list[str] = []
    monkeypatch.setattr(greenlight, "pinged", lambda: dict(open_pings))
    monkeypatch.setattr(decisions, "load", lambda: list(open_records))
    monkeypatch.setattr(decisions, "is_open", lambda r: bool(r.get("open", True)))
    monkeypatch.setattr(greenlight, "resolve", lambda pk, _why, only=None: (resolved.append((pk, only)), open_pings.pop(pk, None)))
    monkeypatch.setattr(greenlight, "release_closed_key", lambda pk: (released.append(pk), open_pings.pop(pk, None), True)[2])

    # Idempotent confirm on card `repo` closes ONLY its older orphan ping via conditional `only=rec`, NEVER `repo:fix-ci` or same-second ping
    out = admin.steward_op("confirm", "repo", path=str(p_repo))
    assert out["ok"] is True
    assert resolved == [("@drift:repo:old111", old_rec)]
    assert "@drift:repo:fix-ci:other222" in open_pings
    assert "@drift:repo:same_sec" in open_pings

    # Active drift confirm closes ONLY the exact ping_key returned by confirm_drift
    with ws_state.lock():
        c = ws_state.load("repo")
        c["steward_drift"] = {"kind": "head_changed", "sha": "deadbeef", "old_value": "11112222", "ping_key": "@drift:repo:active444", "ts": 200}
        ws_state.save(c)
    open_pings["@drift:repo:active444"] = 200
    resolved.clear()
    admin.steward_op("confirm", "repo", path=str(p_repo))
    assert resolved == [("@drift:repo:active444", None)]
    assert "@drift:repo:same_sec" in open_pings

    # Re-published last_pk in the same second (even if decision record still shows older ts) is NOT closed
    open_pings["@drift:repo:active444"] = now_int
    open_records[:] = [{"id": "d-new", "key": "@drift:repo:active444", "ts": 100, "last_ts": 100, "asked": 1, "open": True}]
    resolved.clear()
    released.clear()
    admin.steward_op("confirm", "repo", path=str(p_repo))
    assert resolved == [] and released == []
    assert "@drift:repo:active444" in open_pings

    # orchestrate._act_confirm_drift is a silent no-op if drift was already cleared concurrently
    monkeypatch.setattr(fullsend, "is_member", lambda _r: True)
    before_act = len(ws_state.load("repo")["activity"])
    assert orchestrate._act_confirm_drift(rows[0], "repo") == []
    assert len(ws_state.load("repo")["activity"]) == before_act

    # orchestrate._act_confirm_drift does NOT consume a replacement drift that arrived after load()
    orig_drift = {"kind": "head_changed", "sha": "aaa11111", "old_value": "00000000", "ping_key": "@drift:repo:orig", "ts": 10}
    repl_drift = {"kind": "target_changed", "sha": "bbb22222", "target": "release", "old_value": "main", "ping_key": "@drift:repo:repl", "ts": 20}
    with ws_state.lock():
        c = ws_state.load("repo")
        c["steward_drift"] = orig_drift
        ws_state.save(c)
    real_confirm = ws_state.confirm_drift

    def race_confirm(name, *, expected=None):
        with ws_state.lock():
            cc = ws_state.load(name)
            cc["steward_drift"] = repl_drift
            ws_state.save(cc)
        return real_confirm(name, expected=expected)

    monkeypatch.setattr(ws_state, "confirm_drift", race_confirm)
    assert orchestrate._act_confirm_drift(rows[0], "repo") == []
    assert ws_state.load("repo")["steward_drift"] == repl_drift


def test_dash_cli_opt_path_validation_and_fullsend_gone_fallback(monkeypatch, tmp_path):
    import fullsend
    import greenlight
    import ws_state
    from dash_rpc import admin

    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "ws")
    monkeypatch.setattr(fullsend, "FILE", home / "fullsend.json", raising=False)
    (home / "last.json").write_text(json.dumps({"ts": 1, "rows": []}))

    # _opt_path rejects missing, empty, or NUL path values
    for bad in (["ws", "--path"], ["ws", "--path", ""], ["ws", "--path", "/bad\x00path"]):
        with pytest.raises(SystemExit, match="bad --path"):
            dash._opt_path(bad)

    # _cli_named_ws handles --path with missing or invalid workspace name cleanly, while still accepting leading-hyphen names
    assert dash._cli_named_ws(["suggest", "--path", str(tmp_path)]) is False
    assert dash._cli_named_ws(["transcript", "--path", str(tmp_path)]) is False
    assert dash._cli_named_ws(["suggest", "--path", str(tmp_path), "bad\nname"]) is False
    assert dash._cli_named_ws(["suggest", "--path", str(tmp_path), "--model", "x"]) is False
    seen_suggest: list[tuple[str, str | None]] = []
    monkeypatch.setattr(dash, "suggest", lambda name, path=None, **_kw: seen_suggest.append((name, path)) or {"name": name})
    assert dash._cli_named_ws(["suggest", "--path", str(tmp_path), "-fix-ci"]) is True
    assert seen_suggest == [("-fix-ci", str(tmp_path))]
    assert dash._cli_named_ws(["transcript", "--path", str(tmp_path), "--before", "s:1"]) is False
    seen_transcript: list[tuple[str, str | None]] = []
    monkeypatch.setattr(dash, "transcript", lambda name, _before=None, path=None, **_kw: seen_transcript.append((name, path)) or {"entries": []})
    assert dash._cli_named_ws(["transcript", "--path", str(tmp_path), "-fix-ci"]) is True
    assert seen_transcript == [("-fix-ci", str(tmp_path))]

    # fullsend_op("off", ..., path=...) falls back to _leave_gone(path) when workspace disappeared from last.json
    gone_path = str(tmp_path / "repoB" / "gone-ws")
    seen_removed: list[str] = []
    monkeypatch.setattr(
        fullsend,
        "remove_at",
        lambda p: (seen_removed.append(p), {"name": "gone-ws", "card": "repoB:gone-ws", "id": "wt-gone"})[1],
    )
    out = admin.fullsend_op("off", "gone-ws", path=gone_path)
    assert out["ok"] is True and out["full_send"] is False
    assert seen_removed == [gone_path]


def test_settings_dot_prefixed_repo_rejected_on_import_and_removable_if_legacy(gl_home, tmp_path, monkeypatch):
    """Dot-prefixed repos (e.g. ~/.dotfiles) are rejected cleanly via invalid_repos on import, and legacy or dot-remote clones can still be removed."""
    import ade_basement
    import greenlight
    import importers
    from dash_rpc import admin

    dotrepo = tmp_path / ".dotfiles"
    dotrepo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=dotrepo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/alice/.dotfiles.git"], cwd=dotrepo, check=True)

    goodrepo = tmp_path / "good-repo"
    goodrepo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=goodrepo, check=True)

    dotremote_clone = tmp_path / "dotfiles"
    dotremote_clone.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=dotremote_clone, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/alice/.dotfiles.git"], cwd=dotremote_clone, check=True)

    monkeypatch.setattr(ade_basement, "HOME", gl_home)
    monkeypatch.setattr(ade_basement, "REPOS", gl_home / "repos.json")
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"repos": []})

    # Folder import refuses dot-prefixed repo names via invalid_repos (single source of truth) and never writes repos.json
    imp = admin.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(dotrepo)]}))
    assert imp["repos"] == [] and imp["invalid_repos"] == [str(dotrepo.resolve())], imp
    assert ade_basement.saved() == []

    # Mixed import of good + dot-prefixed folders keeps good and reports dot-prefixed in invalid_repos
    mixed = admin.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(goodrepo), str(dotrepo)]}))
    assert mixed["repos"] == [str(goodrepo.resolve())] and mixed["invalid_repos"] == [str(dotrepo.resolve())], mixed
    assert ade_basement.saved() == [str(goodrepo.resolve())]

    # Backend/ADE import plan also rejects dot-prefixed repos via invalid_repos
    planned = importers.plan({"orca": {"repos": [str(dotrepo)], "goals": {}}})
    assert planned["repos"] == [] and planned["invalid_repos"] == [str(dotrepo.resolve())], planned

    # Unregistered dot-prefixed names and traversal segments remain rejected across every Settings RPC
    for bad in (".dotfiles", ".hidden", ".", "..", "./x", "../x", "a/..", "a/.", "a/../b"):
        assert "error" in admin.settings("lifecycle-get", bad, ""), bad
        assert "error" in admin.settings("host-get", bad, ""), bad
        assert "error" in admin.settings("repo-config-get", bad, ""), bad
        assert "error" in admin.settings("autorun-get", bad, ""), bad
        assert "error" in admin.settings("prompt-get", f"{bad}/review", ""), bad
        assert "error" in admin.settings("repo-remove", bad, ""), bad

    # Unregistered dot-prefixed name cannot remove an unrelated registered checkout via stdin checkout
    bad_rm = admin.settings("repo-remove", ".missing", json.dumps({"checkout": str(goodrepo.resolve())}))
    assert bad_rm == {"error": "bad repo"}, bad_rm
    assert ade_basement.saved() == [str(goodrepo.resolve())]

    # A legacy dot-prefixed repo already in repos.json can still be removed via Settings (including with dot forge path in stdin)
    ade_basement.register(str(dotrepo))
    rm = admin.settings("repo-remove", ".dotfiles", json.dumps({"path": "alice/.dotfiles", "checkout": str(dotrepo.resolve())}))
    assert rm.get("ok") is True and rm["unregistered"] == [str(dotrepo.resolve())], rm
    assert str(dotrepo.resolve()) not in ade_basement.saved()

    # A valid normal-named clone whose remote has a dot-prefixed repo name (alice/.dotfiles) can also be removed cleanly
    ade_basement.register(str(dotremote_clone))
    rm_normal = admin.settings("repo-remove", "dotfiles", json.dumps({"path": "alice/.dotfiles", "checkout": str(dotremote_clone.resolve())}))
    assert rm_normal.get("ok") is True and rm_normal["unregistered"] == [str(dotremote_clone.resolve())], rm_normal
    assert str(dotremote_clone.resolve()) not in ade_basement.saved()

    # A registered bare-with-worktrees checkout (.../.bare) unregisters and purges only its own logical repo config
    # even if an older client sends arg=".bare" with a conflicting stdin path naming another org's repo
    import prompt_store

    bare_wrap = tmp_path / "bare-app"
    bare_dir = bare_wrap / ".bare"
    bare_dir.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "--bare"], cwd=bare_dir, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/bare-app.git"], cwd=bare_dir, check=True)
    (bare_wrap / ".git").write_text("gitdir: ./.bare\n")
    ade_basement.remember(str(bare_dir.resolve()))
    admin.settings("prompt-set", "bare-app/ci", "Bare app CI")
    admin.settings("prompt-set", "acme/bare-app/ci", "Acme bare CI")
    admin.settings("prompt-set", "other/bare-app/ci", "Other bare CI")
    admin.settings("prompt-agent-set", "other/bare-app/ci", json.dumps({"model": "claude-opus-5-5"}))
    admin.settings("autorun-set", "bare-app", json.dumps({"ci": 1}))
    admin.settings("autorun-set", "acme/bare-app", json.dumps({"ci": 1}))
    admin.settings("autorun-set", "other/bare-app", json.dumps({"ci": 0}))
    (gl_home / "lifecycles").mkdir(exist_ok=True)
    (gl_home / "lifecycles" / "bare-app.md").write_text("# bare-app\n")
    (gl_home / "lifecycles" / "acme__bare-app.md").write_text("# acme/bare-app\n")
    (gl_home / "lifecycles" / "other__bare-app.md").write_text("# other/bare-app\n")
    rm_bare = admin.settings("repo-remove", ".bare", json.dumps({"checkout": str(bare_dir.resolve()), "path": "other/bare-app"}))
    assert rm_bare.get("ok") is True and rm_bare["unregistered"] == [str(bare_dir.resolve())], rm_bare
    assert set(rm_bare["removed_config"]) >= {"autorun", "lifecycle", "prompts"}, rm_bare
    assert str(bare_dir.resolve()) not in ade_basement.saved()
    assert not prompt_store.own_prompt("bare-app", "ci").exists()
    assert not prompt_store.own_prompt("acme/bare-app", "ci").exists()
    assert not (gl_home / "lifecycles" / "bare-app.md").exists()
    assert not (gl_home / "lifecycles" / "acme__bare-app.md").exists()
    assert "bare-app" not in prompt_store.autorun() and "acme/bare-app" not in prompt_store.autorun()
    # Unrelated org's qualified settings survive intact
    assert prompt_store.own_prompt("other/bare-app", "ci").exists()
    assert prompt_store._agents_file("other/bare-app").exists()
    assert (gl_home / "lifecycles" / "other__bare-app.md").exists()
    assert "other/bare-app" in prompt_store.autorun()


def test_settings_qualified_org_repo_prompts_and_autorun(gl_home, tmp_path, monkeypatch, signed_in_agents):
    """Settings prompt-*, autorun-*, repo-config-get, and runtime dispatchers resolve qualified org/repo keys with bare fallback and no '..' escape."""
    import greenlight
    import orchestrate
    import prompt_store
    from dash_rpc import admin, run_ops

    # Legacy bare prompt and agent pick surface as read-only inheritance metadata without pretending to be repo-owned:
    # saving only the agent preserves prompt inheritance, and resetting a qualified prompt returns own=False cleanly
    admin.settings("prompt-set", "app/review", "Legacy bare review")
    admin.settings("prompt-agent-set", "app/review", json.dumps({"model": "claude-opus-5-5", "effort": "low"}))
    inherited = admin.settings("prompt-get", "acme/app/review", "")
    assert inherited.get("own") is False and inherited["text"] == "" and inherited["model"] == "", inherited
    assert inherited.get("inherited_from") == "app" and inherited["inherited_text"].strip() == "Legacy bare review", inherited
    assert inherited.get("inherited_agent_from") == "app" and inherited["inherited_model"] == "claude-opus-5-5" and inherited["inherited_effort"] == "low", inherited

    agent_only = admin.settings("prompt-agent-set", "acme/app/review", json.dumps({"model": "codex:gpt-5.5", "effort": "high"}))
    assert agent_only["own"] is False and agent_only["model"] == "codex:gpt-5.5" and "inherited_model" not in agent_only, agent_only
    assert agent_only.get("inherited_from") == "app" and not prompt_store.own_prompt("acme/app", "review").exists(), agent_only
    admin.settings("prompt-set", "acme/app/review", "Qualified override")
    reset_with_bare = admin.settings("prompt-set", "acme/app/review", "")
    assert reset_with_bare["own"] is False and reset_with_bare["text"] == "" and reset_with_bare.get("inherited_from") == "app", reset_with_bare
    admin.settings("prompt-agent-set", "acme/app/review", "{}")
    admin.settings("prompt-set", "app/review", "")
    admin.settings("prompt-agent-set", "app/review", "{}")

    # Lookup precedence prefers qualified project, then explicit repo/local folder name, then project basename
    assert prompt_store._repo_lookup_keys("local-clone", "acme/app") == ["acme/app", "local-clone", "app"]
    admin.settings("prompt-set", "local-clone/threads", "Local clone threads")
    admin.settings("prompt-set", "app/threads", "Bare app threads")
    assert prompt_store.prompt_of("local-clone", "threads", "acme/app") == ("Local clone threads", True)
    admin.settings("prompt-set", "local-clone/threads", "")
    admin.settings("prompt-set", "app/threads", "")

    for slug in ("acme/app", "group/sub/app"):
        pg = admin.settings("prompt-get", f"{slug}/review", "")
        assert pg.get("kind") == "review" and pg.get("own") is False, (slug, pg)
        ps = admin.settings("prompt-set", f"{slug}/review", f"Review {slug}")
        assert ps.get("own") is True and f"Review {slug}" in ps["text"], (slug, ps)
        pa = admin.settings("prompt-agent-set", f"{slug}/review", json.dumps({"model": "codex:gpt-5.5", "effort": "high"}))
        assert pa.get("model") == "codex:gpt-5.5" and pa.get("effort") == "high", (slug, pa)

        short = slug.rsplit("/", 1)[-1]
        text, is_own = prompt_store.prompt_of(short, "review", slug)
        assert is_own is True and text == f"Review {slug}", (slug, text)
        assert prompt_store.prompt_agent(short, "review", slug) == ("codex", "gpt-5.5", "high")
        assert prompt_store.prompt_agent(short, "review", f"other/{short}") is None

        ag = admin.settings("autorun-get", slug, "")
        assert "error" not in ag and ag["on"] == {}, (slug, ag)
        aset = admin.settings("autorun-set", slug, json.dumps({"ci": 1}))
        assert aset.get("on") == {"ci": 1}, (slug, aset)
        assert prompt_store.autorun_for(prompt_store.autorun(), short, slug) == {"ci": 1}
        assert prompt_store.autorun_for(prompt_store.autorun(), short, f"other/{short}") == {}

        cleared = admin.settings("prompt-set", f"{slug}/review", "")
        assert cleared.get("own") is False, (slug, cleared)

    # Real runtime callers: orchestrate.prompt_pick, prompt_store.moves, and dash_rpc.run_ops.run
    admin.settings("prompt-agent-set", "acme/app/ci", json.dumps({"model": "codex:gpt-5.5", "effort": "high"}))
    row = {
        "name": "ws-acme",
        "path": str(tmp_path),
        "branch": "fix-ci",
        "project": "acme/app",
        "next": {"step": "ci_green", "owner": "agent", "action": "Fix CI"},
        "mr": {"state": "opened", "role": "author", "pipeline": "failed", "iid": 7, "ref": "#7", "title": "Fix", "target_branch": "main", "sha": "abc123"},
    }
    assert orchestrate.prompt_pick(row) == ("codex", "gpt-5.5", "high")
    other_row = {**row, "project": "other/app"}
    assert orchestrate.prompt_pick(other_row) is None

    mv = prompt_store.moves(row)
    ci_mv = next(m for m in mv if m["kind"] == "ci")
    assert ci_mv["agent"] == "codex" and "gpt-5.5" in ci_mv["flags"] and any("high" in f for f in ci_mv["flags"]), ci_mv

    launched = []
    run_src = DashDataSource(
        live_agents=lambda: {"wt-1": ({"worktreeId": "wt-1", "displayName": "ws-acme", "path": str(tmp_path), "branch": "fix-ci", "agents": []}, {})},
        _active_pane_error=lambda w, ag: None,
        _scanned_row_for=lambda **kw: row,
        _launch_with_login=lambda fn, agent, pick, **kw: (launched.append((agent, pick)) or (agent, {"ok": True}, None)),
    )
    run_res = run_ops.run("ws-acme", "Fix CI", kind="ci", data_source=run_src)
    assert run_res.get("ok") is True and launched == [("codex", ("codex", "gpt-5.5", "high"))], (run_res, launched)

    # repo-config-get resolves qualified org/repo prompts + autorun and never escapes prompts/ on a malicious '..' remote
    acme_repo = tmp_path / "acme-app"
    acme_repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=acme_repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/app.git"], cwd=acme_repo, check=True)
    evil_repo = tmp_path / "evil-app"
    evil_repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=evil_repo, check=True)
    subprocess.run(["git", "remote", "add", "origin", "https://github.com/acme/.."], cwd=evil_repo, check=True)
    (gl_home / "review.md").write_text("SECRET OUTSIDE PROMPTS\n")
    monkeypatch.setattr(greenlight, "orca", lambda *a: {"repos": [
        {"displayName": "acme-app", "path": str(acme_repo)},
        {"displayName": "evil-app", "path": str(evil_repo)},
    ]})
    admin.settings("prompt-set", "acme/app/ci", "Acme CI")
    rc = admin.settings("repo-config-get", "acme/app", "")
    rc_keys = {k["key"]: k for k in rc["keys"]}
    assert rc_keys["prompts.ci"]["source"] == "you" and rc_keys["prompts.ci"]["value"] == "Acme CI", rc_keys["prompts.ci"]
    assert rc_keys["automation.autorun"]["source"] == "you" and rc_keys["automation.autorun"]["value"] == {"ci": 1}, rc_keys["automation.autorun"]
    rc_evil = admin.settings("repo-config-get", "evil-app", "")
    rc_evil_keys = {k["key"]: k for k in rc_evil["keys"]}
    assert rc_evil_keys["prompts.review"]["source"] != "you" and "SECRET" not in str(rc_evil_keys["prompts.review"]), rc_evil_keys["prompts.review"]
    with pytest.raises(ValueError, match="bad repo key"):
        prompt_store._prompt_stem("..")
    assert prompt_store._repo_lookup_keys("acme//app") == []

    # repo-remove on a qualified org/repo purges its qualified prompts, agents.json, and autorun without affecting other orgs
    admin.settings("prompt-set", "other/app/ci", "Other CI")
    admin.settings("prompt-agent-set", "other/app/ci", json.dumps({"model": "claude-opus-5-5"}))
    admin.settings("autorun-set", "other/app", json.dumps({"ci": 0}))
    rm = admin.settings("repo-remove", "acme/app", "")
    assert rm.get("ok") is True and set(rm["removed_config"]) >= {"autorun", "prompts"}, rm
    assert not prompt_store.own_prompt("acme/app", "ci").exists()
    assert not prompt_store._agents_file("acme/app").exists()
    assert prompt_store.own_prompt("other/app", "ci").exists()
    assert prompt_store._agents_file("other/app").exists()
    assert "acme/app" not in prompt_store.autorun() and "other/app" in prompt_store.autorun()

    for bad_prompt in ("review", "acme/app/nope", "acme/../app/review", "../app/review", "./review", ".hidden/review"):
        assert "error" in admin.settings("prompt-get", bad_prompt, ""), bad_prompt


def test_settings_memory_rejects_case_insensitive_index_name(gl_home, monkeypatch):
    """memory-set, memory-delete, memory-list, and ws_state.sync_memory protect and exclude MEMORY.md case-insensitively."""
    import ws_state
    from dash_rpc import admin

    mem = gl_home / "memory"
    mem.mkdir()
    index = mem / "MEMORY.md"
    index_body = "- [alpha](alpha.md) — Alpha note\n"
    index.write_text(index_body)
    (mem / "alpha.md").write_text("---\ndescription: Alpha note\n---\nKeep me\n")
    src = DashDataSource(MEMORY=mem)

    for variant in ("MEMORY", "memory", "Memory", "mEmOrY"):
        res_set = admin.settings("memory-set", variant, "---\ndescription: Boom\n---\nWipe", source=src)
        assert res_set == {"error": "bad note name"}, (variant, res_set)
        res_del = admin.settings("memory-delete", variant, "", source=src)
        assert res_del == {"error": "bad note name"}, (variant, res_del)

    assert index.read_text() == index_body
    listed = admin.settings("memory-list", "-", "", source=src)
    assert [n["name"] for n in listed["notes"]] == ["alpha"]

    ok = admin.settings("memory-set", "my-memory", "---\ndescription: Valid note\n---\nHello", source=src)
    assert "error" not in ok and sorted(n["name"] for n in ok["notes"]) == ["alpha", "my-memory"]

    # Mixed-case Memory.md on disk (in its own dir so it runs cleanly on case-insensitive macOS APFS too) is excluded by both memory-list and sync_memory
    mixed_mem = gl_home / "memory-mixed"
    mixed_mem.mkdir()
    (mixed_mem / "Memory.md").write_text("- [beta](beta.md) — Index entry\n")
    (mixed_mem / "beta.md").write_text("---\ndescription: Beta note\n---\nSearchable body\n")
    mixed_listed = admin.settings("memory-list", "-", "", source=DashDataSource(MEMORY=mixed_mem))
    assert [n["name"] for n in mixed_listed["notes"]] == ["beta"], mixed_listed

    monkeypatch.setattr(ws_state, "MEMORY", mixed_mem)
    with ws_state.index(gl_home / "mem-test.sqlite") as db:
        ws_state.sync_memory(db)
        indexed = [r[0] for r in db.execute("SELECT id FROM docs WHERE kind = 'note'").fetchall()]
    assert indexed == ["note:beta.md"], indexed


def test_tree_back_rpc_and_cli_roundtrip(tmp_path, monkeypatch):
    import subprocess
    import time
    from dash_rpc import trees

    monkeypatch.setenv("GREENLIGHT_HOME", str(tmp_path))
    now = int(time.time())
    (tmp_path / "visit.json").write_text(json.dumps({"seen": now - 7200}))
    (tmp_path / "last.json").write_text(json.dumps({"rows": [
        {"name": "billing", "path": "/w/acme/billing", "project": "acme/api", "forge": "github",
         "mr": {"iid": 7, "state": "merged", "title": "Bill", "merged_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 600))}}
    ]}))

    got = trees.tree_back("look")
    assert got["ok"] is True and got["away"] >= 7190
    assert [i["text"] for i in got["items"]] == ["billing merged"]

    env = {**os.environ, "GREENLIGHT_HOME": str(tmp_path)}
    p_look = subprocess.run([sys.executable, str(ROOT / "scripts" / "dash.py"), "tree", "back", "/center"],
                            input="look", text=True, capture_output=True, env=env, check=True)
    out_look = json.loads(p_look.stdout)
    assert out_look["ok"] is True and [i["text"] for i in out_look["items"]] == ["billing merged"]

    p_seen = subprocess.run([sys.executable, str(ROOT / "scripts" / "dash.py"), "tree", "back", "/center"],
                            input="seen", text=True, capture_output=True, env=env, check=True)
    out_seen = json.loads(p_seen.stdout)
    assert out_seen["ok"] is True and out_seen["items"] == [] and out_seen["away"] == 0
    assert json.loads((tmp_path / "visit.json").read_text())["seen"] >= now - 5
