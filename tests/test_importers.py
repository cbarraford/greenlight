"""importers.py: read-only one-shot imports of another ADE's repos and goals into the native engine (#195)."""
import json
import os
import subprocess
import types

import pytest

import ade_basement
import ade_common
import dash
import greenlight
import importers
import worktrunk
from _gl import repo_config


def git_init(p):
    p.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=p, check=True, capture_output=True)
    return p


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setattr(ade_basement, "REPOS", tmp_path / "home" / "repos.json")
    monkeypatch.setattr(ade_common, "GOALS", tmp_path / "home" / "goals.json")
    return tmp_path


def fake_backend(rows, repos=(), setups=None):
    return types.SimpleNamespace(worktrees=lambda: rows, repos=lambda: {"repos": [{"path": r} for r in repos]},
                                 project_setups=lambda tries=2: setups)


def test_a_bare_clone_with_its_worktrees_beside_it(home, monkeypatch):
    src, top = git_init(home / "src"), home / "code" / "widgets"
    top.mkdir(parents=True)

    def git(*a, cwd=top):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t", *a], cwd=cwd, check=True, capture_output=True)
    git("commit", "-q", "--allow-empty", "-m", "one", cwd=src)
    git("clone", "-q", "--bare", str(src), ".bare")
    (top / ".git").write_text("gitdir: ./.bare\n")
    git("worktree", "add", "-q", "main", "main")
    git("config", "remote.origin.url", "https://github.com/acme/widgets.git")
    bare = str((top / ".bare").resolve())
    for named in (home / "code", top, top / "main"):  # the folder of all your repositories, this one's, a worktree's
        assert importers.from_folder(str(named)) == [bare], named
    assert ade_basement.main_checkout(top / "main") == bare
    info = ade_common.git_info(str(top / "main"))
    assert (info["repoId"], info["repo"]) == (bare, "widgets")
    assert ade_common.repo_list([info])["repos"][0]["displayName"] == "widgets"
    assert repo_config.remote_of(bare) == ("github.com", "acme/widgets")  # whose settings it takes
    assert ade_basement.register(str(top)) == bare
    assert "fetches no branches from origin" in greenlight.no_origin(bare)  # `git clone --bare` leaves this out
    git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    assert greenlight.no_origin(bare) is None
    assert ade_basement.resolve_saved("widgets") == bare == ade_basement._resolve_create_main("widgets")
    assert "open one of its worktrees" in dash.tree_diff(bare, "head")["error"]
    monkeypatch.setenv("GREENLIGHT_WORKTREES", str(home / "wt"))
    assert worktrunk._git_wt_dest(bare, "fix/x") == str((home / "wt").resolve() / "widgets" / "fix-x")
    (top / "main" / "config").write_text('[remote "origin"]\n\turl = https://github.com/someone/else.git\n')
    assert repo_config.remote_of(top / "main") == ("", "")  # a checkout's own file named config says nothing


def test_folder_scan(home):
    code = home / "code"
    a = git_init(code / "a")
    b = git_init(code / "group" / "b")
    git_init(code / "group" / "b" / "vendored")  # inside a repo: the repo's, not another
    git_init(code / "node_modules" / "x")         # skipped folder
    git_init(code / "1" / "2" / "3" / "deep")     # past MAX_DEPTH
    build = git_init(code / "build")              # a repo named like a skipped folder: still a repo
    git_init(code / ".nvm")                       # a hidden tool checkout: never
    (code / "wt").mkdir()
    (code / "wt" / ".git").write_text("gitdir: /elsewhere")  # a linked worktree, not a main checkout
    repos = importers.from_folder(str(code))
    assert sorted(repos) == sorted([str(a.resolve()), str(b.resolve()), str(build.resolve())])
    with pytest.raises(RuntimeError, match="not a folder"):
        importers.from_folder(str(home / "missing"))
    git_init(home / "dots")  # the folder you name is a repo itself (dotfiles in ~): it, and the checkouts below it
    git_init(home / "dots" / "code" / "app")
    assert sorted(importers.from_folder(str(home / "dots"))) == sorted([str((home / "dots").resolve()), str((home / "dots" / "code" / "app").resolve())])
    shut = home / "shut"
    shut.mkdir(mode=0o000)
    if not os.access(shut, os.R_OK):  # (root can read anything)
        with pytest.raises(RuntimeError, match="can't open"):
            importers.from_folder(str(shut))  # unreadable: says so, never "0 repos"
        inner = code / "team"
        inner.mkdir(mode=0o000)  # a subfolder that can't be opened: named, and the rest still imports
        try:
            got = importers.gather(["folder"], [str(code)])["folder"]
            assert f"can't open: {inner}" in got["error"] and str(a.resolve()) in got["repos"]  # named, never silently missed
        finally:
            inner.chmod(0o700)
    shut.chmod(0o700)
    many = importers.gather(["folder"], [str(home / f"no{i}") for i in range(5)] + [str(home / "no0")])["folder"]["error"]
    assert many.count("not a folder") == 3 and many.endswith("and 2 more")  # capped, each named once
    got = importers.gather(["folder"], [str(code), str(home / "typo")])["folder"]  # one bad folder doesn't drop the rest
    assert str(a.resolve()) in got["repos"] and "not a folder" in got["error"]


