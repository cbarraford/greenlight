"""ade.py: which backend is in use, its one contract, and the Orca-shaped dispatcher on top of it (#195)."""
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import termios
import time
import types
from unittest import mock

import pytest

import ade
import ade_basement
import ade_orca
import greenlight
import worktrunk


@pytest.fixture
def home(gl_home, monkeypatch):
    monkeypatch.delenv("GREENLIGHT_ADE", raising=False)
    return gl_home


def test_settle_new_and_existing_installs(home):
    (home / "me.json").write_text('{"me": "x"}')  # importing greenlight writes it on a brand-new install too
    (home / "state").mkdir()  # and update.py makes this one
    (home / "auto").mkdir()  # and the timer's first tick this one
    assert ade.name() == "native"  # a new install: native, written once
    assert json.loads((home / "config.json").read_text())["ade"] == "native"
    (home / "last.json").write_text("{}")  # its own scans later never flip it
    assert ade.name() == "native"
    (home / "config.json").write_text(json.dumps({"agents": ["codex"]}))  # an install that ran (on Orca) and never chose
    assert ade.name() == "native"
    cfg = json.loads((home / "config.json").read_text())
    assert cfg["ade"] == "native" and cfg["agents"] == ["codex"] and "ade_set_because" in cfg
    (home / "config.json").write_text("[1]")  # not settings: decided, nothing written
    assert ade.name() == "native" and (home / "config.json").read_text() == "[1]"
    (home / "config.json").write_text(json.dumps({"ade": True}))  # not even a string: never a crash
    assert ade.name() == "native" and not ade.config_ok()
    (home / "config.json").write_text(json.dumps({"ade": "basment"}))  # a typo stays the user's to fix
    assert ade.name() == "native" and json.loads((home / "config.json").read_text())["ade"] == "basment"
    (home / "last.json").unlink()
    (home / "config.json").unlink()
    (home / "history").mkdir()  # no scan ever finished (glab kept failing), but it ran: still an Orca install
    assert ade.name() == "native"


def test_name_resolution(home, monkeypatch):
    assert ade.name() == ade.DEFAULT == "native"  # a new install: native (#195)
    (home / "config.json").write_text(json.dumps({"ade": "Orca"}))
    assert ade.name() == "native"
    assert json.loads((home / "config.json").read_text())["ade"] == "native"
    (home / "config.json").write_text(json.dumps({"ade": "Native"}))
    assert ade.name() == "native"
    (home / "config.json").write_text(json.dumps({"ade": "basement"}))  # the old name
    assert ade.name() == "native"
    (home / "config.json").write_text(json.dumps({"ade": "nope"}))  # an unknown config value: the default
    assert ade.name() == "native"
    (home / "config.json").write_text("{not json")
    assert ade.name() == "native"
    (home / "config.json").write_text(json.dumps({"ade": "native"}))
    monkeypatch.setenv("GREENLIGHT_ADE", "t3")
    with pytest.raises(RuntimeError, match="live ADE backends are retired"):
        ade.name()
    monkeypatch.setenv("GREENLIGHT_ADE", "rex")  # an env naming no backend is an error, not a silent default
    with pytest.raises(RuntimeError, match="use native"):
        ade.name()


def test_get_modules(home, monkeypatch):
    assert ade.get("basement") is ade_basement and ade.get("native") is ade_basement and ade.get("orca") is ade_orca
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    assert ade.get() is ade_basement
    with pytest.raises(KeyError):
        ade.get("rex")
    for n in ade.NAMES:
        m = ade.get(n)
        assert n == m.NAME
        for fn in (("worktrees", "terminals", "read", "send", "launch", "set_goal", "remove", "create", "repos", "call")
                   if n == "native" else ("worktrees", "repos")):
            assert callable(getattr(m, fn)), (n, fn)


def fake():
    calls = []
    rec = lambda name, ret=None: (lambda *a, **k: (calls.append((name, a, k)), ret)[1])
    b = types.SimpleNamespace(
        NAME="fake", worktrees=rec("worktrees", [{"id": "w"}]), terminals=rec("terminals", [{"handle": "t"}]),
        read=rec("read", {"terminal": {"tail": []}}), send=rec("send"), launch=rec("launch", {"terminal": {"handle": "h"}}),
        set_goal=rec("set_goal"), remove=rec("remove"), create=rec("create", {"worktree": {"id": "n", "path": "/n"}}),
        repos=rec("repos", {"repos": []}))
    return b, calls


def test_dispatch_maps_orca_flags_to_the_contract(home):
    b, calls = fake()
    assert ade.dispatch(b, "worktree", "ps", "--limit", "10000") == {"worktrees": [{"id": "w"}]}
    assert ade.dispatch(b, "terminal", "list") == {"terminals": [{"handle": "t"}]}
    ade.dispatch(b, "terminal", "read", "--terminal", "%1", "--limit", "30")
    ade.dispatch(b, "terminal", "send", "--terminal", "%1", "--text", "--weird", "--enter")  # a value that looks like a flag
    ade.dispatch(b, "agent", "launch", "--worktree", "id:/w", "--agent", "codex", "--prompt", "go")
    ade.dispatch(b, "worktree", "set", "--worktree", "id:/w", "--comment", "Ship it")
    ade.dispatch(b, "worktree", "set", "--worktree", "id:/w", "--display-name", "x")  # no comment: no goal change
    assert ade.dispatch(b, "worktree", "rm", "--worktree", "id:/w", "--force") == {"removed": "/w"}
    assert ade.dispatch(b, "worktree", "remove", "--worktree", "id:/w") == {"removed": "/w"}
    ade.dispatch(b, "worktree", "create", "--repo", "id:/r", "--name", "feat", "--base-branch", "main",
                 "--comment", "Goal", "--agent", "claude", "--prompt", "brief")
    ade.dispatch(b, "worktree", "create", "--repo", "/r", "--name", "bare")
    ade.dispatch(b, "repo", "list")
    assert calls == [
        ("worktrees", (), {}), ("terminals", (), {}), ("read", ("%1", "30"), {}), ("send", ("%1", "--weird", True), {}),
        ("launch", ("/w", "codex", "go"), {}), ("set_goal", ("/w", "Ship it"), {}),
        ("remove", ("/w",), {"force": True}), ("remove", ("/w",), {"force": False}),
        ("create", ("/r", "feat", "main", "Goal", "claude", "brief"), {}), ("create", ("/r", "bare", None, "", None, ""), {}),
        ("repos", (), {})]
    with pytest.raises(RuntimeError, match="no fake equivalent"):
        ade.dispatch(b, "host", "list")


def test_dispatch_default_agent(home):
    b, calls = fake()
    with mock.patch.object(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["agy", "claude"]}):
        ade.dispatch(b, "agent", "launch", "--worktree", "id:/w")
    assert calls == [("launch", ("/w", "agy", ""), {})]


def test_greenlight_orca_routes_through_the_backend(home, monkeypatch):
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    with mock.patch.object(ade_basement, "worktrees", return_value=[{"id": "/w"}]), \
            mock.patch.object(greenlight, "orca_cli", side_effect=AssertionError("Orca called under native")):
        assert greenlight.orca("worktree", "ps", "--limit", "10000") == {"worktrees": [{"id": "/w"}]}
        with mock.patch.object(ade, "call", return_value={"worktree": {"id": "/w"}}) as native:
            assert greenlight.orca("worktree", "create", "--repo", "/repo", "--name", "feat") == {"worktree": {"id": "/w"}}
            native.assert_called_once_with("worktree", "create", "--repo", "/repo", "--name", "feat")
    monkeypatch.setenv("GREENLIGHT_ADE", "orca")
    with pytest.raises(RuntimeError, match="live ADE backends are retired"):
        greenlight.orca("worktree", "ps")
    for source in ade.LEGACY:
        with pytest.raises(RuntimeError, match="import source"):
            ade.call("worktree", "create", n=source)
    with pytest.raises(KeyError, match="no ADE backend"):
        ade.call("worktree", "ps", n="bogus")


def test_name_no_migrate_and_stale_env_tolerance(home, monkeypatch):
    import dash
    import importers

    # migrate=False never creates or rewrites config.json
    assert ade.name(migrate=False) == "native"
    assert not (home / "config.json").exists()
    (home / "config.json").write_text(json.dumps({"ade": "orca"}))
    assert ade.name(migrate=False) == "native"
    assert json.loads((home / "config.json").read_text())["ade"] == "orca"

    # Stale GREENLIGHT_ADE=orca is tolerated cleanly by importers.first_run() and dash.outside_agent()
    monkeypatch.setenv("GREENLIGHT_ADE", "orca")
    assert importers.first_run() is None
    assert dash.outside_agent(str(home)) is None


def test_orca_adapter_is_import_only(home):
    with mock.patch.object(greenlight, "orca_cli", side_effect=[{"worktrees": [1]}, {"repos": [2]}]) as oc:
        assert ade_orca.worktrees() == [1]
        assert ade_orca.repos() == {"repos": [2]}
    assert [c.args for c in oc.call_args_list] == [
        ("worktree", "ps", "--limit", "10000"), ("repo", "list")]
    for operation in ("call", "terminals", "read", "send", "launch", "set_goal", "remove", "create"):
        assert not hasattr(ade_orca, operation)


