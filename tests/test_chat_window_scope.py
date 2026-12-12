#!/usr/bin/env python3
"""A chat window's project pick scopes Chief: the BOARD, its header, `dash.py forge`, memory notes and `peers.py boards`
(python3 -m pytest tests/test_chat_window_scope.py). The window picks only the `app` repo; the scan also knows `ledger`."""
import contextlib, io, json, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo")  # before greenlight: never the real ~/.greenlight
import chat
import dash
import peers
import window_scope
import ws_state

WINDOW = {"paths": ["/w/app-fix"], "repos": ["app"]}


def _row(name, project, path, ref):
    return {"id": f"id-{name}", "name": name, "path": path, "branch": name, "project": project, "forge": "gitlab",
            "goal": f"Merge {ref}", "comment": "", "mr": {"iid": int(ref[1:]), "ref": ref, "web_url": f"https://gitlab.com/{project}/-/merge_requests/{ref[1:]}",
                                                         "title": name, "state": "opened", "sha": "abc", "target_branch": "main"},
            "next": {"step": "review", "owner": "me", "action": "Review it"}, "agent": {"state": "none", "type": None, "last": ""}}


ROWS = [_row("app-fix", "octo/app", "/w/app-fix", "!1"), _row("app-new", "octo/app", "/w/app-new", "!2"),
        _row("far-fix", "chain/ledger", "/w/far-fix", "!3")]
LIVE = {r["id"]: ({"path": r["path"], "repo": r["project"].rsplit("/", 1)[-1], "branch": r["branch"], "agents": []}, {}) for r in ROWS}


def _scan(monkeypatch, tmp_path):
    monkeypatch.setattr(dash.greenlight, "STATE", tmp_path)
    (tmp_path / "last.json").write_text(json.dumps({"ts": 1, "rows": ws_state.keyed([dict(r) for r in ROWS], migrate=False)}))
    monkeypatch.setattr(dash, "live_agents", lambda: LIVE)
    monkeypatch.setattr(peers, "peers", list)