def test_from_backend_reads_repos_and_goals(home, monkeypatch):
    import ade_orca
    r = git_init(home / "r")
    sub = r / "src"
    sub.mkdir()
    rows = [{"path": str(sub), "repoId": "a9075331-opaque", "comment": "Merge !4: ship it"},  # cmux: a subfolder; Orca: an id
            {"path": str(r), "repoId": "x", "comment": "Rebase !1 — dispatched 2026-01-13"},  # a status line, not a goal
            {"path": str(r), "hostId": "laptop", "comment": "the laptop's"},                  # another paired machine's
            {"path": str(home), "comment": "in a folder that isn't a checkout"},               # cmux in ~: no workspace shows it
            {"path": str(r), "comment": "  ", "isArchived": True}]
    other, remote = git_init(home / "no-worktrees"), git_init(home / "remote-here")
    backend = fake_backend(rows, [str(other), str(remote), "/srv/gone"])
    backend.project_setups = lambda tries=2: [{"path": str(other), "hostId": "local"},
                                              {"path": str(remote), "hostId": "laptop"}, {"hostId": "local"}]
    monkeypatch.setattr(importers.ade, "get", lambda n: backend)
    repos, goals = importers.from_backend("orca")
    top = os.path.realpath(r)
    assert repos == [top, top, str(other)]  # a remote repo whose path happens to exist here is not this machine's
    assert goals == {top: "Merge !4: ship it"}  # keyed by the worktree's root, as the native engine reads it
    backend.project_setups = lambda tries=2: None  # Orca can't say: no repos beyond its worktrees
    assert importers.from_backend("orca")[0] == [top, top]
    assert str(other) not in importers.from_backend("cmux")[0]  # only Orca lists repos with no worktree
    # ade_orca.project_setups retries a transient blip once and returns None on persistent failure
    import greenlight
    tries_seen = []
    def flaky(*a, **k):
        tries_seen.append(a)
        if len(tries_seen) == 1:
            raise RuntimeError("timeout")
        return {"setups": [{"path": str(other), "hostId": "local"}, "junk"]}
    monkeypatch.setattr(greenlight, "orca_cli", flaky)
    assert ade_orca.project_setups() == [{"path": str(other), "hostId": "local"}] and len(tries_seen) == 2
    monkeypatch.setattr(greenlight, "orca_cli", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert ade_orca.project_setups() is None


def test_plan_is_non_destructive_and_apply_writes_only_new(home, monkeypatch):
    r1, r2 = git_init(home / "r1"), git_init(home / "r2")
    ade_basement.remember(str(r1.resolve()))
    ade_common.set_goal("/w/a", "Mine")
    found = {"orca": {"repos": [str(r1), str(r2), str(r2 / "sub-missing")], "goals": {"/w/a": "Theirs", "/w/b": "Ship B"}},
             "cmux": {"repos": [str(r2)], "goals": {"/w/b": "Other B", "/w/c": "Ship C"}},
             "herdr": {"error": "FileNotFoundError: herdr"}}
    p = importers.plan(found)
    assert p["repos"] == [str(r2.resolve())]
    assert p["goals"] == {"/w/b": "Ship B", "/w/c": "Ship C"}  # the first source wins a path; never over "Mine"
    assert p["kept"] == {"/w/a": {"kept": "Mine", "from": "orca"}}
    assert p["sources"]["herdr"] == {"repos": 0, "goals": 0, "error": "FileNotFoundError: herdr"}
    assert p["sources"]["orca"] == {"repos": 3, "goals": 2}
    assert ade_basement.saved() == [str(r1.resolve())]  # a plan changes nothing
    ade_common.set_goal("/w/c", "Set meanwhile")  # between preview and apply: it stands
    importers.apply(p)
    assert ade_basement.saved() == [str(r1.resolve()), str(r2.resolve())]
    assert ade_common.goals() == {"/w/a": "Mine", "/w/b": "Ship B", "/w/c": "Set meanwhile"}
    assert importers.plan(found)["repos"] == [] and importers.plan(found)["goals"] == {}  # run again: nothing new


def test_apply_reports_what_it_wrote_and_never_replaces_an_unreadable_file(home):
    ade_common.set_goal("/w/c", "Set meanwhile")
    p = {"repos": [], "goals": {"/w/b": "Ship B", "/w/c": "Theirs"}, "kept": {}, "sources": {}}
    assert importers.apply(p)["goals"] == {"/w/b": "Ship B"}  # the goal set since the preview isn't counted
    ade_common.GOALS.write_text("{half written")
    with pytest.raises(RuntimeError, match="goals.json can't be read"):
        importers.apply({"repos": [], "goals": {"/w/d": "x"}, "kept": {}, "sources": {}})
    assert ade_common.GOALS.read_text() == "{half written"  # left for the user to fix
    ade_common.GOALS.write_text("[]")  # parses, but isn't goals
    with pytest.raises(RuntimeError):
        importers.apply({"repos": [], "goals": {}, "kept": {}, "sources": {}})
    with pytest.raises(RuntimeError, match="goals.json can't be read"):  # the preview refuses too, before reading it as goals
        importers.plan({"orca": {"repos": [], "goals": {"/w/x": "Goal"}}})
    assert "can't be read" in dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(home)]}))["error"]