def git(*a, cwd):
    subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "widgets"
    r.mkdir()
    git("init", "-q", "-b", "main", cwd=r)
    git("-c", "user.email=tester", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init", cwd=r)
    return r


def _make_fake_wt(tmp_path):
    """Minimal executable `wt` stub backed by git worktree so tests never require Worktrunk on PATH."""
    wt = tmp_path / "wt-stub"
    wt.write_text(
        f"#!{sys.executable}\n"
        "import json, subprocess, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "repo, i = '.', 0\n"
        "while i < len(args):\n"
        "    if args[i] == '-C':\n"
        "        repo = args[i + 1]; i += 2\n"
        "    elif args[i] in ('-y', '--yes'):\n"
        "        i += 1\n"
        "    elif args[i] == '--config-set':\n"
        "        i += 2\n"
        "    else:\n"
        "        break\n"
        "sub, rest = args[i], args[i + 1:]\n"
        "if sub == 'switch':\n"
        "    base, pos, j = None, [], 0\n"
        "    while j < len(rest):\n"
        "        if rest[j] == '--base':\n"
        "            base = rest[j + 1]; j += 2\n"
        "        elif rest[j].startswith('-'):\n"
        "            j += 1\n"
        "        else:\n"
        "            pos.append(rest[j]); j += 1\n"
        "    branch = pos[0]\n"
        "    r = Path(repo).resolve()\n"
        "    dest = r.parent / f'{r.name}.{branch.replace(\"/\", \"-\")}'\n"
        "    cmd = ['git', '-C', str(r), 'worktree', 'add', '-q', '-b', branch, str(dest)]\n"
        "    if base:\n"
        "        cmd.append(base)\n"
        "    p = subprocess.run(cmd, capture_output=True, text=True)\n"
        "    if p.returncode:\n"
        "        sys.stderr.write(p.stderr); sys.exit(p.returncode)\n"
        "    print(json.dumps({'branch': branch, 'path': str(dest)}))\n"
        "elif sub == 'list':\n"
        "    p = subprocess.run(['git', '-C', repo, 'worktree', 'list', '--porcelain'], capture_output=True, text=True, check=True)\n"
        "    items, cur = [], {}\n"
        "    for line in p.stdout.splitlines() + ['']:\n"
        "        if line.startswith('worktree '):\n"
        "            cur = {'worktree': {'path': line[9:]}}\n"
        "        elif line.startswith('branch '):\n"
        "            cur['branch'] = line[7:].removeprefix('refs/heads/')\n"
        "        elif not line and cur:\n"
        "            items.append(cur); cur = {}\n"
        "    print(json.dumps({'schema': 2, 'items': items}))\n"
        "elif sub == 'remove':\n"
        "    force = '--force' in rest or '-f' in rest\n"
        "    target = [x for x in rest if not x.startswith('-')][-1]\n"
        "    cmd = ['git', '-C', repo, 'worktree', 'remove', *(['--force'] if force else []), target]\n"
        "    p = subprocess.run(cmd, capture_output=True, text=True)\n"
        "    if p.returncode:\n"
        "        sys.stderr.write(p.stderr); sys.exit(p.returncode)\n"
        "else:\n"
        "    sys.stderr.write(f'unsupported wt subcommand: {sub}\\n'); sys.exit(2)\n"
    )
    wt.chmod(0o755)
    return wt


def test_native_registry_and_create_launches_agent(home, repo, monkeypatch):
    monkeypatch.setenv("WORKTRUNK_BIN", str(_make_fake_wt(home)))
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    monkeypatch.setattr(ade_basement.ade_common, "GOALS", home / "goals.json")
    (repo / "sub").mkdir()
    assert ade_basement.register(str(repo / "sub")) == str(repo.resolve())  # any path inside: its main checkout
    assert ade_basement.saved() == [str(repo.resolve())]
    with pytest.raises(RuntimeError, match="not a git checkout"):
        ade_basement.register(str(home / "nowhere"))
    with mock.patch.object(ade_basement, "launch", return_value={"terminal": {"handle": "%9", "session": "mc-1"}}) as la:
        out = ade_basement.create("widgets", "feat-x", None, "Ship X", "codex", "do it")  # a registered repo by name
    path = out["worktree"]["path"]
    assert path.endswith("widgets.feat-x") and out["terminal"]["handle"] == "%9"
    la.assert_called_once_with(path, "codex", "do it")
    assert ade_basement.ade_common.goals() == {path: "Ship X"}
    with mock.patch.object(ade_basement, "panes", return_value=[]):
        assert path in [w["path"] for w in ade_basement.worktrees()]
        ade_basement.ade_common.set_goal(str(repo.resolve()), "Main goal")
        with pytest.raises(RuntimeError, match="main checkout"):
            ade_basement.remove(str(repo.resolve()))  # never: and its goal stays
        assert ade_basement.ade_common.goals()[str(repo.resolve())] == "Main goal"
        ade_basement.ade_common.set_goal(str(repo.resolve()), "")
        ade_basement.remove(path)
        assert path not in [w["path"] for w in ade_basement.worktrees()]
        with pytest.raises(RuntimeError, match="no native workspace"):
            ade_basement.remove(path)
        with pytest.raises(RuntimeError, match=r"pass --worktree id:<its full path>"):
            ade_basement.remove("")  # `--worktree` missing or empty: say what it takes, not "no native workspace  on this host"
        with pytest.raises(RuntimeError, match=r"no native workspace widgets\.feat-x.*a native id is the worktree's full path"):
            ade_basement.remove("widgets.feat-x")  # a name, not the id
        assert ade_basement.ade_common.flags(["--worktree=id:/w/x", "--force"]) == {"worktree": "id:/w/x", "force": True}
    assert ade_basement.ade_common.goals() == {}  # its goal goes with it
    with mock.patch.object(ade_basement, "launch", side_effect=FileNotFoundError("tmux")):
        out = ade_basement.create(str(repo), "feat-z", None, "Ship Z", "claude", "go")  # no tmux: the workspace stays
    assert "didn't start" in out["error"] and "terminal" not in out
    ade_basement.ade_common.set_goal(path.replace("feat-x", "feat-u"), "A deleted workspace's goal")
    bad = ade_basement.create(str(repo), "feat-u", None, "", "no-such-agent", "go")  # harness.py raises ValueError
    assert bad["worktree"]["path"] not in ade_basement.ade_common.goals()  # a new workspace never starts on it
    assert "didn't start" in bad["error"]
    assert ade_basement.ade_common.goals()[out["worktree"]["path"]] == "Ship Z"
    gadgets = repo.parent / "gadgets"  # a git repo in the cwd, never registered: a bare name is still not it
    gadgets.mkdir()
    git("init", "-q", "-b", "main", cwd=gadgets)
    monkeypatch.chdir(repo.parent)
    with pytest.raises(RuntimeError, match="names no registered repo"):
        ade_basement.create("gadgets", "feat-q")
    assert not (repo.parent / "gadgets.feat-q").exists() and str(gadgets.resolve()) not in ade_basement.saved()
    with pytest.raises(RuntimeError, match="not a git checkout"):
        ade_basement.create(str(home / "nowhere"), "feat-q")
    git("branch", "kept", cwd=repo)
    with pytest.raises(RuntimeError, match="^widgets already has a branch named kept: pick another name$"):
        ade_basement.create(str(repo), "kept")
    other = home / "b" / "widgets"
    other.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=other)
    ade_basement.register(str(other))
    with pytest.raises(RuntimeError, match="names 2 registered repos"):
        ade_basement.create("widgets", "feat-w")
    ade_basement.forget(str(other.resolve()))
    ade_basement.forget(str(repo.resolve()))
    assert ade_basement.saved() == []


def test_repos_cli(home, repo, monkeypatch, capsys):
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    assert greenlight.repos_cli(["add", str(repo), str(home / "nope")]) == 1  # one good, one not a repo
    capsys.readouterr()
    greenlight.repos_cli(["list"])
    assert json.loads(capsys.readouterr().out) == [{"path": str(repo.resolve()), "exists": True}]
    assert greenlight.repos_cli(["rm", str(repo)]) == 0
    assert greenlight.repos_cli(["rm", str(repo)]) == 1  # not registered any more
    assert greenlight.repos_cli(["frob"]) == 2 and greenlight.repos_cli(["add"]) == 2


def test_repos_add_names_a_server_greenlight_does_not_know(home, repo, monkeypatch, capsys):
    monkeypatch.setitem(greenlight.CONFIG, "forges", {})
    for url, hint in (("https://git.example.com/a/b.git", True), ("https://gitlab.com/a/b.git", False), ("/srv/b.git", False)):
        subprocess.run(["git", "-C", str(repo), "remote", "remove", "origin"], capture_output=True)
        subprocess.run(["git", "-C", str(repo), "remote", "add", "origin", url], check=True)
        assert greenlight.repos_cli(["add", str(repo)]) == 0
        assert ('"forges": {"git.example.com": "gitlab"}' in capsys.readouterr().out) is hint, url
    subprocess.run(["git", "-C", str(repo), "remote", "set-url", "origin", "https://git.example.com/a/b.git"], check=True)
    monkeypatch.setitem(greenlight.CONFIG, "forges", {"git.example.com": "gitlab"})
    greenlight.repos_cli(["add", str(repo)])
    assert "forges" not in capsys.readouterr().out


def test_repos_add_and_cleanup_say_what_to_do_without_an_origin(home, repo, capsys):
    import cleanup
    subprocess.run(["git", "-C", str(repo), "remote", "remove", "origin"], capture_output=True)
    for add, hint in ((None, None), ("github", "git remote rename github origin"), ("fork", "(fork, github) is called origin"),
                      ("origin", None)):
        if add:
            subprocess.run(["git", "-C", str(repo), "remote", "add", add, f"{repo}-nowhere"], check=True)
        greenlight.repos_cli(["add", str(repo)])
        out, err = capsys.readouterr().out, cleanup.Repo(str(repo)).error
        assert (hint in out and hint in err) if hint else "origin" not in out, (add, out, err)


