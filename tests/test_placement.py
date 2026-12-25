"""placement.py: workspaces stay on this machine, and strays show up (#160)."""
import json

import pytest

import ade
import dash
import greenlight
import placement


def wt(name, host=None, agents=True, **k):
    return {"worktreeId": f"r::{name}", "displayName": name, "path": f"/w/{name}", "repo": "widgets", "repoId": "r1",
            "branch": f"refs/heads/{name}", "comment": f"Merge {name}", **({"hostId": host} if host else {}),
            "agents": [{"state": "working", "updatedAt": 1}] if agents else [], **k}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.delenv("GREENLIGHT_ADE", raising=False)
    monkeypatch.delenv("ORCA_ENVIRONMENT", raising=False)
    monkeypatch.setattr(greenlight, "here", lambda: "devbox")


def orca_with(monkeypatch, worktrees, calls=None):
    def fake(*a, **kw):
        if calls is not None:
            calls.append(list(a))
        if a[:2] == ("worktree", "ps"):
            return {"worktrees": worktrees}
        return {"worktree": {"id": "new"}}
    monkeypatch.setattr(greenlight, "orca", fake)


def test_same_host_ignores_case_and_domain():
    assert greenlight.same_host("DevBox.lan", "devbox")
    assert not greenlight.same_host("devbox", "laptop")
    assert not greenlight.same_host("", "") and not greenlight.same_host(None, "devbox")


def test_machines_returns_local_host():
    assert placement.machines() == {"local": "devbox"}
    assert placement.machines(fresh=True) == {"local": "devbox"}


def test_expected_is_this_machine_unless_an_environment_was_picked(monkeypatch):
    ms = {"local": "studio"}
    assert placement.expected(ms) == "devbox"
    monkeypatch.setenv("ORCA_ENVIRONMENT", "studio")
    assert placement.expected(ms) == "studio"


def test_rows_flag_workspaces_elsewhere():
    ms = {"local": "devbox", "ssh:t1": "laptop"}
    wts = [wt("a"), wt("b", host="ssh:t1"), wt("c", host="ssh:gone"), wt("idle", agents=False),
           wt("main", isMainWorktree=True), wt("old", isArchived=True)]
    rs = placement.rows(wts, ms, "devbox")
    assert [(r["name"], r["host"], r["misplaced"]) for r in rs] == [
        ("b", "laptop", True), ("c", "ssh:gone", True), ("a", "devbox", False)]  # misplaced first; an unnamed host by its id
    assert rs[0]["branch"] == "b" and rs[0]["agent"] == "working"
    assert "idle" in [r["name"] for r in placement.rows(wts, ms, "devbox", every=True)]  # --all: goal-only ones too


@pytest.fixture
def pushed(monkeypatch):
    """Every branch is on origin unless a test says otherwise; records the ls-remote calls."""
    seen = []
    monkeypatch.setattr(placement, "on_origin", lambda path, br: seen.append((path, br)) or br != "unpushed")
    return seen


def test_plan_recreates_on_this_machine(monkeypatch, pushed):
    monkeypatch.setitem(greenlight.CONFIG, "agents", ["codex", "claude"])
    ms = {"local": "devbox", "ssh:t1": "laptop"}
    wts = [wt("fix-1", host="ssh:t1"), wt("widgets", isMainWorktree=True, repoId="r-here", path="/src/widgets"),
           wt("widgets-there", host="ssh:t1", isMainWorktree=True, repoId="r-there")]
    pl = placement.plan(wts, ms, "fix-1", "devbox", sts={})
    cmd = pl["cmd"]
    assert pl["from"] == "laptop" and pl["to"] == "devbox"
    assert cmd[:6] == ["worktree", "create", "--repo", "id:r-here", "--name", "fix-1"]  # this machine's checkout, not laptop's
    flags = {cmd[i]: cmd[i + 1] for i in range(6, len(cmd) - 1) if cmd[i].startswith("--")}
    assert flags["--base-branch"] == "origin/fix-1"  # starts from the pushed work, not the default branch
    assert flags["--agent"] == "codex" and flags["--comment"] == "Merge fix-1"
    assert "fix-1" in flags["--prompt"] and "Merge fix-1" in flags["--prompt"] and "never pushed" in flags["--prompt"]
    assert pl["fetch"] == ["git", "-C", "/src/widgets", "fetch", "origin", "+refs/heads/fix-1:refs/remotes/origin/fix-1"]
    assert pushed == [("/src/widgets", "fix-1")]
    assert "--no-parent" in cmd and "fix-1 on laptop" in pl["after"]


def test_plan_falls_back_when_agents_list_is_empty(monkeypatch, pushed):
    import harness

    monkeypatch.setattr(harness, "installed", lambda n: n == "codex")
    monkeypatch.setitem(greenlight.CONFIG, "agents", [])
    ms = {"local": "devbox", "ssh:t1": "laptop"}
    wts = [wt("fix-1", host="ssh:t1"), wt("widgets", isMainWorktree=True, repoId="r-here", path="/src/widgets")]
    cmd = placement.plan(wts, ms, "fix-1", "devbox", sts={})["cmd"]
    assert cmd[cmd.index("--agent") + 1] == "codex"


