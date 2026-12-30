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
    for bad in ("'", '"', "$", "`", ";", "&", "|", "\\", "\t", "\n", "*", "<"):
        assert not dash.TREE_PATH_RE.match(f"/w/a{bad}b") and not dash.NAME_RE.match(f"a{bad}b"), bad
        assert not dash.TREE_PATH_RE.match(f"/w/a{bad}") and not dash.NAME_RE.match(f"a{bad}"), bad
    monkeypatch.setattr(dash, "tree_info", lambda p: {"asked": p})
    monkeypatch.setattr(dash, "tree_session", lambda p: {})
    dash.main(["tree", "info", "/w/my folder/app"])
    assert json.loads(capsys.readouterr().out)["asked"] == "/w/my folder/app"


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

    key = page_design.suggest_key(rows[0], {}, None, {})
    assert key == page_design.suggest_key(rows[1], {}, None, {})
    pucks = [
        {"name": "fix-ci", "path": str(p_a), "page_id": f"fix-ci@{ws_state.digest(str(p_a))}", "sig": "sA", "suggest_key": key, "advice": ""},
        {"name": "fix-ci", "path": str(p_b), "page_id": f"fix-ci@{ws_state.digest(str(p_b))}", "sig": "sB", "suggest_key": key, "advice": ""},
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


def test_steward_confirm_ping_isolation_and_concurrent_race(monkeypatch, tmp_path):
    import fullsend
    import greenlight
    import orchestrate
    import ws_state
    from dash_rpc import admin

    home = tmp_path / "gl-home"
    home.mkdir()
    monkeypatch.setenv("GREENLIGHT_HOME", str(home))
    monkeypatch.setattr(greenlight, "STATE", home)
    monkeypatch.setattr(ws_state, "DIR", home / "ws")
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
    open_pings = {
        "@drift:repo:old111": 100,
        "@drift:repo:fix-ci:other222": 100,
        "@drift:repo:new333": 9_999_999_999,  # newer than confirm started (simulated concurrent _act_drift)
    }
    resolved: list[str] = []
    monkeypatch.setattr(greenlight, "pinged", lambda: dict(open_pings))
    monkeypatch.setattr(greenlight, "resolve", lambda pk, _why: (resolved.append(pk), open_pings.pop(pk, None)))

    # Idempotent confirm on card `repo` closes ONLY its older orphan ping, NEVER `repo:fix-ci` or newer concurrent ping
    out = admin.steward_op("confirm", "repo", path=str(p_repo))
    assert out["ok"] is True
    assert resolved == ["@drift:repo:old111"]
    assert "@drift:repo:fix-ci:other222" in open_pings
    assert "@drift:repo:new333" in open_pings

    # Active drift confirm closes ONLY the exact ping_key returned by confirm_drift
    with ws_state.lock():
        c = ws_state.load("repo")
        c["steward_drift"] = {"kind": "head_changed", "sha": "deadbeef", "old_value": "11112222", "ping_key": "@drift:repo:active444", "ts": 200}
        ws_state.save(c)
    open_pings["@drift:repo:active444"] = 200
    resolved.clear()
    admin.steward_op("confirm", "repo", path=str(p_repo))
    assert resolved == ["@drift:repo:active444"]
    assert "@drift:repo:new333" in open_pings

    # orchestrate._act_confirm_drift is a silent no-op if drift was already cleared concurrently
    monkeypatch.setattr(fullsend, "is_member", lambda _r: True)
    before_act = len(ws_state.load("repo")["activity"])
    assert orchestrate._act_confirm_drift(rows[0], "repo") == []
    assert len(ws_state.load("repo")["activity"]) == before_act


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

    # _cli_named_ws handles --path with missing or invalid workspace name cleanly (no IndexError / bypass)
    assert dash._cli_named_ws(["suggest", "--path", str(tmp_path)]) is False
    assert dash._cli_named_ws(["transcript", "--path", str(tmp_path)]) is False
    assert dash._cli_named_ws(["suggest", "--path", str(tmp_path), "bad\nname"]) is False
    assert dash._cli_named_ws(["suggest", "--path", str(tmp_path), "--model", "x"]) is False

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