def test_gather_reports_a_failing_source(home, monkeypatch):
    def get(n):
        if n == "t3":
            raise RuntimeError("t3 server not running")
        return fake_backend([])
    monkeypatch.setattr(importers.ade, "get", get)
    got = importers.gather(["orca", "t3", "folder"], [str(home)])
    assert got["orca"] == {"repos": [], "goals": {}} and "not running" in got["t3"]["error"] and "repos" in got["folder"]


def test_run_cli_and_dash_ops(home, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    git_init(home / "code" / "x")
    monkeypatch.setattr(importers, "detect", lambda: {"orca": False, "t3": False, "cmux": False, "herdr": False, "folder": True})
    assert importers.run(["preview"])["repos"] == []  # folder needs a --path: nothing detected to read
    assert importers.run(["--path", str(home / "code")])["repos"]  # the verb is optional: preview
    with pytest.raises(SystemExit, match="unknown source"):
        importers.run(["preview", "--from", "rex"])
    with pytest.raises(SystemExit, match="needs --path"):
        importers.run(["preview", "--from", "folder"])
    p = importers.run(["preview", "--path", str(home / "code")])
    assert p["repos"] == [str((home / "code" / "x").resolve())] and ade_basement.saved() == []
    ask = lambda verb, o: dash.settings(f"import-{verb}", "-", json.dumps(o))
    d = ask("detect", {})
    assert d["sources"]["folder"] is True and d["native"] is True and d["repos"] == 0
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    ade_basement.remember(str((home / "code" / "x").resolve()))
    assert ask("detect", {})["native"] is True and ask("detect", {})["repos"] == 1
    ade_basement.forget(str((home / "code" / "x").resolve()))
    assert dash.settings("import-preview", "-", "[]")["error"] == "bad request"  # not an object
    assert "bad source" in ask("preview", {"from": ["rex"]})["error"]
    assert "full path" in ask("preview", {"from": ["folder"], "paths": ["code"]})["error"]
    assert ".." in ask("preview", {"from": ["folder"], "paths": ["/srv/../etc"]})["error"]
    assert ".." in ask("apply", {"from": ["folder"], "paths": ["/srv/../etc"]})["error"]
    assert ".." in ask("apply", {"from": ["folder"], "paths": ["/srv/../\u0301etc"]})["error"]
    assert "full path" in ask("preview", {"from": ["folder"], "paths": ["~root/x"]})["error"]  # another user's home
    assert "pick a source" in ask("preview", {"from": []})["error"]
    assert "needs --path" in ask("preview", {"from": ["folder"]})["error"]
    assert "no op" in ask("frob", {})["error"]
    out = ask("apply", {"from": ["folder"], "paths": [str(home / "code")]})
    assert out["repos"] == ade_basement.saved() == [str((home / "code" / "x").resolve())]


def test_first_run_imports_once_on_native(home, monkeypatch):
    monkeypatch.setattr(ade_basement, "HOME", home / "home")
    r = git_init(home / "r")
    monkeypatch.setattr(importers, "detect", lambda: {"orca": True, "t3": False, "cmux": False, "herdr": False, "folder": True})
    calls = []
    def fake_get(n):
        calls.append(n)
        b = fake_backend([{"path": str(r), "repoId": str(r), "comment": "Main goal"}])
        b.project_setups = lambda tries=2: None  # never this machine's real Orca
        return b
    monkeypatch.setattr(importers.ade, "get", fake_get)
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    assert importers.first_run() == {"repos": 1, "goals": 1, "sources": {"orca": {"repos": 1, "goals": 1}}, "pending": [], "attempts": 1}
    assert calls == ["orca", "orca"] and ade_basement.saved() == [str(r.resolve())] and ade_common.goals() == {str(r): "Main goal"}
    assert json.loads((home / "home" / importers.FIRST_RUN).read_text())["repos"] == 1
    assert importers.first_run() is None and calls == ["orca", "orca"]  # once
    (home / "home" / importers.FIRST_RUN).unlink()
    assert importers.first_run()["pending"] == [] and calls == ["orca", "orca"]  # repos.json exists: already native, nothing re-added
    (home / "home" / importers.FIRST_RUN).unlink()
    ade_basement.REPOS.unlink()
    monkeypatch.setattr(importers, "gather", lambda *a: 1 / 0)  # a failing import never raises, and is tried again later
    assert importers.first_run() == {"error": "ZeroDivisionError", "pending": ["orca"], "attempts": 1}
    assert importers.first_run() is None  # not before RETRY_SECS
    mk = home / "home" / importers.FIRST_RUN
    old = json.loads(mk.read_text())
    mk.write_text(json.dumps({**old, "ts": 0}))
    monkeypatch.setattr(importers, "gather", lambda s: calls.append(tuple(s)) or {"orca": {"repos": [], "goals": {}}})
    assert importers.first_run()["pending"] == [] and calls[-1] == ("orca",)  # only the source that failed is tried again
    assert importers.first_run() is None  # nothing pending: done
    lock = (home / "home" / importers.FIRST_RUN).with_suffix(".lock")
    mk.write_text(json.dumps({"ts": 0, "pending": ["orca"], "attempts": 1}))
    lock.write_text("")  # another listing is importing right now
    assert importers.first_run() is None and json.loads(mk.read_text())["attempts"] == 1
    lock.unlink()
    mk.write_text(json.dumps({"ts": 0, "pending": ["orca"], "attempts": importers.RETRIES}))
    assert importers.first_run() is None  # gave up after a few tries (Settings → Import is still there)
    mk.write_text(json.dumps({"ts": "x", "pending": ["orca"], "attempts": "y"}))
    assert importers.first_run() is None  # a hand-mangled marker never raises into a listing
    mk.write_text(json.dumps({"ts": 0, "pending": ["orca"], "attempts": 1}))
    ade_common.GOALS.unlink(missing_ok=True)  # only repos.json is in play below
    ade_basement.remember("/srv/old")
    os.utime(ade_basement.REPOS, (1, 1))
    os.utime(mk, (2, 2))  # the marker is newer than every file: a retry is due (the control)
    assert importers.first_run() is not None
    mk.write_text(json.dumps({"ts": 0, "pending": ["orca"], "attempts": 1}))
    os.utime(mk, (2, 2))
    ade_basement.remember("/srv/x")  # the user edits repos.json after the marker
    assert importers.first_run() is None  # a retry would re-add a repo or goal they removed: none


def test_first_run_rechecks_under_the_claim(home, monkeypatch):
    import contextlib
    monkeypatch.setattr(ade_basement, "HOME", home / "home")
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    monkeypatch.setattr(importers, "detect", lambda: {"orca": True, "t3": False, "cmux": False, "herdr": False, "folder": True})
    ran = []
    monkeypatch.setattr(importers, "_first_import", lambda *a: ran.append(a))

    @contextlib.contextmanager
    def finished_meanwhile(lock):  # another listing finished its import while this one waited for the claim
        (home / "home").mkdir(exist_ok=True)
        (home / "home" / importers.FIRST_RUN).write_text(json.dumps({"ts": 1, "pending": []}))
        yield True
    monkeypatch.setattr(importers, "_claimed", finished_meanwhile)
    assert importers.first_run() is None and ran == []  # decided again under the claim: nothing left to do


def test_doctor_flags_a_deprecated_driver(home, monkeypatch):
    import diag
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    checks = {c["check"]: c for c in diag.doctor(quick=True)["checks"]}
    assert "tmux" in checks and "git" in checks and "worktrunk" in checks  # native needs all three
    monkeypatch.setattr(diag.shutil, "which", lambda n: None if n in ("tmux", "wt") else "/usr/bin/" + n)
    monkeypatch.setattr(diag.bins, "DIRS", ())  # nor the host's own ~/.local/bin/wt
    monkeypatch.delenv("WORKTRUNK_BIN", raising=False)
    checks = {c["check"]: c for c in diag.doctor(quick=True)["checks"]}
    assert checks["tmux"]["ok"] is False and checks["tmux"]["state"] == "missing"
    assert checks["worktrunk"]["ok"] is False and checks["worktrunk"]["state"] == "missing"
    monkeypatch.undo()
    monkeypatch.setenv("GREENLIGHT_ADE", "herdr")
    chk = next(c for c in diag.doctor(quick=True)["checks"] if c["check"] == "ade")
    assert chk["ok"] is False and chk["state"] == "invalid"
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    chk = next(c for c in diag.doctor(quick=True)["checks"] if c["check"] == "ade")
    assert chk["ok"] is True and chk["state"] == "native"
    assert not any(c["check"] == "ade_config" for c in diag.doctor(quick=True)["checks"])  # no value: nothing to flag
    monkeypatch.delenv("GREENLIGHT_ADE")
    (home / "home").mkdir(exist_ok=True)
    monkeypatch.setenv("GREENLIGHT_HOME", str(home / "home"))
    (home / "home" / "config.json").write_text(json.dumps({"ade": "basment"}))
    chk = next(c for c in diag.doctor(quick=True)["checks"] if c["check"] == "ade_config")
    assert chk["ok"] is False and chk["state"] == "invalid"  # a typo the user should fix


def test_naming_a_linked_worktree_adds_its_repository_and_a_folder_inside_one_says_which_to_add(home):
    repo = git_init(home / "code" / "app")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t", "-C", str(repo)]
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    linked = home / "trees" / "app-fix"
    subprocess.run([*git, "worktree", "add", "-q", str(linked), "-b", "fix"], check=True)
    (repo / "src").mkdir()
    main = str(repo.resolve())

    def add(path):
        return dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(path)]}))
    inside = add(repo / "src")
    assert inside["repos"] == [] and f"add the repository {main} instead" in inside["sources"]["folder"]["error"]
    assert ade_basement.saved() == []
    first = add(linked)
    assert first["repos"] == [main] and first["resolved_paths"] == [main] and "error" not in first["sources"]["folder"]
    assert ade_basement.saved() == [main]
    assert add(linked)["existing"] == [main]
    (home / "empty").mkdir()
    assert add(home / "empty")["repos"] == [] and "error" not in add(home / "empty")["sources"]["folder"]