def test_plan_matches_the_same_project_not_just_the_name(pushed):
    ms = {"local": "devbox", "ssh:t1": "laptop"}
    wts = [wt("fix-1", host="ssh:t1", repoId="r-there"),
           wt("widgets", isMainWorktree=True, repoId="r-fork"),  # another project that happens to be called widgets
           wt("widgets-acme", isMainWorktree=True, repoId="r-here", repo="acme-widgets")]
    sts = {"r-there": {"projectId": "github:acme/widgets"}, "r-fork": {"projectId": "github:fork/widgets"},
           "r-here": {"projectId": "github:acme/widgets"}}
    assert placement.plan(wts, ms, "fix-1", "devbox", sts=sts)["cmd"][3] == "id:r-here"


def test_plan_refusals(pushed):
    ms = {"local": "devbox", "ssh:t1": "laptop"}
    wts = [wt("here-1"), wt("away-1", host="ssh:t1"), wt("unpushed", host="ssh:t1"),
           wt("widgets", isMainWorktree=True, host="ssh:t1"), wt("old", host="ssh:t1", isArchived=True)]
    assert "no workspace" in placement.plan(wts, ms, "nope", "devbox", sts={})["error"]
    assert "already on devbox" in placement.plan(wts, ms, "here-1", "devbox", sts={})["error"]
    assert "no checkout on devbox" in placement.plan(wts, ms, "away-1", "devbox", sts={})["error"]
    for skipped in ("widgets", "old"):  # a main checkout or an archived workspace is never recreated
        assert "no workspace" in placement.plan(wts, ms, skipped, "devbox", sts={})["error"]
    wts.append(wt("widgets-here", isMainWorktree=True, repoId="r-here"))
    err = placement.plan(wts, ms, "unpushed", "devbox", sts={})["error"]
    assert "isn't on origin" in err and "push it from laptop" in err  # its commits would be left behind


def test_setups_returns_empty_under_native(monkeypatch):
    monkeypatch.setattr(greenlight, "orca_cli", lambda *a, **k: pytest.fail("orca_cli called under native"))
    assert placement.setups() == {}


def test_on_origin_wants_the_exact_branch(monkeypatch):
    got = []
    def run(c, **k):
        got.append(c)
        raise RuntimeError("exit 2")
    monkeypatch.setattr(greenlight, "run", run)
    assert placement.on_origin("/src/w", "fix-1") is False
    assert got == [["git", "-C", "/src/w", "ls-remote", "--exit-code", "origin", "refs/heads/fix-1"]]  # not someone/fix-1
    monkeypatch.setattr(greenlight, "run", lambda c, **k: "abc\trefs/heads/fix-1\n")
    assert placement.on_origin("/src/w", "fix-1") is True
    monkeypatch.setattr(greenlight, "run", lambda c, **k: (_ for _ in ()).throw(placement.subprocess.TimeoutExpired(c, 60)))
    assert placement.on_origin("/src/w", "fix-1") is False  # origin didn't answer: no plan, not a traceback


