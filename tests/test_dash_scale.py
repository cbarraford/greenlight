"""Operation budgets for dashboard refreshes. See bench_dashboard.py for timings."""
import functools
import json
import subprocess
from unittest.mock import patch

import dash
import prompt_store
import pytest
import trust
from bench_dashboard import seed


def test_frame_shares_display_data_and_refreshes_it(gl_home, monkeypatch):
    monkeypatch.setattr(dash.greenlight, "REPO_MAIN", {})
    live = seed(dash, 30, False)
    monkeypatch.setattr(dash, "autorun", lambda: {f"repo-{i}": {"ci": 0} for i in range(10)})
    monkeypatch.setattr(dash, "live_agents", lambda *, frame: live if frame else None)
    monkeypatch.setattr(dash, "mark_external", lambda rows: None)
    monkeypatch.setattr(dash, "host_metrics_now", lambda: None)
    with patch.object(dash.fullsend, "load", wraps=dash.fullsend.load) as loads, \
            patch.object(dash.greenlight, "lifecycle_doc", wraps=dash.greenlight.lifecycle_doc) as docs, \
            patch.object(prompt_store, "prompt_vals", side_effect=AssertionError("no agent moves")):
        first = dash._frame(True)
        assert len(first["pucks"]) == len(first["basement"]["trees"]) == 30
        assert all(p["full_send"] and p["full_send_since"] == 1 for p in first["pucks"])
        assert loads.call_count == 1
        assert sorted(c.args[0] for c in docs.call_args_list) == [f"org/repo-{i}" for i in range(10)]
        dash.fullsend.FILE.write_text(json.dumps({"members": {}}))
        with patch.object(dash.greenlight, "lifecycle_doc", return_value={
                "file": "new.md", "options": {}, "stages": [{"key": "custom", "owner": "me"}, {"key": "merge"}]}):
            second = dash._frame(True)
        assert loads.call_count == 2
        assert all(not p["full_send"] and p["step_meta"]["custom"]["owner"] == "me" for p in second["pucks"])
        assert all(t["steps"] == ["custom", "merge"] for t in second["basement"]["trees"])


def test_hook_arguments_are_independent_and_track_bypass(monkeypatch):
    monkeypatch.setattr(dash.harness, "conf", lambda name: {"bypass": True})
    flags = dash.harness.ask_hook("claude")
    flags.clear()
    assert json.loads(dash.harness.ask_hook("claude")[1])["skipDangerousModePermissionPrompt"]
    monkeypatch.setattr(dash.harness, "conf", lambda name: {"bypass": False})
    assert "skipDangerousModePermissionPrompt" not in json.loads(dash.harness.ask_hook("claude")[1])


def test_missing_first_checkout_does_not_hide_trusted_lifecycle(gl_home, monkeypatch):
    monkeypatch.setattr(dash.greenlight, "REPO_MAIN", {})
    seed(dash, 11, True)
    root = dash.greenlight.STATE
    checkout = root / "ws-10"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    (checkout / ".greenlight").mkdir()
    (checkout / ".greenlight" / "lifecycle.md").write_text("# Lifecycle\n")
    trust.allow(str(checkout))
    rows = json.loads((root / "last.json").read_text())["rows"]
    dash._seed_display_mains([rows[0], rows[10]], {})
    assert dash.greenlight.repo_main("org/repo-0") == str(checkout.resolve())
    assert dash.greenlight.lifecycle_doc("org/repo-0")["source"] == "repo"


def test_detail_matches_board_and_preserves_nested_session_ownership(gl_home, monkeypatch):
    monkeypatch.setattr(dash.greenlight, "REPO_MAIN", {})
    live = seed(dash, 30, False)
    monkeypatch.setattr(dash, "host_metrics_now", lambda: None)
    expected = dash.snapshot(full=True, live=live)["pucks"]
    with patch.object(dash, "agent_sessions", wraps=dash.agent_sessions) as sessions, \
            patch.object(dash, "progress", wraps=dash.progress) as progress, \
            patch.object(dash, "usage_now", side_effect=AssertionError("no board footer on detail")):
        actual = dash.snapshot(full=True, live=live, only_name="ws-0")
        assert actual["pucks"] == [p for p in expected if p["name"] == "ws-0"]
        assert progress.call_count == 1
        assert set(sessions.call_args.args[1]) == {w["path"] for w, _ in live.values()}
        assert dash.snapshot(full=True, live=live, only_name="gone")["pucks"] == []