def test_board_keeps_window_and_names_its_projects(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    text, allow = dash.board(with_ids=True)
    assert "app-fix" in text and "app-new" in text and "far-fix" not in text  # app-new: in the window's repo, made after it listed paths
    assert allow.projects == ["octo/app"] and allow.outside == ["chain/ledger"]  # `app` is octo/app's: named once
    assert "far-fix" in dash.board(only=False)  # --all: the user asked past the window
    monkeypatch.delenv("GREENLIGHT_ONLY")
    _, every = dash.board(with_ids=True)
    assert every.projects is None and every.outside is None


def test_quick_board_reuses_dashboard_sample_with_scope_and_expiry(monkeypatch, tmp_path, capsys):
    _scan(monkeypatch, tmp_path)
    scan = tmp_path / "last.json"
    os.utime(scan, (95, 95))
    now = [100]
    monkeypatch.setattr(dash.time, "time", lambda: now[0])
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    monkeypatch.setattr(dash, "snapshot", lambda **kw: {"pucks": []})
    monkeypatch.setattr(dash, "trees_payload", lambda *a: {})
    sampled = {}
    for r in ROWS:
        w = LIVE[r["id"]][0] | {"displayName": r["name"]}
        agent = {"state": "working", "lastAssistantMessage": "example transcript"} if r["name"] == "app-fix" else {}
        sampled[r["id"]] = (w | {"agents": [agent] if agent else []}, agent)
    monkeypatch.setattr(dash, "live_agents", lambda *, frame: sampled if frame else None)
    dash._frame(with_trees=True)
    dash._remember_board_agents(LIVE, 99)  # an older listing that finished late must not win
    cached = tmp_path / "dash" / "board-agents.json"
    assert "example transcript" not in cached.read_text() and cached.stat().st_mode & 0o777 == 0o600

    live_reads = []
    monkeypatch.setattr(dash, "live_agents", lambda: live_reads.append(True) or LIVE)
    monkeypatch.setattr(sys, "argv", ["dash.py", "board", "--quick"])
    dash.main()
    output = capsys.readouterr().out
    assert "Local worktree sample" in output and "agent working" in output and "far-fix" not in output
    note = chat.board_note("status", "k", {"key": "k", "board": None, "lines": {}, "context": {}})
    assert "worktrees sampled at" in note and "agent working" in note and not live_reads
    assert "agent working" not in dash.board() and len(live_reads) == 1

    now[0] = 103
    os.utime(scan, (102, 102))  # a newer scan may contain a worktree the sample never saw
    assert dash.board(with_ids=True, quick=True)[1].observed is None and len(live_reads) == 2
    now[0] = 120
    assert dash.board(with_ids=True, quick=True)[1].observed is None and len(live_reads) == 3


def test_board_note_header_scopes_the_conversation(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    note = chat.board_note("what needs my attention?", "k", seen)
    head = note.splitlines()[0]
    assert head.endswith("only the window the user is in; its projects: octo/app):") and "chain/ledger" not in note, note
    assert "far-fix" not in note


def test_unscanned_host_still_tells_chief_its_window(monkeypatch, tmp_path):
    monkeypatch.setattr(dash.greenlight, "STATE", tmp_path)  # no last.json yet
    monkeypatch.setattr(dash, "live_agents", lambda: None)
    monkeypatch.setattr(peers, "peers", list)
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    note = chat.board_note("status", "k", {"key": "k", "board": None, "lines": {}, "context": {}})
    assert "only the window the user is in; its projects: app" in note and "(no workspaces in this window)" in note, note


def test_board_note_resends_header_when_the_pick_changes(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    chat.board_note("status", "k", seen)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps({"paths": [], "repos": ["ledger"]}))
    note = chat.board_note("status", "k", seen)
    assert "its projects: chain/ledger):" in note and "far-fix" in note and "app-fix" not in note, note


def _forge_items(monkeypatch):
    def gl(path):
        if "reviewer_username" in path:
            return [{"iid": 9, "source_branch": "b", "references": {"full": "chain/ledger!9"}, "title": "Other review",
                     "web_url": "https://gitlab.com/chain/ledger/-/merge_requests/9", "updated_at": ""}]
        if "author_username" in path:
            return [{"iid": 1, "source_branch": "b", "references": {"full": "octo/app!1"}, "title": "App fix",
                     "web_url": "https://gitlab.com/octo/app/-/merge_requests/1", "updated_at": ""},
                    {"iid": 4, "source_branch": "b", "references": {"full": "chain/ledger!4"}, "title": "Other own",
                     "web_url": "https://gitlab.com/chain/ledger/-/merge_requests/4", "updated_at": ""}]
        if path.startswith("issues"):
            return [{"iid": 5, "references": {"full": "chain/ledger#5"}, "title": "Other issue", "web_url": "https://gitlab.com/chain/ledger/-/issues/5",
                     "updated_at": "", "labels": []},
                    {"iid": 6, "references": {"full": "octo/app#6"}, "title": "App issue", "web_url": "https://gitlab.com/octo/app/-/issues/6",
                     "updated_at": "", "labels": []}]
        if path.startswith("projects/"):
            return [{"iid": 4, "source_branch": "b", "references": {"full": "chain/ledger!4"}, "title": "Other own",
                     "web_url": "https://gitlab.com/chain/ledger/-/merge_requests/4", "updated_at": ""}] if "merge_requests" in path else []
        return []
    monkeypatch.setattr(dash.greenlight, "gl", gl)
    monkeypatch.setattr(dash.greenlight, "pid", lambda p: p.replace("/", "%2F"))
    monkeypatch.setattr(dash.greenlight, "gh", lambda *a: (_ for _ in ()).throw(RuntimeError("no gh")))


def test_forge_lists_only_the_window_projects(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    _forge_items(monkeypatch)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    out = dash.forge()
    assert "App fix" in out and "App issue" in out and "workspace: app-fix" in out, out
    assert "Other" not in out and "chain/ledger" not in out, out
    assert "(3 more in projects outside this window: `dash.py forge --all` lists them, only when the user asks past it)" in out
    every = dash.forge(only=False)
    assert "Other review" in every and "Other own" in every and "Other issue" in every and "outside this window" not in every
    assert "Other own" in dash.forge("chain/ledger")  # a repo the user names: asked for, so it lists
    monkeypatch.delenv("GREENLIGHT_ONLY")
    assert "Other review" in dash.forge()  # no window: everything, as before


def test_forge_cli_all(monkeypatch, tmp_path, capsys):
    _scan(monkeypatch, tmp_path)
    _forge_items(monkeypatch)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    monkeypatch.setattr(sys, "argv", ["dash.py", "forge", "--all"])
    dash.main()
    assert "Other review" in capsys.readouterr().out
    monkeypatch.setattr(sys, "argv", ["dash.py", "forge"])
    dash.main()
    assert "Other review" not in capsys.readouterr().out


def test_memory_notes_about_other_projects_stay_out(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    notes = [{"id": "note:ledger-loop.md", "kind": "note", "name": "ledger-loop.md", "score": 1, "text": "the ledger review bot keeps unassigning"},
             {"id": "note:app-release.md", "kind": "note", "name": "app-release.md", "score": 1, "text": "octo/app releases on Fridays"},
             {"id": "note:both.md", "kind": "note", "name": "both.md", "score": 1, "text": "app and ledger share a CI runner"},
             {"id": "note:general.md", "kind": "note", "name": "general.md", "score": 1, "text": "push gate needs a goal"}]
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: notes)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    note = chat.board_note("what needs my attention?", "k", seen)
    assert "ledger-loop.md" not in note and "app-release.md" in note and "both.md" in note and "general.md" in note, note
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}  # the board failed: the scope is still looked up
    assert "ledger-loop.md" not in chat.context_note("status", "", seen)
    monkeypatch.delenv("GREENLIGHT_ONLY")
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    assert "ledger-loop.md" in chat.board_note("what needs my attention?", "k", seen)  # no window: every note


def test_in_window_note_word_edges():
    terms = (["octo/viewer", "viewer"], ["chain/node-runner", "chain/ledger"])
    assert not chat.in_window_note("ledger CI flakes", terms)
    assert not chat.in_window_note("bump node-runner chart", terms)
    assert chat.in_window_note("viewer-dev runs on the build box", terms)  # no other project named
    assert chat.in_window_note("node run timing", terms)
    assert chat.in_window_note("anything at all", None)


def test_peers_boards_text_keeps_the_window(monkeypatch, capsys):
    got = {"buildbox": {"at": 1, "rows": [
        {"name": "app-far", "ref": "!7", "project": "octo/app", "step": "review", "owner": "me", "path": "/r/app-far", "repo": "app"},
        {"name": "far-far", "ref": "!8", "project": "chain/ledger", "step": "review", "owner": "me", "path": "/r/far-far", "repo": "ledger"}]}}
    monkeypatch.setattr(peers, "boards", lambda refresh=False: got)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    assert peers.main(["boards"]) == 0
    out = capsys.readouterr().out
    assert "app-far" in out and "far-far" not in out and "1 outside this window: --all lists them" in out, out
    assert peers.main(["boards", "--all"]) == 0
    assert "far-far" in capsys.readouterr().out
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):  # --json is another host's feed, never the chat's: whole
        assert peers.main(["boards", "--json"]) == 0
    assert "far-far" in buf.getvalue()
    monkeypatch.setenv("GREENLIGHT_ONLY", "\"not a pick\"")
    assert peers.main(["boards"]) == 0 and "far-far" in capsys.readouterr().out  # a malformed pick: every one, no crash


def test_peer_board_run_carries_the_window(monkeypatch):
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    line = peers.remote("dash.py", ["board"])
    assert "GREENLIGHT_ONLY='" in line and line.index("GREENLIGHT_ONLY") < line.index("python3"), line
    assert "GREENLIGHT_ONLY" not in peers.remote("greenlight.py", ["ade", "worktree", "ps"])
    monkeypatch.delenv("GREENLIGHT_ONLY")
    assert "GREENLIGHT_ONLY" not in peers.remote("dash.py", ["board"])


def test_common_word_repos_never_hide_window_notes():
    terms = (["octo/viewer"], ["acme/app", "acme/api", "acme/docs", "chain/ledger"])
    assert chat.in_window_note("The Mac app restarts the tmux server", terms)
    assert chat.in_window_note("Edit app/Sources/Core.swift and docs/README.md", terms)
    assert chat.in_window_note("api keys rotate weekly", terms)
    assert not chat.in_window_note("the acme/app deploy needs a token", terms)  # its forge path still names it
    assert not chat.in_window_note("ledger CI flakes on Mondays", terms)
    assert chat.in_window_note("ledger CI flakes on Mondays", terms, query="why is ledger CI red?")  # the user asked about it


def test_note_about_a_project_the_user_names_comes_in(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    note = {"id": "note:ledger-loop.md", "kind": "note", "name": "ledger-loop.md", "score": 1, "text": "the ledger review bot keeps unassigning"}
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [note])
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    assert "ledger-loop.md" in chat.board_note("is the ledger bot loop fixed?", "k", {"key": "k", "board": None, "lines": {}, "context": {}})


def test_same_repo_name_in_two_orgs_stays_apart():
    rows = [{"project": "orgA/app", "path": "/w/a", "repo": "app"}, {"project": "orgB/app", "path": "/w/b", "repo": "app-b"}]
    inside, outside = window_scope.window_projects(rows, {"paths": ["/w/a"], "repos": ["app"]})
    assert inside == ["orgA/app"] and outside == ["orgB/app"]
    assert not window_scope.project_in("orgB/app", inside) and window_scope.project_in("OrgA/App", inside)
    inside, _ = window_scope.window_projects([], {"paths": [], "repos": ["app"]})  # no workspace yet: matched by name
    assert inside == ["app"] and window_scope.project_in("orgB/APP", inside)


def test_peer_projects_count_for_the_window(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    monkeypatch.setattr(peers, "peers", lambda: ["buildbox"])
    monkeypatch.setattr(peers, "read_cache", lambda: {"peers": {"buildbox": {"at": 1, "rows": [
        {"name": "far-only", "project": "chain/vault", "path": "/r/far-only", "repo": "vault"},
        {"name": "app-far", "project": "octo/app", "path": "/r/app-far", "repo": "app"}]}}})
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    inside, outside = dash.window_scope_projects()
    assert inside == ["octo/app"] and outside == ["chain/ledger", "chain/vault"]
    assert not chat.in_window_note("vault backups run nightly", (inside, outside))