def test_cli_list_exit_code(monkeypatch, capsys):
    orca_with(monkeypatch, [wt("a"), wt("b", host="ssh:t1")])
    assert placement.main(["--json"]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["expect"] == "devbox" and [r["name"] for r in out["rows"] if r["misplaced"]] == ["b"]
    orca_with(monkeypatch, [wt("a")])
    assert placement.main([]) == 0
    assert "0 of 1 not on devbox" in capsys.readouterr().out


def test_cli_recreate_dry_run_then_execute(monkeypatch, capsys, pushed):
    calls, ran = [], []
    orca_with(monkeypatch, [wt("b", host="ssh:t1"), wt("widgets", isMainWorktree=True)], calls=calls)
    monkeypatch.setattr(placement, "setups", dict)
    monkeypatch.setattr(greenlight, "run", lambda c, **k: ran.append(c) or "")
    assert placement.main(["recreate", "b"]) == 0
    assert json.loads(capsys.readouterr().out)["to"] == "devbox"
    assert not any(c[:2] == ["worktree", "create"] for c in calls) and ran == []  # a plan changes nothing
    assert placement.main(["recreate", "b", "--execute"]) == 0
    assert ran and ran[0][-3:] == ["fetch", "origin", "+refs/heads/b:refs/remotes/origin/b"]  # before Orca branches off origin/b
    assert any(c[:2] == ["worktree", "create"] for c in calls)
    assert placement.main(["recreate", "missing"]) == 2


def test_cli_recreate_fetch_failure_creates_nothing(monkeypatch, capsys, pushed):
    calls = []
    orca_with(monkeypatch, [wt("b", host="ssh:t1"), wt("widgets", isMainWorktree=True)], calls=calls)
    monkeypatch.setattr(placement, "setups", dict)
    monkeypatch.setattr(greenlight, "run", lambda c, **k: (_ for _ in ()).throw(RuntimeError("git fetch: no such ref")))
    assert placement.main(["recreate", "b", "--execute"]) == 2
    assert "nothing was created" in capsys.readouterr().err
    assert not any(c[:2] == ["worktree", "create"] for c in calls)


def test_cli_recreate_only_onto_this_machine(monkeypatch, capsys):
    orca_with(monkeypatch, [wt("b", host="ssh:t1")])
    assert placement.main(["recreate", "b", "--expect", "laptop"]) == 2  # its git would run here on laptop's path
    monkeypatch.setenv("ORCA_ENVIRONMENT", "studio")
    assert placement.main(["recreate", "b"]) == 2
    assert "run it on the one it belongs on" in capsys.readouterr().err


def test_cli_recreate_needs_a_name(monkeypatch, capsys):
    calls = []
    orca_with(monkeypatch, [], calls=calls)
    with pytest.raises(SystemExit):
        placement.main(["recreate"])
    assert placement.main(["recreate", "b", "--expect", "laptop"]) == 2
    assert calls == []  # a bad command line never reaches Orca


def test_live_create_never_calls_orca(monkeypatch):
    monkeypatch.setattr(greenlight, "orca_cli", lambda *a, **k: pytest.fail("orca_cli called"))
    native = []
    monkeypatch.setattr(ade, "call", lambda *args: native.append(args) or {"worktree": {"id": "/w/x"}})
    assert greenlight.orca("worktree", "create", "--repo", "/r", "--name", "x") == {"worktree": {"id": "/w/x"}}
    assert native == [("worktree", "create", "--repo", "/r", "--name", "x")]


def test_ade_cli_rejects_legacy_backend(monkeypatch, capsys):
    monkeypatch.setattr(greenlight, "orca_cli", lambda *a, **k: pytest.fail("orca_cli called"))
    monkeypatch.setenv("GREENLIGHT_ADE", "orca")
    monkeypatch.setattr("sys.argv", ["greenlight.py", "ade", "worktree", "create", "--repo", "id:r1", "--name", "x", "--change", "fix"])
    monkeypatch.setenv("GREENLIGHT_REQUEST", "Fix the flaky test")
    with pytest.raises(SystemExit) as stopped:
        greenlight.main()
    assert stopped.value.code == 1
    assert "live ADE backends are retired" in json.loads(capsys.readouterr().out)["error"]


def test_ade_cli_creates_natively(monkeypatch, capsys):
    monkeypatch.setattr(greenlight, "orca_cli", lambda *a, **k: pytest.fail("orca_cli called"))
    native = []
    monkeypatch.setattr(ade, "call", lambda *args: native.append(args) or {"worktree": {"id": "/w/x"}})
    monkeypatch.setattr("sys.argv", ["greenlight.py", "ade", "worktree", "create", "--repo", "/r", "--name", "x", "--json"])
    monkeypatch.setenv("GREENLIGHT_REQUEST", "Fix the flaky test")
    greenlight.main()
    assert native == [("worktree", "create", "--repo", "/r", "--name", "x")]
    assert json.loads(capsys.readouterr().out) == {"worktree": {"id": "/w/x"}}


# dash.py: the board says where each workspace's agent runs


def test_snapshot_carries_host_and_away(tmp_path, monkeypatch):
    monkeypatch.setattr(dash.greenlight, "STATE", tmp_path)
    (tmp_path / "last.json").write_text(json.dumps({"ts": 1, "rows": []}))
    orca_with(monkeypatch, [wt("here-1"), wt("away-1", host="ssh:t1"), wt("plain", agents=False, comment="")])
    snap = dash.snapshot()
    by = {p["name"]: p for p in snap["pucks"]}
    assert (by["here-1"]["host"], by["here-1"]["away"]) == ("devbox", False)
    assert (by["away-1"]["host"], by["away-1"]["away"]) == ("ssh:t1", True)
    assert [t["host"] for t in snap["trees"]] == ["devbox"]


def test_tree_every_returns_all_rows_at_a_path(monkeypatch):
    ws = [{"path": "/src/w", "repoId": "a", "hostId": "ssh:t1"}, {"path": "/src/w", "repoId": "b", "hostId": "local"},
          {"path": "/src/w", "repoId": "c", "isArchived": True}]
    monkeypatch.setattr(dash.ade.get("native"), "call", lambda *a, **k: {"worktrees": ws})
    assert dash.tree("/src/w")[1]["repoId"] == "a"  # the first row, as the page shows it (delete acts on the same one)
    assert [r["repoId"] for r in dash.tree("/src/w", every=True)[2]] == ["a", "b"]


def test_without_change_strips_change_flags():
    assert greenlight.without_change(["worktree", "create", "--change", "a", "--change=b", "--change", "c", "--name", "x"]) == [
        "worktree", "create", "--name", "x"]