def _paired_frame(monkeypatch, live):
    """Use the same isolated, native listing for Center and Basement."""
    monkeypatch.setattr(dash, "live_agents", lambda *, frame: live if frame else None)
    monkeypatch.setattr(dash, "mark_external", lambda rows: None)
    monkeypatch.setattr(dash, "host_metrics_now", lambda: None)
    monkeypatch.setattr(dash, "usage_now", lambda since=0: [])
    monkeypatch.setattr(dash, "basement_panes", lambda listing=None: {})
    monkeypatch.setattr(dash, "pane_events", list)
    monkeypatch.setattr(dash, "add_sessions", lambda *args, **kwargs: None)
    return lambda: dash._frame(True)


def test_placement_reuses_only_exact_project_docs_and_refreshes(gl_home, monkeypatch):
    from dashboard_rows import WorkspaceHosts

    gl = dash.greenlight
    live = seed(dash, 2, False)
    refresh = _paired_frame(monkeypatch, live)
    scan = gl_home / "last.json"
    rows = json.loads(scan.read_text())["rows"]
    rows[1]["project"] = "repo-0"
    scan.write_text(json.dumps({"ts": 1, "rows": rows}))
    modes = {"org/repo-0": "auto", "repo-0": "server"}
    monkeypatch.setattr(gl, "lifecycle_doc", lambda project: {
        "stages": [{"key": "merge"}], "options": {"host": modes.get(project, "server")}})
    monkeypatch.setattr(gl._repo_config, "override_for", lambda main, project: {"lifecycle": {"auto_merge": True}})
    original = WorkspaceHosts.misplaced
    with patch("time.time", return_value=1700000000):
        with patch.object(WorkspaceHosts, "misplaced", lambda self, r, w, doc: original(self, r, w)):
            expected = refresh()
        with patch.object(gl, "resolve_repo_host", wraps=gl.resolve_repo_host) as resolve:
            assert refresh() == expected
        options = {c.args[0]: c.kwargs["opts"] for c in resolve.call_args_list if c.kwargs.get("opts")}
        assert options["org/repo-0"]["host"] == "auto" and options["repo-0"]["host"] == "server"
        assert gl.repo_auto_merge(options["org/repo-0"])
        modes["repo-0"] = "mac"
        assert gl.repo_host_mode("repo-0") == "mac"
        with patch.object(gl, "resolve_repo_host", wraps=gl.resolve_repo_host) as resolve:
            refresh()
        assert any(c.args == ("repo-0",) and (c.kwargs.get("opts") or {}).get("host") == "mac" for c in resolve.call_args_list)


def test_placement_checks_each_main_path_for_auto_hosts(gl_home, monkeypatch):
    from dashboard_rows import WorkspaceHosts

    hosts = WorkspaceHosts({})
    hosts.main_paths = {"first": "/app", "second": "/lib"}
    monkeypatch.setattr(dash.greenlight, "needs_mac_reason", lambda path: "Xcode project" if path == "/app" else None)
    for repo in hosts.main_paths:
        hosts.misplaced({"project": "org/app"}, {"repo": repo}, {"options": {"host": "auto"}})
    assert hosts.targets == {("org/app", "/app"): "mac", ("org/app", "/lib"): "server"}


def test_both_views_follow_card_replacements_and_removals(gl_home, monkeypatch):
    live = seed(dash, 5, False, populated=True)
    refresh = _paired_frame(monkeypatch, live)
    card = dash.ws_state.path("ws-0")

    def stewards(frame):
        return {r["path"] for r in frame["pucks"] if r.get("steward")}, {
            r["path"] for r in frame["basement"]["trees"] if r.get("steward")}

    assert stewards(refresh()) == (set(), set())
    tmp = card.with_suffix(".tmp")
    tmp.write_text(json.dumps({"ws": "ws-0", "id": "ws-0", "steward": True}))
    tmp.replace(card)
    wanted = {live["ws-0"][0]["path"]}
    assert stewards(refresh()) == (wanted, wanted)
    card.write_text("{")
    assert stewards(refresh()) == (set(), set())
    card.unlink()
    assert stewards(refresh()) == (set(), set())