def test_apply_passes_on_what_repos_add_would_say(home, monkeypatch):
    """The app's Add repository form showed neither hint: a repo on an unknown server, or with no origin, just looked empty."""
    folder = home / "workspace"
    for name, remote, url in (("one", "origin", "https://git.example.org/a/one.git"), ("two", "origin", "https://git.example.org/a/two.git"),
                              ("three", "github", "https://github.com/a/three.git"), ("four", "origin", "https://github.com/a/four.git")):
        subprocess.run(["git", "-C", str(git_init(folder / name)), "remote", "add", remote, url], check=True)

    def add(path):
        return dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(path)]}))
    server, origin = sorted(add(folder)["hints"], key=lambda h: h.startswith("three: "))
    assert " and 1 more: git.example.org isn't a server Greenlight knows" in server
    assert origin.startswith("three: its remote is called github") and "git remote rename github origin" in origin
    assert add(folder / "four")["hints"] == []
    assert len(add(folder / "three")["hints"]) == 1, "added before: the hint still holds"

    def slow(path):
        raise subprocess.TimeoutExpired("git", 30)
    monkeypatch.setattr(greenlight, "repo_hints", slow)
    again = add(folder / "three")
    assert again["hints"] == [] and "error" not in again and again["existing"], "a slow git must not say the add failed"