def test_cli_ade_native_end_to_end(home, repo):
    """`greenlight.py ade` under GREENLIGHT_ADE=native: a real worktree, its goal, listed, removed. No tmux or host wt needed."""
    wt = str(_make_fake_wt(home))
    env = {"GREENLIGHT_HOME": str(home), "GREENLIGHT_ADE": "native", "GREENLIGHT_TMUX_SOCKET": "gl-test-none",
           "GREENLIGHT_ME": "tester", "WORKTRUNK_BIN": wt, "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home)}
    (home / "imported.json").write_text("{}")  # never this machine's real ADEs (the first-run import)
    run = lambda *a: subprocess.run([sys.executable, "scripts/greenlight.py", *a], capture_output=True, text=True, env=env, timeout=60)
    assert run("repos", "add", str(repo)).returncode == 0
    # --change: greenlight's own flag, the create's reason (a read-only GREENLIGHT_REQUEST would refuse it otherwise)
    made = run("ade", "worktree", "create", "--repo", str(repo), "--name", "feat-y", "--comment", "Goal Y", "--change", "test")
    assert made.returncode == 0, made.stderr
    path = json.loads(made.stdout)["worktree"]["path"]
    ps = json.loads(run("ade", "worktree", "ps").stdout)["worktrees"]
    assert {w["path"]: w["comment"] for w in ps}[path] == "Goal Y"
    assert json.loads(run("ade", "worktree", "rm", "--worktree", f"id:{path}").stdout) == {"removed": path}
    assert json.loads((home / "goals.json").read_text()) == {}  # its goal went with it
    assert subprocess.run(["git", "-C", str(repo), "show-ref", "--verify", "--quiet", "refs/heads/feat-y"]).returncode == 0
    for args, need in ((("--repo", str(repo)), "--name"), (("--name", "feat-n", "--repo"), "--repo"),  # a flag left off, or given no value
                       (("--repo", str(repo), "--name="), "--name")):  # or an empty one
        bad = run("ade", "worktree", "create", *args, "--change", "test")
        assert bad.returncode == 2 and need in bad.stderr and "Traceback" not in bad.stderr, bad.stderr
    bad = run("ade", "terminal", "read")
    assert bad.returncode == 2 and "--terminal" in bad.stderr and "Traceback" not in bad.stderr, bad.stderr
    for args, says in ((("worktree", "rm", "--worktree", "id:/nope"), "/nope"), (("terminal", "create"), "terminal list|read|send"),
                       (("worktree", "create", "--repo", "nope", "--name", "x", "--change", "test"), "nope")):  # a refusal is an answer
        bad = run("ade", *args)
        assert bad.returncode == 1 and says in json.loads(bad.stdout)["error"] and "Traceback" not in bad.stderr, (bad.stdout, bad.stderr)


def test_ade_missing_flag_is_a_usage_error(home, monkeypatch, capsys):
    """A verb's needed flag left off, given no value, or given an empty one is ade.Usage before the backend is touched; the CLI exits 2."""
    for args, need in ((("worktree", "create", "--repo", "r"), "--name"), (("worktree", "create", "--name", "n", "--repo"), "--repo"),
                       (("terminal", "read"), "--terminal"), (("terminal", "send", "--text", "hi"), "--terminal"),
                       (("terminal", "read", "--terminal="), "--terminal"), (("terminal", "send", "--terminal", ""), "--terminal"),
                       (("worktree", "create", "--repo", "", "--name", "n"), "--repo"), (("worktree", "set", "--comment", "x"), "--worktree"),
                       (("worktree", "rm"), "--worktree"), (("worktree", "remove"), "--worktree"), (("agent", "launch"), "--worktree"), ((), "worktree ps"), (("worktree",), "terminal list")):  # empty: tmux reads "" as its current pane
        with pytest.raises(ade.Usage, match=need):
            ade.dispatch(object(), *args)  # a bare object: any backend call would fail with AttributeError instead
    monkeypatch.setattr(greenlight.sys, "argv", ["greenlight.py", "ade", "worktree", "create", "--repo", "r", "--change", "test"])
    with pytest.raises(SystemExit) as ei:
        greenlight.main()
    assert ei.value.code == 2 and "worktree create needs --name <value>" in capsys.readouterr().err


def test_cli_ade_native_finds_wt_off_a_bare_path(home, repo):
    """The app's backend runs over ssh/launchd with a PATH that lacks ~/.local/bin: wt installed there still works."""
    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    _make_fake_wt(home).rename(local_bin / "wt")
    sys_bin = home / "sysbin"
    sys_bin.mkdir()
    git_bin = shutil.which("git")
    assert git_bin
    (sys_bin / "git").symlink_to(git_bin)
    if ps_bin := shutil.which("ps"):  # macOS: a removal first asks ps whether an agent runs in the tree outside Greenlight
        (sys_bin / "ps").symlink_to(ps_bin)
    env = {"GREENLIGHT_HOME": str(home), "GREENLIGHT_ADE": "native", "GREENLIGHT_TMUX_SOCKET": "gl-test-none",
           "GREENLIGHT_ME": "tester", "PATH": str(sys_bin), "HOME": str(home)}  # no WORKTRUNK_BIN, no ~/.local/bin, no host wt
    (home / "imported.json").write_text("{}")
    run = lambda *a: subprocess.run([sys.executable, "scripts/greenlight.py", *a], capture_output=True, text=True, env=env, timeout=60)
    assert run("repos", "add", str(repo)).returncode == 0
    made = run("ade", "worktree", "create", "--repo", str(repo), "--name", "feat-z", "--comment", "Goal Z", "--change", "test")
    assert made.returncode == 0, made.stderr
    path = json.loads(made.stdout)["worktree"]["path"]
    assert json.loads(run("ade", "worktree", "rm", "--worktree", f"id:{path}").stdout) == {"removed": path}

    (local_bin / "wt").rename(home / "elsewhere-wt")  # off every searched folder: config.json's bins.wt names it
    # bins.wt wins over the searched folders, so a host's own /usr/local/bin/wt or Homebrew wt can't answer here
    (home / "config.json").write_text(json.dumps({"bins": {"wt": str(home / "no-such-wt")}}))
    failed = run("ade", "worktree", "create", "--repo", str(repo), "--name", "feat-q", "--change", "test")
    assert failed.returncode != 0 and "Worktrunk not found at" in failed.stderr + failed.stdout
    (home / "config.json").write_text(json.dumps({"bins": {"wt": str(home / "elsewhere-wt")}}))
    made = run("ade", "worktree", "create", "--repo", str(repo), "--name", "feat-q", "--change", "test")
    assert made.returncode == 0, made.stderr


def test_native_without_tmux(home, monkeypatch):
    def missing(*a, **k):
        raise FileNotFoundError("tmux")
    monkeypatch.setattr(ade_basement.subprocess, "run", missing)
    assert ade_basement.panes() == []  # a listing goes on: nothing of ours runs
    with pytest.raises(RuntimeError, match="tmux isn't installed"):
        ade_basement.tmux("new-session", "-d")  # starting an agent says why it can't


@pytest.fixture
def no_wt(home, monkeypatch):
    """No Worktrunk: plain git makes the worktrees, under home/wt."""
    def missing(*a, **k):
        raise worktrunk._WtMissing("wt")

    monkeypatch.setenv("GREENLIGHT_WORKTREES", str(home / "wt"))
    monkeypatch.setattr(worktrunk, "run", missing)


def test_a_failing_post_checkout_hook_keeps_the_new_workspace(home, repo, no_wt, monkeypatch):
    """git makes the worktree, then exits with the hook's status (Git LFS's is 2 without git-lfs): made, with a warning.
    A checkout that failed itself is still a failure, and leaves no branch behind."""
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho git-lfs is not here >&2\nexit 2\n")
    hook.chmod(0o755)
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")  # git would say all this in German, where it can
    with mock.patch.object(ade_basement, "launch", return_value={"terminal": {"handle": "%9"}}) as la:
        out = ade_basement.create(str(repo), "feat-h", None, "Ship H", "codex", "go")
    path = out["worktree"]["path"]
    la.assert_called_once_with(path, "codex", "go")  # its agent starts
    assert os.path.isdir(path) and ade_basement.ade_common.goals()[path] == "Ship H"
    assert out["warn"] == "The workspace was made, but the repo's post-checkout git hook failed: git-lfs is not here"
    hook.write_text("#!/bin/sh\ngit worktree lock --reason mine .\necho HEAD is now at the hook\necho ↳ no lfs\nexit 2\n")
    assert ade_basement.create(str(repo), "feat-q")["warn"].endswith("failed: HEAD is now at the hook ↳ no lfs")

    hook.write_text('#!/bin/sh\ngit branch "$(git branch --show-current)"\n')  # git's words for a rival's branch, from the hook
    assert ade_basement.create(str(repo), "feat-r")["warn"].endswith("failed: fatal: a branch named 'feat-r' already exists")
    hook.write_text("#!/bin/sh\necho still at it\nexec sleep 20\n")
    monkeypatch.setattr(worktrunk, "CHECKOUT_SECS", 3)
    assert ade_basement.create(str(repo), "feat-t")["warn"].endswith("git hook timed out after 3s: still at it")
    monkeypatch.setattr(worktrunk, "CHECKOUT_SECS", 600)
    (repo / ".gitattributes").write_text("*.bin filter=big\n")
    (repo / "a.bin").write_text("x")
    for a in (["config", "filter.big.smudge", "echo \"fatal: cannot lock ref 'refs/heads/x'\" >&2; exit 1"], ["config", "filter.big.required", "true"],
              ["config", "filter.big.clean", "cat"], ["add", "."],
              ["-c", "user.name=t", "-c", "user.email=t", "commit", "-qm", "big"]):
        subprocess.run(["git", "-C", str(repo), *a], check=True)
    with pytest.raises(RuntimeError, match="smudge filter big failed"):
        ade_basement.create(str(repo), "feat-s")
    assert ade_basement.ade_common.git(str(repo), "branch", "--list", "feat-s") == ""  # so the same name works once it's fixed
    git("config", "filter.big.smudge", "echo HEAD is now at abcdef1 >&2; sleep 9", cwd=repo)  # git isn't done, whatever its filters say
    monkeypatch.setattr(worktrunk, "CHECKOUT_SECS", 3)
    with pytest.raises(RuntimeError, match="timed out after 3s"):
        ade_basement.create(str(repo), "feat-u")
    monkeypatch.setattr(worktrunk, "CHECKOUT_SECS", 600)
    subprocess.run(["git", "-C", str(repo), "config", "filter.big.smudge", "cat"], check=True)
    assert os.path.isfile(ade_basement.create(str(repo), "feat-s")["worktree"]["path"] + "/a.bin")

    busy = home / "wt" / repo.name / "feat-b"  # a folder in the way: git makes the branch first, then refuses
    busy.mkdir()
    (busy / "f").write_text("")
    with pytest.raises(RuntimeError, match="already exists"):
        ade_basement.create(str(repo), "feat-b")
    assert ade_basement.ade_common.git(str(repo), "branch", "--list", "feat-b") == ""


def test_a_failed_create_leaves_a_rivals_branch_and_workspace(home, repo, no_wt, monkeypatch):
    """Someone else makes the name after our check: neither their commits nor their workspace is ours, however long the
    name, and whether or not git got as far as the branch."""
    real, sha = worktrunk.create, {}
    for name, base, checked_out in (("r" * 130, None, False), ("rival", None, True), ("early", "missing", False), ("late", "missing", True)):
        def raced(main, name, base=None, theirs=str(home / f"theirs-{name[:5]}"), checked_out=checked_out):
            git("worktree", "add", "-q", "-b", name, theirs, cwd=repo)
            git("-c", "user.name=t", "-c", "user.email=t", "commit", "-q", "--allow-empty", "-m", "theirs", cwd=theirs)
            sha[name] = ade_basement.ade_common.git(theirs, "rev-parse", "HEAD")
            if not checked_out:
                git("worktree", "remove", theirs, cwd=repo)
            return real(main, name, base)

        monkeypatch.setattr(worktrunk, "create", raced)
        with pytest.raises(RuntimeError):
            ade_basement.create(str(repo), name, base, "Our goal")
        assert ade_basement.ade_common.git(str(repo), "rev-parse", f"refs/heads/{name}") == sha[name] != ""
    assert ade_basement.ade_common.goals() == {}


def test_a_failed_checkout_frees_the_name_and_keeps_the_branchs_config(home, repo, no_wt):
    """adopt.py puts the branch back after a failed create: its untrusted flag and upstream must still be there. A tag of the
    same name doesn't get in the way."""
    (home / "wt" / repo.name / "fork").mkdir(parents=True)
    (home / "wt" / repo.name / "fork" / "f").write_text("")
    git("update-ref", "refs/tags/fork", "HEAD", cwd=repo)
    git("config", "branch.fork.greenlightUntrusted", "true", cwd=repo)
    with pytest.raises(RuntimeError, match="already exists"):
        ade_basement.create(str(repo), "fork")
    assert ade_basement.ade_common.git(str(repo), "branch", "--list", "fork") == ""
    assert ade_basement.ade_common.git(str(repo), "config", "branch.fork.greenlightUntrusted") == "true"
    for name, before in (("mr-12", ""), ("mr-13", "true")):  # a review's branch: freed too, and only the flag this create added goes
        (home / "wt" / repo.name / name).mkdir()
        (home / "wt" / repo.name / name / "f").write_text("")
        if before:
            git("config", f"branch.{name}.greenlightUntrusted", before, cwd=repo)
        with pytest.raises(RuntimeError, match="already exists"):
            ade_basement.create(str(repo), name)
        assert ade_basement.ade_common.git(str(repo), "branch", "--list", name) == ""
        assert ade_basement.ade_common.git(str(repo), "config", f"branch.{name}.greenlightUntrusted") == before


def test_two_creates_of_one_name_make_one_workspace(home, repo, no_wt, monkeypatch):
    """The loser of the race meets the winner's lock on the branch, which git words unlike a branch that's there. The winner's
    branch isn't the loser's to delete, also before its worktree is made."""
    real = worktrunk._git_worktree

    def raced(main, *args, **kw):
        if args[0] != "add":
            return real(main, *args, **kw)
        lock = repo / ".git" / "refs" / "heads" / "same.lock"
        lock.write_text("")
        try:
            return real(main, *args, **kw)
        finally:
            lock.unlink()
            git("branch", "same", cwd=main)

    monkeypatch.setattr(worktrunk, "_git_worktree", raced)
    with pytest.raises(RuntimeError, match="cannot lock ref"):
        ade_basement.create(str(repo), "same", None, "Our goal")
    assert ade_basement.ade_common.git(str(repo), "branch", "--list", "same") == "same" and ade_basement.ade_common.goals() == {}


def test_an_untrusted_branch_stays_flagged_when_the_config_is_locked(home, repo, monkeypatch):
    """Under Worktrunk git makes the branch, then can't write its upstream: the lock would keep us from taking the flag back too."""
    git("config", "remote.origin.url", ".", cwd=repo)
    git("config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*", cwd=repo)
    git("config", "branch.autoSetupMerge", "true", cwd=repo)
    git("update-ref", "refs/remotes/origin/fix", "HEAD", cwd=repo)
    lock = repo / ".git" / "config.lock"

    def locked(main, name, base):
        lock.write_text("")
        try:
            worktrunk._git_worktree(main, "add", "-b", name, str(home / "fix"), base)
        finally:
            lock.unlink()

    monkeypatch.setattr(worktrunk, "create", locked)
    with pytest.raises(RuntimeError, match="could not lock config file"):
        ade_basement.create(str(repo), "mr-14", "origin/fix")
    assert ade_basement.ade_common.git(str(repo), "branch", "--list", "mr-14") == "mr-14"
    assert ade_basement.ade_common.git(str(repo), "config", "branch.mr-14.greenlightUntrusted") == "true"


def test_a_stopped_create_keeps_the_branch_its_worktree_is_on(home, repo, monkeypatch):
    """git goes on after we stop waiting, and its worktree is still locked: the branch under it must stay."""
    def slow(main, name, base=None):
        git("worktree", "add", "-q", "--lock", "-b", name, str(home / "slow"), cwd=main)
        raise worktrunk._Failed("wt switch", f"Preparing worktree (new branch '{name}')", "timed out")

    monkeypatch.setattr(worktrunk, "create", slow)
    with pytest.raises(RuntimeError, match="timed out"):
        ade_basement.create(str(repo), "slow")
    assert ade_basement.ade_common.git(str(home / "slow"), "rev-parse", "HEAD")


def test_a_hook_outside_the_new_worktree_still_counts(home, repo, no_wt):
    """git finds a relative core.hooksPath from the repo: one it doesn't track isn't in the new worktree."""
    (repo / ".githooks").mkdir()
    (repo / ".githooks" / "post-checkout").write_text("#!/bin/sh\necho no lfs\nexit 2\n")
    (repo / ".githooks" / "post-checkout").chmod(0o755)
    git("config", "core.hooksPath", ".githooks", cwd=repo)
    out = ade_basement.create(str(repo), "feat-p")
    assert os.path.isdir(out["worktree"]["path"]) and out["warn"].endswith("git hook failed: no lfs")


def fake_wt(home, monkeypatch):
    """Worktrunk 0.83's create: it repeats all git printed, indented and wrapped to COLUMNS or stdin's terminal, between its own lines."""
    wt = home / "wt-0.83"
    wt.write_text('#!/bin/sh\n[ "$3" = switch ] || exit 9\nb=$8; d="$2.$8"\n'
                  'said=$(git -C "$2" worktree add -b "$b" -- "$d" 2>&1) && exit 9\n'
                  'printf "✗ Failed to create worktree for %s from base main\\n" "$b" >&2\n'
                  'w=${COLUMNS:-$(stty size 2>/dev/null | cut -d" " -f2)}\n'
                  'printf "%s\\n" "$said" | fold -s -w "$((${w:-9999} - 2))" | sed "s/^/  /; s/ *$//" >&2\n'
                  'printf "↳ Failed command, exit code 2:\\n  git worktree add -b %s\\n" "$b" >&2\nexit 1\n')
    wt.chmod(0o755)
    monkeypatch.setenv("WORKTRUNK_BIN", str(wt))


@pytest.mark.parametrize("columns", [True, False])
def test_a_narrow_terminal_doesnt_lose_the_workspace(home, repo, monkeypatch, columns):
    """At 80 columns Worktrunk breaks git's lines before a long branch name and inside a long commit subject."""
    fake_wt(home, monkeypatch)
    git("-c", "user.name=t", "-c", "user.email=t", "commit", "-q", "--allow-empty", "-m", "long subject " * 9, cwd=repo)
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho git-lfs is not here >&2\nexit 2\n")
    hook.chmod(0o755)
    monkeypatch.delenv("COLUMNS", raising=False)
    if columns:
        monkeypatch.setenv("COLUMNS", "80")
    main_fd, tty = os.openpty()
    termios.tcsetwinsize(tty, (24, 80))
    stdin = os.dup(0)
    os.dup2(tty, 0)
    try:
        out = ade_basement.create(str(repo), "issue-1234-" + "n" * 60, None, "Ship it")
        busy = repo.parent / f"{repo.name}.issue-5678-{'n' * 60}"  # a folder in the way: the branch is freed at 80 columns too
        busy.mkdir()
        (busy / "f").write_text("")
        with pytest.raises(RuntimeError):
            ade_basement.create(str(repo), "issue-5678-" + "n" * 60)
    finally:
        os.dup2(stdin, 0)
        for fd in (stdin, tty, main_fd):
            os.close(fd)
    assert ade_basement.ade_common.goals()[out["worktree"]["path"]] == "Ship it"
    assert out["warn"].endswith("post-checkout git hook failed: git-lfs is not here")
    assert ade_basement.ade_common.git(str(repo), "branch", "--list", "issue-5678-*") == ""


@pytest.mark.parametrize("around", [False, True])
@pytest.mark.parametrize("doomed", ['rm -rf "$PWD"', "rm .git", ": > .git"])
def test_a_workspace_its_hook_deleted_is_not_kept(home, repo, no_wt, doomed, around):
    """No folder, or one that's no longer a worktree, also inside another repo: a failed create with no goal."""
    if around:
        git("init", "-q", cwd=home)
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(f"#!/bin/sh\necho bye\n{doomed}\nexit 2\n")
    hook.chmod(0o755)
    with pytest.raises(RuntimeError, match="bye"):
        ade_basement.create(str(repo), "feat-g", None, "Our goal")
    assert ade_basement.ade_common.goals() == {}
    hook.unlink()
    if "PWD" in doomed:  # nothing is left of it: the name works again
        assert os.path.isdir(ade_basement.create(str(repo), "feat-g")["worktree"]["path"])


def test_a_failing_hook_is_quoted_from_worktrunks_error(home, repo, monkeypatch):
    """Only the hook's lines are quoted, not Worktrunk's or git's, also past 300 characters."""
    fake_wt(home, monkeypatch)
    git("-c", "user.name=t", "-c", "user.email=t", "commit", "-q", "--allow-empty", "-m", "A subject " + "s" * 90, cwd=repo)
    hook = repo / ".git" / "hooks" / "post-checkout"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\necho HEAD is now at the hook\necho git-lfs is not here >&2\nexit 2\n")
    hook.chmod(0o755)
    out = ade_basement.create(str(repo), "issue-1234-" + "n" * 60)
    assert os.path.isdir(out["worktree"]["path"])
    assert out["warn"].endswith("post-checkout git hook failed: HEAD is now at the hook git-lfs is not here")
    hook.write_text("#!/bin/sh\nexit 2\n")
    assert ade_basement.create(str(repo), "quiet")["warn"].endswith("post-checkout git hook failed")
    slow = "◎ Creating worktree for q...\nHEAD is now at 1a2b3c4 s\nno lfs\n✗ Failed to create worktree for q from base main\n↳ Failed command"
    assert worktrunk.hook_said(worktrunk._Failed("wt switch", slow)) == "failed: no lfs"  # a slow hook's words come first
    monkeypatch.setattr(ade_basement.trust, "repo_hook", lambda *a: (False, "untrusted"))
    warn = ade_basement.create(str(repo), "both")["warn"]
    assert "git hook failed; the repo's setup isn't approved" in warn  # neither hides the other


def test_dash_writes_goals_and_creates_natively(home, repo, monkeypatch):
    import dash
    monkeypatch.setenv("GREENLIGHT_ADE", "native")
    native = []
    def fake_call(*a):
        native.append(a)
        if a[:2] == ("worktree", "ps"):
            return {"worktrees": [{"worktreeId": str(repo), "repoId": str(repo), "path": str(repo), "isMainWorktree": True}]}
        if a[:2] == ("worktree", "create"):
            return {"worktree": {"path": "/srv/new", "id": "/srv/new"}, **({"warn": "a hook failed"} if "feat-w" in a else {})}
        return {}
    monkeypatch.setattr(ade_basement, "call", fake_call)
    monkeypatch.setattr(dash, "repo_cfg", lambda p: None)
    dash.tree_goal(str(repo), "  Ship   it ")
    assert native[-1] == ("worktree", "set", "--worktree", f"id:{repo}", "--comment", "Ship it")
    out = dash.tree_new(str(repo), {"name": "feat-n", "goal": "G"})
    assert out == {"ok": True, "path": "/srv/new", "repo": str(repo)}
    assert native[-1] == ("worktree", "create", "--repo", f"id:{repo}", "--name", "feat-n", "--comment", "G", "--hooks", "off")
    assert dash.tree_new(str(repo), {"name": "feat-w"})["warn"] == "a hook failed"


def test_native_refuses_beside_an_outside_agent(home, tmp_path, monkeypatch):
    import cleanup
    wt = tmp_path / "x"
    wt.mkdir()
    wt_s, nested_s = str(wt), str(wt / ".wt" / "b")
    asked = []
    monkeypatch.setattr(cleanup, "outside_agent", lambda path, fresh=False, paths=None, quiet=None: asked.append((fresh, paths, quiet)) or "codex")
    monkeypatch.setattr(ade_basement, "worktrees", lambda: [{"id": wt_s, "path": wt_s, "isMainWorktree": False},
                                                            {"id": nested_s, "path": nested_s, "isMainWorktree": False}])
    with pytest.raises(RuntimeError, match=f"codex runs in {re.escape(wt_s)} outside Greenlight"):
        ade_basement.remove(wt_s)  # `greenlight.py ade worktree rm` never removes under it
    with pytest.raises(RuntimeError, match="no second agent beside it"):
        ade_basement.launch(wt_s, "claude", "go")  # nor starts a second agent beside it
    # fresh, against every worktree (nested ones count); only a removal lets one idle for ACTIVE_MINUTES pass
    assert asked == [(True, [wt_s, nested_s], cleanup.ACTIVE_MINUTES * 60), (True, [wt_s, nested_s], None)]


def test_native_listing_runs_the_first_run_import(home, monkeypatch):
    import importers
    calls = []
    monkeypatch.setattr(importers, "first_run", lambda: calls.append(1))
    monkeypatch.setattr(ade_basement, "panes", lambda cmd=False: [])
    monkeypatch.setattr(ade_basement, "saved", list)
    ade_basement.worktrees()
    assert calls == [1]  # every native listing asks; first_run itself makes it once (its own tests)


def test_unregister_by_name_forge_path_and_deleted_dir(home, repo, monkeypatch, capsys):
    monkeypatch.setattr(ade_basement, "REPOS", home / "repos.json")
    # 1. Remove by unambiguous folder name via CLI
    ade_basement.register(str(repo))
    assert greenlight.repos_cli(["rm", "widgets"]) == 0
    assert ade_basement.saved() == []
    assert "removed " in capsys.readouterr().out

    # 2. Ambiguous folder name refuses, forge path disambiguates
    git("remote", "add", "origin", "https://github.com/acme/widgets.git", cwd=repo)
    other = home / "other" / "widgets"
    other.mkdir(parents=True)
    git("init", "-q", "-b", "main", cwd=other)
    git("remote", "add", "origin", "https://github.com/beta/widgets.git", cwd=other)
    ade_basement.register(str(repo))
    ade_basement.register(str(other))
    with pytest.raises(RuntimeError, match="names 2 registered repos"):
        ade_basement.unregister("widgets")
    assert ade_basement.unregister("acme/widgets") == str(repo.resolve())
    assert ade_basement.saved() == [str(other.resolve())]

    # 3. Deleted checkout still unregisters by saved path or folder name
    import shutil
    shutil.rmtree(other)
    assert ade_basement.unregister(str(other.resolve())) == str(other.resolve())
    assert ade_basement.saved() == []
    assert ade_basement.resolve_saved("") is None
    with pytest.raises(RuntimeError, match="not registered"):
        ade_basement.unregister("ghost")


def test_runs_harness_reads_the_real_process_tree(tmp_path):
    """A harness that runs under a launcher is told from a REPL or a dev server by its argv, found under the pane's
    shell (whose own argv never names it) through a real `ps`."""
    node = tmp_path / "bin" / "node"  # bash as `node`: ps shows the argv it was given, whatever Python runs the test
    codex, dev = tmp_path / "bin" / "codex.js", tmp_path / "codex" / "feat" / "dev.js"  # dev: a server in a `codex/` folder
    node.parent.mkdir()
    node.symlink_to(shutil.which("bash"))
    for f in (codex, dev):
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text("sleep 9\n:\n")
    (tmp_path / "pane.sh").write_text(f"{node} {codex}\n:\n")
    procs = [subprocess.Popen(a, start_new_session=True) for a in (
        ["/bin/sh", str(tmp_path / "pane.sh")],  # the pane's shell, its agent a child
        [str(node), "--norc", "-c", "sleep 9; :"],  # a REPL, `node --norc -c …`: no agent in its argv
        [str(node), str(dev)],
        [str(node), str(codex)])]  # the pane's own process is the agent (`exec codex`)
    shell, repl, server, own = procs
    try:
        for _ in range(50):
            if ade_basement._runs_harness(shell.pid, "codex"):
                break
            time.sleep(0.1)
        assert ade_basement._runs_harness(shell.pid, "codex")
        assert not ade_basement._runs_harness(shell.pid, "gemini")
        assert not ade_basement._runs_harness(repl.pid, "codex") and not ade_basement._runs_harness(server.pid, "codex")
        assert not ade_basement._runs_harness(None, "codex") and ade_basement._runs_harness(own.pid, "codex")
    finally:
        for pr in procs:
            os.killpg(pr.pid, 9)  # its group: the sleeps too
    ade_basement._KIDS = (0.0, {})


def test_removing_a_merged_workspace_by_hand_keeps_its_change_for_runway(home, monkeypatch, tmp_path):
    monkeypatch.setattr(greenlight, "STATE", tmp_path)
    row = lambda n, state: {"name": f"w{n}", "path": f"/repo.{n}", "project": "acme/repo", "mr": {"iid": n, "state": state, "title": f"Change {n}"}}
    (tmp_path / "last.json").write_text(json.dumps({"rows": [
        {**row(1, "merged"), "path": "/repo.look", "mr": {**row(1, "merged")["mr"], "role": "review"}},  # another workspace on the same MR
        row(1, "merged"), row(2, "opened")]}))
    monkeypatch.setattr(ade_basement, "worktrees", lambda: [
        {"id": f"/repo.{n}", "path": f"/repo.{n}", "repoId": "/repo", "repo": "repo", "isMainWorktree": False} for n in (1, 2)])
    monkeypatch.setattr(ade_basement, "panes", lambda cmd=False: [])
    monkeypatch.setattr(ade_basement, "outside", lambda *a, **k: None)
    monkeypatch.setattr(ade_basement.ade_common, "set_goal", lambda path, goal: None)
    monkeypatch.setattr(ade_basement.worktrunk, "remove", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dirty")))
    with pytest.raises(RuntimeError, match="dirty"):
        ade_basement.remove("/repo.1", hooks=False)
    assert greenlight.merged_rows() == []  # still there
    monkeypatch.setattr(ade_basement.worktrunk, "remove", lambda *a, **k: None)
    for n in (1, 2):
        ade_basement.remove(f"/repo.{n}", hooks=False)
    assert [(r["name"], r["repo"]) for r in greenlight.merged_rows()] == [("w1", "repo")]


def test_remove_closes_worktree_tmux_panes_and_ignores_trashed_cwds(home, monkeypatch):
    import osc

    for sess in ("mc-06498300", "mc-shared01", "mc-hidden01", "mc-other123", "sh-editor01", "mc-repl0001", "mc-quit0001"):
        osc.save_session_state(sess, {"status": {"state": "done", "app": "agy"}}, home=home)
    # %45: nvim, %48: a node dev server and %51: a node REPL holding unsaved state, each named its session's agent by the
    # session's OSC sidecar (%51's Codex quit; Codex runs as node too, so only its argv tells them apart)
    agents = [{"handle": h, "agentType": t} for h, t in (("%38", "codex"), ("%40", "agy"), ("%43", "agy"), ("%45", "agy"),
                                                         ("%48", "claude"), ("%49", "claude"), ("%51", "codex"), ("%52", "codex"), ("%53", "codex"))]
    fake_trees = [
        {"id": "/repo", "path": "/repo", "repoId": "/repo", "isMainWorktree": True},
        {"id": "/repo.feat", "path": "/repo.feat", "repoId": "/repo", "isMainWorktree": False, "agents": agents},
    ]
    listed = [
        {"handle": "%38", "session": "mc-06498300", "cwd": "/repo.feat", "title": "devbox", "at": "1", "cmd": "node", "pid": "938"},
        {"handle": "%39", "session": "mc-06498300", "cwd": "/repo.feat/sub", "title": "zsh", "at": "1", "cmd": "-zsh"},
        {"handle": "%40", "session": "mc-shared01", "cwd": "/repo.feat", "title": "devbox", "at": "1", "cmd": "agy"},
        {"handle": "%41", "session": "mc-shared01", "cwd": "/repo", "title": "zsh", "at": "1", "cmd": "zsh"},
        {"handle": "%43", "session": "mc-hidden01", "cwd": "/repo.feat", "title": "devbox", "at": "1", "cmd": "agy"},
        {"handle": "%42", "session": "mc-other123", "cwd": "/repo", "title": "✳", "at": "1", "cmd": "claude"},
        {"handle": "%45", "session": "sh-editor01", "cwd": "/repo.feat", "title": "nvim", "at": "1", "cmd": "nvim"},  # unsaved buffers
        {"handle": "%46", "session": "sh-editor01", "cwd": "/repo.feat", "title": "zsh", "at": "1", "cmd": "zsh"},
        {"handle": "%47", "session": "sh-editor01", "cwd": "/repo.feat", "title": "zsh", "at": "1", "cmd": "zsh"},
        {"handle": "%48", "session": "mc-claude001", "cwd": "/repo.feat", "title": "npm", "at": "1", "cmd": "node"},
        {"handle": "%49", "session": "mc-claude001", "cwd": "/repo.feat", "title": "✳ Claude Code", "at": "1", "cmd": "2.1.339"},
        {"handle": "%51", "session": "mc-repl0001", "cwd": "/repo.feat", "title": "node", "at": "1", "cmd": "node", "pid": "951"},
        {"handle": "%52", "session": "mc-quit0001", "cwd": "/repo.feat", "title": "node", "at": "1", "cmd": "node", "pid": "952"},
        {"handle": "%53", "session": "mc-quit0001", "cwd": "/repo.feat", "title": "node", "at": "1", "cmd": "node", "pid": "955"},
    ]
    fake_panes = [dict(p) for p in listed]
    # the live server: %44 sits in mc-hidden01 but the listing missed it (a tab in its folder splits the row)
    live = {p["handle"]: p["session"] for p in fake_panes} | {"%44": "mc-hidden01"}
    calls, at_self_kill = [], {}

    def tmux(*a):
        calls.append(a)
        if a[0] == "list-panes":
            return "\n".join(h for h, s in live.items() if s == a[3][1:])
        if a[0] == "kill-pane":
            if a[2] == os.environ.get("TMUX_PANE"):  # the caller's own pane: what's done before its kill is all that's done
                at_self_kill.update(sidecar=osc.load_session_state("mc-06498300", home=home),
                                    checked={c[2][1:] for c in calls if c[0] == "has-session"})
            live.pop(a[2])
        if a[0] == "has-session" and a[2][1:] not in live.values():
            raise RuntimeError("tmux has-session: can't find session")
        return ""

    def wt_rm(*a, **k):  # meanwhile %46's shell cd'd into the main checkout, %47's opened vim, %43's agent quit into vim,
        calls.append(("wt_rm", a[1]))  # and Worktrunk trashed the folder under %38
        now = {p["handle"]: p for p in fake_panes}
        now["%43"]["cmd"] = "vim"
        now["%46"]["cwd"] = "/repo"
        now["%47"]["cmd"] = "vim"
        now["%38"]["cwd"] = "/repo/.git/wt/trash/repo.feat-1796220395"
        procs[952] = [(954, "0:01", "node --interactive")]  # and %53's Codex quit into a server that runs a Gemini
        procs[955] = [(956, "0:01", "node server.js")]
        procs[956] = [(957, "0:01", "node /opt/homebrew/bin/gemini")]

    monkeypatch.setattr(ade_basement, "worktrees", lambda: fake_trees)
    monkeypatch.setattr(ade_basement, "panes", lambda cmd=False: [dict(p) for p in fake_panes])
    monkeypatch.setattr(ade_basement, "outside", lambda *a, **k: None)
    monkeypatch.setattr(ade_basement.ade_common, "set_goal", lambda path, goal: calls.append(("set_goal", path, goal)))
    monkeypatch.setattr(ade_basement, "tmux", tmux)
    # %38's login shell runs Codex under node; %51 runs a bare REPL
    # %52's Codex quits into a node REPL during the remove: re-read before the kill, it runs on
    # (only a fresh ps read sees that: a cached one still holds the listing's). %38's Codex is _spawn's grandchild
    procs = {1: [(938, "1:00", "-zsh"), (951, "1:00", "node --interactive"), (952, "1:00", "-zsh"), (955, "1:00", "-zsh")],
             938: [(939, "1:00", "zsh -lic codex --yolo")], 939: [(940, "1:00", "node /opt/homebrew/bin/codex --yolo")],
             952: [(953, "1:00", "node /opt/homebrew/bin/codex")], 955: [(958, "1:00", "node /opt/homebrew/bin/codex")]}
    cached = dict(procs)
    monkeypatch.setattr(ade_basement, "_kids", lambda fresh=False: procs if fresh else cached)

    # If worktrunk.remove fails, nothing is killed
    monkeypatch.setattr(ade_basement.worktrunk, "remove", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dirty")))
    with pytest.raises(RuntimeError, match="dirty"):
        ade_basement.remove("/repo.feat", hooks=False)
    assert calls == []

    # On success only the worktree's own agents and bare shells die, never a session: one left with panes keeps them
    # and its sidecar. An editor there runs on, and so does a shell that left for another worktree or opened one during the remove.
    # Run by %38's Codex (an agent pane reads as its agent while its tool call runs; a shell running remove() reads as
    # python3 and is no target), first listed in the first-listed session: its kill ends remove(), so every other pane goes first
    monkeypatch.setenv("TMUX_PANE", "%38")
    monkeypatch.setattr(ade_basement.worktrunk, "remove", wt_rm)
    ade_basement.remove("/repo.feat", hooks=False)
    assert calls[:2] == [("wt_rm", "/repo.feat"), ("set_goal", "/repo.feat", "")]  # the goal goes before any pane does
    kills = [c[2] for c in calls if c[0] == "kill-pane"]
    assert kills[-1] == "%38" and set(kills) == {"%38", "%39", "%40", "%49"}, kills
    # %38 was its session's last pane: the sidecar went before the kill, and every other session was checked by then
    assert at_self_kill["sidecar"] is None
    assert at_self_kill["checked"] == {"mc-shared01", "mc-hidden01", "mc-claude001", "sh-editor01", "mc-quit0001", "mc-repl0001"}, at_self_kill
    assert not any(c[0] == "kill-session" for c in calls)
    assert live == {"%41": "mc-shared01", "%43": "mc-hidden01", "%44": "mc-hidden01", "%42": "mc-other123", "%45": "sh-editor01", "%46": "sh-editor01",
                    "%47": "sh-editor01", "%48": "mc-claude001", "%51": "mc-repl0001", "%52": "mc-quit0001", "%53": "mc-quit0001"}
    assert osc.load_session_state("mc-06498300", home=home) is None  # every pane gone: tmux ended it
    for sess in ("mc-shared01", "mc-hidden01", "mc-other123", "sh-editor01", "mc-repl0001", "mc-quit0001"):
        assert osc.load_session_state(sess, home=home) is not None

    # Not its session's last pane (an editor stays beside it): the session lives on, and so does its sidecar
    calls.clear()
    at_self_kill.clear()
    osc.save_session_state("mc-06498300", {"status": {"state": "done", "app": "codex"}}, home=home)
    fake_panes[:] = [dict(p) for p in listed]
    live.update({"%38": "mc-06498300", "%50": "mc-06498300"})  # %50: nvim, no target
    ade_basement._close_panes({"mc-06498300": [("%38", "node", "codex")]}, "/repo.feat", ["/repo", "/repo.feat"])
    assert ("list-panes", "-s", "-t", "=mc-06498300", "-F", "#{pane_id}") in calls and "%38" not in live
    assert at_self_kill["sidecar"] is not None and osc.load_session_state("mc-06498300", home=home) is not None
    live.pop("%50")

    # A failed ps proves no node pane an agent: it runs on, and the panes after it still close
    calls.clear()
    live.update({"%38": "mc-06498300", "%39": "mc-06498300"})
    monkeypatch.setattr(ade_basement, "_kids", lambda fresh=False: (_ for _ in ()).throw(OSError("ps exited 1")))
    ade_basement._close_panes({"mc-06498300": [("%38", "node", "codex"), ("%39", "-zsh", "")]}, "/repo.feat", ["/repo", "/repo.feat"])
    assert [c[2] for c in calls if c[0] == "kill-pane"] == ["%39"] and "%38" in live
    live.pop("%38")

    # A failed re-listing after the remove kills nothing: it can't tell where the panes are now
    calls.clear()
    fake_panes[:] = [dict(p) for p in listed]
    live.update({p["handle"]: p["session"] for p in listed})
    monkeypatch.setattr(ade_basement.worktrunk, "remove", lambda *a, **k: monkeypatch.setattr(
        ade_basement, "panes", lambda cmd=False: (_ for _ in ()).throw(RuntimeError("tmux: no server"))))
    ade_basement.remove("/repo.feat", hooks=False)
    assert not any(c[0] == "kill-pane" for c in calls)

    # Orphaned panes whose cwd was moved to Worktrunk's trash never attach to the main checkout; Linux's unlinked cwd
    # ("<path> (deleted)") still belongs to its worktree
    assert ade_basement._owner_of("/repo/.git/wt/trash/repo.feat-1796220395 (deleted)", ["/repo"]) is None
    assert ade_basement._owner_of("/repo/.git/wt/trash/repo.feat-1796220395", ["/repo"]) is None
    assert ade_basement._owner_of("/repo/subdir (deleted)", ["/repo"]) == "/repo"
    assert ade_basement._owner_of("/repo.feat/build (deleted)", ["/repo", "/repo.feat"]) == "/repo.feat"
    assert ade_basement._owner_of("/repo.feat (deleted)", ["/repo", "/repo.feat"]) == "/repo.feat"  # its root, once removed
    assert ade_basement._owner_of("/repo/subdir", ["/repo"]) == "/repo"


def test_ade_cli_skips_capped_agent_on_create_and_launch(home, monkeypatch, capsys):
    import harness
    import harness_limits

    harness_limits.clear_caches()
    monkeypatch.setattr(greenlight, "CONFIG", {**greenlight.CONFIG, "agents": ["claude", "codex", "agy"]})
    monkeypatch.setattr(harness, "unavailable", lambda name, *a, **kw: None)
    # Mark claude and codex capped via provider-limits.json; agy remains available.
    harness_limits.record_limit("claude", "You've hit your limit · resets in 2h")
    harness_limits.record_limit("codex", "rate_limit_exceeded")
    assert (home / "provider-limits.json").exists()  # stays isolated from the shared pytest boot home

    seen = []

    def fake_orca(*args):
        seen.append(args)
        if args[:2] == ("worktree", "create"):
            out = {"worktree": {"id": "/wt/fix", "path": "/wt/fix"}}
            if "--agent" in args:
                out["terminal"] = {"handle": "%7", "session": "mc-1234"}
            return out
        if args[:2] == ("agent", "launch"):
            return {"terminal": {"handle": "%8", "session": "mc-5678"}}
        return {"ok": True}

    monkeypatch.setattr(greenlight, "orca", fake_orca)

    # 1. worktree create --agent claude skips capped claude & codex and launches agy
    greenlight._run_ade_cli(["worktree", "create", "--repo", "/r", "--name", "fix", "--comment", "Fix bug",
                             "--agent", "claude", "--prompt", "do it"])
    out = json.loads(capsys.readouterr().out)
    assert out["agent"] == "agy" and out["terminal"]["handle"] == "%7"
    assert "--agent" in seen[-1] and seen[-1][seen[-1].index("--agent") + 1] == "agy"

    # 2. worktree create --agent auto also selects agy
    greenlight._run_ade_cli(["worktree", "create", "--repo", "/r", "--name", "fix2", "--agent", "auto", "--prompt", "go"])
    out = json.loads(capsys.readouterr().out)
    assert out["agent"] == "agy"
    assert seen[-1][seen[-1].index("--agent") + 1] == "agy"

    # 3. worktree create without --agent does not start an agent
    greenlight._run_ade_cli(["worktree", "create", "--repo", "/r", "--name", "bare"])
    out = json.loads(capsys.readouterr().out)
    assert "agent" not in out and "--agent" not in seen[-1]

    # 4. agent launch --agent claude falls back to agy
    greenlight._run_ade_cli(["agent", "launch", "--worktree", "id:/wt/fix", "--agent", "claude", "--prompt", "go"])
    out = json.loads(capsys.readouterr().out)
    assert out["agent"] == "agy"
    assert seen[-1][seen[-1].index("--agent") + 1] == "agy"

    # 5. Unknown agent name is not coerced to claude
    rewritten, meta, blocked = greenlight._resolve_ade_launch(
        ["worktree", "create", "--repo", "/r", "--name", "bad", "--agent", "no-such-agent", "--prompt", "go"]
    )
    assert rewritten == ["worktree", "create", "--repo", "/r", "--name", "bad", "--agent", "no-such-agent", "--prompt", "go"]
    assert meta == {} and blocked == ""

    # 6. When every configured agent is capped:
    #    - worktree create still creates the worktree without launching an agent and exits 1 with an error
    #    - even when --prompt starts with `--`, its value is stripped cleanly and never leaks as a top-level flag
    #    - agent launch refuses without calling orca and exits 1
    harness_limits.record_limit("agy", "usage_limit_reached")
    with pytest.raises(SystemExit) as exc:
        greenlight._run_ade_cli(["worktree", "create", "--repo", "/r", "--name", "fix3", "--agent", "claude",
                                 "--prompt", "--agent=claude do not leak"])
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert out["worktree"]["path"] == "/wt/fix"
    assert "no eligible agent is available" in out["error"]
    assert "--agent" not in seen[-1] and "--prompt" not in seen[-1]
    assert not any(a.startswith("--agent=") for a in seen[-1])

    before = len(seen)
    with pytest.raises(SystemExit) as exc:
        greenlight._run_ade_cli(["agent", "launch", "--worktree", "id:/wt/fix", "--agent", "claude", "--prompt", "go"])
    assert exc.value.code == 1
    out = json.loads(capsys.readouterr().out)
    assert "No eligible workspace models" in out["error"]
    assert len(seen) == before

    # 7. ade.dispatch forwards model/effort/subscription on worktree create
    b, calls = fake()
    ade.dispatch(b, "worktree", "create", "--repo", "id:/r", "--name", "feat", "--agent", "claude",
                 "--prompt", "go", "--model", "opus", "--effort", "high", "--subscription", "work")
    assert calls == [("create", ("/r", "feat", None, "", "claude", "go"),
                      {"model": "opus", "effort": "high", "subscription": "work"})]

    # 8. ade_basement._launch_created forwards model/effort/subscription to launch()
    out_obj: dict = {"worktree": {"id": "/wt/x", "path": "/wt/x"}}
    with mock.patch.object(ade_basement, "launch", return_value={"terminal": {"handle": "%9", "session": "mc-9"}}) as la:
        ade_basement._launch_created("/wt/x", "codex", "go", "gpt-5.4", "high", "work", out_obj)
    la.assert_called_once_with("/wt/x", "codex", "go", model="gpt-5.4", effort="high", subscription="work")
    assert out_obj["terminal"]["handle"] == "%9"

    # 9. Flag-like values inside --prompt/--comment and missing flag values do not corrupt argv
    harness_limits.clear_limit("agy")
    rewritten, meta, blocked = greenlight._resolve_ade_launch([
        "worktree", "create", "--repo=/r", "--name=fix4", "--agent=claude",
        "--comment", "--model=opus", "--prompt", "--agent=claude --subscription=work",
    ])
    assert not blocked and meta == {"agent": "agy"}
    assert "--comment" in rewritten and rewritten[rewritten.index("--comment") + 1] == "--model=opus"
    assert "--prompt" in rewritten and rewritten[rewritten.index("--prompt") + 1] == "--agent=claude --subscription=work"

    rewritten2, meta2, blocked2 = greenlight._resolve_ade_launch([
        "agent", "launch", "--worktree", "id:/wt/fix", "--model", "--prompt", "keep me",
    ])
    assert not blocked2 and meta2 == {"agent": "agy"}
    assert "--prompt" in rewritten2 and rewritten2[rewritten2.index("--prompt") + 1] == "keep me"

    # 10. Explicit --subscription keeps alternate models on the same subscription in the fallback chain
    harness_limits.clear_limit("claude")
    harness_limits.record_limit("claude#work", "model_capacity_exhausted", model="claude-opus-5-5")
    cfg = {
        **greenlight.CONFIG,
        "agents": ["claude", "agy"],
        "model_fallbacks": {"dispatch": ["claude:claude-sonnet-4-6"]},
        "harnesses": {**(greenlight.CONFIG.get("harnesses") or {}), "claude": {"subscriptions": [{"id": "work", "label": "Work", "config_dir": str(home / "claude-work")}]}},
    }
    monkeypatch.setattr(greenlight, "CONFIG", cfg)
    monkeypatch.setattr(harness, "CONFIG", cfg)
    rewritten3, meta3, blocked3 = greenlight._resolve_ade_launch([
        "agent", "launch", "--worktree", "id:/wt/fix", "--agent", "claude",
        "--model", "claude-opus-5-5", "--subscription", "work", "--prompt", "go",
    ])
    assert not blocked3
    assert meta3 == {"agent": "claude", "model": "claude-sonnet-4-6", "subscription": "work"}
    assert "--model" in rewritten3 and rewritten3[rewritten3.index("--model") + 1] == "claude-sonnet-4-6"


def test_agy_bg_tasks_state_and_osc_override(home, monkeypatch):
    import osc

    rule = "─" * 50
    bar = "[Gemini 4 Neon ⚡high] █░░░░░░░░░ 10% | 🖥 devbox | 📁 widgets (main)"
    running_screen = [
        "Launched background test suite.",
        rule, ">", rule,
        "● [00:01:23] make test-py  running",
        bar,
    ]
    idle_screen = [
        "All done.",
        rule, ">", rule,
        bar,
    ]
    assert ade_basement._state("◈ agy", running_screen, "agy") == ("working", True)
    assert ade_basement._state("◈ agy", idle_screen, "agy") == ("done", False)

    # OSC 7501 reporting done while agy's background task strip is still running must resolve to working in pane_states
    osc.save_session_state("mc-agy1", {"status": {"state": "done", "app": "agy"}}, home=home)
    pane = {"handle": "%21", "session": "mc-agy1", "title": "◈ agy", "cmd": "agy", "cwd": str(home), "pid": 99999}
    monkeypatch.setattr(ade_basement, "HOME", home)
    monkeypatch.setattr(ade_basement, "screen", lambda h: running_screen)
    monkeypatch.setattr(ade_basement, "_load_recs", dict)
    states = ade_basement.pane_states(listing=[pane])
    assert states["mc-agy1"]["state"] == "working"

    # Once the task strip disappears, OSC done resolves to done
    monkeypatch.setattr(ade_basement, "screen", lambda h: idle_screen)
    states2 = ade_basement.pane_states(listing=[pane])
    assert states2["mc-agy1"]["state"] == "done"

    # Active agy subagent row below the divider keeps state working
    subagent_screen = [
        "Delegated work.",
        rule, ">", rule,
        "● Agent(Codebase Researcher) · Generating",
        bar,
    ]
    assert ade_basement._state("agy --dangerously-skip-permissions", subagent_screen, "agy") == ("working", True)


def test_agy_pane_child_fallback_prevents_none_flicker(home, monkeypatch):
    """When tmux momentarily reports pane_current_command as zsh/subprocess while agy still runs under pane_pid,
    _pane_agent_status must keep classifying the pane as agy instead of flickering to None."""
    rule = "─" * 50
    bar = "[Gemini 4 Neon ⚡high] █░░░░░░░░░ 10% | 🖥 devbox | 📁 widgets (main)"
    working_screen = ["⠋ Working (5s · esc to cancel)", rule, ">", rule, bar]
    pane = {
        "handle": "%31", "session": "mc-agy2", "title": "agy --dangerously-skip-permissions",
        "cmd": "zsh", "cwd": str(home), "pid": "1000",
    }
    monkeypatch.setattr(ade_basement, "screen", lambda h: working_screen)
    monkeypatch.setattr(ade_basement, "_kids", lambda fresh=False: {1000: [(1001, "00:10", "/Users/u/.local/bin/agy --dangerously-skip-permissions")]})
    kind, st, _ask, _shells, gone = ade_basement._pane_agent_status(pane, owner=str(home), recs={}, now_ms=10_000)
    assert (kind, st, gone) == ("agy", "working", False)

    # Once agy actually exits (no agy child under pane_pid), the bare zsh pane drops to None
    monkeypatch.setattr(ade_basement, "_kids", lambda fresh=False: {})
    kind2, st2, _ask2, _shells2, gone2 = ade_basement._pane_agent_status(pane, owner=str(home), recs={}, now_ms=10_000)
    assert (kind2, st2, gone2) == (None, None, False)


@pytest.mark.parametrize(
    "exc",
    [subprocess.TimeoutExpired(["ps"], 10), OSError("ps exited 1")],
    ids=["timeout", "oserror"],
)
def test_kids_failure_degrades_cleanly_in_child_agent_and_status(home, monkeypatch, exc):
    """When ps times out or fails, _pane_child_agent degrades to None and _pane_agent_status only queries ps once."""
    pane = {
        "handle": "%31", "session": "mc-agy2", "title": "agy",
        "cmd": "zsh", "cwd": str(home), "pid": "1000",
    }
    monkeypatch.setattr(ade_basement, "_KIDS", ade_basement._KIDS_INIT)
    ps_mock = mock.Mock(side_effect=exc)
    monkeypatch.setattr(ade_basement.external, "ps_kids", ps_mock)
    assert ade_basement._pane_child_agent(pane) is None
    assert ps_mock.call_count == 1
    assert ade_basement._pane_child_agent(pane, rec={"session": "mc-agy2", "harness": "codex"}) is None
    assert ps_mock.call_count == 2
    assert ade_basement._pane_agent_status(pane, owner=str(home), recs={}, now_ms=10_000) == (None, None, None, False, False)
    assert ps_mock.call_count == 3


def test_worktree_list_bounds_failed_ps_across_workers_and_live_and_retries_next_scan(home, monkeypatch, tmp_path):
    """Real isolated tmux listing with 6 agy-titled panes + Codex + Claude bounds failing ps to one attempt per scan,
    preserves lookup_failed in revive.json, and retries ps on the next scan once ps recovers."""
    if not shutil.which("tmux"):
        pytest.skip("tmux not installed")
    real_ps = shutil.which("ps")
    if not real_ps:
        pytest.skip("ps not installed")

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "t@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], check=True)
    (repo / "README.md").write_text("hi\n")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    calls_log = tmp_path / "ps.calls"
    fail_flag = tmp_path / "ps.fail"
    fail_flag.write_text("1\n")

    ps_shim = fake_bin / "ps"
    ps_shim.write_text(
        f"#!/bin/sh\nprintf '1\\n' >> {shlex.quote(str(calls_log))}\n"
        f"if [ -f {shlex.quote(str(fail_flag))} ]; then exit 1; fi\nexec {shlex.quote(real_ps)} \"$@\"\n"
    )
    ps_shim.chmod(0o755)
    real_sleep = shutil.which("sleep")
    if not real_sleep:
        pytest.skip("sleep not installed")
    if sys.platform == "darwin":
        # tmux sees the symlink target on macOS, where a copy of /bin/sleep cannot run.
        subprocess.run(["cc", "-x", "c", "-", "-o", fake_bin / "codex"], check=True,
                       input=b"#include <unistd.h>\nint main(void) { sleep(60); }\n")
        shutil.copy(fake_bin / "codex", fake_bin / "claude")
    else:
        for agent_name in ("codex", "claude"):
            os.symlink(real_sleep, fake_bin / agent_name)

    sock = f"gl-psbound-{os.getpid()}-{secrets.token_hex(4)}"
    monkeypatch.setattr(ade_basement, "TMUX_SOCKET", sock)
    monkeypatch.setattr(ade_basement, "_KIDS", ade_basement._KIDS_INIT)
    monkeypatch.setattr(ade_basement.external, "_read_mac_native", lambda: None)
    saved_cache = dict(ade_basement.external._CACHE)
    ade_basement.external._CACHE.update(at=0.0, val=None, failed=0.0)
    ade_basement.external.clear_ps_cache()
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    # On macOS, one ps snapshot runs two parallel ps commands (args + stat); on Linux it runs one.
    max_per_scan = 2 if sys.platform == "darwin" else 1

    def ps_call_count() -> int:
        return len(calls_log.read_text().splitlines()) if calls_log.exists() else 0

    try:
        for i in range(1, 7):
            sess = f"mc-agy{i}"
            subprocess.run(
                ["tmux", "-L", sock, "-f", "/dev/null", "new-session", "-d", "-s", sess, "-c", str(repo), real_sleep, "60"],
                check=True,
            )
            subprocess.run(["tmux", "-L", sock, "select-pane", "-t", sess, "-T", "agy"], check=True)
        subprocess.run(
            ["tmux", "-L", sock, "new-session", "-d", "-s", "mc-codex", "-c", str(repo), str(fake_bin / "codex"), "60"],
            check=True,
        )
        subprocess.run(["tmux", "-L", sock, "select-pane", "-t", "mc-codex", "-T", "codex"], check=True)
        subprocess.run(
            ["tmux", "-L", sock, "new-session", "-d", "-s", "mc-claude", "-c", str(repo), str(fake_bin / "claude"), "60"],
            check=True,
        )
        subprocess.run(["tmux", "-L", sock, "select-pane", "-t", "mc-claude", "-T", "✳ Done"], check=True)

        # Wait until all 8 panes are visible with expected commands
        by_s: dict[str, dict] = {}
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            by_s = {p["session"]: p for p in ade_basement.panes()}
            if len(by_s) == 8 and by_s["mc-codex"]["cmd"] == "codex" and by_s["mc-claude"]["cmd"] == "claude":
                break
            time.sleep(0.05)
        assert len(by_s) == 8 and by_s["mc-codex"]["cmd"] == "codex" and by_s["mc-claude"]["cmd"] == "claude", by_s

        # Scan 1 (failing ps): bounded to one ps snapshot across all 6 agy panes, Claude, Codex, and _live
        rows1 = ade_basement.call("worktree", "list")["worktrees"]
        assert any(os.path.realpath(r["path"]) == os.path.realpath(str(repo)) for r in rows1)
        c1 = ps_call_count()
        assert 1 <= c1 <= max_per_scan, f"expected 1 ps snapshot during failing scan 1, got {c1}"
        revive1 = json.loads(ade_basement._revive_file().read_text())
        assert revive1["agents"]["mc-codex"].get("lookup_failed") is True
        assert "sid" not in revive1["agents"]["mc-codex"]

        # Scan 2 (still failing ps, even with external.TTL == 0): retries once and bounds to one snapshot
        with mock.patch.object(ade_basement.external, "TTL", 0):
            ade_basement.call("worktree", "list")
        c2 = ps_call_count()
        assert 1 <= (c2 - c1) <= max_per_scan, f"expected 1 retry snapshot on scan 2, got delta {c2 - c1}"

        # TimeoutExpired from ps is also bounded to one attempt per listing and preserves lookup_failed
        timeout_mock = mock.Mock(side_effect=subprocess.TimeoutExpired(["ps"], 10))
        with mock.patch.object(ade_basement.external, "_read_ps_snapshot", timeout_mock):
            ade_basement.call("worktree", "list")
        assert timeout_mock.call_count == 1
        revive_to = json.loads(ade_basement._revive_file().read_text())
        assert revive_to["agents"]["mc-codex"].get("lookup_failed") is True
        assert "sid" not in revive_to["agents"]["mc-codex"]

        # Display listing, targeted scan_worktrees, show(), and pane_states() each bound failing ps to one snapshot too
        for fn in (
            ade_basement.display_listing,
            lambda: ade_basement.scan_worktrees(str(repo)),
            lambda: ade_basement.show(str(repo)),
            ade_basement.pane_states,
        ):
            before = ps_call_count()
            fn()
            delta = ps_call_count() - before
            assert 1 <= delta <= max_per_scan, f"expected 1 bounded snapshot, got {delta}"

        # Scan 3 (ps recovers): next scan retries, succeeds, and clears lookup_failed on mc-codex
        fail_flag.unlink()
        before_ok = ps_call_count()
        ade_basement.call("worktree", "list")
        delta_ok = ps_call_count() - before_ok
        assert 1 <= delta_ok <= max_per_scan, f"expected 1 recovery snapshot, got {delta_ok}"
        revive3 = json.loads(ade_basement._revive_file().read_text())
        assert revive3["agents"]["mc-codex"].get("lookup_failed") is not True
        assert revive3["agents"]["mc-codex"].get("pids")
    finally:
        subprocess.run(["tmux", "-L", sock, "kill-server"], capture_output=True)
        ade_basement.external._CACHE.update(saved_cache)
        ade_basement.external.clear_ps_cache()


def test_ade_terminal_read_names_its_session(monkeypatch, capsys):
    """Chief's `ade terminal read` says which session the pane is in, and still prints its rows once the pane is gone."""
    monkeypatch.setattr(greenlight, "orca", lambda *a, **k: {"terminal": {"handle": "%7", "tail": ["hi"], "draft": ""}})
    asked = mock.Mock(side_effect=["mc-1a2b3c4d\n", ade_basement.TargetGone("gone"), subprocess.TimeoutExpired("tmux", 20)])
    monkeypatch.setattr(ade_basement, "tmux", asked)
    greenlight._run_ade_cli(["terminal", "read", "--terminal", "%7", "--limit", "60"])
    assert json.loads(capsys.readouterr().out)["terminal"] == {"handle": "%7", "tail": ["hi"], "draft": "", "session": "mc-1a2b3c4d"}
    assert asked.call_args.args == ("display-message", "-p", "-t", "%7", "#{session_name}")
    for _ in range(2):
        greenlight._run_ade_cli(["terminal", "read", "--terminal", "%7"])
        assert json.loads(capsys.readouterr().out)["terminal"]["tail"] == ["hi"]