def test_name_collision_does_not_transfer_stewardship(gl_home, monkeypatch):
    live = seed(dash, 3, False)
    refresh = _paired_frame(monkeypatch, live)
    scan = gl_home / "last.json"
    raw = json.loads(scan.read_text())
    raw["rows"][1]["name"] = live["ws-1"][0]["displayName"] = "ws-0"
    scan.write_text(json.dumps(raw))
    dash.ws_state.DIR.mkdir(exist_ok=True)
    dash.ws_state.path("ws-0").write_text(json.dumps({"ws": "ws-0", "id": "ws-1", "steward": True}))
    frame = refresh()
    for rows in [frame["pucks"], frame["basement"]["trees"]]:
        assert [r["path"] for r in rows if r.get("steward")] == [live["ws-1"][0]["path"]]
    assert not dash.ws_state.owner_file("ws-1").exists()


def test_page_and_suggestion_reuse_the_current_card_without_a_second_scan(gl_home, monkeypatch):
    live = seed(dash, 40, False, populated=True)
    refresh = _paired_frame(monkeypatch, live)
    name = "ws-0"
    failed = [f"attempt {i}" for i in range(7)]
    card = dash.ws_state.path(name)
    card.write_text(json.dumps({"ws": name, "id": name, "failed_approaches": failed}))
    with patch.object(dash.ws_state, "current_key", side_effect=AssertionError("no second scan")), \
            patch.object(dash, "git_facts", return_value={}), \
            patch.object(dash, "mr_facts", return_value={"pipeline": "failed"}) as forge, \
            patch.object(dash.greenlight, "verify_status", return_value=None), \
            patch.object(dash, "ask", return_value="Check\nCheck the logs.") as ask:
        assert "attempt 0" not in json.dumps(refresh())
        assert dash.facts(name)["failed_approaches"] == failed[:5]
        card.write_text(json.dumps({"ws": name, "id": name, "failed_approaches": ["new attempt"]}))
        assert dash.suggest(name)["prompt"] == "Check the logs."
        assert "new attempt" in ask.call_args.args[0] and "attempt 0" not in ask.call_args.args[0]
        assert forge.call_count == 2
        card.write_text(json.dumps({"ws": name, "id": name, "failed_approaches": {"bad": "shape"}}))
        assert "failed_approaches" not in dash.facts(name)
        card.write_text(json.dumps({"ws": name, "id": name, "failed_approaches": failed}))
        scan = gl_home / "last.json"
        raw = json.loads(scan.read_text())
        raw["rows"][1]["name"] = live["ws-1"][0]["displayName"] = name
        scan.write_text(json.dumps(raw))
        assert "failed_approaches" not in dash.facts(name)


def test_frame_resolves_launch_trust_individually(gl_home, monkeypatch):
    live = seed(dash, 3, False)
    refresh = _paired_frame(monkeypatch, live)
    allowed = {live["ws-2"][0]["path"]}
    monkeypatch.setattr(dash.harness, "trust", lambda name, cwd, **kw: ["allowed"] if cwd in allowed else [])
    for _ in range(2):
        frame = refresh()
        assert {w["path"] for w in frame["basement"]["trees"] if "allowed" in w["flags"]} == allowed
        allowed.clear()


def test_one_scan_route_and_pane_listing_per_refresh(gl_home, monkeypatch):
    import ade_basement

    live = seed(dash, 40, False, populated=True)
    refresh = _paired_frame(monkeypatch, live)
    monkeypatch.setattr(dash, "basement_panes", lambda listing=None: ade_basement.pane_states(listing))
    with patch.object(ade_basement, "panes", return_value=[]) as listing, \
            patch.object(dash, "_load_last_json", wraps=dash._load_last_json) as scans, \
            patch.object(dash, "autorun", return_value={}) as prefs, \
            patch.object(dash.harness, "order_by_availability", wraps=dash.harness.order_by_availability) as routes, \
            patch.object(dash.harness, "binary", side_effect=AssertionError("display needs no binary lookup")), \
            patch.object(dash.ws_state, "_read_cached_card_entry", wraps=dash.ws_state._read_cached_card_entry) as cards:
        for i in (1, 2):
            frame = refresh()
            assert frame["basement"]["listOk"]
            assert len(frame["pucks"]) == len(frame["basement"]["trees"]) == len(live)
            assert scans.call_count == listing.call_count == routes.call_count == prefs.call_count == i
            assert cards.call_count == i * len(live)