def test_apply_rejects_invalid_folder_names_before_writing_and_reports_existing(home):
    folder = home / "workspace"
    bad = git_init(folder / "my repo")
    good = git_init(folder / "good-repo")
    # Single invalid-named repo: never written to repos.json, reported in invalid_repos
    single = dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(bad)]}))
    assert single["repos"] == [] and single["existing"] == []
    assert single["invalid_repos"] == [str(bad.resolve())]
    assert ade_basement.saved() == []
    # Mixed folder: only good-repo is written to repos.json; bad is reported in invalid_repos
    mixed = dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(folder)]}))
    assert mixed["repos"] == [str(good.resolve())]
    assert mixed["existing"] == []
    assert mixed["invalid_repos"] == [str(bad.resolve())]
    assert ade_basement.saved() == [str(good.resolve())]
    # Re-applying an already-registered repo returns it in existing without duplicating repos.json
    again = dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(good)]}))
    assert again["repos"] == [] and again["existing"] == [str(good.resolve())] and again["invalid_repos"] == []
    assert again["resolved_paths"] == [str(good.resolve())]
    assert ade_basement.saved() == [str(good.resolve())]
    # A parent folder with spaces, NFD accents, apostrophes, ampersands, brackets, or non-traversal ".." is openable;
    # an unsupported character (like $) in a parent folder is reported, while one already in the list stays listed
    spaced = git_init(home / "My Projects" / "app")
    assert dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(spaced)]}))["repos"] == [str(spaced.resolve())]
    ade_basement.forget(str(spaced.resolve()))
    for parent in ("cafe\u0301", "Alice's Projects", "R&D", "[team]", "v1..v2"):
        special = git_init(home / parent / "app")
        res = dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(special)]}))
        assert res["repos"] == [str(special.resolve())] and res["invalid_repos"] == [], parent
        ade_basement.forget(str(special.resolve()))
    odd_parent = git_init(home / "My$Projects" / "app")
    body = json.dumps({"from": ["folder"], "paths": [str(odd_parent)]})
    assert dash.settings("import-apply", "-", body)["invalid_repos"] == [str(odd_parent.resolve())]
    ade_basement.remember(str(odd_parent.resolve()))
    assert dash.settings("import-apply", "-", body)["existing"] == [str(odd_parent.resolve())]
    ade_basement.forget(str(odd_parent.resolve()))
    dotdot = git_init(home / "app..v2")
    assert dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(dotdot)]}))["repos"] == [str(dotdot.resolve())]
    ade_basement.forget(str(dotdot.resolve()))
    # Symlinked repo path and non-standard $HOME ~/path both report exact resolved_paths on the host
    link = home / "repo-link"
    link.symlink_to(good)
    via_link = dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": [str(link)]}))
    assert via_link["existing"] == [str(good.resolve())] and via_link["resolved_paths"] == [str(good.resolve())]
    custom_home = home / "srv" / "custom" / "root"
    custom_repo = git_init(custom_home / "foo")
    orig_home = os.environ.get("HOME")
    os.environ["HOME"] = str(custom_home)
    try:
        via_tilde = dash.settings("import-apply", "-", json.dumps({"from": ["folder"], "paths": ["~/foo"]}))
    finally:
        if orig_home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = orig_home
    assert via_tilde["repos"] == [str(custom_repo.resolve())]
    assert via_tilde["resolved_paths"] == [str(custom_repo.resolve())]
