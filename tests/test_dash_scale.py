"""Operation budgets for dashboard refreshes. See bench_dashboard.py for timings."""
import json
import subprocess
from unittest.mock import patch

import dash
import prompt_store
import trust
from bench_dashboard import seed


def test_frame_shares_display_data_and_refreshes_it(gl_home, monkeypatch):
    monkeypatch.setattr(dash.greenlight, "REPO_MAIN", {})
    live = seed(dash, 30, False)
    monkeypatch.setattr(dash, "autorun", lambda: {f"repo-{i}": {"ci": 0} for i in range(10)})
    monkeypatch.setattr(dash, "live_agents", lambda: live)
    monkeypatch.setattr(dash, "ades", lambda: ["native"])
    monkeypatch.setattr(dash.ade, "is_native", lambda: True)
    monkeypatch.setattr(dash, "mark_external", lambda rows: None)
    monkeypatch.setattr(dash, "host_metrics_now", lambda: None)
    with patch.object(dash.fullsend, "load", wraps=dash.fullsend.load) as loads, \
            patch.object(dash.greenlight, "lifecycle_doc", wraps=dash.greenlight.lifecycle_doc) as docs, \
            patch.object(prompt_store, "prompt_vals", side_effect=AssertionError("no agent moves")):
        first = dash._frame(True)
        assert len(first["pucks"]) == len(first["basement"]["trees"]) == 30
        assert all(p["full_send"] and p["full_send_since"] == 1 for p in first["pucks"])
        assert loads.call_count == 1
        checks = [c for c in docs.call_args_list if c.args[0] == "org/repo-0"]
        # resolve_repo_host also reads the lifecycle once per project.
        assert 1 <= len(checks) <= 2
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