def test_frame_missing_page_and_suggestion_directories_are_not_sticky(gl_home, monkeypatch):
    live = seed(dash, 4, False)
    refresh = _paired_frame(monkeypatch, live)
    first = refresh()["pucks"][0]
    assert first["puck"] is None and first["suggestion"] is None
    name = first["name"]
    dash._write_json(dash.DASH / "pages" / f"{name}.json", {"layout": {"puck": {"widget": "text"}}})
    dash._write_json(dash.DASH / "suggest" / f"{name}.json",
                     {"key": first["suggest_key"], "label": "Check", "prompt": "Show tests", "advice": "Next"})
    with patch.object(dash, "cached_suggest", wraps=dash.cached_suggest) as suggestions:
        frame = refresh()
        assert suggestions.call_count == len(live)
    assert frame["pucks"][0]["puck"] == {"widget": "text"}
    assert frame["pucks"][0]["suggestion"]["label"] == "Check"
    (dash.DASH / "suggest" / f"{name}.json").unlink()
    assert refresh()["pucks"][0]["suggestion"] is None


def test_two_repos_workspaces_of_one_name_have_a_page_each(gl_home, monkeypatch):
    live = seed(dash, 3, False)
    root = dash.greenlight.STATE
    doc = json.loads((root / "last.json").read_text())
    for i in (0, 1):
        doc["rows"][i]["name"] = live[f"ws-{i}"][0]["displayName"] = "fix-login"
    (root / "last.json").write_text(json.dumps(doc))
    monkeypatch.setattr(dash, "snapshot", functools.partial(dash.snapshot, live=live))
    monkeypatch.setattr(dash, "mr_facts", lambda *a: {})
    monkeypatch.setattr(dash, "git_facts", lambda path: {"at": path})
    paths = [doc["rows"][i]["path"] for i in range(3)]
    layouts = [{"puck": {"widget": "text", "props": {"text": p}}, "tiles": [], "wide": None} for p in paths]
    for path, layout in zip(paths[:2], layouts, strict=False):
        with patch.object(dash, "design", return_value=layout) as design:
            got = dash.page("fix-login", path=path)
        assert design.call_count == 1 and got["layout"] == layout
        assert got["facts"]["puck"]["path"] == got["facts"]["git"]["at"] == path
    with patch.object(dash, "design", side_effect=AssertionError("the twin's page threw this one's layout away")):
        assert [dash.page("fix-login", path=p)["layout"] for p in paths[:2]] == layouts[:2]
        assert [p["puck"] for p in dash.snapshot()["pucks"]] == [layouts[0]["puck"], layouts[1]["puck"], None]
    with pytest.raises(SystemExit):  # its worktree went: not the other one's page
        dash.page("fix-login", path="/gone")
    with patch.object(dash, "design", return_value=layouts[2]):
        dash.page("ws-2", path=paths[2])
    assert (dash.DASH / "pages" / "ws-2.json").exists()  # a name of its own keeps the file it had


def test_temporary_tmux_outage_does_not_poison_next_frame(gl_home, monkeypatch):
    import ade_basement

    refresh = _paired_frame(monkeypatch, seed(dash, 4, False))
    with patch.object(ade_basement, "panes", side_effect=[OSError(), []]) as listing:
        assert not refresh()["basement"]["listOk"]
        assert refresh()["basement"]["listOk"]
        assert listing.call_count == 2


def test_registered_projects_share_lookups_but_ambiguity_still_fails_closed(gl_home, tmp_path, monkeypatch):
    import ade_basement as ab

    repos = [str(tmp_path / f"root-{i}") for i in range(4)]
    names = {root: f"org/project-{i}" for i, root in enumerate(repos)}
    monkeypatch.setattr(ab, "saved", lambda: repos)
    monkeypatch.setattr(trust, "main_of", lambda path: path)
    monkeypatch.setattr(dash.greenlight, "REPO_MAIN", {})
    with patch.object(ab, "_forge_path", side_effect=names.get) as lookup:
        frame = dash.DisplayFrame()
        assert [dash.greenlight.repo_main(p, remotes=frame.remotes) for p in names.values()] == repos
        assert lookup.call_count == len(repos)
        names[repos[1]] = names[repos[0]]
        dash.greenlight.REPO_MAIN.clear()
        assert dash.greenlight.repo_main(names[repos[0]], remotes=dash.DisplayFrame().remotes) is None
        assert lookup.call_count == 2 * len(repos)


def test_both_views_consume_the_same_default_branch_resolution(gl_home, monkeypatch):
    live = seed(dash, 5, False)
    refresh = _paired_frame(monkeypatch, live)
    with patch.object(dash.greenlight, "base_branches", return_value={}) as bases:
        for count in (1, 2):
            result = refresh()
            assert len(result["pucks"]) == len(result["basement"]["trees"]) == 5
            assert bases.call_count == count
