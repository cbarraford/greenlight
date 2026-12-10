#!/usr/bin/env python3
"""A chat window's project pick scopes Chief: the BOARD, its header, `dash.py forge`, memory notes and `peers.py boards`
(python3 -m pytest tests/test_chat_window_scope.py). The window picks only the `app` repo; the scan also knows `other`."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import os, tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo")  # before greenlight: never the real ~/.greenlight
import contextlib, io, json
import chat
import dash
import peers
import ws_state

WINDOW = {"paths": ["/w/app-fix"], "repos": ["app"]}


def _row(name, project, path, ref):
    return {"id": f"id-{name}", "name": name, "path": path, "branch": name, "project": project, "forge": "gitlab",
            "goal": f"Merge {ref}", "comment": "", "mr": {"iid": int(ref[1:]), "ref": ref, "web_url": f"https://gitlab.com/{project}/-/merge_requests/{ref[1:]}",
                                                         "title": name, "state": "opened", "sha": "abc", "target_branch": "main"},
            "next": {"step": "review", "owner": "me", "action": "Review it"}, "agent": {"state": "none", "type": None, "last": ""}}


ROWS = [_row("app-fix", "octo/app", "/w/app-fix", "!1"), _row("app-new", "octo/app", "/w/app-new", "!2"),
        _row("far-fix", "chain/other", "/w/far-fix", "!3")]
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
    assert allow.projects == ["app", "octo/app"] and allow.outside == ["chain/other"]
    assert "far-fix" in dash.board(only=False)  # --all: the user asked past the window
    monkeypatch.delenv("GREENLIGHT_ONLY")
    _, every = dash.board(with_ids=True)
    assert every.projects is None and every.outside is None


def test_board_note_header_scopes_the_conversation(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    note = chat.board_note("what needs my attention?", "k", seen)
    head = note.splitlines()[0]
    assert "only the window the user is in; its projects: app, octo/app" in head and "chain/other" not in note, note
    assert "far-fix" not in note
    assert "only when the user explicitly asks about other projects" in chat.PROMPT  # the scope holds past the first BOARD
    assert "`dash.py forge --all` every project, only when the user asks past the window" in chat.PROMPT


def test_board_note_resends_header_when_the_pick_changes(monkeypatch, tmp_path):
    _scan(monkeypatch, tmp_path)
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: [])
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    chat.board_note("status", "k", seen)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps({"paths": [], "repos": ["other"]}))
    note = chat.board_note("status", "k", seen)
    assert "its projects: chain/other, other" in note and "far-fix" in note and "app-fix" not in note, note


def _forge_items(monkeypatch):
    def gl(path):
        if "reviewer_username" in path:
            return [{"iid": 9, "source_branch": "b", "references": {"full": "chain/other!9"}, "title": "Other review",
                     "web_url": "https://gitlab.com/chain/other/-/merge_requests/9", "updated_at": ""}]
        if "author_username" in path:
            return [{"iid": 1, "source_branch": "b", "references": {"full": "octo/app!1"}, "title": "App fix",
                     "web_url": "https://gitlab.com/octo/app/-/merge_requests/1", "updated_at": ""},
                    {"iid": 4, "source_branch": "b", "references": {"full": "chain/other!4"}, "title": "Other own",
                     "web_url": "https://gitlab.com/chain/other/-/merge_requests/4", "updated_at": ""}]
        if path.startswith("issues"):
            return [{"iid": 5, "references": {"full": "chain/other#5"}, "title": "Other issue", "web_url": "https://gitlab.com/chain/other/-/issues/5",
                     "updated_at": "", "labels": []},
                    {"iid": 6, "references": {"full": "octo/app#6"}, "title": "App issue", "web_url": "https://gitlab.com/octo/app/-/issues/6",
                     "updated_at": "", "labels": []}]
        if path.startswith("projects/"):
            return [{"iid": 4, "source_branch": "b", "references": {"full": "chain/other!4"}, "title": "Other own",
                     "web_url": "https://gitlab.com/chain/other/-/merge_requests/4", "updated_at": ""}] if "merge_requests" in path else []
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
    assert "Other" not in out and "chain/other" not in out, out
    assert "(3 more in projects outside this window: `dash.py forge --all` lists them, only when the user asks past it)" in out
    every = dash.forge(only=False)
    assert "Other review" in every and "Other own" in every and "Other issue" in every and "outside this window" not in every
    assert "Other own" in dash.forge("chain/other")  # a repo the user names: asked for, so it lists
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
    notes = [{"id": "note:other-loop.md", "kind": "note", "name": "other-loop.md", "score": 1, "text": "the other review bot keeps unassigning"},
             {"id": "note:app-release.md", "kind": "note", "name": "app-release.md", "score": 1, "text": "octo/app releases on Fridays"},
             {"id": "note:both.md", "kind": "note", "name": "both.md", "score": 1, "text": "app and other share a CI runner"},
             {"id": "note:general.md", "kind": "note", "name": "general.md", "score": 1, "text": "push gate needs a goal"}]
    monkeypatch.setattr(ws_state, "top", lambda *a, **kw: notes)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    note = chat.board_note("what needs my attention?", "k", seen)
    assert "other-loop.md" not in note and "app-release.md" in note and "both.md" in note and "general.md" in note, note
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}  # the board failed: the scope is still looked up
    assert "other-loop.md" not in chat.context_note("status", "", seen)
    monkeypatch.delenv("GREENLIGHT_ONLY")
    seen = {"key": "k", "board": None, "lines": {}, "context": {}}
    assert "other-loop.md" in chat.board_note("what needs my attention?", "k", seen)  # no window: every note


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
        {"name": "far-far", "ref": "!8", "project": "chain/other", "step": "review", "owner": "me", "path": "/r/far-far", "repo": "other"}]}}
    monkeypatch.setattr(peers, "boards", lambda refresh=False: got)
    monkeypatch.setenv("GREENLIGHT_ONLY", json.dumps(WINDOW))
    assert peers.main(["boards"]) == 0
    out = capsys.readouterr().out
    assert "app-far" in out and "far-far" not in out and "1 outside this window: --all lists them" in out, out
    assert peers.main(["boards", "--all"]) == 0
    assert "far-far" in capsys.readouterr().out
    monkeypatch.delenv("GREENLIGHT_ONLY")
    with contextlib.redirect_stdout(io.StringIO()):
        assert peers.main(["boards", "--json"]) == 0
